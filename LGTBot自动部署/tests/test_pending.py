# -*- coding: utf-8 -*-
"""暂存区与人工复审 (2.0.0) —— 从上传一直走到上线, 跑的是真的 flow._run 与 pending._work。

要守住的:
1. 初审和编译测试都过了也不上线, 等管理员点通过; 沙箱编不过的不进暂存区, 沙箱自己出问题的照进、标出来;
2. 通过可以一次点多个, 挨个上线; 新游戏全部做完只请求一次重启, 写上所有等重启的名字, 热更新不请求;
3. 正式编译没过: 恢复原状、退回暂存区, 只在面板提示, 能再点通过重试;
4. 一个人给一个游戏只留一份: 整包取代更早的, 单文件和更早的并在一起, 先传的改动不丢; 别人的那份不动;
5. 拒绝: 群里说原因, 删掉暂存、释放目录名, 同一份内容不能原样再传;
6. force 直接上线, 没上成留在暂存区;
7. 还在暂存区的不能被删记录、清空、到期清理弄丢。
"""
import asyncio
import json
import os
import types

import _env

rig = _env.Rig()
store, config, pending, flow, tasks = rig.store, rig.config, rig.pending, rig.flow, rig.tasks
announce, webapi = _env.boot('announce', 'webapi')
ck = _env.Checker()


def content(rec):
    return _env.read(store.pending_dir(rec))


def stages(*recs):
    return [rig.now(r)['stage'] for r in recs]


print('\n[1] 新游戏: 审完 → 编译测试 → 等复审, 不自动上线')
rec, sent = rig.upload('fresh.zip', rig.game('fresh'))
ck('停在等待复审', rec['stage'] == 'staged' and rec['verdict'] == 'pass' and rec['test']['status'] == 'success', rec)
ck('  没进正式目录, 没正式编译, 没请求重启', not rig.live('fresh') and not rig.built and not rig.reasons)
ck('  群里两条: 收到、进暂存区', len(sent) == 2 and sent[0].startswith('📥 已收到压缩包') and
   sent[1].startswith('✅ 初审和编译测试通过，已进入暂存区，等待管理员复审'), sent)
ck('  带记录号, 在引用里 @ 部署人员来复审, 不 @ 上传者', sent[1].endswith(f'\n🆔 记录: {rec["id"]}\n> <@DEV> 复审通知')
   and '<@u1>' not in sent[1], sent[1])
ck('  不带文件名和游戏名', 'fresh' not in ''.join(sent), sent)
ck('  沙箱里编的就是这一份', rig.tested[-1] == ('fresh', content(rec)) and 'v1' in rig.tested[-1][1]['mygame.cc'], rig.tested)
ck('  编译测试的结果进留档', '## 编译测试 (沙箱)' in store.get_review_text(rec['id']))
ck('  还没上线, 不绑目录', store.perm_get('fresh') is None)

rig.builds[:] = [{**rig.BUILD_OK, 'active_matches': 3}]
sent = rig.approve(rec)
now = rig.now(rec)
ck('点通过 → 上线', now['stage'] == 'deployed' and rig.live('fresh') == rig.tested[-1][1] and now['is_new'], now)
ck('  按新游戏完整编译, 编的时候代码已经在正式目录里', rig.built[-1][:2] == ('fresh', True) and rig.built[-1][2] == rig.live('fresh'))
ck('  群里: 用户定的那句, 还剩几局, @ 上传者', sent == ['✅ 复审通过，新游戏《fresh的名字》已编译，请等待机器人重启\n'
                                           '🎲 当前剩余对局: 3 (重启需等待剩余对局结束)\n<@u1>'], sent)
ck('  先发完消息再请求重启 (没有对局时请求完马上就重启)', rig.log[-2:] == ['tell', 'restart'], rig.log)
ck('  请求一次计划重启, 写上游戏名', rig.reasons == ['新游戏《fresh的名字》'], rig.reasons)
ck('  目录绑给上传者, 暂存删掉', store.perm_get('fresh')['user_id'] == 'u1' and not content(rec))
ck('  重启之前 @全体 还约不了', announce._waiting(store.at_all_get('fresh')))
ck('  没有旧内容就没有备份', now['backup'] == '' and 'undo' not in now)

