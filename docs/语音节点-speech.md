# 语音节点（ComfyUI TTS / ASR）

> 2026-12-20：把原 speech 服务（10600 上的 Kokoro-zh TTS + SenseVoiceSmall ASR）迁移为
> ComfyUI 自定义节点，模型、工作流与队列提交全部走 ComfyFleet，不再依赖 speech 服务的
> HTTP 接口。

## 1. 节点与源码

源码在 `comfyui-speech/`（本仓），安装到两个 ComfyUI 实例：

```
E:\01-4070\custom_nodes\comfyui-speech\
E:\02-5060ti\custom_nodes\comfyui-speech\
```

| 节点 ID | 显示名 | 输入 | 输出 | 产物 |
|---|---|---|---|---|
| `SpeechKokoroTTS` | Speech Kokoro TTS (中文) | `text`、`voice`（默认 `zf_001`）、`speed`、`filename_prefix` | `AUDIO`、`file_path` | `<output>/speech/tts_<prefix>.wav`（UI `audio`） |
| `SpeechSenseVoiceASR` | Speech SenseVoice ASR (中文/多语) | `language`、`use_itn`、`filename_prefix`、可选 `audio`(AUDIO) 或 `audio_path` | `text`、`file_path` | `<output>/speech/asr_<prefix>.txt`（UI `text` + `files`） |

分类均为 `ComfyFleet/Speech`。节点只在实际执行时导入 kokoro / misaki / funasr / torch，
导入自定义节点本身耗时为 0，不影响 ComfyUI 启动。

- TTS：Kokoro-82M-v1.1-zh，使用 `misaki.zh.ZHG2P(version="1.1")` 注音前端（与原服务一致）；
  默认跑 CPU（避免抢占视频任务显存），`COMFY_SPEECH_KOKORO_DEVICE=cuda` 可覆盖。
- ASR：SenseVoiceSmall（FunASR `AutoModel`），默认 CUDA（`COMFY_SPEECH_DEVICE=cpu` 可覆盖），
  CUDA 加载失败自动回退 CPU；`audio_path` 支持绝对路径或相对 ComfyUI input 目录的文件名。
- 输出文件名冲突时自动追加 `_2`、`_3` 后缀，不会覆盖已有产物。

## 2. 模型与依赖

两个实例启动参数均为 `--models-directory E:\05-Models`，节点按相对路径找模型
（WSL 下对应 `/mnt/e/05-Models/speech/`）：

```
E:\05-Models\speech\kokoro-zh\      Kokoro-82M-v1.1-zh（config.json、kokoro-v1_1-zh.pth、voices/*.pt 共 103 个）
E:\05-Models\speech\sensevoice\     SenseVoiceSmall（model.pt、config.yaml、configuration.json、tokens.json、am.mvn、*.bpe.model）
```

- Kokoro 模型从 `hf-mirror.com` 的 `hexgrad/Kokoro-82M-v1.1-zh` 下载（约 364 MB）。
- SenseVoice 从原 speech 服务模型目录复制（约 897 MB）。
- 环境变量覆盖：`COMFY_SPEECH_MODELS_DIR`（整个 speech 目录）、`COMFY_SPEECH_KOKORO_DIR`、
  `COMFY_SPEECH_SENSEVOICE_DIR`。

Windows ComfyUI venv（`E:\06-Python\venv`）追加安装：

```
kokoro==0.9.4
misaki[zh]==0.9.4
funasr==1.4.29
```

安装使用约束文件 `E:\06-Python\speech-constraints.txt` 固定原有 `torch==2.15.0`、
`torchaudio==2.11.1`、`torchvision==0.29.1`、`numpy==1.26.4`、`transformers==5.24.1`、
`tokenizers==0.23.3`、`huggingface_hub==2.4.0`、`modelscope==1.40.3`，未改动推理栈。

## 3. 工作流（ComfyUI API 格式）

本仓 `workflows/`：

