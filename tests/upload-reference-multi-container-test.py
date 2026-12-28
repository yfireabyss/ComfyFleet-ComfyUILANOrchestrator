# -*- coding: utf-8 -*-
"""upload_reference 支持多容器路径映射（dsh-docker / dsh-news-studio）。"""
import os, sys, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'mcp'))

class TestMultiContainerRef(unittest.TestCase):
    def test_source_covers_both_containers(self):
        src = open(os.path.join(ROOT, 'mcp', 'task_core.py'), encoding='utf-8').read()
        self.assertIn('web_wake.CONTAINER_NAMES', src)
        self.assertIn("('/dsh-home/', 'dsh-home')", src)
        self.assertIn("('/workspace/', 'workspace')", src)
        self.assertIn("('/home/fireabyss/', 'fireabyss')", src)
    def test_news_home_exists(self):
        self.assertTrue(os.path.isfile('/var/docker-files/dsh-news-studio/dsh-home/AGENTS.md'))

if __name__ == '__main__':
    unittest.main(verbosity=2)