print('\n[1b] 不通过的 @ 上传者去改, 要人工处理的才 @ 部署人员')
SUSPECT = {**rig.REJECT, 'findings': [{**rig.REJECT['findings'][0], 'suspect': True}]}
BROKEN = {**rig.PASS, 'verdict': 'reject', 'manual': True, 'retryable': False, 'categories': ['other'], 'error': 'x', 'http_status': 500}
for why, name, data, result, last in (
        ('审核未通过', 'm1.zip', rig.game('m1'), [rig.REJECT], '<@u1> 请修改后重新上传'),
        ('只是疑似违规', 'm2.zip', rig.game('m2'), [SUSPECT], '<@u1> 请修改后重新上传, 或联系管理员人工复核'),
        ('同一个包再传', 'm1.zip', rig.game('m1'), [], '<@u1>'),
        ('带隐藏文件', 'm3.zip', rig.game('m3', **{'.x': 'x'}), [], '<@u1>'),
        ('格式不支持', 'm4.rar', b'Rar!', [], '<@u1>'),
        ('下载失败', 'm5.zip', '下载失败: HTTP 500', [], '<@DEV> 请人工处理'),
        ('审核服务异常', 'm6.zip', rig.game('m6'), [BROKEN], '<@DEV> 请人工处理')):
    rig.reviews[:] = result
    rec, sent = rig.upload(name, data)
    ck(f'{why} → {last}', rec['stage'] != 'staged' and sent[-1].split('\n')[-1] == last and sent[-1].count('<@') == 1, sent)
config.update({'required_files': ['icon.png']})
rec, sent = rig.upload('m7.zip', rig.game('m7'))
ck('缺必需文件 → <@u1>', rec['stage'] == 'integrity' and sent[-1].endswith('\n<@u1>') and '<@DEV>' not in sent[-1], sent)
config.update({'required_files': [], 'notify_users': []})
rec, sent = rig.upload('m8.zip', rig.game('m8'))
ck('没填部署人员 → 通过了谁也不 @', rec['stage'] == 'staged' and '<@' not in sent[-1] and '\n>' not in sent[-1], sent)
config.update({'notify_users': ['DEV']})
rig.deny(rec)

print('\n[2] 老游戏: 热更新, 不请求重启')
rig.reasons.clear()
rig.put_live('old', {'mygame.cc': '.name_ = "老游戏",', 'rule.md': '旧规则', 'res/a.txt': 'a'})
rec, sent = rig.upload('old.zip', rig.game('old', 'v2'))
sent = rig.approve(rec)
now = rig.now(rec)
ck('整包更新: 整个目录换掉', now['stage'] == 'deployed' and sorted(rig.live('old')) == ['mygame.cc', 'rule.md'], rig.live('old'))
ck('  增量编译, 不算新游戏', rig.built[-1][:2] == ('old', False) and not now['is_new'])
ck('  群里: 已热更新, 另说一句哪些要等重启', sent[0].split('\n')[0] == '✅ 复审通过，游戏《old的名字》已热更新，重新开局即可生效'
   and '等属性的修改需等待 bot 重启后生效' in sent[0] and sent[0].endswith('<@u1>') and len(sent) == 1, sent)
ck('  不请求重启', not rig.reasons)
ck('  旧版本整个进备份', _env.read(os.path.join(store.DATA_DIR, now['backup']))['res/a.txt'] == 'a', now['backup'])

rec, sent = rig.upload('rule.md', '新规则'.encode(), folder='old')
ck('单文件: 编译测试编的是正式版 + 这个文件', rig.tested[-1][1] == {**rig.live('old'), 'rule.md': '新规则'}, rig.tested[-1])
ck('  暂存的只有这个文件', content(rec) == {'rule.md': '新规则'} and '单文件' in sent[1], (content(rec), sent))
rig.approve(rec)
now = rig.now(rec)
ck('  上线只换这个文件, 备份里也只有它', rig.live('old')['rule.md'] == '新规则' and 'v2' in rig.live('old')['mygame.cc']
   and _env.read(os.path.join(store.DATA_DIR, now['backup'])) == {'rule.md': '规则 v2'}, now)
