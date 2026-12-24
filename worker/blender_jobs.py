"""Blender 渲染任务执行器（worker 侧，task_kind='blender'）。

职责（2026-12-24 主人需求）：
  1. 自动识别本机安装的 Blender（Windows 主机：/mnt/c、/mnt/d 下的 blender.exe；
     Linux 主机：PATH 里的 blender），并探测它的「默认产物存放目录」。
  2. 认领 serv 分派的 blender 任务：worker 以 instance='blender' 上报 idle-report，
     serv 只把 task_kind='blender' 的任务派给这个虚拟实例。
  3. 拉起 Blender：
     · Windows 主机（WSL worker）：写 Windows 批处理（GBK+CRLF），用
       Windows 计划任务 schtasks.exe /Create + /Run 拉起（真正脱离进程树）；
     · Linux 主机（dev 本机）：直接 subprocess 拉起（run.sh 包装，写 rc 文件）。
  4. 监控：轮询 rc 文件判断结束；期间统计输出目录里的帧数上报进度；
     「检测正在执行的渲染任务」= 进程扫描（Linux /proc；Windows tasklist.exe）。
  5. 渲染结束后自动把帧序列编码成 mp4：
     · 有 ffmpeg 就用 ffmpeg（Linux / r9000p WSL）；
     · 没有 ffmpeg（10600 WSL）就回退到 Blender VSE 编码（media_type='VIDEO'）。
  6. 把 mp4 通过 comfyui 同一条链路传回 serv（PUT /api/queue-tasks/<id>/artifact），
     serv 按 task.blender_dir 落到 artifacts/blender/<YYYYMMDD>-<NNNN>/。
  7. 渲染中途 worker 重启：活动作业落盘 blender-active.json，重启后接回监控与收尾。

prompt（作业单）字段：
  blend          .blend 文件路径（目标主机路径；Windows 主机可以是 D:\\... 或 /mnt/d/...）
  script         可选：Blender --python 脚本
  outdir         可选：帧输出目录；缺省=自动识别的主机 Blender 默认产物目录/comfyfleet-blender-<任务号>
  frames         可选：[start, end] 或 "1-120"
  resolution     可选：[w, h]（无 script 时经 --python-expr 生效）
  fps            可选：编码视频帧率，默认 24
  engine         可选：渲染引擎（如 BLENDER_WORKBENCH）
  white_model    可选：白模标记（无 script 时强制 Workbench 灰模 shading 设置）
  args           可选：额外 blender 参数数组
  timeout_s      可选：渲染超时秒数（默认 12 小时）
"""
import csv
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request

import task_queue  # 复用 _http

INSTANCE = "blender"

_LOCK = threading.Lock()
_ACTIVE = None            # 当前活动作业（job dict）
_DET_CACHE = {"at": 0.0, "val": None}
_SNAP_CACHE = {"at": 0.0, "val": None}
_RUN_CACHE = {"at": 0.0, "val": None}
_RECOVERED = {"done": False}


# ── 基础环境 ────────────────────────────────────────────────────────────

def _is_wsl():
    try:
        with open("/proc/version", "r", encoding="utf-8", errors="ignore") as fh:
            return "microsoft" in fh.read().lower()
    except Exception:
        return False


def _mode():
    """linux（本机原生） | wsl（WSL，调 Windows 侧 Blender） | windows（原生 Windows）"""
    if os.name == "nt":
        return "windows"
    return "wsl" if _is_wsl() else "linux"


def _worker_root():
    here = os.path.dirname(os.path.abspath(__file__))
    parent = os.path.dirname(here)
    return parent if os.path.basename(parent) == "releases" else here


def _data_dir():
    env = (os.environ.get("CF_WORKER_DATA") or "").strip()
    if env:
        return env
    return os.path.join(_worker_root(), "data")


def _state_path():
    return os.path.join(_data_dir(), "blender-active.json")


# ── 路径转换（WSL <-> Windows） ─────────────────────────────────────────

def _to_win_path(p):
    if not p:
        return p
    s = str(p)
    if os.name == "nt":
        return s
    if re.match(r"^[A-Za-z]:[\\/]", s):
        return s
    if s.startswith("/mnt/") and len(s) > 6 and s[5].isalpha() and s[6] == "/":
        rest = s[7:].replace("/", "\\")
        return f"{s[5].upper()}:\\{rest}"
    if s.startswith("/mnt/") and len(s) == 6 and s[5].isalpha():
        return f"{s[5].upper()}:\\"
    try:
        r = subprocess.run(["wslpath", "-w", s], capture_output=True, text=True, timeout=10)
        out = (r.stdout or "").strip()
        if out:
            return out
    except Exception:
        pass
    return s


def _to_wsl_path(p):
    if not p:
        return p
    s = str(p)
    if os.name == "nt":
        return s
    if s.startswith("/"):
        return s
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", s)
    if m:
        return "/mnt/" + m.group(1).lower() + "/" + m.group(2).replace("\\", "/")
    if s.startswith("\\\\"):
        try:
            r = subprocess.run(["wslpath", "-u", s], capture_output=True, text=True, timeout=10)
            out = (r.stdout or "").strip()
            if out:
                return out
        except Exception:
            pass
    return s


