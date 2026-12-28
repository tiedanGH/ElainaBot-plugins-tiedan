# -*- coding: utf-8 -*-
"""只能上传自己发的群文件 (1.22.0) —— quoted.is_own 认人, flow.handle 拦人。

QQ 不给被引用消息的发送者, 只给它的索引。这里按实测的结构造索引: 96 字节, 第 1 块随消息变,
第 2~3 块是发送者, 其余是群 (见 quoted.py「文件是谁发的」)。框架的消息日志用内存 SQLite 顶替,
查询语句是真跑的。

要守住的:
1. 索引: 发送者那段相同就是本人; 长度不认识、群那段对不上 (格式变了) 一律不下结论;
2. 日志: 同一条消息, 或文件名与大小都一样的才算; 引用这个文件的人、别的群、bot 自己发的不算;
3. 引用里套着的引用是另一条消息, 不能算到外层头上;
4. 别人发的、认不出的都拒收: 不起任务、不建记录、不占「同时只处理一个」的位子; force 不受限。
"""
import asyncio
import base64
import glob
import hashlib
import json
import os
import sqlite3
import sys
import time
from datetime import date, timedelta

import _env

store, config, flow, quoted = _env.boot('store', 'config', 'flow', 'quoted')
ck = _env.Checker()
store.init()

GAMES = os.path.join(_env.SANDBOX, 'games')
os.makedirs(os.path.join(GAMES, 'old_game'), exist_ok=True)
config.update({'upload_dir': GAMES, 'enabled': True, 'allowed_groups': ['g1'], 'required_files': []})
store.perm_set('old_game', 'me', '我')
NAME, SIZE = 'my_game.zip', 1234


# ---------- 造索引与事件 ----------

def blocks(n, *seed):
    raw = b''.join(hashlib.sha256(repr((seed, i)).encode()).digest() for i in range(n))
    return raw[:16 * n]


def idx(msg, user, group='g1', key='k1'):
    """消息索引: 同一把密钥下, 同一个人 (群) 的那几块总是一样的。"""
    raw = blocks(1, key, 'msg', msg) + blocks(2, key, 'user', user) + blocks(3, key, 'group', group)
    return 'REFIDX_' + base64.b64encode(raw).decode()


def short(raw):
    return 'REFIDX_' + base64.b64encode(raw).decode()


def att(name=NAME, size=SIZE):
    return {'content_type': 'file', 'filename': name, 'size': size, 'url': 'https://f.qq.com/x?a=1&b=2'}


def quote(user, msg='file', index=None, **kw):
    """被引用的群文件消息 (官方 MsgElement: 没有作者字段)。"""
    return {'msg_idx': idx(msg, user) if index is None else index, 'message_type': 103,
            'content': '', 'attachments': [att(**kw)]}


class Ev:
    group_id, username, appid, content = 'g1', '我', '1000', '/upload'
    event_type, message_scene = 'GROUP_MESSAGE_CREATE', {}

    def __init__(self, *elements, user='me', index=None, attachments=()):
        self.user_id = user
        self.message_reference_id = idx('cmd', user) if index is None else index
        self.msg_elements, self.attachments = list(elements), list(attachments)
        self.sent = []

    async def reply(self, text):
        self.sent.append(text)
        return {'id': 'm'}

    async def send_to_group(self, gid, text):
        self.sent.append(text)


# ---------- 框架的消息日志 ----------

class Log:
    """按天分库, 与框架一样只有 query 这一个入口。"""

    def __init__(self):
        self.days, self.asked, self.broken = {}, 0, False

    def add(self, user, index='', files=(att(),), group='g1', ago=0, direction='receive',
            elements=(), raw=True):
        day = (date.today() - timedelta(days=ago)).isoformat()
        if day not in self.days:
            self.days[day] = sqlite3.connect(':memory:', check_same_thread=False)
            self.days[day].execute('CREATE TABLE log (id INTEGER PRIMARY KEY, reference_id TEXT, '
                                   'user_id TEXT, group_id TEXT, raw_message TEXT, direction TEXT)')
        d = {'author': {'member_openid': user}, 'group_openid': group,
             'attachments': list(files), 'msg_elements': list(elements)}
        self.days[day].execute(
            'INSERT INTO log (reference_id, user_id, group_id, raw_message, direction) VALUES (?,?,?,?,?)',
            (index, user, group, json.dumps({'t': 'GROUP_MESSAGE_CREATE', 'd': d}, ensure_ascii=False)
             if raw else '', direction))

    def query(self, log_type, sql, params=(), date=None):
        self.asked += 1
        if self.broken:
            raise RuntimeError('库坏了')
        con = self.days.get(date)
        if con is None:
            return []
        cur = con.execute(sql, params)
        return [dict(zip([c[0] for c in cur.description], r)) for r in cur.fetchall()]


LOG = Log()


class App:
    @staticmethod
    def get_bot(appid):
        return type('Bot', (), {'log_service': LOG}) if appid == '1000' else None


def fresh_log():
    global LOG
    LOG = Log()
    sys.modules['core.application'].get_app = lambda: App
    return LOG


