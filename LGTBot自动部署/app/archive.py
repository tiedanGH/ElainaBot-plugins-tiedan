"""压缩包安全解压 + 待审核内容采集。

解压前逐条校验成员名, 拦截 zip-slip (``../`` / 绝对路径 / 盘符) 与
tar 里的软链接、设备文件, 并对文件数、解压后总体积设硬上限 —— 上传者是普通
群成员, 压缩包必须当成不可信输入处理。
解压前还做两道预检, 命中就整包拒收、一个字节都不落盘: 以 ``.`` 开头的隐藏文件/
目录 (.git、.DS_Store、.vscode 等, 见 ``_reject_hidden``); ``.py`` 文件 (会触发
主框架热重载, 见 ``_reject_scripts``)。

解压落到 data/staging/<记录号>/, 审核通过后才由 deploy.py 移入正式目录。
"""

from __future__ import annotations

import io
import os
import shutil
import tarfile
import zipfile

# 上送审核的文本类扩展名 (源码 / 说明 / 配置)
TEXT_EXTS = ('.md', '.txt', '.json', '.yaml', '.yml', '.toml', '.ini', '.cfg',
             '.py', '.cc', '.cpp', '.cxx', '.h', '.hpp', '.js', '.ts', '.html',
             '.css', '.sh', '.cmake', '.rst', '.csv', '.lua',
             '.c', '.hh', '.hxx', '.inc', '.inl', '.ipp', '.tpp')
IMAGE_EXTS = ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp')
FONT_EXTS = ('.ttf', '.otf', '.ttc', '.woff', '.woff2')

# 送审文本**不做单文件截断**: 截断意味着截掉的那段从未被审查, 违规内容完全可能藏在后半段
# (实测 68 个真实游戏包里 33 个的最大单文件超过 20000 字, 近一半都在被截断送审)。
# 现在的语义是「要么整包全文送审, 要么直接拒收」

# 游戏属性源文件: k_properties 里的 .name_ / .description_ 由 review.parse_game_props
# 解析。它单独完整留存一份, **不受 text_budget 约束** —— 整包超限被拒收时 texts
# 是空的, 但记录与群消息仍要能显示游戏名称。
PROPS_FILE = 'mygame.cc'
_MAX_PROPS_READ = 1000000        # 属性源文件完整读取上限 (防超大文件占内存)


class ArchiveError(Exception):
    """压缩包非法 / 超限。

    两份说法: ``str(e)`` 是给后台的明细, 可以带包内成员路径; ``e.public`` 是能发进群的,
    只有固定文案与数字。成员名是上传者随便起的, bot 原样发出去, 违规的就是 bot 自己
    (见插件目录 CLAUDE.md)。没给 public 就用一句笼统的 —— 宁可说少, 不能说漏。
    """

    def __init__(self, detail: str, public: str = '压缩包校验失败 (详情见后台记录)'):
        super().__init__(detail)
        self.public = public


class HiddenMemberError(ArchiveError):
    """压缩包里带了以 . 开头的隐藏文件/目录。"""


class ScriptMemberError(ArchiveError):
    """压缩包里带了 .py 文件。"""


# ==================== 成员名校验 ====================

def _safe_member_name(name: str) -> str:
    """校验并归一压缩包内的相对路径; 非法时抛 ArchiveError。"""
    raw = (name or '').replace('\\', '/').strip()
    if not raw or raw in ('.', './'):
        return ''
    if raw.startswith('/') or (len(raw) > 1 and raw[1] == ':'):
        raise ArchiveError(f'压缩包含绝对路径成员: {name}', '压缩包含绝对路径成员 (不允许)')
    parts = []
    for part in raw.split('/'):
        if part in ('', '.'):
            continue
        if part == '..':
            raise ArchiveError(f'压缩包含路径穿越成员: {name}', '压缩包含路径穿越成员 (../, 不允许)')
        parts.append(part)
    return '/'.join(parts)


_MAX_SHOWN_HIDDEN = 8


def hidden_members(names) -> list:
    """列出以 ``.`` 开头的成员 (任意层级), 去重保序。

    命中后只回传**到那一级为止**的路径: ``.git/objects/ab/cd`` 记成 ``.git``。
    否则一个 .git 目录能刷出几百条, 提示里根本看不出该删什么。
    """
    out = []
    for raw in names:
        norm = (raw or '').replace('\\', '/').strip().strip('/')
        parts = norm.split('/')
        for i, part in enumerate(parts):
            if part in ('', '.', '..'):
                continue
            if part.startswith('.'):
                hit = '/'.join(parts[:i + 1])
                if hit not in out:
                    out.append(hit)
                break
    return out


