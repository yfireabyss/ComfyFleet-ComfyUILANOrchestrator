"""job-mcp：ComfyFleet 的 job MCP 服务 + DSH goal 模式任务执行器（dev 本机运行，:8799）。

一、MCP Streamable HTTP 入口（给 DSH 的 mcp 客户端，/mcp，JSON-RPC 2.0）：
    initialize / tools/list / tools/call
    工具：
      submit_job(description, kind?, title?, worker?, instance?, prompt_id?)
          → 在 serv 建 job（POST /api/jobs）；serv 再 POST 本服务 /job 执行
      list_jobs(limit?, status?)
      get_job(id)
      cancel_job(id)
二、内部任务执行入口：
    POST /job {job, callback} → 后台线程运行 `dsh --profile headless`（goal 模式）
       开始时 POST /api/jobs/<id>/status {status:'running'}
       结束时 POST <callback> {ok, summary, session}
    POST /job/<id>/cancel → 终止该 job 的 dsh 子进程
三、兼容旧接口：POST /fix（incident 形态，等同提交 comfy-fix job）；GET /health
四、启动时登记/心跳 serv；自动更新走 serv 签名清单（launcher.py/updater.py）
"""
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROJECT_DIR = os.environ.get("CF_PROJECT_DIR", "/home/fireabyss/31-Projects/comfyfleet-dev")
SERV = os.environ.get("CF_SERV_URL", "http://127.0.0.1:8787")
PORT = int(os.environ.get("CF_BRIDGE_PORT", "8799"))
TIME_LIMIT = int(os.environ.get("CF_DSH_TIME_LIMIT", "1800"))
DSH_BIN = os.environ.get("CF_DSH_BIN") or shutil.which("dsh") or "dsh"
SERVER_NAME = os.environ.get("CF_MCP_NAME", "job-mcp")

HERE = os.path.dirname(os.path.abspath(__file__))


def _job_root():
    if os.path.basename(os.path.dirname(HERE)) == "releases":
        return os.path.dirname(os.path.dirname(HERE))
    return HERE


SESSION_FILE = os.environ.get("CF_JOB_MCP_SESSION_FILE") or os.path.join(_job_root(), "dsh_session.json")
_RUNNING = {}  # job id → {"proc": Popen}
_LOCK = threading.Lock()
_JOB_LOCK = threading.Lock()  # 固定会话：同一时刻只跑一个 DSH 会话（任务串行）


def _load_session_id():
    try:
        with open(SESSION_FILE, "r", encoding="utf-8") as fh:
            d = json.load(fh)
            return str((d or {}).get("session_id") or "")
    except Exception:
        return ""


def _save_session_id(sid):
    try:
        tmp = SESSION_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"session_id": str(sid), "updated_at": int(time.time() * 1000)}, fh)
        os.replace(tmp, SESSION_FILE)
    except Exception:
        pass


def _dsh_cmd(prompt, sid):
    cmd = [DSH_BIN, "--profile", "headless", "--json", "--approval-policy", "never",
           "--permission-mode", "workspace-write"]
    if sid:
        cmd += ["--session-id", sid]
    cmd.append(prompt)
    return cmd


