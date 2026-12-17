"""ComfyTracker 的单元测试。

不依赖真实的 ComfyUI —— 用模拟的 WebSocket 消息驱动 tracker，
验证「阶段耗时统计」与「阶段式 ETA」这两个核心逻辑。

ComfyUI 的执行事件只推给「提交该 prompt 的 client_id」，所以真实环境里
排队中的任务收不到事件。用模拟消息才能把这些边界情况都测到。

运行：
    python tests/tracker-test.py
"""

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'worker'))

from comfy_tracker import ComfyTracker, phase_for  # noqa: E402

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
    """把 WS 消息直接喂进 _handle，不走网络。"""

    def send(self, msg):
        self._handle(msg)


def build_graph():
    """一个典型工作流：加载模型 → 编码 → 采样 → 解码 → 保存。"""
    return {
        '1': {'class_type': 'CheckpointLoaderSimple', 'inputs': {'ckpt_name': 'x.safetensors'}},
        '2': {'class_type': 'CLIPTextEncode', 'inputs': {'text': 'a'}},
        '3': {'class_type': 'CLIPTextEncode', 'inputs': {'text': 'b'}},
        '4': {'class_type': 'EmptyLatentImage', 'inputs': {'width': 512, 'height': 512}},
        '5': {'class_type': 'KSampler', 'inputs': {'steps': 20}},
        '6': {'class_type': 'VAEDecode', 'inputs': {}},
        '7': {'class_type': 'SaveImage', 'inputs': {}},
    }


def test_phase_mapping():
    print('\n【一】class_type → 中文阶段')
    cases = [
        ('CheckpointLoaderSimple', '加载模型'),
        ('UNETLoader', '加载模型'),
        ('LoraLoader', '加载模型'),
        ('LoadImage', '加载输入'),
        ('LoadVideo', '加载输入'),
        ('CLIPTextEncode', '编码提示词'),
        ('KSampler', '采样'),
        ('KSamplerAdvanced', '采样'),
        ('VAEDecode', 'VAE 解码'),
        ('SaveImage', '保存输出'),
        ('VideoCombine', '保存输出'),
        ('ControlNetApply', '控制项'),
    ]
    for cls, expect in cases:
        check(f'{cls} → {expect}', phase_for(cls) == expect, f'实际 {phase_for(cls)}')


def test_timeline():
    print('\n【二】节点时间线')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)

    base = int(time.time() * 1000)
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p1'}})
    check('execution_start 后 task_start 已设置', t.task_start > 0, str(t.task_start))
    check('时间线已清空', len(t.timeline) == 0, str(t.timeline))

    # 节点 1：加载模型，耗时 3 秒
    t.send({'type': 'executing', 'data': {'prompt_id': 'p1', 'node': '1'}})
    check('节点1 已进时间线', len(t.timeline) == 1 and t.timeline[0]['node'] == '1', str(t.timeline))
    check('节点1 阶段是「加载模型」', t.timeline[0]['phase'] == '加载模型', str(t.timeline[0]))

    # 模拟 3 秒后换节点
    t._close_last_node(t.timeline[0]['start'] + 3000)
    check('节点1 耗时 3 秒', abs((t.timeline[0]['duration_s'] or 0) - 3.0) < 0.01,
          str(t.timeline[0]['duration_s']))

    # 节点 5：采样
    t.send({'type': 'executing', 'data': {'prompt_id': 'p1', 'node': '5'}})
    check('节点5 阶段是「采样」', t.timeline[-1]['phase'] == '采样', str(t.timeline[-1]))
    check('节点5 类型是 KSampler', t.timeline[-1]['class_type'] == 'KSampler', str(t.timeline[-1]))


def test_step_times():
    print('\n【三】采样步级时间戳')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p2'}})
    t.send({'type': 'executing', 'data': {'prompt_id': 'p2', 'node': '5'}})

    now = int(time.time() * 1000)
    for i, step in enumerate([1, 2, 3, 4]):
        t.send({'type': 'progress', 'data': {'node': '5', 'value': step, 'max': 20}})
        # 每步之间隔 500 毫秒
        t.step_times[-1]['at'] = now + i * 500

    check('记录了 4 个采样步', len(t.step_times) == 4, str(t.step_times))
    check('步号正确', [s['step'] for s in t.step_times] == [1, 2, 3, 4], str(t.step_times))
    check('当前步数正确', t.current['step'] == 4, str(t.current))
    check('总步数正确', t.current['steps'] == 20, str(t.current))

    # 重复的步号不该重复记录
    t.send({'type': 'progress', 'data': {'node': '5', 'value': 4, 'max': 20}})
    check('重复步号不重复记录', len(t.step_times) == 4, str(t.step_times))


