"""host_history.find_busy_start 测试 —— 重启后恢复进度要用它找「GPU 开始忙」的时刻。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "worker"))

import host_history  # noqa: E402


BASE = 1_700_000_000_000  # 真实毫秒时间戳量级（<1e11 会被当成秒）


def s(at_s, util):
    """一帧落盘主机日志样本（格式：{at, host, gpus:[{util_pct}]}）。"""
    return {"at": BASE + at_s * 1000, "gpus": [{"util_pct": util}]}


class TestFindBusyStart(unittest.TestCase):
    def test_finds_start_of_current_busy_streak(self):
        samples = [s(i, 0 if i < 4 else 90) for i in range(10)]
        self.assertEqual(host_history.find_busy_start(samples), BASE + 3000)

    def test_idle_returns_none(self):
        samples = [s(i, 5) for i in range(10)]
        self.assertIsNone(host_history.find_busy_start(samples))

    def test_newest_busy_streak_only(self):
        utils = [90, 90, 90, 90, 5, 90, 90, 90, 90, 90]
        samples = [s(i, u) for i, u in enumerate(utils)]
        self.assertEqual(host_history.find_busy_start(samples), BASE + 4000)

    def test_unsorted_samples(self):
        samples = [s(9, 90), s(0, 0), s(4, 90)]
        self.assertEqual(host_history.find_busy_start(samples), BASE)

    def test_old_gpumax_format_still_supported(self):
        samples = [{"at": BASE, "gpuMax": 10}, {"at": BASE + 5000, "gpuMax": 90}]
        self.assertEqual(host_history.find_busy_start(samples), BASE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
