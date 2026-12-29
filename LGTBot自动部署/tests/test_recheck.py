# -*- coding: utf-8 -*-
"""人工复审的材料 (2.0.0) —— app/recheck.py 与面板取材料的接口。

要守住的:
1. 会发给玩家的字一个都不能漏: 拼接的、原始字符串里的、拿转义写的、交给宏变成字符串的、不是 UTF-8 的;
   注释、样式、文件名不列, 行号对得上;
2. 敏感代码认得出来, 注释和字符串里的不算;
3. 更新只列改动的部分, 只改了换行符的不算改动; 初审没送给 AI 的文字文件要标出来;
4. 接口只给暂存区里这一份的内容, 不能拿它读别的文件。
"""
import json
import types

import _env

rig = _env.Rig()
store, pending = rig.store, rig.pending
recheck, webapi = _env.boot('recheck', 'webapi')
ck = _env.Checker()
TARGET = rig.config.upload_target()


def words(code):
    """一段 C++ 里挑出来的 [[行号, 文字]]。"""
    return recheck._Code(code).texts()


def risky(code):
    return recheck._Code(code).risky()


print('\n[1] 玩家看得到的文字')
for why, code, want in (
        ('普通字符串', 'reply() << "你好";', [[1, '你好']]),
        ('一行里几段并在一起', 'x = "第" << n << "局";', [[1, '第 ｜ 局']]),
        ('挨着的两段', 'x = "上半" "下半";', [[1, '上半 ｜ 下半']]),
        ('带转义引号', r'x = "他说\"好\"";', [[1, '他说"好"']]),
        ('\\n 不会把行号带偏', 'x = "一\\n二";\ny = "三";', [[1, '一 二'], [2, '三']]),
        ('原始字符串, 每行报各自的行号', 'x = R"(第一行\n第二行 "引号" )\' 还没完\n)";\ny = "后面";', [[1, '第一行'], [2, '第二行 "引号" )\' 还没完'], [4, '后面']]),
        ('  带分隔标记的', 'x = R"md(有 )" 也不算完)md";', [[1, '有 )" 也不算完']]),
        ('  带前缀的', 'x = u8R"(前缀)"; y = L"宽"; z = u8"八";', [[1, '前缀 ｜ 宽 ｜ 八']]),
        ('拿 \\u 写的', r'x = "\u4f60\u597d";', [[1, '你好']]),
        ('拿 \\x 写的', r'x = "\xe4\xbd\xa0";', [[1, '你']]),
        ('拿八进制写的', r'x = "\344\275\240";', [[1, '你']]),
        ('交给宏变成字符串的', '#define S(x) #x\nx = S(藏起来的字);', [[2, '藏起来的字']]),
        ('配置项的变量名 (引擎会显示给玩家)', 'EXTEND_OPTION("说明", 时限, (Arith(1)), 5)', [[1, '说明 ｜ 时限']]),
        ('去掉网页标签, 留下里面的字', 'x = "<td style=\\"color:red\\">红方</td>";', [[1, '红方']]),
        ('认不出的尖括号不当标签', 'x = "<红方>";', [[1, '<红方>']]),
        ('网址与号码', 'a = "https://example.com/x";\nb = "加 1234567";\nc = "123456789";', [[1, 'https://example.com/x'], [2, '加 1234567'], [3, '123456789']]),
        ('整句英文', 'x = "Player A wins!"; y = "BLACKJACK";', [[1, 'Player A wins! ｜ BLACKJACK']]),
        ('同样的字只列第一次', 'a = "等待";\nb = "等待";', [[1, '等待']]),
        ('表情符号', 'x = "🎲";', [[1, '🎲']]),
        ('反斜杠续行', 'x = "上\\\n下";\ny = "后";', [[1, '上下'], [3, '后']])):
    got = words(code)
    ck(why, got == want, got)
for why, code in (('注释', '// "注释里的"\n/* "也是\n注释" */ int a;'), ('样式、文件名、变量名', 'a = "color: #FFFFFF; width"; b = "icon.png"; c = "player_1";'),
                  ('#include 的文件名', '#include "中文名.h"\n#  include "x.h"'), ('颜色与 svg 的固定网址', 'a = "#123456"; b = "http://www.w3.org/2000/svg";'),
                  ('空字符串与字符', "a = \"\"; b = 'x'; c = '\\'';")):
    ck(f'{why} → 不列', words(code) == [], words(code))
