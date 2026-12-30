# -*- coding: utf-8 -*-
"""编译前检查 (1.23.0) —— 上传的代码不能借编译去读别的文件、执行命令。

编译在服务器上跑: 代码 #include 一个配置文件, 编译报错就把它的内容印进上传者看得到的报告页;
option.cmake 里的命令在配置阶段直接执行。[2] 里列的写法都用真的 g++ 11.4 试过, 确实读得到外面
的文件; [1] 是引擎自带的游戏里真有的写法, 一个都不许误伤。
"""
import io
import os
import tempfile

import _env

rig = _env.Rig(report_base_url='https://example.com/r/')
store, config, write = rig.store, rig.config, _env.write
bc, deploy = _env.boot('buildcheck', 'deploy')
ck = _env.Checker()
ENGINE, GAMES = rig.engine, rig.games

write(ENGINE, {'utility/extend_enum.h': '#include ENUM_FILE\n', 'utility/html.h': '', '.git/config': 'x',
               'games/CMakeLists.txt': '', 'games/other/x.h': ''})
write(_env.SANDBOX, {'secret.yaml': 'key: 1\n'})
SECRET = os.path.splitdrive(os.path.join(_env.SANDBOX, 'secret.yaml'))[1].replace('\\', '/')


def scan(files, game='g'):
    """整个包过一遍, 返回 [(文件, 行号)]。"""
    root = tempfile.mkdtemp(dir=_env.SANDBOX)
    write(root, files)
    return [(h['target'], h['line']) for h in bc.scan_dir(root, game, GAMES)]


def code(text):
    return scan({'mygame.cc': text, 'board.h': '', 'sub/deep/x.h': ''})


print('\n[1] 正常写法一个都不拦')
for name, text in {
    '自己的头文件与标准库': '#include "board.h"\n#include "./board.h"\n#include <vector>\n#include <bits/stdc++.h>\n',
    '引擎的头文件': '#include "game_framework/stage.h"\n#include "utility/html.h"\n',
    '../ 指到引擎里真有的文件': '#include "../../utility/extend_enum.h"\n',
    '从引擎目录写起指回自己': '#include "games/g/board.h"\n',
    'ENUM_FILE 指回自己': '#define ENUM_FILE "../games/g/board.h"\n#include "../../utility/extend_enum.h"\n'
                          '#define ENUM_FILE "mygame.cc"\n',
    '普通宏里的路径与扩展名': '#define PICS "/pics/"\n#define EXT ".png"\n#define UP "../x.png"\n#define NONE ""\n',
    '# 与 ## 运算符': '#define LOG(line) \\\n    #line\n#define J(a, line) a##line\n',
    '// 注释掉的': '// #include "/etc/passwd"\n    // #line 3 "/etc/passwd"\n',
    '字符串里的网页样式': 'const char* css = R"(\n#line { width: 1px }\n#include .x {}\n#define\n)";\n',
    '空文件与只有注释': '',
}.items():
    ck(name, code(text) == [], code(text))
ck('子目录里往上找自己的文件', scan({'res/tool.cpp': '#include "../board.h"\n', 'board.h': ''}) == [])

