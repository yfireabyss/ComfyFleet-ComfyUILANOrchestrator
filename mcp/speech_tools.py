"""job-mcp 本机语音辅助工具（dev 本机）：extract_audio / list_deliverables。

背景：10600 上原 speech 服务（FastAPI :8090）下线迁移——
  - TTS / ASR 由 ComfyUI 队列工作流承担（经 job MCP 的 submit_task 提交）；
  - 其余能脱离 speech 服务的工具（抽音频、列产物）合并进 dev 本机唯一的 MCP（job-mcp）。
数据目录：/home/fireabyss/speech-data/（可用环境变量 CF_SPEECH_DATA_DIR 覆盖）
    audio/      抽出的 wav（16kHz 单声道 PCM，适合直接送入 ASR）
    tts/        （预留）TTS 产物
    transcript/ （预留）转写文本
"""
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime

# 数据根目录：默认 dev 本机 /home/fireabyss/speech-data
DATA_DIR = os.environ.get("CF_SPEECH_DATA_DIR", "/home/fireabyss/speech-data")
# 统一抽成 16kHz 单声道 16bit PCM wav，与 ASR 输入要求一致
SAMPLE_RATE = int(os.environ.get("CF_SPEECH_SAMPLE_RATE", "16000"))
# 已知产物类型（子目录）；其它子目录也允许列，但按真实目录扫描
KINDS = ("audio", "tts", "transcript")


def _ffmpeg_bin():
    """定位本机 ffmpeg：环境变量 → PATH → /usr/bin/ffmpeg。"""
    cand = os.environ.get("CF_FFMPEG_BIN") or shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
    if not cand or not os.path.isfile(cand):
        raise RuntimeError("未找到 ffmpeg（请安装 ffmpeg 或设置 CF_FFMPEG_BIN）")
    return cand


def _ffprobe_bin():
    """定位本机 ffprobe（可选：仅用于回填时长，没有也不影响抽取）。"""
    cand = os.environ.get("CF_FFPROBE_BIN") or shutil.which("ffprobe") or "/usr/bin/ffprobe"
    return cand if cand and os.path.isfile(cand) else ""


def _safe_stem(name, default="audio"):
    """文件名去路径、去扩展名、剔除危险字符，保留中文与常见字符。"""
    raw = os.path.basename(str(name or "").strip())
    stem = os.path.splitext(raw)[0]
    stem = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", stem).strip("._")
    return stem or default


def _unique_path(directory, stem):
    """重名时追加时间戳（仍冲突再加序号），不覆盖已有产物。"""
    target = os.path.join(directory, stem + ".wav")
    if not os.path.exists(target):
        return target
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = os.path.join(directory, f"{stem}-{stamp}.wav")
    n = 1
    while os.path.exists(target):
        target = os.path.join(directory, f"{stem}-{stamp}-{n}.wav")
        n += 1
    return target


