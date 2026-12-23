"""@全体 的模板: 管理员在面板「@全体」页增删改, 上传者发 /announce 时从里面挑一个。

写法照主框架的 config/templates.yaml: 内容里用 {参数}; 按钮是 [[{text: "...", data: "..."}]],
外层每个 [] 一行, 里面每个 {} 一个按钮。与主框架有两点不同:
  · 认不出的 {参数} 保存时就报错 —— 主框架是原样留着, 可这里写错一个字就是全群看到;
  · 用到的参数没有内容时 (游戏没写简介之类), 那一行、那个按钮不出。

内容是管理员写的, 可以用 markdown; 填进去的参数来自 mygame.cc, 由 announce 转义好再传进来。
"""

from __future__ import annotations

import copy
import json
import re
from urllib.parse import quote

import yaml

from . import store

# (参数, 说明, 面板预览用的示例)
PARAMS = (
    ('game', '游戏名', '示例棋'),
    ('desc', '一句话简介', '在棋盘上轮流落子，先连通两侧的人获胜'),
    ('author', '开发者', '小明'),
    ('folder', '目录名', 'example_chess'),
    ('user_id', '预约人的 openid，写 <@{user_id}> 会 @ 到本人', 'OPENID'),
)
# 老游戏也有一次机会, 不能对它们说「新游戏上线」, 所以模板能限定给谁用
SCOPES = {'all': '全部游戏', 'new': '仅新游戏', 'old': '仅老游戏'}

_BUTTONS = [[{'text': '🎮 开始游戏', 'data': '/新游戏 {game}', 'style': 4},
             {'text': '📖 查看规则', 'data': '/规则 {game}', 'type': 1, 'style': 1}]]
DEFAULTS = {
    '新游戏上线': {'scope': 'new', 'buttons': _BUTTONS,
              'content': '🎮 新游戏《{game}》上线！\n{desc}\n开发者：{author}'},
    '游戏推荐': {'scope': 'old', 'buttons': _BUTTONS,
             'content': '🎮 推荐大家来玩《{game}》！\n{desc}\n开发者：{author}'},
    '招募开局': {'scope': 'all', 'buttons': _BUTTONS,
             'content': '🎲 有人来一局《{game}》吗？\n{desc}\n开发者：{author}'},
    '征集反馈': {'scope': 'all', 'buttons': _BUTTONS,
             'content': '🧪《{game}》想听听大家的反馈，欢迎来试玩\n{desc}\n玩完有建议，可以告诉开发者 {author}'},
}

_PARAM_RE = re.compile(r'\{([^{}\n]*)\}')
_BUTTON_KEYS = ('text', 'data', 'link', 'type', 'style', 'enter', 'reply', 'admin', 'group_id')
_NAME_MAX, _CONTENT_MAX = 20, 1000


# ==================== 存取 ====================

def load() -> dict:
    """{名字: {scope, content, buttons}}, 顺序就是用户看到的编号顺序。没改过就是默认的几个。"""
    data = store.load_templates()
    return copy.deepcopy(DEFAULTS) if data is None else data


def save(orig: str, name: str, scope: str, content: str, buttons: str) -> str:
    """新增 (``orig`` 为空) 或改一个模板, 返回错误信息。改名也留在原来的位置, 编号不变。"""
    data, orig = load(), str(orig or '')
    name = ' '.join(str(name or '').split())
    if not name or len(name) > _NAME_MAX:
        return f'模板名要填, 且不超过 {_NAME_MAX} 个字'
    if orig and orig not in data:
        return '这个模板已经不在了, 请刷新'
    if name != orig and name in data:
        return '已经有同名的模板'
    tpl, err = parse(scope, content, buttons)
    if err:
        return err
    data = {(name if k == orig else k): (tpl if k == orig else v) for k, v in data.items()}
    store.save_templates(data if orig else {**data, name: tpl})
    return ''


def delete(name: str) -> str:
    data = load()
    if data.pop(str(name or ''), None) is None:
        return '这个模板已经不在了, 请刷新'
    store.save_templates(data)
    return ''


# ==================== 校验 ====================

def parse(scope: str, content: str, buttons: str) -> tuple[dict, str]:
    """面板填的 → ({scope, content, buttons}, 错误)。``buttons`` 是主框架那种写法的文本, 空 = 不带按钮。"""
    content = str(content or '').replace('\r\n', '\n').strip()
    if scope not in SCOPES:
        return {}, '适用范围不对'
    if not content or len(content) > _CONTENT_MAX:
        return {}, f'内容要填, 且不超过 {_CONTENT_MAX} 个字'
    try:
        rows = yaml.safe_load(str(buttons or '')) or []
    except yaml.YAMLError as e:
        mark = getattr(e, 'problem_mark', None)
        return {}, (f'按钮{f"第 {mark.line + 1} 行" if mark else ""}写法有误, '
                    '检查括号和逗号是否成对; 带 {参数} 或冒号的文字要加引号')
    err = _rows_error(rows)
    if err:
        return {}, err
    texts = [content] + [str(b.get(k) or '') for row in rows for b in row for k in ('text', 'data', 'link')]
    known = {p[0] for p in PARAMS}
    bad = next((k for t in texts for k in _PARAM_RE.findall(t) if k not in known), '')
    if bad:
        return {}, '没有 {%s} 这个参数, 可用的有 %s' % (bad, ' '.join('{%s}' % p[0] for p in PARAMS))
    return {'scope': scope, 'content': content, 'buttons': rows}, ''