print('\n[2] 能读到外面文件的写法 (都用 g++ 试过), 行号按原文算')
UP = '../' * 12 + 'etc/passwd'
for name, text, line in (
        ('绝对路径', '\n#include "/etc/passwd"\n', 2),
        ('尖括号绝对路径', '#include </etc/passwd>\n', 1),
        ('一路往上退', f'#include "{UP}"\n', 1),
        ('尖括号里往上退', '#include <../../../etc/passwd>\n', 1),
        ('退到引擎外面 (真有这个文件)', '#include "../../../secret.yaml"\n', 1),
        ('引擎里没有这个文件: 编译器会接着去系统目录找', '#include "../../etc/passwd"\n', 1),
        ('../ 夹在中间, 拿自己包里的文件当幌子', '#include "linux/../board.h"\n', 1),
        ('别的游戏的文件 (沙箱里没有, 那边一改这边就编不过)', '#include "../other/x.h"\n', 1),
        ('  从引擎目录写起', '#include "games/other/x.h"\n', 1),
        ('引擎的 .git', '#include "../../.git/config"\n', 1),
        ('不写 ../ 也找得到 .git', '#include ".git/config"\n', 1),
        ('#include 宏', '#define F "/etc/passwd"\n#include F\n', 2),
        ('include_next', '#include_next "/etc/passwd"\n', 1),
        ('  它不在本文件旁边找, 所以不许 ../', '#include_next "../g/board.h"\n', 1),
        ('import', '#import "/etc/passwd"\n', 1),
        ('反斜杠把 include 拆成两行', 'int a;\n#inc\\\nlude "/etc/passwd"\nint b;\n', 2),
        ('反斜杠后面还有空格', '#include \\  \n"/etc/passwd"\n', 1),
        ('拆行之后的行号不乱', '#define A 1 \\\n 2 \\\n 3\n\n#include "/etc/passwd"\n', 5),
        ('# 与 include 之间夹注释', '#/* a\n b */include/**/"/etc/passwd"\n', 1),
        ('指令前面是注释', '/* a\n b */ #include "/etc/passwd"\n', 2),
        ('%: 代替 #', '%:include "/etc/passwd"\n', 1),
        ('中间夹 NUL', '#\0include "/etc/passwd"\n', 1),
        ('文件开头有 BOM', '\ufeff#include "/etc/passwd"\n', 1),
        ('Windows 换行', 'int a;\r\n#include "/etc/passwd"\r\n', 2),
        ('ENUM_FILE 指到外面', '#define ENUM_FILE "/etc/passwd"\n#include "../../utility/extend_enum.h"\n', 1),
        ('ENUM_FILE 再套一层宏', '#define ENUM_FILE X\n', 1),
        ('ENUM_FILE 用尖括号', '#define ENUM_FILE </etc/passwd>\n', 1),
        ('系统头文件认的宏', f'#define BOOST_USER_CONFIG "{SECRET}"\n#include <boost/config.hpp>\n', 1),
        ('  尖括号写法', f'#define BOOST_USER_CONFIG <{SECRET}>\n', 1),
        ('  往上退两层', '#define BOOST_USER_CONFIG "../../../etc/passwd"\n', 1),
        ('  引擎的 .git', '#define BOOST_USER_CONFIG ".git/config"\n', 1),
        ('#line 冒充别的文件, 报错会印那个文件的内容', '#line 2 "/etc/passwd"\nint a = ;\n', 1),
        ('#line 后面用宏', '#line F\n', 1),
        ('行标记', '# 2 "/etc/passwd"\nint a = ;\n', 1),
        ('内嵌汇编', 'int a;\nasm(".incbin \\"/etc/passwd\\"");\n', 2),
        ('  __asm__ volatile', '__asm__ volatile (".incbin \\"/etc/passwd\\"");\n', 1)):
    got = code(text)
    ck(name, got == [('mygame.cc', line)], got)
ck('子目录里往上退, 自己的包里却没有这个文件: 同样会去系统目录找',
   scan({'a/b/c.h': '#include "../../etc/passwd"\n'}) == [('a/b/c.h', 1)])
ck('  尖括号不在本文件旁边找', scan({'a/b/c.h': '#include <../../board.h>\n', 'board.h': ''}) == [('a/b/c.h', 1)])
ck('说明里讲清楚怎么改', all(h['reason'] and h['category'] == 'build' and h['suspect'] is False for h in
                            bc.scan_file(b'#include "/a"\n#include F\n#line 1 "x"\nasm("");', 'a.h', {}, 'g', GAMES)))
many = code('#include "/etc/passwd"\n' * 500)
ck('命中太多时只报前面这些', len(many) == bc.MAX_HITS, len(many))

print('\n[3] 哪些文件会编译到')
BAD = '#include "/etc/passwd"\n'
ck('各种源码扩展名都查', len(scan({f'a{e}': BAD for e in bc._CODE_EXTS})) == len(bc._CODE_EXTS))
ck('大写扩展名也查', scan({'A.H': BAD}) == [('A.H', 1)])
ck('说明与数据文件不查 (编译不到)', scan({'rule.md': BAD + '# 1 "规则"\n', 'words.txt': 'asm\n' + BAD}) == [])
ck('被代码引用了的, 叫什么名字都查',
   scan({'mygame.cc': '#include "words.txt"\n', 'words.txt': 'a\n' + BAD}) == [('words.txt', 2)])
ck('  一层套一层也跟得到', scan({'mygame.cc': '#include "a.dat"\n', 'a.dat': '#include "res/b.dat"\n',
                                 'res/b.dat': BAD}) == [('res/b.dat', 1)])
