"""插件配置读写 (data/config.yaml)。

面板与指令共用同一份配置, 全部字段都可在 Web 面板「LGTBot 自动部署」页修改。

审核走框架的 LLM 中央模块 (modules/ai_llm), 本插件**不保存接口地址与 API Key** ——
只存 ``provider_id`` / ``model`` 两个选择, 取值必须来自中央模块的公开配置
(见 app/central.py)。旧版的 base_url / api_key / request_timeout 字段在下次落盘时
自动丢弃 (_coerce 只保留 DEFAULTS 里的键)。
"""

from __future__ import annotations

import os
import threading

import yaml

_APP_DIR = os.path.dirname(os.path.abspath(__file__))
_PLUGIN_DIR = os.path.dirname(_APP_DIR)
DATA_DIR = os.path.join(_PLUGIN_DIR, 'data')
_CONFIG_FILE = os.path.join(DATA_DIR, 'config.yaml')

DEFAULTS = {
    # ---- 功能开关 ----
    'enabled': True,
    # ---- 权限: 指令所有人可用, 但仅这些群生效 (群 openid; 空 = 任何群都不生效) ----
    'allowed_groups': [],
    # ---- 等着复审、要人工处理时 @ 的部署人员 (用户 openid) ----
    'notify_users': [],
    # ---- 上传目录: /upload 的唯一落地位置 (lgtbot games 目录, 服务器绝对路径) ----
    'upload_dir': '',
    # ---- 压缩包完整性 (非 AI 检查, force 上传同样执行) ----
    'required_files': ['achievements.h', 'icon.png', 'mygame.cc',
                       'option.cmake', 'options.h', 'rule.md', 'unittest.cc'],
    # ---- 部署 ----
    'keep_replaced_backup': True,  # 上线后仍保留换下来的旧版本 (编译出结论前总会临时留着, 供回滚)
    'keep_archive': True,        # 是否把原压缩包留档到 data/archives
    # ---- 初审 (仅文字: 图片/字体等二进制资源不送审) ----
    'review_enabled': True,      # 关闭后不做初审, 只靠沙箱编译与人工复审 (仅用于上游故障应急)
    'review_prompt': '',         # 追加到内置审核标准之后的自定义要求
    'echo_review': True,         # 关闭后整条「用户输入回显」不入提示词, 也不接受 echo 分类
    # ---- 试跑: 进了暂存区之后在隔离环境里真的打几局, 出的图给复审的人看 ----
    'trial_enabled': True,
    # ---- 正式编译 (对接 LGTBot_ElainaBot 的编译 API) ----
    'compile_url': '',           # 编译 API 地址, 留空 = 自动指向本机框架端口
    'compile_key': '',           # 编译 API token (LGTBot 面板「引擎编译」页复制)
    'compile_timeout': 180,      # 等待编译响应的秒数, 超时自动发送取消请求
    # ---- @全体 宣传 (/announce; 接口地址与 token 沿用上面编译接口的) ----
    'at_all_enabled': False,
    'at_all_group': '',          # 发送群 openid (只有一个)
    'at_all_gap_days': 1,        # 最少隔几天发一次, 1 = 每天都能发 (QQ 本身每群每天限 1 次)
    # ---- 失败报告页 (初审未通过 / 编译测试未通过渲染成静态 HTML 落到 data/reports) ----
    'report_base_url': '',       # 反代到 data/reports 的外部地址前缀, 留空 = 不生成报告
    # ---- 模型选择 (取自中央 AI LLM 模块, 本插件不存地址与密钥) ----
    'provider_id': '',           # 留空 = 按中央的接口优先级自动选
    'model': '',                 # 留空 = 按中央的模型优先级自动选
    'temperature': 0.2,
    # ---- 限额 ----
    'max_archive_mb': 50,        # 压缩包体积上限
    'max_uncompressed_mb': 200,  # 解压后总体积上限
    'max_files': 2000,           # 解压后文件数上限
    'text_budget': 150000,       # 送审文本总字符上限
    'download_timeout': 60,      # 下载超时 (秒)
}

