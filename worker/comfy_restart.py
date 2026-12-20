"""ComfyUI 重启执行器（worker 侧）。

流程：web 提交重启申请 → serv 记录 pending 指令 → worker 轮询
GET /api/worker/commands 领取 → 本模块执行：
  1) 用启动参数（来自 serv 的 comfy_launch_configs 版本）停掉端口上的旧 ComfyUI 进程
  2) 在实例目录下用同一 Python 重新启动 main.py（输出写 logs/comfy_<instance>.log）
  3) 轮询 /system_stats 等待就绪（最多 180 秒）
  4) POST /api/worker/commands/status 上报 running / done / failed

实例目录与 CUDA_VISIBLE_DEVICES 来自 worker/comfy_instances.json（本地环境相关，不进发布包）：
  {"5060ti": {"dir": "E:\\\\02-5060ti", "cuda": "1"},
   "4070":   {"dir": "E:\\\\01-4070",  "cuda": "0"}}
"""
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def _is_wsl():
    try:
        with open("/proc/version", "r", encoding="utf-8") as fh:
            return "microsoft" in fh.read().lower()
    except Exception:
        return False


def _win_exe(name):
    """Windows 系统命令路径（WSL 里 taskkill.exe / netstat.exe 不在 PATH）。"""
    if os.name == "nt":
        return name
    for p in (f"/mnt/c/Windows/System32/{name}", shutil.which(name)):
        if p and os.path.isfile(p):
            return p
    return name


def _worker_root():
    """worker 根目录（放 comfy_instances.json 的地方）。"""
    if os.path.basename(HERE) == "worker":
        return HERE
    return os.path.dirname(os.path.dirname(HERE))


def _instances():
    for p in (os.path.join(_worker_root(), "comfy_instances.json"),
              os.path.join(HERE, "comfy_instances.json")):
        try:
            with open(p, "r", encoding="utf-8") as fh:
                d = json.load(fh)
                if isinstance(d, dict):
                    return d
        except Exception:
            continue
    return {}


def _split_args(args_str):
    try:
        return shlex.split(args_str, posix=False)
    except Exception:
        return str(args_str or "").split()


def _port_from(args, default=8188):
    for i, a in enumerate(args):
        if a == "--port" and i + 1 < len(args):
            try:
                return int(args[i + 1])
            except Exception:
                pass
        if a.startswith("--port="):
            try:
                return int(a.split("=", 1)[1])
            except Exception:
                pass
    return default


def _pids_on_port(port):
    pids = set()
    try:
        import psutil
        for c in psutil.net_connections(kind="tcp"):
            if c.status == "LISTEN" and c.laddr and c.laddr.port == port and c.pid:
                pids.add(c.pid)
    except Exception:
        pass
    if pids:
        return pids
    # WSL：ComfyUI 是 Windows 进程，端口在 WSL 的 psutil 里看不到 → 用 Windows netstat.exe
    try:
        # 不加 text=True：Windows netstat.exe 是控制台编码（GBK），按 UTF-8 解码会抛异常 → 返回空
        r = subprocess.run([_win_exe("netstat.exe"), "-ano"], capture_output=True, timeout=12)
        out = (r.stdout or b"").decode("utf-8", "replace")
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and f":{port}" in parts[1] and "LISTENING" in line.upper():
                try:
                    pids.add(int(parts[-1]))
                except Exception:
                    pass
    except Exception:
        pass
    return pids


def _kill(pid):
    try:
        subprocess.run([_win_exe("taskkill.exe"), "/F", "/T", "/PID", str(pid)],
                       capture_output=True, timeout=20)
    except Exception:
        try:
            os.kill(pid, 9)
        except Exception:
            pass


