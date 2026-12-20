# -*- coding: utf-8 -*-
"""ComfyFleet Speech 自定义节点包。

把 ComfyFleet speech 服务里的两个本地语音模型迁到 ComfyUI：
  1. Speech Kokoro TTS    —— Kokoro-82M-v1.1-zh 中文语音合成（返回 AUDIO + 保存 wav）
  2. Speech SenseVoice ASR —— FunAudioLLM/SenseVoiceSmall 语音识别（返回 STRING + 保存 txt）

节点默认从 ComfyUI 的 models 目录下的 speech/ 子目录读取模型（两个实例启动参数
都是 --models-directory E:\\05-Models，所以共享 E:\\05-Models\\speech），
输出写到 ComfyUI 的 output 目录下的 speech/ 子目录，便于 ComfyFleet worker 收集。
"""

from .nodes import SpeechKokoroTTS, SpeechSenseVoiceASR

NODE_CLASS_MAPPINGS = {
    "SpeechKokoroTTS": SpeechKokoroTTS,
    "SpeechSenseVoiceASR": SpeechSenseVoiceASR,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "SpeechKokoroTTS": "Speech Kokoro TTS (中文)",
    "SpeechSenseVoiceASR": "Speech SenseVoice ASR (中文/多语)",
}

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS"]