def test_phase_summary():
    print('\n【四】阶段耗时汇总')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p3'}})

    base = 1_000_000_000_000
    nodes = [
        ('1', 'CheckpointLoaderSimple', '加载模型', 5000),
        ('2', 'CLIPTextEncode', '编码提示词', 800),
        ('5', 'KSampler', '采样', 20000),
        ('6', 'VAEDecode', 'VAE 解码', 3000),
        ('7', 'SaveImage', '保存输出', 400),
    ]
    for node_id, cls, phase, dur in nodes:
        t.timeline.append({
            'node': node_id, 'class_type': cls, 'phase': phase,
            'start': base, 'end': base + dur, 'duration_s': dur / 1000.0,
        })
    # 采样步：20 步，每步 1 秒
    t.step_times = [{'step': i, 'at': base + i * 1000} for i in range(1, 21)]

    phases = t.phase_summary(t.timeline, t.step_times)
    check('汇总出 5 个阶段', len(phases) == 5, str(list(phases.keys())))
    check('加载模型 5 秒', abs(phases['加载模型']['total_s'] - 5.0) < 0.01, str(phases['加载模型']))
    check('采样 20 秒', abs(phases['采样']['total_s'] - 20.0) < 0.01, str(phases['采样']))
    check('采样步数正确', phases['采样']['steps'] == 20, str(phases['采样']))
    check('每步 1 秒', abs(phases['采样']['avg_step_s'] - 1.0) < 0.01, str(phases['采样']))


def test_eta_sampling():
    print('\n【五】ETA：正在采样')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p4'}})
    t.send({'type': 'executing', 'data': {'prompt_id': 'p4', 'node': '5'}})

    now = int(time.time() * 1000)
    # 已经走了 5 步，每步 1 秒
    t.step_times = [{'step': i, 'at': now - (5 - i) * 1000} for i in range(1, 6)]
    t.current['step'] = 5
    t.current['steps'] = 20

    eta = t.estimate_eta()
    check('ETA 算出来了', eta and eta['eta_s'] is not None, str(eta))
    check('剩余约 15 秒', eta and abs(eta['eta_s'] - 15) <= 3, str(eta))
    check('可信度是 high', eta and eta['confidence'] == 'high', str(eta))
    check('依据是采样速度', eta and '采样速度' in eta['basis'], str(eta))
    check('有分段明细', eta and len(eta['breakdown']) > 0, str(eta))


def test_eta_with_history():
    print('\n【六】ETA：用历史阶段均值')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.task_graph = dict(t.graph)

    # 造两条历史：加载模型 4 秒、编码 1 秒、采样 20 秒、解码 3 秒、保存 0.5 秒
    hist_phases = {
        '加载模型': {'count': 1, 'total_s': 4.0, 'avg_s': 4.0},
        '编码提示词': {'count': 2, 'total_s': 2.0, 'avg_s': 1.0},
        '采样': {'count': 1, 'total_s': 20.0, 'avg_s': 20.0, 'avg_step_s': 1.0},
        'VAE 解码': {'count': 1, 'total_s': 3.0, 'avg_s': 3.0},
        '保存输出': {'count': 1, 'total_s': 0.5, 'avg_s': 0.5},
    }
    t.history[t.fingerprint] = [
        {'duration': 28.5, 'sampling_share': 0.7, 'avg_node': 4.07,
         'phases': hist_phases, 'nodes': 7},
        {'duration': 30.1, 'sampling_share': 0.66, 'avg_node': 4.3,
         'phases': hist_phases, 'nodes': 7},
    ]

    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p5'}})
    # 假装当前在「加载模型」节点
    t.current['node'] = '1'
    t.current['class_type'] = 'CheckpointLoaderSimple'
    t.current['phase'] = '加载模型'

    eta = t.estimate_eta()
    check('ETA 算出来了', eta and eta['eta_s'] is not None, str(eta))
    check('可信度是 medium', eta and eta['confidence'] == 'medium', str(eta))
    check('依据是阶段估算', eta and '阶段' in eta['basis'], str(eta))
    # 剩余 = 加载模型 4 + 编码 2 + 采样 20 + 解码 3 + 保存 0.5 ≈ 29.5
    check('总量接近各阶段之和', eta and 25 <= eta['eta_s'] <= 35, str(eta.get('eta_s')))
    check('有分段明细', eta and len(eta['breakdown']) >= 3, str(eta.get('breakdown')))


def test_task_record():
    print('\n【七】任务档案组装')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p6'}})
    t.send({'type': 'executing', 'data': {'prompt_id': 'p6', 'node': '5'}})
    t.step_times = [{'step': i, 'at': 1000 * i} for i in range(1, 11)]
    t._host_samples = [
        {'at': 1000 * i, 'cpu': 30.0, 'mem': 70.0, 'temp': 60.0, 'gpuMax': 95} for i in range(10)
    ]

    rec = t.build_task_record(t._host_samples)
    check('档案有 prompt_id', rec['prompt_id'] == 'p6', str(rec['prompt_id']))
    check('档案有指纹', bool(rec['fingerprint']), str(rec['fingerprint']))
    check('档案有时间线', len(rec['timeline']) >= 1, str(len(rec['timeline'])))
    check('档案有采样步', len(rec['step_times']) == 10, str(len(rec['step_times'])))
    check('档案有主机采样', len(rec['host_samples']) == 10, str(len(rec['host_samples'])))
    check('档案有阶段统计', '采样' in rec['phases'], str(rec['phases']))
    check('阶段里有每步耗时', 'avg_step_s' in rec['phases'].get('采样', {}), str(rec['phases']))


