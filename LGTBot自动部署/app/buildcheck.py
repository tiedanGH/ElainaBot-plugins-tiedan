"""编译前检查: 编译在服务器上跑, 不能让上传的代码借它读别的文件、执行命令。

内容审核不看这些, 两处口子得在编译前堵上:
  · 编译器报错会印出出错的那一行。代码里 #include 一个配置文件, 它的内容就进了编译日志, 而失败
    报告上传者看得到 —— 所以只许引用游戏自己的和引擎 (lgtbot/) 里的文件;
  · games/CMakeLists.txt 会 include 每个游戏的 option.cmake, 里面的命令在配置阶段直接执行 ——
    所以只许写现有游戏用到的那几种 (给自己链接引擎带的库)。

命中按审核不通过处理 (分类 build, 见 flow._pipeline), 位置进群、说明进报告页。关了内容审核也照查;
只有 force 不查: 主人自己看过, 也给真有需要的游戏留一条路。

只看文字, 不真的预处理, 不能代替把编译放进隔离环境。文件大小不设限, 所以扫描都写成线性的, 别让
一个造出来的大文件把事件循环卡住。
"""

from __future__ import annotations

import bisect
import os
import posixpath
import re

OPTION_FILE = 'option.cmake'
MAX_HITS = 20

_CODE_EXTS = ('.cc', '.cpp', '.cxx', '.c', '.h', '.hpp', '.hh', '.hxx', '.inc', '.inl', '.ipp', '.tpp')
# 引擎头文件里 #include 后面写的宏 (utility/extend_enum.h 等), 由游戏给出文件名
_FILE_MACROS = ('ENUM_FILE', 'OPTION_FILENAME', 'GAME_OPTION_FILENAME', 'GAME_ACHIEVEMENT_FILENAME')

_OUTSIDE = '只能引用游戏自己的和引擎里的文件'
_REASONS = {
    'path': f'{_OUTSIDE}, 不能写绝对路径',
    'macro': '#include 后面要直接写文件名, 不能用宏',
    'define': f'引擎会拿这个宏去 #include, 要直接写成带引号的文件名; {_OUTSIDE}',
    'line': '不能用 #line 改文件名',
    'asm': '不能写内嵌汇编',
    'cmake': f'{OPTION_FILE} 只能用 target_link_libraries、add_dependencies 和 if / else / endif, '
             '而且只能给自己的目标加',
}

_JOIN_RE = re.compile(r'\\[ \t\r\v\f]*\n')                 # 行尾的反斜杠: 与下一行拼成一行
_BLANK_RE = re.compile(r'[ \t\r\v\f\0]*')                  # 编译器把 NUL 也当空白跳过
# 指令的 # 前面只许有空白与注释; 注释可能从上几行延续过来, 所以 */ 后面也算行首。%: 与 ??= 是 # 的别写
_HASH_RE = re.compile(r'(?:^|\*/)[ \t\r\v\f\0]*(?:#|%:|\?\?=)', re.M)
_WORD_RE = re.compile(r'\w+', re.A)
_HEADER_RE = re.compile(r'"([^"\n]*)"|<([^>\n]*)>')
_QUOTED_RE = re.compile(r'"([^"\n]*)"|<([^<>\n]*)>')
_ASM_RE = re.compile(r'\b(?:asm|__asm|__asm__)\b', re.A)

_CMAKE_RE = re.compile(
    r'\s+|#\[(=*)\[.*?\]\1\]|#(?!\[=*\[)[^\n]*|'
    r'(if|elseif|else|endif|target_link_libraries|add_dependencies)[ \t]*\(((?:\w|\s|\$\{GAME\})*)\)',
    re.I | re.S | re.A)


def scan_dir(root: str, game: str, games_dir: str) -> list:
    """压缩包: ``root`` 是解压出来的游戏目录 (整个换掉旧的, 所以只看包里有什么)。"""
    files = _listing(root)
    return _scan(files, [p for p in files if _is_code(p)], OPTION_FILE in files, game, games_dir)


