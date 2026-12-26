"""worker 领任务模式：serv 任务队列 → 提交本机 ComfyUI → 上传产物 → 回报结果。

主循环调 claim_and_submit(serv, worker_name, trackers)：
  · 每个 ComfyUI 实例在「本地没有队列任务 + ComfyUI 空闲（无 current/queue）」
    时向 serv POST /api/worker/queue-claim {worker, instance}
  · 领到任务 → POST http://127.0.0.1:{port}/prompt {prompt, client_id} → comfy_prompt_id
    → 回报 /api/worker/queue-progress {task_id, comfy_prompt_id}
monitor 的 on_task_done(record) 调 on_comfy_done(record, serv)：
  · 按 comfy prompt_id 找到队列任务 → ComfyUI /view 下载每个产物 → PUT 上传 serv
    /api/queue-tasks/{id}/artifact → POST /api/queue-tasks/{id}/result {ok, error, comfy_prompt_id}
"""
import os
import re
import json
import threading
import time
import urllib.parse
import urllib.error
import urllib.request

import comfy_restart
import gpu_busy  # noqa: E402  （Blender 渲染进程占卡检测）
import inputfiles

_ACTIVE = {}       # instance → {task_id, comfy_prompt_id, port, worker}
_ACTIVE_AT = {}    # instance → 设置 _ACTIVE 的时刻（残留自愈用）
_PROMPT_MAP = {}
_INTERRUPT_AT = {}   # prompt_id → 上次发中断的时间（给重复中断加退避）   # comfy_prompt_id → {task_id, port, instance, worker}
_CLAIMING = set()
_SKIP_REASON = {}      # inst -> 最近一次「为什么不派活」的原因（看板/日志用）
_LOCK = threading.Lock()
# 重启恢复：comfy_prompt_id → 队列任务的 claimed_at（毫秒）。
# worker 重启时 task_start 若从 0 重来，ETA 的「全过程平均步速」会严重偏小；
# 用 serv 的 claimed_at 当真实起点（与看板「已运行」同一口径）。
_RECOVER_STARTS = {}


def start_for_prompt(comfy_prompt_id):
    """取 serv 队列任务记录的 claimed_at（毫秒）；没有返回 0。"""
    return int(_RECOVER_STARTS.get(str(comfy_prompt_id or "")) or 0)


def _http(serv, path, payload=None, timeout=15):
    url = serv.rstrip("/") + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"} if data else {},
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        return json.loads(body.decode("utf-8", "replace") or "{}") if body else {}


def _tracker_busy(tracker):
    if tracker is None:
        return False
    try:
        if getattr(tracker, "current", None):
            return True
        if getattr(tracker, "queue_running", None):
            return True
        if getattr(tracker, "queue_pending", None):
            return True
    except Exception:
        pass
    return False


_MODEL_EXTS = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".onnx", ".sft")
_LAST_MODELS = {}   # inst -> 上一任务所用模型文件名集合（用于判断下一任务能否复用显存里的模型）

def _last_models_path(inst):
    base = os.environ.get("CF_DATA_DIR") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
    # 发布布局：releases/<ver>/task_queue.py → 上一级不是 data；优先用固定路径
    cand = [
        base,
        os.path.join(os.path.expanduser("~"), "comfyfleet-worker", "data"),
        os.path.dirname(os.path.abspath(__file__)),
    ]
    for b in cand:
        try:
            os.makedirs(b, exist_ok=True)
            return os.path.join(b, f"last-models-{inst}.json")
        except Exception:
            continue
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), f"last-models-{inst}.json")


def _load_last_models(inst):
    if inst in _LAST_MODELS:
        return set(_LAST_MODELS[inst])
    try:
        with open(_last_models_path(inst), "r", encoding="utf-8") as fh:
            d = json.load(fh)
        models = set(str(x) for x in (d.get("models") or []))
        if models:
            _LAST_MODELS[inst] = models
            return models
    except Exception:
        pass
    return set()


def _save_last_models(inst, models):
    _LAST_MODELS[inst] = set(models or ())
    try:
        path = _last_models_path(inst)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"models": sorted(models or ()), "at": int(time.time() * 1000)}, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def _model_signature(prompt):
    """从工作流 prompt 提取用到的模型文件名集合（UNET/CLIP/VAE/LoRA/ControlNet/ModelPatch 等）。"""
    out = set()

    def walk(v):
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)
        elif isinstance(v, str):
            t = v.strip().lower()
            if t and any(t.endswith(e) for e in _MODEL_EXTS):
                out.add(t.replace("\\", "/").split("/")[-1])

    walk(prompt or {})
    return out




