# -*- coding: utf-8 -*-
"""/announce 每个游戏一次 @全体 宣传 (1.21.0) —— app/announce.py、app/templates.py 与 app/preview.py。

要守住的:
1. 内容 = 管理员写的模板 + 服务器上 mygame.cc 的原文; 带链接号码的行不发, 正文转义 markdown、
   按钮用原文; 模板在面板增删改, 写错的参数和按钮保存时就拦下;
2. 只填时间 9:00–22:00: 今天过了就明天, 那天被占 / 间隔不够就顺延, 最远 7 天;
3. 每个绑定的目录一次: 没有记账就是没用过 (老游戏直接能用), 用掉后改绑 / 重传都不恢复;
4. 发成功才算用掉; 没发成 / 被取消就还回去并告诉约的人 (只说一遍); 查不到结果时账不动;
5. 新游戏等 LGTBot 重启 (换进程) 之后才开放, 插件热重载不算;
6. force 传的能用, 关闭审核时传的不能; 拒绝的说法不带用户打的字, 也不带接口原文;
7. 看模板发一张图 (一行两个), 画不了或没发成就发文字版; 不带参数列出自己的游戏用没用过;
8. 面板: 发送记录、同步状态、取消预约, 权限弹窗里移除 (记成已使用) 与加回, 点保存才生效。
LGTBot 的 @全体 接口用内存里的替身 (规则照 LGTBot 的 messaging/at_all.py), 最后另起一个真的
HTTP 服务验证请求本身。时钟钉死, 与实际日期无关。
"""
import asyncio
import contextlib
import io
import os
import re
import sys
import time as real_time
import types
from datetime import date, datetime, timedelta

import _env

store, config, flow, announce, templates, webapi, notify, tasks = _env.boot(
    'store', 'config', 'flow', 'announce', 'templates', 'webapi', 'notify', 'tasks')
ck = _env.Checker()
store.init()

GAMES = os.path.join(_env.SANDBOX, 'games')
os.makedirs(GAMES, exist_ok=True)
GID = 'G' * 32
config.update({'upload_dir': GAMES, 'enabled': True, 'allowed_groups': ['g1'], 'review_enabled': True,
               'notify_users': ['DEV'], 'at_all_enabled': True, 'at_all_group': GID})
P = '违规探针'


# ---- 钉死的时钟: 2026-12-24 (周四) 15:00 ----
class Clock:
    cur = datetime(2026, 12, 24, 15, 0)


class FakeDT(datetime):
    @classmethod
    def now(cls, tz=None):
        return Clock.cur


class FakeDate(date):
    @classmethod
    def today(cls):
        return Clock.cur.date()


announce.datetime, announce.date = FakeDT, FakeDate
announce.time = types.SimpleNamespace(time=lambda: Clock.cur.timestamp(), mktime=real_time.mktime,
                                      strptime=real_time.strptime)
announce._ADOPT_WAIT = announce._CHECK_RETRY = 0
REAL_DRAW, announce.preview.draw = announce.preview.draw, lambda *a: None      # 画图在 [3b] 单独测, 其余走文字版


def at(text):
    Clock.cur = datetime.strptime(text, '%Y-%m-%d %H:%M')


def ts(text):
    return datetime.strptime(text, '%Y-%m-%d %H:%M').timestamp()


# ---- LGTBot @全体 接口的替身 ----
class LGT:
    def __init__(self):
        self.pending, self.history, self.direct, self.calls = [], [], set(), []
        self.errors = {}            # 路径结尾 → 错误码: 强制让某个接口失败
        self.n = 0

    async def call(self, cfg, method, path, payload=None, params=None, timeout=20):
        self.calls.append((method, path, payload, params))
        end = path.rsplit('/', 1)[-1]
        code = self.errors.get(end)
        if code == 'timeout_but_booked':            # 约上了, 但回话丢了
            await self.reserve(payload)
            code = 'timeout'
        if code:
            return {'ok': False, 'code': code, 'status': 500 if code == 'http' else 0, 'data': {}}
        res = await {'at-all': self.reserve, 'list': self.list, 'cancel': self.cancel}[end](payload or params)
        return {'ok': True, 'code': '', 'status': 200, 'data': res} if isinstance(res, dict) else {
            'ok': False, 'code': res, 'status': 429, 'data': {}}

    async def reserve(self, body):
        when = datetime.fromtimestamp(body['send_at'])
        if when <= Clock.cur or when > Clock.cur + timedelta(days=7):
            return 'bad_send_at'
        if when.date() in self.direct or any(r['send_at'][:10] == f'{when:%Y-%m-%d}' for r in self.pending):
            return 'at_all_limit'
        self.n += 1
        self.pending.append({'task_id': f't{self.n}', 'content': body['content'], 'keyboard': body['keyboard'],
                             'send_at': f'{when:%Y-%m-%d %H:%M:%S}'})
        return {'task_id': f't{self.n}'}

    async def list(self, _):
        return {'reservations': list(self.pending), 'history': list(self.history)}

    async def cancel(self, body):
        hit = next((r for r in self.pending if r['task_id'] == body['task_id']), None)
        if not hit:
            return 'not_found'
        self.pending.remove(hit)
        return {'task_id': hit['task_id']}

    def finish(self, tid, sent, detail=''):
        hit = next(r for r in self.pending if r['task_id'] == tid)
        self.pending.remove(hit)
        self.history.insert(0, {**hit, 'sent': sent, 'detail': detail})


REAL_CALL = announce._call
TOLD, TASKS = [], []            # 没有事件时发出去的消息; 起了的后台任务


class Sender:
    ok = True

    async def send_to_group(self, gid, text):
        TOLD.append((gid, text))
        return self.ok, {}, {}


SENDER = Sender()
notify._sender = lambda appid: SENDER if appid == 'app1' else None
notify._CONNECT_WAIT = 0
tasks.spawn = TASKS.append


def fresh_lgt():
    global lgt
    lgt = LGT()
    announce._call = lgt.call
    for c in TASKS:
        c.close()
    TASKS.clear()
    TOLD.clear()
    for path in (store.AT_ALL_FILE, store.AT_ALL_LOG_FILE, store.TEMPLATES_FILE):
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
    at('2026-12-24 15:00')
    return lgt


class Ev:
    appid, username = 'app1', '上传者'

    def __init__(self, user='u1', group='g1'):
        self.user_id, self.group_id, self.sent = user, group, []

    async def reply(self, text):
        self.sent.append(text)
        return True

    async def send_to_group(self, gid, text):
        self.sent.append(text)


def say(arg, ev=None):
    ev = ev or Ev()
    asyncio.run(announce.handle(ev, arg))
    return '\n'.join(ev.sent)


def run_tasks():
    """把起了的后台任务跑完 (任务里又起的也跑)。"""
    while TASKS:
        asyncio.run(TASKS.pop(0))


def game(name, title='示例棋', desc='在棋盘上轮流落子，先连通两侧的人获胜', dev='小明', bind='u1'):
    d = os.path.join(GAMES, name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, 'mygame.cc'), 'w', encoding='utf-8') as f:
        f.write('const GameProperties k_properties {\n'
                + (f'    .name_ = "{title}",\n' if title is not None else '')
                + (f'    .developer_ = "{dev}",\n' if dev is not None else '')
                + (f'    .description_ = "{desc}",\n' if desc is not None else '') + '};\n')
    if bind:
        store.perm_set(name, bind, '昵称')
    return name


def rec(name, **kw):
    store.save_record({'id': f'r{len(store.list_records(1000))}', 'stage': 'deployed', 'folder': '',
                      'deploy_name': name, 'mode': 'archive', 'verdict': 'pass', 'filename': f'{name}.zip',
                      'time': f'{Clock.cur:%Y-%m-%d %H:%M:%S}', 'compile': {'ok': True}, **kw})


