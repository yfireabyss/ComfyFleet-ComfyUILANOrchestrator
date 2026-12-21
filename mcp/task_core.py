"""生成任务工具模块（已合并进 job-mcp：submit_task/list_tasks/get_task/产物校验与唤醒）。

一、MCP Streamable HTTP（/mcp，JSON-RPC 2.0）工具：
   submit_task(prompt, target_worker?, target_instance?, message?, conversation_id?, max_attempts?)
       → POST serv /api/queue-tasks（source='mcp'）→ 返回任务 id（待 worker 领取执行）
   list_tasks(limit?, status?)、get_task(id)、cancel_task(id)
二、校验 + 唤醒循环（每 4 秒）：
   GET serv /api/queue-tasks?status=produced
   → 下载产物、校验合法性（非空 + 文件头 magic；视频/音频有 ffprobe 则再校验可解码）
   → POST /api/queue-tasks/<id>/verify {ok, reason}
        ok → 若任务带 conversation_id：唤醒该 DSH 会话
             `dsh --profile headless --json --session-id <conv> "系统通知：…"`
             → POST /api/queue-tasks/<id>/wake {ok, detail}
        fail → serv 按重试次数退回 pending 或标 failed
三、启动登记/心跳 serv；自动更新走签名清单（CF_UPDATE_BASE=/api/mcp）
"""
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.environ.get("CF_PROJECT_DIR", "/home/fireabyss/31-Projects/comfyfleet-dev")
SERV = os.environ.get("CF_SERV_URL", "http://127.0.0.1:8787")
PORT = int(os.environ.get("CF_TASK_MCP_PORT", "8800"))
DSH_BIN = os.environ.get("CF_DSH_BIN") or shutil.which("dsh") or "dsh"
SERVER_NAME = os.environ.get("CF_MCP_NAME", "job-mcp")
VALID_INTERVAL = float(os.environ.get("CF_TASK_VALIDATE_INTERVAL", "4"))
WAKE_TIMEOUT = int(os.environ.get("CF_WAKE_TIMEOUT", "600"))

_seen = set()
_seen_lock = threading.Lock()


def recover_service(target, name=""):
    """serv 看门狗调用：主动拉起无心跳的 job-mcp / worker（依赖 sudo NOPASSWD 规则）。"""
    import shutil as _sh
    try:
        if target in ("job-mcp", "mcp"):
            r = subprocess.run(["/usr/bin/sudo", "-n", "/usr/bin/systemctl", "restart", "job-mcp"],
                               capture_output=True, text=True, timeout=60)
            ok = r.returncode == 0
            msg = ((r.stdout or "") + (r.stderr or "")).strip()[:300] or ("已重启 job-mcp" if ok else f"rc={r.returncode}")
            print(f"[job-mcp] recover job-mcp ok={ok} {msg[:120]}", flush=True)
            return ok, msg
        if target == "worker":
            ssh = _sh.which("ssh") or "/usr/bin/ssh"
            r = subprocess.run([ssh, "-F", os.path.expanduser("~/.ssh/config"), "-o", "BatchMode=yes",
                                "-o", "ConnectTimeout=10", "dsh-host",
                                "sudo -n /usr/bin/systemctl restart comfyfleet-worker"],
                               capture_output=True, text=True, timeout=90)
            ok = r.returncode == 0
            msg = ((r.stdout or "") + (r.stderr or "")).strip()[:300] or ("已重启 worker" if ok else f"rc={r.returncode}")
            print(f"[job-mcp] recover worker ok={ok} {msg[:120]}", flush=True)
            return ok, msg
        return False, f"unknown target: {target}"
    except Exception as exc:
        print(f"[job-mcp] recover {target} 失败: {exc}", flush=True)
        return False, f"恢复失败: {exc}"


def _version():
    try:
        from version import VERSION
        return VERSION
    except Exception:
        return "?"


def _serv(method, path, payload=None, timeout=20):
    url = SERV.rstrip("/") + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"} if data else {},
                                 method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        return json.loads(body.decode("utf-8", "replace") or "{}") if body else {}


def _post_json(url, payload, timeout=10):
    try:
        req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
        return True
    except Exception:
        return False


def _local_ip(serv):
    try:
        u = urllib.parse.urlparse(serv)
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.connect((u.hostname, u.port or 80))
        ip = sk.getsockname()[0]
        sk.close()
        return ip
    except Exception:
        return ""


