"""给模型看的路径：上游源码去掉 lgtbot/ 前缀，适配层（mod/、README.md）不变。

在临时目录里搭一个迷你的 LGTBot 插件目录，真走一遍 sandbox 与各个工具。
"""
import json
import os
import tempfile

from _harness import check, finish, fresh_env, games, main, run, sandbox, section, tools

# ==================== 搭一个迷你 LGTBot 插件目录 ====================

BASE = os.path.join(tempfile.mkdtemp(prefix='lgtqa-paths-'), 'LGTBot_ElainaBot')
FILES = {
    'README.md': '# 适配层 README\n',
    'mod/dispatcher.py': 'def dispatch():\n    return "mod_marker"\n',
    'data/config.yaml': 'secret: 1\n',                     # 必须始终不可达
    'lgtbot/README.md': '# LGTBot 上游 README\n',
    'lgtbot/bot_core/core.h': '// 引擎核心\nint core_marker;\n',
    'lgtbot/games/mist_express/mygame.cc': (
        'const GameProperties k_properties{\n'
        '    .name_ = "迷雾列车",\n'
        '    .description_ = "一个测试用的游戏",\n'
        '};\n'
        'int ScoreOf() { return shared_needle; }  // game_marker\n'
    ),
    'lgtbot/games/mist_express/rule.md': '# 迷雾列车规则\n按到站顺序结算。\n',
    'lgtbot/games/other_game/mygame.cc': (
        'const GameProperties k_properties{\n'
        '    .name_ = "另一个游戏",\n'
        '};\n'
        'int only_in_other_game = 1;\n'
    ),
}
for rel, text in FILES.items():
    target = os.path.join(BASE, *rel.split('/'))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, 'w', encoding='utf-8') as file:
        file.write(text)

current = fresh_env(lgtbot_dir=BASE)
games.invalidate()
ADAPTER = sandbox._adapter_paths(current)

section('映射规则（纯字符串）')
check('适配层 root 认对了', set(ADAPTER) == {'mod', 'README.md', 'DEPLOY.md'}, ADAPTER)
for storage, expect in [
    ('lgtbot/games/mist_express/mygame.cc', 'games/mist_express/mygame.cc'),
    ('lgtbot/bot_core/core.h', 'bot_core/core.h'),
    ('lgtbot/games/x/README.md', 'games/x/README.md'),       # 只有顶层才会撞名
    ('lgtbot/README.md', 'lgtbot/README.md'),                # 去前缀会跟适配层 README 重名，保留
    ('mod/dispatcher.py', 'mod/dispatcher.py'),
    ('README.md', 'README.md'),
]:
    check(f'{storage} → {expect}', sandbox._display_of(storage, ADAPTER) == expect,
          sandbox._display_of(storage, ADAPTER))
    check(f'{expect} 能换回存储路径', sandbox._to_storage(expect, ADAPTER) == storage,
          sandbox._to_storage(expect, ADAPTER))
check('老写法 lgtbot/games/… 作为入参原样接受',
      sandbox._to_storage('lgtbot/games/x', ADAPTER) == 'lgtbot/games/x')
check('撞名判断不分大小写',
      sandbox._display_of('lgtbot/README.md', ['readme.md']) == 'lgtbot/README.md')

section('root 的显示路径')
shown = {root['id']: root['display'] for root in sandbox.roots(current)}
check('游戏源码显示为 games', shown.get('games') == 'games', shown)
check('引擎核心显示为 bot_core', shown.get('bot_core') == 'bot_core', shown)
check('上游 README 保留前缀', shown.get('lgtbot_readme') == 'lgtbot/README.md', shown)
check('桥接层仍是 mod', shown.get('bridge') == 'mod', shown)
check('适配层 README 仍是 README.md', shown.get('readme') == 'README.md', shown)
check('存储路径不变（配置与校验照旧用它）',
      next(r for r in sandbox.roots(current) if r['id'] == 'games')['path'] == 'lgtbot/games')

section('resolve：两种写法都认，指向同一个文件')


def resolved(path):
    try:
        return sandbox.resolve(current, path, must_be_file=True)
    except sandbox.SandboxError as error:
        return f'拒绝：{error}'


new = resolved('games/mist_express/mygame.cc')
old = resolved('lgtbot/games/mist_express/mygame.cc')
check('显示路径能解析', os.path.isfile(new), new)
check('显示路径与老写法解析到同一个文件', new == old, (new, old))
check('relative_of 给出显示路径', sandbox.relative_of(current, new) == 'games/mist_express/mygame.cc',
      sandbox.relative_of(current, new))
mod_file = resolved('mod/dispatcher.py')
check('mod/ 照常解析，显示也还是 mod/',
      os.path.isfile(mod_file) and sandbox.relative_of(current, mod_file) == 'mod/dispatcher.py',
      mod_file)
adapter_readme, upstream_readme = resolved('README.md'), resolved('lgtbot/README.md')
check('两份 README 各指各的',
      os.path.isfile(adapter_readme) and os.path.isfile(upstream_readme)
      and adapter_readme != upstream_readme
      and open(upstream_readme, encoding='utf-8').read().startswith('# LGTBot 上游'),
      (adapter_readme, upstream_readme))