| 文件 | 结构 | 说明 |
|---|---|---|
| `speech_tts.json` | `SpeechKokoroTTS`（text=「测试语音合成」，voice=zf_001） | 单独 TTS |
| `speech_asr.json` | `LoadAudio`（`asr_test_zh.wav`）→ `SpeechSenseVoiceASR` | 单独 ASR，音频放 ComfyUI input（两实例共用 `E:\03-input`） |
| `speech_tts_asr.json` | `SpeechKokoroTTS` → `SpeechSenseVoiceASR`（AUDIO 连线） | 串接自测，一次产出 wav + txt |

工作流中的 `text` / `audio` / `filename_prefix` 可直接改；节点 `id` 任意。

## 4. 队列提交

```bash
curl -s -X POST http://192.168.188.11:8787/api/queue-tasks \
  -H 'Content-Type: application/json' \
  -d "$(python3 - <<'PY'
import json
wf = json.load(open('workflows/speech_tts.json', encoding='utf-8'))
print(json.dumps({"prompt": wf, "target_instance": "4070",
                  "title": "TTS 测试", "message": "测试语音合成",
                  "conversation_id": "", "max_attempts": 3}, ensure_ascii=False))
PY
)"
```

- 提交后状态：`pending → locked → running → produced`；校验通过后 `POST /api/queue-tasks/<id>/verify`
  传 `{"ok": true}` 变 `verified`。
- 产物：TTS 的 `audio` 与 ASR 的 `files` 都由 worker 通过 `/view` 下载并上传到 serv
  （`/api/artifacts/<任务id>/<文件名>`，t430 落盘 `/var/comfyfleet/artifacts/<任务id>/`）。
- worker 侧改动：`worker/task_queue.py` 产物收集循环新增 `"files"` 类（ASR txt 用），
  已发布 worker `2026.12.20-39`。

## 5. 实测记录（2026-12-20）

### 5.1 环境与改动

- Windows venv：`E:\06-Python\venv` 安装 `kokoro==0.9.4`、`misaki[zh]==0.9.4`、`funasr==1.4.29`
  （约束文件 `E:\06-Python\speech-constraints.txt`），原有 torch 2.15.0+cu132 / torchaudio 2.11.1 未变。
- 模型：`E:\05-Models\speech\kokoro-zh`（364 MB，103 个音色，来源 hf-mirror 的
  `hexgrad/Kokoro-82M-v1.1-zh`）；`E:\05-Models\speech\sensevoice`（897 MB，从原 speech 服务模型目录复制）。
- 节点包安装到 `E:\01-4070\custom_nodes\comfyui-speech` 与
  `E:\02-5060ti\custom_nodes\comfyui-speech`；测试音频 `asr_test_zh.wav` 放在共享 input
  `E:\03-input\asr_test_zh.wav`。
- worker 改动：`worker/task_queue.py` 产物收集循环加入 `files`；`tests/worker-queue-test.py`
  增加 `test_on_comfy_done_collects_audio_and_files_artifacts`（6 个用例全过）。
- 发布并切换到 worker **2026.12.20-39**（`current.json` current=good=2026.12.20-39，
  `/api/machines` 显示 10600 在线）。

### 5.2 隔离验证（不占用生产实例）

用独立 base-directory 与 `--cpu --port 8190 --disable-all-custom-nodes --whitelist-custom-nodes comfyui-speech`
另起临时 ComfyUI（不碰 4070/5060ti，验证后已停）：

- 节点注册：`SpeechKokoroTTS`（text/voice/speed/filename_prefix → AUDIO, STRING）、
  `SpeechSenseVoiceASR`（language/use_itn/filename_prefix + 可选 audio/audio_path → STRING, STRING）。
- `speech_asr.json`：8.0 s 成功，输出 `text=测试语音合成。`、`files=asr_queue_asr.txt`。
- `speech_tts.json`：20.1 s（CPU 首次加载）成功，输出 `audio=tts_queue_tts.wav`（2.42 s）。
- `speech_tts_asr.json`（AUDIO 连线）：2.0 s 成功，同时产出 wav 与 txt。