# 面板可写字段 (compile_key 单独处理: 空串=不修改)
WRITABLE = tuple(DEFAULTS.keys())

_COMMENTS = {
    'enabled': '插件总开关',
    'allowed_groups': '允许执行 /upload 指令的群 openid, 空列表 = 任何群都不生效',
    'notify_users': '部署人员 openid, 有内容等待复审或需人工处理时在群内 @ 通知 (force 强制上传不通知)',
    'upload_dir': 'lgtbot 上传目录 (服务器绝对路径), /upload 的唯一落地位置',
    'required_files': '压缩包必须包含的文件清单 (按文件名匹配, 任意层级), 缺一即拒绝 (force 同样检查); 空列表 = 不检查',
    'keep_replaced_backup': '上线后是否继续保留被替换的旧目录/旧文件 (data/backups); 关闭时仍会临时保留, 供编译失败时回滚, 成功后删除',
    'keep_archive': '是否将原压缩包留档至 data/archives',
    'review_enabled': '是否启用初审 (关闭后仅依靠沙箱编译与人工复审)',
    'review_prompt': '追加到内置审核标准之后的自定义要求',
    'echo_review': '是否审查「用户输入回显」(代码将玩家输入拼入发送内容); 关闭后该标准完全不参与审核, 适用于小模型在此项反复误判的情况',
    'trial_enabled': '沙箱编译通过后是否试跑 (在断网、无权限的隔离环境中运行数局), 结果仅在后台展示; 隔离环境不可用时自动跳过',
    'compile_url': '编译 API 地址, 留空 = 自动指向本机框架端口',
    'compile_key': '编译 API token (LGTBot 面板「引擎编译」页复制)',
    'compile_timeout': '等待编译响应的秒数, 超时自动取消编译',
    'at_all_enabled': '是否开放 /announce (每个游戏一次 @全体 宣传)',
    'at_all_group': '@全体 的发送群 (群 openid, 仅限一个); 机器人须为该群管理员, 且该群已开启主动消息',
    'at_all_gap_days': '@全体 的最小发送间隔 (天), 1 = 每天均可发送',
    'report_base_url': '初审未通过/编译测试未通过报告页的外部地址前缀 (由站点反代到本插件 data/reports 目录), 如 https://example.com/lgtbot-report/; 留空 = 不生成报告页',
    'provider_id': '审核使用的接口 id (来自中央 AI LLM 模块), 留空 = 中央自动选择',
    'model': '审核使用的模型 (来自中央 AI LLM 模块), 留空 = 中央自动选择',
    'temperature': '采样温度',
    'max_archive_mb': '压缩包体积上限 (MB)',
    'max_uncompressed_mb': '解压后总体积上限 (MB)',
    'max_files': '解压后文件数上限',
    'text_budget': '上送审核的文本总字符上限 (整包全文送审, 不截断; 超出即拒收并提示超限)',
    'download_timeout': '下载超时 (秒)',
}

_lock = threading.Lock()
_cache: dict | None = None

_INT_FIELDS = ('max_archive_mb', 'max_uncompressed_mb', 'max_files',
               'text_budget', 'download_timeout', 'compile_timeout', 'at_all_gap_days')
_BOOL_FIELDS = ('enabled', 'keep_replaced_backup', 'keep_archive', 'review_enabled',
                'echo_review', 'trial_enabled', 'at_all_enabled')
_LIST_FIELDS = ('allowed_groups', 'notify_users', 'required_files')
# 密钥语义字段: 面板提交空串 = 不修改, null = 清除
_SECRET_FIELDS = ('compile_key',)