def _register(serv, name):
    _post_json(serv.rstrip("/") + "/api/mcp/register", {
        "name": name, "hostname": socket.gethostname(), "ip": _local_ip(serv), "version": _version()})


def _heartbeat_loop(serv, name, interval=20):
    while True:
        _post_json(serv.rstrip("/") + "/api/mcp/heartbeat", {"name": name, "version": _version()})
        time.sleep(interval)


# ───────────────────────────── 产物合法性校验 ─────────────────────────────

_MAGIC = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".webp": (None,),  # RIFF....WEBP 单独判
    ".bmp": (b"BM",),
    ".wav": (None,),   # RIFF....WAVE
    ".mp3": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"),
    ".mp4": (None,),   # ....ftyp 单独判
    ".m4a": (None,),
    ".webm": (b"\x1a\x45\xdf\xa3",),
    ".mkv": (b"\x1a\x45\xdf\xa3",),
}


def _check_magic(ext, blob):
    if ext in (".webp",):
        if len(blob) >= 12 and blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
            return True, ""
        return False, "不是有效 WEBP"
    if ext in (".wav",):
        if len(blob) >= 12 and blob[:4] == b"RIFF" and blob[8:12] == b"WAVE":
            return True, ""
        return False, "不是有效 WAV"
    if ext in (".mp4", ".m4a"):
        if len(blob) >= 12 and blob[4:8] == b"ftyp":
            return True, ""
        return False, "不是有效 MP4（缺 ftyp）"
    pats = _MAGIC.get(ext)
    if not pats:
        return True, ""  # 未知扩展名：只要求非空
    for p in pats:
        if p and blob.startswith(p):
            return True, ""
    return False, f"文件头与该类型不符（{ext}）"


def validate_task(task):
    """下载产物并校验：存在/非空/文件头；音视频有 ffprobe 时再用它确认可解码。"""
    arts = task.get("artifacts") or []
    if not arts:
        return False, "没有产物文件"
    ffprobe = shutil.which("ffprobe")
    for a in arts:
        name = str(a.get("filename") or a.get("name") or "")
        url = str(a.get("url") or "")
        if not url:
            return False, f"产物 {name} 没有下载地址"
        try:
            with urllib.request.urlopen(SERV.rstrip("/") + url, timeout=30) as r:
                blob = r.read()
        except Exception as exc:
            return False, f"产物 {name} 下载失败: {exc}"
        if not blob:
            return False, f"产物 {name} 是空文件"
        ext = os.path.splitext(name.lower())[1] or os.path.splitext(str(a.get("name") or "").lower())[1]
        ok, why = _check_magic(ext, blob)
        if not ok:
            return False, f"产物 {name} 不合法：{why}"
        if ffprobe and ext in (".mp4", ".webm", ".mkv", ".mov", ".m4a", ".mp3", ".wav", ".png", ".jpg", ".jpeg", ".webp"):
            tmp = f"/tmp/job-mcp-{task.get('id')}-{a.get('name') or 'a'}"
            try:
                with open(tmp, "wb") as fh:
                    fh.write(blob)
                r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                                    "-of", "default=noprint_wrappers=1:nokey=1", tmp],
                                   capture_output=True, text=True, timeout=30)
                if r.returncode != 0:
                    return False, f"产物 {name} ffprobe 校验失败: {(r.stderr or '')[:120]}"
            except Exception as exc:
                return False, f"产物 {name} ffprobe 异常: {exc}"
            finally:
                try:
                    os.remove(tmp)
                except Exception:
                    pass
    return True, f"{len(arts)} 个产物校验通过"


def wake_text(conv, msg):
    """给某个 DSH 会话追加一条消息（唤醒/通知），按会话所属 cwd 执行。"""
    conv = str(conv or "").strip()
    if not conv:
        return False, "no conversation_id"
    cwd = _session_cwd(conv) or PROJECT_DIR
    cmd = [DSH_BIN, "--profile", "headless", "--json", "--approval-policy", "never",
           "--permission-mode", "workspace-write", "--session-id", conv, str(msg)]
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=WAKE_TIMEOUT)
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


