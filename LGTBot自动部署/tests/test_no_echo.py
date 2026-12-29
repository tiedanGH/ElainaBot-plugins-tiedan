# -*- coding: utf-8 -*-
"""群消息里绝不出现未经内容审核的用户输入 (1.18.3 / 1.18.4; 2.0.0 起要人工复审通过才算审过) —— 探针测试。

两种探针:
  · U「没审过的」: 昵称、模型自由发挥的文字 (说明、游戏名、简介)、报错原文、包内路径 —— 任何消息里都不许有;
  · R「上传者起的名字」: 文件名、目录名、mygame.cc 里的游戏名 —— 只有游戏名, 只许出现在复审通过、上线之后;
    强制上传的一直不许。
跑的是真的 handle / _run / 暂存区那一整套, 收集 bot 发出的每一条群消息, 连同发给 LGTBot、会被它转发给玩家的
计划重启原因。

新增任何群消息路径, 都要在这里补一个用例 (规则正本: 插件目录 CLAUDE.md)。
"""
import asyncio

import _env

rig = _env.Rig()
store, config, flow, tasks = rig.store, rig.config, rig.flow, rig.tasks
report, announce, templates = _env.boot('report', 'announce', 'templates')
ck = _env.Checker()

U = '违规探针'      # 没审过的: 任何时候都不许进群
R = 'rvok'          # 上传者起的名字: 上线之后才许报游戏名
SENT = rig.sent
rig.PASS.update(game_name=U + '模型名', game_desc=U + '描述', raw=U)


def new(start):
    return SENT[start:]


def none_of(name, start, *words):
    """这一段新发出的消息里, words 一个都不出现 (且确实发了消息, 免得空跑也算过)。"""
    words = words or (U, R)
    bad = [m for m in new(start) if any(w in m for w in words)]
    ck(name, len(SENT) > start and not bad, bad or '(没发任何消息)')


def pack(root, name='', **extra):
    """一个游戏包; 简介里放 U: 简介从不进群。"""
    return {f'{root}/{k}': v for k, v in {
        'mygame.cc': f'const GameProperties k_properties {{ .name_ = "{name}", .developer_ = "x", .description_ = "{U}描述", }};\n',
        'rule.md': '规则', **extra}.items()}


def upload(fname, data, **kw):
    """昵称是 U 的人传一次, 返回 (记录, 消息从哪条开始)。"""
    start, real = len(SENT), rig.event
    rig.event = lambda user='u1', group='g1', username='': real(user, group, U + '昵称')
    try:
        rec, _ = rig.upload(fname, data, **kw)
    finally:
        rig.event = real
    return rec, start


def handle(filename, argline='', user='u1', force=False, own=True):
    flow.quoted.extract_file_ref = lambda e, allow_any=False: {'url': 'u', 'filename': filename}
    flow.quoted.is_own = lambda e, ref: asyncio.sleep(0, own)
    start = len(SENT)
    with _env.no_tasks(tasks):
        asyncio.run(flow.handle(rig.event(user, username=U + '昵称'), argline, force))
    return start


print('\n[1] /upload 入口的拒收')
for fname, argline, why in ((f'.{U}', 'demo', '隐藏文件'), (f'{U}.py', 'demo', '.py 文件'),
                            (f'{U}.txt', '', '不是压缩包'), (f'{U}..x.zip', '', '压缩包名不合法'),
                            ('mygame.cc', f'{U}..x', '文件夹名不合法'), (f'{U}.cc', U, '文件夹不存在'),
                            (f'{U}.zip', '', '新游戏目录名不合规范 (1.20.0)')):
    none_of(f'{why} → 不复述名字', handle(fname, argline))
for own, why in ((False, '文件是别人发的 (1.22.0)'), (None, '认不出是谁发的')):
    none_of(f'{why} → 不复述文件名, 也不提发文件的人', handle(f'{U}.zip', own=own))
config.update({'enabled': False})
none_of('插件关着 (1.22.1) → 不复述指令参数与文件名', handle(f'{U}.zip', U))
config.update({'enabled': True})
rig.put_live(U, {'mygame.cc': 'x'}, owner='')
none_of('目录未绑定 → 不报目录名', handle(f'{U}.zip', user='u2'))
store.perm_set(U, 'someone', U + '绑定人昵称')
none_of('目录已绑定给别人 → 不报目录名, 也不报绑定人昵称', handle(f'{U}.zip', user='u2'))

