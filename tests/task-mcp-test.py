"""task-mcp（task-mcp/monitor.py）测试：MCP 工具、产物校验规则。"""
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("task_mcp", os.path.join(HERE, "..", "task-mcp", "monitor.py"))
tm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tm)


class TestTaskMcp(unittest.TestCase):
    def test_tools(self):
        r = tm._rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [t["name"] for t in r["result"]["tools"]]
        self.assertEqual(sorted(names), ["cancel_task", "get_task", "list_tasks", "submit_task"])

    def test_initialize(self):
        r = tm._rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(r["result"]["serverInfo"]["name"], "task-mcp")

    def test_submit_task_calls_serv(self):
        calls = []
        old = tm._serv
        tm._serv = lambda method, path, payload=None, timeout=20: (calls.append((method, path, payload)) or {"ok": True, "id": 9})
        try:
            r = tm._rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "submit_task", "arguments": {"prompt": {"1": {"class_type": "X"}}, "conversation_id": "c1"}}})
        finally:
            tm._serv = old
        self.assertFalse(r["result"]["isError"])
        self.assertEqual(calls[0][0], "POST")
        self.assertEqual(calls[0][1], "/api/queue-tasks")
        self.assertEqual(calls[0][2]["conversation_id"], "c1")
        self.assertEqual(calls[0][2]["source"], "mcp")

    def test_magic_checks(self):
        self.assertTrue(tm._check_magic(".png", b"\x89PNG\r\n\x1a\n" + b"0" * 20)[0])
        self.assertFalse(tm._check_magic(".png", b"not a png")[0])
        self.assertTrue(tm._check_magic(".mp4", b"\x00\x00\x00\x20ftypisom" + b"0" * 10)[0])
        self.assertFalse(tm._check_magic(".mp4", b"XXXX")[0])
        self.assertTrue(tm._check_magic(".bin", b"anything")[0])
        self.assertTrue(tm._check_magic(".webp", b"RIFF\x00\x00\x00\x00WEBP")[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
