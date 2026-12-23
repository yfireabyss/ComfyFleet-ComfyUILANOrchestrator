# ComfyFleet 监控 API

服务端跑在 t430 的 8787 端口，提供标准 REST 接口。
**API 模式：客户端要数据就来拿，服务端不主动推。**

## 服务地址

t430 有两个网段，两个地址都能访问同一个服务：

| 网络 | 地址 |
|---|---|
| StarVPN（192.168.188.x） | `http://192.168.188.11:8787` |
| 家宽 WiFi（192.168.1.x） | `http://192.168.1.5:8787` |

**接口无鉴权**，只放在可信内网用。

## 端点一览

```
GET  /api/health                          服务自身健康
GET  /api/workers                         worker 清单

GET  /api/machines                        机器列表 + 每台的摘要
GET  /api/machines/:name                  单台完整快照
GET  /api/machines/:name/metrics          主机与 GPU 指标
GET  /api/machines/:name/tasks            ComfyUI 执行任务与 ETA
GET  /api/machines/:name/queue            各实例的队列
GET  /api/machines/:name/services         机器上的其他服务（speech 等）
GET  /api/machines/:name/history          历史曲线
GET  /api/machines/:name/output           产物文件（图片/视频/音频，支持 Range）
POST /api/machines/:name/refresh          立刻拉一次该 worker

GET  /api/outputs                         历史产物列表（分页，?limit=20&offset=0）
GET  /api/tasks                           任务档案（永久保存）
GET  /api/tasks/phases                    各阶段耗时统计
```

`:name` 是 worker 名字（当前是 `10600`），要 URL 编码。

## 各接口的返回

### GET /api/health

```json
{ "ok": true, "uptime_s": 3600, "workers": 1, "online": 1, "at": 1797504803101 }
```

### GET /api/machines

列表接口。每台给的是**摘要**，比完整快照小得多。

```json
{
  "at": 1797504803101,
  "count": 1,
  "machines": [{
    "name": "10600",
    "label": "10600 工作站（4070 + 5060 Ti）",
    "online": true,
    "at": 1797504803100,
    "latency_ms": 26,
    "hostname": "10600kf",
    "os": "Windows 11",
    "cpu_percent": 22.4,
    "cpu_cores": [29.4, 22.6, 15.6, 57.6, 34.4, 41.9, 28.1, 21.9, ...],
    "memory_percent": 81.8,
    "memory_used_gb": 52.2,
    "memory_total_gb": 63.9,
    "temperature_c": 27.9,
    "gpus": [{
      "index": 0, "name": "NVIDIA GeForce RTX 4070",
      "temp_c": 68, "util_pct": 100, "mem_pct": 88,
      "mem_used_mb": 10888, "mem_total_mb": 12282,
      "power_w": 166.3, "power_limit_w": 200,
      "clock_sm_mhz": 2730, "fan_pct": 30
    }],
    "comfy": [{
      "name": "5060ti", "online": true,
      "running": 0, "pending": 0,
      "phase": null, "eta_s": null
    }],
    "speech": { "status": "ok", "tts": "kokoro" },
    "running_tasks": 1,
    "queued_tasks": 0
  }]
}
```

### GET /api/machines/:name/metrics

主机与 GPU 的完整指标。`host` 里有什么：

```json
{
  "at": 1797504803101,
  "machine": "10600",
  "host": {
    "hostname": "10600kf",
    "os": "Windows 11",
    "uptime_s": 7200,
    "cpu": { "total": 22.4, "cores": [29.4, ...], "core_count": 12 },
    "memory": { "total_gb": 63.9, "used_gb": 52.2, "available_gb": 11.7,
                "percent": 81.8, "swap_used_gb": 0 },
    "disks": [{ "path": "C:/", "total_gb": 389.8, "used_gb": 271.9, "percent": 69.8 }],
    "network": { "sent_mb": 1204.5, "recv_mb": 88230.1 },
    "temps": { "board": { "TZ00": 27.9 }, "cpu": {}, "max_c": 27.9 },
    "processes": 272
  },
  "gpus": [ ... ]
}
```

### GET /api/machines/:name/tasks