def _session_cwd(sid):
    try:
        uuid = str(sid)
        if uuid.startswith("session-"):
            uuid = uuid[len("session-"):]
        p = os.path.expanduser(f"~/.dsh/storages/session_projcache/sessions/session-{uuid}.json")
        if not os.path.exists(p):
            p = os.path.expanduser(f"~/.dsh/storages/session_projcache/sessions/{uuid}.json")
        with open(p, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return str((d.get("record") or {}).get("identity", {}).get("cwd") or "")
    except Exception:
        return ""


def _artifact_urls(task):
    """任务产物取回信息：t430 本机文件路径 + ssh/scp/curl 方式（AI 对话可直接执行，不依赖网页）。"""
    out = []
    tid = task.get("id")
    for a in (task.get("artifacts") or []):
        fn = str(a.get("filename") or a.get("name") or "")
        u = str(a.get("url") or "")
        if not u and fn:
            u = f"{SERV.rstrip('/')}/api/artifacts/{tid}/{urllib.parse.quote(fn)}"
        # 队列产物在 t430 的落盘路径：/var/comfyfleet/artifacts/<任务id>/<文件名>
        path = f"/var/comfyfleet/artifacts/{tid}/{fn}" if fn else ""
        piece = fn or '产物'
        if path: piece += f"（t430 路径 {path}；scp t430:{path} . 或 ssh t430 'cat {path}'；curl -s {u} -o {fn}）"
        elif u: piece += f"（curl -s {u} -o 文件名）"
        out.append(piece)
    return out


def wake_conversation(task):
    """任务结束唤醒提交该任务的 DSH 会话（headless 失败回退 DSH web 网关）。"""
    conv = str(task.get("conversation_id") or "").strip()
    if not conv:
        return False, "任务未带 conversation_id，跳过唤醒"
    title = str(task.get("title") or task.get("message") or "")
    uid = str(task.get("task_uid") or "")
    arts = _artifact_urls(task)
    msg = (f"系统通知：你提交的 ComfyUI 任务 #{task.get('id')}「{title}」"
           f"{('（任务ID ' + uid + '）') if uid else ''} 已完成并通过产物校验。"
           f"执行实例：{task.get('instance') or '未知'}。"
           f"产物取回（在 dev 上执行 ssh t430 / scp t430 / curl 即可，产物在 t430 上）："
           + ("；".join(arts) if arts else "（无产物）") + "。"
           "请继续处理或向用户汇报。")
    cmd = [DSH_BIN, "--profile", "headless", "--json", "--approval-policy", "never",
           "--permission-mode", "workspace-write", "--session-id", conv, msg]
    try:
        r = subprocess.run(cmd, cwd=PROJECT_DIR, capture_output=True, text=True, timeout=WAKE_TIMEOUT)
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        ok = r.returncode == 0
        if ok:
            return True, f"已唤醒会话 {conv}"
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
        return False, f"唤醒失败: {exc}"


def _wake_jobs_once():
    """兜底唤醒：serv jobs 里已完成/失败、带 conversation_id 且还没唤醒的 → 抢到后唤醒该对话。"""
    try:
        data = _serv("GET", "/api/jobs?limit=20", timeout=10)
    except Exception:
        return
    for job in data.get("jobs") or []:
        try:
            if job.get("status") not in ("done", "failed"):
                continue
            if not job.get("conversation_id") or job.get("wake_status"):
                continue
            claim = _serv("POST", f"/api/jobs/{int(job['id'])}/wake-claim", {}, timeout=10)
            if not claim.get("claimed"):
                continue
            wok, wd = _wake_conversation_job(job)
            print(f"[job-mcp] job #{job['id']} 兜底唤醒 ok={wok} {str(wd)[:120]}", flush=True)
            try:
                _serv("POST", f"/api/jobs/{int(job['id'])}/wake", {"ok": wok, "detail": wd}, timeout=10)
            except Exception:
                pass
        except Exception as exc:
            print(f"[job-mcp] job 兜底唤醒异常: {exc}", flush=True)


def _wake_conversation_job(job):
    conv = str(job.get("conversation_id") or "").strip()
    if not conv:
        return False, "no conversation_id"
    res = str(job.get("result") or job.get("error") or "").strip()[-400:]
    msg = (f"系统通知：你提交的 job #{job.get('id')}「{job.get('title') or ''}」已结束（{job.get('status')}）。"
           f"结果摘要：{res or '（无）'}")
    cmd = [DSH_BIN, "--profile", "headless", "--json", "--approval-policy", "never",
           "--permission-mode", "workspace-write", "--session-id", conv, msg]
    try:
        r = subprocess.run(cmd, cwd=PROJECT_DIR, capture_output=True, text=True, timeout=WAKE_TIMEOUT)
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        ok = r.returncode == 0
        return ok, (f"已唤醒会话 {conv}" if ok else (out[-400:] or f"rc={r.returncode}"))
    except Exception as exc:
        return False, f"唤醒失败: {exc}"


def _validate_loop():
    while True:
        try:
            data = _serv("GET", "/api/queue-tasks?status=produced&limit=10")
            for task in data.get("tasks") or []:
                tid = task.get("id")
                with _seen_lock:
                    if tid in _seen:
                        continue
                    _seen.add(tid)
                ok, reason = validate_task(task)
                print(f"[job-mcp] task #{tid} validate ok={ok} {reason}", flush=True)
                try:
                    _serv("POST", f"/api/queue-tasks/{tid}/verify", {"ok": ok, "reason": reason})
                except Exception as exc:
                    print(f"[job-mcp] task #{tid} verify 上报失败: {exc}", flush=True)
                if not ok:
                    continue
                if task.get("conversation_id"):
                    wok, wdetail = wake_conversation(task)
                    print(f"[job-mcp] task #{tid} wake ok={wok} {str(wdetail)[:140]}", flush=True)
                    try:
                        _serv("POST", f"/api/queue-tasks/{tid}/wake", {"ok": wok, "detail": wdetail})
                    except Exception as exc:
                        print(f"[job-mcp] task #{tid} wake 上报失败: {exc}", flush=True)
        except Exception as exc:
            print(f"[job-mcp] validator err: {exc}", flush=True)
        try:
            _wake_jobs_once()
        except Exception:
            pass
        time.sleep(VALID_INTERVAL)


# ───────────────────────────── MCP 协议 ─────────────────────────────

TOOLS = [
    {
        "name": "submit_task",
        "description": "提交一个 ComfyUI 生成任务到 serv 队列（worker 空闲上报后由 serv 匹配派发，产物上传 serv）。任务类型与执行显卡由 serv 自动识别和分配：图片/TTS/ASR/单段≤5s 短视频→4060（8G）；多段长视频→4070（12G）/5060ti（16G）。派卡硬约束（serv 自动执行，无需手填卡）：4060（8G）只接短任务，不接多段/长视频；4070（12G）每个采样器段必须 <277 帧（合法帧网 5+17k，最高 260 帧）；362 帧/段的活只发 5060ti（16G）。target_instance 通常留空。H3 视频默认规则（MCP 强制校验）：默认必须挂 turbo LoRA——T2V/I2V/FL2V 用 minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors（8 步）；R2V/Multiframe/ControlNet 用 minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors（4 步）；未挂 turbo LoRA 会被拒绝，除非工作流/节点明确要求非 turbo 并传 allow_no_turbo=true（此时默认最多 12 步）。官方口径：基础默认 20、turbo T2V/I2V 8 步、turbo R2V/Multiframe/ControlNet 4 步、4 步为成片下限；超过最少允许档位会被拒绝，仅工作流/节点明确要求更多步数时传 allow_high_steps=true 并说明原因。产物生成并通过校验后，job-mcp 会唤醒并通知提交该任务的对话——请把所在对话的 DSH 会话 id 填进 conversation_id（填上即可收到完成通知）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "object", "description": "ComfyUI API 格式的 workflow 对象"},
                "target_worker": {"type": "string", "description": "可选：指定 worker 名"},
                "target_instance": {"type": "string", "description": "可选，通常留空：serv 会按任务类型自动派卡（4060=8G 小卡：图片/TTS/ASR/单段≤5s短视频；4070=12G / 5060ti=16G：多段长视频）；填错也会按类型纠正。只有必须指定某张卡的特殊情况才填"},
                "task_kind": {"type": "string", "description": "可选，通常留空：serv 会从工作流自动识别（image/tts/asr/video_short/video_long）并按类型派卡；只有自动识别不准时才手动填"},
                "title": {"type": "string", "description": "任务名称（可选；不填则从 workflow 的 filename_prefix 推导）"},
                "task_id": {"type": "string", "description": "任务唯一识别码（可选；不填 serv 自动生成 T-YYYYMMDD-xxxxxx）"},
                "message": {"type": "string", "description": "备注（可选）"},
                "conversation_id": {"type": "string", "description": "提交任务的 DSH 会话 id（完成后唤醒它）"},
                "max_attempts": {"type": "integer", "description": "最大尝试次数，默认 3"},
                "allow_high_steps": {"type": "boolean", "description": "默认 false：拒绝超过最少允许档位的 H3 采样步数（turbo LoRA 按文件名档位：R2V/ControlNet/Multiframe 4 步、T2V/I2V/FL2V 8 步；无 turbo 默认 12 步；4 步为成片下限）。仅当工作流/节点明确要求更多步数时才设 true，并在 message 说明原因"},
                "allow_no_turbo": {"type": "boolean", "description": "默认 false：H3 视频默认必须挂 turbo LoRA（fl2v_turbo_8step 8 步 / ref2v_turbo_4step 4 步）。仅当工作流/节点明确要求非 turbo（参考身份/音频/特定特效等）时才设 true，并在 message 说明原因；无 turbo 时默认最多 12 步"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "list_tasks",
        "description": "列出队列中的生成任务（状态/实例/尝试次数/产物/唤醒）。",
        "inputSchema": {"type": "object", "properties": {
            "limit": {"type": "integer"}, "status": {"type": "string"}}},
    },
    {
        "name": "get_task",
        "description": "查看某个生成任务的完整信息。",
        "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]},
    },
    {
        "name": "list_workers_capabilities",
        "description": "列出各主机的真实能力（显存/可承接任务类型/平台/模型数），用于提交任务前选卡。数据来自各 worker 开机自报，不是硬编码。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "plan_video_segments",
        "description": "规划长视频分段与选卡：按总时长切成若干 ≤5s 段（帧数对齐 H3 帧网格 5+17k），每段派 video_short 主机（优先 4060），多段续接派 video_long 主机。只规划不提交。返回计划表后，按 submit_order 逐段调用 submit_task。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "total_seconds": {"type": "number", "description": "视频总时长（秒），必填"},
                "segment_seconds": {"type": "number", "description": "每段目标时长（秒），默认 5"},
                "fps": {"type": "number", "description": "帧率，默认 24"},
                "title": {"type": "string", "description": "任务原文标题（可选，写入计划）"},
                "explicit_short": {"type": "string", "description": "可选：强制指定短视频段主机（须有 video_short 能力）"},
                "explicit_long": {"type": "string", "description": "可选：强制指定续接主机（须有 video_long 能力）"},
                "kind": {"type": "string", "description": "可选：只规划图片/TTS/ASR 的单机分工，取 image/tts/asr"},
            },
            "required": ["total_seconds"],
        },
    },
    {
        "name": "upload_reference",
        "description": "上传参考素材（参考图/参考视频/参考音频）到 serv 素材库。上传后自动登记到引用该文件名的工作流任务记录，worker 领取任务时会自动拉取到本机 ComfyUI input 目录并校验 md5。返回 ok/md5/name，文件名直接填进工作流输入即可。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "本机（job-mcp 所在 dev 主机）文件路径，或 http(s) URL"},
                "name": {"type": "string", "description": "保存到素材库的文件名（可选，默认取源文件名；工作流里就引用这个名字）"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "get_task_eta",
        "description": "查询任务预计完成时间（ETA）。传 id 查单个队列任务；不传则返回当前所有运行中任务的 ETA。返回预计完成时刻（eta_end 毫秒 + eta_end_text 本地时间）、剩余秒数、进度（第几次采样/第几步/总进度%）、置信度与计算依据。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "队列任务 id（可选）"},
                "worker": {"type": "string", "description": "可选：按 worker 过滤（如 10600 / r9000p）"},
                "instance": {"type": "string", "description": "可选：按 ComfyUI 实例过滤（4060 / 4070 / 5060ti）"},
                "prompt_id": {"type": "string", "description": "可选：按 ComfyUI prompt_id 过滤"},
            },
        },
    },
]


