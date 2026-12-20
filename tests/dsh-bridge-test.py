"""DSH 修复桥（scripts/dsh-fix-bridge.py）测试：调 dsh → 回调 serv 的 fix-result。"""
import importlib.util
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "dsh-fix-bridge.py")
spec = importlib.util.spec_from_file_location("dsh_bridge", SCRIPT)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)

RECEIVED = []


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        RECEIVED.append((self.path, json.loads(self.rfile.read(n).decode("utf-8"))))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        return


class TestBridge(unittest.TestCase):
    def test_prompt_mentions_goal_mode_and_incident(self):
        p = bridge._prompt({"worker": "10600", "instance": "4070", "prompt_id": "abc", "error": "boom"})
        self.assertIn("goal", p)
        self.assertIn("10600", p)
        self.assertIn("4070", p)
        self.assertIn("boom", p)

    def test_run_echoes_callback_ok(self):
        RECEIVED.clear()
        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        old = bridge.DSH_BIN
        olddir = bridge.PROJECT_DIR
        bridge.DSH_BIN = "/bin/echo"
        bridge.PROJECT_DIR = os.path.abspath(os.path.join(HERE, ".."))
        try:
            bridge._run(f"http://127.0.0.1:{port}",
                        {"id": 7, "worker": "10600", "instance": "4070",
                         "prompt_id": "p1", "error": "boom"},
                        "/api/incidents/7/fix-result")
        finally:
            bridge.DSH_BIN = old
            bridge.PROJECT_DIR = olddir
            srv.shutdown()
        self.assertEqual(len(RECEIVED), 1, RECEIVED)
        path, body = RECEIVED[0]
        self.assertEqual(path, "/api/incidents/7/fix-result")
        self.assertTrue(body.get("ok"))
        self.assertIn("goal", body.get("summary", ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
