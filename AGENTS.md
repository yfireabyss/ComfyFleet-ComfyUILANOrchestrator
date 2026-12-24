# ComfyFleet 监控看板 — 项目规约

> 系统正式名称：**智能任务调度管理系统**（2026-12-20 定）。
> 多端组成与架构见 `docs/架构-智能任务调度管理系统-20261220.md`。
>
> 本文件是 **comfyfleet-dev** 仓的最高规则，任何在本仓工作的 agent 必须遵守。
> 规则更新日期：2026-12-17（主人当面定规）

---

## 零、⛔ 红线：绝不动 ComfyUI 的任务（最高优先级）

**未经用户在当前对话中明确授权，禁止对 ComfyUI 做任何会中断或删除任务的操作。**

具体禁止清单：

| 禁止 | 为什么 |
|---|---|
| `POST/PUT/DELETE /queue`（带 `{"clear": true}` 或 `{"delete": [...]}`） | **会真的删掉排队中的任务**。2026-12-17 我用过一次，删掉了 8189 上排队的 5 个任务，其中包含主人自己的 MCP 任务 |
| `POST /interrupt` | 中断正在执行的任务 |
| `POST /free` | 释放模型/显存，可能让任务失败 |
| `POST /prompt`（未经授权） | 往队列里塞任务 |
| 任何对 ComfyUI 的非 GET 请求 | 监控只该**看**，不该**动** |

**允许的**（只读）：`GET /queue`、`GET /history`、`GET /history/<id>`、`GET /system_stats`、
`GET /object_info`、WebSocket `/ws`。

### 延伸红线：worker 与 serv 的重启

- **worker（10600 的 :9760）**：重启会让它对正在运行任务的**追踪**断掉
  （已做恢复：重启后从落盘的 GPU 历史把进度接回来，见 `worker/monitor.py`
  的 `find_recent_busy_start` 与 `worker/comfy_tracker.py` 的 `recover_running_task`）。
  即便如此，**改 worker 代码需要重启才生效 —— 重启前必须先问主人**。
- **serv（t430 的 :8787 容器）**：重启会让内存时序清空
  （曲线已改为合并 worker 按小时落盘的 7 天日志，重启不再丢曲线）。
  **同样，重启前必须先问主人**。

### 2026-12-17 事故记录（必须记住）

**发生了什么**：为了调试 worker 的 ETA，我用 `DELETE /queue`（body `{"delete": [...]}`）
清掉了 8189 上排队中的 **5 个任务**，其中包含主人自己的 MCP 提交的视频生成任务。
那些任务的 prompt 从 ComfyUI 侧**彻底消失**（`/history`、`/api/jobs`、`/queue` 三个官方端点都查不到）。

**恢复办法（下次照做）**：
1. `GET /api/jobs` —— 官方端点，列出**所有**任务（含 cancelled / failed），
   比 `/history` 全（history 只有完成的）
2. `GET /history/<prompt_id>` —— 能取到**完整的 prompt 图**，直接重跑
3. `~/35-AIMovies/doubao_video/wf_*.json` —— 工作流库，每个都是完整的 prompt 图，
   配合 `scripts/resubmit-workflows.py` 可直接重跑
4. 产出文件（mp4/png）里嵌着完整工作流，可作模板
5. **DSH 会话记录里没有** MCP 的提交记录（提交发生在别的客户端上）

**教训**：调试时**先打印再删**。要清队列必须先记录每个 pending 任务的
prompt_id、节点数、filename_prefix，存档后再删。

### 恢复工具（本仓提供）

- `scripts/resubmit-task.py <prompt_id前缀> [端口]` —— 从 `/history` 取完整 prompt 重跑
- `scripts/resubmit-workflows.py <工作流目录> <端口> [文件...]` —— 提交工作流 JSON
  （跨机器：`COMFY_HOST=192.168.188.7`）
- `scripts/extract-submitted.py <会话目录>` —— 从 DSH 会话记录捞提交过的 prompt

### 代码级保险

