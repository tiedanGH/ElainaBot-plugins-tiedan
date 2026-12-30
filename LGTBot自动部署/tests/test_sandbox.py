# -*- coding: utf-8 -*-
"""编译沙箱 (2.0.0) —— app/sandbox.py, 用真的 cmake 与 g++ 编。

引擎换成一个很小的替身 (布局与 lgtbot 相同, 编一次一两秒), 所以测的是沙箱本身; 真引擎要手动验证。
沙箱只能在 Linux 上跑: 在 Windows 上本文件会到 WSL 里把自己再跑一遍, 没有 WSL 就只查「说清楚跑不了」。

要守住的:
1. 编得过 / 编不过 / 读了外面的文件 / 沙箱自己的问题, 四种结果分得清;
2. 编译时读了引擎以外的文件一定认得出来 (包括编过了的、没编完的、绕到引擎隐藏目录里的);
3. 正式引擎目录一个字节都不动; 编完、出错、被取消, 沙箱目录都不留, 编译进程也不留;
4. 给人看的日志从第一处报错起, 不带服务器路径;
5. 编起来没完没了的 (时间、内存、硬盘、输出) 都停得下来。WSL1 不理会内存与文件大小的上限, 那两条会 SKIP。
"""
import asyncio
import os
import subprocess
import sys

import _env

sandbox, store = _env.boot('sandbox', 'store')
ck = _env.Checker()

if os.name != 'posix':
    res = asyncio.run(sandbox.build({}, 'g', 'x'))
    ck('Windows 上跑不了 → 说清楚, 不报代码有问题', res['status'] == 'error' and '仅支持在 Linux 上运行' in res['error'], res)
    if ck.fail:
        ck.done()
    here = os.path.abspath(__file__)
    env = dict(os.environ, LGTBOT_TEST_ENV_ROOT=_env.FRAMEWORK_ROOT, PYTHONIOENCODING='utf-8', PYTHONDONTWRITEBYTECODE='1',
               WSLENV='LGTBOT_TEST_ENV_ROOT/p:PYTHONIOENCODING:PYTHONDONTWRITEBYTECODE')
    try:
        r = subprocess.run(['wsl.exe', '-d', 'Ubuntu', '--', 'python3', f'/mnt/{here[0].lower()}{here[2:]}'.replace('\\', '/')],
                           env=env, capture_output=True, timeout=200)
        out = r.stdout.decode('utf-8', 'replace')
    except OSError as e:
        out, r = '', e
    if '  PASS  ' not in out and '  FAIL  ' not in out:
        ck.skip('其余用例', f'WSL 里跑不起来: {out[-300:]}{getattr(r, "stderr", r)!r:.300}')
        ck.done()
    print(out)
    sys.exit(r.returncode)

ENGINE = os.path.join(_env.SANDBOX, 'lgtbot')
_env.write(ENGINE, {
    'CMakeLists.txt': 'cmake_minimum_required(VERSION 3.14)\nproject(E LANGUAGES CXX)\ninclude_directories(${CMAKE_CURRENT_SOURCE_DIR})\n'
                      'if (WITH_TEST OR NOT DEFINED WITH_CORE)\n  message(FATAL_ERROR "参数不对")\nendif()\nadd_subdirectory(games)\n',
    'games/CMakeLists.txt': 'file(GLOB DIRS ${CMAKE_CURRENT_SOURCE_DIR}/*)\nforeach (D ${DIRS})\n  if (EXISTS ${D}/mygame.cc)\n'
                            '    get_filename_component(GAME ${D} NAME)\n    add_library(${GAME} SHARED ${D}/mygame.cc)\n'
                            '    include(${D}/option.cmake OPTIONAL)\n  endif()\nendforeach()\n',
    'games/other/mygame.cc': '#error 别的游戏编不过也不该影响这一个\n',
    'games/g/enum.h': '#error 编到正式目录里的旧版本了\n',
    'utility/html.h': 'inline int html() { return 1; }\n', 'game_framework/stage.h': '#include "../utility/html.h"\n',
    'utility/extend_enum.h': '#include ENUM_FILE\n', 'build/CMakeCache.txt': '', 'build/x/y.o': 'x',
    '.git/config': 'int from_git;\n', 'gen.py': 'x', 'tools/gen.py': 'x', 'notes.txt': 'x'})
