"""job-mcp：ComfyFleet 的 job MCP 服务 + DSH goal 模式任务执行器（dev 本机运行，:8799）。

一、MCP Streamable HTTP 入口（给 DSH 的 mcp 客户端，/mcp，JSON-RPC 2.0）：
    initialize / tools/list / tools/call
    工具：
      submit_job(description, kind?, title?, worker?, instance?, prompt_id?)
          → 在 serv 建 job（POST /api/jobs）；serv 再 POST 本服务 /job 执行
      list_jobs(limit?, status?)
      get_job(id)
      cancel_job(id)
      extract_audio(file_path, out_name?)
          → 本机 ffmpeg 抽 16kHz 单声道 wav 到 /home/fireabyss/speech-data/audio/
      list_deliverables(kind?, limit?)
          → 列出 /home/fireabyss/speech-data/ 下的产物（路径/大小/mtime）
二、内部任务执行入口：
    POST /job {job, callback} → 后台线程运行 `dsh --profile headless`（goal 模式）
       开始时 POST /api/jobs/<id>/status {status:'running'}
       结束时 POST <callback> {ok, summary, session}
    POST /job/<id>/cancel → 终止该 job 的 dsh 子进程
三、兼容旧接口：POST /fix（incident 形态，等同提交 comfy-fix job）；GET /health
四、启动时登记/心跳 serv；自动更新走 serv 签名清单（launcher.py/updater.py）
"""
import glob
import hashlib
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import uuid
import queue as _queue
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import task_core as tc
import speech_tools as st
try:
    import serv_auth
    serv_auth.install()
except Exception:
    pass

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

# MCP Streamable HTTP 会话：initialize 发 Mcp-Session-Id，客户端后续请求带上。
# 工具清单内容变化时（发布/升级，进程重启后天然为新清单）通过 GET /mcp SSE 推
# notifications/tools/list_changed，让 DSH 的 mcp-client 无需重启即可刷新工具列表。
_MCP_SESSIONS = {}          # sid -> {"created": ts, "sse": queue.Queue | None, "tools_sig": str}
_MCP_SESSIONS_LOCK = threading.Lock()
_MCP_SESSION_TTL = 86400     # 秒：超过一天无活动的会话清理


def _tools_signature():
    try:
        names = sorted(str(t.get("name") or "") for t in (TOOLS + tc.TOOLS + st.TOOLS))
        return hashlib.sha256(",".join(names).encode("utf-8")).hexdigest()[:16]
    except Exception:
        return ""


def _mcp_session_get(sid, touch=True):
    if not sid:
        return None
    with _MCP_SESSIONS_LOCK:
        rec = _MCP_SESSIONS.get(sid)
        if rec and touch:
            rec["at"] = time.time()
        return rec


def _mcp_session_new():
    sid = uuid.uuid4().hex
    with _MCP_SESSIONS_LOCK:
        # 清理过期
        now = time.time()
        for k in [k for k, v in _MCP_SESSIONS.items() if now - (v.get("at") or 0) > _MCP_SESSION_TTL]:
            _MCP_SESSIONS.pop(k, None)
        _MCP_SESSIONS[sid] = {"created": now, "at": now, "sse": None, "tools_sig": _tools_signature()}
    return sid


def _mcp_notify_tools_changed():
    """向所有已建 SSE 流的会话推送 tools/list_changed（发布新版后调用）。"""
    sig = _tools_signature()
    n = 0
    msg = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed", "params": {}}
    with _MCP_SESSIONS_LOCK:
        for sid, rec in _MCP_SESSIONS.items():
            if rec.get("tools_sig") == sig:
                continue
            rec["tools_sig"] = sig
            q = rec.get("sse")
            if q is not None:
                try:
                    q.put_nowait(msg)
                    n += 1
                except Exception:
                    pass
    return n

_JOB_LOCK = threading.Lock()  # 固定会话：同一时刻只跑一个 DSH 会话（任务串行）






# ── headless 执行用的 DSH_HOME（与用户 web 实例隔离）──
# 背景（2026-12-25）：DSH web 服务（3080）会对它见过的会话长期持有 flock 写锁，
# job-mcp 用 --session-id 复用 slot 会话时报
# "session ... is already owned by an active write handle"（实测 slot 11/12/13 全中）。
# 根因是 slot 会话与 web 共用 ~/.dsh/sessions 同一份存储。
# 解法：headless 子进程用独立的 DSH_HOME（默认 ~/.dsh-headless），
#   · 凭据/账号/插件配置软链回 ~/.dsh（provider 照常可用）；
#   · sessions/ 与 storages/ 是真实独立目录 → web 完全看不到 slot 会话，不会抢锁；
#   · 副作用正好是我们要的：执行对话不再出现在用户的会话列表里，不产生垃圾对话。
DSH_HOME = os.path.expanduser(os.environ.get("CF_DSH_HOME") or "~/.dsh-headless")
if not os.path.isdir(os.path.join(DSH_HOME, "sessions")):
    DSH_HOME = os.path.expanduser("~/.dsh")