`worker/comfy_tracker.py` 的 `_get()` 只允许 GET；
任何非 GET 的 ComfyUI 请求都必须先经主人授权，并在代码里留注释说明。

---

## 一、语言与注释

- 所有注释、文档、提交信息用**简体中文**
- **产品中不允许有任何 LLM 依赖**
- 变量名、函数名、API 名、路径、命令保持原文

---

## 二、三层结构与职责

```
worker（10600 Windows，:9760）      serv（t430 容器，:8787）      web（浏览器）
  psutil / WMI / NVML 采集     ──►   每 3 秒拉 /metrics      ──►   每 3 秒轮询 REST
  ComfyUI 队列 / 历史 / WS 追踪        三层时序 + 合并 worker 落盘历史
  speech 服务探测
  任务档案永久落盘
```

- **serv 只提供 REST API**（不用 SSE）
- **worker 的数据目录**：`E:\06-Python\worker\data\`
  - `tasks/tasks-YYYY-MM-DD.jsonl` —— 任务档案，**永久保存，永不删除**
  - `host/host-YYYY-MM-DD-HH.jsonl` —— 主机状态，**每小时一个文件，7 天循环**
  - `logs/` —— 运行时日志，7 天循环

---

## 三、ETA 模型（2026-12-17 定规，v2 重写）

### 核心结论：耗时 ∝ 总帧数，不是 ∝ 总步数

用 ComfyUI 官方的 `GET /api/jobs`（有 `execution_start_time` /
`execution_end_time`，即**真实执行时长**）交叉 `GET /history`（完整 prompt 图）
实测标定：

| 作品 | 采样节点 | 总步数 | 总帧数 | 真实耗时 | 秒/步 | 秒/帧 |
|---|---|---|---|---|---|---|
| xifu_m7l124v017_7seg | 7 | 140 | 868 | 6146.4s | 43.90 | 7.08 |
| shuimian_post_3seg | 3 | 60 | 372 | 2529.2s | 42.15 | 6.80 |
| doujie_v3_seg04 | 1 | 12 | 124 | 545.0s | 45.41 | 4.40 |
| doujie_v3_seg02 | 1 | 12 | 124 | 545.9s | 45.50 | 4.40 |
| eta-test（图片） | 1 | 50 | 50 | 18.6s | 0.37 | 0.37 |

- 「秒/步」这一列：图片 0.37，视频 43.90，**差 118 倍** ——
  用统一步速去估，两边必然一边错几十倍
- 「秒/帧」这一列：视频落在 4.40~7.08（差 1.6 倍），图片 0.37
  → **必须按帧算，而且图片与视频要分开**

秒/帧的差异来源：单段生成 4.40 秒/帧，多段生成 7.08 秒/帧
（每段都要重建上下文）。所以模型是：

    总耗时 ≈ 总帧数 × 每帧秒数 × 段数系数
    段数系数 = 1 + 0.10 × (段数 - 1)

### 必须做的四件事

1. **ETA 要算排队等待时间**。
   ComfyUI 是**严格串行**的 —— 队列里第 N 个要等前面 N-1 个全跑完。
   以前完全没算，导致 7 个任务排队时看板说「20 分钟完成」，
   实际最后一个要等 2 小时。
2. **步速不能用「本次采样时长 ÷ 总步数」** —— 那个值会随时间变大，
   ETA 会越算越多。步速必须是**固定值**（实测 > 历史 > 经验）。
3. **视频的经验步速是 44 秒/步，不是 3**。
   写成 3 秒/步时，任务跑了 10 分钟界面显示「160/160 步 99%」，
   实际才跑了 1/15 的进度。
4. **GPU 忙不忙要按实例对应的卡判断**。
   `gpuMax` 是整机最高利用率 —— 5060ti 在跑任务时，
   4070 那个实例队列明明是空的，看板却显示「采样中」。

### 代码位置

| 内容 | 文件 |
|---|---|
| 耗时模型（帧数解析、秒/帧归纳、排队估算） | `worker/timing_model.py` |
| 历史学习（从 /api/jobs 取真实耗时） | `worker/comfy_tracker.py` 的 `_learn_timing` |
| 排队等待时间 | `worker/comfy_tracker.py` 的 `_queue_wait_seconds` |
| ETA 主逻辑 | `worker/comfy_tracker.py` 的 `estimate_eta` |
| 按实例区分 GPU | `worker/comfy_tracker.py` 的 `_gpu_index_for_instance` |
| 标定分析工具 | `scripts/analyze-timing.py` |
| 模型单元测试 | `tests/timing-model-test.py` |

### 归档与判据（沿用 v1，仍然有效）

**核心认知**：ComfyUI 各阶段耗时结构固定 ——
前置（加载模型 / 加载输入 / 编码提示词）、采样、VAE 解码。
其中：

- **采样是大头** → 步速**实时可测**（走到第 3 步时，第 2→3 步就是稳定步速，
  要**排除第 1→2 步**那个含启动开销的间隔）
- **前置与 VAE 加起来约两分钟** → 用**历史归纳**的平均值，
  误差不敏感，历史没有时用经验先验兜底

**算法要求**（每一条都是实测踩出来的，改动时别破坏）：

1. 返回**绝对结束时刻** `eta_end`，不返回会跳变的倒计时
2. 步速必须是**固定值**（实测 > 历史 > 经验）——
   绝不能用「本次采样时长 ÷ 总步数」，那个值会随时间变大，ETA 会越算越多
3. 当前阶段要**扣掉已用时长**
4. 采样段**只算一次**（current 段与 pending 段不能各算一遍总步数）
5. 阶段切换时 ETA **不能跳变**
6. 归档判据是「**我们跟踪的那个 prompt** 消失了」，
   不能用「任何 prompt 消失」—— 分段生成会连续提交多个 prompt
7. 所有返回分支都要有 `eta_end`
8. 任务结束时 `current` 必须清掉，
   否则会出现「0 运行 0 排队，却说还要 30 分钟」


## 三之二、显存与派卡硬约束（2026-12-24 定，实测）

**4070（12G）单段帧数上限按采样步数档取** —— 帧数 × 步数联合决定显存驻留压力：

| 采样步数 | 4070 单段上限 | 实测依据（serv 库 verified 统计） |
|---|---|---|
| ≤8 步（4 步 turbo / 8 步） | **277 帧** | 49 + 3 例（均为 832×480 或 无 turbo） |
| 12 步（无 turbo） | **260 帧** | 3 例（#10/#88/#298） |
| 20 步 | **243 帧** | 8 例 |
| ≥25 步 | **243 帧**（保守） | verified 只到 124 |
| **带参考视频 `ref_videos`** | **158 帧**（覆盖各档取更严者） | #379 5×141 verified；#380 5×192 假死 |

⚠ **277 帧的样本是低分辨率/无 turbo 的**，不能套到 1344×768 + 参考视频 + 掩码续接链；
带 `ref_videos` 的工作流按 **158 帧** 判（`h3MaxSegmentForPrompt()`）。

**超限后果**：19983MB 的 H3 模型在 12G 显存里 dynamic VRAM loading 换页死锁 ——
GPU 利用率 100% 但功耗只有 **44W**（200W 上限的 22%）、ComfyUI 日志长时间无输出。
实测三次：**#329**（4 步 328 帧）、**#351**（12 步 277 帧）、**#380**（4 步 turbo + ref_videos 192 帧）。
修法只有重启该实例的 ComfyUI（interrupt 收不进去）。

**代码落点**（改了一处要同步另一处）：

| 内容 | 位置 |
|---|---|
| 上限表 + 判定 | `src/store.js` 的 `h3MaxSegmentForSteps()`（步数档）/ `h3MaxSegmentForPrompt()`（含 `hasRefVideoInput` 收紧）/ `hasOverlongH3Segment()` / `overlongH3Detail()` |
| 进度停滞检测 | `worker/comfy_tracker.py`：`_mark_progress()` / `snapshot()` 的 `progress_stalled`、`no_progress_s`；`src/server.js` 对停滞任务不给 ETA；`public/app.js` 卡片标红 |
| 提交自动改派 | `src/store.js` 的 `correctTargetInstanceForPrompt()`（提交入口、预检、createQueueTask、retry 四处都调它） |
| 派发/领取双侧过滤 | `src/store.js` 的 `dispatchTaskToIdle()` 与 `claimQueueTask()`：4070 侧跳过超限任务 |
| 预检 | `src/store.js` 的 `validatePromptAgainstObjectInfo()` 的 `frame_errors` |

**改阈值前先跑数据**：`SELECT status, prompt_json FROM queue_tasks WHERE instance='4070'`，
按 `parseVideoSteps()` 档位统计 verified 的最大段长（别凭一次实测就定全局阈值 —— 12 步档就是这么漏掉的）。

### 外部渲染进程（Blender）占卡 → 该实例不派活（2026-12-24 定，实测）

**问题**：ComfyUI 队列只看得到自己的任务。同卡上 Blender 在渲染时 ComfyUI 队列是空的，
worker 会误判「显卡空闲」→ 派活过来 → 两个渲染抢显存（4060 8G 容易直接 OOM/假死）。

**代码落点**：

| 内容 | 位置 |
|---|---|
| 占卡检测（进程表 + 判定 + 迟滞） | `worker/gpu_busy.py` |
| 采集循环里挂进程表/占卡状态 | `worker/monitor.py`（`_attach_gpu_processes` / `report_gpu_busy_state`） |
| 派单前判忙（不上报闲置） | `worker/task_queue.py`（`claim_and_submit`） |
| serv 记录 + 拒绝派发 | `src/store.js`（`recordWorkerGpuStates` / `workerGpuBusy`）+ `src/server.js`（`/api/worker/gpu-state`） |
| ETA 比较里排除被占用的大卡 | `src/store.js`（`_pickDispatchCandidate` 的 `bigGpuBusy`） |
| 单元测试 | `tests/gpu-busy-test.py` |

**三条容易踩的坑**：

1. **WSL 下 NVML 看不到 Windows 进程** —— dsh-host 实测 NVML 只列出 1 个 WSL 进程，
   而 `nvidia-smi.exe --query-compute-apps=gpu_uuid,pid,process_name` 能列出全部 Windows 进程。
   WSL 必须走 nvidia-smi.exe（`worker/gpu_busy.py` 的 `_is_wsl()`）。
2. **Windows/WDDM 不给每进程显存**（`used_gpu_memory` 显示 `[N/A]`）——
   只能靠「该卡利用率」+「比无 Blender 时的显存基线多占多少」两个信号。
3. **Blender 只开着 UI 也会在卡上留上下文** —— 看到 blender.exe 就判忙会把整张卡闲置掉。
   实测 dsh-host：5060Ti 上 ComfyUI #351 正在跑（175.9W），同时开着 3 个 Blender UI
   （10 秒 CPU 增量合计仅 0.55 秒 ≈0.055 核），旧判据把正常跑任务的卡误判为「Blender 占用」。
   **修法两条**：① 先用 ComfyUI 队列排除正在跑/排队的卡（`_comfy_busy_by_gpu()`）；
   ② Windows 改用「Blender 进程 CPU 活跃度 ≥0.5 核」判据（`/proc` 或 PowerShell `Get-Process blender` 的 CPU 秒数作差），
   不再只看卡利用率 + 显存基线。加迟滞（连续命中 2 次判忙、连续回落 3 次判空闲）。

---

## 三之三、Blender 渲染任务（`task_kind='blender'`，2026-12-24 定）

- 队列新增 `task_kind='blender'`（白模渲染）：`prompt` 是 Blender 作业单（`blend` / `script` / `outdir` / `frames` / `resolution` / `fps` / `engine` / `white_model` / `args`），**不是** ComfyUI 工作流（跳过 object_info 预检）。
- **派发**：worker 能力 `kinds` 含 `blender`（装了 Blender 自动声明；dev 本机 `CF_KINDS=blender` 只声明 blender）；serv 把 blender 任务 `target_instance` 固定为虚拟实例 `blender`，并与显卡实例严格隔离（`instance='blender'` 只领 blender 任务、4060/4070/5060ti 不领 blender 任务）。
- **执行**（`worker/blender_jobs.py`）：探测本机 Blender 与默认产物目录（`scene.render.filepath`）；检测正在执行的渲染任务（只认带 `-b`/`--background` 的进程——只开 Blender UI 不算）；Windows 主机（WSL）用 **Windows 计划任务**（`schtasks /Create` + `/Run`，批处理 GBK+CRLF）拉起 `blender.exe`，dev 本机直接子进程；轮询 rc 文件 + 帧数上报进度；结束后编码 mp4（有 `ffmpeg` 用 ffmpeg，10600 WSL 没有则回退 Blender VSE，Blender 5.2 需先 `media_type='VIDEO'`）；活动作业落盘 `data/blender-active.json`，worker 重启可接回收尾。
- **产物**：`artifacts/blender/<YYYYMMDD>-<NNNN>/<文件名>`（每日从 0001 开始；`queue_tasks.blender_dir` 存该目录名），URL `/api/artifacts/blender/<dir>/<name>`；MCP 校验/缓存/唤醒沿用原链路。`task_queue.recover_on_start` 跳过 `instance='blender'`。
- **部署**：dev 本机 worker = systemd `comfyfleet-worker.service`（venv `/home/fireabyss/worker-venv`，`--name dev`，`CF_KINDS=blender`，`CF_LAUNCHER_LOCK_PORT=9762` 避开 job-mcp 的 9761）；serv `config/nodes.json` 的 `workers` 增加 dev（`http://192.168.188.108:9760`）。

