# -*- coding: utf-8 -*-
"""名称检查 (1.20.0) —— 新游戏目录名必须全小写; 压缩包名与包内文件夹名必须一致。

要守住的:
1. deploy.bad_game_name: 只认小写字母、数字、下划线, 不以数字开头, 最长 63
   (目录名就是 LGTBot 编译时的 C++ 命名空间 GAME_MODULE_NAME);
2. flow.handle 只查**新建**的游戏目录: 拦在下载之前、不建记录, force 也拦; 已有目录、单文件
   都不查; 提示不复述名字;
3. 包里唯一的顶层文件夹与压缩包名 (去扩展名) 不同就拒收: stage='name', 不送审、不进暂存区、
   不 @ 开发者, 群里不报两个名字 (明细进记录); 平铺在包根的不受影响; force 也拦;
4. 名称不一致不算对内容下过结论: 改个压缩包名 (字节不变) 重传照常处理。
"""
import asyncio
import io
import os
import tarfile

import _env

rig = _env.Rig()
store, deploy, flow, tasks = rig.store, rig.deploy, rig.flow, rig.tasks
ck = _env.Checker()
P = '违规探针'

print('\n[1] deploy.bad_game_name')
for name in ('mygame', 'my_game', 'game2', '_x', 'a', 'a' * 63, 'mahjong_17_steps'):
    ck(f'合规: {name[:20]}', deploy.bad_game_name(name) == '', deploy.bad_game_name(name))
for name, why in (('MyGame', '有大写'), ('myGame', '混了一个大写'), ('my-game', '连字符'),
                  ('my.game', '点'), ('my game', '空格'), ('2048', '纯数字'), ('9lives', '数字开头'),
                  ('五子棋', '中文'), ('ｍｙｇａｍｅ', '全角字母'), ('game２', '全角数字'), ('', '空'),
                  ('a' * 64, '超过 63 个字符'), ('mygame\n', '带换行')):
    msg = deploy.bad_game_name(name)
    ck(f'不合规: {why}', '必须全部小写' in msg, msg)
ck('  提示不带名字本身', P not in deploy.bad_game_name(P))


def handle(filename, argline='', user='u1', force=False):
    """跑 handle(); 返回 (这次新发的消息, 是否起了后台任务 = 是否去下载)。"""
    flow.quoted.extract_file_ref = lambda e, allow_any=False: {'url': 'u', 'filename': filename, 'source': 'attachment'}
    start = len(rig.sent)
    with _env.no_tasks(tasks) as spawned:
        asyncio.run(flow.handle(rig.event(user), argline, force))
    return rig.sent[start:], bool(spawned)


print('\n[2] /upload 入口: 只查新建的游戏目录')
for fname, why in (('MyGame.zip', '有大写'), ('my-game.tar.gz', '连字符 (复合扩展名)'),
                   ('2048.zip', '数字开头'), (f'{P}.zip', '中文')):
    said, spawned = handle(fname)
    ck(f'新游戏{why} → 拒收, 不下载', not spawned and any('必须全部小写' in m for m in said), said)
    ck('  说明目录名要和压缩包名一致', any('和压缩包名一致' in m for m in said), said)
said, _ = handle(f'{P}.zip')
ck('  不复述名字', said and not any(P in m for m in said), said)
ck('  不建记录', not store.list_records())
said, spawned = handle('MyGame.zip', force=True)
ck('force 也拦', not spawned and any('必须全部小写' in m for m in said), said)
for fname in ('my_game.zip', 'game2.tar.gz', '_x.zip'):
    said, spawned = handle(fname)
    ck(f'合规的新游戏放行: {fname}', spawned, said)

rig.put_live('Legacy-Game', {'mygame.cc': 'v1'})
said, spawned = handle('Legacy-Game.zip')
ck('已有目录 (大写 + 连字符) → 不查, 照常更新', spawned, said)
said, spawned = handle('rule.md', argline='Legacy-Game')
ck('单文件写进已有目录 → 不查', spawned, said)
said, spawned = handle('Legacy-Game.zip', user='u2')
ck('  已有目录照样走绑定校验', not spawned and any('权限不足' in m for m in said), said)


def mktgz(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tf:
        for name, text in files.items():
            raw = text.encode('utf-8')
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def files(root, ver='v1'):
    pre = f'{root}/' if root else ''
    return {f'{pre}mygame.cc': ver, f'{pre}rule.md': 'rule'}


def content(rec):
    return sorted(_env.read(store.pending_dir(rec)))


print('\n[3] 压缩包名与包内文件夹名不一致 → 拒收')
r, said = rig.upload('nm_a.zip', files('nm_b'))
ck('不一致 → stage=name, 没送审', r['stage'] == 'name' and 'review' not in rig.log, r.get('stage'))
ck('  群里说「名称不一致」', any('名称不一致' in m for m in said), said)
ck('  不复述两个名字', said and not any('nm_a' in m or 'nm_b' in m for m in said), said)
ck('  不 @ 开发者', not any('<@DEV>' in m for m in said), said)
ck('  两个名字进记录明细 (后台可看)', 'nm_a' in r['error'] and 'nm_b' in r['error'], r['error'])
ck('  没进暂存区', not os.listdir(store.PENDING_DIR))
ck('只差大小写也算不一致', rig.upload('nm_c.zip', files('NM_C'))[0]['stage'] == 'name')
ck('tar.gz 一样查', rig.upload('nm_t.tar.gz', mktgz(files('nm_u')))[0]['stage'] == 'name')
ck('force 也拦', rig.upload('nm_f.zip', files('nm_g'), force=True)[0]['stage'] == 'name' and not rig.built)
r, said = rig.upload(f'{P}甲.zip', files(f'{P}乙'))
ck('探针名字 → 一个字都不进群', r['stage'] == 'name' and said and not any(P in m for m in said), said)

print('\n[4] 对得上 / 没套文件夹 → 照常')
for fname, data, why in (('nm_d.zip', files('nm_d'), '同名 → 那一层就是游戏目录'),
                         ('nm_k.tar.gz', mktgz(files('nm_k')), 'tar.gz 同名 (去的是整个复合扩展名)'),
                         ('nm_e.zip', files(''), '文件平铺在包根')):
    r, said = rig.upload(fname, data)
    ck(why, r['stage'] == 'staged' and content(r) == ['mygame.cc', 'rule.md'], (r.get('stage'), content(r), said))
rig.approve(r)
ck('  上线后 mygame.cc 就在游戏目录顶层', sorted(rig.live('nm_e')) == ['mygame.cc', 'rule.md'], rig.live('nm_e'))

print('\n[5] 名称不一致不算对内容下过结论')
data = _env.mkzip(files('nm_j', 'j1'))
r, said = rig.upload('nm_i.zip', data)
ck('先因名称不一致被拒', r['stage'] == 'name', r.get('stage'))
r, said = rig.upload('nm_j.zip', data)
ck('改压缩包名 (字节不变) 重传 → 不算重复, 照常处理', r['stage'] == 'staged' and not any('重复上传' in m for m in said), said)

ck.done()