ck("字符 '\"' 不会让后面的错位", words("c = '\"'; x = \"看得见\"; // \"看不见\"") == [[1, '看得见']], words("c = '\"'; x = \"看得见\"; // \"看不见\""))
ck("数字分隔符 1'000 也不会", words("f(1'000'000, \"看得见\", 2'5);") == [[1, '看得见']])
ck('注释没收尾 → 后面的都算注释, 不出错', words('/* "看不见"') == [])

print('\n[2] 敏感代码')
for what, code in (('执行程序', 'system("id");'), ('执行程序', 'auto f = popen(cmd, "r");'), ('执行程序', 'execvp(a, b);'),
                   ('联网', 'int s = socket(AF_INET, 1, 0);'), ('读写文件', 'std::ofstream out("x");'), ('读写文件', 'fopen("a", "r");'),
                   ('读写文件', 'std::filesystem::path p;'), ('读写文件', 'remove("a.txt");'), ('进程与系统', 'std::abort();'),
                   ('进程与系统', 'exit(1);'), ('进程与系统', 'getenv("HOME");'), ('等待与线程', 'std::this_thread::sleep_for(1s);'),
                   ('等待与线程', 'std::thread t(f);'), ('直接改内存', 'reinterpret_cast<int*>(p);'), ('拼出来的名字', '#define J(a, b) a##b'),
                   ('玩家能填任意文字', 'MakeStageCommand(*this, "x", &F, AnyArg("a"))'), ('少见的头文件', '#include <unistd.h>'),
                   ('少见的头文件', '#include <sys/socket.h>')):
    got = risky('int a;\n' + code)
    ck(f'{code[:40]} → {what}', (2, what) in got, got)
for code in ('// system("id")', 'x = "system(1)";', 'v.erase(std::remove(v.begin(), v.end(), 0), v.end());', 'stage.exit(1);', 'Kill(target);',
             'board.remove(pos);', '#include <vector>', '#include "view.h"', '#include <bits/stdc++.h>', 'int system_id = 1;', 'game.open(x);',
             '#include <nlohmann/json.hpp>'):
    ck(f'{code[:44]} → 不算', risky(code) == [], risky(code))


def pack(name, files):
    return {f'{name}/{k}': v for k, v in files.items()}


def look(rec):
    return recheck.material(rig.now(rec), TARGET)


def state(m):
    return {f['path']: f['state'] for f in m['files']}


def said(m, path):
    return next((t['rows'] for t in m['texts'] if t['path'] == path), None)


print('\n[3] 新游戏: 全部都列')
NEW = {'mygame.cc': '#include "a.h"\n#include "data.dat"\n.name_ = "新的",\nauto f = "words.txt";\n', 'a.h': 'x = "头文件里的";\n', 'rule.md': '# 规则\n\n第一条\n',
       'icon.png': b'\x89PNG\0', 'data.dat': 'y = "藏在 dat 里";\nsystem("x");\n', 'words.txt': '苹果\n梨\n', '说明.md': '开发笔记\n', 'big.svg': '<svg>图里的字</svg>\n',
       'unittest.cc': 'x = "测试里的";\n', 'option.cmake': '# 注释\n', 'a.bin': b'\0\1\2'}
rig.tests[:] = [{**rig.TEST_OK, 'used': ['mygame.cc', 'a.h', 'data.dat']}]
rec, _ = rig.upload('fresh.zip', pack('fresh', NEW))
m = look(rec)
ck('每个文件都在, 标成新增', state(m) == {k: 'added' for k in NEW} and not m['update'], state(m))
ck('规则排最前, 然后是 mygame.cc', [t['path'] for t in m['texts']][:2] == ['rule.md', 'mygame.cc'], [t['path'] for t in m['texts']])
ck('  规则按行列, 空行不列', said(m, 'rule.md') == [[1, '# 规则'], [3, '第一条']], said(m, 'rule.md'))
ck('  被代码引用的, 叫什么扩展名都当代码看', said(m, 'data.dat') == [[1, '藏在 dat 里']]
   and {'path': 'data.dat', 'line': 2, 'what': '执行程序', 'code': 'system("x");'} in m['risky'], m['risky'])