## 四、测试要求

**不许用 DOM 桩代替真实浏览器。**
DOM 桩里的 `requestAnimationFrame` 是同步执行的，
测不出「初始化把已恢复的页签又改回第一项」这类时序问题 ——
2026-12-17 的页签高亮 bug 就是这样漏掉的。

| 测试 | 文件 | 覆盖 |
|---|---|---|
| Blender 任务 | `tests/blender-jobs-test.py` | 路径换算、帧范围/env、白模 expr、帧收集排序、作业单整理 |
| 单元测试 | `tests/tracker-test.py` | 阶段统计、ETA 算法、档案组装、重启恢复 |
| 前端状态 | `tests/ui-state-test.js` | 页签记忆、预计完成时间格式（含跨天） |
| **真实浏览器** | `tests/e2e-browser.js` | 用 Edge 的 CDP 协议驱动，零依赖 |
| 验收 | `scripts/monitor-smoke.js` | 接口与静态资源 |
| 主套件 | `tests/run-tests.js` | 服务端逻辑 |
| 语音模型完整性 | `tests/speech-model-integrity-test.py` | 模型存档自检（截断/补零/缺失），含旧代码回归验证 |

**新增的 bug 修复必须配测试**，
且要验证「旧代码在测试下会失败」—— 否则测试是摆设。

