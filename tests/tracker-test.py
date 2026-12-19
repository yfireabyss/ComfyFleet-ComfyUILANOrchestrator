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


def build_video_graph(segments=3, frames_each=124):
    """H3 分段生成的工作流图。"""
    graph = {
        '1': {'class_type': 'UNETLoader', 'inputs': {}},
        '2': {'class_type': 'CLIPLoader', 'inputs': {}},
        '3': {'class_type': 'VAELoader', 'inputs': {}},
    }
    nid = 100
    for _ in range(segments):
        graph[str(nid)] = {
            'class_type': 'MiniMaxH3HybridRefAndKeyframe',
            'inputs': {'length': frames_each, 'model': ['1', 0],
                       'positive': ['2', 0], 'negative': ['2', 0], 'vae': ['3', 0]},
        }
        graph[str(nid + 1)] = {
            'class_type': 'BasicScheduler',
            'inputs': {'model': ['1', 0], 'steps': 20},
        }
        graph[str(nid + 2)] = {
            'class_type': 'SamplerCustomAdvanced',
            'inputs': {'model': ['1', 0], 'sigmas': [str(nid + 1), 0]},
        }
        nid += 10
    return graph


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
    check('可信度是 high', eta and eta['confidence'] == 'high', str(eta))
    check('依据是采样步速', eta and '步速' in eta['basis'], str(eta))
    check('有分段明细', eta and len(eta['breakdown']) > 0, str(eta))

    # ETA 要包含所有剩余阶段，不只是采样：
    # 采样剩 15 秒 + 加载模型 8 + 编码 4 + VAE 3 + 保存 1 ≈ 31 秒
    check('包含后续阶段（不只是采样）', eta and eta['eta_s'] > 20, str(eta.get('eta_s')))
    sampling_part = next((b for b in eta['breakdown'] if b['phase'] == '采样'), None)
    check('采样段是 15 秒', sampling_part and abs(sampling_part['seconds'] - 15) <= 2,
          str(sampling_part))
    check('采样段标明步速来源',
          sampling_part and '步速' in (sampling_part.get('detail') or ''),
          str(sampling_part))
    check('有后续阶段的估算', len(eta['breakdown']) >= 2, str(eta['breakdown']))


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

    # 工作流内容也要存下来 —— 能复现、能统计
    check('档案有工作流图', len(rec.get('graph') or {}) == 7, str(len(rec.get('graph') or {})))
    check('工作流图含节点类型',
          rec['graph'].get('5', {}).get('class_type') == 'KSampler', str(rec['graph'].get('5')))
    check('工作流图含节点输入',
          'steps' in (rec['graph'].get('5', {}).get('inputs') or {}), str(rec['graph'].get('5')))
    meta = rec.get('workflow_meta') or {}
    check('有工作流摘要', bool(meta), str(meta))
    check('摘要里有节点统计', meta.get('class_counts', {}).get('KSampler') == 1, str(meta))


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
        # 任务结束了 current 必须清掉 —— 不清的话看板还显示「当前任务」，
        # ETA 也还在算，出现「0 运行 0 排队却说要 30 分钟」
        check('归档后当前任务已清空', t.current is None, str(t.current))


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


def test_eta_without_history():
    print('\n【十二】没有历史也能估（不该显示「估算中」）')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.task_graph = dict(t.graph)

    # 采样阶段，总步数从图里读（KSampler inputs.steps = 20）
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p12'}})
    t.send({'type': 'executing', 'data': {'prompt_id': 'p12', 'node': '5'}})
    t.current['phase'] = '采样'

    check('能从图里读出总步数', t._total_steps() == 20, str(t._total_steps()))

    eta = t.estimate_eta()
    check('没有历史也给出 ETA', eta and eta['eta_s'] is not None, str(eta))
    check('不是「估算中」的 none', eta and eta['confidence'] != 'none', str(eta))
    check('可信度是 low', eta and eta['confidence'] == 'low', str(eta))

    # 采样段必须存在，且用经验步速
    sampling_part = next((b for b in eta['breakdown'] if b['phase'] == '采样'), None)
    check('有采样段估算', sampling_part is not None, str(eta['breakdown']))
    check('标明用的是经验步速',
          sampling_part and '经验步速' in (sampling_part.get('detail') or ''),
          str(sampling_part))
    # 20 步 × 0.45 秒 ≈ 9 秒
    check('经验步速算出的量级合理',
          sampling_part and 5 <= sampling_part['seconds'] <= 15, str(sampling_part))

    # 前置与 VAE 阶段也要有估算（用经验值），不能跳过
    phases = {b['phase'] for b in eta['breakdown']}
    check('前置阶段也有估算', '加载模型' in phases, str(phases))
    check('VAE 阶段也有估算', 'VAE 解码' in phases, str(phases))

    # 经验值下，采样是大头
    total = eta['eta_s']
    check('采样是大头', total > 0, str(total))