def _free_vram(port, timeout=8):
    """分配任务前清一下该显卡的显存占用：让 ComfyUI 卸载模型并释放显存缓存（/free）。"""
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/free",
            data=json.dumps({"unload_models": True, "free_memory": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
        return True
    except Exception:
        return False




def _submit_prompt(port, prompt, worker_name, client_id=None, timeout=40):
    # ⚠ client_id 必须与 tracker 的 WebSocket client_id 一致
    # （ComfyUI 只把 progress/execution 事件推给提交任务的 client_id；不一致 tracker 收不到事件）
    cid = client_id or f"comfyfleet-worker-{worker_name}"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/prompt",
        data=json.dumps({"prompt": prompt, "client_id": cid}).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")[:1200]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {exc.code}: {body}") from exc


def _claim_thread(serv, worker_name, inst, cfg, tracker, gpu_info=None):
    task_id = None
    gpu_info = gpu_info or {}
    try:
        # 推送式：上报「本实例显卡闲置 + 显卡型号/显存规格」→ 服务端匹配并锁定任务后下发
        data = _http(serv, "/api/worker/idle-report", {
            "worker": worker_name, "instance": inst,
            "cuda": cfg.get("cuda"), "port": int(cfg.get("port") or 8188),
            "gpu_model": gpu_info.get("gpu_model") or "",
            "vram_gb": gpu_info.get("vram_gb") or 0,
        }, timeout=15)
        task = data.get("task")
        if task:
            gm = gpu_info.get("gpu_model") or "?"
            vg = gpu_info.get("vram_gb") or "?"
            no = str(task.get("number") or str(task.get("task_no") or "0").zfill(3))
            print(f"[dispatch] {inst} 上报闲置（{gm} {vg}G）→ 服务端派发任务 #{no}"
                  f"（{str(task.get('title') or '')[:40]}）", flush=True)
        if not task:
            return
        task_id = task.get("id")
        task_no_label = '#' + str(task.get("number") or str(task.get("task_no") or "0").zfill(3)).lstrip('#')
        # 参考素材附件：serv 在 claim 响应里给出该任务引用的素材清单，
        # 这里在下发 ComfyUI 之前把缺的拉取到本机 input 目录并校验 md5。
        atts = task.get("attachments") or []
        if atts:
            names = ", ".join(str(a.get("name") or "") for a in atts)
            print(f"[dispatch] {inst} 任务 {task_no_label} 需要参考素材 {len(atts)} 个：{names}", flush=True)
        for a in atts:
            nm = str(a.get("name") or "")
            ok_dl, msg_dl = inputfiles.download_attachment(
                serv, nm, a.get("md5") or "", a.get("bytes") or 0, inst)
            if not ok_dl:
                print(f"[dispatch] 参考素材 {nm} 拉取失败：{msg_dl}", flush=True)
                _http(serv, f"/api/queue-tasks/{task_id}/result",
                      {"ok": False, "error": f"拉取参考素材失败（{nm}）：{msg_dl}"})
                return
            print(f"[dispatch] 参考素材 {nm}：{msg_dl}", flush=True)
        port = int(cfg.get("port") or 8188)
        # 拉到下一个任务后先判断显卡里驻留的模型能否复用：
        #   · 与上一任务模型集合完全一致 → 不清理显存，直接提交（省掉模型重复加载时间）
        #   · 不同 / 首次未知 → 先 /free 卸载模型并释放显存缓存，再提交
        new_models = _model_signature(task.get("prompt"))
        # 显卡里驻留的模型 = 上一任务加载的模型集合（任务都由本 worker 提交；且任务完成时不再自动 /free，
        # 模型缓存会留在显存/内存里）。记录落盘，worker 重启也能恢复。
        # ComfyUI 没有「已加载模型」API（/api/models 只是模型目录）；/internal/logs/raw 也不是权威——
        # 实测 /free 后日志里仍会混着旧模型路径，所以不用它做判断。
        resident_models = _load_last_models(inst)
        same_models = bool(resident_models) and bool(new_models) and resident_models == new_models
        try:
            cid = getattr(tracker, "client_id", None) or f"comfyfleet-worker-{inst}"
            if same_models:
                print(f"[dispatch] {inst} 与上一任务模型完全一致（{len(new_models)} 个）→ 保留显存，跳过 /free", flush=True)
                print(f"[dispatch] {inst} 缓存模型: {', '.join(sorted(resident_models))}", flush=True)
            else:
                rd = f"{len(resident_models)} 个" if resident_models else "未知"
                print(f"[dispatch] {inst} 与上一任务模型不同（上次 {rd} / 本次 {len(new_models)} 个）→ 先 /free 清理显存再提交", flush=True)
                _free_vram(port)
            resp = _submit_prompt(port, task.get("prompt"), worker_name, client_id=cid)
        except Exception as exc:
            _http(serv, f"/api/queue-tasks/{task_id}/result", {"ok": False, "error": f"提交 ComfyUI 失败: {exc}"})
            return
        prompt_id = str(resp.get("prompt_id") or "")
        if not prompt_id or resp.get("node_errors"):
            err = json.dumps(resp.get("node_errors") or resp, ensure_ascii=False)[:500]
            _http(serv, f"/api/queue-tasks/{task_id}/result", {"ok": False, "error": f"提交 ComfyUI 被拒: {err}"})
            return
        if new_models:
            _save_last_models(inst, new_models)
        info = {"task_id": task_id, "comfy_prompt_id": prompt_id, "port": port,
                "worker": worker_name, "instance": inst}
        with _LOCK:
            _ACTIVE[inst] = info
            _ACTIVE_AT[inst] = time.time()
            _PROMPT_MAP[prompt_id] = info
        _http(serv, "/api/worker/queue-progress",
              {"task_id": task_id, "comfy_prompt_id": prompt_id,
               "message": f"已提交 ComfyUI（prompt_id {prompt_id[:8]}）"})
    except Exception as exc:
        print(f"[dispatch] {inst} 上报/提交异常: {exc}", flush=True)
    finally:
        with _LOCK:
            _CLAIMING.discard(inst)


def _heal_stale_active(inst, tracker, serv, max_age=180):
    """残留自愈：ComfyUI 实际空闲，但 worker 内存里还挂着这个实例的活跃任务记录。

    成因：执行失败/异常路径没清 _ACTIVE，导致 claim_and_submit 永远跳过该实例。
    判据：tracker 报告该实例完全空闲（无 current / queue_running / queue_pending）
    且 _ACTIVE 已存在超过 max_age 秒 → 判定为残留 → 清掉并把任务退回重排。
    """
    now = time.time()
    at = _ACTIVE_AT.get(inst)
    if not at or (now - at) < max_age:
        return False
    with _LOCK:
        info = _ACTIVE.get(inst) or {}
        if not info:
            _ACTIVE.pop(inst, None)
            _ACTIVE_AT.pop(inst, None)
            return False
        _ACTIVE.pop(inst, None)
        _ACTIVE_AT.pop(inst, None)
        pid = str(info.get("comfy_prompt_id") or "")
        if pid:
            _PROMPT_MAP.pop(pid, None)
    print(f"[task_queue] {inst} 残留自愈：ComfyUI 已空闲但本地仍挂着任务 "
          f"#{info.get('task_id')}（{pid[:8]}），清理并退回重排", flush=True)
    task_id = info.get("task_id")
    if task_id and serv:
        try:
            _http(serv, f"/api/queue-tasks/{task_id}/result",
                  {"ok": False, "error": "worker 残留自愈：实例已空闲但本地活跃记录未释放，任务退回重排",
                   "comfy_prompt_id": pid})
        except Exception:
            pass
    return True


def claim_and_submit(serv, worker_name, trackers, gpu_info_by_inst=None):
    # 只监控/管理本机 ComfyUI、不接收任务时设 CF_NO_CLAIM=1（新机显存不足先用它）
    if os.environ.get("CF_NO_CLAIM") == "1":
        return
    """主循环每轮调用（非阻塞）：本机某实例空闲 → 上报闲置显卡（型号/显存）→ 服务端匹配后下发任务。
    推送式调度：worker 不再主动 claim/挑任务，服务端锁好任务再给它。"""
    if not serv:
        return
    gpu_map = gpu_info_by_inst or {}
    tr_by_name = {getattr(t, "name", ""): t for t in (trackers or [])}
    for inst, cfg in (comfy_restart._instances() or {}).items():
        if not isinstance(cfg, dict):
            continue
        tracker = tr_by_name.get(inst)
        # 残留自愈：实例真空闲但本地还挂着记录 → 清掉（否则该实例永远被跳过）
        if not _tracker_busy(tracker):
            _heal_stale_active(inst, tracker, serv)
        with _LOCK:
            if inst in _ACTIVE or inst in _CLAIMING:
                continue
        if _tracker_busy(tracker):
            continue
        # ⚠ ComfyUI 队列空 ≠ 显卡空闲：同一张卡上可能有 Blender 在渲染。
        # 这种情况**不上报闲置**（serv 收到闲置就会派活过来，两个渲染抢显存，
        # 8G 的 4060 尤其容易直接 OOM/假死）。
        try:
            _busy = gpu_busy.instance_busy(inst, tracker)
        except Exception:
            _busy = {"busy": False}
        if _busy.get("busy"):
            with _LOCK:
                _SKIP_REASON[inst] = ("Blender 渲染占用（GPU%s，利用率 %s%%）"
                                      % (_busy.get("gpu_index"), _busy.get("util_pct")))
            continue
        with _LOCK:
            _SKIP_REASON.pop(inst, None)
        if comfy_restart.is_restarting(inst) or comfy_restart.is_restarting(inst):
            continue
        port = int(cfg.get("port") or 8188)
        if not comfy_restart._port_open(port):
            continue
        with _LOCK:
            if inst in _ACTIVE or inst in _CLAIMING:
                continue
            _CLAIMING.add(inst)
        threading.Thread(target=_claim_thread, daemon=True,
                         args=(serv, worker_name, inst, cfg, tracker, gpu_map.get(inst) or {})).start()


def _error_text(status):
    for ev in (status or {}).get("messages") or []:
        if isinstance(ev, list) and len(ev) >= 2 and ev[0] == "execution_error":
            info = ev[1] or {}
            node = str(info.get("node_type") or info.get("node_id") or "")
            msg = str(info.get("exception_message") or "")
            return f"{node}：{msg}"[:500]
    return ""


def _log_error_tail(port, pid=""):
    """history 里没有 execution_error 时（ComfyUI 崩溃/OOM/进程被杀），
    从 /internal/logs/raw 尾部抓真实错误行，避免只上报「ComfyUI 任务失败」。
    """
    if not port:
        return ""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/internal/logs/raw", timeout=6) as r:
            data = json.loads(r.read().decode("utf-8", "replace") or "{}")
        entries = data.get("entries") or []
        keys = ("error", "traceback", "out of memory", "oom", "cuda", "exception", "killed", "failed")
        hits = []
        for e in entries[-120:]:
            m = str(e.get("m") or "").replace("\r", " ").strip()
            if not m or len(m) > 300:
                continue
            low = m.lower()
            if any(k in low for k in keys):
                clean = re.sub(r"\x1b\[[0-9;]*m", "", m).strip()
                if clean and clean not in hits:
                    hits.append(clean)
        if hits:
            return "；".join(hits[-6:])[:480]
    except Exception:
        pass
    return ""


def on_instance_down(inst, serv, reason="ComfyUI 服务异常/重启，任务退回重排"):
    """ComfyUI 实例端口掉了 / 重启了：把该实例正在跑的队列任务上报失败 → serv 自动退回 pending 重试。"""
    with _LOCK:
        info = _ACTIVE.pop(inst, None)
        if info:
            _PROMPT_MAP.pop(str(info.get("comfy_prompt_id") or ""), None)
    if not info or not serv:
        return
    try:
        _http(serv, f"/api/queue-tasks/{info.get('task_id')}/result",
              {"ok": False, "error": reason, "comfy_prompt_id": info.get("comfy_prompt_id") or ""})
    except Exception:
        pass


def _wait_prompt_gone(port, pid, timeout=20):
    """确认 prompt 已经不在 ComfyUI 的 running/pending 队列里。返回是否已消失。"""
    if not port or not pid:
        return True
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/queue", timeout=6) as r:
                q = json.loads(r.read().decode("utf-8", "replace") or "{}")
        except Exception:
            time.sleep(1.0)
            continue
        # ComfyUI /queue 每项格式：[number, prompt_id, prompt, outputs, extra]
        # prompt_id 在 x[1]（x[2] 是 workflow 对象，没有 prompt_id 字段）
        ids = []
        for x in (q.get("queue_running") or []) + (q.get("queue_pending") or []):
            try:
                ids.append(str(x[1] or ""))
            except Exception:
                pass
        if pid not in ids:
            return True
        time.sleep(1.0)
    return False


def poll_cancel_commands(serv, worker_name):
    """轮询 serv 的取消指令：到 ComfyUI 现场删排队 / 中断正在跑的 prompt，清本地映射后回报。"""
    if not serv:
        return
    try:
        data = _http(serv, "/api/worker/cancel-commands?worker=" + urllib.parse.quote(worker_name), timeout=10)
    except Exception:
        return
    cmds = data.get("commands") or []
    if not cmds:
        return
    insts = comfy_restart._instances() or {}
    for cmd in cmds:
        cid = cmd.get("id")
        inst = str(cmd.get("instance") or "")
        pid = str(cmd.get("comfy_prompt_id") or "")
        tid = int(cmd.get("task_id") or 0)
        port = int((insts.get(inst) or {}).get("port") or 0)
        ok = True
        msg = ""
        try:
            if port and pid:
                try:
                    req = urllib.request.Request(f"http://127.0.0.1:{port}/queue",
                        data=json.dumps({"delete": [pid]}).encode("utf-8"),
                        headers={"Content-Type": "application/json"}, method="POST")
                    with urllib.request.urlopen(req, timeout=8) as r:
                        r.read()
                except Exception as exc:
                    msg += f"delete: {exc}; "
                try:
                    req = urllib.request.Request(f"http://127.0.0.1:{port}/interrupt",
                        data=json.dumps({"prompt_id": pid}).encode("utf-8"),
                        headers={"Content-Type": "application/json"}, method="POST")
                    with urllib.request.urlopen(req, timeout=8) as r:
                        r.read()
                except Exception as exc:
                    msg += f"interrupt: {exc}; "
                # ⚠ 发出 interrupt/delete 只是「请求了」，不等于 ComfyUI 真停了。
                #   ComfyUI 对卡在初始化阶段的 prompt 收不到中断信号（实测收不到），
                #   只看 HTTP 没报错就回报 done 会让前端误报「撤回成功」，
                #   而任务其实还在占着显卡。
                #   所以这里轮询队列确认 prompt 真的消失了才回报 done。
                gone = _wait_prompt_gone(port, pid, timeout=20)
                if not gone:
                    ok = False
                    msg += (f"prompt {pid[:8]} 发出中断后仍在 ComfyUI 队列里"
                            f"（可能卡在初始化阶段收不到中断信号）; ")
            with _LOCK:
                info = _ACTIVE.get(inst) or {}
                if (tid and info.get("task_id") == tid) or (pid and info.get("comfy_prompt_id") == pid):
                    _ACTIVE.pop(inst, None)
                if pid:
                    _PROMPT_MAP.pop(pid, None)
        except Exception as exc:
            ok = False
            msg = str(exc)
        try:
            _http(serv, "/api/worker/cancel-commands/status",
                  {"id": cid, "status": "done" if ok else "failed", "message": msg[:300]}, timeout=10)
        except Exception:
            pass


def scan_gpu_queues(serv, worker_name):
    """每轮检查各显卡 ComfyUI 的排队（pending）任务，与 serv 对账：
    serv 不认识的（绕过队列直提的）→ 直接删除；serv 里有但已撤回/取消/失败/错误/删除的 → 删除；其余保留。"""
    if not serv:
        return
    insts = comfy_restart._instances() or {}
    for inst, cfg in insts.items():
        if not isinstance(cfg, dict) or comfy_restart.is_restarting(inst):
            continue
        port = int(cfg.get("port") or 8188)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/queue", timeout=5) as r:
                q = json.loads(r.read().decode("utf-8", "replace") or "{}")
        except Exception:
            continue
        pend = []
        for it in (q.get("queue_pending") or []):
            if isinstance(it, list) and len(it) >= 2:
                pend.append(str(it[1]))
            elif isinstance(it, dict) and it.get("prompt_id"):
                pend.append(str(it["prompt_id"]))
        # ⚠ 不能「没 pending 就跳过」：没有 pending 时也要处理 queue_running（自动接管/中断已撤回）
        if not pend and not (q.get("queue_running") or []):
            continue
        known = {}
        if pend:
            try:
                url = serv.rstrip("/") + "/api/worker/queue-known?ids=" + urllib.parse.quote(",".join(pend))
                with urllib.request.urlopen(url, timeout=8) as r:
                    known = (json.loads(r.read().decode("utf-8", "replace") or "{}") or {}).get("known") or {}
            except Exception:
                known = {}
        for pid in (pend or []):
            info = known.get(pid)
            if info is None or info.get("status") in ("withdrawn", "cancelled", "failed", "error", "deleted"):
                try:
                    req = urllib.request.Request(f"http://127.0.0.1:{port}/queue",
                        data=json.dumps({"delete": [pid]}).encode("utf-8"),
                        headers={"Content-Type": "application/json"}, method="POST")
                    with urllib.request.urlopen(req, timeout=8) as r:
                        r.read()
                    print(f"[task_queue] {inst} 删除排队任务 {pid[:8]}（serv {'未登记（直提）' if info is None else info.get('status')}）", flush=True)
                except Exception:
                    pass
        # 正在跑的（queue_running）：serv 没登记的直提任务 → 自动接管成队列任务（running）；已撤回的 → 现场中断
        run_items = []
        for it in (q.get("queue_running") or []):
            if isinstance(it, list) and len(it) >= 2:
                run_items.append((str(it[1]), it[2] if len(it) > 2 else None))
            elif isinstance(it, dict) and it.get("prompt_id"):
                run_items.append((str(it["prompt_id"]), it.get("prompt")))
        if run_items:
            try:
                # 完整 UUID + worker/instance 三元组核对，禁止截断匹配
                q = urllib.parse.urlencode({"ids": ",".join(p for p, _ in run_items),
                                            "worker": worker_name, "instance": inst})
                url = serv.rstrip("/") + "/api/worker/queue-known?" + q
                with urllib.request.urlopen(url, timeout=8) as r:
                    known_r = (json.loads(r.read().decode("utf-8", "replace") or "{}") or {}).get("known") or {}
            except Exception:
                known_r = {}
            for pid, prompt in run_items:
                info = known_r.get(pid)
                if info is None:
                    # 竞态：ComfyUI 在「读 /queue」和「POST /adopt」之间执行完了，
                    # 此时 /queue 里还看得到它，但 history 已有 success → 先补回报产物，
                    # 否则这个被接管的任务会永远挂着 running（实测 #574/#575 ASR 任务）。
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/history/{pid}", timeout=6) as r:
                            h = json.loads(r.read().decode("utf-8", "replace") or "{}")
                        entry = h.get(pid)
                        if isinstance(entry, dict) and entry.get("status", {}).get("status_str") == "success":
                            on_comfy_done({"prompt_id": pid, "comfy_history": entry}, serv)
                            continue
                    except Exception:
                        pass
                # 接管前二次核对：完整 UUID 在 serv 已有登记就绝不重复建单（消除 queue-known→adopt 竞态）
                if info is None and isinstance(prompt, dict):
                    try:
                        _q = urllib.parse.urlencode({"ids": pid, "worker": worker_name, "instance": inst})
                        with urllib.request.urlopen(serv.rstrip("/") + "/api/worker/queue-known?" + _q, timeout=8) as _r:
                            _again = (json.loads(_r.read().decode("utf-8", "replace") or "{}") or {}).get("known") or {}
                        if _again.get(pid):
                            info = _again[pid]
                            print(f"[task_queue] {inst} 跳过重复接管 {pid[:8]}（serv 已有 #{info.get('task_id')}）", flush=True)
                    except Exception:
                        pass
                if info is None and isinstance(prompt, dict):
                    title = ""
                    try:
                        for n in prompt.values():
                            fp = ((n or {}).get("inputs") or {}).get("filename_prefix")
                            if isinstance(fp, str) and fp.strip():
                                title = fp.strip().split("/")[-1][:150]; break
                    except Exception:
                        pass
                    try:
                        req = urllib.request.Request(serv.rstrip("/") + "/api/queue-tasks/adopt",
                            data=json.dumps({"worker": worker_name, "instance": inst, "comfy_prompt_id": pid,
                                             "prompt": prompt, "title": title or "运行中任务（自动接管）",
                                             "message": "自动接管运行中直提任务"}).encode("utf-8"),
                            headers={"Content-Type": "application/json"}, method="POST")
                        with urllib.request.urlopen(req, timeout=15) as r:
                            res = json.loads(r.read().decode("utf-8", "replace") or "{}")
                        print(f"[task_queue] {inst} 自动接管运行中任务 {pid[:8]} → 队列任务 #{res.get('id')}", flush=True)
                    except Exception:
                        pass
                elif info and info.get("status") in ("withdrawn", "cancelled", "failed", "error", "deleted"):
                    # ⚠ 中断要退避：ComfyUI 对「卡在初始化阶段」的 prompt 收不到中断信号，
                    # 每轮都发会把事件循环刷爆（实测一个 prompt 收到几十条 Interrupting 日志），
                    # 反而拖住执行线程。同一 prompt 最多每 60 秒发一次。
                    now = time.time()
                    last = _INTERRUPT_AT.get(pid, 0)
                    if now - last < 60:
                        continue
                    _INTERRUPT_AT[pid] = now
                    try:
                        req = urllib.request.Request(f"http://127.0.0.1:{port}/interrupt",
                            data=json.dumps({"prompt_id": pid}).encode("utf-8"),
                            headers={"Content-Type": "application/json"}, method="POST")
                        with urllib.request.urlopen(req, timeout=8) as r:
                            r.read()
                        print(f"[task_queue] {inst} 中断已撤回任务 {pid[:8]}", flush=True)
                    except Exception:
                        pass


def _find_port_for_prompt(pid, timeout=6):
    """在 ComfyUI 实例里找哪个端口有该 prompt 的 history（重启后重新挂接用）。"""
    for inst, cfg in (comfy_restart._instances() or {}).items():
        if not isinstance(cfg, dict):
            continue
        port = int(cfg.get("port") or 8188)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/history/{pid}", timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", "replace") or "{}")
            if isinstance(data, dict) and data.get(pid):
                return port
        except Exception:
            continue
    return 0


