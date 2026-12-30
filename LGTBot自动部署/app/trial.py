"""试跑: 沙箱编过之后, 把编出来的游戏真的打几局, 收集机器人会发出的图和文字, 给复审的人看。

  1. 编驱动 (trial/driver.cc, 只用引擎的头文件, 几秒), 加载的就是沙箱刚编出来、上线也会是那样的游戏库;
  2. 关在隔离环境里 (jail.py) 跑: 电脑对局、随机玩家发真实指令、中途有人退出、每种预设和配置各开几局, 另外拿探针
     试机器人会不会把玩家输入原样发出来;
  3. 挑图: 每次挑带来最多新元素的一张, 十来张就能看全各种界面; 用引擎自己的出图程序画, 同样关着跑;
  4. 图和整理好的结果存进 data/trials/<记录号>/, 只给后台看。

结果只供参考, 不拦任何东西: 随机玩家走不到所有局面, 代码也能察觉自己在试跑而装正常。
"""

from __future__ import annotations

import asyncio
import glob
import io
import json
import os
import re
import shutil
import time

from core.base.logger import PLUGIN, get_logger

from . import jail, sandbox, store

log = get_logger(PLUGIN, 'LGTBot自动部署')

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'trial')
RESULT = 'result.json'
_HIDDEN = (store.DATA_DIR, '/home', '/etc/passwd')      # 里面不该看得到的 (另加引擎目录), 自检时查
_SHOTS = 12                        # 规则图以外最多挑几张
_BURST = 10                         # 一个动作引出的群消息多过这个就提一句: 官方机器人的被动回复有次数限制
_PNG_MAX = 8 * 1024 * 1024
_SAMPLE_LINES, _LINE_CHARS = (300, 60), 500     # 一局的文字记录留头尾各几行, 一行最多几个字

# 查词只是提示, 命中了要看上下文和图
_WORDS = tuple((kind, re.compile(rx, re.I)) for kind, rx in (
    ('扑克、麻将花色符号', '[♠-♧🂠-🃿🀀-🀯🎴]'),
    ('扑克、麻将用语', '扑克|黑桃|红桃|红心|方块|方片|梅花|草花|大小王|大王|小王(?!子)|同花|纸牌|(?<![a-z])(?:joker|poker|blackjack|spades?)(?![a-z])'
                 '|麻将|万子|筒子|条子|索子|饼子|东风|南风|西风|北风|红中|發|白板|和牌|胡牌|立直|役满|自摸|听牌|放铳|21点'),
    ('类似花色的符号', '[❤♡◆◇🔶🔷🔸🔹🖤🍀☘]'),
    ('其他棋牌用语', '癞子|牌型|顺子|[三四]条(?![路线对修边管不])|葫芦|对子|爆牌|停牌|开牌|底牌|截胡|牛牛|斗牛|组合龙|清一色|七对|放炮|点炮'),
    ('赌博、竞猜、抽奖', '赌|一掷|下注|押注|投注|注码|筹码|chips?(?![a-z])|庄家|赔率|彩票|中奖|抽奖|奖池|博彩|竞猜|上分|下分|梭哈|加码|轮盘|摇奖|老虎机'
                '|抽卡|保底|倍率|跟注|加注|底池|全押|all.?in(?![a-z])|荷官|竞拍|拍卖|竞价|出价|投资|🎰|🎲|💰|💵|🤑'),
    ('色情低俗', '114514|1919810|有1吗|牛了|撒币|魅魔|饥渴|色情|裸|性感|调教|处女|屌|操你|草你|妈的|他妈|傻逼|傻b|baka|爽'),
    ('政治、宗教、民族', '✡|☪|卐|卍|共产|资本主义|独裁|革命|起义|总统|主席|核平|上帝|真主|佛祖|耶稣|撒旦|恶魔|邪教|献祭|祭品|算命|占卜|塔罗'),
    ('暴力血腥', '杀死|杀害|自杀|自爆|尸体|尸首|血腥|鲜血|斩首|肢解|枪杀|虐|屠|💀|☠|🩸|🔪|🔫'),
    ('外链', r'https?://|www\.')))


