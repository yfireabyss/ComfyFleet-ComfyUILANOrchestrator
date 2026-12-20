"""worker 任务队列相关逻辑测试（本地 stub serv + stub ComfyUI，不依赖真实 GPU/服务）。"""
import json
import os
import sys
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'worker'))
import task_queue  # noqa: E402
import comfy_restart  # noqa: E402


class Stub:
    def __init__(self):
        self.calls = []          # (method, path, body)
        self.routes = {}         # path -> handler(body) -> dict/list or None
        self.files = {}          # /view?filename=xxx 返回的原始字节（模拟 ComfyUI 产物文件）
        self.comfy_base = ''
        outer = self

        class H(BaseHTTPRequestHandler):
            def _read(self):
                n = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(n) if n else b''
                try:
                    return json.loads(raw.decode() or '{}')
                except Exception:
                    return raw

            def _send(self, code, obj):
                data = json.dumps(obj).encode() if obj is not None else b''
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                p = urllib.parse.urlparse(self.path)
                outer.calls.append(('GET', p.path, p.query))
                # /view：按 filename 返回原始文件字节（worker 下载产物用）
                if p.path == '/view':
                    fn = (urllib.parse.parse_qs(p.query).get('filename') or [''])[0]
                    data = outer.files.get(fn, b'')
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/octet-stream')
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                h = outer.routes.get(p.path) or outer.routes.get('*')
                res = h({}, p) if h else {}
                self._send(200, res)

            def do_PUT(self):
                p = urllib.parse.urlparse(self.path)
                n = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(n) if n else b''
                outer.calls.append(('PUT', p.path, (p.query, raw)))
                self._send(200, {'ok': True})

            def do_POST(self):
                p = urllib.parse.urlparse(self.path)
                body = self._read()
                outer.calls.append(('POST', p.path, body))
                h = outer.routes.get(p.path) or outer.routes.get('*')
                res = h(body, p) if h else {}
                self._send(200, res if res is not None else {})

            def log_message(self, *a):
                return

        self.srv = ThreadingHTTPServer(('127.0.0.1', 0), H)
        self.port = self.srv.server_address[1]
        self.base = f'http://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.srv.shutdown()