SLOTS_FILE = os.environ.get("CF_JOB_MCP_SLOTS_FILE") or os.path.join(_job_root(), "job_sessions.json")
TASKS_FILE = os.environ.get("CF_JOB_MCP_TASKS_FILE") or os.path.join(_job_root(), "job_tasks.json")
SLOT_NAMES = ["11-serv任务1", "12-serv任务2", "13-serv任务3"]
_SLOTS = []            # [{name, session_id, busy, job_id}]
_SLOT_COND = threading.Condition()
_LOCAL_TASKS = {}      # job id → 本地任务记录（任务列表/队列，重启后靠它续跑）
_LOCAL_TASKS_LOCK = threading.Lock()


def _slots_load():
    try:
        with open(SLOTS_FILE, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return d.get("slots") if isinstance(d, dict) else []
    except Exception:
        return []


def _slots_save():
    try:
        tmp = SLOTS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"slots": [{"name": s["name"], "session_id": s["session_id"]} for s in _SLOTS],
                       "updated_at": int(time.time() * 1000)}, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, SLOTS_FILE)
    except Exception:
        pass


def _session_dirs(sid):
    name = str(sid) if str(sid).startswith("session-") else f"session-{sid}"
    try:
        return [d for d in glob.glob(os.path.join(DSH_HOME, "sessions", "*", name)) if os.path.isdir(d)]
    except Exception:
        return []




def _session_log_path(sid):
    dirs = _session_dirs(sid)
    if not dirs:
        return ""
    return os.path.join(dirs[0], "session.v4.jsonl.zstd")