ck('  互相引用不会转圈', scan({'mygame.cc': '#include "a.dat"\n', 'a.dat': '#include "a.dat"\n'}) == [])


def single(name, text, game='old'):
    files = deploy.listing(os.path.join(GAMES, game))
    return [(h['target'], h['line']) for h in bc.scan_file(text.encode('utf-8'), name, files, game, GAMES)]


write(GAMES, {'old/mygame.cc': BAD + '#include "table.txt"\n', 'old/board.h': '', 'old/option.cmake': 'message(x)\n'})
ck('单文件: 查这一个', single('board.h', 'int a;\n' + BAD) == [('board.h', 2)])
ck('  目录里别的文件的旧账不翻', single('board.h', '#include "mygame.cc"\n') == [])
ck('  ../ 指到目录里现有的文件', single('board.h', '#include "../old/mygame.cc"\n') == [])
ck('  现有代码引用着的 .txt 也查', single('table.txt', BAD) == [('table.txt', 1)])
ck('  没人引用的不查', single('rule.md', BAD) == [])
ck('  目录还不存在也不出错', single('a.h', BAD, 'nosuch') == [('a.h', 1)])

print('\n[4] option.cmake 只许写那几种')
REAL = ('target_link_libraries(g Mahjong MahjongAlgorithm)\nadd_dependencies(g Mahjong)\n\nif (WITH_TEST)\n'
        '    target_link_libraries(test_game_g Mahjong)\n  add_dependencies(run_game_g Mahjong)\nendif (WITH_TEST)')
for name, text in {'空的': '', '引擎自带游戏的写法': REAL, '大写': REAL.replace('if (', 'IF('),
                   '注释': '# execute_process(COMMAND id)\n#[[ include(x)\n]] #[=[ ]] include(y) ]=]\n' + REAL,
                   '中文注释 (不是 UTF-8)': '# 链接库\n'.encode('gbk') + REAL.encode(),
                   '用 ${GAME} 指自己': 'target_link_libraries(${GAME} tinyexpr)\nadd_dependencies(test_game_${GAME} x)\n',
                   'else': 'if(A)\nelseif(NOT B)\nelse()\nendif()\n'}.items():
    ck(name, scan({'option.cmake': text}) == [], scan({'option.cmake': text}))
for name, text, line in (
        ('执行命令', REAL + '\nexecute_process(COMMAND id)\n', 8),
        ('接在注释后面', '# x\n#[[ a ]] execute_process(COMMAND id)\n', 2),
        ('引入别的文件', 'include(/tmp/x.cmake)\n', 1),
        ('读文件', '\n\nfile(READ /etc/passwd X)\n', 3),
        ('编译时执行的命令', 'add_custom_command(TARGET g POST_BUILD COMMAND id)\n', 1),
        ('链接参数里塞编译选项', 'target_link_libraries(g -Wl,-T,/etc/passwd)\n', 1),
        ('链接参数里写路径', 'target_link_libraries(g "/tmp/evil.so")\n', 1),
        ('生成器表达式', 'target_link_libraries(g $<TARGET_FILE:x>)\n', 1),
        ('环境变量', 'target_link_libraries(g $ENV{HOME})\n', 1),
        ('动别的游戏的目标', 'target_link_libraries(other nosuch)\n', 1),
        ('没给目标', 'add_dependencies()\n', 1),
        ('括号没收', 'if (WITH_TEST\n', 1),
        ('注释没收', '#[[ include(x)\n', 1),
        ('夹 NUL', '# x\0\n\0', 2)):
    got = scan({'option.cmake': text})
    ck(name, got == [('option.cmake', line)], got)
ck('子目录里的 option.cmake 不会被引擎读到, 不查', scan({'x/option.cmake': 'include(x)\n'}) == [])
if os.path.normcase('A') == 'A':                      # Windows 上两个名字是同一个文件
    ck('只认全小写的那个名字', scan({'Option.cmake': '', 'option.cmake': 'include(x)\n'}) == [('option.cmake', 1)])
ck('单文件传 option.cmake 也查', single('option.cmake', 'include(x)\n') == [('option.cmake', 1)])

print('\n[5] 走完整的上传流程')
EVIL = {'evil/mygame.cc': 'const GameProperties k_properties { .name_ = "坏游戏", };\n',
        'evil/想看的.h': '\n#include "/etc/passwd"\n', 'evil/option.cmake': 'execute_process(COMMAND id)\n'}