print('\n[2] 从上传到上线')
rec, s = upload(f'{R}1.zip', pack(f'{R}1', f'{R}游戏名'))
none_of('收到、进暂存区: 名字一个都不报', s)
ck('  两条消息都有', len(new(s)) == 2 and rec['stage'] == 'staged', new(s))
none_of('  别人传同名的新游戏 → 不报名字, 也不提是谁占的', handle(f'{R}1.zip', user='u2'))
rec, s = upload('rule.md', b'r2', folder=f'{R}1')
none_of('  单文件和它合在一起 → 不报', s)
s = len(SENT)
rig.approve(rec)
said = '\n'.join(new(s))
ck('复审通过、上线了 → 报游戏名', f'《{R}游戏名》' in said, new(s))
ck('  只报游戏名: 没有目录名、昵称、模型写的字、简介', f'{R}1' not in said and U not in said, said)
ck('  计划重启的维护原因同样', rig.reasons == [f'新游戏《{R}游戏名》'], rig.reasons)
rec, _ = upload(f'{R}2.zip', {**pack(f'{R}2'), f'{R}2/mygame.cc': 'const char* n = "x"; .name_ = n,'})
s = len(SENT)
rig.approve(rec)
ck('mygame.cc 里读不出名字 → 用目录名, 不用模型报的', f'《{R}2》' in new(s)[0] and U not in new(s)[0], new(s))
rec, _ = upload(f'{R}3.zip', pack(f'{R}3', f'{R}[点我](http://x)*'))
s = len(SENT)
rig.approve(rec)
ck('游戏名里的 markdown 记号要转义', '\\[点我\\](http://x)\\*' in new(s)[0], new(s))
rig.restarts[:] = [rig.RESTART_BAD]
rec, _ = upload(f'{R}4.zip', pack(f'{R}4', f'{R}四'))
rig.approve(rec)
ck('计划重启请求失败也说一声', '计划重启请求失败' in SENT[-1], SENT[-1])
none_of('  不报名字', len(SENT) - 1)

print('\n[3] 没上成的')
rig.tests[:] = [{**rig.TEST_BAD, 'log_tail': f'games/{R}5/mygame.cc:1: error: {U}', 'error': U}]
_, s = upload(f'{R}5.zip', pack(f'{R}5', f'{R}五'))
none_of('编译测试没过 → 不报名字, 不带编译日志', s)
rig.tests[:] = [{**rig.TEST_OK, 'status': 'error', 'error': U}]
rec, s = upload(f'{R}6.zip', pack(f'{R}6', f'{R}六'))
none_of('沙箱自己出问题 → 不带报错原文', s)
s = len(SENT)
rig.deny(rec, '规则写得不对')
none_of('复审拒绝 → 只有管理员写的原因', s)
rec, _ = upload(f'{R}7.zip', pack(f'{R}7', f'{R}七'))
rig.builds[:] = [{**rig.BUILD_BAD, 'error': U}]
s = len(SENT)
rig.approve(rec)
ck('正式编译没过 → 群里什么都不说', len(SENT) == s, new(s))

print('\n[4] 强制上传: 从头到尾不报名字')
rig.reasons.clear()
_, s = upload(f'{R}force.zip', pack(f'{R}force', f'{R}力'), force=True)
none_of('上线了也不报', s)
ck('  维护原因里也没有它', f'{R}力' not in rig.reasons[0], rig.reasons)
rig.builds[:] = [{**rig.BUILD_BAD, 'error': f'{U}: {R}force'}]
_, s = upload(f'{R}force.zip', pack(f'{R}force', f'{R}力2'), force=True)
none_of('没上成 → 不报, 也不带报错原文', s)
_, s = upload('rule.md', b'boss', folder=f'{R}force', force=True)
none_of('单文件热更新也不报', s)
real, now = tasks.booted_at, max(r.get('live_at') or 0 for r in store.list_records())
tasks.booted_at = lambda: now
rig.reasons.clear()
upload(f'{R}only.zip', pack(f'{R}only', f'{R}独'), force=True)
ck('等重启的全是强制上传的 → 只写「新游戏上线」', rig.reasons == ['新游戏上线'], rig.reasons)
tasks.booted_at = real

