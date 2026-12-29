# -*- coding: utf-8 -*-
"""内容查重 (1.18.2) —— 只有对内容下过结论的记录才拦同内容重传 (flow._settled)。

审核不通过、编译测试没过、复审没过、包不合规、正在等复审、已经上线 → 拦 (再来一遍结论不会变);
任务被取消、处理异常、下载失败、审核服务异常 → 不拦 (插件 / 服务自己的状况, 内容没得出结论, 重传正是
出路); 被后来的上传取代的不拦; 重复上传被拒的记录跳过, 找到真正的结论。
"""
import time

import _env

rig = _env.Rig()
store, flow = rig.store, rig.flow
ck = _env.Checker()

print('\n[1] _settled: 哪些记录算对内容下过结论')
C = flow._CANCELLED
for rec, want, why in (
        ({'stage': 'review', 'verdict': 'reject'}, True, '审核不通过'),
        ({'stage': 'test'}, True, '编译测试没过'), ({'stage': 'denied'}, True, '复审没过'),
        ({'stage': 'testing'}, True, '正在编译测试'), ({'stage': 'staged'}, True, '正在等复审'),
        ({'stage': 'queued'}, True, '正在上线'),
        ({'stage': 'deployed', 'compile': {'status': 'success', 'ok': True}}, True, '已经上线'),
        ({'stage': 'deployed', 'compile': {'status': 'failed', 'returncode': 2}}, True, '旧版本: 编译器报错'),
        ({'stage': 'hidden'}, True, '含隐藏文件'), ({'stage': 'script'}, True, '含 .py'),
        ({'stage': 'integrity'}, True, '缺必需文件'), ({'stage': 'extract'}, True, '解压校验失败'),
        ({'stage': 'merged'}, False, '被后来的上传取代 (可能就是想换回这一份)'),
        ({'stage': 'cancelled', 'error': C}, False, '任务被取消'),
        ({'stage': 'deployed', 'compile': {'status': 'failed'}, 'rollback': {'ok': True, 'pending': 'pending/x/y'}}, False,
         '旧版本: 暂存着等 /compile 的 (指令已经没了, 只能重传)'),
        ({'stage': 'error'}, False, '处理异常'), ({'stage': 'download'}, False, '下载失败'),
        ({'stage': 'received'}, False, '还没处理完'),
        ({'stage': 'review', 'manual': True}, False, '审核服务异常'),
        ({'stage': 'duplicate'}, False, '重复上传被拒'),
        ({'stage': 'name'}, False, '名称不一致 (拦的是压缩包名, 改名重传字节不变)')):
    ck(f'{why} → {"拦" if want else "不拦"}', flow._settled(rec) is want, rec)
    ck('  有一句说法', want is False or flow._record_outcome(rec) not in ('', '结果未知', rec['stage']), flow._record_outcome(rec))

print('\n[2] find_by_sha 跳过没结论的, 找到真正的结论')
for rid, stage, extra in (('20990101-000001-aaaa', 'review', {'verdict': 'reject'}),
                          ('20990101-000002-bbbb', 'duplicate', {}),
                          ('20990101-000003-cccc', 'cancelled', {'error': C})):
    store.save_record({'id': rid, 'sha256': 'S' * 64, 'stage': stage, **extra})
got = store.find_by_sha('S' * 64, accept=flow._settled)
ck('越过「被取消」「重复上传」两条, 找到审核不通过那条', (got or {}).get('id') == '20990101-000001-aaaa', got)
ck('不给 accept 还是原来的行为 (最近一条)', store.find_by_sha('S' * 64)['id'] == '20990101-000003-cccc')
store.save_record({'id': '20990101-000004-dddd', 'sha256': 'T' * 64, 'stage': 'cancelled', 'error': C})
ck('只有被取消的记录 → 当没传过', store.find_by_sha('T' * 64, accept=flow._settled) is None)


def dup_said(sent):
    return next((m for m in sent if '重复上传, 已拒收' in m), '')


_a = _env.mkzip(rig.game('z'))
time.sleep(1.1)
ck('打包可复现 (隔一秒再打, 字节一样)', _a == _env.mkzip(rig.game('z')))