_MODEL_EXTS_H3 = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf")

# 官方 H3 步数口径（见 knowledge-base/03-视频工作流/H3提示词与调用技能.md）：
#   基础默认 20，turbo：T2V/I2V 8 步，R2V/Multiframe/ControlNet 4 步；4 步是成片下限；
#   本项目无 turbo 时默认 12 步。MCP 默认按「当前任务可用的最少允许步数」限制提交。
_H3_DEFAULT_NONTURBO_STEPS = 12
_H3_MIN_STEPS = 4


def _resolve_step_values(prompt, v, depth=0):
    """把 steps 输入解析成数值列表（支持字面量/数字字符串/连线到 PrimitiveInt 等）。"""
    out = []
    if isinstance(v, bool):
        return out
    if isinstance(v, (int, float)):
        out.append(float(v))
    elif isinstance(v, str):
        try:
            out.append(float(v))
        except Exception:
            pass
    elif isinstance(v, list) and v and isinstance(v[0], str) and depth < 5:
        node = prompt.get(str(v[0]))
        if isinstance(node, dict):
            for k, x in (node.get("inputs") or {}).items():
                if k in ("value", "int", "number", "steps"):
                    out.extend(_resolve_step_values(prompt, x, depth + 1))
    return out


def _h3_step_policy(prompt):
    """检查 H3 视频工作流步数；返回 (允许的最大步数, 检测到的步数集合, turbo LoRA 名, 是否 H3)。"""
    if not isinstance(prompt, dict):
        return None
    h3 = False
    steps = set()
    turbo_loras = []

    def walk(v):
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)
        elif isinstance(v, str):
            t = v.strip().lower()
            if t.endswith(_MODEL_EXTS_H3) and "turbo" in t:
                turbo_loras.append(t.replace("\\", "/").split("/")[-1])
            if "minimax_h3" in t:
                h3 = True

    for node in prompt.values():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "")
        if "MiniMaxH3" in ct or ct.startswith("H3"):
            h3 = True
        inp = node.get("inputs") or {}
        walk(inp)
        if "steps" in inp:
            steps.update(_resolve_step_values(prompt, inp.get("steps")))
    if not h3:
        return None
    allowed = _H3_DEFAULT_NONTURBO_STEPS
    turbo_name = ""
    if turbo_loras:
        turbo_name = sorted(turbo_loras)[0]
        m = re.search(r"(\d+)\s*step", turbo_name)
        if m:
            allowed = int(m.group(1))
        elif "ref2v" in turbo_name or "controlnet" in turbo_name or "multiframe" in turbo_name:
            allowed = 4
        else:
            allowed = 8
        allowed = max(_H3_MIN_STEPS, allowed)
    return allowed, steps, turbo_name, h3


