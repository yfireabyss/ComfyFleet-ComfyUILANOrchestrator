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
import hmac
import json
import h3_prompt_check
import os
import re
import shutil
import secrets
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


def _mcp_sign_key():
    """MCP 提交签名密钥（与 serv 共享）。配置了才签名；没配置则 serv 也不校验。"""
    for p in (os.environ.get("CF_MCP_SIGN_KEY") or "").strip(), \
             os.path.join(os.path.dirname(os.path.dirname(HERE)), "mcp-sign-key"), \
             "/home/fireabyss/job-mcp/mcp-sign-key":
        if not p:
            continue
        try:
            if os.path.isfile(p):
                v = open(p, encoding="utf-8").read().strip()
                if v:
                    return v
            else:
                return str(p).strip()
        except Exception:
            continue
    return ""


def _mcp_sign(data):
    """HMAC-SHA256(共享密钥, 请求体字节) → 十六进制签名。"""
    key = _mcp_sign_key()
    if not key or not data:
        return ""
    try:
        return hmac.new(key.encode("utf-8"), data, hashlib.sha256).hexdigest()
    except Exception:
        return ""


def _serv(method, path, payload=None, timeout=20, extra_headers=None):
    url = SERV.rstrip("/") + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    # 队列任务提交：加 MCP 签名（serv 拒绝无签名的直提）
    if data and path.rstrip("/").endswith("/api/queue-tasks"):
        sig = _mcp_sign(data)
        if sig:
            headers["X-CF-MCP-Sign"] = sig
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        return json.loads(body.decode("utf-8", "replace") or "{}") if body else {}


# ── 提交台账：记录「本 MCP 实例提交过的任务 + 提交对话」。
# 取消任务时用它核对「这个任务是不是这个对话提交的」——只靠 serv 里的 conversation_id
# 不够：agent 若拿到别人的 conversation_id 就能冒充。台账是 MCP 自己的一手记录。
# 台账放在 MCP 的根目录（不在 releases/ 里，更新版本不会丢）：
# HERE = <根>/releases/<版本> 或 <根>/mcp → 取上两级就是根目录。
LEDGER_PATH = os.environ.get("CF_TASK_LEDGER") or os.path.join(
    os.path.dirname(os.path.dirname(HERE)), "submitted_tasks.jsonl")