def test_gpu_inference():
    print('\n【八】GPU 活跃度推断阶段')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.task_start = 1
    # 前 3 帧闲、后面 7 帧忙
    t._host_samples = [
        {'at': 1000 * i, 'gpuMax': 5} for i in range(3)
    ] + [
        {'at': 1000 * (i + 3), 'gpuMax': 95} for i in range(7)
    ]
    phases = t._infer_phases_from_samples()
    check('推断出两个阶段', len(phases) == 2, str(phases))
    check('采样段约 7 秒', abs(phases.get('采样', {}).get('total_s', 0) - 7.0) < 0.5, str(phases))
    # 第一帧没有「前一帧」可比，所以闲段是 2 秒而不是 3 秒
    check('其他段约 2 秒', abs(phases.get('其他阶段', {}).get('total_s', 0) - 2.0) < 0.5, str(phases))


def test_fingerprint():
    print('\n【九】工作流指纹')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    g1 = build_graph()
    g2 = build_graph()
    check('同样的图指纹相同', t._fingerprint(g1) == t._fingerprint(g2), '')
    g2['7']['class_type'] = 'SaveImageAnimated'
    check('改了类型指纹不同', t._fingerprint(g1) != t._fingerprint(g2), '')


def test_queue_change_triggers_archive():
    print('\n【十】队列变化触发归档')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)

    archived = []
    t.on_task_done = lambda rec: archived.append(rec)

    # 第一次刷新：队列里有个任务 → 应该开始跟踪
    fake_queue = {
        'queue_running': [[0, 'p9', build_graph(), {'client_id': 'someone-else'}, []]],
        'queue_pending': [],
    }
    t._get = lambda path, timeout=6: fake_queue
    t._refresh_queue()
    check('任务开始被跟踪', t.task_start > 0, str(t.task_start))
    check('图已快照', len(t.task_graph) == 7, str(len(t.task_graph)))

    # 模拟任务跑了一会儿
    t._host_samples = [
        {'at': 1000 * i, 'gpuMax': 95 if i > 2 else 5, 'cpu': 40, 'mem': 70}
        for i in range(10)
    ]

    # 队列空了 → 任务结束，应该归档
    fake_queue['queue_running'] = []
    t._refresh_queue()
    check('任务结束后归档了', len(archived) == 1, f'归档数 {len(archived)}')
    if archived:
        rec = archived[0]
        check('档案有 prompt_id', rec['prompt_id'] == 'p9', str(rec['prompt_id']))
        check('档案有主机采样', len(rec['host_samples']) == 10, str(len(rec['host_samples'])))
        check('档案有阶段统计', bool(rec['phases']), str(rec['phases']))
        check('归档后状态已重置', t.task_start == 0, str(t.task_start))
        check('归档后时间线已清空', len(t.timeline) == 0, str(t.timeline))


def test_history_accumulation():
    print('\n【十一】历史累积供 ETA 使用')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.fingerprint = t._fingerprint(t.graph)
    phases = {
        '加载模型': {'count': 1, 'total_s': 4.0, 'avg_s': 4.0},
        '采样': {'count': 1, 'total_s': 20.0, 'avg_s': 20.0, 'avg_step_s': 1.0},
    }
    for i in range(3):
        t._record_history(25.0, 0.8, 3.5, phases, 7)
    records = t._history_for()
    check('累积了 3 条历史', len(records) == 3, str(len(records)))
    check('历史里有阶段耗时', '采样' in records[0]['phases'], str(records[0]))
    stats = t._phase_stats(records)
    check('阶段统计可用', stats.get('采样', {}).get('avg_s') == 20.0, str(stats))
    check('采样步速可用', stats.get('采样', {}).get('avg_step_s') == 1.0, str(stats))
    # 超过 20 条要裁剪
    for i in range(25):
        t._record_history(25.0, 0.8, 3.5, phases, 7)
    check('历史最多留 20 条', len(t._history_for()) == 20, str(len(t._history_for())))


def report():
    print(f'\n═══ 结果：{passed} 通过，{failed} 失败 ═══')
    if failures:
        print('\n失败明细：')
        for f in failures:
            print(f'  - {f}')
    print('')
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    test_phase_mapping()
    test_timeline()
    test_step_times()
    test_phase_summary()
    test_eta_sampling()
    test_eta_with_history()
    test_task_record()
    test_gpu_inference()
    test_fingerprint()
    test_queue_change_triggers_archive()
    test_history_accumulation()
    report()