def _coerce(data: dict) -> dict:
    """按 DEFAULTS 的类型规整读入值, 非法值回退默认。"""
    out = dict(DEFAULTS)
    for k, v in (data or {}).items():
        if k not in DEFAULTS:
            continue
        if k in _BOOL_FIELDS:
            out[k] = bool(v)
        elif k in _INT_FIELDS:
            try:
                out[k] = max(0, int(v))
            except (TypeError, ValueError):
                pass
        elif k == 'temperature':
            try:
                out[k] = float(v)
            except (TypeError, ValueError):
                pass
        elif k in _LIST_FIELDS:
            if isinstance(v, str):
                v = [v]
            if isinstance(v, list):
                out[k] = [str(x).strip() for x in v if str(x).strip()]
        else:
            out[k] = '' if v is None else str(v).strip()
    return out


def _write(data: dict):
    """带注释落盘 (原子替换)。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    lines = ['# LGTBot自动部署 插件配置 — 可在 Web 面板「LGTBot 自动部署」页可视化修改', '']
    for key, value in data.items():
        comment = _COMMENTS.get(key, '')
        if comment:
            lines.append(f'# {comment}')
        dumped = yaml.safe_dump({key: value}, allow_unicode=True,
                                default_flow_style=False, sort_keys=False).rstrip('\n')
        lines.append(dumped)
    tmp = _CONFIG_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')
    os.replace(tmp, _CONFIG_FILE)


def all_config(refresh: bool = False) -> dict:
    """读取完整配置 (缺项自动补默认并落盘)。"""
    global _cache
    with _lock:
        if _cache is not None and not refresh:
            return dict(_cache)
        raw = {}
        if os.path.isfile(_CONFIG_FILE):
            try:
                with open(_CONFIG_FILE, encoding='utf-8') as f:
                    loaded = yaml.safe_load(f)
                if isinstance(loaded, dict):
                    raw = loaded
            except Exception:  # noqa: BLE001 — 配置损坏时按默认值继续运行
                raw = {}
        # 1.1.x → 1.2.0 迁移: 旧多目标 targets 收敛为单一 lgtbot 目录, 取第一个有路径的目标
        if 'upload_dir' not in raw and isinstance(raw.get('targets'), list):
            for t in raw['targets']:
                if isinstance(t, dict) and str(t.get('path') or '').strip():
                    raw['upload_dir'] = str(t['path']).strip()
                    break
        data = _coerce(raw)
        if set(raw) != set(DEFAULTS):
            try:
                _write(data)
            except Exception:  # noqa: BLE001
                pass
        _cache = data
        return dict(data)


def update(updates: dict) -> dict:
    """合并写入面板提交的字段; compile_key 传空串表示不修改, 传 null 表示清除。"""
    global _cache
    cur = all_config()
    with _lock:
        for k, v in (updates or {}).items():
            if k not in WRITABLE:
                continue
            if k in _SECRET_FIELDS:
                if v is None:
                    cur[k] = ''
                elif isinstance(v, str) and v.strip():
                    cur[k] = v.strip()
                continue
            cur[k] = v
        data = _coerce(cur)
        _write(data)
        _cache = data
        return dict(data)


def is_group_allowed(group_id: str) -> bool:
    return bool(group_id) and group_id in all_config().get('allowed_groups', [])


def upload_target() -> dict:
    """/upload 的唯一落地目标 (lgtbot 目录), 供 deploy 的路径校验与备份分组使用。"""
    return {'key': 'lgtbot', 'aliases': [], 'desc': '',
            'path': str(all_config().get('upload_dir') or '').strip()}


def public_config() -> dict:
    """面板展示用配置 (不含密钥明文) + 中央 AI LLM 的状态与可选接口/模型。"""
    from . import central

    data = all_config()
    data['compile_key_set'] = bool(data.pop('compile_key', ''))
    data['data_dir'] = DATA_DIR
    data['ai_status'] = central.status()
    data['ai_providers'] = central.public_config().get('providers', [])
    return data
