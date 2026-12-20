"""worker 自动更新（serv 发版 → worker 启动检查/下载/校验/切换/回退）。

流程：
  1. worker 启动（带 --serv 与 --name 主机标识）→ POST /api/worker/register
     serv 返回最新版本信息（有更新时带 url/sha256）
  2. 有新版本 → 下载 tar.gz → sha256 校验 → 解压到临时目录 → 备份旧文件到
     worker/backup_<旧版本>/ → 覆盖 worker/*.py → 写 update_state.json → 自重启
  3. 新版本启动后：
     - 若 update_state.json 存在且 attempts == 0 → 标 attempts=1，继续启动；
       启动成功后由后台线程上报 update-result ok 并清 state
     - 若 attempts >= 1 还没报 ok（说明新版本启动失败/进程挂了）→ 自动回退：
       从 backup_<旧版本> 恢复文件 → 上报 update-result failed → 自重启回旧版
     - 若启动时版本不等于 state.to（已经回退过）→ 上报 failed 并清 state
读取不到 serv / 下载失败 / 校验失败：只打日志，不更新（不影响现有 worker）。

备份目录与 state 文件在 worker/ 本地目录（Windows 上 E:\06-Python\worker），
不随 tar 包分发。
"""
import hashlib
import io
import json
import os
import shutil
import socket
import sys
import tarfile
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, "update_state.json")
BACKUP_PREFIX = "backup_"


def _http_json(url, payload=None, timeout=15):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
        return json.loads(body.decode("utf-8", "replace")) if body else {}


def _log(msg):
    print(f"[updater] {msg}", flush=True)


def _read_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            d = json.load(fh)
            return d if isinstance(d, dict) else None
    except Exception:
        return None


def _write_state(state):
    try:
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
        os.replace(tmp, STATE_PATH)
    except Exception as exc:
        _log(f"写 update_state 失败: {exc}")


def _clear_state():
    try:
        os.remove(STATE_PATH)
    except Exception:
        pass


def _report(serv, payload):
    try:
        _http_json(serv.rstrip("/") + "/api/worker/update-result", payload, timeout=10)
    except Exception as exc:
        _log(f"上报更新结果失败: {exc}")


def _restore_backup(backup_dir, version):
    n = 0
    for name in os.listdir(backup_dir):
        if not name.endswith(".py"):
            continue
        shutil.copy2(os.path.join(backup_dir, name), os.path.join(HERE, name))
        n += 1
    _log(f"已从备份回退到版本 {version}（恢复 {n} 个文件）")
    return n


def _restart_self():
    """用同样的命令行参数重新启动自己。"""
    python = sys.executable or sys.argv[0]
    os.execv(python, [python] + sys.argv)


def startup_guard(serv, name):
    """启动时检查上一轮更新是否成功；失败则回退。返回 True 表示已触发重启。"""
    state = _read_state()
    if not state:
        return False
    from version import VERSION
    to = str(state.get("to") or "")
    frm = str(state.get("from") or "")
    if not to:
        _clear_state()
        return False
    if VERSION != to:
        _log(f"检测到更新失败（当前 {VERSION}，目标 {to}），上报 serv")
        _report(serv, {"name": name, "from": frm, "to": to, "ok": False,
                       "error": "新版本启动失败，已回退"})
        _clear_state()
        return False
    attempts = int(state.get("attempts") or 0)
    if attempts >= 1:
        backup = os.path.join(HERE, BACKUP_PREFIX + frm)
        if os.path.isdir(backup):
            _log(f"新版本 {to} 启动失败，自动回退到 {frm}")
            _restore_backup(backup, frm)
            _report(serv, {"name": name, "from": frm, "to": to, "ok": False,
                           "error": "新版本启动失败，已自动回退"})
            _clear_state()
            _restart_self()
            return True
        _clear_state()
        return False
    state["attempts"] = attempts + 1
    _write_state(state)
    return False


def report_ok_later(serv, name, delay=8.0):
    """启动后延迟上报「更新成功」并清 state（给进程一点时间确认能起来）。"""
    state = _read_state()
    if not state:
        return

    def _run():
        time.sleep(delay)
        try:
            from version import VERSION
            if str(state.get("to") or "") == VERSION:
                _report(serv, {"name": name, "from": state.get("from"),
                               "to": VERSION, "ok": True, "error": ""})
                _clear_state()
        except Exception as exc:
            _log(f"上报更新成功失败: {exc}")

    threading.Thread(target=_run, daemon=True).start()


def register(serv, name):
    """启动时向 serv 登记（主机标识 + 版本）。返回 serv 响应或 None。"""
    from version import VERSION
    try:
        ip = socket.gethostbyname(socket.gethostname())
    except Exception:
        ip = ""
    payload = {"name": name, "hostname": socket.gethostname(), "ip": ip, "version": VERSION}
    try:
        return _http_json(serv.rstrip("/") + "/api/worker/register", payload, timeout=10)
    except Exception as exc:
        _log(f"登记 serv 失败: {exc}")
        return None


def maybe_update(serv, name, info):
    """按 serv 返回的信息决定是否下载新版本并切换。返回 True 表示已触发重启。"""
    from version import VERSION
    if not info or not info.get("update"):
        return False
    new_ver = str(info.get("version") or "")
    url = str(info.get("url") or "")
    sha = str(info.get("sha256") or "")
    if not new_ver or new_ver == VERSION or not url:
        return False
    if url.startswith("/"):
        url = serv.rstrip("/") + url
    try:
        with urllib.request.urlopen(url, timeout=60) as resp:
            blob = resp.read()
    except Exception as exc:
        _log(f"下载新版本失败: {exc}")
        return False
    if sha and hashlib.sha256(blob).hexdigest() != sha:
        _log("新版本 sha256 校验失败，放弃更新")
        return False
    try:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                name_only = os.path.basename(member.name)
                if not name_only.endswith(".py"):
                    continue
                data = tf.extractfile(member).read()
                dest = os.path.join(HERE, name_only)
                if name_only != "updater.py":
                    backup = os.path.join(HERE, BACKUP_PREFIX + VERSION)
                    os.makedirs(backup, exist_ok=True)
                    if os.path.exists(dest):
                        shutil.copy2(dest, os.path.join(backup, name_only))
                with open(dest, "wb") as fh:
                    fh.write(data)
    except Exception as exc:
        _log(f"解压/切换新版本失败: {exc}")
        return False
    _write_state({"from": VERSION, "to": new_ver, "attempts": 0, "at": int(time.time() * 1000)})
    _log(f"已切换到新版本 {new_ver}，重启生效")
    _restart_self()
    return True
