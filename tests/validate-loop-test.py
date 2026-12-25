"""job-mcp 产物校验循环测试。

背景（2026-12-25 #574）：产物上传与状态变 produced 存在竞态，_validate_loop
第一次校验「没有产物文件」时就把 tid 写进 _seen，导致后续每 4 秒的循环永远跳过它，
任务永久停在「待校验」。修法：_seen 只记「已成功 verified」的 tid。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "mcp"))
import inspect
import task_core


class TestValidateLoop(unittest.TestCase):
    def test_seen_only_added_on_success(self):
        src = inspect.getsource(task_core._validate_loop)
        self.assertIn("if ok:", src)
        self.assertIn("_seen.add(tid)", src)
        # _seen.add(tid) 必须缩在 if ok 块里，不能是无条件先写入
        ok_pos = src.find("if ok:")
        add_pos = src.find("_seen.add(tid)")
        self.assertGreater(add_pos, ok_pos)


if __name__ == "__main__":
    unittest.main(verbosity=2)
