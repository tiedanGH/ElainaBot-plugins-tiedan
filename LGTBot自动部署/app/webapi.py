"""Web 面板路由 /api/ext/lgtbotdeploy/* — 配置、暂存区、目录权限、@全体、审核记录、数据文件浏览。

路由由框架 register_route 动态查表执行, 插件热重载即时生效, 卸载时框架自动
注销, 无需手动清理。默认 auth=True: 请求需带后台登录 token。
"""

import asyncio
import os
from urllib.parse import quote

from aiohttp import web

from core.base.logger import PLUGIN, get_logger
from core.plugin.web_pages import register_route

from . import announce, central, config, deploy, pending, recheck, review, store, templates, trial
from . import compile as compilemod

log = get_logger(PLUGIN, 'LGTBot自动部署')

PREFIX = '/api/ext/lgtbotdeploy'


def register_routes():
    register_route('GET', PREFIX + '/config', _get_config)
    register_route('POST', PREFIX + '/config', _set_config)
    register_route('POST', PREFIX + '/test', _test_connection)
    register_route('POST', PREFIX + '/compile/test', _test_compile)
    register_route('GET', PREFIX + '/models', _get_models)
    register_route('GET', PREFIX + '/pending', _get_pending)
    register_route('GET', PREFIX + '/pending/item', _get_pending_item)
    register_route('GET', PREFIX + '/pending/diff', _get_pending_diff)
    register_route('GET', PREFIX + '/pending/image', _get_pending_image)
    register_route('POST', PREFIX + '/pending/approve', _approve_pending)
    register_route('POST', PREFIX + '/pending/deny', _deny_pending)
    register_route('POST', PREFIX + '/pending/restart', _restart_pending)
    register_route('GET', PREFIX + '/trial', _get_trial)
    register_route('GET', PREFIX + '/trial/image', _get_trial_image)
    register_route('POST', PREFIX + '/trial/retry', _retry_trial)
    register_route('POST', PREFIX + '/trial/check', _check_trial)
    register_route('GET', PREFIX + '/records', _get_records)
    register_route('GET', PREFIX + '/record', _get_record)
    register_route('GET', PREFIX + '/record/download', _download_record)
    register_route('POST', PREFIX + '/record/delete', _delete_record)
    register_route('POST', PREFIX + '/records/clear', _clear_records)
    register_route('GET', PREFIX + '/perms', _get_perms)
    register_route('POST', PREFIX + '/perms/save', _save_perm)
    register_route('POST', PREFIX + '/perms/delete', _delete_perm)
    register_route('GET', PREFIX + '/at_all', _get_at_all)
    register_route('POST', PREFIX + '/at_all/sync', _sync_at_all)
    register_route('POST', PREFIX + '/at_all/reset', _reset_at_all)
    register_route('POST', PREFIX + '/at_all/template/preview', _preview_template)
    register_route('POST', PREFIX + '/at_all/template/save', _save_template)
    register_route('POST', PREFIX + '/at_all/template/delete', _delete_template)
    register_route('GET', PREFIX + '/files', _get_files)
    register_route('GET', PREFIX + '/file', _get_file)
    register_route('POST', PREFIX + '/file/delete', _delete_file)
    log.info(f'LGTBot 自动部署面板路由已注册: {PREFIX}/*')


