"""conversation_host（对话所属主机）记录与唤醒路由测试。

背景（2026-12-25）：用户同时有宿主 DSH（3080）和 dsh-docker 容器（13081）两套会话。
只记 conversation_id 无法唤醒容器里的对话。现在任务记录 conversation_host ∈ {'host','docker'}。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "mcp"))


class TestConversationHost(unittest.TestCase):
    def test_conversation_map_tracks_host(self):
        import conversation_map as cm
        src = open(cm.__file__, encoding='utf-8').read()
        self.assertIn('"docker"', src)
        self.assertIn('"host"', src)
        self.assertIn('conversation_host', src)
        root_tags = [h for h, _ in cm.session_roots()]
        self.assertIn('host', root_tags)
        self.assertIn('docker', root_tags)

    def test_web_wake_routes_docker(self):
        import web_wake
        src = open(web_wake.__file__, encoding='utf-8').read()
        self.assertIn('session_in_docker', src)
        self.assertIn('DOCKER_BASE', src)
        self.assertIn('13081', src)

    def test_docker_session_detected(self):
        import web_wake
        # 已知容器会话
        sid = 'session-94c60af0-4add-49ca-9906-0692b09ebcf3'
        self.assertTrue(web_wake.session_in_docker(sid))

    def test_task_core_uses_host(self):
        src = open(os.path.join(ROOT, 'mcp', 'task_core.py'), encoding='utf-8').read()
        self.assertIn('"conversation_host"', src)
        self.assertIn('if host == "docker":', src)

    def test_store_persists_host(self):
        src = open(os.path.join(ROOT, 'src', 'store.js'), encoding='utf-8').read()
        self.assertIn('conversation_host', src)
        self.assertIn('ALTER TABLE queue_tasks ADD COLUMN conversation_host', src)


if __name__ == '__main__':
    unittest.main(verbosity=2)
