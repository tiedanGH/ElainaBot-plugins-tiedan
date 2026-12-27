"""触发与启用开关：没启用时回一句预设话术，但不该开口的时候绝不开口。"""
import re

from _harness import (
    FakeEvent, check, config, finish, fresh_env, main, patched, run, section, store,
)

fresh_env()
OFF, GROUP_OFF, DIRECT_OFF = (
    config.DISABLED_REPLY, config.GROUP_DISABLED_REPLY, config.DIRECT_DISABLED_REPLY)
AT, FULL = 'GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE'


def send(text, *, event_type=AT, at=False, bot=False, group_id='g1', via='at', **settings):
    """按给定配置发一条消息，返回 (机器人回的话, 真正进入问答的问题)。

    ``at`` 是 is_at_self。GROUP_AT_MESSAGE_CREATE 默认给 False：它的 payload 不一定带
    mentions，事件类型本身就代表 @ 了机器人。
    """
    config.save({'enabled': True, 'group_enabled': True, 'direct_enabled': True,
                 'allowed_groups': [], 'trigger_mode': 'both', **settings})
    event = FakeEvent(is_group=event_type.startswith('GROUP'))
    event.is_direct = not event.is_group
    event.group_id = group_id if event.is_group else ''
    event.event_type, event.is_at_self, event.is_bot = event_type, at, bot
    asked = []

    async def answer(_event, question):
        asked.append(question)

    handler, pattern = {
        'at': (main.at_message, r'(?s)^(.+)$'),
        'prefix': (main.prefix_command, r'^(?:/问|/ask)\s+([\s\S]+)$'),
        'help': (main.help_command, r'^/问答$'),
        'games': (main.games_command, r'^/问答\s+游戏\s*(\S+)?$'),
        'clear': (main.clear_command, r'^/清空上下文$'),
    }[via]
    with patched(main, _answer=answer):
        run(handler(event, re.match(pattern, text)))
    return event.text_messages(), asked


def said(replies) -> list:
    """去掉开头的 @提问人，只留话术本身。三句话开头相同，必须整句比，不能用「包含」。"""
    return [reply.replace('<@u1>\n\n', '', 1) for reply in replies]


section('三种没启用各回各的')
for label, event_type, settings, want in [
    ('插件没启用 · 群里 @', AT, {'enabled': False}, OFF),
    ('插件没启用 · 好友私聊', 'C2C_MESSAGE_CREATE', {'enabled': False}, OFF),
    ('插件没启用 · 频道私信', 'DIRECT_MESSAGE_CREATE', {'enabled': False}, OFF),
    ('群聊没启用', AT, {'group_enabled': False}, GROUP_OFF),
    ('群不在生效名单里', AT, {'allowed_groups': ['别的群']}, GROUP_OFF),
    ('私聊没启用 · 好友私聊', 'C2C_MESSAGE_CREATE', {'direct_enabled': False}, DIRECT_OFF),
    ('私聊没启用 · 频道私信', 'DIRECT_MESSAGE_CREATE', {'direct_enabled': False}, DIRECT_OFF),
]:
    replies, asked = send('十七步怎么结算', event_type=event_type, **settings)
    check(f'{label} → 回对应那句', said(replies) == [want], replies)
    check(f'{label} → 不进入问答', asked == [], asked)
check('三句话各不相同', len({OFF, GROUP_OFF, DIRECT_OFF}) == 3)
replies, _ = send('x', enabled=False)
check('群里带 @提问人', replies[0].startswith('<@u1>'), replies)
replies, _ = send('x', event_type='C2C_MESSAGE_CREATE', enabled=False)
check('私聊里不带 @', replies == [OFF], replies)
check('插件关着时以「插件未启用」为准，不管场景开关',
      said(send('x', enabled=False, group_enabled=False)[0]) == [OFF])

section('只关一个场景，不影响另一个')
check('关了私聊，群里照常问答', send('问题', direct_enabled=False) == ([], ['问题']))
check('关了群聊，私聊照常问答',
      send('问题', event_type='C2C_MESSAGE_CREATE', group_enabled=False) == ([], ['问题']))
