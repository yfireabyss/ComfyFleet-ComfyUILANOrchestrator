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
import base64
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


_RESTARTING = set()      # 正在被重启/自动拉起的实例（守护检查要跳过）
_RESTART_LOCK = threading.Lock()


def _state_file():
    return os.path.join(_worker_root(), "comfy_last_args.json")


def _load_state():
    try:
        with open(_state_file(), "r", encoding="utf-8") as fh:
            d = json.load(fh)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_last_args(inst, args_str):
    st = _load_state()
    st[inst] = {"args": str(args_str or ""), "at": int(time.time() * 1000)}
    try:
        tmp = _state_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh, ensure_ascii=False)
        os.replace(tmp, _state_file())
    except Exception:
        pass


def last_args(inst):
    return str((_load_state().get(inst) or {}).get("args") or "")


def args_for(inst, serv):
    """上次启动参数：本地记录（comfy_last_args.json）→ serv 生效的启动参数版本 → 空。"""
    a = last_args(inst)
    if a:
        return a
    try:
        url = (serv.rstrip("/") + "/api/comfy-launch-configs?instance=" + urllib.parse.quote(inst))
        with urllib.request.urlopen(url, timeout=5) as r:
            data = json.loads(r.read().decode("utf-8", "replace") or "{}")
        for c in data.get("configs") or []:
            if c.get("active") and c.get("instance") == inst:
                return str(c.get("args") or "")
    except Exception:
        pass
    return ""


def _port_open(port, timeout=1.0):
    import socket as _sock
    sk = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
    sk.settimeout(timeout)
    try:
        sk.connect(("127.0.0.1", int(port)))
        return True
    except Exception:
        return False
    finally:
        try:
            sk.close()
        except Exception:
            pass

def _host_port_open(host, port, timeout=0.8):
    import socket as _sock
    sk = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
    sk.settimeout(timeout)
    try:
        sk.connect((str(host), int(port)))
        return True
    except Exception:
        return False
    finally:
        try:
            sk.close()
        except Exception:
            pass


