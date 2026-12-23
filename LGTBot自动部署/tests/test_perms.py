# -*- coding: utf-8 -*-
"""目录绑定按人汇总 (1.21.0) —— store.perm_* 与面板「权限管理」页。

要守住的:
1. 一个人只有一个昵称: 绑新游戏、面板改昵称、上传时换了昵称, 名下的一起变; 没给昵称就沿用已有的;
2. 以前各存各的旧数据照样能用: 显示取最近一条绑定的昵称;
3. 昵称没变不写盘, 写不进去不耽误上传;
4. 面板按人归类, 游戏多的在前, 每个目录带 @全体 状态; 改绑只动那一个目录的归属。
"""
import asyncio
import json
import os
import types

import _env

store, config, flow, webapi = _env.boot('store', 'config', 'flow', 'webapi')
ck = _env.Checker()
store.init()


def disk():
    with open(store.PERMS_FILE, encoding='utf-8') as f:
        return json.load(f)


def names(user=None):
    """{目录: 昵称}; 给了 ``user`` 就只看这个人名下的。"""
    return {k: v.get('username') for k, v in disk().items()
            if isinstance(v, dict) and user in (None, v.get('user_id'))}


print('\n[1] 一个人一个昵称')
store.perm_set('g_a', 'u1', '小明')
store.perm_set('g_b', 'u1', '')
ck('没给昵称 → 沿用这个人已有的', names() == {'g_a': '小明', 'g_b': '小明'}, names())
store.perm_set('g_x', 'u2', '')
ck('  本来就没有 → 空着', names()['g_x'] == '')
store.perm_set('g_c', 'u1', '大明')
ck('绑新游戏时昵称变了 → 名下的一起变, 别人的不动', names() == {'g_a': '大明', 'g_b': '大明', 'g_c': '大明', 'g_x': ''}, names())
ck('绑定的样子没变 (旧版本插件也读得懂)', set(disk()['g_a']) == {'user_id', 'username', 'time'} and store.perm_get('g_a')['user_id'] == 'u1')
before = disk()['g_a']['time']
ck('perm_rename: 换了 → 都改', store.perm_rename('u1', ' 老明 ') and names()['g_a'] == names()['g_c'] == '老明' and names()['g_x'] == '')
ck('  绑定时间不变', disk()['g_a']['time'] == before)
stat = os.stat(store.PERMS_FILE).st_mtime_ns
ck('  没变 / 昵称是空的 / 没绑过目录 / 没有 id → 不写盘', not any((
    store.perm_rename('u1', '老明'), store.perm_rename('u1', '  '), store.perm_rename('u9', '路人'), store.perm_rename('', '老明')))
   and os.stat(store.PERMS_FILE).st_mtime_ns == stat)
store.perm_set('g_c', 'u2', '')
ck('改绑给别人 → 用那个人的昵称, 不带上一位的', names()['g_c'] == '' and names()['g_a'] == '老明', names())
data = disk()
data['g_a']['time'] = data['g_c']['time'] = '2026-01-02 03:04:05'
store._save_json(store.PERMS_FILE, data)
store.perm_set('g_a', 'u1', '小小明')
store.perm_set('g_c', 'u1', '')
ck('没换人 (只改昵称、只存一遍) → 绑定时间不动; 换了人才重新记', disk()['g_a']['time'] == '2026-01-02 03:04:05'
   and disk()['g_c']['time'] > '2026-01-02 03:04:05', disk())

print('\n[2] 按人归类')
with open(store.PERMS_FILE, 'w', encoding='utf-8') as f:
    json.dump({'z1': {'user_id': 'u1', 'username': '旧名', 'time': '2026-08-01 10:00:00'},
               'a1': {'user_id': 'u1', 'username': '新名', 'time': '2026-12-01 10:00:00'},
               'm1': {'user_id': 'u1', 'username': '', 'time': '2026-12-20 10:00:00'},
               'b2': {'user_id': 'u2', 'username': '单个', 'time': '2026-12-02 10:00:00'},
               'broken': '不是字典', 'c3': {'user_id': 'u0'}}, f, ensure_ascii=False)
users = store.perm_users()
ck('游戏多的在前, 一样多的按 id; 目录按名字排', [(u['user_id'], [g['folder'] for g in u['games']]) for u in users]
   == [('u1', ['a1', 'm1', 'z1']), ('u0', ['c3']), ('u2', ['b2'])], users)