def _win_system32(name):
    p = "/mnt/c/Windows/System32/" + name
    if os.path.isfile(p):
        return p
    w = shutil.which(name)
    return w or p


def _win_tmp_wsl():
    """Windows 侧可写的临时目录（WSL 路径形态）。用于放 .bat / 日志 / rc 文件。"""
    env = (os.environ.get("CF_BLENDER_WIN_TMP") or "").strip()
    if env:
        return env
    user = os.environ.get("USER") or "fireabyss"
    cand = f"/mnt/c/Users/{user}/AppData/Local/Temp"
    if os.path.isdir(cand) and os.access(cand, os.W_OK):
        return cand
    for d in sorted(glob.glob("/mnt/c/Users/*")):
        t = os.path.join(d, "AppData", "Local", "Temp")
        if os.path.isdir(t) and os.access(t, os.W_OK):
            return t
    return "/mnt/c/Windows/Temp"


# ── 探测本机 Blender / 默认产物目录 ─────────────────────────────────────

def _find_blender():
    env = (os.environ.get("CF_BLENDER_EXE") or "").strip()
    if env and os.path.isfile(env):
        return env
    mode = _mode()
    if mode == "linux":
        w = shutil.which("blender")
        if w:
            return w
        for p in ("/usr/local/bin/blender", "/usr/bin/blender"):
            if os.path.isfile(p):
                return p
        for p in sorted(glob.glob("/var/opt/blender/*/blender")):
            if os.path.isfile(p):
                return p
        return ""
    if mode == "windows":
        w = shutil.which("blender")
        if w:
            return w
        for p in sorted(glob.glob(r"C:\Program Files\Blender Foundation\Blender *\blender.exe")):
            if os.path.isfile(p):
                return p
        for p in sorted(glob.glob(r"D:\Blender\blender-*-windows-x64\blender.exe")):
            if os.path.isfile(p):
                return p
        return ""
    # WSL：优先 Windows 侧 Blender（Windows 计划任务拉起）；没有再用 WSL 本机 blender
    cands = []
    for pat in (
        "/mnt/c/Program Files/Blender Foundation/Blender */blender.exe",
        "/mnt/d/Blender/blender-*-windows-x64/blender.exe",
        "/mnt/e/Blender/blender-*-windows-x64/blender.exe",
        "/mnt/d/Blender/*/blender.exe",
    ):
        cands.extend(sorted(glob.glob(pat)))
    try:
        r = subprocess.run([_win_system32("where.exe"), "blender"], capture_output=True, timeout=10)
        out = (r.stdout or b"").decode("gbk", "replace")
        for line in out.splitlines():
            line = line.strip()
            if line.lower().endswith("blender.exe") and os.path.isfile(line):
                cands.append(line)
    except Exception:
        pass
    if cands:
        return cands[0]
    w = shutil.which("blender")
    if w:
        return w
    for p in ("/usr/local/bin/blender", "/usr/bin/blender"):
        if os.path.isfile(p):
            return p
    return ""


def _blender_version(exe):
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, timeout=25)
        out = (r.stdout or b"").decode("utf-8", "replace") + (r.stderr or b"").decode("utf-8", "replace")
        m = re.search(r"Blender\s+([0-9][0-9A-Za-z.\-]*)", out)
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""


def _resolve_default_outdir(raw, mode):
    s = str(raw or "").strip().replace("\\", "/")
    if not s or s.startswith("//"):
        return ""
    if mode in ("wsl", "windows"):
        # Windows 上 Blender 默认 render.filepath 是 "/tmp\" → 归一化成 C:\tmp
        res = ("C:" + s.replace("/", "\\")) if s.startswith("/") else s.replace("/", "\\")
        res = res.rstrip("\\")
        if not res:
            return "C:\\"
        return res if len(res) > 3 else (res + "\\")
    return s.rstrip("/") or "/"


def _probe_default_outdir(exe, mode):
    expr = ("import bpy;print('CF_OUT='+bpy.context.scene.render.filepath);"
            "print('CF_PREF='+bpy.context.preferences.filepaths.render_output_directory)")
    try:
        r = subprocess.run([exe, "-b", "--factory-startup", "--python-expr", expr],
                           capture_output=True, timeout=90)
        out = (r.stdout or b"").decode("utf-8", "replace")
        m = re.search(r"CF_OUT=([^\r\n]*)", out)
        if m:
            return _resolve_default_outdir(m.group(1), mode)
    except Exception:
        pass
    return ""


def detect(force=False):
    """返回本机 Blender 探测结果（带 TTL 缓存）。"""
    now = time.time()
    if not force and _DET_CACHE["val"] and now - _DET_CACHE["at"] < 120:
        return _DET_CACHE["val"]
    mode = _mode()
    exe = _find_blender()
    val = {"installed": False, "mode": mode, "exe": "", "version": "", "default_outdir": "", "at": int(now * 1000)}
    if exe and os.path.isfile(exe):
        val["installed"] = True
        val["exe"] = exe
        val["version"] = _blender_version(exe)
        val["default_outdir"] = _probe_default_outdir(exe, mode)
    _DET_CACHE["val"] = val
    _DET_CACHE["at"] = now
    return val


