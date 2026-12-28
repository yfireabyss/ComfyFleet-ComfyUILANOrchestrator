---
version: 2026.12.28-3
updated_at: 2026-12-28T10:35:00+08:00
---

> **版本号读法**：`YYYY.MM.DD-N`
> - `YYYY.MM.DD` = 该次改动的日期（北京时间）
> - `N` = **当日第几次规约改动**，每天从 1 重新开始（当日单调递增、跨天重置）
>   - 例：`2026.12.24-1` = 12-24 当天的第 1 版
> - 历史上曾有「全局序号」口径（`-18`…`-28` 跨天不重置）；**从 2026-12-24 起改为当日序号**，旧号不再使用
> - **改规约必须用 `node scripts/bump-rules-version.mjs` 自动递增**，不要手写数字
> - 同一格式也用于 **serv / job-mcp / worker 的发布版本号**（各自独立计数、每天从 1 重新开始）：serv 用 `scripts/bump-serv-version.mjs`，job-mcp / worker 发布包构建脚本不传版本号时自动取当日下一个号

# ComfyFleet MCP 规约（对外暴露版）

> 本文件是 job MCP 对外暴露的现行规约，带独立版本号。它与 MCP 代码版本分开管理：
> 修改本文件（版本号 + 正文）后，MCP 的 `get_rules` 工具与新建 job 的提示会自动读取最新版，**无需重新发布 MCP**。
> 位置：serv `rules/mcp-rules.md`（也可 PUT `/api/rules` 更新）。

## 1. 任务提交
- 所有 ComfyUI 生成任务统一通过 job MCP `submit_task` 提交到 serv 队列，然后轮询 `/api/queue-tasks/<id>` 到 `verified`（成功）或 `failed/error`（失败）再回报。
  - **⚠ 禁止绕过 MCP 直提 serv**（curl / urllib 打 `POST /api/queue-tasks`）：serv 强制校验 MCP 提交签名，无签名或签名不符一律 **403 拒绝**（直提会绕过提交前预检与 H3 规约，实测 2026-12-23 有 8 个任务因此白跑）。
  - **提交前预检会一次性返回全部问题**（模型缺失 / 节点未装 / 连线类型不符 / **连线槽位索引必须是整数** / 无输出节点 / 参考素材缺失），修完再提交，不要挤牙膏式试错。
  - 工作流连线格式：`["节点id", 0]` —— **槽位索引必须是整数**，写成 `["节点id", "0"]` 会让 ComfyUI 校验崩（`tuple indices must be integers or slices, not str`）。
- **`validate_workflow(prompt, instance?, task_kind?)` 提交前预检**：构建/修改工作流后、正式 `submit_task` 前先调用，只检测不入库，用 worker 上报的 object_info 校验模型是否存在、节点是否安装、连线类型是否匹配（如 VIDEO 接到 IMAGE 口）。返回 `ok=false` 时按 `errors`/`missing_nodes`/`type_errors` 修正后再提交——不要提交后等验证失败才发现。
- **取消任务用 `cancel_task(task_no, conversation_id, reason?)`**：只能取消**本对话提交**的任务。归属两道校验：① MCP 本地提交台账（这个任务必须是你经 submit_task 提交的）；② serv 的 `cancel-scoped` 端点再核一次任务归属对话。跨对话取消一律拒绝，没带 `conversation_id` 也拒绝。任务已被 worker 领取时会顺带下发取消指令到 ComfyUI 现场中断。
- `target_instance` 通常留空：serv 按任务类型/工作流自动识别并派卡（填错也会按类型纠正）。只有必须指定某张卡的特殊情况才填。
- `conversation_id` 填提交任务的 DSH 会话 id，任务完成会唤醒它。
- **提交任务时必须给人类可读的对话标题 `conversation_title`**（如 `41-studio测试`）；`conversation_id` 只存数据库、界面不显示；MCP 会按 `conversation_id` 从 DSH 会话标题自动补全，agent 也可显式传 `conversation_title`。
- **任务名称 `title` 应说明任务内容**（如「男孩打拳 v010 第2版」「狐入瓶 狐妖特写」「城市峡谷全景·黄金时刻」「S03 片段」合法）；**禁止用 UUID / 哈希 / 纯编号 / 任务ID、对话标题、或「图片任务」「视频任务」「对话名·图片任务」等类型占位当标题**。**【强制】`title` 由提交 agent 提供，不得依赖 MCP 兜底**：
  - 多段视频 / 分镜 / 重渲任务，`title` **必须带段号或版本号**（如「S03 片段」「男孩打拳 v010 第2版」「030-聊斋故事 v003 d7 段3」）；同一项目的每段/每版标题必须彼此不同。
  - 单张图 / 单段任务也要说明内容（如「狐入瓶 狐妖特写」「城市峡谷全景·黄金时刻」）。
  - 这是 agent 提交时的硬要求，不是建议：MCP 兜底只能从 prompt 猜出项目名（如「黄昏雨后城市峡谷·FPV视频」），拿不到画布里的段号（S01/S02/S03），多个任务会重名。
  - 若 `title` 缺失 / 是 UUID / 是占位，MCP/serv 会**从工作流 prompt 内容自动提取**可读名称（如 `subject_definitions`/场景描述 →「黄昏雨后城市峡谷·FPV视频」；音乐 caption →「南拳训练打击乐（纯器乐）」），并自动加 ` #队列号` 后缀区分同名任务，不会用对话名或 UUID。名称给人看，`task_id`/`task_uid` 给机器追踪，`task_no` 是队列编号。
- **队列编号 `task_no` 为单调递增整数（不循环；最小 3 位显示：`095` → `999` → `1000` → `10000` → …）**：`submit_task` 返回 `task_no`/`number`/`label`，`get_task`、`get_task_status`、列表及所有通知/汇报一律用 `task_no`；**不要使用数据库自增 id（如 9083）**。
- 新任务产物对外路径同样不暴露数据库 id：serv URL 为 `/api/artifacts/tasks/<三位编号>-<task_uid>/<文件名>`，t430 路径 `/var/comfyfleet/artifacts/tasks/<三位编号>-<task_uid>/<文件名>`（旧任务历史链接 `/api/artifacts/<旧id>/<文件名>` 仍兼容）。