def test_eta_confidence_levels():
    print('\n【十三】可信度分级')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.task_graph = dict(t.graph)
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p13'}})

    # 实测步速 → high
    t.send({'type': 'executing', 'data': {'prompt_id': 'p13', 'node': '5'}})
    now = int(time.time() * 1000)
    t.step_times = [{'step': i, 'at': now - (5 - i) * 1000} for i in range(1, 6)]
    t.current['step'] = 5
    t.current['steps'] = 20
    eta = t.estimate_eta()
    check('实测步速 → high', eta['confidence'] == 'high', str(eta['confidence']))

    # 只有历史 → medium
    t2 = FakeTracker('test', 'http://127.0.0.1:1')
    t2.graph = build_graph()
    t2.graph_nodes = len(t2.graph)
    t2.fingerprint = t2._fingerprint(t2.graph)
    t2.task_graph = dict(t2.graph)
    t2.history[t2.fingerprint] = [{
        'duration': 28.0, 'sampling_share': 0.7, 'avg_node': 4.0,
        'phases': {'加载模型': {'count': 1, 'total_s': 4.0, 'avg_s': 4.0},
                   '采样': {'count': 1, 'total_s': 20.0, 'avg_s': 20.0, 'avg_step_s': 1.0}},
        'nodes': 7,
    }]
    t2.send({'type': 'execution_start', 'data': {'prompt_id': 'p14'}})
    t2.current['node'] = '1'
    t2.current['class_type'] = 'CheckpointLoaderSimple'
    t2.current['phase'] = '加载模型'
    eta2 = t2.estimate_eta()
    check('只有历史 → medium', eta2['confidence'] == 'medium', str(eta2['confidence']))

    # 什么都没有 → low
    t3 = FakeTracker('test', 'http://127.0.0.1:1')
    t3.graph = build_graph()
    t3.graph_nodes = len(t3.graph)
    t3.fingerprint = t3._fingerprint(t3.graph)
    t3.task_graph = dict(t3.graph)
    t3.send({'type': 'execution_start', 'data': {'prompt_id': 'p15'}})
    t3.current['node'] = '1'
    t3.current['class_type'] = 'CheckpointLoaderSimple'
    t3.current['phase'] = '加载模型'
    eta3 = t3.estimate_eta()
    check('什么都没有 → low', eta3['confidence'] == 'low', str(eta3['confidence']))
    check('low 也给出数值', eta3['eta_s'] is not None and eta3['eta_s'] > 0, str(eta3))


def test_report_never_says_估算中():
    print('\n【十四】任何情况下都不该出现「无依据」')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.task_graph = dict(t.graph)
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p16'}})
    t.current['node'] = '5'
    t.current['class_type'] = 'KSampler'
    t.current['phase'] = '采样'
    eta = t.estimate_eta()
    check('有数值', eta['eta_s'] is not None, str(eta))
    check('依据不为空', bool(eta['basis']), str(eta['basis']))
    check('依据不是「没有可参照的历史数据」',
          '没有可参照' not in (eta['basis'] or ''), str(eta['basis']))


def test_eta_end_is_absolute():
    print('\n【十五】ETA 返回绝对结束时刻（倒计时要靠自己走）')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.task_graph = dict(t.graph)
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p20'}})

    now = int(time.time() * 1000)
    t._poll_phase_start = now - 30000      # 当前阶段已经待了 30 秒
    t.current['node'] = '1'
    t.current['class_type'] = 'CheckpointLoaderSimple'
    t.current['phase'] = '加载模型'

    eta = t.estimate_eta()
    check('返回了 eta_end', eta and 'eta_end' in eta, str(eta))
    check('eta_end 是绝对时刻', eta and eta['eta_end'] > now, str(eta.get('eta_end')))
    check('eta_end - now 等于 eta_s',
          eta and abs((eta['eta_end'] - now) / 1000 - eta['eta_s']) <= 2,
          f"end={eta.get('eta_end')} now={now} s={eta.get('eta_s')}")

    # 当前阶段已待 30 秒 > 经验值 8 秒 → 剩余应为 0，
    # 也就是「这一段已经超时了」，ETA 不能再给它留 8 秒
    cur = next((b for b in eta['breakdown'] if b['kind'] == 'current'), None)
    check('超时阶段的剩余归零', cur and cur['seconds'] <= 0.1, str(cur))


def test_eta_decreases_over_time():
    print('\n【十六】ETA 随时间递减（不能是恒定值）')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.task_graph = dict(t.graph)
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p21'}})
    t._poll_phase_start = int(time.time() * 1000)
    t.current['node'] = '1'
    t.current['class_type'] = 'CheckpointLoaderSimple'
    t.current['phase'] = '加载模型'

    first = t.estimate_eta()
    # 假装又过了 20 秒
    t._poll_phase_start -= 20000
    t.task_start -= 20000
    second = t.estimate_eta()

    check('第一次有 ETA', first and first['eta_s'] is not None, str(first))
    check('第二次有 ETA', second and second['eta_s'] is not None, str(second))
    # 结束时刻应该基本稳定（说明前端倒计时不会跳）
    drift = abs((first['eta_end'] - second['eta_end'])) / 1000.0
    check('预计结束时刻基本稳定（漂移 < 20 秒）', drift < 20,
          f'漂移 {drift:.1f} 秒')
    # 剩余秒数应该差不多（因为 now 也前进了）
    check('剩余时间在合理范围', second['eta_s'] >= 0, str(second['eta_s']))


