"""审核记录与数据文件管理 (全部落在插件 data/ 目录)。

    data/
    ├── config.yaml              插件配置
    ├── permissions.json         目录绑定 (谁能更新哪个游戏目录)
    ├── at_all.json              每个游戏那一次 @全体 用没用 (见 announce.py)
    ├── at_all_log.json          @全体 的预约与发送记录 (面板「@全体」页)
    ├── at_all_templates.json    @全体 模板; 没有这个文件就用默认的 (templates.DEFAULTS)
    ├── records.jsonl            审核记录 (一行一条, 便于追加与轮转)
    ├── reviews/<记录号>.md      模型的完整回复 (群里不输出, 只在此留档)
    ├── archives/<记录号>_x.zip  原压缩包留档 (keep_archive 开启时)
    ├── staging/<记录号>/        解压用的临时目录 (用完就删)
    ├── pending/<记录号>/<游戏目录>/  暂存区: 等复审、等上线的内容 (见 pending.py)
    ├── sandbox/                 沙箱编译的临时目录 (编完就删)
    ├── trials/<记录号>/         试跑的结果 result.json 和每张图 (见 trial.py); lib/ 是等着试跑的游戏库, 用完就删
    ├── backups/<游戏目录>.<时间戳>/  上线时换下来的旧内容 (单文件更新只有被换掉的那几个)
    ├── diagnostics/<记录号>.json  未能定位到文件时的原始消息载荷
    └── reports/<记录号>-<随机串>.html  初审未通过 / 编译测试未通过的报告页 (见 report.py)

审核记录不限条数, 只留最近 KEEP_DAYS 天; 到期由 prune_records / prune_files 连同上面各目录里
同样到期的留档一起删 (flow._rotate 加载时与每天各跑一次)。还在暂存区里的不会过期。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import time

from .config import DATA_DIR

RECORDS_FILE = os.path.join(DATA_DIR, 'records.jsonl')
PERMS_FILE = os.path.join(DATA_DIR, 'permissions.json')
AT_ALL_FILE = os.path.join(DATA_DIR, 'at_all.json')
AT_ALL_LOG_FILE = os.path.join(DATA_DIR, 'at_all_log.json')
TEMPLATES_FILE = os.path.join(DATA_DIR, 'at_all_templates.json')
REVIEWS_DIR = os.path.join(DATA_DIR, 'reviews')
ARCHIVES_DIR = os.path.join(DATA_DIR, 'archives')
STAGING_DIR = os.path.join(DATA_DIR, 'staging')
BACKUPS_DIR = os.path.join(DATA_DIR, 'backups')
PENDING_DIR = os.path.join(DATA_DIR, 'pending')
SANDBOX_DIR = os.path.join(DATA_DIR, 'sandbox')
TRIALS_DIR = os.path.join(DATA_DIR, 'trials')
DIAG_DIR = os.path.join(DATA_DIR, 'diagnostics')
# 唯一一个会被 Web 服务器直接对外提供的目录 (站点侧反代), 文件名带随机串防枚举
REPORTS_DIR = os.path.join(DATA_DIR, 'reports')

KEEP_DAYS = 90                   # 审核记录与各种留档保留多久
_SAFE_NAME = '-_.'
PROPS_FILE = 'mygame.cc'         # 游戏名 / 简介写在这个文件里


def init():
    for d in (DATA_DIR, REVIEWS_DIR, ARCHIVES_DIR, STAGING_DIR, BACKUPS_DIR, PENDING_DIR,
              TRIALS_DIR, DIAG_DIR, REPORTS_DIR):
        os.makedirs(d, exist_ok=True)


def new_record_id() -> str:
    """记录号: 20260730-143210-8f3a (可读 + 唯一, 同时用作各类文件名前缀)。"""
    return time.strftime('%Y%m%d-%H%M%S') + '-' + os.urandom(2).hex()


def safe_filename(name: str) -> str:
    """清洗成安全文件名 (去目录分隔符与控制字符), 空则给兜底名。"""
    base = os.path.basename((name or '').replace('\\', '/')).strip()
    out = ''.join(c for c in base if c.isalnum() or c in _SAFE_NAME or ord(c) > 127)
    return out[:120] or 'upload.bin'


# ==================== 记录 ====================
# 一次上传一条, 走到哪一步看 stage:
#   received 正在处理 → testing 等沙箱编译 → staged 等人工复审 → queued 等上线 → deployed 已上线
# 收尾的还有: denied 复审没过 / test 编译测试没过 / merged 被同一游戏的新上传取代或并入 (into 是哪条),
# 以及初审那边的各种失败 (见 flow)。recompile 是 2.0 以前 /compile 留下的

WAITING = ('testing', 'staged')             # 还没过人工复审
ACTIVE = WAITING + ('queued',)              # 还在暂存区里
LIVE = ('deployed', 'recompile')


def save_record(record: dict):
    """写入一条记录: 已有这个记录号就改写那一行, 没有就追加。_ 开头的字段不落盘。写不进去抛 OSError。"""
    init()
    data = {k: v for k, v in record.items() if not k.startswith('_')}
    lines, rid = _lines(), record['id']
    at = next((i for i in reversed(range(len(lines))) if _line_id(lines[i]) == rid), len(lines))
    lines[at:at + 1] = [json.dumps(data, ensure_ascii=False, default=str) + '\n']
    _write_lines(lines)


def _lines() -> list:
    if not os.path.isfile(RECORDS_FILE):
        return []
    with open(RECORDS_FILE, encoding='utf-8') as f:
        return [s if s.endswith('\n') else s + '\n' for s in f if s.strip()]


def _write_lines(lines: list):
    """先写临时文件再原子替换, 中途出错不会把索引写坏。"""
    tmp = RECORDS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.writelines(lines)
    os.replace(tmp, RECORDS_FILE)


def list_records(limit: int = 0) -> list:
    """倒序返回记录 (不含模型原文, 原文用 get_review_text 单独取); ``limit`` 只取最近几条, 0 = 全部。"""
    if not os.path.isfile(RECORDS_FILE):
        return []
    try:
        with open(RECORDS_FILE, encoding='utf-8') as f:
            lines = f.readlines()[-max(0, limit):]
    except OSError:
        return []
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    out.reverse()
    return out


def find_by_sha(sha: str, exclude_id: str = '', accept=None) -> dict | None:
    """按内容 sha256 找最近一条同内容记录 (重复上传拒收用)。

    只认字节完全一致 —— 改了一个字符 sha 就变, 不会误伤真正的更新。``accept`` 给定时
    只认它放行的记录: flow 用它跳过没对内容下结论的那些 (见 flow._settled)。
    """
    if not sha:
        return None
    return next((r for r in list_records()
                 if r.get('sha256') == sha and r.get('id') != exclude_id
                 and (accept is None or accept(r))), None)


def game_of(r: dict) -> str:
    """这条记录是哪个游戏目录的。"""
    return str(r.get('folder') or r.get('deploy_name') or '')


def landed(r: dict, game: str) -> bool:
    """这条记录上过线没有, 上的是不是这个游戏目录。"""
    return r.get('stage') in LIVE and game_of(r) == game


def last_game_record(game: str) -> dict | None:
    """某个游戏目录最近一条上过线的记录。"""
    return next((r for r in list_records() if landed(r, game)), None) if game else None


def reviewed(r: dict) -> bool:
    """这份内容过了审、名字可以在群里报: 人工复审通过并上线了的 (2.0 以前是初审通过并落地的)。

    force 没审过: 只有主人能用, 但名字是上传者起的, 照样不报。
    """
    return r.get('stage') in LIVE and bool(r.get('approved') or r.get('verdict') == 'pass')


def props_record(game: str, records: list | None = None) -> dict | None:
    """服务器上这份 mygame.cc 是哪次上传写的 (编译没过、代码已经撤下来的不算; 单文件更新了别的
    文件也不算)。没有记录 = 上游自带 / 管理员手放, 或那条记录过期删了。"""
    for r in list_records() if records is None else records:
        if landed(r, game) and not (r.get('rollback') or {}).get('ok') and (
                r.get('mode') != 'file' or r.get('whole')
                or PROPS_FILE in (r.get('files') or [str(r.get('filename') or '').lower()])):
            return r
    return None


def get_record(rid: str) -> dict | None:
    return next((r for r in list_records() if r.get('id') == rid), None)


def delete_record(rid: str, with_files: bool = True) -> dict:
    """删除单条记录; ``with_files`` 时连同该记录的留档文件一并删。还在处理、还在暂存区里的不能删。

    返回 ``{ok, error, files}``, files 是实际删掉的留档路径。

    注意: 删掉记录会让 ``find_by_sha`` 查不到这条内容, 也就是**同一个包可以重新
    上传**了 —— 这正是查重被误伤时的人工解法, 不是副作用。
    """
    rid = str(rid or '').strip()
    if not rid:
        return {'ok': False, 'error': '记录号为空', 'files': []}
    target = get_record(rid)
    if target is None:
        return {'ok': False, 'error': '记录不存在', 'files': []}
    if target.get('stage') == 'received':
        return {'ok': False, 'error': '该上传仍在处理, 请稍后再删除', 'files': []}
    if target.get('stage') in ACTIVE:
        return {'ok': False, 'error': '该内容仍在暂存区, 请先在「暂存区」页通过或拒绝', 'files': []}
    try:
        _write_lines([s for s in _lines() if _line_id(s) != rid])
    except OSError as e:
        return {'ok': False, 'error': f'重写记录索引失败: {e}', 'files': []}

    removed = []
    if with_files:
        def _drop(full: str):
            if not full or not os.path.isfile(full):
                return
            try:
                os.remove(full)
                removed.append(os.path.relpath(full, DATA_DIR).replace('\\', '/'))
            except OSError:
                pass

        # 压缩包留档的文件名带原始文件名, 只能按记录里登记的路径删 —— 自己拼会拼错,
        # 甚至误删同前缀的别人留档
        _drop(resolve(str(target.get('archive_file') or '')))
        # 审核留档固定是 reviews/<记录号>.md, 名字可推导: 优先用登记路径, 记录里
        # 没登记 (如早期的重编记录) 就按约定名兜底, 免得留下孤儿 md
        _drop(resolve(str(target.get('review_file') or ''))
              or os.path.join(REVIEWS_DIR, f'{rid}.md'))
        _drop(os.path.join(DIAG_DIR, f'{rid}.json'))
        # 报告页文件名带不可推导的随机串, 只能按记录里登记的路径删 —— 漏删就等于
        # 记录已消失、页面还挂在公网上
        _drop(resolve(str(target.get('report_file') or '')))
        if os.path.isdir(trial_dir(target)) and _remove(trial_dir(target)):
            removed.append(f'trials/{rid}')
    return {'ok': True, 'error': '', 'files': removed}


def clear_records() -> int:
    """清空记录索引 (reviews/archives 里的留档文件保留, 可在文件页单独删)。还没处理完的留着。"""
    records = list_records()
    keep = {r['id'] for r in records if r.get('stage') in ACTIVE + ('received',)}
    try:
        _write_lines([s for s in _lines() if _line_id(s) in keep])
    except OSError:
        return 0
    return len(records) - len(keep)


# ==================== 到期清理 ====================
# 到没到期一律看名字里的时间 (记录号开头、备份名结尾都是 20260730-143210 这种), 不看文件的
# 修改时间: 备份是整个目录挪进来的, 里面文件的时间还是当年写的, 会把刚备份的也当成过期。

_STAMP = r'\d{8}-\d{6}'
_RID_RE = re.compile(rf'({_STAMP})-[0-9a-f]{{4}}')
_BACKUP_RE = re.compile(rf'.*\.({_STAMP})(?:-\d+)?$')


def _cutoff() -> str:
    return time.strftime('%Y%m%d-%H%M%S', time.localtime(time.time() - KEEP_DAYS * 86400))


def prune_records() -> tuple[int, set]:
    """删掉过期的审核记录, 返回 (删了几条, 过期了但留着的记录号)。过期了也留的有两种:

      · 还在暂存区里的;
      · 关闭审核时上传、之后没再审过的那条 (2.0 以前的) —— 服务器上那份内容至今没人看过, 全靠它
        认出来 (announce 不许拿没审过的内容去 @全体), 删了就跟上游自带的老游戏分不清了。
    """
    records, cutoff = list_records(), _cutoff()
    old = {r['id'] for r in records if (m := _RID_RE.match(str(r.get('id') or ''))) and m[1] < cutoff}
    keep = {r['id'] for r in records if r.get('id') in old and (
        r.get('stage') in ACTIVE
        or r.get('verdict') == 'skip' and not r.get('approved') and props_record(game_of(r), records) is r)}
    drop = old - keep
    if drop:
        _write_lines([s for s in _lines() if _line_id(s) not in drop])
    return len(drop), keep


def _line_id(line: str) -> str:
    try:
        return str(json.loads(line).get('id') or '')
    except json.JSONDecodeError:
        return ''                       # 坏行原样保留, 不在清理时顺手丢数据


def prune_files(keep: set = frozenset()) -> int:
    """删掉过期的留档: 审核留档、原压缩包、报告页、诊断、暂存、试跑结果、备份。返回删了几份。

    按名字扫目录, 不靠记录里登记的路径 —— 记录早被单独删掉、留档却还在的也一并收走。
    ``keep`` 是 prune_records 说要留的记录号。
    """
    cutoff, n = _cutoff(), 0
    for root in (REVIEWS_DIR, ARCHIVES_DIR, REPORTS_DIR, DIAG_DIR, PENDING_DIR, STAGING_DIR, TRIALS_DIR):
        for name in _names(root):
            m = _RID_RE.match(name)
            if m and m[1] < cutoff and m[0] not in keep:
                n += _remove(os.path.join(root, name))
    return n + _prune_backups(BACKUPS_DIR, cutoff)


def _prune_backups(folder: str, cutoff: str) -> int:
    """名字带时间戳的是一份备份 (<目录>.<时间戳>/ 或 <文件>.<时间戳>); 不带的是分组目录
    (单文件备份的 backups/<文件夹>/、旧版的 backups/lgtbot/), 往里找, 掏空了就收掉。"""
    n = 0
    for name in _names(folder):
        full, m = os.path.join(folder, name), _BACKUP_RE.match(name)
        if m:
            n += _remove(full) if m[1] < cutoff else 0
        elif os.path.isdir(full):
            n += _prune_backups(full, cutoff)
            if not _names(full):
                with contextlib.suppress(OSError):
                    os.rmdir(full)
    return n


def _names(folder: str) -> list:
    try:
        return os.listdir(folder)
    except OSError:
        return []


def _remove(full: str) -> int:
    if os.path.isdir(full):
        shutil.rmtree(full, ignore_errors=True)
    else:
        with contextlib.suppress(OSError):
            os.remove(full)
    return int(not os.path.exists(full))


# ==================== 留档文件 ====================

def save_review_text(rid: str, text: str, header: str = '') -> str:
    """模型完整回复落盘, 返回相对 data/ 的路径。"""
    init()
    path = os.path.join(REVIEWS_DIR, f'{rid}.md')
    try:
        with open(path, 'w', encoding='utf-8') as f:
            if header:
                f.write(header.rstrip() + '\n\n---\n\n')
            f.write(text or '(无内容)')
    except OSError:
        return ''
    return os.path.relpath(path, DATA_DIR).replace('\\', '/')


def get_review_text(rid: str) -> str:
    path = os.path.join(REVIEWS_DIR, f'{rid}.md')
    if not os.path.isfile(path):
        return ''
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            return f.read()
    except OSError:
        return ''


def download_path(rid: str, kind: str) -> tuple[str | None, str]:
    """面板下载: 某条记录的审核留档 (``kind='md'``) 或上传原件的留档 (``kind='archive'``)。

    只按记录号取、只认记录里登记的路径 (md 另有 reviews/<记录号>.md 兜底, 与
    delete_record 同一口径), 而且必须落在对应的留档目录里 —— 这个接口不接受任何
    路径参数, 也就没有拿它读 data/ 下别的文件 (配置、权限表) 的余地。
    返回 ``(绝对路径, 错误)``。
    """
    rec = get_record(str(rid or '').strip())
    if rec is None:
        return None, '记录不存在'
    if kind == 'md':
        root = REVIEWS_DIR
        full = resolve(str(rec.get('review_file') or '')) \
            or os.path.join(REVIEWS_DIR, f'{rec.get("id")}.md')
    elif kind == 'archive':
        root = ARCHIVES_DIR
        full = resolve(str(rec.get('archive_file') or ''))
        if not full:
            return None, '该记录无压缩包留档 (上传时未开启留档)'
    else:
        return None, '未知的下载类型'
    root = os.path.realpath(root)
    full = os.path.realpath(full)
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        return None, '留档文件不存在 (可能已在「数据文件」页删除)'
    return full, ''


def append_review_text(rid: str, text: str):
    """向已有留档追加一段 (编译结果等后到的信息)。"""
    path = os.path.join(REVIEWS_DIR, f'{rid}.md')
    try:
        with open(path, 'a', encoding='utf-8') as f:
            f.write('\n\n' + (text or '').rstrip() + '\n')
    except OSError:
        pass


def _load_json(path: str, kind: type = dict):
    """读一个顶层是 ``kind`` 的 json; 没有、读不出来或不是这种都当空的。"""
    if not os.path.isfile(path):
        return kind()
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, kind) else kind()
    except (OSError, json.JSONDecodeError):
        return kind()


def _save_json(path: str, data):
    init()
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)
    os.replace(tmp, path)


# ==================== 目录更新权限 ====================
# permissions.json: {folder: {user_id, username, time}} — 新游戏上传成功时自动
# 绑定上传者, 此后仅绑定用户可更新该目录 (force 除外); 面板可增删改。
# 认人只看 user_id。昵称每条绑定都存一份, 但一个人只有一个: 写的时候他名下的一起改
# (_unify_name), 以前各存各的、对不上的, 显示时取最近那条的 (_latest_name)。

def _load_perms() -> dict:
    return {k: v for k, v in _load_json(PERMS_FILE).items() if isinstance(v, dict)}


def _latest_name(data: dict, user_id: str) -> str:
    named = [v for v in data.values() if v.get('user_id') == user_id and v.get('username')]
    return max(named, key=lambda v: str(v.get('time') or ''))['username'] if named else ''


def _unify_name(data: dict, user_id: str, username: str) -> bool:
    """这个人名下的绑定都改成这个昵称, 返回有没有改到。"""
    stale = [v for v in data.values() if v.get('user_id') == user_id and v.get('username') != username]
    for v in stale:
        v['username'] = username
    return bool(stale)


def perm_get(folder: str) -> dict | None:
    """某目录的绑定信息 {user_id, username, time}; 未绑定返回 None。"""
    item = _load_perms().get(str(folder or ''))
    return dict(item) if item else None


def perm_set(folder: str, user_id: str, username: str = '') -> dict:
    """绑定/改绑目录到用户 (面板与新游戏自动绑定共用)。没给昵称就沿用这个人已有的;
    没换人 (只改昵称) 的绑定时间不动。"""
    folder, user_id = str(folder or '').strip(), str(user_id or '').strip()
    data = _load_perms()
    username = str(username or '').strip() or _latest_name(data, user_id)
    old = data.get(folder) or {}
    since = old.get('time') if old.get('user_id') == user_id else ''
    data[folder] = {'user_id': user_id, 'username': username, 'time': since or time.strftime('%Y-%m-%d %H:%M:%S')}
    if username:
        _unify_name(data, user_id, username)
    _save_json(PERMS_FILE, data)
    return dict(data[folder])


def perm_rename(user_id: str, username: str) -> bool:
    """这个人换了昵称 (每次上传时核对)。没绑过目录、昵称是空的或没变都不写。"""
    user_id, username, data = str(user_id or ''), str(username or '').strip(), _load_perms()
    if not user_id or not username or not _unify_name(data, user_id, username):
        return False
    _save_json(PERMS_FILE, data)
    return True


def perm_delete(folder: str) -> bool:
    data = _load_perms()
    if data.pop(str(folder or ''), None) is None:
        return False
    _save_json(PERMS_FILE, data)
    return True


def perm_users() -> list:
    """按人归类 [{user_id, username, games: [{folder, time}]}]: 游戏多的在前, 目录按名字排。"""
    data, users = _load_perms(), {}
    for folder, v in sorted(data.items()):
        users.setdefault(str(v.get('user_id') or ''), []).append({'folder': folder, 'time': v.get('time') or ''})
    return [{'user_id': uid, 'username': _latest_name(data, uid), 'games': games}
            for uid, games in sorted(users.items(), key=lambda kv: (-len(kv[1]), kv[0]))]


# ==================== @全体 机会 ====================
# at_all.json: {folder: {...}} — 每个游戏一次。**没有这个目录 = 没用过**, 所以老游戏不用
# 逐个发放。与 permissions.json 分开存: 删绑定、改绑都不该把用过的那次还回去。字段:
#   state      booked 已预约 / used 已用掉; 没有 = 还没用
#   task_id, send_at, target   LGTBot 的预约 ID、发送时刻 (时间戳)、发送群; 管理员移除权限
#              也记成 used, 但没发过, 就没有这三样
#   user_id, group_id, appid   谁在哪个群用哪个 bot 约的, 出了结果往那里说
#   new_since  新游戏编译成功的时刻, LGTBot 重启之前还不能玩 (见 announce._waiting)

def at_all_get(folder: str) -> dict:
    """某目录的记账; 没用过返回空 dict。"""
    item = _load_json(AT_ALL_FILE).get(str(folder or ''))
    return dict(item) if isinstance(item, dict) else {}


def at_all_items() -> dict:
    return {k: dict(v) for k, v in _load_json(AT_ALL_FILE).items() if isinstance(v, dict)}


def at_all_set(folder: str, **fields) -> dict:
    """整条换成 ``fields``。"""
    data = _load_json(AT_ALL_FILE)
    data[str(folder)] = dict(fields)
    _save_json(AT_ALL_FILE, data)
    return dict(fields)


def at_all_clear(folder: str) -> bool:
    """删掉记账 = 机会还回去。"""
    data = _load_json(AT_ALL_FILE)
    if data.pop(str(folder or ''), None) is None:
        return False
    _save_json(AT_ALL_FILE, data)
    return True


def at_all_wait_restart(folder: str):
    """新游戏编译成功: 记下时刻, 等 LGTBot 重启过才能约。

    已经约过或用过的不动 —— 目录被删掉后又当新游戏传一遍, 也没有第二次。"""
    if not at_all_get(folder).get('state'):
        at_all_set(folder, new_since=time.time())


# at_all_log.json: [{id, folder, title, template, content, user_id, booked_at, send_at,
#   status, detail, done_at}], 新的在前; status: booked / sent / failed / cancelled。
# 与上面的记账分开: 那边只管「这一次还在不在」, 还回去就没了; 发过什么、为什么没发成看这里

def at_all_log() -> list:
    return [r for r in _load_json(AT_ALL_LOG_FILE, list) if isinstance(r, dict)]


def at_all_log_add(**fields):
    _save_json(AT_ALL_LOG_FILE, [fields] + at_all_log())


def at_all_log_done(task_id: str, status: str, detail: str = ''):
    """一条预约有了结果; 已经有结果的不再改 (同步与到点核对可能先后赶到)。"""
    rows = at_all_log()
    hit = next((r for r in rows if r.get('id') == task_id and r.get('status') == 'booked'), None)
    if hit:
        hit.update(status=status, detail=detail, done_at=time.time())
        _save_json(AT_ALL_LOG_FILE, rows)


def load_templates() -> dict | None:
    """@全体 模板 {名字: {scope, content, buttons}}, 顺序就是编号顺序; 没改过返回 None (用默认的)。"""
    if not os.path.isfile(TEMPLATES_FILE):
        return None
    return {k: v for k, v in _load_json(TEMPLATES_FILE).items() if isinstance(v, dict)}


def save_templates(data: dict):
    _save_json(TEMPLATES_FILE, data)


def save_archive(rid: str, filename: str, data: bytes) -> str:
    init()
    path = os.path.join(ARCHIVES_DIR, f'{rid}_{safe_filename(filename)}')
    try:
        with open(path, 'wb') as f:
            f.write(data)
    except OSError:
        return ''
    return os.path.relpath(path, DATA_DIR).replace('\\', '/')


def save_diagnostic(rid: str, payload: dict) -> str:
    """未能从引用消息里定位文件时, 把原始载荷存下来供排查协议字段变化。"""
    init()
    path = os.path.join(DIAG_DIR, f'{rid}.json')
    try:
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
    except OSError:
        return ''
    return os.path.relpath(path, DATA_DIR).replace('\\', '/')


def staging_path(rid: str) -> str:
    init()
    return os.path.join(STAGING_DIR, rid)


def cleanup_staging(rid: str):
    shutil.rmtree(os.path.join(STAGING_DIR, rid), ignore_errors=True)


# ==================== 暂存区的内容 ====================

def pending_dir(rec: dict) -> str:
    """这条记录在暂存区里的内容: 整包就是游戏目录, 单文件更新只有传上来的那几个文件。"""
    return os.path.join(PENDING_DIR, safe_filename(rec['id']), game_of(rec))


def trial_dir(rec: dict) -> str:
    """这条记录的试跑结果放哪; 里面的 lib/ 是沙箱编出来、等着试跑的游戏库。"""
    return os.path.join(TRIALS_DIR, safe_filename(rec['id']))


def drop_pending(rec: dict):
    """离开暂存区: 删掉内容。试跑结果留着备查, 没用上的游戏库不留。"""
    for path in (os.path.join(PENDING_DIR, safe_filename(rec['id'])), os.path.join(trial_dir(rec), 'lib')):
        shutil.rmtree(path, ignore_errors=True)


# ==================== 面板文件浏览 ====================

_TEXT_VIEW_EXTS = ('.md', '.txt', '.json', '.jsonl', '.yaml', '.yml', '.log')
_MAX_VIEW_BYTES = 512 * 1024


def resolve(rel: str) -> str | None:
    """把面板传来的相对路径解析成 data/ 内的绝对路径, 越界返回 None。"""
    if not rel:
        return None
    root = os.path.realpath(DATA_DIR)
    full = os.path.realpath(os.path.join(root, rel.replace('\\', '/').lstrip('/')))
    if full != root and not full.startswith(root + os.sep):
        return None
    return full


# 模块目录统计的固定展示顺序 (其后追加未知目录, 最后是根目录散文件)
_KNOWN_DIRS = ('reviews', 'archives', 'backups', 'pending', 'trials', 'diagnostics', 'staging')
# 按「整夹」展示与删除的目录: backups/ 的备份单元、pending/ 的暂存区内容、trials/ 的试跑结果
_UNIT_DIRS = {'backups': 'backup', 'pending': 'pending', 'trials': 'trial'}
_ROOT_STAT = '(根目录)'


def _backup_unit(rel: str) -> str:
    """把 _UNIT_DIRS 里的文件的相对路径归到前两段 (那一层的文件夹), 面板按整夹展示与删除。"""
    return '/'.join(rel.split('/')[:2])


def list_entries() -> dict:
    """数据文件列表 + 各模块目录大小统计。

    返回 ``{'entries': [...], 'stats': [...]}``:
      · entries — 普通文件为 {path, display, size, mtime, viewable, kind:'file'};
        backups/ 内的文件聚合成 {path, display, size, mtime, count, kind:'backup'},
        display 去掉 backups/ 前缀, 不展示内部文件; pending/ 同样按 pending/<记录号>
        聚合成 kind:'pending', display 为「<记录号>/<游戏目录>」; trials/ 聚合成 kind:'trial'。
      · stats — 每个顶层模块目录的 {name, size, count}, 已知目录即使为空也列出。
    """
    init()
    root = os.path.realpath(DATA_DIR)
    entries: list = []
    units: dict = {}
    stats: dict = {name: {'name': name, 'size': 0, 'count': 0} for name in _KNOWN_DIRS}
    for dirpath, dirnames, filenames in os.walk(root):
        # 沙箱是编译时的临时目录, 编完就删, 不列
        dirnames[:] = sorted(d for d in dirnames if dirpath != root or d != os.path.basename(SANDBOX_DIR))
        for fn in sorted(filenames):
            full = os.path.join(dirpath, fn)
            try:
                st = os.stat(full)
            except OSError:
                continue
            rel = os.path.relpath(full, root).replace('\\', '/')
            top = rel.split('/', 1)[0] if '/' in rel else _ROOT_STAT
            bucket = stats.setdefault(top, {'name': top, 'size': 0, 'count': 0})
            bucket['size'] += st.st_size
            bucket['count'] += 1
            if top in _UNIT_DIRS:
                parts = rel.split('/')
                unit = units.setdefault(_backup_unit(rel), {
                    'size': 0, 'mtime': 0, 'count': 0, 'kind': _UNIT_DIRS[top],
                    'display': '/'.join(parts[1:3] if top == 'pending' else parts[1:2])})
                unit['size'] += st.st_size
                unit['count'] += 1
                unit['mtime'] = max(unit['mtime'], int(st.st_mtime))
                continue
            entries.append({
                'path': rel,
                'display': rel,
                'size': st.st_size,
                'mtime': int(st.st_mtime),
                'viewable': fn.lower().endswith(_TEXT_VIEW_EXTS) and st.st_size <= _MAX_VIEW_BYTES,
                'kind': 'file',
            })
    for path, u in units.items():
        entries.append({
            'path': path,
            'display': u['display'] or path,
            'size': u['size'],
            'mtime': u['mtime'],
            'count': u['count'],
            'viewable': False,
            'kind': u['kind'],
        })
    entries.sort(key=lambda x: x['mtime'], reverse=True)
    order = {name: i for i, name in enumerate(_KNOWN_DIRS)}
    stat_list = sorted(stats.values(),
                       key=lambda s: (order.get(s['name'], 90 if s['name'] != _ROOT_STAT else 99),
                                      s['name']))
    return {'entries': entries, 'stats': stat_list}


def list_files() -> list:
    """兼容旧调用: 仅返回文件/备份单元列表。"""
    return list_entries()['entries']


def read_file(rel: str) -> tuple[str, str]:
    """读取 data/ 内的文本文件, 返回 (内容, 错误)。"""
    full = resolve(rel)
    if not full or not os.path.isfile(full):
        return '', '文件不存在'
    try:
        if os.path.getsize(full) > _MAX_VIEW_BYTES:
            return '', f'文件超过 {_MAX_VIEW_BYTES // 1024} KB, 请直接在服务器上查看'
        with open(full, encoding='utf-8', errors='replace') as f:
            return f.read(), ''
    except OSError as e:
        return '', str(e)


def delete_entry(rel: str) -> str:
    """删除 data/ 内的留档文件或备份文件夹; 返回错误信息 (空串 = 成功)。

    目录删除只允许发生在 backups/、pending/ 与 trials/ 内 (面板的整夹删除), 其余模块目录
    (reviews/ archives/ …) 只能按单个文件删; 配置文件禁止删除。
    """
    full = resolve(rel)
    if not full or not os.path.exists(full):
        return '文件不存在'
    if os.path.isdir(full):
        broot = next((r for r in map(os.path.realpath, (BACKUPS_DIR, PENDING_DIR, TRIALS_DIR))
                      if full.startswith(r + os.sep)), '')
        if not broot:
            return '仅允许删除 backups、pending 或 trials 下的文件夹'
        unit = os.path.relpath(full, broot).split(os.sep)[0]
        if any(r['id'] == unit and r.get('stage') in ACTIVE for r in list_records()):
            return '该内容仍在暂存区, 请在「暂存区」页通过或拒绝'
        shutil.rmtree(full, ignore_errors=True)
        if os.path.exists(full):
            return '删除失败, 文件可能被占用'
        # 顺手收掉空掉的目标分组目录 (backups/<目标>/), 保持列表干净
        parent = os.path.dirname(full)
        if parent != broot and not os.listdir(parent):
            with contextlib.suppress(OSError):
                os.rmdir(parent)
        return ''
    if os.path.basename(full) in ('config.yaml',):
        return '配置文件不允许删除'
    try:
        os.remove(full)
    except OSError as e:
        return str(e)
    return ''


def delete_file(rel: str) -> str:
    """兼容旧调用名。"""
    return delete_entry(rel)
