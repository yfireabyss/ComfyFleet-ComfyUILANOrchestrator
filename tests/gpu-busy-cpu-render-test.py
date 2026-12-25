"""Blender CPU 渲染不应判 GPU 占用（2026-12-25 #591 误撤回根因）。

两个 bug：
1. _blender_cpu_cores() 缓存分支返回累计 CPU 秒数（14107）而非核数（0.05）→ cores>=0.5 恒真。
2. CPU 渲染时 Blender 吃 CPU、GPU 利用率 1%，拿 CPU 活跃当 GPU 被占的判据本身是错的。
"""
import os, sys, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'worker'))
import inspect
import gpu_busy


class TestGpuBusyCpuRender(unittest.TestCase):
    def test_cache_returns_cores_not_seconds(self):
        src = inspect.getsource(gpu_busy._blender_cpu_cores)
        self.assertIn('return _CPU_SAMPLE.get("cores")', src)
        self.assertNotIn('return _CPU_SAMPLE.get("cpu_s")', src)

    def test_cpu_cores_not_used_for_busy(self):
        src = inspect.getsource(gpu_busy.collect)
        # collect 里不再用 cores >= MIN_CPU_CORES 判忙
        self.assertNotIn('cores >= MIN_CPU_CORES', src)
        self.assertIn('util >= MIN_UTIL_PCT', src)


if __name__ == '__main__':
    unittest.main(verbosity=2)
