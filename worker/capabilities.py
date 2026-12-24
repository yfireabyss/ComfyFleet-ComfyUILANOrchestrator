"""worker 能力自动检测与声明。

部署后自动探测本机环境（平台 / 显存 / 已装模型 / 磁盘），推导可承接的任务类型，
随 register 上报给 serv。serv 领取任务时按 capabilities 过滤，不再硬编码卡名。

任务类型（task_kind）：
  image       图片生成（FLUX / Qwen-Image，需 >=6G 显存 + 对应模型）
  tts         语音合成（CPU / 低显存即可）
  asr         语音识别（CPU / 低显存即可）
  video_short 单段短视频（<=5s，需 >=12G 显存 + H3 模型；4060 在大卡都占用时可接低分辨率任务）
  video_long  多段长视频（需 >=12G 显存 + H3 模型）

能力可被环境变量 CF_KINDS 覆盖（逗号分隔），用于人工指定某主机的角色。
"""

import os
import re
import shutil
import subprocess

# 各任务类型的最低显存（GB）与所需模型文件名前缀
KIND_RULES = {
    "tts": {"min_vram": 0, "models": []},
    "asr": {"min_vram": 0, "models": []},
    "image": {"min_vram": 6, "models": ["flux-2-klein", "qwen_image"]},
    # min_vram_lowres：低分辨率视频（宽<=832 且 高<=480）的门槛。
    # 4060 只有 8.6G，正常视频跑不动，但低分辨率可以接 —— serv 按任务尺寸精确放行。
    # 低分辨率豁免（min_vram_lowres）：832×480 这类小分辨率视频在 4070/5060ti 都占用时允许落到 4060。
    # 主人 2026-12-22 定：只要是 832×480 的视频生成任务，两张大卡都忙时可以给 4060。
    "video_short": {"min_vram": 12, "min_vram_lowres": 8, "models": ["minimax_h3"]},
    "video_long": {"min_vram": 12, "min_vram_lowres": 8, "models": ["minimax_h3"]},
}
ALL_KINDS = list(KIND_RULES) + ["blender"]


def _platform():
    """返回 linux / wsl / windows / unknown。自动部署仅 linux/wsl 支持。"""
    if os.name == "nt":
        return "windows"
    try:
        with open("/proc/version", encoding="utf-8", errors="ignore") as f:
            if "microsoft" in f.read().lower():
                return "wsl"
    except Exception:
        pass
    return "linux"


def _vram_gb():
    """用 nvidia-smi 取显卡显存（GB，向下取整到 0.1）。多卡取最大。"""
    candidates = [["nvidia-smi"], ["/usr/bin/nvidia-smi"], ["/mnt/c/Windows/System32/nvidia-smi.exe"]]
    for cmd in candidates:
        try:
            out = subprocess.run(
                cmd + ["--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=10,
            ).stdout or ""
            vals = []
            for line in out.splitlines():
                m = re.search(r"(\d+(?:\.\d+)?)", line)
                if m:
                    vals.append(float(m.group(1)) / 1024.0)
            if vals:
                return round(max(vals), 1)
        except Exception:
            continue
    try:
        import pynvml
        pynvml.nvmlInit()
        best = 0.0
        for i in range(pynvml.nvmlDeviceGetCount()):
            h = pynvml.nvmlDeviceGetHandleByIndex(i)
            best = max(best, pynvml.nvmlDeviceGetMemoryInfo(h).total / (1024 ** 3))
        if best:
            return round(best, 1)
    except Exception:
        pass
    return 0.0


def _model_files():
    """扫描本机 ComfyUI 的 models 目录，返回模型文件名集合（递归两层）。"""
    import comfy_restart
    roots = []
    try:
        for inst, cfg in (comfy_restart._instances() or {}).items():
            d = (cfg or {}).get("dir") or ""
            if d:
                roots.append(os.path.join(d, "models"))
    except Exception:
        pass
    for extra in (os.environ.get("CF_MODELS_DIR") or "").split(":"):
        extra = extra.strip()
        if extra:
            roots.append(extra)
    names = set()
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                if fn.lower().endswith((".safetensors", ".ckpt", ".gguf", ".bin")):
                    names.add(fn.lower())
            # 只看两层，避免全盘扫
            if dirpath.count(os.sep) - root.count(os.sep) >= 2:
                _dirs[:] = []
    return names


def _disk_free_gb(path="/"):
    try:
        st = shutil.disk_usage(path)
        return round(st.free / (1024 ** 3), 1)
    except Exception:
        return 0.0


def detect():
    """返回能力字典。"""
    plat = _platform()
    vram = _vram_gb()
    models = _model_files()
    kinds = []
    for kind, rule in KIND_RULES.items():
        # 门槛取「常规门槛」与「低分辨率门槛」里能满足的那个
        low = rule.get("min_vram_lowres")
        if vram < rule["min_vram"] and not (low is not None and vram >= low):
            continue
        if rule["models"]:
            # 至少要有一个所需模型（按前缀匹配）
            if not any(any(m.startswith(p) for p in rule["models"]) for m in models):
                continue
        kinds.append(kind)
    # TTS/ASR 默认所有主机都能做（CPU 即可）
    for k in ("tts", "asr"):
        if k not in kinds:
            kinds.append(k)
    # Blender 渲染能力：本机装了 Blender 才声明（task_kind='blender' 的 worker 侧执行通道）
    blender_info = {}
    try:
        import blender_jobs
        _bd = blender_jobs.detect()
        if _bd.get("installed"):
            if "blender" not in kinds:
                kinds.append("blender")
            blender_info = {
                "installed": True,
                "mode": _bd.get("mode") or "",
                "exe": _bd.get("exe") or "",
                "version": _bd.get("version") or "",
                "default_outdir": _bd.get("default_outdir") or "",
            }
    except Exception:
        pass
    caps = {
        "platform": plat,
        "vram_gb": vram,
        "kinds": kinds,
        "models": sorted(models)[:200],  # 只上报前 200 个，避免 DB 过大
        "disk_free_gb": _disk_free_gb("/"),
        "can_deploy": plat in ("linux", "wsl"),
        "blender": blender_info,
    }
    override = os.environ.get("CF_KINDS", "").strip()
    if override:
        caps["kinds"] = [k.strip() for k in override.split(",") if k.strip() in ALL_KINDS]
    return caps