def _check_h3_steps(prompt, allow_high_steps=False, allow_no_turbo=False):
    """提交前校验：
    1) H3 视频默认应挂 turbo LoRA（fl2v 8 步 / ref2v 4 步），未挂需显式 allow_no_turbo=true；
    2) 默认拒绝超过「最少允许档位」的 H3 采样步数（超限需 allow_high_steps=true）。"""
    pol = _h3_step_policy(prompt)
    if not pol:
        return None
    allowed, steps, turbo_name, _ = pol
    if not turbo_name and not allow_no_turbo:
        raise ValueError(
            "H3 视频默认应使用 turbo LoRA：T2V/I2V/FL2V → "
            "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors（8 步）；"
            "R2V/Multiframe/ControlNet → "
            "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors（4 步）。"
            "只有工作流/节点明确要求非 turbo（如参考身份、音频、特定特效需更多步数）时才可不用 turbo LoRA，"
            "此时请传 allow_no_turbo=true 并在 message 说明原因（无 turbo 时默认最多 12 步）。")
    if not steps:
        return None
    bad_high = sorted(s for s in steps if s > allowed)
    bad_low = sorted(s for s in steps if s < _H3_MIN_STEPS)
    if bad_low:
        raise ValueError(
            f"H3 工作流采样步数 {sorted(steps)} 低于官方成片下限 {_H3_MIN_STEPS} 步；"
            f"请调到 {allowed} 步（turbo LoRA 档位）或无 turbo 时 {_H3_DEFAULT_NONTURBO_STEPS} 步。")
    if bad_high and not allow_high_steps:
        kind = (f"turbo LoRA（{turbo_name}）允许 {allowed} 步"
                if turbo_name else f"无 turbo LoRA 默认 {allowed} 步")
        raise ValueError(
            f"H3 工作流采样步数 {sorted(steps)} 超过默认允许档位（{kind}）。"
            f"默认按官方允许的最少步数执行：请把工作流 steps 调到 {allowed} 步或更少"
            f"（最低 {_H3_MIN_STEPS} 步）后重新提交；仅当工作流/节点明确要求更多步数时，"
            f"才传 allow_high_steps=true 并在 message 中说明原因。")
    if bad_high:
        print(f"[job-mcp] H3 步数例外：{sorted(steps)}（允许 {allowed}，turbo={turbo_name or '无'}），"
              f"allow_high_steps=true 放行", flush=True)
    return {"allowed": allowed, "steps": sorted(steps), "turbo_lora": turbo_name}