print('\n[3] 上次被插件意外打断 → 同一个包照样能传')
r, _ = rig.upload('d_cancel.zip', rig.game('d_cancel'), stop_at='review')
ck('先在审核时被取消', r['stage'] == 'cancelled')
r, sent = rig.upload('d_cancel.zip', rig.game('d_cancel'))
ck('原样重传: 不算重复, 照常进暂存区', not dup_said(sent) and r['stage'] == 'staged', (sent, r['stage']))

rig.reviews[:] = [{**rig.PASS, 'verdict': 'reject', 'manual': True, 'retryable': False, 'error': 'HTTP 502', 'http_status': 502}]
r, _ = rig.upload('d_svc.zip', rig.game('d_svc'))
ck('审核服务异常 (重试耗尽)', r['manual'], r)
r, sent = rig.upload('d_svc.zip', rig.game('d_svc'))
ck('原样重传放行, 这回过审', not dup_said(sent) and r['stage'] == 'staged', sent)

print('\n[4] 上次对内容下过结论 → 拦, 并说出真正的结论')
rig.reviews[:] = [rig.REJECT]
r, _ = rig.upload('d_rej.zip', rig.game('d_rej'))
ck('先审核不通过', r['verdict'] == 'reject')
_, sent = rig.upload('d_rej.zip', rig.game('d_rej'))
ck('原样重传: 拒收, 旧结论是审核未通过', '审核未通过' in dup_said(sent), sent)
_, sent = rig.upload('d_rej.zip', rig.game('d_rej'))
said = dup_said(sent)
ck('第三次: 还是指着审核未通过那条, 不是「重复上传被拒」', '审核未通过' in said and '重复上传被拒' not in said, said)

r, _ = rig.upload('d_ok.zip', rig.game('d_ok'))
_, sent = rig.upload('d_ok.zip', rig.game('d_ok'))
ck('正在等复审 → 拒收, 让他等着', '正在等待管理员复审' in dup_said(sent) and '请耐心等待' in dup_said(sent), sent)
rig.approve(r)
_, sent = rig.upload('d_ok.zip', rig.game('d_ok'))
ck('已经上线 → 拒收', '已上线' in dup_said(sent) and '修改后再上传' in dup_said(sent), sent)

r, _ = rig.upload('d_py.zip', rig.game('d_py', **{'tools/gen.py': 'x'}))
ck('含 .py 被拒', r['stage'] == 'script')
_, sent = rig.upload('d_py.zip', rig.game('d_py', **{'tools/gen.py': 'x'}))
ck('原样重传 → 拒收 (包本身不合规, 结论不会变)', '含 .py 文件被拒' in dup_said(sent), sent)

print('\n[5] 上传方式或目标文件夹不同不算重复')
rig.put_live('d_mode', {'mygame.cc': 'v0'})
whole = _env.mkzip(rig.game('d_mode', 'm1'))
r, sent = rig.upload('d_mode.zip', whole, folder='d_mode')
ck('先把整个游戏的压缩包当单文件传了', r['mode'] == 'file' and r['stage'] == 'staged', r['stage'])
r2, sent = rig.upload('d_mode.zip', whole)
ck('换成压缩包方式重传同一个包 → 不算重复, 取代前一份', not dup_said(sent) and r2['mode'] == 'archive'
   and r2['stage'] == 'staged' and rig.now(r)['stage'] == 'merged', sent)
_, sent = rig.upload('d_mode.zip', whole)
ck('压缩包方式再传一次 → 拦', bool(dup_said(sent)), sent)

rig.reviews[:] = [rig.REJECT]
r, _ = rig.upload('notes.md', b'# notes v1', folder='d_mode')
ck('单文件审核不通过', r['verdict'] == 'reject')
_, sent = rig.upload('notes.md', b'# notes v1', folder='d_mode')
ck('  同样方式原样重传 → 照样拦', '审核未通过' in dup_said(sent), sent)
rig.put_live('d_other', {'mygame.cc': 'v0'})
r, sent = rig.upload('notes.md', b'# notes v1', folder='d_other')
ck('  同一个文件传给另一个游戏 → 不拦 (编不编得过要看放进哪里)', not dup_said(sent) and r['stage'] == 'staged', sent)

print('\n[6] force 不查重')
r, sent = rig.upload('d_ok.zip', rig.game('d_ok'), force=True)
ck('已经上线的原样再传 → 照常上线一次', r['stage'] == 'deployed' and not dup_said(sent) and r['sha256'], sent)

ck.done()