# ── 检测正在执行的 Blender 渲染任务 ─────────────────────────────────────

def running_tasks(force=False):
    """本机正在执行的 Blender 渲染任务列表（只认带 -b / --background 的后台渲染，
    只开着 Blender UI 的进程不算）。带 8 秒缓存：Windows 侧要走 PowerShell，不能每轮都起。"""
    now = time.time()
    if not force and _RUN_CACHE["val"] is not None and now - _RUN_CACHE["at"] < 8:
        return _RUN_CACHE["val"]
    mode = _mode()
    out = []
    if mode == "linux":
        # 只认「程序名就是 blender」的进程（/proc/<pid>/comm）；不能拿整条 cmdline 里出现 blender
        # 来匹配 —— 实测 rsync 命令行里含 34-blender 路径也会被误判成 Blender 渲染任务。
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="ignore") as fh:
                    comm = fh.read().strip().lower()
                if "blender" not in comm:
                    continue
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    raw = fh.read()
                parts = [x.decode("utf-8", "replace") for x in raw.split(b"\0") if x]
                # 只把「后台渲染」算作渲染任务：带 -b / --background
                if not any(p in ("-b", "--background") for p in parts):
                    continue
                out.append({"pid": int(pid), "name": comm, "cmd": " ".join(parts)[:200]})
            except Exception:
                continue
    else:
        # WSL / Windows：Windows 进程不在 /proc 里；tasklist 只能给进程名、看不到命令行
        # → 用 PowerShell Win32_Process 取 CommandLine，只认带 -b / --background 的渲染任务。
        try:
            ps = ("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
                  if os.name != "nt" else "powershell.exe")
            code = ("Get-CimInstance Win32_Process -Filter \"Name='blender.exe'\" | "
                    "ForEach-Object { [string]$_.ProcessId + '|' + [string]$_.CommandLine }")
            r = subprocess.run([ps, "-NoProfile", "-Command", code], capture_output=True, timeout=30)
            txt = (r.stdout or b"").decode("gbk", "replace")
            for line in txt.splitlines():
                line = line.strip()
                if "|" not in line:
                    continue
                pid, _, cmdline = line.partition("|")
                cmdline = cmdline.strip()
                if not re.search(r'(^|[\s"])' + r'(-b|--background)' + r'($|[\s"])', cmdline):
                    continue
                out.append({"pid": pid.strip(), "name": "blender.exe", "cmd": cmdline[:200]})
        except Exception:
            pass
    _RUN_CACHE["val"] = out
    _RUN_CACHE["at"] = now
    return out


def snapshot():
    """worker /metrics 里的 blender 段（带 5 秒缓存，serv 每 3 秒拉一次）。"""
    now = time.time()
    if _SNAP_CACHE["val"] and now - _SNAP_CACHE["at"] < 5:
        return _SNAP_CACHE["val"]
    det = detect()
    with _LOCK:
        active = None
        if _ACTIVE:
            active = {"task_id": _ACTIVE.get("task_id"), "task_no": _ACTIVE.get("task_no"),
                      "outdir": _ACTIVE.get("outdir_wsl") or _ACTIVE.get("outdir_win") or "",
                      "started_at": _ACTIVE.get("started_at")}
    val = {
        "installed": bool(det.get("installed")),
        "mode": det.get("mode"),
        "exe": det.get("exe") or "",
        "version": det.get("version") or "",
        "default_outdir": det.get("default_outdir") or "",
        "running": running_tasks()[:10],
        "active": active,
        "at": int(now * 1000),
    }
    _SNAP_CACHE["val"] = val
    _SNAP_CACHE["at"] = now
    return val


# ── 作业单解析 / 命令构造 ───────────────────────────────────────────────

def _parse_prompt(task):
    p = task.get("prompt")
    if isinstance(p, str):
        try:
            p = json.loads(p)
        except Exception:
            p = {}
    return p if isinstance(p, dict) else {}


def _parse_frames(p):
    fr = p.get("frames")
    if fr is None and ("start_frame" in p or "end_frame" in p or "start" in p or "end" in p):
        fr = [p.get("start_frame", p.get("start")), p.get("end_frame", p.get("end"))]
    if fr is None:
        return None, None
    if isinstance(fr, str):
        m = re.match(r"^\s*(\d+)\s*-\s*(\d+)\s*$", fr)
        if m:
            return int(m.group(1)), int(m.group(2))
        try:
            v = int(fr)
            return v, v
        except Exception:
            return None, None
    if isinstance(fr, (list, tuple)) and len(fr) >= 2:
        try:
            return int(fr[0]), int(fr[1])
        except Exception:
            return None, None
    return None, None


def _build_expr(p, white_model, resolution, fps):
    """无 script 模式：通过 --python-expr 设置白模灰模 shading / 分辨率 / 帧率。"""
    bits = []
    if resolution:
        try:
            w, h = int(resolution[0]), int(resolution[1])
            bits.append(f"sc.render.resolution_x={w};sc.render.resolution_y={h};sc.render.resolution_percentage=100")
        except Exception:
            pass
    if fps:
        try:
            bits.append(f"sc.render.fps={int(fps)}")
        except Exception:
            pass
    if white_model:
        bits.append("sc.render.engine='BLENDER_WORKBENCH'")
        bits.append("sh=sc.display.shading;sh.light='STUDIO';sh.color_type='SINGLE';"
                    "sh.single_color=(0.72,0.72,0.72);sh.show_shadows=True;sh.show_cavity=True")
    if not bits:
        return ""
    return "import bpy;sc=bpy.context.scene;" + ";".join(bits)