def texts(name, user='u1'):
    """这个游戏能选的模板 {模板名: 填好的正文}, 顺序就是编号。"""
    p, _ = announce._props(name)
    return {n: templates.render(t, announce._values(p, user)) for n, t in announce._options(p, user)}


def buttons(name, tpl, user='u1'):
    p, _ = announce._props(name)
    return [[b for b in row['buttons']]
            for row in templates.keyboard(tpl, announce._values(p, user, raw=True))['content']['rows']]


print('\n[1] 内容: 默认模板 + mygame.cc 原文')
fresh_lgt()
game('old')
p, err = announce._props('old')
ck('读得到名字 / 简介 / 开发者', not err and p['name'] == '示例棋' and p['values']['author'] == '小明', (p, err))
INTRO = '\n在棋盘上轮流落子，先连通两侧的人获胜\n'
ck('没有上线记录的老游戏: 给的都不说「新游戏」', texts('old') == {
    '游戏推荐': f'🎮 推荐大家来玩《示例棋》！{INTRO}开发者：小明', '招募开局': f'🎲 有人来一局《示例棋》吗？{INTRO}开发者：小明',
    '征集反馈': f'🧪《示例棋》想听听大家的反馈，欢迎来试玩{INTRO}玩完有建议，可以告诉开发者 小明'}, texts('old'))
game('young')
rec('young', is_new=True)
ck('刚上线的新游戏: 多了「上线」、没有「推荐」', list(texts('young')) == ['新游戏上线', '招募开局', '征集反馈'], texts('young'))
ck('  填好的正文', texts('young')['新游戏上线'] ==
   '🎮 新游戏《示例棋》上线！\n在棋盘上轮流落子，先连通两侧的人获胜\n开发者：小明', texts('young'))
at('2027-02-01 15:00')
ck('上线超过 30 天 → 按老游戏算', '新游戏上线' not in texts('young'))
at('2026-12-24 15:00')
game('updated')
rec('updated')
ck('老游戏刚更新过 → 还是老游戏', '新游戏上线' not in texts('updated'))
game('bare', desc=None, dev=None)
ck('没写简介和开发者 → 那两行整行不出', texts('bare')['游戏推荐'] == '🎮 推荐大家来玩《示例棋》！', texts('bare'))
for text, why in (('加群 123456789 一起玩', '群号'), ('更多见 https://x.example/a', '链接'),
                  ('官网abc.com加入我们', '域名后面紧跟汉字'), ('来 1 2 3-4 5 6 7 一起玩', '拆开写的号码'),
                  ('联系１２３４５６７', '全角数字'), ('来ＱＱ一起玩', '全角字母'), ('加我微信领攻略', '拉人的说法')):
    game('ad', desc=text)
    p, _ = announce._props('ad')
    ck(f'简介带{why} → 去掉那一行', p['values']['desc'] == '' and p['cut'] and p['values']['author'] == '小明', p)
for text in ('掷两枚骰子，先到 1000 分的人获胜', '4-6 人的推理游戏，每局 17 步', '用 0.5 倍速出牌'):
    game('fine', desc=text)
    ck(f'正常简介不误伤: {text[:12]}…', announce._props('fine')[0]['values']['desc'] == text, announce._props('fine')[0])
game('long', desc='很' * 100)
ck('简介过长 → 截断', len(announce._props('long')[0]['values']['desc']) == announce._DESC_MAX)
game('md_x', title='A*B', desc='# 标题 [点我](x) `code`')
got = texts('md_x')['游戏推荐']
ck('正文里的 markdown 语法转义, 换不出标题和链接', '《A\\*B》' in got and '\n\\# 标题 \\[点我\\]' in got, got)
got = buttons('md_x', {'buttons': [[{'text': '{game}', 'data': '/规则 {game} {folder}'}]]})[0][0]
ck('  按钮里用原样的名字', got['render_data']['label'] == 'A*B' and got['action']['data'] == '/规则 A*B md_x', got)
for title, why in ((None, '没写'), ('两 个字', '带空格'), ('坏<b>名', '带尖括号'), ('加群123456', '带号码')):
    game('badname', title=title)
    ck(f'游戏名{why} → 不能用', announce._props('badname')[1] != '', announce._props('badname'))

for name, tpl in templates.DEFAULTS.items():
    btns = buttons('old', tpl)
    ck(f'默认模板「{name}」带两个按钮', [[b['render_data']['label'] for b in row] for row in btns]
       == [['🎮 开始游戏', '📖 查看规则']])
ck('  开始游戏 = 回填 /新游戏 X', btns[0][0]['action'] == {'type': 2, 'permission': {'type': 2}, 'data': '/新游戏 示例棋'})
ck('  查看规则 = 回调 /规则 X', btns[0][1]['action'] == {'type': 1, 'permission': {'type': 2}, 'data': '/规则 示例棋'})

print('\n[1b] 模板: 校验')
B1 = '[[{text: "玩", data: "/新游戏 {game}"}]]'
for scope, content, btn, want in (
        ('all', ' \n ', '', '内容不能为空'), ('all', '很' * 1001, '', '不超过 1000'), ('xx', 'a', '', '适用范围'),
        ('all', '玩《{gmae}》', '', '参数 {gmae} 不存在'), ('all', '玩《{ game }》', '', '参数 { game } 不存在'),
        ('all', 'a', '[[{text: "{名字}"}]]', '参数 {名字} 不存在'), ('all', 'a', '[[{text: "a", data: "{x}"}]]', '参数 {x}'),
        ('all', 'a', '[[{text: "a", link: "https://a.b/{y}"}]]', '参数 {y}'),
        ('all', 'a', '[[{text: "a"}', '格式有误'), ('all', 'a', '[[{text: "a", data: /规则 {game}}]]', '须加引号'),
        ('all', 'a', '"文字"', '按钮格式应为'), ('all', 'a', '[{text: "a"}]', '按钮格式应为'), ('all', 'a', '[[], []]', '按钮格式应为'),
        ('all', 'a', '[["a"]]', '第 1 行第 1 个按钮应写为'), ('all', 'a', '[[{data: "x"}]]', '缺少文字'),
        ('all', 'a', '[[{text: "  "}]]', '缺少文字'), ('all', 'a', '[[{text: "a", data: ""}]]', 'data 为空'),
        ('all', 'a', '[[{text: "a", link: "javascript:alert(1)"}]]', 'link 须以 http'),
        ('all', 'a', '[[{text: "a", type: 3}]]', 'type 仅可为'), ('all', 'a', '[[{text: "a", type: true}]]', 'type 仅可为'),
        ('all', 'a', '[[{text: "a", style: 5}]]', 'style 仅可为'),
        ('all', 'a', '[[{text: "a"}], [{text: "b"}, {text: "c", 颜色: 1}]]', '第 2 行第 2 个按钮不支持字段 颜色'),
        ('all', 'a', str([[{'text': 'a'}]] * 6), '最多 5 行'), ('all', 'a', str([[{'text': 'a'}] * 6]), '每行最多 5 个')):
    tpl, err = templates.parse(scope, content, btn)
    ck(f'{want} ← {(btn or content)[:44].strip()!r}', want in err and not tpl, (tpl, err))
tpl, err = templates.parse('all', '第一行\r\n第二行 ', '')
ck('不带按钮、换行符统一', not err and tpl == {'scope': 'all', 'content': '第一行\n第二行', 'buttons': []}, (tpl, err))
ck('  没有按钮就不带键盘', templates.keyboard(tpl, {}) is None)
tpl, err = templates.parse('new', 'a', '- - {text: "菜单", data: "/菜单", enter: true, reply: true, admin: true, group_id: 7}\n'
                                       '  - {text: "只有文字"}\n- - {text: "看{game}", link: "https://a.b/?q={game}"}')
