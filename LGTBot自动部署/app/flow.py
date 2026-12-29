"""指令解析 + 上传流程: 取引用文件 → 下载 → 解压 / 校验 → 初审 → 进暂存区, 后面的归 pending.py。

指令形态 (唯一上传目录 lgtbot, 路径在面板配置):
    /upload                    引用压缩包消息 → 整个游戏目录 <压缩包名>/
    /upload <文件夹名>          引用单文件消息 → <文件夹名>/ 里的这一个文件
    /upload force [文件夹名]    仅主人: 不查重、不审核、不等复审, 直接排队上线 (force 可简写 f)
    /upload help               查看指令帮助

force 跳过: **内容审核**、**编译前检查** (buildcheck)、**沙箱编译**、**人工复审** 与 **sha256 查重**。前几样主人
自己看过就行; 查重是替普通上传者省一轮无谓的审核, 而主人重传同一个包往往正是想要的 (服务器侧
出过状况需要重新落地一次), 拿它挡运维操作没有意义。压缩包的成员名校验、体积/数量限额、必需文件
清单、名称检查一律照做 —— 那些是服务器完整性的底线, 与审不审内容无关。
主人权限由框架的 owner_only 判定 (见 main.py), flow 这边只按 force 标记走流程;
force 由主人本人发起, 完成后不再 @ 通知部署人员。

设计要点:
  · **群消息里绝不出现未经内容审核的用户输入** (插件目录 CLAUDE.md): 走到暂存区为止, 名字一个都不报,
    只说类型与大小; 复审通过、上线之后才报游戏名 (pending._live_text)。网页报告与后台照常展示。
  · 指令**所有人可执行**, 但只在 config.allowed_groups 列出的群里生效;
    其它群一律静默 (只记日志), 避免把提示刷到无关群。插件关着时, 在这些群里发 /upload
    会回一句「未启用」。
  · 只能上传自己发的群文件 (quoted.is_own), force 不受限。
  · 收到文件后**先回一条确认消息**再进入审核 —— 让上传者立刻知道服务在线;
    这条消息里不写任何审核细节。
  · 下载与审核放到后台任务里跑: 框架对 handler 有 300 秒硬超时, 而一次审核可能更久。
  · 任何一步失败都写记录 + 在群里给结论。上传者自己就能处理的拒收 (重复上传、隐藏文件、
    .py、名称不一致) 不 @ 人; 其余要人出手的 @ 部署人员。
  · 同时只处理一个上传 (解压 / 审核都吃内存与带宽), 排队请求直接拒绝。
  · 记录在开始时就写下 (stage='received'), 走一步改一步: 机器人半路重启了, 下次加载能认出来, 在群里
    说一声 (_recover), 不会石沉大海。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import time

from core.base.logger import PLUGIN, get_logger, report_error

from . import archive, buildcheck, config, deploy, notify, pending, quoted, report, review, store, tasks
from . import compile as compilemod

log = get_logger(PLUGIN, 'LGTBot自动部署')

HELP_KEYWORDS = ('help', '帮助', 'list', '列表')


def usage() -> str:
    """帮助文案 (必需文件清单、@全体 开没开实时取自配置)。"""
    cfg = config.all_config()
    required = cfg.get('required_files') or []
    lines = [
        '📋 lgtbot 文件上传指令帮助',
        '',
        '-> 上传群文件压缩包至 lgtbot',
        '/upload',
        '-> 上传单文件至 lgtbot 下的指定文件夹',
        '/upload <文件夹名>',
        '-> 强制上传, 跳过审核与重复检测直接上线 (仅主人)',
        '/upload force [文件夹名]',
        '-> 打包下载 lgtbot 下的游戏目录',
        '/download <文件夹名>',
        *(['-> 预约 @全体 宣传游戏',
           '/ann [文件夹名]'] if cfg.get('at_all_enabled') else []),
        '',
        '🔸上传需引用一条自己发的群文件消息, 初审和编译测试通过后进入暂存区, 管理员复审通过才上线',
        '🔸压缩包: 换掉 lgtbot 下同名的整个文件夹',
        '🔸新游戏的目录名就是压缩包名, 必须全部小写 (小写字母、数字、下划线 _, 不以数字开头)',
        '🔸单文件: 放进 lgtbot 下已存在的指定文件夹, 重名文件直接替换; 复审之前分几次传的会合在一起',
        '🔸压缩包支持 zip / tar.gz / tar.bz2 / tar.xz',
    ]
    if required:
        lines.append('🔸压缩包必须包含: ' + '、'.join(required))
    lines.append('🔸不能带 .py 文件与以 . 开头的隐藏文件 (开发脚本请留在本地)')
    lines.append('🔸rule.md 需有原作标注 (改编需注明「改编自 X」)')
    lines.append('🔸新游戏上线后目录自动绑定上传者, 此后仅绑定用户可更新该目录')
    return '\n'.join(lines)


# ==================== 主入口 ====================

async def handle(event, argline: str, force: bool = False) -> bool:
    """指令入口: 解析 ``/upload`` 参数 + 校验后把耗时流程丢到后台任务。

    ``argline`` 是可选的文件夹名 (已剥掉 force 关键字)。``force=True`` 表示这次
    由主人发起、直接上线 —— 该权限已由 main.py 的 owner_only 把关。
    返回 True 表示已受理 (后台在跑), False 表示未受理。

    普通调用在群不在白名单时**静默返回**, 避免把提示刷到无关群; 插件关着时, 白名单里的群回一句
    「未启用」。force 调用一定来自主人, 这两种情况都明确说原因, 免得主人对着没反应的指令排查。
    """
    cfg = config.all_config(refresh=True)
    if not cfg.get('enabled'):
        if force:
            await notify.send(event, '❌ 插件已在后台面板关闭, 请先启用')
        elif config.is_group_allowed(event.group_id):
            await notify.send(event, 'LGTBot 自动部署未启用，请联系管理员')
        return False
    if not config.is_group_allowed(event.group_id):
        log.info(f'群 {event.group_id} 不在允许列表, 忽略 /upload 指令')
        if force:
            await notify.send(event, '❌ 当前群不在允许列表, 请先在后台面板「生效范围」添加本群')
        return False

    args = (argline or '').split()
    if args and args[0].lower() in HELP_KEYWORDS:
        await notify.send(event, usage())
        return False
    if len(args) > 1:
        prefix = '/upload force' if force else '/upload'
        await notify.send(event, f'❌ 参数过多\n用法: {prefix} [文件夹名]\n发送 /upload help 查看帮助')
        return False

    target = config.upload_target()
    err = deploy.check_target(target)
    if err:
        await notify.send(event, f'❌ {err}')
        return False

    folder = args[0] if args else ''
    if folder:
        name_err = deploy.bad_name(folder)
        if name_err:
            await notify.send(event, f'❌ 文件夹{name_err}')
            return False

    ref = quoted.extract_file_ref(event, allow_any=True)
    if not ref:
        rid = store.new_record_id()
        saved = store.save_diagnostic(rid, quoted.debug_payload(event))
        log.info(f'未能从引用消息定位文件, 原始载荷已存 {saved or "(保存失败)"}')
        await notify.send(event, '❌ 未检测到文件, 请引用一条群文件消息后再执行本指令\n发送 /upload help 查看帮助')
        return False

    # 只能上传自己发的文件: 新游戏的目录会绑给发指令的人, 不拦的话引用别人的包就能占成自己的。
    # force 不受限: 那是主人的运维操作, 可能要替别人重传
    own = True if force else await quoted.is_own(event, ref)
    if own is None:
        saved = store.save_diagnostic(store.new_record_id(), quoted.debug_payload(event))
        log.warning(f'认不出引用的文件是谁发的, 原始载荷已存 {saved or "(保存失败)"}')
        await notify.send(event, '❌ 未能识别当前文件发送人, 请将文件重新发到群里再引用')
        return False
    if not own:
        await notify.send(event, '❌ 只能上传自己发的群文件, 请由发文件的人执行本指令')
        return False

    fname = store.safe_filename(ref.get('filename'))
    # 以下拒收一律**不带文件名**: 文件名是上传者起的, bot 原样发出去, 违规的就是 bot 自己
    # (见插件目录 CLAUDE.md)。上传者知道自己引用的是哪个文件, 用不着复述。
    #
    # 隐藏文件与压缩包预检 (archive._reject_hidden) 同一条规则, 只是单文件光看文件名就能判 —— 所以拦在这里, 连下载都省了。
    # 此前只有文件夹名与压缩包基名过 bad_name,单文件自己的名字没人管, 引用一个 .DS_Store 就能把它写进游戏目录。
    if fname.startswith('.'):
        await notify.send(event, '❌ 不接受以 . 开头的隐藏文件\n'
                                 '这类文件 (.DS_Store、.gitignore 等) 不应进入游戏目录, '
                                 '请确认引用的是正确的文件')
        return False
    # .py 同理 (理由见 archive._reject_scripts): 而且必须拦在下载之前 —— 留档原件会写成
    # data/archives/<记录号>_<文件名>, 以 .py 结尾, 一落盘就触发本插件热重载
    if archive.is_script(fname):
        await notify.send(event, '❌ 不接受 .py 文件\n'
                                 '游戏目录用不到 Python 脚本, 开发用的脚本请留在本地')
        return False
    is_archive = quoted.archive_ext(fname) in quoted.ARCHIVE_EXTS
    if not folder and not is_archive:
        await notify.send(event, '❌ 引用的文件不是支持的压缩包\n'
                                 '压缩包支持 zip / tar.gz / tar.bz2 / tar.xz；\n'
                                 '如需上传单文件, 请指定目标文件夹: /upload <文件夹名>')
        return False
    if not folder:
        base_err = deploy.bad_name(deploy.strip_archive_ext(fname))
        if base_err:
            await notify.send(event, f'❌ 压缩包{base_err}')
            return False

    # 目录更新权限: 已存在的目录仅绑定用户可更新 (force 由主人发起, 不受限);
    # 未通过权限校验的请求直接拒绝, **不进入审核流程**。
    # 不带目录名 (取自上传者起的文件名), 也不带绑定人的昵称 —— 同样是用户可控的文本
    game = folder if folder else deploy.strip_archive_ext(fname)
    exists = os.path.isdir(deploy.live_dir(target, game))
    held = pending.latest(game)
    if exists and not force:
        owner = store.perm_get(game)
        if owner is None:
            await notify.send(event, '❌ 权限不足: 这个游戏目录尚未绑定更新权限\n'
                                     '已有游戏目录仅绑定用户可更新, 请联系管理员在后台「权限管理」页绑定')
            return False
        if owner.get('user_id') != (event.user_id or ''):
            await notify.send(event, '❌ 权限不足: 这个游戏目录已绑定给其他用户\n'
                                     '仅绑定用户可更新该目录, 如需变更请联系管理员')
            return False
    # 新游戏进了暂存区就占住目录名, 免得别人抢先传一个同名的
    if not exists and not force and held and held.get('user_id') != (event.user_id or ''):
        await notify.send(event, '❌ 这个目录名已被占用: 其他用户的同名新游戏正在等待复审, 请换一个目录名')
        return False
    if not exists and folder and not held:
        await notify.send(event, '❌ 目标下不存在这个文件夹, 请检查文件夹名称')
        return False
    # 新游戏的目录名 (= 压缩包名) 要合规范 (deploy.bad_game_name), force 也一样 —— 编译认它。
    # 已有的目录不查: 名字早定了, 不拿新规矩卡它们的更新
    if not exists and not folder:
        name_err = deploy.bad_game_name(game)
        if name_err:
            await notify.send(event, f'❌ {name_err}\n且目录名需和压缩包名一致, 请重命名压缩包后重新上传')
            return False

    # 以下判定 → 置位 → 建任务之间不能有 await, 否则并发指令会一起受理。用同步标记而不是 asyncio.Lock:
    # 流程跑在后台任务里, 任务被创建到真正开始执行之间有一个间隙, 那期间锁还没被持有
    if tasks.uploading:
        await notify.send(event, '⏳ 已有上传任务正在处理, 请稍后再试')
        return False
    tasks.uploading = True
    try:
        tasks.spawn(_run(event, cfg, ref, target, folder, force))
    except Exception:
        tasks.uploading = False
        raise
    return True


# ==================== 加载时 ====================

_ROTATE_EVERY, _ROTATE_RETRY = 86400, 600


async def _rotate():
    """审核记录与各种留档只留 store.KEEP_DAYS 天: 加载时清一次, 之后每天一次。

    有上传在跑就过会儿再来: 早年的备份里可能有 .py, 删掉它会让框架热重载本插件 (见 main.py),
    正在跑的任务就断了。"""
    while True:
        if tasks.uploading:
            await asyncio.sleep(_ROTATE_RETRY)
            continue
        try:
            records, keep = store.prune_records()
            files = await asyncio.to_thread(store.prune_files, keep)
        except Exception as e:  # noqa: BLE001 — 清理失败不影响别的, 明天再来
            log.warning(f'清理过期记录失败: {type(e).__name__}: {e}')
        else:
            if records or files:
                log.info(f'🧹 已清理 {store.KEEP_DAYS} 天以前的审核记录 {records} 条、留档与备份 {files} 份')
        await asyncio.sleep(_ROTATE_EVERY)


def _recover():
    """上次进程退出时还没审完的上传 (取消收尾没机会跑): 记成已取消, 在群里说一声。"""
    for rec in store.list_records():
        if rec.get('stage') == 'received':
            rec.update(stage='cancelled', error=_CANCELLED, cancelled=True)
            store.save_record(rec)
            store.cleanup_staging(rec['id'])
            tasks.spawn(notify.tell(rec, _cancel_text(rec)))


def start():
    """插件加载时调用 (在事件循环里)。"""
    _recover()
    pending.start()
    tasks.spawn(_rotate())


# ==================== 流程 ====================

async def _run(event, cfg: dict, ref: dict, target: dict, folder: str, force: bool = False):
    rid, fname = store.new_record_id(), store.safe_filename(ref.get('filename'))
    game = folder or deploy.strip_archive_ext(fname)
    record = {
        'forced': force,
        'is_new': not os.path.isdir(deploy.live_dir(target, game)),
        'perm_bound': False,
        'compile': {},
        'restart': {},
        'id': rid,
        'time': time.strftime('%Y-%m-%d %H:%M:%S'),
        'appid': str(getattr(event, 'appid', '') or ''),
        'group_id': event.group_id or '',
        'user_id': event.user_id or '',
        'username': event.username or '',
        'filename': fname,
        'target': target['key'],
        'target_path': target['path'],
        'folder': folder,
        'deploy_name': game,
        'mode': 'file' if folder else 'archive',
        'source': ref.get('source', ''),
        'url': ref.get('url', ''),
        'size': 0,
        'sha256': '',
        'stage': 'received',
        'verdict': '',
        'categories': [],
        'manual': False,
        'error': '',
        'http_status': None,
        'attempts': 0,
        'review_file': '',
        'archive_file': '',
        'report_file': '',
        'report_url': '',
        'model': '',
        'criteria': [],
        'findings': [],
        'game_name': '',
        'game_desc': '',
        'elapsed': 0.0,
        '_started': time.time(),
    }
    # 换了昵称的, 名下的绑定跟着改 (权限页按人显示); 写不进去也不耽误上传
    try:
        store.perm_rename(record['user_id'], record['username'])
    except OSError as e:
        log.warning(f'更新绑定里的昵称失败: {e}')
    try:
        store.save_record(record)
        await _pipeline(event, cfg, ref, record, target, folder, force)
    except asyncio.CancelledError:
        await _cancelled(event, record)
        raise
    except Exception as e:  # noqa: BLE001 — 兜底: 未预期异常也要给结论 + 留记录
        report_error(PLUGIN, 'LGTBot自动部署', e,
                     context={'record': rid, 'group_id': event.group_id})
        record.update(stage='error', error=f'{type(e).__name__}: {e}')
        _persist(record)
        # 异常原文只进记录: 里面可能有文件名、包内路径、服务器路径
        await notify.send(event, _fail_text(record, cfg, '处理过程出现异常', reason=_INTERNAL))
    finally:
        store.cleanup_staging(rid)
        tasks.uploading = False


def _persist(record: dict):
    """有结论了: 补上耗时写进记录。各收尾路径都是先落盘再发消息, ``_persisted`` 让取消收尾 (_cancelled)
    知道结论已经记下。写盘失败也得把结论发出去, 所以只记日志。"""
    record['elapsed'] = round(time.time() - record.get('_started', time.time()), 1)
    record['_persisted'] = True
    try:
        store.save_record(record)
    except OSError as e:
        log.warning(f'写审核记录失败 ({record["id"]}): {e}')


async def _pipeline(event, cfg: dict, ref: dict, record: dict, target: dict, folder: str,
                    force: bool = False):
    rid = record['id']
    fname = record['filename']
    single = bool(folder)

    # 1) 先回确认, 让上传者知道服务在线 (不含审核细节, 也不复述文件名)
    await notify.send(event, f'📥 已收到{notify.what(record)}, 正在处理, 请稍候…')

    # 2) 下载
    ext = quoted.archive_ext(fname)
    if not single and ext in quoted.UNSUPPORTED_EXTS:
        # ext 只会是 UNSUPPORTED_EXTS 里的固定几个, 不是上传者写的字
        record.update(stage='download', error=f'暂不支持 {ext}, 请改用 zip 或 tar.gz 重新打包')
        return await _finish_fail(event, cfg, record, '压缩格式不支持', reason=record['error'])
    max_bytes = int(cfg['max_archive_mb']) * 1024 * 1024
    data, err = await quoted.download(ref['url'], max_bytes, int(cfg['download_timeout']))
    if data is None:
        record.update(stage='download', error=err)
        # 下载异常的原文可能带文件链接 (链接里有文件名), 群里只说是异常; 状态码 / 超限照报
        reason = '下载异常 (网络或文件链接问题)' if err.startswith('下载异常') else err
        return await _finish_fail(event, cfg, record, '文件下载失败', reason=reason)
    record['size'] = len(data)

    # 2.5) 内容查重: 字节完全一致的包直接拒收, 不重复占审核额度与编译时间。
    # 只要上次对这份内容下过结论就拒, 不管过没过审 —— 内容一个字节没改, 重传不会得出
    # 不同结论。上次是插件自己出了状况、没得出结论的 (任务被取消等) 不拦, 见 _settled。
    #
    # force 例外: 那是主人的运维操作, 本来就绕过内容审核, 再拿查重挡他没有意义 ——
    # 查重是替普通上传者省一轮无谓的审核, 而主人重传同一个包往往正是**想要**的
    # (服务器侧出过状况需要重新落地一次, 而删记录只为绕开一道限制未免太绕)。
    # 仍然算出并记下 sha256: 后续记录要靠它查重, 少记一条会让下次重传漏检。
    #
    # 上传方式 (压缩包 / 单文件) 不同的也不算重复: 上次多半是方式用错了 —— 比如整个游戏的
    # 压缩包当单文件传了 —— 换对方式重传, 字节一样, 处理方式与结论却都不一样。同一个文件传给另一个
    # 游戏也一样: 编不编得过要看放进哪里。
    record['sha256'] = hashlib.sha256(data).hexdigest()
    dup = None if force else store.find_by_sha(
        record['sha256'], rid,
        accept=lambda r: _settled(r) and r.get('mode') == record['mode'] and (r.get('folder') or '') == folder)
    if dup:
        record.update(stage='duplicate',
                      error=f'与记录 {dup.get("id")} 完全一致 (SHA256 相同), '
                            f'旧结论「{_record_outcome(dup)}」')
        # 上次那份报告还在就一并递过去: 内容一个字节没改, 上次为什么没过原样适用
        prev = report.existing_link(cfg, dup, report.LINK_TEXT_PREV)
        # 不 @ 部署人员: 重传同一个包纯属上传者操作失误, 没有任何要人工介入的地方。
        # 原因里只有记录号与固定文案 (_record_outcome 只用固定标签), 可以照发
        return await _finish_fail(event, cfg, record, '重复上传, 已拒收', suffix=_dup_tip(dup),
                                  extra=[prev] if prev else [], notify_dev=False, reason=record['error'])

    if cfg.get('keep_archive'):
        record['archive_file'] = store.save_archive(rid, fname, data)

    limits = {
        'max_files': int(cfg['max_files']),
        'max_uncompressed': int(cfg['max_uncompressed_mb']) * 1024 * 1024,
        'text_budget': int(cfg['text_budget']),
    }
    staging, info = '', {'total_size': len(data), 'root': ''}

    if single:
        # 单文件: 不解压, 直接把这一个文件送审
        pkg = archive.collect_single(data, fname, limits)
    else:
        # 3) 解压到临时目录 (成员名与体积在 archive 内逐条校验)
        staging = store.staging_path(rid)
        store.cleanup_staging(rid)
        try:
            info = await asyncio.to_thread(archive.extract, data, fname, staging, limits)
        # 成员名是上传者起的: 明细 (str(e)) 只进记录, 群里用 e.public (见 archive.ArchiveError)
        except archive.HiddenMemberError as e:
            # 必须排在 ArchiveError 之前 (它是子类)。这类不 @ 开发者: 打包时没清干净
            # 而已, 上传者重打一个就好 —— 不像路径穿越那样需要有人看一眼
            record.update(stage='hidden', error=str(e))
            return await _finish_fail(
                event, cfg, record, '压缩包含隐藏文件, 已拒收', notify_dev=False, reason=e.public,
                suffix='请删掉这些以 . 开头的文件/目录后重新打包上传 '
                       '(常见的是 .git、.DS_Store、.vscode)')
        except archive.ScriptMemberError as e:
            # 同样排在 ArchiveError 之前、同样不 @ 开发者: 删掉重打就好
            record.update(stage='script', error=str(e))
            return await _finish_fail(
                event, cfg, record, '压缩包含 .py 文件, 已拒收', notify_dev=False, reason=e.public,
                suffix='请删掉这些 .py 文件后重新打包上传 (游戏目录用不到 Python 脚本, '
                       '生成素材之类的开发脚本请留在本地)')
        except archive.ArchiveError as e:
            record.update(stage='extract', error=str(e))
            return await _finish_fail(event, cfg, record, '压缩包校验失败', reason=e.public)
        except Exception as e:  # noqa: BLE001
            record.update(stage='extract', error=f'{type(e).__name__}: {e}')
            return await _finish_fail(event, cfg, record, '解压失败',
                                      reason='压缩包损坏或格式不受支持')
        record['total_size'] = info['total_size']
        record['root'] = info['root']
        # 包里套了一层文件夹, 就得与压缩包同名 (force 也一样): 同名的那层就是游戏目录本身, 不同名会
        # 落成 <压缩包名>/<文件夹名>/..., mygame.cc 不在游戏目录顶层。
        # 两个名字都是上传者起的, 群里只说不一致, 具体名字只进记录
        base = deploy.strip_archive_ext(fname)
        if info['root'] and info['root'] != base:
            record.update(stage='name',
                          error=f'压缩包名「{base}」与包内文件夹名「{info["root"]}」不一致')
            return await _finish_fail(
                event, cfg, record, '名称不一致, 已拒收', notify_dev=False,
                reason='压缩包名与包内文件夹名不一致',
                suffix='请把压缩包与包内的文件夹改成同一个名字 (即游戏目录名) 后重新上传')

        # 4) 采集送审内容 (仅文字)
        pkg = await asyncio.to_thread(archive.collect, staging, limits)
        if not pkg['tree']:
            record.update(stage='extract', error='压缩包内没有任何文件')
            return await _finish_fail(event, cfg, record, '压缩包为空', reason=record['error'])

    record['file_count'] = len(pkg['tree'])
    record['rule_files'] = pkg['rule_files']
    source = data if single else os.path.join(staging, info['root'])

    # 5) 压缩包完整性检查 (纯结构检查, 与 AI 审核无关, force 同样拒绝)
    if not single:
        missing = archive.missing_required(pkg['tree'], cfg.get('required_files') or [])
        if missing:
            # missing 只会是面板配的必需文件名, 不是上传者写的字, 可以点名
            record.update(stage='integrity', error='缺少必需文件: ' + '、'.join(missing))
            return await _finish_fail(event, cfg, record, '压缩包不完整', reason=record['error'],
                                      suffix='请补齐上述文件后重新打包上传')

    # 强制上传到此为止: 直接排队上线
    if force:
        _skip_review(record, pkg, 'force', '(主人强制上传, 本次未做内容审核)')
        return await _hand_over(record, source, queue=True)

    # 5.5) 编译前检查 (见 buildcheck): 命中就当审核不通过, 不必送审。关了内容审核也照查
    game = record['deploy_name']
    hits = await (asyncio.to_thread(buildcheck.scan_file, data, fname, pending.base_files(record, target), game, target['path'])
                  if single else asyncio.to_thread(buildcheck.scan_dir, source, game, target['path']))
    if hits:
        result = _log_review(record, review.reject_build(pkg, hits))
        return await _finish_reject(event, cfg, record, result)

    # 6) 初审
    if not cfg.get('review_enabled'):
        _skip_review(record, pkg, 'skip', '(初审已在面板关闭, 本次只靠沙箱编译与人工复审)')
        return await _hand_over(record, source)

    # 6.5) 送审文本超出总量上限 → 直接拒收, 不送审。
    # 宁可拒收也不截断: 截掉的部分从未被审查, 违规内容完全可能藏在后半段。
    if pkg.get('oversize'):
        ov = pkg['oversize']
        record.update(stage='review', error=_oversize_error(ov))
        return await _finish_fail(event, cfg, record, '送审文本超出上限, 未送审',
                                  reason=_oversize_reason(ov), suffix=_OVERSIZE_TIP,
                                  extra=_oversize_lines(ov))
    meta = {'filename': fname, 'size': record['size'], 'total_size': info['total_size'],
            'mode': record['mode'], 'target': target['key'], 'folder': folder}
    result = _log_review(record, await _review_with_retry(event, cfg, pkg, meta, record))
    if result['verdict'] != 'pass':
        return await _finish_reject(event, cfg, record, result)

    # 7) 通过 → 进暂存区
    await _hand_over(record, source)


async def _hand_over(record: dict, source, queue: bool = False):
    """交给暂存区, 上传这一段就结束了; 后面的结论由 pending 主动发到群里。"""
    record['elapsed'] = round(time.time() - record['_started'], 1)
    await pending.put(record, source, queue)


def _skip_review(record: dict, pkg: dict, verdict: str, note: str):
    """没送审的 (强制上传 / 初审关着) 也留一份档。"""
    name, desc = review.parse_game_props(pkg)
    record.update(verdict=verdict, game_name=review._clean_display(name), game_desc=desc[:500])
    record['review_file'] = store.save_review_text(record['id'], note, header=_review_header(record))


def _log_review(record: dict, result: dict) -> dict:
    """审核结果登记进记录并留档, 原样返回 ``result``。"""
    record.update(stage='review', verdict=result['verdict'], categories=result['categories'],
                  manual=result['manual'], model=result['model'], error=result['error'],
                  http_status=result.get('http_status'), attempts=result.get('attempts', 1),
                  criteria=result.get('criteria') or [], findings=result.get('findings') or [],
                  game_name=result.get('game_name') or '', game_desc=result.get('game_desc') or '')
    record['review_file'] = store.save_review_text(
        record['id'], result['raw'] or f'(无回复内容) 错误: {result["error"]}',
        header=_review_header(record, result))
    return result


# ==================== 审核重试 ====================

# 审核服务异常 (HTTP 失败 / 超时 / 回复无法解析) 时的重试策略: 共 3 次尝试
# (首次 + 2 次重试), 每次之间等 60 秒。前两次失败**不 @ 开发者** —— 多数是上游
# 抖动或限流, 等一会儿重试就好, 不必每次都惊动人; 三次都失败才算重试次数耗尽,按需人工复核收尾并 @ 开发者。
_REVIEW_ATTEMPTS = 3
_REVIEW_RETRY_WAIT = 60


async def _review_with_retry(event, cfg: dict, pkg: dict, meta: dict, record: dict) -> dict:
    """带重试地跑内容审核, 返回最后一次的结果。

    只有「服务异常」(``manual=True``) 才重试 —— 模型正常给出 reject 是有效判定,
    重试没有意义。配置类错误 (未配置密钥, ``retryable=False``) 同样不重试。
    结果里额外带 ``attempts`` (实际尝试次数), 供结论消息区分是首次失败还是耗尽。
    """
    result: dict = {}
    for attempt in range(1, _REVIEW_ATTEMPTS + 1):
        result = await review.review(pkg, meta, cfg)
        result['attempts'] = attempt
        if not result['manual'] or not result.get('retryable', True):
            return result
        log.warning(f'审核服务异常 (第 {attempt}/{_REVIEW_ATTEMPTS} 次, '
                    f'{review.status_text(result)}): {result["error"]}')
        if attempt >= _REVIEW_ATTEMPTS:
            return result
        # 走主动消息: 第一次重试提示就可能在 180s 审核超时之后, 第二次更是累计 7 分钟往上, 被动回复可能已经失效。
        await notify.send(event, _retry_text(record, result, attempt), active=True)
        await asyncio.sleep(_REVIEW_RETRY_WAIT)
    return result


def _retry_text(record: dict, result: dict, attempt: int) -> str:
    """重试等待提示: 只告知上传者稍等, 不 @ 开发者。"""
    return '\n'.join([
        f'⚠️ 审核服务异常 ({review.status_text(result)}), '
        f'第 {attempt}/{_REVIEW_ATTEMPTS} 次尝试失败',
        f'📦 {notify.what(record)}',
        f'⏳ {_REVIEW_RETRY_WAIT} 秒后自动重试, 请勿重复上传…',
    ])


# ==================== 结论输出 ====================
# 这一段发生在人工复审之前, 群里不报任何名字, 见 notify.py 开头

def _review_header(record: dict, result: dict | None = None) -> str:
    """写在留档文件开头的元信息 (群里不输出这些内容)。"""
    lines = [
        f'# 审核留档 {record["id"]}',
        f'- 时间: {record["time"]}',
        f'- 群: {record["group_id"]}',
        f'- 提交者: {record["username"] or record["user_id"]}',
        f'- 文件: {record["filename"]} ({record["size"]} B)',
        f'- 模式: {"单文件增量" if record["mode"] == "file" else "压缩包"}'
        + ('  [主人强制上传, 跳过审核]' if record.get('forced') else ''),
        f'- 目标: {record["target"]} ({record["target_path"]})'
        + (f' / 文件夹 {record["folder"]}' if record['folder'] else ''),
        f'- 包内文件数: {record.get("file_count", 0)}',
        f'- rule 文件: {", ".join(record.get("rule_files") or []) or "无"}',
        f'- 游戏名称: {record.get("game_name") or "（未取到）"}',
        f'- 游戏描述: {record.get("game_desc") or "（未取到）"}',
    ]
    if result:
        lines += [
            f'- 审查标准: {review.criteria_labels(result.get("criteria") or [])}',
            f'- 模型: {result["model"]}',
            f'- 结论: {result["verdict"]}',
            f'- 分类: {", ".join(result["categories"]) or "无"}',
            f'- 耗时: {result["elapsed"]}s',
            f'- 尝试次数: {result.get("attempts", 1)} / {_REVIEW_ATTEMPTS}',
            f'- HTTP: {review.status_text(result) if result["error"] else "HTTP 200"}',
            f'- 错误: {result["error"] or "无"}',
        ]
        floc = _finding_lines(record)
        if floc:
            lines.append('- 违规位置:')
            lines += [f'    {x}' for x in floc]
    return '\n'.join(lines)


def _size_mb(n: int) -> str:
    return f'{(n or 0) / 1048576:.2f} MB'


_INTERNAL = '插件内部异常, 详情见后台记录'


def _fail_text(record: dict, cfg: dict, title: str, suffix: str = '',
               extra: list | None = None, notify_dev: bool = True, reason: str = '') -> str:
    """失败结论: 只给原因与记录号, 不含任何模型输出。``extra`` 是补充明细行。

    ``reason`` 必须由调用方给出、且只含固定文案 —— 这里**不读** record['error']: 那是
    给后台的明细, 常带文件名、包内路径与报错原文。没给就不写原因行。

    ``notify_dev=False`` 不 @ 部署人员 —— 用于上传者自己就能处理完、开发者不需要
    知道的情形 (如重复上传拒收: 内容一个字节没改, 没有任何要人工介入的地方)。
    """
    lines = [
        f'⚠️ {title}, 需人工处理' if not suffix else f'⚠️ {title}',
        f'📦 {notify.what(record)}',
    ]
    if reason:
        lines.append(f'❗ 原因: {reason}')
    lines += extra or []
    lines.append(f'🆔 记录: {record["id"]}')
    if suffix:
        lines.append(f'> 💡 {suffix}')
    at = notify.mentions(cfg, record) if notify_dev else ''
    if at:
        lines.append(at + (' 请知悉' if suffix else ' 请人工处理'))
    return '\n'.join(lines)


async def _finish_fail(event, cfg: dict, record: dict, title: str, suffix: str = '',
                       extra: list | None = None, notify_dev: bool = True, reason: str = ''):
    _persist(record)
    await notify.send(event, _fail_text(record, cfg, title, suffix, extra, notify_dev, reason))


# ==================== 送审文本超限 ====================

_OVERSIZE_TIP = '请精简过大的文本文件后重新上传 (词库 / 题库等纯数据文件建议改用二进制), 或联系管理员人工审查。'


def _oversize_error(ov: dict) -> str:
    """后台明细 (带触顶的文件路径)。群里用 _oversize_reason。"""
    return (f'包内文本总量超过审核上限 {ov["budget"]} 字 '
            f'(共 {ov["text_files"]} 个文本文件, {_size_mb(ov["text_bytes"])}), '
            f'读到「{ov["hit"]}」时触顶。本次未送审')


def _oversize_reason(ov: dict) -> str:
    return (f'包内文本总量超过审核上限 {ov["budget"]} 字 '
            f'(共 {ov["text_files"]} 个文本文件, {_size_mb(ov["text_bytes"])}), 本次未送审')


def _oversize_lines(ov: dict) -> list:
    """群消息里的超限明细: 最大的几个文本文件有多大 (让上传者知道该精简谁)。

    路径是上传者起的, 不进群; 只有常见的固定文件名 (_public_name) 才点名。"""
    if not ov.get('largest'):
        return []
    return ['📄 最大的几个文本文件: ' + '、'.join(
        f'{_public_name(f["path"]) or "其他文件"} {_size_mb(f["size"])}' for f in ov['largest'])]


# 群消息里可以点名的文件名: LGTBot 游戏的固定文件 (本插件写的字, 不是上传者起的),
# 再加面板配的必需文件清单。其余一律说「其他文件」—— 具体是哪个看网页报告。
_KNOWN_FILES = ('mygame.cc', 'rule.md', 'board.h', 'achievements.h', 'options.h',
                'option.cmake', 'unittest.cc', 'icon.png')


def _public_name(path: str) -> str:
    """路径的文件名若在可点名的固定词表里就返回它, 否则返回空串 (目录部分一概不要)。"""
    name = str(path or '').replace('\\', '/').rstrip('/').rsplit('/', 1)[-1]
    known = set(_KNOWN_FILES) | set(config.all_config().get('required_files') or [])
    return name if name in known else ''


_MAX_SHOWN_FINDINGS = 8


def _finding_lines(record: dict, public: bool = False) -> list:
    """违规位置列表 (只含分类 + 文件 + 行号, 绝不含违规内容原文)。

    ``public=True`` 是群消息用的: 文件只认固定文件名 (_public_name), 其余说「其他文件」——
    target 是模型报的包内路径, 路径本身就是上传者起的名字。留档 (默认) 照写完整路径。

    **不要往这里加 finding['reason']**。那是模型对不可信上传物的复述, 可能夹带
    违规原文、伪造的 <@openid>、伪造的多行消息 —— 让 bot 把它播进群, 等于本插件
    亲手干了它要拦的事。要给上传者看说明, 走网页报告 (app/report.py, 那边逐字
    HTML 转义)。见 review._norm_findings 上方的注释。
    """
    findings = record.get('findings') or []
    lines = []
    for i, f in enumerate(findings[:_MAX_SHOWN_FINDINGS], 1):
        label = review.CATEGORY_LABELS.get(f.get('category'), '其他')
        if f.get('suspect'):
            label += '·疑似'
        loc = f.get('target') or '(未标注位置)'
        if public:
            loc = _public_name(loc) or '其他文件'
        if f.get('line'):
            loc += f':{int(f["line"])}'
        lines.append(f'{i}. [{label}] {loc}')
    if len(findings) > _MAX_SHOWN_FINDINGS:
        lines.append(f'…… 其余 {len(findings) - _MAX_SHOWN_FINDINGS} 处见后台留档')
    return lines


async def _finish_reject(event, cfg: dict, record: dict, result: dict):
    # 审核服务异常不出报告: 群消息里的状态码与重试次数已经是全部信息, 页面上没有
    # 第二样东西可写。报告要在 _persist 之前生成 —— report_file 得跟着记录一起落盘,
    # 否则删记录时清不掉那个页面。
    link = '' if result['manual'] else report.generate(cfg, record, 'review', result)
    _persist(record)
    if result['manual']:
        # 审核服务异常 (HTTP 失败/超时/解析失败): 群里只给状态码与重试情况,
        # 具体报错在记录与留档里, 不刷进群聊。
        attempts = result.get('attempts', 1)
        lines = [
            f'⚠️ 审核服务异常 ({review.status_text(result)}), 需人工处理',
            f'📦 {notify.what(record)}',
        ]
        if attempts > 1:
            lines.insert(1, f'🔁 已尝试 {attempts} 次 (含 {attempts - 1} 次重试), 重试次数耗尽')
        lines.append(f'🆔 记录: {record["id"]}')
    else:
        suspect_only = bool(result['findings']) and all(f.get('suspect') for f in result['findings'])
        lines = [
            '❌ 审核未通过 (疑似违规, 需人工复核)' if suspect_only else '❌ 审核未通过',
            f'📦 {notify.what(record)}',
            f'🚫 未通过分类: {review.labels(result["categories"])}',
        ]
        floc = _finding_lines(record, public=True)
        if floc:
            lines.append('📍 违规位置:')
            lines += floc
        lines.append('')
        lines.append(f'🆔 记录: {record["id"]}')
        # 有报告页就给链接 (上传者自己能看到每条 finding 的完整说明), 否则退回
        # 「去后台看」—— 上传者进不了后台, 那条只对被 @ 的开发者有意义
        lines.append(link or '📄 详细说明已留档, 请在后台「LGTBot 自动部署」页查看')
    at = notify.mentions(cfg, record)
    if at:
        lines.append(at + ' 请人工复核')
    # 审核结论一律走主动消息: 服务异常路径最长要跑 3 次尝试 + 2 次 60s 等待, 被动回复可能已经失效
    await notify.send(event, '\n'.join(lines), active=True)


# ==================== 任务被取消 ====================

_CANCELLED = '任务被取消 (插件卸载或重载)'


async def _cancelled(event, record: dict):
    """还没进暂存区就被取消 (多半是插件热重载) 时的收尾; 调用方随后把取消原样抛出。

    结论已经落盘的只差最后那条消息, 不再折腾; 已经进了暂存区的由 pending 接着做。其余记成已取消, 尽量
    在群里说一句 —— 上传者此前只看到「已收到」, 不说就是石沉大海。发送最多等几秒, 发不出去就算了。
    """
    if record.get('_persisted') or record.get('stage') in store.ACTIVE:
        return
    record.update(stage='cancelled', error=_CANCELLED, cancelled=True)
    _persist(record)
    store.drop_pending(record)                  # 正往暂存区挪的时候被取消的
    with contextlib.suppress(Exception):
        await asyncio.wait_for(notify.send(event, _cancel_text(record), active=True), 8)


def _cancel_text(record: dict) -> str:
    at = f'<@{record["user_id"]}> ' if record.get('user_id') else ''
    return '\n'.join(['⚠️ 处理被中断 (插件重载或机器人重启), 这次没有完成', f'📦 {notify.what(record)}',
                      f'🆔 记录: {record["id"]}', f'{at}请稍后重新上传'])


# ==================== 重复上传 ====================

_STAGE_TEXT = {
    'received': '未处理完', 'download': '下载失败', 'extract': '解压或校验失败',
    'integrity': '压缩包不完整', 'hidden': '含隐藏文件被拒', 'script': '含 .py 文件被拒',
    'name': '名称不一致被拒', 'review': '审核阶段结束', 'deploy': '部署失败',
    'testing': '正在编译测试', 'test': '编译测试未通过', 'staged': '正在等待管理员复审', 'queued': '复审通过, 正在上线',
    'denied': '复审未通过', 'merged': '已被后来的上传取代',
    'deployed': '已上线', 'duplicate': '重复上传被拒', 'recompile': '重新编译',
    'error': '处理异常', 'cancelled': '任务被取消',
}


def _settled(rec: dict) -> bool:
    """这条记录有没有对「这份内容」下过结论 —— 下过的 (含正在等复审的) 才拦同内容重传 (见 _pipeline 查重)。

    拦的理由是内容一个字节没改、再来一遍结论也不会变: 审核不通过、编译测试没过、复审没过、包本身不合规
    (缺文件 / 隐藏文件 / .py / 送审超限 / 解压校验失败)、已经上线。
    插件或服务自己出的状况不算 —— 内容根本没得出结论, 重传正是出路: 任务被取消、处理异常、下载失败、审核服务
    异常 (重试耗尽)。被后来的上传取代的也不算: 可能就是想换回这一份。重复上传被拒的记录跳过: 它只是指着更早
    那条, 跳过才找得到真正的结论。名称不一致被拒的也不算: 拦的是压缩包名而不是内容 —— 改个压缩包名重传,
    字节一个没变。2.0 以前临时性编译失败、代码暂存着等 /compile 的, 指令已经没有了, 也得让它重传。
    """
    if rec.get('cancelled') or rec.get('error') == _CANCELLED or rec.get('manual') or (rec.get('rollback') or {}).get('pending'):
        return False
    return (rec.get('stage') or '') not in ('duplicate', 'cancelled', 'error', 'received',
                                            'download', 'deploy', 'name', 'merged')


def _record_outcome(rec: dict) -> str:
    """把一条历史记录压成一句人话结论 (重复上传提示用), 只有固定文案。"""
    stage, comp = rec.get('stage') or '', (rec.get('compile') or {}).get('status')
    if rec.get('manual'):
        return '审核服务异常, 需人工处理'
    if rec.get('verdict') == 'reject':
        return f'审核未通过 ({review.labels(rec.get("categories") or [])})'
    if stage in store.LIVE and comp and comp != 'success':          # 2.0 以前编译没过的
        return compilemod.STATUS_LABELS.get(comp, '编译失败')
    return _STAGE_TEXT.get(stage, stage or '结果未知')


def _dup_tip(dup: dict) -> str:
    if dup.get('stage') in store.ACTIVE:
        return '这一份已经在处理了, 请耐心等待, 结果会发到群里'
    return '内容没有任何改动就不必重传; 请修改后再上传, 或联系管理员人工处理'