截图用 `tests/screenshot.js`（也是 CDP，零依赖）。

---

## 五、部署

```sh
# worker（10600）
scp worker/*.py dsh-host:/mnt/e/06-Python/worker/
# 重启前**必须先问主人**（见零、红线）

# serv（t430）—— 绝不能带 config/
node scripts/bump-serv-version.mjs          # 先自增 serv 版本号（package.json）
tar cf - src/ public/ scripts/ package.json | ssh t430 'tar xf - -C /home/fireabyss/comfyfleet-dev'
# docker restart comfyfleet-dev 之前**必须先问主人**
```

---

## 五之二、版本号规约（2026-12-24 定）

**serv / job-mcp / worker 的发布版本号统一为 `YYYY.MM.DD-N`**：
`YYYY.MM.DD` = 发布当天（本机时区），`N` = 当天第几个版本（**各自独立计数**，每天从 1 重新开始）。

| 发布物 | 版本号位置 | 取号方式 |
|---|---|---|
| serv | `package.json` 的 `version`（`/api/state.version` 读它） | `node scripts/bump-serv-version.mjs`（同时改 package-lock.json） |
| job-mcp 发布包 | `mcp-releases/mcp-<ver>.tar.gz` + manifest | `node scripts/build-mcp-release.js "说明"`，不传版本号自动取号 |
| worker 发布包 | `worker-releases/worker-<ver>.tar.gz` + manifest | `node scripts/build-worker-release.js "说明"`，不传版本号自动取号 |