kb = templates.keyboard(tpl, {'game': 'A&B 棋'})['content']['rows']
acts = [b['action'] for row in kb for b in row['buttons']]
ck('主框架的几种写法都认 (缩进列表 / enter / reply / admin / link / 只写文字)', not err and
   acts == [{'type': 2, 'permission': {'type': 1}, 'data': '/菜单', 'enter': True, 'reply': True},
            {'type': 2, 'permission': {'type': 2}, 'data': '只有文字'},
            {'type': 0, 'permission': {'type': 2}, 'data': 'https://a.b/?q=A%26B%20%E6%A3%8B'}], (err, acts))
ids = [b['id'] for row in kb for b in row['buttons']]
ck('  id 是不重复的数字串, group_id 带上', ids == ['1', '2', '3'] and kb[0]['buttons'][0]['group_id'] == '7', kb)
ck('  链接里的参数编码, 文字里的不编码', kb[1]['buttons'][0]['render_data']['label'] == '看A&B 棋')
ck('  存着的按钮 → 编辑框 → 再解析, 一样', templates.parse('new', 'a', templates.buttons_text(tpl['buttons']))[0] == tpl,
   templates.buttons_text(tpl['buttons']))
tpl = {'content': '{game}\n{desc} / {author}\n完', 'buttons': [[{'text': '{desc}'}, {'text': '玩', 'data': '{game}'}],
                                                             [{'text': '找作者', 'data': '{author}'}]]}
half = {'game': 'G', 'desc': '有', 'author': ''}
ck('用到的参数没有内容 → 那一行、那个按钮不出', templates.render(tpl, half) == 'G\n完'
   and [[b['action']['data'] for b in r['buttons']] for r in templates.keyboard(tpl, half)['content']['rows']] == [['有', 'G']])
ck('  一个按钮都不剩 → 不带键盘', templates.keyboard({'buttons': tpl['buttons'][1:]}, half) is None)

print('\n[2] 时间: 9:00–22:00, 只有今天或往后顺延')
for text, want in (('9:00', (9, 0)), ('09:00', (9, 0)), ('22:00', (22, 0)), ('20：30', (20, 30)),
                   ('8:59', None), ('22:01', None), ('24:00', None), ('12:60', None), ('20', None),
                   ('20:0', None), ('12-25', None), ('明天', None), ('20:00:00', None)):
    ck(f'{text} → {want or "不收"}', announce._parse_time(text) == want, announce._parse_time(text))
now = datetime(2026, 12, 24, 15, 0)
ck('今天还没到 → 从今天起', announce._slots((20, 0), now)[0] == datetime(2026, 12, 24, 20, 0))
ck('今天已经过了 → 从明天起', announce._slots((10, 0), now)[0] == datetime(2026, 12, 25, 10, 0))
ck('正好是现在 → 也算过了', announce._slots((15, 0), now)[0] == datetime(2026, 12, 25, 15, 0))
ck('都不超过 7 天', all(max(announce._slots(t, now)) <= now + timedelta(days=7) for t in ((20, 0), (10, 0))))

print('\n[3] 谁能用; 拒绝的说法不带用户打的字')
fresh_lgt()
game('mine')
game('other', bind='u2')
game('nobody', bind='')
for arg, ev, want in ((P, Ev(), '不存在该游戏目录'), (f'{P}..x', Ev(), '名称不合法'), ('nobody', Ev(), '尚未绑定用户'),
                      ('other', Ev(), '仅该游戏目录的绑定用户'), ('帮助', Ev(), '查看自己可预约的游戏\n/ann\n'),
                      ('HELP', Ev(), '/ann <文件夹名> <模板号> <时间>'), (f'mine 1 20:00 {P}', Ev(), '/ann <文件夹名>'),
                      (f'mine {P}', Ev(), '/ann <文件夹名>')):
    out = say(arg, ev)
    ck(f'「{arg}」→ {want}', want in out and P not in out and not lgt.calls, out)
ck('不在生效范围的群 → 静默', say('mine', Ev(group='g2')) == '')
config.update({'enabled': False})
ck('插件关闭 → 静默', say('mine') == '')
config.update({'enabled': True, 'at_all_enabled': False})
ck('没开 @全体 → 说一句', '尚未开启' in say('mine'))
config.update({'at_all_enabled': True, 'at_all_group': ''})
ck('没填发送群 → 同样当没开启', '尚未开启' in say('mine'))
config.update({'at_all_group': GID})
out = say('mine')
ck('看模板 (文字版): 三个模板、按钮、最近可约、用法', all(x in out for x in (
    '1. 游戏推荐\n> 🎮 推荐大家来玩《示例棋》！\n> 在棋盘上', '\n按钮: 「🎮 开始游戏」「📖 查看规则」\n\n2. 招募开局', '3. 征集反馈',
    '最近可约: 今天 (12-24 周四)', '/ann mine 1 20:00')), out)
ck('  看一下不占名额', not lgt.pending and not store.at_all_get('mine'))
at('2026-12-24 22:00')
ck('  今天过了 22:00 → 最近可约是明天', '最近可约: 明天 (12-25 周五)' in say('mine'))
at('2026-12-24 15:00')
game('adv', desc='加群 123456789')
ck('  简介被去掉时说明原因', '相应的行不会发出' in say('adv') and '123456789' not in say('adv'))

print('\n[3b] 模板画成图发')


class ImgEv(Ev):
    """能发图的事件; ``ret`` 是平台的回应, 给异常就抛出来。"""

    def __init__(self, ret=None):
        super().__init__()
        self.ret, self.images = {'id': 'M1'} if ret is None else ret, []

    async def reply_image(self, img, text=''):
        self.images.append((img, text))
        if isinstance(self.ret, Exception):
            raise self.ret
        return self.ret


DRAWN = []
announce.preview.draw = lambda *a: DRAWN.append(a) or b'PNG'
fresh_lgt()
ev = ImgEv()
say('mine', ev)
title, note, cards = DRAWN[-1]
ck('图文一条发出, 不再另发文字', len(ev.images) == 1 and ev.images[0][0] == b'PNG' and not ev.sent, ev.sent)
text = ev.images[0][1]
ck('  配的文字: 最近可约、怎么约', '《示例棋》有 1 次 @全体' in text and '最近可约: 今天 (12-24 周四)' in text
   and '/ann mine <模板号> <时间>, 如 /ann mine 1 20:00' in text and '推荐大家来玩' not in text, text)
ck('  图里是能选的那几个, 编号一致', title == '《示例棋》的 @全体 模板' and [c[:2] for c in cards]
   == [(1, '游戏推荐'), (2, '招募开局'), (3, '征集反馈')] and cards[1][2].startswith('🎲 有人来一局《示例棋》吗？\n'), DRAWN[-1])
ck('  按钮带上样式', cards[0][3] == [[('🎮 开始游戏', 4), ('📖 查看规则', 1)]], cards[0][3])
ev = ImgEv()
say('md_x', ev)
ck('  图和配的文字都用原样的名字, 不带转义的反斜杠', all('《A*B》' in x and '\\' not in x for x in (
    DRAWN[-1][0], ev.images[0][1], *(c[2] for c in DRAWN[-1][2]))), (DRAWN[-1], ev.images[0][1]))
store.save_templates({'艾特': {'scope': 'all', 'content': '<@{user_id}> 喊你', 'buttons': []}})
say('mine', ImgEv())
ck('  @ 预约人的画成「@你」, 没按钮的也行', DRAWN[-1][2] == [(1, '艾特', '@你 喊你', [])], DRAWN[-1])
for ret, why in ((RuntimeError('网络'), '抛异常'), ({'code': 304023, 'message': 'x'}, '平台报错'), ({}, '没有消息 ID')):
    fresh_lgt()
    ev = ImgEv(ret)
    ck(f'图没发成 ({why}) → 改发文字版', '1. 游戏推荐' in say('mine', ev) and len(ev.images) == 1, ev.sent)