config.update({'keep_replaced_backup': False})
rec, _ = rig.upload('rule.md', b'r3', folder='old')
n = len(os.listdir(store.BACKUPS_DIR))
rig.approve(rec)
ck('  面板没开「保留旧版本」: 上线后不留备份', rig.live('old')['rule.md'] == 'r3' and not rig.now(rec)['backup']
   and len(os.listdir(store.BACKUPS_DIR)) == n)
config.update({'keep_replaced_backup': True})

print('\n[3] 一次通过好几个: 挨个上线, 只重启一次')
rig.reasons.clear()
rig.log.clear()
a, _ = rig.upload('na.zip', rig.game('na'))
b, _ = rig.upload('rule.md', b'r4', folder='old')
c, _ = rig.upload('nc.zip', rig.game('nc'))
d, _ = rig.upload('nd.zip', rig.game('nd'))
rig.log.clear()
rig.built.clear()
rig.builds[:] = [rig.BUILD_OK, rig.BUILD_OK, {**rig.BUILD_OK, 'active_matches': None}]
sent = rig.approve(d, a, b, c)
ck('四个都上线了, 按上传先后挨个编', stages(a, b, c, d) == ['deployed'] * 4 and [x[0] for x in rig.built] == ['na', 'old', 'nc', 'nd'], rig.built)
ck('  一次只编一个, 编完一个说一个, 全部做完才请求重启', rig.log == ['compile', 'tell'] * 4 + ['restart'], rig.log)
ck('  新游戏才写剩余对局: 没有对局就写 0, 接口没给就不写', [[x for x in m.split('\n') if '🎲' in x] for m in sent]
   == [['🎲 当前剩余对局: 0'], [], [], ['🎲 当前剩余对局: 0']], sent)
ck('  只请求一次, 写上全部新游戏 (连同前面还没重启的), 不写热更新的',
   rig.reasons == ['新游戏《fresh的名字》《na的名字》《nc的名字》《nd的名字》'], rig.reasons)
e, _ = rig.upload('rule.md', b'r5', folder='old')
rig.approve(e)
ck('  之后只有热更新 → 不再请求', len(rig.reasons) == 1, rig.reasons)
e, _ = rig.upload('ne.zip', rig.game('ne'))
rig.approve(e)
ck('  又来一个新游戏 → 再请求一次, 名字写全', rig.reasons[1:] == [rig.reasons[0] + '《ne的名字》'], rig.reasons)
real, tasks.booted_at = tasks.booted_at, lambda: 9e9
rig.reasons.clear()
e, _ = rig.upload('nf.zip', rig.game('nf'))
rig.approve(e)
ck('  重启过了的不再写', rig.reasons == [], rig.reasons)
tasks.booted_at = real
long = [{'title': f'很长很长的游戏名字第{i:02d}号', 'stage': 'deployed', 'approved': 1} for i in range(30)]
text = pending._restart_reason(long)
ck('  太多了写不下 → 写前面几个和总数', len(text) <= 200 and text.endswith('》等 30 个') and '第00号' in text, text)

print('\n[4] 沙箱编译的几种结果')
config.update({'report_base_url': 'https://example.com/r/'})
rig.tests[:] = [rig.TEST_BAD]
rec, sent = rig.upload('bad.zip', rig.game('bad'))
ck('编不过 → 不进暂存区, 暂存删掉', rec['stage'] == 'test' and not content(rec), rec)
ck('  群里: 编译测试未通过 + 报告链接 + @ 上传者', sent[-1].startswith('❌ 编译测试未通过') and 'https://example.com/r/' in sent[-1]
   and '<@u1> 请修改后重新上传' in sent[-1] and '<@DEV>' not in sent[-1], sent[-1])