async def _json(request: web.Request) -> dict:
    try:
        body = await request.json()
        return body if isinstance(body, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# ==================== 配置 ====================

async def _get_config(request: web.Request):
    return web.json_response({'success': True, 'config': config.public_config()})


async def _set_config(request: web.Request):
    body = await _json(request)
    updates = {k: v for k, v in body.items() if k in config.WRITABLE}
    if not updates:
        return web.json_response({'success': False, 'error': '没有可保存的字段'})
    config.update(updates)
    return web.json_response({'success': True, 'config': config.public_config()})


async def _test_connection(request: web.Request):
    """用一句最小请求验证中央 AI LLM 链路是否可用。

    面板会把**当前选中**的接口/模型一起提交 (可能还没保存), 这样点「测试连接」
    测的就是眼前选的那个, 而不是已保存的、更不是中央自动挑的。
    """
    body = await _json(request)
    result = await central.probe(str(body.get('provider_id') or ''),
                                 str(body.get('model') or ''))
    return web.json_response({'success': result.get('ok', False), **result})


async def _test_compile(request: web.Request):
    """探测 LGTBot 编译服务此刻可不可用 (GET /build/status, 只读, 不触发编译)。

    与 AI 那颗测试按钮同理: 面板把**当前输入框里**的地址与密钥一起提交, 测的就是
    眼前填的那套, 而不是已保存的。密钥沿用 config 的「空串 = 不修改」语义 ——
    那个输入框是 password 且默认留空表示沿用旧值, 所以空串回落到已保存的密钥,
    否则每次想测都得把密钥重敲一遍。地址则允许清空 (= 回到本机自动地址)。
    """
    body = await _json(request)
    cfg = dict(config.all_config())
    if 'compile_url' in body:
        cfg['compile_url'] = str(body.get('compile_url') or '').strip()
    key = str(body.get('compile_key') or '').strip()
    if key:
        cfg['compile_key'] = key
    result = await compilemod.probe_status(cfg)
    return web.json_response({'success': result.get('ok', False), **result})


async def _get_models(request: web.Request):
    """让中央 AI LLM 重新同步模型目录, 回传最新的接口/模型供面板选择。

    本插件不再直连上游, 也不再持有密钥 —— 接口与密钥统一由中央模块管理。
    """
    provider_id = (request.query.get('provider_id') or '').strip()
    try:
        result = await central.refresh_models(provider_id)
    except Exception as e:  # noqa: BLE001
        return web.json_response({'success': False, 'error': str(e)[:300], 'providers': []})
    return web.json_response({'success': True, **result})


# ==================== 暂存区 ====================

def _pending_ok(err: str = '', **extra):
    """「暂存区」页的数据; 有错误时也带上 —— 想处理的那一份可能刚被新的上传取代了。"""
    return web.json_response({'success': not err, 'error': err, **pending.overview(), **extra})


async def _get_pending(request: web.Request):
    return _pending_ok()


async def _look(request: web.Request, fn, *args):
    """对暂存区里的一份 (``id``) 跑 recheck 的一个函数, 放在线程里; 已经不在了返回 None。"""
    rec = store.get_record(request.query.get('id', ''))
    if not rec or rec.get('stage') not in store.ACTIVE:
        return None
    try:
        return await asyncio.to_thread(fn, rec, config.upload_target(), *args)
    except FileNotFoundError:                   # 刚好被处理掉了
        return None


_GONE = '该内容已不在暂存区, 请刷新'


async def _get_pending_item(request: web.Request):
    """复审页: 一份的全部材料 (图片与改动对比另取)。"""
    data = await _look(request, recheck.material)
    if data is None:
        return web.json_response({'success': False, 'error': _GONE})
    rid = request.query.get('id', '')
    return web.json_response({'success': True, 'record': store.get_record(rid), 'review_text': store.get_review_text(rid), **data})


async def _get_pending_diff(request: web.Request):
    data = await _look(request, recheck.diff, request.query.get('path', ''))
    return web.json_response({'success': False, 'error': _GONE} if data is None else {'success': True, **data})


async def _get_pending_image(request: web.Request):
    """一张图片, ``old=1`` 取正式版里的。只发这一份里有的图片。"""
    return _image(await _look(request, recheck.image, request.query.get('path', ''), request.query.get('old') == '1'))


def _image(path):
    if not path or not os.path.isfile(path):
        return web.json_response({'success': False, 'error': '图片不存在'}, status=404)
    return web.FileResponse(path, headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


async def _approve_pending(request: web.Request):
    """通过, 可以一次通过多个: {ids: [记录号]}。"""
    ids = (await _json(request)).get('ids')
    n = pending.approve({str(x) for x in ids} if isinstance(ids, list) else set())
    return _pending_ok('' if n else '所选内容已不在等待复审状态', count=n)


async def _deny_pending(request: web.Request):
    """拒绝: {id, reason}, 原因会发到群里。"""
    body = await _json(request)
    return _pending_ok(pending.deny(str(body.get('id') or ''), body.get('reason')))


async def _restart_pending(request: web.Request):
    """计划重启请求失败之后, 再请求一次。"""
    res = await pending.request_restart()
    return _pending_ok('' if res['ok'] else f'计划重启请求失败: {res["error"]}')


# ==================== 试跑 ====================
# 上线或拒绝之后结果还留着, 所以按记录号取, 不限于暂存区里的

async def _get_trial(request: web.Request):
    rec = store.get_record(request.query.get('id', ''))
    if not rec:
        return web.json_response({'success': False, 'error': '记录不存在'})
    state = rec.get('trial') or {}
    return web.json_response({'success': True, 'trial': state, 'result': trial.result(rec) if state.get('status') == 'done' else {}})


async def _get_trial_image(request: web.Request):
    rec = store.get_record(request.query.get('id', ''))
    return _image(trial.image(rec, request.query.get('file', '')) if rec else '')


async def _retry_trial(request: web.Request):
    """重新试跑: {id}。"""
    return _pending_ok(pending.retry_trial(str((await _json(request)).get('id') or '')))


async def _check_trial(request: web.Request):
    """试一下隔离环境、驱动、出图行不行。"""
    path = config.upload_target()['path']
    if not path:
        return web.json_response({'success': False, 'error': '尚未填写 lgtbot 上传目录'})
    return web.json_response({'success': True, 'rows': await trial.probe(pending.engine_dir(config.upload_target()))})


# ==================== 审核记录 ====================

_PAGE = 100


async def _get_records(request: web.Request):
    """一页记录 (从 ``offset`` 起, 新的在前) + 全部记录的统计。"""
    try:
        offset = max(int(request.query.get('offset', 0)), 0)
    except ValueError:
        offset = 0
    records = store.list_records()
    # 「未通过」与「需人工处理」互斥, 与列表里的 verdictPill 同一口径:
    # 异常兜底的 reject (manual=True, 如审核服务不可用) 只算需人工, 不算未通过 ——
    # 那不是模型给出的明确判定, 混进去会让「未通过」虚高、两块统计还重复计数。
    def _manual(r: dict) -> bool:
        return bool(r.get('manual')) or r.get('stage') in ('error', 'download', 'extract', 'deploy')

    stats = {
        'total': len(records),
        'passed': sum(1 for r in records if r.get('stage') == 'deployed'),
        'forced': sum(1 for r in records if r.get('forced') and r.get('stage') == 'deployed'),
        'rejected': sum(1 for r in records
                        if r.get('verdict') == 'reject' and not _manual(r)),
        'manual': sum(1 for r in records if _manual(r)),
    }
    return web.json_response({'success': True, 'records': records[offset:offset + _PAGE], 'stats': stats,
                              'keep_days': store.KEEP_DAYS, 'labels': review.CATEGORY_LABELS,
                              'criteria_labels': review.criteria_label_map()})


async def _get_record(request: web.Request):
    rid = request.query.get('id', '')
    record = store.get_record(rid)
    if not record:
        return web.json_response({'success': False, 'error': '记录不存在'})
    return web.json_response({'success': True, 'record': record,
                              'review_text': store.get_review_text(rid)})


def _attachment(name: str) -> str:
    """Content-Disposition: 原名走 RFC 5987 的 filename* (压缩包留档常带中文名), 另给一个 ASCII 兜底名。"""
    fallback = ''.join(c if c.isascii() and (c.isalnum() or c in '-_.') else '_'
                       for c in name) or 'download'
    return f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{quote(name, safe="")}'


async def _download_record(request: web.Request):
    """下载一条记录的留档: ``kind=md`` 审核留档, ``kind=archive`` 上传原件的留档。

    只收记录号, 不收路径 (见 store.download_path)。出错回 404 + JSON, 面板据此提示。
    """
    full, err = store.download_path(request.query.get('id', ''),
                                    request.query.get('kind', ''))
    if err:
        return web.json_response({'success': False, 'error': err}, status=404)
    return web.FileResponse(full, headers={
        'Content-Disposition': _attachment(os.path.basename(full)),
        'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff',
    })


async def _delete_record(request: web.Request):
    """删除单条审核记录; ``keep_files=true`` 时只删索引、保留留档文件。"""
    body = await _json(request)
    result = store.delete_record(str(body.get('id') or ''),
                                 with_files=not body.get('keep_files'))
    if not result['ok']:
        return web.json_response({'success': False, 'error': result['error']})
    return web.json_response({'success': True, 'files': result['files']})


async def _clear_records(request: web.Request):
    n = store.clear_records()
    return web.json_response({'success': True, 'cleared': n})


# ==================== 目录更新权限 ====================

def _perms_ok():
    """按用户归类的全部绑定, 每个目录带上 @全体 机会的状态 (面板按它上色)。"""
    marks = store.at_all_items()
    users = store.perm_users()
    for u in users:
        for g in u['games']:
            g['at_all'] = announce.mark(marks.get(g['folder'], {}))
    return web.json_response({'success': True, 'users': users})


async def _get_perms(request: web.Request):
    return _perms_ok()


async def _save_perm(request: web.Request):
    """新增/修改绑定: {folder, user_id, username}。folder 名按部署同一套规则校验。

    弹窗里动过 @全体 权限的, 另带 ``at_all_used`` (见 announce.set_used): 改不了就什么都不存。"""
    body = await _json(request)
    folder = str(body.get('folder') or '').strip()
    user_id = str(body.get('user_id') or '').strip()
    err = deploy.bad_name(folder) if folder else '目录名为空'
    if err:
        return web.json_response({'success': False, 'error': f'目录{err}'})
    if not user_id:
        return web.json_response({'success': False, 'error': '用户 openid 为空'})
    err = announce.set_used(folder, bool(body['at_all_used'])) if 'at_all_used' in body else ''
    if err:
        return web.json_response({'success': False, 'error': err})
    store.perm_set(folder, user_id, str(body.get('username') or ''))
    return _perms_ok()


async def _delete_perm(request: web.Request):
    body = await _json(request)
    ok = store.perm_delete(str(body.get('folder') or '').strip())
    if not ok:
        return web.json_response({'success': False, 'error': '该目录没有绑定记录'})
    return _perms_ok()


# ==================== @全体 ====================

def _at_all_ok(err: str = '', **extra):
    """「@全体」页的数据; 有错误时也带上 —— 账可能已经变了 (想取消的那条其实刚发出去)。"""
    return web.json_response({'success': not err, 'error': err, **announce.overview(), **extra})


async def _get_at_all(request: web.Request):
    return _at_all_ok()


async def _sync_at_all(request: web.Request):
    """跟 LGTBot 对一遍还没出结果的预约, 另带各种结果的条数 ``count``。"""
    return _at_all_ok(count=await announce.sync())


async def _reset_at_all(request: web.Request):
    """取消某个目录的预约, 或提前放开等重启的新游戏: {folder}。"""
    body = await _json(request)
    return _at_all_ok(await announce.reset(str(body.get('folder') or '').strip()))


async def _preview_template(request: web.Request):
    """编辑时的预览 (只校验、用示例参数填一遍, 不保存): {scope, content, buttons}。"""
    body = await _json(request)
    tpl, err = templates.parse(body.get('scope'), body.get('content'), body.get('buttons'))
    return web.json_response({'success': False, 'error': err} if err
                             else {'success': True, 'preview': templates.preview(tpl)})


async def _save_template(request: web.Request):
    """新增 / 修改模板: {orig, name, scope, content, buttons}, orig 是改名前的名字, 空 = 新增。"""
    body = await _json(request)
    return _at_all_ok(templates.save(*(body.get(k) for k in ('orig', 'name', 'scope', 'content', 'buttons'))))


async def _delete_template(request: web.Request):
    body = await _json(request)
    return _at_all_ok(templates.delete(body.get('name')))


# ==================== 数据文件 ====================

async def _get_files(request: web.Request):
    """文件列表 (备份聚合为整夹条目) + 各模块目录大小统计。"""
    data = store.list_entries()
    return web.json_response({'success': True, 'files': data['entries'],
                              'stats': data['stats'], 'data_dir': store.DATA_DIR})


async def _get_file(request: web.Request):
    content, err = store.read_file(request.query.get('path', ''))
    if err:
        return web.json_response({'success': False, 'error': err})
    return web.json_response({'success': True, 'content': content})


async def _delete_file(request: web.Request):
    """删除单个留档文件, 或 backups/ 下的整个备份文件夹。"""
    body = await _json(request)
    err = store.delete_entry(str(body.get('path', '')))
    if err:
        return web.json_response({'success': False, 'error': err})
    return web.json_response({'success': True})