ev = ImgEv()
announce.preview.draw = lambda *a: None
ck('画不了 → 直接文字版', '1. 游戏推荐' in say('mine', ev) and not ev.images)

pen = announce.preview._pen()
if pen:
    import struct

    def size(*texts):
        png = REAL_DRAW('《示例棋》', '说明', [(i, f'模板{i}', x, [[('按钮', 4)]]) for i, x in enumerate(texts, 1)])
        return struct.unpack('>II', png[16:24]) if png[:8] == b'\x89PNG\r\n\x1a\n' else None

    s = {n: size(*['第一行\n第二行'] * n) for n in (1, 2, 3, 4, 5)}
    ck('真画一张: 一行两个, 宽度不变', len({w for w, _ in s.values()}) == 1 and s[1] == s[2] and s[3] == s[4]
       and s[5][1] - s[4][1] == s[4][1] - s[2][1] > 0, s)
    ck('  同一行按高的那张定高', size('短', '一\n二\n三') == size('一\n二\n三', '短') == size('一\n二\n三') != size('短', '短'))
    lines = pen.wrap('一二三四五六七八，九十', 30, 30 * 8 + 5)
    ck('折行: 标点不放行首', lines == ['一二三四五六七八，', '九十'], lines)
    lines = pen.wrap('Hello wonderful world', 30, pen.width('Hello wonderful wo', 30))
    ck('  英文单词不从中间断开', lines == ['Hello wonderful ', 'world'], lines)
    ck('  放不下的一行截断加省略号', pen.fit('一二三四五六', 30, 30 * 4) == '一二三…' and pen.fit('一二', 30, 100) == '一二')
    ck('  表情不当成文字画 (字体里没有会成方框)', all(not isinstance(p, str) or '🎮' not in p for p, _ in pen._parts('🎮 开始', 30)))
    real, announce.preview._draw = announce.preview._draw, lambda *a: 1 / 0
    ck('  画的时候出错 → 不抛出去', REAL_DRAW('x', 'x', []) is None)
    announce.preview._draw = real
else:
    ck.skip('真画一张', '没装 Pillow 或没有中文字体')
real, announce.preview._pen = announce.preview._pen, lambda: None
ck('  没有中文字体 → 不画', REAL_DRAW('x', 'x', []) is None)
announce.preview._pen = real

print('\n[3c] 不带参数: 列出自己的游戏用没用过')
fresh_lgt()
for g in ('l_free', 'l_free2', 'l_book', 'l_used', 'l_off', 'l_wait', 'l_skip', 'l_gone'):
    game(g, bind='u7')
rec('l_skip', verdict='skip')
os.remove(os.path.join(GAMES, 'l_gone', 'mygame.cc'))
os.rmdir(os.path.join(GAMES, 'l_gone'))
setattr(sys, tasks._BOOT_ATTR, ts('2026-12-24 08:00'))
say('l_book 1 20:00', Ev('u7'))
store.at_all_set('l_used', state='used', send_at=ts('2026-12-01 20:00'), target=GID)
store.at_all_set('l_off', state='used')
store.at_all_set('l_wait', new_since=ts('2026-12-24 12:00'))
lgt.calls.clear()
out = say('', Ev('u7'))
ck('按用没用过分组, 约着的带时间', all(f'\n{x}\n' in out for x in (
    '🔵 未使用 (2): l\\_free、l\\_free2', '🟠 已预约 (1): l\\_book (12-24 周四 20:00)', '⏳ 待 LGTBot 重启后可预约 (1): l\\_wait',
    '⚪ 已使用 (2): l\\_off、l\\_used')), out)
ck('  没过审的只报个数, 不报名字; 服务器上没有的不列', '另有 1 个游戏最近一次上传时未开启审核' in out and 'skip' not in out and 'gone' not in out, out)
ck('  不去问 LGTBot, 也不列别人的', not lgt.calls and 'mine' not in out)
ck('  只有一种状态 → 只有那一行', [x[:6] for x in say('', Ev('u2')).split('\n')] == ['📣 @全体 ', '🔵 未使用 ', '> 💡 查看', '> 全部用法'],
   say('', Ev('u2')))
ck('名下没有游戏 → 说怎么才有', '尚无绑定的游戏' in say('', Ev('u9')))

print('\n[4] 预约')
fresh_lgt()
for arg, want in (('mine 0 20:00', '模板号应为 1 到 3'), ('mine 4 20:00', '模板号应为 1 到 3'), (f'mine {P} 20:00', '模板号'),
                  ('mine 1 23:00', '9:00 到 22:00'), ('mine 1 2026-12-25', '9:00 到 22:00')):
    out = say(arg)
    ck(f'「{arg}」→ 拒绝', want in out and P not in out and not lgt.pending, out)
out = say('mine 2 20:00')
item = store.at_all_get('mine')
ck('今天 20:00 还没到 → 约今天', '12-24 周四 20:00' in out and lgt.pending[0]['send_at'] == '2026-12-24 20:00:00', out)
ck('  没顺延就不提顺延', '顺延' not in out, out)
ck('  记账: 已预约 + 在哪约的', item.get('state') == 'booked' and item['task_id'] == 't1'
   and (item['user_id'], item['group_id'], item['appid'], item['target']) == ('u1', 'g1', 'app1', GID), item)
ck('  发的是选的那个模板, 带按钮', lgt.pending[0]['content'].startswith('🎲 有人来一局《示例棋》吗？\n')
   and lgt.pending[0]['keyboard'] == templates.keyboard(templates.DEFAULTS['招募开局'], {'game': '示例棋'})
   and '📝 模板: 招募开局' in out, lgt.pending[0])
ck('  起了一个到点核对的任务', len(TASKS) == 1)
log = store.at_all_log()
ck('  记进发送记录: 谁、哪个游戏、什么内容、什么时候', len(log) == 1 and log[0]['status'] == 'booked'
   and (log[0]['id'], log[0]['folder'], log[0]['title'], log[0]['template'], log[0]['user_id'])
   == ('t1', 'mine', '示例棋', '招募开局', 'u1') and log[0]['content'] == lgt.pending[0]['content']
   and (log[0]['booked_at'], log[0]['send_at']) == (ts('2026-12-24 15:00'), ts('2026-12-24 20:00')), log)
out = say('mine 1 21:00')
ck('已经约过 → 先取消才能改', '预约在 12-24 周四 20:00' in out and '/ann mine 取消' in out and len(lgt.pending) == 1, out)

fresh_lgt()
out = say('mine 1 10:00')
ck('今天 10:00 已过 → 约明天', '12-25 周五 10:00' in out and '顺延' not in out, out)
game('b1'), game('b2'), game('b3')
out = say('b1 1 20:00')
ck('今天空着 → 今天', '12-24 周四 20:00' in out, out)
out = say('b2 1 20:00')
ck('今天、明天都有人约了 → 顺延到后天, 时间不变', '12-26 周六 20:00' in out and '顺延' in out, out)
lgt.direct.add(date(2026, 12, 27))
out = say('b3 1 20:00')
ck('那天已经立即发过 (列表里看不出来) → 接着往后找', '12-28 周一 20:00' in out, out)

