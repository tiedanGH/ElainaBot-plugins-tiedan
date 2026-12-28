# -*- coding: utf-8 -*-
"""插件总开关 (1.22.1): 面板关掉「启用插件」后各指令怎么回。

跑的是真的指令入口, 收集 bot 发出的每一条消息。要守住的:
1. 允许的群里 /upload (带什么参数都一样) 回一句固定的「未启用」, 除此之外什么都不做;
2. 其他群照旧静默, 开着关着都一样;
3. force 只有主人能用, 仍是告诉他去后台启用; 其余指令关着时照旧静默。
"""
import asyncio
import glob
import os

import _env

store, config, flow, download, announce = _env.boot('store', 'config', 'flow', 'download', 'announce')
ck = _env.Checker()
store.init()

GAMES = os.path.join(_env.SANDBOX, 'games')
os.makedirs(os.path.join(GAMES, 'demo'), exist_ok=True)
NOTICE = ['LGTBot 自动部署未启用，请联系管理员']
store.perm_set('demo', 'me', '我')


class Ev:
    user_id, username, appid, content = 'me', '我', '1000', ''
    message_reference_id, msg_elements, attachments = '', [], []

    def __init__(self, group='g1'):
        self.group_id = group
        self.sent = []

    async def reply(self, text):
        self.sent.append(text)
        return True

    async def send_to_group(self, gid, text):
        self.sent.append(text)


def say(entry, argline='', group='g1', enabled=False, allowed=('g1',), **kw):
    """按给定开关与白名单发一条指令, 返回 (bot 回的话, 有没有起后台任务)。"""
    config.update({'upload_dir': GAMES, 'enabled': enabled, 'allowed_groups': list(allowed),
                   'at_all_enabled': True, 'at_all_group': 'G' * 32})
    ev, spawned, real = Ev(group), [], flow._spawn
    flow._spawn = lambda coro: (coro.close(), spawned.append(1))[1]
    try:
        asyncio.run(entry(ev, argline, **kw))
    finally:
        flow._spawn = real
        flow._busy = download._busy = False
    return ev.sent, bool(spawned)


def diags():
    return glob.glob(os.path.join(store.DIAG_DIR, '*'))


print('\n[1] 关着, 允许的群: /upload 回一句')
for argline in ('', 'demo', 'help', '帮助', 'a b c', '..x'):
    said, ran = say(flow.handle, argline)
    ck(f'/upload {argline}'.rstrip() + ' → 只回「未启用」', said == NOTICE and not ran, said)
ck('  不留记录, 也不存诊断', not store.list_records(10) and not diags(), diags())

print('\n[2] 其他群照旧静默')
for group, why in (('g2', '不在允许列表的群'), ('', '没有群号'), (None, '群号为 None')):
    for enabled in (False, True):
        said, ran = say(flow.handle, group=group, enabled=enabled)
        ck(f'{why}, 插件{"开" if enabled else "关"}着 → 静默', not said and not ran, said)
ck('允许列表是空的, 插件关着 → 静默', say(flow.handle, allowed=()) == ([], False))

print('\n[3] force 与其余指令不变')
for group in ('g1', 'g2'):
    said, ran = say(flow.handle, group=group, force=True)
    ck(f'force, 插件关着 ({group}) → 告诉主人去后台启用',
       said == ['❌ 插件已在后台面板关闭, 请先启用'] and not ran, said)
for entry, argline, name in ((flow.handle_recompile, 'demo', '/compile'), (download.handle, 'demo', '/download'),
                             (announce.handle, '', '/ann')):
    ck(f'{name}, 插件关着 → 静默', say(entry, argline) == ([], False))
    said, ran = say(entry, argline, enabled=True)
    ck('  开着时有反应 (上一条不是因为别的原因才没回)', said or ran, said)

print('\n[4] 开着时照常处理')
said, ran = say(flow.handle, enabled=True)
ck('没引用文件 → 还是原来的提示', len(said) == 1 and '未检测到文件' in said[0], said)
said, ran = say(flow.handle, 'help', enabled=True)
ck('帮助照常', len(said) == 1 and '指令帮助' in said[0], said)

ck.done()
