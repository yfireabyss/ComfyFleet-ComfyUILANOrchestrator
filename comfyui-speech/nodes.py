# -*- coding: utf-8 -*-
"""ComfyFleet Speech 节点实现（Kokoro 中文 TTS + SenseVoice ASR）。

设计要点：
- 重依赖（kokoro / misaki / funasr / torch / soundfile）全部在节点执行时才导入，
  保证 ComfyUI 启动和 /object_info 枚举很快，也不会因为某个可选依赖缺失拖垮启动；
- 模型路径相对 ComfyUI 的 models 目录定位：<models>/speech/kokoro-zh 与
  <models>/speech/sensevoice，可用环境变量 COMFY_SPEECH_MODELS_DIR 覆盖；
- 输出文件写到 <output>/speech/ 下（tts_<prefix>.wav / asr_<prefix>.txt），
  并在 UI 结果里给出 audio / files 列表，ComfyFleet worker 通过 /view 收集产物；
- 模型对象按进程缓存并加锁复用，避免每次执行重复加载。
"""

import os
import re
import sys
import threading
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# 路径与通用小工具
# ---------------------------------------------------------------------------

_OUTPUT_SUBDIR = "speech"       # output / input 下的统一子目录
_DEFAULT_MODELS_DIR = r"E:\05-Models\speech"   # 两个实例的 --models-directory 共享目录

_MODEL_LOCK = threading.Lock()
_TTS_CACHE = {}     # key: (kokoro_dir,) -> (pipeline, sample_rate)
_ASR_CACHE = {}     # key: (sensevoice_dir, device) -> AutoModel 实例