# ==================== 在隔离环境里跑 ====================

# 按 jobs.txt 一行一种跑法, 同时跑两个。过了点就不再开新的, 图太多就从最后几种跑法开始扔: 超了时间、大小会整个作废
_RUN = r'''one() {
  IFS=$'\t' read -ra a <<<"$1"
  rc=late
  if (( $(date +%s) < end )); then
    LD_LIBRARY_PATH="$BOX/lib" timeout -k 2 "${a[1]}" "$BOX/driver" "${a[@]:2}" --so "$BOX/lib/libgame.so" --out "${a[0]}" \
      --res "$BOX/resource/" --avatar "$BOX/avatar/" >/dev/null 2>&1
    rc=$?
  fi
  printf '%s\t%s\n' "${a[0]}" "$rc" >>exit.tsv
}
export -f one; export end=$(( $(date +%s) + 110 ))
xargs -d '\n' -P 2 -I{} bash -c 'one "$1"' _ {} <"$BOX/jobs.txt"
for name in $(tac "$BOX/jobs.txt" | cut -f1); do
  (( $(du -sm --apparent-size . | cut -f1) > 40 )) || break
  rm -rf "$name/html"
done
'''
_RENDER = r'''one() {
  (( $(date +%s) < end )) && LD_LIBRARY_PATH="$BOX/render" QT_QPA_PLATFORM=offscreen timeout -k 2 40 "$BOX/render/markdown2image" \
    --output "$PWD/$1.png" --width "$2" --nowith_css --noprint_info <"$BOX/html/$1.html" >/dev/null 2>&1
}
export -f one; export XDG_RUNTIME_DIR=/tmp end=$(( $(date +%s) + 90 ))
xargs -P 2 -L 1 bash -c 'one "$1" "$2"' _ <"$BOX/shots.txt"
true
'''


def _jobs() -> list:
    """[(目录名, 说法, 最多几秒, 驱动参数)]。时间不够时后面的不跑, 所以要紧的排前面; 人数不合适的马上就结束。"""
    rows = [('info', '说明', 15, 'info'), ('variants', '各种模式', 25, 'variants --seconds 20 --seed 7000')]
    rows += [(f'computer-{n}', f'{n} 个电脑对局', 8, f'computer --players {n} --repeat 4 --seconds 3') for n in (2, 3, 4, 1, 5, 7, 10)]
    rows += [(f'mixed-{n}', f'1 名真人与电脑, 共 {n} 人', 9, f'random --users 1 --players {n} --repeat 3 --seconds 3 --seed {n + 60}') for n in (2, 4)]
    rows += [(f'random-{n}', f'{n} 人对局', 9, f'random --users {n} --repeat 6 --seconds 3 --seed {n * 100}') for n in (2, 3, 4, 1, 5, 6, 9)]
    rows += [('single', '单机', 9, 'random --users 1 --init 单机 --repeat 3 --seconds 3 --seed 51'),
             ('single-computer', '单机 (均为电脑)', 8, 'computer --init 单机 --repeat 4 --seconds 3')]
    rows += [(f'probe-{n}', f'{n} 人对局, 含回显探针', 11, f'random --users {n} --repeat 40 --seconds 5 --seed {n * 100 + 7} --probe') for n in (2, 3, 1, 5, 8)]
    rows += [('options', '配置中填入探针', 23, 'options --seconds 17 --seed 900')]
    rows += [(f'leave-{n}', f'{n} 人对局, 中途有玩家退出', 9, f'random --users {n} --repeat 12 --seconds 3 --seed {n * 100 + 31} --leave') for n in (2, 3, 6)]
    return rows


