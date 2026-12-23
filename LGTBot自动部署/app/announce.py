"""/announce (简写 /ann、/宣传) —— 每个游戏一次 @全体 宣传: 上传者选模板、填时间, 到点由 LGTBot 发出。

谁能用、几次 (记账在 data/at_all.json, 见 store.at_all_*; 不带参数就是列出自己的游戏用没用过):
  · 每个绑定了用户的目录 1 次, 账上没有它就是没用过 —— 老游戏不用逐个发放, 长期有效。
    按目录名记, 改绑、删绑定、重新上传都不会恢复。管理员可以在面板上移除某个游戏的权限
    (就是记成已使用), 也能把用过的加回来;
  · 只有绑定的用户能用, 且只在面板「生效范围」的群里响应 (与 /upload 一样, 别处静默);
  · 新游戏要等 LGTBot 重启、真的能玩了才能约 (见 _waiting)。

发什么 (插件目录 CLAUDE.md 的回显规则): 模板由管理员在面板维护 (templates.py), 上传者只能从里面
选一个, 自己写不了内容 —— @全体 是 bot 能发的影响最大的消息, 发出去又撤不回来。填进模板的是服务器
上 mygame.cc 里的游戏名、简介、开发者**原文**: 那几个字随游戏包审过 (force 是主人本人发起, 算人工
审过; 没有上传记录的是上游自带 / 管理员手放的老游戏, 名字和简介本来就在 LGTBot 的游戏列表里)。
只有关闭审核时上传的没人看过, 要先正常上传过审一次。审核标准没有专门查引流, 带链接、号码的简介
这里再挡一道 (_AD_RE)。

什么时候发: 只填时间 (9:00–22:00), 不选日期 —— 今天过了就明天, 那天被占了就往后顺延。
每群每天 1 次是 QQ 的限制, 由 LGTBot 把关; 「最少隔几天」是本插件的配置, 在这里算。

发送走 LGTBot 的 @全体 接口 (/at-all 及 /list、/cancel, LGTBot 2.20.8 起), 地址与 token 沿用
编译接口的。预约存在 LGTBot 那边、由它到点发出; 过了时间再查一次下落 (_watch), 面板上也能随时
点「同步状态」(sync): 发成功才算用掉, 没发成或被取消就把这一次还回去并告诉约的人。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta

import aiohttp

from core.base.logger import PLUGIN, get_logger

from . import archive, config, deploy, download, flow, preview, review, store, templates
from . import compile as compilemod

log = get_logger(PLUGIN, 'LGTBot自动部署')

_PATH = '/api/ext/lgtbot/at-all'
_TIMEOUT = 20
_AHEAD_DAYS = 7             # LGTBot 最多接受提前 7 天的预约
_ADOPT_WAIT = 3             # 预约请求没等到回话时, 隔几秒去列表里认一下约上没有

OPEN, CLOSE = (9, 0), (22, 0)       # 可以填的时间, 两端都算
_FRESH_DAYS = 30            # 上线多少天内算新游戏 (挑模板用)

# LGTBot 错过发送时间 10 分钟内还会补发, 等它过了再查
_CHECK_AFTER = 11 * 60
_CHECK_RETRY = 10 * 60
_CHECK_TRIES = 6

_CANCEL_WORDS = ('cancel', '取消')

USAGE = ('📣 @全体 宣传 (每个游戏 1 次)\n'
         '\n'
         '-> 看自己可预约的游戏\n'
         '/ann\n'
         '-> 看模板和最近的空位\n'
         '/ann <文件夹名>\n'
         '-> 预约, 时间 9:00 到 22:00\n'
         '/ann <文件夹名> <模板号> <时间>\n'
         '-> 取消预约\n'
         '/ann <文件夹名> 取消')
_NO_TEMPLATE = '❌ 还没有这个游戏能用的模板, 请联系管理员在后台「@全体」页添加'

_TIME_RE = re.compile(r'(\d{1,2})[:：](\d{2})')
_MENTION_RE = re.compile(r'<@[^>\s]*>')
_WEEK = '一二三四五六日'

# 链接、群号 / QQ 号 / 电话 (连着 6 位以上数字, 中间夹空格横杠也算)、拉人的说法。
# 域名结尾不能用 \b: 汉字也算 \w, 「abc.com加入」那里没有词边界
_AD_RE = re.compile(
    r'https?:|www\.'
    r'|[a-z0-9-]+\.(?:com|cn|net|org|top|xyz|cc|site|vip|club|shop|icu|io|me|tv|gg)(?![a-z0-9])'
    r'|\d(?:[\s-]?\d){5,}|加群|群号|q群|qq|扣扣|微信|公众号|二维码|联系方式|私聊', re.IGNORECASE)
_MD_ESCAPE = str.maketrans({c: '\\' + c for c in '\\#*_`~[]|'})
_DESC_MAX, _DEV_MAX = 60, 30

# 接口拒绝时群里的说法; 只有固定文案, 接口返回的原文不进群
_ERRORS = {
    'misconfig': 'LGTBot 接口地址配置有误', 'unauthorized': 'LGTBot 接口 token 不对',
    'no_api': 'LGTBot 插件版本过旧, 没有 @全体 接口', 'bad_request': '发送群配置有误',
    'bad_keyboard': 'LGTBot 不接受模板里的按钮', 'not_admin': '机器人不是发送群的管理员',
    'group_unknown': '机器人还没有发送群的记录, 群里有人发过消息后才能用',
    'no_push_permission': '发送群没有开启主动消息权限', 'busy': '发送群有另一条 @全体 正在处理',
    'bot_unavailable': '机器人当前不可用', 'bot_state_failed': '查询机器人在发送群的状态失败',
    'timeout': 'LGTBot 接口没有响应', 'network': '连不上 LGTBot 接口',
}
# 上传者处理不了的, @ 开发者
_ADMIN_CODES = ('misconfig', 'unauthorized', 'no_api', 'bad_request', 'bad_keyboard', 'group_unknown',
                'not_admin', 'no_push_permission')

# 同一时间只处理一条预约 / 取消: 「最少隔几天」要先看列表再约, 两条一起来会都以为有空位
_busy = False


# ==================== 指令 ====================

async def handle(event, argline: str) -> bool:
    """``/announce [<文件夹名> [<模板号> <时间> | cancel]]`` 入口。返回是否受理。"""
    global _busy
    cfg = config.all_config(refresh=True)
    if not cfg.get('enabled') or not config.is_group_allowed(event.group_id):
        log.info(f'群 {event.group_id} 未启用或不在允许列表, 忽略 /announce')
        return False
    if not is_open(cfg):
        await flow._send(event, '❌ @全体 功能还没有开启')
        return False

    args = (argline or '').split()
    if not args:
        await flow._send(event, _mine(event.user_id or ''))
        return True
    game, rest = args[0], args[1:]
    if not rest and game.lower() not in ('help', '帮助'):
        action = _show
    elif len(rest) == 1 and rest[0].lower() in _CANCEL_WORDS:
        action = _cancel
    elif len(rest) == 2:
        action = _book
    else:
        await flow._send(event, USAGE)
        return False
    err = _access_error(event, game)
    if err:
        await flow._send(event, f'❌ {err}')
        return False

    if action is _show:
        text = await _show(event, cfg, game)
        if text:
            await flow._send(event, text)
        return True
    # 判定与置位之间不能有 await (理由同 flow._busy)
    if _busy:
        await flow._send(event, '⏳ 正在处理另一条预约, 请稍后再试')
        return False
    _busy = True
    try:
        text = await action(event, cfg, game, rest)
    finally:
        _busy = False
    await flow._send(event, text)
    return True


def is_open(cfg: dict) -> bool:
    return bool(cfg.get('at_all_enabled') and cfg.get('at_all_group'))


def _access_error(event, game: str) -> str:
    """名字、目录、绑定都对得上才往下走; 说法里不带目录名 (指令参数是用户随手打的)。"""
    name_err = deploy.bad_name(game)
    if name_err:
        return f'文件夹{name_err}'
    target = config.upload_target()
    target_err = deploy.check_target(target)
    if target_err:
        return target_err
    if not download.find_game(target, game):
        return '上传目录下没有这个游戏目录'
    owner = store.perm_get(game)
    if owner is None:
        return '权限不足: 这个游戏目录还没有绑定用户, 请联系管理员在后台「权限管理」页绑定'
    if owner.get('user_id') != (event.user_id or ''):
        return '权限不足: 只有这个游戏目录绑定的用户可以使用'
    return ''


_GROUPS = (('', '🔵 还没用过'), ('booked', '🟠 已预约'), ('waiting', '⏳ 等 LGTBot 重启后能约'), ('used', '⚪ 已使用'))


def _mine(user_id: str) -> str:
    """自己名下的游戏各自用没用过。只看本插件的账, 不去问 LGTBot。"""
    target = config.upload_target()
    err = deploy.check_target(target)
    if err:
        return f'❌ {err}'
    items, records = store.at_all_items(), store.list_records()
    mine = [g['folder'] for u in store.perm_users() if u['user_id'] == user_id for g in u['games']
            if download.find_game(target, g['folder'])]
    if not mine:
        return '❌ 你名下还没有绑定的游戏: 新游戏上传过审后会自动绑定, 老游戏请联系管理员绑定'
    found, hidden = {}, 0
    for game in mine:
        if _unreviewed(game, records):      # 目录名也没人看过, 不能进群
            hidden += 1
            continue
        item = items.get(game, {})
        state = mark(item)['state']
        found.setdefault(state, []).append(
            game.translate(_MD_ESCAPE) + (f' ({_when(item.get("send_at"))})' if state == 'booked' else ''))
    lines = ['📣 @全体 使用记录：']
    lines += [f'{label} ({len(found[state])}): ' + '、'.join(found[state]) for state, label in _GROUPS if state in found]
    if hidden:
        lines.append(f'⚠️ 另有 {hidden} 个最近一次上传时没开审核, 重新 /upload 过审后才能用')
    return '\n'.join(lines + ['> 💡 看模板和预约: /ann <文件夹名>', '> 全部用法: /ann 帮助'])


async def _show(event, cfg: dict, game: str) -> str:
    """看模板: 画成图、连同用法一条发出去 (返回空串); 画不了或没发成就返回文字版。"""
    props, err = _props(game)
    if err:
        return f'❌ {err}'
    state, note = await _state(cfg, game, props)
    if state != 'free':
        return note
    options = _options(props, event.user_id)
    if not options:
        return _NO_TEMPLATE
    head, tail = [note] if note else [], []
    if props['cut']:
        tail.append('⚠️ mygame.cc 的简介或开发者名里有链接、号码这类内容, 那一行不会发出')
    res = await _list(cfg, cfg['at_all_group'])
    if res['ok']:
        day = _next_free(_taken(res['data'], cfg['at_all_group']), _gap(cfg), datetime.now())
        tail.append(f'📅 最近可约: {_day(day)}' if day else f'📅 最近 {_AHEAD_DAYS} 天都约满了, 过两天再来')
    tail += [f'💡 预约: /ann {game} <模板号> <时间>, 如 /ann {game} 1 20:00',
             '时间填 9:00 到 22:00, 时间已过排入明天, 已有人预约自动顺延']

    raw = _values(props, event.user_id, raw=True)
    cards = [(no, name, _MENTION_RE.sub('@你', templates.render(tpl, raw)), _labels(templates.keyboard(tpl, raw)))
             for no, (name, tpl) in enumerate(options, 1)]
    img = await asyncio.to_thread(preview.draw, f'《{props["name"]}》的 @全体 模板', '选一个模板号, 再填 9:00–22:00 之间的时间', cards)
    # 图片消息带的文字不按 markdown 解析, 游戏名用原样的
    if img and await _send_image(event, img, '\n'.join([*head, f'📣 《{props["name"]}》有 1 次 @全体 机会, 模板见图', *tail])):
        return ''
    lines = [*head, f'📣 《{props["title"]}》有 1 次 @全体 机会, 可用模板:', '']
    for no, (name, tpl) in enumerate(options, 1):
        lines += [f'{no}. {name}', *(f'> {x}' for x in templates.render(tpl, _values(props, event.user_id)).split('\n'))]
        labels = ''.join(f'「{label}」' for row in cards[no - 1][3] for label, _ in row)
        lines += ([f'按钮: {labels}'] if labels else []) + ['']
    return '\n'.join(lines + tail)


def _labels(keyboard: dict | None) -> list:
    """按钮的 (文字, 样式), 一行一个列表。"""
    rows = keyboard['content']['rows'] if keyboard else []
    return [[(b['render_data']['label'], b['render_data']['style']) for b in row['buttons']] for row in rows]


async def _send_image(event, img: bytes, text: str) -> bool:
    try:
        ret = await event.reply_image(img, text)
    except Exception as e:  # noqa: BLE001
        log.warning(f'预览图发送失败: {e}')
        return False
    return isinstance(ret, dict) and bool(ret.get('id'))        # 失败时可能返回 None, 也可能是平台的报错字典


async def _book(event, cfg: dict, game: str, args: list) -> str:
    hhmm = _parse_time(args[1])
    props, err = _props(game)
    if err:
        return f'❌ {err}'
    options = _options(props, event.user_id)
    no = int(args[0]) if re.fullmatch(r'[0-9]{1,2}', args[0]) else 0
    if not 1 <= no <= len(options):
        return f'❌ 模板号填 1 到 {len(options)}, 发送 /ann <文件夹名> 可以看模板' if options else _NO_TEMPLATE
    if hhmm is None:
        return '❌ 时间填 9:00 到 22:00 之间的, 如 20:00 (不用填日期)'
    state, text = await _state(cfg, game, props)
    if state != 'free':
        return text

    gid = cfg['at_all_group']
    res = await _list(cfg, gid)
    if not res['ok']:
        return _refused(cfg, '预约失败', res)
    taken, gap = _taken(res['data'], gid), _gap(cfg)
    name, tpl = options[no - 1]
    content = templates.render(tpl, _values(props, event.user_id))
    keyboard = templates.keyboard(tpl, _values(props, event.user_id, raw=True))
    slots = _slots(hhmm, datetime.now())
    for when in slots:
        if _too_close(when.date(), taken, gap):
            continue
        res = await _reserve(cfg, gid, content, keyboard, when)
        if res['ok']:
            tid = str(res['data'].get('task_id') or '')
            store.at_all_set(game, state='booked', task_id=tid, send_at=when.timestamp(), target=gid,
                             user_id=event.user_id or '', group_id=event.group_id or '',
                             appid=str(getattr(event, 'appid', '') or ''))
            store.at_all_log_add(id=tid, folder=game, title=props['name'], template=name, content=content,
                                 user_id=event.user_id or '', booked_at=time.time(), send_at=when.timestamp(),
                                 status='booked', detail='', done_at=0)
            flow._spawn(_watch(game, tid))
            log.info(f'📣 {game} 已预约 @全体: {when:%Y-%m-%d %H:%M}, 模板「{name}」')
            lines = [f'✅ 《{props["title"]}》已预约 @全体: {_when(when.timestamp())}', f'📝 模板: {name}']
            if when != slots[0]:
                lines.insert(1, '↪️ 前面的日子没有空位, 已顺延到这一天')
            return '\n'.join(lines + [f'> 💡 要改时间先取消: /ann {game} 取消'])
        if res['code'] == 'at_all_limit':        # 列表里看不出来的: 当天已经立即发过一次
            taken.add(when.date())
        elif res['code'] != 'bad_send_at':       # 刚好卡在那一分钟过去了, 接着试下一天
            return _refused(cfg, '预约失败', res)
    return f'❌ 最近 {_AHEAD_DAYS} 天都约满了, 过两天再来'


async def _cancel(event, cfg: dict, game: str, args: list) -> str:
    item = store.at_all_get(game)
    if item.get('state') != 'booked':
        return '❌ 这个游戏现在没有预约'
    when = _when(item.get('send_at'))
    res = await _call(cfg, 'POST', _PATH + '/cancel', {'task_id': item.get('task_id')})
    if res['ok']:
        _drop(game, item, 'cancelled', '预约的人取消')
        log.info(f'📣 {game} 已取消 {when} 的 @全体 预约')
        return f'✅ 已取消 {when} 的 @全体, 机会已退回'
    if res['code'] != 'not_found':
        return _refused(cfg, '取消失败', res)
    # 预约已经不在了: 发出去了、没发成, 或者管理员先一步取消了
    fate, detail = await _settle(cfg, game, item)
    if fate == 'sent':
        return f'❌ {when} 的 @全体 已经发出, 不能取消了'
    if fate in ('pending', 'unknown'):
        return '❌ 正在发送, 不能取消了'
    return f'✅ {when} 的 @全体 没有发出{f" ({detail})" if detail else ""}, 机会已退回'


# ==================== 这次机会还在不在 ====================

async def _state(cfg: dict, game: str, props: dict) -> tuple[str, str]:
    """(free / booked / used / waiting, 要说的话)。约过的先跟 LGTBot 对一下下落再答。"""
    title, note = f'《{props["title"]}》', ''
    item = store.at_all_get(game)
    if item.get('state') == 'booked':
        when = _when(item.get('send_at'))
        fate, detail = await _settle(cfg, game, item)
        if fate in ('pending', 'unknown'):
            return 'booked', (f'📣 {title}的 @全体 约在 {when}\n'
                              f'> 💡 要改时间先取消: /ann {game} 取消')
        if fate != 'sent':
            why = f'没有发出 ({detail})' if detail else '已被取消'
            note = f'⚠️ 上次约在 {when} 的{why}, 机会已退回'
        item = store.at_all_get(game)
    if item.get('state') == 'used':
        day = _used_day(item)
        return 'used', f'📣 {title}的 @全体 已经{f"在 {day} " if day else ""}用过了, 每个游戏只有 1 次'
    if _waiting(item):
        return 'waiting', f'⏳ {title}要等 LGTBot 重启后才能玩, 重启后再来预约'
    return 'free', note


_BOOT_ATTR = '_lgtdeploy_booted_at'


def _booted_at() -> float:
    """这个进程第一次加载本插件的时刻。

    挂在 sys 上: 插件热重载会换掉本模块, sys 不会; LGTBot 重启是 os.execv 换掉整个进程
    (本插件与它同进程), 记号自然消失、重新记一次 —— 两者正好这样分开。"""
    if not getattr(sys, _BOOT_ATTR, 0):
        setattr(sys, _BOOT_ATTR, time.time())
    return getattr(sys, _BOOT_ATTR)


def _waiting(item: dict) -> bool:
    """新游戏编译成功之后还没重启过: 引擎启动时才加载新游戏, 现在 @全体 大家也玩不了。"""
    return float(item.get('new_since') or 0) > _booted_at()


def _drop(game: str, item: dict, status: str = '', detail: str = '') -> bool:
    """把这一次还回去, 预约过的另把结果记进发送记录。返回这一下有没有动账。

    等接口回话的工夫账可能变过 (取消后又约了新的、面板同步先一步记了), 变了就不动。"""
    mine = store.at_all_get(game) == item
    if mine:
        store.at_all_clear(game)
    if status:
        store.at_all_log_done(str(item.get('task_id') or ''), status, detail)
    return mine


def _fate(item: dict, data: dict) -> tuple[str, str]:
    """预约的下落: pending 还没发 / sent 已发出 / failed 没发成 (附原因) / cancelled 已取消。

    LGTBot 的历史里没有已取消的, 所以两处都找不到就当取消。历史全部群合计只留 20 条: 过了
    一周还找不到, 多半是发过之后被挤掉了, 宁可当已发出 (弄错了管理员可以在面板退回)。
    """
    tid = item.get('task_id')
    if any(r.get('task_id') == tid for r in data.get('reservations') or []):
        return 'pending', ''
    hit = next((r for r in data.get('history') or [] if r.get('task_id') == tid), None)
    if hit:
        # detail 是 LGTBot 写死的说法, 不含用户输入; 仍过一遍展示净化
        return ('sent', '') if hit.get('sent') else (
            'failed', review._clean_display(review.mask_addr(hit.get('detail')), 100) or '原因不明')
    if time.time() - float(item.get('send_at') or 0) > 7 * 86400:
        return 'sent', ''
    return 'cancelled', ''


async def _settle(cfg: dict, game: str, item: dict, tell: bool = False) -> tuple[str, str]:
    """查下落并记账: 发出去了记成用掉, 没发成 / 已取消就还回去。查不到返回 unknown, 账不动。

    ``tell`` = 还回去时告诉约的人 (不是本人正在问的那几处用)。"""
    res = await _list(cfg, item.get('target') or '')
    if not res['ok']:
        return 'unknown', ''
    fate, detail = _fate(item, res['data'])
    if fate == 'sent':
        if store.at_all_get(game) == item:
            store.at_all_set(game, **{**item, 'state': 'used'})
        store.at_all_log_done(str(item.get('task_id') or ''), 'sent')
    elif fate in ('failed', 'cancelled'):
        if _drop(game, item, fate, detail or '在 LGTBot 那边取消') and tell:
            await _tell_lost(game, item, detail)
    return fate, detail


# ==================== 内容 ====================

def _unreviewed(game: str, records: list | None = None) -> bool:
    """服务器上这份 mygame.cc 是不是没人审过: 最近一次写它的那次上传, 审核是关着的。"""
    return (store.props_record(game, records) or {}).get('verdict') == 'skip'


def _fresh(game: str) -> bool:
    """是不是最近才经本插件上线的新游戏 (用哪些模板)。"""
    rec = next((r for r in store.list_records() if store.landed(r, game)
                and r.get('is_new') and (r.get('compile') or {}).get('ok')), None)
    try:
        since = time.mktime(time.strptime(str((rec or {}).get('time')), '%Y-%m-%d %H:%M:%S'))
    except ValueError:
        return False
    return time.time() - since < _FRESH_DAYS * 86400


def _plain(text: str, limit: int) -> str:
    """简介 / 开发者这种可有可无的一行: 去掉换行与特殊标记, 带链接号码的整个不要, 过长截断。"""
    s = review._clean_display(text, 1000)
    if _AD_RE.search(unicodedata.normalize('NFKC', s)):
        return ''
    return s if len(s) <= limit else s[:limit - 1] + '…'


def _props(game: str) -> tuple[dict, str]:
    """服务器上 mygame.cc 里的游戏信息; 用不了时返回 ({}, 原因)。

    ``name`` 是原样的游戏名, ``title`` 是转义过 markdown 的; ``values`` 是模板参数的原文 (_values
    再按用在哪里决定转不转义)。``cut`` = 简介或开发者写了, 但因为带链接号码整行没用。
    """
    if _unreviewed(game):
        return {}, '这个游戏最近一次上传时内容审核是关着的, 请重新 /upload 过审一次再来'
    path = download.find_game(config.upload_target(), game)
    src = archive._read_text(os.path.join(path, store.PROPS_FILE), archive._MAX_PROPS_READ) if path else ''
    name = review._parse_prop(src, 'name_').strip()
    # 名字要拼进按钮的指令里, 引擎按空格切参数 —— 带空格或特殊字符的点了也开不了局
    if not name or ' ' in name or name != review._clean_display(name):
        return {}, '读不到可用的游戏名 (mygame.cc 的 .name_ 没写, 或带有空格等特殊字符)'
    if _AD_RE.search(unicodedata.normalize('NFKC', name)):
        return {}, '游戏名里有链接或号码, 不能用来 @全体'
    raw = [review._parse_prop(src, k) for k in ('description_', 'developer_')]
    desc, dev = _plain(raw[0], _DESC_MAX), _plain(raw[1], _DEV_MAX)
    return {'name': name, 'title': name.translate(_MD_ESCAPE), 'fresh': _fresh(game),
            'values': {'game': name, 'desc': desc, 'author': dev, 'folder': game},
            'cut': any(r.strip() and not kept for r, kept in zip(raw, (desc, dev)))}, ''


def _values(props: dict, user_id: str, raw: bool = False) -> dict:
    """模板参数 (templates.PARAMS)。正文按 markdown 解析, 要转义; 按钮 (``raw``) 用原文。"""
    vals = props['values'] if raw else {k: v.translate(_MD_ESCAPE) for k, v in props['values'].items()}
    return {**vals, 'user_id': str(user_id or '')}


def _options(props: dict, user_id: str) -> list:
    """这个游戏能选的模板 [(名字, 模板)], 从 1 起就是模板号。"""
    fit = ('all', 'new' if props['fresh'] else 'old')
    return [(name, tpl) for name, tpl in templates.load().items()
            if tpl.get('scope') in fit and templates.render(tpl, _values(props, user_id))]


# ==================== 时间 ====================

def _parse_time(text: str) -> tuple[int, int] | None:
    m = _TIME_RE.fullmatch(text)
    hhmm = (int(m[1]), int(m[2])) if m else (99, 99)
    return hhmm if OPEN <= hhmm <= CLOSE and hhmm[1] < 60 else None


def _slots(hhmm: tuple[int, int], now: datetime) -> list:
    """可以试的时刻: 今天这个点 (过了就从明天起), 往后每天一个, 到 LGTBot 允许的最远为止。"""
    first = now.replace(hour=hhmm[0], minute=hhmm[1], second=0, microsecond=0)
    if first <= now:
        first += timedelta(days=1)
    days = (first + timedelta(days=i) for i in range(_AHEAD_DAYS + 1))
    return [t for t in days if t <= now + timedelta(days=_AHEAD_DAYS)]


def _gap(cfg: dict) -> int:
    return max(1, int(cfg.get('at_all_gap_days') or 1))


def _taken(data: dict, gid: str) -> set:
    """这个群哪些天有 @全体: LGTBot 那边待发的和发成功的, 加上本插件账上用掉的 (历史会被挤掉)。"""
    days = set()
    for r in (data.get('reservations') or []) + [h for h in data.get('history') or [] if h.get('sent')]:
        try:
            days.add(date.fromisoformat(str(r.get('send_at'))[:10]))
        except ValueError:
            continue
    for item in store.at_all_items().values():
        if item.get('state') == 'used' and item.get('target') == gid and item.get('send_at'):
            days.add(datetime.fromtimestamp(item['send_at']).date())
    return days


def _too_close(day: date, taken: set, gap: int) -> bool:
    return any(abs((day - d).days) < gap for d in taken)


def _next_free(taken: set, gap: int, now: datetime) -> date | None:
    """最近一个还能约的日子 (具体哪个点还没定, 今天只要没过最晚的时间就算)。"""
    start = 0 if (now.hour, now.minute) < CLOSE else 1
    days = (now.date() + timedelta(days=i) for i in range(start, _AHEAD_DAYS))
    return next((d for d in days if not _too_close(d, taken, gap)), None)


def _day(day: date) -> str:
    diff = (day - date.today()).days
    text = f'{day:%m-%d} 周{_WEEK[day.weekday()]}'
    return {0: '今天', 1: '明天'}.get(diff, '') + (f' ({text})' if diff in (0, 1) else text)


def _when(ts) -> str:
    t = datetime.fromtimestamp(float(ts or 0))
    return f'{t:%m-%d} 周{_WEEK[t.weekday()]} {t:%H:%M}'


def _used_day(item: dict) -> str:
    """哪天用掉的; 管理员移除权限记成的已使用没有日期。"""
    return f'{datetime.fromtimestamp(item["send_at"]):%Y-%m-%d}' if item.get('send_at') else ''


# ==================== LGTBot 接口 ====================

async def _call(cfg: dict, method: str, path: str, payload: dict | None = None,
                params: dict | None = None) -> dict:
    """``{ok, code, status, data}``; code 是 LGTBot 的错误码, 或本地归出来的几种 (见 _ERRORS)。"""
    def out(code='', status=0, data=None):
        return {'ok': not code, 'code': code, 'status': status, 'data': data or {}}

    if compilemod.url_error(cfg):
        return out('misconfig')
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=_TIMEOUT)) as s, \
                s.request(method, compilemod.base_url(cfg) + path, json=payload, params=params,
                          headers=compilemod._headers(cfg)) as resp:
            status, text = resp.status, await resp.text()
    except asyncio.TimeoutError:
        return out('timeout')
    except Exception as e:  # noqa: BLE001
        log.warning(f'请求 LGTBot @全体 接口失败: {type(e).__name__}: {e}')
        return out('network')
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if status == 200 and data.get('success'):
        return out(status=status, data=data)
    # 旧版 LGTBot 没有这个路由: 框架回的 404 / 405 不带 code
    code = str(data.get('code') or ('no_api' if status in (404, 405) else 'http'))
    log.warning(f'LGTBot @全体 接口 {path} 返回 HTTP {status} {code}: {str(data.get("error") or text)[:200]}')
    return out(code, status, data)


async def _list(cfg: dict, gid: str) -> dict:
    return await _call(cfg, 'GET', _PATH + '/list', params={'group_openid': gid})


async def _reserve(cfg: dict, gid: str, content: str, keyboard: dict | None, when: datetime) -> dict:
    res = await _call(cfg, 'POST', _PATH, {'group_openid': gid, 'content': content,
                                           'send_at': int(when.timestamp()), 'keyboard': keyboard})
    if res['code'] not in ('timeout', 'network'):
        return res
    # 没等到回话不等于没约上: 去列表里认一下, 免得这边说失败、到点却照样发了出去
    await asyncio.sleep(_ADOPT_WAIT)
    listing = await _list(cfg, gid)
    hit = next((r for r in listing['data'].get('reservations') or []
                if r.get('content') == content and r.get('send_at') == f'{when:%Y-%m-%d %H:%M:%S}'), None)
    return {'ok': True, 'code': '', 'status': 200, 'data': hit} if hit else res


def _why(res: dict) -> str:
    return _ERRORS.get(res['code']) or f'LGTBot 接口返回 HTTP {res["status"]}'


def _refused(cfg: dict, what: str, res: dict) -> str:
    at = flow._mentions(cfg) if res['code'] in _ADMIN_CODES else ''
    return f'❌ {what}: {_why(res)}\n' + (f'{at} 请检查' if at else '请稍后再试')


# ==================== 没有事件对象时往群里说话 ====================

def _sender(appid: str):
    """按 appid 取机器人的发送器; 还没连上 (刚启动) 返回 None。"""
    try:
        from core.application import get_app
        return getattr(get_app().get_bot(str(appid or '')), 'sender', None)
    except Exception:  # noqa: BLE001
        return None


async def _tell(item: dict, text: str) -> bool:
    sender = _sender(item.get('appid'))
    if sender is None or not item.get('group_id'):
        return False
    try:
        ret = await sender.send_to_group(item['group_id'], text)
    except Exception as e:  # noqa: BLE001
        log.warning(f'@全体 结果通知发送失败: {e}')
        return False
    return bool(ret[0] if isinstance(ret, tuple) else ret)


async def _tell_lost(game: str, item: dict, detail: str = ''):
    """告诉约的人这次没发成 (附原因) 或被管理员取消了, 机会已经退回。"""
    props, err = _props(game)
    name = '你的游戏' if err else f'《{props["title"]}》'
    why = f'没有发出\n❗ 原因: {detail}' if detail else '已被管理员取消'
    await _tell(item, f'⚠️ {name}约在 {_when(item.get("send_at"))} 的 @全体 {why}\n'
                      f'机会已退回, 可以重新预约: /ann {game}\n<@{item.get("user_id")}>')


async def _watch(game: str, task_id: str):
    """过了发送时间再查一次下落。"""
    for _ in range(_CHECK_TRIES):
        item = store.at_all_get(game)
        if item.get('state') != 'booked' or item.get('task_id') != task_id:
            return
        await asyncio.sleep(max(0.0, float(item.get('send_at') or 0) + _CHECK_AFTER - time.time()))
        item = store.at_all_get(game)       # 等的这段时间可能取消了、重新约了
        if item.get('state') != 'booked' or item.get('task_id') != task_id:
            return
        fate, _ = await _settle(config.all_config(refresh=True), game, item, tell=True)
        if fate not in ('pending', 'unknown'):
            return
        await asyncio.sleep(_CHECK_RETRY)
    log.warning(f'{game} 的 @全体 预约一直查不到结果, 等下次加载插件、发送 /announce 或面板同步时再查')


def start():
    """插件加载时调用 (在事件循环里): 记下启动时刻, 接着核对还没出结果的预约。"""
    _booted_at()
    for game, item in store.at_all_items().items():
        if item.get('state') == 'booked':
            flow._spawn(_watch(game, str(item.get('task_id') or '')))


# ==================== 面板 ====================

def mark(item: dict) -> dict:
    """一个游戏这次机会的状态 {state, text}, 权限页按它上色。

    只看本插件的账, 不去问 LGTBot (那边取消的要等到点核对, 或在「@全体」页点同步)。"""
    if item.get('state') == 'booked':
        return {'state': 'booked', 'text': f'已预约 {_when(item.get("send_at"))}'}
    if item.get('state') == 'used':
        return {'state': 'used', 'text': f'已使用 {_used_day(item)}'.strip()}
    if _waiting(item):
        return {'state': 'waiting', 'text': '等 LGTBot 重启后可用'}
    return {'state': '', 'text': '还没用过'}


def overview() -> dict:
    """「@全体」页要的全部数据。"""
    items = store.at_all_items()
    names = {u['user_id']: u['username'] for u in store.perm_users()}
    return {
        'templates': [{'name': name, 'scope': tpl.get('scope'), 'content': tpl.get('content'),
                       'buttons': templates.buttons_text(tpl.get('buttons') or []), 'preview': templates.preview(tpl)}
                      for name, tpl in templates.load().items()],
        'params': [{'key': k, 'label': label, 'sample': sample} for k, label, sample in templates.PARAMS],
        'scopes': templates.SCOPES,
        'waiting': [g for g, x in items.items() if not x.get('state') and _waiting(x)],
        'records': [{**r, 'username': names.get(r.get('user_id')) or ''} for r in store.at_all_log()],
    }


async def sync() -> dict:
    """面板「同步状态」: 没出结果的预约都跟 LGTBot 对一遍。返回各种下落 (_fate, 另有 unknown) 的条数。"""
    cfg = config.all_config(refresh=True)
    fates = await asyncio.gather(*(_settle(cfg, game, item, tell=True)
                                   for game, item in store.at_all_items().items()
                                   if item.get('state') == 'booked'))
    return dict(Counter(fate for fate, _ in fates))


async def reset(game: str) -> str:
    """面板「取消预约」「现在放开」: 预约先去 LGTBot 取消, 再把这一次还回去。

    返回错误信息, 空串 = 成功。"""
    item = store.at_all_get(game)
    if not item:
        return '这个游戏现在没有预约'
    if item.get('state') != 'booked':
        _drop(game, item)
        return ''
    cfg = config.all_config(refresh=True)
    res = await _call(cfg, 'POST', _PATH + '/cancel', {'task_id': item.get('task_id')})
    if res['code'] == 'not_found':          # 已经不在待发里了: 点的这一下可能刚好发出去
        fate, _ = await _settle(cfg, game, item, tell=True)
        if fate == 'sent':
            return '这条 @全体 已经发出, 不能取消了'
        return '这条 @全体 正在发送, 请稍后同步再看' if fate in ('pending', 'unknown') else ''
    if not res['ok']:
        return f'取消预约失败: {_why(res)}'
    if _drop(game, item, 'cancelled', '管理员取消'):
        await _tell_lost(game, item)
    return ''


def set_used(game: str, used: bool) -> str:
    """权限弹窗里的「移除权限」(不发也记成已使用, 不能再约) 与「加回权限」。返回错误信息, 空串 = 成功。"""
    state = store.at_all_get(game).get('state')
    if state == 'booked':
        return '这个游戏正约着 @全体, 请先取消预约'
    if not used:
        store.at_all_clear(game)
    elif not state:
        store.at_all_set(game, state='used')
    return ''