page = open(os.path.join(store.DATA_DIR, rec['report_file']), encoding='utf-8').read()
ck('  报告页有编译日志', 'games/x/mygame.cc:1:1: error: 坏了' in page and '编译测试未通过' in page)
rec, sent = rig.upload('bad.zip', rig.game('bad'))
ck('  原样重传 → 拦', rec['stage'] == 'duplicate' and '编译测试未通过' in sent[-1], sent)
SECRET = '/home/某人/配置.yaml'
rig.tests[:] = [{**rig.TEST_OK, 'status': 'outside', 'error': f'编译时读取了游戏和引擎以外的文件: {SECRET}'}]
rec, sent = rig.upload('peek.zip', rig.game('peek'))
page = open(os.path.join(store.DATA_DIR, rec['report_file']), encoding='utf-8').read()
ck('读了外面的文件 → 拒收, 编得过也不行', rec['stage'] == 'test' and '读取了游戏和引擎以外的文件' in sent[-1], (rec, sent))
ck('  读的是哪个文件只进后台, 群里和报告页都不说', SECRET not in page + ''.join(sent) and SECRET in store.get_review_text(rec['id']))
rig.tests[:] = [{**rig.TEST_OK, 'status': 'error', 'error': '编译超过 10 分钟仍未完成'}]
rec, sent = rig.upload('slow.zip', rig.game('slow'))
ck('沙箱自己的问题 → 照进暂存区, 群里不说编译测试过了', rec['stage'] == 'staged' and sent[-1].startswith('✅ 初审通过，已进入暂存区'), sent)
ck('  面板上看得到原因', next(x for x in pending.overview()['items'] if x['id'] == rec['id'])['test']['error'] == '编译超过 10 分钟仍未完成')
config.update({'review_enabled': False})
rec, sent = rig.upload('noai.zip', rig.game('noai'))
ck('关了 AI 审核 → 一样要编译测试和人工复审', rec['stage'] == 'staged' and rec['verdict'] == 'skip'
   and sent[-1].startswith('✅ 编译测试通过，已进入暂存区'), sent)
sent = rig.approve(rec)
ck('  人看过了, 可以报游戏名, 也能 @全体', '《noai的名字》' in sent[0] and not announce._unreviewed('noai'), sent)
config.update({'review_enabled': True, 'report_base_url': ''})

print('\n[5] 正式编译没过: 恢复原状, 退回暂存区')
rig.reasons.clear()
before = rig.live('old')
rec, _ = rig.upload('old.zip', rig.game('old', 'v9'))
rig.builds[:] = [rig.BUILD_BAD]
sent = rig.approve(rec)
now = rig.now(rec)
ck('老游戏放回上一版本', rig.live('old') == before and now['stage'] == 'staged', now['stage'])
ck('  群里不说, 面板写明原因', not sent and now['note'] == '编译失败 (退出码 2); 已恢复原状', (sent, now['note']))
ck('  暂存的内容还在, 能再点通过', 'v9' in content(rec)['mygame.cc'])
sent = rig.approve(rec)
ck('  重试编过了 → 上线', rig.now(rec)['stage'] == 'deployed' and 'v9' in rig.live('old')['mygame.cc'] and len(sent) == 1
   and rig.now(rec)['note'] == '', sent)
rec, _ = rig.upload('newbad.zip', rig.game('newbad'))
rig.builds[:] = [rig.BUILD_BAD]
rig.approve(rec)
ck('新游戏整个撤下, 不绑目录, 不请求重启', not os.path.exists(os.path.join(rig.games, 'newbad')) and store.perm_get('newbad') is None
   and not rig.reasons, rig.live('newbad'))
rec2, _ = rig.upload('rule.md', b'r9', folder='old')
rig.builds[:] = [rig.BUILD_BAD]
before = rig.live('old')
rig.approve(rec2)
ck('单文件: 只把那个文件放回去', rig.live('old') == before and before['rule.md'] == '规则 v9', rig.live('old'))
rig.building, polls = 3, []
rig.approve(rec2)
ck('正式环境正编着别的 → 等它编完再动', rig.now(rec2)['stage'] == 'deployed' and rig.building < 0)
rig.restarts[:] = [rig.RESTART_BAD]
sent = rig.approve(rec)
now = rig.now(rec)
ck('重启请求失败 → 群里 @ 部署人员, 面板上有原因', now['stage'] == 'deployed' and '计划重启请求失败' in sent[-1] and '<@DEV>' in sent[-1]
   and pending.overview()['restart']['error'] == 'token 缺失或错误', (sent, pending.overview()['restart']))