section('安全边界没有因为多了一种写法而松动')
for path in ('games/../../data/config.yaml', 'data/config.yaml', 'games/../../../etc/passwd',
             'mod/../data/config.yaml', 'lgtbot/../data/config.yaml', 'bot_core/../../README.md/x'):
    try:
        sandbox.resolve(current, path, must_be_file=True)
        check(f'拒绝 {path}', False, '竟然放行了')
    except sandbox.SandboxError:
        check(f'拒绝 {path}', True)
try:
    sandbox.resolve(current, 'games/no_such_game/mygame.cc')
    message = ''
except sandbox.SandboxError as error:
    message = str(error)
check('报错回显模型自己的写法', 'games/no_such_game' in message and 'lgtbot/' not in message, message)

section('各工具的结果里只有显示路径')
results = {
    'list_games': run(tools.run('list_games', {}, current)),
    'read_game_rule': run(tools.run('read_game_rule', {'game': '迷雾列车'}, current)),
    'read_game_source': run(tools.run('read_game_source', {'game': 'mist_express'}, current)),
    'search_code': run(tools.run('search_code', {'query': 'marker'}, current)),
    'read_file': run(tools.run('read_file', {'path': 'games/mist_express/rule.md'}, current)),
    'list_dir': run(tools.run('list_dir', {'path': 'games/mist_express'}, current)),
}
for name, result in results.items():
    check(f'{name} 成功', result.get('ok') is True, result)
    leaked = json.dumps(result, ensure_ascii=False).replace('lgtbot/README.md', '')
    check(f'{name} 结果里没有 lgtbot/ 前缀', 'lgtbot/' not in leaked, leaked[:300])

game = next(item for item in results['list_games']['games'] if item['dir'] == 'mist_express')
check('list_games 的 path 是 games/…', game['path'] == 'games/mist_express', game)
check('read_game_rule 给的是显示路径', results['read_game_rule']['path'] == 'games/mist_express/rule.md',
      results['read_game_rule'].get('path'))
included = results['read_game_source'].get('files_included') or []
check('read_game_source 的文件清单是显示路径',
      included and all(item.startswith('games/mist_express/') for item in included), included)
check('整包读取的文件标题也是显示路径',
      '===== games/mist_express/mygame.cc' in results['read_game_source'].get('content', ''))
paths = {item['path'] for item in results['search_code']['matches']}
check('search_code 命中里上游是 games/…、bot_core/…，适配层是 mod/…',
      {'games/mist_express/mygame.cc', 'bot_core/core.h', 'mod/dispatcher.py'} <= paths, paths)
check('list_dir 回的 path 是显示路径', results['list_dir']['path'] == 'games/mist_express',
      results['list_dir'])
legacy = run(tools.run('read_file', {'path': 'lgtbot/games/mist_express/rule.md'}, current))
check('老写法调 read_file 也能读（照着历史回答调工具不撞墙）',
      legacy.get('ok') and legacy['path'] == 'games/mist_express/rule.md', legacy)
scoped = run(tools.run('search_code', {'query': 'ScoreOf', 'scope': 'games/mist_express'}, current))
check('scope 用显示路径能缩范围', scoped.get('ok') and len(scoped['matches']) == 1, scoped)

section('搜空时「这个词还在哪些游戏里」照常工作')
# 它拿 root 前缀去比每个文件的 relative_of —— 一边存储路径、一边显示路径就一个都对不上
miss = run(tools.run('search_code', {'query': 'only_in_other_game', 'scope': 'games/mist_express'},
                     current))
others = [item['dir'] for item in miss.get('found_in_other_games') or []]
check('范围内搜空时指出在 other_game 里', others == ['other_game'], miss)

section('提示词里的可检索范围')
hint = main._scope_hint(current)
check('列的是显示路径', '- games（' in hint and '- mod（' in hint and '- bot_core（' in hint, hint)
check('不再出现 lgtbot/games', 'lgtbot/games' not in hint, hint)
check('不再说「相对 LGTBot 插件目录」', '相对 LGTBot 插件目录' not in hint, hint)

section('接地闸认得不带前缀的出处')
check('真实存在的显示路径出处不算编造',
      main._fake_citations('见 games/mist_express/mygame.cc:5', set(), current) == [])
check('老写法的出处也不算编造',
      main._fake_citations('见 lgtbot/games/mist_express/mygame.cc:5', set(), current) == [])
check('不存在的文件照样判为编造',
      main._fake_citations('见 games/mist_express/combinations.py:5', set(), current)
      == ['games/mist_express/combinations.py'])

section('显示路径跟着配置变，游戏索引不能发旧写法')
before = games.index(current)['mist_express']['path']
# 适配层一侧多了个叫 games 的 root（停用的也算 —— 显示路径不随启用开关漂移），
# 上游 games/ 去前缀就会跟它重名，必须改回带前缀的写法
main.config.save({'roots': [*current['roots'],
                            {'id': 'adapter_games', 'label': 'x', 'path': 'games', 'enabled': False}]})
changed = main.config.load()
after = games.index(changed)['mist_express']['path']          # 刻意不调 invalidate()
check('（前提）原来是 games/…', before == 'games/mist_express', before)
check('重名后不经 invalidate 也自动重建为带前缀的写法', after == 'lgtbot/games/mist_express', after)
check('重名后带前缀的写法照样能解析',
      os.path.isdir(sandbox.resolve(changed, 'lgtbot/games/mist_express')))

finish()
