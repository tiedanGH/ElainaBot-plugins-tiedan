"""隔离环境: 试跑等于在服务器上运行还没复审过的代码, 一律关在这里面跑。

拿系统自带的 systemd 开一个一次性的服务 (systemd-run), 给它单独的根目录: 里面只有只读的 /usr、字体等几样系统配置和
这次要用的文件 (/box, 也只读), 没有网络, 不是 root, 内存、进程数、时间都有上限, 主进程一结束里面起的进程全收掉。
宿主机上没有它写得到的地方, 结果打成 tar 从标准输出交回来 —— 交回来的也不可信, 只取普通文件, 数量和大小都有上限。

要机器人以 root 运行、系统由 systemd 管着 (参数按 Ubuntu 22.04 的 249 版核对过)。每次试跑之前先用 Jail.check 看一眼
隔离是不是真的生效, 没生效就不跑。
"""

from __future__ import annotations

import asyncio
import contextlib
import glob
import io
import os
import shutil
import tarfile
import tempfile

_PREFIX = 'lgtbot-trial-'
ROOT = '/run/lgtbot-jail'           # 里面的根目录: 只有挂载点和软链接, 一直放着不删 (/run 在内存里, 重启就没了)
_MOUNTS = ('usr', 'etc', 'etc/fonts', 'var', 'var/cache', 'var/cache/fontconfig', 'proc', 'sys', 'dev', 'run', 'tmp', 'box')
_USR_LINKS = ('bin', 'sbin', 'lib', 'lib32', 'lib64', 'libx32')     # 现在的系统上这些都是指到 /usr 里的软链接

_OUT_MAX = 64 * 1024 * 1024         # 交回来的东西最多收多少
_FILES_MAX = 6000
_PROPS = (
    'User=nobody', 'NoNewPrivileges=yes', 'RestrictNamespaces=yes', 'PrivateNetwork=yes', 'PrivateDevices=yes',
    'ProtectProc=invisible', 'RemoveIPC=yes', 'TemporaryFileSystem=/tmp:size=400M,mode=1777',
    'SystemCallFilter=@system-service', 'SystemCallErrorNumber=EPERM', 'SystemCallArchitectures=native',
    'MemoryMax=1G', 'MemorySwapMax=0', 'OOMPolicy=continue', 'OOMScoreAdjust=1000', 'TasksMax=128', 'CPUWeight=10', 'Nice=19',
    'LimitCORE=0', 'KillSignal=SIGKILL')

# 脚本在一个空目录里跑, 留在这个目录里的就是结果。$BOX 是给它看的文件在哪
_WRAP = '''export PATH=/usr/bin:/bin LC_ALL=C.UTF-8 HOME=/tmp BOX="$(dirname "$0")"
cd "$(mktemp -d)" || exit 1
{}
exec tar -cf - .
'''
_NET = '/proc/self/ns/net'
_CHECK = r'''grep -E '^(Uid|NoNewPrivs|Seccomp):' /proc/self/status >status
readlink /proc/self/ns/net >net
while IFS= read -r p; do [ -e "$p" ] && echo "$p"; done <"$BOX/hidden.txt" >seen
for d in / /usr /etc "$BOX"; do (: >"$d/.probe") 2>/dev/null && echo "$d"; done >writable
'''


class JailError(Exception):
    """隔离环境没开起来, 或者里面的脚本没跑完。"""


def clear():
    """插件加载时清掉上次没来得及删的 (进程半路被换掉)。"""
    for path in glob.glob(os.path.join(glob.escape(tempfile.gettempdir()), _PREFIX + '*')):
        shutil.rmtree(path, ignore_errors=True)


def unavailable() -> str:
    """这台机器为什么开不了隔离环境; 空串 = 可以试。"""
    if os.name != 'posix' or not os.path.isdir('/run/systemd/system') or not shutil.which('systemd-run'):
        return '当前系统不由 systemd 管理 (例如 Docker 容器或 WSL)'
    return '' if os.geteuid() == 0 else '机器人未以 root 身份运行'


