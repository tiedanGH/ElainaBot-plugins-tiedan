# -*- coding: utf-8 -*-
"""试跑 (2.1.0) —— app/trial.py、app/jail.py, 和 pending 里接上的那段。

要守住的:
1. 进了暂存区才跑, 什么都不拦: 没跑成、跑出问题都照样能通过或拒绝, 跑的时候点的通过、拒绝不会被结果盖掉;
2. 隔离没生效一律不跑: 自检认得出还是 root、没断网、看得到机器人的文件、写得进去;
3. 里面交回来的不可信: 链接、越界路径、数量、大小、乱写的记录都不出事;
4. 崩溃、死循环、加载不了、卡住、没打完、回显都标得出来, 挑的图能看全各种界面;
5. 图和文字只给后台: 不进群; 接口只给这条记录自己的图;
6. 脚本真的跑得起来、停得下来、不留东西。只能在 Linux 上试: 在 Windows 上会到 WSL 里跑「linux」那一段。systemd-run
   换成没有隔离的替身 (真的隔离要到服务器上, 用面板的「检查试跑环境」试)。环境变量 LGTBOT_ENGINE 指到一份引擎源码时,
   再拿引擎自带的 quixo 真编真跑一遍; 它旁边的 build/ 里有 markdown2image 的话连图一起画。
"""
import asyncio
import io
import json
import os
import subprocess
import sys
import tarfile
import types

import _env

ck = _env.Checker()


