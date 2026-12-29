# -*- coding: utf-8 -*-
"""落地与撤回 (1.18.0, 2.0.0 重写) —— deploy.prepare / land / rollback。

要守住的:
1. prepare 只看不动; land 先把旧内容挪进备份再放新的, 暂存的那份原样留着;
2. rollback 把一切恢复成 land 之前的样子, 重复执行、做到一半断过都一样;
3. 备份不见了就一个文件都不动; 写盘出错要报出来, 修好能再来一次;
4. 只动「上传目录 + 游戏目录名」那一处, 名字不对的一律不做;
5. 放进去与放回去的文件, 修改时间都是现在 (make 靠它决定要不要重编)。
"""
import os
import shutil
import time

import _env

store, config, deploy = _env.boot('store', 'config', 'deploy')
ck = _env.Checker()
store.init()

GAMES = os.path.join(_env.SANDBOX, 'games')
os.makedirs(GAMES, exist_ok=True)
config.update({'upload_dir': GAMES})
TARGET = config.upload_target()
OLD = {'mygame.cc': 'v1', 'rule.md': 'r1', 'res/a.txt': 'a'}
NEW = {'mygame.cc': 'v2', 'board.h': 'b2'}
_n = [0]


def live(name, files=None):
    """正式目录里的样子; 给了 files 就先摆成那样。"""
    full = os.path.join(GAMES, name)
    if files is not None:
        shutil.rmtree(full, ignore_errors=True)
        _env.write(full, files)
    return _env.read(full)


def content(files):
    """暂存区里的一份内容, 修改时间都是很久以前。"""
    _n[0] += 1
    full = os.path.join(store.PENDING_DIR, str(_n[0]), 'g')
    _env.write(full, files)
    for p in deploy.listing(full).values():
        os.utime(p, (1e9, 1e9))
    return full


def backups(name):
    return sorted(x for x in os.listdir(store.BACKUPS_DIR) if x.startswith(name + '.'))


def fresh(name):
    """文件的修改时间都是刚才。"""
    return all(time.time() - os.path.getmtime(p) < 30 for p in deploy.listing(os.path.join(GAMES, name)).values())


print('\n[1] 整包')
live('up', OLD)
for p in deploy.listing(os.path.join(GAMES, 'up')).values():
    os.utime(p, (1e9, 1e9))
src = content(NEW)
undo, err = deploy.prepare(src, 'up', True, TARGET)
ck('prepare 不动文件', not err and live('up') == OLD and not backups('up') and undo['had'] is True, (undo, err))
deploy.land(src, undo, TARGET)
ck('整个目录换掉, 旧的整个进备份', live('up') == NEW and _env.read(os.path.join(store.BACKUPS_DIR, undo['backup'])) == OLD, live('up'))
ck('  暂存的那份还在', _env.read(src) == NEW)
ck('  放进去的文件修改时间是现在', fresh('up'))
ck('撤回 → 恢复原样, 备份用掉', deploy.rollback(undo, TARGET) == '' and live('up') == OLD and not backups('up'), live('up'))
ck('  放回去的也是现在 (不然 make 会拿新版本留下的 .o 去链接)', fresh('up'))
ck('  再撤一次也不出错, 什么都不动', deploy.rollback(undo, TARGET) and live('up') == OLD)
undo, _ = deploy.prepare(src, 'brand_new', True, TARGET)
deploy.land(src, undo, TARGET)
ck('新游戏: 没有备份', undo['had'] is False and live('brand_new') == NEW and not backups('brand_new'))
ck('  撤回 → 目录整个没了', deploy.rollback(undo, TARGET) == '' and not os.path.exists(os.path.join(GAMES, 'brand_new')))
ck('  再撤一次也没事', deploy.rollback(undo, TARGET) == '')

print('\n[2] 单文件')
live('one', OLD)
src = content({'mygame.cc': 'v3', 'extra.h': 'e3'})
undo, err = deploy.prepare(src, 'one', False, TARGET)
ck('分得清换掉的与新加的', undo['names'] == ['extra.h', 'mygame.cc'] and undo['had'] == ['mygame.cc'], undo)
deploy.land(src, undo, TARGET)
ck('只换这两个, 其余不动', live('one') == {**OLD, 'mygame.cc': 'v3', 'extra.h': 'e3'}, live('one'))
ck('  备份里只有被换掉的那个', _env.read(os.path.join(store.BACKUPS_DIR, undo['backup'])) == {'mygame.cc': 'v1'})
ck('撤回 → 换掉的放回、新加的拿走', deploy.rollback(undo, TARGET) == '' and live('one') == OLD and not backups('one'), live('one'))
undo, _ = deploy.prepare(content({'new.h': 'n'}), 'one', False, TARGET)
deploy.land(os.path.join(store.PENDING_DIR, str(_n[0]), 'g'), undo, TARGET)
ck('只有新加的 → 不建备份目录', live('one')['new.h'] == 'n' and not backups('one'))
deploy.rollback(undo, TARGET)
_, err = deploy.prepare(src, 'nosuch', False, TARGET)
ck('目录已经不在了 → 不做', '已经没有这个游戏' in err, err)
_, err = deploy.prepare(content({'res': 'x'}), 'one', False, TARGET)
ck('和现有的文件夹同名 → 不做', '同名的文件夹' in err and live('one') == OLD, err)