```json
{
  "at": 1797504803101,
  "machine": "10600",
  "instances": [{
    "name": "5060ti",
    "url": "http://127.0.0.1:8189",
    "online": true,
    "version": "0.46.0",
    "current": {
      "prompt_id": "544787a1-...",
      "node": 3,
      "class_type": "KSampler",
      "phase": "采样",
      "step": 21,
      "steps": 60,
      "percent": 35.0,
      "since": 1797504790000,
      "elapsed_s": 13
    },
    "eta": {
      "eta_s": 13,
      "confidence": "high",
      "basis": "按采样速度推算",
      "remaining_nodes": 4,
      "rate": 1.6
    },
    "total_nodes": 7,
    "nodes_done": 2
  }]
}
```

`phase` 是中文阶段：`加载模型` / `加载输入` / `编码提示词` / `采样` / `VAE 解码` / `保存输出` / `控制项`。

`eta.confidence` 分四档：`high`（采样中，按步速算）、`medium`（按平均每节点耗时）、
`low`（按同类工作流历史）、`none`（刚开始，算不出来）。

### GET /api/machines/:name/history

历史曲线。

```
?minutes=60                 时间范围，1 ~ 10080（7 天），默认 60
?metric=cpu,mem,temp        只返回指定字段，不给则返回全部
```

```json
{
  "machine": "10600",
  "minutes": 60,
  "points": [
    { "t": 1797500000000, "cpu": 22.4, "mem": 81.8, "memUsed": 52.2,
      "boardTemp": 27.9, "proc": 272,
      "g0Util": 100, "g0Temp": 68, "g0Power": 166.3, "g0Mem": 88,
      "g1Util": 1, "g1Temp": 20, "g1Power": 6.1, "g1Mem": 65 }
  ]
}
```

可用的 metric 键：
`cpu` `mem` `memUsed` `boardTemp` `proc` `g0Util` `g0Temp` `g0Power` `g0Mem`
`g1Util` `g1Temp` `g1Power` `g1Mem`（g1 对应第二张卡，以此类推）

### 错误码

| 情况 | 状态码 | 返回 |
|---|---|---|
| 机器不存在 | 404 | `{ "error": "没有这台机器：xxx" }` |
| 还没采到数据 | 503 | `{ "error": "还没有采集到数据", "machine": "xxx" }` |
| minutes 超范围 | 200 | 自动夹到 7 天上限 |

## 数据从哪来

```
worker（10600，Windows）           serv（t430）
  ├─ psutil   CPU 逐核/内存/磁盘       │
  ├─ WMI      主板温度                ├─ 每 3 秒拉一次 /metrics
  ├─ NVML     GPU 温度/功耗/显存  ────►│
  ├─ HTTP     ComfyUI 队列/历史        ├─ 存时序（三层：5秒/30秒/5分钟）
  ├─ WebSocket ComfyUI 执行事件       ├─ 提供 REST 接口
  └─ HTTP     speech /health      ────►│
                                       └─ 每小时落盘 JSONL
```

worker 地址：`http://192.168.188.7:9760`
配置在 `config/nodes.json` 的 `workers` 段。

## 为什么用 API 不用 SSE

**给 MCP / LLM 用，必须是 API。**

MCP 的 tool 调用本身就是「客户端拉一次、服务端答一次」的请求-响应语义，
和 REST 完全同构。MCP server 直接内部调这些接口就行：

```
tool: get_machine_status(machine)
  → GET /api/machines/10600/metrics
  → 把 JSON 返回给 LLM
```

SSE 是给「人盯着实时看板」用的：连接常驻、数据自己来。
LLM 不会盯着屏幕，它只在被调用时问一次，所以推送对它没有意义，
反而带来长连接管理、断线重连、状态漂移这些麻烦。

**结论**：
- API 是基础层，唯一的真相来源，任何客户端都能用（curl、脚本、MCP、别的服务）
- SSE 可以作为可选的加速层加在 API 之上，只服务 Web 前端，不影响 MCP
- MCP server 应该作为 API 的**消费者**，而不是 API 的一部分

现在 Web 前端用的是**轮询**（每 3 秒拉一次 `/api/machines`），
数据量很小（几 KB），完全够用。

## 验收测试