print('\n[5] 初审不过、包不合规')
rig.reviews[:] = [{**rig.PASS, 'verdict': 'reject', 'categories': ['compliance'], 'findings': [
    {'category': 'compliance', 'target': f'{U}目录/{U}.md', 'line': 3, 'reason': U + '说明'},
    {'category': 'compliance', 'target': f'{R}rej/mygame.cc', 'line': 9, 'reason': U}]}]
rec, s = upload(f'{R}rej.zip', pack(f'{R}rej', f'{R}拒'))
none_of('审核不通过 → 不报文件名, 违规位置只点名固定文件名', s)
ck('  固定文件名照样点名 (mygame.cc:9), 其余是「其他文件」',
   any('mygame.cc:9' in m and '其他文件:3' in m for m in new(s)), new(s))
ck('  网页报告可以照常写 (报告页不受限)', U in report.build_review(rec, {}))
_, s = upload(f'{R}rej.zip', pack(f'{R}rej', f'{R}拒'))
none_of('  重复上传 → 不复述文件名', s)
_, s = upload(f'{R}bc.zip', pack(f'{R}bc', f'{R}编', **{f'{U}.h': f'#include "/{U}"\n', 'options.h': '#line 1 "x"\n'}))
none_of('编译前检查没过 (1.23.0) → 不报文件名、包内路径与引用的路径', s)
ck('  位置同样只点名固定文件名', any('options.h:1' in m and '其他文件:1' in m for m in new(s)), new(s))
DOWN = {**rig.PASS, 'verdict': 'reject', 'manual': True, 'error': f'HTTP 502 {U}', 'http_status': 502}
rig.reviews[:] = [{**DOWN, 'retryable': False}]
_, s = upload(f'{R}svc.zip', pack(f'{R}svc'))
none_of('审核服务异常 → 不报', s)
flow._REVIEW_RETRY_WAIT = 0
rig.reviews[:] = [DOWN]
rec, s = upload(f'{R}retry.zip', pack(f'{R}retry'))
none_of('  重试的提示 → 不报', s)
ck('  确实重试过', rec['attempts'] == 2 and any('自动重试' in m for m in new(s)), new(s))
_, s = upload(f'{R}can.zip', pack(f'{R}can'), stop_at='review')
none_of('审核中被取消 → 中断提示不报文件名', s)
store.save_record({**store.list_records(1)[0], 'id': '20990101-000000-dead', 'stage': 'received'})
s = len(SENT)
rig.run(rig.resume())
none_of('  进程直接没了、下次加载补的那条 → 也不报', s)
for files, why in (({f'{U}3/mygame.cc': 'x', f'{U}3/.{U}': 'x'}, '隐藏文件成员'),
                   ({f'{U}3/mygame.cc': 'x', f'{U}3/tools/{U}.py': 'x'}, '.py 成员'),
                   ({f'../{U}': 'x'}, '路径穿越成员')):
    none_of(f'压缩包含{why} → 拒收消息不带成员名与文件名', upload(f'{U}3.zip', files)[1])
none_of('压缩包名与包内文件夹名不一致 (1.20.0) → 只说不一致, 两个名字都不报', upload(f'{U}9.zip', pack(f'{U}九'))[1], U, '九')
config.update({'text_budget': 10})
none_of('送审文本超限 → 只报大小, 不报文件路径', upload(f'{U}4.zip', pack(f'{U}4', **{f'{U}大文件.txt': '字' * 200}))[1])
config.update({'text_budget': 150000})
none_of('下载异常 (原文里有带文件名的链接) → 只说下载异常', upload(f'{U}5.zip', f'下载异常: http://x/{U}.zip')[1])
rig.reviews[:] = [RuntimeError(f'{U} 在异常里')]
none_of('流程里抛异常 → 不报异常原文', upload(f'{U}6.zip', pack(f'{U}6'))[1])

print('\n[6] /announce: @全体 里只有服务器上 mygame.cc 的原文 (1.21.0)')
config.update({'at_all_enabled': True, 'at_all_group': 'G' * 32})
API, BODIES, IMAGE = {}, [], []


async def fake_at_all(cfg, method, path, payload=None, params=None, timeout=20):
    if payload:
        BODIES.append(payload)
    return API.get(path.rsplit('/', 1)[-1]) or {'ok': True, 'code': '', 'status': 200, 'data': {'task_id': 'T1'}}


def at_all(arg, user='u1'):
    ev = rig.event(user, username=U + '昵称')
    if IMAGE:
        ev.reply_image = IMAGE[0]
    with _env.no_tasks(tasks):
        asyncio.run(announce.handle(ev, arg))


