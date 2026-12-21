"""ComfyUI 服务端口守护（worker 侧）。

主循环每轮调用 check()：
  · 端口连续 2 轮未监听 → 上报 serv 事件 `down`（带主机名/IP/实例/端口/上次启动参数/错误）
    → 用「上次启动参数」自动拉起（restart_service），最多 3 次（每次结果上报 `auto-start`）
  · 3 次都失败 → 上报 serv 事件 `repair`（完整修复请求：主机、192.168.188 网段 IP、
    实例/显卡、端口、上次启动参数、错误、尝试次数）
    serv 收到后建 kind=comfy-repair 的 job 发给 job-mcp（DSH goal 模式修复）
  · 端口恢复监听 → 上报 `recovered`
重启/自动拉起期间 comfy_restart._RESTARTING 会跳过，不与手动重启指令打架。
"""
import json
import os
import socket
import threading
import time
import urllib.parse
import urllib.request

import comfy_restart

MAX_ATTEMPTS = 3
DOWN_CONFIRM = 2
ATTEMPT_GAP = 15

_state = {}
_threads = {}
_lock = threading.Lock()


def _post(serv, payload):
    try:
        req = urllib.request.Request(
            serv.rstrip("/") + "/api/worker/comfy-event",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=8) as r:
            r.read()
        return True
    except Exception:
        return False


def _get_json(serv, path):
    try:
        with urllib.request.urlopen(serv.rstrip("/") + path, timeout=5) as r:
            return json.loads(r.read().decode("utf-8", "replace") or "{}")
    except Exception:
        return {}


def _own_ip(serv, worker_name):
    """本机在 192.168.188 网段的 IP：优先 serv 登记的连接来源 IP（WSL NAT 下也对）。"""
    data = _get_json(serv, "/api/workers")
    for c in data.get("connections") or []:
        if c.get("name") == worker_name and c.get("ip"):
            return str(c["ip"])
    try:
        u = urllib.parse.urlparse(serv)
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.connect((u.hostname, u.port or 80))
        ip = sk.getsockname()[0]
        sk.close()
        return ip
    except Exception:
        return ""


def _handle_down(serv, worker_name, host, inst, cfg, st):
    try:
        port = int(cfg.get("port") or 8188)
        ip = _own_ip(serv, worker_name)
        args = comfy_restart.args_for(inst, serv)
        base = {"worker": worker_name, "instance": inst, "host": host,
                "ip": ip, "port": port, "args": args}
        try:
            import task_queue
            task_queue.on_instance_down(inst, serv, f"ComfyUI 实例 {inst} 端口 {port} 未监听（服务挂了/重启），任务退回重排")
        except Exception:
            pass
        if not st.get("reported_down"):
            _post(serv, {**base, "event": "down", "error": f"ComfyUI 端口 {port} 未监听"})
            st["reported_down"] = True
        last_err = ""
        while st.get("attempts", 0) < MAX_ATTEMPTS:
            if comfy_restart.is_restarting(inst) or comfy_restart._port_open(port):
                break
            st["attempts"] = st.get("attempts", 0) + 1
            ok, msg = comfy_restart.restart_service(inst, args, wait_timeout=120)
            last_err = "" if ok else msg
            _post(serv, {**base, "event": "auto-start", "attempt": st["attempts"],
                         "ok": bool(ok), "error": "" if ok else msg})
            if ok:
                break
            time.sleep(ATTEMPT_GAP)
        if comfy_restart.is_restarting(inst) or comfy_restart._port_open(port):
            return
        _post(serv, {**base, "event": "repair", "attempts": st.get("attempts", 0),
                     "error": last_err or "自动拉起 3 次失败"})
        st["reported_repair"] = True
    finally:
        with _lock:
            _threads.pop(inst, None)


def check(serv, worker_name):
    """主循环每轮调用（非阻塞）。"""
    if not serv:
        return
    for inst, cfg in (comfy_restart._instances() or {}).items():
        if not isinstance(cfg, dict):
            continue
        try:
            port = int(cfg.get("port") or 8188)
        except Exception:
            port = 8188
        st = _state.setdefault(inst, {"down": 0, "attempts": 0, "reported_down": False,
                                      "reported_repair": False, "was_down": False})
        if comfy_restart.is_restarting(inst):
            continue
        # 多地址探测：WSL 的 127.0.0.1 不通时，可能只是 WSL 网络模式异常（NAT/mirrored），
        # Windows 侧 ComfyUI 其实还活着 → 先探测 Windows 主机地址，只有全不通才算挂了
        opened, via = comfy_restart.comfy_alive(port)
        if opened:
            if via not in ("127.0.0.1", 1, None) and not st.get("via_warned"):
                print(f"[comfy_watch] {inst} 127.0.0.1:{port} 不通但 {via}:{port} 可达（WSL 网络模式异常？按存活处理，不重启）", flush=True)
                st["via_warned"] = True
            if st.get("was_down") or st.get("reported_down") or st.get("reported_repair"):
                _post(serv, {"event": "recovered", "worker": worker_name, "instance": inst})
            st.update({"down": 0, "attempts": 0, "reported_down": False,
                       "reported_repair": False, "was_down": False})
            continue
        st["down"] = st.get("down", 0) + 1
        st["was_down"] = True
        if st["down"] < DOWN_CONFIRM:
            continue
        if st.get("reported_repair"):
            continue
        with _lock:
            if inst in _threads:
                continue
            th = threading.Thread(target=_handle_down, daemon=True,
                                  args=(serv, worker_name, socket.gethostname(), inst, cfg, st))
            _threads[inst] = th
        th.start()
