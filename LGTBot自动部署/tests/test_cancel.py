# -*- coding: utf-8 -*-
"""中途被打断 (1.18.1, 2.0.0 重写): 插件热重载、机器人重启、进程直接没了。

  · 还在初审 → 记成已取消, 群里请他重新上传; 进程直接没了的, 下次加载时补上;
  · 进了暂存区的 → 不丢, 下次加载接着做 (编译测试重来一遍, 排队的接着上线);
  · 上线做到一半 → 不管断在哪一步, 下次加载先恢复原状再从头来; 就算这回没编过, 放回去的也得是原来的旧版本。
「进程直接没了」用一个谁都不接的异常来模拟: 从那一行起后面的代码一句都不执行, 文件和记录停在当时的样子。
"""
import asyncio
import os
import shutil
import threading

import _env

rig = _env.Rig()
store, deploy, pending, flow, tasks = rig.store, rig.deploy, rig.pending, rig.flow, rig.tasks
ck = _env.Checker()


class Crash(BaseException):
    pass


def start():
    """插件重新加载之后, 接着把活干完; 返回这期间群里的消息。"""
    n = len(rig.sent)
    rig.run(rig.resume())
    return rig.sent[n:]


def count(rec):
    return sum(1 for r in store.list_records() if r['id'] == rec['id'])


print('\n[1] 初审到一半')
rec, sent = rig.upload('rv.zip', rig.game('rv'), stop_at='review')
ck('热重载 → 记成已取消, 什么都没留下', rec['stage'] == 'cancelled' and count(rec) == 1 and not os.listdir(store.STAGING_DIR)
   and not _env.read(store.pending_dir(rec)), rec)
ck('  群里请他重新上传, @ 上传者, 不报文件名', '处理被中断' in sent[-1] and '<@u1> 请稍后重新上传' in sent[-1] and 'rv' not in sent[-1], sent)
ck('  「正在处理上传」的标记放开了', tasks.uploading is False)
ck('  重新加载不再说一遍', start() == [] and rig.now(rec)['stage'] == 'cancelled')
rec2, _ = rig.upload('rv.zip', rig.game('rv'))
ck('  原样重传照常处理', rec2['stage'] == 'staged', rec2['stage'])

rig.reviews[:] = [Crash()]
rig.data = b''
try:
    rec, sent = rig.upload('gone.zip', rig.game('gone'))
except Crash:
    rec = store.list_records(1)[0]
ck('审核时进程直接没了 → 记录停在「正在处理」', rec['stage'] == 'received', rec['stage'])
tasks.uploading = False                 # 新进程里自然是放开的
sent = start()
ck('  下次加载 → 补记成已取消, 群里说一声', rig.now(rec)['stage'] == 'cancelled' and count(rec) == 1
   and len(sent) == 1 and '请稍后重新上传' in sent[0], (rig.now(rec)['stage'], sent))

print('\n[2] 编译测试到一半')
rig.tested.clear()
rec, sent = rig.upload('ts.zip', rig.game('ts'), stop_at='test')
ck('热重载 → 不取消, 还在等编译测试', rig.now(rec)['stage'] == 'testing' and len(sent) == 1, (rig.now(rec)['stage'], sent))
sent = start()
ck('  重新加载 → 从头再测, 照常进暂存区', rig.now(rec)['stage'] == 'staged' and len(rig.tested) == 2 and len(sent) == 1
   and sent[0].startswith('✅ 初审和编译测试通过'), (rig.now(rec)['stage'], sent))

print('\n[3] 上线到一半: 热重载')
OLD = {'mygame.cc': '旧版本', 'rule.md': '旧规则', 'res/a.txt': '旧资源'}


def click(*recs):
    async def go():
        pending.approve({r['id'] for r in recs})
    return go()


for name, build, why in (('up1', rig.BUILD_OK, '这回编过了'), ('up2', rig.BUILD_BAD, '这回没编过')):
    rig.put_live(name, OLD)
    rec, _ = rig.upload(f'{name}.zip', rig.game(name, 'v2'))
    n = len(rig.sent)
    rig.run(click(rec), stop_at='compile')
    now = rig.now(rec)
    ck('正式编译时重载 → 还在排队, 记着怎么撤回', now['stage'] == 'queued' and now['undo']['had'] and rig.sent[n:] == [], now)
    rig.builds[:] = [build]
    start()
    now = rig.now(rec)
    if build is rig.BUILD_OK:
        ck(f'  重新加载, {why} → 上线, 备份里是真正的旧版本', now['stage'] == 'deployed' and 'v2' in rig.live(name)['mygame.cc']
           and _env.read(os.path.join(store.DATA_DIR, now['backup'])) == OLD and 'undo' not in now, now)
        ck('  不会当成新游戏', not now['is_new'] and rig.built[-1][1] is False)
    else:
        ck(f'  重新加载, {why} → 放回真正的旧版本', now['stage'] == 'staged' and rig.live(name) == OLD and 'undo' not in now, rig.live(name))