ck('  测试与 option.cmake 不发给玩家, 不列', said(m, 'unittest.cc') is None and said(m, 'option.cmake') is None)
flag = {f['path']: (f['unused'], f['unsent'], f['kind']) for f in m['files']}
ck('没用上的标出来: 编译没读、代码里也没提到名字', [k for k, v in flag.items() if v[0]] == ['a.bin', 'big.svg', '说明.md'], flag)
ck('初审没送给 AI 的文字标出来', [k for k, v in flag.items() if v[1]] == ['big.svg', 'data.dat'], flag)
ck('图片、文字、别的分得清', flag['icon.png'][2] == 'image' and flag['a.bin'][2] == 'binary' and flag['big.svg'][2] == 'text')
ck('  svg 里的字也列', said(m, 'big.svg') == [[1, '<svg>图里的字</svg>']], said(m, 'big.svg'))
rig.tests[:] = [{**rig.TEST_OK, 'status': 'error', 'used': []}]
rec2, _ = rig.upload('fresh2.zip', pack('fresh2', NEW))
ck('沙箱没编译成 → 不知道用没用上, 就不标', not any(f['unused'] for f in look(rec2)['files']))

print('\n[4] 更新: 只列改动的')
OLD = {'mygame.cc': 'a = "老的";\nb = "不变";\nremove("老的");\n', 'rule.md': '一\n二\n三\n', 'same.h': 'x = "没动";\n', 'crlf.h': 'x = "只换了换行符";\n',
       'icon.png': b'\x89PNG\0old', 'same.png': b'\x89PNG\0', 'gone.h': 'x = 1;\n', 'gone.png': b'\x89PNG'}
rig.put_live('upd', OLD)
CHANGED = {**OLD, 'mygame.cc': 'a = "新的";\nb = "不变";\nremove("老的");\nsystem("新加的");\n', 'rule.md': '一\n二改\n三\n', 'crlf.h': 'x = "只换了换行符";\r\n',
           'icon.png': b'\x89PNG\0new', 'plus.h': 'y = "加的";\n'}
del CHANGED['gone.h'], CHANGED['gone.png']
rec, _ = rig.upload('upd.zip', pack('upd', CHANGED))
m = look(rec)
ck('没改的不列, 只换了换行符的也不算', state(m) == {'rule.md': 'changed', 'mygame.cc': 'changed', 'plus.h': 'added', 'icon.png': 'changed',
                                                'gone.h': 'removed', 'gone.png': 'removed'} and m['update'], state(m))
ck('文字只列改动的行', said(m, 'mygame.cc') == [[1, '新的'], [4, '新加的']] and said(m, 'rule.md') == [[2, '二改']], m['texts'])
ck('敏感代码也只列改动的行', [(k['line'], k['what']) for k in m['risky']] == [(4, '执行程序')], m['risky'])
rec, _ = rig.upload('rule.md', '一\n二\n三\n四\n'.encode(), folder='upd')
m = look(rec)
ck('并进整包的单文件 → 按合起来的样子对比', state(m)['mygame.cc'] == 'changed' and said(m, 'rule.md') == [[4, '四']], state(m))
rig.put_live('one', {'mygame.cc': 'a = "老的";\n', 'rule.md': 'x\n', 'icon.png': b'1'})
rec, _ = rig.upload('rule.md', '改了\n'.encode(), folder='one')
ck('单文件更新 → 只有这个文件', state(look(rec)) == {'rule.md': 'changed'})
rig.put_live('gbk', {'mygame.cc': 'x\n', 'rule.md': 'x\n'})
rec, _ = rig.upload('rule.md', '别的编码写的\n'.encode('gbk'), folder='gbk')
ck('不是 UTF-8 的也读得出来', said(look(rec), 'rule.md') == [[1, '别的编码写的']], look(rec)['texts'])
rec, _ = rig.upload('words.txt', '\n'.join(f'词{i}' for i in range(1000)).encode(), folder='gbk')
t = next(t for t in look(rec)['texts'] if t['path'] == 'words.txt')
ck('太多了只列前面的, 说还有几行', len(t['rows']) == recheck._MAX_ROWS and t['more'] == 1000 - recheck._MAX_ROWS, t['more'])
ECHO = ('AtomReqErrCode Say_(const uint32_t pid, const bool is_public, MsgSenderBase& reply, const std::string& text) {\n'
        '    reply() << {};\n    return StageErrCode::OK;\n}}\nauto c = AnyArg("话");\n')