def _tool_result(text, is_error=False):
    return {"content": [{"type": "text", "text": str(text)}], "isError": bool(is_error)}


def _call_tool(name, args):
    try:
        if name == "submit_task":
            prompt = args.get("prompt")
            if not prompt:
                raise ValueError("prompt is required")
            # H3 视频步数默认限制为官方允许的最少档（turbo 4/8、无 turbo 12）；超限拒绝
            _check_h3_steps(prompt, bool(args.get("allow_high_steps")), bool(args.get("allow_no_turbo")))
            conv = str(args.get("conversation_id") or "").strip()
            msg = str(args.get("message") or "")
            r = _serv("POST", "/api/queue-tasks", {
                "prompt": prompt,
                "target_worker": args.get("target_worker") or "",
                "target_instance": args.get("target_instance") or "",
                "task_kind": args.get("task_kind") or "",
                "title": args.get("title") or "",
                "message": msg,
                "conversation_id": conv,
                "max_attempts": args.get("max_attempts") or 3,
                "source": "mcp",
                "task_id": args.get("task_id") or "",
            })
            if not conv and r.get("id"):
                try:
                    import conversation_map as _cm
                    needles = [msg[:24], msg[:60], str(args.get("target_instance") or "")[:0]]
                    root = os.path.dirname(os.path.dirname(HERE)) if os.path.basename(os.path.dirname(HERE)) == "releases" else HERE
                    conv = _cm.discover_and_report(
                        "submit_task", needles,
                        os.path.join(root, "conversation_map.json"),
                        SERV.rstrip("/") + f"/api/queue-tasks/{int(r['id'])}/conversation",
                        int(r["id"]), extra={"message": msg[:60]})
                    if conv:
                        r["conversation_id"] = conv
                        print(f"[job-mcp] task #{r['id']} 自动关联对话 {conv}", flush=True)
                except Exception as exc:
                    print(f"[job-mcp] 自动发现提交对话失败: {exc}", flush=True)
            return _tool_result(json.dumps(r, ensure_ascii=False))
        if name == "list_tasks":
            q = urllib.parse.urlencode({"limit": args.get("limit") or 20, "status": args.get("status") or ""})
            return _tool_result(json.dumps(_serv("GET", f"/api/queue-tasks?{q}"), ensure_ascii=False))
        if name == "get_task":
            return _tool_result(json.dumps(_serv("GET", f"/api/queue-tasks/{int(args.get('id'))}"), ensure_ascii=False))
        if name == "get_task_eta":
            q = {}
            for k in ("id", "worker", "instance", "prompt_id"):
                if args.get(k) not in (None, ""):
                    q[k] = args.get(k)
            path = "/api/task-eta" + (("?" + urllib.parse.urlencode(q)) if q else "")
            try:
                out = _serv("GET", path)
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace") or "{}"
                return _tool_result(body, True)
            return _tool_result(json.dumps(out, ensure_ascii=False))
        if name == "upload_reference":
            src = str(args.get("path") or "").strip()
            if not src:
                raise ValueError("path is required")
            name_hint = str(args.get("name") or "").strip()
            data = b""
            if src.lower().startswith(("http://", "https://")):
                try:
                    with urllib.request.urlopen(src, timeout=600) as r:
                        data = r.read()
                except Exception as exc:
                    raise ValueError(f"下载参考素材失败：{exc}")
                fname = name_hint or os.path.basename(urllib.parse.urlparse(src).path) or "reference"
            else:
                if not os.path.isfile(src):
                    raise ValueError(f"文件不存在：{src}")
                with open(src, "rb") as fh:
                    data = fh.read()
                fname = name_hint or os.path.basename(src)
            if not data:
                raise ValueError("文件为空")
            md5 = hashlib.md5(data).hexdigest()
            q = {"name": fname, "md5": md5}
            url = SERV.rstrip("/") + "/api/inputs?" + urllib.parse.urlencode(q)
            req = urllib.request.Request(url, data=data,
                                         headers={"Content-Type": "application/octet-stream"},
                                         method="POST")
            status = 200
            try:
                with urllib.request.urlopen(req, timeout=1800) as r:
                    raw = r.read().decode("utf-8", "replace")
                    status = r.status
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", "replace")
                status = exc.code
            try:
                parsed = json.loads(raw or "{}")
            except Exception:
                parsed = {"ok": False, "error": raw[:400]}
            parsed.setdefault("http_status", status)
            parsed.setdefault("source_md5", md5)
            return _tool_result(json.dumps(parsed, ensure_ascii=False), is_error=not parsed.get("ok"))
        if name == "list_workers_capabilities":
            import planner as _pl
            data = _serv("GET", "/api/workers")
            rows = data.get("connections") or data.get("workers") or []
            return _tool_result(json.dumps(_pl.capabilities_table(rows), ensure_ascii=False))
        if name == "plan_video_segments":
            import planner as _pl
            data = _serv("GET", "/api/workers")
            rows = data.get("connections") or data.get("workers") or []
            kind = str(args.get("kind") or "").strip()
            if kind in ("image", "tts", "asr"):
                out = _pl.plan_media(kind, rows, str(args.get("explicit_short") or ""))
            else:
                out = _pl.plan_video(
                    total_seconds=float(args.get("total_seconds") or 0),
                    segment_seconds=float(args.get("segment_seconds") or 5),
                    fps=float(args.get("fps") or 24),
                    workers=rows,
                    explicit_short=str(args.get("explicit_short") or ""),
                    explicit_long=str(args.get("explicit_long") or ""),
                    title=str(args.get("title") or ""),
                )
            return _tool_result(json.dumps(out, ensure_ascii=False), is_error=not out.get("ok", False))
        if name == "cancel_task":
            return _tool_result("error: MCP 不提供取消队列任务（防止误取消他人任务）；请让用户在 队列 页面手动取消", True)
        raise ValueError(f"unknown tool: {name}")
    except Exception as exc:
        return _tool_result(f"error: {exc}", True)


