"""/announce 的模板预览图: 把能选的几个模板画成聊天气泡 —— 写成文字有二十多行, 图里一眼看完。

用 Pillow 画, 中文字体在系统字体目录里找 (LGTBot 的统计图也是这么来的)。没装 Pillow、没有中文字体或
画的时候出错, draw 都返回 None, 由 announce 改发文字版; 只缺彩色表情字体的话, 图里就不画表情。
Pillow 特意不写进 requirements.txt: 框架装不上依赖就整个不加载插件, 为一张预览图不值得。
"""

from __future__ import annotations

import io
import os
import re
from functools import lru_cache

from core.base.logger import PLUGIN, get_logger

log = get_logger(PLUGIN, 'LGTBot自动部署')

_W, _COLS = 1240, 2                     # 图宽 / 一行几个模板
_PAD, _GAP, _IN = 36, 24, 28            # 页边距 / 卡片间距 / 卡片内边距
_TEXT, _LINE = 29, 45                   # 正文字号与行高; 图在手机上按屏宽缩小显示, 再小看不清
_BTN, _BTN_GAP = 56, 12                 # 按钮高 / 按钮之间
_SCALE = 2                              # 放大画再缩回来, 圆角才没有锯齿

_BG, _CARD, _BORDER, _BUBBLE = '#F2F3F7', '#FFFFFF', '#E3E5EB', '#F4F6FB'
_INK, _MUTED, _ACCENT = '#1D1D1F', '#8A8F99', '#0099FF'

_FONT_DIRS = ('/usr/share/fonts', '/usr/local/share/fonts', '~/.fonts', '~/.local/share/fonts', 'C:/Windows/Fonts')
# 排在前面的优先; 都没有就随便找一个名字像中文字体的
_CJK_FILES = ('msyh.ttc', 'notosanscjk-regular.ttc', 'sourcehansanssc-regular.otf', 'wqy-microhei.ttc', 'wqy-zenhei.ttc',
              'simhei.ttf', 'droidsansfallbackfull.ttf')
_CJK_RE = re.compile('cjk|wqy|msyh|hansans|sanssc|sarasa|misans|harmony|lxgw|fallback')
_EMOJI_FILES = ('notocoloremoji.ttf', 'seguiemj.ttf')
_EMOJI_SIZE = 109                       # Noto 的彩色表情是点阵, 只有这一个字号, 画好再缩
_EMOJI_RE = re.compile('((?:[\U0001F1E6-\U0001F1FF]{2}|[\U0001F000-\U0001FAFF\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF]'
                       '(?:[\uFE0F\U0001F3FB-\U0001F3FF]|\u200D[\U0001F000-\U0001FAFF\u2600-\u27BF])*)) ?')
_HIDDEN_RE = re.compile('[\u200B-\u200F\u20E3\uFE00-\uFE0F]')  # 看不见的连接符之类, 中文字体会画成方框
_NO_HEAD = frozenset('，。！？、；：）》」』】…,.!?;:)')       # 不放在行首的标点


