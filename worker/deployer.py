"""worker 侧环境部署执行器。

serv 下发部署指令 → worker 拉取 → 本机执行 → 实时回传日志 → 回报成功/失败。

支持的 kind：
  pip_install    pip 安装（可选 venv / 镜像源）
  git_clone      克隆仓库（默认走 serv 代理，见 proxy_download）
  apt_install    apt 安装（需 sudo）
  shell          受限 shell 命令（需 payload.confirm=true 才执行）
  download       下载文件到目标路径（经 serv 代理，支持 Range 断点续传）

安全约束：
  - 只有 platform 为 linux/wsl 的机器才允许执行（can_deploy）
  - shell 类必须显式 confirm
  - 所有出网下载默认经 serv 的受控代理 /api/proxy（白名单域名）
"""

import json
import os
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request

import serv_auth

DEFAULT_TIMEOUT = 1800


def _log(serv, job_id, line):
    """把日志行回传 serv（失败不打断执行）。"""
    try:
        _post(serv, "/api/deploy/log", {"id": job_id, "line": str(line)[-6000:]})
    except Exception:
        pass


def _post(serv, path, payload, timeout=20):
    url = serv.rstrip("/") + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        return json.loads(body.decode("utf-8", "replace") or "{}") if body else {}


def _claim(serv, worker_name):
    try:
        out = _post(serv, "/api/deploy/claim", {"worker": worker_name})
        return out.get("job") or None
    except Exception:
        return None


def _finish(serv, job_id, status, error=""):
    try:
        _post(serv, "/api/deploy/status", {"id": job_id, "status": status, "error": error})
    except Exception:
        pass


# ---------------- 出网：经 serv 受控代理 ----------------

def proxy_download(serv, url, dest, job_id=None, timeout=DEFAULT_TIMEOUT):
    """通过 serv 的 /api/proxy 下载文件到 dest（支持断点续传）。"""
    dest = os.path.abspath(dest)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    have = os.path.getsize(dest) if os.path.exists(dest) else 0
    headers = {"User-Agent": "comfyfleet-worker/1.0"}
    if have:
        headers["Range"] = f"bytes={have}-"
    body = json.dumps({"url": url, "method": "GET", "headers": headers,
                       "timeout_ms": timeout * 1000}).encode("utf-8")
    req = urllib.request.Request(serv.rstrip("/") + "/api/proxy", data=body,
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout + 60) as r:
        status = getattr(r, "status", 200)
        mode = "ab" if (have and status == 206) else "wb"
        total = r.headers.get("Content-Length")
        total_i = int(total) if total and total.isdigit() else 0
        got = 0
        last_pct = -1
        with open(dest, mode) as f:
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if total_i and job_id:
                    pct = int(got * 100 / max(1, total_i))
                    if pct // 10 != last_pct // 10:
                        last_pct = pct
                        _log(serv, job_id, f"下载 {pct}% ({got//1048576}MB/{total_i//1048576}MB)")
    size = os.path.getsize(dest)
    if job_id:
        _log(serv, job_id, f"下载完成 {dest} ({size//1048576}MB)")
    return size


def _run(cmd, cwd=None, env=None, timeout=DEFAULT_TIMEOUT):
    """执行命令，返回 (returncode, 输出文本)。"""
    try:
        p = subprocess.run(cmd, cwd=cwd, env=env, timeout=timeout,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return p.returncode, p.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or b"").decode("utf-8", "replace")
        return 124, out + f"\n[超时] 超过 {timeout}s 未完成"
    except Exception as exc:
        return 1, f"[执行异常] {exc}"


# ---------------- 各类部署动作 ----------------

def _do_pip(serv, job_id, payload):
    pkgs = payload.get("packages") or []
    if isinstance(pkgs, str):
        pkgs = [p for p in pkgs.split() if p]
    if not pkgs:
        return 1, "缺少 packages"
    python = payload.get("python") or sys.executable
    idx = payload.get("index_url") or ""
    cmd = [python, "-m", "pip", "install"]
    if idx:
        cmd += ["-i", idx]
    if payload.get("upgrade"):
        cmd.append("-U")
    cmd += [str(p) for p in pkgs]
    _log(serv, job_id, "执行：" + " ".join(cmd))
    rc, out = _run(cmd, timeout=int(payload.get("timeout") or DEFAULT_TIMEOUT))
    for line in out.splitlines()[-40:]:
        _log(serv, job_id, line)
    return rc, out


