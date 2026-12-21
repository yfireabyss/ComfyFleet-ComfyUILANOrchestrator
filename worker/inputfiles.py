"""ComfyUI 输入目录与参考素材拉取（worker 侧）。

上传的参考图/参考视频/参考音频统一存在 serv 素材库（GET /api/inputs/<name>）；
worker 领取任务时，serv 在 claim 响应里给出该任务需要的附件清单（attachments），
worker 在提交 ComfyUI 前把缺的附件下载到本机 ComfyUI input 目录并校验 md5。
"""
import hashlib
import os
import re
import secrets
import urllib.parse
import urllib.request

import comfy_restart

# 允许的参考素材扩展名
INPUT_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif",
    ".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi",
    ".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg",
}

# 启动初始化检查结果：实例 → {dir, writable, error}
INPUT_DIR_STATUS = {}


def win_to_local_path(p):
    """把 Windows 路径（E:\\03-input）转成当前系统可访问的路径。"""
    p = str(p or "").strip().strip('"').strip("'")
    if not p:
        return ""
    if os.name == "nt":
        return p
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", p)
    if m and os.path.isdir("/mnt"):
        drive = m.group(1).lower()
        rest = m.group(2).replace("\\", "/").lstrip("/")
        return os.path.join("/mnt", drive, rest)
    return p.replace("\\", "/")


def input_dir_for_instance(inst):
    """取某 ComfyUI 实例的输入目录：启动参数 --input-directory 优先，其次 <实例目录>/input。"""
    args = ""
    try:
        args = comfy_restart.last_args(inst) or ""
    except Exception:
        args = ""
    m = re.search(r'--input[-_]directory(?:=|\s+)(?:"([^"]+)"|(\S+))', args)
    if m:
        return win_to_local_path(m.group(1) or m.group(2))
    cfg = (comfy_restart._instances() or {}).get(inst) or {}
    d = win_to_local_path(cfg.get("dir") or "")
    return os.path.join(d, "input") if d else ""


def probe_writable(path):
    """实际写一个探针文件确认目录可写。返回 (ok, error)。"""
    if not path:
        return False, "未配置输入目录"
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, f".cf-write-test-{os.getpid()}-{secrets.token_hex(3)}")
        with open(probe, "wb") as fh:
            fh.write(b"ok")
        os.remove(probe)
        return True, ""
    except Exception as exc:
        return False, str(exc)


def input_dirs_map():
    """本机所有实例的输入目录：{dir: {dir, instances}}，相同目录去重。"""
    out = {}
    for inst in (comfy_restart._instances() or {}):
        d = input_dir_for_instance(inst)
        if not d:
            continue
        if d not in out:
            out[d] = {"dir": d, "instances": [inst]}
        else:
            out[d]["instances"].append(inst)
    return out


def init_input_dirs():
    """worker 启动时确认各实例输入目录可写（初始化检查）。"""
    out = {}
    for inst in (comfy_restart._instances() or {}):
        d = input_dir_for_instance(inst)
        ok, err = probe_writable(d)
        out[inst] = {"dir": d, "writable": ok, "error": err}
        print(f"[input] {inst} 输入目录 {d} -> {'可写' if ok else '不可写：' + err}", flush=True)
    INPUT_DIR_STATUS.update(out)
    return out


def file_md5(path):
    h = hashlib.md5()
    with open(path, "rb") as fh:
        while True:
            b = fh.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _serv_token():
    try:
        import serv_auth
        return serv_auth.token()
    except Exception:
        return ""


def download_attachment(serv, name, md5, size, instance=""):
    """把 serv 素材库里的一个附件下载到本机 ComfyUI input 目录（校验 md5）。

    返回 (ok, message)。
    """
    name = os.path.basename(str(name or "").replace("\\", "/")).strip()
    if not name or name.startswith("."):
        return False, "非法附件名"
    dest_dir = input_dir_for_instance(instance) if instance else ""
    if not dest_dir:
        dirs = input_dirs_map()
        dest_dir = next(iter(dirs), "")
    if not dest_dir:
        return False, "没有可用的 ComfyUI input 目录"
    ok, err = probe_writable(dest_dir)
    if not ok:
        return False, f"输入目录不可写：{dest_dir}（{err}）"
    dest = os.path.join(dest_dir, name)
    want = str(md5 or "").strip().lower()
    want_size = int(size or 0)
    if os.path.isfile(dest):
        try:
            have_size = os.path.getsize(dest)
            if (not want_size or have_size == want_size):
                if not want or file_md5(dest) == want:
                    return True, "本机已存在且 md5 一致（跳过下载）"
        except Exception:
            pass
    url = serv.rstrip("/") + "/api/inputs/" + urllib.parse.quote(name)
    req = urllib.request.Request(url)
    tk = _serv_token()
    if tk:
        req.add_header("X-CF-Token", tk)
    tmp = os.path.join(dest_dir, f".cf-dl-{os.getpid()}-{secrets.token_hex(4)}.part")
    h = hashlib.md5()
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=900) as resp, open(tmp, "wb") as fh:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                h.update(chunk)
                fh.write(chunk)
        got = h.hexdigest()
        if want and got != want:
            try:
                os.remove(tmp)
            except Exception:
                pass
            return False, f"md5 不一致（下载 {got} ≠ 期望 {want}）"
        if want_size and total != want_size:
            try:
                os.remove(tmp)
            except Exception:
                pass
            return False, f"大小不一致（下载 {total} ≠ 期望 {want_size}）"
        os.replace(tmp, dest)
        return True, f"已下载 {total} 字节 -> {dest}（md5 校验一致）"
    except Exception as exc:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False, f"下载失败：{exc}"
