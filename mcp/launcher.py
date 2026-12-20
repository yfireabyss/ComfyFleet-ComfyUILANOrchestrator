"""worker 稳定启动入口（不随版本更新，不放进发布包）。

按成熟做法（Squirrel/Velopack 的稳定 stub + zdt 的原子软链切换 + 健康检查回退）：
  - 每个版本解压到 worker/releases/<version>/
  - worker/current.json 记录 {current, previous, good}（原子写）
  - launcher 读指针 → 启动 releases/<current>/monitor.py，参数原样传
  - 子进程退出码 42 = 要求重启（更新切换）：重读指针再起
  - 新版本启动后 HEALTH_TIMEOUT 秒内没有在 current.json 里把 good 标成自己
    （说明启动失败/卡死）→ 自动回退到 previous，向 serv 报 update-result failed
  - 指针里的版本目录不存在时回退到 previous / 旧式的 worker/monitor.py
"""
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, "current.json")
HEALTH_TIMEOUT = 90          # 新版本启动后多久没标 good 就回退
RESTART_CODE = 42            # 子进程用这个退出码请求重启（更新切换）


def _read_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            d = json.load(fh)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def _serv_url(args):
    for i, a in enumerate(args):
        if a == "--serv" and i + 1 < len(args):
            return args[i + 1].rstrip("/")
        if a.startswith("--serv="):
            return a.split("=", 1)[1].rstrip("/")
    return os.environ.get("CF_SERV_URL", "").rstrip("/")


def _report(serv, payload):
    if not serv:
        return
    try:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(serv + "/api/worker/update-result", data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp.read()
    except Exception:
        pass


def _entry_for(version):
    """某版本的入口 monitor.py；不存在返回 None。"""
    if not version:
        return None
    p = os.path.join(HERE, "releases", version, "monitor.py")
    return p if os.path.isfile(p) else None


def _revert_to(prev, serv):
    """把 current 切回 prev（原子写）并上报更新失败。"""
    st = _read_state()
    st["current"] = prev
    st["good"] = prev
    st["previous"] = st.get("previous") if st.get("previous") != prev else ""
    _write_state(st)
    try:
        body = json.dumps({"name": _name_from_args(), "from": prev, "to": st.get("failed", ""),
                           "ok": False, "error": "新版本启动失败，已自动回退"},
                          ensure_ascii=False).encode("utf-8")
        if serv:
            _report(serv, json.loads(body))
    except Exception:
        pass


_name_from_args = lambda: ""   # 占位，下面 main 里覆盖


def _acquire_single_instance():
    """只允许一个 launcher 在跑（多个 launcher 会抢端口、互相误触发回退 —— 实测踩过）。

    锁端口默认 9761；同机多服务（job-mcp / task-mcp）用 CF_LAUNCHER_LOCK_PORT 区分。
    """
    port = int(os.environ.get("CF_LAUNCHER_LOCK_PORT", "9761"))
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        sock.listen(1)
        return sock
    except OSError:
        return None


def main():
    global _name_from_args
    args = sys.argv[1:]
    lock = _acquire_single_instance()
    if lock is None:
        print("[launcher] 已有另一个 launcher 在运行（127.0.0.1:9761 占用），退出", file=sys.stderr, flush=True)
        return 0

    def name_of():
        for i, a in enumerate(args):
            if a == "--name" and i + 1 < len(args):
                return args[i + 1]
            if a.startswith("--name="):
                return a.split("=", 1)[1]
        return "?"

    _name_from_args = name_of
    serv = _serv_url(args)

    while True:
        st = _read_state()
        cur = st.get("current") or ""
        good = st.get("good") or ""
        entry = _entry_for(cur)
        if not entry:
            entry = _entry_for(good)
            if entry:
                cur = good
        if not entry:
            # 还没迁到 releases 布局：退到旧式的 worker/monitor.py
            legacy = os.path.join(HERE, "monitor.py")
            if os.path.isfile(legacy):
                entry = legacy
            else:
                print("[launcher] 找不到可启动的 worker 入口（releases/{current}/monitor.py 或 monitor.py）",
                      file=sys.stderr, flush=True)
                return 1

        started = time.time()
        child = subprocess.Popen([sys.executable, entry] + args, cwd=os.path.dirname(entry))
        # 轮询：子进程退出 or 健康检查超时（新版本没在时限内标 good → 回退）
        need_restart = False
        while True:
            rc = child.poll()
            if rc is not None:
                if rc == RESTART_CODE:
                    need_restart = True
                    break
                uptime = time.time() - started
                if uptime < 20 and cur and cur != good:
                    # 新版本起来不到 20 秒就挂了 → 回退（先重读 state，可能已标 good）
                    st_now = _read_state()
                    if str(st_now.get("good") or "") == cur:
                        good = cur
                        return rc if rc != 0 else 0
                    prev = _read_state().get("previous") or good
                    if _entry_for(prev):
                        st = _read_state()
                        st["failed"] = cur
                        _write_state(st)
                        _revert_to(prev, serv)
                        cur = prev
                        need_restart = True
                        break
                return rc if rc != 0 else 0
            if cur and cur != good and time.time() - started > HEALTH_TIMEOUT:
                # 重新读一次 state：子进程可能早就把 good 标成 cur 了
                # （cur/good 是进入这轮循环时的快照，不重读会拿陈旧值误杀正常版本）
                st_now = _read_state()
                if str(st_now.get("good") or "") == cur:
                    good = cur
                    continue
                # 等了 HEALTH_TIMEOUT 还没把 good 标成 cur：启动卡住 → 杀进程回退
                try:
                    child.kill()
                except Exception:
                    pass
                prev = _read_state().get("previous") or good
                if _entry_for(prev):
                    st = _read_state()
                    st["failed"] = cur
                    _write_state(st)
                    _revert_to(prev, serv)
                    cur = prev
                    need_restart = True
                    break
            time.sleep(0.5)
        if need_restart:
            time.sleep(1)
            continue
        return 0


if __name__ == "__main__":
    sys.exit(main())
