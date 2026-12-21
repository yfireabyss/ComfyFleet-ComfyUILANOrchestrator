"""worker 自动更新（成熟方案：签名清单 + releases 原子切换 + 健康检查回退）。

布局（launcher.py 为稳定入口，不进发布包）：
    worker/
      launcher.py            稳定入口
      launcher_pubkey.pem    pinned Ed25519 公钥（验签 manifest 用；改它=重装）
      current.json           {current, previous, good}
      releases/<version>/    每个版本一份（monitor.py / comfy_tracker.py / updater.py…）

流程（2026-12-20 按 TUF/Squirrel/Velopack 的通行做法重写）：
  1. 启动 → POST /api/worker/register（带 name 主机标识 + version + hostname + ip）
  2. 拉 /api/worker/manifest.json 与 manifest.sig → **Ed25519 验签**（pinned 公钥）
     → 校验 expires 未过期、version 严格大于当前（防回滚）→ 下载 tar.gz 校 sha256
  3. 解压到 releases/<version>/.tmp-* → 校验有 monitor.py → 原子 rename 成 releases/<version>
  4. 原子写 current.json：{current: 新, previous: 旧, good: 旧} → 退出码 42 让 launcher 切换重启
  5. 新版本启动 register 成功后 → on_started 把 good 标成自己并上报 update-result ok
  6. 启动失败/卡住 → **launcher** 把 current 切回 previous 并上报 update-result failed

读不到 serv / 验签失败 / 过期 / 版本旧 / 下载失败：只打日志，不更新（不影响现有 worker）。
"""
import base64
import hashlib
import io
import json
import os
import re
import socket
import tarfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
RESTART_CODE = 42
UPDATE_BASE = os.environ.get("CF_UPDATE_BASE", "/api/worker").rstrip("/")


def _log(msg):
    print(f"[updater] {msg}", flush=True)


def _http_bytes(url, timeout=15):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read()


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


def _worker_root():
    """worker 根目录（包含 current.json / releases / launcher_pubkey.pem）。"""
    if os.path.basename(HERE) == "worker":
        return HERE
    # releases/<version>/updater.py → 上两级
    return os.path.dirname(os.path.dirname(HERE))


def _read_state():
    try:
        with open(os.path.join(_worker_root(), "current.json"), "r", encoding="utf-8") as fh:
            d = json.load(fh)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_state(state):
    path = os.path.join(_worker_root(), "current.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _pubkey_path():
    cands = [os.path.join(HERE, "launcher_pubkey.pem"),
             os.path.join(os.path.dirname(HERE), "launcher_pubkey.pem"),
             os.path.join(_worker_root(), "launcher_pubkey.pem")]
    for p in cands:
        if os.path.isfile(p):
            return p
    return None


def _verify_signature(manifest_bytes, sig_b64, pem_path):
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    with open(pem_path, "rb") as fh:
        key = load_pem_public_key(fh.read())
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("公钥不是 Ed25519")
    key.verify(base64.b64decode(sig_b64.strip()), manifest_bytes)


def _ver_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v or "")))


def _report(serv, payload):
    path = os.environ.get("CF_UPDATE_RESULT_PATH", "/api/worker/update-result")
    try:
        _http_json(serv.rstrip("/") + path, payload, timeout=10)
    except Exception as exc:
        _log(f"上报更新结果失败: {exc}")


def startup_guard(serv, name):
    """旧版就地覆盖方案的 update_state.json 清掉（已改成 launcher 回退）。"""
    legacy = os.path.join(HERE, "update_state.json")
    try:
        if os.path.isfile(legacy):
            os.remove(legacy)
    except Exception:
        pass
    return False


def _local_ip_towards(serv):
    """本机连 serv 时用的源 IP（哪个网段能到 serv 就报哪个 —— 如 192.168.188.x）。

    socket.gethostbyname(hostname) 可能给出别的网卡（家宽 192.168.1.x），
    不是 worker 实际连 serv 的地址，所以用 UDP connect 看路由出口。
    """
    try:
        from urllib.parse import urlparse
        u = urlparse(serv)
        host = u.hostname
        port = u.port or 80
        if not host:
            return ""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((host, port))
            return sock.getsockname()[0]
        finally:
            sock.close()
    except Exception:
        return ""


def register(serv, name):
    """启动时向 serv 登记（主机标识 + 版本 + 主机名/IP）。"""
    from version import VERSION
    ip = _local_ip_towards(serv)
    if not ip:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = ""
    # 实例 → GPU 绑定 / 端口（来自本地 comfy_instances.json；管理页显示用）
    instances = {}
    try:
        import comfy_restart
        for k, v in (comfy_restart._instances() or {}).items():
            if isinstance(v, dict):
                instances[k] = {"cuda": v.get("cuda"), "port": v.get("port")}
    except Exception:
        pass
    # 能力声明：本机能承接哪些任务类型（图片/TTS/ASR/短视频/长视频）
    caps = {}
    try:
        import capabilities
        caps = capabilities.detect()
    except Exception:
        caps = {}
    try:
        return _http_json(serv.rstrip("/") + "/api/worker/register",
                          {"name": name, "hostname": socket.gethostname(),
                           "ip": ip, "version": VERSION, "instances": instances,
                           "capabilities": caps}, timeout=10)
    except Exception as exc:
        _log(f"登记 serv 失败: {exc}")
        return None