## 2. 派卡规则
- **图片 / TTS / ASR → 4060（8G，r9000p）**
- **所有视频生成任务（单段 ≤5s 的 video_short + 多段/续接的 video_long）→ 4070（12G）/ 5060ti（16G）**
- **4060 可跑的视频：单段 ≤141 帧（1344×768 实测已过）或低分辨率 ≤832×480** —— **按「交付时间优先」派发**：
  - 4060 空闲时，比较「4060 立刻做」的完成时刻 vs「等 4070/5060ti 当前任务完成后再做」的完成时刻；
    **只有 4060 更早交付才派给 4060**，否则留给大卡。目标 `target_instance` 留空由派发决定（不钉死）。
  - 估算模型（2026-12-24 标定）：秒 ≈ k × 总帧数 × 步数 × 百万像素，**k 按采样步数分档**：
    - **4 步 turbo 档**：4060 **1.109**（n=6）、4070 **0.433**（n=31）、5060ti **0.498**（n=14）
    - **9 步以上档**：4070 **0.662**（#357 反推）、5060ti **0.659**（#351 反推）、4060 **1.690**（推算值）
    - 12 步时每步更贵（不是固定开销摊薄），用 4 步系数会把 12 步任务**低估约 1.5 倍**。
  - 实测对照：#358（141 帧×4 步，4060）估 10.8 / 实测 11.8 分钟；#342（372 帧×4 步，4060）估 28.4 / 实测 28.5 分钟；
    #357（1859 帧×12 步，4070）估总 254 分钟 = worker 实时帧进度反推的 254 分钟。
  - 参考：#359（372 帧×12 步无 turbo，1344×768）在 4060 上估算 **130 分钟**（10:27 起 → 12:37 完）——步数是 4 步的三倍，耗时差三倍多。
- 4060（8G）图片 / TTS / ASR 固定派 4060；8G 跑单张图片（FLUX 等）没问题。
- image/TTS/ASR serv 固定派 4060，**即使提交方带了 `target_worker` 也会被忽略**（避免旧插件把图片钉到 10600 但 10600 没有 4060 实例而永远卡 pending）；视频任务 `target_instance` 留空由 4070/5060ti 自动接；一般提交不要指定 target_worker / target_instance。
- **4060 忙/离线时的分工**：**视频任务**（video_short/video_long）允许 4070/5060ti 溢出接走；**图片/TTS/ASR 只能由 4060 完成**（4060 忙时在队列里等，大卡不接）。显式指定 `target_instance=4060` 的视频任务（能力边界测试）在 4060 空闲时只由 4060 领，4060 忙时才可溢出。
- **显卡被外部渲染进程（Blender）占用 → 该实例不派活**（2026-12-24 定，实测）：
  - ComfyUI 的队列只看得到自己的任务 —— 同卡上 Blender 在渲染时，ComfyUI 队列是空的，
    worker 会误判「显卡空闲」→ 两个渲染抢同一张卡显存（4060 8G 尤其容易直接 OOM/假死）。
  - worker 检测方式（`worker/gpu_busy.py`）：
    · Windows/WSL：`nvidia-smi.exe --query-compute-apps=gpu_uuid,pid,process_name` 列出进程，
      按进程名找 blender.exe（**WSL 下 NVML 看不到 Windows 进程，必须走 nvidia-smi.exe**）；
    · Linux：NVML `nvmlDeviceGetComputeRunningProcesses` / `GraphicsRunningProcesses`（带每进程显存）。
  - 「在卡上」≠「在渲染」，且**必须先排除 ComfyUI 自己在跑的卡**：
    实测 dsh-host 上 5060Ti 正在跑 #351（175.9W），同时开着 3 个 Blender UI（10 秒 CPU 增量仅 0.55 秒 ≈0.055 核），
    仅凭「卡利用率高 + 有 Blender 进程」会把正常跑任务的卡误判为 Blender 占用、卡死派单。
    正确判定 = 该卡 ComfyUI 队列空闲 **且** 有 Blender 进程 **且**
    （每进程显存 ≥512MB **或** Blender 进程合计 CPU ≥0.5 核；CPU 测不到时退回「利用率 ≥30% 且显存比基线多 ≥1G」），
    再加迟滞（连续命中 2 次才判忙、连续回落 3 次才判空闲）。
  - 判忙后：worker **不上报闲置**（serv 因此不派活）→ 同时上报 serv（`POST /api/worker/gpu-state`），
    serv 侧再兜一层拒绝派发；看板显示「Blender 占用」。
  - 被占用的大卡**不参与**「交付时间优先」比较（它现在接不了，也不排它）→
    大卡都被 Blender 占着时，小视频可以落到 4060（前提是 4060 自己没被占）。
- **含 ControlNet 节点的视频不派 4060**：三台卡都装有 26 个 ControlNet 节点，但 4060（8G）跑同类任务比 5060ti 慢 **3~4.7 倍**（实测 124 帧/20 步：4060 47~72 分钟 vs 5060ti 15 分钟、4070 27 分钟），叠加 ControlNet 只会更慢。提交时 serv 会自动把这类任务的 `target_instance` 置空（由 4070/5060ti 接），dispatch/claim 两侧也会在 4060 侧跳过它。
- **H3 单段帧数硬约束（2026-12-26 实测矩阵：按「是否带参考视频 `ref_videos`」×「显卡」划分）**

  **关键点：不是 LoRA 决定上限，是 `ref_videos`（参考视频 + 参考图一起送进 H3）决定上限。**
  带参考视频时多加载一路视频 VAE/TE 与参考编码链路，显存开销远高于纯文生视频；
  实测同一张 4070 无参考视频能到 260 帧，带 `ref_videos` 只到 141 帧。

  | 工作流形态 | 4070（12G） | 5060ti（16G） | 4060（8G） | 实测依据 |
  |---|---|---|---|---|
  | **带 `ref_videos` + `ref_images`（参考视频生参考视频/图）** | **≤141 帧**（`ref_images ≥3` 时 **≤124 帧**） | **≤175 帧** | **≤124 帧** | 4070：#379/#375 141（仅 1 图）成功，#1124 90（4 图）成功，**#1125 141（4 图）假死**，#894 158 与 #380 192 假死；5060ti：#950 175、#1120 158（4 图）成功，#951 243 与 #385 192 假死；4060：#439 124 成功 |
  | 无 `ref_videos`，≤8 步（4 步 turbo / 8 步） | **277 帧** | **338 帧** | 141 帧 | 4070 verified 49+3 例、5060ti #313 338 帧 |
  | 无 `ref_videos`，12 步 | **260 帧** | 338 帧 | 141 帧 | #10/#88/#298 verified |
  | 无 `ref_videos`，20 步 / ≥25 步 | **243 帧** | 338 帧 | 141 帧 | verified 8 例 |

  - **超限症状**：19983MB 模型进入 dynamic VRAM loading 换页死锁 —— GPU 利用率 100%、功耗却只有 33~44W（正常采样 150~190W），日志停在 `0/4 [00:00<?, ?it/s, Model Initializing ...]`，`progress_stalled=True`，**只能重启 ComfyUI 清状态，interrupt 无效**（实测 #329、#351、#380、#894、#951）。
  - ⚠ **步数档上限（277/260/243）的样本全部是无 `ref_videos`、且多为低分辨率/无 turbo**，绝不能套到「参考视频 + 参考图」工作流上；只要工作流任何节点输入含 `ref_videos*` 键，一律按第一行（141/175/124）判。
  - **自动改派**：带 `ref_videos` 且单段 >141 帧 → 自动改派 5060ti（≤175 帧）；>175 帧 → **提交前预检直接拒绝**（没有任何显卡能跑），必须缩短段长。不带 `ref_videos` 且 >4070 步数档上限 → 改派 5060ti。
  - **不超限优先 4070**：各段均未超对应上限时自动派 4070（腾出 5060ti 给大任务）；存量任务可用 `POST /api/queue-tasks/{id}/retarget` 重新计算。
  - **派发/领取双侧强制**：dispatchTaskToIdle 与 claimQueueTask 都会跳过超限任务（即使 `target_instance` 写着 4070 也不派 4070）；重试（retry）时也会自动把 target_instance 改成 5060ti。