fresh_lgt()
config.update({'at_all_gap_days': 3})
say('mine 1 20:00')
out = say('b1 1 20:00')
ck('间隔 3 天: 24 号之后最早是 27 号', '12-27 周日 20:00' in out, out)
lgt.finish('t1', True)
store.at_all_set('mine', **{**store.at_all_get('mine'), 'state': 'used'})
lgt.history.clear()
asyncio.run(lgt.cancel({'task_id': 't2'}))
store.at_all_clear('b1')
out = say('b1 1 20:00')
ck('  LGTBot 历史被挤掉了, 本插件账上用掉的那天也算', '12-27 周日 20:00' in out, out)
config.update({'at_all_gap_days': 9})
ck('间隔大过 7 天 → 说约满了', '7 天均已约满' in say('b2 1 20:00'))
ck('  预览里也说约满了', '7 天均已约满' in say('b2'))
config.update({'at_all_gap_days': 1})
fresh_lgt()
for i in range(7):
    lgt.direct.add(date(2026, 12, 24) + timedelta(days=i))
ck('7 天全被占 → 约满了, 不记账', '7 天均已约满' in say('mine 1 20:00') and not store.at_all_get('mine'))
fresh_lgt()
say('mine 1 16:00')
at('2026-12-24 16:15')
lgt.finish('t1', False, '发送失败')
ck('今天那条没发成 → 今天不算占用', '12-24 周四 20:00' in say('b1 1 20:00'))
fresh_lgt()
real_reserve, tries = lgt.reserve, []


async def just_passed(body):
    tries.append(body)
    return 'bad_send_at' if len(tries) == 1 else await real_reserve(body)


lgt.reserve = just_passed
ck('填的点在请求途中刚好过了 → 接着约明天', '12-25 周五 15:01' in say('mine 1 15:01') and len(tries) == 2)

print('\n[5] 只有一次')
fresh_lgt()
say('mine 1 20:00')
at('2026-12-24 20:30')
lgt.finish('t1', True)
out = say('mine')
ck('发出去了 → 用掉了', '已于 2026-12-24 使用' in out and store.at_all_get('mine')['state'] == 'used', out)
ck('  再约 → 不给', '仅限 1 次' in say('mine 1 21:00') and not lgt.pending)
store.perm_delete('mine')
store.perm_set('mine', 'u3', 'x')
ck('  删绑定再绑给别人 → 还是用过了', '仅限 1 次' in say('mine', Ev('u3')))
store.perm_set('mine', 'u1', 'x')
store.at_all_wait_restart('mine')
ck('  当新游戏重新上线 → 也没有第二次', store.at_all_get('mine')['state'] == 'used')
at('2028-06-01 12:00')
ck('没用过的长期有效', '有 1 次 @全体' in say('b1'))

def logged():
    """发送记录 [(任务号, 状态, 说明)], 新的在前。"""
    return [(r['id'], r['status'], r['detail']) for r in store.at_all_log()]


print('\n[6] 取消')
fresh_lgt()
ck('没约过 → 说没有', '没有预约' in say('mine cancel'))
say('mine 1 20:00')
out = say('mine CANCEL')
ck('取消 → 退回, LGTBot 那边也取消了', '机会已退回' in out and not lgt.pending and not store.at_all_get('mine'), out)
ck('  退回后能再约', '已预约' in say('mine 3 21:00'))
ck('  两次都有记录, 新的在前', logged() == [('t2', 'booked', ''), ('t1', 'cancelled', '预约人取消')], logged())
at('2026-12-24 21:05')
lgt.finish('t2', True)
out = say('mine 取消')
ck('已经发出 → 不能取消, 记成用掉', '已发出, 无法取消' in out and store.at_all_get('mine')['state'] == 'used'
   and logged()[0] == ('t2', 'sent', ''), (out, logged()))
fresh_lgt()
say('mine 1 20:00')
lgt.errors['cancel'] = 'timeout'
out = say('mine cancel')
ck('接口没响应 → 账不动, 可以再试', '无响应' in out and store.at_all_get('mine')['state'] == 'booked', out)

print('\n[7] 到点核对结果')


def booked_then(what):
    fresh_lgt()
    say('mine 1 20:00')
    TASKS.pop().close()
    at('2026-12-24 20:15')
    what()
    asyncio.run(announce._watch('mine', 't1'))
    return store.at_all_get('mine')


item = booked_then(lambda: lgt.finish('t1', True))
ck('发成功 → 用掉, 不打扰', item['state'] == 'used' and not TOLD and logged() == [('t1', 'sent', '')], (item, TOLD))
item = booked_then(lambda: lgt.finish('t1', False, '机器人不是该群管理员，无法 @全体成员'))
gid, text = TOLD[0] if TOLD else ('', '')
ck('没发成 → 退回, 在约的那个群 @ 他说原因', not item and gid == 'g1' and '<@u1>' in text
   and '不是该群管理员' in text and '/ann mine' in text, TOLD)
ck('  记录里也写明原因', logged() == [('t1', 'failed', '机器人不是该群管理员，无法 @全体成员')], logged())
item = booked_then(lambda: lgt.finish('t1', False, ''))
ck('没发成又没给原因 → 说原因不明, 不说成被取消', '原因: 原因不明' in TOLD[0][1] and logged()[0][1:] == ('failed', '原因不明'), TOLD)
item = booked_then(lambda: lgt.pending.clear())
ck('管理员在 LGTBot 取消 → 退回并告诉他', not item and '已被管理员取消' in TOLD[0][1]
   and logged() == [('t1', 'cancelled', '在 LGTBot 侧取消')], (TOLD, logged()))
item = booked_then(lambda: lgt.errors.update(list='network'))
ck('查不到结果 → 账不动, 不乱说', item['state'] == 'booked' and not TOLD and len(lgt.calls) >= announce._CHECK_TRIES
   and logged()[0][1] == 'booked')
fresh_lgt()
say('mine 1 20:00')
TASKS.pop().close()
say('mine cancel')
say('mine 1 21:00')
at('2026-12-24 21:15')
lgt.finish('t2', True)
asyncio.run(announce._watch('mine', 't1'))
ck('核对的是已经取消的那条 → 不动新约的', store.at_all_get('mine').get('task_id') == 't2' and not TOLD)
fresh_lgt()
say('mine 1 20:00')
old_item, real_list = store.at_all_get('mine'), lgt.list


async def rebooked_meanwhile(_):
    store.at_all_set('mine', **{**old_item, 'task_id': 't9'})
    return {'reservations': [], 'history': []}


lgt.list = rebooked_meanwhile
asyncio.run(announce._settle(config.all_config(), 'mine', old_item))
ck('等接口回话的工夫又约了新的 → 不把新的清掉, 旧的那条照样有结果', store.at_all_get('mine').get('task_id') == 't9'
   and logged() == [('t1', 'cancelled', '在 LGTBot 侧取消')], logged())
lgt.list = real_list
fresh_lgt()
say('mine 1 20:00')
lgt.pending.clear()
at('2027-01-10 12:00')
ck('过了一周两边都找不到 → 当已发出, 不白送一次', '仅限 1 次' in say('mine'))
fresh_lgt()
say('mine 1 20:00')
lgt.pending.clear()
out = say('mine')
ck('发 /announce 时发现被取消 → 说明并重新给预览, 不再另外通知', '已被取消, 机会已退回' in out
   and '1. 游戏推荐' in out and not TOLD, (out, TOLD))

print('\n[8] 新游戏: 等 LGTBot 重启')
BOOT = tasks._BOOT_ATTR
fresh_lgt()
setattr(sys, BOOT, ts('2026-12-24 08:00'))
real_store_time = store.time
store.time = types.SimpleNamespace(time=lambda: Clock.cur.timestamp(), strftime=real_time.strftime)
tasks.time = types.SimpleNamespace(time=lambda: Clock.cur.timestamp())
game('newbie')
store.at_all_wait_restart('newbie')         # 上线时由 pending 调用, 先记账后请求重启见 test_pending
out = say('newbie 1 20:00')
ck('重启前约 → 不行', '需待 LGTBot 重启' in out and not lgt.pending, out)
setattr(sys, BOOT, ts('2026-12-24 08:00'))
announce.start()
ck('只是插件热重载 (进程没换) → 还是不行', '需待 LGTBot 重启' in say('newbie') and getattr(sys, BOOT) == ts('2026-12-24 08:00'))
delattr(sys, BOOT)
at('2026-12-24 16:00')
tasks.booted_at()                           # 加载插件时就会记
announce.start()
ck('换了进程 → 重新记启动时刻, 能约了', getattr(sys, BOOT) == ts('2026-12-24 16:00') and '已预约' in say('newbie 1 20:00'))
ck('  重启后不往群里发提醒', not TOLD and len(TASKS) == 1, (TOLD, TASKS))
store.time = real_store_time

