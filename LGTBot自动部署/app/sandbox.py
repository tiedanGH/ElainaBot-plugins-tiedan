"""编译沙箱: 复审之前先在正式环境以外编一遍, 编不过的不用人来看。

借用正式引擎的源码 (软链接, 不复制), games/ 里只放这一个游戏, 编译目录每次都是新的 —— 正式环境的源码、编译
缓存、插件目录都不碰, 编完整个删掉。只编译, 不运行; 低优先级, 时间、内存、硬盘、输出都有上限。

编译参数加了 -H: g++ 会报出它打开的每一个文件。拿宏拼路径之类的写法, buildcheck 光看文字看不出来, 在这里
一定会露出来。读到引擎以外的文件时日志不能给上传者看 (报错会印出那个文件的内容), 所以单列一种结果。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import signal
import tempfile
import time

from . import store

TIMEOUT = 600                       # 编译一次最多等几秒
_JOBS = 2
_MEMORY_KB = 3 * 1024 * 1024        # 每个编译进程的内存上限
_FILE_KB = 256 * 1024               # 编译出来的单个文件的上限
_OUTPUT_MAX = 32 * 1024 * 1024      # 编译输出最多收多少: 头文件互相包含, -H 能吐个没完
_LOG_LINES, _LOG_CHARS = 80, 8000

# 内存不够时先杀编译, 别杀机器人。限时交给 timeout: LGTBot 重启会换掉整个进程, 编译却还在后面跑
_LIMITED = ('{ echo 1000 > /proc/self/oom_score_adj; ulimit -v "$1"; ulimit -f "$2"; } 2>/dev/null; shift 2; '
            'exec timeout -k 5 "$@"')

_SYSTEM_DIRS = ('/usr/include/', '/usr/lib/', '/usr/local/include/', '/usr/local/lib/')
_OPENED_RE = re.compile(r'^\.+ (.+)\n', re.M)       # 要有换行: 半路停掉时最后一行可能只有半截路径
# -H 的清单 (每个文件编完还会列一遍可以加头文件保护的)、cmake 与 make 的进度、编译器不认识某个 -Wno- 的附注
_NOISE_RE = re.compile(r'\.+ |/[^:]*$|Multiple include guards|\[ *\d+%\]|g?make(?:\[\d+\])?:|Scanning dep|Consolidate'
                       r'|cc1plus: note: unrecognized')
_CONTEXT_RE = re.compile(r'In file included|\s+from |\S+: (?:In|At) ')
_CODE_RE = re.compile(r'error:|undefined reference|multiple definition|cannot find -l|option\.cmake')
_SYSTEM_RE = re.compile(r'virtual memory exhausted|out of memory|[Cc]annot allocate memory|No space left|Killed'
                        r'|internal compiler error|Read-only file system|Permission denied')


def _result(status: str, error: str = '', **kw) -> dict:
    return {'status': status, 'error': error, 'returncode': None, 'elapsed_sec': None, 'log_tail': '', 'used': [], **kw}


async def build(files: dict, game: str, engine: str, keep: str = '') -> dict:
    """编一遍 ``files`` ({相对路径: 现在在哪}) 拼成的游戏, ``engine`` 是正式引擎目录 (games/ 的上一级)。

    ``keep`` 给了目录的话, 编过之后把编出来的库 (libgame.so 和它要用的引擎的库) 留在那里, 试跑用。
    返回 {status, error, returncode, elapsed_sec, log_tail, used}, used 是编译时读过游戏里的哪些文件。status:
      success  编过了
      failed   代码编不过
      outside  编译时读了游戏和引擎以外的文件, 日志不能外传
      error    沙箱自己的问题 (超时、内存不够、缺编译器……), 代码好坏不知道
    """
    if os.name != 'posix':
        return _result('error', '沙箱仅支持在 Linux 上运行')
    if not os.path.isfile(os.path.join(engine, 'games', 'CMakeLists.txt')):
        return _result('error', '上传目录的上一级不是 lgtbot 引擎目录')
    try:
        os.makedirs(store.SANDBOX_DIR, exist_ok=True)
        work = os.path.realpath(tempfile.mkdtemp(dir=store.SANDBOX_DIR))
        try:
            res = await _build(work, files, game, engine)
            if keep and res['status'] == 'success':
                await asyncio.to_thread(_keep_libs, os.path.join(work, 'build'), game, keep)
            return res
        finally:
            await asyncio.to_thread(shutil.rmtree, work, ignore_errors=True)
    except OSError as e:
        return _result('error', f'沙箱出错: {e}')


async def _build(work: str, files: dict, game: str, engine: str) -> dict:
    started = time.monotonic()
    await asyncio.to_thread(_lay_out, work, files, game, engine)
    rc, log = await run(work, 'cmake', '-G', 'Unix Makefiles', '-S', 'lgtbot', '-B', 'build',
                        '-DCMAKE_BUILD_TYPE=Release', '-DCMAKE_CXX_FLAGS=-H -fmax-errors=20',
                        *(f'-DWITH_{x}=OFF' for x in ('TEST', 'IMAGE', 'CORE', 'TOOLS', 'GLOG')))
    if rc == 0:
        # -Otarget: 每个目标的输出攒在一起再印, 并行时两份 -H 清单不会串行
        rc, log = await run(work, 'cmake', '--build', 'build', '-j', str(_JOBS), '--target', game, '--', '-Otarget')
    done = {'returncode': rc, 'elapsed_sec': round(time.monotonic() - started, 1)}
    outside = await asyncio.to_thread(_outside, log, work, engine)      # 要在删沙箱之前: 删了软链接就看不出实际指到哪
    if outside:
        return _result('outside', '编译时读取了游戏和引擎以外的文件: ' + '、'.join(outside[:5]), **done)
    if rc == 0:
        own = os.path.join(work, 'lgtbot', 'games', game) + os.sep
        used = {os.path.normpath(p) for p in _OPENED_RE.findall(log)}
        return _result('success', used=['mygame.cc', *sorted(p[len(own):] for p in used if p.startswith(own))], **done)
    if rc is None:
        return _result('error', '编译输出过多, 已提前终止', **done)
    done['log_tail'] = _tail(log, work, engine)
    if rc in (124, 137):
        return _result('error', f'编译超过 {TIMEOUT // 60} 分钟仍未完成', **done)
    if _SYSTEM_RE.search(log) or not _CODE_RE.search(log):
        return _result('error', '沙箱环境异常 (可能是内存、磁盘或编译环境的问题)', **done)
    return _result('failed', '编译失败', **done)


def clear():
    """插件加载时清掉上次没来得及删的 (进程半路被换掉)。"""
    shutil.rmtree(store.SANDBOX_DIR, ignore_errors=True)


def _lay_out(work: str, files: dict, game: str, engine: str):
    """引擎的目录是真建的, 里面只有文件是软链接: 整个目录做成软链接的话, 从里面往上退 (../games/<游戏>/…, 引擎的
    头文件反过来引用游戏时就这么写) 会绕回正式目录, 编到的是旧版本。"""
    src, engine = os.path.join(work, 'lgtbot'), os.path.realpath(engine)
    for d, dirs, names in os.walk(engine):
        # 隐藏的、别的游戏、编译目录都不要
        dirs[:] = [x for x in dirs if not x.startswith('.') and (d != engine or x != 'games')
                   and not os.path.exists(os.path.join(d, x, 'CMakeCache.txt'))]
        here = os.path.normpath(os.path.join(src, os.path.relpath(d, engine)))
        os.makedirs(here, exist_ok=True)
        for n in names:
            # .py 不能链接过来: 本插件目录里多一个 .py, 框架就会热重载本插件
            if not n.startswith('.') and not n.endswith('.py'):
                os.symlink(os.path.join(d, n), os.path.join(here, n))
    os.makedirs(os.path.join(src, 'games'))
    shutil.copyfile(os.path.join(engine, 'games', 'CMakeLists.txt'), os.path.join(src, 'games', 'CMakeLists.txt'))
    for rel, path in files.items():
        if not rel.endswith('.py'):
            dest = os.path.join(src, 'games', game, *rel.split('/'))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copyfile(path, dest)


def _keep_libs(build: str, game: str, dest: str):
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest)
    libs = [os.path.join(build, n) for n in os.listdir(build) if '.so' in n]
    for path in (os.path.join(build, 'plugins', game, 'libgame.so'), *libs):
        if os.path.isfile(path):
            shutil.move(path, dest)


async def run(work: str, *argv: str) -> tuple[int | None, str]:
    """在沙箱目录里跑一条命令, 返回 (退出码, 全部输出)。输出太多时半路停掉, 退出码是 None。"""
    env = {k: os.environ[k] for k in ('PATH', 'CC', 'CXX') if k in os.environ}
    proc = await asyncio.create_subprocess_exec(
        'bash', '-c', _LIMITED, 'sandbox', str(_MEMORY_KB), str(_FILE_KB), str(TIMEOUT), 'nice', '-n', '19', *argv,
        cwd=work, env={**env, 'HOME': work, 'TMPDIR': work, 'LC_ALL': 'C.UTF-8'}, start_new_session=True,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, ended = bytearray(), False
    try:
        while not ended and len(out) < _OUTPUT_MAX:
            chunk = await proc.stdout.read(1 << 16)
            out += chunk
            ended = not chunk
    finally:
        if not ended:                           # 输出太多, 或者被取消了
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
    return proc.returncode if ended else None, out.decode('utf-8', 'replace')


def _outside(log: str, work: str, engine: str) -> list:
    """编译时打开过、却不在沙箱 / 引擎 / 系统头文件目录里的文件。引擎里 .git 这类隐藏的也算。"""
    engine = os.path.realpath(engine) + os.sep
    out = []
    for path in sorted({os.path.realpath(p) for p in set(_OPENED_RE.findall(log))}):
        if path.startswith(engine):
            if any(part.startswith('.') for part in path[len(engine):].split(os.sep)):
                out.append(path)
        elif not path.startswith((work + os.sep, *_SYSTEM_DIRS)):
            out.append(path)
    return out


def _tail(log: str, work: str, engine: str) -> str:
    """给人看的那一段: 从第一处报错起, 路径换成相对引擎目录的 (games/<目录>/mygame.cc:12)。"""
    lines = [x.rstrip() for x in log.split('\n') if x.strip() and not _NOISE_RE.match(x)]
    first = next((i for i, x in enumerate(lines) if _CODE_RE.search(x)), max(0, len(lines) - _LOG_LINES))
    while first and _CONTEXT_RE.match(lines[first - 1]):        # 报错前面那几行「In file included from」一起带上
        first -= 1
    text = '\n'.join(lines[first:first + _LOG_LINES])
    for root in (os.path.join(work, 'lgtbot'), os.path.realpath(engine), work):
        text = text.replace(root + os.sep, '')
    return text[:_LOG_CHARS]