## 3. H3 视频 turbo LoRA 与步数（默认规则）
- **默认必须挂 turbo LoRA**，两套 LoRA 对应不同底模，**不能混用**：
  - **T2V / I2V / FL2V**（fl2va 底模，如 `MiniMaxH3ImageToVideo`）→
    `minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors`，**8 步**（strength 0.95）
  - **R2V / Multiframe / ControlNet**（ref2va 底模，如 `MiniMaxH3ReferenceToVideo`、ControlNet/FunControl、MaskedContext/MotionContextTrim 多段续接）→
    `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors`，**4 步**（strength 1.0）
- **4 步还是 8 步由工作流底模/任务类型决定**（不是二选一）：fl2va 底模 → fl2v_turbo_8step + 8 步；ref2va 底模 → ref2v_turbo_4step + 4 步；ControlNet/Multiframe 归 R2V 档（4 步）。用错底模/LoRA 混搭会被 MCP 拒绝。
- **非 turbo 例外**：官方说明 R2V 的 4 步 turbo 对 reference/audio 较弱；若任务要求强参考身份/音频/特定特效，需用非 turbo（官方 20–25 步）→ 提交时传 `allow_no_turbo=true` 并在 message 说明原因；无 turbo 时默认最多 12 步，超过需同时传 `allow_high_steps=true` 并说明原因。
- 步数下限 **4 步**（成片下限）；基础非 turbo 官方默认 20，本项目无 turbo 默认 12；超过允许档位会被 MCP 拒绝（`allow_high_steps=true` 例外，须说明原因）。
- **动作/姿态/跳舞/武器/运镜/画质等效果 LoRA**：r9000p 4060 与 10600 的 4070/5060ti 均已全量部署 **188 个 MiniMax H3 专用 LoRA**（含通用与成人向），位于 `E:\05-Models\loras\MiniMaxH3_Actions\`。效果 LoRA 与 turbo LoRA **叠加使用**（不替换 turbo），强度按文件名里的建议值（如 `0.2-0.4str`）。完整清单见文末「附录：可用的 MiniMax H3 LoRA 清单」；实时可用列表以 `get_object_info(instance, "LoraLoader")` 为准。

## 4. 显存复用/清理
- 任务完成时**不自动** `/free`；worker 拉到下一个任务时比较模型集合：与上一任务模型完全一致 → 保留显存缓存，跳过 `/free` 直接提交；不同/首次未知 → 先 `/free` 清理再提交。
- 记录落盘 `last-models-<instance>.json`（跨重启恢复）；判据是上一任务的模型集合，不是直读 GPU 驻留模型（ComfyUI 无此 API）。

## 5. 调度与并发
- **推送式调度**：worker 空闲时上报本机显卡闲置（显卡型号/显存规格）→ serv 按能力/显存/任务类型匹配并**锁定**任务后下发 → worker 只接受任务，不再主动 claim/拉取。
- 多张卡同时空闲：serv 端 DB 行锁保证同一任务只派给一张卡。
- 任务回收/重排前会先中断原 ComfyUI prompt；不要取消/删除不是本对话提交的队列任务。

## 6. 参考素材与产物取回
- **产物生成后由 MCP 自动缓存，对话不再自己从 t430 取**：serv 在产物校验通过后发信号给 MCP（带产物位置）→ MCP 自动下载到自己的产物缓存目录 `<CF_PRODUCT_CACHE_DIR，默认 /home/fireabyss/job-mcp/product-cache>/YYYY/MM/DD/<任务名称>_<4位随机编码>.<扩展名>` → MCP 通知原对话，给出缓存文件名、缓存路径和 HTTP 取回接口 `http://192.168.188.108:8799/products/<YYYY/MM/DD/文件名>`（GET 下载，支持 Range；无需 token；将来 MCP 改容器后仍用该接口取回）。缓存保留 **7 天**，每小时自动清理过期文件。对话拿到通知后从缓存路径或取回接口把产物取到自己的工作目录。
- `upload_reference(path, name?)` 上传到 serv 素材库；serv 按工作流里引用的文件名自动把附件挂到 pending/locked 任务；worker 领任务时下载到本机 input 目录并校验 md5。无需传 task_id。
  - **DSH 容器会话的参考素材路径可直接传入**：job-mcp 运行在 dev 宿主，按 `web_wake.CONTAINER_NAMES`（当前 `dsh-docker` / `dsh-news-studio`）自动把容器内路径映射到宿主挂载目录：`/home/fireabyss/...` → `/var/docker-files/<容器>/fireabyss/...`、`/dsh-home/...` → `/var/docker-files/<容器>/dsh-home/...`、`/workspace/...` → `/var/docker-files/<容器>/workspace/...`；不要手工复制到 upload 目录，也不要因「文件不存在」退化成无参考图生成。