def own(ev):
    ref = quoted.extract_file_ref(ev, allow_any=True)
    return asyncio.run(quoted.is_own(ev, ref))


print('\n[1] 用消息索引认人')
log = fresh_log()
ck('引用自己发的文件 → 是', own(Ev(quote('me'))) is True)
ck('  用不着查日志', log.asked == 0, log.asked)
ck('引用别人发的文件 → 不是', own(Ev(quote('other'))) is False)
ck('密钥换过也不影响 (两个索引是同一时刻生成的)',
   own(Ev({**quote('me'), 'msg_idx': idx('file', 'me', key='k2')}, index=idx('cmd', 'me', key='k2'))) is True)
ck('  换了密钥照样认得出别人',
   own(Ev({**quote('x'), 'msg_idx': idx('file', 'other', key='k2')}, index=idx('cmd', 'me', key='k2'))) is False)
ck('直接附在指令消息上的 → 是', own(Ev(attachments=[att()])) is True)

print('\n[2] 索引看不出来的, 不下结论')
raw96 = blocks(1, 'a') + blocks(2, 'me') + blocks(3, 'g')
for why, index in (('没有索引', ''), ('旧格式 (32 字节)', short(blocks(2, 'x'))),
                   ('更长的新格式 (112 字节)', short(raw96 + blocks(1, 'z'))),
                   ('多选引用的临时索引', 'TMP_0f9c-11'), ('不是 base64', 'REFIDX_' + '*' * 128),
                   ('只有前缀', 'REFIDX_')):
    ck(f'{why} → 认不出', own(Ev(quote('me', index=index))) is None)
    ck('  指令消息自己的索引是这样也一样', own(Ev(quote('me'), index=index or 'x')) is None)
# 旧格式的第 2 块人人一样: 两边都是旧格式时, 不看长度就会把所有人当成同一个人
for why, tail in (('旧格式', b''), ('更长的新格式', blocks(5, 'same'))):
    a, b = (short(blocks(1, m) + blocks(1, 'const') + tail) for m in ('cmd', 'file'))
    ck(f'两边都是{why} → 认不出, 不当成同一个人', own(Ev(quote('other', index=b), index=a)) is None)
ck('群那段对不上 (多半是格式又变了) → 认不出, 不说是别人发的',
   own(Ev(quote('me', index=idx('file', 'me', group='g2')))) is None)
ck('  每块都随机 (换了加密方式) → 认不出',
   own(Ev(quote('me', index=short(os.urandom(96))), index=short(os.urandom(96)))) is None)

print('\n[3] 引用里套着的引用是另一条消息')
mine = {'msg_idx': idx('talk', 'me'), 'message_type': 103, 'content': '看这个'}
ck('自己的话里引用了别人的文件 → 不是自己的', own(Ev({**mine, 'msg_elements': [quote('other')]})) is False)
ck('  里层没带索引 → 认不出, 不算到外层头上',
   own(Ev({**mine, 'msg_elements': [{'content': '', 'attachments': [att()]}]})) is None)
ck('  里层是自己发的 → 是', own(Ev({**mine, 'msg_elements': [quote('me')]})) is True)
ck('  套在别的字段里也按里层自己的索引', own(Ev({**mine, 'nodes': [quote('other')]})) is False)

print('\n[4] 索引看不出来时查框架的消息日志')
UNKNOWN = short(blocks(2, 'old'))        # 不认识的格式, 只能靠日志


def by_log(user='me', index=UNKNOWN, **kw):
    return own(Ev(quote('x', index=index, **kw), user=user, index='x'))


log = fresh_log()
log.add('other', index=UNKNOWN)
log.add('me', files=())
ck('同一条消息是别人发的 → 不是', by_log() is False)
ck('  发的人自己来 → 是', by_log(user='other') is True)
log = fresh_log()
log.add('other', index=UNKNOWN)
log.add('me')
ck('同一条消息找得到时以它为准, 不看谁还发过同样的文件', by_log() is False)
log = fresh_log()
log.add('me', index='REFIDX_not_this')
ck('索引对不上, 文件名与大小都一样 → 是', by_log() is True)
ck('  别人来引用 → 不是', by_log(user='other') is False)
ck('  大小不同 → 认不出', by_log(size=SIZE + 1) is None)
ck('  名字不同 → 认不出', by_log(name='my_game2.zip') is None)
log = fresh_log()
log.add('me', index='REFIDX_cmd', files=(), elements=[quote('other')])
ck('只是引用过这个文件的人, 不算发过', by_log() is None)
log.add('me', files=[att('else.zip')], elements=[quote('other')])
ck('  他自己带的是另一个一样大的文件, 也不算', by_log() is None)
log = fresh_log()
log.add('me', group='g2')
ck('在别的群发的不算', by_log() is None)
log = fresh_log()
log.add('me', direction='send')
ck('bot 自己发的消息不算 (那一栏记的是收信人)', by_log() is None)
weird = '我的 "游戏"_v1%\\.zip'
log = fresh_log()
log.add('me', files=[att(weird)])
ck('文件名带引号、反斜杠、下划线、百分号也找得到', by_log(name=weird) is True)
log = fresh_log()
log.add('me', files=[att('myXgame.zip')])
ck('  下划线不当通配符', by_log() is None)
log = fresh_log()
log.add('me', ago=6)
ck('6 天前发的找得到', by_log() is True)
log = fresh_log()
log.add('me', ago=quoted._LOG_DAYS)
ck('  再早就不找了', by_log() is None)
log = fresh_log()
log.add('me', index=UNKNOWN, raw=False)
ck('框架没开「记录原始消息」: 同一条消息照样认得出', by_log() is True)
ck('  只能靠文件名的认不出', by_log(index='REFIDX_else') is None)
log = fresh_log()
log.add('me', index='', files=[att(size=9)])
ck('两边都没有索引, 不算同一条消息', by_log(index='') is None)