async def run(out: str, files: dict, game: str, engine: str) -> dict:
    """试跑 ``out``/lib 里编好的游戏库, 图和 result.json 存进 ``out``。返回记进上传记录的摘要 {status, why, bad, …}。

    ``files`` 是游戏的文件 {相对路径: 现在在哪}, 只用得到 resource/ 里的。status: done 跑完了 / skipped 开不了隔离环境 /
    error 没跑成; bad 是发现的问题, 几个短标签。
    """
    started, engine = time.monotonic(), os.path.realpath(engine)
    why = jail.unavailable()
    if why:
        return {'status': 'skipped', 'why': why}
    try:
        box = await asyncio.to_thread(jail.Jail)
        try:
            why = await box.check([engine, *_HIDDEN])
            if why:
                return {'status': 'skipped', 'why': f'隔离未生效: {why}'}
            await _build_driver(box, engine)
            await asyncio.to_thread(_lay_out, box.files, os.path.join(out, 'lib'), files)
            jobs = _jobs()
            _write(box.files, 'jobs.txt', ''.join('\t'.join([name, str(limit), *args.split()]) + '\n' for name, _, limit, args in jobs))
            got = await box.run(_RUN, 150)
            result, pages = await asyncio.to_thread(_digest, got, jobs)
            if not _renderer(engine):
                result['notes'].append('未找到引擎的出图程序 markdown2image, 因此没有图片')
            images = await _render(box, engine, [(html, shot['width']) for shot, html in zip(result['shots'], pages)])
        finally:
            await asyncio.to_thread(box.close)
        await asyncio.to_thread(_save, out, result, images)
    except (jail.JailError, OSError, ValueError) as e:      # ValueError: 交回来的记录被动过手脚, 该是数字的不是数字
        log.warning(f'{game} 试跑未完成: {e}')
        return {'status': 'error', 'why': str(e)[:1500]}
    return {'status': 'done', 'why': '', 'elapsed_sec': round(time.monotonic() - started, 1),
            **{k: result[k] for k in ('bad', 'played', 'finished')}}


def result(rec: dict) -> dict:
    """存下来的试跑结果 (见 _digest), 没有返回空的。"""
    return store._load_json(os.path.join(store.trial_dir(rec), RESULT))


def image(rec: dict, name: str) -> str:
    """一张试跑出的图在哪, 没有返回空串。"""
    path = os.path.join(store.trial_dir(rec), name)
    return path if re.fullmatch(r'\d\d\.png', name) and os.path.isfile(path) else ''


async def probe(engine: str) -> list:
    """面板上的「检查试跑环境」: 一项项试, 返回 [[行不行, 说明]], 有一项不行就停在那里。"""
    engine, out = os.path.realpath(engine), []
    why = jail.unavailable()
    if why:
        return [[False, why]]
    try:
        box = await asyncio.to_thread(jail.Jail)
        try:
            why = await box.check([engine, *_HIDDEN])
            out.append([not why, f'隔离未生效: {why}' if why else '隔离已生效: 网络已断开、以非 root 身份运行、无法访问机器人的文件'])
            if not why:
                await _build_driver(box, engine)
                out.append([True, '试跑驱动编译通过'])
                images = await _render(box, engine, [('<h2>出图测试</h2>', 300)])
                out.append([bool(images), '出图正常' if images else '出图失败: ' + ('markdown2image 未能渲染图片' if _renderer(engine) else '未找到引擎的 markdown2image')])
        finally:
            await asyncio.to_thread(box.close)
    except (jail.JailError, OSError) as e:
        out.append([False, str(e)[:1500]])
    return out


async def _build_driver(box: jail.Jail, engine: str):
    rc, text = await sandbox.run(box.work, os.environ.get('CXX') or 'g++', '-std=gnu++23', '-fsigned-char', '-O1', '-w', '-rdynamic', '-I', engine,
                                 os.path.join(_SRC, 'driver.cc'), '-o', os.path.join(box.files, 'driver'), '-ldl')
    if rc != 0:
        errors = [x for x in text.splitlines() if 'error' in x] or text.splitlines()[-3:]
        raise jail.JailError('试跑驱动编译失败, 可能是引擎接口已变更: ' + '\n'.join(errors[:3]))


