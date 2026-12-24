"""ComfyFleet 监控 worker。

跑在被监控的机器上（本例是 10600 的 Windows），把三样东西收在一起交给上层：

  1. 主机指标   CPU 逐核占用、内存、磁盘、网络、主板与 GPU 温度
  2. GPU 指标   温度、功耗、利用率、显存、风扇（NVML 直读）
  3. 服务状态   ComfyUI 实例（队列 + 执行到哪一步）、speech 语音服务

它本身不存任何历史，只负责「现在的状态」。历史由服务端负责。

启动：
    python monitor.py --port 9760 --comfy 10600-5060ti=http://127.0.0.1:8189 \\
                      --comfy 10600-4070=http://127.0.0.1:8188 \\
                      --speech http://127.0.0.1:8090
"""

import deployer
import argparse
import hashlib
import json
import os
import socket
import subprocess
import re
import secrets
import sys
import threading
import time
import urllib.request
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Windows 控制台默认用 GBK，日志里的中文会变成乱码。强制用 UTF-8。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import collectors  # noqa: E402
import comfy_restart
import deterministic_fix  # noqa: E402
import comfy_watch  # noqa: E402
import gpu_busy  # noqa: E402  （Blender 渲染进程占卡检测）
import task_queue  # noqa: E402
import blender_jobs  # noqa: E402  （Blender 渲染任务：计划任务拉起/监控/编码/上传）
import host_history  # noqa: E402
import updater  # noqa: E402
from comfy_tracker import ComfyTracker  # noqa: E402
import task_view  # noqa: E402
try:
    import serv_auth
    serv_auth.install()
except Exception:
    pass

try:
    from fastapi import FastAPI, HTTPException, Query, Request
    from fastapi.responses import JSONResponse, Response
    import uvicorn
except ImportError:  # pragma: no cover
    print("缺少 fastapi / uvicorn：pip install fastapi uvicorn", file=sys.stderr)
    raise


# ── 存储策略 ────────────────────────────────────────────────────────────
#   任务档案：永久保存，永不删除。按天分文件，JSONL 一行一个任务。
#   主机状态日志：每小时一个文件，保留 7 天（168 个文件），到点删旧的。
#   运行时日志：7 天循环。
#
# 主机状态日志按小时切文件，是为了不让单个文件无限膨胀：
# 一小时一个文件，采到多少写多少，7 天后整个删掉。
def _resolve_data_dir():
    """worker 数据目录（任务档案 / 主机日志 / 活跃任务起点）。

    ⚠ 必须跨版本稳定：
    旧默认 `E:\\06-Python\\worker\\data` 在 WSL 里是相对路径，会被当成
    `releases/<版本>/E:\\...` 目录 —— 每次自动更新换版本，新版本目录里
    没有历史主机日志，重启后 find_recent_busy_start 返回 None，
    task_start 被重置成「现在」，ETA 的「全过程平均步速」严重偏小
    （实测 21 秒/步 vs 真实 107 秒/步，预计完成时间差了 5~15 倍）。
    """
    env = (os.environ.get("CF_WORKER_DATA") or "").strip()
    if env:
        return env
    if os.name == "nt":
        return r"E:\06-Python\worker\data"
    here = os.path.dirname(os.path.abspath(__file__))
    parent = os.path.dirname(here)
    root = parent if os.path.basename(parent) == "releases" else here
    return os.path.join(root, "data")


DATA_DIR = _resolve_data_dir()
TASK_DIR = os.path.join(DATA_DIR, "tasks")
HOST_DIR = os.path.join(DATA_DIR, "host")
LOG_DIR = os.path.join(DATA_DIR, "logs")
# 看板「最近失败」里被点「放弃」的 prompt_id 集合（单独存，不动任务档案）
DISMISS_FILE = os.path.join(DATA_DIR, "dismissed.json")
LOG_RETENTION_DAYS = 7

# 当前正在写的那个小时文件
_HOST_FILE = {"path": None, "fh": None, "hour": None}


def _ensure_dirs():
    for path in (TASK_DIR, HOST_DIR, LOG_DIR):
        try:
            os.makedirs(path, exist_ok=True)
        except Exception:
            pass


def _day_stamp(at=None):
    return time.strftime("%Y-%m-%d", time.localtime((at or time.time() * 1000) / 1000))


def _hour_stamp(at=None):
    return time.strftime("%Y-%m-%d-%H", time.localtime((at or time.time() * 1000) / 1000))


def write_host_sample(sample):
    """主机状态写进当前小时的日志文件。

    跨小时就换文件。文件句柄一直开着，追加写，不反复开关。
    """
    try:
        _ensure_dirs()
        hour = _hour_stamp()
        if _HOST_FILE["hour"] != hour:
            close_host_file()
            path = os.path.join(HOST_DIR, f"host-{hour}.jsonl")
            _HOST_FILE["fh"] = open(path, "a", encoding="utf-8")
            _HOST_FILE["path"] = path
            _HOST_FILE["hour"] = hour
        _HOST_FILE["fh"].write(json.dumps(sample, ensure_ascii=False) + "\n")
        _HOST_FILE["fh"].flush()
        return _HOST_FILE["path"]
    except Exception as exc:
        print(f"[worker] 主机日志写入失败: {exc}", flush=True)
        return None


def close_host_file():
    try:
        if _HOST_FILE["fh"]:
            _HOST_FILE["fh"].close()
    except Exception:
        pass
    _HOST_FILE["fh"] = None
    _HOST_FILE["path"] = None
    _HOST_FILE["hour"] = None


def find_recent_busy_start(hours=4, busy_threshold=30):
    """从落盘日志里找出「当前这段 GPU 连续忙」的起点时刻。

    用途：worker 重启后，靠这个把正在跑的任务的进度接上。
    实际扫描逻辑在 host_history.find_busy_start（纯函数，可单测）。

    返回毫秒时间戳；当前 GPU 不忙（或没有日志）时返回 None。
    """
    try:
        samples = read_host_samples(hours=hours)
    except Exception:
        return None
    return host_history.find_busy_start(samples, busy_threshold)


def read_host_samples(hours=24):
    """读最近若干小时的主机状态日志。"""
    try:
        _ensure_dirs()
        names = sorted((f for f in os.listdir(HOST_DIR) if f.endswith(".jsonl")), reverse=True)
        out = []
        for name in names[:max(1, hours)]:
            path = os.path.join(HOST_DIR, name)
            try:
                with open(path, "r", encoding="utf-8") as fh:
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
        return out
    except Exception:
        return []


def save_task_record(record):
    """任务档案落盘 —— 永久保存，不删。

    按天分文件：tasks-YYYY-MM-DD.jsonl，一行一个任务的完整档案。
    """
    try:
        _ensure_dirs()
        path = os.path.join(TASK_DIR, f"tasks-{_day_stamp(record.get('finished_at'))}.jsonl")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return path
    except Exception as exc:
        print(f"[worker] 任务档案落盘失败: {exc}", flush=True)
        return None