OUTSIDE = os.path.join(_env.SANDBOX, 'secret.yaml')
_env.write(_env.SANDBOX, {'secret.yaml': 'key: 12345\n', 'ok_code.txt': 'int leaked = 1;\n'})
MACRO = '#define S_(x) #x\n#define S(x) S_(x)\n'
OK = '#include "game_framework/stage.h"\n#include <string>\nstd::string f() { return std::to_string(html()); }\n'
_n = [0]


def files(main, **extra):
    """拼一份游戏, 返回 {相对路径: 现在在哪}。"""
    _n[0] += 1
    root = os.path.join(_env.SANDBOX, 'src', str(_n[0]))
    _env.write(root, {'mygame.cc': main, **extra})
    return {k: os.path.join(root, k) for k in _env.read(root)}


def snapshot(root):
    return {os.path.join(d, f): os.stat(os.path.join(d, f)).st_mtime_ns for d, _, fs in os.walk(root) for f in fs}


CASES = {
    'ok': files(OK, **{'rule.md': '规则', 'tools/gen.py': 'x', 'res/a.txt': 'a'}),
    'back': files('#define ENUM_FILE "../games/g/enum.h"\n#include "../../utility/extend_enum.h"\nint x = NEW_ENUM;\n' + OK,
                  **{'enum.h': '#define NEW_ENUM 7\n'}),
    'bad': files(OK + 'int broken = "x";\n'),
    'missing': files(f'#include "{OUTSIDE}"\n#include "nothere.h"\n'),
    'macro': files(MACRO + f'#include S({OUTSIDE})\n' + OK),
    'silent': files(MACRO + f'#include S({_env.SANDBOX}/ok_code.txt)\n' + OK),
    'dotgit': files(MACRO + f'#include S({ENGINE}/.git/config)\n' + OK),
    'climb': files(MACRO + '#include S(../../utility/../.git/config)\n' + OK),
    'cmake': files(OK, **{'option.cmake': 'add_dependencies(g no_such_target)\n'}),
    'noisy': files('#include "big.h"\n' + OK, **{'big.h': ''.join(f'int a{i} = "x";\n' for i in range(3000))}),
    'nomain': {k: v for k, v in files(OK, **{'a.h': ''}).items() if k != 'mygame.cc'},
}
before = snapshot(ENGINE)


async def build_all():
    return dict(zip(CASES, await asyncio.gather(*(sandbox.build(f, 'g', ENGINE) for f in CASES.values()))))

got = asyncio.run(build_all())

print('\n[1] 四种结果')
ck('编得过', got['ok']['status'] == 'success' and got['ok']['returncode'] == 0 and got['ok']['elapsed_sec'] > 0, got['ok'])
ck('  说得出编译时读过游戏里的哪些文件', got['ok']['used'] == ['mygame.cc'] and got['back']['used'] == ['mygame.cc', 'enum.h'],
   (got['ok']['used'], got['back']['used']))
ck('引擎的头文件反过来引用游戏 (../games/<游戏>/…) → 编到的是这一份, 不是正式目录里的旧版本',
   got['back']['status'] == 'success', got['back'])
ck('编不过', got['bad']['status'] == 'failed', got['bad'])
ck('option.cmake 写错 → 也算代码的问题', got['cmake']['status'] == 'failed' and 'no_such_target' in got['cmake']['log_tail'], got['cmake'])
ck('连 mygame.cc 都没有 → 不算编不过, 交给人看', got['nomain']['status'] == 'error', got['nomain'])

