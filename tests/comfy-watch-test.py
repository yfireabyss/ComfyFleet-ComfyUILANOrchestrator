"""comfy_watch 端口守护测试：down → 自动拉起 3 次失败 → repair 事件（带主机/IP/参数/错误）；恢复 → recovered。"""
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "worker"))

import comfy_restart  # noqa: E402
import comfy_watch  # noqa: E402


class TestComfyWatch(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.port_open = False
        self.restart_results = []
        self._orig = {
            "instances": comfy_restart._instances,
            "port_open": comfy_restart._port_open,
            "args_for": comfy_restart.args_for,
            "restart_service": comfy_restart.restart_service,
            "is_restarting": comfy_restart.is_restarting,
            "post": comfy_watch._post,
            "own_ip": comfy_watch._own_ip,
            "gap": comfy_watch.ATTEMPT_GAP,
            "state": dict(comfy_watch._state),
            "threads": dict(comfy_watch._threads),
        }
        comfy_restart._instances = lambda: {"5060ti": {"port": 65001, "dir": "/nonexistent"}}
        comfy_restart._port_open = lambda port, timeout=1.0: self.port_open
        comfy_restart.args_for = lambda inst, serv: "CUDA_VISIBLE_DEVICES=1 --port 65001 --listen 0.0.0.0"
        comfy_restart.is_restarting = lambda inst: False
        comfy_restart.restart_service = self.fake_restart
        comfy_watch._post = lambda serv, payload: (self.events.append(dict(payload)), True)[1]
        comfy_watch._own_ip = lambda serv, worker: "192.168.188.7"
        comfy_watch.ATTEMPT_GAP = 0
        comfy_watch._state.clear()
        comfy_watch._threads.clear()

    def tearDown(self):
        comfy_restart._instances = self._orig["instances"]
        comfy_restart._port_open = self._orig["port_open"]
        comfy_restart.args_for = self._orig["args_for"]
        comfy_restart.restart_service = self._orig["restart_service"]
        comfy_restart.is_restarting = self._orig["is_restarting"]
        comfy_watch._post = self._orig["post"]
        comfy_watch._own_ip = self._orig["own_ip"]
        comfy_watch.ATTEMPT_GAP = self._orig["gap"]
        comfy_watch._state.clear()
        comfy_watch._state.update(self._orig["state"])
        comfy_watch._threads.clear()
        comfy_watch._threads.update(self._orig["threads"])

    def fake_restart(self, inst, args, wait_timeout=120):
        self.restart_results.append((inst, args))
        return False, "ComfyUI 启动超时（端口 65001）"

    def wait_events(self, n, timeout=5.0):
        end = time.time() + timeout
        while time.time() < end and len(self.events) < n:
            time.sleep(0.02)

    def test_down_then_three_attempts_then_repair(self):
        comfy_watch.check("http://serv", "10600")  # down=1
        self.assertEqual(len(self.events), 0, self.events)
        comfy_watch.check("http://serv", "10600")  # down=2 → 起线程
        self.wait_events(5)
        kinds = [e["event"] for e in self.events]
        self.assertEqual(kinds[0], "down", kinds)
        self.assertEqual(kinds.count("auto-start"), 3, kinds)
        self.assertEqual(kinds[-1], "repair", kinds)
        down = self.events[0]
        self.assertEqual(down["instance"], "5060ti")
        self.assertEqual(down["ip"], "192.168.188.7")
        self.assertEqual(down["host"], comfy_watch.socket.gethostname())
        self.assertIn("CUDA_VISIBLE_DEVICES=1", down["args"])
        repair = self.events[-1]
        self.assertEqual(repair["attempts"], 3)
        self.assertEqual(repair["port"], 65001)
        self.assertIn("CUDA_VISIBLE_DEVICES=1", repair["args"])
        self.assertTrue(repair["error"])
        self.assertEqual(len(self.restart_results), 3)
        # 已发过 repair：再 check 不应重复触发
        comfy_watch.check("http://serv", "10600")
        time.sleep(0.1)
        self.assertEqual([e["event"] for e in self.events].count("repair"), 1)

    def test_recovered_after_down(self):
        comfy_watch.check("http://serv", "10600")
        comfy_watch.check("http://serv", "10600")
        self.wait_events(5)
        self.port_open = True
        n = len(self.events)
        comfy_watch.check("http://serv", "10600")
        self.assertEqual(self.events[n]["event"], "recovered", self.events[n:])
        # 恢复后 down 计数清零
        self.assertEqual(comfy_watch._state["5060ti"]["down"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