def scan_file(data: bytes, name: str, game: str, games_dir: str) -> list:
    """单文件: 只查这一个, 不翻目录里的旧账。不是源码的 (.txt 之类) 被现有代码引用了才会编译到。"""
    files = _listing(os.path.join(games_dir, game))
    compiled = _is_code(name) or any(name.lower() in _Code(_bytes(files[p])).named for p in files if _is_code(p))
    files[name] = data
    return _scan(files, [name] if compiled else [], name == OPTION_FILE, game, games_dir)


def _is_code(path: str) -> bool:
    return path.lower().endswith(_CODE_EXTS)


def _listing(root: str) -> dict:
    """{相对路径: 绝对路径}, 按名字排好。"""
    out = {}
    for d, dirs, names in os.walk(root):
        dirs.sort()
        for n in sorted(names):
            full = os.path.join(d, n)
            out[os.path.relpath(full, root).replace(os.sep, '/')] = full
    return out


def _bytes(src) -> bytes:
    if isinstance(src, bytes):
        return src
    with open(src, 'rb') as f:
        return f.read()


def _scan(files: dict, todo: list, option: bool, game: str, games_dir: str) -> list:
    """返回 [{category, target, line, suspect, reason}], 与审核的 findings 同一种格式; 空 = 没问题。"""
    hits = []

    def add(path, line, why):
        hits.append({'category': 'build', 'target': path, 'line': line, 'suspect': False, 'reason': _REASONS[why]})

    if option:
        line = _bad_cmake(_bytes(files[OPTION_FILE]).decode('latin-1'), game)
        if line:
            add(OPTION_FILE, line, 'cmake')
    # 被点名引用的, 扩展名不是源码也会编译到
    others = {}
    for p in files:
        if not _is_code(p):
            others.setdefault(posixpath.basename(p).lower(), []).append(p)
    todo, seen = list(todo), set(todo)
    for path in todo:                       # 边走边加
        code = _Code(_bytes(files[path]))
        for pos, why, name, base in code.found:
            if not name or not _allowed(name, base, path, files, game, games_dir):
                add(path, code.line(pos), why)
                if len(hits) >= MAX_HITS:
                    return hits
        for p in (p for n in sorted(code.named) for p in others.get(n, ())):
            if p not in seen:
                seen.add(p)
                todo.append(p)
    return hits


def _allowed(name: str, base: str, path: str, files: dict, game: str, games_dir: str) -> bool:
    """引用的是不是游戏自己的或引擎里的文件。文件不存在由编译器去报, 这里只管有没有指到外面。"""
    engine, parts = os.path.dirname(os.path.normpath(games_dir)), name.split('/')
    # 绝对路径, 或 .git 这类隐藏的
    outside = name.startswith('/') or any(p.startswith('.') and p.strip('.') for p in parts)
    if base == 'string':
        # 普通宏里的字符串, 多数与文件无关 ("/pics/"、".png"): 真指到外面某个文件的才算
        return parts.count('..') < 2 and not (outside and os.path.isfile(os.path.join(engine, name)))
    if outside:
        return False
    if '..' not in parts:
        return True                         # 只会落在 -I 的那些目录里
    while parts and parts[0] in ('', '.', '..'):
        parts.pop(0)
    if '..' in parts:                       # ../ 只许写在开头: 夹在中间的要先进一个目录, 那个目录不一定有
        return False
    own = f'games/{game}/'
    here = posixpath.dirname(own + path) if base == 'self' else base
    full = posixpath.normpath(posixpath.join(here, name))
    # 必须真有这个文件: 就近找不到, 编译器会接着到系统目录里按同样的 ../ 去找
    if full.startswith(own):
        return full[len(own):] in files
    return not full.startswith('..') and os.path.isfile(os.path.join(engine, *full.split('/')))


# ==================== 源码 ====================