def _reject_hidden(names):
    """解压**前**的预检: 带隐藏文件就整包拒收, 一个字节都不落盘。

    放在这里而不是 collect 之后, 有两个原因: 一是不该为一个注定被拒的包先写一遍
    磁盘; 二是 collect 会把 .git / __pycache__ 从遍历里剪掉, 到那一步反而看不见
    最该拦的东西。macOS 打的 zip 里 ``__MACOSX/._xxx`` 也会被这条带走 —— 目录名
    本身不以 . 开头, 但里面每个成员都是 ``._`` 开头的。
    """
    hits = hidden_members(names)
    if not hits:
        return
    shown = '、'.join(hits[:_MAX_SHOWN_HIDDEN])
    more = f' 等 {len(hits)} 项' if len(hits) > _MAX_SHOWN_HIDDEN else ''
    known = _known_hidden(hits)
    raise HiddenMemberError(f'压缩包内含以 . 开头的隐藏文件/目录: {shown}{more}',
                            f'压缩包内含 {len(hits)} 个以 . 开头的隐藏文件/目录'
                            + (f' (如 {"、".join(known)})' if known else ''))


# 隐藏项里常见、可以在群里点名的那几个: 固定词表, 是本插件写的字, 不是上传者起的名字
_KNOWN_HIDDEN = ('.git', '.github', '.gitignore', '.gitattributes', '.gitmodules', '.DS_Store',
                 '.vscode', '.vs', '.idea', '.clang-format', '.editorconfig', '.env', '__MACOSX')


def _known_hidden(hits) -> list:
    """命中项里落在 _KNOWN_HIDDEN 词表内的 (去重保序), 群消息只拿这些举例。"""
    out = []
    for hit in hits:
        parts = hit.split('/')
        name = '__MACOSX' if '__MACOSX' in parts else parts[-1]
        if name in _KNOWN_HIDDEN and name not in out:
            out.append(name)
    return out


def is_script(name: str) -> bool:
    """单个文件名 / 成员路径是不是 .py (不分大小写)。"""
    return (name or '').replace('\\', '/').strip().rstrip('/').lower().endswith('.py')


def script_members(names) -> list:
    """列出 .py 成员 (任意层级), 去重保序。"""
    out = []
    for raw in names:
        norm = (raw or '').replace('\\', '/').strip().strip('/')
        if is_script(norm) and norm not in out:
            out.append(norm)
    return out


def _reject_scripts(names):
    """解压**前**的预检: 带 .py 就整包拒收, 一个字节都不落盘。

    不能放行的理由在主框架: 它每 2 秒递归扫一遍**每个插件目录** (data/ 也在内), 任何
    .py (不以 _ 开头) 新增 / 修改 / 删除都会热重载那个插件。上传物在本插件里要落到
    data/staging (解压)、data/backups 与 data/pending (替换与回滚), 部署进 games/ 又
    落在 LGTBot_ElainaBot 的插件目录下 —— 落到哪, 就重载谁。本插件被重载时 cancel_all
    会取消正在跑的上传任务: 上传者只看到「已收到」就再没下文, 记录里只剩「任务被取消」。

    游戏目录本来也用不到 .py: CMake 只认 mygame.cc、头文件、rule.md、icon.png、resource/
    与 option.cmake; 实测出事的那个包里, .py 只是重新生成素材用的开发脚本。
    ``__init__.py`` 这类 _ 开头的不会触发重载, 但同样没有理由进游戏目录, 一并拦下。
    """
    hits = script_members(names)
    if not hits:
        return
    shown = '、'.join(hits[:_MAX_SHOWN_HIDDEN])
    more = f' 等 {len(hits)} 个' if len(hits) > _MAX_SHOWN_HIDDEN else ''
    raise ScriptMemberError(f'压缩包内含 .py 文件: {shown}{more}',
                            f'压缩包内含 {len(hits)} 个 .py 文件')


def _limit(msg: str) -> ArchiveError:
    """只含固定文案与数字的错误 (超限之类): 明细与群里的说法是同一句。"""
    return ArchiveError(msg, msg)


# ==================== 解压 ====================

def _extract_zip(data: bytes, dest: str, limits: dict) -> int:
    total = 0
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        infos = zf.infolist()
        if len(infos) > limits['max_files']:
            raise _limit(f'压缩包成员数 {len(infos)} 超过上限 {limits["max_files"]}')
        _reject_hidden(i.filename for i in infos)
        _reject_scripts(i.filename for i in infos if not i.is_dir())
        for info in infos:
            name = _safe_member_name(info.filename)
            if not name:
                continue
            target = os.path.join(dest, *name.split('/'))
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            total += info.file_size
            if total > limits['max_uncompressed']:
                raise _limit(f'解压后体积超过上限 {limits["max_uncompressed"] / 1048576:.0f} MB')
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, 'wb') as out:
                shutil.copyfileobj(src, out, 65536)
    return total