rig.put_live('echo', {'mygame.cc': ECHO.replace('{}', '"收到"').replace('}}', '}'), 'rule.md': 'x\n'})
rec, _ = rig.upload('mygame.cc', ECHO.replace('{}', 'text').replace('}}', '}').encode(), folder='echo')
got = [(k['line'], k['what']) for k in look(rec)['risky']]
ck('改出来的回显 → 点到那一行', (2, '可能把玩家输入发出去') in got and (5, '玩家能填任意文字') not in got, got)

print('\n[5] 改动对比')
rig.put_live('df', {'mygame.cc': ''.join(f'第{i}行\n' for i in range(1, 41)), 'rule.md': 'x\n', 'old.h': 'o\n'})
rec, _ = rig.upload('df.zip', pack('df', {'mygame.cc': ''.join(f'第{i}行\n' for i in range(1, 41) if i != 30).replace('第5行', '改了'), 'rule.md': 'x\n', 'new.h': 'n\n'}))
rows = recheck.diff(rig.now(rec), TARGET, 'mygame.cc')['rows']
marks = ''.join(r[0] for r in rows)
ck('改的、删的都在, 上下各带 3 行, 中间略过', marks == '…   -+   …   -   ', marks)
ck('  两边的行号都对', ['-', 5, None, '第5行'] in rows and ['+', None, 5, '改了'] in rows and ['-', 30, None, '第30行'] in rows
   and [' ', 31, 30, '第31行'] in rows, rows)
ck('新文件 → 全是加的', {r[0] for r in recheck.diff(rig.now(rec), TARGET, 'new.h')['rows']} == {'+'}, recheck.diff(rig.now(rec), TARGET, 'new.h'))
ck('删掉的文件 → 全是减的', {r[0] for r in recheck.diff(rig.now(rec), TARGET, 'old.h')['rows']} == {'-'}, recheck.diff(rig.now(rec), TARGET, 'old.h'))
ck('没有这个文件 → 空的', recheck.diff(rig.now(rec), TARGET, '../../config.yaml')['rows'] == [])

print('\n[6] 接口')


def call(fn, **query):
    async def go():
        got.append(await fn(types.SimpleNamespace(query=query)))
    got = []
    rig.run(go())
    return got[0]


def body(res):
    return json.loads(res.body)


rig.put_live('api', {'mygame.cc': 'v1', 'rule.md': 'x', 'icon.png': b'\x89PNG old'})
rec, _ = rig.upload('api.zip', pack('api', {'mygame.cc': 'v2', 'rule.md': 'x', 'icon.png': b'\x89PNG new'}))
got = body(call(webapi._get_pending_item, id=rec['id']))
ck('材料连同记录、初审留档一起给', got['success'] and got['record']['id'] == rec['id'] and '编译测试' in got['review_text'] and len(got['files']) == 2, got)
got = body(call(webapi._get_pending_diff, id=rec['id'], path='mygame.cc'))
ck('改动对比', got['success'] and [r[0] for r in got['rows']] == ['-', '+'], got)


def image(**query):
    res = call(webapi._get_pending_image, id=rec['id'], **query)
    path = getattr(res, '_path', None)
    return open(path, 'rb').read() if path else res.status


ck('图片: 新的和正式版里的都取得到', image(path='icon.png') == b'\x89PNG new' and image(path='icon.png', old='1') == b'\x89PNG old')
for path in ('mygame.cc', '../icon.png', '../../records.jsonl', '/etc/passwd', 'C:/x.png', ''):
    ck(f'  {path!r} → 不给', image(path=path) == 404)
rig.deny(rec)
ck('处理过了 → 说已经不在', '已经不在暂存区' in body(call(webapi._get_pending_item, id=rec['id']))['error']
   and '已经不在暂存区' in body(call(webapi._get_pending_diff, id=rec['id'], path='mygame.cc'))['error'] and image(path='icon.png') == 404)
ck('记录号不对 → 一样', not body(call(webapi._get_pending_item, id='nosuch'))['success'])

ck.done()
