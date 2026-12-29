"""人工复审要看的材料: 图片、玩家看得到的文字、敏感代码、改动对比。

一个游戏的代码几百到上万行, 真正会发出去的只有里面的字符串、规则和图片, 所以挑出来单独列。更新只挑改动的
部分, 新游戏全部都算改动。这里只挑不下结论, 拿不准的宁可多列; 没挑进来的, 改动对比里都看得到。
"""

from __future__ import annotations

import bisect
import difflib
import os
import re

from . import archive, deploy, pending, review, store

_MAX_TEXT = 2 * 1024 * 1024         # 比这大的不当文字读
_MAX_ROWS = 600                     # 一个文件最多列几行文字
_CONTEXT = 3                        # 改动对比里上下各带几行

_CODE_EXTS = ('.cc', '.cpp', '.cxx', '.c', '.h', '.hpp', '.hh', '.hxx', '.inc', '.inl', '.ipp', '.tpp')
_NOT_SENT = ('unittest.cc', 'option.cmake')     # 不会发给玩家的
_FIXED = _NOT_SENT + ('rule.md', 'icon.png', 'achievements.h', 'options.h')     # 引擎固定要有的

# C++ 里的注释、字符串、字符、带分隔符的数字 (1'000)
_TOKEN_RE = re.compile(r'''
    //[^\n]* | /\*.*?(?:\*/|\Z)
  | (?:u8|[uUL])?R"(?P<tag>[^()\\\s]{0,16})\((?P<raw>.*?)\)(?P=tag)"
  | (?:\b(?:u8|[uUL]))?"(?P<str>(?:[^"\\\n]|\\.)*)"
  | \b\d[\w.]*(?:'\w+)+
  | (?:\b(?:u8|[uUL]))?'(?:[^'\\\n]|\\.)+'
''', re.S | re.X)
_ESCAPE_RE = re.compile(rb'\\(?:u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|x([0-9a-fA-F]{1,2})[0-9a-fA-F]*|([0-7]{1,3})|(.))', re.S)
_TAG_RE = re.compile(r'</?(?:a|b|i|u|s|p|br|hr|h[1-6]|em|img|sub|sup|div|pre|span|font|small|big|strong|center|style|code'
                     r'|ul|ol|li|table|thead|tbody|tr|td|th|svg|g|path|rect|circle|line|text|polygon)\b[^<>]*>', re.I)
_WORDS_RE = re.compile(r'[^\x00-\x7f]+')
# 只有英文数字的, 大多是样式和文件名; 像网址、号码、整句话的才列
_PLAIN_RE = re.compile(r"https?:(?!//www\.w3\.org/)|\w\.(?:com|cn|net|top|xyz|site|vip|club|shop|io|me|tv|gg)\b|(?<![#\w])\d{6,}"
                       r"|^[A-Z][A-Za-z]*(?:[ ,'!?-]+[A-Za-z0-9]+)+[.!?]?$|(?<![#\w])[A-Z]{4,}\b")