fresh_lgt()
say('mine 1 20:00')
TASKS.pop().close()
store.at_all_set('b1', state='used', send_at=ts('2026-12-01 20:00'), target=GID)
announce.start()
ck('重新加载插件 → 接着核对没出结果的预约, 有结果的不管', len(TASKS) == 1 and TASKS[0].__name__ == '_watch')

print('\n[9] 内容审过没有: force 能用, 关闭审核时传的不能')
fresh_lgt()
for name, records, ok, why in (
        ('r_none', [], True, '没有上传记录的老游戏'), ('r_pass', [{}], True, '审核通过'),
        ('r_force', [{'verdict': 'force'}], True, 'force (主人本人)'), ('r_skip', [{'verdict': 'skip'}], False, '关闭审核时上传'),
        ('r_fixed', [{'verdict': 'skip'}, {}], True, '之后又正常过审了'),
        ('r_side', [{'verdict': 'skip'}, {'mode': 'file', 'folder': 'r_side', 'filename': 'rule.md'}], False,
         '之后只过审了别的文件'),
        ('r_main', [{'verdict': 'skip'}, {'mode': 'file', 'folder': 'r_main', 'filename': 'mygame.cc'}], True,
         '之后单独过审了 mygame.cc'),
        ('r_human', [{'verdict': 'skip', 'approved': 1}], True, '没做 AI 审核、但人工复审通过了 (2.0)'),
        ('r_pack', [{'verdict': 'skip'}, {'mode': 'file', 'folder': 'r_pack', 'filename': 'rule.md', 'approved': 1,
                                          'files': ['mygame.cc', 'rule.md']}], True, '之后几个单文件合在一起上线, 里面有 mygame.cc'),
        ('r_rest', [{'verdict': 'skip'}, {'mode': 'file', 'folder': 'r_rest', 'filename': 'rule.md', 'approved': 1,
                                          'files': ['a.h', 'rule.md']}], False, '  里面没有 mygame.cc'),
        ('r_whole', [{'verdict': 'skip'}, {'mode': 'file', 'folder': 'r_whole', 'filename': 'rule.md', 'approved': 1,
                                           'whole': True, 'files': []}], True, '之后单文件并进整包一起上线'),
        ('r_wait', [{'verdict': 'skip'}, {'stage': 'staged'}], False, '新的一份还在等复审'),
        ('r_back', [{}, {'verdict': 'skip', 'compile': {'ok': False}, 'rollback': {'ok': True}}], True,
         '关审核传的那次没编过、已经撤下')):
    game(name, title=P + name)
    for kw in records:
        rec(name, **kw)
    out = say(name)
    ck(f'{why} → {"能用" if ok else "不能用"}', ('1. 游戏推荐' in out) is ok, out)
    if not ok:
        ck('  也不报它的名字', P not in out and '过审后再预约' in out, out)

print('\n[10] 接口出错: 说法固定, 该管理员处理的 @ 开发者')
for code, admin in (('unauthorized', True), ('not_admin', True), ('no_push_permission', True), ('no_api', True),
                    ('bad_request', True), ('bad_keyboard', True), ('group_unknown', True), ('bot_unavailable', False),
                    ('busy', False), ('http', False)):
    fresh_lgt()
    lgt.errors['at-all'] = code
    out = say('mine 1 20:00')
    ck(f'{code} → {"@ 开发者" if admin else "请稍后再试"}', '预约失败' in out and ('<@DEV>' in out) is admin
       and ('稍后再试' in out) is not admin and ('HTTP' in out) is (code == 'http') and not store.at_all_get('mine'), out)
fresh_lgt()
lgt.errors['list'] = 'network'
ck('列表都拿不到 → 不硬约', '无法连接' in say('mine 1 20:00') and not lgt.pending)
ck('  预览照样给', '1. 游戏推荐' in say('mine'))
fresh_lgt()
lgt.errors['at-all'] = 'timeout_but_booked'
out = say('mine 1 20:00')
ck('约上了但回话丢了 → 去列表认出来, 照常记账', '已预约' in out and store.at_all_get('mine').get('task_id') == 't1', out)
fresh_lgt()
lgt.errors['at-all'] = 'timeout'
ck('真没约上 → 报失败, 不记账', '无响应' in say('mine 1 20:00') and not store.at_all_get('mine'))

fresh_lgt()


async def two():
    real = lgt.call

    async def slow(*a, **k):
        await asyncio.sleep(0.05)
        return await real(*a, **k)

    announce._call = slow
    a, b = Ev(), Ev()
    await asyncio.gather(announce.handle(a, 'mine 1 20:00'), announce.handle(b, 'b1 1 20:00'))
    return a.sent, b.sent


a, b = asyncio.run(two())
ck('两条同时来 → 后一条让它稍后再试', '已预约' in a[0] and '正在处理另一条预约' in b[0], (a, b))
announce._call = lgt.call


async def broken(*a, **k):
    raise RuntimeError('炸了')


announce._call = broken
with contextlib.suppress(RuntimeError):
    say('b1 1 20:00')
announce._call = lgt.call
ck('处理时抛异常 → 占位照样放开', announce._busy is False)

print('\n[11] 面板: 发送记录、同步状态、取消与退回')


class Req:
    def __init__(self, body=None):
        self.body = body

    async def json(self):
        return self.body


def panel(fn, body=None):
    import json as _json
    return _json.loads(asyncio.run(fn(Req(body))).body)


def chip(name):
    """权限页上这个游戏的 @全体 状态。"""
    return next(g for u in panel(webapi._get_perms)['users'] for g in u['games'] if g['folder'] == name)['at_all']


def reset(name):
    return panel(webapi._reset_at_all, {'folder': name})


fresh_lgt()
setattr(sys, BOOT, ts('2026-12-24 08:00'))
ck('没用过 → 权限页高亮', chip('mine') == {'state': '', 'text': '未使用'}, chip('mine'))
say('mine 1 20:00')
ck('约了 → 已预约 + 时间', chip('mine') == {'state': 'booked', 'text': '已预约 12-24 周四 20:00'}, chip('mine'))
r = panel(webapi._get_at_all)
row = r['records'][0]
ck('发送记录: 内容、预约人昵称、状态', r['success'] and row['status'] == 'booked'
   and row['username'] == '昵称' and row['content'].startswith('🎮 推荐大家来玩'), row)
TOLD.clear()
r = reset('mine')
ck('取消预约 → LGTBot 那边也取消, 告诉约的人', r['success'] and not lgt.pending and not store.at_all_get('mine')
   and len(TOLD) == 1 and '已被管理员取消' in TOLD[0][1], (r, TOLD))
ck('  返回的就是最新数据', r['records'][0]['status'] == 'cancelled' and r['records'][0]['detail'] == '管理员取消', r['records'])
say('mine 1 20:00')
ck('同一个游戏约了两次 → 两条记录, 只有现在这条是预约中', [x['status'] for x in panel(webapi._get_at_all)['records']] == ['booked', 'cancelled'])
lgt.pending.clear()
ck('在 LGTBot 面板取消的 → 没同步之前照旧显示', chip('mine')['state'] == 'booked')
TOLD.clear()
r = panel(webapi._sync_at_all)
ck('  点同步 → 退回、记下来、告诉约的人', r['count'] == {'cancelled': 1} and r['records'][0]['detail'] == '在 LGTBot 侧取消'
   and chip('mine')['state'] == '' and len(TOLD) == 1 and '<@u1>' in TOLD[0][1], (r, TOLD))