def _ledger_append(task_id, task_no, conversation_id, title=""):
    """把一次成功提交记进台账（失败不影响提交本身）。"""
    if not task_id:
        return
    rec = {"task_id": int(task_id), "task_no": int(task_no or 0),
           "conversation_id": str(conversation_id or ""), "title": str(title or "")[:120],
           "at": int(time.time() * 1000)}
    try:
        os.makedirs(os.path.dirname(LEDGER_PATH), exist_ok=True)
        with open(LEDGER_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _ledger_find(task_id):
    """在台账里找这个任务最近的一条记录（找不到返回 None）。"""
    try:
        if not os.path.exists(LEDGER_PATH):
            return None
        hit = None
        with open(LEDGER_PATH, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if int(rec.get("task_id") or 0) == int(task_id):
                    hit = rec          # 越靠后越新
        return hit
    except Exception:
        return None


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
        rel = str(a.get("rel") or "")
        if not rel and fn:
            rel = f"{tid}/{fn}"  # 旧产物仍按 id 目录
        u = str(a.get("url") or "")
        if not u and rel:
            u = f"/api/artifacts/{rel}"
        if u.startswith("/"):
            u = SERV.rstrip("/") + u
        # 队列产物在 t430 的落盘路径：/var/comfyfleet/artifacts/<rel>
        path = f"/var/comfyfleet/artifacts/{rel}" if rel else ""
        piece = fn or '产物'
        if path: piece += f"（t430 路径 {path}；scp t430:{path} . 或 ssh t430 'cat {path}'；curl -s -H \"X-CF-Token: $(cat /home/fireabyss/.cf-token)\" {u} -o {fn}）"
        elif u: piece += f"（curl -s -H \"X-CF-Token: $(cat /home/fireabyss/.cf-token)\" {u} -o 文件名）"
        out.append(piece)
    return out


# ---------- MCP 产物缓存（server 通知 → MCP 自动下载到缓存 → 通知对话取回；保留 7 天自动清理） ----------
PRODUCT_CACHE_DIR = os.environ.get("CF_PRODUCT_CACHE_DIR") or "/home/fireabyss/job-mcp/product-cache"
PRODUCT_CACHE_TTL_DAYS = float(os.environ.get("CF_PRODUCT_CACHE_TTL_DAYS") or 7)
MCP_PRODUCT_BASE_URL = (os.environ.get("CF_MCP_PRODUCT_BASE_URL") or "http://192.168.188.108:8799").rstrip("/")
_PRODUCT_INDEX_NAME = "product-delivery-index.json"
_product_lock = threading.Lock()


def _product_name_base(title):
    """产物文件名基：任务名称（去掉路径非法字符/空白压成 _，截断 80 字）。"""
    t = str(title or "task").strip()
    t = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", t)
    t = re.sub(r"\s+", "_", t)
    t = t.strip("._")
    return t[:80] or "task"


def _product_index_path():
    return os.path.join(PRODUCT_CACHE_DIR, _PRODUCT_INDEX_NAME)


def _load_product_index():
    try:
        with open(_product_index_path(), "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_product_index(idx):
    try:
        os.makedirs(PRODUCT_CACHE_DIR, exist_ok=True)
        tmp = _product_index_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(idx, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, _product_index_path())
    except Exception as exc:
        print(f"[product] 保存索引失败: {exc}", flush=True)


def _product_key(task):
    return str(task.get("task_uid") or task.get("task_no") or "")


def deliver_artifacts_to_cache(task):
    """把任务产物下载到 MCP 缓存目录：
    目录 YYYY/MM/DD/，文件名 <任务名称>_<4位随机编码><扩展名>；已交付过的任务复用索引结果。"""
    arts = task.get("artifacts") or []
    if not arts:
        return []
    key = _product_key(task)
    with _product_lock:
        idx = _load_product_index()
        prev = idx.get(key) or {}
        prev_items = prev.get("delivered") or []
        if prev_items and all(os.path.isfile(str(x.get("path") or "")) for x in prev_items):
            return prev_items
        os.makedirs(PRODUCT_CACHE_DIR, exist_ok=True)
        date_rel = time.strftime("%Y/%m/%d")
        outdir = os.path.join(PRODUCT_CACHE_DIR, date_rel)
        os.makedirs(outdir, exist_ok=True)
        base = _product_name_base(task.get("title") or task.get("message") or f"task{task.get('task_no') or ''}")
        delivered = []
        for a in arts:
            fn = str(a.get("filename") or a.get("name") or "")
            ext = os.path.splitext(fn)[1].lower()
            ext = re.sub(r"[^.a-z0-9]", "", ext) or ".bin"
            fname = ""
            for _ in range(40):
                code = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(4))
                cand = f"{base}_{code}{ext}"
                dst = os.path.join(outdir, cand)
                if not os.path.exists(dst):
                    fname = cand
                    break
            if not fname:
                raise RuntimeError("无法生成唯一产物文件名")
            url = str(a.get("url") or "")
            if not url:
                rel0 = str(a.get("rel") or f"{task.get('id')}/{fn}")
                url = f"/api/artifacts/{rel0}"
            full = SERV.rstrip("/") + url if url.startswith("/") else url
            tmp = dst + ".part"
            try:
                with urllib.request.urlopen(full, timeout=900) as r, open(tmp, "wb") as fh:
                    shutil.copyfileobj(r, fh, 1024 * 1024)
                st = os.path.getsize(tmp)
                if st <= 0:
                    raise RuntimeError("下载到的产物是空文件")
                if a.get("size") and int(a.get("size")) != st:
                    print(f"[product] 大小差异 {fn}: 声明 {a.get('size')} 实际 {st}", flush=True)
                os.replace(tmp, dst)
            except Exception:
                try:
                    os.remove(tmp)
                except Exception:
                    pass
                raise
            rel_out = f"{date_rel}/{fname}"
            api = f"{MCP_PRODUCT_BASE_URL}/products/{urllib.parse.quote(rel_out)}"
            delivered.append({"filename": fname, "source_name": fn, "rel": rel_out, "path": dst,
                              "api": api, "size": st})
        idx[key] = {"task_no": task.get("task_no"), "task_uid": task.get("task_uid"),
                    "title": task.get("title") or "", "delivered_at": int(time.time() * 1000),
                    "delivered": delivered}
        _save_product_index(idx)
        return delivered


def cleanup_product_cache():
    """清理缓存目录里超过 TTL（默认 7 天）的产物文件；返回清理数量。"""
    root = PRODUCT_CACHE_DIR
    if not os.path.isdir(root):
        return 0
    cutoff = time.time() - PRODUCT_CACHE_TTL_DAYS * 86400
    removed = 0
    for dirpath, dirs, files in os.walk(root, topdown=False):
        for f in files:
            p = os.path.join(dirpath, f)
            try:
                if f != _PRODUCT_INDEX_NAME and not f.endswith(".tmp") and os.path.getmtime(p) < cutoff:
                    os.remove(p)
                    removed += 1
            except Exception:
                pass
        for d in dirs:
            p = os.path.join(dirpath, d)
            try:
                if os.path.abspath(p) != os.path.abspath(root) and not os.listdir(p):
                    os.rmdir(p)
            except Exception:
                pass
    try:
        with _product_lock:
            idx = _load_product_index()
            changed = False
            for k in list(idx.keys()):
                items = idx[k].get("delivered") or []
                alive = [x for x in items if os.path.isfile(str(x.get("path") or ""))]
                if len(alive) != len(items):
                    changed = True
                    if alive:
                        idx[k]["delivered"] = alive
                    else:
                        idx.pop(k, None)
            if changed:
                _save_product_index(idx)
    except Exception:
        pass
    return removed


def _product_message(task, delivered, delivery_error=""):
    title = str(task.get("title") or task.get("message") or "")
    uid = str(task.get("task_uid") or "")
    label = _task_no_label(task)
    head = (f"系统通知：你提交的 ComfyUI 任务 {label}「{title}」"
            f"{('（任务ID ' + uid + '）') if uid else ''} 已完成并通过产物校验。"
            f"执行实例：{task.get('instance') or '未知'}。")
    if delivered:
        lines = []
        for d in delivered:
            mb = round((d.get("size") or 0) / 1024 / 1024, 1)
            lines.append(f"- 产物文件名：{d['filename']}（{mb}MB）\n"
                         f"  MCP 缓存路径：{d['path']}\n"
                         f"  取回接口：{d['api']}（HTTP GET 下载，支持 Range 断点续传）")
        return (head + f" 产物已由 MCP 自动缓存（保留 {int(PRODUCT_CACHE_TTL_DAYS)} 天，到期自动清理）：\n"
                + "\n".join(lines)
                + "\n请从上述 MCP 缓存路径或取回接口把产物取到你的工作目录/归档位置；不再需要从 t430 自取。请继续处理或向用户汇报。")
    if delivery_error:
        fallback = "；".join(_artifact_urls(task)) or "（无产物）"
        return (head + f" 产物缓存到 MCP 失败：{delivery_error}。"
                f" 临时仍可从原位置取回（dev 上执行 ssh t430 / scp t430 / curl）：{fallback}。请继续处理或向用户汇报。")
    return head + "（无产物）请继续处理或向用户汇报。"


def handle_product_ready(payload):
    """serv 发来「产物已生成」信号（带产物位置）→ 自动下载到 MCP 缓存 → 通知原对话。"""
    data = payload if isinstance(payload, dict) else {}
    task = data.get("task") if isinstance(data.get("task"), dict) else data
    task = dict(task or {})
    if not task.get("id"):
        task["id"] = data.get("task_id") or data.get("id")
    if not task.get("conversation_id"):
        task["conversation_id"] = data.get("conversation_id") or ""
    if not task.get("artifacts"):
        task["artifacts"] = data.get("artifacts") or []
    tid = task.get("id")
    delivered = []
    err = ""
    try:
        delivered = deliver_artifacts_to_cache(task)
    except Exception as exc:
        err = str(exc)
        print(f"[product] {_task_no_label(task)} 缓存失败: {err}", flush=True)
    print(f"[product] {_task_no_label(task)} 缓存完成: {[d.get('rel') for d in delivered]} err={bool(err)}", flush=True)
    wok, wd = False, "no conversation_id"
    if task.get("conversation_id"):
        try:
            msg = _product_message(task, delivered, err)
            wok, wd = wake_conversation(task, delivered, err, _msg=msg)
            print(f"[product] {_task_no_label(task)} 唤醒会话 ok={wok} {str(wd)[:100]}", flush=True)
        except Exception as exc:
            print(f"[product] {_task_no_label(task)} 唤醒异常: {exc}", flush=True)
    if tid:
        try:
            _serv("POST", f"/api/queue-tasks/{int(tid)}/wake", {"ok": wok, "detail": str(wd)[:500]})
        except Exception:
            pass
    return {"ok": True, "delivered": delivered, "wake_ok": wok, "wake_detail": wd, "error": err}


def wake_conversation(task, delivered=None, delivery_error="", _msg=None):
    """任务结束唤醒提交该任务的 DSH 会话（headless 失败回退 DSH web 网关）。
    新流程：产物已由 MCP 缓存 → 通知里给出 MCP 缓存路径/文件名/取回接口 + 7 天清理说明。"""
    conv = str(task.get("conversation_id") or "").strip()
    if not conv:
        return False, "任务未带 conversation_id，跳过唤醒"
    msg = _msg or _product_message(task, delivered or [], delivery_error or "")
    host = str(task.get("conversation_host") or _conversation_host(conv) or "").strip()
    # 容器会话在宿主 headless 里根本不存在，直接走 dsh-docker 的 web 网关，
    # 避免每次白跑 600 秒 headless 再兜底（也避免报 "Start a new Session"）。
    if host == "docker":
        try:
            import web_wake
            return web_wake.notify(conv, msg)
        except Exception as exc:
            return False, f"docker web 唤醒异常: {exc}"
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
                # 校验失败（如产物刚标 produced 还没上传完）不能永久锁死这个任务：
                # _seen 只记「已成功 verified 的」，produced 期间每轮都重试，
                # 直到产物齐了校验通过或达到 max_attempts 转 error。
                with _seen_lock:
                    if tid in _seen:
                        continue
                ok, reason = validate_task(task)
                print(f"[job-mcp] task {_task_no_label(task)} validate ok={ok} {reason}", flush=True)
                if ok:
                    with _seen_lock:
                        _seen.add(tid)
                try:
                    _serv("POST", f"/api/queue-tasks/{tid}/verify", {"ok": ok, "reason": reason})
                except Exception as exc:
                    print(f"[job-mcp] task {_task_no_label(task)} verify 上报失败: {exc}", flush=True)
                if not ok:
                    continue
                # 产物缓存+唤醒改由 serv verify 成功后推送 /product-ready 触发（见 handle_product_ready）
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
        "name": "validate_workflow",
        "description": "提交前预检工作流（只检测不入库）：用 worker 上报的 /object_info 检查模型是否存在、节点是否安装、连线类型是否匹配（如 VIDEO 接到 IMAGE 口）。构建/修改工作流后、正式 submit_task 前先调用，返回 ok=false 时按 errors/missing_nodes/type_errors/slot_errors/no_output/missing_files 修正后再提交，避免任务入队后到 ComfyUI 才 400。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "object", "description": "ComfyUI API 格式的完整工作流对象"},
                "instance": {"type": "string", "description": "可选：按实例校验（4060/4070/5060ti）；不填则按 task_kind 自动推断"},
                "task_kind": {"type": "string", "description": "可选：image/tts/asr/video_short/video_long，用于自动推断校验实例"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "submit_task",
        "description": "提交一个 ComfyUI 生成任务到 serv 队列（推送式调度：worker 空闲上报后由 serv 匹配派发，产物上传 serv）。**提交前先调用 get_rules 读取现行 MCP 规约（版本以 get_rules 返回为准）**：派卡规则、H3 默认 turbo LoRA 与步数、底模/LoRA 配对、4070 段长限制、显存复用等全部以该文档为准；规约文档有独立版本号，更新规约无需升级 MCP。target_instance 通常留空。**目标显卡会在提交时自动修正**：H3 单段帧数上限按「是否带 ref_videos」×「显卡」判定——带参考视频 ref_videos 时 4070≤141 帧（ref_images≥3 张参考图时 4070≤124 帧）、5060ti≤175 帧、4060≤124 帧；不带参考视频时 4070 按步数档 277/260/243 帧、5060ti≤338 帧。按工作流实际形态逐卡选卡，不要按 target 标签盲派；只 5060ti 能跑的会自动改派 5060ti，超过 5060ti 上限则预检直接拒绝（避免显存换页死锁假死在 0/4 Model Initializing）。**返回编号统一为单调递增队列编号 task_no（最小 3 位显示：095→999→1000→10000，不循环；number/label 如 095 / #095）；后续查询和汇报一律用 task_no，不要使用数据库自增 id。任务名称 title 应说明任务内容（如「男孩打拳 v010 第2版」）；缺失/UUID/占位时 MCP 会从 prompt 内容提取可读名称（如「黄昏雨后城市峡谷·FPV视频」）。** 产物生成并通过校验后，job-mcp 会唤醒并通知提交该任务的对话；任务失败（重试耗尽）时同样会主动唤醒原对话并附上具体失败原因（execution_error 节点/异常，或 ComfyUI 日志尾部的 error/OOM/CUDA 行）、实例与尝试次数。请把所在对话的 DSH 会话 id 填进 conversation_id（填上即可收到完成/失败通知），并把所在对话的人类可读标题填进 conversation_title（界面「对话」显示标题，不显示 id）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "object", "description": "ComfyUI API 格式的 workflow 对象"},
                "target_worker": {"type": "string", "description": "可选：指定 worker 名"},
                "target_instance": {"type": "string", "description": "可选，通常留空：serv 按任务类型/工作流自动派卡（规则见 get_rules），填错也会按类型纠正；只有必须指定某张卡的特殊情况才填"},
                "task_kind": {"type": "string", "description": "可选，通常留空：serv 从工作流自动识别并按现行规约派卡（见 get_rules）；只有自动识别不准时才手动填"},
                "title": {"type": "string", "description": "任务名称（必须说明任务内容/用途，如「男孩打拳 v010 第2版」「狐入瓶 狐妖特写」「城市峡谷全景·黄金时刻」「S03 片段」，有段号务必带上如「S03 片段」；agent 应主动提供；禁止 UUID/哈希/纯编号/任务ID、对话标题或「图片任务」「视频任务」等占位。缺失/UUID/占位时 MCP 会从 prompt 内容自动提取可读名称，并加队列号后缀区分同名任务）"},
                "task_id": {"type": "string", "description": "任务唯一识别码（可选；不填 serv 自动生成 T-YYYYMMDD-xxxxxx）"},
                "message": {"type": "string", "description": "备注（可选）"},
                "conversation_id": {"type": "string", "description": "提交任务的 DSH 会话 id（完成后唤醒它；只存数据库，界面不显示）"},
                "conversation_title": {"type": "string", "description": "对话标题（给人看的，如「41-studio测试」；agent 提交时填写；不填则 MCP 按 conversation_id 从 DSH 会话标题自动补全）"},
                "max_attempts": {"type": "integer", "description": "最大尝试次数，默认 3"},
                "allow_high_steps": {"type": "boolean", "description": "默认 false：超过规约允许的最少步数档位会被拒绝；仅当工作流/节点明确要求更多步数时才设 true，并在 message 说明原因（档位规则见 get_rules）"},
                "allow_no_turbo": {"type": "boolean", "description": "默认 false：H3 视频默认必须挂 turbo LoRA（按底模族配对，见 get_rules）；仅当工作流/节点明确要求非 turbo（强参考身份/音频/特定特效等）时才设 true，并在 message 说明原因"},
                "validate": {"type": "boolean", "description": "默认 true：serv 提交前用 object_info 预校验模型/节点/连线类型。一般不要关；仅在确认预校验误判（如资源同步时序）时设 false，并在 message 说明原因"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "get_object_info",
        "description": "获取各 ComfyUI 实例的节点信息。**务必传 class_type**（如 class_type=MiniMaxH3ReferenceToVideo）拿该节点的完整输入 schema 与可选模型枚举；不传只返回节点类名清单（返回全量 JSON 有 12MB，会撑爆上下文）。要按关键词搜节点/模型（turbo LoRA、底模、续接节点）用 search_capabilities。数据由 worker 在启动/ComfyUI 重启重连时上报 serv，每次调用自动核对最新版。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "worker": {"type": "string", "description": "可选：按 worker 过滤（r9000p / 10600）"},
                "instance": {"type": "string", "description": "可选：按 ComfyUI 实例过滤（4060 / 4070 / 5060ti）"},
                "class_type": {"type": "string", "description": "可选：只看某个节点类（如 MiniMaxH3MotionContext / UNETLoader）的 schema，避免返回整份大 JSON"},
                "class_types": {"type": "array", "items": {"type": "string"}, "description": "可选：只看多个节点类"},
            },
        },
    },
    {
        "name": "search_capabilities",
        "description": "按关键词搜索各主机/实例的节点与模型（turbo LoRA / 底模 / 续接节点等），**按主机分组**返回：hosts 里每台主机（worker）下列出它的实例与命中项，diff 里列出「只有部分主机才有」的节点/模型。查「哪台机器上有没有 X 节点 / X 模型」时用它，别手动 ssh 去翻模型目录。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "关键词（大小写不敏感），如 turbo / ref2v / MaskedContext / H3"},
                "worker": {"type": "string", "description": "可选：按 worker 过滤（r9000p / 10600）"},
                "instance": {"type": "string", "description": "可选：按实例过滤（4060 / 4070 / 5060ti）"},
                "kind": {"type": "string", "description": "可选：nodes=只搜节点类名（默认）/ models=只搜模型文件名 / both=都搜"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_object_info_history",
        "description": "查询各实例 /object_info 的**上报历史**（每次 worker 上报一条，不覆盖）：sha256、节点数、显卡信息、上报时间、是否与上一条不同。可追溯「节点/模型清单什么时候变的」。查当前状态用 get_object_info / search_capabilities。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "worker": {"type": "string", "description": "可选：按 worker 过滤（r9000p / 10600）"},
                "instance": {"type": "string", "description": "可选：按实例过滤（4060 / 4070 / 5060ti）"},
                "limit": {"type": "integer", "description": "可选：返回条数（默认 50，最多 500）"},
            },
        },
    },
    {
        "name": "submit_tts",
        "description": "提交本地 TTS 语音合成任务（派 4060）。用户口播偏好：中文口播/解说/旁白一律用 engine='indextts25', voice='xiayike'（内置夏一可声纹预设 xiayike_B.wav + seed=121，不需传 reference_audio/seed）。暴露全部高级节点：indextts25_emotion_text（情感文本描述）/ emotion_vector（8维情感向量）/ emotion_audio（情感参考音频）；qwen3_voicedesign（自然语言设计音色）/ qwen3_clone（3秒参考克隆）；以及 qwen3 预设音色（默认 Serena）、kokoro 轻量试音。支持发音标注 <字|XING2>（写在 text 中，indextts25 系原生支持）。无需拼 ComfyUI workflow，经队列校验后唤醒原对话。",
        "inputSchema": {"type": "object", "properties": {
            "text": {"type": "string", "description": "要合成的文本（中文可用，≤1000 字）"},
            "engine": {"type": "string", "enum": ["qwen3", "kokoro", "indextts25", "indextts25_emotion_text", "indextts25_emotion_vector", "indextts25_emotion_audio", "qwen3_voicedesign", "qwen3_clone"], "description": "TTS 引擎/节点：indextts25=IndexTTS25BaseNode（默认口播偏好 xiayike）；indextts25_emotion_text=EmotionTextNode（情感描述）；indextts25_emotion_vector=EmotionVectorNode（8维情感）；indextts25_emotion_audio=EmotionAudioNode（情感参考音）；qwen3=CustomVoice 预设音色；qwen3_voicedesign=VoiceDesign 自然语言设计音色；qwen3_clone=VoiceClone 参考音频克隆；kokoro=轻量试音"},
            "voice": {"type": "string", "description": "indextts25 声线预设：xiayike=夏一可（xiayike_B.wav + seed=121，默认）；qwen3 预设音色 Vivian/Serena/Uncle_Fu/Dylan/Eric/Ryan/Aiden/Ono_Anna/Sohee（默认 Serena）；kokoro 传 zf_001/zm_009/af_maple 等"},
            "reference_audio": {"type": "string", "description": "indextts25 系参考音频（素材库文件名）。voice='xiayike' 时默认 xiayike_B.wav；也可传自定义样声。qwen3_clone 也可用此字段作 ref_audio"},
            "instruct": {"type": "string", "description": "qwen3_voicedesign 必填：音色自然语言描述（如「沉稳的中年男声，新闻播音腔」）；qwen3 可选：风格指令"},
            "emotion_description": {"type": "string", "description": "indextts25_emotion_text 情感描述（如「愤怒但克制」「温柔平静」）"},
            "emotion_weight": {"type": "number", "description": "情感强度 0.0~1.0（emotion_text 默认 0.6，emotion_audio 默认 1.0）"},
            "Happy": {"type": "number", "description": "indextts25_emotion_vector 情感维度 0.0~1.0（另有 Angry/Sad/Fear/Hate/Low/Surprise/Neutral，均可选）"},
            "Angry": {"type": "number"}, "Sad": {"type": "number"}, "Fear": {"type": "number"},
            "Hate": {"type": "number"}, "Low": {"type": "number"}, "Surprise": {"type": "number"}, "Neutral": {"type": "number"},
            "use_random": {"type": "boolean", "description": "indextts25_emotion_vector 是否随机采样情感向量"},
            "emo_ref_audio": {"type": "string", "description": "indextts25_emotion_audio 必填：情感参考音频（素材库文件名，音色与情感解耦）"},
            "ref_text": {"type": "string", "description": "qwen3_clone 可选：ref_audio 对应文字"},
            "ref_audio_max_seconds": {"type": "number", "description": "qwen3_clone 参考音频最大秒数，默认 30.0"},
            "prompt": {"type": "string", "description": "qwen3_clone 可选：预计算的 QWEN3_PROMPT（有它可不传 ref_audio）"},
            "duration_factor": {"type": "number", "description": "indextts25 语速系数 0.5~2.0，默认 1.0"},
            "temperature": {"type": "number", "description": "indextts25 采样温度 0.1~2.0，默认 0.8"},
            "top_p": {"type": "number", "description": "indextts25 top_p，默认 0.8"},
            "top_k": {"type": "integer", "description": "indextts25 top_k，默认 30"},
            "num_beams": {"type": "integer", "description": "indextts25 beam 数 1~10，默认 3"},
            "do_sample_mode": {"type": "string", "enum": ["on", "off"], "description": "indextts25 采样模式，默认 on"},
            "local_model_path": {"type": "string", "description": "qwen3 系可选：本地模型目录路径"},
            "speed": {"type": "number", "description": "语速，默认 1.0"},
            "filename_prefix": {"type": "string", "description": "输出文件名前缀，默认 audio/tts"},
            "title": {"type": "string", "description": "任务名称（可选，缺省自动取文本前 30 字）"},
            "conversation_id": {"type": "string", "description": "提交该任务的 DSH 会话 id（用于完成后唤醒）"},
            "conversation_title": {"type": "string", "description": "对话标题（给人看）"},
            "task_id": {"type": "string", "description": "任务唯一识别码（可选）"},
        }, "required": ["text"]},
    },
    {
        "name": "submit_asr",
        "description": "提交本地 ASR 语音转写任务（SpeechSenseVoiceASR + LoadAudio，CPU 节点，默认派 4060）。无需自己拼 ComfyUI workflow：传素材库音频文件名或绝对路径即可输出 txt，经队列校验后唤醒原对话。",
        "inputSchema": {"type": "object", "properties": {
            "audio": {"type": "string", "description": "素材库中的音频文件名（如 a.wav）；与 audio_path 二选一"},
            "audio_path": {"type": "string", "description": "音频绝对路径（LoadAudio.audio_path）；与 audio 二选一"},
            "language": {"type": "string", "description": "语言：auto/zh/en/yue/ja/ko，默认 zh"},
            "use_itn": {"type": "boolean", "description": "是否做数字归一化（ITN），默认 true"},
            "filename_prefix": {"type": "string", "description": "输出 txt 文件名前缀，默认 speech/asr"},
            "title": {"type": "string", "description": "任务名称（可选）"},
            "conversation_id": {"type": "string", "description": "提交该任务的 DSH 会话 id（用于完成后唤醒）"},
            "conversation_title": {"type": "string", "description": "对话标题（给人看）"},
            "task_id": {"type": "string", "description": "任务唯一识别码（可选）"},
        }},
    },
    {
        "name": "get_rules",
        "description": "获取 ComfyFleet MCP 现行规约文档（含独立版本号；serv 实时提供，更新规约无需升级 MCP）。提交任务/建工作流/派卡/步数/LoRA/显存等规则一律以本文档最新版为准。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_tasks",
        "description": "列出队列中的生成任务（状态/实例/尝试次数/产物/唤醒）。**默认不含 prompt**（工作流 JSON 几十 KB，列表可达 3.19MB）；确需看工作流传 include_prompt=true。",
        "inputSchema": {"type": "object", "properties": {
            "limit": {"type": "integer"}, "status": {"type": "string"},
            "include_prompt": {"type": "boolean", "description": "是否附带完整工作流 JSON（默认 false，体积大）"}}},
    },
    {
        "name": "get_task",
        "description": "查看某个生成任务的完整信息。编号统一使用队列三位编号 task_no（如 95 / #095）；返回里带 number/label，不暴露数据库 id。**默认不含 prompt**（工作流 JSON）；确需看工作流传 include_prompt=true。",
        "inputSchema": {"type": "object", "properties": {
            "task_no": {"type": "string", "description": "队列显示的三位编号（如 95 / \"#095\"），新任务统一用这个"},
            "id": {"type": "integer", "description": "旧版数据库 id（仅兼容用，建议改用 task_no）"},
        }},
    },
    {
        "name": "cancel_task",
        "description": "取消**本对话提交**的队列任务（归属校验，跨对话会被拒绝）。必须同时给 task_no 与 conversation_id：MCP 会核对 serv 里该任务的归属对话、以及本地提交台账，只有「这个对话自己提交的任务」才允许取消。任务已被 worker 领取时会顺带下发取消指令到 ComfyUI 现场中断。",
        "inputSchema": {"type": "object", "properties": {
            "task_no": {"type": "string", "description": "队列显示的三位编号（如 95 / \"#095\"）"},
            "id": {"type": "integer", "description": "旧版数据库 id（仅兼容用，建议改用 task_no）"},
            "conversation_id": {"type": "string", "description": "提交该任务时用的对话 id（与 submit_task 同一个值）；不匹配会被拒绝"},
            "reason": {"type": "string", "description": "取消原因（可选，写进 serv 的审计日志）"},
        }, "required": ["conversation_id"]},
    },
    {
        "name": "list_workers_capabilities",
        "description": "列出各主机的真实能力（显存/可承接任务类型/平台/模型数），用于提交任务前选卡。数据来自各 worker 开机自报，不是硬编码。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "plan_video_segments",
        "description": "规划长视频分段与选卡：按总时长切成若干 ≤5s 段（帧数对齐 H3 帧网格 5+17k），多段续接按现行规约（见 get_rules）派卡。只规划不提交。返回计划表后按 submit_order 逐段调用 submit_task。",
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
                "path": {"type": "string", "description": "本机（job-mcp 所在 dev 主机）文件路径、DSH 容器内的 /home/fireabyss/... 或 /dsh-home/... 或 /workspace/... 路径（自动映射到 dsh-docker / dsh-news-studio 等宿主挂载目录），或 http(s) URL"},
                "name": {"type": "string", "description": "保存到素材库的文件名（可选，默认取源文件名；工作流里就引用这个名字）"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "get_task_status",
        "description": "查询任务状态与执行详情（**一个工具覆盖两种场景**，按参数切换）：\n"
                       "· **运行中**（默认）：给预计完成时间（ETA）、剩余秒数、进度（第几次采样/第几步/总进度%）、置信度与计算依据。\n"
                       "· **已结束**：传 status=\"finished\" 或指定一个已完成/失败的任务号，自动返回队列时间线（排队/执行/校验/总耗时）、"
                       "阶段耗时（phase_durations/phases）、每步耗时或平均步耗（avg_step_seconds）、GPU 平均利用率、模型/步数/尺寸、产物与错误。\n"
                       "不传 task_no 时返回当前所有运行中任务的 ETA；传 status=\"all\" 可一次拿到运行中 + 已结束两类。\n"
                       "查已完成任务的耗时明细不用翻 serv 日志或数据库，用本工具。\n"
                       "失败任务会主动唤醒提交对话并给出失败原因（节点异常或日志错误行）；如需事后复查，可用本工具查 error 字段。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_no": {"type": "string", "description": "队列编号 task_no（如 138 / '138' / '#138'）"},
                "status": {"type": "string", "enum": ["running", "finished", "all"],
                           "description": "查哪一类：running=只运行中（默认，有 task_no 时按该任务实际状态查）"
                                         " / finished=只已结束（附耗时与阶段明细） / all=两类都查"},
                "id": {"type": "integer", "description": "旧版数据库 id（仅兼容用）"},
                "worker": {"type": "string", "description": "可选：按 worker 过滤（如 10600 / r9000p）"},
                "instance": {"type": "string", "description": "可选：按 ComfyUI 实例过滤（4060 / 4070 / 5060ti）"},
                "prompt_id": {"type": "string", "description": "可选：按 ComfyUI prompt_id 过滤"},
            },
        },
    },
]