def cleanup_old_logs():
    """主机状态日志与运行时日志保留 7 天，旧的删掉。任务档案不受影响。"""
    try:
        _ensure_dirs()
        cutoff = time.time() - LOG_RETENTION_DAYS * 86400
        removed = 0
        for directory, suffix in ((HOST_DIR, ".jsonl"), (LOG_DIR, ".log")):
            try:
                names = os.listdir(directory)
            except Exception:
                continue
            for name in names:
                if not name.endswith(suffix):
                    continue
                path = os.path.join(directory, name)
                try:
                    if os.path.getmtime(path) < cutoff:
                        os.remove(path)
                        removed += 1
                except Exception:
                    pass
        if removed:
            print(f"[worker] 清理了 {removed} 个过期日志文件", flush=True)
    except Exception:
        pass


def read_task_records(limit=100, instance=None):
    """读任务档案（最近的在前）。永久保存的文件按天分片，倒序读。"""
    try:
        _ensure_dirs()
        files = sorted(
            (f for f in os.listdir(TASK_DIR) if f.endswith(".jsonl")),
            reverse=True,
        )
        out = []
        for name in files:
            path = os.path.join(TASK_DIR, name)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    lines = fh.readlines()
            except Exception:
                continue
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if instance and rec.get("instance") != instance:
                    continue
                out.append(rec)
                if len(out) >= limit:
                    return out
        return out
    except Exception:
        return []


