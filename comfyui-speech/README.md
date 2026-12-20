# comfyui-speech — ComfyFleet 语音自定义节点

把原 speech 服务（Kokoro 中文 TTS + SenseVoiceSmall ASR）迁移为 ComfyUI 自定义节点，
两个 ComfyUI 实例（4070 / 5060ti）共用同一份模型与同一套节点代码。

## 节点

| 节点 ID | 显示名 | 输入 | 输出 | 产物 |
|---|---|---|---|---|
| `SpeechKokoroTTS` | Speech Kokoro TTS (中文) | `text`、`voice`（默认 `zf_001`）、`speed`、`filename_prefix` | `AUDIO`、`file_path`(STRING) | `<output>/speech/tts_<prefix>.wav`，UI 返回 `audio` |
| `SpeechSenseVoiceASR` | Speech SenseVoice ASR (中文/多语) | `language`（auto/zh/en/yue/ja/ko）、`use_itn`、`filename_prefix`、可选 `audio`(AUDIO) 或 `audio_path` | `text`(STRING)、`file_path`(STRING) | `<output>/speech/asr_<prefix>.txt`，UI 返回 `text` 与 `files` |

分类：`ComfyFleet/Speech`。

### 输入说明

- **TTS**：`voice` 从 `kokoro-zh/voices/*.pt` 自动枚举（`zf_001` 等 103 个音色）；
  Kokoro 默认在 CPU 上跑（82M 小模型，避免抢占视频任务显存），可用环境变量
  `COMFY_SPEECH_KOKORO_DEVICE=cuda` 覆盖。
- **ASR**：两种传音频方式二选一：
  1. 接 ComfyUI 的 `AUDIO`（例如内置 `LoadAudio` 节点，文件放 ComfyUI input 目录）；
  2. 填 `audio_path`：绝对路径，或相对 ComfyUI input 目录的文件名。
  ASR 模型默认用 `cuda`（`COMFY_SPEECH_DEVICE=cpu` 可强制 CPU），加载失败会自动回退 CPU。

## 模型位置（共享）

两个实例启动参数均为 `--models-directory E:\05-Models`，节点从
`<models>/speech/` 下读取模型：

```
E:\05-Models\speech\kokoro-zh\        # Kokoro-82M-v1.1-zh：kokoro-v1_1-zh.pth、config.json、voices/*.pt（103 个）
E:\05-Models\speech\sensevoice\       # SenseVoiceSmall：model.pt、config.yaml、configuration.json、tokens.json、am.mvn、*.bpe.model
```

可在 WSL 中对应 `/mnt/e/05-Models/speech/`。环境变量覆盖：
`COMFY_SPEECH_MODELS_DIR`（整个 speech 目录）、`COMFY_SPEECH_KOKORO_DIR`、`COMFY_SPEECH_SENSEVOICE_DIR`。

## 依赖（Windows ComfyUI venv：`E:\06-Python\venv`）

- 已有：`torch`、`torchaudio`、`soundfile`、`transformers`、`huggingface_hub`、`modelscope`、`librosa` 等
- 已追加安装：`kokoro==0.9.4`、`misaki[zh]==0.9.4`、`funasr==1.4.29`
- 安装时用约束文件固定 `torch/torchaudio/torchvision/numpy/transformers/...` 避免被动升级。
  约束文件：`E:\06-Python\speech-constraints.txt`。

## 安装到 ComfyUI

把本目录（`comfyui-speech`）复制到每个实例的 `custom_nodes`：

```
E:\01-4070\custom_nodes\comfyui-speech\
E:\02-5060ti\custom_nodes\comfyui-speech\
```

新增节点后需要重启对应 ComfyUI 才会加载（**有任务运行时不要重启**，会中断任务）。

## 工作流（API 格式，可直接提交队列）

- `workflows/speech_tts.json`：`SpeechKokoroTTS`，文本「测试语音合成」，音色 `zf_001`
- `workflows/speech_asr.json`：`LoadAudio`（input 目录中的 `asr_test_zh.wav`）→ `SpeechSenseVoiceASR`
- `workflows/speech_tts_asr.json`：TTS → ASR 串接（自测用，一次产出 wav + txt）

通过 ComfyFleet 队列提交（t430 serv，`target_instance` 选 `4070` 或 `5060ti`）：

```bash
curl -s -X POST http://192.168.188.11:8787/api/queue-tasks \
  -H 'Content-Type: application/json' \
  -d '{"prompt": <workflow JSON 对象>, "target_instance": "4070",
       "title": "TTS 测试", "message": "测试语音合成", "conversation_id": "", "max_attempts": 3}'
```

## 与 worker 的产物收集

- TTS：UI 的 `audio: [{filename, subfolder:"speech", type:"output"}]` → worker 现有逻辑可直接收集 wav。
- ASR：txt 通过 UI 的 `files: [{filename, subfolder:"speech", type:"output"}]` 暴露；
  worker 需支持收集 `files` 这一类（见 `worker/task_queue.py` 的收集循环）。
  文字本身也通过 UI `text` 返回，ComfyUI 前端可显示。
