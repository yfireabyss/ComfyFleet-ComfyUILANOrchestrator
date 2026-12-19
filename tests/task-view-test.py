"""task_view 测试：失败原因提取、轻量记录、档案查找。

2026-12-20 实测踩过：03:00 之后 5060ti 有 6 个任务失败
（hostbuf_file_reader_read failed、CPU OOM、被中断），
但看板只显示成品 —— 失败无声无息、也不知道原因。
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "worker"))

import task_view  # noqa: E402


class TestErrorSummary(unittest.TestCase):
    def test_execution_error_with_node(self):
        status = {"status_str": "error", "messages": [
            ["execution_start", {"prompt_id": "p1"}],
            ["execution_error", {"node_type": "SamplerCustomAdvanced",
                                 "exception_message": "hostbuf_file_reader_read failed"}],
        ]}
        msg = task_view.error_summary(status)
        self.assertIn("SamplerCustomAdvanced", msg)
        self.assertIn("hostbuf_file_reader_read failed", msg)

    def test_interrupted(self):
        status = {"status_str": "error", "messages": [
            ["execution_interrupted", {"node_type": "SamplerCustomAdvanced"}],
        ]}
        self.assertIn("被中断", task_view.error_summary(status))

    def test_success_has_no_error(self):
        self.assertEqual(task_view.error_summary({"status_str": "success", "messages": []}), "")


class TestLightRecord(unittest.TestCase):
    def _rec(self):
        return {
            "prompt_id": "abc12345-6789", "instance": "5060ti", "finished_at": 1000,
            "duration_s": 12.5,
            "graph": {"1": {"class_type": "UNETLoader", "inputs": {}}},
            "comfy_history": {
                "status": {"status_str": "error", "messages": [
                    ["execution_error", {"node_type": "SamplerCustomAdvanced",
                                         "exception_message": "hostbuf_file_reader_read failed"}],
                ]},
                "outputs": {},
            },
        }

    def test_failure_fields(self):
        light = task_view.light_record(self._rec())
        self.assertEqual(light["status"], "error")
        self.assertTrue(light["has_graph"])
        self.assertIn("hostbuf_file_reader_read failed", light["error"])
        # 轻量记录不带完整图 —— 那是几 MB 的东西
        self.assertNotIn("graph", light)

    def test_success_no_error(self):
        rec = self._rec()
        rec["comfy_history"] = {
            "status": {"status_str": "success", "messages": []},
            "outputs": {"9": {"images": [{"filename": "a.png"}]}},
        }
        light = task_view.light_record(rec)
        self.assertEqual(light["status"], "success")
        self.assertNotIn("error", light)
        self.assertTrue(light["comfy_history"]["outputs"])


class TestFindTaskRecord(unittest.TestCase):
    def test_find_in_jsonl(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "tasks-2026-12-20.jsonl"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"prompt_id": "abc123", "graph": {"1": {}}}) + "\n")
                fh.write(json.dumps({"prompt_id": "def456", "graph": {"2": {}}}) + "\n")
            rec = task_view.find_task_record("abc123", d)
            self.assertIsNotNone(rec)
            self.assertEqual(rec["prompt_id"], "abc123")
            self.assertEqual(rec["graph"], {"1": {}})
            self.assertIsNone(task_view.find_task_record("zzz999", d))

    def test_empty_args(self):
        self.assertIsNone(task_view.find_task_record("", "/tmp"))
        self.assertIsNone(task_view.find_task_record("abc", ""))


class TestDismissedStore(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "dismissed.json")
            self.assertEqual(task_view.load_dismissed(path), set())
            task_view.save_dismissed(path, {"a", "b"})
            self.assertEqual(task_view.load_dismissed(path), {"a", "b"})

    def test_mark_dismissed(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "dismissed.json")
            task_view.mark_dismissed(path, "p1")
            task_view.mark_dismissed(path, "p2")
            self.assertEqual(task_view.load_dismissed(path), {"p1", "p2"})

    def test_corrupt_file_returns_empty(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "dismissed.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{不是 JSON")
            self.assertEqual(task_view.load_dismissed(path), set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