ck('  没有等结果的 → 空', panel(webapi._sync_at_all)['count'] == {} and len(TOLD) == 1)

fresh_lgt()
for g, when in (('mine', '20:00'), ('b1', '20:00'), ('b2', '20:00')):
    say(f'{g} 1 {when}')
for c in TASKS:
    c.close()
TASKS.clear()
at('2026-12-25 20:15')
lgt.finish('t1', True)
lgt.finish('t2', False, '错过了发送时间')
r = panel(webapi._sync_at_all)
ck('同步: 发出 / 没发成 / 还没到时间各归各', r['count'] == {'sent': 1, 'failed': 1, 'pending': 1}
   and [x['status'] for x in r['records']] == ['booked', 'failed', 'sent'], r)
ck('  只通知没发成的那个', len(TOLD) == 1 and '错过了发送时间' in TOLD[0][1], TOLD)
lgt.errors['list'] = 'network'
ck('LGTBot 连不上 → 说查不到, 账不动', panel(webapi._sync_at_all)['count'] == {'unknown': 1}
   and store.at_all_get('b2')['state'] == 'booked')

fresh_lgt()
say('mine 1 20:00')
at('2026-12-24 20:15')
lgt.finish('t1', False, '发送失败')


async def both():
    """两边都在等接口回话时才算真的撞上, 所以接口要慢一点。"""
    inside = []

    async def slow(*a, **k):
        inside.append(1)
        await asyncio.sleep(0.05)
        return await lgt.call(*a, **k)

    announce._call = slow
    await asyncio.gather(announce.sync(), TASKS.pop(0))
    announce._call = lgt.call
    return len(inside)


n = asyncio.run(both())
ck('手动同步与到点核对赶在一起 → 只通知一遍', n == 2 and len(TOLD) == 1 and not store.at_all_get('mine'), (n, TOLD))
store.at_all_log_done('t1', 'cancelled', '后到的说法')
ck('  记录里有了结果就不再改', logged() == [('t1', 'failed', '发送失败')], logged())

fresh_lgt()
say('mine 1 20:00')
at('2026-12-24 20:01')
lgt.finish('t1', True)
TOLD.clear()
r = reset('mine')
ck('点取消时刚好发出去了 → 不还回去, 说清楚, 数据照样给', not r['success'] and '已发出, 无法取消' in r['error']
   and store.at_all_get('mine')['state'] == 'used' and r['records'][0]['status'] == 'sent' and not TOLD, r)
ck('用掉的 → 已使用 + 日期', chip('mine') == {'state': 'used', 'text': '已使用 2026-12-24'}, chip('mine'))
fresh_lgt()
ck('没有预约的点取消 → 说明', not reset('mine')['success'])
fresh_lgt()
say('mine 1 20:00')
at('2026-12-24 20:12')
lgt.finish('t1', False, '发送失败')
r = reset('mine')
ck('点取消时才知道没发成 → 照样退回, 告诉约的人的是真原因', r['success'] and not store.at_all_get('mine')
   and len(TOLD) == 1 and '发送失败' in TOLD[0][1] and '取消' not in TOLD[0][1], (r, TOLD))
fresh_lgt()
say('b1 1 20:00')
store.at_all_set('mine', new_since=ts('2026-12-24 12:00'))
r = panel(webapi._get_at_all)
ck('新游戏等重启 → 两页都写明, 约好的不混进来', chip('mine') == {'state': 'waiting', 'text': '待 LGTBot 重启后可用'} and r['waiting'] == ['mine'], r['waiting'])
ck('  可以提前放开', reset('mine')['waiting'] == [] and chip('mine')['state'] == '' and not TOLD)
say('mine 1 21:30')
lgt.errors['cancel'] = lgt.errors['list'] = 'network'
ck('LGTBot 连不上 → 取消报错且账不动', '无法连接' in reset('mine')['error'] and store.at_all_get('mine')['state'] == 'booked')

def set_used(name, used, user='u1'):
    """权限弹窗里点了移除 / 加回, 再点保存。"""
    return panel(webapi._save_perm, {'folder': name, 'user_id': user, 'at_all_used': used})


print('\n[11a] 权限弹窗: 移除与加回, 点保存才生效')
fresh_lgt()
r = set_used('mine', True)
ck('移除权限 → 就是已使用, 没有日期, 不打扰群里', r['success'] and chip('mine') == {'state': 'used', 'text': '已使用'}
   and not TOLD and not lgt.calls, (r, chip('mine')))
ck('  没动过这一项的保存不影响它', panel(webapi._save_perm, {'folder': 'mine', 'user_id': 'u1'})['success'] and chip('mine')['state'] == 'used')
ck('  约不了, 也说不出哪天用的', all('的 @全体 已使用, 每个游戏' in say(f'mine{x}') for x in ('', ' 1 20:00')) and not lgt.pending, say('mine'))
ck('  没真的发过 → 不占那天的名额', '12-24 周四 20:00' in say('b1 1 20:00'))
ck('  发送记录里没有它', [x['folder'] for x in panel(webapi._get_at_all)['records']] == ['b1'])
store.at_all_wait_restart('mine')
ck('  重新上线也不会自己恢复', chip('mine')['state'] == 'used')
ck('加回来 → 又能约', set_used('mine', False)['success'] and chip('mine')['state'] == '' and '已预约' in say('mine 1 20:00'))
for used in (True, False):
    r = set_used('mine', used, user='u2')
    ck(f'约着的点{"移除" if used else "加回"} → 让先取消, 绑定也不改', not r['success'] and '先取消' in r['error']
       and store.at_all_get('mine')['state'] == 'booked' and store.perm_get('mine')['user_id'] == 'u1', r)
store.at_all_set('mine', state='used', send_at=ts('2026-12-01 20:00'), target=GID, task_id='t0')
ck('真发过的再存一次已使用 → 不把日期冲掉', set_used('mine', True)['success'] and chip('mine')['text'] == '已使用 2026-12-01')
ck('  真发过的也能加回来', set_used('mine', False)['success'] and chip('mine')['state'] == '')
store.at_all_set('mine', new_since=ts('2026-12-24 12:00'))
ck('等重启的新游戏也能移除', set_used('mine', True)['success'] and store.at_all_get('mine') == {'state': 'used'}
   and panel(webapi._get_at_all)['waiting'] == [])

print('\n[11b] 面板: 模板增删改, 用户那边跟着变')


def tpl_names():
    return [t['name'] for t in panel(webapi._get_at_all)['templates']]


def save(orig, name, scope='all', content='玩《{game}》', btn=B1):
    return panel(webapi._save_template, {'orig': orig, 'name': name, 'scope': scope, 'content': content, 'buttons': btn})


fresh_lgt()
r = panel(webapi._get_at_all)
ck('没改过 → 列出默认的四个, 带编辑框里的写法与预览', tpl_names() == list(templates.DEFAULTS)
   and r['templates'][0]['buttons'].startswith('[[{text: "🎮 开始游戏", data: "/新游戏 {game}", style: 4},\n  {text: "📖')
   and '示例棋' in r['templates'][0]['preview']['content'] and r['templates'][0]['scope'] == 'new', r['templates'][0])
ck('  打开页面不落盘', not os.path.exists(store.TEMPLATES_FILE))
ck('  参数与范围的说明也由后端给', [p['key'] for p in r['params']] == ['game', 'desc', 'author', 'folder', 'user_id']
   and r['scopes'] == {'all': '全部游戏', 'new': '仅新游戏', 'old': '仅已有游戏'}, (r['params'], r['scopes']))
