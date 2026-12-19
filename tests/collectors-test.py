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


class TestOsStringNoWmi(unittest.TestCase):
    """OS 字符串不能走 WMI —— 2026-12-20 实测踩过：

    platform.system() 在 Windows 上会调 platform._win32_ver → 一条 WMI 查询，
    WMI 挂起时这一行永久阻塞，把整个采集线程卡死（worker 进程活着、
    /health 正常，但 host 全空、ComfyUI 显示离线）。
    """

    def setUp(self):
        self._saved = collectors._OS_STRING["value"]
        collectors._OS_STRING["value"] = ""

    def tearDown(self):
        collectors._OS_STRING["value"] = self._saved

    def test_does_not_call_platform_on_windows(self):
        """Windows 下不调 platform.system()（会查 WMI，可能卡死）。"""
        orig_os_name = collectors.os.name
        orig_platform = collectors.platform
        called = []

        class _FakePlatform:
            @staticmethod
            def system():
                called.append("system")
                time.sleep(30)   # 模拟 WMI 卡死
                return "Windows"

            @staticmethod
            def release():
                called.append("release")
                return "10"

        collectors.os.name = "nt"
        collectors.platform = _FakePlatform
        try:
            started = time.time()
            value = collectors._os_string()
            elapsed = time.time() - started
        finally:
            collectors.os.name = orig_os_name
            collectors.platform = orig_platform

        self.assertNotIn("system", called, "不该调 platform.system()")
        # 旧实现会卡 30 秒，这里必然失败
        self.assertLess(elapsed, 2.0, f"卡了 {elapsed:.1f} 秒")
        self.assertTrue(value)

    def test_cached_after_first_call(self):
        """缓存之后不再重复计算。"""
        collectors._OS_STRING["value"] = "Windows 10.0.26200"
        self.assertEqual(collectors._os_string(), "Windows 10.0.26200")


if __name__ == "__main__":
    unittest.main(verbosity=2)
