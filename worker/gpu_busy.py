"""检测显卡上有没有 **Blender 渲染进程**在占卡。

背景（2026-12-24 实测踩到）：ComfyUI 的队列只看得到自己的任务。
同一张卡上 Blender 在渲染时，ComfyUI 队列是空的 —— worker 会以为「显卡空闲」，
上报闲置让 serv 派活过来，两个渲染抢同一张卡的显存
（4060 8G 尤其容易直接 OOM/假死）。

判定分两层：
  1. **在不在卡上**：列出每张卡的计算/图形进程，找进程名像 Blender 的。
     · Windows（WSL / 原生）：`nvidia-smi.exe --query-compute-apps=gpu_uuid,pid,process_name`
       ＋ `--query-gpu=index,uuid` 做 uuid→index 映射；
       驱动不支持 gpu_uuid 时退回解析 nvidia-smi 全量输出里的分卡进程表。
     · Linux（NVML）：`nvmlDeviceGetComputeRunningProcesses` / `...GraphicsRunningProcesses`。
  2. **渲没渲染**：Blender 打开着 UI 也会在卡上留个上下文，不能一看到就判忙。
     · Linux：直接用 NVML 给的**每进程显存**（usedGpuMemory）判阈值。
     · Windows：WDDM 不给每进程显存（显示 [N/A]），改用**该卡利用率**判：
       Cycles 渲染时利用率 90~100%，空闲 UI 一般 0~15%。
     两边都再加「连续命中 2 次才判忙、连续 3 次回落才判空闲」的迟滞，避免抖动。

对外接口：
  · `collect()`          —— 采集一次，返回整机的占卡状态（带迟滞）
  · `state_for(index)`   —— 某张卡当前是否被 Blender 占用
  · `instance_busy(inst, tracker, gpus)` —— 某个 ComfyUI 实例对应的卡是否被占
"""

import os
import platform
import shutil
import subprocess
import time

# 判定阈值（可用环境变量覆盖）
MIN_UTIL_PCT = float(os.environ.get("CF_BLENDER_BUSY_UTIL", "30") or 30)   # 该卡利用率 ≥ 这个值 → 渲染中
MIN_PROC_MEM_MB = int(os.environ.get("CF_BLENDER_BUSY_MEM_MB", "512") or 512)  # 该进程显存 ≥ 这个值 → 渲染中
MIN_MEM_GAP_MB = int(os.environ.get("CF_BLENDER_BUSY_MEM_GAP", "1000") or 1000)  # 比「没 Blender 时」的基线多占这么多 → 算在渲染
MIN_CPU_CORES = float(os.environ.get("CF_BLENDER_BUSY_CPU_CORES", "0.5") or 0.5)  # 所有 Blender 进程合计 CPU 增量 ≥0.5 核 → 真在渲染
HIT_TIMES = int(os.environ.get("CF_BLENDER_BUSY_HIT", "2") or 2)   # 连续命中几次才判忙
CLEAR_TIMES = int(os.environ.get("CF_BLENDER_BUSY_CLEAR", "3") or 3)  # 连续回落几次才判空闲

_BLENDER_NAMES = ("blender",)          # 进程名里带这些就算 Blender
_LINUX_SYS = platform.system().lower()  # 'linux' / 'windows'


def _is_wsl():
    """WSL 判定。

    WSL 里 NVML 只能看到 WSL 自己的进程，看不到 Windows 上的 Blender ——
    实测 dsh-host：NVML 只列出 1 个 WSL 进程，而 nvidia-smi.exe 能列出全部
    Windows 进程（含 blender.exe）。所以 WSL 下必须走 nvidia-smi.exe。
    """
    try:
        with open("/proc/version", "r", encoding="utf-8", errors="replace") as fh:
            if "microsoft" in fh.read().lower():
                return True
    except Exception:
        pass
    return False


_IS_WSL = _is_wsl()

try:
    import pynvml  # noqa: F401
except Exception:                      # 没装 pynvml 也能用（Windows 走 nvidia-smi.exe）
    pynvml = None


def _is_blender(name):
    nm = str(name or "").lower()
    return any(k in nm for k in _BLENDER_NAMES)


