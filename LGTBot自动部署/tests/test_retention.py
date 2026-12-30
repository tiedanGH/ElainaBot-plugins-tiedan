# -*- coding: utf-8 -*-
"""到期清理 (1.21.0) —— store.prune_records / prune_files 与 flow._rotate。

要守住的:
1. 记录不限条数, 只看时间: 满 90 天的删, 没满的一条不少; 坏行不顺手丢;
2. 审核留档、原压缩包、报告页、诊断、暂存、备份一起删 (记录早被单独删掉、文件却还在的也收走);
   到没到期看名字里的时间, 不看文件修改时间;
3. 配置、绑定、@全体 的账 / 记录 / 模板一概不碰, 名字里认不出时间的也不碰;
4. 关闭审核时上传、之后没再审过的那条过期也留着 (连同留档): 全靠它认出那份内容没人看过;
   还在暂存区里的也留着 (见 test_pending.py);
5. 加载时清一次、此后每天一次; 有上传在跑就等会儿再来; 清理出错不影响下一次;
6. 面板分页取得到全部记录。
"""
import asyncio
import io
import json
import os
import re
import time
import types

import _env

store, config, flow, announce, webapi, tasks = _env.boot('store', 'config', 'flow', 'announce', 'webapi', 'tasks')
ck = _env.Checker()
store.init()
DAY, NOW = 86400, time.time()           # 只取一次: 每次现取的话, 前后两处刚好跨秒就对不上


def stamp(days):
    return time.strftime('%Y%m%d-%H%M%S', time.localtime(NOW - days * DAY))


def rid(days, n=0):
    return f'{stamp(days)}-{n:04x}'


def rec(*rids, **kw):
    """记几条 (直接追加: 一条条走 save_record 每次都要重写整个文件, 上千条太慢)。"""
    with open(store.RECORDS_FILE, 'a', encoding='utf-8') as f:
        for x in rids:
            f.write(json.dumps({'id': x, 'stage': 'deployed', 'mode': 'archive', 'verdict': 'pass', **kw}, ensure_ascii=False) + '\n')


def put(rel, days_mtime=0):
    """造一个文件; ``days_mtime`` 是修改时间距今几天 (故意跟名字里的时间对不上)。"""
    full = os.path.join(store.DATA_DIR, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, 'w', encoding='utf-8') as f:
        f.write('x')
    os.utime(full, (time.time() - days_mtime * DAY,) * 2)
    return full


def wipe():
    if os.path.isfile(store.RECORDS_FILE):
        os.remove(store.RECORDS_FILE)


def ids():
    return [r.get('id') for r in store.list_records()]


print('\n[1] 记录: 不限条数, 只看时间')
rec(*(rid(80, i) for i in range(1500)))
ck('1500 条都没满 90 天 → 一条不少', store.prune_records() == (0, set()) and len(ids()) == 1500)
wipe()
want = [rid(d) for d in (89.9, 30, 0)]
for d in (400, 90.1):
    rec(rid(d), sha256='旧内容')
for x in want:
    rec(x)
with open(store.RECORDS_FILE, 'a', encoding='utf-8') as f:
    f.write('{坏行\n')
rec('没有时间的记录号')
n, keep = store.prune_records()
ck('满 90 天的删掉', n == 2 and not keep, (n, keep))
with open(store.RECORDS_FILE, encoding='utf-8') as f:
    lines = f.read().splitlines()
ck('  没满的、认不出时间的、坏行都还在, 顺序不变', len(lines) == 5 and [json.loads(x)['id'] for x in lines[:3]] == want
   and lines[3] == '{坏行', lines)
ck('  过期内容不再算重复上传', store.find_by_sha('旧内容') is None)
before = os.stat(store.RECORDS_FILE).st_mtime_ns
ck('没有可删的 → 不重写文件', store.prune_records()[0] == 0 and os.stat(store.RECORDS_FILE).st_mtime_ns == before)

print('\n[2] 留档: 跟着一起删')
wipe()
OLD, NEW = rid(91), rid(89)
gone = [put(p, days_mtime=0) for p in (
    f'reviews/{OLD}.md', f'archives/{OLD}_示例.zip', f'reports/{OLD}-0123456789abcdef.html', f'diagnostics/{OLD}.json',
    f'pending/{OLD}/some_game/mygame.cc', f'staging/{OLD}/x/y.txt',
    f'backups/some_game.{stamp(91)}/mygame.cc', f'backups/some_game.{stamp(91)}-1/mygame.cc',
    f'backups/one_file/rule.md.{stamp(91)}', f'backups/lgtbot/old_layout.{stamp(91)}/a/b.h')]
stay = [put(p, days_mtime=300) for p in (
    f'reviews/{NEW}.md', f'archives/{NEW}_示例.zip', f'reports/{NEW}-0123456789abcdef.html', f'diagnostics/{NEW}.json',
    f'pending/{NEW}/some_game/mygame.cc', f'backups/some_game.{stamp(89)}/mygame.cc',
    f'backups/one_file/board.h.{stamp(89)}', f'backups/half/keep.md.{stamp(1)}', 'reviews/手写说明.md', 'archives/别动.zip')]
gone.append(put(f'backups/half/drop.md.{stamp(91)}'))
for p in ('config.yaml', 'permissions.json', 'at_all.json', 'at_all_log.json', 'at_all_templates.json'):
    stay.append(put(p, days_mtime=300))