def _extract_tar(data: bytes, dest: str, limits: dict) -> int:
    total = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:*') as tf:
        members = tf.getmembers()
        if len(members) > limits['max_files']:
            raise _limit(f'压缩包成员数 {len(members)} 超过上限 {limits["max_files"]}')
        _reject_hidden(m.name for m in members)
        _reject_scripts(m.name for m in members if not m.isdir())
        for m in members:
            name = _safe_member_name(m.name)
            if not name:
                continue
            if m.issym() or m.islnk():
                raise ArchiveError(f'压缩包含链接成员 (不允许): {m.name}', '压缩包含链接成员 (不允许)')
            if not (m.isfile() or m.isdir()):
                raise ArchiveError(f'压缩包含特殊文件成员 (不允许): {m.name}',
                                   '压缩包含特殊文件成员 (不允许)')
            target = os.path.join(dest, *name.split('/'))
            if m.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            total += m.size
            if total > limits['max_uncompressed']:
                raise _limit(f'解压后体积超过上限 {limits["max_uncompressed"] / 1048576:.0f} MB')
            os.makedirs(os.path.dirname(target), exist_ok=True)
            src = tf.extractfile(m)
            if src is None:
                continue
            with src, open(target, 'wb') as out:
                shutil.copyfileobj(src, out, 65536)
    return total


def extract(data: bytes, filename: str, dest: str, limits: dict) -> dict:
    """解压到 dest (必须为空目录)。返回 {'total_size', 'root'}; 失败抛 ArchiveError。

    ``root`` 是压缩包唯一顶层目录名 (若压缩包直接把文件平铺在根则为空串),
    用于决定部署后的目录名。
    """
    low = (filename or '').lower()
    os.makedirs(dest, exist_ok=True)
    if low.endswith('.zip') or data[:2] == b'PK':
        total = _extract_zip(data, dest, limits)
    elif low.endswith(('.tar.gz', '.tgz', '.tar.bz2', '.tbz2', '.tar.xz', '.txz', '.tar')):
        total = _extract_tar(data, dest, limits)
    elif low.endswith(('.rar', '.7z')):
        raise _limit('暂不支持 rar / 7z, 请改用 zip 或 tar.gz 重新打包')
    else:
        # 无扩展名兜底: 依次尝试 zip / tar
        try:
            total = _extract_zip(data, dest, limits)
        except zipfile.BadZipFile:
            try:
                total = _extract_tar(data, dest, limits)
            except tarfile.TarError as e:
                raise ArchiveError(f'无法识别的压缩格式: {e}', '无法识别的压缩格式') from e
    entries = [e for e in os.listdir(dest)]
    root = entries[0] if len(entries) == 1 and os.path.isdir(os.path.join(dest, entries[0])) else ''
    return {'total_size': total, 'root': root}


# ==================== 待审核内容采集 ====================

def _read_text(path: str, limit: int) -> str:
    """读文本 (最多 ``limit`` + 1 个字符, 多读一个用于判断是否触顶)。"""
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            return f.read(limit + 1)
    except OSError:
        return ''


def _is_rule_file(low_name: str) -> bool:
    return (low_name in ('rule.md', 'readme.md', 'rule.txt', 'readme')
            or low_name.startswith('rule.'))


def _text_priority(low_name: str) -> int:
    """文本文件的读取次序 (数字越小越先读)。

    送审已改为「全包全文或整包拒收」, 次序不再决定哪些文件能进 texts; 保留它
    只为两点: 超限时 ``oversize['hit']`` 报的是压垮预算的那个大文件而不是
    rule.md, 以及读取次序稳定可预期。
    """
    if _is_rule_file(low_name):
        return 0    # 规则说明: 标准一「原作标注」的判断依据
    if low_name == PROPS_FILE:
        return 1    # 游戏属性: game_name / game_desc 的来源
    return 2


