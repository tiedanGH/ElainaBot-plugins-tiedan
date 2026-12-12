"""同 bot 冲突检测：新版框架的插件作用域会过滤 get_plugin_bots()，不能把过滤后的空列表当成「没绑」。"""
import sys
import types

from _harness import APP, check, finish, fresh_env, main, patched, section

conflict = main.conflict
OURS, LGT = conflict.PLUGIN_DIR_NAME, conflict.LGTBOT_PLUGIN
QA, GAME, OTHER = '111', '222', '333'


class FakeManager:
    """照框架真实语义实现：

    - core/plugin/bot_scope.py      current_allowed_bots → resolve_allowed_bots(绑定, 当前插件)
    - core/plugin/_plugin_bots.py   get_plugin_bots 按 current_allowed_bots 过滤每个插件的列表
    ``scope`` 是「框架正以哪个插件的身份调用」，None 表示不在任何作用域里。
    """

    def __init__(self, raw: dict, *, scope=OURS, loaded=(OURS, LGT)):
        self.raw, self.scope, self.loaded = raw, scope, loaded

    def allowed(self):
        if not self.scope:
            return None
        bots = self.raw.get(self.scope)
        return frozenset(bots) if bots else None      # 空列表 / 没 key = 不限

    def get_plugin_list(self):
        return [{'name': name} for name in self.loaded]

    def get_plugin_bots(self):
        allowed = self.allowed()
        if allowed is None:
            return {key: list(bots) for key, bots in self.raw.items()}
        return {key: [appid for appid in bots if appid in allowed] for key, bots in self.raw.items()}


def warns(manager, *, mode='at', new_framework=True) -> bool:
    """在给定的框架状态下跑一次 binding_warning。"""
    scope_module = types.ModuleType('core.plugin.bot_scope')
    scope_module.current_allowed_bots = manager.allowed
    saved = sys.modules.get('core.plugin.bot_scope')
    if new_framework:
        sys.modules['core.plugin.bot_scope'] = scope_module
    else:
        sys.modules.pop('core.plugin.bot_scope', None)    # 老框架：没有作用域模块
    try:
        with patched(APP, plugin_manager=manager):
            return conflict.binding_warning({'trigger_mode': mode}) != ''
    finally:
        if saved is not None:
            sys.modules['core.plugin.bot_scope'] = saved
        else:
            sys.modules.pop('core.plugin.bot_scope', None)


fresh_env()
APP.plugin_manager = None      # 桩里原本没有这个属性，patched 要先有才能还原

section('用户报告的场景：两个插件绑在不同 bot 上')
separate = {OURS: [QA], LGT: [GAME]}
check('以本插件身份调用（on_load / 面板路由）时不报警 —— 就是这次的误报',
      not warns(FakeManager(separate)))
check('（前提）作用域里 LGTBot 的列表确实被滤成了空',
      FakeManager(separate).get_plugin_bots()[LGT] == [])
check('不在作用域里拿到原始绑定，同样不报警', not warns(FakeManager(separate, scope=None)))
check('老框架（没有作用域模块）同样不报警', not warns(FakeManager(separate, scope=None),
                                                    new_framework=False))

section('真有冲突时仍然报警')
check('两边共享一个 bot', warns(FakeManager({OURS: [QA], LGT: [QA, GAME]})))
check('共享 bot、不在作用域里', warns(FakeManager({OURS: [QA], LGT: [QA, GAME]}, scope=None)))
check('LGTBot 没绑（没 key = 所有 bot 上都有它）', warns(FakeManager({OURS: [QA]})))
check('本插件没绑（所有 bot 上都有兜底）', warns(FakeManager({LGT: [GAME]})))
check('两边都没绑', warns(FakeManager({})))
check('不在作用域里、LGTBot 是空列表 → 按框架语义就是不限',
      warns(FakeManager({OURS: [QA], LGT: []}, scope=None)))

section('不该报警的情况')
check('前缀模式不注册兜底，不报', not warns(FakeManager({}), mode='prefix'))
check('LGTBot 没加载，不报', not warns(FakeManager({}, loaded=(OURS,))))
check('本插件绑了多个 bot、都不和 LGTBot 重叠，不报',
      not warns(FakeManager({OURS: [QA, OTHER], LGT: [GAME]})))
with patched(APP, plugin_manager=None):
    check('拿不到插件管理器时不误报', conflict.binding_warning({'trigger_mode': 'at'}) == '')

section('判定函数本身（不经框架）')
for label, bindings, scoped, expect in [
    ('分开 · 有作用域', {OURS: [QA], LGT: []}, True, False),
    ('分开 · 无作用域', {OURS: [QA], LGT: [GAME]}, False, False),
    ('LGTBot 空列表 · 无作用域 = 不限', {OURS: [QA], LGT: []}, False, True),
    ('LGTBot 没 key', {OURS: [QA]}, True, True),
    ('本插件没 key', {LGT: [GAME]}, False, True),
    ('有交集', {OURS: [QA], LGT: [QA]}, True, True),
]:
    check(label, conflict.may_share_bot(bindings, scoped=scoped) is expect)

section('已知盲区（记录在案，不是期望行为）')
# plugin_bots.yaml 被手改成 LGTBot: [] 时，有作用域就分不出「不限」还是「绑在别处」——
# 过滤前后都是空列表。面板保存只写非空列表，不会产生这种数据。真要分清只能绕开作用域，
# 而那等于偷看别的 bot 的 appid，框架是故意不让的。
check('有作用域 + 手改的空列表：判为不冲突',
      not warns(FakeManager({OURS: [QA], LGT: []})))

finish()