def _quote_win_arg(a):
    a = str(a)
    if a == "":
        return '""'
    if any(c in a for c in ' \t"&|<>^()%'):
        return '"' + a.replace('"', '""') + '"'
    return a


def _quote_win_path(p):
    p = str(p)
    if any(c in p for c in ' \t&|<>^()%'):
        return '"' + p + '"'
    return p


def _make_job(task):
    """把任务整理成可落盘的 job dict（全部为字符串/数字，便于 JSON 持久化）。"""
    p = _parse_prompt(task)
    det = detect()
    mode = det.get("mode") or _mode()
    win_like = mode in ("wsl", "windows")
    task_id = task.get("id")
    task_no = task.get("task_no") or task.get("number") or task_id
    exe = str(p.get("blender") or "").strip() or det.get("exe") or ""
    blend = str(p.get("blend") or p.get("blend_file") or "").strip()
    script = str(p.get("script") or p.get("python") or "").strip()
    outdir_in = str(p.get("outdir") or "").strip()
    white = bool(p.get("white_model"))
    engine = str(p.get("engine") or "").strip()
    resolution = p.get("resolution")
    fps = p.get("fps")
    try:
        fps = int(float(fps)) if fps not in (None, "") else 24
    except Exception:
        fps = 24
    start, end = _parse_frames(p)
    extra_args = [str(x) for x in (p.get("args") or [])] if isinstance(p.get("args"), list) else []
    timeout_s = p.get("timeout_s")
    try:
        timeout_s = int(timeout_s) if timeout_s not in (None, "") else 12 * 3600
    except Exception:
        timeout_s = 12 * 3600

    if not exe or not os.path.isfile(exe):
        raise RuntimeError("本机没有可用的 Blender 可执行文件（未安装或路径不可见）")
    if not blend and not script:
        raise RuntimeError("作业单缺 blend / script：至少给一个 .blend 或 --python 脚本")

    # outdir：缺省 = 主机 Blender 默认产物目录/comfyfleet-blender-<任务号>
    if not outdir_in:
        base = det.get("default_outdir") or ("C:\\tmp" if win_like else tempfile.gettempdir())
        if win_like:
            outdir_in = base.rstrip("\\/") + "\\comfyfleet-blender-" + str(task_no)
        else:
            outdir_in = os.path.join(base, f"comfyfleet-blender-{task_no}")

    if win_like:
        workdir_wsl = os.path.join(_win_tmp_wsl(), "comfyfleet-blender", str(task_no))
        outdir_wsl = _to_wsl_path(outdir_in)
        outdir_win = _to_win_path(outdir_in)
        blend_wsl = _to_wsl_path(blend) if blend else ""
        blend_win = _to_win_path(blend) if blend else ""
        script_wsl = _to_wsl_path(script) if script else ""
        script_win = _to_win_path(script) if script else ""
        exe_win = _to_win_path(exe)
        os.makedirs(workdir_wsl, exist_ok=True)
        try:
            os.makedirs(outdir_wsl, exist_ok=True)
        except Exception as exc:
            raise RuntimeError(f"创建输出目录失败（{outdir_wsl}）：{exc}")
        job = {
            "task_id": task_id, "task_no": task_no, "win_like": True,
            "workdir_wsl": workdir_wsl, "workdir_win": _to_win_path(workdir_wsl),
            "outdir_wsl": outdir_wsl, "outdir_win": outdir_win,
            "exe_wsl": exe, "exe_win": exe_win,
            "blend_wsl": blend_wsl, "blend_win": blend_win,
            "script_wsl": script_wsl, "script_win": script_win,
            "log_wsl": os.path.join(workdir_wsl, "render.log"),
            "log_win": _to_win_path(os.path.join(workdir_wsl, "render.log")),
            "rc_wsl": os.path.join(workdir_wsl, "rc.txt"),
            "rc_win": _to_win_path(os.path.join(workdir_wsl, "rc.txt")),
            "bat_wsl": os.path.join(workdir_wsl, "run.bat"),
            "bat_win": _to_win_path(os.path.join(workdir_wsl, "run.bat")),
            "schtask": f"ComfyFleetBlender_{task_no}",
        }
    else:
        workdir = os.path.join(_data_dir(), "blender", str(task_no))
        os.makedirs(workdir, exist_ok=True)
        outdir_wsl = _to_wsl_path(outdir_in) if outdir_in.startswith("/") else outdir_in
        try:
            os.makedirs(outdir_wsl, exist_ok=True)
        except Exception as exc:
            raise RuntimeError(f"创建输出目录失败（{outdir_wsl}）：{exc}")
        job = {
            "task_id": task_id, "task_no": task_no, "win_like": False,
            "workdir_wsl": workdir, "workdir_win": "",
            "outdir_wsl": outdir_wsl, "outdir_win": "",
            "exe_wsl": exe, "exe_win": "",
            "blend_wsl": blend, "blend_win": "",
            "script_wsl": script, "script_win": "",
            "log_wsl": os.path.join(workdir, "render.log"),
            "log_win": "",
            "rc_wsl": os.path.join(workdir, "rc.txt"),
            "rc_win": "",
            "bat_wsl": os.path.join(workdir, "run.sh"),
            "bat_win": "",
            "schtask": "",
        }
    job.update({
        "white_model": white, "engine": engine, "resolution": resolution if isinstance(resolution, list) else [],
        "fps": fps, "start": start, "end": end, "extra_args": extra_args, "timeout_s": timeout_s,
        "started_at": time.time(),
    })
    # 派生字段：script 模式 / 引擎 / python-expr / 帧前缀
    job["script_mode"] = bool(script)
    job["expr"] = "" if job["script_mode"] else _build_expr(p, white, job["resolution"], fps)
    job["pattern"] = ""
    return job


