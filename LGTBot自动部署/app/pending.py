"""暂存区: 初审过了的内容先放在这里, 沙箱编译 → 人工复审 → 排队上线。

    put ─→ testing ─沙箱编译─→ staged ─面板点通过─→ queued ─正式编译─→ deployed
                  └ 编不过: test       └ 拒绝: denied       └ 没编过: 恢复原状, 退回 staged

  · 内容在 data/pending/<记录号>/<游戏目录>/, 走到哪一步记在上传记录里 —— 插件重载、机器人重启后接着做;
  · 活都由一个后台任务 (_work) 挨个干, 同一时间只编译一个: 先上线点了通过的, 再测新来的, 最后试跑 (trial.py);
  · 试跑只给复审的人参考: 进了暂存区才跑, 没跑成也不影响通过或拒绝;
  · 一个人给一个游戏只留一份等复审的: 整包取代更早的; 单文件和更早的那份并在一起 —— 改了几个文件往往是一个
    一个传的, 后传的不能把先传的顶掉;
  · 强制上传 (force) 不用等, 直接排队上线; 没上成也留在暂存区, 可以在面板重试;
  · 新游戏要重启才能玩: 队列空了再请求一次计划重启, 维护原因里写上所有等重启的新游戏 (_ask_restart)。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time

from core.base.logger import PLUGIN, get_logger, report_error

from . import archive, config, deploy, jail, notify, report, review, sandbox, store, tasks, trial
from . import compile as compilemod

log = get_logger(PLUGIN, 'LGTBot自动部署')

_POLL = 10                          # 等正式编译空出来、等上传审完时, 隔几秒看一次
_TEST_KEYS = ('status', 'error', 'returncode', 'elapsed_sec')
_COMPILE_KEYS = ('status', 'ok', 'new', 'error', 'http_status', 'elapsed_sec', 'active_matches', 'returncode', 'terminate')
_RESTART_KEYS = ('status', 'ok', 'error', 'http_status', 'enabled', 'auto', 'reason', 'active_matches', 'message')

_worker: asyncio.Task | None = None
_working = ''                       # 正在编译哪一份 (记录号), 面板显示用


# ==================== 放进来 ====================

def latest(game: str) -> dict | None:
    """这个游戏在暂存区里最近的那一份。"""
    return next((r for r in store.list_records() if r.get('stage') in store.ACTIVE and store.game_of(r) == game), None)


def _waiting(record: dict) -> list:
    """同一个人给同一个游戏传的、还没过人工复审的 (新的在前)。别人的不动: 主人强制上传不该把作者等着的那份弄没。"""
    return [r for r in store.list_records() if r.get('stage') in store.WAITING and r['id'] != record['id']
            and store.game_of(r) == store.game_of(record) and r.get('user_id') == record.get('user_id')]


def _base(record: dict) -> dict | None:
    """单文件更新要并进去的那一份。强制上传没上成的不掺和。"""
    return next((r for r in _waiting(record) if not r.get('forced')), None)


def base_files(record: dict, target: dict) -> dict:
    """单文件更新放进去之前, 游戏目录里会有哪些文件 {相对路径: 现在在哪}。"""
    rec = _base(record)
    return tree(rec, target) if rec else deploy.listing(deploy.live_dir(target, store.game_of(record)))


async def put(record: dict, source, queue: bool = False):
    """内容放进暂存区并登记。``source``: 整包是解压出来的游戏目录 (会被挪走), 单文件是文件内容。

    ``queue`` = 强制上传, 直接排队上线; 不和等复审的那份并在一起 —— 那份还没人看过。
    """
    single = isinstance(source, bytes)
    base = _base(record) if single and not queue else None
    dest = store.pending_dir(record)
    await tasks.finish(asyncio.to_thread(_fill, dest, source, store.pending_dir(base) if base else '', record['filename']))
    whole = not single or bool(base and base.get('whole'))
    record.update(stage='testing', whole=whole, files=[] if whole else sorted(os.listdir(dest)),
                  includes=[*(base.get('includes') or []), base['id']] if base else [])
    if queue:
        record.update(stage='queued', queued_at=time.time())
    store.save_record(record)
    kick()


def _fill(dest: str, source, base: str, filename: str):
    if not isinstance(source, bytes):
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(source, dest)
        return
    if base:
        shutil.copytree(base, dest)
    os.makedirs(dest, exist_ok=True)
    with open(os.path.join(dest, filename), 'wb') as f:
        f.write(source)


def tree(rec: dict, target: dict) -> dict:
    """上线之后游戏目录里会有哪些文件 {相对路径: 现在在哪}。"""
    files = deploy.listing(store.pending_dir(rec))
    if not rec.get('whole'):
        files = {**deploy.listing(deploy.live_dir(target, store.game_of(rec))), **files}
    return files


def title(files: dict, game: str) -> str:
    """mygame.cc 里写的游戏名, 读不出来用目录名。"""
    path = files.get(store.PROPS_FILE)
    src = archive._read_text(path, archive._MAX_PROPS_READ) if path else ''
    return review._clean_display(review._parse_prop(src, 'name_')) or game


def _covers(new: dict, old: dict) -> bool:
    """有了 new, old 是不是就没必要留着了。"""
    return bool(new.get('whole') or not old.get('whole') and set(old.get('files') or []) <= set(new.get('files') or []))


def _supersede(rec: dict) -> bool:
    """自己更早传的、被 rec 盖住的那几份从暂存区撤掉。返回有没有撤到。"""
    order = [r['id'] for r in store.list_records()]         # 新的在前
    olds = [r for r in _waiting(rec) if order.index(r['id']) > order.index(rec['id']) and _covers(rec, r)]
    for old in olds:
        old.update(stage='merged', into=rec['id'])
        store.save_record(old)
        store.drop_pending(old)
    return bool(olds)


# ==================== 挨个干活 ====================

def start():
    """插件加载时调用: 接着做上次没做完的。"""
    sandbox.clear()
    jail.clear()
    kick()


def kick():
    global _worker
    if _worker is None or _worker.done():
        _worker = tasks.spawn(_work())


def _next() -> tuple | None:
    """下一件活: (哪个函数, 哪一份)。"""
    recs = store.list_records()[::-1]           # 早的在前
    queued = sorted((r for r in recs if r.get('stage') == 'queued'), key=lambda r: r.get('queued_at') or 0)
    jobs = [(_go_live, r) for r in queued] + [(_test, r) for r in recs if r.get('stage') == 'testing'] + \
           [(_trial, r) for r in recs if r.get('stage') == 'staged' and (r.get('trial') or {}).get('status') == 'waiting']
    return jobs[0] if jobs else None


async def _work():
    global _working
    while True:
        job = _next()
        if job is None:
            if await _ask_restart():
                continue                        # 请求重启那会儿可能又来了新的
            return
        do, rec = job
        _working = rec['id']
        try:
            await do(rec)
        except Exception as e:  # noqa: BLE001 — 一份出意外不能卡住后面的, 留在暂存区让人看
            report_error(PLUGIN, 'LGTBot自动部署', e, context={'record': rec['id']})
            await _back(rec, f'处理时出现异常: {type(e).__name__}: {e}' + await _restore(rec))
        finally:
            _working = ''


async def _idle(cfg: dict, need_api: bool = False):
    """正式环境有编译在跑 (面板手动点的) 就等它跑完。

    ``need_api`` = 马上要用编译接口: 机器人刚重启时它还没起来, 也等一会儿。"""
    for i in range(60):
        st = await compilemod.probe_status(cfg)
        if not st['data'].get('building') and (st['ok'] or not need_api or i >= 12):
            return
        await asyncio.sleep(_POLL)


def engine_dir(target: dict) -> str:
    """引擎目录就是上传目录 (games/) 的上一级。"""
    return os.path.dirname(os.path.realpath(target['path']))


def _libs(rec: dict) -> str:
    return os.path.join(store.trial_dir(rec), 'lib')


# ---- 沙箱编译 ----

async def _test(rec: dict):
    cfg, target, game = config.all_config(refresh=True), config.upload_target(), store.game_of(rec)
    await _idle(cfg)
    res = await sandbox.build(tree(rec, target), game, engine_dir(target), _libs(rec) if cfg['trial_enabled'] else '')
    rec.update(test={k: res[k] for k in _TEST_KEYS}, used=res['used'])
    store.append_review_text(rec['id'], '## 编译测试 (沙箱)\n' + _describe_test(res))
    lines = [f'📦 {notify.what(rec)}', f'🆔 记录: {rec["id"]}']
    if res['status'] in ('failed', 'outside'):
        rec.update(stage='test', error=res['error'])
        lines.insert(0, '❌ 编译测试未通过')
        if res['status'] == 'outside':
            lines.insert(2, '❗ 原因: 代码在编译时读取了游戏和引擎以外的文件')
        lines.append(report.generate(cfg, rec, 'compile', res) or '📄 编译日志已留档, 请联系管理员在后台查看')
        lines.append(notify.uploader(rec, '请修改后重新上传'))
        store.save_record(rec)
        store.drop_pending(rec)
    else:
        rec['stage'] = 'staged'
        if cfg['trial_enabled'] and res['status'] == 'success':
            rec['trial'] = {'status': 'waiting'}
        store.save_record(rec)
        passed = [what for what, ok in (('初审', rec.get('verdict') == 'pass'), ('编译测试', res['status'] == 'success')) if ok]
        lines.insert(0, f'✅ {"和".join(passed) + "通过，" if passed else ""}已进入暂存区，等待管理员复审')
        if _supersede(rec):
            lines.insert(2, '↪️ 此前等待复审的内容已' + ('并入本次上传' if rec['includes'] else '被本次上传取代'))
        at = notify.mentions(cfg)               # 轮到管理员了, 上传者没有要做的
        lines.append(at and f'> {at} 复审通知')
    await tasks.finish(notify.tell(rec, '\n'.join(x for x in lines if x)))


_TEST_LABELS = {'success': '编译通过', 'failed': '编译未通过', 'outside': '读取了游戏和引擎以外的文件', 'error': '未完成编译'}


def _describe_test(res: dict) -> str:
    lines = [f'- 结果: {_TEST_LABELS[res["status"]]}']
    lines += [f'- {name}: {res[k]}{unit}' for k, name, unit in
              (('elapsed_sec', '用时', 's'), ('returncode', '退出码', ''), ('error', '说明', '')) if res[k] not in (None, '')]
    if res['log_tail']:
        lines.append('- 编译日志:\n```\n' + res['log_tail'] + '\n```')
    return '\n'.join(lines)


# ---- 试跑 ----

async def _trial(rec: dict):
    rid, tries, target = rec['id'], rec['trial'].get('tries', 0), config.upload_target()
    if tries >= 2:
        return _set_trial(rid, {'status': 'error', 'why': '连续两次试跑均因机器人重启或重载而中断, 已停止自动重试; 可点击「重新试跑」'})
    _set_trial(rid, {'status': 'waiting', 'tries': tries + 1})
    await _idle(config.all_config(refresh=True))
    try:
        files, engine, res = tree(rec, target), engine_dir(target), None
        if not os.path.isfile(os.path.join(_libs(rec), 'libgame.so')):         # 重新试跑的, 上次编出来的已经删了
            res = await sandbox.build(files, store.game_of(rec), engine, _libs(rec))
        if res and res['status'] != 'success':
            result = {'status': 'error', 'why': f'沙箱编译未成功: {res["error"]}'}
        else:
            result = await trial.run(store.trial_dir(rec), files, store.game_of(rec), engine)
    except Exception as e:  # noqa: BLE001 — 只是参考, 出什么意外都不能连累这一份
        report_error(PLUGIN, 'LGTBot自动部署', e, context={'record': rid})
        result = {'status': 'error', 'why': f'{type(e).__name__}: {e}'}
    _set_trial(rid, result)
    text = f'- 共进行 {result["played"]} 局, 完成 {result["finished"]} 局' if result['status'] == 'done' else f'- 试跑未完成: {result["why"]}'
    store.append_review_text(rid, f'## 试跑\n{text}' + (f'\n- 发现: {"、".join(result["bad"])}' if result.get('bad') else ''))


def _set_trial(rid: str, value: dict):
    """重新取一次记录再写: 试跑的时候面板上可能已经点了通过或拒绝。"""
    rec = store.get_record(rid)
    if rec:
        rec['trial'] = value
        store.save_record(rec)


# ---- 上线 ----

async def _go_live(rec: dict):
    cfg, target, game = config.all_config(refresh=True), config.upload_target(), store.game_of(rec)
    await _idle(cfg, need_api=True)
    if rec.get('undo'):                         # 上次做到一半就断了 (插件重载、机器人重启): 先恢复原状再从头来
        how = await _restore(rec)
        if rec.get('undo'):
            return await _back(rec, '上次上线未完成' + how)
    content = store.pending_dir(rec)
    undo, err = await asyncio.to_thread(deploy.prepare, content, game, bool(rec.get('whole')), target)
    if err:
        return await _back(rec, err)
    rec.update(undo=undo, is_new=undo['whole'] and not undo['had'])
    store.save_record(rec)                      # 先记下怎么撤回, 再动文件
    try:
        await tasks.finish(asyncio.to_thread(deploy.land, content, undo, target))
    except OSError as e:
        result = {'status': 'error', 'ok': False, 'error': f'写入文件出错: {e}'}
    else:
        result = await compilemod.request_compile(game, cfg, is_new=rec['is_new'])
    await tasks.finish(_settle(cfg, rec, result, undo, target))


async def _restore(rec: dict) -> str:
    """撤回没做完的上线, 返回接在原因后面的一句话。没恢复成的 undo 留着, 下次上线之前再试。"""
    if not rec.get('undo'):
        return ''
    try:
        lost = await tasks.finish(asyncio.to_thread(deploy.rollback, rec['undo'], config.upload_target()))
    except OSError as e:
        return f'; 恢复原状失败, 请检查服务器: {e}'
    del rec['undo']
    return f'; {lost}' if lost else '; 已恢复原状'


async def _settle(cfg: dict, rec: dict, result: dict, undo: dict, target: dict):
    """正式编译有了结论: 编过了就算上线, 没编过就恢复原状、退回暂存区。

    编不过的绝不能留在上传目录: LGTBot 的 CMake 会扫 games/ 下所有带 mygame.cc 的目录, 谁下次做完整编译都会
    卡在它身上。
    """
    rec['compile'] = {k: result.get(k) for k in _COMPILE_KEYS}
    store.append_review_text(rec['id'], '## 上线编译\n' + compilemod.describe(result))
    if not result.get('ok'):
        label, why = compilemod.STATUS_LABELS.get(result.get('status'), '编译失败'), str(result.get('error') or '')
        if label not in why:
            why = f'{label}: {why}' if why else label
        return await _back(rec, why + await _restore(rec))

    game = store.game_of(rec)
    del rec['undo']
    rec.update(stage='deployed', live_at=time.time(), note='', title=title(deploy.listing(deploy.live_dir(target, game)), game),
               backup=f'backups/{undo["backup"]}' if undo['had'] and cfg.get('keep_replaced_backup', True) else '')
    if undo['had'] and not rec['backup']:
        await asyncio.to_thread(deploy.discard_backup, undo)
    if rec['is_new']:
        try:
            if not rec.get('forced'):
                store.perm_set(game, rec['user_id'], rec['username'])
                rec['perm_bound'] = True
            store.at_all_wait_restart(game)     # @全体 宣传要等重启后、游戏真能玩了才开放
        except OSError as e:
            log.warning(f'「{game}」绑定目录或登记待重启失败: {e}')
    store.save_record(rec)
    store.drop_pending(rec)
    _supersede(rec)
    log.info(f'🚀 {game} 已上线 (记录 {rec["id"]})')
    await notify.tell(rec, _live_text(rec))


async def _back(rec: dict, why: str):
    """没上成, 退回暂存区。只在面板提示; 强制上传是主人在群里发起的, 群里也回一句。"""
    rec.update(stage='staged', note=why)
    store.save_record(rec)
    log.warning(f'{store.game_of(rec)} 上线未成功 (记录 {rec["id"]}): {why}')
    if rec.get('forced'):
        await notify.tell(rec, '\n'.join(['❌ 强制上传未能上线, 原因见后台「暂存区」, 可在该页重试或拒绝',
                                          f'📦 {notify.what(rec)}', f'🆔 记录: {rec["id"]}', notify.uploader(rec)]))


def _live_text(rec: dict) -> str:
    """上线了的消息。复审通过的才报游戏名; 强制上传没审过, 不报。"""
    name = f'《{notify.escape(rec["title"])}》' if store.reviewed(rec) else ''
    head = '✅ 复审通过，' if name else '✅ 强制上传完成，'
    if rec['is_new']:
        lines = [f'{head}新游戏{name}已编译，请等待机器人重启']
        left = rec['compile']['active_matches']         # 发完这条才请求重启, 所以用编译接口报的
        if left is not None:
            lines.append(f'🎲 当前剩余对局: {left}' + (' (重启需等待剩余对局结束)' if left else ''))
    else:
        lines = [f'{head}游戏{name}已热更新，重新开局即可生效',
                 '> 💡 游戏规则、描述、成就、倍率等属性的修改需等待 bot 重启后生效']
    if not name:
        lines.append('⚠️ 文件未经内容审核')
    return '\n'.join([*lines, notify.uploader(rec)])


# ==================== 计划重启 ====================

def _fresh() -> list:
    """编译好了、还没重启所以还不能玩的新游戏, 早的在前。"""
    return [r for r in store.list_records()[::-1] if r.get('stage') == 'deployed' and r.get('is_new')
            and float(r.get('live_at') or 0) > tasks.booted_at()]


async def _ask_restart() -> bool:
    """有还没请求过重启的新游戏就请求一次。返回有没有做事 (做了就得再看一眼队列)。"""
    if all(r.get('restart') for r in _fresh()):
        return False
    # 没有对局时 LGTBot 一收到请求就换掉整个进程, 正在审核的上传会被打断, 等它审完
    while tasks.uploading:
        await asyncio.sleep(_POLL)
    if _next() is None:
        await request_restart()
    return True


async def request_restart() -> dict:
    """请求 LGTBot 计划重启 (对局清空后由它自己重启, 这里不跟踪)。面板上请求失败后重试也走这里。"""
    fresh, cfg = _fresh(), config.all_config(refresh=True)
    if not fresh:
        return {'ok': False, 'error': '没有待重启的新游戏'}
    res = await compilemod.request_planned_restart(cfg, _restart_reason(fresh))
    for r in fresh:
        r['restart'] = {k: res.get(k) for k in _RESTART_KEYS}
        store.save_record(r)
        store.append_review_text(r['id'], '## 计划重启请求\n' + compilemod.describe_restart(res))
    if not res['ok']:
        at = notify.mentions(cfg)
        await notify.tell(fresh[-1], '\n'.join(filter(None, [
            f'⚠️ 新游戏已编译, 但计划重启请求失败 ({compilemod.RESTART_STATUS_LABELS.get(res["status"], "异常")})',
            f'{at} 请在后台「暂存区」重试, 或手动安排重启' if at else '请管理员手动安排重启'])))
    return res


def _restart_reason(fresh: list) -> str:
    """维护原因, LGTBot 会写进发给玩家的提示, 所以只报过审的名字; 一个都没有 (全是强制上传) 就写固定的。"""
    names = [f'《{r["title"]}》' for r in fresh if store.reviewed(r)]
    while len(''.join(names)) > 180:            # 接口最多收 200 字
        names.pop()
    if not names:
        return '新游戏上线'
    return '新游戏' + ''.join(names) + (f'等 {len(fresh)} 个' if len(names) < len(fresh) else '')


# ==================== 面板 ====================

def approve(ids) -> int:
    """通过: 排队上线。返回排进去几份 (已经不在等复审的跳过)。"""
    now, n = time.time(), 0
    for rec in store.list_records()[::-1]:
        if rec['id'] in ids and rec.get('stage') == 'staged':
            rec.update(stage='queued', approved=now, queued_at=now, note='')
            store.save_record(rec)
            store.append_review_text(rec['id'], '## 人工复审\n- 通过')
            n += 1
    if n:
        kick()
    return n


def deny(rid: str, reason: str) -> str:
    """拒绝: 删掉暂存的内容, 群里告诉上传者原因。返回错误信息, 空串 = 成功。"""
    rec, reason = store.get_record(rid), str(reason or '').strip()[:300]
    if not rec or rec.get('stage') != 'staged':
        return '该内容已不在等待复审状态, 请刷新'
    if not reason:
        return '请填写原因, 上传者将据此修改'
    if rec.get('undo'):
        return '上次上线后未能恢复原状, 请先检查服务器, 再次点击「通过」可重新恢复'
    rec.update(stage='denied', reason=reason, denied_at=time.time())
    store.save_record(rec)
    store.drop_pending(rec)
    store.append_review_text(rid, f'## 人工复审\n- 未通过: {reason}')
    if not rec.get('forced'):
        tasks.spawn(notify.tell(rec, '\n'.join(['❌ 复审未通过', f'📦 {notify.what(rec)}', f'❗ 原因: {reason}',
                                                f'🆔 记录: {rid}', notify.uploader(rec, '请修改后重新上传')])))
    return ''


def retry_trial(rid: str) -> str:
    """重新试跑。返回错误信息, 空串 = 排上了。"""
    rec = store.get_record(rid)
    if not rec or rec.get('stage') != 'staged':
        return '该内容已不在等待复审状态, 请刷新'
    if (rec.get('trial') or {}).get('status') != 'waiting':
        _set_trial(rid, {'status': 'waiting'})
        kick()
    return ''


_ITEM_KEYS = ('id', 'time', 'stage', 'username', 'user_id', 'filename', 'mode', 'whole', 'files', 'includes', 'size',
              'file_count', 'is_new', 'forced', 'verdict', 'test', 'trial', 'compile', 'note')


def overview() -> dict:
    """「暂存区」页要的数据: 还在暂存区里的 (早的在前), 和等重启的新游戏。"""
    target, items = config.upload_target(), []
    for rec in store.list_records()[::-1]:
        if rec.get('stage') in store.ACTIVE:
            game = store.game_of(rec)
            items.append({**{k: rec.get(k) for k in _ITEM_KEYS}, 'game': game, 'working': rec['id'] == _working,
                          'title': title(tree(rec, target), game)})
    fresh = _fresh()
    return {'items': items, 'fresh': [r.get('title') or store.game_of(r) for r in fresh],
            'restart': (fresh[-1].get('restart') or {}) if fresh else {}}
