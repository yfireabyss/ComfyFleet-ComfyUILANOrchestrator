"""prune-mysql-backups.py 测试：GFS 分层保留（每日 / 每三日 / 每周 / 每季度 / 半年）。

层的口径：最近 24h 全留（48 份）+ 每日 14 + 每三日 10 + 每周 12 + 每季度 8 + 半年 5。
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "prune-mysql-backups.py")
spec = importlib.util.spec_from_file_location("prune_backups", SCRIPT)
prune = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prune)


def mk(dt):
    return (dt, "comfyfleet-%s.sql.gz" % dt.strftime("%Y%m%d-%H%M%S"))


class TestGfsRetention(unittest.TestCase):
    def _items(self, n_days=3 * 365, step_hours=6):
        end = datetime(2026, 12, 20, 12, 0, 0)
        return [mk(end - timedelta(hours=step_hours * i)) for i in range(n_days * 24 // step_hours)]

    def test_recent_48_always_kept(self):
        items = self._items()
        keep = prune.select_keep(items)
        for _dt, name in items[:prune.KEEP_RAW]:
            self.assertIn(name, keep)

    def test_total_bounded_by_tier_caps(self):
        keep = prune.select_keep(self._items())
        cap = sum(limit for _k, limit in prune.TIERS) + prune.KEEP_RAW
        self.assertLessEqual(len(keep), cap)
        self.assertGreaterEqual(len(keep), prune.KEEP_RAW)

    def test_old_backups_dropped(self):
        items = self._items()
        keep = prune.select_keep(items)
        # 3 年前的旧文件早该出各层（最长的半年层只留 5 个半年 = 2.5 年）
        self.assertNotIn(items[-1][1], keep)

    def test_daily_keeps_last_of_day(self):
        items = self._items(n_days=40)
        keep = prune.select_keep(items)
        # 35 天前那一天（不属于最近 48、不在每日 14 天内，可能落在每三日层）
        day = datetime(2026, 11, 15)
        same_day = [n for d, n in items if d.date() == day.date()]
        self.assertTrue(same_day)
        # 同一天里最早那份（00:00）不该留下；当天最新那份看是否落入 3 日层
        self.assertNotIn(same_day[-1], keep)

    def test_apply_deletes_unkept(self):
        items = self._items(n_days=3)
        with tempfile.TemporaryDirectory() as d:
            for _dt, name in items:
                open(os.path.join(d, name), "w").close()
            keep = prune.select_keep(items)
            out = subprocess.run([sys.executable, SCRIPT, d, "--apply"],
                                 capture_output=True, text=True, timeout=30)
            self.assertEqual(out.returncode, 0, out.stderr)
            left = set(os.listdir(d))
            self.assertEqual(left, keep)


if __name__ == "__main__":
    unittest.main(verbosity=2)
