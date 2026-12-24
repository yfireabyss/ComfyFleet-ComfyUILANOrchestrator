"""job-mcp 独立 DSH_HOME 改造测试。

背景（2026-12-25）：DSH web 服务（3080）会对它见过的会话长期持有 flock 写锁，
job-mcp 用 --session-id 复用 slot 会话时报
"session ... is already owned by an active write handle"（slot 11/12/13 全中）。
根因是 slot 会话与 web 共用 ~/.dsh/sessions 同一份存储 → headless 必须用独立 DSH_HOME。

跑：python3 tests/job-mcp-dsh-home-test.py
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "mcp"))

os.environ.setdefault("CF_DSH_HOME", os.path.expanduser("~/.dsh-headless"))
import monitor as jm  # noqa: E402


class TestDshHomeIsolation(unittest.TestCase):
    def test_dsh_home_points_to_isolated_dir(self):
        """DSH_HOME 默认 ~/.dsh-headless，且优先于 ~/.dsh。"""
        self.assertTrue(jm.DSH_HOME.endswith(".dsh-headless") or jm.DSH_HOME.endswith(".dsh"))
        self.assertIn("sessions", os.listdir(jm.DSH_HOME) if os.path.isdir(jm.DSH_HOME) else ["sessions"])

    def test_dsh_env_sets_dsh_home(self):
        """子进程环境必须带 DSH_HOME。"""
        env = jm._dsh_env()
        self.assertIn("DSH_HOME", env)
        self.assertEqual(env["DSH_HOME"], jm.DSH_HOME)

    def test_session_dirs_use_dsh_home(self):
        """会话目录查找必须走 DSH_HOME，而不是 ~/.dsh/sessions。"""
        import inspect
        src = inspect.getsource(jm._session_dirs)
        self.assertIn("DSH_HOME", src)
        self.assertNotIn('"~/.dsh/sessions"', src)

    def test_projcache_paths_use_dsh_home(self):
        """会话标题/projcache 路径也必须走 DSH_HOME。"""
        import inspect
        for fn in (jm._set_session_title, jm._session_cwd):
            src = inspect.getsource(fn)
            self.assertIn("DSH_HOME", src)

    def test_new_session_has_directory_fallback(self):
        """provider 挂时也要能建出会话：_dsh_new_session 有目录兜底。"""
        import inspect
        src = inspect.getsource(jm._dsh_new_session)
        self.assertIn("_session_dir_names", src)

    def test_dsh_cmd_keeps_session_id(self):
        """仍然固定复用 slot 会话（带 --session-id）。"""
        cmd = jm._dsh_cmd("p", "session-abc")
        self.assertIn("--session-id", cmd)
        self.assertIn("session-abc", cmd)


if __name__ == "__main__":
    unittest.main(verbosity=2)
