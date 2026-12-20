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

### job-mcp（dev 本机 8799，MCP Streamable HTTP `/mcp`）—— 已合并原 task-mcp 的生成任务工具

工具：`submit_job`/`list_jobs`/`get_job`/`cancel_job`（DSH job） + `submit_task`（提交生成任务到 serv 队列）/`list_tasks`/`get_task`/`cancel_task`（capability 内校验唤醒循环也在此服务中）。
后台循环：拉 `produced` 任务 → 下载产物校验（非空 + 文件头 + ffprobe 可解码）→ `verify` →
若带 `conversation_id` 则用 `dsh --profile headless --json --session-id <conv>` 唤醒该对话 → `wake` 上报。

### job-mcp（dev 本机 8799，MCP `/mcp`）

工具：`list_jobs`、`get_job`、`cancel_job`（**不暴露提交**；job 只由 serv 发起）。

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
