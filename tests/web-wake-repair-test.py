"""13080 token 自动修复：读最新 token、换 cookie、守护自愈。"""
import os, sys, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'mcp'))
import web_wake

class TestWebWakeRepair(unittest.TestCase):
    def test_auto_repair_function(self):
        self.assertTrue(hasattr(web_wake, 'repair_loop'))
        self.assertTrue(hasattr(web_wake, '_repair_docker_link'))
        self.assertTrue(callable(web_wake.session_container))
        self.assertEqual(web_wake.session_container('session-5a6f4b23-146f-4024-a820-38382adf6433'), 'dsh-news-studio')
        self.assertEqual(web_wake.session_container('session-ed24da83-dae3-48f3-848f-07d375ab80e8'), 'dsh-docker')
        self.assertTrue(callable(web_wake.docker_base))
        self.assertIn(':3080', web_wake.docker_base())
    def test_repair_works_now(self):
        ok, msg = web_wake._repair_docker_link()
        self.assertTrue(ok, msg)
        ok2, msg2 = web_wake.notify(
            'session-ed24da83-dae3-48f3-848f-07d375ab80e8',
            '13080 自动修复自测', timeout=15)
        self.assertTrue(ok2, msg2)
    def test_news_container_resolution(self):
        self.assertIn(':3080', web_wake.container_base('dsh-news-studio'))
        self.assertTrue(web_wake.container_tokens('dsh-news-studio'))
    def test_daemon_started_in_task_core(self):
        src = open(os.path.join(ROOT, 'mcp', 'task_core.py'), encoding='utf-8').read()
        self.assertIn('web_wake.repair_loop', src)

if __name__ == '__main__':
    unittest.main(verbosity=2)