## 7. ComfyUI 节点 schema（/object_info）隔离访问
- worker 在**启动时、ComfyUI 重启后 WebSocket 重连时**（以及每 30 分钟兜底）探测本机 ComfyUI `/object_info`，连同主机/显卡/显存/时间/sha 上报 serv；serv 存在 `comfy_object_info` 表（只留最新），信息变化时**广播推送给 job-mcp**。
- job-mcp 把推送内容落盘到本地 `/home/fireabyss/job-mcp/object-info/`（`index.json` + 每实例 JSON），并在 agent 查询时从 serv 核对最新 sha/时间后按需刷新。
- **agent 与 ComfyUI 隔离，构建/修改工作流前必须调用 MCP 工具 `get_object_info(worker?, instance?, class_type?)`**：查询节点是否存在、必填/可选 inputs、可选模型列表（如 `UNETLoader.unet_name`）等；不要依赖插件里的静态工作流清单猜测节点字段。

## 7 之二、TTS 三引擎与用户口播声线偏好（r9000p 4060，2026-12-27 定）

### 用户口播声线偏好（所有代理必须遵守）
**生成中文口播 / 解说 / 旁白 / 分句配音时，一律使用 `submit_tts(text=..., engine="indextts25", voice="xiayike")`，不要传 `reference_audio` 或 `seed`。** 这是用户指定的固定声纹，由 MCP 内置预设直接复现；只有用户当次明确要求换声线/语速/情绪时，才覆盖 `voice`、`reference_audio`、`seed`、`duration_factor` 等参数。`engine="qwen3"` 仅用于非口播的通用语音或无参考音频场景。

### 预设声纹配方（可复现，与队列流水号无关）
`voice="xiayike"` 的完整配置：
- 引擎：`IndexTeam/IndexTTS-2.5` + `chenpipi0807/ComfyUI-Index-TTS`，节点 `IndexTTS25BaseNode`，派 `4060`；
- 参考音频：`xiayike_B.wav`（素材库已有），取自 B 站 `BV1Cx411Y7Tf`《炉石史册：古尔丹（上）》240~248 秒，经 80Hz 高通、8kHz 低通、1.5 倍增益、24kHz 单声道处理；
- 生成参数：`seed=121`、`lang=ZH`、`duration_factor=1.0`、`temperature=0.8`、`top_p=0.8`、`top_k=30`、`num_beams=3`、`do_sample_mode=on`；
- 声学基线：参考段基频中位 233.0Hz、ZCR 0.083；输出基频 233.0Hz、ZCR 0.091；实测 42.57 秒生成 4.06 秒音频，RTF 1.82。

### 其它引擎
- `submit_tts(engine=...)` 支持三引擎，全部派 `4060`：
  - `indextts25` 系：**全部高级节点已暴露在 `submit_tts.engine`**，无需再手拼 `submit_task` 工作流：
    · `indextts25` = `IndexTTS25BaseNode`（基础档，默认 `voice="xiayike"`）；
    · `indextts25_emotion_text` = `IndexTTS25EmotionTextNode`（`emotion_description` + `emotion_weight`，情感文本描述）；
    · `indextts25_emotion_vector` = `IndexTTS25EmotionVectorNode`（`Happy`/`Angry`/`Sad`/`Fear`/`Hate`/`Low`/`Surprise`/`Neutral` 八维情感向量 + `use_random`）；
    · `indextts25_emotion_audio` = `IndexTTS25EmotionAudioNode`（`emo_ref_audio` + `emotion_weight`，音色与情感解耦）；
    · 发音标注 `<字|拼音>`（如 `重<庆|CHONG2>`）直接写在 `text` 中，2.5 原生遵循；
    · `duration_factor`/`temperature`/`top_p`/`top_k`/`num_beams`/`repetition_penalty`/`length_penalty`/`max_mel_tokens`/`interval_silence_ms`/`do_sample_mode` 全部透传。
  - `qwen3` 系：`qwen3` = `Qwen3CustomVoice`（9 个预设音色默认 Serena，实测 18 秒出 5 秒音频）；`qwen3_voicedesign` = `Qwen3VoiceDesign`（必传 `instruct` 自然语言描述音色）；`qwen3_clone` = `Qwen3VoiceClone`（`ref_audio`/`ref_text` 或 `prompt`，3 秒参考克隆）。
  - `kokoro`：`hexgrad/Kokoro-82M-v1.1-zh`，轻量快速试音（103 音色）。