print('\n[3] 断在半路: 从任何一种样子都撤得回去')
live('half', OLD)
undo, _ = deploy.prepare(content(NEW), 'half', True, TARGET)
bk = os.path.join(store.BACKUPS_DIR, undo['backup'])
ck('一个文件都还没动 → 不动', deploy.rollback(undo, TARGET) and live('half') == OLD)
shutil.move(os.path.join(GAMES, 'half'), bk)
ck('旧的挪走了, 新的还没放 → 放回去', deploy.rollback(undo, TARGET) == '' and live('half') == OLD)
shutil.move(os.path.join(GAMES, 'half'), bk)
live('half', {'mygame.cc': '半'})
ck('新的只放了一半 → 换回旧的', deploy.rollback(undo, TARGET) == '' and live('half') == OLD)
undo, _ = deploy.prepare(content({'mygame.cc': 'v9', 'rule.md': 'r9'}), 'half', False, TARGET)
bk = os.path.join(store.BACKUPS_DIR, undo['backup'])
os.makedirs(bk)
shutil.move(os.path.join(GAMES, 'half', 'mygame.cc'), bk)
_env.write(os.path.join(GAMES, 'half'), {'mygame.cc': 'v9'})
ck('单文件只换了第一个 → 第一个放回, 第二个本来就没动', deploy.rollback(undo, TARGET) and live('half') == OLD, live('half'))

print('\n[4] 备份不见了 / 写盘出错')
live('lost', OLD)
src = content(NEW)
undo, _ = deploy.prepare(src, 'lost', True, TARGET)
deploy.land(src, undo, TARGET)
shutil.rmtree(os.path.join(store.BACKUPS_DIR, undo['backup']))
ck('备份被人删了 → 一个文件都不动, 说清楚', '找不到旧版本的备份' in deploy.rollback(undo, TARGET) and live('lost') == NEW)
live('err', OLD)
undo, _ = deploy.prepare(src, 'err', True, TARGET)
deploy.land(src, undo, TARGET)
real = shutil.move


def full_disk(a, b, *x, **k):
    if os.path.basename(str(b)) == 'err':
        raise OSError('磁盘满了 (模拟)')
    return real(a, b, *x, **k)


shutil.move = full_disk
try:
    deploy.rollback(undo, TARGET)
    ck('放不回去 → 抛 OSError', False)
except OSError as e:
    ck('放不回去 → 抛 OSError', '磁盘满了' in str(e))
finally:
    shutil.move = real
ck('  修好了再来一次 → 恢复', deploy.rollback(undo, TARGET) == '' and live('err') == OLD, live('err'))

print('\n[5] 只动该动的地方')
before = {n: live(n) for n in os.listdir(GAMES)}
for name in ('', '..', '../x', 'a/b', '.git', 'a\\b'):
    undo, err = deploy.prepare(src, name, True, TARGET)
    ck(f'游戏目录名 {name!r} → 不做', err and undo == {}, (undo, err))
_, err = deploy.prepare(src, 'x', True, {'key': 'lgtbot', 'path': os.path.join(GAMES, '没有这个')})
ck('上传目录配错 → 不做, 提示不带服务器路径', '上传目录配置有误' in err and GAMES not in err, err)
ck('  都没动过文件', {n: live(n) for n in os.listdir(GAMES)} == before)
live('py', {'mygame.cc': '1', 'tools/gen.py': '', '__init__.py': ''})
_, err = deploy.prepare(src, 'py', True, TARGET)
ck('旧版本里有 .py → 不挪 (进了备份会触发热重载), 说清是哪个', 'tools/gen.py' in err and '__init__' not in err, err)
ck('  只换单个文件不受影响', deploy.prepare(content({'a.h': ''}), 'py', False, TARGET)[1] == '')

print('\n[6] 备份的名字')
live('twice', OLD)
names = []
for i in range(3):
    undo, _ = deploy.prepare(src, 'twice', True, TARGET)
    deploy.land(src, undo, TARGET)
    names.append(undo['backup'])
ck('同一秒里换几次也不撞名', len(set(names)) == 3 == len(backups('twice')), names)
ck('  名字里带时间, 到期清理认得出', all(store._BACKUP_RE.match(x) for x in names), names)
deploy.discard_backup({'backup': names[0]})
ck('discard_backup 只删这一份', backups('twice') == sorted(names[1:]))

ck.done()