class WorkerQueueTest(unittest.TestCase):
    def setUp(self):
        self.serv = Stub()
        self.comfy = Stub()      # 5060ti 的 ComfyUI stub
        self.comfy2 = Stub()     # 4070 的 ComfyUI stub（默认空队列）
        self.comfy2.routes['/queue'] = lambda b, p: {'queue_running': [], 'queue_pending': []}
        self.old_instances = comfy_restart._instances
        self.old_restarting = comfy_restart.is_restarting
        self.old_open = comfy_restart._port_open
        comfy_restart._instances = lambda: {'5060ti': {'port': self.comfy.port, 'dir': '/tmp', 'cuda': '1'},
                                             '4070': {'port': self.comfy2.port, 'dir': '/tmp', 'cuda': '0'}}
        comfy_restart.is_restarting = lambda inst: False
        comfy_restart._port_open = lambda port: True
        task_queue._ACTIVE.clear(); task_queue._PROMPT_MAP.clear(); task_queue._CLAIMING.clear()

    def tearDown(self):
        comfy_restart._instances = self.old_instances
        comfy_restart.is_restarting = self.old_restarting
        comfy_restart._port_open = self.old_open
        self.serv.stop(); self.comfy.stop(); self.comfy2.stop()

    def _paths(self, stub, method=None):
        return [(m, p) for m, p, _ in stub.calls if (method is None or m == method)]

    def test_poll_cancel_commands_interrupts_and_reports(self):
        self.serv.routes['/api/worker/cancel-commands'] = lambda b, p: {'commands': [
            {'id': 7, 'worker': '10600', 'instance': '5060ti', 'task_id': 12, 'comfy_prompt_id': 'pid-abc'}]}
        status = []
        self.serv.routes['/api/worker/cancel-commands/status'] = lambda b, p: (status.append(b) or {})
        with task_queue._LOCK:
            task_queue._ACTIVE['5060ti'] = {'task_id': 12, 'comfy_prompt_id': 'pid-abc', 'port': self.comfy.port}
            task_queue._PROMPT_MAP['pid-abc'] = {'task_id': 12}
        task_queue.poll_cancel_commands(self.serv.base, '10600')
        paths = self._paths(self.comfy)
        self.assertIn(('POST', '/queue'), paths)          # 删排队
        self.assertIn(('POST', '/interrupt'), paths)      # 中断运行
        self.assertEqual(status[0]['status'], 'done')
        self.assertEqual(status[0]['id'], 7)
        self.assertNotIn('5060ti', task_queue._ACTIVE)    # 清映射
        self.assertNotIn('pid-abc', task_queue._PROMPT_MAP)

    def test_scan_deletes_unknown_pending_and_adopts_unknown_running(self):
        self.comfy.routes['/queue'] = lambda b, p: {
            'queue_pending': [[1, 'pend-unknown', {}, {}, []]],
            'queue_running': [[2, 'run-unknown', {'1': {'inputs': {'filename_prefix': 'video/MyFairy_v001'}}}, {}, []]],
        }
        known_ids = []
        self.serv.routes['/api/worker/queue-known'] = lambda b, p: (known_ids.append(p.query) or {'known': {}})
        adopted = []
        self.serv.routes['/api/queue-tasks/adopt'] = lambda b, p: (adopted.append(b) or {'ok': True, 'id': 99})
        task_queue.scan_gpu_queues(self.serv.base, '10600')
        # pending unknown 被删除
        dels = [body for m, path, body in self.comfy.calls if m == 'POST' and path == '/queue']
        self.assertTrue(any('pend-unknown' in json.dumps(b) for b in dels), dels)
        # running unknown 被 adopt（含标题与 prompt）
        self.assertEqual(len(adopted), 1, adopted)
        self.assertEqual(adopted[0]['comfy_prompt_id'], 'run-unknown')
        self.assertEqual(adopted[0]['title'], 'MyFairy_v001')
        self.assertEqual(adopted[0]['instance'], '5060ti')

    def test_scan_known_running_untouched_and_withdrawn_interrupted(self):
        self.comfy.routes['/queue'] = lambda b, p: {
            'queue_pending': [],
            'queue_running': [[1, 'run-known', {}, {}, []], [2, 'run-withdrawn', {}, {}, []]],
        }
        self.serv.routes['/api/worker/queue-known'] = lambda b, p: {'known': {
            'run-known': {'task_id': 1, 'status': 'running'},
            'run-withdrawn': {'task_id': 2, 'status': 'withdrawn'},
        }}
        adopted = []
        self.serv.routes['/api/queue-tasks/adopt'] = lambda b, p: (adopted.append(b) or {'ok': True})
        task_queue.scan_gpu_queues(self.serv.base, '10600')
        self.assertEqual(adopted, [])
        interrupts = [body for m, path, body in self.comfy.calls if m == 'POST' and path == '/interrupt']
        self.assertTrue(any('run-withdrawn' in json.dumps(b) for b in interrupts), interrupts)

    def test_on_instance_down_reports_fail_and_clears(self):
        results = []
        self.serv.routes['/api/queue-tasks/12/result'] = lambda b, p: (results.append(b) or {})
        with task_queue._LOCK:
            task_queue._ACTIVE['5060ti'] = {'task_id': 12, 'comfy_prompt_id': 'pid-x', 'port': 1}
            task_queue._PROMPT_MAP['pid-x'] = {'task_id': 12}
        task_queue.on_instance_down('5060ti', self.serv.base, 'ComfyUI 挂了')
        self.assertEqual(results[0]['ok'], False)
        self.assertIn('ComfyUI 挂了', results[0]['error'])
        self.assertNotIn('5060ti', task_queue._ACTIVE)
        self.assertNotIn('pid-x', task_queue._PROMPT_MAP)

    def test_recover_on_start_reattach_vs_requeue(self):
        self.serv.routes['/api/worker/queue-running'] = lambda b, p: {'tasks': [
            {'id': 12, 'instance': '5060ti', 'comfy_prompt_id': 'pid-live', 'status': 'running'},
            {'id': 17, 'instance': '4070', 'comfy_prompt_id': 'pid-gone', 'status': 'running'},
        ]}
        self.comfy.routes['/queue'] = lambda b, p: {'queue_running': [[1, 'pid-live', {}, {}, []]], 'queue_pending': []}
        results = []
        self.serv.routes['/api/queue-tasks/17/result'] = lambda b, p: (results.append(b) or {})
        task_queue.recover_on_start(self.serv.base, '10600')
        # pid-live 重新挂接（不重排）
        self.assertIn('5060ti', task_queue._ACTIVE)
        self.assertEqual(task_queue._ACTIVE['5060ti']['task_id'], 12)
        self.assertIn('pid-live', task_queue._PROMPT_MAP)
        # pid-gone 上报失败 → serv 退回重排
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['ok'], False)
        self.assertNotIn('4070', task_queue._ACTIVE)


    def test_on_comfy_done_collects_audio_and_files_artifacts(self):
        """speech 节点：audio（TTS wav）与 files（ASR txt）都要上传成任务产物。"""
        self.comfy.routes['/history/pid-speech'] = lambda b, p: {'pid-speech': {
            'status': {'status_str': 'success', 'messages': []},
            'outputs': {
                '1': {'audio': [{'filename': 'tts_x.wav', 'subfolder': 'speech', 'type': 'output'}]},
                '2': {'text': ['测试语音合成。'],
                      'files': [{'filename': 'asr_x.txt', 'subfolder': 'speech', 'type': 'output'}]},
            },
        }}
        self.comfy.files['tts_x.wav'] = b'RIFFfake-wav'
        self.comfy.files['asr_x.txt'] = '测试语音合成。\n'.encode('utf-8')
        results = []
        self.serv.routes['/api/queue-tasks/12/result'] = lambda b, p: (results.append(b) or {})
        with task_queue._LOCK:
            task_queue._ACTIVE['5060ti'] = {'task_id': 12, 'comfy_prompt_id': 'pid-speech',
                                            'port': self.comfy.port, 'worker': '10600', 'instance': '5060ti'}
            task_queue._PROMPT_MAP['pid-speech'] = {'task_id': 12, 'comfy_prompt_id': 'pid-speech',
                                                    'port': self.comfy.port, 'worker': '10600', 'instance': '5060ti'}
        task_queue.on_comfy_done({'prompt_id': 'pid-speech', 'comfy_history': {}}, self.serv.base)
        puts = [(urllib.parse.parse_qs(body[0]), body[1]) for m, path, body in self.serv.calls if m == 'PUT']
        kinds = {q.get('kind', [''])[0]: raw for q, raw in puts}
        self.assertIn('audio', kinds, puts)
        self.assertIn('files', kinds, puts)
        self.assertEqual(kinds['audio'], b'RIFFfake-wav')
        self.assertEqual(kinds['files'].decode('utf-8'), '测试语音合成。\n')
        self.assertEqual(results[-1]['ok'], True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