def _frame_prefix_name(job):
    """无 script 模式的输出前缀：frame_####（Blender -o 的 # 会被替换成帧号）。"""
    if job.get("win_like"):
        return job["outdir_win"].rstrip("\\") + "\\frame_####"
    return job["outdir_wsl"].rstrip("/") + "/frame_####"


def _launch(job):
    """启动渲染（Windows 计划任务 / Linux run.sh），返回 schtask 名或 pid。"""
    if job.get("win_like"):
        # ── Windows 侧：写 GBK+CRLF 批处理，再用 schtasks 拉起 ──
        args = []
        if job["blend_win"]:
            args += ["-b", job["blend_win"]]
        else:
            args += ["-b"]
        if job["script_win"]:
            args += ["--python", job["script_win"]]
        else:
            if job["engine"]:
                args += ["-E", job["engine"]]
            args += ["-o", _frame_prefix_name(job), "-F", "PNG"]
            if job["start"] is not None:
                args += ["-s", str(job["start"])]
            if job["end"] is not None:
                args += ["-e", str(job["end"])]
            if job["expr"]:
                args += ["--python-expr", job["expr"]]
            args += ["-a"]
        args += job.get("extra_args") or []
        cmdline = " ".join([_quote_win_arg(job["exe_win"])] + [_quote_win_arg(a) for a in args])
        lines = [
            "@echo off",
            f'cd /d "{job["workdir_win"]}"',
            f'set CF_BLENDER_OUTDIR={job["outdir_win"]}',
            f'set CF_BLENDER_WHITE={"1" if job["white_model"] else "0"}',
            f'set CF_BLENDER_TASK={job["task_no"]}',
            f'{cmdline} > "{job["log_win"]}" 2>&1',
            f'echo %ERRORLEVEL% > "{job["rc_win"]}"',
        ]
        text = "\r\n".join(lines) + "\r\n"
        with open(job["bat_wsl"], "wb") as fh:
            fh.write(text.encode("gbk", "replace"))
        st = _win_system32("schtasks.exe")
        try:
            r1 = subprocess.run([st, "/Create", "/TN", job["schtask"], "/TR", job["bat_win"],
                                 "/SC", "ONCE", "/ST", "00:00", "/F"], capture_output=True, timeout=60)
            if r1.returncode != 0:
                raise RuntimeError("schtasks /Create 失败: " +
                                   (r1.stdout or b"").decode("gbk", "replace")[-200:]
                                   + (r1.stderr or b"").decode("gbk", "replace")[-200:])
            r2 = subprocess.run([st, "/Run", "/TN", job["schtask"]], capture_output=True, timeout=60)
            if r2.returncode != 0:
                raise RuntimeError("schtasks /Run 失败: " +
                                   (r2.stdout or b"").decode("gbk", "replace")[-200:]
                                   + (r2.stderr or b"").decode("gbk", "replace")[-200:])
        except Exception:
            try:
                subprocess.run([st, "/Delete", "/TN", job["schtask"], "/F"], capture_output=True, timeout=30)
            except Exception:
                pass
            raise
        return {"schtask": job["schtask"]}
    # ── Linux 本机：写 run.sh 用子进程跑（start_new_session 脱离）──
    args = [job["exe_wsl"]]
    if job["blend_wsl"]:
        args += ["-b", job["blend_wsl"]]
    else:
        args += ["-b"]
    if job["script_wsl"]:
        args += ["--python", job["script_wsl"]]
    else:
        if job["engine"]:
            args += ["-E", job["engine"]]
        args += ["-o", _frame_prefix_name(job), "-F", "PNG"]
        if job["start"] is not None:
            args += ["-s", str(job["start"])]
        if job["end"] is not None:
            args += ["-e", str(job["end"])]
        if job["expr"]:
            args += ["--python-expr", job["expr"]]
        args += ["-a"]
    args += job.get("extra_args") or []
    cmd = " ".join(shlex.quote(str(a)) for a in args)
    sh = "#!/bin/sh\ncd " + shlex.quote(job["workdir_wsl"]) + "\n" + \
         "export CF_BLENDER_OUTDIR=" + shlex.quote(job["outdir_wsl"]) + "\n" + \
         "export CF_BLENDER_WHITE=" + ("1" if job["white_model"] else "0") + "\n" + \
         "export CF_BLENDER_TASK=" + shlex.quote(str(job["task_no"])) + "\n" + \
         cmd + " > " + shlex.quote(job["log_wsl"]) + " 2>&1\n" + \
         "echo $? > " + shlex.quote(job["rc_wsl"]) + "\n"
    with open(job["bat_wsl"], "w", encoding="utf-8", newline="\n") as fh:
        fh.write(sh)
    os.chmod(job["bat_wsl"], 0o755)
    proc = subprocess.Popen(["/bin/sh", job["bat_wsl"]], start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"pid": proc.pid}