def _probe_duration(path):
    """ffprobe 取音频时长（秒）；失败返回 None。"""
    probe = _ffprobe_bin()
    if not probe:
        return None
    try:
        r = subprocess.run(
            [probe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30,
        )
        if r.returncode == 0:
            return round(float((r.stdout or "").strip()), 3)
    except Exception:
        pass
    return None


def extract_audio(file_path, out_name=None):
    """用本机 ffmpeg 从视频/音频文件抽音轨为 wav，保存到数据目录 audio/。"""
    src = os.path.expanduser(str(file_path or "").strip())
    if not src:
        raise ValueError("file_path 不能为空")
    if not os.path.isabs(src):
        # 相对路径按当前进程工作目录解析（服务由 systemd 启动，工作目录为 /home/fireabyss 左右）
        src = os.path.abspath(src)
    if not os.path.exists(src):
        raise FileNotFoundError(f"源文件不存在：{src}")
    if not os.path.isfile(src):
        raise ValueError(f"file_path 不是普通文件：{src}")

    audio_dir = os.path.join(DATA_DIR, "audio")
    os.makedirs(audio_dir, exist_ok=True)

    stem = _safe_stem(out_name if out_name else src)
    target = _unique_path(audio_dir, stem)
    tmp = target + ".part"

    ffmpeg = _ffmpeg_bin()
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", src, "-vn",
        "-ac", "1", "-ar", str(SAMPLE_RATE),
        "-c:a", "pcm_s16le", "-f", "wav", tmp,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            msg = ((r.stderr or "") + (r.stdout or "")).strip()
            raise RuntimeError(f"ffmpeg 抽取音频失败（rc={r.returncode}）：{msg[:500]}")
        if not os.path.isfile(tmp) or os.path.getsize(tmp) <= 0:
            raise RuntimeError("ffmpeg 未生成有效音频文件")
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass

    size = os.path.getsize(target)
    return {
        "ok": True,
        "file": os.path.basename(target),
        "path": target,
        "bytes": size,
        "duration_s": _probe_duration(target),
        "sample_rate": SAMPLE_RATE,
        "channels": 1,
        "source": src,
    }


def list_deliverables(kind=None, limit=100):
    """列出数据目录下的产物（不传 kind 扫全部子目录；返回路径/大小/mtime）。"""
    root = os.path.abspath(os.path.expanduser(DATA_DIR))
    kind = str(kind or "").strip()
    if kind:
        # 禁止目录穿越，只允许单层目录名
        if "/" in kind or "\\" in kind or kind in (".", "..") or kind.startswith("."):
            raise ValueError(f"非法 kind：{kind}")
        bases = [kind]
    else:
        bases = []
        if os.path.isdir(root):
            bases = sorted(
                d for d in os.listdir(root)
                if os.path.isdir(os.path.join(root, d)) and not d.startswith(".")
            )

    try:
        limit = int(limit)
    except Exception:
        limit = 100
    if limit <= 0:
        limit = 100
    limit = min(limit, 1000)

    items = []
    for k in bases:
        base = os.path.join(root, k)
        if not os.path.isdir(base):
            continue
        # 只列目录内普通文件（递归，跳过隐藏文件）
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for fn in filenames:
                if fn.startswith("."):
                    continue
                p = os.path.join(dirpath, fn)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                items.append({
                    "kind": k,
                    "name": os.path.relpath(p, base),
                    "path": p,
                    "bytes": st.st_size,
                    "mtime": int(st.st_mtime),
                    "mtime_iso": datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds"),
                })

    items.sort(key=lambda it: it["mtime"], reverse=True)
    total = len(items)
    files = items[:limit]
    return {
        "ok": True,
        "root": root,
        "kind": kind or "all",
        "count": len(files),
        "total": total,
        "truncated": len(files) < total,
        "files": files,
    }


TOOLS = [
    {
        "name": "extract_audio",
        "description": "从视频/音频文件抽取音轨为 16kHz 单声道 PCM wav，保存到 dev 本机数据目录（默认 /home/fireabyss/speech-data/audio/）。file_path 必须是 dev 本机可访问的本地文件路径；返回 {ok, file, path, bytes, duration_s}。ASR 转写请走 ComfyUI 的语音 ASR 工作流（经 submit_task 提交）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "dev 本机可访问的视频/音频文件路径（建议绝对路径）"},
                "out_name": {"type": "string", "description": "输出文件名（可选；默认取源文件名去扩展名，重名自动追加时间戳）"},
            },
            "required": ["file_path"],
        },
    },
    {
        "name": "list_deliverables",
        "description": "列出 dev 本机语音数据目录（默认 /home/fireabyss/speech-data/）下的产物文件，可按 kind（audio/tts/transcript 等）过滤；返回每个文件的路径、大小、修改时间。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "description": "产物类型子目录（audio/tts/transcript 等，可选；不传列全部）"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 100"},
            },
        },
    },
]


def _tool_result(text, is_error=False):
    return {"content": [{"type": "text", "text": str(text)}], "isError": bool(is_error)}


def _call_tool(name, args):
    """工具调用入口：返回 MCP 标准 result（content 内为 JSON 文本）。"""
    args = args or {}
    try:
        if name == "extract_audio":
            res = extract_audio(args.get("file_path"), args.get("out_name"))
            return _tool_result(json.dumps(res, ensure_ascii=False))
        if name == "list_deliverables":
            res = list_deliverables(args.get("kind"), args.get("limit") or 100)
            return _tool_result(json.dumps(res, ensure_ascii=False))
        raise ValueError(f"unknown tool: {name}")
    except Exception as exc:
        return _tool_result(f"error: {exc}", True)