def collect(root_dir: str, limits: dict) -> dict:
    """遍历解压结果, 产出送审素材 (仅文字: 图片/字体等二进制资源只进清单, 不读内容)。

    返回:
      ``tree``    [{path, size, kind}]      全部文件清单 (kind: text/image/font/binary)
      ``texts``   [{path, content}]         文本内容 (**全文, 不截断**)
      ``rule_files`` 命中 rule*.md / readme 的路径列表
      ``props_source`` mygame.cc 完整原文 (供本地解析游戏属性, 不受预算约束)
      ``oversize`` 文本总量超过 text_budget 时的详情, 未超为 None

    文本要么全文进 ``texts``, 要么整包判 ``oversize`` 交由上层拒收 —— 不存在
    「送了一半」的中间态 (见文件头的说明)。``oversize`` 时 ``texts`` 为空,
    但 ``tree`` / ``rule_files`` / ``props_source`` 照常完整, 便于给出超限详情。
    """
    tree, rule_files, pending = [], [], []
    props_source = ''
    budget = max(0, int(limits.get('text_budget', 0)))
    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in ('.git', '__pycache__', 'node_modules'))
        for fn in sorted(filenames):
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root_dir).replace('\\', '/')
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            low = fn.lower()
            if low.endswith(IMAGE_EXTS):
                kind = 'image'
            elif low.endswith(FONT_EXTS):
                kind = 'font'
            elif low.endswith(TEXT_EXTS):
                kind = 'text'
            else:
                kind = 'binary'
            tree.append({'path': rel, 'size': size, 'kind': kind})
            if _is_rule_file(low):
                rule_files.append(rel)
            if low == PROPS_FILE and not props_source:
                props_source = _read_text(full, _MAX_PROPS_READ)
            if kind == 'text':
                # 排序键带上遍历序号, 同优先级内仍按原来的目录遍历顺序发放
                pending.append((_text_priority(low), len(pending), rel, full, size))

    texts, total, oversize = [], 0, None
    for _, _, rel, full, size in sorted(pending):
        if not size:
            # 0 字节文件也要留一条空记录: 清单里有、内容块里没有, 模型只能理解成
            # 「这个文件的内容没给我」, 进而判送审不完整、依据不足。
            texts.append({'path': rel, 'content': ''})
            continue
        # 单个文件最多读 budget+1 字: 就算它自己就超总预算, 也不会整个读进内存
        content = _read_text(full, budget)
        if not content:
            texts.append({'path': rel, 'content': ''})
            continue
        total += len(content)
        if total > budget:
            oversize = _oversize(tree, budget, rel)
            texts = []          # 不送审了, 内容没必要继续占内存
            break
        texts.append({'path': rel, 'content': content})
    # rule.md 必须优先送审: 把它排到文本列表最前面
    texts.sort(key=lambda t: (0 if t['path'].lower().endswith('rule.md') else 1, t['path']))
    return {'tree': tree, 'texts': texts, 'rule_files': rule_files,
            'props_source': props_source, 'oversize': oversize}


def _oversize(tree: list, budget: int, hit: str) -> dict:
    """超限详情: 总量 (按字节, 免得为了报个数把超大文件全读一遍) + 最大的几个文本文件。"""
    texts = [(it['size'], it['path']) for it in tree if it['kind'] == 'text']
    texts.sort(reverse=True)
    return {'budget': budget, 'hit': hit, 'text_files': len(texts),
            'text_bytes': sum(s for s, _ in texts),
            'largest': [{'path': p, 'size': s} for s, p in texts[:5]]}


def missing_required(tree: list, required: list) -> list:
    """压缩包完整性检查: 必需文件按**文件名**在任意层级匹配 (大小写不敏感)。

    返回缺少的文件名列表 (空 = 完整)。这是纯结构检查, 与 AI 审核无关,
    force 上传同样执行。
    """
    present = {os.path.basename(item.get('path', '')).lower() for item in tree}
    out = []
    for name in required or []:
        name = str(name or '').strip()
        if name and name.lower() not in present and name not in out:
            out.append(name)
    return out


def collect_single(data: bytes, filename: str, limits: dict) -> dict:
    """单文件上传的送审素材, 结构与 ``collect`` 一致 (只有一个成员, 仅文字送审)。"""
    low = (filename or '').lower()
    if low.endswith(IMAGE_EXTS):
        kind = 'image'
    elif low.endswith(FONT_EXTS):
        kind = 'font'
    elif low.endswith(TEXT_EXTS):
        kind = 'text'
    else:
        kind = 'binary'
    tree = [{'path': filename, 'size': len(data), 'kind': kind}]
    texts, raw, oversize = [], '', None
    budget = max(0, int(limits.get('text_budget', 0)))
    if kind == 'text':
        raw = data.decode('utf-8', errors='replace')
        if len(raw) > budget:
            # 与 collect 同一原则: 超限就拒收, 不截断送审
            oversize = _oversize(tree, budget, filename)
        else:
            texts.append({'path': filename, 'content': raw})
    rule_files = [filename] if low.endswith('rule.md') else []
    # 属性解析用完整原文, 不受送审上限约束
    props_source = raw[:_MAX_PROPS_READ] if os.path.basename(low) == PROPS_FILE else ''
    return {'tree': tree, 'texts': texts, 'rule_files': rule_files,
            'props_source': props_source, 'oversize': oversize}
