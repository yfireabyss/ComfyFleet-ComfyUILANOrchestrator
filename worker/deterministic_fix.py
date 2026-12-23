"""确定性修复器（worker 侧）：已知故障直接修，不依赖 LLM。

为什么需要它：ComfyUI 的「自动修复」链路原本走 serv → job-mcp → DSH goal 模式
让 agent 推理怎么修。但 agent 依赖模型 provider —— provider 一限流/认证失败
（实测 2026-12-23 Trae 账号池被排空，8 个账号只剩 1 个可用），整条修复链路就瘫了，
而故障本身往往是个确定的技术问题（缺 Python 模块、模型文件没下载）。

这里把这类**可确定处理**的故障在 worker 上直接修掉：
  · 缺 Python 模块（No module named 'rembg'）→ 用 ComfyUI 自己的 pip 装上
  · 缺模型文件 → 从素材库/模型目录补（留给后续扩展）

修完上报 serv（kind=comfy-repair 的事件走同一条通道），失败则如实上报，
让上层知道「确定性修不了」再退回 LLM 兜底。
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

# 报错文本 → 需要安装的 pip 包
_PIP_RULES = (
    # (报错里的模块名, pip 包名)
    (r"No module named ['\"]?rembg['\"]?", "rembg"),
    (r"No module named ['\"]?onnxruntime['\"]?", "onnxruntime-gpu"),
    (r"No module named ['\"]?cv2['\"]?", "opencv-python-headless"),
    (r"No module named ['\"]?scipy['\"]?", "scipy"),
    (r"No module named ['\"]?PIL['\"]?", "pillow"),
)


def detect_missing_modules(error_text):
    """从报错文本里认出缺哪些 pip 包。返回包名列表（认不出就空）。"""
    text = str(error_text or "")
    out = []
    for pat, pkg in _PIP_RULES:
        if re.search(pat, text, re.I) and pkg not in out:
            out.append(pkg)
    return out


def _win_path(pth):
    """WSL 路径 → Windows 路径。"""
    p = str(pth or "")
    if p.startswith("/mnt/") and len(p) > 6 and p[5].isalpha() and p[6] == "/":
        return f"{p[5].upper()}:\\" + p[7:].replace("/", "\\")
    return p


def _run_win(cmd, timeout=600):
    """在 Windows 侧跑一条命令，返回 (ok, 输出)。

    ⚠ WSL 里直接 exec Windows 的 python.exe 会报 "Invalid argument"（实测），
    所以统一走 PowerShell；且输出重定向到 Windows 路径（WSL 的 /home/... Windows 不认）。
    """
    ps = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
    if not os.path.exists(ps):
        return False, "找不到 PowerShell"
    # ⚠ 必须用 -EncodedCommand（Base64）而不是 -Command 传字符串：
    #   -Command 带长字符串/引号时 WSL 的 argv 转换会失败，报 "Invalid argument"
    #   （worker 现有的 ComfyUI 重启逻辑就是用 -EncodedCommand，能跑通）
    import base64
    enc = base64.b64encode(str(cmd).encode("utf-16-le")).decode("ascii")
    try:
        # ⚠ Windows 侧输出是 GBK/CP936，text=True 会用 locale 解码而炸
        #   （'utf-8' codec can't decode byte 0xd5）→ 用 bytes 接再按 errors='replace' 解。
        p = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-EncodedCommand", enc],
                           capture_output=True, timeout=timeout)
        def _dec(b):
            if not b:
                return ""
            for enc_try in ("utf-8", "gbk", "cp936", "latin-1"):
                try:
                    return b.decode(enc_try)
                except Exception:
                    continue
            return b.decode("utf-8", "replace")
        out = _dec(p.stdout) + _dec(p.stderr)
        return p.returncode == 0, out.strip()[-1500:]
    except subprocess.TimeoutExpired:
        return False, "命令超时"
    except Exception as exc:
        return False, str(exc)


def install_missing_modules(packages, python_exe):
    """用 ComfyUI 自己的 python/pip 装缺失模块。返回 (ok, 详情)。

    ⚠ 关键：不能直接 exec Windows 的 python.exe（WSL 下报 "Invalid argument"），
    必须由 PowerShell 用 Start-Process 拉起（脱离 WSL 进程生命周期，且输出能落盘）。
    """
    if not packages:
        return False, "没有要装的包"
    exe = str(python_exe or "")
    if not exe:
        return False, "未配置 ComfyUI 的 python 路径"
    win_exe = _win_path(exe).replace("'", "''")
    log = "C:\\comfyfleet\\logs\\detfix_pip.log"
    pkgs = " ".join(packages)
    # Start-Process 跑 pip，等它结束再读日志
    ps_script = (
        "New-Item -ItemType Directory -Force -Path 'C:\\comfyfleet\\logs' | Out-Null; "
        "$p = Start-Process -FilePath '%s' -ArgumentList '-m','pip','install','%s' "
        "-Wait -PassThru -RedirectStandardOutput '%s' -RedirectStandardError '%s.err'; "
        "Write-Output ('EXITCODE=' + $p.ExitCode); "
        "Get-Content '%s' -Tail 40 -ErrorAction SilentlyContinue"
        % (win_exe, pkgs, log, log, log)
    )
    ok, out = _run_win(ps_script, timeout=1800)
    # ⚠ 不用退出码判断成败（PowerShell 的 Write-Output 顺序不可靠，实测取不到），
    #   改成**装完直接验证模块能不能 import** —— 这才是真正要保证的事。
    verified, vout = verify_modules(packages, exe)
    if verified:
        return True, (out + "\n[验证] " + vout)[-1200:]
    return False, (out + "\n[验证] " + vout)[-1200:]


def _to_wsl_path(p):
    r"""Windows 路径 → WSL 路径（E:\x\y → /mnt/e/x/y）。已是 WSL 路径就原样返回。"""
    p = str(p or "").replace("\\", "/")
    if len(p) > 2 and p[1] == ":" and p[0].isalpha():
        return "/mnt/" + p[0].lower() + p[2:]
    return p


def _exists(p):
    """路径是否存在（Windows 路径要先转成 WSL 路径再判）。"""
    if not p:
        return False
    return os.path.exists(p) or os.path.exists(_to_wsl_path(p))


def guess_python_exe(instance_dir):
    """实例配置里没写 python 时，从 ComfyUI 目录推断。

    常见布局：<dir>/venv/Scripts/python.exe（Windows venv）。
    """
    d = str(instance_dir or "").replace("\\", "/")
    for cand in (f"{d}/venv/Scripts/python.exe", f"{d}/.venv/Scripts/python.exe",
                 f"{d}/python_embeded/python.exe"):
        if _exists(cand):
            return cand
    return ""


def verify_modules(packages, python_exe):
    """装完后用同一个 python 试 import，确认真的装上了。返回 (ok, 输出)。"""
    if not packages:
        return True, "无需验证"
    win_exe = _win_path(python_exe).replace("'", "''")
    code = "import importlib\nmods=%r\nbad=[]\n" % (list(packages),)
    code += ("for m in mods:\n"
             "    try:\n"
             "        importlib.import_module(m)\n"
             "    except Exception as e:\n"
             "        bad.append(m + ':' + str(e))\n"
             "print('DETFIX_IMPORT_OK' if not bad else 'DETFIX_IMPORT_FAIL:' + '|'.join(bad))\n")
    ok, out = _run_win("& '%s' -c %s" % (win_exe, "'" + code.replace("'", "''") + "'"), timeout=180)
    text = out or ""
    if "DETFIX_IMPORT_OK" in text:
        return True, "模块导入成功"
    return False, text[-400:] or "未能确认导入结果"


def try_fix(error_text, python_exe, instance_dir=""):
    """尝试确定性修复。返回 dict：{handled, ok, action, detail}。"""
    pkgs = detect_missing_modules(error_text)
    if not pkgs:
        return {"handled": False, "ok": False,
                "detail": "报错不属于可确定性处理的类型（缺模块类），退回 LLM 兜底"}
    exe = str(python_exe or "")
    if not exe:
        exe = guess_python_exe(instance_dir)
    if not exe:
        # 回退到 worker 的默认 Windows python（ComfyUI 常用它；
        # 同一台主机的多个 ComfyUI 实例共用这套依赖，装包对它们都生效）
        exe = str(os.environ.get("CF_WIN_PYTHON") or "/mnt/e/06-Python/venv/Scripts/python.exe")
    if not exe or not _exists(exe):
        return {"handled": True, "ok": False, "action": "pip install " + " ".join(pkgs),
                "detail": f"找不到可用的 python（尝试过 {python_exe} / {guess_python_exe(instance_dir)} / 默认路径）"}
    ok, out = install_missing_modules(pkgs, exe)
    return {"handled": True, "ok": ok,
            "action": "pip install " + " ".join(pkgs),
            "detail": out[-1200:]}