def _ensure_utf8_stdout():
    """Windows 控制台默认 GBK：把标准输出切到 UTF-8，保证中文日志在 ComfyUI 日志里可读。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
            if enc and enc != "utf8" and hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _models_root() -> str:
    """语音模型根目录：优先环境变量，其次 <ComfyUI models_dir>/speech。"""
    env = os.environ.get("COMFY_SPEECH_MODELS_DIR", "").strip()
    if env:
        return env
    try:
        import folder_paths  # ComfyUI 运行期提供
        base = getattr(folder_paths, "models_dir", "")
        if base:
            return os.path.join(base, _OUTPUT_SUBDIR)
    except Exception:
        pass
    return _DEFAULT_MODELS_DIR


def _kokoro_dir() -> str:
    env = os.environ.get("COMFY_SPEECH_KOKORO_DIR", "").strip()
    return env or os.path.join(_models_root(), "kokoro-zh")


def _sensevoice_dir() -> str:
    env = os.environ.get("COMFY_SPEECH_SENSEVOICE_DIR", "").strip()
    return env or os.path.join(_models_root(), "sensevoice")


def _output_dir() -> str:
    """ComfyUI 输出目录（/view 能读到的位置）。"""
    try:
        import folder_paths
        return folder_paths.get_output_directory()
    except Exception:
        return os.environ.get("COMFY_SPEECH_OUTPUT_DIR") or str(Path(__file__).resolve().parent / "output")


def _input_dir() -> str:
    """ComfyUI 输入目录（LoadAudio 放文件的地方），用于解析相对 audio_path。"""
    try:
        import folder_paths
        return folder_paths.get_input_directory()
    except Exception:
        return os.environ.get("COMFY_SPEECH_INPUT_DIR") or ""


def _safe_prefix(prefix: str, fallback: str = "speech") -> str:
    """把用户给的 prefix 清洗成安全文件名片段（保留中文、字母、数字、._-）。"""
    s = re.sub(r"[^\w.\-]+", "_", str(prefix or "").strip(), flags=re.UNICODE)
    s = s.strip("._-")
    return s or fallback


def _ensure_dir(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def _unique_file(folder: str, stem: str, ext: str) -> str:
    """在 folder 下找不冲突的文件名：stem.ext、stem_2.ext、stem_3.ext ..."""
    candidate = os.path.join(folder, stem + ext)
    n = 2
    while os.path.exists(candidate):
        candidate = os.path.join(folder, f"{stem}_{n}{ext}")
        n += 1
    return candidate


def _speech_output_path(filename: str) -> tuple[str, str]:
    """返回 (磁盘绝对路径, subfolder)；子目录固定 speech，确保 /view 可读。"""
    root = _output_dir()
    folder = _ensure_dir(os.path.join(root, _OUTPUT_SUBDIR))
    return os.path.join(folder, filename), _OUTPUT_SUBDIR


def _list_kokoro_voices() -> list:
    """列出 kokoro-zh/voices/*.pt 音色；目录不存在时返回空列表。"""
    vd = os.path.join(_kokoro_dir(), "voices")
    try:
        return sorted(p.stem for p in Path(vd).glob("*.pt"))
    except Exception:
        return []


# torch 的 .pt / .pth 都是 zip 容器，中央目录（EOCD）在文件末尾。
_ZIP_EOCD = b"PK\x05\x06"
_ZIP_SCAN = 64 * 1024   # EOCD 固定 22 字节 + 注释最多 64KB
_TAIL_ZERO_PROBE = 4096


def _check_torch_archive(path: str, label: str, expected_bytes: int = 0) -> None:
    """加载前校验 torch 存档（zip 容器）是否完整，损坏时抛带排查指引的中文错误。

    背景（job #9008，2026-12-21）：r9000p 的 E:\\05-Models\\speech\\sensevoice\\model.pt
    在一次**未完成的拷贝**过程中被执行 —— 当时只有 422MB（正常 936MB），尾部全是 0，
    于是 torch.load 抛的是
    "PytorchStreamReader failed reading zip archive: failed finding central directory"，
    完全看不出「文件没拷完」，白排查了一轮。

    这里只读文件末尾 64KB，代价可忽略，但能把「多大、缺什么、怎么修」直接写进报错。
    """
    if not os.path.isfile(path):
        raise RuntimeError(f"{label} 模型文件不存在：{path}")
    size = os.path.getsize(path)
    problems = []
    if expected_bytes and size != expected_bytes:
        delta = expected_bytes - size
        problems.append(
            f"大小 {size} 字节，期望 {expected_bytes} 字节"
            f"（{'少' if delta > 0 else '多'} {abs(delta)}）"
        )
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, size - _ZIP_SCAN))
            tail = fh.read()
        if _ZIP_EOCD not in tail:
            problems.append("文件尾部找不到 zip 中央目录（PK\\x05\\x06），存档不完整")
        if size >= _TAIL_ZERO_PROBE:
            with open(path, "rb") as fh:
                fh.seek(size - _TAIL_ZERO_PROBE)
                if not fh.read().strip(b"\x00"):
                    problems.append(f"文件尾部 {_TAIL_ZERO_PROBE} 字节全是 0（拷贝未完成的典型特征）")
    except OSError as exc:
        problems.append(f"读取失败：{exc}")
    if not problems:
        return
    raise RuntimeError(
        f"{label} 模型文件已损坏：{path}（{size} 字节）\n"
        "  - " + "\n  - ".join(problems) + "\n"
        "  常见原因：拷贝/下载中断、边拷边用、磁盘写入未落盘。\n"
        "  修复：从完整副本重新拷贝，拷完核对字节数与 md5 再执行；"
        "本机可对照 10600 的 E:\\05-Models\\speech 下同名文件。"
    )


def _resolve_device(kind: str) -> str:
    """设备选择：环境变量 > 自动（有 CUDA 用 cuda，否则 cpu）。"""
    env = os.environ.get("COMFY_SPEECH_DEVICE", "").strip()
    if env:
        return env
    if kind == "kokoro":
        # Kokoro 82M 很小，默认走 CPU，避免和队列里的大视频任务抢显存
        return os.environ.get("COMFY_SPEECH_KOKORO_DEVICE", "cpu").strip() or "cpu"
    try:
        import torch
        return "cuda" if torch.cuda.is_available() else "cpu"
    except Exception:
        return "cpu"


# ---------------------------------------------------------------------------
# Kokoro TTS
# ---------------------------------------------------------------------------

_KOKORO_SR = 24000
# 已知完整大小（字节）：Kokoro-82M-v1.1-zh。为 0 表示不做大小校验（换模型时不至于误报）
_KOKORO_MODEL_BYTES = 327247856


def _load_kokoro():
    """懒加载并缓存 Kokoro pipeline（含 misaki 1.1 注音前端，与 speech 服务一致）。"""
    kdir = _kokoro_dir()
    key = os.path.abspath(kdir)
    _ensure_utf8_stdout()
    with _MODEL_LOCK:
        cached = _TTS_CACHE.get(key)
        if cached is not None:
            return cached
        model_file = os.path.join(kdir, "kokoro-v1_1-zh.pth")
        config_file = os.path.join(kdir, "config.json")
        if not os.path.isfile(model_file) or not os.path.isfile(config_file):
            raise RuntimeError(
                f"Kokoro 模型不完整：{kdir}（需要 kokoro-v1_1-zh.pth 与 config.json）"
            )
        # 加载前先自检：文件没拷完时 torch.load 只会抛「zip 中央目录找不到」，看不出根因
        _check_torch_archive(model_file, "Kokoro", _KOKORO_MODEL_BYTES)
        from kokoro import KModel, KPipeline
        from misaki.zh import ZHG2P
        t0 = time.time()
        kmodel = KModel(
            repo_id="hexgrad/Kokoro-82M-v1.1-zh",
            config=config_file,
            model=model_file,
        ).eval()
        pipeline = KPipeline(
            lang_code="z",
            repo_id="hexgrad/Kokoro-82M-v1.1-zh",
            model=kmodel,
            device="cpu",       # 传入已有 KModel 时不会重新创建/迁移，保持 CPU
        )
        pipeline.g2p = ZHG2P(version="1.1")   # 注音前端，必须；否则读音出错
        print(f"[Speech][TTS] Kokoro 模型加载完成，用时 {time.time() - t0:.1f}s：{kdir}", flush=True)
        _TTS_CACHE[key] = pipeline
        return pipeline


class SpeechKokoroTTS:
    """Kokoro-82M-v1.1-zh 中文 TTS 节点。

    输入：text（多行文本）、voice（音色名，默认 zf_001）、speed（语速）、filename_prefix。
    输出：AUDIO（可接 SaveAudio/其他音频节点）+ 生成的 wav 文件路径。
    同时保存 wav 到 <output>/speech/tts_<prefix>.wav 并在 UI 返回 audio 列表。
    """

    CATEGORY = "ComfyFleet/Speech"
    RETURN_TYPES = ("AUDIO", "STRING")
    RETURN_NAMES = ("audio", "file_path")
    OUTPUT_NODE = True
    FUNCTION = "synthesize"

    @classmethod
    def INPUT_TYPES(cls):
        voices = _list_kokoro_voices() or ["zf_001"]
        default_voice = "zf_001" if "zf_001" in voices else voices[0]
        return {
            "required": {
                "text": ("STRING", {"multiline": True, "default": "测试语音合成"}),
                "voice": (voices, {"default": default_voice}),
                "speed": ("FLOAT", {"default": 1.0, "min": 0.5, "max": 2.0, "step": 0.05}),
                "filename_prefix": ("STRING", {"default": "speech"}),
            }
        }

    @classmethod
    def VALIDATE_INPUTS(cls, voice=None, **kwargs):
        """音色文件存在性校验（不在 voices 列表时给出中文提示）。"""
        if voice is None:
            return True
        if not os.path.isfile(os.path.join(_kokoro_dir(), "voices", f"{voice}.pt")):
            return f"未知 Kokoro 音色：{voice}（可用：{', '.join(_list_kokoro_voices()[:8])} ...）"
        return True

    def synthesize(self, text, voice, speed=1.0, filename_prefix="speech"):
        import numpy as np
        import torch

        text = str(text or "").strip()
        if not text:
            raise ValueError("TTS 文本为空，请填写 text。")
        _ensure_utf8_stdout()
        voice = str(voice or "zf_001").strip()
        voice_path = os.path.join(_kokoro_dir(), "voices", f"{voice}.pt")
        if not os.path.isfile(voice_path):
            raise RuntimeError(
                f"未知 Kokoro 音色：{voice}（可用：{', '.join(_list_kokoro_voices()[:8])} ...）"
            )
        speed = float(speed)
        t0 = time.time()
        pipeline = _load_kokoro()
        chunks = []
        for res in pipeline(text, voice=voice_path, speed=speed):
            a = getattr(res, "audio", None)
            if a is None:
                continue
            if hasattr(a, "detach"):
                a = a.detach().cpu().numpy()
            arr = np.asarray(a, dtype=np.float32).reshape(-1)
            if arr.size:
                chunks.append(arr)
        if not chunks:
            raise RuntimeError("Kokoro 未生成音频，请检查文本内容。")
        audio = np.concatenate(chunks).astype(np.float32)
        dur = len(audio) / float(_KOKORO_SR)

        # 保存 wav 到 output/speech/tts_<prefix>.wav
        prefix = _safe_prefix(filename_prefix)
        disk_path, subfolder = _speech_output_path("")
        fname = f"tts_{prefix}.wav"
        full = _unique_file(disk_path, os.path.splitext(fname)[0], ".wav")
        fname = os.path.basename(full)
        try:
            import soundfile as sf
            sf.write(full, audio, _KOKORO_SR, subtype="PCM_16")
        except Exception:
            # soundfile 不可用时退回 torchaudio
            import torchaudio
            torchaudio.save(full, torch.from_numpy(audio).reshape(1, -1), _KOKORO_SR)

        waveform = torch.from_numpy(audio).reshape(1, 1, -1).float()
        audio_out = {"waveform": waveform, "sample_rate": _KOKORO_SR}
        ui = {
            "audio": [{"filename": fname, "subfolder": subfolder, "type": "output"}],
            "text": [f"TTS 完成：音色={voice}，语速={speed}，时长={dur:.2f}s，文件={full}"],
        }
        print(
            f"[Speech][TTS] 文本 {len(text)} 字 -> {full}（音色 {voice}，{dur:.2f}s，"
            f"耗时 {time.time() - t0:.2f}s）",
            flush=True,
        )
        # 返回 ui 与结果；result 依次对应 RETURN_TYPES
        return {"ui": ui, "result": (audio_out, full)}


# ---------------------------------------------------------------------------
# SenseVoice ASR
# ---------------------------------------------------------------------------

_ASR_CACHE_LOCK = threading.Lock()
# SenseVoiceSmall 已知完整大小（字节）；为 0 表示不做大小校验
_SENSEVOICE_MODEL_BYTES = 936291369


def _load_sensevoice(device: str):
    """懒加载并缓存 FunASR SenseVoiceSmall 模型。"""
    svdir = _sensevoice_dir()
    key = (os.path.abspath(svdir), device)
    _ensure_utf8_stdout()
    with _MODEL_LOCK:
        cached = _ASR_CACHE.get(key)
        if cached is not None:
            return cached
        if not os.path.isdir(svdir):
            raise RuntimeError(f"SenseVoice 模型目录不存在：{svdir}")
        # 加载前先自检：文件没拷完时 funasr/torch 只会抛「zip 中央目录找不到」，看不出根因
        _check_torch_archive(
            os.path.join(svdir, "model.pt"), "SenseVoice", _SENSEVOICE_MODEL_BYTES
        )
        from funasr import AutoModel
        t0 = time.time()
        try:
            model = AutoModel(model=svdir, device=device, disable_update=True)
        except Exception as exc:
            if device != "cpu":
                print(f"[Speech][ASR] {device} 加载失败（{exc}），回退 CPU", flush=True)
                model = AutoModel(model=svdir, device="cpu", disable_update=True)
                key = (os.path.abspath(svdir), "cpu")
            else:
                raise
        print(f"[Speech][ASR] SenseVoice 模型加载完成，设备={key[1]}，用时 {time.time() - t0:.1f}s：{svdir}", flush=True)
        _ASR_CACHE[key] = model
        return model


def _resample_16k(x, sr: int):
    """任意采样率单声道 float32 -> 16k 单声道 float32。"""
    import numpy as np
    x = np.asarray(x, dtype=np.float32).reshape(-1)
    sr = int(sr or 16000)
    if sr == 16000:
        return np.ascontiguousarray(x, dtype=np.float32)
    n = int(round(len(x) * 16000 / sr))
    if n <= 0:
        return np.zeros(0, dtype=np.float32)
    xi = np.linspace(0, len(x) - 1, n)
    return np.ascontiguousarray(np.interp(xi, np.arange(len(x)), x).astype(np.float32))


def _read_audio_file(path: str):
    """用 soundfile 读音频文件 -> 16k 单声道 numpy float32；失败时退回 torchaudio。"""
    import numpy as np
    try:
        import soundfile as sf
        data, sr = sf.read(path, dtype="float32", always_2d=False)
        arr = np.asarray(data, dtype=np.float32)
        if arr.ndim > 1:
            arr = arr.mean(axis=1)
        return _resample_16k(arr, sr)
    except Exception:
        import torchaudio
        wav, sr = torchaudio.load(path)
        if wav.dim() == 2:
            wav = wav.mean(dim=0, keepdim=False)
        return _resample_16k(wav.detach().cpu().float().numpy(), sr)


class SpeechSenseVoiceASR:
    """SenseVoiceSmall 语音识别节点。

    输入二选一：
      - audio：接 ComfyUI AUDIO（例如 LoadAudio 节点）；
      - audio_path：直接给 wav 路径（绝对路径，或相对 ComfyUI input 目录的文件名）。
    输出：转写文本 STRING + 保存的 txt 路径；同时保存到 <output>/speech/asr_<prefix>.txt，
    并在 UI 中返回 text（前端显示）和 files（供 ComfyFleet worker 收集）。
    """

    CATEGORY = "ComfyFleet/Speech"
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("text", "file_path")
    OUTPUT_NODE = True
    FUNCTION = "transcribe"

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "language": (["auto", "zh", "en", "yue", "ja", "ko"], {"default": "zh"}),
                "use_itn": ("BOOLEAN", {"default": True}),
                "filename_prefix": ("STRING", {"default": "speech"}),
            },
            "optional": {
                "audio": ("AUDIO",),
                "audio_path": ("STRING", {"default": "", "multiline": False}),
            },
        }

    def _resolve_audio_path(self, audio_path: str) -> str:
        """解析 audio_path：绝对路径直接用；相对路径先查 ComfyUI input 目录。"""
        p = str(audio_path or "").strip().strip('"')
        if not p:
            return ""
        if os.path.isabs(p) and os.path.isfile(p):
            return p
        # 相对路径：优先 input 目录
        idir = _input_dir()
        if idir:
            cand = os.path.join(idir, p)
            if os.path.isfile(cand):
                return cand
        # 再试 output 目录（例如上一节点刚生成的 wav）
        odir = _output_dir()
        cand = os.path.join(odir, p)
        if os.path.isfile(cand):
            return cand
        cand = os.path.join(odir, _OUTPUT_SUBDIR, p)
        if os.path.isfile(cand):
            return cand
        # 最后按原样
        return p if os.path.isfile(p) else ""

    def transcribe(self, language="zh", use_itn=True, filename_prefix="speech", audio=None, audio_path=""):
        import numpy as np

        _ensure_utf8_stdout()
        t0 = time.time()
        if audio is not None:
            # ComfyUI AUDIO: {"waveform": [B, C, T], "sample_rate": int}
            wf = audio.get("waveform") if isinstance(audio, dict) else None
            sr = int(audio.get("sample_rate", 16000)) if isinstance(audio, dict) else 16000
            if wf is None:
                raise ValueError("audio 输入缺少 waveform 字段。")
            if wf.dim() == 3:
                wf = wf[0]
            if wf.dim() == 2:
                wf = wf.mean(dim=0)
            arr = wf.detach().cpu().float().numpy()
            samples = _resample_16k(arr, sr)
            src_desc = "AUDIO 输入"
        else:
            resolved = self._resolve_audio_path(audio_path)
            if not resolved:
                raise ValueError(
                    "未提供可用音频：请连接 audio（AUDIO）输入，或填写 audio_path"
                    "（绝对路径 / 相对 ComfyUI input 目录的文件名）。"
                )
            samples = _read_audio_file(resolved)
            src_desc = resolved

        if samples.size == 0:
            raise RuntimeError(f"音频为空，无法识别：{src_desc}")

        device = _resolve_device("asr")
        model = _load_sensevoice(device)
        lang = str(language or "zh").strip()
        if lang == "auto":
            lang = "auto"
        res = model.generate(
            input=samples,
            cache={},
            language=lang,
            use_itn=bool(use_itn),
            batch_size_s=60,
            merge_vad=True,
            merge_length_s=15,
        )
        raw = res[0].get("text", "") if res else ""
        text = re.sub(r"<\|[^|]*\|>", "", str(raw)).strip()
        dur = len(samples) / 16000.0

        # 保存转写文本到 output/speech/asr_<prefix>.txt
        prefix = _safe_prefix(filename_prefix)
        disk_folder, subfolder = _speech_output_path("")
        full = _unique_file(disk_folder, f"asr_{prefix}", ".txt")
        fname = os.path.basename(full)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")

        ui = {
            "text": [text],
            "files": [{"filename": fname, "subfolder": subfolder, "type": "output"}],
        }
        print(
            f"[Speech][ASR] {src_desc} -> {full}（语言={lang}，音频 {dur:.2f}s，"
            f"文本 {len(text)} 字，耗时 {time.time() - t0:.2f}s）：{text[:80]}",
            flush=True,
        )
        return {"ui": ui, "result": (text, full)}