r = panel(webapi._preview_template, {'scope': 'all', 'content': '{desc}<@{user_id}>', 'buttons': B1})
ck('边写边预览', r['success'] and r['preview'] == {'content': '在棋盘上轮流落子，先连通两侧的人获胜<@OPENID>',
   'buttons': [[{'text': '玩', 'data': '/新游戏 示例棋', 'kind': '填入输入框'}]]}, r)
r = panel(webapi._preview_template, {'scope': 'all', 'content': '{x}', 'buttons': ''})
ck('  写错了 → 说哪里错', not r['success'] and '参数 {x} 不存在' in r['error'] and not os.path.exists(store.TEMPLATES_FILE), r)
ck('新增 → 排在最后', save('', '  周末  特供 ')['success'] and tpl_names() == [*templates.DEFAULTS, '周末 特供'], tpl_names())
out = say('mine')
ck('  用户马上看得到, 按钮不一样就各写各的', '4. 周末 特供\n> 玩《示例棋》\n按钮: 「玩」' in out
   and out.count('「🎮 开始游戏」') == 3, out)
say('mine 4 20:00')
ck('  也选得到', lgt.pending[0]['content'] == '玩《示例棋》' and store.at_all_log()[0]['template'] == '周末 特供', lgt.pending)
ck('改内容 → 编号不变', save('招募开局', '招募开局', content='改过的')['success'] and tpl_names()[2] == '招募开局'
   and list(texts('mine').values())[1] == '改过的', tpl_names())
ck('改名 → 还在原来的位置', save('招募开局', '开一局', content='改过的')['success'] and tpl_names()[2] == '开一局', tpl_names())
ck('限定给新游戏 → 老游戏看不到', save('开一局', '开一局', scope='new')['success'] and '开一局' not in texts('mine')
   and '开一局' in texts('young'), texts('young'))
for body, want in ((('', '征集反馈'), '已存在同名'), (('开一局', '征集反馈'), '已存在同名'), (('没有的', '新名'), '已不存在'),
                   (('', ''), '模板名不能为空'), (('', '很' * 21), '模板名不能为空')):
    before = tpl_names()
    r = save(*body)
    ck(f'{body} → {want}', not r['success'] and want in r['error'] and tpl_names() == before, r['error'])
ck('写错的存不进去', '参数 {x} 不存在' in save('开一局', '开一局', content='{x}')['error'])
ck('删除', panel(webapi._delete_template, {'name': '开一局'})['success'] and '开一局' not in tpl_names())
ck('  再删一次 → 说已经不在了', '已不存在' in panel(webapi._delete_template, {'name': '开一局'})['error'])
ck('  约好的那条不受影响', '玩《示例棋》' in lgt.pending[0]['content'] and store.at_all_get('mine')['state'] == 'booked')
for n in tpl_names():
    panel(webapi._delete_template, {'name': n})
ck('全删光 → 默认的不会自己回来, 用户约不了', tpl_names() == [] and '暂无该游戏可用的模板' in say('b1')
   and '暂无该游戏可用的模板' in say('b1 1 20:00') and len(lgt.pending) == 1)
os.remove(store.TEMPLATES_FILE)
panel(webapi._delete_template, {'name': '游戏推荐'})        # 从默认的里面删, 不能把默认的那份改掉
os.remove(store.TEMPLATES_FILE)
ck('  在「数据文件」页删掉模板文件 → 回到默认的四个', tpl_names() == ['新游戏上线', '游戏推荐', '招募开局', '征集反馈'], tpl_names())

print('\n[12] 真的发 HTTP')
from aiohttp import web                                                    # noqa: E402

SEEN = []


async def http_case():
    async def h(request):
        SEEN.append((request.method, request.path, dict(request.query), request.headers.get('Authorization'),
                     await request.json() if request.can_read_body else None))
        kind = request.query.get('group_openid') or 'ok'
        if kind == 'html':
            return web.Response(status=502, text='<html>bad gateway</html>')
        if kind == 'full':
            return web.json_response({'success': False, 'error': 'x', 'code': 'at_all_limit'}, status=429)
        if kind == 'down':                  # 话没说完就断开; 不用关掉的端口试, Windows 上要干等 2 秒
            request.transport.close()
        return web.json_response({'success': True, 'task_id': 'T'})

    app = web.Application()
    app.router.add_post(announce._PATH, h)
    app.router.add_get(announce._PATH + '/list', h)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    cfg = {'compile_url': f'http://127.0.0.1:{port}', 'compile_key': 'KEY'}
    out = {k: await announce._list(cfg, k) for k in ('ok', 'html', 'full')}
    out['post'] = await announce._call(cfg, 'POST', announce._PATH, {'a': '中文'})
    out['old'] = await announce._call(cfg, 'POST', announce._PATH + '/cancel', {'task_id': 'x'})
    out['down'] = await announce._list(cfg, 'down')
    await runner.cleanup()
    out['bad'] = await announce._list({'compile_url': '没有协议头'}, 'ok')
    return out


announce._call = REAL_CALL
r = asyncio.run(http_case())
ck('列表: GET + 群号走 URL 参数 + 带 token', SEEN[0] == ('GET', announce._PATH + '/list', {'group_openid': 'ok'},
                                                 'Bearer KEY', None) and r['ok']['ok'], SEEN[0])
ck('预约: POST JSON', SEEN[3][0] == 'POST' and SEEN[3][4] == {'a': '中文'} and r['post']['data']['task_id'] == 'T', SEEN[3])
ck('错误码原样取出', not r['full']['ok'] and r['full']['code'] == 'at_all_limit', r['full'])
ck('旧版 LGTBot 没有这个路由 → no_api', r['old']['code'] == 'no_api', r['old'])
ck('回的不是 JSON → 只记状态码', r['html'] == {'ok': False, 'code': 'http', 'status': 502, 'data': {}}, r['html'])
ck('连不上 / 地址写错 → 各有归类', r['down']['code'] == 'network' and r['bad']['code'] == 'misconfig', (r['down'], r['bad']))

print('\n[13] 注册与帮助')
src = io.open(os.path.join(_env.TEST_ENV, 'main.py'), encoding='utf-8').read()
m = re.search(r"@handler\(r'([^']*announce[^']*)'[\s\S]*?\)\nasync def (\w+)", src)
ck('main.py 注册了 /announce, 只在群里, 不限主人', m and 'group_only=True' in m[0] and 'owner_only' not in m[0])
hits = {t: (re.match(m[1], t) or [None, None])[1] for t in (
    '/announce', 'announce x', '/announce x 1 20:00', '/ann', '/ann x 1 20:00', '/宣传', '/宣传 x 取消')}
ck('  两个简写都认, 参数取得到', hits == {'/announce': None, 'announce x': 'x', '/announce x 1 20:00': 'x 1 20:00', '/ann': None,
                                '/ann x 1 20:00': 'x 1 20:00', '/宣传': None, '/宣传 x 取消': 'x 取消'}, hits)
ck('  不带斜杠的简写、别的词都不认', not [t for t in ('ann', 'ann x', '宣传', '宣传 一下这个游戏', '/annx', '/announcement', '/宣传一下')
                             if re.match(m[1], t)])
ck('  加载插件时接着核对预约', re.search(r'async def _on_load\(\):[\s\S]*?announce\.start\(\)[\s\S]*?async def _on_unload', src))
ck('/upload help 开了才列出来', '/ann [文件夹名]' in flow.usage())
config.update({'at_all_enabled': False})
ck('  没开就不列', '/ann' not in flow.usage())
ck('默认是关的, 间隔默认 1 天', config.DEFAULTS['at_all_enabled'] is False and config.DEFAULTS['at_all_gap_days'] == 1)

for c in TASKS:
    c.close()

ck.done()