### 5.3 队列实测（5060ti）

> 当时 4070 被用户新任务 #9011（12 段 R2V）占用且 #9012 排队，按规定不重启在跑任务的 4070；
> 5060ti 此时队列为空（#18 已被用户撤回），重启 5060ti 加载节点后测试。
> 4070 的节点文件已就位，待其队列空闲后重启即可加载。

| 任务 | 工作流 | 状态 | prompt_id | ComfyUI 执行 | 产物（serv） |
|---|---|---|---|---|---|
| #9016 | `speech_tts.json`（text=测试语音合成，voice=zf_001，prefix=queue_tts） | verified | f38e7fa7 | 8.24 s（含 Kokoro 首次加载） | `/api/artifacts/9016/tts_queue_tts.wav`，116444 B，PCM s16le 24 kHz 单声道 2.425 s |
| #9017 | `speech_asr.json`（LoadAudio `asr_test_zh.wav` → ASR，prefix=queue_asr） | verified | 41e514ac | 9.69 s（含 SenseVoice 首次加载） | `/api/artifacts/9017/asr_queue_asr.txt`，23 B，内容 `测试语音合成。` |
| #9019 | `speech_tts_asr.json`（TTS → ASR，prefix=queue_chain） | verified | dba6b014 | 1.43 s（模型已缓存） | `/api/artifacts/9019/tts_queue_chain.wav`（116444 B）+ `/api/artifacts/9019/asr_queue_chain.txt`（23 B，内容 `测试语音合成。`） |

- 队列耗时：#9016 claimed 16:24:48 → verified 16:25:00（约 12 s）；
  #9017 claimed 16:25:14 → verified 16:25:29（约 15 s）；#9019 claimed 16:26:46 → verified 16:26:52（约 6 s）。
- 自动校验：job-mcp 的产物校验循环校验通过（wav 文件头/ffprobe、txt 非空），状态自动 `produced → verified`。
- 产物落盘：t430 `/var/comfyfleet/artifacts/9016/`、`9017/`、`9019/` 均已确认文件存在。
- `/object_info` 注册确认：5060ti（8189）重启后 `SpeechKokoroTTS`、`SpeechSenseVoiceASR` 均可见；
  4070（8188）节点文件已复制但未重启加载（有用户任务在跑）。

### 5.4 备注 / 遗留

- 4070 需要在队列空闲后重启一次才能加载新节点（节点文件已在
  `E:\01-4070\custom_nodes\comfyui-speech`，模型共享无需再复制）。
- TTS 节点默认在 CPU 推理（82M 小模型，避免和视频任务抢显存）；ASR 默认 CUDA。
- ASR 的 txt 产物依赖 worker ≥ 2026.12.20-39 的 `files` 收集逻辑。
- 测试时发现 dev 上 `ssh dsh-host` 会因 `/etc/ssh/ssh_config.d` 属主不是 root 报
  `Bad owner or permissions`，本次用 `ssh -F ~/.ssh/config` 绕过；未修改系统配置。


## 6. 事故与加固：4060 上 SenseVoice 模型损坏（2026-12-21，job #9008）

### 6.1 现象

```
SpeechSenseVoiceASR：PytorchStreamReader failed reading zip archive: failed finding
central directory. This is an internal miniz error. If you are seeing this error,
there is a high likelihood that your checkpoint file is corrupted.
```

- 位置：r9000p worker、实例 4060（ComfyUI 8188），prompt_id `47fefdbf-926f-4920-b399-d53957072650`
- 工作流：`SpeechKokoroTTS` → `SpeechSenseVoiceASR`（节点 1 成功，节点 2 报错）
- 报错时刻 20:25:15，节点 1 已产出 `tts_tts_test.wav`，说明 TTS 侧模型正常

### 6.2 根因

**不是模型文件本身坏了，是「一边拷贝一边执行」。**