def asked():
    """这之后送审、沙箱编译了几次。"""
    n = rig.log.count('review'), rig.log.count('test')
    rig.log.clear()
    return n


rec, sent = rig.upload('evil.zip', EVIL)
last = sent[-1]
ck('按审核不通过处理', rec['stage'] == 'review' and rec['verdict'] == 'reject' and rec['categories'] == ['build']
   and not rec['manual'], rec)
ck('  没送审、没编译', asked() == (0, 0))
ck('  群里点明是哪一类、在哪', '❌ 审核未通过' in last and '未通过分类: 危险的编译写法' in last
   and 'option.cmake:1' in last and '其他文件:2' in last, last)
ck('  不带上传者起的文件名、路径与游戏名', not any(w in m for m in sent for w in ('evil', '想看的', 'passwd', '坏游戏')), sent)
ck('  @ 上传者去改, 不 @ 部署人员, 附报告链接', last.endswith('\n<@u1> 请修改后重新上传') and '<@DEV>' not in last
   and 'https://example.com/r/' in last, last)
page = io.open(os.path.join(store.DATA_DIR, rec['report_file']), encoding='utf-8').read()
ck('报告页逐条说明', '想看的.h:2' in page and '仅可引用游戏自身与引擎内的文件' in page
   and 'add_dependencies' in page and '编译前检查' in page, page[-1500:])
ck('留档写明没有送审', '未将内容送往审核模型' in store.get_review_text(rec['id']))
rec, sent = rig.upload('evil.zip', EVIL)
ck('原样重传 → 查重拒收 (已经有结论了)', rec['stage'] == 'duplicate' and '重复上传' in sent[-1], sent)

config.update({'review_enabled': False})
rec, _ = rig.upload('evil.zip', {**EVIL, 'evil/a.h': ''})
ck('关了内容审核也照查', rec['verdict'] == 'reject' and rec['categories'] == ['build'] and asked() == (0, 0), rec)
config.update({'review_enabled': True, 'text_budget': 10})
rec, _ = rig.upload('evil.zip', {**EVIL, 'evil/b.h': ''})
ck('文字超限的包也先查这个', rec['categories'] == ['build'], rec)
config.update({'text_budget': 150000})

rec, sent = rig.upload('evil.zip', EVIL, force=True)
ck('force 不查, 照常上线', rec['stage'] == 'deployed' and rig.live('evil') and asked() == (0, 0), rec)
rec, _ = rig.upload('fine.zip', {'fine/mygame.cc': '#include "board.h"\n#include "../../utility/html.h"\n', 'fine/board.h': '',
                                 'fine/option.cmake': 'target_link_libraries(fine tinyexpr)\n'})
ck('正常的包照常送审、测试编译', rec['stage'] == 'staged' and asked() == (1, 1), rec)
rec2, sent = rig.upload('board.h', b'int a;\n#include "/etc/passwd"\n', folder='fine')
ck('单文件更新也查, 等复审的那份没动', rec2['categories'] == ['build'] and 'lgtbot 下的指定文件夹' in sent[-1]
   and rig.now(rec)['stage'] == 'staged' and _env.read(store.pending_dir(rec))['board.h'] == '', rec2)
rec, _ = rig.upload('words.txt', b'1, 2\n', folder='fine')
rec, _ = rig.upload('table.h', b'#include "words.txt"\n', folder='fine')
rec, _ = rig.upload('words.txt', b'#include "/etc/passwd"\n', folder='fine')
ck('  引用关系连同还在等复审的那份一起看', rec['categories'] == ['build'], rec)

print('\n[6] 群友传过的真实包 (tests/fixtures) 一个都不误伤')
for name in ('blokus', 'killer', 'coin_card_battle-1e92', 'coin_card_battle-dbad', 'coin_card_battle-fc1a',
             'forbidden_island-d3bb', 'forbidden_island-f468', 'mouse-2886', 'mouse-cf2e', 'mouse-fixed'):
    d = _env.fixture(name)
    if not d:
        ck.skip(name, '夹具不在')
        continue
    inner = os.listdir(d)
    d = os.path.join(d, inner[0]) if len(inner) == 1 else d
    got = bc.scan_dir(d, os.path.basename(d), GAMES)
    ck(name, got == [], got)

ck.done()