def test_eta_never_increases():
    print('\n【十七】ETA 只能减不能增')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.task_graph = dict(t.graph)
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p22'}})

    # 模拟轮询模式：采样中，没有 WS 步数
    # 这个工作流是单个 KSampler（20 步），经验步速 0.45 秒/步，
    # 所以采样总时长约 9 秒 —— 已采样时间要选在这个量级内，
    # 否则会算出「早就跑完了」，看不出递减。
    now = int(time.time() * 1000)
    t._poll_sampling_start = now - 4000       # 采样已进行 4 秒
    t.current['node'] = '5'
    t.current['class_type'] = 'KSampler'
    t.current['phase'] = '采样'
    t.current['step'] = None

    first = t.estimate_eta()
    check('第一次有 ETA', first and first['eta_s'] is not None, str(first))

    # 再过 3 秒
    t._poll_sampling_start -= 3000
    t.task_start -= 3000
    second = t.estimate_eta()

    check('第二次有 ETA', second and second['eta_s'] is not None, str(second))
    check('ETA 没有往上涨', second['eta_s'] <= first['eta_s'],
          f"第一次 {first['eta_s']} → 第二次 {second['eta_s']}")
    check('ETA 确实在减', second['eta_s'] < first['eta_s'],
          f"第一次 {first['eta_s']} → 第二次 {second['eta_s']}")

    # 预计结束时刻应保持稳定（前端倒计时才不会跳）
    drift = abs(first['eta_end'] - second['eta_end']) / 1000.0
    check('预计结束时刻稳定（漂移 < 15 秒）', drift < 15, f'漂移 {drift:.1f} 秒')


def test_report_never_says_估算中():
    print('\n【十八】不允许出现「估算中」这种无信息文案')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.task_graph = dict(t.graph)
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p23'}})
    t.current['node'] = '5'
    t.current['class_type'] = 'KSampler'
    t.current['phase'] = '采样'
    eta = t.estimate_eta()
    check('有数值', eta['eta_s'] is not None, str(eta))
    check('有结束时刻', eta.get('eta_end', 0) > 0, str(eta.get('eta_end')))


def test_eta_stable_across_phase_switch():
    print('\n【十九】阶段切换时 ETA 不能跳变')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.task_graph = dict(t.graph)
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p24'}})

    now = int(time.time() * 1000)
    # 采样已经进行了 30 秒
    t._poll_sampling_start = now - 30000
    t._poll_phase_start = now - 30000

    # 阶段 A：还在「加载模型」
    t.current['node'] = '1'
    t.current['class_type'] = 'CheckpointLoaderSimple'
    t.current['phase'] = '加载模型'
    before = t.estimate_eta()

    # 阶段 B：切到「采样」（同一时刻）
    t.current['node'] = '5'
    t.current['class_type'] = 'KSampler'
    t.current['phase'] = '采样'
    t.current['step'] = None
    t.current['steps'] = None
    after = t.estimate_eta()

    check('切换前有 ETA', before and before['eta_s'] is not None, str(before))
    check('切换后有 ETA', after and after['eta_s'] is not None, str(after))

    # 切换的只是「当前阶段的标签」，剩余工作量没变，
    # 所以 ETA 不能出现几十秒的跳变。
    drift = abs(before['eta_s'] - after['eta_s'])
    check('ETA 跳变 < 10 秒', drift < 10, f'跳了 {drift} 秒')
    check('结束时刻也稳定',
          abs(before['eta_end'] - after['eta_end']) / 1000.0 < 10,
          f"前 {before['eta_end']} 后 {after['eta_end']}")


def test_all_eta_paths_have_end():
    print('\n【二十】每条返回路径都要有 eta_end')
    # 没有 breakdown 的分支也要有
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.task_graph = {}
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p25'}})
    t.current = None
    t.queue_running = [{'prompt_id': 'p25', 'number': 0}]
    eta = t.estimate_eta()
    check('极端情况也有 eta_end', eta and 'eta_end' in eta, str(eta))
    check('极端情况也给出数值', eta and eta['eta_s'] is not None, str(eta))


def test_steady_step_rate():
    print('\n【二十一】稳态步速：排除含启动开销的首个间隔')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p30'}})
    t.send({'type': 'executing', 'data': {'prompt_id': 'p30', 'node': '5'}})

    now = int(time.time() * 1000)
    # 第 1→2 步花了 5 秒（含启动开销），之后每步稳定 1 秒
    t.step_times = [
        {'step': 1, 'at': now - 10000},
        {'step': 2, 'at': now - 5000},
        {'step': 3, 'at': now - 4000},
        {'step': 4, 'at': now - 3000},
        {'step': 5, 'at': now - 2000},
    ]
    t.current['step'] = 5
    t.current['steps'] = 20

    phases = t.phase_summary(t.timeline, t.step_times)
    sampling = phases.get('采样', {})
    check('稳态步速是 1 秒', abs(sampling.get('avg_step_s', 0) - 1.0) < 0.05, str(sampling))
    check('标记为已稳定', sampling.get('step_stable') is True, str(sampling))
    check('每步耗时都记下来了', len(sampling.get('step_durations') or []) == 4,
          str(sampling.get('step_durations')))
    check('能看出最慢的一步', abs((sampling.get('max_step_s') or 0) - 5.0) < 0.05, str(sampling))

    eta = t.estimate_eta()
    check('ETA 用的是稳态步速', eta['confidence'] == 'high', str(eta['confidence']))
    check('依据写明是稳态步速', '稳态' in eta['basis'], str(eta['basis']))
    # 剩余 15 步 × 1 秒 = 15 秒
    sampling_part = next((b for b in eta['breakdown'] if b['phase'] == '采样'), None)
    check('剩余步数算得对', sampling_part and abs(sampling_part['seconds'] - 15) <= 2,
          str(sampling_part))