print('\n[4] 上线到一半: 进程断在每一步')
real = {'move': shutil.move, 'copytree': shutil.copytree, 'copyfile': shutil.copyfile, 'title': pending.title,
        'build': rig.compile.request_compile}


def boom(*a, **k):
    raise Crash()


def half_tree(src, dst, *a, **k):
    os.makedirs(dst)
    real['copyfile'](os.path.join(src, 'mygame.cc'), os.path.join(dst, 'mygame.cc'))
    raise Crash()


def moved_then(src, dst, *a, **k):
    real['move'](src, dst)
    raise Crash()


def half_file(src, dst, *a, **k):
    with open(dst, 'w') as f:
        f.write('半')
    raise Crash()


async def build_gone(*a, **k):
    raise Crash()

STEPS = [('记下怎么撤回之后、动文件之前', 'move', boom), ('旧的挪走了、新的还没放', 'move', moved_then),
         ('新的只放了一半', 'copytree', half_tree), ('正在正式编译', 'build', build_gone),
         ('编过了、还没记成已上线', 'title', boom)]
n = 0
for kind in ('整包更新', '新游戏', '单文件'):
    for why, what, fake in STEPS:
        if kind == '单文件' and what == 'copytree':
            what, fake = 'copyfile', half_file
        if kind == '新游戏' and what == 'move':
            continue                            # 没有旧的可挪
        for build in (rig.BUILD_OK, rig.BUILD_BAD):
            n += 1
            name, new = f'c{n}', {**OLD, 'mygame.cc': '新版本'}
            if kind != '新游戏':
                rig.put_live(name, OLD)
            rec, _ = (rig.upload('mygame.cc', '新版本'.encode() + b' ' * n, folder=name) if kind == '单文件'
                      else rig.upload(f'{name}.zip', {f'{name}/{k}': v for k, v in {**new, 'n.txt': str(n)}.items()}))
            holder = {'title': pending, 'build': rig.compile}.get(what, shutil)
            attr = {'build': 'request_compile'}.get(what, what)
            setattr(holder, attr, fake)
            try:
                rig.run(click(rec))
            finally:
                setattr(holder, attr, real[what])
            stuck = rig.now(rec)['stage']
            rig.builds[:] = [build]
            start()
            now, live = rig.now(rec), rig.live(name)
            left = [x for x in os.listdir(store.BACKUPS_DIR) if x.startswith(f'{name}.')]
            if build is rig.BUILD_OK:
                good = (now['stage'] == 'deployed' and live['mygame.cc'].startswith('新版本') and now['is_new'] == (kind == '新游戏')
                        and len(left) == (kind != '新游戏')
                        and (kind == '新游戏' or _env.read(os.path.join(store.BACKUPS_DIR, left[0]))['mygame.cc'] == '旧版本'))
            else:
                good = now['stage'] == 'staged' and live == ({} if kind == '新游戏' else OLD) and not left
            ck(f'{kind}, {why} → 重来{"编过了" if build is rig.BUILD_OK else "没编过"}, 正式目录与备份都对',
               stuck == 'queued' and good and 'undo' not in now, (stuck, now['stage'], live, left))

print('\n[5] 挪文件挪到一半被取消: 先挪完')
gate, inside = threading.Event(), threading.Event()


def slow_copy(src, dst, *a, **k):
    inside.set()
    gate.wait(10)
    return real['copytree'](src, dst, *a, **k)


async def unload():
    asyncio.get_running_loop().call_later(0.2, gate.set)
    await tasks.stop()


async def approve_and_unload():
    pending.approve({rec['id']})
    await asyncio.to_thread(inside.wait, 10)
    await unload()

rec, _ = rig.upload('slow.zip', rig.game('slow'))
shutil.copytree = slow_copy
try:
    rig.run(approve_and_unload())