def _wait_up(port, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/system_stats", timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(2)
    return False


def _post(serv, path, payload):
    try:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(serv.rstrip("/") + path, data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=8) as r:
            r.read()
    except Exception:
        pass


def execute(serv, worker_name, cmd):
    """执行一条重启指令（在后台线程里跑）。"""
    cid = cmd.get("id")
    inst = str(cmd.get("instance") or "")
    args_str = str(cmd.get("args") or "")

    def report(status, msg=""):
        _post(serv, "/api/worker/commands/status",
              {"id": cid, "status": status, "message": str(msg)[:400]})

    try:
        report("running", f"开始重启 {inst}")
        cfg = _instances().get(inst, {})
        workdir = cfg.get("dir") or ""
        raw_args = _split_args(args_str)
        # 显卡绑定等环境变量可直接写进启动参数：`CUDA_VISIBLE_DEVICES=1 --port 8189 ...`
        env_tokens = {}
        args = []
        for tok in raw_args:
            if "=" in tok and not tok.startswith("-"):
                k, v = tok.split("=", 1)
                if k and k.replace("_", "").isalnum() and k.upper() == k:
                    env_tokens[k] = v
                    continue
            args.append(tok)
        port = _port_from(args, int(cfg.get("port") or 8188))
        # 1) 停旧进程
        old = _pids_on_port(port)
        for pid in old:
            _kill(pid)
        t0 = time.time()
        while _pids_on_port(port) and time.time() - t0 < 20:
            time.sleep(0.5)
        report("running", f"旧进程已停止（端口 {port}），启动新进程…")
        # 2) 启动新进程
        main_py = os.path.join(workdir, "main.py")
        if not workdir or not os.path.isfile(main_py):
            raise RuntimeError(f"实例 {inst} 找不到 ComfyUI 目录/main.py（{workdir}）")
        env = os.environ.copy()
        if cfg.get("cuda") is not None:
            env["CUDA_VISIBLE_DEVICES"] = str(cfg["cuda"])
        env.update(env_tokens)   # 启动参数里的 KEY=VALUE 优先级更高（显卡绑定以参数为准）
        env.setdefault("TRITON_DEFAULT_FP_FUSION", "1")
        logdir = os.path.join(_worker_root(), "logs")
        os.makedirs(logdir, exist_ok=True)
        logf = open(os.path.join(logdir, f"comfy_{inst}.log"), "ab")
        if "--port" not in args and not any(a.startswith("--port=") for a in args):
            args = args + ["--port", str(port)]
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        exe = sys.executable
        if _is_wsl():
            # WSL 里 worker 跑 Linux python；ComfyUI 仍是 Windows 进程 → 用 Windows python 起
            win_py = os.environ.get("CF_WIN_PYTHON") or cfg.get("python") or "/mnt/e/06-Python/venv/Scripts/python.exe"
            if os.path.isfile(win_py):
                exe = win_py
            # WSL interop 默认不把环境变量传给 Windows 进程 → WSLENV 声明要传的变量
            wl = env.get("WSLENV", "")
            parts_wl = wl.split(":") if wl else []
            for k in ("CUDA_VISIBLE_DEVICES", "TRITON_DEFAULT_FP_FUSION"):
                if k not in parts_wl:
                    parts_wl.append(k)
            env["WSLENV"] = ":".join(parts_wl)
        subprocess.Popen([exe, "main.py"] + args, cwd=workdir, env=env,
                         stdout=logf, stderr=subprocess.STDOUT, creationflags=flags)
        # 3) 等就绪
        if not _wait_up(port, timeout=180):
            report("failed", f"ComfyUI 启动超时（端口 {port}，180 秒内未就绪）")
            return
        report("done", f"ComfyUI 已就绪（端口 {port}，用时 {int(time.time() - t0)}s）")
    except Exception as exc:
        report("failed", str(exc))


def poll_commands(serv, worker_name):
    """轮询 serv 的待执行指令（在 monitor 主循环里调用）。"""
    if not serv:
        return
    try:
        url = serv.rstrip("/") + "/api/worker/commands?worker=" + urllib.parse.quote(worker_name)
        with urllib.request.urlopen(url, timeout=4) as r:
            data = json.loads(r.read().decode("utf-8", "replace") or "{}")
        for cmd in data.get("commands") or []:
            threading.Thread(target=execute, args=(serv, worker_name, cmd), daemon=True).start()
    except Exception:
        pass
