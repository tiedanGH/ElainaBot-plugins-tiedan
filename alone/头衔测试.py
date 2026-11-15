"""头衔测试 (仅主人): 读取 LGTBot 的头衔库, 头衔行内排列、空格分隔, 以 KaTeX 上色的 markdown 发出

头衔的读取、排序与上色全部复用 LGTBot 自己的 titles 模块 (library() / render()),
展示与主项目完全一致; 每次现取 LGTBot 已加载的那份模块, LGTBot 热重载后自动跟上。
"""

import sys

from core.message._http import MSG_TYPE_MARKDOWN
from core.plugin.decorators import handler

# 只用 sys.modules 里现成的模块, 绝不自己 import: 导入 LGTBot 的 mod 包会先执行 boot
# (切换工作目录、预加载 C++ 扩展), 只能由 LGTBot 插件自己加载
_TITLES_MODULE = 'plugins.LGTBot_ElainaBot.mod.users.titles'

# QQ markdown 里单个换行只是软换行, 两个换行才分段: 标题与头衔之间空一行
_HEAD_SEP = '\n\n'
# 头衔之间用空格分隔; 也让每个 $…$ 公式后都跟着空格, 下一个头衔以数字开头时公式照样闭合
_SEP = ' '
# 单条消息正文上限 (QQ markdown 约 4k, 留余量); 头衔多时分条发
_MAX_LEN = 3000


def _chunks(header, items):
    """按 _MAX_LEN 把头衔分成若干条消息, 第一条带标题, 单个头衔不拆开"""
    out, cur, sep = [], header, _HEAD_SEP
    for item in items:
        if len(cur) + len(sep) + len(item) > _MAX_LEN:
            out.append(cur)
            cur = item
        else:
            cur = f'{cur}{sep}{item}'
        sep = _SEP
    out.append(cur)
    return out


# priority 60 + block: LGTBot 的「头衔」指令 (^/?头衔…, priority 50) 会把「头衔测试」当成装备名为「测试」的头衔
@handler(r'^/?头衔测试$', name='头衔测试', desc='主人指令: 行内列出 LGTBot 头衔库的全部头衔 (KaTeX 上色, 空格分隔)',
         owner_only=True, priority=60, block=True)
async def title_test(event, match):
    titles = sys.modules.get(_TITLES_MODULE)
    if titles is None:
        await event.reply('LGTBot 插件未加载，读不到头衔库')
        return
    library = titles.library()
    if not library:
        await event.reply('头衔库为空')
        return
    header = f'**全部头衔（{len(library)}）**'
    for md in _chunks(header, [titles.render(t) for t in library]):
        await event.reply(md, msg_type=MSG_TYPE_MARKDOWN)
