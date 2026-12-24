"""ComfyTracker 进度停滞检测与 class_type 回填测试。

背景（2026-12-24 #380）：4070 上任务卡在「0/4 Model Initializing」近 3 小时，
GPU 100%/功耗 44W；worker 中途升级重启，WS 的 executing 事件比 /queue 的 prompt 图
早到，class_type 被写成空串，之后任务不再发事件，这个空值一直补不回来 ——
看板只显示「执行中 · 已用 1h+」，ETA 还在按假进度算。

跑：python tests/tracker-stall-test.py
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'worker'))

from comfy_tracker import ComfyTracker  # noqa: E402

passed = 0
failed = 0
failures = []


def check(name, ok, detail=''):
    global passed, failed
    if ok:
        passed += 1
        print(f'  ok   {name}')
    else:
        failed += 1
        failures.append(f'{name} {detail}')
        print(f'  FAIL {name} {detail}')


class FakeTracker(ComfyTracker):
    def send(self, msg):
        self._handle(msg)


GRAPH = {
    '1': {'class_type': 'UNETLoader', 'inputs': {}},
    '5101': {'class_type': 'SamplerCustomAdvanced', 'inputs': {}},
    '5102': {'class_type': 'SamplerCustomAdvanced', 'inputs': {}},
}


def test_backfill_class_type():
    print('\n【一】WS 事件早于图时，class_type 后续回填')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    # 模拟 WS 的 executing 先到，此时 self.graph 还是空的（图还没拉到）
    t.send({'type': 'executing', 'data': {'prompt_id': 'p1', 'node': '5101'}})
    check('事件先到：class_type 为空', t.current.get('class_type') == '',
          str(t.current.get('class_type')))
    check('阶段退化成「执行中」', t.current.get('phase') == '执行中',
          str(t.current.get('phase')))

    # 之后 /queue 拉到图
    t.queue_running = [{'prompt_id': 'p1', 'number': 0, 'graph': GRAPH}]
    t._get = lambda path, timeout=6: {
        'queue_running': [[0, 'p1', GRAPH, {}, []]],
        'queue_pending': [],
    }
    t._refresh_live_sampling = lambda: None   # 不读真实日志
    t._refresh_queue()
    check('_refresh_queue 后 class_type 回填', t.current.get('class_type') == 'SamplerCustomAdvanced',
          str(t.current.get('class_type')))
    check('阶段恢复成「采样」', t.current.get('phase') == '采样', str(t.current.get('phase')))
    check('采样标注补上（第 1/2 次）',
          t.current.get('sampler_total') == 2 and t.current.get('sampler_index') == 1,
          str(t.current.get('sampler_total')) + '/' + str(t.current.get('sampler_index')))


def test_stall_flag():
    print('\n【二】长时间无进展 → progress_stalled')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.online = True
    t.graph = GRAPH
    t.send({'type': 'executing', 'data': {'prompt_id': 'p1', 'node': '5101'}})
    snap = t.snapshot()
    cur = snap['current']
    check('刚有进展时 stalled=False', cur.get('progress_stalled') is False, str(cur.get('progress_stalled')))
    check('no_progress_s 有值且很小', 0 <= (cur.get('no_progress_s') or 0) <= 2, str(cur.get('no_progress_s')))

    # 把上次进展时刻往前挪 30 分钟
    t._progress_at = int(time.time() * 1000) - 30 * 60 * 1000
    cur = t.snapshot()['current']
    check('30 分钟无进展 → stalled=True', cur.get('progress_stalled') is True, str(cur.get('progress_stalled')))
    check('no_progress_s ≈ 1800', 1700 <= (cur.get('no_progress_s') or 0) <= 1900,
          str(cur.get('no_progress_s')))


def test_progress_resets_stall():
    print('\n【三】新进展会清掉停滞')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.online = True
    t.graph = GRAPH
    t.send({'type': 'executing', 'data': {'prompt_id': 'p1', 'node': '5101'}})
    t._progress_at = int(time.time() * 1000) - 30 * 60 * 1000
    check('先处于停滞', t.snapshot()['current'].get('progress_stalled') is True)
    # 换节点 = 有进展
    t.send({'type': 'executing', 'data': {'prompt_id': 'p1', 'node': '5102'}})
    check('换节点后不再停滞', t.snapshot()['current'].get('progress_stalled') is False)
    # progress 事件也记进展
    t._progress_at = int(time.time() * 1000) - 30 * 60 * 1000
    t.send({'type': 'progress', 'data': {'node': '5102', 'value': 1, 'max': 4}})
    check('progress 事件后不再停滞', t.snapshot()['current'].get('progress_stalled') is False)


def test_poll_advance_takes_over_on_empty_class():
    print('\n【四】class_type 为空时兜底推进接手')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = GRAPH
    t.task_graph = dict(GRAPH)
    t.task_start = int(time.time() * 1000) - 60000
    t._poll_phase_start = t.task_start
    t._poll_sampling_start = t.task_start
    t._tracked_prompt_id = 'p1'
    t.queue_running = [{'prompt_id': 'p1', 'number': 0}]
    t.current = {
        'prompt_id': 'p1', 'node': '5101', 'class_type': '', 'phase': '执行中',
        'step': None, 'steps': None, 'percent': None, 'since': t.task_start,
    }
    t._host_samples = [
        {'at': t.task_start, 'gpuMax': 95, 'g0Util': 95},
        {'at': t.task_start + 1000, 'gpuMax': 95, 'g0Util': 95},
    ]
    t.poll_advance()
    check('空 class_type 的 current 被兜底逻辑接手（阶段不再是「执行中」）',
          t.current.get('phase') != '执行中', str(t.current.get('phase')))


def report():
    print(f'\n═══ 结果：{passed} 通过，{failed} 失败 ═══')
    if failures:
        print('\n失败明细：')
        for f in failures:
            print(f'  - {f}')
    print('')
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    test_backfill_class_type()
    test_stall_flag()
    test_progress_resets_stall()
    test_poll_advance_takes_over_on_empty_class()
    report()