def _parse_events(out):
    """解析 `dsh --json` 的 NDJSON 事件，返回 (session_id, final_text, reason_kind)。"""
    texts = []
    final_text = ""
    sid = ""
    kind = ""
    for line in str(out or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        t = ev.get("type")
        if t == "session" and ev.get("sessionId"):
            sid = str(ev["sessionId"])
        elif t == "text" and ev.get("text") is not None:
            texts.append(str(ev["text"]))
        elif t == "final":
            if ev.get("sessionId"):
                sid = str(ev["sessionId"])
            final_text = str(ev.get("text") or "")
            kind = str((ev.get("reason") or {}).get("kind") or "")
    summary = final_text if final_text else "\n".join(texts)
    if not summary:
        summary = str(out or "")
    return sid, summary, kind

TOOLS = [
    {
        "name": "submit_job",
        "description": "提交一个 job 给 job-mcp（用 DSH headless 的 goal 模式执行，完成后结果写回 serv 的 jobs 表）。任务完成后 job-mcp 会唤醒并通知提交该任务的对话——请把你所在对话的 DSH 会话 id 填进 conversation_id（不填则无法通知）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "description": {"type": "string", "description": "任务内容（自然语言，交给 DSH 的 goal 会话）"},
                "kind": {"type": "string", "description": "任务类型，默认 task"},
                "title": {"type": "string", "description": "任务标题（可选）"},
                "worker": {"type": "string", "description": "可选：相关 worker 名"},
                "instance": {"type": "string", "description": "可选：相关 ComfyUI 实例名"},
                "prompt_id": {"type": "string", "description": "可选：相关 ComfyUI prompt_id"},
                "conversation_id": {"type": "string", "description": "提交任务的 DSH 会话 id（任务完成后 job-mcp 会唤醒该对话并通知结果）"},
            },
            "required": ["description"],
        },
    },
    {
        "name": "list_jobs",
        "description": "列出最近的 job（含状态 pending/running/done/failed/cancelled、结果摘要、DSH 会话）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "返回条数，默认 20"},
                "status": {"type": "string", "description": "按状态过滤（可选）"},
            },
        },
    },
    {
        "name": "get_job",
        "description": "查看单个 job 的完整信息。",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer", "description": "job id"}},
            "required": ["id"],
        },
    },
    {
        "name": "cancel_job",
        "description": "取消一个 job（pending 直接取消；running 会终止它的 DSH 进程）。",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer", "description": "job id"}},
            "required": ["id"],
        },
    },
]


def _version():
    try:
        from version import VERSION
        return VERSION
    except Exception:
        return "?"


def _post_json(url, payload, timeout=10):
    try:
        req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
        return True
    except Exception:
        return False


def _serv_json(path, payload=None, timeout=15):
    url = SERV.rstrip("/") + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"} if data else {},
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace") or "{}")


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


def _register(serv, name):
    _post_json(serv.rstrip("/") + "/api/mcp/register", {
        "name": name, "hostname": socket.gethostname(), "ip": _local_ip(serv), "version": _version(),
    })


def _heartbeat_loop(serv, name, interval=20):
    while True:
        _post_json(serv.rstrip("/") + "/api/mcp/heartbeat", {"name": name, "version": _version()})
        time.sleep(interval)


def _job_prompt(job):
    title = str(job.get("title") or "")
    kind = str(job.get("kind") or "task")
    desc = str(job.get("description") or title).strip()
    return (
        "你在 ComfyFleet 项目目录下（/home/fireabyss/31-Projects/comfyfleet-dev）。\n"
        "这是一个由 job-mcp 提交的任务。请**使用 goal 模式**（调用 create_goal 建立目标）完成它：\n"
        f"- job #{job.get('id')} [{kind}] {title}\n"
        f"- 任务内容：\n{desc}\n"
        "结束时请调用 update_goal(action=\"complete\") 把 goal 标记完成；"
        "最后一行输出 `DONE: <结果>` 或 `FAILED: <原因>`。"
    )


def _report_status(job_id, status, session=""):
    try:
        _serv_json(f"/api/jobs/{job_id}/status", {"status": status, "session": session}, timeout=10)
    except Exception:
        pass