def _repair_session_header_frame(sid):
    """把「整份日志压成 1 个 zstd frame」的旧会话重写成「头帧 + 事件帧」。

    DSH 0.3.0-rc.3 读会话时要求第一帧恰好只有 header 一行
    （dsh-session-persistence-jsonl 的 assertZstdHeaderFrame），而旧版 job-mcp
    建的 slot 会话整份日志被压成一帧 → 复用 --session-id 必报
    "first frame is not exactly one header line"。已存在的旧会话就地修好即可复用。
    返回 True=文件已是多帧或已修好；False=修不了。
    """
    f = _session_log_path(sid)
    if not f or not os.path.isfile(f):
        return False
    try:
        raw = open(f, "rb").read()
        # 扫描 zstd frame 个数（magic 0xFD2FB528 小端 = 28 b5 2f fd）
        n = raw.count(b"\x28\xb5\x2f\xfd")
        if n > 1:
            return True   # 已是多帧，不用修
        # 用 node 的 zstd 解压 → 按第一行切 → 分别压缩成两帧（保留 checksum）
        js = (
            "const fs=require('fs'),z=require('zlib');"
            "const f=process.argv[1];const raw=fs.readFileSync(f);"
            "const txt=z.zstdDecompressSync(raw).toString('utf8');"
            "const nl=txt.indexOf('\n');if(nl<0)process.exit(2);"
            "const o={params:{[z.constants.ZSTD_c_checksumFlag]:1}};"
            "const f1=z.zstdCompressSync(Buffer.from(txt.slice(0,nl+1),'utf8'),o);"
            "const rest=txt.slice(nl+1);"
            "const f2=rest.length?z.zstdCompressSync(Buffer.from(rest,'utf8'),o):Buffer.alloc(0);"
            "fs.writeFileSync(f+'.tmp',Buffer.concat([f1,f2]));"
        )
        r = subprocess.run(["node", "-e", js, f], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            print(f"[job-mcp] 修复会话帧失败 {sid}: {r.stderr[:200]}", flush=True)
            return False
        os.replace(f + ".tmp", f)
        print(f"[job-mcp] 会话 {sid} 已从单帧修复为头帧+事件帧", flush=True)
        return True
    except Exception as exc:
        print(f"[job-mcp] 修复会话帧异常 {sid}: {exc}", flush=True)
        return False


def _session_ok(sid):
    """会话目录存在且 zstd 日志能正常读取（防损坏会话一直拖垮 job）。"""
    dirs = _session_dirs(sid)
    if not dirs:
        return False
    f = os.path.join(dirs[0], "session.v4.jsonl.zstd")
    if not os.path.isfile(f):
        return False
    try:
        r = subprocess.run(["zstdcat", f], capture_output=True, timeout=15)
        ok = r.returncode == 0 and len(r.stdout) > 0
    except Exception:
        return False
    if ok:
        # 单帧旧格式能被 zstdcat 读，但 DSH 复用时必报 corrupt → 顺手修好
        _repair_session_header_frame(sid)
    return ok


def _session_cwd(sid):
    """会话所属的工作目录（唤醒时用，会话必须在它自己的项目目录下被 dsh 打开）。"""
    try:
        uuid = str(sid)
        if uuid.startswith("session-"):
            uuid = uuid[len("session-"):]
        p = os.path.join(DSH_HOME, "storages", "session_projcache", "sessions", f"{uuid}.json")
        with open(p, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return str((d.get("record") or {}).get("identity", {}).get("cwd") or "")
    except Exception:
        return ""


def _set_session_title(sid, title):
    """给会话改标题：只改 projcache 标题（不重写 zstd 会话日志 —— 重写会与 DSH 进程并发写冲突导致会话日志损坏）。"""
    try:
        uuid = sid[len("session-"):] if str(sid).startswith("session-") else str(sid)
        pc = os.path.join(DSH_HOME, "storages", "session_projcache", "sessions", f"session-{uuid}.json")
        if not os.path.exists(pc):
            pc = os.path.join(DSH_HOME, "storages", "session_projcache", "sessions", f"{uuid}.json")
        if not os.path.exists(pc):
            return False
        with open(pc, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        rows = (d.get("record") or {}).get("rows")
        if not isinstance(rows, dict):
            return False
        seq = int((rows.get("title") or {}).get("seq") or 0) + 1
        now = int(time.time() * 1000)
        rows["title"] = {"ver": 1, "seq": seq, "val": str(title)}
        rows["titleSnapshot"] = {"ver": 1, "seq": seq, "val": {
            "title": str(title), "messageSeqs": [], "source": {"kind": "user"},
            "eventSeq": seq, "updatedAt": now}}
        tmp2 = pc + ".tmp"
        with open(tmp2, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False)
        os.replace(tmp2, pc)
        return True
    except Exception as exc:
        print(f"[job-mcp] 设置会话标题失败 {sid}: {exc}", flush=True)
        return False


def _session_dir_names():
    """当前 DSH_HOME 下已存在的会话目录名集合（用于识别本次新建的会话）。"""
    try:
        return {os.path.basename(d) for d in glob.glob(os.path.join(DSH_HOME, "sessions", "*", "session-*"))
                if os.path.isdir(d)}
    except Exception:
        return set()


def _dsh_new_session(prompt, timeout=180):
    """新建一个 DSH 会话（headless 跑一轮），返回 session id。

    provider 限流/认证故障时 dsh 会在建会话后立刻 401 退出，stdout 里可能没有
    session 事件 —— 但**会话目录与日志已经写好了**（第一帧就是 header）。
    所以这里再兜一层：比对调用前后的会话目录，取新增的那个作为结果。
    否则 provider 一挂，三个 slot 执行对话就永远建不出来（实测 2026-12-25）。
    """
    before = _session_dir_names()
    try:
        env = _dsh_env()
        r = subprocess.run(_dsh_cmd(prompt, ""), cwd=PROJECT_DIR, env=env,
                           capture_output=True, text=True, timeout=timeout)
        sid, _text, _kind = _parse_events(r.stdout or "")
        if sid:
            return sid
        if not sid:
            print(f"[job-mcp] 新建会话无 session 事件：bin={DSH_BIN} home={DSH_HOME} rc={r.returncode} "
                  f"stdout={len(r.stdout or '')}B stderr={(r.stderr or '')[:200]!r}", flush=True)
        for line in (r.stdout or "").splitlines():
            if '"type":"session"' in line.replace(" ", ""):
                try:
                    obj = json.loads(line)
                    if obj.get("sessionId"):
                        return str(obj["sessionId"])
                except Exception:
                    continue
    except Exception as exc:
        print(f"[job-mcp] 新建 DSH 会话失败: {exc}", flush=True)
    # 兜底：本次调用新建出来的会话目录
    try:
        new_dirs = [d for d in _session_dir_names() if d not in before]
        if new_dirs:
            def _mtime(name):
                for d in glob.glob(os.path.join(DSH_HOME, "sessions", "*", name)):
                    try:
                        return os.path.getmtime(d)
                    except Exception:
                        return 0
                return 0
            newest = max(new_dirs, key=_mtime)
            print(f"[job-mcp] 从新建会话目录恢复 session id: {newest}", flush=True)
            return newest
    except Exception as exc:
        print(f"[job-mcp] 会话目录兜底失败: {exc}", flush=True)
    return ""


def _new_slot_session(name):
    sid = _dsh_new_session(f"你是 ComfyFleet 的 serv 任务执行对话「{name}」。这是初始化，回复 OK 即可。")
    if sid:
        _set_session_title(sid, name)
    return sid


def _ensure_slots(serv=None):
    """启动时确保三个 serv 执行对话存在（有就复用、没有就拉起），并改标题、登记到 serv。"""
    global _SLOTS
    old = {str(s.get("name")): str(s.get("session_id") or "") for s in _slots_load() if s.get("name")}
    slots = []
    for name in SLOT_NAMES:
        sid = old.get(name, "")
        if not sid or not _session_ok(sid):
            sid = _new_slot_session(name)
        else:
            try:
                _set_session_title(sid, name)   # 已有会话：确保标题就是规定名字
            except Exception:
                pass
        slots.append({"name": name, "session_id": sid, "busy": False, "job_id": None})
        print(f"[job-mcp] 执行对话 {name} → {sid or '创建失败'}", flush=True)
    with _SLOT_COND:
        _SLOTS[:] = slots
        _SLOT_COND.notify_all()
    _slots_save()
    if serv and any(s["session_id"] for s in slots):
        try:
            _serv_json("/api/job-sessions", {"slots": [{"name": s["name"], "session_id": s["session_id"]}
                                                       for s in slots if s["session_id"]]}, timeout=10)
        except Exception:
            pass


def _acquire_slot(jid):
    """按 11→12→13 顺序取第一个空闲对话；都忙就等。"""
    with _SLOT_COND:
        while True:
            for s in _SLOTS:
                if not s["busy"] and s["session_id"]:
                    s["busy"] = True
                    s["job_id"] = jid
                    return s
            _SLOT_COND.wait(timeout=5)


def _release_slot(slot):
    with _SLOT_COND:
        for s in _SLOTS:
            if s.get("name") == slot.get("name"):
                s["busy"] = False
                s["job_id"] = None
        _SLOT_COND.notify_all()




def _tasks_load():
    global _LOCAL_TASKS
    try:
        with open(TASKS_FILE, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        _LOCAL_TASKS = d if isinstance(d, dict) else {}
    except Exception:
        _LOCAL_TASKS = {}


def _tasks_save():
    try:
        tmp = TASKS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_LOCAL_TASKS, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, TASKS_FILE)
    except Exception:
        pass


# provider 侧临时故障的特征串：认证被拒 / 限流 / 账号池耗尽。
# 这些**不是** agent 修不好，而是模型服务临时不可用 —— 记 failed 会永久丢掉重试机会
# （实测 2026-12-23：job#9009 撞 401 access_rejected，job#9010 撞 429 RATE_LIMIT）。
_PROVIDER_FAULT_MARKERS = (
    "rate_limit", "ratelimit", "soft_rate", "access_rejected",
    "pooled account", "throttled", "429", "4011", "authentication",
)


def _is_provider_fault(text):
    """这份输出是不是 provider 侧临时故障（认证/限流），而非任务本身失败。"""
    low = str(text or "").lower()
    if not low:
        return False
    failed_markers = ("rate_limit", "soft_rate", "access_rejected", "authentication",
                      "throttled", "pooled account")
    return any(m in low for m in failed_markers) and any(m in low for m in _PROVIDER_FAULT_MARKERS)


def _local_task_set(jid, **kw):
    with _LOCAL_TASKS_LOCK:
        cur = _LOCAL_TASKS.setdefault(str(jid), {})
        cur.update(kw)
        cur["updated_at"] = int(time.time() * 1000)
        _tasks_save()


def _dsh_env():
    """dsh headless 子进程的环境：独立 DSH_HOME（slot 会话与 DSH web 实例物理隔离，
    避免 web 长期持有写锁导致 --session-id 复用报 already owned）。"""
    env = os.environ.copy()
    env.setdefault("HOME", "/home/fireabyss")
    env["DSH_HOME"] = DSH_HOME
    return env


def _dsh_cmd(prompt, sid):
    cmd = [DSH_BIN, "--profile", "headless", "--json", "--approval-policy", "never",
           "--permission-mode", "workspace-write"]

    # 固定复用 slot 会话（11/12/13 三个执行对话），**不能**每个 job 新建会话：
    # 实测 2026-12-24 一夜之间刷出 44 个「你在 ComfyFleet 项目目录下」垃圾对话
    # （provider 401 重试器每 2 分钟触发一次 job，每次都新建一个会话）。
    # 只有当 sid 为空（新建 slot 初始化）或显式 CF_JOB_MCP_REUSE_SESSION=0 时才不传。
    if sid and os.environ.get("CF_JOB_MCP_REUSE_SESSION") != "0":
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


def _rules_block():
    """取现行规约（本地缓存，后台已同步），嵌入新建 job 的提示；失败则提示先调 get_rules。"""
    try:
        rd = tc.get_rules_cached()
        if not (rd or {}).get("content"):
            tc.sync_rules_from_serv()
            rd = tc.get_rules_cached()
        if not (rd or {}).get("content"):
            raise RuntimeError("规则尚未同步到本地")
        return (f"现行 MCP 规约（版本 {rd.get('version') or '?'}，更新于 {rd.get('updated_at') or '?'}；"
                f"一切以本文为准，也可随时调用 get_rules 查最新版）：\n{rd.get('content') or ''}\n")
    except Exception:
        return "请先调用 job MCP 工具 get_rules 读取现行 MCP 规约（含版本号）；派卡/步数/LoRA/显存等规则以该文档为准。\n"


def _job_prompt(job):
    title = str(job.get("title") or "")
    kind = str(job.get("kind") or "task")
    desc = str(job.get("description") or title).strip()
    return (
        "你在 ComfyFleet 项目目录下（/home/fireabyss/31-Projects/comfyfleet-dev）。\n"
        "这是一个由 job-mcp 提交的任务：\n"
        "- 需要多步执行或等待产物的任务：请使用 goal 模式（调用 create_goal 建立目标）完成它；\n"
        "- 一次性操作（如只提交工作流拿 prompt_id）：直接执行即可（无需 goal）；\n"
        f"- job #{job.get('id')} [{kind}] {title}\n"
        f"- 任务内容：\n{desc}\n"
        "⚠ 生成任务提交规则（最高优先级）：所有 ComfyUI 生成任务统一经 job MCP submit_task 提交到 serv 队列"
        "（POST http://192.168.188.11:8787/api/queue-tasks，target_instance 留空），然后轮询 GET /api/queue-tasks/<id> "
        "直到 status=verified（成功）或 failed/error（失败）再回报。serv 队列保证每张显卡同时只执行 1 个任务。\n"
        + _rules_block() +
        "如果创建了 goal，结束时请调用 update_goal(action=\"complete\") 把 goal 标记完成；"
        "最后一行输出 `DONE: <结果>` 或 `FAILED: <原因>`。"
    )


def _report_status(job_id, status, session=""):
    try:
        _serv_json(f"/api/jobs/{job_id}/status", {"status": status, "session": session}, timeout=10)
    except Exception:
        pass


def _report_result(callback, ok, summary, session="", provider_fault=False):
    try:
        url = callback if str(callback).startswith("http") else SERV.rstrip("/") + str(callback)
        body = json.dumps({"ok": bool(ok), "summary": str(summary)[:760], "session": str(session)[:120],
                           "provider_fault": bool(provider_fault)},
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


def _notify_text(conv, msg):
    conv = str(conv or "").strip()
    if not conv:
        return False, "no conversation_id"
    cwd = _session_cwd(conv) or PROJECT_DIR
    cmd = [DSH_BIN, "--profile", "headless", "--json", "--approval-policy", "never",
           "--permission-mode", "workspace-write", "--session-id", conv, str(msg)]
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=600)
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        ok = r.returncode == 0
        if ok:
            return True, f"已通知会话 {conv}"
        # headless 不能 compose web（standard preset）会话 → 走 DSH web 网关 RPC 兜底
        try:
            import web_wake
            wok, wmsg = web_wake.notify(conv, msg)
            if wok:
                return True, wmsg
            return False, (out[-300:] or f"rc={r.returncode}") + f"；{wmsg}"
        except Exception as exc:
            return False, (out[-300:] or f"rc={r.returncode}") + f"；web 兜底异常: {exc}"
    except Exception as exc:
        return False, f"通知失败: {exc}"


def _wake_conversation(job):
    """job 完成后唤醒提交它的 DSH 对话并告知结果（--session-id 追加一条系统通知）。"""
    conv = str(job.get("conversation_id") or "").strip()
    if not conv:
        return False, "任务未带 conversation_id，跳过唤醒"
    result = str(job.get("result") or job.get("error") or "").strip()[-400:]
    arts = []
    for a in (job.get("artifacts") or []):
        fn = str(a.get("filename") or a.get("name") or "")
        u = str(a.get("url") or "")
        if u: arts.append(f"{fn or '产物'}（curl -s {u} -o {fn or 'out'} 下载）")
    msg = (f"系统通知：你提交的 job #{job.get('id')}「{job.get('title') or ''}」已结束（{job.get('status')}）。"
           f"结果摘要：{result or '（无）'}"
           + (f"；产物：{'；'.join(arts)}" if arts else ""))
    cmd = [DSH_BIN, "--profile", "headless", "--json", "--approval-policy", "never",
           "--permission-mode", "workspace-write", "--session-id", conv, msg]
    cwd = _session_cwd(conv) or PROJECT_DIR
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=600)
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        ok = r.returncode == 0
        if ok:
            return True, f"已唤醒会话 {conv}"
        try:
            import web_wake
            wok, wmsg = web_wake.notify(conv, msg)
            if wok:
                return True, wmsg
            return False, (out[-300:] or f"rc={r.returncode}") + f"；{wmsg}"
        except Exception as exc:
            return False, (out[-300:] or f"rc={r.returncode}") + f"；web 兜底异常: {exc}"
    except Exception as exc:
        return False, f"唤醒失败: {exc}"


def _run_job(job, callback):
    """执行一个 job：先按 11→12→13 顺序取一个空闲 serv 对话（slot），在它的 DSH 会话里跑 goal。"""
    jid = job.get("id")
    t0 = time.time()
    ok = False
    summary = ""
    slot = _acquire_slot(jid)
    session = slot["session_id"]
    _local_task_set(jid, job_id=jid, title=job.get("title") or "", kind=job.get("kind") or "task",
                    slot=slot["name"], session=session, status="running", started_at=int(t0 * 1000))
    try:
        _report_status(jid, "running", session)
        try:
            _serv_json(f"/api/jobs/{jid}/assign", {"slot": slot["name"], "session": session}, timeout=10)
        except Exception:
            pass
        env = _dsh_env()
        for attempt in range(2):
            proc = subprocess.Popen(_dsh_cmd(_job_prompt(job), session),
                                    cwd=PROJECT_DIR, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True)
            with _LOCK:
                _RUNNING[jid] = {"proc": proc, "slot": slot["name"]}
            _local_task_set(jid, pid=proc.pid)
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
            if rc != 0 and session_invalid and attempt == 0 and not new_sid:
                # 不再「降级为新会话」自动新建对话 —— 失败并提示（避免产生多出来的对话）；
                # slot 会话损坏由启动时的 _ensure_slots（_session_ok 校验）统一重建
                summary = f"slot 会话不可用（{session} 损坏/丢失）；请检查并重启 job-mcp 让其按标题重建执行对话"
                ok = False
                print(f"[job-mcp] job #{jid} {summary}", flush=True)
                break
            summary = text[-700:]
            ok = (not _has_failed_line(summary)) and bool(summary.strip()) and ("DONE:" in summary or kind == "completed")
            provider_fault = (not ok) and _is_provider_fault(out)
            if provider_fault:
                # provider 临时故障（认证/限流）→ 不算任务失败，标 pending 等重试
                print(f"[job-mcp] job #{jid} provider 临时故障（认证/限流），标 pending 等重试："
                      f"{summary[:160]}", flush=True)
            print(f"[job-mcp] job #{jid} rc={rc} 用时 {int(time.time() - t0)}s ok={ok} 对话={slot['name']} session={session}", flush=True)
            break
    except Exception as exc:
        summary = f"运行 DSH 失败: {exc}"
        ok = False
    finally:
        with _LOCK:
            _RUNNING.pop(jid, None)
        # provider 故障 → status=pending（可重试），不是 failed
        _status = "done" if ok else ("pending" if provider_fault else "failed")
        _local_task_set(jid, status=_status, finished_at=int(time.time() * 1000),
                        ok=ok, summary=summary[-800:])
        _report_result(callback, ok, summary, session, provider_fault=provider_fault)
        _release_slot(slot)
        try:
            _set_session_title(session, slot.get("name") or "")   # 任务结束后确保标题未被自动标题覆盖
        except Exception:
            pass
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


def _resume_pending(serv=None):
    """启动续跑：读本地任务表 + serv 上未完成的 job（pending/running），按顺序重新派发（重启不丢任务）。"""
    try:
        data = _serv_json("/api/jobs?limit=40", timeout=10)
    except Exception:
        data = {}
    jobs = data.get("jobs") or []
    for job in reversed(jobs):   # 旧的先跑
        try:
            jid = int(job.get("id") or 0)
            if not jid:
                continue
            if job.get("status") in ("pending", "running"):
                _local_task_set(jid, job_id=jid, title=job.get("title") or "", kind=job.get("kind") or "task",
                                status="queued")
                if _start_job(job, f"/api/jobs/{jid}/result"):
                    print(f"[job-mcp] 启动续跑 job #{jid} ({job.get('status')})", flush=True)
        except Exception:
            continue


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
        # 按 task_core 实际注册的工具名动态转发（新增工具不用再改这里）
        if name in {t.get("name") for t in (tc.TOOLS or [])}:
            return tc._call_tool(name, args)
        if name in ('extract_audio', 'list_deliverables'):
            return st._call_tool(name, args)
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
                "capabilities": {"tools": {"listChanged": True}, "resources": {}},
                "serverInfo": {"name": SERVER_NAME, "version": _version()},
            }
        elif method in ("ping",):
            result = {}
        elif method == "tools/list":
            result = {"tools": (TOOLS + tc.TOOLS + st.TOOLS)}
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
    def _json(self, code, obj, extra=None):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, b, "application/json; charset=utf-8", extra)

    def _send(self, code, b, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        for k, v in (extra or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n).decode("utf-8", "replace") if n else ""

    def _session_id(self):
        return (self.headers.get("Mcp-Session-Id") or "").strip()

    def _mcp_sse_stream(self, sid):
        """GET /mcp：SSE 流，推送 list_changed 通知 + 心跳。"""
        q = _queue.Queue()
        rec = _mcp_session_get(sid)
        if rec is None:
            return self._send(404, b"", "text/plain; charset=utf-8")
        rec["sse"] = q
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            last_sig = rec.get("tools_sig") or ""
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    item = q.get(timeout=15)
                    if item is None:
                        break
                    if isinstance(item, dict) and item.get("method") == "notifications/tools/list_changed":
                        self.wfile.write(("data: " + json.dumps(item, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    else:
                        self.wfile.write(b": heartbeat\n\n")
                except _queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            rec["sse"] = None

    def _serve_product(self, raw_path):
        """GET /products/<YYYY/MM/DD/文件名>：从 MCP 产物缓存流式返回文件（支持 Range）。"""
        rel = urllib.parse.unquote(raw_path[len("/products/"):])
        root = os.path.abspath(tc.PRODUCT_CACHE_DIR)
        file_path = os.path.abspath(os.path.join(root, rel))
        if not file_path.startswith(root + os.sep) or not os.path.isfile(file_path):
            return self._json(404, {"error": "产物不存在（可能已超过缓存期被清理）"})
        ext = os.path.splitext(file_path)[1].lower()
        ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
                 ".gif": "image/gif", ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
                 ".mkv": "video/x-matroska", ".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
                 ".json": "application/json", ".txt": "text/plain; charset=utf-8"}.get(ext, "application/octet-stream")
        size = os.path.getsize(file_path)
        rng = self.headers.get("Range") or ""
        m = __import__("re").match(r"bytes=(\d*)-(\d*)$", rng.strip())
        start, end = 0, size - 1
        code = 200
        if m:
            s1, s2 = m.group(1), m.group(2)
            if s1 == "" and s2 != "":
                start = max(0, size - int(s2)); end = size - 1
            else:
                if s1 != "":
                    start = int(s1)
                if s2 != "":
                    end = int(s2)
            if start > end or start >= size:
                self.send_response(416); self.send_header("Content-Range", f"bytes */{size}"); self.end_headers(); return
            end = min(end, size - 1)
            code = 206
        try:
            with open(file_path, "rb") as fh:
                fh.seek(start)
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                if code == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                remain = end - start + 1
                while remain > 0:
                    chunk = fh.read(min(1024 * 1024, remain))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remain -= len(chunk)
        except Exception:
            pass

    def do_GET(self):
        raw_path = urllib.parse.urlsplit(self.path).path
        if raw_path.startswith("/products/"):
            return self._serve_product(raw_path)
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
            sid = self._session_id()
            if not sid or _mcp_session_get(sid) is None:
                # 无会话的旧客户端：405 表示不支持 GET SSE（继续按 stateless 工作）
                return self._send(405, b"", "text/plain; charset=utf-8")
            return self._mcp_sse_stream(sid)
        return self._json(404, {"error": "not found"})

    def do_DELETE(self):
        if self.path.split("?")[0].rstrip("/") == "/mcp":
            sid = self._session_id()
            if sid:
                with _MCP_SESSIONS_LOCK:
                    rec = _MCP_SESSIONS.get(sid)
                    if rec and rec.get("sse") is not None:
                        try: rec["sse"].put_nowait(None)
                        except Exception: pass
                    _MCP_SESSIONS.pop(sid, None)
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
            sid = self._session_id()
            rec = _mcp_session_get(sid) if sid else None
            # initialize 新建会话并在响应头回传 Mcp-Session-Id；后续请求带会话则校验
            is_init = (data.get("method") == "initialize") if isinstance(data, dict) else any(
                isinstance(m, dict) and m.get("method") == "initialize" for m in data)
            if is_init:
                sid = _mcp_session_new()
                rec = _mcp_session_get(sid)
            elif sid and rec is None:
                # 未知会话（典型：job-mcp 重启后 DSH 仍持旧 sid）→ 404 触发 SDK 重连并重新 tools/list
                return self._json(404, {"jsonrpc": "2.0", "id": None,
                                        "error": {"code": -32001, "message": "Session not found（服务端已重启，请重连）"}})
            extra = {"Mcp-Session-Id": sid} if sid else {}
            if isinstance(data, list):
                out = [r for r in (_rpc(m) for m in data) if r is not None]
                if not out:
                    return self._send(202, b"", "text/plain; charset=utf-8", extra)
                return self._json(200, out)
            resp = _rpc(data)
            if resp is None:
                return self._send(202, b"", "text/plain; charset=utf-8", extra)
            return self._json(200, resp, extra)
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
        if path == "/recover":
            try:
                data = json.loads(self._body() or "{}")
            except Exception:
                data = {}
            ok, msg = tc.recover_service(str(data.get("target") or ""), str(data.get("name") or data.get("worker") or ""))
            return self._json(200 if ok else 500, {"ok": ok, "target": data.get("target"), "message": msg})
        if path == "/notify":
            try:
                data = json.loads(self._body() or "{}")
            except Exception:
                data = {}
            ok, msg = _notify_text(data.get("conversation_id"), data.get("text") or data.get("message") or "")
            return self._json(200 if ok else 500, {"ok": ok, "message": msg})
        if path == "/object-info":
            try:
                data = json.loads(self._body() or "{}")
            except Exception as exc:
                return self._json(400, {"ok": False, "error": f"bad json: {exc}"})
            try:
                meta = tc.save_object_info(data)
                return self._json(200, {"ok": True, "worker": meta.get("worker"), "instance": meta.get("instance"),
                                        "sha256": meta.get("sha256"), "fetched_at": meta.get("fetched_at")})
            except Exception as exc:
                return self._json(400, {"ok": False, "error": str(exc)})
        if path == "/product-ready":
            try:
                data = json.loads(self._body() or "{}")
            except Exception:
                data = {}
            threading.Thread(target=tc.handle_product_ready, args=(data,), daemon=True).start()
            return self._json(200, {"ok": True, "accepted": True})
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
    # 启动：读本地任务表 → 确保三个 serv 执行对话（11/12/13）在 → 续跑未完成 job（重启不丢任务）
    _tasks_load()
    print(f"[job-mcp] 本地任务表已读取 {len(_LOCAL_TASKS)} 条", flush=True)

    def _boot_pool():
        try:
            _ensure_slots(serv)
            _resume_pending(serv)
        except Exception as exc:
            print(f"[job-mcp] 启动恢复执行对话/续跑失败: {exc}", flush=True)

    threading.Thread(target=_boot_pool, daemon=True).start()
    _register(serv, name)
    threading.Thread(target=_heartbeat_loop, args=(serv, name), daemon=True).start()
    try:
        threading.Thread(target=tc._validate_loop, daemon=True).start()
        print("[job-mcp] task 校验循环已启动（产物缓存+唤醒由 serv /product-ready 推送触发）", flush=True)
    except Exception as exc:
        print(f"[job-mcp] 启动 task 校验循环失败: {exc}", flush=True)

    def _product_cleanup_loop():
        print(f"[product] 缓存目录 {tc.PRODUCT_CACHE_DIR}（保留 {tc.PRODUCT_CACHE_TTL_DAYS:g} 天，自动清理）", flush=True)
        while True:
            try:
                n = tc.cleanup_product_cache()
                if n:
                    print(f"[product] 已清理过期产物 {n} 个", flush=True)
            except Exception as exc:
                print(f"[product] 清理异常: {exc}", flush=True)
            time.sleep(3600)
    threading.Thread(target=_product_cleanup_loop, daemon=True).start()

    def _background_sync_loop():
        """后台同步：完全不依赖 agent 调用。

        · **object_info**：
          ① 推送（主）：serv 在 worker 上报且内容有变化时主动 POST /object-info 到这里，落盘即更新。
          ② 定时核对（兜底）：每 5 分钟比对一次 serv 索引的 sha/fetched_at，有差异才下载。
          推送万一丢了（重启/网络断），这里能补上。
        · **规则文档**：每 5 分钟拉一次 serv 的 /api/rules 存本地，agent 与新建 job 的提示都读本地。

        agent 调 get_object_info / get_rules 时**只读本地**，不再触发同步 ——
        刷新不该看 agent 在不在线。
        """
        def _once(tag):
            try:
                n = tc.sync_object_info_from_serv()
                if n:
                    print(f"[object_info] {tag}同步 serv：刷新 {n} 个实例", flush=True)
            except Exception as exc:
                print(f"[object_info] {tag}同步失败: {exc}", flush=True)
            try:
                if tc.sync_rules_from_serv():
                    v = tc.get_rules_cached().get("version")
                    print(f"[rules] {tag}同步 serv 规约：版本 {v}", flush=True)
            except Exception as exc:
                print(f"[rules] {tag}同步失败: {exc}", flush=True)

        _once("启动")
        while True:
            time.sleep(300)
            _once("定时")

    threading.Thread(target=_background_sync_loop, daemon=True).start()
    host = os.environ.get("CF_BRIDGE_HOST", "0.0.0.0")
    print(f"[job-mcp] v{_version()} listening {host}:{PORT} (MCP /mcp) project={PROJECT_DIR} serv={serv} dsh={DSH_BIN}", flush=True)
    ThreadingHTTPServer((host, PORT), Handler).serve_forever()