def tarball(*items):
    """[(名字, 内容)] 打成 tar; 内容给 TarInfo 的类型就是特殊文件。"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w') as tar:
        for name, body in items:
            m = tarfile.TarInfo(name)
            if isinstance(body, bytes) and not isinstance(body, _Kind):
                m.size = len(body)
                tar.addfile(m, io.BytesIO(body))
            else:
                m.type, m.linkname = bytes(body), '/etc/passwd'
                tar.addfile(m)
    return buf.getvalue()


class _Kind(bytes):
    """tar 里特殊文件的类型。"""


PNG = b'\x89PNG\r\n\x1a\n'


# ==================== 只在 Linux 上: 真的跑脚本 ====================

FAKE_RUN = r'''#!/bin/bash
# 替身: 没有隔离, 只把 /box 换成真实目录来跑; 参数记下来
files= secs=60 unit=x
printf '%s\n' "$@" >"$FAKE_DIR/args"
for a in "$@"; do case "$a" in
  BindReadOnlyPaths=*) for b in ${a#*=}; do [[ $b == *:/box ]] && files=${b%:/box}; done;;
  RuntimeMaxSec=*) secs=${a#*=};;
  --unit=*) unit=${a#*=};;
esac; done
echo $$ >"$FAKE_DIR/$unit"
[ -n "$FAKE_BROKEN" ] && { echo "Failed to connect to bus" >&2; exit 226; }
exec timeout -s KILL "$secs" bash "$files/run.sh"
'''
FAKE_CTL = '#!/bin/bash\npkill -KILL -s "$(cat "$FAKE_DIR/$2")"\n'
FAKE_LOG = '#!/bin/bash\necho "$2.service: Failed to set up mount namespacing: 某一步"\n'


def linux():
    jail, trial, sandbox, store = _env.boot('jail', 'trial', 'sandbox', 'store')
    here = os.path.join(_env.SANDBOX, 'fake')
    _env.write(here, {'bin/systemd-run': FAKE_RUN, 'bin/systemctl': FAKE_CTL, 'bin/journalctl': FAKE_LOG, 'tmp/x': ''})
    for n in os.listdir(here + '/bin'):
        os.chmod(f'{here}/bin/{n}', 0o755)
    os.environ.update(PATH=f'{here}/bin:' + os.environ['PATH'], FAKE_DIR=here, TMPDIR=here + '/tmp')
    jail.tempfile.tempdir = here + '/tmp'
    jail.ROOT, real_ready = here + '/root', jail.unavailable
    left = lambda: [x for x in os.listdir(here + '/tmp') if x.startswith('lgtbot-trial-')]
    alive = lambda mark: [x for x in subprocess.run(['ps', '-eo', 'args'], capture_output=True, text=True).stdout.splitlines() if mark in x and 'ps -eo' not in x]

    def go(script, seconds=20, **files):
        """跑一段脚本, 返回留下的文件, 或者出错的说明。"""
        async def run():
            j = jail.Jail()
            try:
                _env.write(j.files, files)
                return {k: v.decode('utf-8', 'replace') for k, v in (await j.run(script, seconds)).items()}
            except jail.JailError as e:
                return str(e)
            finally:
                j.close()
        return asyncio.run(run())

    print('\n[7] 脚本跑得起来、停得下来')
    ck('这台机器没有 systemd → 说清楚, 不硬跑', '不由 systemd 管理' in real_ready() or os.path.isdir('/run/systemd/system'), real_ready())
    got = go('cat "$BOX/a.txt" >一.txt; mkdir -p 子/目录; printf "\\x89\\x00" >子/目录/b.bin; ln -s /etc/passwd link; ls -A >had', **{'a.txt': '给它看的'})
    ck('放进去的看得到, 留下的拿得回来, 链接不要', got == {'一.txt': '给它看的', '子/目录/b.bin': '\ufffd\0', 'had': 'had\nlink\n一.txt\n子\n'}, got)
    args = open(here + '/args', encoding='utf-8').read().split('\n')
    ck('隔离的参数一个不少', all(p in args for p in jail._PROPS) and f'RootDirectory={jail.ROOT}' in args and 'RuntimeMaxSec=20' in args, args)
    real = [os.path.join(d, f) for d, _, fs in os.walk(jail.ROOT) for f in fs if not os.path.islink(os.path.join(d, f))]
    ck('  根目录里只有挂载点和软链接', real == [jail.ROOT + '/etc/ld.so.cache'] and os.path.getsize(real[0]) == 0
       and os.readlink(jail.ROOT + '/lib64') == os.readlink('/lib64'), real)
    ck('  参数里没有 $ 和 %, systemd 会当变量展开', not any(c in ''.join(args) for c in '$%'))
    got = go('sleep 777 & sleep 777', 1)
    ck('太久 → 停掉, 说清楚', '未能启动' in str(got) or '仍未完成' in str(got), got)
    got = go('yes | head -c 90000000 >big')
    ck('交回来的太多 → 半路停掉', '过多' in str(got), got)
    os.environ['FAKE_BROKEN'] = '1'
    got = go('true')
    del os.environ['FAKE_BROKEN']
    ck('隔离没建起来 → 退出码、它自己说的、系统日志里的都带上', all(x in str(got) for x in ('退出码 226', 'Failed to connect to bus', 'mount namespacing')), got)

    async def cancelled():
        box = jail.Jail()
        task = asyncio.ensure_future(box.run('sleep 778 & sleep 778', 60))
        for _ in range(200):
            await asyncio.sleep(0.02)
            if alive('sleep 778'):
                break
        seen = len(alive('sleep 778'))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        box.close()
        return seen
    ck('跑到一半被取消 → 里面的进程全停掉', asyncio.run(cancelled()) and not alive('sleep 77'), alive('sleep 77'))
    ck('工作目录都删了', left() == [], left())
    jail.Jail()
    jail.clear()
    ck('  上次没来得及删的, 加载时清掉; 别的临时文件不碰', left() == [] and os.path.isfile(here + '/tmp/x'), os.listdir(here + '/tmp'))

    async def selfcheck():
        box = jail.Jail()
        try:
            return await box.check([_env.SANDBOX])
        finally:
            box.close()
    ck('没有隔离 → 自检不通过', asyncio.run(selfcheck()))

    engine = os.environ.get('LGTBOT_ENGINE', '')
    if not os.path.isfile(os.path.join(engine, 'games', 'quixo', 'mygame.cc')):
        ck.skip('真引擎真游戏从头跑到尾', '没设 LGTBOT_ENGINE')
        return
    print('\n[8] 真引擎、真游戏')
    jail.unavailable, jail.Jail.check = (lambda: ''), (lambda self, hidden: asyncio.sleep(0, ''))
    out, root = os.path.join(store.TRIALS_DIR, 'r1'), os.path.join(engine, 'games', 'quixo')
    files = {os.path.relpath(os.path.join(d, f), root): os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs}

    async def whole():
        built = await sandbox.build(files, 'quixo', engine, out + '/lib')
        ck('沙箱把游戏库留下来了', built['status'] == 'success' and os.path.isfile(out + '/lib/libgame.so'), built)
        return await trial.run(out, files, 'quixo', engine)
    done = asyncio.run(whole())
    res = trial.result({'id': 'r1'})
    ck('驱动编得过, 打得完', done['status'] == 'done' and done['finished'] > 20 and '对局未完成' not in done['bad'], done)
    ck('  消息、图、一局的文字记录都有', res['messages'] > 100 and res['images'] > 50 and '== 对局结束' in res['sample'] and '› 小满' in res['sample'], res['sample'][:300])
    ck('  真人的指令没有整片失败: 大多数局都打完了', done['finished'] > done['played'] * 0.8, done)
    if trial._renderer(engine):
        ck('  挑出来的图都画出来了', len(res['shots']) >= 2 and res['undrawn'] == 0 and res['cover'] > 0.9, (res['shots'], res['undrawn'], res['cover']))
        ck('  规则图排第一', res['shots'][0]['who'] == '规则' and all(trial.image({'id': 'r1'}, s['file']) for s in res['shots']), res['shots'])
    else:
        ck('  没有出图程序 → 说清楚, 别的照给', not res['shots'] and any('markdown2image' in n for n in res['notes']), res['notes'])
    ck('  用完的游戏库删了, 工作目录也删了', not os.path.exists(out + '/lib') and left() == [], (os.listdir(out), left()))


if sys.argv[1:] == ['linux']:
    linux()
    ck.done()


# ==================== 流程 ====================

rig = _env.Rig()
store, config, pending, trial = rig.store, rig.config, rig.pending, rig.trial
jail, webapi = _env.boot('jail', 'webapi')

print('\n[1] 进了暂存区再试跑, 什么都不拦')
rec, sent = rig.upload('tr.zip', rig.game('tr'))
ck('沙箱编过了 → 试跑一次, 结果记下来', rig.trialed == ['tr'] and rec['stage'] == 'staged' and rec['trial'] == rig.TRIAL_OK, rec)
ck('  先告诉上传者进了暂存区, 不等试跑', rig.log[-3:] == ['test', 'tell', 'trial'], rig.log)
ck('  结果只进留档, 不进群', len(sent) == 2 and '试跑' not in ''.join(sent) and '完成 80 局' in store.get_review_text(rec['id']), sent)
rig.trials[:] = [{**rig.TRIAL_OK, 'bad': ['崩溃', '回显']}]
bad, sent = rig.upload('tb.zip', rig.game('tb'))
ck('跑出问题 → 照样等复审, 群里不说', bad['stage'] == 'staged' and bad['trial']['bad'] == ['崩溃', '回显'] and len(sent) == 2, sent)
ck('  照样能通过', '复审通过' in rig.approve(bad)[0] and rig.now(bad)['trial']['bad'])
for res in ({'status': 'skipped', 'why': '机器人未以 root 身份运行'}, {'status': 'error', 'why': '试跑驱动编译失败'}, RuntimeError('没想到的')):
    rig.trials[:] = [res]
    r, sent = rig.upload(f'te{len(rig.trialed)}.zip', rig.game(f'te{len(rig.trialed)}'))
    ck(f'没跑成 ({getattr(res, "args", None) or res["why"]}) → 原因给面板看, 不影响复审', r['stage'] == 'staged' and r['trial']['status'] != 'done' and r['trial']['why']
       and len(sent) == 2, (r['trial'], sent))
    rig.deny(r)
n = len(rig.trialed)
rig.tests[:] = [rig.TEST_BAD]
r1, _ = rig.upload('tc.zip', rig.game('tc'))
rig.tests[:] = [{**rig.TEST_OK, 'status': 'error', 'error': '超时'}]
r2, _ = rig.upload('td.zip', rig.game('td'))
rig.builds[:] = [rig.BUILD_BAD]
r3, _ = rig.upload('tf.zip', rig.game('tf'), force=True, user='boss')
ck('没编过的、没编成的、强制上传的 → 不试跑', len(rig.trialed) == n and not any(r.get('trial') for r in (r1, r2, r3)) and r3['stage'] == 'staged', (r2, r3))
config.update({'trial_enabled': False})
r, _ = rig.upload('toff.zip', rig.game('toff'))
ck('关了试跑 → 不跑, 也不留游戏库', len(rig.trialed) == n and 'trial' not in r and not os.path.exists(store.trial_dir(r)), r)
config.update({'trial_enabled': True})


def during(name, act):
    """试跑到一半时做 ``act(记录)``, 返回最后的记录。"""
    out = []

    async def slow(*a):
        rec = store.list_records(1)[0]
        act(rec)
        out.append(rec['id'])
        return {**rig.TRIAL_OK, 'bad': ['死循环']}
    real, trial.run = trial.run, slow
    rig.upload(f'{name}.zip', rig.game(name))
    trial.run = real
    return store.get_record(out[0])


now = during('mid1', lambda r: pending.approve({r['id']}))
ck('试跑到一半点了通过 → 跑完就上线, 通过没被盖掉', now['stage'] == 'deployed' and now['trial']['bad'] == ['死循环'], now)
now = during('mid2', lambda r: pending.deny(r['id'], '不行'))
ck('试跑到一半点了拒绝 → 还是拒绝', now['stage'] == 'denied' and now['reason'] == '不行', now)

print('\n[2] 打断、重试、排队')
n = len(rig.tested)
rec, _ = rig.upload('it.zip', rig.game('it'), stop_at='trial')
ck('试跑到一半插件被卸载 → 还在等复审, 等着接着跑', rec['stage'] == 'staged' and rec['trial'] == {'status': 'waiting', 'tries': 1}, rec['trial'])
rig.run(rig.resume())
ck('  重新加载 → 接着跑, 不用再编一遍', rig.now(rec)['trial'] == rig.TRIAL_OK and len(rig.tested) == n + 1, rig.now(rec)['trial'])
rec, _ = rig.upload('it2.zip', rig.game('it2'), stop_at='trial')
rig.run(rig.resume(), stop_at='trial')
n = len(rig.trialed)
rig.run(rig.resume())
ck('连着两次都被打断 → 不再自动试 (可能就是它把机器人弄挂的)', '连续两次' in rig.now(rec)['trial']['why'] and len(rig.trialed) == n, rig.now(rec)['trial'])


def click(fn, *args):
    out = []

    async def go():
        out.append(fn(*args))
    rig.run(go())
    return out[0]


store._remove(os.path.join(store.trial_dir(rec), 'lib'))
n = len(rig.tested)
ck('点「重新试跑」→ 再跑一遍; 游戏库没了就先重新编', click(pending.retry_trial, rec['id']) == '' and rig.now(rec)['trial'] == rig.TRIAL_OK
   and len(rig.tested) == n + 1, rig.now(rec)['trial'])
store._remove(os.path.join(store.trial_dir(rec), 'lib'))
rig.tests[:] = [rig.TEST_BAD]
click(pending.retry_trial, rec['id'])
ck('  重新编的时候没编过 → 说清楚, 还在等复审', '沙箱编译未成功' in rig.now(rec)['trial']['why'] and rig.now(rec)['stage'] == 'staged', rig.now(rec))
ck('  已经不在暂存区的不能重新试跑', '已不在' in click(pending.retry_trial, now['id']) and '已不在' in click(pending.retry_trial, '没有这个'))
real, store.list_records = store.list_records, lambda limit=0: [
    {'id': '4', 'stage': 'testing'}, {'id': '3', 'stage': 'queued', 'queued_at': 1}, {'id': '2', 'stage': 'staged', 'trial': {'status': 'done'}},
    {'id': '1', 'stage': 'staged', 'trial': {'status': 'waiting'}}]
order = []
while True:
    job = pending._next()
    if not job:
        break
    order.append((job[0].__name__, job[1]['id']))
    keep = [r for r in store.list_records() if r['id'] != job[1]['id']]
    store.list_records = lambda limit=0, keep=keep: keep
store.list_records = real
ck('先上线, 再编译测试, 最后试跑', order == [('_go_live', '3'), ('_test', '4'), ('_trial', '1')], order)
rec, _ = rig.upload('lib.zip', rig.game('lib'))
had = os.path.isfile(os.path.join(store.trial_dir(rec), 'lib', 'libgame.so'))
rig.deny(rec)
ck('离开暂存区 → 没用上的游戏库删掉', had and not os.path.exists(os.path.join(store.trial_dir(rec), 'lib')))

print('\n[3] 自检: 认得出隔离没生效')
GOOD = {'status': 'Uid:\t65534\t65534\t65534\t65534\nNoNewPrivs:\t1\nSeccomp:\t2\n', 'net': 'net:[4026532999]\n', 'seen': '', 'writable': ''}
OURS = 'net:[4026531840]'
ck('都生效 → 通过', jail._judge(GOOD, OURS) == '', jail._judge(GOOD, OURS))
for why, change, want in (
        ('还是 root', {'status': GOOD['status'].replace('65534', '0', 1)}, 'root'),
        ('能提权', {'status': GOOD['status'].replace('NoNewPrivs:\t1', 'NoNewPrivs:\t0')}, '提权'),
        ('没有系统调用过滤', {'status': GOOD['status'].replace('Seccomp:\t2', 'Seccomp:\t0')}, '系统调用'),
        ('和机器人用同一个网络', {'net': OURS + '\n'}, '网络未断开'), ('网络没读到', {'net': ''}, '网络未断开'),
        ('看得到机器人的文件', {'seen': '/home/x/data\n'}, '/home/x/data'), ('写得进去', {'writable': '/usr\n'}, '/usr'), ('什么都没交回来', {'status': ''}, '未返回结果')):
    got = jail._judge({**GOOD, **change}, OURS)
    ck(f'{why} → 不跑', want in got, got)
if os.name != 'posix':
    ck('Windows 上 → 说开不了, 不出错', '不由 systemd 管理' in jail.unavailable())
    got = asyncio.run(trial.probe(rig.engine))
    ck('  面板上的检查也这么说', got == [[False, jail.unavailable()]], got)

print('\n[4] 里面交回来的不可信')
LINK, FIFO, DEV = _Kind(tarfile.SYMTYPE), _Kind(tarfile.FIFOTYPE), _Kind(tarfile.CHRTYPE)
got = jail._untar(tarball(('./a/b.txt', b'1'), ('link', LINK), ('fifo', FIFO), ('dev', DEV), ('../../x', b'2'), ('/abs', b'3')))
ck('只取普通文件; 名字只当名字, 不拿去开文件', got == {'a/b.txt': b'1', '../../x': b'2', '/abs': b'3'}, got)
whole = tarball(('a', b'x' * 2000), ('b', b'y' * 2000))
ck('半路断掉 → 前面的还拿得到', jail._untar(whole[:3000]) == {'a': b'x' * 2000}, {k: len(v) for k, v in jail._untar(whole[:3000]).items()})
ck('不是 tar、压缩过的 → 当什么都没有', jail._untar(b'garbage' * 200) == {} and jail._untar(__import__('gzip').compress(whole)) == {})
real = jail._OUT_MAX, jail._FILES_MAX
jail._OUT_MAX, jail._FILES_MAX = 5000, 3
ck('太大、太多 → 到上限为止', len(jail._untar(tarball(*((str(i), b'z' * 2000) for i in range(9))))) == 2
   and len(jail._untar(tarball(*((str(i), b'') for i in range(9))))) == 3)
jail._OUT_MAX, jail._FILES_MAX = real

JOBS = trial._jobs()
ck('跑法的目录名不重复, 参数里没有空的', len({j[0] for j in JOBS}) == len(JOBS) and all(j[1] and j[3] for j in JOBS))


def output(events=None, **files):
    """拼一份驱动交回来的东西, ``events`` = {跑法: 一行行事件}。"""
    got = {'exit.tsv': '\n'.join(f'{j[0]}\t0' for j in JOBS), 'info/events.tsv': 'total\t5\t1\t0\t'}
    got.update({**{f'{k}/events.tsv': v for k, v in (events or {}).items()}, **files})
    return {k: v if isinstance(v, bytes) else v.encode() for k, v in got.items()}


def digest(events=None, **files):
    return trial._digest(output(events, **files), JOBS)[0]


WON = 'match\t1\ntotal\t100\t20\t3\t出牌'
for bad in ('total\t一百\t2\t3\t4', 'match\nmatch\t\ntotal\t1', 'problem\t乱写\t\t', 'image\tx\t群\t-5\t', '\t\t\t', 'echo\t龘'):
    try:
        digest({'random-2': bad})
        how = ''
    except ValueError:
        how = 'ValueError'
    except Exception as e:  # noqa: BLE001
        how = repr(e)
    ck(f'乱写的记录 {bad[:20]!r} → 不出意外 (最多是 ValueError, 会算没跑成)', how in ('', 'ValueError'), how)

print('\n[5] 整理')
r = digest({'random-2': WON + '\nmatch\t0', 'computer-2': 'match\t1\ntotal\t9\t9\t99\t出牌'})
ck('局数、消息、图都加起来', (r['played'], r['finished'], r['messages'], r['images']) == (3, 2, 114, 30), r)
ck('  没问题 → 一个标签都没有', r['bad'] == r['problems'] == r['notes'] == [], r)
r = digest({'random-2': WON, 'variants': 'problem\tcrash\t非法内存访问\t出牌 3\nvariants\t9\t30',
            'random-3': 'problem\tcrash\t非法内存访问\t出牌 4\nproblem\tloop\t已连续发送 4000 条消息且仍未停止\t结束'})
ck('崩溃、死循环标出来, 带最后一条指令和是哪种跑法; 一样的只说一次', r['bad'] == ['崩溃', '死循环'] and len(r['problems']) == 2
   and '「出牌 3」, 各种模式' in r['problems'][0] and '4000 条' in r['problems'][1], r['problems'])
ck('  预设没试完 → 说一句', any('共 30 种' in n and '前 9 种' in n for n in r['notes']), r['notes'])
r = digest({j[0]: 'problem\tload\tundefined symbol: _Z3foov' for j in JOBS})
ck('游戏库加载不了 → 说清楚, 不再说没打完', r['bad'] == ['游戏无法加载'] and 'undefined symbol' in r['problems'][0], r)
r = digest({'random-2': 'match\t0\ntotal\t1\t1\t1\tx'})
ck('一局都没打完', r['bad'] == ['对局未完成'], r['bad'])
codes = {**{j[0]: '0' for j in JOBS}, 'random-2': '124', 'random-3': '137', 'random-4': '139', 'leave-6': 'late'}
r = digest({'computer-2': WON}, **{'exit.tsv': '\n'.join(f'{k}\t{v}' for k, v in codes.items())})
ck('超时被掐的、没留下原因就没了的、没来得及跑的分得清', r['bad'] == ['崩溃', '运行超限'] and '4 人对局' in r['problems'][0] and '2 人对局、3 人对局' in r['problems'][1]
   and '6 人对局, 中途有玩家退出' in r['notes'][0], (r['problems'], r['notes']))
r = digest({'mixed-2': 'match\t1\ntotal\t9\t9\t27\t超时'})
ck('真人一个动作连发太多群消息 → 提一句; 全是电脑的不算', '最多触发 27 条' in r['notes'][0] and not digest({'computer-3': 'match\t1\ntotal\t9\t9\t99\tx'})['notes'], r['notes'])
r = digest({'random-2': WON, 'probe-2': 'echo\t龘\t出牌 龘龘\t群\tcolor:red">没有 <b>龘龘</b> 这张牌 12<td sty\necho\t龘\t出牌 龘\t群\t没有 <b>龘龘</b> 这张牌 7\n'
            'echo\tZqx9\t名字 Zqx9\t私 小满\ta < b Zqx9 > c'})
ck('回显 → 标出来, 去掉网页标签, 只差数字的算一处', r['bad'] == ['回显'] and [(e['who'], e['text']) for e in r['echo']]
   == [('群聊', '没有 龘龘 这张牌 12'), ('私信', 'a < b Zqx9 > c')] and r['echo'][0]['label'] == '2 人对局, 含回显探针', r['echo'])
r = digest({'random-2': WON}, **{'info/said.txt': '黑桃 A 最大\n小王子出场\n这局 21点', 'random-2/said.txt': '♠A 和 ♥K\n黑桃 K\nJoker 出现了'})
hits = {k: [w for w, _ in v] for k, v in r['words']}
ck('查词: 命中的词带着是哪一句, 同一个词只列一次', hits == {'扑克、麻将花色符号': ['♠', '♥'], '扑克、麻将用语': ['黑桃', '21点', 'joker']}, r['words'])
LOG = '== 开局: 真人 2, 电脑 0\n› 小满 群: 出牌\n[群] 没打完的\n== 开局: 真人 2, 电脑 0\n› 阿树 群: 出牌\n[群] 打完的这局\n== 对局结束, 得分 小满:1\n'
r = digest({'random-2': WON}, **{'random-2/log.txt': LOG, 'computer-2/log.txt': LOG.replace('打完的这局', '电脑的')})
ck('文字记录: 挑打完了的那一局, 有真人的优先', r['sample'].startswith('== 开局') and '打完的这局' in r['sample'] and '没打完的' not in r['sample'], r['sample'])
long = '== 开局: 真人 1, 电脑 1\n' + ''.join(f'[群] 第 {i} 句\n' for i in range(900)) + '== 对局结束, 得分\n'
r = digest({'random-2': WON}, **{'random-2/log.txt': long})
ck('  太长 → 头尾都留, 中间略过', r['sample'].count('\n') < 400 and '第 5 句' in r['sample'] and '第 899 句\n== 对局结束' in r['sample'] and '中间省略' in r['sample'],
   r['sample'].count('\n'))
try:
    trial._digest(output(**{'exit.tsv': 'info\t126'}), JOBS)
    how = ''
except jail.JailError as e:
    how = str(e)
ck('驱动根本没跑起来 → 算没跑成', '退出码 126' in how, how)

HTML = {'1': '<b>规则</b>', '2': '<td>开局</td><img src="file:////box/resource/a.png">', '3': '<td>开局</td>', '4': '<td>终局 5 分</td>', '5': '<td>终局 7 分</td>',
        '6': '<img src="file:////box/avatar/3.svg"><td>开局</td>', '7': '<td>帮助里才有</td>'}
rows = ['image\t1\t规则\t600\t', 'image\t7\t帮助\t600\t']
pages = {f'random-2/html/{k}.html': v for k, v in HTML.items() if k not in '17'}
pages.update({f'info/html/{k}.html': HTML[k] for k in '17'})
got = output({'info': '\n'.join(rows) + '\ntotal\t1\t2\t0\t', 'random-2': WON + '\nimage\t3\t群\t600\t\nimage\t2\t群\t700\t\nimage\t4\t回群\t600\t预设 快速\n'
              'image\t5\t私\t600\t\nimage\t6\t群\t600\t\nimage\t9\t群\t600\t\n'}, **pages)
res, html = trial._digest(got, JOBS)
ck('挑图: 规则排第一, 之后每张都带来新东西, 重复的 (头像、数字不同也算重复) 不要', html == [HTML['1'], HTML['2'], HTML['4']], html)
ck('  说明写清发到哪、哪种跑法或预设', [(s['who'], s['scene']) for s in res['shots'][:3]] == [('规则', ''), ('群聊', '2 人对局'), ('群聊回复', '预设 快速')]
   and res['shots'][1]['width'] == 700, res['shots'])
ck('  看全了多少算得对', 0.9 < res['cover'] < 1, res['cover'])
many = {f'random-2/html/{i}.html': f'<p>第 {"甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉"[i]} 种界面</p>' for i in range(20)}
res, _ = trial._digest(output({'random-2': WON + ''.join(f'\nimage\t{i}\t群\t600\t' for i in range(20))}, **many), JOBS)
ck('  再多也只挑十几张', len(res['shots']) == trial._SHOTS and 0.5 < res['cover'] < 0.7, (len(res['shots']), res['cover']))

print('\n[6] 存下来、给后台看')
rec, _ = rig.upload('sv.zip', rig.game('sv'))
folder = store.trial_dir(rec)
_env.write(folder, {'09.png': PNG + b'old', 'lib/libgame.so': 'x'})
trial._save(folder, {'shots': [{'who': '规则', 'scene': '', 'width': 600}, {'who': '群聊', 'scene': 'a', 'width': 600}, {'who': '私信', 'scene': 'b', 'width': 600}]},
            {0: PNG + b'0', 2: PNG + b'2'})
res = trial.result(rec)
ck('一张图一个文件; 没画出来的不列, 说有几张', sorted(os.listdir(folder)) == ['01.png', '03.png', 'result.json'] and res['undrawn'] == 1
   and [s['file'] for s in res['shots']] == ['01.png', '03.png'], (os.listdir(folder), res))
try:
    from PIL import Image
    buf = io.BytesIO()
    img = Image.new('RGB', (400, 400))
    img.putdata([((x * 7) % 256, (y * 5) % 256, 90) for y in range(400) for x in range(400)])
    img.save(buf, 'PNG', compress_level=0)
    small = trial._shrink(buf.getvalue())
    ck('图会压小', len(small) < len(buf.getvalue()) / 3 and Image.open(io.BytesIO(small)).size == (400, 400), (len(small), len(buf.getvalue())))
except ImportError:
    ck.skip('图会压小', '没装 Pillow')
ck('  压不了的原样存', trial._shrink(PNG + b'broken') == PNG + b'broken')


def call(fn, query=None, **body):
    async def body_json():
        return body
    return click_async(fn(types.SimpleNamespace(query=query or {}, json=body_json)))


def click_async(coro):
    out = []

    async def go():
        out.append(await coro)
    rig.run(go())
    return out[0]


got = json.loads(call(webapi._get_trial, {'id': rec['id']}).body)
ck('接口: 摘要和结果一起给', got['success'] and got['trial']['status'] == 'done' and len(got['result']['shots']) == 2, got)
image = lambda name, rid=rec['id']: call(webapi._get_trial_image, {'id': rid, 'file': name})
ck('  图取得到', getattr(image('03.png'), '_path', None) and open(image('03.png')._path, 'rb').read() == PNG + b'2')
for name in ('02.png', 'result.json', '../../records.jsonl', '..\\03.png', '/etc/passwd', '003.png', ''):
    ck(f'  {name!r} → 不给', image(name).status == 404)
ck('  记录号不对 → 不给', image('03.png', '没有').status == 404 and not json.loads(call(webapi._get_trial, {'id': '没有'}).body)['success'])
rig.approve(rec)
ck('上线之后还看得到', json.loads(call(webapi._get_trial, {'id': rec['id']}).body)['result']['shots'] and image('01.png').status == 200)
got = json.loads(call(webapi._retry_trial, id=rec['id']).body)
ck('  但不能再重新试跑', not got['success'] and 'items' in got, got)
unit = next(e for e in store.list_entries()['entries'] if e['path'] == f'trials/{rec["id"]}')
ck('「数据文件」页按整夹列、整夹删', unit['kind'] == 'trial' and unit['count'] == 3 and store.delete_entry(unit['path']) == '' and not os.path.exists(folder), unit)
ck('  删了之后 → 说结果没了, 不出错', json.loads(call(webapi._get_trial, {'id': rec['id']}).body)['result'] == {})
rec, _ = rig.upload('gone.zip', rig.game('gone'))
_env.write(store.trial_dir(rec), {'01.png': PNG})
rig.deny(rec)
ck('删记录 → 试跑结果一起删', store.delete_record(rec['id'])['ok'] and not os.path.exists(store.trial_dir(rec)))
for rid in ('20200101-000000-dead', '20991231-000000-beef'):
    _env.write(os.path.join(store.TRIALS_DIR, rid), {'01.png': PNG})
store.prune_files(set())
ck('过了 90 天的清掉, 没过的留着', not os.path.exists(os.path.join(store.TRIALS_DIR, '20200101-000000-dead'))
   and os.path.exists(os.path.join(store.TRIALS_DIR, '20991231-000000-beef')))

if os.name == 'posix':
    linux()
else:
    here = os.path.abspath(__file__)
    env = dict(os.environ, LGTBOT_TEST_ENV_ROOT=_env.FRAMEWORK_ROOT, PYTHONIOENCODING='utf-8', PYTHONDONTWRITEBYTECODE='1',
               WSLENV='LGTBOT_TEST_ENV_ROOT/p:LGTBOT_ENGINE/p:PYTHONIOENCODING:PYTHONDONTWRITEBYTECODE')
    try:
        r = subprocess.run(['wsl.exe', '-d', 'Ubuntu', '--', 'python3', f'/mnt/{here[0].lower()}{here[2:]}'.replace('\\', '/'), 'linux'],
                           env=env, capture_output=True, timeout=250)
        out = r.stdout.decode('utf-8', 'replace')
    except OSError as e:
        out, r = '', e
    lines = out.splitlines()
    if not any(x.startswith(('  PASS  ', '  FAIL  ')) for x in lines):
        ck.skip('脚本真的跑得起来、停得下来', f'WSL 里跑不起来: {out[-300:]}{getattr(r, "stderr", r)!r:.300}')
    for x in lines:
        if x.startswith(('  PASS  ', '  FAIL  ')):
            ck(x[8:], x.startswith('  PASS'))
        elif x.startswith(('[', '  SKIP')):
            print('\n' + x if x.startswith('[') else x)
    if getattr(r, 'returncode', 0) and not ck.fail:
        ck('WSL 里那一段跑完了', False, r.stderr.decode('utf-8', 'replace')[-800:])

ck.done()