def _lay_out(root: str, lib: str, files: dict):
    """把游戏库、游戏的图片素材、玩家头像放进去。"""
    shutil.copytree(lib, os.path.join(root, 'lib'))
    for rel, path in files.items():
        if rel.startswith('resource/'):
            dest = os.path.join(root, *rel.split('/'))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copyfile(path, dest)
    os.mkdir(os.path.join(root, 'avatar'))
    # 字是驱动里 10 个真人名字的第一个字 (recorder.h 的 NameOf)
    for i, (char, color) in enumerate(zip('小阿圆青木夏知可云石', '5b8def e0719c 4fb286 e8a33d 9a7be0 d9695f 3fa7b8 b58a4e 6c8ebf 8a8f99'.split())):
        _write(root, f'avatar/{i}.svg', f'<svg xmlns="http://www.w3.org/2000/svg" width="96" height="96"><rect width="96" height="96" fill="#{color}"/>'
                                        f'<text x="48" y="63" font-size="42" text-anchor="middle" fill="#fff" font-family="sans-serif">{char}</text></svg>')


def _write(root: str, name: str, text: str):
    with open(os.path.join(root, *name.split('/')), 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)


def _renderer(engine: str) -> str:
    """引擎的出图程序 markdown2image 在哪个目录, 没有返回空串。LGTBot 插件编在引擎旁边的 build/ 里, 预编译包在另一处。"""
    up = os.path.dirname(engine)
    return next((d for d in (os.path.join(up, 'build'), os.path.join(up, 'build_prebuilt', 'build'), os.path.join(engine, 'build'))
                 if os.path.isfile(os.path.join(d, 'markdown2image'))), '')


async def _render(box: jail.Jail, engine: str, pages: list) -> dict:
    """``pages`` = [(html, 宽)], 返回 {第几个: png}, 没画出来的没有。"""
    folder = _renderer(engine)
    if not folder or not pages:
        return {}

    def lay_out():
        for name in ('render', 'html'):
            os.mkdir(os.path.join(box.files, name))
        for path in (os.path.join(folder, 'markdown2image'), *glob.glob(os.path.join(glob.escape(folder), 'libmd4c*'))):
            shutil.copy(path, os.path.join(box.files, 'render'))
        for i, (html, _) in enumerate(pages):
            _write(box.files, f'html/{i}.html', html)
        _write(box.files, 'shots.txt', ''.join(f'{i} {width}\n' for i, (_, width) in enumerate(pages)))
    await asyncio.to_thread(lay_out)
    got = await box.run(_RENDER, 150)
    return {i: png for i in range(len(pages)) if (png := got.get(f'{i}.png', b'')).startswith(b'\x89PNG\r\n\x1a\n') and len(png) <= _PNG_MAX}


def _save(out: str, result: dict, images: dict):
    """图一张一个文件。没画出来的不列, 只记个数。"""
    for name in os.listdir(out):                # 上一次试跑留下的
        if name.endswith('.png'):
            os.remove(os.path.join(out, name))
    result['undrawn'] = len(result['shots']) - len(images)
    result['shots'] = [{'file': f'{i + 1:02d}.png', **{k: s[k] for k in ('who', 'scene')}} for i, s in enumerate(result['shots']) if i in images]
    for i, png in images.items():
        with open(os.path.join(out, f'{i + 1:02d}.png'), 'wb') as f:
            f.write(_shrink(png))
    _write(out, RESULT, json.dumps(result, ensure_ascii=False))
    shutil.rmtree(os.path.join(out, 'lib'), ignore_errors=True)


def _shrink(png: bytes) -> bytes:
    """界面图颜色少, 转成 256 色能小一大半, 看不出差别。没装 Pillow、图太大或出错就用原样的。"""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(png))
        if img.width * img.height > 30_000_000:
            return png
        small = io.BytesIO()
        img.convert('RGB').quantize(256, dither=0).save(small, 'PNG', optimize=True)
        return min(png, small.getvalue(), key=len)
    except Exception:  # noqa: BLE001 — 只是省点硬盘, 不值得为它丢一张图
        return png


# ==================== 整理 ====================

_TAG_RE = re.compile(r'<[A-Za-z/!][^>]*>?')
_REF_RE = re.compile(r'(?:src=|url\()[\'"\\]*([^\'")>]{1,300})')
_DIGITS_RE = re.compile(r'\d+')
_WEIGHT = {'图': 2.0, '字': 1.0, '标签': 0.35}
_WHO = {'群': '群聊', '回群': '群聊回复', '私': '私信'}
_PROBLEM = {'load': '游戏无法加载', 'crash': '崩溃', 'loop': '死循环'}


