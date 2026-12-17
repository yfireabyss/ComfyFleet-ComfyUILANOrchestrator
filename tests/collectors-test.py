"""采集器 resilience 测试。

重点验证 WMI 卡死时不会把整个采集线程拖死 ——
2026-12-18 实测踩过：ACPI 温度查询永久卡住，
worker 进程活着、health 正常，但 metrics 里 host/gpus/comfy 全空。
"""

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "worker"))

import collectors  # noqa: E402


class TestTempCacheTimeout(unittest.TestCase):
    def test_blocked_read_returns_quickly(self):
        """_read 卡住时，get 必须在超时后返回，不能一直等。"""
        cache = collectors._TempCache()

        def blocked():
            time.sleep(30)

        cache._read = blocked
        started = time.time()
        value = cache.get()
        elapsed = time.time() - started

        self.assertEqual(value, {})
        # 超时设的是 2 秒，留 2 秒余量；旧代码会等满 30 秒，这里必然失败
        self.assertLess(elapsed, 4.0, f"卡了 {elapsed:.1f} 秒，采集线程会被拖死")
        self.assertTrue(cache.disabled)

    def test_disabled_skips_read(self):
        """卡过一次之后不再重试，避免每轮都卡 2 秒。"""
        cache = collectors._TempCache()
        cache.disabled = True
        calls = []

        def should_not_run():
            calls.append(1)
            return {"TZ00": 27.9}

        cache._read = should_not_run
        self.assertEqual(cache.get(), {})
        self.assertEqual(calls, [], "禁用后不该再调 WMI")

    def test_normal_read_still_works(self):
        """正常情况照常返回温度。"""
        cache = collectors._TempCache()
        cache._read = lambda: {"TZ00": 27.9}
        self.assertEqual(cache.get(), {"TZ00": 27.9})
        self.assertFalse(cache.disabled)


if __name__ == "__main__":
    unittest.main(verbosity=2)
