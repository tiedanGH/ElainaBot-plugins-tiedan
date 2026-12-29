"""指令解析 + 上传流程编排: 取引用文件 → 下载 → 解压/校验 → 审核 → 部署 → 编译 → 记录 → @通知。

指令形态 (唯一上传目录 lgtbot, 路径在面板配置):
    /upload                    引用压缩包消息 → 解压到 <上传目录>/<压缩包名>/
    /upload <文件夹名>          引用单文件消息 → 写入 <上传目录>/<文件夹名>/<文件名>
    /upload force [文件夹名]    仅主人: 跳过内容审核与查重直传 (force 可简写 f)
    /upload help               查看指令帮助

同名目录 / 同名文件一律直接替换 (旧内容先挪进 data/backups, 编译没过就放回去)。

force 跳过三样: **内容审核**、**编译前检查** (buildcheck) 与 **sha256 查重**。前两样主人自己
看过就行; 查重是替普通上传者省一轮无谓的审核, 而主人重传同一个包往往正是想要的 (服务器侧
出过状况需要重新落地一次), 拿它挡运维操作没有意义。压缩包的成员名校验、体积/数量限额、必需文件
清单、落地路径越界校验一律照做 —— 那些是服务器完整性的底线, 与审不审内容无关。
主人权限由框架的 owner_only 判定 (见 main.py), flow 这边只按 force 标记走流程;
force 由主人本人发起, 完成后不再 @ 通知部署人员。

设计要点:
  · **群消息里绝不出现未经内容审核的用户输入** (插件目录 CLAUDE.md): 文件名、文件夹名与
    mygame.cc 里的游戏名要等审核通过才能复述; 包内路径、昵称、模型自由发挥的文字、报错原文
    任何时候都不进群, 详见「结论输出」一节开头。网页报告与后台照常展示。
  · 指令**所有人可执行**, 但只在 config.allowed_groups 列出的群里生效;
    其它群一律静默 (只记日志), 避免把提示刷到无关群。插件关着时, 在这些群里发 /upload
    会回一句「未启用」。
  · 只能上传自己发的群文件 (quoted.is_own), force 不受限。
  · 收到文件后**先回一条确认消息**再进入审核 —— 让上传者立刻知道服务在线;
    这条消息里不写任何审核细节。
  · 审核 + 部署放到后台任务里跑: 框架对 handler 有 300 秒硬超时, 而一次
    带图审核可能更久, 放后台可避免被取消。发送结果时优先被动 reply
    (不占主动消息额度), 失败再退主动消息。
  · 任何一步失败都写记录 + 在群里给结论。上传者自己就能处理的拒收 (重复上传、隐藏文件、
    .py、名称不一致) 不 @ 人; 编译问题 @ 上传者, 服务器 / 配置那边的才 @ 部署人员 (见
    _compile_text); 其余要人出手的 @ 部署人员。
  · 同时只处理一个上传任务 (解压 / 审核都吃内存与带宽), 排队请求直接拒绝。
  · 新游戏编译成功后自动请求 LGTBot 计划重启 (自动模式, 维护原因「新游戏《X》」, 见 _restart_reason),
    请求成功即不再 @ 开发者 —— 对局清空后由 LGTBot 自行重启, 本插件不跟踪;
    只有请求失败才 @ 开发者手动安排。老游戏更新走热更新, 不请求重启也不 @ 开发者。
  · 编译没成就把 games/ 恢复成部署前的样子 (见 _settle): LGTBot 的 CMake 会扫 games/
    下所有带 mygame.cc 的目录, 留一份编不过的代码在那里, 谁下次做完整编译都会卡在它
    身上。老游戏放回上一版本; 新游戏整个目录移除 (连同自动加的绑定), 下次上传照旧按
    新游戏走。临时性失败也照样恢复原状, 只是新代码先挪进 data/pending/, /compile 时
    换回去再编。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import time

from core.base.logger import PLUGIN, get_logger, report_error

from . import archive, buildcheck, config, deploy, quoted, report, review, store
from . import compile as compilemod

log = get_logger(PLUGIN, 'LGTBot自动部署')

_tasks: set = set()
# 「同时只处理一个上传」的占位标记。用同步标记而不是 asyncio.Lock:
# 流程跑在 create_task 里, 任务被创建到真正开始执行之间有一个事件循环间隙,
# 那期间 Lock 还没被持有, 第二条指令会被误判为空闲而一起受理。标记在
# handle() 里同步置位 (置位与判定之间没有 await), 因此不存在这个窗口。
_busy = False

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
        '-> 强制上传, 跳过内容审核与重复检测 (仅主人)',
        '/upload force [文件夹名]',
        '-> 重新编译 (仅上次是临时性编译失败时可用, 不需重传文件)',
        '/compile <文件夹名>',
        '-> 打包下载 lgtbot 下的游戏目录',
        '/download <文件夹名>',
        *(['-> 预约 @全体 宣传游戏',
           '/ann [文件夹名]'] if cfg.get('at_all_enabled') else []),
        '',
        '🔸上传需引用一条自己发的群文件消息, 审核通过后自动落地',
        '🔸压缩包: 解压至 lgtbot 下的同名文件夹, 重名文件夹直接替换',
        '🔸新游戏的目录名就是压缩包名, 必须全部小写 (小写字母、数字、下划线 _, 不以数字开头)',
        '🔸单文件: 写入 lgtbot 下已存在的指定文件夹, 重名文件直接替换',
        '🔸压缩包支持 zip / tar.gz / tar.bz2 / tar.xz',
    ]
    if required:
        lines.append('🔸压缩包必须包含: ' + '、'.join(required))
    lines.append('🔸不能带 .py 文件与以 . 开头的隐藏文件 (开发脚本请留在本地)')
    lines.append('🔸rule.md 需有原作标注 (改编需注明「改编自 X」)')
    lines.append('🔸新游戏上传成功后目录自动绑定上传者, 此后仅绑定用户可更新该目录')
    return '\n'.join(lines)


# ==================== 消息发送 ====================

async def _send(event, text: str, active: bool = False):
    """优先被动回复 (不占主动额度); 失败退回主动群消息。

    ``active=True`` 跳过被动回复直接发主动消息: 被动消息 ID 只在收到消息后的
    5 分钟内有效, 长耗时收尾 (如编译等到超时才回) 到这一步时它多半已经失效,
    再走被动只会静默丢消息。
    """
    if not active:
        try:
            if await event.reply(text):
                return
        except Exception as e:  # noqa: BLE001
            log.warning(f'被动回复失败, 改用主动消息: {e}')
    try:
        await event.send_to_group(event.group_id, text)
    except Exception as e:  # noqa: BLE001
        log.warning(f'主动消息发送失败: {e}')


def _mentions(cfg: dict, record: dict | None = None) -> str:
    """结论消息里的 @ 部署人员串; force 指令由主人发起, 不再 @ 通知。"""
    if record and record.get('forced'):
        return ''
    users = cfg.get('notify_users') or []
    return ' '.join(f'<@{uid}>' for uid in users)


# ==================== 主入口 ====================

async def handle(event, argline: str, force: bool = False) -> bool:
    """指令入口: 解析 ``/upload`` 参数 + 校验后把耗时流程丢到后台任务。

    ``argline`` 是可选的文件夹名 (已剥掉 force 关键字)。``force=True`` 表示这次
    由主人发起、跳过内容审核 —— 该权限已由 main.py 的 owner_only 把关。
    返回 True 表示已受理 (后台在跑), False 表示未受理。

    普通调用在群不在白名单时**静默返回**, 避免把提示刷到无关群; 插件关着时, 白名单里的群回一句
    「未启用」。force 调用一定来自主人, 这两种情况都明确说原因, 免得主人对着没反应的指令排查。
    """
    cfg = config.all_config(refresh=True)
    if not cfg.get('enabled'):
        if force:
            await _send(event, '❌ 插件已在后台面板关闭, 请先启用')
        elif config.is_group_allowed(event.group_id):
            await _send(event, 'LGTBot 自动部署未启用，请联系管理员')
        return False
    if not config.is_group_allowed(event.group_id):
        log.info(f'群 {event.group_id} 不在允许列表, 忽略 /upload 指令')
        if force:
            await _send(event, '❌ 当前群不在允许列表, 请先在后台面板「生效范围」添加本群')
        return False

    args = (argline or '').split()
    if args and args[0].lower() in HELP_KEYWORDS:
        await _send(event, usage())
        return False
    if len(args) > 1:
        prefix = '/upload force' if force else '/upload'
        await _send(event, f'❌ 参数过多\n用法: {prefix} [文件夹名]\n发送 /upload help 查看帮助')
        return False

    target = config.upload_target()
    err = deploy.check_target(target)
    if err:
        await _send(event, f'❌ {err}')
        return False

    folder = args[0] if args else ''
    if folder:
        name_err = deploy.bad_name(folder)
        if name_err:
            await _send(event, f'❌ 文件夹{name_err}')
            return False

    ref = quoted.extract_file_ref(event, allow_any=True)
    if not ref:
        rid = store.new_record_id()
        saved = store.save_diagnostic(rid, quoted.debug_payload(event))
        log.info(f'未能从引用消息定位文件, 原始载荷已存 {saved or "(保存失败)"}')
        await _send(event, '❌ 未检测到文件, 请引用一条群文件消息后再执行本指令\n发送 /upload help 查看帮助')
        return False

    # 只能上传自己发的文件: 新游戏的目录会绑给发指令的人, 不拦的话引用别人的包就能占成自己的。
    # force 不受限: 那是主人的运维操作, 可能要替别人重传
    own = True if force else await quoted.is_own(event, ref)
    if own is None:
        saved = store.save_diagnostic(store.new_record_id(), quoted.debug_payload(event))
        log.warning(f'认不出引用的文件是谁发的, 原始载荷已存 {saved or "(保存失败)"}')
        await _send(event, '❌ 未能识别当前文件发送人, 请将文件重新发到群里再引用')
        return False
    if not own:
        await _send(event, '❌ 只能上传自己发的群文件, 请由发文件的人执行本指令')
        return False

    fname = store.safe_filename(ref.get('filename'))
    # 以下拒收一律**不带文件名**: 文件名是上传者起的, bot 原样发出去, 违规的就是 bot 自己
    # (见插件目录 CLAUDE.md)。上传者知道自己引用的是哪个文件, 用不着复述。
    #
    # 隐藏文件与压缩包预检 (archive._reject_hidden) 同一条规则, 只是单文件光看文件名就能判 —— 所以拦在这里, 连下载都省了。
    # 此前只有文件夹名与压缩包基名过 bad_name,单文件自己的名字没人管, 引用一个 .DS_Store 就能把它写进游戏目录。
    if fname.startswith('.'):
        await _send(event, '❌ 不接受以 . 开头的隐藏文件\n'
                           '这类文件 (.DS_Store、.gitignore 等) 不应进入游戏目录, '
                           '请确认引用的是正确的文件')
        return False
    # .py 同理 (理由见 archive._reject_scripts): 而且必须拦在下载之前 —— 留档原件会写成
    # data/archives/<记录号>_<文件名>, 以 .py 结尾, 一落盘就触发本插件热重载
    if archive.is_script(fname):
        await _send(event, '❌ 不接受 .py 文件\n'
                           '游戏目录用不到 Python 脚本, 开发用的脚本请留在本地')
        return False
    is_archive = quoted.archive_ext(fname) in quoted.ARCHIVE_EXTS
    if not folder and not is_archive:
        await _send(event, '❌ 引用的文件不是支持的压缩包\n'
                           '压缩包支持 zip / tar.gz / tar.bz2 / tar.xz；\n'
                           '如需上传单文件, 请指定目标文件夹: /upload <文件夹名>')
        return False
    if not folder:
        base_err = deploy.bad_name(deploy.strip_archive_ext(fname))
        if base_err:
            await _send(event, f'❌ 压缩包{base_err}')
            return False

    # 目录更新权限: 已存在的目录仅绑定用户可更新 (force 由主人发起, 不受限);
    # 未通过权限校验的请求直接拒绝, **不进入审核流程**。
    game = folder if folder else deploy.strip_archive_ext(fname)
    exists = os.path.isdir(os.path.join(target['path'], game))
    # 新游戏编译临时失败时目录会被暂时撤下、新代码在 data/pending 等 /compile ——
    # 这段时间目录不在, 但名字仍归那位上传者 (绑定留着), 照样只许绑定用户来传,
    # 否则别人抢先传一个同名新游戏, 那份暂存就被顶掉了
    held = not exists and bool(store.pending_of(store.last_game_record(game)))
    if (exists or held) and not force:
        # 不带目录名 (取自上传者起的文件名), 也不带绑定人的昵称 —— 同样是用户可控的文本
        owner = store.perm_get(game)
        if owner is None:
            await _send(event, '❌ 权限不足: 这个游戏目录尚未绑定更新权限\n'
                               '已有游戏目录仅绑定用户可更新, 请联系管理员在后台「权限管理」页绑定')
            return False
        if owner.get('user_id') != (event.user_id or ''):
            await _send(event, '❌ 权限不足: 这个游戏目录已绑定给其他用户\n'
                               '仅绑定用户可更新该目录, 如需变更请联系管理员')
            return False
    is_new = (not folder) and not exists
    # 新游戏的目录名 (= 压缩包名) 要合规范 (deploy.bad_game_name), force 也一样 —— 编译认它。
    # 已有的目录与暂存待重编的 (held) 不查: 名字早定了, 不拿新规矩卡它们的更新
    if is_new and not held:
        name_err = deploy.bad_game_name(game)
        if name_err:
            await _send(event, f'❌ {name_err}\n且目录名需和压缩包名一致, 请重命名压缩包后重新上传')
            return False

    # 以下判定 → 置位 → 建任务之间不能有 await, 否则并发指令会一起受理
    global _busy
    if _busy:
        await _send(event, '⏳ 已有上传任务正在处理, 请稍后再试')
        return False
    _busy = True
    try:
        _spawn(_run(event, cfg, ref, target, folder, force, is_new))
    except Exception:
        _busy = False
        raise
    return True


def _spawn(coro):
    """后台跑完整流程: 绕开框架对 handler 的 300 秒硬超时。"""
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def cancel_all():
    """插件卸载时取消未完成的后台任务并释放占位标记。"""
    global _busy
    for t in list(_tasks):
        t.cancel()
    _tasks.clear()
    _busy = False


# ==================== 到期清理 ====================

_ROTATE_EVERY, _ROTATE_RETRY = 86400, 600


async def _rotate():
    """审核记录与各种留档只留 store.KEEP_DAYS 天: 加载时清一次, 之后每天一次。

    有上传在跑就过会儿再来: 早年的备份里可能有 .py, 删掉它会让框架热重载本插件 (见 main.py),
    正在跑的任务就断了。"""
    while True:
        if _busy:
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


def start():
    """插件加载时调用 (在事件循环里)。"""
    _spawn(_rotate())


# ==================== 流程 ====================

async def _run(event, cfg: dict, ref: dict, target: dict, folder: str,
               force: bool = False, is_new: bool = False):
    global _busy
    rid = store.new_record_id()
    record = {
        'forced': force,
        'is_new': is_new,
        'perm_bound': False,
        'compile': {},
        'restart': {},
        'id': rid,
        'time': time.strftime('%Y-%m-%d %H:%M:%S'),
        'group_id': event.group_id or '',
        'user_id': event.user_id or '',
        'username': event.username or '',
        'filename': store.safe_filename(ref.get('filename')),
        'target': target['key'],
        'target_path': target['path'],
        'folder': folder,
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
        'dest': '',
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
        await _pipeline(event, cfg, ref, record, target, folder, force)
    except asyncio.CancelledError:
        game = folder or record.get('deploy_name') or deploy.strip_archive_ext(record['filename'])
        await _cancelled(event, cfg, record, game, landed=record.get('stage') == 'deployed')
        raise
    except Exception as e:  # noqa: BLE001 — 兜底: 未预期异常也要给结论 + 留记录
        report_error(PLUGIN, 'LGTBot自动部署', e,
                     context={'record': rid, 'group_id': event.group_id})
        record.update(stage='error', error=f'{type(e).__name__}: {e}')
        _persist(record)
        # 异常原文只进记录: 里面可能有文件名、包内路径、服务器路径
        await _send(event, _fail_text(record, cfg, '处理过程出现异常', reason=_INTERNAL))
    finally:
        store.cleanup_staging(rid)
        _busy = False


def _persist(record: dict):
    """补上耗时后写入记录 (内部字段不落盘)。

    各收尾路径都是先落盘再发消息; ``_persisted`` 标记让取消收尾 (_cancelled) 知道
    结论已经记下, 不再补写一条同号记录。
    """
    data = {k: v for k, v in record.items() if not k.startswith('_')}
    data['elapsed'] = round(time.time() - record.get('_started', time.time()), 1)
    store.add_record(data)
    record['_persisted'] = True


async def _pipeline(event, cfg: dict, ref: dict, record: dict, target: dict, folder: str,
                    force: bool = False):
    rid = record['id']
    fname = record['filename']
    single = bool(folder)

    # 1) 先回确认, 让上传者知道服务在线 (不含审核细节, 也不复述文件名 —— 见 _file_line)
    await _send(event, f'📥 已收到{_kind(record)} → {_where(record)}, 正在处理, 请稍候…')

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
    # 压缩包当单文件传了 —— 换对方式重传, 字节一样, 处理方式与结论却都不一样。
    record['sha256'] = hashlib.sha256(data).hexdigest()
    mode = record['mode']
    dup = None if force else store.find_by_sha(
        record['sha256'], rid, accept=lambda r: _settled(r) and r.get('mode') == mode)
    if dup:
        record.update(stage='duplicate',
                      error=f'与记录 {dup.get("id")} 完全一致 (SHA256 相同), '
                            f'旧结论「{_record_outcome(dup)}」')
        # 上次那份报告还在就一并递过去: 内容一个字节没改, 上次为什么没过原样适用
        prev = report.existing_link(cfg, dup, report.LINK_TEXT_PREV)
        # 不 @ 部署人员: 重传同一个包纯属上传者操作失误, 没有任何要人工介入的地方。
        # 原因里只有记录号与固定文案 (_record_outcome 只用固定标签), 可以照发
        return await _finish_fail(event, cfg, record, '重复上传, 已拒收',
                                  suffix=_dup_tip(dup), extra=[prev] if prev else [],
                                  notify=False, reason=record['error'])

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
        # 3) 解压到暂存目录 (成员名与体积在 archive 内逐条校验)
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
                event, cfg, record, '压缩包含隐藏文件, 已拒收', notify=False, reason=e.public,
                suffix='请删掉这些以 . 开头的文件/目录后重新打包上传 '
                       '(常见的是 .git、.DS_Store、.vscode)')
        except archive.ScriptMemberError as e:
            # 同样排在 ArchiveError 之前、同样不 @ 开发者: 删掉重打就好
            record.update(stage='script', error=str(e))
            return await _finish_fail(
                event, cfg, record, '压缩包含 .py 文件, 已拒收', notify=False, reason=e.public,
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
        # 包里套了一层文件夹, 就得与压缩包同名 (force 也一样): 同名的那层落地时会被提上来
        # (deploy_archive), 不同名就落成 <压缩包名>/<文件夹名>/..., mygame.cc 不在游戏目录顶层。
        # 两个名字都是上传者起的, 群里只说不一致, 具体名字只进记录
        base = deploy.strip_archive_ext(fname)
        if info['root'] and info['root'] != base:
            record.update(stage='name',
                          error=f'压缩包名「{base}」与包内文件夹名「{info["root"]}」不一致')
            return await _finish_fail(
                event, cfg, record, '名称不一致, 已拒收', notify=False,
                reason='压缩包名与包内文件夹名不一致',
                suffix='请把压缩包与包内的文件夹改成同一个名字 (即游戏目录名) 后重新上传')

        # 4) 采集送审内容 (仅文字)
        pkg = await asyncio.to_thread(archive.collect, staging, limits)
        if not pkg['tree']:
            record.update(stage='extract', error='压缩包内没有任何文件')
            return await _finish_fail(event, cfg, record, '压缩包为空', reason=record['error'])

    record['file_count'] = len(pkg['tree'])
    record['rule_files'] = pkg['rule_files']

    # 5) 压缩包完整性检查 (纯结构检查, 与 AI 审核无关, force 同样拒绝)
    if not single:
        missing = archive.missing_required(pkg['tree'], cfg.get('required_files') or [])
        if missing:
            # missing 只会是面板配的必需文件名, 不是上传者写的字, 可以点名
            record.update(stage='integrity', error='缺少必需文件: ' + '、'.join(missing))
            return await _finish_fail(event, cfg, record, '压缩包不完整', reason=record['error'],
                                      suffix='请补齐上述文件后重新打包上传')

    # 5.5) 编译前检查 (见 buildcheck): 命中就当审核不通过, 不必送审。关了内容审核也照查
    if not force:
        game, games_dir = folder or deploy.strip_archive_ext(fname), target['path']
        hits = await (asyncio.to_thread(buildcheck.scan_file, data, fname, game, games_dir) if single else
                      asyncio.to_thread(buildcheck.scan_dir, os.path.join(staging, info['root']), game, games_dir))
        if hits:
            result = _log_review(record, review.reject_build(pkg, hits))
            return await _finish_reject(event, cfg, record, result)

    # 6) 审核 (force 与「面板关闭审核」都跳过, 但记录里区分开)
    skip_reason = 'force' if force else ('config' if not cfg.get('review_enabled') else '')
    if skip_reason:
        note = ('(主人强制上传, 本次未做内容审核)' if skip_reason == 'force'
                else '(审核已在面板关闭, 本次未做内容审核)')
        local_name, local_desc = review.parse_game_props(pkg)
        record.update(stage='review', verdict='force' if skip_reason == 'force' else 'skip',
                      manual=False, game_name=review._clean_display(local_name),
                      game_desc=local_desc[:500])
        record['review_file'] = store.save_review_text(rid, note, header=_review_header(record))
        return await _finish_deploy(event, cfg, record, data, staging, info, target, folder,
                                    skip_reason=skip_reason)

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
    # 过审了: 群消息从这里起可以报游戏名 —— 但只报 mygame.cc 里原样有的那个 (见 _reviewed_name)
    record['shown_name'] = _reviewed_name(pkg, record['game_name'])

    # 7) 通过 → 部署
    return await _finish_deploy(event, cfg, record, data, staging, info, target, folder)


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
        # 走主动消息: 第一次重试提示就可能在 180s 审核超时之后, 第二次更是累计 7 分钟往上, 被动消息 ID 的 5 分钟有效期基本已过。
        await _send(event, _retry_text(record, result, attempt), active=True)
        await asyncio.sleep(_REVIEW_RETRY_WAIT)
    return result


def _retry_text(record: dict, result: dict, attempt: int) -> str:
    """重试等待提示: 只告知上传者稍等, 不 @ 开发者。"""
    return '\n'.join([
        f'⚠️ 审核服务异常 ({review.status_text(result)}), '
        f'第 {attempt}/{_REVIEW_ATTEMPTS} 次尝试失败',
        _file_line(record),
        f''
        f'⏳ {_REVIEW_RETRY_WAIT} 秒后自动重试, 请勿重复上传…',
    ])


# ==================== 结论输出 ====================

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


# ---- 群消息里**绝不出现未经内容审核的用户输入** (见插件目录 CLAUDE.md) ----
# bot 原样复述一个违规的文件名, 违规的就是 bot 自己。所以用户给的文字只有**过了审**才能进群:
# 送审正文 (review._build_digest) 里有文件名、目标文件夹名、文件清单与全部文本, 审核通过
# (_reviewed) 之后, 文件名、目录名 (取自文件名) 与 mygame.cc 里的游戏名 (_reviewed_name)
# 可以复述。收到确认与审核前的拒收、审核不通过 / 审核服务异常、force 与关闭审核, 一律不复述。
# 任何时候都不进群的: 模型自由发挥的文字 (说明、对不上原文的游戏名)、包内成员路径 (只在拒收
# 时出现)、昵称、报错原文 (里面有路径与文件名)。要看细节的走网页报告与后台, 那边照常展示。

_INTERNAL = '插件内部异常, 详情见后台记录'


def _reviewed(record: dict) -> bool:
    """这条记录的内容 (文件名、文件夹名、文件清单、全部文本) 是否送审并通过了。

    force / 关闭审核 (verdict=force/skip) 根本没审过; 审核不通过与服务异常更不用说。
    /compile 的记录沿用所依据那条的 verdict。
    """
    return record.get('verdict') == 'pass'


def _reviewed_name(pkg: dict, model_name: str) -> str:
    """群消息里报的游戏名: 必须是送审过的 mygame.cc 里原样就有的字。

    record['game_name'] 以模型回显为主, 而模型报的不一定就是文件里写的 (漏读、改写, 甚至
    被注入带偏) —— 所以先用本地从 mygame.cc 解析出的那个 (就是送审的原文); 解析不出来时,
    模型报的名字得在 mygame.cc 原文里原样找得到才用, 否则不报。
    """
    local = review._clean_display(review.parse_game_props(pkg)[0])
    if local:
        return local
    name = str(model_name or '').strip()
    src = str(pkg.get('props_source') or '')
    return name if name and name in src else ''


def _kind(record: dict) -> str:
    return '单文件' if record.get('mode') == 'file' else '压缩包'


def _where(record: dict) -> str:
    """结论消息里的目标描述: 目标 key (面板配置的), 过审后再带上文件夹名。"""
    if not record.get('folder'):
        return record['target']
    if _reviewed(record):
        return f'{record["target"]}/{record["folder"]}'
    return f'{record["target"]} 下的指定文件夹'


def _file_line(record: dict) -> str:
    """群消息里「📦」那一行: 过审后报文件名; 之前只报类型 —— 上传者知道自己传的是哪个。"""
    size = f' ({_size_mb(record["size"])})' if record.get('size') else ''
    what = f'文件: {record["filename"]}' if _reviewed(record) else _kind(record)
    return f'📦 {what}{size} → {_where(record)}'


def _game_label(record: dict, game: str) -> str:
    """群消息里的游戏标识「游戏名(目录名)」, 只在过审后才有 (否则空串, 调用方就不提名字)。"""
    if not _reviewed(record):
        return ''
    name = record.get('shown_name') or ''
    return f'「{name}({game})」' if name else f'「{game}」'


def _fail_text(record: dict, cfg: dict, title: str, suffix: str = '',
               extra: list | None = None, notify: bool = True, reason: str = '') -> str:
    """失败结论: 只给原因与记录号, 不含任何模型输出。``extra`` 是补充明细行。

    ``reason`` 必须由调用方给出、且只含固定文案 —— 这里**不读** record['error']: 那是
    给后台的明细, 常带文件名、包内路径与报错原文 (见本段开头)。没给就不写原因行。

    ``notify=False`` 不 @ 部署人员 —— 用于上传者自己就能处理完、开发者不需要
    知道的情形 (如重复上传拒收: 内容一个字节没改, 没有任何要人工介入的地方)。
    """
    lines = [
        f'⚠️ {title}, 需人工处理' if not suffix else f'⚠️ {title}',
        _file_line(record),
    ]
    if reason:
        lines.append(f'❗ 原因: {reason}')
    lines += extra or []
    lines.append(f'🆔 记录: {record["id"]}')
    if suffix:
        lines.append(f'> 💡 {suffix}')
    at = _mentions(cfg, record) if notify else ''
    if at:
        lines.append(at + (' 请知悉' if suffix else ' 请人工处理'))
    return '\n'.join(lines)


async def _finish_fail(event, cfg: dict, record: dict, title: str, suffix: str = '',
                       extra: list | None = None, notify: bool = True, reason: str = ''):
    _persist(record)
    await _send(event, _fail_text(record, cfg, title, suffix, extra, notify, reason))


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
            _file_line(record),
        ]
        if attempts > 1:
            lines.insert(1, f'🔁 已尝试 {attempts} 次 (含 {attempts - 1} 次重试), 重试次数耗尽')
        lines.append(f'🆔 记录: {record["id"]}')
    else:
        suspect_only = bool(result['findings']) and all(f.get('suspect') for f in result['findings'])
        lines = [
            '❌ 审核未通过 (疑似违规, 需人工复核)' if suspect_only else '❌ 审核未通过',
            _file_line(record),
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
    at = _mentions(cfg, record)
    if at:
        lines.append(at + ' 请人工复核')
    # 审核结论一律走主动消息: 服务异常路径最长要跑 3 次尝试 + 2 次 60s 等待
    # (累计十分钟往上), 正常审核也可能耗时 180s, 被动消息 ID 多半已失效。
    await _send(event, '\n'.join(lines), active=True)


_DEPLOY_HEAD = {
    '': '✅ 审核通过, 已上传到服务器',
    'config': '✅ 已上传到服务器\n⚠️ 审核功能已关闭',
    'force': '✅ 已强制上传到服务器\n⚠️ 文件未经内容审核',
}
_DEPLOY_FAIL_HEAD = {
    '': '⚠️ 审核通过, 但上传失败, 需人工处理',
    'config': '⚠️ 上传失败, 需人工处理',
    'force': '⚠️ 强制上传失败, 需人工处理',
}

# record['compile'] / record['restart'] 只存解析后的字段;
# raw / 完整 log_tail 落留档 (append_review_text)
_COMPILE_RECORD_KEYS = ('status', 'ok', 'new', 'error', 'http_status', 'elapsed_sec',
                        'active_matches', 'returncode', 'terminate')
_RESTART_RECORD_KEYS = ('status', 'ok', 'error', 'http_status', 'enabled', 'auto',
                        'reason', 'active_matches', 'message')


async def _uninterrupted(fn, *args):
    """在线程里跑一个会改动 games/ 的操作; 取消到达时先等它做完, 再把取消抛出去。

    to_thread 被取消时线程照跑, 只是 await 的这一方当场收到 CancelledError、拿不到
    结果 —— 文件已经挪了, 记录里却没有, 取消收尾 (_cancelled) 也就不知道该恢复什么。
    所以 ``fn`` 要自己把结果登记进记录 (见 _land / _reland), 这里只保证它跑完。
    """
    fut = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        await fut
        raise


def _land(record: dict, data: bytes, staging: str, info: dict, target: dict, folder: str,
          cfg: dict) -> dict:
    """落地 + 登记 (同步, 在线程里跑): 挪文件、记下回滚要用的信息、作废上一份暂存、
    新游戏绑定目录。做成一个整体, 是因为文件一挪这几样就必须跟上 (见 _uninterrupted)。"""
    fname = record['filename']
    if folder:
        res = deploy.deploy_single(data, fname, folder, target, cfg)
    else:
        res = deploy.deploy_archive(staging, info['root'], deploy.strip_archive_ext(fname),
                                    target, cfg)
    if not res['ok']:
        return res
    record.update(stage='deployed', dest=res['dest'], deploy_name=res['name'],
                  backup=res['backup'], replaced=res['replaced'],
                  backup_temp=res['backup_temp'])
    game = folder if folder else res['name']
    # 同一游戏上一条记录若还有一份等 /compile 的暂存, 这次上传已经取代了它
    # (/compile 只认最近一条记录) —— 先落地成功再删, 免得这次失败了两头落空
    prev = store.last_game_record(game)
    if store.drop_pending(prev):
        log.info(f'「{game}」上一份待重编的暂存 (记录 {prev.get("id")}) 已被本次上传取代, 已删除')

    # 新游戏绑定目录权限: 必须审核通过 (force/关闭审核不绑定)。先绑上: 临时性编译失败
    # 要靠它把名字留给 /compile; 编译器报错、目录被整个移除时再由 _settle 收回
    if record.get('is_new') and record.get('verdict') == 'pass':
        try:
            store.perm_set(game, record['user_id'], record['username'])
            record['perm_bound'] = True
        except OSError as e:
            log.warning(f'目录权限绑定失败: {e}')
    return res


async def _finish_deploy(event, cfg: dict, record: dict, data: bytes, staging: str,
                         info: dict, target: dict, folder: str, skip_reason: str = ''):
    res = await _uninterrupted(_land, record, data, staging, info, target, folder, cfg)

    if not res['ok']:
        # res['error'] 是 deploy 给的固定说法; 带路径与报错原文的 detail 只进记录
        record.update(stage='deploy', error=res.get('detail') or res['error'])
        _persist(record)
        lines = [
            _DEPLOY_FAIL_HEAD.get(skip_reason, _DEPLOY_FAIL_HEAD['']),
            _file_line(record),
            f'❗ 原因: {res["error"]}',
            f'🆔 记录: {record["id"]}',
        ]
        at = _mentions(cfg, record)
        if at:
            lines.append(at + ' 请人工处理')
        return await _send(event, '\n'.join(lines))

    game = folder if folder else res['name']

    # ---- 部署结果消息 (含「已请求编译」提示) ----
    # 不复述文件名 / 目录名 / 备份名 (都带上传者起的名字), 也不报 game_name —— 那是模型
    # 回显的 (本地解析兜底), 两样都不能进群; 绑定人也只说「上传者」, 不报昵称
    head = _DEPLOY_HEAD.get(skip_reason, _DEPLOY_HEAD[''])
    reviewed = _reviewed(record)
    lines = [head, _file_line(record) + (res['note'] if folder else '')]
    if not folder:
        # 目录名取自文件名: 过审才报, force / 关闭审核时只说「同名文件夹」
        where = f' / {res["name"]}/' if reviewed else ' 下的同名文件夹'
        lines.append(f'📂 已解压到 {record["target"]}{where} '
                     f'({record.get("file_count", 0)} 个文件){res["note"]}')
    # 面板没开备份时这份只为回滚临时留着, 编译成功就删 —— 不当成「已备份」报出去
    if res['backup'] and not res['backup_temp']:
        lines.append('♻️ 旧内容已备份' + (f': {os.path.basename(res["backup"])}' if reviewed else ''))
    if reviewed and record.get('shown_name'):
        lines.append(f'🎮 游戏名称: {record["shown_name"]}')
    if record.get('perm_bound'):
        lines.append('🔗 新游戏目录权限已绑定')
    lines.append(f'🆔 记录: {record["id"]}')

    if not cfg.get('compile_enabled', True):
        # 未启用自动编译: 保持旧行为收尾 (通知部署人员), 记录标记 disabled。
        # 不会有编译结论, 也就谈不上回滚 —— 只为回滚留的临时备份现在就删
        record['compile'] = {'status': 'disabled', 'ok': False, 'error': '自动编译未启用'}
        if record.get('backup_temp') and deploy.discard_backup(record.get('backup')):
            record['backup'] = ''
        store.append_review_text(record['id'], '## 编译结果\n- 状态: 未启用自动编译')
        _persist(record)
        lines.append('🔧 自动编译未启用, 需手动编译后生效')
        at = _mentions(cfg, record)
        if at:
            lines.append(at + ' 已完成上传')
        return await _send(event, '\n'.join(lines))

    # 空行隔开部署详情与编译提示, 让「已请求编译」更醒目
    lines.append('')
    if record.get('is_new'):
        lines.append('🔧 已请求编译 (新游戏完整编译, 耗时更长), 请耐心等待结果…')
    else:
        lines.append('🔧 已请求编译, 编译可能较慢, 请耐心等待结果…')
    await _send(event, '\n'.join(lines))

    await _compile_and_report(event, cfg, record, game)


async def _compile_and_report(event, cfg: dict, record: dict, game: str) -> dict:
    """请求编译 → 新游戏成功则请求计划重启 → 写留档与记录 → 回报结果。

    上传部署与 ``/compile`` 重新编译共用同一段 —— 两条路径的编译语义本就一致,
    分开写迟早走岔 (比如只在一边请求计划重启)。
    """
    # ---- 请求编译: 新游戏带 new=true 走完整编译, 老游戏更新走增量 ----
    result = await compilemod.request_compile(game, cfg, is_new=bool(record.get('is_new')))
    record['compile'] = {k: result.get(k) for k in _COMPILE_RECORD_KEYS}
    # 结论一到手, 后面的收尾 (计划重启、收拾 games/、留档、落盘、回报) 就不许被取消
    # 拦腰截断 —— 否则可能请求了重启却没记下、编不过的代码撤了却没登记。单独起一个
    # 任务跑完它; 被取消就等它收完尾再走 (它落盘之后, _cancelled 不会再补写记录)
    tail = asyncio.ensure_future(_report_compile(event, cfg, record, result, game))
    try:
        await asyncio.shield(tail)
    except asyncio.CancelledError:
        await tail
        raise
    return result


async def _report_compile(event, cfg: dict, record: dict, result: dict, game: str):
    """编译结论到手之后的收尾 (见 _compile_and_report)。"""
    notes = ['## 编译结果\n' + compilemod.describe(result)]

    # ---- 新游戏编译成功 → 请求计划重启 (自动模式), 不再 @ 开发者安排重启 ----
    # 老游戏更新走热更新, 不需要重启, 也就不请求。
    restart = None
    if result.get('ok') and record.get('is_new'):
        # @全体 宣传要等重启后、游戏真能玩了才开放 (见 announce._waiting), 先记下编译好的时刻。
        # 必须排在请求重启之前: 没有对局时 LGTBot 一收到请求就换进程, 排后面可能来不及写
        try:
            store.at_all_wait_restart(game)
        except OSError as e:
            log.warning(f'「{game}」没记下要等重启, 现在就能预约 @全体: {e}')
        restart = await compilemod.request_planned_restart(cfg, _restart_reason(record, game))
        record['restart'] = {k: restart.get(k) for k in _RESTART_RECORD_KEYS}
        notes.append('## 计划重启请求\n' + compilemod.describe_restart(restart))

    # ---- 收拾服务器上的代码: 编不过 (或没验证成) 的不留在 games/ 下 ----
    # 必须排在报告与落盘之前: 两者都要写明服务器上现在是什么样
    rollback = await asyncio.to_thread(_settle, record, result, game)
    if rollback:
        record['rollback'] = rollback
        notes.append('## 服务器上的代码\n- ' + deploy.describe_rollback(record)
                     + (f'\n- 错误: {rollback["error"]}' if rollback.get('error') else ''))
    store.append_review_text(record['id'], '\n\n'.join(notes))
    # 编译没成 → 出报告页: 完整报错与编译日志尾部群消息里塞不下 (日志还掺着源码,
    # 本来就只进留档), 而要看它的恰恰是进不了后台的上传者。disabled 不是失败, 跳过。
    link = ('' if result.get('ok') or result.get('status') == 'disabled'
            else report.generate(cfg, record, 'compile', result, game))
    _persist(record)
    # 编译结果一律走主动消息: 走到这一步的累计耗时 (下载 + 解压 + 审核, 审核还可能
    # 重试 3 次、间隔 60s, 再加最长 compile_timeout 的编译) 很容易超过被动消息 ID
    # 的 5 分钟有效期, 用被动只会把结论静默丢掉 —— 不差这一条主动额度。
    await _send(event, _compile_text(cfg, record, result, game, restart, link), active=True)


def _compile_cmd(record: dict, game: str) -> str:
    """重编指令: 过审的直接填好目录名; 没审过的只给格式 (与 /upload help 一致)。"""
    return f'/compile {game}' if game and _reviewed(record) else '/compile <文件夹名>'


def _fail_next_step(result: dict, record: dict, game: str) -> str:
    """编译没成时的出路 —— 按失败性质二选一, 不把两条路一起摆出来。

    默认路是**改完重传**: 绝大多数编译失败就是代码编不过, 拿 /compile 去重编一份
    编不过的源码只是白占一轮编译机。只有临时性失败 (编译进程被占用、编译服务未
    就绪等, 见 compile.is_transient) 才该走 /compile —— 那种情况下源码没问题, 而
    原样重传又会撞上查重拒收。
    """
    if compilemod.is_transient(result):
        kept = ('新代码已暂存' if (record.get('rollback') or {}).get('pending')
                else '源码已在服务器上')
        return (f'> 💡 属于临时问题 (编译进程被占用/服务未就绪)，{kept}，'
                f'稍后发 {_compile_cmd(record, game)} 重试即可，无需重传')
    return '> 💡 编译器报错，代码本身无法编译，请按错误日志修改源码后重新 /upload 上传'


# ==================== 编译没成: 恢复原状 ====================

def _settle(record: dict, result: dict, game: str) -> dict:
    """编译有了结论, 收拾服务器上的代码 —— games/ 下只留编得过的东西。

    · 成功: 新代码留下; 只为回滚临时留的旧版本 (面板没开备份) 这时删掉, 返回空;
    · 上传者只剩改完重传 (compile.needs_reupload): 新代码直接撤掉、上一版本放回;
      新游戏就是整个目录移除, 连同这次自动加的绑定 —— 下次上传照旧按新游戏走
      (完整编译 + 成功后请求计划重启);
    · 其余 (临时问题 / 接口地址配错): 同样恢复原状, 但新代码挪进 data/pending/ 暂存,
      /compile 时换回去再编。留在 games/ 下的话, 万一它本身就编不过, 这期间谁做一次
      完整编译都会卡在它身上。

    返回登记进 ``record['rollback']`` 的 ``{ok, action, error, pending, unbound}``
    (action 见 deploy.rollback; pending 是相对 data/ 的暂存路径), 没动文件返回空。
    """
    if result.get('ok'):
        if record.get('backup_temp') and deploy.discard_backup(record.get('backup')):
            record['backup'] = ''
        return {}
    if result.get('status') == 'disabled':
        return {}
    if record.get('replaced') is None or not record.get('dest'):
        # 旧版本插件写下的记录 (/compile 沿用过来) 没有回滚要用的信息: 分不清原来有没有
        # 这个目录, 猜错了就是把整个游戏删掉 —— 宁可不动, 交给被 @ 的开发者
        return {'ok': False, 'action': '', 'pending': '', 'unbound': False, 'taken': False,
                'skipped': True,
                'error': '这条记录由旧版本插件写入, 缺少回滚所需的信息, 服务器上的文件没有动'}
    target = config.upload_target()
    park = ''
    if not compilemod.needs_reupload(result):
        park = store.pending_path(record['id'], os.path.basename(record['dest']))
    out = deploy.rollback(target, record['dest'], record.get('backup'), record['replaced'], park)
    unbound = False
    if out['ok'] and not park and out['action'] == 'removed' and record.get('is_new'):
        unbound = _unbind(record, game)
        if unbound:
            record['perm_bound'] = False    # 面板「新游戏」一栏据此显示, 别留着「已绑定」
    if out['ok'] and out['action'] == 'restored':
        record['backup'] = ''               # 已经放回原位, 不再是一份备份
    return {'ok': out['ok'], 'action': out['action'], 'error': out['error'],
            'taken': out['taken'], 'unbound': unbound,
            'pending': (os.path.relpath(out['parked'], store.DATA_DIR).replace('\\', '/')
                        if out['parked'] else '')}


def _unbind(record: dict, game: str) -> bool:
    """新游戏整个撤掉时, 收回这次自动加的目录绑定 —— 游戏从没上线过, 名字不该一直占着。

    只收这次上传绑上的那一条: 得是自动绑定的, 绑的也还是这位上传者 (中途被管理员
    改绑过的不动)。临时性失败不走这里 —— 那时名字要留给 /compile。
    """
    if not record.get('perm_bound'):
        return False
    owner = store.perm_get(game)
    uploader = record.get('uploader_id') or record.get('user_id') or ''
    if not owner or owner.get('user_id') != uploader:
        return False
    try:
        return store.perm_delete(game)
    except OSError as e:
        log.warning(f'收回目录绑定失败 ({game}): {e}')
        return False


def _rollback_lines(record: dict) -> list:
    """编译失败消息里的回滚说明。"""
    text = deploy.describe_rollback(record)
    if not text:
        return []
    ok = (record.get('rollback') or {}).get('ok')
    return [('↩️ ' if ok else '⚠️ ') + text]


# ==================== 任务被取消 ====================

_CANCELLED = '任务被取消 (插件卸载或重载)'


async def _cancelled(event, cfg: dict, record: dict, game: str, landed: bool):
    """任务被取消 (多半是插件热重载或机器人重启) 时的收尾; 调用方随后把取消原样抛出。

    · 结论已经落盘: 只差最后那条消息, 不再折腾 (各收尾路径都是先落盘再发消息);
    · 新代码已经落进 games/、还没拿到编译结论 (``landed``): 按临时性失败收拾 (见 _settle)
      —— games/ 恢复原状, 新代码进 data/pending, 记录记成「编译异常」, /compile 照常
      能接着编。不收拾的话, 那份没编过的代码就一直躺在 games/ 下;
    · 其余 (多半还在审核): 记成 stage='cancelled', 什么都没落地。
    最后尽量在群里说一句 —— 上传者此前只看到「已收到」, 不说就是石沉大海。发送最多
    等几秒, 发不出去就算了 (进程可能正在退出)。
    """
    if record.get('_persisted'):
        return
    if landed and not (record.get('compile') or {}).get('status'):
        res = {'status': 'error', 'ok': False, 'error': _CANCELLED}
        record['compile'] = {k: res.get(k) for k in _COMPILE_RECORD_KEYS}
        try:
            rollback = await asyncio.to_thread(_settle, record, res, game)
        except Exception as e:  # noqa: BLE001 — 收尾出意外也不能挡住取消本身
            log.warning(f'任务被取消后恢复服务器失败 ({record["id"]}): {type(e).__name__}: {e}')
        else:
            if rollback:
                record['rollback'] = rollback
                store.append_review_text(
                    record['id'], '## 服务器上的代码 (任务被取消后)\n- ' + deploy.describe_rollback(record)
                    + (f'\n- 错误: {rollback["error"]}' if rollback.get('error') else ''))
    elif not landed and record.get('stage') != 'recompile':
        record['stage'] = 'cancelled'
    # 已落地那支 stage 仍是 deployed、编译记成「异常」, 光看这两样分不出是插件自己被打断 ——
    # 单独打个标记 (面板与查重据此认出「这次没得出结论」)
    record.update(error=_CANCELLED, cancelled=True)
    _persist(record)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(_send(event, _cancel_text(cfg, record, game), active=True), 8)


def _cancel_text(cfg: dict, record: dict, game: str) -> str:
    """任务被取消时给上传者的说明。

    还没落地的 (stage='cancelled') 让他重新上传; 已经落地或本来就是 /compile 的,
    新代码在暂存 (或还在服务器上), /compile 就能接着编。
    """
    lines = ['⚠️ 处理被中断 (插件重载或机器人重启), 这次没有完成', _file_line(record)]
    lines += _rollback_lines(record)
    lines.append(f'🆔 记录: {record["id"]}')
    if record.get('stage') == 'cancelled':
        lines.append('> 💡 请稍后重新上传')
    else:
        lines.append(f'> 💡 稍后发 {_compile_cmd(record, game)} 重试即可，无需重传')
    at = _mentions(cfg, record)
    if at:
        lines.append(at + ' 请知悉')
    return '\n'.join(lines)


def _compile_reason(result: dict, game: str) -> str:
    """编译失败原因 (群消息用)。

    只取编译 API 的 ``error`` 字段 —— 它是 API 自己的固定文案 (见 build_api.py 的
    ``_err`` 调用), **不含编译器输出**; 编译器输出在单独的 ``log_tail`` 里, 那份掺着
    上传者的源码, 只进留档不进群。这里仍走一遍展示净化: 去控制字符与换行 (防伪造
    多行消息)、去 ``<>`` (防伪造 @ 全体), 再遮蔽 IP:端口 (与报告页共用 review.mask_addr)。

    唯一会带用户输入的是目标名 (API 的「target 名称非法: '…'」那句): 目录名取自上传者
    起的文件名, 替换掉再发。
    """
    text = str(result.get('error') or '')
    if game:
        text = text.replace(game, '(目录名)')
    return review._clean_display(review.mask_addr(text), 200)


# ==================== /compile 重新编译 ====================

async def handle_recompile(event, argline: str) -> bool:
    """``/compile <文件夹名>`` —— 只在上次编译失败时重新编译, 不重传文件。

    存在的理由很窄: 编译进程被占用、编译服务未就绪这类**临时**失败, 源码本身没
    问题, 而原样重传又会撞上 sha256 查重拒收 —— 只能靠这条重来一次。

    编译失败的常态不是这种: 编译器真跑起来报了错就是代码编不过, 出路是改完重新
    /upload。所以三种情况一律不给用 —— 上次编译**已成功** (否则成了无限重编按钮,
    白占编译机)、上次是**编译器报错** (同一份源码结果不会变)、上次是**目录名非法**
    (得换名字重传)。判据见 compile.is_transient。

    权限沿用目录绑定那套: 绑定用户或上次的上传者本人才能重编。
    """
    cfg = config.all_config(refresh=True)
    if not cfg.get('enabled') or not config.is_group_allowed(event.group_id):
        log.info(f'群 {event.group_id} 未启用或不在允许列表, 忽略 /compile')
        return False

    args = (argline or '').split()
    if len(args) != 1:
        await _send(event, '❌ 用法: /compile <文件夹名>\n仅在上次编译失败时可用')
        return False
    # 目录名是指令参数 (用户输入), 下面的回复一律不复述它, 也不报负责人的昵称
    game = args[0]
    name_err = deploy.bad_name(game)
    if name_err:
        await _send(event, f'❌ 文件夹{name_err}')
        return False

    last = store.last_game_record(game)
    if last is None:
        await _send(event, '❌ 这个目录没有上传记录, 请先用 /upload 上传')
        return False

    uid = event.user_id or ''
    owner = store.perm_get(game)
    allowed = {last.get('user_id') or ''} | ({owner.get('user_id')} if owner else set())
    if uid not in allowed:
        await _send(event, '❌ 权限不足: 这个目录由其他用户负责, 仅其本人可重新编译')
        return False

    comp = last.get('compile') or {}
    st = comp.get('status')
    if comp.get('ok'):
        await _send(event, f'❌ 这个目录上次编译已成功 (记录 {last.get("id")}), 无需重试\n'
                           '如需更新内容请修改后 /upload 重新上传')
        return False
    # 编译器真跑起来并报错 = 代码本身编不过, 重编同一份源码结果不会变 —— 这条指令
    # 只给临时性失败用。压根没编过 (当时面板没开自动编译) 的记录不在此列, 照常放行。
    # 判据与「失败后新代码是撤掉还是暂存」是同一个 (compile.needs_reupload): 这里拒的,
    # 当时就已经撤掉了, 服务器上本来也没有可重编的东西
    if compilemod.needs_reupload(comp):
        if st == 'invalid':
            await _send(event, f'❌ 目录名不被编译 API 接受 (记录 {last.get("id")})\n'
                               '请改用纯英文目录名 (字母/数字/下划线/连字符) 重新 /upload 上传')
        else:
            await _send(event, f'❌ 这个目录上次是编译器报错 (记录 {last.get("id")}), '
                               '重编同一份源码只会得到同样的结果\n'
                               '请按编译日志修改源码后重新 /upload 上传\n'
                               '> 💡 /compile 只适用于编译进程被占用、编译服务未就绪这类临时失败')
        return False
    if (last.get('rollback') or {}).get('pending') and not store.pending_of(last):
        await _send(event, f'❌ 这个目录暂存的新代码已不在 (记录 {last.get("id")}, '
                           '可能已在后台被清理), 无法重新编译\n请联系管理员处理')
        return False
    if not cfg.get('compile_enabled', True):
        await _send(event, '❌ 自动编译未在面板启用')
        return False

    global _busy
    if _busy:
        await _send(event, '⏳ 已有任务正在处理, 请稍后再试')
        return False
    _busy = True
    try:
        _spawn(_run_recompile(event, cfg, game, last))
    except Exception:
        _busy = False
        raise
    return True


def _reland(record: dict, held: str, game: str, last: dict, cfg: dict) -> dict:
    """把暂存的新代码换回 games/ 并登记 (同步, 在线程里跑; 与 _land 同理做成一个整体)。"""
    res = deploy.deploy_pending(held, game, record['folder'], config.upload_target(), cfg)
    if res['ok']:
        record.update(dest=res['dest'], backup=res['backup'], replaced=res['replaced'],
                      backup_temp=res['backup_temp'],
                      redeployed=(last.get('rollback') or {}).get('pending') or '')
    else:
        # 暂存还在原处: 把登记一并带到这条新记录上, 否则 /compile 下次只看得到这条
        # (last_game_record 取最近一条), 那份暂存就再也够不着了
        record.update(error=res['error'], rollback=dict(last.get('rollback') or {}))
    return res


async def _run_recompile(event, cfg: dict, game: str, last: dict):
    """按上次那条记录的参数重新编译, 另写一条 stage='recompile' 记录。

    另起一条而不是改旧记录: records.jsonl 只追加; 而且新记录会被
    store.last_game_record 优先取到 —— 编译一旦成功, 这条指令自然就用不了了。

    上次失败时新代码若已挪进 data/pending/ (见 _settle), 先把它换回 games/ 再编 ——
    走的是与上传同一套落地 (当前内容照样先挪进备份), 编完照样按结果收拾。没有暂存
    的 (旧版本插件留下的记录, 或当时没撤下来) 就编服务器上现有的。
    """
    global _busy
    rid = store.new_record_id()
    record = {
        'id': rid,
        'time': time.strftime('%Y-%m-%d %H:%M:%S'),
        'stage': 'recompile',
        'source_record': last.get('id') or '',
        'group_id': event.group_id or '',
        'user_id': event.user_id or '',
        'username': event.username or '',
        'filename': last.get('filename') or '',
        'sha256': last.get('sha256') or '',
        'target': last.get('target') or 'lgtbot',
        'target_path': last.get('target_path') or '',
        'folder': last.get('folder') or '',
        'deploy_name': last.get('deploy_name') or '',
        'mode': last.get('mode') or 'archive',
        'size': last.get('size') or 0,
        'is_new': bool(last.get('is_new')),
        'forced': bool(last.get('forced')),
        'verdict': last.get('verdict') or '',
        'game_name': last.get('game_name') or '',
        'game_desc': last.get('game_desc') or '',
        # 群消息能报的游戏名 (过审且对得上 mygame.cc 原文的, 见 _reviewed_name): 同样沿用
        'shown_name': last.get('shown_name') or '',
        # 回滚要用的落地信息: 没有暂存可换时沿用上次的 (编的就是上次落地的那份)
        'dest': last.get('dest') or '',
        'backup': last.get('backup') or '',
        'replaced': last.get('replaced'),
        'backup_temp': bool(last.get('backup_temp')),
        'perm_bound': bool(last.get('perm_bound')),
        'uploader_id': last.get('uploader_id') or last.get('user_id') or '',
        'compile': {},
        'restart': {},
        'error': '',
        '_started': time.time(),
    }
    # 返回值必须登记进 record —— 删除记录时按 review_file 清留档, 不登记就成孤儿文件
    record['review_file'] = store.save_review_text(
        rid,
        f'重新编译目录「{game}」, 未重新上传文件。\n'
        f'依据记录: {last.get("id")} ({_record_outcome(last)})',
        header=(f'# 重新编译 {rid}\n- 时间: {record["time"]}\n'
                f'- 发起人: {record["username"] or record["user_id"]}\n'
                f'- 目录: {game}\n- 依据记录: {last.get("id")}'))
    held = store.pending_of(last)
    try:
        if held:
            res = await _uninterrupted(_reland, record, held, game, last, cfg)
            if not res['ok']:
                _persist(record)
                await _send(event, _fail_text(record, cfg, '暂存的新代码没能放回服务器',
                                              reason=res['error']), active=True)
                return
            store.append_review_text(rid, f'已把记录 {last.get("id")} 暂存的新代码放回服务器后再编译')
        await _send(event, f'🔧 已请求重新编译{_game_label(record, game)}'
                           + ('（新游戏完整编译, 耗时更长）' if record['is_new'] else '')
                           + ', 请耐心等待结果…')
        await _compile_and_report(event, cfg, record, game)
    except asyncio.CancelledError:
        # 有暂存却还没换回去 (redeployed 由 _reland 登记): 暂存仍在原处, 登记带到这条
        # 记录上 —— 理由同 _reland 失败那支; 换回去了或本来就编服务器上的, 按已落地收拾
        landed = bool(record.get('redeployed')) or not held
        if not landed and store.pending_of(last):
            record['rollback'] = dict(last.get('rollback') or {})
        await _cancelled(event, cfg, record, game, landed)
        raise
    except Exception as e:  # noqa: BLE001
        report_error(PLUGIN, 'LGTBot自动部署', e, context={'record': rid, 'game': game})
        record.update(error=f'{type(e).__name__}: {e}')
        _persist(record)
        await _send(event, _fail_text(record, cfg, '重新编译过程出现异常', reason=_INTERNAL),
                    active=True)
    finally:
        _busy = False


# ==================== 重复上传 / 重新编译 ====================

_STAGE_TEXT = {
    'received': '未处理完', 'download': '下载失败', 'extract': '解压或校验失败',
    'integrity': '压缩包不完整', 'hidden': '含隐藏文件被拒', 'script': '含 .py 文件被拒',
    'name': '名称不一致被拒', 'review': '审核阶段结束', 'deploy': '部署失败',
    'deployed': '已部署', 'duplicate': '重复上传被拒', 'recompile': '重新编译',
    'error': '处理异常', 'cancelled': '任务被取消',
}


def _settled(rec: dict) -> bool:
    """这条记录有没有对「这份内容」下过结论 —— 下过的才拦同内容重传 (见 _pipeline 查重)。

    拦的理由是内容一个字节没改、再来一遍结论也不会变: 审核不通过、编译失败 (代码问题
    得改代码; 临时性的有 /compile)、包本身不合规 (缺文件 / 隐藏文件 / .py / 送审超限 /
    解压校验失败)、已经部署成功。
    插件或服务自己出的状况不算 —— 内容根本没得出结论, 重传正是出路: 任务被取消 (热重载
    / 重启, 已落地被收拾成暂存的那种也算)、处理异常、下载失败、部署时写盘出错、审核服务
    异常 (重试耗尽)。重复上传被拒的记录也跳过: 它只是指着更早那条, 跳过才找得到真正的结论。
    名称不一致被拒的也不算: 拦的是压缩包名而不是内容 —— 改个压缩包名重传, 字节一个没变。
    """
    if rec.get('cancelled') or rec.get('error') == _CANCELLED or rec.get('manual'):
        return False
    return (rec.get('stage') or '') not in ('duplicate', 'cancelled', 'error', 'received',
                                            'download', 'deploy', 'name')


def _record_outcome(rec: dict) -> str:
    """把一条历史记录压成一句人话结论 (重复上传提示 / 重新编译提示用)。"""
    stage = rec.get('stage') or ''
    if stage in ('deployed', 'recompile'):
        comp = (rec.get('compile') or {}).get('status')
        label = compilemod.STATUS_LABELS.get(comp, comp) if comp else ''
        rb = rec.get('rollback') or {}
        tail = ('' if not rb.get('ok') else ', 新代码已暂存待重编' if rb.get('pending')
                else ', 已回滚')
        return (('已部署' if stage == 'deployed' else '重新编译')
                + (f', {label}' if label else '') + tail)
    if rec.get('manual'):
        return '审核服务异常, 需人工处理'
    if rec.get('verdict') == 'reject':
        return f'审核未通过 ({review.labels(rec.get("categories") or [])})'
    return _STAGE_TEXT.get(stage, stage or '结果未知')


def _dup_tip(dup: dict) -> str:
    """重复上传的处理建议。

    只有上次是**临时性**编译失败才引导 /compile。上次是代码编不过的话, 原样重传的
    这一份自然也编不过, 让他去重编只是又白等一轮 —— 那种情况就该老老实实改代码。
    """
    game = _record_game(dup)
    comp = dup.get('compile') or {}
    if dup.get('stage') in ('deployed', 'recompile') and game and compilemod.is_transient(comp):
        # 目录名取自上次那条 (过审的才填): 这次的文件名可能不一样, 也没送审, 不能用
        return f'内容没有改动无需重传; 上次是临时性编译失败 —— 直接用 {_compile_cmd(dup, game)} 重试'
    return '内容没有任何改动就不必重传; 请修改后再上传, 或联系管理员人工处理'


def _record_game(rec: dict) -> str:
    """记录对应的游戏目录名 (单文件用 folder, 压缩包用落地目录名)。"""
    return str(rec.get('folder') or rec.get('deploy_name') or '')


def _restart_reason(record: dict, game: str) -> str:
    """计划重启的维护原因 —— LGTBot 会把它写进发给玩家的维护提示与通知群消息, 同样是 bot
    发出的话。过审的新游戏写「新游戏《游戏名》」: 名字取自送审过的 mygame.cc (_reviewed_name),
    取不到用目录名; 没审过的 (force / 关闭审核) 只写固定的「新游戏上线」。
    """
    if not _reviewed(record):
        return '新游戏上线'
    return f'新游戏《{record.get("shown_name") or game}》'


def _restart_lines(cfg: dict, record: dict, restart: dict | None) -> list:
    """计划重启请求的结果提示。

    只汇报请求结果, 不跟踪重启是否真的发生 (对局清空后由 LGTBot 自行触发)。
    请求成功**不 @ 开发者**; 只有请求失败才需要人工安排重启。
    """
    if not restart:
        return []
    if restart.get('ok'):
        left = restart.get('active_matches')
        tail = ('剩余对局清空后自动重启' if not left
                else f'剩余 {left} 局结束后自动重启')
        return [f'🔁 已请求计划重启 (自动模式): {tail}']
    lines = [f'⚠️ 计划重启请求失败 ({compilemod.RESTART_STATUS_LABELS.get(restart.get("status"), "异常")}'
             + (f", HTTP {restart['http_status']}" if restart.get('http_status') else '') + ')',
             f'❗ 原因: {restart.get("error") or "未知错误"}']
    at_dev = _mentions(cfg, record)
    if at_dev:
        lines.append(at_dev + ' 计划重启未生效, 请手动安排重启')
    return lines


def _compile_text(cfg: dict, record: dict, result: dict, game: str,
                  restart: dict | None = None, link: str = '') -> str:
    """编译结果消息。

    @ 规则 (「上传者」是发起这次的人, /compile 就是发指令的那位; 开发者那边 force 一律不 @):
      · 编译成功 + 常规更新 → 只 @ 上传者 (热更新提示), 完全不 @ 开发者
      · 编译成功 + 新游戏   → @ 上传者 (需等重启); 计划重启请求成功则不 @ 开发者,
        只有请求失败才 @ 开发者手动安排重启 (见 _restart_lines)
      · 编译失败 / 超时 / 异常 → @ 上传者复查: 编译器报错要他改代码重传, 临时问题要他稍后
        /compile。只有服务器 / 配置那边的问题 (compile.needs_admin: 接口配错、token 错、目标名
        过不了白名单之类) 上传者做什么都没用, 才 @ 开发者
    """
    at_dev = _mentions(cfg, record)
    uploader = f'<@{record["user_id"]}>' if record.get('user_id') else ''
    st = result.get('status')

    if st == 'success':
        elapsed = result.get('elapsed_sec')
        lines = [f'✅ 编译成功' + (f' (用时 {elapsed}s)' if elapsed is not None else '')]
        if record.get('is_new'):
            # 剩余对局数优先取重启请求的回包 (比编译回包更新)
            left = (restart or {}).get('active_matches')
            if left is None:
                left = result.get('active_matches')
            if left is not None:
                lines.append(f'🎲 当前剩余对局: {left} (重启需等待剩余对局结束)')
            # 游戏名只在过审后才报 (_game_label 没审过时是空串)
            lines.append(f'{uploader} 新游戏{_game_label(record, game)}'
                         '需等待 bot 重启后才能实装, 请耐心等待')
            lines += _restart_lines(cfg, record, restart)
        else:
            lines.append(f'{uploader} 游戏{_game_label(record, game)}已自动热更新, 重新开局即可生效;\n'
                         '游戏规则、描述、成就、倍率等属性的修改需等待 bot 重启后生效')
        return '\n'.join(lines)

    if st == 'timeout':
        wait = int(cfg.get('compile_timeout') or 180)
        term = result.get('terminate') or {}
        lines = [
            f'⚠️ 编译 {wait} 秒超时无响应, 已自动取消'
            + ('' if term.get('ok') else ' (取消请求未确认, 请到编译面板检查)'),
            f'🆔 记录: {record["id"]}',
        ]
        if link:
            lines.append(link)
        lines += _rollback_lines(record)
        lines.append(_fail_next_step(result, record, game))
        if uploader:
            lines.append(uploader + ' 请复查编译问题')
        return '\n'.join(lines)

    if st == 'disabled':
        return '🔧 自动编译未启用, 需手动编译后生效'

    rc = result.get('returncode')
    lines = [f'❌ {compilemod.STATUS_LABELS.get(st, "编译失败")}'
             + (f' (退出码 {rc})' if rc is not None else '') + ', 需人工排查']
    reason = _compile_reason(result, game)
    if reason:
        lines.append(f'❗ 原因: {reason}')
    lines += [
        f'🆔 记录: {record["id"]}',
        # 有报告页就给链接: 上传者要的正是编译器日志, 而后台他进不去
        link or '📄 编译日志与 API 返回已留档, 请在后台「LGTBot 自动部署」页查看',
    ]
    lines += _rollback_lines(record)
    # 服务器 / 配置那边的问题上传者做什么都没用 (接口配错、token 错要管理员去改, 老目录名
    # 过不了白名单也只有管理员能动): 给「改代码重传」或「稍后重编」都是把人往沟里带, 交给开发者。
    # 其余是上传者自己的事 —— 编译器报错改代码重传, 临时问题稍后 /compile
    admin = compilemod.needs_admin(result)
    if not admin:
        lines.append(_fail_next_step(result, record, game))
    at = at_dev if admin else uploader
    if at:
        lines.append(at + ' 请复查编译问题')
    return '\n'.join(lines)