```bash
node scripts/monitor-smoke.js http://127.0.0.1:8787
```

打真实运行的服务，覆盖接口可用性、返回结构与取值范围、错误处理、页面与静态资源。
当前 61 项全部通过。


---

## 智能任务调度管理系统（2026-12-20 新增接口）

### 生成任务队列（serv 持有队列，worker 领取执行，产物集中存储）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/queue-tasks` | 提交任务：`{prompt: <ComfyUI API workflow 对象>, target_worker?, target_instance?, message?, conversation_id?, max_attempts?}` → `{ok, id, status:'pending'}` |
| GET | `/api/queue-tasks?limit=&offset=&status=&date=YYYY-MM-DD` | 队列列表（分页 + 状态 + 按北京时间日期检索）→ `{tasks, total}` |
| GET | `/api/queue-tasks/:id` | 单个任务（prompt/状态/尝试次数/产物/wake 状态/错误） |
| POST | `/api/queue-tasks/:id/cancel` | 取消（pending/running/produced） |
| POST | `/api/queue-tasks/:id/result` | worker 上报完成：`{ok, error?, comfy_prompt_id?, artifacts?}`；失败且 `attempts<max_attempts` 自动退回 pending 重试 |
| POST | `/api/queue-tasks/:id/verify` | 校验结果：`{ok, reason}`；ok → verified；不合法可重试则退回 pending 否则 failed |
| POST | `/api/queue-tasks/:id/wake` | 唤醒结果：`{ok, detail}`（task-mcp 回调） |
| PUT | `/api/queue-tasks/:id/artifact?name=&filename=&kind=&subfolder=&type=` | worker 上传产物（原始二进制体）→ 存 `artifacts/<id>/` |
| GET | `/api/artifacts/:id/:name` | 下载/预览产物 |

状态机：`pending`（待领取）→ `running`（执行中）→ `produced`（已产出待校验）→ `verified`（完成）；失败重试未耗尽回 `pending`，耗尽或校验不通过为 `failed`；任意可 `cancelled`。