def _rows_error(rows) -> str:
    if not isinstance(rows, list) or not all(isinstance(r, list) and r for r in rows):
        return '按钮要写成 [[{...}, {...}], [{...}]]: 外层每个 [] 是一行, 里面每个 {} 是一个按钮'
    if len(rows) > 5 or any(len(r) > 5 for r in rows):
        return '按钮最多 5 行, 每行最多 5 个'
    for i, row in enumerate(rows, 1):
        for j, b in enumerate(row, 1):
            err = _button_error(b)
            if err:
                return f'第 {i} 行第 {j} 个按钮{err}'
    return ''


def _button_error(b) -> str:
    if not isinstance(b, dict):
        return '应写成 {text: "...", data: "..."}'
    extra = next((k for k in b if k not in _BUTTON_KEYS), None)
    if extra is not None:
        return f'不支持 {extra} 这一项'
    if not isinstance(b.get('text'), str) or not b['text'].strip():
        return '没有文字 (text)'
    if 'link' in b:
        if not re.match(r'https?://', str(b['link'])):
            return '的 link 要以 http:// 或 https:// 开头'
    elif 'data' in b and not str(b['data'] or '').strip():
        return '的 data 是空的'
    # 比字面而不比值: yaml 的 true 在 Python 里等于 1, 发给 QQ 却不是数字
    if repr(b.get('type', 2)) not in ('1', '2'):
        return '的 type 只能是 1 (点了直接执行) 或 2 (填进输入框)'
    if repr(b.get('style', 1)) not in ('0', '1', '2', '3', '4'):
        return '的 style 只能是 0 到 4'
    return ''


def buttons_text(rows: list) -> str:
    """存着的按钮 → 编辑框里的写法, 一行一个按钮。"""
    def one(b):
        return '{' + ', '.join(f'{k}: {json.dumps(v, ensure_ascii=False)}' for k, v in b.items()) + '}'

    return '[[' + '],\n ['.join(',\n  '.join(map(one, row)) for row in rows) + ']]' if rows else ''


# ==================== 填参数 ====================

def _fill(text: str, values: dict) -> str:
    return _PARAM_RE.sub(lambda m: str(values.get(m[1], m[0])), text)


def _filled(text: str, values: dict) -> bool:
    """用到的参数是不是都有内容。"""
    return all(values.get(k, True) for k in _PARAM_RE.findall(text))


def render(tpl: dict, values: dict) -> str:
    """填好的正文; 某一行用到的参数没有内容时整行不出。"""
    lines = str(tpl.get('content') or '').split('\n')
    return '\n'.join(_fill(x, values) for x in lines if _filled(x, values)).strip()


def keyboard(tpl: dict, values: dict) -> dict | None:
    """填好的按钮 → QQ 官方的按钮 JSON (字段含义同主框架); 没有按钮返回 None。

    这里的参数要用**没转义过**的原文: 按钮文字与指令不按 markdown 解析。
    """
    rows, n = [], 0
    in_url = {k: quote(str(v), safe='') for k, v in values.items()}
    for row in tpl.get('buttons') or []:
        built = []
        for b in row:
            link = 'link' in b
            data = str(b['link'] if link else b.get('data') or b['text'])
            if not _filled(b['text'] + data, values):
                continue
            n += 1
            label = _fill(b['text'], values)
            button = {'id': str(n),
                      'render_data': {'label': label, 'visited_label': label, 'style': b.get('style', 1)},
                      'action': {'type': 0 if link else b.get('type', 2),
                                 'permission': {'type': 1 if b.get('admin') else 2},
                                 'data': _fill(data, in_url if link else values)}}
            button['action'].update({k: True for k in ('enter', 'reply') if b.get(k)})
            if b.get('group_id'):
                button['group_id'] = str(b['group_id'])
            built.append(button)
        if built:
            rows.append({'buttons': built})
    return {'content': {'rows': rows}} if rows else None


def preview(tpl: dict) -> dict:
    """用示例参数填一遍给面板看: {content, buttons: [[{text, kind, data}]]}。"""
    values = {p[0]: p[2] for p in PARAMS}
    kb = keyboard(tpl, values)

    def kind(act):
        return {0: '打开链接', 1: '点了直接执行'}.get(act['type']) or ('直接发送' if act.get('enter') else '填进输入框')

    return {'content': render(tpl, values),
            'buttons': [[{'text': b['render_data']['label'], 'data': b['action']['data'], 'kind': kind(b['action'])}
                         for b in row['buttons']] for row in (kb['content']['rows'] if kb else [])]}