def _prompt_active(port, pid, timeout=5):
    """该 prompt 是否还在 ComfyUI 队列里（running/pending）。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/queue", timeout=timeout) as r:
            q = json.loads(r.read().decode("utf-8", "replace") or "{}")
    except Exception:
        return False
    for key in ("queue_running", "queue_pending"):
        for it in q.get(key) or []:
            if isinstance(it, list) and len(it) >= 2 and str(it[1]) == pid:
                return True
            if isinstance(it, dict) and str(it.get("prompt_id") or "") == pid:
                return True
    return False


def recover_on_start(serv, worker_name):
    """worker 启动恢复：本 worker 名下 running/locked 的队列任务 →
    若 prompt 仍在 ComfyUI 队列里（运行时崩溃/重启，ComfyUI 没停）→ 重新挂接（不重排、不重复提交）；
    否则上报失败让 serv 退回 pending 重排。"""
    if not serv:
        return
    try:
        data = _http(serv, "/api/worker/queue-running?worker=" + urllib.parse.quote(worker_name), timeout=10)
    except Exception:
        try:
            _http(serv, "/api/worker/queue-recover", {"worker": worker_name}, timeout=10)
        except Exception:
            pass
        return
    insts = comfy_restart._instances() or {}
    for t in data.get("tasks") or []:
        tid = int(t.get("id") or 0)
        inst = str(t.get("instance") or "")
        # Blender 渲染任务（instance='blender'）不归 ComfyUI 恢复逻辑管：
        # worker/blender_jobs.py 自己会把活动作业落盘 blender-active.json 并接回收尾。
        if inst == "blender":
            continue
        pid = str(t.get("comfy_prompt_id") or "")
        if tid:
            try:
                ca = int(t.get("claimed_at") or 0)
            except Exception:
                ca = 0
            with _LOCK:
                if pid and ca:
                    _RECOVER_STARTS[pid] = ca
                if tid and ca:
                    # 还没拿到 comfy_prompt_id 的（刚领取）也用 task_id 兜一下
                    _RECOVER_STARTS[f"task:{tid}"] = ca
        port = int((insts.get(inst) or {}).get("port") or 0)
        if tid and pid and port and _prompt_active(port, pid):
            info = {"task_id": tid, "comfy_prompt_id": pid, "port": port, "worker": worker_name, "instance": inst}
            with _LOCK:
                _ACTIVE[inst] = info
                _PROMPT_MAP[pid] = info
            print(f"[task_queue] 重新挂接运行中任务 #{tid}（{inst} {pid[:8]}）", flush=True)
        elif tid:
            # ⚠ 先查 ComfyUI /history：任务可能**已经跑完**，只是 worker 重启丢了本地映射。
            #   实测 #341（2026-12-23）：4060 在 22:43 跑完，worker 22:44 被 systemd 停掉重启 →
            #   原逻辑判「ComfyUI 中已无此任务」→ 上报失败 → serv 退回重排 → 4070 白重跑 15 分钟，
            #   而产物早已躺在 ComfyUI output 里没人上报。
            #   历史里有成功/失败记录 → 直接补报（on_comfy_done 会从 /history 取产物上传并上报）；
            #   历史里也没有（ComfyUI 也重启过）→ 才退回重排。
            hist = None
            if pid:
                for _in, _cfg in (insts or {}).items():
                    _p = int((_cfg or {}).get("port") or 0)
                    if not _p:
                        continue
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{_p}/history/{pid}", timeout=6) as _r:
                            _d = json.loads(_r.read().decode("utf-8", "replace") or "{}")
                        _entry = _d.get(pid) if isinstance(_d, dict) else None
                        if isinstance(_entry, dict) and _entry:
                            hist = _entry
                            break
                    except Exception:
                        continue
            _hst = ((hist or {}).get("status") or {}).get("status_str") if hist else ""
            if _hst in ("success", "error"):
                print(f"[task_queue] 重启补报：{inst} prompt {pid[:8]} 已在 ComfyUI 完成（{_hst}），"
                      f"直接上报结果（不退回重排）", flush=True)
                try:
                    on_comfy_done({"prompt_id": pid, "comfy_history": hist}, serv)
                except Exception as _exc:
                    print(f"[task_queue] 重启补报失败：{_exc}", flush=True)
            else:
                try:
                    _http(serv, f"/api/queue-tasks/{tid}/result",
                          {"ok": False, "error": "worker 重启且 ComfyUI 中已无此任务，退回重排", "comfy_prompt_id": pid})
                except Exception:
                    pass


def on_task_failed(payload, serv=None):
    """ComfyUI 执行失败（execution_error）时清理本地活跃任务记录。

    ⚠ 2026-12-23 实测踩坑：execution_error 之前只清 tracker 的 current，不清 _ACTIVE，
    导致该实例被 claim_and_submit 永远跳过 —— 4060 一次执行失败后 1.5 小时零派发，
    而 serv 端明明有空闲实例和待派任务。
    """
    pid = str((payload or {}).get("prompt_id") or "")
    with _LOCK:
        info = _PROMPT_MAP.pop(pid, None)
        if info:
            inst = str(info.get("instance") or "")
            if inst and _ACTIVE.get(inst, {}).get("comfy_prompt_id") == pid:
                _ACTIVE.pop(inst, None)
        else:
            # _PROMPT_MAP 没命中：按 comfy_prompt_id 遍历 _ACTIVE 兜底
            for inst, rec in list(_ACTIVE.items()):
                if str(rec.get("comfy_prompt_id") or "") == pid:
                    _ACTIVE.pop(inst, None)
                    break
    err = str((payload or {}).get("error") or "ComfyUI 执行失败")
    if pid:
        print(f"[task_queue] ComfyUI 执行失败，清理活跃记录 prompt={pid[:8]}：{err[:120]}", flush=True)
    task_id = (info or {}).get("task_id")
    if task_id and serv:
        try:
            _http(serv, f"/api/queue-tasks/{task_id}/result",
                  {"ok": False, "error": err, "comfy_prompt_id": pid})
        except Exception:
            pass


def on_comfy_done(record, serv):
    """monitor 的 on_task_done 里调用：若该 ComfyUI 任务来自队列，上传产物并回报结果。"""
    pid = str((record or {}).get("prompt_id") or "")
    if not pid or not serv:
        return
    with _LOCK:
        info = _PROMPT_MAP.pop(pid, None)
    if not info:
        # worker 重启/接管后本地映射丢了：按 prompt_id 问 serv 这个是不是队列任务（running/locked）
        try:
            known_data = _http(serv, "/api/worker/queue-known?ids=" + urllib.parse.quote(pid), timeout=8)
            know = (known_data.get("known") or {}).get(pid)
        except Exception:
            know = None
        if know and know.get("status") in ("running", "locked", "produced"):
            port = _find_port_for_prompt(pid)
            if port:
                info = {"task_id": int(know["task_id"]), "comfy_prompt_id": pid, "port": port, "worker": "", "instance": ""}
        if not info:
            return
    task_id = info["task_id"]
    port = info["port"]
    inst = info["instance"]
    with _LOCK:
        _ACTIVE.pop(inst, None)
    history = (record or {}).get("comfy_history") or {}
    # WS execution_success 触发的 record 可能还没有 comfy_history（status/outputs）→ 直接向 ComfyUI 拉完整 history
    if not history.get("status") or history.get("outputs") is None:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/history/{pid}", timeout=8) as r:
                full = json.loads(r.read().decode("utf-8", "replace") or "{}")
            entry = full.get(pid) if isinstance(full, dict) else None
            if isinstance(entry, dict) and entry:
                history = entry
        except Exception:
            pass
    status = history.get("status") or {}
    if status.get("status_str") != "success":
        err = _error_text(status) or _log_error_tail(port, pid) or "ComfyUI 任务失败（无 execution_error 与日志错误行，检查 ComfyUI 进程是否崩溃/被 OOM 杀死）"
        _http(serv, f"/api/queue-tasks/{task_id}/result",
              {"ok": False, "error": err, "comfy_prompt_id": pid})
        return
    outputs = history.get("outputs") or {}
    uploaded = 0
    errors = []
    for node_out in outputs.values():
        # files：通用文件产物（如 speech 节点的 ASR 转写 txt），同样走 /view 下载上传
        for kind in ("images", "gifs", "videos", "audio", "files"):
            for it in (node_out.get(kind) or []):
                fn = it.get("filename")
                if not fn:
                    continue
                sub = it.get("subfolder") or ""
                typ = it.get("type") or "output"
                q = urllib.parse.urlencode({"filename": fn, "subfolder": sub, "type": typ})
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/view?{q}", timeout=180) as r:
                        blob = r.read()
                except Exception as exc:
                    errors.append(f"下载 {fn} 失败: {exc}")
                    continue
                safe = "".join(c if (c.isalnum() or c in "._-") else "_" for c in fn) or "out.bin"
                path = ("/api/queue-tasks/" + str(task_id) + "/artifact?" +
                        urllib.parse.urlencode({"name": safe, "filename": fn, "kind": kind,
                                                "subfolder": sub, "type": typ}))
                try:
                    req = urllib.request.Request(serv.rstrip("/") + path, data=blob,
                                                 headers={"Content-Type": "application/octet-stream"}, method="PUT")
                    with urllib.request.urlopen(req, timeout=180) as r:
                        r.read()
                    uploaded += 1
                except Exception as exc:
                    errors.append(f"上传 {fn} 失败: {exc}")
    if errors and uploaded == 0:
        _http(serv, f"/api/queue-tasks/{task_id}/result",
              {"ok": False, "error": "; ".join(errors)[:500], "comfy_prompt_id": pid})
        return
    _http(serv, f"/api/queue-tasks/{task_id}/result",
          {"ok": True, "comfy_prompt_id": pid, "error": "; ".join(errors)[:300]})