### worker 领取/回收

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/worker/queue-claim` | `{worker, instance}` 原子领取一个匹配任务（FOR UPDATE SKIP LOCKED，attempts+1）→ `{task:{id, prompt, instance, attempts, max_attempts} | null}` |
| POST | `/api/worker/queue-progress` | `{task_id, comfy_prompt_id, message}` |
| POST | `/api/worker/queue-recover` | `{worker}` worker 启动时把名下 running 任务退回队列 |
| （serv 定时） | reaper | running 且 2 分钟没提交 ComfyUI / 4 小时没进展 → 自动回收重排 |

### job-mcp（dev 本机 8799，MCP Streamable HTTP `/mcp`）

工具（18 个）：

| 分类 | 工具 | 用途 |
|---|---|---|
| 提交 | `submit_task` | 提交生成任务到 serv 队列（**唯一允许的提交入口**；直提 serv 会被 403 拒绝） |
| 提交 | `validate_workflow` | 提交前预检（模型/节点/连线类型/槽位索引/输出节点/参考素材），只检测不入库 |
| 提交 | `plan_video_segments` | 长视频分段规划与选卡（只规划不提交） |
| 提交 | `upload_reference` | 上传参考素材到 serv 素材库（自动登记，worker 领任务时自动拉取） |
| 队列 | `list_tasks` / `get_task` | 列队列任务 / 查单个任务。**默认不含 prompt**（工作流 JSON 单条 70KB，列表实测 3.19MB → 剥离后 170KB）；要看工作流传 `include_prompt=true` |
| 队列 | `get_task_status` | 查任务状态与执行详情：`status=running`（默认）给 ETA/进度，`status=finished` 给耗时明细/阶段/步耗/GPU，`status=all` 两类都给 |
| 队列 | `cancel_task` | 取消**本对话提交**的任务（归属校验，跨对话拒绝） |
| 能力 | `get_object_info` | 某实例的节点信息。**务必传 `class_type`** 拿完整输入 schema；不传只返回节点类名清单 |
| 能力 | `search_capabilities` | 按关键词搜各主机/实例的节点与模型，**按主机分组**返回 + 主机间差异 |
| 能力 | `get_object_info_history` | object_info 上报历史（serv 历史表 + MCP 本地推送历史） |
| 能力 | `list_workers_capabilities` | 各主机的显卡/显存/可承接任务类型 |
| 能力 | `get_rules` | 现行规约文档（含版本号）。**本地缓存**，MCP 后台每 5 分钟从 serv 同步，调用零网络开销 |
| job | `submit_job` / `list_jobs` / `get_job` | DSH goal 模式的 job（job 只由 serv 发起） |
| 语音 | `extract_audio` / `list_deliverables` | 本机语音辅助（见下） |

后台循环：拉 `produced` 任务 → 下载产物校验（非空 + 文件头 + ffprobe 可解码）→ `verify` →
若带 `conversation_id` 则用 `dsh --profile headless --json --session-id <conv>` 唤醒该对话 → `wake` 上报。

后台同步（**不依赖 agent 调用**）：

- **object_info**：① serv 在 worker 上报且内容有变化时主动 `POST /object-info` 推送到 job-mcp 落盘；
  ② job-mcp 每 5 分钟比对一次 serv 索引的 sha/fetched_at 兜底。
- **规则文档**：每 5 分钟拉一次 serv 的 `/api/rules` 存本地。

agent 调 `get_object_info` / `get_rules` **只读本地**，不触发同步 —— 刷新不该看 agent 在不在线。
超过 1MB 的数据（工作流 JSON、object_info 全量）一律不直接进 agent 上下文：
任务列表/详情默认剥离 prompt，object_info 默认只给节点类名清单。

#### 本机语音辅助工具（extract_audio / list_deliverables）

背景：原 10600 的 speech 服务（FastAPI `:8090`）下线后，**TTS/ASR 走 ComfyUI 队列工作流**（经 `submit_task` 提交）；
其余能脱离 speech 服务的工具并入 dev 本机唯一 MCP（job-mcp）。数据目录默认 `/home/fireabyss/speech-data/`
（可用环境变量 `CF_SPEECH_DATA_DIR` 覆盖）。

| 工具 | 参数 | 返回 |
|---|---|---|
| `extract_audio` | `file_path`（必填，dev 本机可访问的视频/音频本地路径）、`out_name`（可选，输出文件名，重名自动追加时间戳） | `{"ok":true,"file":"xxx.wav","path":"/home/fireabyss/speech-data/audio/xxx.wav","bytes":...,"duration_s":...,"sample_rate":16000,"channels":1,"source":"..."}` |
| `list_deliverables` | `kind`（可选：`audio`/`tts`/`transcript` 等子目录，不传列全部）、`limit`（可选，默认 100） | `{"ok":true,"root":"...","kind":"audio","count":N,"total":N,"truncated":false,"files":[{"kind","name","path","bytes","mtime","mtime_iso"}]}` |

- `extract_audio`：调用 dev 本机 `ffmpeg`（`/usr/bin/ffmpeg`）把音轨抽成 16kHz 单声道 16bit PCM wav，落到 `speech-data/audio/`（自动创建目录）。
  失败时 MCP result `isError=true`，文本以 `error:` 开头。
- `list_deliverables`：递归列出数据目录下文件（跳过隐藏文件），按 mtime 倒序；只允许单层目录名作 `kind`，拒绝路径穿越。
- `video_to_text`（抽音频 + ASR）：暂不提供；ASR 由 ComfyUI 的语音 ASR 工作流承担，可先用 `extract_audio` 抽音轨再提交工作流。

### ComfyUI 服务事件/修复（worker 端口守护）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/worker/comfy-event` | worker 上报 `down` / `auto-start` / `repair` / `recovered`；`repair` 时 serv 建 `kind=comfy-repair` 的 job 发 job-mcp（带主机/IP/实例/端口/上次启动参数/错误/次数） |
| GET | `/api/comfy-service-events?limit=` | 服务事件列表 |

### ComfyUI 启动参数版本与重启