def on_started(serv, name):
    """启动并登记成功后：把 current.json 的 good 标成自己，上报更新成功。"""
    from version import VERSION
    root = _worker_root()
    if not os.path.isfile(os.path.join(root, "current.json")):
        return
    st = _read_state()
    if str(st.get("current")) != VERSION:
        return
    prev_good = str(st.get("good") or "")
    if prev_good == VERSION:
        return
    st["good"] = VERSION
    if st.get("failed"):
        st.pop("failed", None)
    _write_state(st)
    if prev_good:
        _report(serv, {"name": name, "from": prev_good, "to": VERSION, "ok": True, "error": ""})
        _log(f"新版本 {VERSION} 启动成功，已标 good")


def maybe_update(serv, name, info=None):
    """拉签名清单 → 验签/防回滚 → 下载校验 → 解到 releases/<ver> → 切指针 → 退出 42。"""
    from version import VERSION
    serv = serv.rstrip("/")
    root = _worker_root()
    if not os.path.isdir(os.path.join(root, "releases")):
        _log("worker 还没迁到 releases 布局（缺 releases/），跳过自动更新")
        return False
    pem = _pubkey_path()
    if not pem:
        _log("缺少 pinned 公钥 launcher_pubkey.pem，跳过自动更新")
        return False
    try:
        manifest_bytes = _http_bytes(serv + UPDATE_BASE + "/manifest.json", timeout=10)
        sig_b64 = _http_bytes(serv + UPDATE_BASE + "/manifest.sig", timeout=10).decode("utf-8", "replace")
    except Exception as exc:
        _log(f"拉取发布清单失败: {exc}")
        return False
    try:
        _verify_signature(manifest_bytes, sig_b64, pem)
    except Exception as exc:
        _log(f"发布清单签名校验失败，拒绝更新: {exc}")
        return False
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except Exception as exc:
        _log(f"发布清单解析失败: {exc}")
        return False
    new_ver = str(manifest.get("version") or "")
    if not new_ver or _ver_tuple(new_ver) <= _ver_tuple(VERSION):
        return False  # 不比当前新（含防回滚）
    # 回退过的坏版本不再重试（否则 launcher 回退到旧版后旧版 updater 又立刻升回坏版本 → 死循环）
    if new_ver == str(_read_state().get("failed") or ""):
        _log(f"{new_ver} 之前更新失败已回退过，跳过（等更新的版本）")
        return False
    expires = manifest.get("expires")
    if expires and _ver_tuple(str(expires)) and int(float(expires)) and float(expires) < time.time():
        _log(f"发布清单已过期（{expires}），拒绝更新")
        return False
    file_name = str(manifest.get("file") or "")
    if not file_name:
        return False
    try:
        blob = _http_bytes(serv + UPDATE_BASE + "/release/" + urllib.request.quote(file_name), timeout=60)
    except Exception as exc:
        _log(f"下载新版本失败: {exc}")
        return False
    want = str(manifest.get("sha256") or "").strip().lower()
    if want and hashlib.sha256(blob).hexdigest() != want:
        _log("新版本 sha256 校验失败，放弃更新")
        return False

    releases = os.path.join(root, "releases")
    final_dir = os.path.join(releases, new_ver)
    tmp_dir = os.path.join(releases, f".tmp-{new_ver}-{os.getpid()}")
    try:
        import shutil
        if os.path.isdir(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)
        os.makedirs(tmp_dir, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                base = os.path.basename(member.name)
                if not base or base.startswith(".") or "__" in base:
                    continue
                if not (base.endswith(".py") or base.endswith(".pem") or base.endswith(".json")):
                    continue
                f = tf.extractfile(member)
                if f is None:
                    continue
                with open(os.path.join(tmp_dir, base), "wb") as out:
                    out.write(f.read())
        if not os.path.isfile(os.path.join(tmp_dir, "monitor.py")):
            raise ValueError("发布包里没有 monitor.py")
        if os.path.isdir(final_dir):
            shutil.rmtree(final_dir, ignore_errors=True)
        os.replace(tmp_dir, final_dir)
    except Exception as exc:
        _log(f"解压/切换新版本失败: {exc}")
        return False

    st = _read_state()
    old_current = str(st.get("current") or VERSION)
    old_good = str(st.get("good") or "") or old_current
    _write_state({"current": new_ver, "previous": old_current, "good": old_good})
    _log(f"已切换指针到新版本 {new_ver}（previous={old_current}, good={old_good}），退出码 42 重启")
    raise SystemExit(RESTART_CODE)