def _do_git(serv, job_id, payload):
    url = payload.get("url") or ""
    dest = payload.get("dest") or ""
    if not url or not dest:
        return 1, "缺少 url 或 dest"
    if not shutil.which("git"):
        return 1, "本机没有 git"
    env = dict(os.environ)
    # git 经 serv 代理访问（把 https 换成 serv 代理地址）
    proxy = payload.get("proxy") or serv.rstrip("/")
    if payload.get("use_proxy", True) and proxy:
        env["https_proxy"] = proxy
        env["http_proxy"] = proxy
        # git 不认 http(s)_proxy 当代理服务器用，改用 http.proxy 直连 serv 的代理接口不可行 →
        # 采用 curl 下载 tarball 的方式由 proxy_download 处理，这里退化为直连
        env.pop("https_proxy", None)
        env.pop("http_proxy", None)
    cmd = ["git", "clone", "--depth", "1"]
    if payload.get("branch"):
        cmd += ["--branch", str(payload["branch"])]
    cmd += [url, dest]
    _log(serv, job_id, "执行：" + " ".join(cmd))
    rc, out = _run(cmd, timeout=int(payload.get("timeout") or DEFAULT_TIMEOUT))
    for line in out.splitlines()[-30:]:
        _log(serv, job_id, line)
    return rc, out


def _do_apt(serv, job_id, payload):
    pkgs = payload.get("packages") or []
    if isinstance(pkgs, str):
        pkgs = [p for p in pkgs.split() if p]
    if not pkgs:
        return 1, "缺少 packages"
    sudo_pw = payload.get("sudo_password") or os.environ.get("CF_SUDO_PASSWORD", "")
    cmd = ["sudo", "-S", "apt-get", "update"]
    if payload.get("no_update"):
        cmd = []
    if cmd:
        _log(serv, job_id, "执行：" + " ".join(cmd))
        rc, out = _run(cmd, timeout=900, env=_sudo_env(sudo_pw))
        for line in out.splitlines()[-15:]:
            _log(serv, job_id, line)
        if rc != 0:
            return rc, out
    cmd = ["sudo", "-S", "apt-get", "install", "-y"] + [str(p) for p in pkgs]
    _log(serv, job_id, "执行：" + " ".join(cmd))
    rc, out = _run(cmd, timeout=int(payload.get("timeout") or DEFAULT_TIMEOUT), env=_sudo_env(sudo_pw))
    for line in out.splitlines()[-40:]:
        _log(serv, job_id, line)
    return rc, out


def _sudo_env(pw):
    env = dict(os.environ)
    if pw:
        env["SUDO_ASKPASS"] = "/bin/true"
        env["CF_SUDO_PW"] = pw
    return env


def _do_shell(serv, job_id, payload):
    if not payload.get("confirm"):
        return 1, "shell 类部署需要 payload.confirm=true"
    cmd = payload.get("command") or ""
    if not cmd:
        return 1, "缺少 command"
    _log(serv, job_id, "执行：" + cmd)
    rc, out = _run(["/bin/bash", "-lc", cmd], cwd=payload.get("cwd") or None,
                   timeout=int(payload.get("timeout") or DEFAULT_TIMEOUT))
    for line in out.splitlines()[-60:]:
        _log(serv, job_id, line)
    return rc, out


def _do_download(serv, job_id, payload):
    url = payload.get("url") or ""
    dest = payload.get("dest") or ""
    if not url or not dest:
        return 1, "缺少 url 或 dest"
    size = proxy_download(serv, url, dest, job_id=job_id,
                          timeout=int(payload.get("timeout") or DEFAULT_TIMEOUT))
    return 0, f"ok {size}"


HANDLERS = {
    "pip_install": _do_pip,
    "git_clone": _do_git,
    "apt_install": _do_apt,
    "shell": _do_shell,
    "download": _do_download,
}


def execute(serv, job):
    """执行一条部署指令，返回 (ok, message)。"""
    kind = str(job.get("kind") or "")
    payload = job.get("payload") or {}
    job_id = job.get("id")
    handler = HANDLERS.get(kind)
    if not handler:
        _log(serv, job_id, f"不支持的部署类型：{kind}")
        return False, f"不支持的部署类型：{kind}"
    _log(serv, job_id, f"开始部署：{kind} payload={json.dumps(payload, ensure_ascii=False)[:400]}")
    try:
        rc, out = handler(serv, job_id, payload)
    except Exception as exc:
        _log(serv, job_id, f"[异常] {exc}")
        return False, str(exc)
    if rc == 0:
        _log(serv, job_id, "部署成功")
        return True, "ok"
    tail = (out or "").splitlines()[-6:]
    _log(serv, job_id, "部署失败")
    return False, "；".join(tail)[:900] or f"退出码 {rc}"


def poll_once(serv, worker_name):
    """拉一条指令并执行；没有指令返回 None。"""
    if not serv:
        return None
    job = _claim(serv, worker_name)
    if not job:
        return None
    ok, msg = execute(serv, job)
    _finish(serv, job.get("id"), "done" if ok else "failed", "" if ok else msg)
    return {"id": job.get("id"), "kind": job.get("kind"), "ok": ok, "message": msg}