# (说法, 代码里的写法)。都在去掉注释与字符串之后的代码里找
_RISKY = tuple((what, re.compile(rx)) for what, rx in (
    ('执行程序', r'\b(?:system|_?popen|v?fork|exec[lv]p?e?|execvpe|posix_spawnp?|WinExec|ShellExecute\w*|CreateProcess\w*)\s*\('),
    ('联网', r'\b(?:socket|getaddrinfo|gethostbyname|inet_\w+|curl_\w+|CURL)\b'),
    ('读写文件', r'\b(?:[iow]*fstream|w?filebuf|filesystem|f(?:re|d)?open|tmpfile|mkstemp|opendir|scandir|unlink|rmdir|mkdir|chmod|chown'
              r'|mmap|sendfile)\b|(?<![\w.>:])(?:open|creat|remove|rename)\s*\(\s*["\w]'),
    ('进程与系统', r'\b(?:dlopen|dlsym|syscall|ptrace|mprotect|sigaction|setjmp|longjmp|getenv|setenv|putenv|_exit|_Exit|quick_exit|abort'
               r'|sched_\w+|setrlimit)\b|(?<![\w.>])(?:std\s*::\s*)?(?:exit|raise|signal|kill|terminate)\s*\('),
    ('等待与线程', r'\b(?:u|nano)?sleep\s*\(|\bsleep_(?:for|until)\b|\bthis_thread\b|\bpthread_\w+|\bstd\s*::\s*(?:j?thread|async|mutex)\b|\bdetach\s*\('),
    ('直接改内存', r'\b(?:reinterpret_cast|const_cast|memcpy|memmove|strcpy|strcat|sprintf|gets|alloca)\b'),
    ('拼出来的名字', r'##|%:%:|\b_Pragma\b|\\u[0-9a-fA-F]{4}'),
    ('玩家能填任意文字', r'\bAnyArg\b|\bBasicChecker\s*<\s*std\s*::\s*string\b'),
))
_INCLUDE_RE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*(?:<(?:\w+\.h|(?!nlohmann|bits/stdc)\w+/[^>]*)>|"(?:sys|netinet|arpa|linux)/)', re.M)


def _trees(rec: dict, target: dict) -> tuple[dict, dict]:
    """(上线之后, 现在的正式版), 都是 {相对路径: 绝对路径}。"""
    return pending.tree(rec, target), deploy.listing(deploy.live_dir(target, store.game_of(rec)))


def _lines(path: str) -> list | None:
    """文件的每一行 (不管换行符是哪种); 不是文字返回 None。

    不是 UTF-8 的按中文编码再试: 拿别的编码写的字, 初审那边看到的是乱码。"""
    if path.lower().endswith(archive.IMAGE_EXTS + archive.FONT_EXTS) or os.path.getsize(path) > _MAX_TEXT:
        return None
    with open(path, 'rb') as f:
        data = f.read()
    if b'\0' in data:
        return None
    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = data.decode('gb18030', 'replace')
    return text.replace('\r\n', '\n').replace('\r', '\n').split('\n')


def _changed(new: list, old: list) -> set:
    """new 里哪些行 (从 1 数) 是新写的或改过的。"""
    if not old:
        return set(range(1, len(new) + 1))
    ops = difflib.SequenceMatcher(None, old, new).get_opcodes()
    return {j + 1 for op, _, _, j1, j2 in ops if op != 'equal' for j in range(j1, j2)}


def material(rec: dict, target: dict) -> dict:
    """复审页要的全部材料 (改动对比另取, 见 diff)。

    files   [{path, size, state, kind, unused, unsent}]   有改动的文件; state: added / changed / removed; kind: image /
            text / binary; unused: 编译没读它, 代码里也没提到它的名字; unsent: 是文字, 但初审没送给 AI
    texts   [{path, rows: [[行号, 文字]], more}]   玩家看得到的文字, more 是没列出来的行数
    risky   [{path, line, what, code}]   敏感代码
    """
    new, old = _trees(rec, target)
    files, texts, risky, sources, used = [], [], [], [], set(rec.get('used') or [])
    for path in sorted(new, key=_order):
        lines, before = _lines(new[path]), _lines(old[path]) if path in old else None
        same = path in old and (lines == before if lines is not None else _same(new[path], old[path]))
        fresh = set() if same or lines is None else _changed(lines, before or [])
        is_code = lines is not None and (path.lower().endswith(_CODE_EXTS) or path in used)
        if is_code:
            sources.append((path, '\n'.join(lines), fresh))     # 没改的也要: 改动的地方会用到里面的函数
        if same:
            continue
        files.append({'path': path, 'size': os.path.getsize(new[path]), 'state': 'changed' if path in old else 'added',
                      'kind': 'image' if path.lower().endswith(archive.IMAGE_EXTS) else 'binary' if lines is None else 'text'})
        if is_code:
            code = _Code('\n'.join(lines))
            rows = [r for r in code.texts() if r[0] in fresh]
            risky += [{'path': path, 'line': n, 'what': what, 'code': lines[n - 1].strip()[:300]}
                      for n, what in code.risky() if n in fresh]
        else:
            rows = [[n, x.strip()] for n, x in enumerate(lines or [], 1) if n in fresh and x.strip()]
        if rows and path not in _NOT_SENT:
            texts.append({'path': path, 'rows': [[n, x[:500]] for n, x in rows[:_MAX_ROWS]], 'more': max(0, len(rows) - _MAX_ROWS)})
    compiled = '\n'.join(text for path, text, _ in sources if path in used)
    for f in files:
        text = f['kind'] == 'text'
        f['unsent'] = text and not f['path'].lower().endswith(archive.TEXT_EXTS)
        # 图片不算: 文件名常是拼出来的, 代码里搜不到
        f['unused'] = bool(used and f['kind'] != 'image' and f['path'] not in _FIXED and f['path'] not in used
                           and os.path.basename(f['path']) not in compiled)
    files += [{'path': p, 'size': os.path.getsize(old[p]), 'state': 'removed', 'unsent': False, 'unused': False,
               'kind': 'image' if p.lower().endswith(archive.IMAGE_EXTS) else 'text'} for p in old if p not in new]
    risky += _echo(sources)
    return {'files': files, 'texts': texts, 'risky': sorted(risky, key=lambda x: (_order(x['path']), x['line'])), 'update': bool(old)}


def _order(path: str) -> tuple:
    """规则最先看, 然后是 mygame.cc、其他代码、其余文件。"""
    low = path.lower()
    first = 0 if low == 'rule.md' else 1 if low == store.PROPS_FILE else 2 if low.endswith(_CODE_EXTS) else 3
    return first, low


def _same(a: str, b: str) -> bool:
    if os.path.getsize(a) != os.path.getsize(b):
        return False
    with open(a, 'rb') as fa, open(b, 'rb') as fb:
        return fa.read() == fb.read()


def _echo(sources: list) -> list:
    """可能把玩家输入原样发出去的地方 (初审也拿它提示模型)。要看整个文件, 只报改动的行。"""
    scan = review.scan_echo_sends({'texts': [{'path': p, 'content': text} for p, text, _ in sources]})
    known = {p: (text.split('\n'), fresh) for p, text, fresh in sources}
    return [{'path': p, 'line': n, 'what': what, 'code': known[p][0][n - 1].strip()[:300]}
            for key, what in (('hits', '可能把玩家输入发出去'), ('gated', '校验后把玩家输入发出去'))
            for p, n in scan[key] if n in known[p][1]]


class _Code:
    """一个 C++ 源码文件: 挑出字符串里的字, 和去掉注释与字符串之后的代码。"""

    def __init__(self, text: str):
        self._starts = [0] + [m.end() for m in re.finditer('\n', text)]
        self._strings, bare, last = [], [], 0
        for m in _TOKEN_RE.finditer(text):
            raw, plain = m['raw'], m['str']
            if raw is not None or plain is not None:
                at = m.start('raw' if raw is not None else 'str')
                self._strings.append((at, raw if raw is not None else _unescape(plain), m.start(), m.end()))
            bare.append(text[last:m.start()])
            # 换行留着, 行号才对得上; 字符串留一对引号, 免得前后的代码粘在一起
            bare.append(('""' if raw is not None or plain is not None else ' ') + '\n' * text.count('\n', m.start(), m.end()))
            last = m.end()
        bare.append(text[last:])
        self._text, self.bare = text, ''.join(bare)

    def _line(self, pos: int) -> int:
        return bisect.bisect_right(self._starts, pos)

    def texts(self) -> list:
        """[[行号, 文字]]: 一行里的几段字符串并在一起; 同样的字只列第一次。"""
        rows, seen = {}, set()
        for at, text, start, _ in self._strings:
            if re.search(r'#[ \t]*include[ \t]*$', self._text[self._starts[self._line(start) - 1]:start]):
                continue
            for i, part in enumerate(text.split('\n')):
                part = ' '.join(_TAG_RE.sub(' ', part).split())
                if _WORDS_RE.search(part) or _PLAIN_RE.search(part):
                    rows.setdefault(self._line(at) + i, []).append(part)
        # 不在字符串里的中文: 引擎会把配置项的变量名显示给玩家, 也可能是交给宏变成字符串的
        for n, line in enumerate(self.bare.split('\n'), 1):
            words = _WORDS_RE.findall(line)
            if words:
                rows.setdefault(n, []).append(' '.join(words))
        out = []
        for n in sorted(rows):
            text = ' ｜ '.join(rows[n])
            if text not in seen:
                seen.add(text)
                out.append([n, text])
        return out

    def risky(self) -> list:
        """[(行号, 说法)]。"""
        out = []
        for n, line in enumerate(self.bare.split('\n'), 1):
            out += [(n, what) for what, rx in _RISKY if rx.search(line)]
        out += [(self._text.count('\n', 0, m.start()) + 1, '少见的头文件') for m in _INCLUDE_RE.finditer(self._text)]
        return out


def _unescape(text: str) -> str:
    """把 \\u4e2d、\\xe4、\\345 这类转义还原成字 (拿转义写的字也得看得见)。"""
    if '\\' not in text:
        return text

    def one(m):
        code = m[1] or m[2]
        if code:
            n = int(code, 16)
            return chr(n).encode('utf-8', 'replace') if n < 0x110000 else b'?'
        if m[3]:
            return bytes([int(m[3], 16)])
        if m[4]:
            return bytes([int(m[4], 8) & 255])
        return {b'n': b' ', b't': b' ', b'r': b'', b'\n': b''}.get(m[5], m[5])
    return _ESCAPE_RE.sub(one, text.encode('utf-8', 'replace')).decode('utf-8', 'replace')


# ==================== 单独取的 ====================

def diff(rec: dict, target: dict, path: str) -> dict:
    """一个文件的改动: {rows: [[记号, 旧行号, 新行号, 文字]]}, 记号是 ' ' / '+' / '-' / '…' (中间略过的)。"""
    new, old = _trees(rec, target)
    a = (_lines(old[path]) if path in old else []) or []
    b = (_lines(new[path]) if path in new else []) or []
    rows = []
    for group in difflib.SequenceMatcher(None, a, b).get_grouped_opcodes(_CONTEXT):
        if rows or group[0][3] > 0:
            rows.append(['…', None, None, ''])
        for op, i1, i2, j1, j2 in group:
            if op == 'equal':
                rows += [[' ', i + 1, j1 + i - i1 + 1, a[i]] for i in range(i1, i2)]
                continue
            rows += [['-', i + 1, None, a[i]] for i in range(i1, i2)]
            rows += [['+', None, j + 1, b[j]] for j in range(j1, j2)]
    return {'rows': [[mark, i, j, x[:2000]] for mark, i, j, x in rows]}


def image(rec: dict, target: dict, path: str, old: bool) -> str:
    """一张图片在哪; 只认这一份里有的图片, 没有返回空串。"""
    tree = _trees(rec, target)[1 if old else 0]
    return tree.get(path, '') if path.lower().endswith(archive.IMAGE_EXTS) else ''
