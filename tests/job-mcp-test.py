"""job-mcp（mcp/monitor.py）MCP 协议与工具测试（不真跑 DSH、不连 serv）。"""
import importlib.util
import json
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
import sys
sys.path.insert(0, os.path.join(HERE, '..', 'mcp'))
spec = importlib.util.spec_from_file_location("job_mcp", os.path.join(HERE, "..", "mcp", "monitor.py"))
jm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(jm)


class TestMcpProtocol(unittest.TestCase):
    def test_initialize(self):
        r = jm._rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(r["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(r["result"]["serverInfo"]["name"], "job-mcp")
        self.assertIn("tools", r["result"]["capabilities"])

    def test_notification_no_response(self):
        self.assertIsNone(jm._rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_tools_list(self):
        r = jm._rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in r["result"]["tools"]]
        for n in ("submit_job", "list_jobs", "get_job"):
            self.assertIn(n, names)
        self.assertEqual(sorted(names), ["extract_audio", "get_job", "get_task", "list_deliverables", "list_jobs", "list_tasks", "submit_job", "submit_task"])

    def test_submit_job_calls_serv(self):
        calls = []
        old = jm._serv_json

        def fake(path, payload=None, timeout=15):
            calls.append((path, payload))
            return {"ok": True, "id": 42, "status": "pending", "dispatched": True}

        jm._serv_json = fake
        try:
            r = jm._rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                         "params": {"name": "submit_job", "arguments": {"description": "跑个测试", "title": "t1"}}})
        finally:
            jm._serv_json = old
        self.assertFalse(r["result"]["isError"])
        self.assertIn("42", r["result"]["content"][0]["text"])
        self.assertEqual(calls[0][0], "/api/jobs")
        self.assertEqual(calls[0][1]["description"], "跑个测试")
        self.assertEqual(calls[0][1]["source"], "mcp")

    def test_list_and_cancel_tools(self):
        calls = []
        old = jm._serv_json

        def fake(path, payload=None, timeout=15):
            calls.append((path, payload))
            return {"jobs": []} if payload is None else {"ok": True, "status": "cancelled"}

        jm._serv_json = fake
        jm._cancel_local = lambda jid: True
        try:
            r1 = jm._rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                          "params": {"name": "list_jobs", "arguments": {"limit": 5}}})
            r2 = jm._rpc({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                          "params": {"name": "cancel_job", "arguments": {"id": 7}}})
        finally:
            jm._serv_json = old
        self.assertFalse(r1["result"]["isError"])
        self.assertTrue(calls[0][0].startswith("/api/jobs?limit=5"))
        self.assertTrue(calls[1][0].endswith("/api/jobs/7/cancel"))
        self.assertIn("cancelled", r2["result"]["content"][0]["text"])

    def test_unknown_method(self):
        r = jm._rpc({"jsonrpc": "2.0", "id": 9, "method": "nope"})
        self.assertEqual(r["error"]["code"], -32601)


class TestSession(unittest.TestCase):
    def test_parse_events(self):
        out = ('{"type":"session","sessionId":"session-abc","cwd":"/x"}\n'
               '{"type":"text","text":"hi"}\n'
               '{"type":"final","sessionId":"session-abc","reason":{"kind":"completed"},"text":"hi"}')
        sid, text, kind = jm._parse_events(out)
        self.assertEqual(sid, "session-abc")
        self.assertEqual(text, "hi")
        self.assertEqual(kind, "completed")

    def test_dsh_cmd_session_flag(self):
        # 固定复用 slot 会话：传了 sid 就默认带 --session-id（不再每个 job 新建对话，
        # 实测 2026-12-24 一夜刷出 44 个垃圾对话）。
        # 新建 slot（sid 为空）不传；显式 CF_JOB_MCP_REUSE_SESSION=0 才退回新建。
        c1 = jm._dsh_cmd("p", "session-abc")
        self.assertIn("--session-id", c1)
        self.assertIn("session-abc", c1)
        self.assertIn("--json", c1)
        c_new = jm._dsh_cmd("p", "")
        self.assertNotIn("--session-id", c_new)
        old = os.environ.get("CF_JOB_MCP_REUSE_SESSION")
        try:
            os.environ["CF_JOB_MCP_REUSE_SESSION"] = "0"
            c2 = jm._dsh_cmd("p", "session-abc")
            self.assertNotIn("--session-id", c2)
        finally:
            if old is None:
                os.environ.pop("CF_JOB_MCP_REUSE_SESSION", None)
            else:
                os.environ["CF_JOB_MCP_REUSE_SESSION"] = old


class TestHelpers(unittest.TestCase):
    def test_prompt_has_goal_and_desc(self):
        p = jm._job_prompt({"id": 5, "kind": "task", "title": "hi", "description": "做一件事"})
        self.assertIn("goal", p)
        self.assertIn("做一件事", p)
        self.assertIn("DONE:", p)

    def test_failed_line_detection(self):
        self.assertTrue(jm._has_failed_line("xxx\nFAILED: 搞不定"))
        self.assertTrue(jm._has_failed_line("UNFIXED: nope"))
        self.assertFalse(jm._has_failed_line("DONE: 完成\n其他"))

    def test_job_cancel_tracking(self):
        self.assertFalse(jm._cancel_local(12345))


if __name__ == "__main__":
    unittest.main(verbosity=2)
