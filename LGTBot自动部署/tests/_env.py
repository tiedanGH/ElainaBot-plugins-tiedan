# -*- coding: utf-8 -*-
"""测试引导: 从**同步后的测试环境**加载插件, 落盘全部重定向到临时沙箱。

两条约束, 改这里之前先看明白:

1. 加载的是 ElainaBot_v2/plugins/ 下的测试环境副本, 不是这个 git 工作区。
   测试跑的必须是同步过去的那一份, 否则「测试通过」证明不了副本是好的 ——
   所以改完工作区代码要先同步再跑 (run_all.py 会先查一遍漂移)。
2. 插件的 DATA_DIR 是模块级常量, 指向插件目录下的 data/ —— 任何一次 store.init()
   或 config.all_config() 都会凭空造出那个目录。store 与 config 都用
   ``from .config import DATA_DIR`` 绑了各自的副本, 所以两个都要改指到沙箱,
   store 里由 DATA_DIR 拼出的路径常量 (import 时就算好了) 也一起改 —— 按前缀找, 不列清单:
   清单漏掉一个新加的常量, 测试就会写进测试环境真实的 data/。

宿主框架用空壳 stub 掉, 不拉起整个框架。Rig 是跑完整上传流程用的替身环境。
"""
import asyncio
import atexit
import contextlib
import glob
import importlib
import io
import os
import shutil
import sys
import tempfile
import types
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
WORKSPACE = os.path.dirname(HERE)                      # git 工作区里的插件目录
PLUGIN_NAME = os.path.basename(WORKSPACE)              # LGTBot自动部署
FRAMEWORK_ROOT = os.environ.get('LGTBOT_TEST_ENV_ROOT', r'D:\0QQbot\ElainaBot_v2')
TEST_ENV = os.path.join(FRAMEWORK_ROOT, 'plugins', PLUGIN_NAME)
PKG = f'plugins.{PLUGIN_NAME}'
FIXTURES = os.path.join(HERE, 'fixtures')

SANDBOX = tempfile.mkdtemp(prefix='lgtdeploy_test_')
atexit.register(shutil.rmtree, SANDBOX, ignore_errors=True)