def _rpc(msg):
    if not isinstance(msg, dict):
        return None
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    try:
        if method == "initialize":
            pv = params.get("protocolVersion") or "2025-03-26"
            result = {"protocolVersion": pv,
                      "capabilities": {"tools": {"listChanged": False}, "resources": {}},
                      "serverInfo": {"name": SERVER_NAME, "version": _version()}}
        elif method == "ping":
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


class Handler(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n).decode("utf-8", "replace") if n else ""

    def do_GET(self):
        p = self.path.split("?")[0].rstrip("/") or "/"
        if p == "/health":
            return self._json(200, {"ok": True, "name": SERVER_NAME, "version": _version(),
                                    "mcp": "/mcp", "dsh": DSH_BIN, "project": PROJECT_DIR, "serv": SERV})
        if p == "/mcp":
            return self._json(405, {"error": "use POST /mcp"})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        p = self.path.split("?")[0].rstrip("/")
        if p == "/mcp":
            try:
                data = json.loads(self._body() or "{}")
            except Exception:
                return self._json(400, {"jsonrpc": "2.0", "id": None,
                                        "error": {"code": -32700, "message": "parse error"}})
            if isinstance(data, list):
                out = [r for r in (_rpc(m) for m in data) if r is not None]
                return self._json(200, out) if out else self._json(202, {})
            resp = _rpc(data)
            return self._json(200, resp) if resp is not None else self._json(202, {})
        if p == "/notify":
            try:
                data = json.loads(self._body() or "{}")
            except Exception:
                data = {}
            ok, msg = wake_text(data.get("conversation_id"), data.get("text") or data.get("message") or "")
            return self._json(200 if ok else 500, {"ok": ok, "message": msg})
        if p == "/recover":
            try:
                data = json.loads(self._body() or "{}")
            except Exception:
                data = {}
            target = str(data.get("target") or "")
            name = str(data.get("name") or data.get("worker") or "")
            ok, msg = recover_service(target, name)
            return self._json(200 if ok else 500, {"ok": ok, "target": target, "message": msg})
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
    _register(serv, name)
    threading.Thread(target=_heartbeat_loop, args=(serv, name), daemon=True).start()
    threading.Thread(target=_validate_loop, daemon=True).start()
    host = os.environ.get("CF_BRIDGE_HOST", "0.0.0.0")
    print(f"[job-mcp] v{_version()} listening {host}:{PORT} (MCP /mcp) project={PROJECT_DIR} serv={serv}", flush=True)
    ThreadingHTTPServer((host, PORT), Handler).serve_forever()