class _Pen:
    """中文字体加彩色表情, 会量宽度、折行和画字。尺寸都是缩小后的, 画的时候才乘 _SCALE。"""

    def __init__(self, font: str, emoji: str):
        from PIL import ImageFont
        self.at = lru_cache(None)(lambda size: ImageFont.truetype(font, size * _SCALE))
        self._emoji = ImageFont.truetype(emoji, _EMOJI_SIZE) if emoji else None
        self._icon = lru_cache(None)(self._draw_icon)

    def _draw_icon(self, char: str, size: int):
        from PIL import Image, ImageDraw
        tile = Image.new('RGBA', (int(self._emoji.getlength(char)) + 60, _EMOJI_SIZE * 2))
        ImageDraw.Draw(tile).text((20, 20), char, font=self._emoji, embedded_color=True)
        box = tile.getbbox()
        if not box:
            return None
        tile, side = tile.crop(box), round(size * _SCALE * 1.12)
        return tile.resize((max(1, round(side * tile.width / tile.height)), side), Image.LANCZOS)

    def _parts(self, text: str, size: int):
        """拆成 (文字或图标, 宽度); 画不出来的表情跳过。"""
        for i, part in enumerate(_EMOJI_RE.split(text)):
            if i % 2:
                icon = self._icon(part, size) if self._emoji else None
                if icon:
                    yield icon, icon.width / _SCALE + size * 0.25
                continue
            part = _HIDDEN_RE.sub('', part)
            if part:
                yield part, self.at(size).getlength(part) / _SCALE

    def width(self, text: str, size: int) -> float:
        return sum(w for _, w in self._parts(text, size))

    def fit(self, text: str, size: int, room: float) -> str:
        """一行放不下就截断加省略号。"""
        if self.width(text, size) <= room:
            return text
        while text and self.width(text + '…', size) > room:
            text = text[:-1]
        return text + '…'

    def wrap(self, text: str, size: int, room: float) -> list:
        lines = []
        for raw in text.split('\n'):
            line = ''
            for ch in raw:
                if line and ch not in _NO_HEAD and self.width(line + ch, size) > room:
                    # 英文单词不从中间断开: 退回到上一个空格 (太靠前的除外, 那会空出一大截)
                    cut = line.rfind(' ') + 1 if ch.isascii() and ch.isalnum() else 0
                    cut = cut if cut > len(line) / 2 else len(line)
                    lines.append(line[:cut])
                    line = line[cut:]
                line += ch
            lines.append(line)
        return lines

    def draw(self, img, x: float, mid: float, text: str, size: int, fill: str, bold: bool = False, center: bool = False):
        """从 x 画一行 (``center`` = x 是中点), mid 是这行的垂直中线。"""
        from PIL import ImageDraw
        x -= self.width(text, size) / 2 if center else 0
        for part, w in self._parts(text, size):
            if isinstance(part, str):
                ImageDraw.Draw(img).text((x * _SCALE, mid * _SCALE), part, font=self.at(size), fill=fill, anchor='lm',
                                         stroke_width=_SCALE // 2 if bold else 0)
            else:
                img.paste(part, (round(x * _SCALE), round(mid * _SCALE - part.height / 2)), part)
            x += w


def _find_fonts() -> tuple[str, str]:
    """(中文字体, 彩色表情字体) 的路径, 没有的为空串。"""
    files = {}
    for root in _FONT_DIRS:
        for folder, _, names in os.walk(os.path.expanduser(root)):
            files.update({n.lower(): os.path.join(folder, n) for n in names if n.lower().endswith(('.ttf', '.ttc', '.otf'))})
    named = [n for n in _CJK_FILES if n in files] or sorted(n for n in files if _CJK_RE.search(n))
    emoji = next((files[n] for n in _EMOJI_FILES if n in files), '')
    return (files[named[0]] if named else ''), emoji


@lru_cache(None)
def _pen() -> _Pen | None:
    font, emoji = _find_fonts()
    return _Pen(font, emoji) if font else None


def draw(title: str, note: str, cards: list) -> bytes | None:
    """画一张 PNG; 画不了返回 None。

    ``cards`` = [(模板号, 模板名, 正文, 按钮 [[(文字, 样式)]])], 正文与按钮都是**没转义过**的原文。"""
    try:
        pen = _pen()
        return _draw(pen, title, note, cards) if pen else None
    except Exception as e:  # noqa: BLE001 — 没装 Pillow、字体打不开之类, 都还有文字版可发
        log.warning(f'/announce 预览图画不了, 改发文字: {type(e).__name__}: {e}')
        return None


def _draw(pen: _Pen, title: str, note: str, cards: list) -> bytes:
    from PIL import Image, ImageDraw
    cols = min(_COLS, len(cards))
    width = (_W - 2 * _PAD - _GAP * (cols - 1)) / cols          # 卡片宽
    inner = width - 2 * _IN
    head = pen.wrap(title, 42, _W - 2 * _PAD)
    laid = [(no, name, pen.wrap(text, _TEXT, inner - 2 * 22), rows) for no, name, text, rows in cards]
    grid = [laid[i:i + cols] for i in range(0, len(laid), cols)]

    def buttons_h(rows):
        return len(rows) * (_BTN + _BTN_GAP)

    # 一行里高的那张定高度, 矮的把气泡撑大, 按钮才对得齐
    heights = [max(2 * _IN + 64 + (len(lines) + 1) * _LINE + 2 * 16 + buttons_h(rows) for _, _, lines, rows in line)
               for line in grid]
    y = 94 + len(head) * 56                                     # 标题与说明占的高度
    height = round(y + sum(heights) + _GAP * (len(grid) - 1) + _PAD)
    img = Image.new('RGB', (_W * _SCALE, height * _SCALE), _BG)
    brush = ImageDraw.Draw(img)

    def box(x, y, w, h, r, fill, outline=None):
        brush.rounded_rectangle([v * _SCALE for v in (x, y, x + w, y + h)], r * _SCALE, fill=fill,
                                outline=outline, width=2 * _SCALE if outline else 0)

    def card(x, y, h, no, name, lines, rows):
        box(x, y, width, h, 20, _CARD, _BORDER)
        x, y = x + _IN, y + _IN
        box(x, y, 46, 46, 23, _ACCENT)
        pen.draw(img, x + 23, y + 23, str(no), 28, _CARD, bold=True, center=True)
        pen.draw(img, x + 62, y + 23, pen.fit(name, 31, inner - 62), 31, _INK, bold=True)
        y += 64
        bubble = h - 2 * _IN - 64 - buttons_h(rows)
        box(x, y, inner, bubble, 16, _BUBBLE)
        for i, text in enumerate(['@全体成员', *lines]):
            pen.draw(img, x + 22, y + 16 + (i + 0.5) * _LINE, text, _TEXT, _INK if i else _ACCENT)
        y += bubble + _BTN_GAP
        for row in rows:
            w = (inner - _BTN_GAP * (len(row) - 1)) / len(row)
            for i, (label, style) in enumerate(row):
                left, full = x + i * (w + _BTN_GAP), style == 4     # 4 是蓝底白字, 0 灰框, 其余蓝框
                box(left, y, w, _BTN, 11, _ACCENT if full else _CARD, None if full else _MUTED if style == 0 else _ACCENT)
                pen.draw(img, left + w / 2, y + _BTN / 2, pen.fit(label, 26, w - 20), 26,
                         _CARD if full else _INK if style == 0 else _ACCENT, center=True)
            y += _BTN + _BTN_GAP

    for i, line in enumerate(head):
        pen.draw(img, _PAD, 62 + i * 56, line, 42, _INK, bold=True)
    pen.draw(img, _PAD, y - 36, note, 25, _MUTED)
    for line, h in zip(grid, heights):
        for i, item in enumerate(line):
            card(_PAD + i * (width + _GAP), y, h, *item)
        y += h + _GAP
    out = io.BytesIO()
    img.resize((_W, height), Image.LANCZOS).save(out, 'PNG', optimize=True)
    return out.getvalue()
