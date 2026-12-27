"""失败通知必须带真实原因并回写 wake_status。"""
import os, sys, re, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
class TestFailureFeedback(unittest.TestCase):
    def test_worker_log_tail_fallback(self):
        src = open(os.path.join(ROOT, 'worker', 'task_queue.py'), encoding='utf-8').read()
        self.assertIn('def _log_error_tail(', src)
        self.assertIn('/internal/logs/raw', src)
        self.assertIn('_error_text(status) or _log_error_tail(port, pid)', src)
    def test_server_notification_detail_and_receipt(self):
        src = open(os.path.join(ROOT, 'src', 'server.js'), encoding='utf-8').read()
        self.assertIn('失败原因：', src)
        self.assertIn('taskStore.setQueueWake(Number(taskId)', src)
        self.assertIn('b?.error || r.error', src)
    def test_mcp_docs(self):
        core = open(os.path.join(ROOT, 'mcp', 'task_core.py'), encoding='utf-8').read()
        rules = open(os.path.join(ROOT, 'rules', 'mcp-rules.md'), encoding='utf-8').read()
        self.assertIn('具体失败原因', core)
        self.assertIn('失败必回告原对话', rules)
        self.assertRegex(rules, r'version: \d{4}\.\d{2}\.\d{2}-\d+')
if __name__ == '__main__':
    unittest.main(verbosity=2)