class Jail:
    """一次试跑的工作目录。要给里面看的放进 ``files``, 用 run 跑脚本, 用完 close。"""

    def __init__(self):
        self.work = tempfile.mkdtemp(prefix=_PREFIX)
        self.files = os.path.join(self.work, 'files')
        os.mkdir(self.files)

    def close(self):
        shutil.rmtree(self.work, ignore_errors=True)

    async def check(self, hidden: list) -> str:
        """隔离有没有真的生效: 不是 root、没有网、看不到 ``hidden`` 里的路径、哪都写不进去。没生效返回说明, 空串 = 没问题。"""
        path = os.path.join(self.files, 'hidden.txt')
        with open(path, 'w', encoding='utf-8', newline='\n') as f:
            f.writelines(p + '\n' for p in hidden)
        got = await self.run(_CHECK, 30)
        os.remove(path)
        return _judge({k: v.decode('utf-8', 'replace') for k, v in got.items()}, os.readlink(_NET))

    async def run(self, script: str, seconds: int) -> dict:
        """在里面跑一段 bash, 返回它留下的文件 {相对路径: 内容}。"""
        binds = await asyncio.to_thread(self._lay_out, script)
        unit = _PREFIX + os.urandom(4).hex()    # 不能用进程号: 机器人重启不换进程号, 会和上次还没停完的重名
        argv = ['systemd-run', '--quiet', '--wait', '--pipe', '--collect', '--no-ask-password', f'--unit={unit}']
        for prop in (f'RootDirectory={ROOT}', f'BindReadOnlyPaths={binds}', *_PROPS, f'RuntimeMaxSec={seconds}'):
            argv += ['-p', prop]
        # 参数里不能有 $ 和 %, systemd 会当变量展开; 所以脚本写成文件
        proc = await asyncio.create_subprocess_exec(*argv, '/usr/bin/bash', '/box/run.sh', start_new_session=True,
                                                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        ended = False
        try:
            out, err = await asyncio.wait_for(_collect(proc), seconds + 30)
            ended = True
        except asyncio.TimeoutError:
            raise JailError(f'运行超过 {seconds} 秒仍未完成') from None
        finally:
            if not ended:                       # 太久、交回来的太多, 或者被取消了
                await _stop(unit, proc)
        if not out:
            raise JailError(await _why(unit, proc.returncode, err, seconds))
        return await asyncio.to_thread(_untar, out)

    def _lay_out(self, script: str) -> str:
        """备好根目录和 /box, 返回要挂进去的路径。"""
        binds = ['/usr', '-/etc/ld.so.cache', '-/etc/fonts', '-/var/cache/fontconfig', f'{self.files}:/box']
        for name in ('', *_MOUNTS):
            os.makedirs(os.path.join(ROOT, name), exist_ok=True)
            os.chmod(os.path.join(ROOT, name), 0o755)
        open(os.path.join(ROOT, 'etc', 'ld.so.cache'), 'a').close()
        for name in _USR_LINKS:
            here = os.path.join(ROOT, name)
            if os.path.islink('/' + name):
                if not os.path.lexists(here):
                    os.symlink(os.readlink('/' + name), here)
            elif os.path.isdir('/' + name):
                os.makedirs(here, exist_ok=True)
                binds.append('/' + name)
        with open(os.path.join(self.files, 'run.sh'), 'w', encoding='utf-8', newline='\n') as f:
            f.write(_WRAP.format(script))
        for d, _, names in os.walk(self.files):         # 里面不是 root, 要让它读得到
            for path in (d, *(os.path.join(d, n) for n in names)):
                os.chmod(path, 0o755)
        return ' '.join(binds)


async def _collect(proc) -> tuple[bytes, str]:
    out = bytearray()
    while True:
        chunk = await proc.stdout.read(1 << 16)
        if not chunk:
            break
        out += chunk
        if len(out) > _OUT_MAX:
            raise JailError('试跑输出过多, 已中途终止')
    err = await proc.stderr.read(4000)
    await proc.wait()
    return bytes(out), err.decode('utf-8', 'replace').strip()


async def _stop(unit: str, proc):
    """只杀掉 systemd-run 的话, 里面的还会接着跑, 要另外把服务停掉。"""
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    await proc.wait()
    with contextlib.suppress(OSError):
        stop = await asyncio.create_subprocess_exec('systemctl', 'stop', unit, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await stop.wait()


async def _why(unit: str, code: int, err: str, seconds: int) -> str:
    """什么都没交回来的原因。隔离没建起来时, 具体是哪一步只写在系统日志里。"""
    log = ''
    await asyncio.sleep(0.5)                    # 日志落盘要一小会儿
    with contextlib.suppress(OSError):
        p = await asyncio.create_subprocess_exec('journalctl', '-u', unit, '-n', '8', '--no-pager', '-o', 'cat', stdin=asyncio.subprocess.DEVNULL,
                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        log = (await p.communicate())[0].decode('utf-8', 'replace').strip()
    detail = '\n'.join(x for x in (err, log) if x)[-1500:]
    if 'Failed with result \'timeout\'' in log:
        return f'运行超过 {seconds} 秒仍未完成'
    if 'oom-kill' in log:
        return '内存超过上限, 已被终止'
    return f'隔离环境未能启动 (退出码 {code})' + (f': {detail}' if detail else '')


def _untar(data: bytes) -> dict:
    """只取普通文件; 半路断掉的 (被硬停) 取得到多少算多少。"""
    out, total = {}, 0
    # r: 只认没压缩的, 免得塞过来一个解开几十 G 的
    with contextlib.suppress(tarfile.TarError, EOFError), tarfile.open(fileobj=io.BytesIO(data), mode='r:') as tar:
        for m in tar:
            if not m.isreg():
                continue
            total += m.size
            if total > _OUT_MAX or len(out) >= _FILES_MAX:
                break
            out[os.path.normpath(m.name).replace(os.sep, '/')] = tar.extractfile(m).read()
    return out


def _judge(got: dict, our_net: str) -> str:
    """``our_net`` 是机器人自己的网络命名空间。不数网卡: 有的机器新开的命名空间里也自带几块用不了的隧道网卡。"""
    status = dict(line.split(':', 1) for line in got.get('status', '').splitlines() if ':' in line)
    uid = status.get('Uid', '').split()
    if not uid:
        return '自检未返回结果'
    if '0' in uid:
        return '仍以 root 身份运行'
    if status.get('NoNewPrivs', '').strip() != '1' or status.get('Seccomp', '').strip() != '2':
        return '提权或系统调用未受限制'
    if got.get('net', '').strip() in ('', our_net):
        return '网络未断开'
    for name, what in (('seen', '可访问不应访问的路径'), ('writable', '可写入不应写入的位置')):
        if got.get(name, '').strip():
            return f'{what}: ' + '、'.join(got[name].split('\n')[:3]).strip('、')
    return ''