- **模型路径**：Qwen3-TTS 在 `E:\05-Models\Qwen3-TTS\Qwen3-TTS-12Hz-1.7B-CustomVoice`（`Qwen3Loader` 读 `folder_paths.models_dir`，不是 `ComfyUI/models`）；IndexTTS-2.5 及附属模型在 `E:\05-Models\IndexTTS-2.5\`（含 w2v-bert-2.0 / bigvgan / campplus / qwen0.6bemo4-merge）；Kokoro 在 `E:\05-Models\speech\kokoro-zh\`。
- **权重完整性**：Range 并发下载曾导致同字节数但 SHA256 不符的损坏权重（Qwen3 NaN 使 4060 崩溃、IndexTTS checkpoint 报错）；换新权重必须按官方 LFS SHA256 逐文件核对。

## 7 之三、H3 提示词结构预检（2026-12-27 定）
- `submit_task` / `validate_workflow` 预检阶段会自动审核工作流里的 H3 提示词结构（依据 MiniMax H3 官方 `skills/h3-prompt-writing/references/ref-en.txt` / `base-en.txt`）；**Ref2VA 全参考模式必须严格六段式且顺序固定**：`subject_definitions` → `summary` → `retention_analysis` → `detailed_description` → `overall_soundscape` → `non_diegetic_music`。
- 审核覆盖：六段字段名与顺序、`summary` 方括号任务类型前缀（白名单且不重复）、`retention_analysis` 固定英文标记、`detailed_description` 的 `[Shot 1]` 无时间戳 / 后续 `[Shot N] At MM:SS.mmm` 切点、标签 `<Subject N>/<Picture N>/<Video N>/<Audio N>` 六段一致且不引用未定义标签、台词只在 `<d>[Lang] ...</d>` 与 `(Sx)`、声音两段不重复台词、反向提醒（如 `no third person`）告警。
- 不通过时返回 `h3_prompt_errors` + `h3_prompt_hints`（具体错误与完整更正模板）并**拒绝入队**；agent 应按提示一次性重写后再提交。确需放行时 `validate=false`（步数/LoRA 规则仍生效）。
- 白模视频作动作/走位/相机/切点结构条件时，正确归类为 `<Video 1>` + `[reference generation]`（不是 `video editing`/`video continuation`）；角色身份图来源写进对应 `<Subject N>` 定义，不单列 `<Picture N>`；只有真正首帧/关键帧/构图锚点才单列 `<Picture N>`。

- **多容器会话唤醒**：`web_wake` 按 `conversation_id` 的会话目录自动定位所属容器（当前 `dsh-docker` / `dsh-news-studio`，由 `CF_DSH_CONTAINER_NAMES` 配置），动态 `docker inspect` 读该容器 bridge IP 直连 3080，从该容器 `dsh-web.log` 读当前 token 换 cookie；后台每 30 秒自动刷新 IP/token/cookie。新增 DSH 容器只需在 `/var/docker-files/<容器名>/dsh-home` 落盘并加进 `CF_DSH_CONTAINER_NAMES`，无需改唤醒逻辑，也不动生产 `dsh-web-3080`。
## 8. 任务执行反馈（含已完成/失败任务）
- **失败必回告原对话**：任务重试耗尽转 `failed` 时，serv 主动向提交对话（`conversation_id`）推送失败通知，内容含任务号/任务ID、实例、尝试次数与**具体失败原因**；原因优先取 ComfyUI `execution_error` 的节点与异常文本，缺失时补读 `/internal/logs/raw` 尾部 error/OOM/CUDA 行，不会只给笼统的「ComfyUI 执行失败」。通知送达结果回写 `wake_status`/`wake_detail`，可核查。
- 查某台主机/实例有哪些节点与模型：MCP 工具 `search_capabilities(query, kind?, instance?)`（按主机分组返回 + 主机间差异）、`get_object_info(instance, class_type)`（某节点的完整输入 schema 与可选模型枚举）。**不要手动 ssh 去翻模型目录**。节点/模型清单由 worker 在 ComfyUI 启动或重连后上报 serv（serv 存表并保留每次上报的历史），serv 更新后主动推送给 MCP；上报历史用 `get_object_info_history(worker?, instance?)` 查。
- **不要让 agent 参与数据同步**：节点/模型清单、规则文档都由 MCP 后台自动同步（serv 推送 + 每 5 分钟定时核对），`get_object_info` / `get_rules` 只读本地、零网络开销。查任务列表/详情时**默认返回不含 prompt**（工作流 JSON 单条 70KB，列表实测 3.19MB），确需看工作流才传 `include_prompt=true`。
- 查任务状态用 `get_task_status`（按 `status` 参数区分场景）：
  - 默认 / `status="running"` → 运行中任务的预计完成时间、剩余秒数、进度、置信度；不传 task_no 则返回所有运行中任务的 ETA。
  - `status="finished"` 或查一个已结束的任务号 → 队列时间线（排队/执行/校验/总耗时）、`phase_durations`/`phases`、`step_durations`/`step_times`（有则给明细，无则给 `avg_step_seconds`）、GPU 平均利用率、模型/步数/尺寸、产物/错误/wake。
  - `status="all"` → 两类一起给。
- **不要**为此 ssh 翻 serv 日志/数据库。

## 9. 更新方式（规约版本控制）
- 修改 `rules/mcp-rules.md` 的 `version` / `updated_at` 与正文，或 `PUT /api/rules` `{version, updated_at?, content}`。
- 无需重启 serv、无需重新发布/升级 MCP：`get_rules` 每次实时读取，新建 job 的提示自动嵌入当前规约（带版本号）。
- MCP 代码版本与规约文档版本分别独立控制；两者都采用 `YYYY.MM.DD-N` 日期+当日编号制（serv / worker 版本号同样适用）。

## 10. Blender 渲染任务（`task_kind="blender"`，白模渲染）

- **提交方式**：`submit_task(prompt=<Blender 作业单 JSON>, task_kind="blender", title=…, conversation_id=…)`。
  `prompt` **不是** ComfyUI 工作流（不跑 object_info 预检）；serv 从 `blend` / `kind:"blender"` / `task:"blender"` 自动识别任务类型。
- **作业单字段**：
  - `blend`（必需）：`.blend` 场景文件路径（**目标主机上的路径**：Windows 主机写 `D:\…` 或 `/mnt/d/…` 均可，worker 自动换算）
  - `script`（可选）：Blender `--python` 脚本（渲染前执行；`outdir` 请与脚本输出目录一致）
  - `outdir`（可选）：帧输出目录；**缺省 = 自动识别的主机 Blender 默认产物目录**（`bpy.context.scene.render.filepath`）下的 `comfyfleet-blender-<任务号>/`
  - `frames`（可选）：`[start, end]` 或 `"1-120"`
  - `resolution`（可选）：`[w, h]`（无 script 时经 `--python-expr` 生效）
  - `fps`（可选）：编码 mp4 帧率，默认 24
  - `engine`（可选）：渲染引擎（如 `BLENDER_WORKBENCH`）
  - `white_model`（可选）：白模标记（无 script 时强制 Workbench 灰模 shading：STUDIO / SINGLE / 0.72）
  - `args`（可选）：额外 blender 参数数组；`timeout_s`（可选，默认 12 小时）
- **派发**：worker 能力 `kinds` 含 `blender` 才接单（自动检测本机装了 Blender 即声明）。serv 把 blender 任务的 `target_instance` 固定为虚拟实例 `blender`（提交时不要自己填 `target_instance`）：
  - `dev`（本机 7840hs）worker 用 `CF_KINDS=blender` 只声明 blender 能力（只接白模渲染任务），Linux 原生 Blender；
  - `10600` / `r9000p` worker 在 WSL 里，用 **Windows 计划任务**（`schtasks /Create` + `/Run`）拉起 Windows 侧 `blender.exe`（批处理按 GBK+CRLF 写）。
- **监控**：worker 的 `/metrics` 含 `blender` 段——已安装的 Blender 路径/版本/默认产物目录、正在运行的 Blender 进程、当前作业；渲染期间按输出帧数上报任务进度。
- **产物**：渲染结束自动编码成 mp4（有 `ffmpeg` 用 ffmpeg；10600 WSL 没有 ffmpeg 时回退 Blender 自带 VSE 编码），经队列链路 `PUT /api/queue-tasks/<id>/artifact` 上传 →
  serv 存 `artifacts/blender/<YYYYMMDD>-<NNNN>/<文件名>`（**年月日-任务编号，每日由 0001 开始**），URL `/api/artifacts/blender/<YYYYMMDD>-<NNNN>/<文件名>`。
- 之后与 ComfyUI 任务同一条链路：MCP 校验通过 → 缓存产物 → 唤醒提交对话。任务提交后按常规轮询到 `verified` / `failed`。
- 白模渲染一律走本机 dev 的 Blender（CPU Workbench 灰模）：提交 blender 任务时用 `target_worker: "dev"` 可指定本机（也可留空按派发规则）。

## 附录：可用的 MiniMax H3 LoRA 清单（2026-12-26）

- **部署位置**：`E:\05-Models\loras\MiniMaxH3_Actions\`（r9000p 4060 为源库，10600 的 4070/5060ti 已全量同步这 188 个（含通用与成人向，逐个大小核对一致，ComfyUI `LoraLoader` 已刷新为 193 个选项）；实时可用列表以 `get_object_info(instance, "LoraLoader")` 为准）。
- **查询实时清单用 `get_object_info(instance, "LoraLoader")`**，以 `/object_info/LoraLoader.lora_name` 为准；下表为 2026-12-26 实测快照。
- **使用约束**：除 turbo LoRA 外，其余动作/风格/画质 LoRA 与 turbo 叠加时按文件名里的建议强度（如 `0.2-0.4str`）；不要替换 turbo，应同时挂 turbo + 效果 LoRA。

### A. 通用/动作/姿态/运镜/画质（49 个）

| LoRA 名称 | 触发词/建议强度 |
|---|---|
| `A Little More Sharpness R64` | - Enhance this video with sharp, crisp details while preserving a natural photorealistic appearance |
| `BUNNY General Motion Continuity Repair` | - for dynamic scenes,bunny_crisp_motion,resmultistep+simple,euler+beta,0.9str,stage1,0.6str,stage2,0.25str |
| `Better Motion` | - 720x1280,15-30steps,0.2-0.4str |
| `BustyWomen` | - 0.75-1str |
| `ButtSlider Butt Size Slider` | - -2 +2str |
| `Button pop` | - 0.2-0.5str,butt0n_p0p |
| `Camera_motion` | - camera motion,0.8-1str |
| `Can't Stop Shaking!` | - endface1,endbody1 |
| `Combat BASE v2.0` | - prfight2,prfin1,res_multistep+simple,euler+beta |
| `Cxy Kiss v0.1` | REF2V - 0.5str,kiss,tongue kiss,passionately kiss,spit |
| `Deeper... Hold It.` | - oralmove1,oraldetail1,0.8str |
| `Detail Slider` | - -2 +2str |
| `Dialectical love-I2V` |  |
| `Disney Style - Renaissance Era` | - In the style of Disney animation |
| `Double Slit Dress` | - She is wearing a double slit dress |
| `Drone Shot` | - dr0nesh0t |
| `Faster! Harder! Shake Harder! Anime Edition` | - Prompt it like animation |
| `Faster! Harder! Shake Harder! v0.2` | - dynv2 |
| `Faster! Harder! Shake Harder! v0.2 REF2VA` | - dynv2 |
| `FrameRush` | - lights |
| `Furry Enhancer Video v1.5` | - 0.6-0.7str |
| `Hip Gyration` | - gyrating her hips,0.8str |
| `Hip Sway Dance` | - dancing with arms in front |
| `Holi Festival of Colors` | - Festival_of_Colors,multicolored smoke,multicolored paint,multicolored powder |
| `ICY Realism` | - icyrealism |
| `Icy Twerk Pro MAX v2.0` | - icytwerk |
| `Jerking Off` | - he-she is jerking off |
| `Joins the Battle REF2VA` | - JTBCard |
| `Kissing Together I2V` | - kiss_tg,0.8-1str |
| `Lesbian Cunnilingus v3.0` |  |
| `Natural Face & Speech T2V+I2V` | - 720x1280,15-30steps,0.4-0.8str |
| `Optical Illusion Generator REF2V` | - 0.8-1.2str |
| `PK Parasyte Turbo (clean up the models visuals and audio)` | - 3.5-5str,6-8steps,8-3 shift,euler+simple |
| `POV Missionary Insertion v0.7` |  |
| `Passionate Kissing` | - They kiss passionately,1str |
| `Photorealistic Image Generator` | - ph0t0r34l |
| `Polyhedron Perfect Eyes - Perfect Skin - Perfect Hands T2VA` | - perfe8ct,perfect hands,perfect skin,perfect eyes |
| `Realism People` | - r34l1sm,0.6-1str |
| `SMACK! vBeta2 REF2VA` | - 1str,turbo0.5str |
| `She Struts` | - she struts |
| `Stomach bulge I2V v1.1` | - stomach bulge,0.85-1str |
| `Thumb-Finger puppets` | - A thumb person |
| `Tiddies and Realism Slider vBeta` | - 0.4-2str |
| `Tiktok Catgirl Cosplay FL2VA` | - ctgrlcos,cfg1,res_multistep+simple,768x1344,17x7+5 frames,124frames 5 seconds |
| `Transition F2V - Instant Cut to Things` | - ysp_smshcut |
| `Tribtime` | - tribtime |
| `Weapon Combat High-Speed Weapon Choreography` | - BUNNY,0.7-0.9str |
| `Whispering` | - 0.7str,she whisper XYZ |
| `Whispering v2.0` | - She whisper XYZ |