print('\n[5] 索引说不是, 日志里却有本人发的 → 听日志的; 日志查不了 → 只看索引')
log = fresh_log()
log.add('me')
ck('本人发过同名同大小的文件 → 是', own(Ev(quote('other'))) is True)
log = fresh_log()
log.broken = True
ck('日志查询抛异常: 索引说不是 → 不是', own(Ev(quote('other'))) is False and log.asked)
ck('  索引也看不出来 → 认不出', by_log() is None)
sys.modules['core.application'].get_app = lambda: None
ck('拿不到框架实例 → 只看索引', own(Ev(quote('other'))) is False and by_log() is None)

print('\n[6] /upload 入口')


def handle(ev, argline='', force=False):
    """返回 (群消息, 有没有起后台任务)。"""
    saved, spawned = flow._spawn, []
    flow._spawn = lambda coro: (coro.close(), spawned.append(1))[1]
    try:
        asyncio.run(flow.handle(ev, argline, force))
        busy = flow._busy
    finally:
        flow._spawn, flow._busy = saved, False
    ck_busy.append(busy == bool(spawned))
    return ev.sent, bool(spawned)


def diags():
    return sorted(glob.glob(os.path.join(store.DIAG_DIR, '*.json')))


ck_busy = []
fresh_log()
said, ran = handle(Ev(quote('me')))
ck('自己发的压缩包 → 受理', ran and not said, said)
said, ran = handle(Ev(quote('me', name='rule.md')), 'old_game')
ck('自己发的单文件 → 受理', ran and not said, said)
for argline, name, why in (('', NAME, '压缩包'), ('old_game', 'rule.md', '单文件')):
    said, ran = handle(Ev(quote('other', name=name)), argline)
    ck(f'别人发的{why} → 拒收', not ran and len(said) == 1 and '只能上传自己发的群文件' in said[0], said)
said, ran = handle(Ev(quote('other', name='x.py')), 'old_game')
ck('  排在看文件名的那些检查之前', '只能上传自己发的群文件' in said[0], said)
ck('  不建记录, 也不留诊断', not store.list_records(10) and not diags(), diags())
said, ran = handle(Ev(quote('other')), force=True)
ck('force 不受限', ran and not said, said)

said, ran = handle(Ev(quote('me', index='TMP_1')))
ck('认不出 → 拒收, 请他重发文件', not ran and len(said) == 1 and '未能识别当前文件发送人' in said[0]
   and '重新发到群里再引用' in said[0], said)
saved = diags()
ck('  原始载荷留下诊断, 不建记录', len(saved) == 1 and not store.list_records(10)
   and json.load(open(saved[0], encoding='utf-8'))['msg_elements'][0]['msg_idx'] == 'TMP_1', saved)
LOG.add('me', index='REFIDX_again')
said, ran = handle(Ev(quote('me', index='TMP_1')))
ck('  重发之后日志里有了 → 受理', ran and not said, said)

ev = Ev(quote('other'))
ev.group_id = 'g9'
said, ran = handle(ev)
ck('不在生效范围的群照旧静默', not ran and not said, said)
said, ran = handle(Ev(), 'help')
ck('帮助不用引用文件, 里面写明要引用自己发的', len(said) == 1 and '自己发的群文件' in said[0], said)
said, ran = handle(Ev())
ck('没引用文件 → 还是原来的提示', len(said) == 1 and '未检测到文件' in said[0], said)
ck('只有真起了任务才占「同时只处理一个」的位子', all(ck_busy), ck_busy)

print('\n[7] 查日志不能卡住别的消息')


class Slow(Log):
    def query(self, *a, **k):
        time.sleep(0.05)
        return []


async def ticks():
    """查日志期间, 事件循环还能不能干别的。"""
    global LOG
    LOG, n = Slow(), 0
    sys.modules['core.application'].get_app = lambda: App
    ev = Ev(quote('other'))
    task = asyncio.ensure_future(quoted.is_own(ev, quoted.extract_file_ref(ev, allow_any=True)))
    while not task.done():
        await asyncio.sleep(0.01)
        n += 1
    return n


n = asyncio.run(ticks())
ck('放在线程里查, 事件循环照转', n >= 10, n)

ck.done()