finally:
    shutil.copytree = real['copytree']
ck('放完了才走, 没有半截目录', sorted(rig.live('slow')) == ['mygame.cc', 'rule.md'] and rig.now(rec)['stage'] == 'queued', rig.live('slow'))
start()
ck('  重新加载 → 照常上线, 仍算新游戏', rig.now(rec)['stage'] == 'deployed' and rig.now(rec)['is_new'])

print('\n[6] 排着队的一个都不丢, 做完了仍只请求一次重启')
a, _ = rig.upload('qa.zip', rig.game('qa'))
b, _ = rig.upload('qb.zip', rig.game('qb'))
rig.reasons.clear()
rig.run(click(a, b), stop_at='compile')
ck('第一个正编着就重载', [rig.now(x)['stage'] for x in (a, b)] == ['queued', 'queued'] and not rig.reasons)
start()
ck('  重新加载 → 都上线, 请求一次', [rig.now(x)['stage'] for x in (a, b)] == ['deployed', 'deployed'] and len(rig.reasons) == 1
   and '《qa的名字》《qb的名字》' in rig.reasons[0], rig.reasons)
c, _ = rig.upload('qc.zip', rig.game('qc'))
rig.reasons.clear()
rig.run(click(c), stop_at='restart')
ck('请求重启那一下断了 → 游戏已经上线', rig.now(c)['stage'] == 'deployed' and not rig.now(c)['restart'])
start()
ck('  重新加载 → 补上请求', len(rig.reasons) == 2 and rig.now(c)['restart']['ok'], rig.reasons)

print('\n[7] 有人的上传正在审核 → 等它审完再请求重启')
d, _ = rig.upload('qd.zip', rig.game('qd'))
rig.log.clear()
real_review, gate2 = rig.review.review, []


async def slow_review(pkg, meta, cfg):
    gate2.append(asyncio.Event())
    await gate2[0].wait()
    return await real_review(pkg, meta, cfg)


async def together():
    up = asyncio.ensure_future(rig.go('qe.zip', rig.game('qe')))
    while not gate2:
        await asyncio.sleep(0)
    pending.approve({d['id']})
    for _ in range(200):
        await asyncio.sleep(0.005)
        if rig.now(d)['stage'] == 'deployed':
            break
    await asyncio.sleep(0.05)
    rig.log.append('restart 之前' if 'restart' not in rig.log else '已经请求了')
    gate2[0].set()
    await up

rig.review.review = slow_review
rig.run(together())
rig.review.review = real_review
ck('审核期间不请求', 'restart 之前' in rig.log and rig.log.index('restart 之前') < rig.log.index('restart'), rig.log)
ck('  审完连编译测试和试跑也做完了才请求', rig.log[-4:] == ['test', 'tell', 'trial', 'restart'] and store.list_records(1)[0]['stage'] == 'staged', rig.log)

print('\n[8] 一份出意外不影响后面的')
a, _ = rig.upload('xa.zip', rig.game('xa'))
b, _ = rig.upload('xb.zip', rig.game('xb'))
real_prepare = deploy.prepare
deploy.prepare = lambda content, game, *x: (_ for _ in ()).throw(ValueError('没想到的错')) if game == 'xa' else real_prepare(content, game, *x)
rig.run(click(a, b))
deploy.prepare = real_prepare
ck('出意外的退回暂存区并写明, 后面的照常上线', rig.now(a)['stage'] == 'staged' and '没想到的错' in rig.now(a)['note']
   and rig.now(b)['stage'] == 'deployed', (rig.now(a), rig.now(b)['stage']))
rig.put_live('xc', OLD)
c, _ = rig.upload('xc.zip', rig.game('xc'))


async def odd(*a, **k):
    raise ValueError('编译接口那边没想到的错')

rig.compile.request_compile = odd
rig.run(click(c))
rig.compile.request_compile = real['build']
ck('动过文件之后出意外 → 也恢复原状', rig.now(c)['stage'] == 'staged' and rig.live('xc') == OLD and '已恢复原状' in rig.now(c)['note'],
   rig.now(c)['note'])
rig.tests[:] = [ValueError('沙箱没想到的错')]
d, _ = rig.upload('xd.zip', rig.game('xd'))
ck('编译测试出意外 → 照进暂存区让人看', rig.now(d)['stage'] == 'staged' and '沙箱没想到的错' in rig.now(d)['note'], rig.now(d))

ck.done()