n = store.prune_files()
ck('过期的全删了 (修改时间是今天也删)', not [p for p in gone if os.path.exists(p)], [p for p in gone if os.path.exists(p)])
ck('没过期的、配置与账本都在 (修改时间很旧也留)', all(os.path.exists(p) for p in stay), [p for p in stay if not os.path.exists(p)])
ck('  按份数报数: 整个目录算一份', n == len(gone), n)
left = sorted(os.listdir(store.BACKUPS_DIR))
ck('  掏空的分组目录收掉, 还有东西的留着', left == ['half', 'one_file', f'some_game.{stamp(89)}'], left)
ck('  记录号那一层也不留空目录', os.listdir(store.PENDING_DIR) == [NEW] and os.listdir(store.STAGING_DIR) == [])
ck('再跑一次 → 没有可删的', store.prune_files() == 0)
for p in ('config.yaml', 'permissions.json', 'at_all.json', 'at_all_log.json', 'at_all_templates.json'):
    os.remove(os.path.join(store.DATA_DIR, p))

print('\n[3] 没审过的内容: 过期也认得出来')


def after(*records):
    """按 (距今几天, 字段) 记几条, 清理一遍, 返回 (还在的记录, 要保的记录号, 现在算不算没审过)。"""
    wipe()
    for i, (d, kw) in enumerate(records):
        rec(rid(d, i), deploy_name='game_x', compile={'ok': True}, **kw)
    _, kept = store.prune_records()
    return ids(), kept, announce._unreviewed('game_x')


SKIP = {'verdict': 'skip'}
left, kept, unreviewed = after((200, SKIP))
ck('关审核时上传、之后没再传 → 记录留着, 还认得出没审过', len(left) == 1 and kept == set(left) and unreviewed, left)
p = put(f'archives/{left[0]}_x.zip')
q = put(f'reviews/{left[0]}.md')
store.prune_files(kept)
ck('  它的留档也留着', os.path.exists(p) and os.path.exists(q))
ck('之后审过了 (还没过期) → 旧的那条照删', after((200, SKIP), (10, {}))[::2] == ([rid(10, 1)], False))
ck('之后审过了 (也过期了) → 都删, 算没有上传记录的老游戏', after((200, SKIP), (150, {}))[::2] == ([], False))
left, kept, unreviewed = after((200, SKIP), (150, {'mode': 'file', 'folder': 'game_x', 'filename': 'rule.md'}))
ck('之后只更新过别的文件 → 那条还得留', len(left) == 1 and unreviewed, left)
ck('之后单独审过了 mygame.cc → 删', after((200, SKIP), (150, {'mode': 'file', 'folder': 'game_x', 'filename': 'mygame.cc'}))[0] == [])
ck('那次没编过、代码已经撤下 → 不用留', after((200, {**SKIP, 'rollback': {'ok': True}}))[0] == [])
ck('force 的不留 (主人本人传的, 算看过)', after((200, {'verdict': 'force'}))[0] == [])
ck('审核没通过的不留', after((200, {'verdict': 'reject', 'stage': 'review'}))[0] == [])

print('\n[4] 什么时候清')
NAPS, RUNS = [], []


async def nap(sec):
    NAPS.append(sec)
    if sec == flow._ROTATE_RETRY:
        tasks.uploading = False             # 等的这会儿, 上传跑完了
    if len(NAPS) >= 4:
        raise asyncio.CancelledError


def prune_files(keep):
    RUNS.append(keep)
    if len(RUNS) == 1:
        raise OSError('磁盘出错')
    return 3


real = flow.asyncio, store.prune_records, store.prune_files
flow.asyncio = types.SimpleNamespace(sleep=nap, to_thread=asyncio.to_thread)
store.prune_records, store.prune_files = lambda: (2, {'keep-me'}), prune_files
tasks.uploading = True
try:
    asyncio.run(flow._rotate())
except asyncio.CancelledError:
    pass
flow.asyncio, store.prune_records, store.prune_files = real
ck('有上传在跑 → 先等 10 分钟', NAPS[0] == 600, NAPS)
ck('之后每天一次, 出错的那天也照常等到明天', NAPS[1:] == [86400] * 3 and len(RUNS) == 3, (NAPS, len(RUNS)))
ck('  要保的记录号传给了文件清理', RUNS[0] == {'keep-me'})
src = io.open(os.path.join(_env.TEST_ENV, 'main.py'), encoding='utf-8').read()
ck('加载插件时就开始', re.search(r'async def _on_load\(\):[\s\S]*?\n    flow\.start\(\)[\s\S]*?async def _on_unload', src))
with _env.no_tasks(tasks) as started:
    flow.start()
ck('  起的是接着干活的和清理的', started == ['_work', '_rotate'], started)

print('\n[5] 面板: 分页')
wipe()
for i in range(230):
    rec(rid(1, i), stage='deployed' if i % 2 else 'review', verdict='pass' if i % 2 else 'reject', forced=i < 10)


def page(**query):
    r = asyncio.run(webapi._get_records(types.SimpleNamespace(query=query)))
    return json.loads(r.body)


pages = [page(), page(offset='100'), page(offset='200')]
got = [r['id'] for p in pages for r in p['records']]
ck('一页 100 条, 接着取能取全, 新的在前', [len(p['records']) for p in pages] == [100, 100, 30] and got == ids(), len(got))
ck('  统计按全部算, 不是按这一页', all(p['stats']['total'] == 230 and p['stats']['passed'] == p['stats']['rejected'] == 115
                                 for p in pages), pages[0]['stats'])
ck('  「已上线（含强制）」只数上线了的强制上传', pages[0]['stats']['forced'] == 5, pages[0]['stats'])
ck('  参数写错 / 超出 → 从头 / 空页', page(offset='x')['records'][0]['id'] == got[0] and page(offset='999')['records'] == []
   and page(offset='-5')['records'][0]['id'] == got[0])
ck('  告诉面板留多少天', pages[0]['keep_days'] == 90)

ck.done()
