#!/usr/bin/env python3
"""ComfyFleet ↔ DSH 修复桥（t430 宿主机运行，监听 127.0.0.1:8799）。

serv 收到 ComfyUI 任务报错后：
  1. 记 comfy_error_incidents 事件
  2. POST http://127.0.0.1:8799/fix { incident, callback }
本桥在项目目录下运行 `dsh --profile headless ...`（headless profile 自带 goal 工具），
让 DSH 会话用 goal 模式修复报错；结束后回调 serv
  POST <serv><callback> { ok, summary, session }
"""
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROJECT_DIR = os.environ.get("CF_PROJECT_DIR", "/home/fireabyss/31-Projects/comfyfleet-dev")
SERV = os.environ.get("CF_SERV_URL", "http://127.0.0.1:8787")
PORT = int(os.environ.get("CF_BRIDGE_PORT", "8799"))
TIME_LIMIT = int(os.environ.get("CF_DSH_TIME_LIMIT", "1800"))
DSH_BIN = os.environ.get("CF_DSH_BIN") or shutil.which("dsh") or "dsh"


def _prompt(inc):
    return (
        "你在 ComfyFleet 项目目录下（/home/fireabyss/comfyfleet-dev）。\n"
        "ComfyUI 任务执行报错，需要自动修复。请**使用 goal 模式**（调用 create_goal 建立目标）来修复：\n"
        f"- worker: {inc.get('worker', '')}\n"
        f"- 实例: {inc.get('instance', '')}\n"
        f"- prompt_id: {inc.get('prompt_id', '')}\n"
        f"- 报错: {inc.get('error', '')}\n"
        "步骤：定位原因（看 worker 日志 / ComfyUI 日志 / 代码），修复（改代码或给出配置/启动参数调整），"
        "必要时跑相关测试；完成后用一行输出 `FIXED: <修复结果>` 或 `UNFIXED: <原因>`。"
    )


def _callback(serv, path, ok, summary, session=""):
    try:
        body = json.dumps({"ok": bool(ok), "summary": str(summary)[:760], "session": str(session)[:120]},
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(serv.rstrip("/") + path, data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
    except Exception as exc:
        print(f"[bridge] 回调 serv 失败: {exc}", flush=True)


def _run(serv, incident, callback_path):
    t0 = time.time()
    ok = False
    summary = ""
    try:
        env = os.environ.copy()
        env.setdefault("HOME", "/home/fireabyss")
        proc = subprocess.run(
            [DSH_BIN, "--profile", "headless", "--approval-policy", "never",
             "--permission-mode", "workspace-write", _prompt(incident)],
            cwd=PROJECT_DIR, env=env, capture_output=True, text=True, timeout=TIME_LIMIT,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        summary = (out or err or "")[-700:]
        ok = proc.returncode == 0 and ("\nUNFIXED" not in ("\n" + out)) and not out.strip().startswith("UNFIXED")
        print(f"[bridge] dsh 结束 rc={proc.returncode} 用时 {int(time.time()-t0)}s", flush=True)
    except subprocess.TimeoutExpired:
        summary = f"DSH 修复超时（{TIME_LIMIT}s）"
    except Exception as exc:
        summary = f"运行 DSH 失败: {exc}"
    _callback(serv, callback_path, ok, summary,
              session=f"incident-{incident.get('id', '')}")


class Handler(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.rstrip("/") == "/health":
            return self._json(200, {"ok": True, "dsh": DSH_BIN, "project": PROJECT_DIR})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path.rstrip("/") != "/fix":
            return self._json(404, {"error": "not found"})
        try:
            ln = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(ln).decode("utf-8", "replace") or "{}")
            incident = body.get("incident") or {}
            callback_path = body.get("callback") or "/api/incidents/0/fix-result"
            threading.Thread(target=_run, args=(SERV, incident, callback_path), daemon=True).start()
            return self._json(200, {"ok": True, "started": True})
        except Exception as exc:
            return self._json(400, {"error": str(exc)})

    def log_message(self, *args):
        return



def _post_json(url, payload):
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=8) as r:
            r.read()
    except Exception:
        pass


def _local_ip(serv):
    try:
        from urllib.parse import urlparse
        u = urlparse(serv)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((u.hostname, u.port or 80))
            return sock.getsockname()[0]
        finally:
            sock.close()
    except Exception:
        return ""


def _version():
    try:
        from version import VERSION
        return VERSION
    except Exception:
        return "?"


def _register(serv, name):
    _post_json(serv.rstrip("/") + "/api/mcp/register", {
        "name": name, "hostname": socket.gethostname(), "ip": _local_ip(serv), "version": _version(),
    })


def _heartbeat_loop(serv, name, interval=20):
    while True:
        _post_json(serv.rstrip("/") + "/api/mcp/heartbeat", {"name": name, "version": _version()})
        time.sleep(interval)


if __name__ == "__main__":
    # 自动更新（与 worker 同样的签名清单链路；更新基址 /api/mcp）
    serv = os.environ.get("CF_SERV_URL", SERV)
    name = os.environ.get("CF_MCP_NAME", "job-mcp")
    try:
        import updater
        updater.on_started(serv, name)
        updater.maybe_update(serv, name)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[mcp] 自动更新检查失败: {exc}", flush=True)
    # 登记 + 心跳（web 管理页显示已连接 MCP 数量与信息）
    _register(serv, name)
    threading.Thread(target=_heartbeat_loop, args=(serv, name), daemon=True).start()
    host = os.environ.get("CF_BRIDGE_HOST", "0.0.0.0")
    print(f"[bridge] listening {host}:{PORT} project={PROJECT_DIR} serv={serv} dsh={DSH_BIN}", flush=True)
    ThreadingHTTPServer((host, PORT), Handler).serve_forever()