n = len(rig.reasons)
rig.run(pending.request_restart())
ck('  面板上重试 → 成功', len(rig.reasons) == n + 1 and pending.overview()['restart']['ok'])

print('\n[6] 同一个游戏只留一份')
rig.put_live('multi', {'mygame.cc': 'v1', 'a.h': 'a1', 'b.h': 'b1'})
r1, _ = rig.upload('a.h', b'a2', folder='multi')
r2, sent = rig.upload('b.h', b'b2', folder='multi')
ck('单文件分两次传 → 并在一起, 先传的没丢', stages(r1, r2) == ['merged', 'staged'] and content(r2) == {'a.h': 'a2', 'b.h': 'b2'}
   and r2['includes'] == [r1['id']], (stages(r1, r2), content(r2)))
ck('  第一份标明并去哪了, 暂存删掉', rig.now(r1)['into'] == r2['id'] and not content(r1))
ck('  群里说一声', '此前等待复审的内容已并入本次上传' in sent[-1], sent[-1])
ck('  编译测试编的是两处改动合起来的样子', rig.tested[-1][1] == {'mygame.cc': 'v1', 'a.h': 'a2', 'b.h': 'b2'}, rig.tested[-1])
r3, _ = rig.upload('a.h', b'a3', folder='multi')
ck('  同一个文件再传 → 用新的', content(r3) == {'a.h': 'a3', 'b.h': 'b2'} and r3['includes'] == [r1['id'], r2['id']], content(r3))
rig.tests[:] = [rig.TEST_BAD]
r4, _ = rig.upload('mygame.cc', b'v2', folder='multi')
ck('  后传的编不过 → 原来那份还在等复审, 不受影响', stages(r3, r4) == ['staged', 'test'] and content(r3)['a.h'] == 'a3')
sent = rig.approve(r3)
ck('  通过 → 两个文件一起上线', rig.live('multi') == {'mygame.cc': 'v1', 'a.h': 'a3', 'b.h': 'b2'} and len(sent) == 1, rig.live('multi'))
r5, _ = rig.upload('a.h', b'a4', folder='multi')
r6, sent = rig.upload('multi.zip', rig.game('multi', 'p1'))
ck('整包取代等着的单文件', stages(r5, r6) == ['merged', 'staged'] and not r6['includes'] and '已被本次上传取代' in sent[-1], (stages(r5, r6), sent[-1]))
r7, _ = rig.upload('b.h', b'b9', folder='multi')
ck('整包后面再补单文件 → 并进整包里', stages(r6, r7) == ['merged', 'staged'] and r7['whole']
   and sorted(content(r7)) == ['b.h', 'mygame.cc', 'rule.md'], content(r7))
ck('  点过期的那份 → 不放行', pending.approve({r6['id']}) == 0 and rig.now(r7)['stage'] == 'staged')
rig.approve(r7)
ck('  按整包上线, 旧文件清掉', sorted(rig.live('multi')) == ['b.h', 'mygame.cc', 'rule.md'], rig.live('multi'))
r8, _ = rig.upload('a.h', b'a4', folder='multi')
ck('被取代的那份内容以后还能再传 (可能就是想换回去)', r8['stage'] == 'staged', r8['stage'])
rig.deny(r8)

print('\n[7] 拒绝')
rec, _ = rig.upload('nope.zip', rig.game('nope'))
start = len(rig.sent)
ck('不写原因不让拒', '请填写原因' in rig.deny(rec, '  ') and stages(rec) == ['staged'])
out = rig.deny(rec, '规则里有一段不合适')
now = rig.now(rec)
ck('拒绝 → 删掉暂存, 不上线', out == '' and now['stage'] == 'denied' and not content(rec) and not rig.live('nope'), now)
ck('  群里说原因, @ 上传者, 不带游戏名', len(rig.sent) == start + 1 and rig.sent[-1].startswith('❌ 复审未通过')
   and '❗ 原因: 规则里有一段不合适' in rig.sent[-1] and '<@u1> 请修改后重新上传' in rig.sent[-1] and 'nope' not in rig.sent[-1], rig.sent[start:])