def on_server(name, title, verdict):
    rig.put_live(name, {'mygame.cc': f'.name_ = "{title}", .developer_ = "作者", .description_ = "过审简介",\n'})
    store.perm_set(name, 'u1', U + '绑定人昵称')
    store.save_record({'id': 'ann-' + name, 'stage': 'deployed', 'deploy_name': name, 'mode': 'archive',
                       'verdict': verdict, 'compile': {'ok': True}, 'username': U, 'filename': U + '.zip',
                       'game_name': U + '模型名', 'game_desc': U + '模型写的简介', 'time': '2026-12-24 15:00:00'})


announce._call = fake_at_all
on_server('annok', '过审名', 'pass')
on_server('annskip', U + '没审过的名字', 'skip')
for arg, user, why in ((U + '没有', 'u1', '目录不存在'), (f'{U}..x', 'u1', '名字不合法'), (f'annok {U}', 'u1', '参数不对'),
                       (f'annok {U} 20:00', 'u1', '模板号不对'), (f'annok 1 {U}', 'u1', '时间不对'),
                       ('annok', 'u9', '别人的目录'), ('annskip', 'u1', '审核关着时传的')):
    s = len(SENT)
    at_all(arg, user)
    none_of(f'{why} → 不复述', s)
s = len(SENT)
at_all('annok')
none_of('预览里没有模型写的名字和简介', s)
ck('  有的是 mygame.cc 原文', any('过审名' in m and '过审简介' in m for m in new(s)), new(s))
API['list'] = {'ok': False, 'code': 'http', 'status': 500, 'data': {'error': U + '接口报错原文'}}
s = len(SENT)
at_all('annok 1 20:00')
none_of('接口报错 → 不带原文', s)
API.clear()
s = len(SENT)
at_all('annok 1 20:00')
none_of('预约成功', s)
ck('  发给 LGTBot 的正文和按钮也没有', BODIES and U not in str(BODIES), BODIES)
API['list'] = {'ok': True, 'code': '', 'status': 200, 'data': {'history': [
    {'task_id': 'T1', 'sent': False, 'detail': 'QQ 拒绝了这条消息（错误码 304023）'}]}}
announce._CHECK_AFTER = -10 ** 9
s = len(SENT)
asyncio.run(announce._watch('annok', 'T1'))
none_of('没发成的通知', s)
ck('  带上了 LGTBot 给的原因', '304023' in new(s)[0], new(s))
API.clear()
every = ['{%s}' % p[0] for p in templates.PARAMS]
store.save_templates({'全用上': {'scope': 'all', 'content': ' '.join(every), 'buttons': [[{'text': x} for x in every]]}})
s = len(SENT)
at_all('annok')
at_all('annok 1 20:00')
none_of('模板用上全部参数', s)
ck('  每个参数都有值, 发给 LGTBot 的也没有昵称和模型写的字', '全用上' in new(s)[-1] and U not in str(BODIES[-1])
   and '{' not in BODIES[-1]['content'] and '过审名' in BODIES[-1]['content'], (new(s), BODIES[-1]))


async def reply_image(img, text=''):
    SENT.extend((img.decode(), text))
    return {'id': 'M'}


store.at_all_clear('annok')
real_draw, announce.preview.draw = announce.preview.draw, lambda *a: repr(a).encode()     # 图里画的字也当成一条消息来查
IMAGE.append(reply_image)
s = len(SENT)
at_all('annok')
none_of('模板画成图发: 图里的字与配的文字', s)
ck('  发的确实是图', len(new(s)) == 2 and '过审名' in new(s)[0] and '模板见图' in new(s)[1], new(s))
IMAGE.clear()
announce.preview.draw = real_draw
on_server(U + '目录', '名字', 'skip')
s = len(SENT)
at_all('')
none_of('列自己的游戏: 没过审的目录名不报', s, U)
ck('  过审的照列', 'annok' in new(s)[0] and '另有 2 个' in new(s)[0], new(s))

print('\n[7] 兜底: 整轮下来')
ck(f'共 {len(SENT)} 条群消息, 没审过的探针一条都没有', len(SENT) > 60 and not [m for m in SENT if U in m],
   [m for m in SENT if U in m][:3])
ck('维护原因里也没有', not [r for r in rig.reasons if U in r], rig.reasons)

ck.done()