def _report_result(callback, ok, summary, session=""):
    try:
        url = callback if str(callback).startswith("http") else SERV.rstrip("/") + str(callback)
        body = json.dumps({"ok": bool(ok), "summary": str(summary)[:760], "session": str(session)[:120]},
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
    except Exception as exc:
        print(f"[job-mcp] 回调 serv 失败: {exc}", flush=True)


def _has_failed_line(out):
    for line in str(out or "").splitlines():
        t = line.strip()
        if t.startswith("FAILED") or t.startswith("UNFIXED"):
            return True
    return False


def _wake_conversation(job):
    """job 完成后唤醒提交它的 DSH 对话并告知结果（--session-id 追加一条系统通知）。"""
    conv = str(job.get("conversation_id") or "").strip()
    if not conv:
        return False, "任务未带 conversation_id，跳过唤醒"
    result = str(job.get("result") or job.get("error") or "").strip()[-400:]
    msg = (f"系统通知：你提交的 job #{job.get('id')}「{job.get('title') or ''}」已结束（{job.get('status')}）。"
           f"结果摘要：{result or '（无）'}")
    cmd = [DSH_BIN, "--profile", "headless", "--json", "--approval-policy", "never",
           "--permission-mode", "workspace-write", "--session-id", conv, msg]
    try:
        r = subprocess.run(cmd, cwd=PROJECT_DIR, capture_output=True, text=True, timeout=600)
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        ok = r.returncode == 0
        return ok, (f"已唤醒会话 {conv}" if ok else (out[-400:] or f"rc={r.returncode}"))
    except Exception as exc:
        return False, f"唤醒失败: {exc}"


def _run_job(job, callback):
    """执行一个 job —— 固定使用同一个 DSH 会话（session-id 持久化在 dsh_session.json）。

    首次无 session-id 运行 → 从 `--json` 的 session 事件里拿到 id 持久化；
    之后所有 job 都带 `--session-id <固定 id>` 复用同一会话。
    同一时刻只允许一个 DSH 会话在跑（_JOB_LOCK，任务串行）。
    如果保存的 session-id 失效（unknown session），自动清掉并重试一次新建。
    """
    jid = job.get("id")
    t0 = time.time()
    ok = False
    summary = ""
    session = _load_session_id()
    with _JOB_LOCK:
        _report_status(jid, "running", session)
        try:
            env = os.environ.copy()
            env.setdefault("HOME", "/home/fireabyss")
            for attempt in range(2):
                use_sid = session if attempt == 0 else ""
                proc = subprocess.Popen(_dsh_cmd(_job_prompt(job), use_sid),
                                        cwd=PROJECT_DIR, env=env, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True)
                with _LOCK:
                    _RUNNING[jid] = {"proc": proc}
                try:
                    out, _ = proc.communicate(timeout=TIME_LIMIT)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    out, _ = proc.communicate()
                    out = (out or "") + f"\nFAILED: DSH 执行超时（{TIME_LIMIT}s）"
                out = (out or "").strip()
                rc = proc.returncode
                new_sid, text, kind = _parse_events(out)
                low = out.lower()
                session_invalid = any(k in low for k in ("unknown session", "session not found",
                                                          "no such session", "invalid session"))
                if rc != 0 and use_sid and attempt == 0 and session_invalid and not new_sid:
                    # 固定会话失效（被删了）→ 清掉重试一次创建新会话
                    _save_session_id("")
                    session = ""
                    continue
                if new_sid and new_sid != session:
                    session = new_sid
                if session:
                    _save_session_id(session)
                summary = text[-700:]
                # ok 判定：有 DONE 行或最终事件 completed、且没有 FAILED/UNFIXED 行；
                # （goal-round-driver 在 goal 未标 complete 时会以 rc=1 退出，不能只看 rc）
                ok = (not _has_failed_line(summary)) and bool(summary.strip()) and ("DONE:" in summary or kind == "completed")
                print(f"[job-mcp] job #{jid} rc={rc} 用时 {int(time.time() - t0)}s ok={ok} session={session}", flush=True)
                break
        except Exception as exc:
            summary = f"运行 DSH 失败: {exc}"
            ok = False
        finally:
            with _LOCK:
                _RUNNING.pop(jid, None)
        _report_result(callback, ok, summary, session)
        # 完成后唤醒提交该 job 的对话（结果写回 serv 后重新取最新 job，拿 conversation_id/result/status）
        try:
            latest = _serv_json(f"/api/jobs/{jid}")
            if latest.get("conversation_id"):
                claim = _serv_json(f"/api/jobs/{jid}/wake-claim", {})
                if claim.get("claimed"):
                    wok, wd = _wake_conversation(latest)
                    print(f"[job-mcp] job #{jid} wake ok={wok} {str(wd)[:120]}", flush=True)
                    try:
                        _serv_json(f"/api/jobs/{jid}/wake", {"ok": wok, "detail": wd})
                    except Exception:
                        pass
        except Exception as exc:
            print(f"[job-mcp] job #{jid} 唤醒处理失败: {exc}", flush=True)


def _cancel_local(jid):
    with _LOCK:
        entry = _RUNNING.get(int(jid))
    if not entry:
        return False
    proc = entry.get("proc")
    try:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        return True
    except Exception:
        return False


def _tool_result(text, is_error=False):
    return {"content": [{"type": "text", "text": str(text)}], "isError": bool(is_error)}


def _call_tool(name, args):
    try:
        if name == "submit_job":
            desc = str(args.get("description") or "").strip()
            if not desc:
                raise ValueError("description is required")
            conv = str(args.get("conversation_id") or "").strip()
            j = _serv_json("/api/jobs", {
                "kind": args.get("kind") or "task", "title": args.get("title") or "",
                "description": desc, "worker": args.get("worker") or "",
                "instance": args.get("instance") or "", "prompt_id": args.get("prompt_id") or "",
                "conversation_id": conv,
                "source": "mcp",
            })
            # 没显式传对话 id 时：自动扫描本机 DSH 会话日志，找提交这个 job 的对话 → 写本地对照表 + 回填 serv
            if not conv and j.get("id"):
                try:
                    import conversation_map as _cm
                    needles = [str(args.get("title") or "")[:24], desc[:24], desc[:60]]
                    conv = _cm.discover_and_report(
                        "submit_job", needles,
                        os.path.join(_job_root(), "conversation_map.json"),
                        SERV.rstrip("/") + f"/api/jobs/{int(j['id'])}/conversation",
                        int(j["id"]), extra={"title": args.get("title") or "", "kind": args.get("kind") or "task"})
                    if conv:
                        j["conversation_id"] = conv
                        print(f"[job-mcp] job #{j['id']} 自动关联对话 {conv}", flush=True)
                except Exception as exc:
                    print(f"[job-mcp] 自动发现提交对话失败: {exc}", flush=True)
            return _tool_result(json.dumps(j, ensure_ascii=False))
        if name == "list_jobs":
            q = urllib.parse.urlencode({"limit": args.get("limit") or 20, "status": args.get("status") or ""})
            return _tool_result(json.dumps(_serv_json(f"/api/jobs?{q}"), ensure_ascii=False))
        if name == "get_job":
            job = _serv_json(f"/api/jobs/{int(args.get('id'))}")
            return _tool_result(json.dumps(job, ensure_ascii=False))
        if name == "cancel_job":
            jid = int(args.get("id"))
            _cancel_local(jid)
            r = _serv_json(f"/api/jobs/{jid}/cancel", {})
            return _tool_result(json.dumps(r, ensure_ascii=False))
        raise ValueError(f"unknown tool: {name}")
    except Exception as exc:
        return _tool_result(f"error: {exc}", True)


def _rpc(msg):
    """处理一条 JSON-RPC 请求；通知（无 id）返回 None。"""
    if not isinstance(msg, dict):
        return None
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    try:
        if method == "initialize":
            pv = params.get("protocolVersion") or "2025-03-26"
            result = {
                "protocolVersion": pv,
                "capabilities": {"tools": {"listChanged": False}, "resources": {}},
                "serverInfo": {"name": SERVER_NAME, "version": _version()},
            }
        elif method in ("ping",):
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            result = _call_tool(params.get("name"), params.get("arguments") or {})
        elif method == "resources/list":
            result = {"resources": []}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        elif method == "prompts/list":
            result = {"prompts": []}
        elif method and method.startswith("notifications/"):
            return None
        else:
            if rid is None:
                return None
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    except Exception as exc:
        if rid is None:
            return None
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": str(exc)}}
    if rid is None:
        return None
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _start_job(job, callback):
    jid = job.get("id")
    with _LOCK:
        if jid in _RUNNING:
            return False
    threading.Thread(target=_run_job, args=(job, callback), daemon=True).start()
    return True


class Handler(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, b, "application/json; charset=utf-8")

    def _send(self, code, b, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n).decode("utf-8", "replace") if n else ""

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path == "/health":
            with _LOCK:
                running = list(_RUNNING.keys())
            return self._json(200, {"ok": True, "name": SERVER_NAME, "version": _version(),
                                    "mcp": "/mcp", "dsh": DSH_BIN, "project": PROJECT_DIR,
                                    "serv": SERV, "running": running})
        if path == "/jobs":
            with _LOCK:
                running = list(_RUNNING.keys())
            return self._json(200, {"running": running})
        if path == "/mcp":
            return self._send(405, b"", "text/plain; charset=utf-8")
        return self._json(404, {"error": "not found"})

    def do_DELETE(self):
        if self.path.split("?")[0].rstrip("/") == "/mcp":
            return self._send(200, b"", "text/plain; charset=utf-8")
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")
        if path == "/mcp":
            raw = self._body()
            try:
                data = json.loads(raw or "{}")
            except Exception:
                return self._json(400, {"jsonrpc": "2.0", "id": None,
                                        "error": {"code": -32700, "message": "parse error"}})
            if isinstance(data, list):
                out = [r for r in (_rpc(m) for m in data) if r is not None]
                if not out:
                    return self._send(202, b"", "text/plain; charset=utf-8")
                return self._json(200, out)
            resp = _rpc(data)
            if resp is None:
                return self._send(202, b"", "text/plain; charset=utf-8")
            return self._json(200, resp)
        if path == "/job":
            try:
                body = json.loads(self._body() or "{}")
                job = body.get("job") or {}
                callback = body.get("callback") or "/api/jobs/0/result"
                if _start_job(job, callback):
                    return self._json(200, {"ok": True, "started": True})
                return self._json(409, {"ok": False, "error": "job already running"})
            except Exception as exc:
                return self._json(400, {"error": str(exc)})
        if path.startswith("/job/") and path.endswith("/cancel"):
            jid = path[len("/job/"):-len("/cancel")]
            try:
                _cancel_local(int(jid))
                return self._json(200, {"ok": True})
            except Exception as exc:
                return self._json(400, {"error": str(exc)})
        if path == "/fix":
            # 旧接口：incident 形态 → 视为 comfy-fix job
            try:
                body = json.loads(self._body() or "{}")
                inc = body.get("incident") or {}
                job = {"id": inc.get("id"), "kind": "comfy-fix", "title": "ComfyUI 报错修复",
                       "description": f"worker: {inc.get('worker', '')} 实例: {inc.get('instance', '')} prompt: {inc.get('prompt_id', '')} 报错: {inc.get('error', '')}"}
                callback = body.get("callback") or f"/api/incidents/{inc.get('id', 0)}/fix-result"
                threading.Thread(target=_run_job, args=(job, callback), daemon=True).start()
                return self._json(200, {"ok": True, "started": True})
            except Exception as exc:
                return self._json(400, {"error": str(exc)})
        return self._json(404, {"error": "not found"})

    def log_message(self, *args):
        return


if __name__ == "__main__":
    serv = os.environ.get("CF_SERV_URL", SERV)
    name = os.environ.get("CF_MCP_NAME", "job-mcp")
    try:
        import updater
        updater.on_started(serv, name)
        updater.maybe_update(serv, name)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[job-mcp] 自动更新检查失败: {exc}", flush=True)
    # 启动回收：上一次 job-mcp 进程（如自动更新重启）中断时遗留的 running job → 标 failed
    try:
        r = _serv_json("/api/jobs/recover", {"reason": "job-mcp 重启中断，请重新提交"})
        if r.get("recovered"):
            print(f"[job-mcp] 启动回收僵死 job {r.get('recovered')} 个", flush=True)
    except Exception as exc:
        print(f"[job-mcp] 启动回收 job 失败: {exc}", flush=True)
    _register(serv, name)
    threading.Thread(target=_heartbeat_loop, args=(serv, name), daemon=True).start()
    host = os.environ.get("CF_BRIDGE_HOST", "0.0.0.0")
    print(f"[job-mcp] v{_version()} listening {host}:{PORT} (MCP /mcp) project={PROJECT_DIR} serv={serv} dsh={DSH_BIN}", flush=True)
    ThreadingHTTPServer((host, PORT), Handler).serve_forever()