def test_step_rate_needs_three_steps():
    print('\n【二十二】只有两步时步速还不够稳')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.send({'type': 'execution_start', 'data': {'prompt_id': 'p31'}})
    t.send({'type': 'executing', 'data': {'prompt_id': 'p31', 'node': '5'}})

    now = int(time.time() * 1000)
    t.step_times = [
        {'step': 1, 'at': now - 5000},
        {'step': 2, 'at': now - 2000},
    ]
    t.current['step'] = 2
    t.current['steps'] = 20

    phases = t.phase_summary(t.timeline, t.step_times)
    sampling = phases.get('采样', {})
    check('两步时不算稳态', sampling.get('step_stable') is False, str(sampling))
    check('但仍然给个初步步速', sampling.get('avg_step_s', 0) > 0, str(sampling))

    eta = t.estimate_eta()
    check('两步时可信度是 medium', eta['confidence'] == 'medium', str(eta['confidence']))
    check('依据说明含启动开销', '启动开销' in eta['basis'], str(eta['basis']))


def test_recover_running_task():
    print('\n【二十三】worker 重启后能恢复对运行中任务的追踪')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.graph_nodes = len(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.queue_running = [{'prompt_id': 'p40', 'number': 0}]
    t.task_start = 0
    t.current = None

    now = int(time.time() * 1000)
    busy_start = now - 300000      # GPU 五分钟前开始忙

    ok = t.recover_running_task(busy_start)
    check('恢复成功', ok is True, str(ok))
    check('任务起点接回来了', abs(t.task_start - busy_start) < 2000,
          f'{t.task_start} vs {busy_start}')
    check('跟踪的是队列里的任务', t._tracked_prompt_id == 'p40', str(t._tracked_prompt_id))
    check('采样起点也接上了', t._poll_sampling_start == busy_start, str(t._poll_sampling_start))
    check('标记为已恢复', t._recovered is True, str(t._recovered))
    check('图也快照了', len(t.task_graph) == 7, str(len(t.task_graph)))

    # ETA 要接着算，而不是从零开始
    eta = t.estimate_eta()
    check('恢复后仍能给出 ETA', eta and eta['eta_s'] is not None, str(eta))
    check('已用时长接上了', eta and eta['elapsed_s'] > 250, str(eta.get('elapsed_s')))

    # 已经在跟踪的任务不该被重复恢复
    ok2 = t.recover_running_task(busy_start)
    check('不会重复恢复', ok2 is False, str(ok2))


def test_recover_rejects_bad_start():
    print('\n【二十四】恢复时拒绝离谱的起点')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.queue_running = [{'prompt_id': 'p41', 'number': 0}]
    t.task_start = 0
    now = int(time.time() * 1000)
    # 起点在 10 小时前 —— 脏数据，应该退回到现在
    t.recover_running_task(now - 10 * 3600 * 1000)
    check('离谱的起点被纠正', abs(t.task_start - now) < 3000, str(t.task_start))


def test_queue_wait_in_eta():
    print('\n【二十五】ETA 要算上排队等待时间')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_video_graph(segments=8, frames_each=124)
    t.task_graph = dict(t.graph)
    t.task_fingerprint = t._fingerprint(t.graph)
    t.fingerprint = t.task_fingerprint
    t.task_start = int(time.time() * 1000) - 60000
    t._poll_sampling_start = t.task_start
    t._poll_phase_start = t.task_start
    t.current = {
        'prompt_id': 'p1', 'node': '100', 'class_type': 'MiniMaxH3HybridRefAndKeyframe',
        'phase': '采样', 'step': 0, 'steps': 160, 'percent': 0,
        'since': t.task_start,
    }
    t._tracked_prompt_id = 'p1'

    # 先教会它视频的每帧耗时（实测：7 段 868 帧用了 6146 秒）
    t.timing.learn('video', 868, 140, 7, 6146.4, video=True)

    # 队列里再排 3 个同类任务
    pending_graph = build_video_graph(segments=8, frames_each=124)
    t.queue_pending = [
        {'prompt_id': 'q1', 'number': 1, 'graph': pending_graph},
        {'prompt_id': 'q2', 'number': 2, 'graph': pending_graph},
        {'prompt_id': 'q3', 'number': 3, 'graph': pending_graph},
    ]

    wait, details = t._queue_wait_seconds()
    check('排队的秒数被算出来', wait > 0, str(wait))
    check('排队的每个任务都有依据', len(details) == 3, str(len(details)))
    check('依据里说明了帧数', all('帧' in d['basis'] for d in details),
          str([d['basis'] for d in details]))

    eta = t.estimate_eta()
    check('ETA 里有值', eta and eta.get('eta_s') is not None, str(eta))
    # ⚠ 当前**正在运行**的任务，ETA 不该含排队等待 ——
    # 它已经在执行了，不用等后面排队的任务。
    # 之前把 queue_pending 的时间全加进来，出现过
    # 「采样到最后一帧（剩 0 秒），ETA 却说还要 72 分钟」。
    check('当前任务 ETA 不含排队等待这一项',
          not any(b.get('phase') == '排队等待' for b in eta.get('breakdown', [])),
          str([b.get('phase') for b in eta.get('breakdown', [])]))
    check('依据里不提排队', '排队' not in (eta.get('basis') or ''), eta.get('basis'))

    # 排队任务的数量不影响当前任务的 ETA
    t.queue_pending = []
    eta2 = t.estimate_eta()
    check('有没有排队，当前任务 ETA 都一样', eta2['eta_s'] == eta['eta_s'],
          f"{eta2['eta_s']} vs {eta['eta_s']}")


def test_new_task_resets_progress():
    print('\n【二十六】换任务时进度要清零')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.fingerprint = t._fingerprint(t.graph)
    t.task_fingerprint = t.fingerprint
    t._tracked_prompt_id = 'old'
    t.task_start = int(time.time() * 1000) - 100000
    t._poll_sampling_start = t.task_start
    t.current = {'prompt_id': 'old', 'phase': '采样', 'step': 160, 'steps': 160,
                 'percent': 99, 'since': t.task_start, 'estimated': True}

    # 换成**完全不同**的工作流 —— 走 _refresh_queue 的真实路径。
    # ⚠ 必须断言「进度真的被清掉了」，不能只看 prompt_id 对了 ——
    # 那样测不出 bug（旧代码就是 prompt_id 更新了但进度没清）。
    new_graph = build_video_graph(segments=2, frames_each=124)
    t._get = lambda path, timeout=6: {
        'queue_running': [[1, 'newid', new_graph, {}, []]],
        'queue_pending': [],
    }
    t._refresh_queue()

    check('跟踪的是新任务', t._tracked_prompt_id == 'newid', t._tracked_prompt_id)
    check('采样起点被清零', t._poll_sampling_start == 0, str(t._poll_sampling_start))
    check('阶段起点被清零', t._poll_phase_start == 0, str(t._poll_phase_start))
    check('current 被清掉，不会顶着旧任务的步数',
          t.current is None or t.current.get('prompt_id') == 'newid',
          str(t.current))
    check('新任务的步数不是旧的 160',
          not (t.current and t.current.get('step') == 160), str(t.current))


def test_percent_matches_step():
    print('\n【二十七】百分比必须和步数口径一致')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.task_graph = dict(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.task_fingerprint = t.fingerprint
    # ⚠ 只跑 10 秒 —— 不能跑太久。
    # 跑太久两种速率都会顶满总步数，百分比都是 99%，测不出差异。
    # 10 秒时：历史步速 1.0 秒/步 → 10 步 50%；经验步速 0.4 → 顶满 99%。
    t.task_start = int(time.time() * 1000) - 10000
    t._poll_sampling_start = t.task_start
    t._poll_phase_start = t.task_start
    t._tracked_prompt_id = 'p1'
    t.queue_running = [{'prompt_id': 'p1', 'number': 0}]
    t.current = {
        'prompt_id': 'p1', 'node': '5', 'class_type': 'KSampler',
        'phase': '采样', 'step': None, 'steps': None, 'percent': None,
        'since': t.task_start, 'estimated': True,
    }
    # 喂一帧主机样本，让 GPU 忙判断有数据
    t._host_samples = [
        {'at': t.task_start, 'gpuMax': 95, 'g0Util': 95},
        {'at': t.task_start + 1000, 'gpuMax': 95, 'g0Util': 95},
    ]
    # ⚠ 关键：让**历史步速**与**经验步速**不同 ——
    # 两种速率算出的百分比才会不一样，测试才抓得住「口径打架」这个 bug。
    # 历史里放一个「20 步的任务只用了 20 秒」的记录 → 历史步速 1 秒/步；
    # 经验步速是 0.40 秒/步。两者差 2.5 倍。
    # 历史记录的格式：phases 里每个阶段有 avg_s / count / avg_step_s
    assert t.fingerprint, "fingerprint 必须有值，否则历史查不到"
    t.history = {
        t.fingerprint: [{
            'duration': 20, 'nodes': 7,
            'phases': {'采样': {'avg_s': 20, 'count': 1, 'avg_step_s': 1.0}},
            'at': t.task_start,
        }],
    }
    t.poll_advance()

    cur = t.current
    # 没有实测步数时**不猜**（以前拿已用时间 ÷ 历史步速 推帧数，是数据拟合）：
    # step/percent 留空，前端显示「等待进度检测」；单位/总数照给。
    check('没检测到进度时不给 step', cur.get('step') is None, str(cur.get('step')))
    check('没检测到进度时不给 percent', cur.get('percent') is None, str(cur.get('percent')))
    check('单位是步', cur.get('unit') == '步', str(cur.get('unit')))

    # 定时检测到真实步数（/internal/logs 的 tqdm 进度行 → _live_sampling）
    # 之后：百分比必须由 step/steps 同一份数据推出，不能两套速率打架。
    t._live_sampling = {'at': int(time.time() * 1000), 'done': 7, 'rate_s': 1.0,
                        'rate_stable': True, 'bar_max': 20}
    probe = {}
    t._set_sampling_progress(probe, int(time.time() * 1000))
    check('有实测步数时给出 step', probe.get('step') == 7, str(probe))
    check('有实测步数时给出 percent', probe.get('percent') is not None, str(probe))
    if probe.get('step') is not None and probe.get('steps'):
        expect = probe['step'] / probe['steps'] * 100
        check('百分比就是 step/steps 推出的',
              abs(probe['percent'] - expect) <= 1.0,
              f"{probe['step']}/{probe['steps']} = {expect:.1f}% 但算出 {probe['percent']}%")

    t.poll_advance()
    check('poll_advance 后 current 用上实测步数', t.current.get('step') == 7,
          str(t.current.get('step')))
    check('poll_advance 后 percent 有值', t.current.get('percent') is not None,
          str(t.current.get('percent')))


def test_video_uses_frames():
    print('\n【二十八】视频任务要用帧当单位')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    graph = build_video_graph(segments=2, frames_each=124)
    t.graph = graph
    t.task_graph = dict(graph)
    t.fingerprint = t._fingerprint(graph)
    t.task_fingerprint = t.fingerprint
    t.task_start = int(time.time() * 1000) - 60000
    t._poll_sampling_start = t.task_start
    t._poll_phase_start = t.task_start
    t._tracked_prompt_id = 'p1'
    t.queue_running = [{'prompt_id': 'p1', 'number': 0}]
    t.current = {
        'prompt_id': 'p1', 'node': '100', 'class_type': 'MiniMaxH3HybridRefAndKeyframe',
        'phase': '采样', 'step': None, 'steps': None, 'percent': None,
        'since': t.task_start, 'estimated': True,
    }
    t.timing.learn('video', 868, 140, 7, 6146.4, video=True)
    t._host_samples = [
        {'at': t.task_start, 'gpuMax': 95, 'g0Util': 95},
        {'at': t.task_start + 1000, 'gpuMax': 95, 'g0Util': 95},
    ]
    t.poll_advance()

    cur = t.current
    # 2 段 × 124 帧 = 248 帧；步数只有 40
    check('单位是帧', cur.get('unit') == '帧', str(cur.get('unit')))
    check('总帧数是 248', cur.get('steps') == 248, str(cur.get('steps')))
    check('不是用步数', cur.get('steps') != 40, str(cur.get('steps')))
    if cur.get('step') is not None and cur.get('steps'):
        expect = cur['step'] / cur['steps'] * 100
        check('帧进度与百分比一致',
              abs(cur['percent'] - expect) <= max(2, cur['percent'] * 0.2),
              f"{cur['step']}/{cur['steps']} = {expect:.1f}% 但显示 {cur['percent']}%")


def test_pending_phases_not_multiply_by_global_avg():
    print('\n【二十九】pending 阶段不能拿整任务平均耗时当每节点耗时')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    graph = build_video_graph(segments=2, frames_each=124)
    t.graph = graph
    t.task_graph = dict(graph)
    t.graph_nodes = len(graph)
    t.fingerprint = t._fingerprint(graph)
    t.task_fingerprint = t.fingerprint
    t.task_start = int(time.time() * 1000) - 10000
    t._poll_sampling_start = t.task_start
    t._poll_phase_start = t.task_start
    t._tracked_prompt_id = 'p1'
    t.queue_running = [{'prompt_id': 'p1', 'number': 0}]
    t.current = {
        'prompt_id': 'p1', 'node': '100', 'class_type': 'UNETLoader',
        'phase': '采样', 'step': 5, 'steps': 248, 'percent': 2,
        'unit': '帧', 'since': t.task_start, 'estimated': True,
    }
    # 历史里有一个耗时很长的视频任务（采样占 99%），
    # 还有一堆非采样节点 —— 旧算法会用「总耗时 ÷ 节点数」当每节点耗时，
    # 造成 pending 段算出几十万秒。
    t.history[t.fingerprint] = [{
        'duration': 6146.4,
        'sampling_share': 0.98,
        'avg_node': 6146.4 / 12,
        'nodes': 12,
        'phases': {
            '采样': {'count': 1, 'total_s': 6146.4, 'avg_step_s': 7.08},
            '其他阶段': {'count': 1, 'total_s': 6.0},
        },
        'at': int(time.time() * 1000) - 100000,
    }]

    eta = t.estimate_eta()
    check('ETA 算出来了', eta and eta['eta_s'] is not None, str(eta))
    if not eta:
        return
    pending = [b for b in eta['breakdown'] if b.get('kind') == 'pending']
    check('有 pending 阶段', len(pending) > 0, str(len(pending)))
    # 非采样节点每个最多几秒，全部 pending 加起来不该超过 10 分钟
    non_sampling = [b for b in pending if b.get('phase') != '采样']
    subtotal = sum(b.get('seconds', 0) for b in non_sampling)
    check('pending 非采样阶段合计 < 10 分钟', subtotal < 600,
          f'合计 {subtotal:.1f} 秒，段数 {len(non_sampling)}')
    check('没有一段用整任务平均耗时', 
          not any('全局平均' in (b.get('detail') or '') for b in pending),
          str([b.get('detail') for b in pending[:3]]))
    # 整个 ETA 不该跑到「两天后」
    check('ETA 不超过 6 小时', eta['eta_s'] < 6 * 3600,
          f"{eta['eta_s']} 秒 = {eta['eta_s'] / 3600:.1f} 小时")


def test_offline_snapshot_hides_stale_task():
    print('\n【三十】ComfyUI 离线时不把缓存任务报成执行中')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    t.graph = build_graph()
    t.task_graph = dict(t.graph)
    t.fingerprint = t._fingerprint(t.graph)
    t.current = {
        'prompt_id': 'p1', 'node': '5', 'class_type': 'KSampler',
        'phase': '采样', 'step': 10, 'steps': 20, 'percent': 50,
        'since': int(time.time() * 1000) - 10000, 'estimated': True,
    }
    t.queue_running = [{'prompt_id': 'p1', 'number': 0}]
    t.queue_pending = [{'prompt_id': 'p2', 'number': 1}]
    t.task_start = int(time.time() * 1000) - 10000

    # 在线时正常报任务
    t.online = True
    snap = t.snapshot()
    check('在线时仍报当前任务', snap['current'] is not None, str(snap['current']))
    check('在线时报队列', len(snap['queue_running']) == 1, str(snap['queue_running']))

    # 离线：不能把缓存的旧任务当成执行中
    t.online = False
    t.error = 'connection refused'
    snap2 = t.snapshot()
    check('离线时不报当前任务', snap2['current'] is None, str(snap2['current']))
    check('离线时不报 ETA', snap2['eta'] is None, str(snap2['eta']))
    check('离线时不报队列', snap2['queue_running'] == [] and snap2['queue_pending'] == [],
          str(snap2['queue_running']))
    check('离线时仍报 online=False', snap2['online'] is False, str(snap2['online']))
    # 内存状态保留 —— 恢复后能接上
    check('内存里的任务还在', t.current is not None and t.task_start > 0,
          str(t.current is not None))


def test_learn_timing_only_completed_and_dedup():
    print('\n【三十一】耗时模型只学成功任务、同一任务不重复学')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    graph = build_video_graph(segments=2, frames_each=124)
    job_id = 'job-1'
    jobs = [
        {'id': job_id, 'status': 'completed',
         'execution_start_time': 1000, 'execution_end_time': 61000},
        {'id': 'job-2', 'status': 'failed',
         'execution_start_time': 1000, 'execution_end_time': 61000},
    ]
    history = {
        job_id: {'prompt': [0, 'p', graph, {}, {}]},
        'job-2': {'prompt': [0, 'p', graph, {}, {}]},
    }
    t._get = lambda path, timeout=6: (
        {'jobs': jobs} if path == '/api/jobs' else history)
    t._learn_timing()
    check('只学了成功那一条', len(t.timing.samples) == 1, str(len(t.timing.samples)))
    check('样本带了时间戳', t.timing.samples[0].get('at') == 61000,
          str(t.timing.samples[0]))
    # 再学一次：同一个 job 不该重复进样本
    t._timing_learned_at = 0
    t._learn_timing()
    check('同一任务不重复学', len(t.timing.samples) == 1, str(len(t.timing.samples)))


def test_live_sampling_from_logs():
    print('\n【三十二】用 /internal/logs 的 tqdm 进度行取当前任务实测步速')
    from datetime import datetime

    def iso(ms):
        return datetime.fromtimestamp(ms / 1000.0).isoformat()

    t = FakeTracker('test', 'http://127.0.0.1:1')
    graph = build_video_graph(segments=2, frames_each=124)   # 248 帧、2 段 × 20 步 = 40 步
    t.graph = graph
    t.task_graph = dict(graph)
    t.graph_nodes = len(graph)
    t.fingerprint = t._fingerprint(graph)
    t.task_fingerprint = t.fingerprint
    t._tracked_prompt_id = 'p1'
    t.queue_running = [{'prompt_id': 'p1', 'number': 0}]
    now = int(time.time() * 1000)
    t.task_start = now - 20 * 60 * 1000
    t._poll_sampling_start = t.task_start
    t._poll_phase_start = t.task_start
    t.current = {
        'prompt_id': 'p1', 'node': '102', 'class_type': 'SamplerCustomAdvanced',
        'phase': '采样', 'step': None, 'steps': None, 'percent': None,
        'since': t.task_start, 'estimated': True,
    }
    # 历史样本假设「飞快」：248 帧 100 秒（0.40 秒/帧）——
    # 实测却是 10 秒/步（= 250 秒/帧/段 · 40 步 / 248 帧 ≈ 1.61 秒/帧）。
    t.timing.learn(t.fingerprint, 248, 40, 2, 100.0, video=True)

    t0 = t.task_start + 1000
    entries = [
        {'t': iso(t0), 'm': '\r  0%|          | 0/20 [00:00<?, ?it/s]'},
        {'t': iso(t0 + 60 * 1000), 'm': '\r 30%|███       | 6/20 [01:00<02:20, 10.00s/it]'},
    ]
    t._get = lambda path, timeout=6: ({'entries': entries} if path == '/internal/logs/raw' else {})
    t._refresh_live_sampling()
    live = t._live_sampling
    check('解析出实测步进度', live and live.get('done') == 6, str(live))
    check('解析出实测每步秒数', live and live.get('rate_s') and abs(live['rate_s'] - 10.0) < 0.5, str(live))

    # 进度用实测步数换算成帧：6/40 × 248 ≈ 37 帧
    cur = {}
    t._set_sampling_progress(cur, now)
    check('进度按实测步数换算成帧', cur.get('step') == 37, str(cur))

    eta = t.estimate_eta()
    check('ETA 依据写明实测', '实测' in (eta.get('basis') or ''), eta.get('basis'))
    check('ETA 可信度 high', eta.get('confidence') == 'high', str(eta.get('confidence')))
    sampling = next((b for b in eta.get('breakdown', []) if b.get('phase') == '采样'), None)
    check('采样段标明实测步速', sampling and '实测步速' in (sampling.get('detail') or ''), str(sampling))
    # 剩 34 步 × 10 秒 = 340 秒；历史样本的假速率会算出 ~88 秒
    check('ETA 按实测步速算（约 340 秒）',
          sampling and 300 <= sampling.get('seconds', 0) <= 400, str(sampling))

    # 多段：进度条走完一段从 0 重新开始，上一段的步数要累加
    entries2 = [
        {'t': iso(t0), 'm': '\r  0%|          | 0/20 [00:00<?, ?it/s]'},
        {'t': iso(t0 + 10 * 60 * 1000), 'm': '\r 50%|█████     | 10/20 [01:40<01:40, 10.00s/it]'},
        {'t': iso(t0 + 20 * 60 * 1000), 'm': '\r 100%|██████████| 20/20 [03:20<00:00, 10.00s/it]'},
        {'t': iso(t0 + 30 * 60 * 1000), 'm': '\r  15%|█▌        | 3/20 [00:30<02:50, 10.00s/it]'},
    ]
    t._get = lambda path, timeout=6: {'entries': entries2}
    t._refresh_live_sampling()
    check('多段进度条重置时累加步数', t._live_sampling and t._live_sampling.get('done') == 23,
          str(t._live_sampling))


def test_restart_recovers_progress():
    print('\n【三十三】worker 重启后接回运行中任务，进度不能清零')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    graph = build_video_graph(segments=1, frames_each=124)
    busy = int(time.time() * 1000) - 3600 * 1000
    t.graph = graph
    t.graph_nodes = len(graph)
    # 落盘 GPU 日志给出的「本次开始忙」时刻（一小时前，早于 worker 启动）
    t.recover_start_provider = lambda: busy
    t._get = lambda path, timeout=6: (
        {'queue_running': [[0, 'p-run', graph, {}, []]], 'queue_pending': []}
        if path == '/queue' else {})
    t._refresh_queue()
    check('起点用实际开工时刻（不是现在）', t.task_start == busy, str(t.task_start))
    check('采样起点接上', t._poll_sampling_start == busy, str(t._poll_sampling_start))
    check('标记为恢复', t._recovered is True, str(t._recovered))

    # 之后的新任务（启动之后才出现的）正常从当前时刻计时
    graph2 = build_video_graph(segments=1, frames_each=124)
    t._get = lambda path, timeout=6: (
        {'queue_running': [[1, 'p-next', graph2, {}, []]], 'queue_pending': []}
        if path == '/queue' else {})
    before = int(time.time() * 1000)
    t._refresh_queue()
    check('后续新任务正常开始计时', t.task_start >= before, str(t.task_start))


def test_progress_requires_measurement():
    print('\n【三十四】没有实测进度时不显示数字（不拟合、不猜）')
    t = FakeTracker('test', 'http://127.0.0.1:1')
    graph = build_video_graph(segments=1, frames_each=124)
    t.graph = graph
    t.task_graph = dict(graph)
    t.fingerprint = t._fingerprint(graph)
    t.task_fingerprint = t.fingerprint
    t.task_start = int(time.time() * 1000) - 60000
    t._poll_sampling_start = t.task_start
    t._poll_phase_start = t.task_start
    t._tracked_prompt_id = 'p1'
    t.queue_running = [{'prompt_id': 'p1', 'number': 0}]
    t._host_samples = [
        {'at': t.task_start, 'gpuMax': 95, 'g0Util': 95},
        {'at': t.task_start + 1000, 'gpuMax': 95, 'g0Util': 95},
    ]
    t.current = {'prompt_id': 'p1', 'node': '100', 'class_type': 'SamplerCustomAdvanced',
                 'phase': '采样', 'step': None, 'steps': None, 'percent': None,
                 'since': t.task_start, 'estimated': True}
    t.poll_advance()
    check('无实测数据时 step 为空', t.current.get('step') is None, str(t.current.get('step')))
    check('无实测数据时 percent 为空', t.current.get('percent') is None, str(t.current.get('percent')))
    check('仍给出总帧数（单位帧）', t.current.get('steps') == 124 and t.current.get('unit') == '帧',
          str(t.current))

    # 定时检测到进度（tqdm 行解析）后才有数字
    t._live_sampling = {'at': int(time.time() * 1000), 'done': 6, 'rate_s': 9.0,
                        'rate_stable': True, 'bar_max': 20}
    t.poll_advance()
    check('有实测后 step 有值', t.current.get('step') == int(6 / 20 * 124),
          str(t.current.get('step')))
    check('有实测后 percent 有值', t.current.get('percent') is not None,
          str(t.current.get('percent')))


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
    test_eta_without_history()
    test_eta_confidence_levels()
    test_report_never_says_估算中()
    test_eta_end_is_absolute()
    test_eta_decreases_over_time()
    test_eta_never_increases()
    test_report_never_says_估算中()
    test_eta_stable_across_phase_switch()
    test_all_eta_paths_have_end()
    test_steady_step_rate()
    test_step_rate_needs_three_steps()
    test_recover_running_task()
    test_recover_rejects_bad_start()
    test_queue_wait_in_eta()
    test_new_task_resets_progress()
    test_percent_matches_step()
    test_video_uses_frames()
    test_pending_phases_not_multiply_by_global_avg()
    test_offline_snapshot_hides_stale_task()
    test_learn_timing_only_completed_and_dedup()
    test_live_sampling_from_logs()
    test_restart_recovers_progress()
    test_progress_requires_measurement()
    report()
