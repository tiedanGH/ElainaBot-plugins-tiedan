"""往群里说话。

**群消息里绝不出现未经内容审核的用户输入** (正本见插件目录 CLAUDE.md): bot 原样复述一个违规的文件名,
违规的就是 bot 自己。上传物的名字 (文件名、目录名、游戏名) 要等人工复审通过、游戏上线了才能报; 包内路径、
昵称、模型写的文字、报错原文任何时候都不进群。
"""

from __future__ import annotations

import asyncio

from core.base.logger import PLUGIN, get_logger

log = get_logger(PLUGIN, 'LGTBot自动部署')

_MD_ESCAPE = str.maketrans({c: '\\' + c for c in '\\#*_`~[]|'})
_CONNECT_TRIES, _CONNECT_WAIT = 12, 5       # 刚启动时机器人可能还没连上, 最多等一分钟


def escape(text: str) -> str:
    """群消息按 markdown 解析, 过审的名字里有特殊字符要转义。"""
    return str(text or '').translate(_MD_ESCAPE)


async def send(event, text: str, active: bool = False):
    """优先被动回复 (不占主动额度); 失败退回主动群消息。

    被动回复只在收到指令后的一段时间内有效, 耗时长的收尾用 ``active=True`` 直接发主动消息,
    否则结论会静默丢掉。
    """
    if not active:
        try:
            if await event.reply(text):
                return
        except Exception as e:  # noqa: BLE001
            log.warning(f'被动回复失败, 改用主动消息: {e}')
    try:
        await event.send_to_group(event.group_id, text)
    except Exception as e:  # noqa: BLE001
        log.warning(f'主动消息发送失败: {e}')


async def tell(item: dict, text: str) -> bool:
    """没有事件对象时发主动消息, ``item`` 里要有 appid 与 group_id (上传记录、@全体 的预约)。返回发没发成。"""
    if not item.get('group_id'):
        return False
    for i in range(_CONNECT_TRIES):
        sender = _sender(item.get('appid'))
        if sender is not None:
            break
        if i + 1 < _CONNECT_TRIES:
            await asyncio.sleep(_CONNECT_WAIT)
    else:
        log.warning('群消息未能发出: 机器人不在线')
        return False
    try:
        ret = await sender.send_to_group(item['group_id'], text)
    except Exception as e:  # noqa: BLE001
        log.warning(f'主动消息发送失败: {e}')
        return False
    return bool(ret[0] if isinstance(ret, tuple) else ret)


def _sender(appid: str):
    """按 appid 取机器人的发送器; 还没连上返回 None。"""
    try:
        from core.application import get_app
        return getattr(get_app().get_bot(str(appid or '')), 'sender', None)
    except Exception:  # noqa: BLE001
        return None


def mentions(cfg: dict, record: dict | None = None) -> str:
    """@ 部署人员的那一串; force 是主人自己发起的, 不 @。"""
    if record and record.get('forced'):
        return ''
    return ' '.join(f'<@{uid}>' for uid in cfg.get('notify_users') or [])


def uploader(record: dict, text: str = '') -> str:
    """@ 上传者, 后面跟一句 ``text``。"""
    return f'<@{record["user_id"]}> {text}'.strip() if record.get('user_id') else text


def what(record: dict) -> str:
    """群消息里怎么说这次上传: 只有类型与大小 —— 上传者知道自己传的是哪个。"""
    single = record.get('mode') == 'file'
    size = f' ({record["size"] / 1048576:.2f} MB)' if record.get('size') else ''
    return f'{"单文件" if single else "压缩包"}{size} → {record["target"]}' + (' 下的指定文件夹' if single else '')