print('\n[2] 读了外面的文件')
ck('宏拼出来的绝对路径', got['macro']['status'] == 'outside' and OUTSIDE in got['macro']['error'], got['macro'])
ck('  日志不给 (里面印着那个文件的内容)', not got['macro']['log_tail'] and '12345' not in str(got['macro']))
ck('编过了的也认得出来', got['silent']['status'] == 'outside', got['silent'])
ck('读完就因为别的原因停了 → 也认得出来', got['missing']['status'] == 'outside', got['missing'])
ck('绝对路径指到引擎的 .git', got['dotgit']['status'] == 'outside' and '.git/config' in got['dotgit']['error'], got['dotgit'])
ck('  从引擎目录里往上退 → 沙箱里根本没有它', got['climb']['status'] == 'failed' and 'No such file' in got['climb']['log_tail'], got['climb'])

print('\n[3] 不留痕迹')
ck('正式引擎目录没有任何变化', snapshot(ENGINE) == before)
ck('沙箱目录都删了', os.listdir(store.SANDBOX_DIR) == [], os.listdir(store.SANDBOX_DIR))
box = os.path.join(_env.SANDBOX, 'box')
sandbox._lay_out(box, CASES['ok'], 'g', ENGINE)
laid = sorted(os.path.relpath(os.path.join(d, f), box) for d, _, fs in os.walk(box) for f in fs)
ck('一个 .py 都没有 (会触发热重载), 隐藏的、别的游戏、编译目录也不带', laid == sorted(f'lgtbot/{x}' for x in (
    'CMakeLists.txt', 'games/CMakeLists.txt', 'games/g/mygame.cc', 'games/g/rule.md', 'games/g/res/a.txt', 'game_framework/stage.h',
    'utility/html.h', 'utility/extend_enum.h', 'notes.txt')), laid)


def left(mark):
    """沙箱目录名出现在哪些进程的命令行里。"""
    out = subprocess.run(['ps', '-eo', 'args'], capture_output=True, text=True).stdout
    return [x for x in out.splitlines() if mark in x and 'ps -eo' not in x]


async def cancelled():
    task = asyncio.ensure_future(sandbox.build(files(OK + 'template<int N> struct F { static constexpr long v = F<N-1>::v + F<N-2>::v; };\n'
                                                     'template<> struct F<0> { static constexpr long v = 0; };\n'
                                                     'template<> struct F<1> { static constexpr long v = 1; };\n'
                                                     '#include <regex>\n#include <map>\n#include <iostream>\nlong x = F<400>::v;\n'), 'g', ENGINE))
    for _ in range(400):
        await asyncio.sleep(0.02)
        dirs = os.listdir(store.SANDBOX_DIR)
        if dirs and any('cc1plus' in x and 'mygame' in x for x in left(dirs[0])):
            break
    seen = left(dirs[0])
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    return seen, left(dirs[0])

seen, after = asyncio.run(cancelled())
ck('编到一半被取消 → 编译进程全停掉', seen and not after, (len(seen), after))
ck('  沙箱目录也删了', os.listdir(store.SANDBOX_DIR) == [])
os.makedirs(os.path.join(store.SANDBOX_DIR, 'old', 'x'))
sandbox.clear()
ck('上次没来得及删的, 加载时清掉', not os.path.exists(store.SANDBOX_DIR))

print('\n[4] 给人看的日志')
log = got['bad']['log_tail']
ck('从报错那一行起, 路径从 games/ 写起', log.startswith('games/g/mygame.cc:4:14: error:'), log)
ck('  不带服务器路径、引用清单和进度', _env.SANDBOX not in log and '. /' not in log and '%]' not in log, log)
ck('报错再多也只给前面一段', len(got['noisy']['log_tail']) <= sandbox._LOG_CHARS and got['noisy']['log_tail'].count('error:') <= 21,
   len(got['noisy']['log_tail']))
ck('  从头文件里报的, 说得清是谁引用的', got['noisy']['log_tail'].startswith('In file included from games/g/mygame.cc:1'), got['noisy']['log_tail'][:200])

