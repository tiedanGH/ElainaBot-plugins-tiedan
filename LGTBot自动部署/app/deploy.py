"""把复审通过的内容放进 lgtbot 上传目录; 正式编译没过再撤回来。

落地有两种:
  · 整包 (``whole``)  整个 ``<上传目录>/<游戏目录>/`` 换掉
  · 单文件            只换传上来的那几个文件, 目录里其余的不动

被替换的旧内容一律先挪进 ``data/backups/<游戏目录>.<时间戳>/`` (单文件的只有被换掉的那几个) —— 编译出结论
之前, 它是撤回的唯一来源; 面板没开「保留旧版本」时上线成功后再删 (discard_backup)。

动文件之前先由 ``prepare`` 算好怎么撤回 (undo), 调用方把它记进上传记录再 ``land``: 就算进程半路没了,
下次加载照着 undo 也能恢复原状 (见 pending._go_live)。rollback 因此按「文件现在在哪」决定怎么收拾, 做到
哪一步断的都能接着来, 重复执行也没事。

路径只由「上传目录 + 游戏目录名 + 文件名」拼出来, 逐个校验过名字, 不能被拿去动上传目录以外的东西。
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import time

from . import store

_ARCHIVE_SUFFIXES = ('.tar.gz', '.tar.bz2', '.tar.xz', '.tgz', '.tbz2', '.txz',
                     '.tar', '.zip', '.rar', '.7z')

# 新游戏目录名: LGTBot 编译时把目录名当 C++ 命名空间用 (games/CMakeLists.txt 定义
# GAME_MODULE_NAME=<目录名>, 游戏代码里写 namespace GAME_MODULE_NAME {...}), 所以必须是
# 标识符 —— - . 空格与中文都编不过; 再按 LGTBot 现有游戏目录的写法限定全小写。
# 长度上限与编译 API 的目标名白名单一致 (compile._TARGET_RE)
_GAME_NAME_RE = re.compile(r'[a-z_][a-z0-9_]{0,62}')


def strip_archive_ext(name: str) -> str:
    """去掉压缩包扩展名 (含 .tar.gz 这类复合扩展)。"""
    base = (name or '').strip()
    low = base.lower()
    for ext in _ARCHIVE_SUFFIXES:
        if low.endswith(ext):
            return base[: -len(ext)]
    return base


def bad_name(name: str) -> str:
    """校验用户可控的目录名 / 压缩包名; 返回错误信息, 空串表示合法。

    错误信息**不带名字本身**: 它会被原样发进群, 而名字是上传者起的 (见 CLAUDE.md)。
    """
    if not name:
        return '名称为空'
    if '/' in name or '\\' in name or '..' in name:
        return '名称不合法 (不能含 / \\ 或 ..)'
    if name.startswith('.') or name in ('.', '..'):
        return '名称不合法 (不能以 . 开头)'
    if any(c in name for c in ':*?"<>|'):
        return '名称含非法字符 (: * ? " < > |)'
    return ''


def bad_game_name(name: str) -> str:
    """新游戏目录名的规范 (见 _GAME_NAME_RE); 返回错误信息, 空串表示合规。

    只管**新建**的目录 (flow.handle 调用): 已有目录的名字早定了, 不拿这条卡它的更新。
    错误信息同样不带名字本身 —— 会进群。
    """
    if _GAME_NAME_RE.fullmatch(name or ''):
        return ''
    return '新游戏目录名必须全部小写: 仅可使用小写字母、数字和下划线 _, 不能以数字开头, 最长 63 个字符'


def check_target(target: dict) -> str:
    """校验上传目录配置; 返回错误信息, 空串表示可用 (会发进群, 所以不带服务器路径)。"""
    key = (target or {}).get('key') or '上传'
    path = (target or {}).get('path') or ''
    if not path:
        return f'{key} 上传目录未配置, 请在后台面板「LGTBot 自动部署」页填写'
    if not os.path.isabs(path) or not os.path.isdir(path):
        return f'{key} 上传目录配置有误 (须是已存在的绝对路径), 请管理员在后台面板检查'
    return ''


def live_dir(target: dict, game: str) -> str:
    """这个游戏在上传目录里的位置 (不管存不存在)。"""
    return os.path.join(os.path.realpath(target['path']), game)


def listing(root: str) -> dict:
    """{相对路径: 绝对路径}, 按名字排好。"""
    out = {}
    for d, dirs, names in os.walk(root):
        dirs.sort()
        for n in sorted(names):
            full = os.path.join(d, n)
            out[os.path.relpath(full, root).replace(os.sep, '/')] = full
    return out


def reload_triggers(path: str) -> list:
    """目录里会让主框架热重载的文件 (相对路径): 与框架的文件监视同一条规则 ——
    文件名以 .py 结尾、不以 _ 开头 (见 core/plugin/_watcher.py)。

    被替换的旧版本要挪进 data/backups, 那在本插件目录里; 带着这种文件挪进去, 框架下一轮扫描就会
    重载本插件, 正在跑的上线当场被打断。新上传的包在解压前就拦了 .py (archive._reject_scripts),
    能走到这里的只有服务器上早就有的旧目录 —— 比如以前强制上传进去的。
    """
    return [p for p in listing(path) if p.endswith('.py') and not p.rsplit('/', 1)[-1].startswith('_')]


# ==================== 落地 ====================

def prepare(content: str, game: str, whole: bool, target: dict) -> tuple[dict, str]:
    """算出这次落地怎么撤回, 一个文件都不动。返回 (undo, 错误)。

    undo: ``names`` 要换的文件 (整包为空), ``had`` 其中原来就有的 (整包是「目录原来在不在」),
    ``backup`` 旧内容挪去 backups/ 下的哪里。
    """
    err = check_target(target) or bad_name(game)
    if err:
        return {}, err
    live, names = live_dir(target, game), []
    exists = os.path.isdir(live)
    if whole:
        hits = reload_triggers(live) if exists else []
        if hits:
            shown = '、'.join(hits[:5]) + (f' 等 {len(hits)} 个' if len(hits) > 5 else '')
            return {}, (f'正式目录中的旧版本含有 .py 文件 ({shown}), 替换时移入备份会触发框架热重载并中断上线, '
                        '请先在服务器上删除这些文件')
        had = exists
    else:
        if not exists:
            return {}, '正式目录中已不存在该游戏, 单文件更新无法上线'
        names = sorted(os.listdir(content))
        clash = [n for n in names if os.path.isdir(os.path.join(live, n))]
        if clash:
            return {}, f'正式目录中存在同名文件夹: {"、".join(clash)}'
        had = [n for n in names if os.path.exists(os.path.join(live, n))]
    base, i = f'{game}.{time.strftime("%Y%m%d-%H%M%S")}', 0
    backup = base
    while os.path.lexists(os.path.join(store.BACKUPS_DIR, backup)):     # 时间戳只到秒, 撞名就加序号
        i += 1
        backup = f'{base}-{i}'
    return {'game': game, 'whole': whole, 'names': names, 'had': had, 'backup': backup}, ''


def land(content: str, undo: dict, target: dict):
    """照 ``undo`` 把 ``content`` 放进正式目录。写盘出错抛 OSError, 由调用方 rollback。"""
    live, backup = live_dir(target, undo['game']), os.path.join(store.BACKUPS_DIR, undo['backup'])
    if undo['whole']:
        if undo['had']:
            os.makedirs(store.BACKUPS_DIR, exist_ok=True)
            shutil.move(live, backup)
        # 复制而不是挪走: 没上成还要留在暂存区。不带原来的修改时间, 理由见 _touch
        shutil.copytree(content, live, copy_function=shutil.copyfile)
        return
    for name in undo['names']:
        if name in undo['had']:
            os.makedirs(backup, exist_ok=True)
            shutil.move(os.path.join(live, name), os.path.join(backup, name))
        shutil.copyfile(os.path.join(content, name), os.path.join(live, name))


def rollback(undo: dict, target: dict) -> str:
    """撤回一次落地: 新内容拿走, 原来有的放回原位。返回要让管理员知道的问题, 空串 = 恢复好了。

    恢复到一半写盘出错抛 OSError, undo 还得留着, 修好再来一次。原来有东西、备份却不在 (还没挪过去进程就
    没了, 或者备份被人删了) 就不动正式目录: 撤掉新的却放不回旧的, 等于把这个游戏的源码整个弄没了。
    """
    live, backup = live_dir(target, undo['game']), os.path.join(store.BACKUPS_DIR, undo['backup'])
    if undo['whole']:
        pairs = [(live, backup, undo['had'])]
    else:
        pairs = [(os.path.join(live, n), os.path.join(backup, n), n in undo['had']) for n in undo['names']]
    lost = False
    for now, old, had in pairs:
        if had and not os.path.lexists(old):
            lost = True
            continue
        if os.path.lexists(now):
            _remove(now)
        if had:
            shutil.move(old, now)
            _touch(now)
    with contextlib.suppress(OSError):
        os.rmdir(backup)
    return '未找到旧版本的备份, 正式目录未作改动' if lost else ''


def _touch(path: str):
    """把放回去的文件的修改时间刷成现在。

    make 只按修改时间判断要不要重编。放回去的旧版本带着当初的时间戳, 而编译目录里可能还留着新版本编出来的
    .o —— 它比旧源码新, 下次编译就直接拿它去链接。落地时不带原来的修改时间, 是同一个道理。
    """
    now = time.time()
    for f in listing(path).values() if os.path.isdir(path) else [path]:
        with contextlib.suppress(OSError):
            os.utime(f, (now, now))


def _remove(path: str):
    """删掉上传目录里的一个目录或文件。

    先整个挪进 data/staging 再删: 同一文件系统下这一步是一次 rename, 上传目录里要么整份还在、要么整份没了,
    不会因为删到一半出错而留个半截目录 (那和编不过的代码一样, 会卡住下次完整编译)。
    """
    os.makedirs(store.STAGING_DIR, exist_ok=True)
    trash = os.path.join(store.STAGING_DIR, f'_rollback-{os.urandom(4).hex()}')
    shutil.move(path, trash)
    if os.path.isdir(trash) and not os.path.islink(trash):
        shutil.rmtree(trash, ignore_errors=True)
    else:
        with contextlib.suppress(OSError):
            os.remove(trash)


def discard_backup(undo: dict):
    """上线成功而面板没开「保留旧版本」: 只为撤回临时留的旧内容删掉。"""
    shutil.rmtree(os.path.join(store.BACKUPS_DIR, undo['backup']), ignore_errors=True)