def _frame_files(outdir_wsl):
    if not outdir_wsl or not os.path.isdir(outdir_wsl):
        return []
    out = []
    for name in os.listdir(outdir_wsl):
        low = name.lower()
        if low.endswith(".png") or low.endswith(".jpg") or low.endswith(".jpeg"):
            out.append(os.path.join(outdir_wsl, name))
    try:
        out.sort(key=lambda x: [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", os.path.basename(x))])
    except Exception:
        out.sort()
    return out


def _png_size(path):
    try:
        with open(path, "rb") as fh:
            head = fh.read(24)
        if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
            import struct
            w, h = struct.unpack(">II", head[16:24])
            return int(w), int(h)
    except Exception:
        pass
    return 0, 0


def _encode_ffmpeg(frames, fps, out_mp4):
    """用 ffmpeg 把帧序列编码成 mp4（帧名任意：建临时符号链接序列）。"""
    ff = shutil.which("ffmpeg") or ("/usr/bin/ffmpeg" if os.path.isfile("/usr/bin/ffmpeg") else "")
    if not ff:
        return False, "找不到 ffmpeg"
    tmp = tempfile.mkdtemp(prefix="cf-blender-encode-")
    try:
        width = max(5, len(str(len(frames))))
        for i, f in enumerate(frames, 1):
            dst = os.path.join(tmp, f"{i:0{width}d}" + (os.path.splitext(f)[1].lower() or ".png"))
            try:
                os.symlink(os.path.abspath(f), dst)
            except Exception:
                shutil.copyfile(f, dst)
        files = [x for x in os.listdir(tmp) if not x.startswith(".")]
        ext = os.path.splitext(frames[0])[1].lower() or ".png"
        pattern = os.path.join(tmp, f"%0{width}d{ext}")
        cmd = [ff, "-y", "-loglevel", "error", "-framerate", str(fps), "-i", pattern,
               "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_mp4]
        r = subprocess.run(cmd, capture_output=True, timeout=1800)
        if r.returncode != 0 or not os.path.isfile(out_mp4) or os.path.getsize(out_mp4) == 0:
            err = (r.stderr or b"").decode("utf-8", "replace")[-300:]
            return False, f"ffmpeg 编码失败（rc={r.returncode}）：{err}"
        return True, ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


_VSE_SCRIPT = """import bpy, os, sys, json
argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
cfg = json.load(open(argv[0], "r", encoding="utf-8"))
frames = cfg.get("frames") or []
fps = int(cfg.get("fps") or 24)
out = cfg["out"]
sc = bpy.context.scene
se = sc.sequence_editor_create()
st = se.strips.new_image(name="frames", filepath=frames[0], channel=1, frame_start=1)
for f in frames[1:]:
    st.elements.append(os.path.basename(f))
sc.frame_start = 1
sc.frame_end = len(frames)
sc.render.fps = fps
try:
    img = bpy.data.images.load(frames[0])
    sc.render.resolution_x, sc.render.resolution_y = int(img.size[0]), int(img.size[1])
except Exception:
    pass
sc.render.resolution_percentage = 100
sc.render.image_settings.media_type = 'VIDEO'
sc.render.image_settings.file_format = 'FFMPEG'
sc.render.ffmpeg.format = 'MPEG4'
sc.render.ffmpeg.codec = 'H264'
sc.render.ffmpeg.constant_rate_factor = 'HIGH'
sc.render.filepath = out
bpy.ops.render.render(animation=True)
print("CF_VSE_DONE=" + str(os.path.exists(out)))
"""


def _encode_vse(job, frames, fps, out_mp4_wsl):
    """无 ffmpeg 时用 Blender 自带 VSE 编码（Blender 5.2 需先切 media_type=VIDEO）。"""
    wd = job["workdir_wsl"]
    enc_wsl = os.path.join(wd, "encode.py")
    cfg_wsl = os.path.join(wd, "encode.json")
    with open(enc_wsl, "w", encoding="utf-8") as fh:
        fh.write(_VSE_SCRIPT)
    win_like = job.get("win_like")
    if win_like:
        frames_cfg = [_to_win_path(f) for f in frames]
        out_cfg = _to_win_path(out_mp4_wsl)
        enc_arg = _to_win_path(enc_wsl)
        cfg_arg = _to_win_path(cfg_wsl)
        # 从 WSL 起 Windows blender.exe：可执行文件必须用 WSL 路径（/mnt/...），
        # 传给它的参数用 Windows 路径（Windows 进程不认 /mnt）
        exe = job["exe_wsl"]
    else:
        frames_cfg = frames
        out_cfg = out_mp4_wsl
        enc_arg = enc_wsl
        cfg_arg = cfg_wsl
        exe = job["exe_wsl"]
    with open(cfg_wsl, "w", encoding="utf-8") as fh:
        json.dump({"frames": frames_cfg, "fps": int(fps), "out": out_cfg}, fh, ensure_ascii=False)
    cmd = [exe, "-b", "--factory-startup", "--python", enc_arg, "--", cfg_arg]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=1800)
    except Exception as exc:
        return False, f"Blender VSE 编码异常：{exc}"
    out_txt = (r.stdout or b"").decode("utf-8", "replace") + (r.stderr or b"").decode("utf-8", "replace")
    if "CF_VSE_DONE=True" not in out_txt and not (os.path.isfile(out_mp4_wsl) and os.path.getsize(out_mp4_wsl) > 0):
        return False, f"Blender VSE 编码失败：{out_txt[-300:]}"
    if not os.path.isfile(out_mp4_wsl) or os.path.getsize(out_mp4_wsl) == 0:
        return False, "Blender VSE 编码后没有产物"
    return True, ""


def _encode(job, frames):
    fps = int(job.get("fps") or 24)
    out_mp4_wsl = os.path.join(job["workdir_wsl"], "blender_out.mp4")
    try:
        if os.path.isfile(out_mp4_wsl):
            os.remove(out_mp4_wsl)
    except Exception:
        pass
    ok, err = _encode_ffmpeg(frames, fps, out_mp4_wsl)
    if ok:
        return out_mp4_wsl, ""
    ok2, err2 = _encode_vse(job, frames, fps, out_mp4_wsl)
    if ok2:
        return out_mp4_wsl, ""
    return "", (err + "；" + err2)[:900]


def _upload_artifact(serv, task_id, path, name, filename, kind="video"):
    if not serv:
        return False, "no serv url"
    q = urllib.parse.urlencode({"name": name, "filename": filename, "kind": kind})
    url = serv.rstrip("/") + f"/api/queue-tasks/{int(task_id)}/artifact?{q}"
    try:
        with open(path, "rb") as fh:
            blob = fh.read()
    except Exception as exc:
        return False, f"读产物失败：{exc}"
    try:
        req = urllib.request.Request(url, data=blob,
                                     headers={"Content-Type": "application/octet-stream"}, method="PUT")
        with urllib.request.urlopen(req, timeout=300) as r:
            r.read()
        return True, ""
    except Exception as exc:
        return False, f"上传产物失败：{exc}"


def _report(serv, task_id, ok, error="", artifacts=None):
    if not serv or not task_id:
        return
    payload = {"ok": bool(ok), "error": str(error or "")[:800]}
    if artifacts is not None:
        payload["artifacts"] = artifacts
    try:
        task_queue._http(serv, f"/api/queue-tasks/{int(task_id)}/result", payload, timeout=30)
    except Exception as exc:
        print(f"[blender] 上报结果失败: {exc}", flush=True)


def _progress(serv, task_id, message):
    if not serv or not task_id:
        return
    try:
        task_queue._http(serv, "/api/worker/queue-progress",
                         {"task_id": int(task_id), "message": str(message)[:380]}, timeout=10)
    except Exception:
        pass


def _cleanup_win_task(job):
    if not job.get("win_like") or not job.get("schtask"):
        return
    try:
        subprocess.run([_win_system32("schtasks.exe"), "/Delete", "/TN", job["schtask"], "/F"],
                       capture_output=True, timeout=30)
    except Exception:
        pass


def _rc_value(job):
    try:
        with open(job["rc_wsl"], "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read().strip()
        m = re.search(r"-?\d+", txt)
        return int(m.group(0)) if m else -1
    except Exception:
        return None


def _log_tail(job, limit=400):
    try:
        with open(job["log_wsl"], "rb") as fh:
            raw = fh.read()
        return raw[-limit:].decode("utf-8", "replace").replace("\r", "")
    except Exception:
        return ""


def _finalize(serv, job, rc, frames):
    """渲染结束：编码 → 上传 → 上报 result。"""
    task_id = job.get("task_id")
    task_no = job.get("task_no") or task_id
    tail = _log_tail(job)
    if rc != 0:
        _report(serv, task_id, False,
                f"Blender 渲染失败（rc={rc}）日志尾部：{tail[-400:]}")
        return
    if not frames:
        _report(serv, task_id, False,
                f"Blender 渲染结束但没有产出帧（outdir={job.get('outdir_wsl') or job.get('outdir_win')}）；日志尾部：{tail[-300:]}")
        return
    _progress(serv, task_id, f"Blender 渲染完成（{len(frames)} 帧），开始编码 mp4")
    out_mp4, err = _encode(job, frames)
    if not out_mp4:
        _report(serv, task_id, False, "帧编码视频失败：" + str(err)[:600])
        return
    safe_name = f"blender_{task_no}.mp4".replace("/", "_")
    ok, werr = _upload_artifact(serv, task_id, out_mp4, safe_name, safe_name, kind="video")
    if not ok:
        _report(serv, task_id, False, werr)
        return
    _report(serv, task_id, True, "")


def _count_frames(job):
    return len(_frame_files(job.get("outdir_wsl") or ""))


def _run_job(serv, job):
    """主线程：启动 → 监控 → 收尾。"""
    global _ACTIVE
    task_id = job.get("task_id")
    try:
        if not job.get("started"):
            launched = _launch(job)
            job["started"] = True
            job.update(launched)
            # 落盘活动作业（worker 重启后可接回）
            try:
                os.makedirs(_data_dir(), exist_ok=True)
                tmp = _state_path() + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(job, fh, ensure_ascii=False)
                os.replace(tmp, _state_path())
            except Exception:
                pass
            _progress(serv, task_id, "Blender 渲染已启动")
        # 监控循环
        t0 = time.time()
        last_report = 0.0
        timeout_s = int(job.get("timeout_s") or 12 * 3600)
        while True:
            rc = _rc_value(job)
            if rc is not None:
                break
            now = time.time()
            if now - t0 > timeout_s:
                _report(serv, task_id, False, f"Blender 渲染超时（>{timeout_s}s），已放弃等待")
                _cleanup_win_task(job)
                return
            if now - last_report >= 5:
                n = _count_frames(job)
                _progress(serv, task_id, f"Blender 渲染中：已出 {n} 帧")
                last_report = now
            # Linux 模式：进程没了但 rc 还没写 → 等 2 秒兜底读一次
            if not job.get("win_like") and job.get("pid"):
                try:
                    os.kill(int(job["pid"]), 0)
                except Exception:
                    time.sleep(1.0)
                    if _rc_value(job) is None:
                        _report(serv, task_id, False,
                                f"Blender 进程已退出但没有写 rc（日志尾部：{_log_tail(job)[-200:]}）")
                        return
            time.sleep(1.0)
        rc = _rc_value(job)
        frames = _frame_files(job.get("outdir_wsl") or "")
        # 只收本次作业开始之后产出的帧（避免 outdir 里历史帧混进来）
        try:
            _st = float(job.get("started_at") or 0)
            if _st > 0 and frames:
                _new = [f for f in frames if os.path.getmtime(f) >= _st - 5]
                if _new:
                    frames = _new
        except Exception:
            pass
        _finalize(serv, job, rc if rc is not None else -1, frames)
    except Exception as exc:
        _report(serv, task_id, False, f"Blender 任务执行异常：{exc}")
    finally:
        _cleanup_win_task(job)
        try:
            if os.path.isfile(_state_path()):
                os.remove(_state_path())
        except Exception:
            pass
        with _LOCK:
            _ACTIVE = None


def _recover(serv):
    """worker 重启后接回上次没结束的 Blender 作业（Windows 计划任务 / 子进程仍在跑）。"""
    if _RECOVERED["done"]:
        return
    _RECOVERED["done"] = True
    path = _state_path()
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            job = json.load(fh)
    except Exception:
        try:
            os.remove(path)
        except Exception:
            pass
        return
    if not isinstance(job, dict) or not job.get("task_id"):
        try:
            os.remove(path)
        except Exception:
            pass
        return
    job["started"] = True
    print(f"[blender] 接回未结束的作业 task#{job.get('task_no') or job.get('task_id')}", flush=True)
    global _ACTIVE
    with _LOCK:
        _ACTIVE = job
    threading.Thread(target=_run_job, args=(serv or "", job), daemon=True).start()


def claim_and_submit(serv, worker_name):
    """主循环每轮调用（非阻塞）：本机有 Blender 且空闲 → 以 instance='blender' 上报闲置 → 领任务执行。"""
    global _ACTIVE
    if os.environ.get("CF_NO_CLAIM") == "1":
        return
    if not serv:
        return
    _recover(serv)
    with _LOCK:
        if _ACTIVE:
            return
    det = detect()
    if not det.get("installed"):
        return
    # 本机已有 Blender 渲染进程在跑（外部任务/我们的旧作业）→ 不接新任务
    try:
        if running_tasks():
            return
    except Exception:
        pass
    try:
        data = task_queue._http(serv, "/api/worker/idle-report", {
            "worker": worker_name, "instance": INSTANCE,
            "gpu_model": "Blender " + str(det.get("version") or ""),
            "vram_gb": 0, "cuda": "", "port": 0,
        }, timeout=15)
    except Exception as exc:
        print(f"[blender] 上报闲置失败: {exc}", flush=True)
        return
    task = (data or {}).get("task")
    if not task:
        return
    try:
        job = _make_job(task)
    except Exception as exc:
        _report(serv, task.get("id"), False, f"解析 Blender 作业单失败：{exc}")
        return
    with _LOCK:
        if _ACTIVE:
            return
        _ACTIVE = job
    no = str(task.get("number") or str(task.get("task_no") or task.get("id") or "0").zfill(3))
    print(f"[blender] 领到 Blender 渲染任务 #{no}（{job.get('blend_win') or job.get('blend_wsl') or '无 blend'}）", flush=True)
    threading.Thread(target=_run_job, args=(serv, job), daemon=True).start()