def _pad3(n):
    try:
        return str(int(n)).zfill(3)
    except Exception:
        return ""


def _home_for_conversation(conv_id):
    """按会话所属环境返回 DSH_HOME（docker 容器 vs 宿主）。"""
    import web_wake
    sid = str(conv_id or "").strip()
    if web_wake.session_in_docker(sid):
        return web_wake.DOCKER_HOME
    return os.environ.get("CF_DSH_HOME") or "/home/fireabyss/.dsh"


def _conversation_host(conv_id):
    """会话归属：'docker' | 'host' | ''（未知）。"""
    import web_wake
    sid = str(conv_id or "").strip()
    if not sid:
        return ""
    if web_wake.session_in_docker(sid):
        return "docker"
    import glob
    home = os.environ.get("CF_DSH_HOME") or "/home/fireabyss/.dsh"
    if glob.glob(os.path.join(home, "sessions", "*", sid)):
        return "host"
    return ""


def _resolve_conversation_title(conv_id):
    """按 DSH 会话 id 解析人类可读的对话标题（projcache 的 title.val；失败则读会话日志最后一条 session/title）。"""
    cid = str(conv_id or "").strip()
    if not cid:
        return ""
    sid = cid if cid.startswith("session-") else f"session-{cid}"
    home = _home_for_conversation(cid)
    pc = os.path.join(home, "storages", "session_projcache", "sessions", f"{sid}.json")
    try:
        with open(pc, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        rows = ((d.get("record") or {}).get("rows") or {})
        t = ((rows.get("title") or {}).get("val") or "") or (((rows.get("titleSnapshot") or {}).get("val") or {}).get("title") or "")
        t = str(t).strip()
        if t:
            return t[:180]
    except Exception:
        pass
    try:
        import glob as _glob, subprocess as _sp
        dirs = _glob.glob(os.path.join(home, "sessions", "*", sid))
        if dirs:
            f = os.path.join(dirs[0], "session.v4.jsonl.zstd")
            if os.path.isfile(f):
                out = _sp.run(["zstdcat", f], capture_output=True, timeout=15).stdout.decode("utf-8", "replace")
                last = ""
                for line in out.splitlines():
                    if '"type":"session/title"' in line:
                        try:
                            ev = json.loads(line)
                            tt = str((ev.get("data") or {}).get("title") or "").strip()
                            if tt:
                                last = tt
                        except Exception:
                            pass
                if last:
                    return last[:180]
    except Exception:
        pass
    return ""


_MACHINE_TITLE_RE = re.compile(r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{16,}|T-\d{8}-[0-9a-zA-Z]+|job#?\d+|#?\d+)$", re.I)


def _looks_like_machine_title(t):
    """UUID / 哈希 / 纯编号 / T-任务ID 不能当任务名称（名称给人看，ID/编号给机器）。"""
    return bool(_MACHINE_TITLE_RE.match(str(t or "").strip()))


_GENERIC_TITLE_RE = re.compile(
    r"^(?:未命名.*|(?:图片|视频|短视频|语音|识别|音乐|生成)任务|.*·(?:图片|视频|短视频|语音|识别|音乐|生成)任务|.*·(?:图片|视频|短视频|语音|识别|音乐|生成)|.*（名称待补）)$"
)


def _looks_like_placeholder_title(t, conv_title=""):
    """占位/对话名/类型名不算任务名称：必须说明任务内容（如「男孩打拳 v010 第2版」）。"""
    s = str(t or "").strip()
    if not s or _looks_like_machine_title(s):
        return True
    if _GENERIC_TITLE_RE.match(s):
        return True
    ct = str(conv_title or "").strip()
    if ct and (s == ct or s.startswith(ct + "·")):
        return True
    return False


def _derive_content_title(prompt, task_kind=""):
    """从工作流 prompt 内容提取可读任务名（旧插件/UUID/占位/缺标题时兜底；绝不返回 UUID/对话名/类型占位）。"""
    if isinstance(prompt, str):
        try:
            prompt = json.loads(prompt)
        except Exception:
            prompt = {}
    classes = []
    texts = []
    try:
        for n in (prompt or {}).values():
            if not isinstance(n, dict):
                continue
            classes.append(str(n.get("class_type") or ""))
            ins = n.get("inputs") or {}
            for k in ("prompt", "subject_definitions", "text", "caption", "lyrics", "tags"):
                v = ins.get(k)
                if isinstance(v, str) and v.strip() and v.strip() not in texts:
                    texts.append(v.strip())
    except Exception:
        pass
    low = " ".join(texts).lower()
    ct = " ".join(classes)
    # 已知视频/图像场景（按 prompt 描述提取内容）
    if "dusk urban canyon" in low or "wet rain-slick asphalt" in low:
        return "黄昏雨后城市峡谷·FPV视频"
    if "golden-hour downtown street canyon" in low or "downtown street canyon" in low:
        return "黄金时刻城市峡谷·FPV视频"
    if "top edge of a tall downtown tower" in low:
        return "黄金时刻高楼顶俯瞰·FPV视频" if ("SaveVideo" in ct or "MiniMaxH3" in ct) else "黄金时刻高楼顶俯瞰"
    if "establishing view of a modern downtown city canyon" in low:
        return "黄金时刻城市峡谷全景"
    if "MiniMaxMusic3" in ct or "Music" in ct:
        if "taiko" in low:
            return "南拳训练打击乐·太鼓版（纯器乐）"
        if "kung fu" in low or "kung-fu" in low or "percussion" in low:
            return "南拳训练打击乐（纯器乐）"
        return "器乐配乐"
    if "GetVideoComponents" in ct and "ImageFromBatch" in ct and "LoadVideo" in ct:
        return "视频抽帧"
    # 通用：取 prompt 里的中文内容句
    for t in texts:
        tt = t.strip().replace("\n", " ")
        if tt.lower().startswith("subject_definitions") or _looks_like_machine_title(tt):
            continue
        m = re.search(r"[\u4e00-\u9fff][^。！？\n]{1,40}", tt)
        if m:
            cand = m.group(0).strip("，。；; ")
            if cand and not _looks_like_placeholder_title(cand):
                return cand[:30]
    # 通用：英文 prompt 取前几个词
    for t in texts:
        tt = t.strip().replace("\n", " ")
        if tt.lower().startswith("subject_definitions") or len(tt) < 6 or _looks_like_machine_title(tt):
            continue
        cand = " ".join(re.split(r"\s+", tt)[:7])[:48].strip(" ,.;:")
        if cand:
            return cand
    # 按工作流类型兜底（描述操作内容，不用对话名）
    if any(k in ct for k in ("SaveVideo", "CreateVideo", "MiniMaxH3")):
        return "视频生成"
    if "MiniMaxMusic3" in ct or "Music" in ct:
        return "器乐配乐"
    if any(k in ct for k in ("SaveAudio", "SpeechKokoroTTS", "LoadAudio")):
        return "语音生成"
    if any(k in ct for k in ("SaveImage", "LoadImage", "UNETLoader", "CLIPTextEncode")):
        return "图片生成"
    return "生成内容"


def _parse_task_no(v):
    """解析队列三位编号：支持 95 / "95" / "#095" / "095"。"""
    s = str(v if v is not None else "").strip().lstrip("#").strip()
    try:
        return int(s)
    except Exception:
        return 0


def _task_no_label(task):
    n = task.get("task_no") if isinstance(task, dict) else None
    return "#" + _pad3(n) if n not in (None, "", 0) else "#?"


def _sanitize_queue_task(task, include_prompt=False):
    """对外暴露队列任务：只给编号 task_no（number/label），隐藏数据库自增 id。

    **默认剥掉 prompt**（工作流 JSON）：一条任务的 prompt 就有几十 KB，
    list_tasks(limit=200) 实测返回 3.19MB —— 那是 agent 完全不该吞的体积。
    agent 要的是状态/标题/产物，不是工作流本身；要看工作流请显式 include_prompt=True。
    """
    if not isinstance(task, dict):
        return task
    t = dict(task)
    t.pop("id", None)
    n = t.get("task_no")
    t["number"] = _pad3(n) if n not in (None, "") else ""
    t["label"] = ("#" + t["number"]) if t["number"] else ""
    if not include_prompt:
        # prompt 与 prompt_json 都是工作流 JSON（一个 dict、一个字符串），
        # 单条实测各 70KB —— 两个都要剥，否则列表体积只降一半。
        p = t.pop("prompt", None)
        if isinstance(p, dict):
            t["prompt_nodes"] = len(p)
        pj = t.pop("prompt_json", None)
        if isinstance(pj, str) and pj:
            try:
                t["prompt_nodes"] = len(json.loads(pj))
            except Exception:
                t["prompt_bytes"] = len(pj)
    return t


# ---------- ComfyUI /object_info 本地缓存（serv 推送 + 查询时与 serv 核对最新） ----------
OBJECT_INFO_DIR = os.environ.get("CF_OBJECT_INFO_DIR") or "/home/fireabyss/job-mcp/object-info"

# ---------- 规则文档本地缓存（后台同步，agent 调用只读本地） ----------
_RULES_CACHE = {"version": "", "updated_at": "", "content": "", "synced_at": 0}
_RULES_LOCK = threading.Lock()


def sync_rules_from_serv():
    """从 serv 拉一次规约存本地。返回是否成功。"""
    try:
        rd = _serv("GET", "/api/rules", timeout=15)
        if isinstance(rd, dict) and (rd.get("content") or "").strip():
            with _RULES_LOCK:
                _RULES_CACHE.update({"version": rd.get("version") or "", "updated_at": rd.get("updated_at") or "",
                                     "content": rd.get("content") or "", "synced_at": int(time.time() * 1000)})
            return True
    except Exception:
        pass
    return False


def get_rules_cached():
    """取规约：本地有就用本地（后台已同步）；没有就现拉一次兜底。"""
    with _RULES_LOCK:
        c = dict(_RULES_CACHE)
    if c.get("content"):
        return c
    sync_rules_from_serv()
    with _RULES_LOCK:
        return dict(_RULES_CACHE)
_object_info_lock = threading.Lock()


def _obj_safe_name(v):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(v or ""))


def _obj_index_path():
    return os.path.join(OBJECT_INFO_DIR, "index.json")


def _load_object_info_index_local():
    try:
        with open(_obj_index_path(), "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_object_info(payload):
    """保存 serv/worker 推来的 /object_info 到本地目录（每实例一个 JSON + index.json）。"""
    if not isinstance(payload, dict):
        raise ValueError("payload must be object")
    worker = str(payload.get("worker") or "").strip()
    instance = str(payload.get("instance") or "").strip()
    obj = payload.get("object_info")
    if not worker or not instance or not isinstance(obj, dict):
        raise ValueError("需要 worker / instance / object_info")
    meta = {
        "worker": worker, "instance": instance, "host": payload.get("host") or "",
        "port": int(payload.get("port") or 0),
        "cuda": str(payload.get("cuda") if payload.get("cuda") is not None else ""),
        "gpu_model": payload.get("gpu_model") or "", "vram_gb": float(payload.get("vram_gb") or 0),
        "sha256": payload.get("sha256") or "", "fetched_at": int(payload.get("fetched_at") or 0),
        "updated_at": int(payload.get("updated_at") or 0), "node_count": len(obj),
        "recorded_at": int(payload.get("updated_at") or payload.get("fetched_at") or 0),
        "file": f"{_obj_safe_name(worker)}__{_obj_safe_name(instance)}.json",
    }
    with _object_info_lock:
        os.makedirs(OBJECT_INFO_DIR, exist_ok=True)
        fp = os.path.join(OBJECT_INFO_DIR, meta["file"])
        # 本地历史：每次收到推送都留一条，不覆盖 —— 可追溯清单何时变化
        try:
            hist_dir = os.path.join(OBJECT_INFO_DIR, "history")
            os.makedirs(hist_dir, exist_ok=True)
            hfp = os.path.join(hist_dir, f"{_obj_safe_name(worker)}__{_obj_safe_name(instance)}.jsonl")
            with open(hfp, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({k: v for k, v in meta.items() if k != "file"},
                                    ensure_ascii=False) + "\n")
        except Exception:
            pass
        tmp = fp + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({**meta, "object_info": obj}, fh, ensure_ascii=False)
        os.replace(tmp, fp)
        idx = _load_object_info_index_local()
        idx[f"{worker}/{instance}"] = meta
        tmp2 = _obj_index_path() + ".tmp"
        with open(tmp2, "w", encoding="utf-8") as fh:
            json.dump(idx, fh, ensure_ascii=False, indent=1)
        os.replace(tmp2, _obj_index_path())
    return meta


def list_object_info_history(worker=None, instance=None, limit=50):
    """MCP 本地保存的 object_info 推送历史（新→旧）。"""
    out = []
    try:
        hist_dir = os.path.join(OBJECT_INFO_DIR, "history")
        if not os.path.isdir(hist_dir):
            return out
        lim = max(1, min(500, int(limit or 50)))
        for fn in sorted(os.listdir(hist_dir)):
            if not fn.endswith(".jsonl"):
                continue
            if worker and _obj_safe_name(worker) not in fn:
                continue
            if instance and _obj_safe_name(instance) not in fn:
                continue
            try:
                with open(os.path.join(hist_dir, fn), encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            out.append(json.loads(line))
                        except Exception:
                            continue
            except Exception:
                continue
    except Exception:
        return out
    out.sort(key=lambda x: int(x.get("recorded_at") or x.get("updated_at") or 0), reverse=True)
    return out[:max(1, min(500, int(limit or 50)))]


def sync_object_info_from_serv(worker=None, instance=None):
    """向 serv 核对最新 object_info 索引；sha/fetched_at 变化或本地缺失时下载最新并保存。返回刷新数量。"""
    updated = 0
    try:
        idx = _serv("GET", "/api/object-info/index", timeout=15)
    except Exception:
        return 0
    items = idx.get("items") if isinstance(idx, dict) else None
    if not isinstance(items, list):
        return 0
    local = _load_object_info_index_local()
    for it in items:
        wk = str(it.get("worker") or ""); ins = str(it.get("instance") or "")
        if not wk or not ins:
            continue
        if worker and wk != worker:
            continue
        if instance and ins != instance:
            continue
        key = f"{wk}/{ins}"
        cur = local.get(key) or {}
        if cur.get("sha256") == it.get("sha256") and int(cur.get("fetched_at") or 0) == int(it.get("fetched_at") or 0):
            continue
        try:
            full = _serv("GET", f"/api/object-info?worker={urllib.parse.quote(wk)}&instance={urllib.parse.quote(ins)}", timeout=60)
            if isinstance(full, dict) and isinstance(full.get("object_info"), dict):
                save_object_info(full)
                updated += 1
        except Exception as exc:
            print(f"[object_info] 拉取 {key} 失败: {exc}", flush=True)
    return updated


def get_object_info_for_agent(worker=None, instance=None, class_type=None, class_types=None):
    """MCP 工具 get_object_info：先向 serv 同步最新版，再返回指定实例的 /object_info（可按节点类过滤）。"""
    worker = str(worker or "").strip() or None
    instance = str(instance or "").strip() or None
    classes = []
    if class_type:
        classes.append(str(class_type))
    if isinstance(class_types, (list, tuple)):
        classes.extend(str(x) for x in class_types if x)
    # ⚠ 这里**不再**向 serv 同步 —— 同步由 MCP 后台线程负责（serv 推送 + 定时核对）。
    # agent 每次调用就全量重下 3 个实例 × 3.5MB，既慢又让数据刷新依赖 agent 是否调用。
    idx = _load_object_info_index_local()
    out = []
    for key, meta in idx.items():
        wk = str(meta.get("worker") or ""); ins = str(meta.get("instance") or "")
        if worker and wk != worker:
            continue
        if instance and ins != instance:
            continue
        fp = os.path.join(OBJECT_INFO_DIR, str(meta.get("file") or ""))
        try:
            with open(fp, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except Exception:
            continue
        obj = doc.get("object_info") or {}
        item = {k: meta.get(k) for k in ("worker", "instance", "host", "port", "cuda", "gpu_model",
                                         "vram_gb", "sha256", "fetched_at", "updated_at", "node_count")}
        if classes:
            item["classes"] = {c: obj[c] for c in classes if c in obj}
            missing = [c for c in classes if c not in obj]
            if missing:
                item["missing"] = missing
        else:
            # ⚠ 不带 class_type 时**绝不能**返回全量 object_info：
            # 1931 个节点 × 多实例的 JSON 有 12MB+，会直接撑爆 agent 上下文
            # （实测无参调用返回 12,733,733 字符）。
            # 默认只给摘要 + 节点类名清单；要某个节点的完整输入 schema 必须指定 class_type。
            item["node_count"] = len(obj)
            item["node_names"] = sorted(obj.keys())
            item["hint"] = ("默认只返回节点类名清单。要某节点的完整输入 schema，"
                             "请传 class_type=节点名；要按关键词找节点/模型，用 search_capabilities。")
        out.append(item)
    if not out:
        return {"ok": False, "error": "暂无 object_info（worker 尚未上报，或 worker/instance 过滤无匹配）", "items": []}
    return {"ok": True, "count": len(out), "items": out}


_MODEL_EXTS_H3 = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf")

# H3 官方 turbo LoRA 与底模配对（官方文档 + knowledge-base/03-视频工作流）：
#   fl2va 底模（T2V/I2V/FL2V，如 MiniMaxH3ImageToVideo）→ fl2v_turbo_8step，8 步
#   ref2va 底模（R2V/Multiframe/ControlNet，如 MiniMaxH3ReferenceToVideo）→ ref2v_turbo_4step，4 步
# 两套 LoRA 底模不同，不能混用。4 步为成片下限；非 turbo 默认 12 步（官方基础默认 20）。
_H3_TURBO = {
    "fl2v": ("minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors", 8),
    "ref2v": ("minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors", 4),
}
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
    """检查 H3 视频工作流的底模族/turbo LoRA/步数；返回 dict（非 H3 返回 None）。"""
    if not isinstance(prompt, dict):
        return None
    h3 = False
    steps = set()
    turbo_loras = []
    model_family = ""
    node_family = ""

    def walk(v):
        nonlocal model_family
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)
        elif isinstance(v, str):
            t = v.strip().lower().replace("\\", "/").split("/")[-1]
            if t.endswith(_MODEL_EXTS_H3):
                if "turbo" in t:
                    turbo_loras.append(t)
                elif "ref2v" in t:
                    model_family = "ref2v"
                elif "fl2v" in t:
                    model_family = "fl2v"
            if "minimax_h3" in t:
                h3 = True

    for node in prompt.values():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "")
        if "MiniMaxH3" in ct or ct.startswith("H3"):
            h3 = True
        if any(k in ct for k in ("ReferenceToVideo", "FunControl", "MaskedContext", "MotionContextTrim", "ControlNet")):
            node_family = "ref2v"
        if any(k in ct for k in ("ImageToVideo", "FL2V", "TextToVideo")) and not node_family:
            node_family = "fl2v"
        inp = node.get("inputs") or {}
        walk(inp)
        if "steps" in inp:
            steps.update(_resolve_step_values(prompt, inp.get("steps")))
    if not h3:
        return None
    family = model_family or node_family
    allowed = _H3_DEFAULT_NONTURBO_STEPS
    turbo_name = ""
    lora_family = ""
    if turbo_loras:
        turbo_name = sorted(turbo_loras)[0]
        if "ref2v" in turbo_name:
            lora_family = "ref2v"
        elif "fl2v" in turbo_name:
            lora_family = "fl2v"
        m = re.search(r"(\d+)\s*step", turbo_name)
        if m:
            allowed = int(m.group(1))
        elif lora_family:
            allowed = _H3_TURBO[lora_family][1]
        else:
            allowed = 8
        allowed = max(_H3_MIN_STEPS, allowed)
    return {"h3": True, "family": family, "allowed": allowed, "steps": steps,
            "turbo": turbo_name, "lora_family": lora_family}


def _check_h3_steps(prompt, allow_high_steps=False, allow_no_turbo=False):
    """提交前校验（规则文档以 serv /api/rules 为准，可独立更新）：
    1) H3 视频默认必须挂 turbo LoRA，且 LoRA 与底模族配对（fl2va→fl2v_turbo_8step+8 步；
       ref2va→ref2v_turbo_4step+4 步；不能混用）；未挂需显式 allow_no_turbo=true；
    2) 默认拒绝超过「最少允许档位」的 H3 采样步数（超限需 allow_high_steps=true）。"""
    pol = _h3_step_policy(prompt)
    if not pol:
        return None
    family = pol["family"]
    allowed = pol["allowed"]
    steps = pol["steps"]
    turbo = pol["turbo"]
    lora_family = pol["lora_family"]
    if not turbo and not allow_no_turbo:
        if family == "ref2v":
            expect = ("ref2va 底模（R2V/Multiframe/ControlNet）→ "
                      "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors（4 步）")
        elif family == "fl2v":
            expect = ("fl2va 底模（T2V/I2V/FL2V）→ "
                      "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors（8 步）")
        else:
            expect = ("R2V/Multiframe/ControlNet → minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors（4 步）；"
                      "T2V/I2V/FL2V → minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors（8 步）")
        raise ValueError(
            "H3 视频默认必须挂 turbo LoRA：" + expect + "。"
            "两套 LoRA 底模不同、不能混用；只有工作流/节点明确要求非 turbo（强参考身份、音频、特定特效等）时"
            "才可不用，此时请传 allow_no_turbo=true 并在 message 说明原因（无 turbo 默认最多 12 步）。")
    if turbo and family and lora_family and family != lora_family:
        exp = _H3_TURBO[family]
        raise ValueError(
            f"H3 底模与 turbo LoRA 不匹配：检测到底模族 {family}、LoRA {turbo}（{lora_family} 专用）。"
            f"{family} 底模必须使用 {exp[0]}（{exp[1]} 步）；两套 turbo LoRA 对应不同底模，不能混用。")
    if not steps:
        return pol
    bad_high = sorted(s for s in steps if s > allowed)
    bad_low = sorted(s for s in steps if s < _H3_MIN_STEPS)
    if bad_low:
        raise ValueError(
            f"H3 工作流采样步数 {sorted(steps)} 低于成片下限 {_H3_MIN_STEPS} 步；"
            f"请调到 {allowed} 步（turbo 档位）或无 turbo 时 {_H3_DEFAULT_NONTURBO_STEPS} 步。")
    if bad_high and not allow_high_steps:
        kind = (f"turbo LoRA（{turbo}）按底模族 {family or lora_family or '?'} 允许 {allowed} 步"
                if turbo else f"无 turbo（{family or '未知底模'}）默认 {allowed} 步")
        raise ValueError(
            f"H3 工作流采样步数 {sorted(steps)} 超过默认允许档位（{kind}）。"
            f"默认按官方允许的最少步数执行：请把工作流 steps 调到 {allowed} 步或更少（最低 {_H3_MIN_STEPS} 步）后重新提交；"
            f"仅当工作流/节点明确要求更多步数时，才传 allow_high_steps=true 并在 message 中说明原因。")
    if bad_high:
        print(f"[job-mcp] H3 步数例外：{sorted(steps)}（允许 {allowed}，turbo={turbo or '无'}），"
              f"allow_high_steps=true 放行", flush=True)
    return pol


def _tool_result(text, is_error=False):
    return {"content": [{"type": "text", "text": str(text)}], "isError": bool(is_error)}


def _call_tool(name, args):
    try:
        if name == "validate_workflow":
            prompt = args.get("prompt")
            if not prompt:
                raise ValueError("prompt is required")
            _h3c = h3_prompt_check.check_h3_prompt_structure(prompt, strict=args.get("strict_h3_prompt", True) is not False)
            q = {}
            if args.get("instance"):
                q["instance"] = args["instance"]
            if args.get("task_kind"):
                q["task_kind"] = args["task_kind"]
            try:
                out = _serv("POST", "/api/validate-prompt" + (("?" + urllib.parse.urlencode(q)) if q else ""),
                            {"prompt": prompt, "instance": args.get("instance") or "", "task_kind": args.get("task_kind") or ""})
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace") or "{}"
                return _tool_result(body, True)
            if isinstance(out, dict):
                out["h3_prompt_check"] = _h3c
                if not _h3c["ok"]:
                    out["ok"] = False
                    _hd = ("H3 提示词结构预检未通过：\n- " + "\n- ".join(_h3c["errors"])
                           + "\n\n更正方式：\n" + "\n".join(_h3c["hints"]))
                    out["detail"] = ((out.get("detail") or "") + "\n" + _hd).strip()
                    out["h3_prompt_errors"] = _h3c["errors"]
                    out["h3_prompt_hints"] = _h3c["hints"]
            return _tool_result(json.dumps(out, ensure_ascii=False))
        if name == "submit_tts":
            text = str(args.get("text") or "").strip()
            if not text:
                raise ValueError("text is required")
            if len(text) > 1000:
                raise ValueError("text 超过 1000 字")
            engine = str(args.get("engine") or "qwen3").strip().lower()
            prefix = str(args.get("filename_prefix") or "audio/tts")
            _common_tts = {
                "duration_factor": float, "temperature": float, "top_p": float, "top_k": int,
                "num_beams": int, "repetition_penalty": float, "length_penalty": float,
                "max_mel_tokens": int, "max_tokens_per_sentence": int, "interval_silence_ms": int,
                "do_sample_mode": str, "text_normalization": bool,
            }
            wf = {}
            if engine in ("qwen3", "qwen3_voicedesign", "qwen3_clone"):
                # Qwen3-TTS-12Hz-1.7B-CustomVoice（r9000p/4060，中文口播/解说首选）
                speaker = str(args.get("voice") or "Serena")
                qwen_speakers = {"Vivian","Serena","Uncle_Fu","Dylan","Eric","Ryan","Aiden","Ono_Anna","Sohee"}
                if speaker not in qwen_speakers:
                    # 兼容旧 Kokoro 音色名（zf_001/zm_009...）→ 映射到 Qwen3 预设
                    speaker = "Serena"
                repo_map = {
                    "qwen3": "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
                    "qwen3_voicedesign": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
                    "qwen3_clone": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
                }
                loader = {"1": {"class_type": "Qwen3Loader", "inputs": {
                    "repo_id": str(args.get("repo_id") or repo_map[engine]),
                    "source": "HuggingFace", "precision": "bf16", "attention": "auto",
                    "local_model_path": str(args.get("local_model_path") or ""),
                }}}
                if engine == "qwen3_voicedesign":
                    if not str(args.get("instruct") or "").strip():
                        raise ValueError("qwen3_voicedesign 必须传 instruct（音色自然语言描述）")
                    gen = {"2": {"class_type": "Qwen3VoiceDesign", "inputs": {
                        "model": ["1", 0], "text": text,
                        "instruct": str(args.get("instruct")).strip(),
                        "language": str(args.get("language") or "Chinese"),
                        "seed": int(args.get("seed") if args.get("seed") is not None else 42),
                    }}}
                elif engine == "qwen3_clone":
                    ref = str(args.get("ref_audio") or args.get("reference_audio") or "").strip()
                    prompt = str(args.get("prompt") or "").strip()
                    if not ref and not prompt:
                        raise ValueError("qwen3_clone 必须传 ref_audio（ComfyUI input 文件名）或 prompt（QWEN3_PROMPT）")
                    gi = {"model": ["1", 0], "text": text,
                          "language": str(args.get("language") or "Chinese"),
                          "seed": int(args.get("seed") if args.get("seed") is not None else 42)}
                    if prompt: gi["prompt"] = prompt
                    else:
                        gi["ref_audio"] = ref
                        if args.get("ref_text"): gi["ref_text"] = str(args["ref_text"])
                        if args.get("ref_audio_max_seconds") is not None:
                            gi["ref_audio_max_seconds"] = float(args["ref_audio_max_seconds"])
                    gen = {"2": {"class_type": "Qwen3VoiceClone", "inputs": gi}}
                else:
                    gen = {"2": {"class_type": "Qwen3CustomVoice", "inputs": {
                        "model": ["1", 0], "text": text,
                        "language": str(args.get("language") or "Chinese"),
                        "speaker": speaker, "seed": int(args.get("seed") if args.get("seed") is not None else 42),
                        "instruct": str(args.get("instruct") or ""),
                    }}}
                wf = {**loader, **gen,
                      "3": {"class_type": "SaveAudio", "inputs": {"audio": ["2", 0], "filename_prefix": prefix}}}
            elif engine == "kokoro":
                wf = {
                    "1": {"class_type": "SpeechKokoroTTS", "inputs": {
                        "text": text, "voice": str(args.get("voice") or "zf_001"),
                        "speed": float(args.get("speed") or 1.0), "filename_prefix": prefix,
                    }},
                }
            elif engine.startswith("indextts25"):
                # 夏一可声线克隆配方（可复现参数，与队列流水号无关）：
                # 参考音频 xiayike_B.wav = B 站 BV1Cx411Y7Tf《炉石史册：古尔丹（上）》240~248s，
                # 80Hz 高通 + 8kHz 低通 + 1.5 倍增益，24kHz 单声道；F0 中位 233.0Hz，ZCR 0.083。
                # seed=121 且其余参数取默认时，输出 F0 233.0Hz、ZCR 0.091，与参考基频重合。
                voice = str(args.get("voice") or "xiayike").strip()
                default_ref = "xiayike_B.wav" if voice == "xiayike" else ""
                default_seed = 121 if voice == "xiayike" else 0
                ref_audio = str(args.get("reference_audio") or default_ref).strip()
                if not ref_audio:
                    raise ValueError("indextts25 需要 reference_audio（素材库文件名），或传 voice='xiayike' 使用内置夏一可声线")
                node_inputs = {
                    "text": text, "reference_audio": ["1", 0],
                    "lang": str(args.get("language") or "ZH"),
                    "duration_factor": float(args.get("duration_factor") if args.get("duration_factor") is not None else 1.0),
                    "seed": int(args.get("seed") if args.get("seed") is not None else default_seed),
                }
                for k, cast in _common_tts.items():
                    if args.get(k) is not None:
                        node_inputs[k] = cast(args[k])
                node_map = {
                    "indextts25": "IndexTTS25BaseNode",
                    "indextts25_emotion_text": "IndexTTS25EmotionTextNode",
                    "indextts25_emotion_vector": "IndexTTS25EmotionVectorNode",
                    "indextts25_emotion_audio": "IndexTTS25EmotionAudioNode",
                }
                if engine not in node_map:
                    raise ValueError(f"不支持的 TTS engine：{engine}")
                if engine == "indextts25_emotion_text":
                    node_inputs["emotion_description"] = str(args.get("emotion_description") or "")
                    if args.get("emotion_weight") is not None:
                        node_inputs["emotion_weight"] = float(args["emotion_weight"])
                elif engine == "indextts25_emotion_vector":
                    for k in ("Happy", "Angry", "Sad", "Fear", "Hate", "Low", "Surprise", "Neutral"):
                        if args.get(k) is not None:
                            node_inputs[k] = float(args[k])
                    if args.get("use_random") is not None:
                        node_inputs["use_random"] = bool(args["use_random"])
                elif engine == "indextts25_emotion_audio":
                    emo_ref = str(args.get("emo_ref_audio") or "").strip()
                    if not emo_ref:
                        raise ValueError("indextts25_emotion_audio 必须传 emo_ref_audio（情感参考音频）")
                    node_inputs["emo_ref_audio"] = emo_ref
                    if args.get("emotion_weight") is not None:
                        node_inputs["emotion_weight"] = float(args["emotion_weight"])
                wf = {
                    "1": {"class_type": "LoadAudio", "inputs": {"audio": ref_audio}},
                    "2": {"class_type": node_map[engine], "inputs": node_inputs},
                    "3": {"class_type": "SaveAudio", "inputs": {"audio": ["2", 0], "filename_prefix": prefix}},
                }
            else:
                raise ValueError(f"不支持的 TTS engine：{engine}（可选 qwen3/qwen3_voicedesign/qwen3_clone/kokoro/indextts25*/）")
            a = {"prompt": wf, "task_kind": "tts", "target_instance": "4060",
                 "title": str(args.get("title") or (f"TTS({engine}) " + text[:30])),
                 "conversation_id": args.get("conversation_id") or "",
                 "conversation_title": args.get("conversation_title") or "",
                 "task_id": args.get("task_id") or ""}
            return _call_tool("submit_task", a)
        if name == "submit_asr":
            audio = str(args.get("audio") or "").strip()
            audio_path = str(args.get("audio_path") or "").strip()
            if not audio and not audio_path:
                raise ValueError("audio 或 audio_path 至少传一个")
            wf = {}
            if audio:
                wf["1"] = {"class_type": "LoadAudio", "inputs": {"audio": audio}}
                audio_link = ["1", 0]
            else:
                audio_link = None
            asr_in = {
                "language": str(args.get("language") or "zh"),
                "use_itn": args.get("use_itn") is not False,
                "filename_prefix": str(args.get("filename_prefix") or "speech/asr"),
            }
            if audio_link:
                asr_in["audio"] = audio_link
            if audio_path:
                asr_in["audio_path"] = audio_path
            wf["2"] = {"class_type": "SpeechSenseVoiceASR", "inputs": asr_in}
            a = {"prompt": wf, "task_kind": "asr",
                 "title": str(args.get("title") or ("ASR " + (audio or os.path.basename(audio_path))[:30])),
                 "conversation_id": args.get("conversation_id") or "",
                 "conversation_title": args.get("conversation_title") or "",
                 "task_id": args.get("task_id") or ""}
            return _call_tool("submit_task", a)
        if name == "submit_task":
            prompt = args.get("prompt")
            if not prompt:
                raise ValueError("prompt is required")
            # 提交链路统一预检：H3 步数/LoRA 规则 + serv 的 object_info（模型/节点/连线类型）
            # 两类错误合并后一次返回，避免 agent 修完一个又撞下一个（挤牙膏）。
            all_problems = []
            _struct = {}          # 预检失败的结构化明细（错误文本之外一并返回）
            try:
                _check_h3_steps(prompt, bool(args.get("allow_high_steps")), bool(args.get("allow_no_turbo")))
            except ValueError as _he:
                all_problems.append(str(_he))
            _h3c = h3_prompt_check.check_h3_prompt_structure(
                prompt, strict=bool(args.get("validate")) if args.get("validate") is not None else True)
            if not _h3c["ok"]:
                all_problems.append("H3 提示词结构预检未通过：\n- " + "\n- ".join(_h3c["errors"]))
                _struct["h3_prompt_check"] = _h3c
            elif _h3c["warnings"]:
                _struct["h3_prompt_check"] = _h3c
                for _w in _h3c["warnings"]:
                    print("[job-mcp] H3 提示词警告: " + _w, flush=True)
            if args.get("validate") is not False:
                try:
                    _vq = {}
                    # submit_task 的入参叫 target_instance（不是 instance）—— 之前取错了，
                    # 预检永远按「未指定」去校验，看不到目标卡的问题
                    _tinst = str(args.get("target_instance") or args.get("instance") or "").strip()
                    if _tinst: _vq["instance"] = _tinst
                    if args.get("task_kind"): _vq["task_kind"] = args["task_kind"]
                    _vr = _serv("POST", "/api/validate-prompt" + (("?" + urllib.parse.urlencode(_vq)) if _vq else ""),
                                {"prompt": prompt, "instance": _tinst, "task_kind": args.get("task_kind") or ""})
                    if isinstance(_vr, dict) and not _vr.get("ok"):
                        _detail = _vr.get("detail") or ""
                        if not _detail:
                            _parts = []
                            for _e in (_vr.get("errors") or []): _parts.append(f"{_e.get('node')}:{_e.get('class_type')}.{_e.get('input')}={_e.get('value')}")
                            for _e in (_vr.get("missing_nodes") or []): _parts.append(f"缺节点 {_e.get('node')}:{_e.get('class_type')}")
                            for _e in (_vr.get("type_errors") or []): _parts.append(f"{_e.get('node')}.{_e.get('input')} 期望{_e.get('expected')} 收到{_e.get('received')}")
                            for _e in (_vr.get("slot_errors") or []): _parts.append(f"{_e.get('node')}.{_e.get('input')}={_e.get('value')} {_e.get('reason')}")
                            for _e in (_vr.get("no_output") or []): _parts.append(str(_e.get("reason") or "工作流没有输出节点"))
                            for _e in (_vr.get("missing_files") or []): _parts.append(f"缺少参考素材 {_e.get('name')}（未登记也未在素材库）")
                            for _e in (_vr.get("frame_errors") or []): _parts.append(str(_e.get("reason") or ""))
                            for _e in (_vr.get("missing_required") or []): _parts.append(str(_e.get("reason") or ""))
                            for _e in (_vr.get("api_nodes") or []): _parts.append(str(_e.get("reason") or ""))
                            for _e in (_vr.get("kind_errors") or []): _parts.append(str(_e.get("reason") or ""))
                            for _e in (_vr.get("bad_top_keys") or []): _parts.append(str(_e.get("reason") or ""))
                            _detail = "; ".join(_parts)
                        all_problems.append("工作流预检失败：" + _detail)
                        # 结构化一并带出 —— agent 不用从文本里抠，也能直接程序化处理
                        _struct.update({k: (_vr.get(k) or []) for k in
                                        ("errors", "missing_nodes", "type_errors", "slot_errors",
                                         "no_output", "missing_files", "frame_errors", "missing_required",
                                         "api_nodes", "kind_errors", "bad_top_keys")})
                except urllib.error.HTTPError as _ve:
                    try:
                        _vb = json.loads(_ve.read().decode("utf-8", "replace") or "{}")
                        all_problems.append("工作流预检失败：" + str(_vb.get("detail") or _vb.get("error") or _ve))
                        _struct.update({k: (_vb.get(k) or []) for k in
                                        ("errors", "missing_nodes", "type_errors", "slot_errors",
                                        "no_output", "missing_files", "frame_errors", "missing_required",
                                         "api_nodes", "kind_errors", "bad_top_keys")})
                    except Exception:
                        all_problems.append("工作流预检失败（HTTP " + str(_ve.code) + "）")
                except Exception as _ve:
                    all_problems.append("工作流预检异常：" + str(_ve))
            if all_problems:
                return _tool_result(json.dumps({"ok": False, "error": "提交前预检未通过（已按当前规约与 object_info 检测，未入队）：\n- " + "\n- ".join(all_problems),
                    **_struct,
                                                "hint": "请按以上问题与更正方式一次性修正工作流后重新 submit_task；"
                                                        "H3 提示词结构按官方六段式重写（详见 h3_prompt_check.hints）；"
                                                        "确需跳过预检传 validate=false（H3 步数/LoRA 规则仍生效，除非 allow_no_turbo/allow_high_steps）"}, ensure_ascii=False), True)
            conv = str(args.get("conversation_id") or "").strip()
            conv_title = str(args.get("conversation_title") or "").strip()
            if conv and not conv_title:
                conv_title = _resolve_conversation_title(conv)
            # 任务名称应说明内容；旧客户端 UUID/占位/缺失时从 prompt 内容提取可读名称（不拒绝，避免死结）
            title_raw = str(args.get("title") or "").strip()
            title_auto = _looks_like_placeholder_title(title_raw, conv_title)
            if title_auto:
                title = _derive_content_title(prompt, args.get("task_kind") or "")
            else:
                title = title_raw[:180]
            msg = str(args.get("message") or "")
            r = _serv("POST", "/api/queue-tasks", {
                "prompt": prompt,
                "target_worker": args.get("target_worker") or "",
                "target_instance": args.get("target_instance") or "",
                "task_kind": args.get("task_kind") or "",
                "title": title[:180],
                "title_auto": bool(title_auto),
                "validate": args.get("validate") if args.get("validate") is not None else True,
                "message": msg,
                "conversation_id": conv,
                "conversation_title": conv_title[:180],
                "conversation_host": _conversation_host(conv),
                "max_attempts": args.get("max_attempts") or 3,
                "source": "mcp",
                "task_id": args.get("task_id") or "",
            })
            if not conv and r.get("id"):
                try:
                    import conversation_map as _cm
                    needles = [msg[:24], msg[:60], str(args.get("target_instance") or "")[:0]]
                    root = os.path.dirname(os.path.dirname(HERE)) if os.path.basename(os.path.dirname(HERE)) == "releases" else HERE
                    conv, conv_host = _cm.discover_and_report(
                        "submit_task", needles,
                        os.path.join(root, "conversation_map.json"),
                        SERV.rstrip("/") + f"/api/queue-tasks/{int(r['id'])}/conversation",
                        int(r["id"]), extra={"message": msg[:60]})
                    if conv:
                        r["conversation_id"] = conv
                        r["conversation_host"] = conv_host
                        auto_title = _resolve_conversation_title(conv)
                        if auto_title or conv_host:
                            if auto_title:
                                r["conversation_title"] = auto_title
                            try:
                                _serv("POST", f"/api/queue-tasks/{int(r['id'])}/conversation",
                                      {"conversation_id": conv, "conversation_title": auto_title,
                                       "conversation_host": conv_host}, timeout=15)
                            except Exception:
                                pass
                        _no = str(r.get("number") or str(r.get("task_no") or 0).zfill(3)).lstrip("#")
                        print(f"[job-mcp] task #{_no} 自动关联对话 {conv}（{auto_title or '标题未解析'}）", flush=True)
                except Exception as exc:
                    print(f"[job-mcp] 自动发现提交对话失败: {exc}", flush=True)
            # 记进提交台账：cancel_task 时用它核对「这个任务是不是这个对话提交的」
            _ledger_append(r.get("id"), r.get("task_no"), conv, title)
            out = dict(r)
            out.pop("id", None)
            n = out.get("task_no")
            out["number"] = _pad3(n) if n not in (None, "") else ""
            out["label"] = ("#" + out["number"]) if out["number"] else ""
            return _tool_result(json.dumps(out, ensure_ascii=False))
        if name == "get_object_info":
            try:
                out = get_object_info_for_agent(args.get("worker"), args.get("instance"),
                                                args.get("class_type"), args.get("class_types"))
            except Exception as exc:
                return _tool_result(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), True)
            return _tool_result(json.dumps(out, ensure_ascii=False))
        if name == "search_capabilities":
            q = str(args.get("query") or "").strip().lower()
            if not q:
                return _tool_result("error: 需要 query 关键词", True)
            kind = str(args.get("kind") or "both").strip().lower()
            try:
                out = get_object_info_for_agent(args.get("worker"), args.get("instance"), None, None)
            except Exception as exc:
                return _tool_result(f"error: {exc}", True)
            items = out.get("items") or []
            # 按主机（worker）分组：4060/4070/5060ti 各自属于哪台主机、各自有什么，一目了然
            hosts = {}
            for it in items:
                wk = str(it.get("worker") or "?")
                oi = it.get("object_info") or {}
                hit_nodes = sorted([k for k in oi if q in k.lower()])
                models_by_value = {}
                if kind in ("models", "both"):
                    # 只收「模型类」输入口的枚举（unet_name/ckpt_name/lora_name/vae_name/clip_name…），
                    # 不收 LoadImage 的 image 枚举 —— 那是 input 目录里的媒体文件，不是模型。
                    MODEL_INPUT_NAMES = ("unet_name", "ckpt_name", "lora_name", "vae_name", "clip_name",
                                         "control_net_name", "style_model_name", "upscale_model_name",
                                         "gligen_name", "embedding", "model_name", "audio_name")
                    for ct, spec in oi.items():
                        inp = (spec or {}).get("input") or {}
                        for grp in ("required", "optional"):
                            for key, sp in (inp.get(grp) or {}).items():
                                if key not in MODEL_INPUT_NAMES:
                                    continue
                                if not (isinstance(sp, list) and sp and isinstance(sp[0], list)):
                                    continue
                                for v in sp[0]:
                                    if isinstance(v, str) and q in v.lower() and v not in models_by_value:
                                        models_by_value[v] = {"node": ct, "input": key, "value": v}
                h = hosts.setdefault(wk, {"worker": wk, "instances": []})
                inst_entry = {
                    "instance": it.get("instance"), "host": it.get("host"), "port": it.get("port"),
                    "gpu_model": it.get("gpu_model"), "vram_gb": it.get("vram_gb"),
                    "node_count": it.get("node_count"),
                }
                if kind in ("nodes", "both"):
                    inst_entry["nodes"] = hit_nodes[:80]
                    inst_entry["node_hits"] = len(hit_nodes)
                if kind in ("models", "both"):
                    inst_entry["models"] = sorted(models_by_value.values(), key=lambda x: x["value"])[:60]
                    inst_entry["model_hits"] = len(models_by_value)
                h["instances"].append(inst_entry)
            # 主机间差异：哪些只有某台有（agent 最需要知道的部分）
            all_nodes = {}     # node -> set(host)
            all_models = {}    # model -> set(host)
            for wk, h in hosts.items():
                for ie in h["instances"]:
                    for n in ie.get("nodes", []) or []:
                        all_nodes.setdefault(n, set()).add(wk)
                    for m in ie.get("models", []) or []:
                        all_models.setdefault(m["value"], set()).add(wk)
            diff = {"nodes_only_on_some_host": {}, "models_only_on_some_host": {}}
            for n, hs in all_nodes.items():
                if len(hs) < len(hosts):
                    diff["nodes_only_on_some_host"][n] = sorted(hs)
            for m, hs in all_models.items():
                if len(hs) < len(hosts):
                    diff["models_only_on_some_host"][m] = sorted(hs)
            host_list = []
            for wk, h in sorted(hosts.items()):
                h["instance_names"] = [ie.get("instance") for ie in h["instances"]]
                host_list.append(h)
            return _tool_result(json.dumps({
                "ok": True, "query": q, "kind": kind,
                "hosts": host_list,
                "host_count": len(host_list),
                "diff": diff,
                "hint": ("hosts 按主机分组，每台主机下列出它的实例与命中项；"
                         "diff 里是「只有部分主机才有」的节点/模型 —— 提交前请确认目标实例具备所需节点与模型。"
                         "要某节点的完整输入 schema，用 get_object_info(class_type=...)。"),
            }, ensure_ascii=False))
        if name == "get_object_info_history":
            try:
                serv_hist = _serv("GET", "/api/object-info/history?" + urllib.parse.urlencode({
                    "worker": args.get("worker") or "", "instance": args.get("instance") or "",
                    "limit": args.get("limit") or 50}), timeout=25)
            except Exception as exc:
                serv_hist = {"items": [], "error": str(exc)}
            local = list_object_info_history(args.get("worker"), args.get("instance"), args.get("limit") or 50)
            return _tool_result(json.dumps({
                "ok": True,
                "serv": serv_hist.get("items") or [],
                "mcp_local": local,
                "note": "serv 侧是权威历史（数据库）；mcp_local 是 MCP 收到的推送记录。"
                        "两者按 recorded_at 对齐。",
            }, ensure_ascii=False))
        if name == "get_rules":
            # 本地缓存（MCP 后台每 5 分钟同步）—— agent 不该每次都去 serv 拉全文
            rd = get_rules_cached()
            if not rd.get("content"):
                return _tool_result(json.dumps({"ok": False, "error": "规约尚未同步到本地，且暂时拉不到 serv 的规约"}), True)
            rd = dict(rd)
            rd["ok"] = True
            rd["cached"] = True
            return _tool_result(json.dumps(rd, ensure_ascii=False))
        if name == "list_tasks":
            inc = args.get("include_prompt") is True
            _q = {"limit": args.get("limit") or 20, "status": args.get("status") or ""}
            # serv 列表默认不带 prompt（工作流 JSON）——真正需要时显式要
            if inc:
                _q["include_prompt"] = "1"
            q = urllib.parse.urlencode(_q)
            data = _serv("GET", f"/api/queue-tasks?{q}")
            data["tasks"] = [_sanitize_queue_task(t, inc) for t in (data.get("tasks") or [])]
            if not inc:
                data["hint"] = ("默认不含 prompt（工作流 JSON）—— 单条 prompt 几十 KB，"
                                "列表实测可达 3.19MB。需要看工作流请传 include_prompt=true。")
            return _tool_result(json.dumps(data, ensure_ascii=False))
        if name == "get_task":
            no = _parse_task_no(args.get("task_no"))
            _inc_prompt = args.get("include_prompt") is True
            if no:
                path = f"/api/queue-tasks/by-no/{no}"
            elif args.get("id") not in (None, ""):
                path = f"/api/queue-tasks/{int(args.get('id'))}"
            else:
                raise ValueError("需要 task_no（队列三位编号，如 95 或 #095）")
            try:
                t = _serv("GET", path)
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace") or "{}"
                return _tool_result(body, True)
            return _tool_result(json.dumps(_sanitize_queue_task(t, _inc_prompt), ensure_ascii=False))
        if name == "get_task_status":
            # 原来有 get_task_eta（只查运行中 ETA）与 get_task_feedback（查执行明细）两个
            # 职责重叠的工具 → 合并成一个，按 status 参数区分：
            #   running（默认）查 ETA/进度，finished 查耗时明细，all 两类都查。
            want = str(args.get("status") or "").strip().lower()
            if want not in ("running", "finished", "all"):
                want = "running"

            raw = args.get("task_no")
            no = None
            if raw not in (None, ""):
                try:
                    no = _parse_task_no(raw)
                except Exception as exc:
                    return _tool_result(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), True)

            def _eta_of(task_no):
                q = {"task_no": task_no}
                for k in ("id", "worker", "instance", "prompt_id"):
                    if args.get(k) not in (None, ""):
                        q[k] = args.get(k)
                try:
                    return _serv("GET", "/api/task-eta?" + urllib.parse.urlencode(q))
                except Exception as exc:
                    return {"ok": False, "error": str(exc)}

            def _fb_of(task_no):
                try:
                    return _serv("GET", f"/api/queue-tasks/by-no/{task_no}/feedback")
                except Exception as exc:
                    return {"ok": False, "error": str(exc)}

            RUNNING = ("pending", "locked", "running", "produced")
            ENDED = ("verified", "failed", "error", "cancelled", "withdrawn", "deleted")

            # ---- 指定了单个任务 ----
            if no is not None:
                try:
                    t = _serv("GET", f"/api/queue-tasks/by-no/{no}")
                except urllib.error.HTTPError as exc:
                    body = exc.read().decode("utf-8", "replace") or "{}"
                    return _tool_result(body, True)
                st = str((t.get("status") or "")).lower()
                is_running = st in RUNNING
                out = {"ok": True, "task": _sanitize_queue_task(t, args.get("include_prompt") is True), "status": st,
                       "state": "running" if is_running else "finished"}
                # 按请求的状态给内容：running 给 ETA，finished 给耗时明细，all 都给
                if want in ("running", "all") and is_running:
                    out["eta"] = _eta_of(no)
                if want in ("finished", "all") or (want == "running" and not is_running):
                    fb = _fb_of(no)
                    if fb.get("ok"):
                        out["feedback"] = fb.get("feedback")
                        out["timings"] = fb.get("timings")
                        out["wake"] = fb.get("wake")
                    else:
                        out["feedback_error"] = fb.get("error")
                if is_running and want == "finished":
                    out["hint"] = "该任务还在运行中，finished 明细要等它结束；想看进度用 status=running。"
                return _tool_result(json.dumps(out, ensure_ascii=False))

            # ---- 没指定任务：按状态查一批 ----
            if want == "running":
                try:
                    out = _serv("GET", "/api/task-eta")
                except urllib.error.HTTPError as exc:
                    body = exc.read().decode("utf-8", "replace") or "{}"
                    return _tool_result(body, True)
                return _tool_result(json.dumps(out, ensure_ascii=False))
            # finished / all 且没指定任务号 → 列最近已结束的任务（带反馈）
            try:
                lst = _serv("GET", "/api/queue-tasks?limit=20&status=verified")
            except Exception:
                lst = {"tasks": []}
            items = []
            for t in (lst.get("tasks") or [])[:20]:
                if want == "finished" and str(t.get("status") or "") not in ENDED:
                    continue
                fb = _fb_of(t.get("task_no"))
                items.append({
                    "task": _sanitize_queue_task(t),
                    "feedback": fb.get("feedback") if fb.get("ok") else None,
                    "timings": fb.get("timings") if fb.get("ok") else None,
                })
            out = {"ok": True, "count": len(items), "items": items,
                   "hint": "未指定 task_no 时返回最近任务；要精确查某个任务请传 task_no。"}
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
                # 容器会话内的路径自动映射到宿主挂载目录（dsh-docker / dsh-news-studio 等）。
                # 挂载关系：/home/fireabyss -> <root>/fireabyss，/dsh-home -> <root>/dsh-home，
                # /workspace -> <root>/workspace；先按 web_wake 的容器列表逐个尝试，避免「文件不存在」。
                real = src
                if not os.path.isfile(real) and src.startswith('/'):
                    try:
                        import web_wake
                        roots = ['/var/docker-files/' + n for n in web_wake.CONTAINER_NAMES]
                    except Exception:
                        roots = ['/var/docker-files/dsh-docker', '/var/docker-files/dsh-news-studio']
                    for root in roots:
                        for cprefix, hprefix in (('/home/fireabyss/', 'fireabyss'),
                                                 ('/dsh-home/', 'dsh-home'),
                                                 ('/workspace/', 'workspace')):
                            if src.startswith(cprefix):
                                mapped = os.path.join(root, hprefix, src[len(cprefix):])
                                if os.path.isfile(mapped):
                                    real = mapped
                                    break
                        if real != src:
                            break
                if not os.path.isfile(real):
                    raise ValueError(f"文件不存在：{src}")
                with open(real, "rb") as fh:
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
            # 受限取消：只能取消「本对话提交」的任务。
            # 两道校验：
            #   ① 台账 —— 这个任务必须是本 MCP 实例经 submit_task 提交的，且台账里的提交对话 = 本次传入的对话
            #   ② serv —— cancel-scoped 端点再核一次任务归属对话（防绕过 MCP 直调 serv）
            conv = str(args.get("conversation_id") or "").strip()
            if not conv:
                return _tool_result("error: cancel_task 必须传 conversation_id（提交该任务时用的对话 id）；"
                                    "取消受归属校验保护，没带对话 id 一律拒绝", True)
            task_no = str(args.get("task_no") or "").strip().lstrip("#")
            task_id = args.get("id")
            try:
                if task_no:
                    t = _serv("GET", "/api/queue-tasks/by-no/" + urllib.parse.quote(task_no))
                elif task_id:
                    t = _serv("GET", "/api/queue-tasks/" + str(int(task_id)))
                else:
                    return _tool_result("error: 请给 task_no（或 id）与 conversation_id", True)
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace") or "{}"
                return _tool_result("error: 查任务失败：" + body, True)
            if not t or not t.get("id"):
                return _tool_result("error: 任务不存在：" + str(task_no or task_id), True)
            owner = str(t.get("conversation_id") or "")
            if not owner:
                return _tool_result("error: 任务 " + str(t.get("number") or task_no) +
                                    " 没有归属对话记录，不允许通过 MCP 取消；请让用户在 队列 页面手动取消", True)
            if owner != conv:
                return _tool_result("error: 只能取消本对话提交的任务（任务归属对话不一致）。"
                                    "任务 " + str(t.get("number") or task_no) + " 属于别的对话", True)
            rec = _ledger_find(t.get("id"))
            if not rec:
                return _tool_result("error: 任务 " + str(t.get("number") or task_no) +
                                    " 不是本对话通过 submit_task 提交的（提交台账里没有它），不允许取消", True)
            if str(rec.get("conversation_id") or "") != conv:
                return _tool_result("error: 提交台账显示该任务属于别的对话，取消被拒绝", True)
            try:
                r = _serv("POST", "/api/queue-tasks/" + str(int(t.get("id"))) + "/cancel-scoped",
                          {"conversation_id": conv, "reason": str(args.get("reason") or "")[:200]})
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace") or "{}"
                return _tool_result("error: 取消被拒：" + body, True)
            return _tool_result(json.dumps({
                "ok": True, "task_no": t.get("task_no"), "number": t.get("number"),
                "title": t.get("title"), "status": r.get("status"),
                "cancel_command": r.get("cancel_command"),
            }, ensure_ascii=False))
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
    try:
        import web_wake
        threading.Thread(target=web_wake.repair_loop, daemon=True, name="web-wake-repair").start()
        print("[job-mcp] 13080 token 自动修复守护已启动", flush=True)
    except Exception as exc:
        print(f"[job-mcp] 13080 自动修复守护启动失败: {exc}", flush=True)
    host = os.environ.get("CF_BRIDGE_HOST", "0.0.0.0")
    print(f"[job-mcp] v{_version()} listening {host}:{PORT} (MCP /mcp) project={PROJECT_DIR} serv={serv}", flush=True)
    ThreadingHTTPServer((host, PORT), Handler).serve_forever()