- 禁止手写过期日期前缀（历史遗留的 `2026.12.20-N` 不再使用）；显式传版本号时必须是**当天**的 `YYYY.MM.DD-N`，否则脚本直接拒绝。
- 发 serv 时把 `package.json` 一并同步到 t430，否则线上 `/api/state.version` 还是旧号（`appVersion()` 首次读取后缓存，改完要重启容器才显示新号——重启仍必须先问主人）。
- 自动更新比较（`mcp/updater.py`、`worker/updater.py` 的 `_ver_tuple`）按数字元组 `(YYYY,MM,DD,N)` 比较：日期优先 → 跨天自然递增，同一天内 N 递增。
- 与 `rules/mcp-rules.md` 的规约版本号（`scripts/bump-rules-version.mjs`）是独立编号，互不相干。

---

## 五之三、job-mcp 执行对话的独立 DSH_HOME（2026-12-25 定，实测）

**job-mcp 固定复用三个执行对话**（`11-serv任务1` / `12-serv任务2` / `13-serv任务3`，
`--session-id` 复用，`mcp/monitor.py` 的 `_dsh_cmd`）。但它们**必须**跑在独立的
`DSH_HOME`（默认 `~/.dsh-headless`）里，不能与 DSH web 实例（3080）共用 `~/.dsh`。