### B. 成人向（139 个，已同步部署，按需使用）

| LoRA 名称 | 触发词/建议强度 |
|---|---|
| `Ahegao Face` | - She is making the ahegao face - eyes rolled back and tongue hanging out |
| `All Tied Up` | - 0.8str |
| `Ass jiggle (I2V) - FL2VA & I2V` | - 0.8-1str |
| `Astro NSFW` | - improves human movement and anatomy |
| `Auto-Cunnilingus` | - She performs oral sex on herself.She licks her vulva |
| `BEANFLK - Masturbation & Finger Insertion + Audio` | - BEANFLK,0.4str |
| `Better NSFW motion REF2VA` | - use Mystic XXX 0.8str,better nsfw motion 0.9str,turbo 1str,motion adapter 1str |
| `Better NSFW motion REF2VA` |  |
| `Better Titfuck v0.95` | - res_multistep+simple,titjob,titfuck |
| `Blowjob (NSFW)` | - blowjob,sucking penis |
| `Blowjob v3.0` | - bl0w_j0b |
| `Blowjob wearing Thong` | - blowjob_wearing_thong |
| `Bluebella Nova Lingerie` | - She is wearing COLOR Bluebella Nova Lingerie |
| `Bobby's General Purpose H-LoRA[Anime] I2V v0.1` | - 2D-animated,penis,ass,breasts,vagina,cum,testicles,fucks,bent over,thrusting,balls deep,thighs,ejaculate |
| `Boob Physics` | - jiggle,grab,massage,bounce |
| `BoobSlider - Breast size slider v2.0` | - -2 +2str |
| `BoobSlider` | - -2 +2 |
| `Bouncing Boobs FL2VA v0.7` | - her breast is bouncing up and down,her breast is bouncing from left to right |
| `Bouncing Boobs REF2V v0.7` | - her breast is bouncing up and down,her breast is bouncing from left to right |
| `Breast Play & Jiggle v2.0 FL2V+REF` | - turbo8steps,res_2s+beta57,causing her breasts to jiggle side to side,bounce up and down,woman slaps her brea |
| `Busty MiniMax H3 Lora + I2V breast expansion v0.3 MEDIUM` | - bus7y |
| `Busty MiniMax H3 Lora + I2V breast expansion v0.3 STRONG` | - bus7y |
| `Cameltoe v2.0` | - cameltoe |
| `Chasing blowjob v1.2` | - The girl performs a blowjob |
| `Cock Face Slap v2.0` | - Cock_slap,cock face slapping |
| `Cowgirl - Behind` | - rear view cowgirl sex,riding a man, straddling him |
| `Cowgirl Position (NSFW) REF2V R512` | - cowgirl position |
| `Cowgirl Position` | - She rides him in the cowgirl position |
| `Cum Swallow` | - TADAA,0.4str |
| `Cumshot` | - 20steps,euler+beta,0.85str |
| `Cumshot_FF_Coach v1800` |  |
| `Daring's Deepthroat FL2VA v0.2` | - can do 15 seconds |
| `Dildo Machine Sex` | - using a dildo sex machine,use anatomy lora to help |
| `Dildo Masturbation v2.0` | - She slide a dildo in and out of her pussy |
| `Dildoing` | - pumping a dildo insider her vagina |
| `Doggy Style - Leg Up` | - doggystyle leg up sex |
| `Doggy Style Sex` | - Doggy style |
| `Doggy style I2V` | - H-ZSHR,close-up shot,first-person perspective (POV),showing a woman facing the camera,4steps,dualclockeuler+ |
| `Doggy style I2V` | - H-ZSHR |
| `Epic Cumshots vAlpha I2V-R2V` | - CUMSH0T |
| `FaceFuck_Coach` | - f_f_BJ,the man forces with his right hand the woman's head deep down on his penis and on the head of his pen |
| `Facial CumShot REF2VA` | - cmst,0.75-0.85str |
| `Facial CumShot v0.1` | - cmst |
| `Facial Cumshot` | - H-YS |
| `Facial Cumshot into Hair v0.1` | - an erect penis,thick-milky-white translucent semen shoots straight upward in one single jet,landing deep in  |
| `Female Masturbation-Orgasmic Contractions v1.4` |  |
| `Fetish Submission Chain Teddy` | - She is wearing a red latex fetish submission chain teddy.Her hands are bound in front of her |
| `Fingering` | - 0.8-1str |
| `Fingering` | - She is fingering her pussy |
| `Free Pussy` | - pussy |
| `Futa-Masturbation Cumshot v0.5b I2V` | - Masturbation Sequence,Strokes up and down his penis with her small hand very rapidly,then medium amount stic |
| `Futanari transformation (Futanarization) v5.1` | - futanaei transformation,futanaei transformation |
| `Grindtime` | - grindtime,a woman performing continuous rhythmic gyrating hip motion while having sex,front-rear-side view |
| `H3 Footjob v0` | - a photoealistic video depicting a woman sitting in front of the viewer.the camera angle is a male pov.the vi |
| `HMBreasts v2.0` | - tits,seeds2+ddim_uniform,8stepsturbolora |
| `HMCumshot v0.5` | - cumshot,0.9str |
| `HMInnie - Innie Pussy LoRA` | - inniepussy |
| `HMMasturbation v2.0 - 0.7str,Squirting and Female Masturbation v2.0` | - euler+simple,12steps,6shift,turbo 0.5str,hmpussy 0.4-0.8str |
| `HMMisDog - Missionary - Doggy POV` | - euler+simple,8steps,6shift,turbo 0.85str |
| `HMNSFW v2.5` | - penetration,handjobs,blowjobs,fingering,dildo riding,cumshots,euler+simple,0.5-0.9str |
| `HMPenetration I2V` | - hmotion,position+who's doing what+hard and fast-slow and deep+what moves+wet sounds+her voice.missionary,cow |
| `HMPenis v2.0` | - penis,0.9str |
| `HMPussy - Pussy-Anus v0.5` | - hmpussy |
| `HMPussy v1.0` | - pussy,0.9str |
| `HMSquirt - Squirting v0.1` | - euler+simple,hmsquirt,12steps,6shift,turbolora 0.5str |
| `Hand in Panties Masturbation` | - 0.7str,She has her hand in her panties,She slides her hand in her panties.She rubs her vagina |
| `Hitachi Magic Wand Vibrator` | - using a Hitachi Magic Wand vibrator |
| `Hogtie Plus Extras (with gag options)` | - 0.8-1str,hogtied pose,bound,color ball gag in her mouth,muffled sounds-vocalizations |
| `Huge Breasts - Large Breasts` | - bigsloppytits,huge-massive-enormous saggy breasts-bust,nip_protruding-flat-soft,areola_large-wide-medium-sma |
| `Icy Ass Smacking` | - icyslap |
| `Icy Ass Spank` | - icyslap |
| `Innie Pussy` |  |
| `JAV moans audio only` | - jpnMoans |
| `JIGGLE WALK` | - JGLWLK |
| `JIGGLE WALK v2.0 BF16` | - BWALK |
| `JIGGLE WALK v2.0 FP32` | - BWALK |
| `KAKU - Table Humping` | - 0.4-0.5str,KAKU,euler+simple |
| `Licking Penis and Testicles (NSFW) v1.2` | - licking penis,licking testicles,licking penis tip,Only works if penis and testicles are in view |
| `Male Anatomy – Ass, Penis, Testicles and Glans v2.02` | - asshole,ass,anus gap,penis,glans,testicles,0.4-1.5str |
| `Mini Dick Fix - Penis Helper` | - 3r3kt (but not really needed) |
| `Missionary Sex - POV` | - having missionary sex |
| `Moawxx - Female Pleasure Moans + Body Writhing v0.1 2000e` | - moawxx,0.6-0.85str |
| `Moawxx - Female Pleasure Moans + Body Writhing v0.1 2500e` | - moawxx,0.6-0.85str |
| `Moawxx - Female Pleasure Moans + Body Writhing v0.1 2750e` | - moawxx,0.6-0.85str |
| `Mystic XXX v2.0` | - 0.7str |
| `Mystic XXX v4.0 REF2VA` | - 1str |
| `Natural Sagging Breasts` | - She has naturally sagging breasts |
| `Natural Saggy Boobs` | - hugesaggytits,shirt-lift titty drop,bra unhook from behind,then drop |
| `Nipple Play v2.0` | - fingertip teasing,flicking on the nipple,sucking nipples |
| `Oral sex Cumshot I2V` | - H-KJYS,dual_clock_euler+native_flow |
| `Oral sex FL2VA` | - dual_clock_euler+native_flow |
| `PJSLIDE - Pussyjob` | - 0.5str,PJSLIDE,add HMPenis lora at 0.5str |
| `POV Doggy` | - POV doggystyle sex |
| `Paizuri - Titfuck (With Thrusting + Squeeze) FL2VA` | - she gathers her breasts around the penis |
| `Pegging T2V-I2V` | - 0.5-0.8str |
| `Penis Lora v1.1` | - PENISLORA,Cinematic Realism,stroking,blowjob,cum,testicles,frontal,side view,from above,hand job,deepthroat, |
| `Perfect Fingering` | - sensual_fingering,fingering her vagina with her two middle fingers, her fingers are sliding in and out of he |
| `Pillow Humping` | - She is straddling a pillow.She is humping the pillow |
| `Pokies` | - covered nipples,pokies |
| `Polyhedron Breasts & Nipples v2.0` | - 0.5-1str |
| `Polyhedron Deep Cleavage` | - cleavage,deep cleavage,overbust,corset,dirndl,cl8vage |
| `PornMaster MMH3 Side View Of Penis I2V` | - side view of penis,the side view of a man's erect penis,prominent penile veins.His testicles were visible |
| `Pussy & Anus Preview2` | - pussy4nus,0.87str,er_sde+simple,6steps,exposing her rounded brown anus and the pussy beneath-above the anus. |
| `Pussy spread v0.2` | - spread,her hands have the vulva held open and centered,her vulva becomes exposed between the opened legs |
| `REAL-SHEMALE I2V` | - st-real-shemale st-real-shemale,1girl,solo,masturbation,penis,motion blur,breasts,futanari masturbation,unde |
| `Reveals her penis v2.0` | - H3-reveals her penis |
| `Riding pov I2V` | - front-back view,female,futa,0.6-1str |
| `SSX (makes women have bigger boobs and be skimpier) REF2VA` | - InvokeSSX for nude,InvokeSS for clothed,large,sagging,breasts,cleavage,clothed,nude,thicc,ass,hips,oily,nipp |
| `SSX (makes women have bigger boobs and be skimpier) REF2VA vStrong` | - InvokeSSX for nude,InvokeSS for clothed,large,sagging,breasts,cleavage,clothed,nude,thicc,ass,hips,oily,nipp |
| `SexGod After Midnight REF2VA v1.2 R64` | - euler+beta |
| `SexGod After Midnight Sexytime R64` | - euler+beta |
| `SexGod's NaughtyTimes v2.0 FL2VA Rank256` | - cock,pussy,fucking,cum,doggystyle,blowjob |
| `SexGod's NaughtyTimes v2.0 pruned rank256` |  |
| `SexGod's NaughtyTimes v2.0 pruned rank512` |  |
| `SexGod's NaughtyTimes v3.0` | - needs unpruned version of H3,euler+simple,40steps,0.7MP |
| `SexGod's NaughtyTimes v3.0 pruned` | - euler+simple,30-40steps,0.7MP |
| `Side Fuck R2V` | - 0.75-0.85str |
| `Side Riding Cowgirl` | - riding a man,side view cowgirl sex |
| `SideView Deepthroat Gag Audio` |  |
| `Simply Sybian - Bouncing Edition` | - riding a Sybian |
| `Sit on my face` | REF2V - facesitting on the viewer,looking upward,above the viewer,She is thrusting her hips back and forth,The |
| `Skin Tight Bottoms (Cameltoe)` | - cameltoe,0.9str |
| `Slop Twerk v0.2 Epoch6` | - twerks causing her ass to jiggle and shake,0.5-1str,0.5 STR if you don't want Asians in T2V |
| `Slop bounce` | - breasts bounce,shake,jiggle,sway |
| `Small and Saggy Tits I2V` | - SmallSaggyTits |
| `Snow White Lingerie` | - She is wearing slutty snow white lingerie |
| `Strapon Dildo v0.1` | - She is wearing a strapon dildo |
| `Synth Pussy v0.5` |  |
| `The Orgasm button` | - Remoteorgasm |
| `Thiccification I2V` | - 0.7str for breasts,0.9str for butts-thighs,res_multistep,20+steps,Her thighs-breasts-buttocks-belly grow,mas |
| `ThumbInButt` | - thum1n8utt,the man inserts his right thumb in her anus causing the woman to moan with pleasure |
| `Tiny Breasts - Flat Chest` | - She is flat chested,she has a flat chest |
| `Tiny Panties` | - She is wearing tiny panties |
| `Titfuck Sideview I2V on FL2VA` | - titfuck_sideview,cut,transition,add penis lora low str |
| `Torpedo Tits T2V` | - torpedo tits,a 20 year old woman,wearing nothing shows off her medium sized torpedo tit breasts |
| `Transition BoomSplitRo` | - ysp_spliroa12 a woman. hard cut with no smooth transition, jumps straight into spitroast |
| `Upskirt Helper v0.1` | - upsk1rt_panties,upsk1rt_no_panties |
| `Vagina v0.2 T2V-I2V` | - she is using her fingers to spread her vagina,in R2V just add a vagina image and it looks good |
| `Whip` |  |
