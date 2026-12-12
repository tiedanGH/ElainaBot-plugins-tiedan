"""同 bot 部署冲突检测。

单独成模块的原因：框架把 main.py 直接当成包 ``plugins.<插件名>`` 本身载入
（core/plugin/_loader.py:258），并不存在 ``plugins.<插件名>.main`` 子模块，
所以 app/ 下的模块**无法** ``from ..main import ...``。main.py 与 webpanel.py
都要用这个检测，就放在这里让双方各自 import。

检测的是什么：本插件在 at / both 模式下注册 ``.*`` + ``block=True`` 的兜底
handler，而 LGTBot 靠 priority=-100 的兜底把玩家的游戏输入送进 C++ 引擎。
block 在匹配阶段就 break（core/plugin/_dispatch.py:269），两者同 bot 必然
互斥。框架的 bot 白名单在 block 判定之前生效（同文件 :231），所以绑到不同
bot 就能共存 —— 这里就是检查有没有绑。

⚠️ 新版框架有「插件作用域」（core/plugin/bot_scope.py）：框架调用插件代码时
（on_load、面板路由、handler）都带着本插件的身份，``get_plugin_bots()`` 会把
**所有**插件的绑定过滤成「本插件看得见的 bot」。本插件绑问答 bot、LGTBot 绑游戏
bot 时，拿到的 LGTBot 列表是 ``[游戏bot] ∩ {问答bot} = []`` —— 空列表在这里恰恰
说明两边分开了。早先把它当成「LGTBot 没绑」，正确部署反而天天亮红横幅。

不绕开作用域（不用 use_plugin_scope(None)、不读 manager._plugin_bots）：
框架过滤是有意的，插件不该看到别的 bot 的 appid。好在只需要知道「有没有交集」，
过滤后的视图正好就是交集。
"""
from __future__ import annotations

import os

PLUGIN_DIR_NAME = os.path.basename(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
)
LGTBOT_PLUGIN = 'LGTBot_ElainaBot'

WARNING = (
    '⚠️ 检测到 LGTBot_ElainaBot 与本插件可能跑在同一个 bot 上。当前触发方式会注册 '
    'block=True 的兜底 handler，将掐断 LGTBot 的游戏消息派发（priority=-100），'
    '导致所有对局失联。请到「插件管理 → bot 绑定」把两个插件绑到不同 bot，'
    '或把本插件的触发方式改成「前缀触发」。'
)


def binding_warning(current: dict) -> str:
    """有冲突风险返回警告文案，否则返回空串。"""
    if str(current.get('trigger_mode') or 'at') == 'prefix':
        return ''          # 前缀模式只在命中前缀时拦截，不会碰到游戏输入
    try:
        from core.application import get_app

        manager = getattr(get_app(), 'plugin_manager', None)
        if manager is None or not hasattr(manager, 'get_plugin_bots'):
            return ''
        loaded = {str(item.get('name') or '') for item in manager.get_plugin_list()}
        if LGTBOT_PLUGIN not in loaded:
            return ''      # 没跟 LGTBot 同框架，随便 block
        if not may_share_bot(manager.get_plugin_bots(), scoped=_scoped()):
            return ''
    except Exception:
        return ''          # 拿不到管理器时不误报
    return WARNING


def _scoped() -> bool:
    """当前是否在框架的插件作用域里 —— 在的话 get_plugin_bots() 是过滤过的视图。"""
    try:
        from core.plugin.bot_scope import current_allowed_bots
    except ImportError:
        return False       # 老框架没有作用域，拿到的就是原始绑定
    return current_allowed_bots() is not None


def may_share_bot(bindings: dict, *, scoped: bool) -> bool:
    """两个插件会不会落在同一个 bot 上。

    只看插件级的 key：两者都是大插件（main.py 入口），框架给大插件的 handler
    记的 _file 是空串（core/plugin/_loader.py 的 _load_large），派发时
    resolve_allowed_bots 只认插件级绑定，「插件名/文件名」那种不起作用。

    几种情况：
      本插件没 key           不限 bot，哪个 bot 上都有它的兜底 → 冲突
      LGTBot 没 key          LGTBot 不限 bot → 冲突。面板保存时只写非空列表
                             （web/dist Plugins.js 里 `e.length&&(s[dir]=...)`），
                             所以「没绑」就是没有 key
      LGTBot 是 []           有作用域时：它绑的 bot 全在本插件视野外 → **分开了**
                             没作用域时：拿到的是原始绑定，空列表按框架语义
                             （resolve_allowed_bots）就是不限 → 冲突
      两边都有 bot           看交集

    唯一判断不了的：有作用域、而 plugin_bots.yaml 被**手改**成 LGTBot: [] ——
    过滤前后都是空列表，不绕开作用域就分不出来。面板不会产生这种数据，只能记一笔。
    """
    mine = bindings.get(PLUGIN_DIR_NAME)
    theirs = bindings.get(LGTBOT_PLUGIN)
    if not mine:
        return True
    if theirs is None:
        return True
    if not theirs:
        return not scoped
    return bool(set(theirs) & set(mine))