def _fallback_hosts():
    """WSL 里 127.0.0.1 不可达时的备选 Windows 主机地址（NAT 网关 / DNS / 本机全局 IP）。"""
    out = []
    # WSL NAT 模式：默认网关就是 Windows 主机
    try:
        with open("/proc/net/route", "r", encoding="utf-8") as fh:
            for line in fh.readlines()[1:]:
                cols = line.split()
                if len(cols) >= 3 and cols[1] == "00000000":
                    gw = int(cols[2], 16)
                    out.append(".".join(str((gw >> (8 * i)) & 0xFF) for i in range(4)))
                    break
    except Exception:
        pass
    try:
        with open("/etc/resolv.conf", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip().startswith("nameserver") and not line.strip().endswith("127.0.0.1"):
                    out.append(line.split()[1])
    except Exception:
        pass
    try:
        import subprocess as _sp
        r = _sp.run(["ip", "-4", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True, timeout=5)
        for line in (r.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[2] == "inet":
                out.append(parts[3].split("/")[0])
    except Exception:
        pass
    seen = []
    for h in out:
        if h and h not in seen and not str(h).startswith("127."):
            seen.append(h)
    return seen


def comfy_alive(port, timeout=0.8):
    """判断 ComfyUI 是否活着：127.0.0.1 优先，其次 Windows 主机地址（NAT/防火墙异常时）。

    返回 (alive, via)。只有全部地址都不通才返回 (False, "")。
    """
    if _host_port_open("127.0.0.1", port, timeout):
        return True, "127.0.0.1"
    for host in _fallback_hosts():
        if _host_port_open(host, port, timeout):
            return True, host
    return False, ""


def is_restarting(inst):
    with _RESTART_LOCK:
        return inst in _RESTARTING


def restart_service(inst, args_str, wait_timeout=180):
    """停旧进程 + 用启动参数启动新进程 + 等端口就绪。返回 (ok, message)。"""
    with _RESTART_LOCK:
        if inst in _RESTARTING:
            return False, f"{inst} 正在启动中"
        _RESTARTING.add(inst)
    try:
        cfg = _instances().get(inst, {})
        workdir = cfg.get("dir") or ""
        raw_args = _split_args(args_str)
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
        old = _pids_on_port(port)
        for pid in old:
            _kill(pid)
        t0 = time.time()
        while _pids_on_port(port) and time.time() - t0 < 20:
            time.sleep(0.5)
        main_py = os.path.join(workdir, "main.py")
        if not workdir or not os.path.isfile(main_py):
            raise RuntimeError(f"实例 {inst} 找不到 ComfyUI 目录/main.py（{workdir}）")
        env = os.environ.copy()
        if cfg.get("cuda") is not None:
            env["CUDA_VISIBLE_DEVICES"] = str(cfg["cuda"])
        env.update(env_tokens)
        env.setdefault("TRITON_DEFAULT_FP_FUSION", "1")
        logdir = os.path.join(_worker_root(), "logs")
        os.makedirs(logdir, exist_ok=True)
        logf = open(os.path.join(logdir, f"comfy_{inst}.log"), "ab")
        if "--port" not in args and not any(a.startswith("--port=") for a in args):
            args = args + ["--port", str(port)]
        flags = 0x08000000 if os.name == "nt" else 0
        exe = cfg.get("python") or sys.executable
        # native=true：在 WSL 内直接用 Linux python 跑 ComfyUI（本机 WSL 已有 CUDA torch 时用）
        if _is_wsl() and not cfg.get("native"):
            # ⚠ WSL 下以前用 subprocess.Popen 直接拉 Windows python.exe：
            # 那个 Windows 进程是 worker（WSL 进程）的子进程，worker 一重启/升级就被连带杀掉
            # （实测 4070 ComfyUI 每次 worker 重启就掉线）。
            # 改为 Windows PowerShell Start-Process 独立拉起（脱离 WSL 进程生命周期）。
            win_py = os.environ.get("CF_WIN_PYTHON") or cfg.get("python") or "/mnt/e/06-Python/venv/Scripts/python.exe"
            ps_exe = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"

            def _win_path(pth):
                pth = str(pth or "")
                if pth.startswith("/mnt/") and len(pth) > 6 and pth[5].isalpha() and pth[6] == "/":
                    return f"{pth[5].upper()}:\\" + pth[7:].replace("/", "\\")
                return pth

            def _psq(v):
                return "'" + str(v).replace("'", "''") + "'"

            arg_line = "main.py " + " ".join((_psq(a) if any(ch in a for ch in " \t\"") else a) for a in args)
            # ⚠ Start-Process 的输出重定向必须是 Windows 路径（WSL 的 /home/... Windows 不认）
            win_log_out = f"C:\\comfyfleet\\logs\\comfy_{inst}.out.log"
            win_log_err = f"C:\\comfyfleet\\logs\\comfy_{inst}.err.log"
            env_set = []
            for k, v in (("CUDA_VISIBLE_DEVICES", env.get("CUDA_VISIBLE_DEVICES")), ("TRITON_DEFAULT_FP_FUSION", env.get("TRITON_DEFAULT_FP_FUSION"))):
                if v is not None:
                    env_set.append(f"$env:{k}={_psq(v)};")
            for k, v in env_tokens.items():
                env_set.append(f"$env:{k}={_psq(v)};")
            ps_script = ("New-Item -ItemType Directory -Force -Path 'C:\\comfyfleet\\logs' | Out-Null; " + " ".join(env_set) + " Start-Process -FilePath " + _psq(_win_path(win_py)) +
                         " -ArgumentList " + _psq(arg_line) +
                         " -WorkingDirectory " + _psq(_win_path(workdir)) +
                         " -WindowStyle Hidden" +
                         " -RedirectStandardOutput " + _psq(win_log_out) +
                         " -RedirectStandardError " + _psq(win_log_err))
            enc = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
            # ⚠ WSL 里直接 Start-Process 拉起的 Windows 进程仍属于 WSL 会话，WSL 一关闭/重启就被杀
            # （2026-12-20 实测：重启 WSL 后 8188/8189 全没了）。改用 WMI Win32_Process.Create：
            # 进程父级是 WMI 服务（WmiPrvSE），独立于 WSL，WSL 重启/关闭都不影响。
            wmi_cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -EncodedCommand " + enc
            ps_wmi = ("Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine="
                      + _psq(wmi_cmd) + "}")
            enc2 = base64.b64encode(ps_wmi.encode("utf-16-le")).decode("ascii")
            try:
                rw = subprocess.run([ps_exe, "-NoProfile", "-EncodedCommand", enc2], capture_output=True, timeout=30)
                ok_wmi = (b"ReturnValue" in (rw.stdout or b"")) and (b" 0 " in (rw.stdout or b"") or b"0" in (rw.stdout or b""))
            except Exception:
                ok_wmi = False
            if not ok_wmi:
                # 兜底：旧方式（至少 worker 重启不掉；WSL 关闭仍会掉）
                subprocess.run([ps_exe, "-NoProfile", "-EncodedCommand", enc], capture_output=True, timeout=30)
        else:
            popopen_kw = {"cwd": workdir, "env": env, "stdout": logf, "stderr": subprocess.STDOUT}
            if os.name == "nt":
                popopen_kw["creationflags"] = flags
            else:
                popopen_kw["start_new_session"] = True   # 脱离 worker 会话，worker 重启不杀 ComfyUI
            subprocess.Popen([exe, "main.py"] + args, **popopen_kw)
        save_last_args(inst, args_str)
        if not _wait_up(port, timeout=wait_timeout):
            return False, f"ComfyUI 启动超时（端口 {port}，{wait_timeout} 秒内未就绪）"
        return True, f"ComfyUI 已就绪（端口 {port}，用时 {int(time.time() - t0)}s）"
    except Exception as exc:
        return False, str(exc)
    finally:
        with _RESTART_LOCK:
            _RESTARTING.discard(inst)


def execute(serv, worker_name, cmd):
    """执行一条重启指令（在后台线程里跑）。"""
    cid = cmd.get("id")
    inst = str(cmd.get("instance") or "")
    args_str = str(cmd.get("args") or "")

    def report(status, msg=""):
        _post(serv, "/api/worker/commands/status",
              {"id": cid, "status": status, "message": str(msg)[:400]})

    report("running", f"开始重启 {inst}")
    try:
        import task_queue
        task_queue.on_instance_down(inst, serv, f"ComfyUI 实例 {inst} 手动重启，任务退回重排")
    except Exception:
        pass
    ok, msg = restart_service(inst, args_str)
    report("done" if ok else "failed", msg)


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