class _Code:
    """一个源码文件。

    ``found`` 是要核对的地方 [(位置, 说明的 key, 文件名, 从哪找起)]: 文件名空 = 这种写法本身就不许;
    从哪找起: 'self' = 本文件旁边, '' = 只按 -I 找 (尖括号, 不许 ../), 'string' = 只是宏里的字符串,
    其余是引擎里的目录名。
    ``named`` 是引用到的文件名 (小写, 不带目录)。
    """

    def __init__(self, data: bytes):
        raw = (data[3:] if data[:3] == b'\xef\xbb\xbf' else data).decode('latin-1')
        pieces, last, size, self._cuts = [], 0, 0, []
        for m in _JOIN_RE.finditer(raw):
            pieces.append(raw[last:m.start()])
            size += m.start() - last
            self._cuts.append(size)
            last = m.end()
        self.text = ''.join(pieces) + raw[last:]
        self._closes = [m.start() for m in re.finditer(r'\*/', self.text)]
        self.found, self.named = [], set()
        for m in _HASH_RE.finditer(self.text):
            self._directive(m.end())
        for m in _ASM_RE.finditer(self.text):
            self._add(m.start(), 'asm')

    def line(self, pos: int) -> int:
        """拼行之前的行号。"""
        return self.text.count('\n', 0, pos) + bisect.bisect_right(self._cuts, pos) + 1

    def _skip(self, i: int) -> int:
        """跳过空白与注释。"""
        while True:
            i = _BLANK_RE.match(self.text, i).end()
            if not self.text.startswith('/*', i):
                return i
            k = bisect.bisect_left(self._closes, i + 2)
            if k == len(self._closes):
                return len(self.text)
            i = self._closes[k] + 2

    def _add(self, pos: int, why: str, name: str = '', base: str = ''):
        name = name.encode('latin-1').decode('utf-8', 'replace')
        if name and base != 'string':
            self.named.add(posixpath.basename(name).lower())
        self.found.append((pos, why, name, base))

    def _directive(self, pos: int):
        """``pos`` 是 # 后面那个位置。"""
        text = self.text
        word = _WORD_RE.match(text, self._skip(pos))
        if not word:
            return
        at = self._skip(word.end())
        nxt = _WORD_RE.match(text, at)
        if word[0] in ('include', 'include_next', 'import', 'embed'):
            h = _HEADER_RE.match(text, at)
            if h:
                self._add(pos, 'path', h[1] or h[2], 'self' if h[1] and word[0] != 'include_next' else '')
            elif nxt:
                self._add(pos, 'macro')
        elif (word[0] == 'line' and nxt) or (word[0].isdigit() and text.startswith('"', at)):
            self._add(pos, 'line')
        elif word[0] == 'define' and nxt:
            if nxt[0] in _FILE_MACROS:
                h = _HEADER_RE.match(text, self._skip(nxt.end()))
                self._add(pos, 'define', (h[1] or '') if h else '', 'utility')
                return
            # 系统头文件也有拿宏去 #include 的 (如 BOOST_USER_CONFIG)
            end = text.find('\n', nxt.end())
            for h in _QUOTED_RE.finditer(text, nxt.end(), len(text) if end < 0 else end):
                if h[1] or h[2]:
                    self._add(pos, 'path', h[1] or h[2], 'string')


# ==================== option.cmake ====================

def _bad_cmake(text: str, game: str) -> int:
    """第一处不认识的写法在第几行, 都认识返回 0。

    整份文件必须恰好由认识的几种写法拼成, 不去列哪些命令危险 —— 那种单子总会漏。"""
    own = {game, f'test_game_{game}', f'run_game_{game}', f'{game}_for_test_lib'}
    pos = 0
    while pos < len(text):
        m = _CMAKE_RE.match(text, pos)
        if m and (m[2] or '').lower() in ('target_link_libraries', 'add_dependencies'):
            args = m[3].replace('${GAME}', game).split()
            if not args or args[0] not in own:
                m = None
        if not m:
            return text.count('\n', 0, pos) + 1
        pos = m.end()
    return 0