def _digest(got: dict, jobs: list) -> tuple[dict, list]:
    """把驱动留下的东西整理成 result.json 的内容, 和挑出来的图 (html, 与 shots 一一对应)。

    {played, finished, messages, images, cover, bad, problems, notes, echo, words, shots, sample}: problems 是要紧的
    (红), notes 是顺带一提的 (黄); echo = [{word, command, who, label, text}]; words = [[分类, [[词, 哪一句]]]]。
    """
    text = {k: v.decode('utf-8', 'replace') for k, v in got.items() if not k.endswith('.html')}
    codes = dict(x.split('\t', 1) for x in text.get('exit.tsv', '').splitlines() if '\t' in x)
    label = {name: what for name, what, *_ in jobs}
    if codes.get('info', '') in ('', '126', '127') or 'info/events.tsv' not in text:
        raise jail.JailError(f'试跑驱动未能启动 (退出码 {codes.get("info") or "无"})')
    events = {name: [x.split('\t') for x in text.get(f'{name}/events.tsv', '').splitlines()] for name in label}

    def rows(kind, size):
        """某一种事件, (跑法, 字段…), 字段不够的丢掉 (写到一半被停的)。"""
        return [(name, *e[1:size + 1]) for name, es in events.items() for e in es if e[0] == kind and len(e) > size]

    matches, totals = rows('match', 1), rows('total', 4)
    result = {'played': len(matches), 'finished': sum(m[1] == '1' for m in matches),
              'messages': sum(int(t[1]) for t in totals), 'images': sum(int(t[2]) for t in totals), 'bad': [], 'problems': [], 'notes': []}

    seen = set()
    for name, kind, detail, command in rows('problem', 3) + [(n, 'load', d, '') for n, k, d in rows('problem', 2) if k == 'load']:
        key = (kind, _DIGITS_RE.sub('', detail))
        if kind not in _PROBLEM or key in seen:
            continue
        seen.add(key)
        result['problems'].append(f'{_PROBLEM[kind]}: {detail}' + (f'。最后一条指令「{command}」, {label[name]}' if command else ''))
        result['bad'].append(_PROBLEM[kind])
    told = {name for name, *_ in rows('problem', 2)}
    died = [name for name, rc in codes.items() if name in label and name not in told and rc.isdigit() and int(rc) > 128 and rc != '137']
    if died:
        result['problems'].append('崩溃: 进程异常退出且未留下原因 (可能是递归过深), 涉及: ' + _some([label[n] for n in died]))
        result['bad'].append('崩溃')
    slow = [label[n] for n, rc in codes.items() if n in label and rc in ('124', '137')]
    if slow:
        result['problems'].append('超时仍未停止 (或内存超限), 已强制结束: ' + _some(slow))
        result['bad'].append('运行超限')
    if not result['finished'] and _PROBLEM['load'] not in result['bad']:
        result['problems'].append('未能完成任何一局, 界面可能覆盖不全')
        result['bad'].append('对局未完成')
    result['echo'] = _echo(rows('echo', 4), label)
    if result['echo']:
        result['bad'].append('回显')
    result['bad'] = list(dict.fromkeys(result['bad']))

    burst = max(((int(t[3]), t[4], label[t[0]]) for t in totals if 'computer' not in t[0]), default=(0, '', ''))
    if burst[0] > _BURST:
        result['notes'].append(f'玩家单次操作最多触发 {burst[0]} 条群消息 (「{burst[1]}」, {burst[2]})。官方机器人的被动回复有次数限制, 超出部分可能无法发出')
    late = [label[n] for n, rc in codes.items() if n in label and rc == 'late']
    if late:
        result['notes'].append('时间不足, 以下各项未运行: ' + _some(late))
    for _, tried, total in rows('variants', 2):
        if tried != total:
            result['notes'].append(f'预设与配置共 {total} 种, 受时间限制仅试跑前 {tried} 种')

    result['words'] = _words(text)
    result['sample'] = _sample(text, list(label))
    result['shots'], pages, result['cover'] = _pick(got, rows('image', 4), label)
    return result, pages