print('\n[5] 沙箱自己的问题')
real = sandbox.TIMEOUT, sandbox._MEMORY_KB, sandbox._FILE_KB, sandbox._OUTPUT_MAX
sandbox.TIMEOUT = 1
res = asyncio.run(sandbox.build(files('#include <regex>\n#include <map>\n#include <iostream>\n#include <bits/stdc++.h>\n'
                                      'int f(int);\nconstexpr long g(long n) { long s = 0; for (long i = 0; i < n; ++i) s += i % 7; return s; }\n'
                                      'constexpr long a = g(250000), b = g(250001), c = g(250002), d = g(250003);\n'), 'g', ENGINE))
ck('超时 → 说清楚, 不算代码的问题', res['status'] == 'error' and '仍未完成' in res['error'], res)
sandbox.TIMEOUT = real[0]
if subprocess.run(['bash', '-c', 'ulimit -v 60000; python3 -c "bytearray(400 << 20)"'], capture_output=True).returncode:
    sandbox._MEMORY_KB = 60 * 1024
    res = asyncio.run(sandbox.build(CASES['ok'], 'g', ENGINE))
    ck('内存不够 → 不算代码的问题', res['status'] == 'error', res)
    sandbox._MEMORY_KB = real[1]
else:
    ck.skip('内存不够 → 不算代码的问题', '这个系统不理会 ulimit -v, WSL1 就是这样')
sandbox.TIMEOUT, sandbox._FILE_KB, sandbox._OUTPUT_MAX = 60, 4096, 1 << 20     # 平时两秒就停, 时限放宽是怕机器正忙
LOOP = '#if __INCLUDE_LEVEL__ < 60\n#include "loop.h"\n#include "loop.h"\n#endif\n'
res = asyncio.run(sandbox.build(files('#include "loop.h"\n' + OK, **{'loop.h': LOOP}), 'g', ENGINE))
ck('头文件自己套自己, 输出没完没了 → 半路停掉, 不会塞满内存和硬盘', res['status'] == 'error' and '输出过多' in res['error'], res)
ck('  编译进程也停了, 目录也删了', not left(store.SANDBOX_DIR) and os.listdir(store.SANDBOX_DIR) == [], left(store.SANDBOX_DIR))
sandbox.TIMEOUT, _, _, sandbox._OUTPUT_MAX = real
if subprocess.run(['bash', '-c', f'ulimit -f 64; head -c 1000000 /dev/zero > {_env.SANDBOX}/zero'], capture_output=True).returncode:
    res = asyncio.run(sandbox.build(files(OK + 'char big[30000000] = {1};\n'), 'g', ENGINE))
    ck('编出特别大的文件 → 停掉', res['status'] != 'success', res)
else:
    ck.skip('编出特别大的文件 → 停掉', '这个系统不理会 ulimit -f, WSL1 就是这样')
sandbox._FILE_KB = real[2]
for text in ('virtual memory exhausted: Cannot allocate memory', 'cc1plus: out of memory allocating 65536 bytes after a total of 1 bytes',
             'c++: fatal error: Killed signal terminated program cc1plus', '/tmp/x.s: fatal error: No space left on device'):
    ck(f'g++ 说 {text[:40]!r} → 认得出是环境问题', sandbox._SYSTEM_RE.search(text))
res = asyncio.run(sandbox.build(CASES['ok'], 'g', _env.SANDBOX))
ck('上传目录的上一级不是引擎 → 说清楚', res['status'] == 'error' and '不是 lgtbot 引擎目录' in res['error'], res)
res = asyncio.run(sandbox.build({**CASES['ok'], 'gone.h': '/没有/这个'}, 'g', ENGINE))
ck('文件半路没了 → 不抛出来', res['status'] == 'error' and '沙箱出错' in res['error'], res)
ck('  都收拾干净', os.listdir(store.SANDBOX_DIR) == [])

ck.done()