ck('  留档记上', '未通过: 规则里有一段不合适' in store.get_review_text(rec['id']))
ck('  处理过的不能再处理', '已不在等待复审' in rig.deny(rec) and pending.approve({rec['id']}) == 0)
again, sent = rig.upload('nope.zip', rig.game('nope'))
ck('  原样重传 → 拦, 说明是复审没过', again['stage'] == 'duplicate' and '复审未通过' in sent[-1], sent)
again, _ = rig.upload('nope.zip', rig.game('nope', 'v2'))
ck('  改了再传 → 照常', again['stage'] == 'staged')

print('\n[8] 新游戏占住目录名')


def handle(filename, argline='', user='u1', force=False):
    flow.quoted.extract_file_ref = lambda e, allow_any=False: {'url': 'u', 'filename': filename}
    flow.quoted.is_own = lambda e, ref: asyncio.sleep(0, True)
    start = len(rig.sent)
    with _env.no_tasks(tasks) as names:
        asyncio.run(flow.handle(rig.event(user), argline, force))
    return rig.sent[start:], names == ['_run']


said, ran = handle('nope.zip', user='u2')
ck('别人传同名的新游戏 → 拒收, 不报名字', not ran and '目录名已被占用' in said[0] and 'nope' not in said[0], said)
ck('  本人再传 → 放行', handle('nope.zip')[1] and handle('rule.md', 'nope')[1])
ck('  主人 force 不受限', handle('nope.zip', user='boss', force=True)[1])
said, ran = handle('rule.md', '没有这个目录')
ck('单文件指定的目录不存在 → 下载之前就拒收', not ran and '不存在该文件夹' in said[0], said)
rig.deny(again)
ck('拒绝之后名字放出来', handle('nope.zip', user='u2')[1])
rec, _ = rig.upload('rule.md', b'x', folder='fresh')
ck('只在暂存区里的新游戏也能补单文件', rig.upload('later.zip', rig.game('later'))[0]['stage'] == 'staged'
   and rig.upload('extra.h', b'1', folder='later')[0]['whole'])
later = pending.latest('later')
rig.approve(later)
ck('  合在一起上线, 仍算新游戏', sorted(rig.live('later')) == ['extra.h', 'mygame.cc', 'rule.md'] and rig.now(later)['is_new'])

print('\n[9] /upload f')
rig.reasons.clear()
rig.tested.clear()
rec, sent = rig.upload('boss.zip', rig.game('boss'), force=True, user='boss')
ck('不审不测, 直接上线', rec['stage'] == 'deployed' and not rig.tested and rig.live('boss'), rec['stage'])
ck('  群里不报名字, 提醒没审过', sent[-1] == '✅ 强制上传完成，新游戏已编译，请等待机器人重启\n🎲 当前剩余对局: 0\n⚠️ 文件未经内容审核\n<@boss>', sent)
ck('  不绑目录; 重启原因里不写它的名字', store.perm_get('boss') is None and 'boss' not in rig.reasons[-1] and '等 ' in rig.reasons[-1], rig.reasons)
rig.builds[:] = [rig.BUILD_BAD]
rec, sent = rig.upload('boss.zip', rig.game('boss', 'v2'), force=True, user='boss')
ck('没编过 → 恢复原状, 留在暂存区, 群里回一句', rec['stage'] == 'staged' and 'v1' in rig.live('boss')['mygame.cc']
   and sent[-1].startswith('❌ 强制上传未能上线') and 'boss.zip' not in sent[-1], sent)
other, _ = rig.upload('rule.md', b'z', folder='boss')
ck('  别人的单文件更新不和它并在一起', content(other) == {'rule.md': 'z'} and stages(rec) == ['staged'], (content(other), stages(rec)))
rec2, _ = rig.upload('boss.zip', rig.game('boss', 'v3'), force=True, user='boss')
ck('  再强制传整包 → 上线, 自己没上成的那份不用留了, 别人等着的不动', stages(rec, other, rec2) == ['merged', 'staged', 'deployed'],
   stages(rec, other, rec2))
