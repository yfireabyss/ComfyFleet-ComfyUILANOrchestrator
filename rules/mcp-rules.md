---
version: 2026.12.26-2
updated_at: 2026-12-26T10:15:00+08:00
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

## 7. ComfyUI 节点 schema（/object_info）隔离访问
- worker 在**启动时、ComfyUI 重启后 WebSocket 重连时**（以及每 30 分钟兜底）探测本机 ComfyUI `/object_info`，连同主机/显卡/显存/时间/sha 上报 serv；serv 存在 `comfy_object_info` 表（只留最新），信息变化时**广播推送给 job-mcp**。
- job-mcp 把推送内容落盘到本地 `/home/fireabyss/job-mcp/object-info/`（`index.json` + 每实例 JSON），并在 agent 查询时从 serv 核对最新 sha/时间后按需刷新。
- **agent 与 ComfyUI 隔离，构建/修改工作流前必须调用 MCP 工具 `get_object_info(worker?, instance?, class_type?)`**：查询节点是否存在、必填/可选 inputs、可选模型列表（如 `UNETLoader.unet_name`）等；不要依赖插件里的静态工作流清单猜测节点字段。

## 8. 任务执行反馈（含已完成任务）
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