| 方法 | 路径 | 说明 |
|---|---|---|
| GET/POST | `/api/comfy-launch-configs` | 查询/保存启动参数版本（同 worker+instance+name 覆盖） |
| POST | `/api/comfy-launch-configs/activate` | `{id}` 切换生效版本 |
| POST | `/api/comfy-instance/restart` | `{worker, instance, config_id?, args?}` 提交重启申请 |
| GET | `/api/comfy-restart-commands?worker=&limit=` | 重启指令状态列表 |
| GET | `/api/worker/commands?worker=` | worker 轮询待执行指令（pending→sent） |
| POST | `/api/worker/commands/status` | worker 回传 `{id, status, message}` |

---

## 调度系统落地状态（2026-12-20）

### 服务
| 服务 | 位置 | 说明 |
|---|---|---|
| serv | t430 docker `comfyfleet-dev` :8787 | 队列/任务/产物/看门狗（reaper + 10 分钟无心跳调 /recover） |
| worker | dsh-host WSL `comfyfleet-worker` :9760 | 采集、领任务、提交 ComfyUI、上传产物、取消指令、显卡队列对账、智能重启恢复 |
| job-mcp（唯一 MCP） | dev `job-mcp.service` :8799 `/mcp` | 工具 18 个（见上表）；含产物校验唤醒循环、object_info 后台同步、`/notify`、`/recover` |
| task-mcp | dev :8800 | **已停用**（功能合并进 job-mcp） |
| comfyfleet-thumbs | t430 `comfyfleet-thumbs.service` | 每 8 秒扫描产物，生成缩略图 `thumbs/<rel>.jpg` 与时长 `thumbs/<rel>.duration` |
| LHM | Windows `C:\comfyfleet\lhm` + 计划任务 `ComfyFleet-LHM` | worker 通过 PowerShell 读 WMI 得真机 CPU 温度/功耗 |

### 状态机（queue_tasks）
`pending 待领取 → locked 已锁定（标 worker/实例）→ running 正在执行（有 comfy_prompt_id）→ produced 已产出待校验 → verified 已完成`
其它：`failed 失败`、`error 错误（校验不通过）`、`withdrawn 已撤回`、`cancelled 已取消`、`deleted 已删除`
- 领取 = locked；任务被撤回且 worker 已领取 → serv 生成取消指令 → worker 到 ComfyUI `delete/interrupt` 并回报
- locked 2 分钟没提交 / running 4 小时无进展 → reaper 退回 pending
- worker 启动：ComfyUI 里还在跑 → 重挂；不在 → 上报失败退回重排
- 显卡里不允许堆积排队：worker 每轮对账，未知/已撤回 pending 删除、未知 running 自动 adopt、已撤回 running 中断

### 产物
- 新产物统一存 t430 `/var/comfyfleet/artifacts/<任务id>/<文件>`（容器挂载 `/app/artifacts`）
- 旧产物存 `artifacts/legacy/`（legacy-sync 服务已停用，历史遗留数据仍可访问）；`/api/products` 按文件名去重（queue 优先）
- 缩略图/时长由 `comfyfleet-thumbs` 服务生成；`/api/products` 返回 `thumb`/`duration`
- 清理失败信息 = 归档到 `history_archive`（不删除）；队列页底部「已清理信息」可查看并一键恢复到队列

### 前端规则
- 队列页：未完成任务显示「提交」时间，按状态优先级排序（同状态提交时间倒序）；已完成任务显示「完成」时间并统一按完成时间倒序；job 状态单独命名（对话执行中/待执行/已完成/失败/已撤回）与显卡任务区分
- 产物预览弹窗右下角只有「下载」；时长角标在视频左上角
- 主机信息来自 Windows 真机（PowerShell 采 Win32_Processor/OperatingSystem + LHM WMI 温度）

### web（standard preset）会话通知/唤醒（web_wake）
- headless 不能 compose standard preset 的 web 会话 → 用 `mcp/web_wake.py` 兜底：
  1) 从 `~/.dsh-web-3080.log` 取最近的启动 token（`?token=...`）
  2) `GET http://127.0.0.1:3080/?token=...` 换 `dsh-auth-*` Cookie
  3) `POST http://127.0.0.1:3080/api/session/prompt`，body：
     `{"type":"client-request","rpcId":"<uuid>","method":"session/prompt","payload":{"args":{"request":{"requestId":"...","sessionId":"session-...","mode":"queue","content":[{"type":"text","text":"..."}],"clientTimeZone":"Asia/Shanghai"}}}}`（Cookie 头）
  4) 成功返回 `{"result":{"ok":true,"value":{"accepted":true}}}`