rig.put_live('one', {'mygame.cc': 'v1', 'a.h': '1'})
staged, _ = rig.upload('mygame.cc', b'v2', folder='one')
rig.upload('a.h', b'2', folder='one', force=True, user='boss')
rig.upload('mygame.cc', b'v1b', folder='one', force=True, user='boss')
ck('强制传单文件只改正式版, 作者等复审的不动 (改的是同一个文件也一样)', rig.live('one') == {'mygame.cc': 'v1b', 'a.h': '2'}
   and stages(staged) == ['staged'], (rig.live('one'), stages(staged)))
store.perm_set('one', 'u2', '新主人')
r2, _ = rig.upload('a.h', b'3', folder='one', user='u2')
ck('换了绑定的人 → 两个人的不掺在一起', content(r2) == {'a.h': '3'} and stages(staged) == ['staged'], content(r2))
rig.deny(r2)

print('\n[10] 还在暂存区的弄不丢')
ids = {x['id'] for x in pending.overview()['items']}
ck('先有几份在等', staged['id'] in ids and len(ids) >= 2, ids)
out = store.delete_record(staged['id'])
ck('不能删记录', not out['ok'] and '暂存区' in out['error'], out)
ck('「数据文件」页也不能删它的文件夹', '暂存区' in store.delete_entry(f'pending/{staged["id"]}') and content(staged))
store.clear_records()
ck('清空记录 → 留着这些', {r['id'] for r in store.list_records()} == ids)
real, store.KEEP_DAYS = store.KEEP_DAYS, -1
n, keep = store.prune_records()
store.prune_files(keep)
ck('过了 90 天也不清理, 内容还在', n == 0 and {r['id'] for r in store.list_records()} == ids and content(staged) == {'mygame.cc': 'v2'}, (n, keep))
store.KEEP_DAYS = real
rig.approve(staged)
ck('  照样能通过', rig.live('one')['mygame.cc'] == 'v2')
os.makedirs(os.path.join(store.PENDING_DIR, '20200101-000000-dead', 'x'))
ck('不在记录里的 (旧版本留下的) 可以删', store.delete_entry('pending/20200101-000000-dead') == '')

print('\n[11] 面板接口')


def call(fn, **body):
    async def body_json():
        return body
    async def go():
        got.append(json.loads((await fn(types.SimpleNamespace(json=body_json, query={}))).body))
    got = []
    rig.run(go())
    return got[0]


rec, _ = rig.upload('panel.zip', rig.game('panel'))
got = call(webapi._get_pending)
item = next(x for x in got['items'] if x['id'] == rec['id'])
ck('列表: 名字、谁传的、什么类型、编译测试结果', got['success'] and item['title'] == 'panel的名字' and item['game'] == 'panel'
   and item['username'] == '上传者' and item['is_new'] and item['test']['status'] == 'success' and not item['working'], item)
got = call(webapi._deny_pending, id=rec['id'], reason='')
ck('拒绝没写原因 → 报错, 列表照样带上', not got['success'] and got['error'] and got['items'])
got = call(webapi._approve_pending, ids=[rec['id'], '没有这个'])
ck('通过 → 说排进去几个', got['success'] and got['count'] == 1 and rig.now(rec)['stage'] == 'deployed', got)
ck('  等重启的新游戏列出来', 'panel的名字' in call(webapi._get_pending)['fresh'])
ck('通过一个已经不在的 → 报错', not call(webapi._approve_pending, ids=[rec['id']])['success'] and not call(webapi._approve_pending, ids='x')['success'])
rec, _ = rig.upload('gone.zip', rig.game('gone'))
got = call(webapi._deny_pending, id=rec['id'], reason='不要')
ck('拒绝', got['success'] and rig.now(rec)['stage'] == 'denied' and rec['id'] not in [x['id'] for x in got['items']])
rig.restarts[:] = [rig.RESTART_BAD]
got = call(webapi._restart_pending)
ck('重新请求重启: 失败说原因, 成功就行', not got['success'] and 'token' in got['error'] and call(webapi._restart_pending)['success'], got)

ck.done()