ck('旧数据里昵称对不上 → 取最近一条有昵称的', users[0]['username'] == '新名' and users[1]['username'] == '', users)
ck('  带绑定时间', users[0]['games'][0]['time'] == '2026-12-01 10:00:00' and users[1]['games'][0]['time'] == '')
ck('坏的那条不影响别的', store.perm_get('broken') is None and store.perm_get('b2')['username'] == '单个')
store.perm_set('new1', 'u1', '')
ck('在旧数据上绑新的 → 顺手统一成最近的昵称', names('u1') == dict.fromkeys(('z1', 'a1', 'm1', 'new1'), '新名')
   and names('u2') == {'b2': '单个'}, disk())
ck('删绑定', store.perm_delete('new1') and not store.perm_delete('new1') and store.perm_get('new1') is None)

print('\n[3] 上传时核对昵称')


class Ev:
    group_id, appid = 'g1', 'app1'

    def __init__(self, user, name):
        self.user_id, self.username, self.sent = user, name, []

    async def reply(self, text):
        self.sent.append(text)
        return True


SEEN = []


async def pipeline(event, cfg, ref, record, target, folder, force):
    SEEN.append(record['id'])


flow._pipeline = pipeline
TARGET = {'key': 'lgtbot', 'path': _env.SANDBOX}


def upload(user, name):
    asyncio.run(flow._run(Ev(user, name), config.all_config(), {'filename': 'x.zip'}, TARGET, ''))


upload('u1', '又改名了')
ck('换了昵称 → 名下的一起更新', names('u1') == dict.fromkeys(('z1', 'a1', 'm1'), '又改名了')
   and names('u2') == {'b2': '单个'}, disk())
upload('u1', '')
ck('平台没给昵称 → 不清掉已有的', disk()['a1']['username'] == '又改名了')
real, store.perm_rename = store.perm_rename, lambda *a: (_ for _ in ()).throw(OSError('磁盘满'))
n = len(SEEN)
upload('u1', '再改')
store.perm_rename = real
ck('写不进去 → 上传照跑', len(SEEN) == n + 1)

print('\n[4] 面板')


def panel(fn, body=None):
    async def get_json():
        return body
    return json.loads(asyncio.run(fn(types.SimpleNamespace(json=get_json))).body)


os.remove(store.PERMS_FILE)
for g in ('g1', 'g2', 'g3'):
    store.perm_set(g, 'u1', '小明')
store.at_all_set('g2', state='used', send_at=1766577600.0)
r = panel(webapi._get_perms)
ck('每个目录带 @全体 状态', r['success'] and [(g['folder'], g['at_all']['state']) for g in r['users'][0]['games']]
   == [('g1', ''), ('g2', 'used'), ('g3', '')], r)
r = panel(webapi._save_perm, {'folder': ' g3 ', 'user_id': 'u2', 'username': '小红'})
ck('改绑 → 只动这一个目录, 返回最新的', [(u['username'], len(u['games'])) for u in r['users']] == [('小明', 2), ('小红', 1)], r)
r = panel(webapi._save_perm, {'folder': 'g4', 'user_id': 'u2', 'username': '小红红'})
ck('新增时改了昵称 → 名下的一起变', [(u['username'], len(u['games'])) for u in r['users']] == [('小明', 2), ('小红红', 2)], r)
for body, want in (({'folder': '', 'user_id': 'u1'}, '目录名为空'), ({'folder': 'g5', 'user_id': ' '}, 'openid 为空'),
                   ({'folder': '../x', 'user_id': 'u1'}, '目录')):
    r = panel(webapi._save_perm, body)
    ck(f'{body} → {want}', not r['success'] and want in r['error'], r)
r = panel(webapi._delete_perm, {'folder': 'g4'})
ck('删除绑定', r['success'] and [len(u['games']) for u in r['users']] == [2, 1], r)
ck('  没绑过的 → 说明', '没有绑定记录' in panel(webapi._delete_perm, {'folder': 'g4'})['error'])
ck('删绑定不会把用过的 @全体 还回去', panel(webapi._delete_perm, {'folder': 'g2'})['success'] and store.at_all_get('g2')['state'] == 'used')

ck.done()