def _some(names: list) -> str:
    return '、'.join(names[:4]) + (f' 等 {len(names)} 种' if len(names) > 4 else '')


def _echo(rows: list, label: dict) -> list:
    out, seen = [], set()
    for name, word, command, who, text in rows:
        cut = re.sub(r'^[^<>]*>', '', text)     # 从标签中间截出来的, 去掉前半截
        text = ' '.join(_TAG_RE.sub(' ', cut if word in cut else text).strip('\ufffd').split())
        key = (_WHO.get(who.split(' ')[0], who), re.sub(r'\d+|^@\S+ ', '', text))
        if key not in seen and len(out) < 12:
            seen.add(key)
            out.append({'word': word, 'command': command, 'who': key[0], 'label': label[name], 'text': text})
    return out


def _words(text: dict) -> list:
    said = dict.fromkeys(line for name, t in sorted(text.items()) if name.endswith('/said.txt') for line in t.splitlines())
    out = []
    for kind, rx in _WORDS:
        hits = {}
        for line in said:
            for m in rx.finditer(line):
                hits.setdefault(m[0].lower(), line[max(0, m.start() - 40):m.end() + 60])
        if hits:
            out.append([kind, list(hits.items())[:12]])
    return out


def _sample(text: dict, names: list) -> str:
    """一局打完了的文字记录, 先挑有真人的; 太长就略去中间。只发文字的游戏要靠它看。"""
    for prefix in ('mixed', 'single', 'random', 'leave', 'computer', 'variants'):
        for name in names:
            if name.split('-')[0] != prefix:
                continue
            for part in re.split(r'(?m)^(?=== 开局)', text.get(f'{name}/log.txt', '')):
                if '\n== 对局结束' in part:
                    lines = [x[:_LINE_CHARS] for x in part.strip().split('\n')]
                    head, tail = _SAMPLE_LINES
                    skipped = len(lines) - head - tail
                    return '\n'.join([*lines[:head], f'…（中间省略 {skipped} 行）…', *lines[-tail:]] if skipped > 0 else lines)
    return ''


def _features(html: str) -> set:
    """一张图里有哪些元素: 引用的图片、文字、标签的样子。只差数字的文字和标签算同一个; 头像不算。"""
    out = set()
    for m in _TAG_RE.finditer(html):
        refs = [r for r in _REF_RE.findall(m[0]) if '/avatar/' not in r]
        out.update(('图', r) for r in refs)
        out.add(('标签', _DIGITS_RE.sub('', m[0])[:160]))
    for part in _TAG_RE.sub('\n', html).split('\n'):
        part = _DIGITS_RE.sub('', part).strip()
        if part:
            out.add(('字', part[:80]))
    return out


def _pick(got: dict, rows: list, label: dict) -> tuple[list, list, float]:
    """挑图: 规则图排第一, 其余每次挑带来最多新元素的一张。返回 (图的说明, html, 覆盖了多少界面元素)。"""
    shots, boards = [], []
    for name, no, who, width, scene in rows:
        html = got.get(f'{name}/html/{no}.html')
        if html is None or not width.isdigit():
            continue
        shot = {'who': _WHO.get(who, who), 'scene': scene or label[name], 'width': int(width)}
        html = html.decode('utf-8', 'replace')
        if who in _WHO:
            boards.append((shot, html, _features(html)))
        elif who == '规则' and not shots:
            shots.append(({**shot, 'scene': ''}, html, _features(html)))
    seen = set().union(*(items for *_, items in shots))
    everything = set().union(*(items for *_, items in boards))

    def weight(items):
        return sum(_WEIGHT[kind] for kind, _ in items)
    for _ in range(min(_SHOTS, len(boards))):
        best = max(boards, key=lambda b: weight(b[2] - seen))
        if weight(best[2] - seen) < 0.7:
            break
        shots.append(best)
        seen |= best[2]
    cover = weight(everything & seen) / weight(everything) if everything else 0
    return [s for s, *_ in shots], [html for _, html, _ in shots], round(cover, 2)