def report_record_to_serv(record):
    """任务完成后把完整档案上报给 serv 入库（任务管理在 serv，不在 worker）。

    失败不影响本地：worker 仍会把档案落在 data/tasks，上报失败只打日志。
    没配 --serv 时什么都不做（兼容旧启动方式）。
    """
    url = (STATE.get("serv_url") or "").rstrip("/")
    if not url or not isinstance(record, dict):
        return
    try:
        body = json.dumps(
            {"worker": STATE.get("name", ""), "record": record},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            url + "/api/task-records", data=body,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            resp.read()
    except Exception as exc:
        print(f"[worker] 档案上报 serv 失败: {exc}", flush=True)


STATE = {
    "name": "",
    "started_at": int(time.time() * 1000),
    "collect_interval": 2.0,
    # serv 地址：任务管理在 serv —— 任务完成后把完整档案上报给它入库（MySQL）
    "serv_url": "",
}
_LAST_QUEUE_SIG = {"sig": ""}


def report_comfy_queues():
    """把各显卡 ComfyUI 的任务队列快照上报 serv（serv 按 prompt_id 去重，已存在丢弃）。

    新版 worker 把队列管理交给 serv：这里只报「运行/排队中」的 prompt_id + 实例 + 状态。
    只在快照变化时上报（避免每 2 秒重复发同一份）。
    """
    url = (STATE.get("serv_url") or "").rstrip("/")
    if not url:
        return
    items = []
    for t in TRACKERS:
        for state, bucket in (("running", t.queue_running), ("pending", t.queue_pending)):
            for q in (bucket or []):
                if isinstance(q, dict) and q.get("prompt_id"):
                    items.append({"prompt_id": str(q["prompt_id"]),
                                  "instance": t.name, "state": state})
    sig = json.dumps(items, sort_keys=True)
    if sig == _LAST_QUEUE_SIG["sig"]:
        return
    try:
        body = json.dumps({"worker": STATE.get("name", ""), "items": items},
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url + "/api/worker/queue-snapshot", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp.read()
        _LAST_QUEUE_SIG["sig"] = sig
    except Exception as exc:
        print(f"[worker] 上报显卡队列失败: {exc}", flush=True)


_LAST_GPU_BUSY_SIG = {"sig": ""}


def report_gpu_busy_state():
    """把「本机哪张卡被 Blender 渲染进程占着」上报 serv。

    serv 收到后：
      · 不给这张卡派活（ComfyUI 队列是空的也不能派 —— 显存会被抢）
      · 看板显示「Blender 占用」

    只在状态变化时上报（避免每 3 秒重复发同一份）。
    """
    url = (STATE.get("serv_url") or "").rstrip("/")
    if not url:
        return
    items = []
    for t in TRACKERS:
        inst = getattr(t, "name", "")
        if not inst:
            continue
        try:
            idx = t._gpu_index_for_instance()
        except Exception:
            idx = None
        if idx is None:
            items.append({"instance": inst, "gpu_index": None, "busy": False, "reason": ""})
            continue
        hit = (gpu_busy.busy_map() or {}).get(idx)
        items.append({
            "instance": inst,
            "gpu_index": idx,
            "busy": bool(hit and hit.get("busy")),
            "reason": (hit or {}).get("reason") or "",
            "pids": (hit or {}).get("pids") or [],
            "names": (hit or {}).get("names") or [],
            "util_pct": (hit or {}).get("util_pct"),
        })
    sig = json.dumps(items, sort_keys=True, ensure_ascii=False)
    if sig == _LAST_GPU_BUSY_SIG["sig"]:
        return
    try:
        body = json.dumps({"worker": STATE.get("name", ""), "items": items},
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url + "/api/worker/gpu-state", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp.read()
        _LAST_GPU_BUSY_SIG["sig"] = sig
    except Exception as exc:
        print(f"[worker] 上报显卡占用状态失败: {exc}", flush=True)


TRACKERS = []

# ── ComfyUI 输入目录与参考素材（复用 inputfiles 模块，worker 启动时做可写检查）──
import inputfiles  # noqa: E402
from inputfiles import (  # noqa: E402
    INPUT_DIR_STATUS,
    INPUT_EXTS as _INPUT_EXTS,
    file_md5 as _file_md5,
    init_input_dirs,
    input_dir_for_instance,
    input_dirs_map,
    probe_writable as _probe_writable,
    win_to_local_path as _win_to_local_path,
)

# 主机/GPU 指标缓存（采集线程写，HTTP 接口读）
SPEECH_URL = ""
HOST_CACHE = {"at": 0.0, "value": None}
GPU_CACHE = {"at": 0.0, "value": None}


_GPU_INFO_CACHE = {}


def _host_id():
    """本机稳定标识：/etc/machine-id 派生（不随重启变，换机器会变）。

    用途：serv 侧靠它区分「同名实例是不是同一台主机」——
    新加主机或给现有主机加实例都不会被误判为非法（按 worker 名硬记实例清单就会误伤）。
    machine-id 读不到时退化成主机名 + mac 地址。
    """
    import uuid as _uuid
    for p in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            v = open(p, encoding="utf-8").read().strip()
            if v:
                return _uuid.uuid5(_uuid.NAMESPACE_DNS, "comfyfleet-host:" + v).hex[:32]
        except Exception:
            continue
    try:
        mac = _uuid.getnode()
        return _uuid.uuid5(_uuid.NAMESPACE_DNS, "comfyfleet-host:" + socket.gethostname() + ":" + str(mac)).hex[:32]
    except Exception:
        return ""


def _gpu_info_map():
    """各 ComfyUI 实例对应显卡的型号与显存规格（上报给 serv 用于匹配派发）。"""
    gpus = GPU_CACHE.get("value") or []
    if not gpus:
        # GPU 采集偶发空（nvidia-smi/重启瞬间）→ 沿用上次结果，避免上报成 ? ?G
        return dict(_GPU_INFO_CACHE)
    out = {}
    for t in TRACKERS:
        inst = getattr(t, "name", "")
        if not inst:
            continue
        idx = None
        try:
            idx = t._gpu_index_for_instance()
        except Exception:
            idx = None
        if idx is None and gpus:
            # 实例名与 GPU 型号名的写法不一致（实例叫 "5060ti"，型号叫 "RTX 5060 Ti"，
            # 差一个空格）→ 去掉空格再比，否则 5060ti 永远匹配不上、显卡信息上报成空。
            key = str(inst).lower().replace(" ", "")
            for i, g in enumerate(gpus):
                nm = str((g or {}).get("name") or "").lower().replace(" ", "")
                if key and key in nm:
                    idx = i
                    break
            if idx is None and len(gpus) == 1:
                idx = 0
        if idx is not None and 0 <= idx < len(gpus):
            g = gpus[idx] or {}
            mt = g.get("mem_total_mb")
            out[inst] = {"gpu_model": g.get("name") or "",
                         "vram_gb": round(float(mt) / 1024.0, 1) if mt else 0.0}
        else:
            out[inst] = {"gpu_model": "", "vram_gb": 0.0}
    for k, v in out.items():
        if v.get("gpu_model"):
            _GPU_INFO_CACHE[k] = dict(v)
    return out


def _host_snapshot():
    """主机指标。采集在专用线程里做，这里只读结果。"""
    return HOST_CACHE["value"] or {}


def _gpu_snapshot():
    return GPU_CACHE["value"] or []


def _comfy_snapshots():
    """各 ComfyUI 实例的快照 + 该实例对应显卡的外部占用情况（Blender 渲染等）。"""
    busy = gpu_busy.busy_map()
    out = []
    for t in TRACKERS:
        snap = t.snapshot()
        idx = None
        try:
            idx = t._gpu_index_for_instance()
        except Exception:
            idx = None
        hit = (busy or {}).get(idx) if idx is not None else None
        snap["gpu_index"] = idx
        snap["gpu_busy"] = bool(hit and hit.get("busy"))
        if hit:
            snap["gpu_busy_reason"] = hit.get("reason") or ""
            snap["gpu_busy_pids"] = hit.get("pids") or []
            snap["gpu_busy_names"] = hit.get("names") or []
        out.append(snap)
    return out


def _comfy_busy_by_gpu():
    """{gpu_index: bool} —— 该卡上有没有 ComfyUI 任务在跑/排队。

    用途：高利用率/高显存先归因给 ComfyUI，只有 ComfyUI 队列空闲时才继续
    判断是不是 Blender 在渲染（避免把正常跑任务的卡误判成 Blender 占用）。
    """
    out = {}
    for t in TRACKERS:
        idx = None
        try:
            idx = t._gpu_index_for_instance()
        except Exception:
            idx = None
        if idx is None:
            continue
        busy = bool(getattr(t, "current", None)
                    or getattr(t, "queue_running", None)
                    or getattr(t, "queue_pending", None))
        out[idx] = bool(out.get(idx)) or busy
    return out


def _attach_gpu_processes(gpus):
    """把进程表挂到每张卡的快照上（看板能看出「这张卡上有 Blender 在跑」）。"""
    procs = gpu_busy.processes_snapshot()
    busy = gpu_busy.busy_map()
    for i, g in enumerate(gpus or []):
        if not isinstance(g, dict):
            continue
        g["procs"] = procs.get(i) or []
        hit = busy.get(i)
        g["external_busy"] = bool(hit and hit.get("busy"))
        if hit:
            g["external_busy_reason"] = hit.get("reason") or ""
            g["external_busy_pids"] = hit.get("pids") or []
    return gpus




# ── 采集看门狗 ──
# 主循环可能被 WMI/COM 查询永久卡住（实测：platform.system() 走 WMI 查询，
# WMI 挂起时整条采集线程卡死，worker 进程活着但 host 全空）。
# 看门狗线程检测「心跳」多久没更新，超时就 os._exit 自杀 ——
# 杀不掉卡在 COM 里的线程，但能把整个进程干掉，由 Windows 计划任务拉起。
_WATCHDOG = {"at": 0.0}
_WATCHDOG_TIMEOUT = 180  # 秒：采集 3 分钟没动静就认为卡死


def _watchdog_loop():
    while True:
        time.sleep(10)
        last = _WATCHDOG["at"]
        if last and time.time() - last > _WATCHDOG_TIMEOUT:
            print(f"[worker] 采集心跳超时 {int(time.time() - last)} 秒，判定卡死，退出进程", flush=True)
            os._exit(1)


# ---------- ComfyUI /object_info 探测上报（启动 / ComfyUI 重启重连 / 30 分钟兜底） ----------
_OBJ_INFO_STATE = {}     # inst -> {online, last_at, busy}


def _stable_object_info_bytes(obj):
    """算 sha 用的稳定字节：抹掉 ComfyUI 里每次都会变的随机默认值。

    实测「Cache Node」的 input.required.*.default 是随机数字后缀（如 "30604774_cache"），
    不抹掉的话每次拉 /object_info 的 sha 都不同 → 变化检测永远为真。
    这里只抹掉明显是随机数字串的 default 值，其余原样保留。
    """
    import re as _re
    try:
        doc = json.loads(json.dumps(obj))
    except Exception:
        return b""
    _rand = _re.compile(r"^\d{4,}(_cache)?$")
    for _ct, _spec in (doc or {}).items():
        if not isinstance(_spec, dict):
            continue
        for _grp in ("input",):
            _inp = _spec.get(_grp) or {}
            if not isinstance(_inp, dict):
                continue
            for _side in ("required", "optional"):
                _fields = _inp.get(_side) or {}
                if not isinstance(_fields, dict):
                    continue
                for _k, _v in _fields.items():
                    if not (isinstance(_v, list) and len(_v) >= 2 and isinstance(_v[1], dict)):
                        continue
                    _dflt = _v[1].get("default")
                    if isinstance(_dflt, str) and _rand.match(_dflt.strip()):
                        _v[1] = dict(_v[1])
                        _v[1]["default"] = "<random>"
    return json.dumps(doc, sort_keys=True, ensure_ascii=False).encode("utf-8")


def _kick_object_info_probe(tracker):
    inst = getattr(tracker, "name", "")
    if not inst:
        return
    st = _OBJ_INFO_STATE.setdefault(inst, {"online": False, "last_at": 0.0, "busy": False})
    if st.get("busy"):
        return
    # 时间窗去重：WS 打开回调与探测循环可能几乎同时触发（重启时实测会连报两次）。
    # 10 秒内对同一实例只探测一次 —— 节点/模型清单在 ComfyUI 运行期间不会自己变。
    now = time.time()
    last_kick = st.get("last_kick") or 0.0
    if now - last_kick < 10 and not st.get("force"):
        return
    st["last_kick"] = now
    st["busy"] = True

    def _run():
        serv = STATE.get("serv_url") or ""
        try:
            if not serv:
                return
            port = urllib.parse.urlparse(tracker.base_url).port or 8188
            gi = (_gpu_info_map() or {}).get(inst) or {}
            t0 = time.time()
            raw = b""
            with urllib.request.urlopen(tracker.base_url.rstrip("/") + "/object_info", timeout=60) as r:
                raw = r.read()
            obj = json.loads(raw.decode("utf-8", "replace") or "{}")
            # sha 要稳定：ComfyUI 的「Cache Node」节点的默认值是**每次调用随机生成**的
            # （如 "30604774_cache"），直接对原始字节算 sha 会导致每次上报都 changed=True，
            # 变化检测形同虚设。算 sha 前把这类随机默认值抹平。
            sha = hashlib.sha256(_stable_object_info_bytes(obj)).hexdigest()
            cfg = (comfy_restart._instances() or {}).get(inst) or {}
            payload = {
                "worker": STATE.get("name") or "", "instance": inst, "host": socket.gethostname(),
                "host_id": _host_id(),
                "port": port, "cuda": cfg.get("cuda"),
                "gpu_model": gi.get("gpu_model") or "", "vram_gb": gi.get("vram_gb") or 0,
                "sha256": sha, "fetched_at": int(time.time() * 1000), "object_info": obj,
            }
            req = urllib.request.Request(serv.rstrip("/") + "/api/worker/object-info",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=120) as r:
                resp = json.loads(r.read().decode("utf-8", "replace") or "{}")
            print(f"[object_info] {inst} 上报 /object_info：{len(obj)} 个节点 sha={sha[:12]} "
                  f"changed={resp.get('changed')} ({time.time() - t0:.2f}s)", flush=True)
            st["last_at"] = time.time()
        except Exception as exc:
            print(f"[object_info] {inst} 探测/上报失败: {exc}", flush=True)
            st["last_at"] = time.time() - 1740  # 约 60 秒后重试
        finally:
            st["busy"] = False
    threading.Thread(target=_run, daemon=True).start()


def _object_info_probe_loop():
    while True:
        try:
            now = time.time()
            for t in TRACKERS:
                inst = getattr(t, "name", "")
                if not inst:
                    continue
                st = _OBJ_INFO_STATE.setdefault(inst, {"online": False, "last_at": 0.0, "busy": False})
                online = bool(getattr(t, "online", False))
                # 上报时机：**只在 ComfyUI 启动/重连（online False→True）时上报一次**。
                # 不做周期性兜底 —— 节点/模型清单在 ComfyUI 运行期间不会自己变，
                # 周期重拉只是白白消耗 ComfyUI 的 /object_info（1931 个节点每次都要现算）。
                # 若运行期间装了新节点/新模型：重启 ComfyUI 或重连 WS 即会重新上报；
                # 只想刷新一次的话，可以调 worker 的手动刷新接口（见下）。
                if online and not st.get("online"):
                    _kick_object_info_probe(t)
                st["online"] = online
        except Exception as exc:
            print(f"[object_info] 探测循环异常: {exc}", flush=True)
        time.sleep(3)


def _refresh_loop():
    """后台采集循环。

    所有采集都在这一条线程里做，有两个原因：
    1. psutil 的 cpu_percent 是模块级状态，多线程并发调用会互相干扰
    2. WMI 走 COM，Windows 上必须在初始化过 COM 的线程里用

    所以 API 只读缓存，不做实际采集。
    """
    # WMI 走 COM，Windows 上每个用 COM 的线程都要先初始化一次，
    # 否则在后台线程里查温度会静默返回空。
    try:
        import pythoncom
        pythoncom.CoInitialize()
    except Exception:
        pass

    while True:
        started = time.time()
        _WATCHDOG["at"] = started
        try:
            HOST_CACHE["value"] = collectors.collect_host()
            # 统一用毫秒时间戳 —— 之前这里存的是秒，
            # 导致 tracker 的采样间隔判断（毫秒）永远成立，
            # 主机采样一帧都没记上，落盘历史也全被时间过滤掉。
            HOST_CACHE["at"] = int(time.time() * 1000)
        except Exception as exc:
            print(f"[worker] 主机采集失败: {exc}", flush=True)
        try:
            GPU_CACHE["value"] = collectors.collect_gpus()
            GPU_CACHE["at"] = time.time()
        except Exception as exc:
            print(f"[worker] GPU 采集失败: {exc}", flush=True)
        # 显卡上有没有别的渲染进程（Blender）在占卡 —— ComfyUI 队列看不出来，
        # 不检测就会在两张渲染抢同一张卡时继续派活（8G 的 4060 尤其容易爆显存）。
        try:
            gpu_busy.collect(GPU_CACHE.get("value") or [], _comfy_busy_by_gpu())
            _attach_gpu_processes(GPU_CACHE.get("value") or [])
        except Exception as exc:
            print(f"[worker] Blender 占卡检测失败: {exc}", flush=True)

        # 主机状态写进当前小时的日志文件（每小时一个文件，7 天循环）
        try:
            write_host_sample({
                "at": HOST_CACHE["at"],
                "host": HOST_CACHE["value"],
                "gpus": GPU_CACHE["value"],
            })
        except Exception:
            pass

        for tracker in TRACKERS:
            try:
                # 启动后的头几轮：如果队列里已经有任务在跑，
                # 把追踪接回来（worker 重启不能丢进度）
                if not tracker.task_start and tracker.queue_running:
                    pid_r = str((tracker.queue_running[0] or {}).get("prompt_id") or "")
                    busy_start = task_queue.start_for_prompt(pid_r) or find_recent_busy_start(hours=2)
                    tracker.recover_running_task(busy_start)
                tracker._refresh_object_info()
                tracker._refresh_stats()
                tracker._refresh_queue()
                # 从历史任务学耗时模型（内部有 10 分钟节流，不会每轮都拉）
                tracker._learn_timing()
                tracker._refresh_history()
                # 任务执行期间，把主机指标喂给 tracker，任务结束时一起存档
                tracker.sample_host(HOST_CACHE["value"], GPU_CACHE["value"], HOST_CACHE["at"])
                # WS 收不到事件时（任务不是我们提交的），用轮询兜底推进
                tracker.poll_advance(HOST_CACHE["at"])
            except Exception as exc:
                import traceback
                print(f"[worker] tracker {tracker.name} 刷新失败: {exc}\n"
                      f"{traceback.format_exc()[:500]}", flush=True)
        # 把显卡 ComfyUI 的任务队列上报 serv（去重，已存在丢弃）
        report_comfy_queues()
        # 显卡被外部渲染进程（Blender）占用 → 上报 serv（serv 据此不派活给这张卡）
        report_gpu_busy_state()
        # 领取并执行 serv 下发的 ComfyUI 重启指令（web 提交的申请）
        comfy_restart.poll_commands(STATE.get("serv_url") or "", STATE.get("name") or "")
        # 端口守护：ComfyUI 端口没在监听 → 上报 serv → 自动拉起（最多 3 次）→ 失败发修复请求
        try:
            comfy_watch.check(STATE.get("serv_url") or "", STATE.get("name") or "")
        except Exception:
            pass
        # 领任务模式：向 serv 任务队列领任务 → 提交本机 ComfyUI（每实例空闲才领）
        try:
            task_queue.claim_and_submit(STATE.get("serv_url") or "", STATE.get("name") or "",
                                        TRACKERS, _gpu_info_map())
        except Exception as exc:
            print(f"[worker] claim_and_submit 异常: {exc}", flush=True)
        # Blender 渲染任务：本机装了 Blender 且空闲 → 以 instance='blender' 上报闲置 → 领任务
        try:
            blender_jobs.claim_and_submit(STATE.get("serv_url") or "", STATE.get("name") or "")
        except Exception as exc:
            print(f"[worker] blender claim 异常: {exc}", flush=True)
        # 环境部署指令：serv 下发 → 本机执行（pip/git/apt/下载，走 serv 代理）→ 回传日志
        try:
            _dj = deployer.poll_once(STATE.get("serv_url") or "", STATE.get("name") or "")
            if _dj:
                print(f"[deploy] 指令 #{_dj.get('id')} {_dj.get('kind')} -> "
                      f"{'成功' if _dj.get('ok') else '失败：' + str(_dj.get('message'))[:200]}",
                      flush=True)
        except Exception as exc:
            print(f"[worker] 部署指令异常: {exc}", flush=True)
        # 撤回：轮询 serv 下发的取消指令 → 到 ComfyUI 现场中断/删排队
        try:
            task_queue.poll_cancel_commands(STATE.get("serv_url") or "", STATE.get("name") or "")
        except Exception:
            pass
        # 显卡排队对账：清理绕过 serv 队列的直提排队任务 / 清理已撤回的排队任务
        try:
            task_queue.scan_gpu_queues(STATE.get("serv_url") or "", STATE.get("name") or "")
        except Exception:
            pass
        # 运行中定时检查自动更新（原来只在启动时检查一次；现在每 60 秒检查，发版后不用手动重启）
        if STATE.get("serv_url") and time.time() - float(STATE.get("upd_checked_at", 0) or 0) >= 60:
            STATE["upd_checked_at"] = time.time()
            try:
                _uinfo = updater.register(STATE["serv_url"], STATE["name"])
                if updater.maybe_update(STATE["serv_url"], STATE["name"], _uinfo):
                    # `_refresh_loop` 是后台线程：raise SystemExit 只会杀掉本线程
                    # （v54 实测：指针切到新版但旧进程还活着，新版永远起不来）。
                    # 必须用 os._exit(42) 让整个进程以 42 退出，launcher 才会切到新版。
                    os._exit(42)
            except SystemExit:
                os._exit(42)
            except Exception as exc:
                print(f"[worker] 运行中自动更新检查失败: {exc}", flush=True)
        # 采集本身要花 0.5 秒（CPU 阻塞采样），剩下的时间睡掉
        elapsed = time.time() - started
        time.sleep(max(0.5, STATE["collect_interval"] - elapsed))


app = FastAPI(title="ComfyFleet Monitor Worker", docs_url="/docs")


@app.get("/health")
def health():
    return {
        "ok": True,
        "name": STATE["name"],
        "uptime_s": int(time.time() * 1000 - STATE["started_at"]) // 1000,
        "comfy": len(TRACKERS),
        "input": INPUT_DIR_STATUS,
    }


@app.get("/interop-check")
def interop_check():
    """检查 WSL interop（调用 Windows exe）是否正常。

    interop 失效时 worker 无法重启 ComfyUI、也无法做确定性修复（pip 装模块）。
    实测 2026-12-23 r9000p 出现过「所有 Windows exe 调用报 Invalid argument」，
    根因是 /etc/wsl.conf 缺 [interop] enabled=true + 旧 interop socket 残留。
    """
    ok = False
    detail = ""
    try:
        exe = "/mnt/c/Windows/System32/cmd.exe"
        if os.path.exists(exe):
            p = subprocess.run([exe, "/c", "echo", "interop_ok"], capture_output=True, timeout=15)
            ok = b"interop_ok" in (p.stdout or b"")
            detail = (p.stdout or p.stderr or b"").decode("utf-8", "replace")[:200]
        else:
            detail = "找不到 cmd.exe（非 WSL 或未挂载 /mnt/c）"
    except Exception as exc:
        detail = str(exc)[:200]
    return {"ok": ok, "detail": detail,
            "hint": ("interop 失效：补 /etc/wsl.conf 的 [interop] enabled=true 并 wsl --shutdown 重启 WSL。"
                     "ComfyUI 不受影响（由 Windows 计划任务管，watchdog 会自动拉起）") if not ok else ""}


@app.post("/deterministic-fix")
async def deterministic_fix_endpoint(req: Request):
    """serv 调 worker：对已知故障做**确定性修复**（不经过 LLM）。

    典型场景：ComfyUI 报「No module named 'rembg'」→ 直接用 ComfyUI 自己的
    pip 把 rembg 装上。provider 限流导致 LLM 修不了时，这条路仍然能修。

    请求体：{instance, error}
    返回：{ok, handled, action, detail}
    """
    body = {}
    try:
        raw = await req.body()
        body = json.loads(raw.decode("utf-8", "replace") or "{}") if raw else {}
    except Exception:
        body = {}
    inst = str(body.get("instance") or "").strip()
    err = str(body.get("error") or "")
    if not inst or not err:
        return {"ok": False, "handled": False, "detail": "缺少 instance / error"}
    try:
        cfg = (comfy_restart._instances() or {}).get(inst) or {}
        py = cfg.get("python") or os.environ.get("CF_WIN_PYTHON") or ""
        res = deterministic_fix.try_fix(err, py, cfg.get("dir") or "")
        print(f"[det-fix] {inst} 确定性修复：handled={res.get('handled')} ok={res.get('ok')} "
              f"action={res.get('action')} detail={str(res.get('detail'))[:200]}", flush=True)
        return {"ok": True, "instance": inst, **res}
    except Exception as exc:
        print(f"[det-fix] {inst} 确定性修复异常: {exc}", flush=True)
        return {"ok": False, "handled": False, "detail": str(exc)}


@app.post("/refresh-object-info")
def refresh_object_info():
    """手动重新拉一次各实例的 /object_info 并上报 serv。

    场景：ComfyUI 运行期间装了新节点/新模型（模型目录 mtime 变了，ComfyUI 那边
    其实已经能列出来），但还没重启 —— 用这个接口刷新一次，serv/MCP 侧就能看到。
    """
    kicked = []
    for t in TRACKERS:
        inst = getattr(t, "name", "")
        if not inst:
            continue
        st = _OBJ_INFO_STATE.setdefault(getattr(t, "name", ""), {"online": False, "last_at": 0.0, "busy": False})
        st["force"] = True          # 手动刷新：绕过 10 秒时间窗
        _kick_object_info_probe(t)
        st.pop("force", None)
        kicked.append(inst)
    return {"ok": True, "kicked": kicked,
            "note": "已触发重新探测，稍候查询 serv 的 object_info 是否 sha 变化"}


@app.get("/metrics")
def metrics():
    """完整指标。服务端拉这个。"""
    return {
        "at": int(time.time() * 1000),
        "name": STATE["name"],
        "host": _host_snapshot(),
        "gpus": _gpu_snapshot(),
        "comfy": _comfy_snapshots(),
        "blender": blender_jobs.snapshot(),
    }




@app.get("/tasks")
def tasks(light: int = 0):
    """任务档案列表（永久保存的那些）。

    `light=1` 时只返回**产物列表**需要的字段 ——
    完整档案里带 comfy_history（含整个 prompt 图），几百条就是好几 MB，
    serv 拉一次要 4~5 秒，页面点「刷新」时看着像没反应。
    轻量模式响应小一个数量级。
    """
    limit = min(1000, max(1, int(os.environ.get("CF_TASK_LIMIT", "200"))))
    instance = os.environ.get("CF_TASK_INSTANCE") or None
    records = read_task_records(limit=limit, instance=instance)
    if light:
        dismissed = task_view.load_dismissed(DISMISS_FILE)
        records = [
            {**task_view.light_record(r), "dismissed": str(r.get("prompt_id")) in dismissed}
            for r in records
        ]
    return {"count": len(records), "records": records}


@app.post("/dismiss")
async def dismiss(request: Request):
    """把一条失败任务标成「放弃」—— 之后不再出现在看板「最近失败」里。

    存在单独的小 JSON 文件（data/dismissed.json），不动任务档案。
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "请求体需要 JSON"})
    prompt_id = str((body or {}).get("prompt_id") or "").strip()
    if not prompt_id:
        return JSONResponse(status_code=400, content={"error": "缺少 prompt_id"})
    ids = task_view.load_dismissed(DISMISS_FILE)
    ids.add(prompt_id)
    try:
        task_view.save_dismissed(DISMISS_FILE, ids)
    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": f"保存失败：{exc}"})
    print(f"[worker] 放弃失败任务 {prompt_id[:8]}", flush=True)
    return {"ok": True, "prompt_id": prompt_id}


@app.post("/rerun")
async def rerun(request: Request):
    """按 prompt_id 重新提交一条失败的任务。

    ⚠ 这是 worker **唯一**会往 ComfyUI 队列写东西的接口 ——
    POST /prompt 只在用户在看板上点了「重跑」时由它代发，**不会自动重试**。
    提交时带上 tracker 的 client_id，这样这个任务的事件会推给 worker 的 WS，
    进度就是实测的，不再是估算。
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "请求体需要 JSON"})
    prompt_id = str((body or {}).get("prompt_id") or "").strip()
    if not prompt_id:
        return JSONResponse(status_code=400, content={"error": "缺少 prompt_id"})

    rec = task_view.find_task_record(prompt_id, TASK_DIR)
    if not rec:
        return JSONResponse(status_code=404, content={"error": f"档案里找不到任务 {prompt_id}"})
    graph = rec.get("graph")
    if not isinstance(graph, dict) or not graph:
        return JSONResponse(status_code=400, content={"error": "这条档案没有工作流图，没法重跑"})
    instance = str(rec.get("instance") or "")
    tracker = next((t for t in TRACKERS if t.name == instance), None)
    if tracker is None:
        return JSONResponse(status_code=400, content={"error": f"没有实例「{instance}」"})

    payload = json.dumps({
        "prompt": graph,
        "client_id": tracker.client_id,
    }).encode("utf-8")
    req = urllib.request.Request(
        tracker.base_url.rstrip("/") + "/prompt",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        return JSONResponse(status_code=502, content={"error": f"ComfyUI 拒绝提交：{detail}"})
    except Exception as exc:
        return JSONResponse(status_code=502, content={"error": f"提交失败：{exc}"})

    new_id = data.get("prompt_id") or ""
    # 重跑成功后把原失败记录标成「已处理」（同放弃）——
    # 否则它还会挂在「最近失败」里，用户点了重跑却看不到变化。
    try:
        task_view.mark_dismissed(DISMISS_FILE, prompt_id)
    except Exception as exc:
        print(f"[worker] 标记重跑已处理失败: {exc}", flush=True)
    print(f"[worker] 重跑 {prompt_id[:8]} → {str(new_id)[:8]}（{instance}）", flush=True)
    return {"ok": True, "prompt_id": new_id, "instance": instance, "source_prompt_id": prompt_id}


@app.post("/input")
async def upload_input(request: Request, name: str = "", md5: str = "", instance: str = ""):
    """接收参考素材（图/视频/音频）并写入本机 ComfyUI 输入目录。

    成功判据（上传方与接收方一致才返回 ok=true）：
      - 文件确实落在目标 input 目录、存在且大小一致
      - 文件 md5 与上传方提供的 md5 一致（上传方不传则返回实测 md5 由上传方比对）
    """
    raw_name = os.path.basename(str(name or "").replace("\\", "/")).strip()
    if not raw_name or raw_name.startswith(".") or len(raw_name) > 180:
        return JSONResponse(status_code=400, content={"ok": False, "error": "非法文件名"})
    if not re.fullmatch(r"[A-Za-z0-9._\-\u4e00-\u9fa5]+", raw_name):
        return JSONResponse(status_code=400, content={"ok": False, "error": "文件名含不允许的字符"})
    ext = os.path.splitext(raw_name)[1].lower()
    if ext not in _INPUT_EXTS:
        return JSONResponse(status_code=400, content={"ok": False, "error": f"不支持的文件类型：{ext or '无扩展名'}"})
    expected = str(md5 or "").strip().lower()

    all_dirs = input_dirs_map()
    if not all_dirs:
        return JSONResponse(status_code=503, content={"ok": False, "error": "本机没有可用的 ComfyUI 输入目录"})
    if instance:
        picked = {d: info for d, info in all_dirs.items() if instance in info["instances"]}
        if not picked:
            return JSONResponse(status_code=400, content={"ok": False, "error": f"未知实例：{instance}"})
        dirs = picked
    else:
        dirs = all_dirs
    for d in dirs:
        ok, err = _probe_writable(d)
        if not ok:
            return JSONResponse(status_code=500, content={
                "ok": False, "error": f"输入目录不可写：{d}（{err}）", "dir": d})
    # 启动初始化检查结果也记一下
    for inst in (comfy_restart._instances() or {}):
        p = input_dir_for_instance(inst)
        if p:
            INPUT_DIR_STATUS.setdefault(inst, {})["dir"] = p
            INPUT_DIR_STATUS[inst]["writable"] = True

    first_dir = next(iter(dirs))
    token = secrets.token_hex(6)
    tmp = os.path.join(first_dir, f".cf-up-{token}.part")
    h = hashlib.md5()
    size = 0
    try:
        with open(tmp, "wb") as fh:
            async for chunk in request.stream():
                if not chunk:
                    continue
                size += len(chunk)
                if size > 4 * 1024 ** 3:
                    raise ValueError("文件超过 4GB 上限")
                h.update(chunk)
                fh.write(chunk)
    except Exception as exc:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return JSONResponse(status_code=400, content={"ok": False, "error": f"接收失败：{exc}"})
    if size == 0:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return JSONResponse(status_code=400, content={"ok": False, "error": "文件为空"})
    got = h.hexdigest()
    if expected and got != expected:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return JSONResponse(status_code=409, content={
            "ok": False, "error": "md5 与上传方不一致", "md5": got, "expected": expected})

    files = []
    try:
        for d, info in dirs.items():
            dest = os.path.join(d, raw_name)
            existed = False
            try:
                if os.path.isfile(dest) and os.path.getsize(dest) == size and _file_md5(dest) == got:
                    existed = True
            except Exception:
                existed = False
            if not existed:
                if d == first_dir:
                    os.replace(tmp, dest)
                else:
                    t2 = os.path.join(d, f".cf-up-{token}.part")
                    with open(tmp, "rb") as src, open(t2, "wb") as dst:
                        while True:
                            b = src.read(1024 * 1024)
                            if not b:
                                break
                            dst.write(b)
                    os.replace(t2, dest)
            files.append({"dir": d, "instances": info["instances"], "path": dest,
                          "bytes": size, "md5": got, "existed": existed})
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
    except Exception as exc:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return JSONResponse(status_code=500, content={"ok": False, "error": f"写入失败：{exc}"})

    # 写后校验：文件存在、大小一致、md5 一致
    for f in files:
        try:
            if not os.path.isfile(f["path"]):
                return JSONResponse(status_code=500, content={
                    "ok": False, "error": f"校验失败：文件不存在 {f['path']}"})
            real = _file_md5(f["path"])
            if real != got or os.path.getsize(f["path"]) != size:
                return JSONResponse(status_code=500, content={
                    "ok": False, "error": "校验失败：接收端 md5 不一致", "md5": real, "expected": got})
            f["md5"] = real
            f["verified"] = True
        except Exception as exc:
            return JSONResponse(status_code=500, content={"ok": False, "error": f"校验异常：{exc}"})

    print(f"[input] 上传 {raw_name} {size} bytes md5={got[:12]} -> {[f['dir'] for f in files]}", flush=True)
    return {"ok": True, "name": raw_name, "md5": got, "bytes": size, "files": files,
            "verified": True, "message": "已写入输入目录并校验 md5 一致"}


@app.get("/output")
def output_view(
    filename: str,
    subfolder: str = "",
    ftype: str = Query("output", alias="type"),
    instance: str = "",
    request: Request = None,
):
    """代理 ComfyUI 的 /view —— 让浏览器能预览/下载产物。

    产物文件只有 ComfyUI 自己知道在哪（output 目录下还分 video/、doujie/
    这些子目录），monitor 不碰文件系统，只把 ComfyUI 的 /view 原样转发出去。

    参数里的 instance 用来选 ComfyUI 实例（5060ti / 4070）——
    两个实例跑在不同端口，产物必须从跑出它的那个实例取。
    """
    from urllib.parse import urlencode

    # 安全：文件名与子目录都不允许路径穿越
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(400, "invalid filename")
    if ".." in subfolder or subfolder.startswith("/"):
        raise HTTPException(400, "invalid subfolder")

    tracker = next((t for t in TRACKERS if t.name == instance), None)
    if tracker is None and TRACKERS:
        tracker = TRACKERS[0]
    if tracker is None:
        raise HTTPException(503, "no comfy instance")

    qs = urlencode({"filename": filename, "subfolder": subfolder, "type": ftype})
    url = f"{tracker.base_url}/view?{qs}"

    # ⚠ 视频拖动时间轴靠 HTTP Range ——
    # 浏览器 seek 时会发 Range: bytes=N-M，必须原样转给 ComfyUI，
    # 并把它返回的 206 / Content-Range 原样带回去。
    # 少了这一步，视频能播但拖不动进度条。
    req_headers = {"User-Agent": "comfyfleet-monitor/1"}
    range_header = request.headers.get("range") if request is not None else None
    if range_header:
        req_headers["Range"] = range_header

    try:
        req = urllib.request.Request(url, headers=req_headers)
        try:
            opened = urllib.request.urlopen(req, timeout=90)
        except urllib.error.HTTPError as exc:
            # 206 是正常的部分内容，个别 urllib 版本会当错误处理
            if exc.code in (206, 416):
                opened = exc
            else:
                raise
        with opened as resp:
            body = resp.read()
            content_type = resp.headers.get("Content-Type") or "application/octet-stream"
            status = getattr(resp, "status", 200) or 200
            extra = {}
            for key in ("Content-Range", "Etag", "Last-Modified"):
                value = resp.headers.get(key)
                if value:
                    extra[key] = value
    except Exception as exc:
        raise HTTPException(502, f"comfy /view failed: {exc}")

    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=3600",
        "Content-Disposition": f'inline; filename="{filename}"',
    }
    headers.update(extra)
    return Response(
        content=body,
        status_code=status,
        media_type=content_type,
        headers=headers,
    )




@app.get("/history")
def history():
    """落盘的主机历史，转成曲线用的格式。

    服务端的内存时序在重启后会清空，但 worker 这边按小时落了盘，
    保留 7 天。这个接口把落盘数据转成和曲线一样的字段，
    让服务端重启也不丢历史。
    """
    minutes = min(10080, max(1, int(os.environ.get("CF_HISTORY_MINUTES", "60"))))
    # 点数上限：曲线用不着每秒一帧，均匀抽样到几百个点就够。
    # 一小时 3600 帧的 JSON 有几百 KB，服务端拉取容易超时。
    max_points = min(2000, max(10, int(os.environ.get("CF_HISTORY_POINTS", "360"))))
    since = time.time() * 1000 - minutes * 60 * 1000
    samples = read_host_samples(hours=max(1, minutes // 60 + 1))
    points = []
    for sample in samples:
        at = sample.get("at")
        if at is None:
            continue
        # 兼容秒与毫秒两种时间戳（历史文件里两种都可能有）
        if at < 1e11:
            at = at * 1000
        if at < since:
            continue
        host = sample.get("host") or {}
        cpu = host.get("cpu") or {}
        mem = host.get("memory") or {}
        temps = host.get("temps") or {}
        point = {
            "t": int(at),
            "cpu": cpu.get("total"),
            "mem": mem.get("percent"),
            # CPU 温度优先（装了 LibreHardwareMonitor 才有），
            # 没有就退回主板温度
            "cpuTemp": temps.get("cpu_max_c") or temps.get("max_c"),
            "boardTemp": temps.get("max_c"),
        }
        for i, gpu in enumerate(sample.get("gpus") or []):
            point[f"g{i}Util"] = gpu.get("util_pct")
            point[f"g{i}Temp"] = gpu.get("temp_c")
            point[f"g{i}Mem"] = gpu.get("mem_pct")
            point[f"g{i}Power"] = gpu.get("power_w")
        points.append(point)
    points.sort(key=lambda p: p["t"])

    # 均匀抽样到上限点数 —— 曲线画的是趋势，不需要每一帧
    if len(points) > max_points:
        stride = len(points) / float(max_points)
        sampled = [points[int(i * stride)] for i in range(max_points)]
        # 保留最后一个点，保证曲线末端是最新值
        if sampled and sampled[-1] is not points[-1]:
            sampled[-1] = points[-1]
        points = sampled

    return {"at": int(time.time() * 1000), "minutes": minutes,
            "total": len(points), "points": points}


def main():
    global SPEECH_URL

    parser = argparse.ArgumentParser(description="ComfyFleet 监控 worker")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=9760)
    parser.add_argument("--name", default=os.environ.get("COMPUTERNAME", "worker"))
    parser.add_argument("--comfy", action="append", default=[],
                        help="ComfyUI 实例，格式 名称=地址，可重复")
    parser.add_argument("--speech", default="", help="speech 服务的地址")
    parser.add_argument("--interval", type=float, default=2.0, help="采集间隔秒数")
    parser.add_argument("--serv", default=os.environ.get("CF_SERV_URL", ""),
                        help="serv 地址（任务管理在 serv；完成后档案上报给它入库）")
    args = parser.parse_args()

    STATE["name"] = args.name
    STATE["collect_interval"] = max(0.5, args.interval)
    STATE["serv_url"] = (args.serv or "").strip()
    SPEECH_URL = args.speech

    # worker 自动更新（serv 发版）：先检查上一轮更新是否成功（失败自动回退），
    # 再带主机标识登记并向 serv 查最新版本；有新版就下载、校验、切换并自重启。
    if STATE["serv_url"]:
        updater.startup_guard(STATE["serv_url"], STATE["name"])
        info = updater.register(STATE["serv_url"], STATE["name"])
        updater.on_started(STATE["serv_url"], STATE["name"])
        try:
            task_queue.recover_on_start(STATE["serv_url"], STATE["name"])
        except Exception:
            pass
        if updater.maybe_update(STATE["serv_url"], STATE["name"], info):
            return

    def on_task_done(record):
        """任务完成：档案永久落盘。"""
        path = save_task_record(record)
        if path:
            phases = "、".join(f"{k} {v.get('avg_s', 0):.1f}s"
                              for k, v in (record.get("phases") or {}).items())
            print(f"[worker] 任务档案已存 {record.get('prompt_id', '')[:8]} "
                  f"总耗时 {record.get('duration_s', 0):.1f}s | {phases}", flush=True)
        # 任务管理在 serv：把档案上报入库（失败只打日志，本地有落盘兜底）
        report_record_to_serv(record)
        # 如果这是 serv 任务队列领到的任务：上传产物并回报结果
        try:
            task_queue.on_comfy_done(record, STATE.get("serv_url") or "")
        except Exception:
            pass
        # 注：不在任务完成时清显存。改为拉到下一个任务时比较模型集合：
        # 相同模型复用显存缓存（不 /free），不同模型才清理（见 task_queue._claim_thread）。

    def on_task_failed(payload):
        """ComfyUI 执行失败：通知任务管理层清理活跃记录，避免该实例被永久跳过。"""
        try:
            task_queue.on_task_failed(payload, STATE.get("serv_url") or "")
        except Exception:
            pass

    for spec in args.comfy:
        name, _, url = spec.partition("=")
        if not url:
            name, url = spec, spec
        tracker = ComfyTracker(name, url, on_task_done=on_task_done)
        tracker.on_task_failed = on_task_failed
        # worker 重启时若队列里已有任务在跑，接回真实起点（task_start 不能从 0 重来）：
        #   1) 首选 serv 队列任务的 claimed_at（精确、与看板「已运行」一致）
        #   2) 其次本地上次落盘的活跃任务起点（跨版本重启也能恢复）
        #   3) 最后兜底落盘 GPU 日志的「本次开始忙」时刻
        tracker.recover_start_provider = (
            lambda pid=None: task_queue.start_for_prompt(pid) or find_recent_busy_start(hours=4))
        tracker.active_task_state_path = os.path.join(DATA_DIR, f"active-task-{name}.json")
        tracker.on_ws_open = (lambda t=tracker: _kick_object_info_probe(t))
        tracker.start()
        TRACKERS.append(tracker)
        print(f"[worker] ComfyUI {name} -> {url}", flush=True)

    _ensure_dirs()
    # 初始化阶段确认各 ComfyUI 实例 input 目录权限（参考素材上传落点）
    try:
        init_input_dirs()
    except Exception as exc:
        print(f"[input] 初始化输入目录检查失败: {exc}", flush=True)
    cleanup_old_logs()
    _WATCHDOG["at"] = time.time()
    threading.Thread(target=_refresh_loop, daemon=True).start()
    threading.Thread(target=_watchdog_loop, daemon=True).start()
    threading.Thread(target=_object_info_probe_loop, daemon=True).start()

    print(f"[worker] {args.name} 启动，监听 {args.host}:{args.port}", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