def _mod(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m
    return m


class _Log:
    def __getattr__(self, _):
        return lambda *a, **k: None


def _stub_core():
    if 'core' in sys.modules:
        return
    _mod('core')
    _mod('core.base')
    _mod('core.base.logger', PLUGIN='plugin', get_logger=lambda *a, **k: _Log(),
         report_error=lambda *a, **k: None)
    _mod('core.plugin')
    _mod('core.plugin.decorators',
         handler=lambda *a, **k: (lambda f: f), on_load=lambda f: f, on_unload=lambda f: f)
    _mod('core.plugin.web_pages', register_page=lambda **k: None,
         unregister_page=lambda *a, **k: None, register_route=lambda *a, **k: None)
    _mod('core.application', get_app=lambda: None)


def boot(*names):
    """加载测试环境的 app 子模块, 返回按名字取的模块元组。"""
    if not os.path.isdir(TEST_ENV):
        raise SystemExit(f'测试环境不存在: {TEST_ENV}')
    _stub_core()
    if FRAMEWORK_ROOT not in sys.path:
        sys.path.insert(0, FRAMEWORK_ROOT)
    cfg = importlib.import_module(PKG + '.app.config')
    cfg.DATA_DIR = SANDBOX
    cfg._CONFIG_FILE = os.path.join(SANDBOX, 'config.yaml')
    cfg._cache = None
    store = importlib.import_module(PKG + '.app.store')
    real = store.DATA_DIR
    for attr, v in list(vars(store).items()):
        if isinstance(v, str) and (v == real or v.startswith(real + os.sep)):
            setattr(store, attr, SANDBOX + v[len(real):])
    mods = []
    for n in names:
        m = importlib.import_module(PKG + '.app.' + n)
        if hasattr(m, 'DATA_DIR'):
            m.DATA_DIR = SANDBOX
        mods.append(m)
    return tuple(mods) if len(mods) != 1 else mods[0]


def fixture(name: str) -> str:
    """夹具的目录路径。``name.zip`` 解到沙箱里 (每个只解一次); ``name/`` 目录直接用。

    找不到返回空串 —— 调用方据此 SKIP, 不让一个缺失的夹具把整套测试打挂。
    """
    d = os.path.join(FIXTURES, name)
    if os.path.isdir(d):
        return d
    z = d + '.zip'
    if not os.path.isfile(z):
        return ''
    out = os.path.join(SANDBOX, 'fixtures', name)
    if not os.path.isdir(out):
        with zipfile.ZipFile(z) as zf:
            zf.extractall(out)
    return out


def pkg_from_dir(folder: str) -> dict:
    """把一个目录读成 review/archive 用的 ``{'texts': [...]}`` 结构 (只读文本文件)。"""
    texts = []
    for p in sorted(glob.glob(os.path.join(folder, '**', '*'), recursive=True)):
        if not os.path.isfile(p):
            continue
        try:
            content = io.open(p, encoding='utf-8').read()
        except (OSError, UnicodeDecodeError):
            continue
        texts.append({'path': os.path.relpath(p, folder).replace(os.sep, '/'),
                      'content': content})
    return {'texts': texts}


def mkzip(files: dict) -> bytes:
    """{路径: 内容} 打成 zip。时间戳钉死: 同样的内容每次打出来逐字节相同, 才测得了「原样重传」。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        for name, text in files.items():
            zf.writestr(zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0)), text)
    return buf.getvalue()


def write(root: str, files: dict):
    for rel, text in files.items():
        full = os.path.join(root, *rel.split('/'))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'wb') as f:
            f.write(text if isinstance(text, bytes) else text.encode('utf-8'))


def read(root: str) -> dict:
    """目录里的 {路径: 内容}; 目录不在返回空的。"""
    out = {}
    for d, _, names in os.walk(root):
        for n in names:
            full = os.path.join(d, n)
            with open(full, 'rb') as f:
                out[os.path.relpath(full, root).replace(os.sep, '/')] = f.read().decode('utf-8', 'replace')
    return out


@contextlib.contextmanager
def no_tasks(tasks):
    """不真的起后台任务, 只记下起了哪几个 (函数名)。"""
    names, real = [], tasks.spawn
    tasks.spawn = lambda coro: (coro.close(), names.append(coro.__name__))[1]
    try:
        yield names
    finally:
        tasks.spawn, tasks.uploading = real, False


class Rig:
    """跑真的上传流程 (flow → pending), 外面的世界全换成假的: 下载、AI 审核、沙箱、试跑、编译接口、群消息。

    接下来几次的结果往 ``reviews`` / ``tests`` / ``trials`` / ``builds`` / ``restarts`` 里放, 用完了就是成功。
    收集: ``sent`` 群里的每一条消息; ``tested`` [(目录, 编的是什么)]; ``trialed`` 试跑过的目录; ``built`` [(目录,
    是不是当新游戏编, 当时正式目录里是什么)]; ``reasons`` 请求计划重启写的维护原因; ``log`` 以上几件事的先后。
    """

    PASS = {'verdict': 'pass', 'categories': [], 'manual': False, 'model': 'fake', 'error': '', 'http_status': 200,
            'raw': '{"verdict": "pass"}', 'elapsed': 0.1, 'criteria': [], 'findings': [], 'game_name': '',
            'game_desc': '', 'retryable': True}
    REJECT = {**PASS, 'verdict': 'reject', 'categories': ['compliance'],
              'findings': [{'category': 'compliance', 'target': 'mygame.cc', 'line': 3}]}
    TEST_OK = {'status': 'success', 'error': '', 'returncode': 0, 'elapsed_sec': 1.0, 'log_tail': '', 'used': []}
    TEST_BAD = {**TEST_OK, 'status': 'failed', 'error': '编译失败', 'returncode': 2, 'log_tail': 'games/x/mygame.cc:1:1: error: 坏了'}
    TRIAL_OK = {'status': 'done', 'why': '', 'elapsed_sec': 9.0, 'bad': [], 'played': 80, 'finished': 80}
    BUILD_OK = {'status': 'success', 'ok': True, 'http_status': 200, 'elapsed_sec': 3.0, 'error': '', 'active_matches': 0}
    BUILD_BAD = {'status': 'failed', 'ok': False, 'http_status': 500, 'returncode': 2, 'error': '编译失败 (退出码 2)',
                 'log_tail': 'mygame.cc:1: error'}
    RESTART_OK = {'status': 'success', 'ok': True, 'http_status': 200, 'enabled': True, 'auto': True, 'error': '',
                  'active_matches': 0, 'message': ''}
    RESTART_BAD = {'status': 'failed', 'ok': False, 'http_status': 401, 'error': 'token 缺失或错误'}

    def __init__(self, **cfg):
        names = ('store', 'config', 'deploy', 'flow', 'pending', 'notify', 'tasks', 'sandbox', 'trial', 'review', 'compile')
        for name, m in zip(names, boot(*names)):
            setattr(self, name, m)
        self.store.init()
        self.engine = os.path.join(SANDBOX, 'lgtbot')
        self.games = os.path.join(self.engine, 'games')
        os.makedirs(self.games, exist_ok=True)
        self.config.update({'upload_dir': self.games, 'enabled': True, 'allowed_groups': ['g1'], 'required_files': [],
                            'keep_archive': False, 'report_base_url': '', 'review_enabled': True, 'notify_users': ['DEV'], **cfg})
        self.sent, self.log, self.tested, self.trialed, self.built, self.reasons = [], [], [], [], [], []
        self.reviews, self.tests, self.trials, self.builds, self.restarts = [], [], [], [], []
        self.building = 0                   # 正式环境还要忙几轮
        self.hold = {}                      # {'review' / 'test' / 'trial' / 'compile': Event}: 走到那一步就停住
        self.data = b''
        rig = self

        async def reach(step):
            rig.log.append(step)
            if step in rig.hold:
                rig.hold[step].set()
                await asyncio.Event().wait()

        def take(queue, default):
            res = queue.pop(0) if queue else default
            if isinstance(res, BaseException):
                raise res
            return dict(res)

        async def download(url, max_bytes, timeout):
            return (None, rig.data) if isinstance(rig.data, str) else (rig.data, '')

        async def ai(pkg, meta, cfg):
            await reach('review')
            return take(rig.reviews, rig.PASS)

        async def sandbox(files, game, engine, keep=''):
            rig.tested.append((game, {k: open(p, encoding='utf-8', errors='replace').read() for k, p in files.items()}))
            await reach('test')
            res = take(rig.tests, rig.TEST_OK)
            if keep and res['status'] == 'success':
                write(keep, {'libgame.so': 'so'})
            return res

        async def trial(out, files, game, engine):
            rig.trialed.append(game)
            await reach('trial')
            return take(rig.trials, rig.TRIAL_OK)

        async def build(game, cfg, is_new=False):
            rig.built.append((game, is_new, rig.live(game)))
            await reach('compile')
            return {**take(rig.builds, rig.BUILD_OK), 'new': is_new}

        async def restart(cfg, reason, auto=True):
            rig.reasons.append(reason)
            await reach('restart')
            return {**take(rig.restarts, rig.RESTART_OK), 'reason': reason}

        async def probe(cfg):
            rig.building -= 1
            return {'ok': True, 'data': {'building': rig.building >= 0}, 'error': ''}

        async def tell(item, text):
            rig.log.append('tell')
            rig.sent.append(text)
            return True

        self.flow.quoted.download, self.review.review, self.sandbox.build, self.trial.run = download, ai, sandbox, trial
        self.compile.request_compile, self.compile.request_planned_restart = build, restart
        self.compile.probe_status, self.notify.tell, self.pending._POLL = probe, tell, 0

    def event(self, user='u1', group='g1', username='上传者'):
        async def reply(text):
            self.sent.append(text)
            return True

        async def send_to_group(gid, text):
            self.sent.append(text)
        return types.SimpleNamespace(user_id=user, group_id=group, username=username, appid='1000',
                                     reply=reply, send_to_group=send_to_group)

    def run(self, *steps, stop_at=''):
        """挨个做完 ``steps`` (协程), 再等后台把活干完。``stop_at`` 走到那一步时卸载插件。"""
        async def go():
            if stop_at:
                self.hold[stop_at] = asyncio.Event()
            work = asyncio.ensure_future(self._all(steps))
            if stop_at:
                await asyncio.wait_for(self.hold[stop_at].wait(), 10)
                del self.hold[stop_at]
                await self.tasks.stop()
                work.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await work
        asyncio.run(go())

    async def _all(self, steps):
        for s in steps:
            await s
        while any(not t.done() for t in self.tasks._running):
            await asyncio.wait(set(self.tasks._running))

    async def resume(self):
        """插件重新加载 (不含每天一次的清理)。"""
        self.flow._recover()
        self.pending.start()

    def go(self, name, data, folder='', force=False, user='u1'):
        """一次上传的协程, 从下载开始 (入口的检查见 flow.handle)。``data`` 是文件内容, 或整个包的 {路径: 内容}。"""
        async def upload():
            self.data = mkzip(data) if isinstance(data, dict) else data
            self.tasks.uploading = True
            await self.tasks.spawn(self.flow._run(self.event(user), self.config.all_config(), {'filename': name, 'url': 'u'},
                                                  self.config.upload_target(), folder, force))
        return upload()

    def upload(self, name, data, folder='', force=False, user='u1', stop_at=''):
        """传一次并等后台干完, 返回 (这条记录, 这期间群里的消息)。"""
        start, before = len(self.sent), {r['id'] for r in self.store.list_records()}
        self.run(self.go(name, data, folder, force, user), stop_at=stop_at)
        rec = next(r for r in self.store.list_records() if r['id'] not in before)
        return rec, self.sent[start:]

    def game(self, name, ver='v1', **extra):
        """上传用的整个包 {路径: 内容}, 游戏名是「<目录名>的名字」。"""
        return {f'{name}/{k}': v for k, v in {'mygame.cc': f'.name_ = "{name}的名字", // {ver}', 'rule.md': f'规则 {ver}', **extra}.items()}

    def approve(self, *recs):
        """在面板上点通过, 等上线做完; 返回这期间群里的消息。"""
        start = len(self.sent)

        async def click():
            self.pending.approve({r['id'] for r in recs})
        self.run(click())
        return self.sent[start:]

    def deny(self, rec, reason='不行') -> str:
        """在面板上点拒绝, 返回报错 (空 = 成功)。"""
        out = []

        async def click():
            out.append(self.pending.deny(rec['id'], reason))
        self.run(click())
        return out[0]

    def put_live(self, name, files, owner='u1'):
        """正式目录里放一个已有的游戏。"""
        shutil.rmtree(os.path.join(self.games, name), ignore_errors=True)
        write(os.path.join(self.games, name), files)
        if owner:
            self.store.perm_set(name, owner, '上传者')

    def live(self, name) -> dict:
        return read(os.path.join(self.games, name))

    def now(self, rec) -> dict:
        """这条记录现在的样子。"""
        return self.store.get_record(rec['id'])


class Checker:
    """断言计数器。每套测试一个, 末尾 ``done()`` 打汇总并以通过与否作退出码。"""

    def __init__(self):
        self.fail = []
        self.passed = 0

    def __call__(self, name, cond, detail=''):
        if cond:
            self.passed += 1
            print('  PASS  ' + name)
        else:
            self.fail.append(name)
            print('  FAIL  ' + name + (f'   {detail}' if detail != '' else ''))

    def skip(self, name, why):
        print(f'  SKIP  {name} ({why})')

    def done(self):
        print('\n' + '=' * 46)
        if self.fail:
            print(f'FAILED: {len(self.fail)} / {len(self.fail) + self.passed}')
            for f in self.fail:
                print('  - ' + f)
        else:
            print(f'ALL PASSED ({self.passed})')
        sys.exit(1 if self.fail else 0)