check('在生效名单里的群照常问答', send('问题', allowed_groups=['g1']) == ([], ['问题']))

section('启用时：全量群里必须 @ 才触发')
check('全量群没 @ → 不进入问答', send('今天吃什么', event_type=FULL, at=False) == ([], []))
check('全量群 @ 了 → 进入问答', send('怎么玩', event_type=FULL, at=True) == ([], ['怎么玩']))
check('非全量群的 @ 事件不看 is_at_self（payload 不一定带 mentions）',
      send('怎么玩', event_type=AT, at=False) == ([], ['怎么玩']))

section('不该开口的时候绝不开口')
# 全量群里每条消息都会命中 `.*` 兜底。这里漏一道，群里谁说句话都会收到「未启用」
for label, settings in [('插件没启用', {'enabled': False}), ('群聊没启用', {'group_enabled': False}),
                        ('不在生效名单', {'allowed_groups': ['别的群']})]:
    check(f'全量群没 @ · {label} → 静默',
          send('今天吃什么', event_type=FULL, at=False, **settings) == ([], []))
    check(f'全量群 @ 了 · {label} → 有回复',
          len(send('怎么玩', event_type=FULL, at=True, **settings)[0]) == 1)
check('发给别的插件的 / 指令 → 静默', send('/画图 一只猫', enabled=False) == ([], []))
check('对方是机器人 → 静默（不然两个 bot 会互相回个没完）',
      send('你好', enabled=False, bot=True) == ([], []))
check('仅前缀模式下的普通 @ 消息不归本插件管 → 静默',
      send('你好', enabled=False, trigger_mode='prefix') == ([], []))

section('前缀指令')
check('没启用 → 回一句', said(send('/问 怎么玩', via='prefix', enabled=False)[0]) == [OFF])
check('仅 @ 模式下前缀不生效 → 静默',
      send('/问 怎么玩', via='prefix', enabled=False, trigger_mode='at') == ([], []))
check('没启用、全量群里没 @ → 静默（/ask 可能在叫别的 bot）',
      send('/ask hi', via='prefix', event_type=FULL, at=False, enabled=False) == ([], []))
check('启用时照旧不要求 @',
      send('/问 怎么玩', via='prefix', event_type=FULL, at=False) == ([], ['怎么玩']))

section('/问答、/问答 游戏、/清空上下文 同样受开关控制')
for via, text in [('help', '/问答'), ('games', '/问答 游戏'), ('clear', '/清空上下文')]:
    for label, event_type, settings, want in [
        ('插件没启用', AT, {'enabled': False}, OFF),
        ('群聊没启用', AT, {'group_enabled': False}, GROUP_OFF),
        ('私聊没启用', 'C2C_MESSAGE_CREATE', {'direct_enabled': False}, DIRECT_OFF),
    ]:
        replies, _ = send(text, via=via, event_type=event_type, **settings)
        check(f'{text} · {label} → 只回未启用', said(replies) == [want], replies)
    check(f'{text} · 没启用、全量群里没 @ → 静默',
          send(text, via=via, event_type=FULL, at=False, enabled=False) == ([], []))
    replies = said(send(text, via=via)[0])
    check(f'{text} · 启用时照常响应',
          len(replies) == 1 and replies[0] not in (OFF, GROUP_OFF, DIRECT_OFF), replies)
scope = main._scope(FakeEvent())
store.append(scope, 'user', 'x', 10)
send('/清空上下文', via='clear', enabled=False)
check('没启用时 /清空上下文 不动数据', len(store.history(scope, 10, 3600)) == 1)
send('/清空上下文', via='clear')
check('启用后照常清空', store.history(scope, 10, 3600) == [])

section('没启用时不产生任何副作用')
before = store.stats()
send('x', enabled=False)
send('x', event_type='C2C_MESSAGE_CREATE', direct_enabled=False)
check('不计用量、不计提问、不存上下文', store.stats() == before)

finish()