- job-mcp `/notify` 与 task 校验唤醒循环的 `wake_text` 都先试 headless，失败自动回退 web_wake（实测 web 会话通知返回 ok）

## 语音节点（ComfyUI TTS / ASR，2026-12-20）

原 speech 服务的 Kokoro-zh TTS 与 SenseVoiceSmall ASR 已迁为 ComfyUI 自定义节点，
两个实例（4070/5060ti）均在 `custom_nodes/comfyui-speech`，模型共享
`E:\05-Models\speech\{kokoro-zh,sensevoice}`：

- `SpeechKokoroTTS`：`text` + `voice`（zf_001 等 103 个）+ `speed` → AUDIO + 保存
  `output/speech/tts_<prefix>.wav`（UI `audio`）。
- `SpeechSenseVoiceASR`：`audio`(AUDIO) 或 `audio_path` + `language` → `text` + 保存
  `output/speech/asr_<prefix>.txt`（UI `text` + `files`）。
- 工作流：`workflows/speech_tts.json`、`workflows/speech_asr.json`、
  `workflows/speech_tts_asr.json`，均可通过 `/api/queue-tasks` 提交。
- worker 产物收集新增 `files` 类（ASR txt），worker 版本 `2026.12.20-39`。

节点、模型、依赖与队列实测详见 `docs/语音节点-speech.md`。

### 任务唯一识别码 task_id / task_uid
- 队列任务（queue_tasks）新增 `task_uid` 列：创建时可用 `task_id`（别名 `task_uid`）传入；不传则 serv 自动生成 `T-YYYYMMDD-xxxxxx`
- `POST /api/queue-tasks` 返回 `{ok, id, status, task_uid}`；`GET /api/queue-tasks/<id>` 返回 `task_uid`；MCP `submit_task` 支持 `task_id` 参数
- 35-AIMovies 约定：任务编号 `task_no` 单调递增不循环（`095→999→1000→…`）；每个任务的唯一识别码是 `task_id`（提交时可选传入），提交队列时传 `task_id`

### 取消队列任务的权限（防误取消）
- **job MCP 的 `cancel_task` 只允许取消本对话提交的任务**（归属校验：serv 里的 conversation_id + job-mcp 本地提交台账双重比对，跨对话一律拒绝）。
- `POST /api/queue-tasks/<id>/cancel`：仍供网页「取消」按钮使用；带 `conversation_id` 的请求必须与该任务的提交对话一致（否则 403）；每次取消在 serv 日志打印 `[cancel] qid=... owner=... by=... reason=...` 审计行（可在 `docker logs comfyfleet-dev` 查到谁取消的）。

### API Token 鉴权（2026-12-20 起）
- serv（:8787）所有 `/api/*` 请求必须带 token：`X-CF-Token: <token>` 或 Cookie `cf_token=<token>` 或 `?token=`；否则 401。
- token 存放：环境变量 `CF_API_TOKEN` 或 `APP_ROOT/.cf-token` / `~/.cf-token`（600，**不入 git**，已在 .gitignore）。
- 网页自动带：首页 HTML 注入 `window.__CF_TOKEN__` 并 `Set-Cookie: cf_token=...`（同源 fetch/EventSource/媒体自动带 Cookie；`api()` 额外带 `X-CF-Token`）。
- job-mcp 与 worker 自动带：`mcp/serv_auth.py` / `worker/serv_auth.py` 读取 `~/.cf-token`（或 `CF_API_TOKEN`），对 :8787 请求自动加 `X-CF-Token` 头（monitor 启动时 install）。
- 自动更新用的公开只读路由无需 token：`GET /api/(mcp|task-mcp|worker)/(manifest.json|manifest.sig|release/...)`。
- 取消任务：MCP 不提供 cancel 工具；`/api/queue-tasks/:id/cancel` 带 `conversation_id` 时校验归属（不一致 403），并打印 `[cancel] ... by=...` 审计日志。