def _nvidia_smi_exe():
    exe = shutil.which("nvidia-smi.exe") or shutil.which("nvidia-smi") or ""
    if not exe and os.path.isfile("/mnt/c/Windows/System32/nvidia-smi.exe"):
        exe = "/mnt/c/Windows/System32/nvidia-smi.exe"
    return exe


def _run_smi(exe, args, timeout=8):
    try:
        r = subprocess.run([exe] + args, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    return r.stdout or ""


# ── Windows / 通用：nvidia-smi 进程表 ─────────────────────────────────────────

def _procs_by_smi_uuid(exe):
    """--query-compute-apps=gpu_uuid,pid,process_name + --query-gpu=index,uuid。"""
    gpu_txt = _run_smi(exe, ["--query-gpu=index,uuid", "--format=csv,noheader"])
    app_txt = _run_smi(exe, ["--query-compute-apps=gpu_uuid,pid,process_name", "--format=csv,noheader"])
    if not gpu_txt or not app_txt:
        return None
    uuid2idx = {}
    for line in gpu_txt.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            uuid2idx[parts[1]] = int(parts[0])
        except Exception:
            continue
    out = {}
    for line in app_txt.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 3:
            continue
        idx = uuid2idx.get(parts[0])
        if idx is None:
            continue
        try:
            pid = int(parts[1])
        except Exception:
            pid = 0
        out.setdefault(idx, []).append({"pid": pid, "name": parts[2]})
    return out or None


def _procs_by_smi_table(exe):
    """退回方案：解析 nvidia-smi 全量输出里的分卡进程表（行首就是 GPU 序号）。"""
    txt = _run_smi(exe, [])
    if not txt:
        return None
    out = {}
    cur_idx = None
    for line in txt.splitlines():
        s = line.strip()
        if s.startswith("+---") or not s.startswith("|"):
            continue
        # 进程表行： |  0   N/A  N/A   12236   C+G   C:\Windows\explorer.exe   N/A |
        parts = [x.strip() for x in s.strip("|").split("|")]
        if len(parts) < 6:
            continue
        if not parts[0].isdigit():
            continue
        cur_idx = int(parts[0])
        try:
            pid = int(parts[3])
        except Exception:
            continue
        out.setdefault(cur_idx, []).append({"pid": pid, "name": parts[5]})
    return out or None


_CPU_SAMPLE = {"at": 0.0, "cpu_s": 0.0}


def _blender_cpu_cores():
    """测所有 Blender 进程的合计 CPU 占用（单位：核）。

    Windows/WDDM 不给每进程显存（[N/A]），只靠「卡利用率」会把开着 UI 的
    Blender 误判成在渲染（实测 5060Ti 上 #351 正在跑，3 个 Blender UI 只是开着，
    10 秒 CPU 增量合计才 0.55 秒 ≈ 0.055 核；而 Cycles/EEVEE 渲染至少吃 0.5 核以上）。

    · Windows：PowerShell `Get-Process blender` 的 CPU 字段（累计 CPU 秒数），隔 1 秒作差
    · Linux：/proc/<pid>/stat 的 utime+stime 作差
    返回 None 表示测不到（此时退回其它判据）。
    """
    now = time.time()
    if _CPU_SAMPLE["at"] and (now - _CPU_SAMPLE["at"]) < 1.0:
        return _CPU_SAMPLE.get("cores")
    try:
        if _LINUX_SYS == "windows" or _IS_WSL:
            exe = shutil.which("powershell.exe") or "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
            script = ("$p=Get-Process blender -ErrorAction SilentlyContinue; "
                      "if($p){[double](($p|Measure-Object CPU -Sum).Sum)}else{0}")
            r = subprocess.run([exe, "-NoProfile", "-Command", script],
                               capture_output=True, text=True, timeout=8)
            if r.returncode == 0:
                cpu_s = float((r.stdout or "0").strip() or 0)
            else:
                cpu_s = None
        else:
            cpu_s = 0.0
            found = False
            for pid in os.listdir("/proc"):
                if not pid.isdigit():
                    continue
                try:
                    with open(f"/proc/{pid}/cmdline", "rb") as fh:
                        cmd = fh.read().decode("utf-8", "replace").lower()
                    if "blender" not in cmd:
                        continue
                    with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as fh:
                        s = fh.read().split()
                    cpu_s += (int(s[13]) + int(s[14])) / os.sysconf("SC_CLK_TCK")
                    found = True
                except Exception:
                    continue
            if not found:
                cpu_s = 0.0
        if cpu_s is not None and _CPU_SAMPLE["at"] and now > _CPU_SAMPLE["at"]:
            dt = now - _CPU_SAMPLE["at"]
            cores = max(0.0, (cpu_s - _CPU_SAMPLE["cpu_s"]) / dt) if dt > 0.2 else 0.0
            _CPU_SAMPLE["at"] = now
            _CPU_SAMPLE["cpu_s"] = cpu_s
            _CPU_SAMPLE["cores"] = cores
            return cores
        _CPU_SAMPLE["at"] = now
        _CPU_SAMPLE["cpu_s"] = cpu_s
        return None
    except Exception:
        return None


# ── Linux：NVML ───────────────────────────────────────────────────────────────

def _procs_by_nvml():
    if pynvml is None:
        return None
    out = {}
    try:
        pynvml.nvmlInit()
        for index in range(pynvml.nvmlDeviceGetCount()):
            handle = pynvml.nvmlDeviceGetHandleByIndex(index)
            for fn in (pynvml.nvmlDeviceGetComputeRunningProcesses,
                       pynvml.nvmlDeviceGetGraphicsRunningProcesses):
                try:
                    procs = fn(handle)
                except Exception:
                    continue
                for p in procs:
                    name = getattr(p, "processName", b"")
                    if isinstance(name, bytes):
                        name = name.decode(errors="replace")
                    mem = getattr(p, "usedGpuMemory", None)
                    out.setdefault(index, []).append({
                        "pid": int(getattr(p, "pid", 0) or 0),
                        "name": str(name or ""),
                        "mem_mb": int(mem // 1024 // 1024) if mem else 0,
                    })
    except Exception:
        return out or None
    return out or None


def gpu_processes():
    """每张卡上的进程：{gpu_index: [{pid, name, mem_mb?}]}；探测不到返回 {}。"""
    # WSL：NVML 看不到 Windows 进程，只能走 nvidia-smi.exe
    if _LINUX_SYS == "linux" and not _IS_WSL and pynvml is not None:
        got = _procs_by_nvml()
        if got:
            return got
    exe = _nvidia_smi_exe()
    if not exe:
        return {}
    got = _procs_by_smi_uuid(exe)
    if got:
        return got
    return _procs_by_smi_table(exe) or {}


# ── 状态机（带迟滞） ─────────────────────────────────────────────────────────

_STATE = {"busy": {}, "hits": {}, "misses": {}, "procs": {}, "mem_base": {}}


def _gpu_metrics(gpus):
    """按 GPU 索引取利用率与显存（来自采集器的 GPU 快照）。"""
    out = {}
    for i, g in enumerate(gpus or []):
        if not isinstance(g, dict):
            continue
        total = g.get("mem_total_mb") or 0
        used = g.get("mem_used_mb") or 0
        out[i] = {
            "util_pct": g.get("util_pct"),
            "mem_used_mb": used,
            "mem_total_mb": total,
            "mem_pct": round(used / total * 100, 1) if total else None,
        }
    return out


def collect(gpus=None, comfy_busy_by_gpu=None):
    """采集一次占卡状态，返回 {gpu_index: {busy, reason, pids, names, util_pct, mem_pct}}。

    ⚠ `comfy_busy_by_gpu`: {gpu_index: bool} —— 该卡上 ComfyUI 是否正在跑任务。
    **关键判据（2026-12-24 实测踩坑）**：如果 ComfyUI 自己就在跑（队列非空），
    那张卡的高利用率/高显存是 ComfyUI 造成的，绝不能归因给 Blender ——
    实测 dsh-host 上 5060Ti 正在跑 #351（175.9W），而三个 Blender 窗口只是开着 UI
    （10 秒 CPU 增量仅 0.19/0.22/0.14 秒），没有 `comfy_busy_by_gpu` 会把
    正常跑任务的卡误判成「Blender 占用」，直接卡死派单。
    """
    procs = gpu_processes()
    _STATE["procs"] = procs
    metrics = _gpu_metrics(gpus)
    comfy_busy_by_gpu = comfy_busy_by_gpu or {}
    result = {}
    for idx in sorted(set(list(procs.keys()) + list(metrics.keys()))):
        blender = [p for p in (procs.get(idx) or []) if _is_blender(p.get("name"))]
        m = metrics.get(idx) or {}
        util = m.get("util_pct")
        mem_pct = m.get("mem_pct")
        mem_used = int(m.get("mem_used_mb") or 0)
        busy = False
        why = ""
        if blender and not comfy_busy_by_gpu.get(idx):
            # Linux 有每进程显存 → 直接按显存判
            proc_mem = max([int(p.get("mem_mb") or 0) for p in blender] or [0])
            if proc_mem >= MIN_PROC_MEM_MB:
                busy, why = True, "blender_render"
            else:
                # Windows/WDDM 没有每进程显存。
                # ⚠ 关键（2026-12-25 实测）：Blender 可能是 **CPU 渲染**（Workbench/Cycles CPU），
                # 此时它 CPU 吃满但 GPU 利用率 1%/功耗 48W，根本不占显卡。
                # 因此「Blender 进程 CPU 活跃」不能作为 GPU 被占的判据 —— 之前正是这条
                # 把 5060ti 在 1%  utilization 时锁死，导致 #591 无法派活、误判卡死。
                # 正确判据：必须是该 **GPU 自身** 有实质负载 + 显存比无 Blender 基线明显增加。
                # （_blender_cpu_cores() 保留供诊断，但不参与 busy 判定。）
                if util is not None and util >= MIN_UTIL_PCT and mem_used and mem_used - int(_STATE["mem_base"].get(idx) or 0) >= MIN_MEM_GAP_MB:
                    busy, why = True, "blender_render"
        # 基线只在「未判忙」时记（判忙时更新会把当前高显存当基线，下一轮 diff 归零）
        if mem_used and not busy and not comfy_busy_by_gpu.get(idx):
            _STATE["mem_base"][idx] = mem_used
        # 迟滞：连续命中 HIT_TIMES 次才判忙；连续回落 CLEAR_TIMES 次才判空闲
        hits = _STATE["hits"]
        misses = _STATE["misses"]
        if busy:
            hits[idx] = hits.get(idx, 0) + 1
            misses[idx] = 0
            if hits[idx] >= HIT_TIMES:
                _STATE["busy"][idx] = {
                    "busy": True,
                    "reason": why or "blender_render",
                    "pids": [p.get("pid") for p in blender],
                    "names": [p.get("name") for p in blender],
                    "util_pct": util,
                    "mem_pct": mem_pct,
                    "at": int(time.time() * 1000),
                }
        else:
            misses[idx] = misses.get(idx, 0) + 1
            hits[idx] = 0
            if misses[idx] >= CLEAR_TIMES and idx in _STATE["busy"]:
                _STATE["busy"].pop(idx, None)
        cur = _STATE["busy"].get(idx)
        if cur:
            result[idx] = cur
    return result


def state_for(index, state=None):
    """某张卡当前是否被 Blender 占用（没有状态返回 None）。"""
    st = state if state is not None else _STATE["busy"]
    return st.get(index)


def instance_busy(inst, tracker, gpus=None, state=None):
    """某个 ComfyUI 实例对应的卡是不是被 Blender 占着。

    返回 {"busy": bool, "reason": str, ...}；判定不出显卡索引时按「不忙」处理
    （宁可少拦一次，也不要把整台机器的派单卡死）。
    """
    info = {"busy": False, "reason": ""}
    idx = None
    try:
        idx = tracker._gpu_index_for_instance() if tracker is not None else None
    except Exception:
        idx = None
    if idx is None:
        return info
    st = state if state is not None else _STATE["busy"]
    hit = st.get(idx)
    if not hit:
        return info
    info.update({
        "busy": True,
        "reason": hit.get("reason") or "blender_render",
        "gpu_index": idx,
        "pids": hit.get("pids") or [],
        "names": hit.get("names") or [],
        "util_pct": hit.get("util_pct"),
    })
    return info


def snapshot():
    """给 /metrics 用的整卡占卡状态。"""
    return {str(k): v for k, v in _STATE["busy"].items()}


def processes_snapshot():
    """最近一次采集到的各卡进程表：{gpu_index(int): [{pid, name, mem_mb?}]}。"""
    return dict(_STATE.get("procs") or {})


def busy_map():
    """最近一次判定的占卡状态（键是 int 显卡序号）：{gpu_index(int): {...}}。"""
    return dict(_STATE.get("busy") or {})