**为什么**：DSH web 服务会对它见过的会话长期持有 flock 写锁（`session.lock`），
job-mcp 复用这些会话时报 `session ... is already owned by an active write handle`
（实测 slot 11/12/13 全中）。根因是两者共用同一份 `~/.dsh/sessions` 存储。

**隔离方式**：把 `~/.dsh` 下除会话/存储类目录外的条目全部**软链**到 `~/.dsh-headless`
（凭据、账号池、插件配置照常可用），`sessions/` 与 `storages/` 保持真实独立目录。
副作用正好是我们要的：执行对话不再出现在用户的会话列表里 → **不再产生垃圾对话**。

```sh
# 一次性初始化（属主必须是运行 job-mcp 的账号，否则 dsh 报 EACCES: session_projcache）
sudo bash scripts/setup-headless-home.sh

# systemd 单元已带 Environment=CF_DSH_HOME=/home/fireabyss/.dsh-headless
sudo systemctl daemon-reload && sudo systemctl restart job-mcp
```

**两条容易踩的坑**：

1. **属主**：用 root 建的目录会让 job-mcp（fireabyss）报
   `EACCES: permission denied, scandir .../storages/session_projcache`，dsh 起不来 →
   slot 会话创建失败。初始化脚本已自动 `chown`。
2. **provider 故障时也要能建出执行对话**：dsh 撞 401 会立刻退出，stdout 里可能没有
   session 事件（但会话目录已写好）→ `_dsh_new_session` 用「调用前后会话目录差集」兜底。

---

## 六、已知环境事实

- ComfyUI **只把执行事件推给提交该 prompt 的 client_id**，排队中的不推。
  所以外部提交的任务只能靠轮询兜底（GPU 活跃度判断阶段）
- ComfyUI `status.completed` 是**布尔值**不是对象
- ComfyUI 的 `/history` 没有节点级时间戳
- H3 这类分段生成：**一个作品 = 多个 prompt**，步数在
  `sigmas → BasicScheduler → steps → PrimitiveInt` 这条链上
- `KSamplerSelect` 只是选采样算法，**不算采样执行节点**
- Windows 控制台默认 GBK → 日志要 `sys.stdout.reconfigure(encoding="utf-8")`
- WMI 走 COM：后台线程必须 `pythoncom.CoInitialize()`
- `psutil.cpu_percent(interval=None)` 在并发请求下会算出接近 0 →
  用**阻塞采样 `interval=0.5`**