| 时间 | `E:\05-Models\speech\sensevoice\model.pt` 大小 |
|---|---|
| 20:25:15（报错时） | 422,051,840 字节（约 402 MB） |
| 20:28–20:30（正在被拷贝） | 逐步增长，约 70 MB/s |
| 20:30:43（拷完） | 936,291,369 字节（约 893 MB） |

判定证据：

1. 报错时文件只有正常大小的 **45%**，尾部 4MB **全是 0**（稀疏补零，拷贝未落盘的典型特征）；
2. 尾部 4MB 内找不到 zip 中央目录 `PK\x05\x06` → torch 才会说 "failed finding central directory"；
3. 文件在报错后 5 分钟内持续增长，说明有拷贝进程在写它（WSL 侧 `cat > model.pt`，PID 15390/15391）；
4. 拷完后文件 md5 = `f68e43213feb29605a145ded1cdcc1f4`，与 10600（dsh-host）上的完整副本**逐字节一致**；
5. 拷完后同一个工作流连续两次执行均成功（20:30:52 `b30ac7da`、20:32:15 `788511ca`）。

同目录其它文件（`config.yaml`、`configuration.json`、`tokens.json`、`am.mvn`、`*.bpe.model`）
与 10600 副本 md5 全部一致；`kokoro-zh` 的 `kokoro-v1_1-zh.pth`（510 个 zip 条目）与 103 个
`voices/*.pt` 也全部完好 —— 只有 `model.pt` 这一个文件当时在拷。

### 6.3 修复

**数据侧**：等拷贝完成，核对字节数与 md5（已一致，无需重新下载）。

**代码侧**：`comfyui-speech/nodes.py` 新增 `_check_torch_archive()`，在 `_load_kokoro` /
`_load_sensevoice` 真正 `torch.load` **之前**读文件末尾 64KB 自检：

- 文件不存在 → 明确说路径；
- 字节数与已知完整大小不符 → 报出「实际 / 期望 / 差多少」；
- 尾部找不到 zip 中央目录 `PK\x05\x06` → 报「存档不完整」；
- 尾部 4096 字节全是 0 → 报「拷贝未完成的典型特征」；
- 一并给出修复指引（重新拷贝、核对字节数与 md5、对照 10600 副本）。

代价：只读 64KB，加载耗时无感。收益：同类问题下次直接看到中文根因，不必再从
torch 的英文 zip 报错反推。

已知完整大小常量：`_SENSEVOICE_MODEL_BYTES = 936291369`、`_KOKORO_MODEL_BYTES = 327247856`；
设成 0 即关闭大小校验（换模型时不会误报）。

### 6.4 复测（走 serv 队列，target_instance=4060）

| 任务 | 工作流 | 状态 | prompt_id | 产物 |
|---|---|---|---|---|
| #9059 | `speech_tts_asr.json`（拷完、未加固时） | verified | 788511ca | wav 116444 B + txt 23 B（`测试语音合成。`） |
| #9060 | `speech_tts_asr.json`（加固版 nodes.py 已同步后） | verified | d5cf1a6a | wav 116444 B + txt 23 B（`测试语音合成。`） |

- #9060 的 ComfyUI 执行记录：`status_str=success`、`completed=true`，两个节点 output 齐全。
- 加固版在 Windows ComfyUI venv（`E:\ComfyUI\venv\python.exe`）内实测：完好文件自检通过；
  用真实完整文件截断到 45% 造的坏文件被拦下，报错点名「大小不符 + 尾部无中央目录」。
- 单元测试：`tests/speech-model-integrity-test.py`（11 项，含「旧代码会失败」的回归验证）。

### 6.5 遗留提醒

- `E:\05-Models\speech` 是**两个实例共享**的模型目录。往里拷大文件时，
  要么先拷到临时文件再 `mv` 原子替换，要么确保拷贝期间没有任务执行；
  否则任何一边执行都会撞上「半截文件」。
- 本次拷贝是**从 WSL 侧用 `cat >` 重定向写的**，不是原子操作 —— 这正是漏洞来源。
