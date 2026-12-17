# ComfyFleet 监控看板 — 项目规约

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

## 三、ETA 模型（2026-12-17 定规）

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

---

## 四、测试要求

**不许用 DOM 桩代替真实浏览器。**
DOM 桩里的 `requestAnimationFrame` 是同步执行的，
测不出「初始化把已恢复的页签又改回第一项」这类时序问题 ——
2026-12-17 的页签高亮 bug 就是这样漏掉的。

| 测试 | 文件 | 覆盖 |
|---|---|---|
| 单元测试 | `tests/tracker-test.py` | 阶段统计、ETA 算法、档案组装、重启恢复 |
| 前端状态 | `tests/ui-state-test.js` | 页签记忆、预计完成时间格式（含跨天） |
| **真实浏览器** | `tests/e2e-browser.js` | 用 Edge 的 CDP 协议驱动，零依赖 |
| 验收 | `scripts/monitor-smoke.js` | 接口与静态资源 |
| 主套件 | `tests/run-tests.js` | 服务端逻辑 |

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
tar cf - src/ public/ scripts/ | ssh t430 'tar xf - -C /home/fireabyss/comfyfleet-dev'
# docker restart comfyfleet-dev 之前**必须先问主人**
```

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
