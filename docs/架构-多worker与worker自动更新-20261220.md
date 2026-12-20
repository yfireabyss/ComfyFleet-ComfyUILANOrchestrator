# 多 worker 支持复核 + worker 自动更新 + 连接登记（2026-12-20）

## 一、3 个 worker 时当前代码能不能撑住（复核结论）

| 项 | 现状 | 结论 |
|---|---|---|
| serv 的 worker 清单 | 配置 `workers: [{name,label,url,timeout}]` 是数组（t430 的 `config/nodes.json`），MonitorStore 按 worker 名索引 | ✅ 直接加两项即可 |
| 任务记录表 `tasks` | 主键 `prompt_id`（ComfyUI 生成的 uuid，全局唯一）；另有 `worker`、`instance` 列 | ✅ 多 worker 可共存；`prompt_id` 不冲突 |
| 产物查询 `/api/outputs` | 读 `tasks`，返回带 `machine`(worker) + `instance` | ✅ |
| 失败查询 `/api/failures` | 读 `tasks` 的 error + dismissed=0 | ⚠ 前端失败行只显示 `instance`，两个 worker 同名实例（如都有 5060ti）会分不清 → 应显示 `worker / instance` |
| 产物/重跑/放弃接口 | `/api/machines/:worker/...` 按 worker 寻址；产物代理带 `instance` 参数 | ✅ |
| worker 名冲突 | 配置里没有强制唯一性校验（monitor 直接按 name 建索引） | ⚠ 需要加唯一性校验（加第二台时重名会互相顶掉） |
| `dismissed.json`（worker 本地） | 已不用（放弃标记改存 MySQL `tasks.dismissed`） | ✅ 可删 |
| worker 上报（`--serv`） | 只上报完成的任务记录 | ✅ 多 worker 各自 POST `/api/task-records` |

**结论**：3 个 worker 在「监控 + 任务记录（MySQL）」这条线上基本可用；需要补：
1. `instance` 展示加上 worker 名（失败行、任务行等）避免同名混淆
2. worker 名唯一性校验
3. 控制器：worker 清单/连接状态改为（或补充）worker 主动登记（见下）

## 二、worker 自动更新（设计）

```
serv 存放：worker-releases/
  manifest.json   { "version": "2026.12.20-1", "file": "worker-2026.12.20-1.tar.gz", "sha256": "...", "notes": "" }
  worker-2026.12.20-1.tar.gz   （worker/*.py 打包）

worker 启动（带 --serv + --name 主机标识）：
  1. POST /api/worker/register  {name, host, hostname, ip, version, started_at}
     → serv 记录连接 + 当前版本；返回 { latest_version, update_url, sha256 }
  2. 若 latest_version != 当前版本（且不是刚刚失败过的版本）：
     下载 → 校验 sha256 → 解压到 worker/versions/<ver>/ → 切换 current 指针 → 自重启
  3. 启动后上报 POST /api/worker/update-result {name, from, to, ok, error}
     - ok=true：把该版本记为 last_good
     - ok=false：自动回退到 last_good 版本并重启；serv 记 update_status=failed
  4. 启动时发现上次「更新中」标记未完成（崩溃）→ 直接用 last_good 启动 + 标记失败
  5. 定时心跳 POST /api/worker/heartbeat {name, version, uptime_s} → serv 更新 last_seen

worker 目录约定：
  worker/                     当前代码（或 current 指针）
  worker/versions/<ver>/      历史版本目录（保留 last_good + 当前）
  worker/version.json         {current, last_good}
```

## 三、serv 的 worker 连接登记（MySQL）

新表 `worker_connections`：
```
worker        VARCHAR(64) PK     -- 主机标识（worker name，唯一）
hostname      VARCHAR(128)       -- 主机名（worker 上报）
ip            VARCHAR(64)        -- 来源 IP
version       VARCHAR(32)        -- worker 版本号
started_at    BIGINT             -- 启动时刻
last_seen     BIGINT             -- 最近心跳
online        TINYINT(1)         -- 心跳超时判定
update_status VARCHAR(16)        -- ''/pending/failed/ok
update_error  VARCHAR(400)
```
连接历史表 `worker_connection_events`（worker, event, at, detail）记录上线/下线/版本变化/更新结果。
Web：顶部/监控页显示 worker 连接数量、每台主机信息、版本号；**更新情况只在失败时显示「更新失败」**。

worker 启动连接 serv 时必须带主机标识：`--name 10600`（现有）+ 上报 hostname/IP/version。

## 四、待做清单

1. `tasks`/frontend：失败行显示 worker + instance；worker 名唯一性校验
2. worker 登记 + 心跳（POST /api/worker/register、/heartbeat）+ MySQL `worker_connections` / events 表
3. worker 自动更新（serv 发 release + manifest，worker 启动检查/下载/切换/回退/上报）
4. web：worker 连接数量、主机信息、版本号、只显示「更新失败」
5. 队列（serv MySQL 队列表 + worker 领任务）+ MCP 提交/校验/唤醒 + web 队列页（原建议第 1~4 步）

## 五、自动更新重写（成熟方案，2026-12-20 开干）

参考 GitHub 成熟做法：TUF 签名元数据/防回滚、Squirrel/Velopack 的稳定 stub、
原子目录切换 + 健康检查回退。

落地结构：
```
worker/
  launcher.py                稳定入口（不随版本更新）
  launcher_pubkey.pem        固定公钥（验签发布清单用，改它=重装）
  current.json               {current, previous, good}
  releases/<version>/        每个版本一份（monitor.py / comfy_tracker.py / updater.py …）
```
- serv 用 Ed25519 私钥签 `worker-releases/manifest.json` → `manifest.sig`
  （字段：version / file / sha256 / released_at / expires / notes）
- worker：拉 manifest + sig → 验签（pinned 公钥）→ 校验 expires 未过期、
  version 严格大于当前（防回滚）→ 下载 tar.gz 校 sha256 → 解到
  releases/<version>/ → 原子改 current.json（current=新, previous=旧, good=旧）
  → 退出码 42 让 launcher 重启用新版本
- 健康检查：新版本启动后 90 秒内必须在 current.json 把 good 标成自己
  （register 成功后 mark_good）；否则 launcher 杀掉子进程、current 切回 previous、
  向 serv 报 update-result failed
- serv：`/api/worker/manifest.json`、`/api/worker/manifest.sig`、
  `/api/worker/release/<file>`、register/heartbeat/update-result；worker_connections 表照旧

## 六、已落地（2026-12-20 实测）

- 布局：`worker/launcher.py`（稳定入口，单实例锁 127.0.0.1:9761）、`worker/current.json`、
  `worker/launcher_pubkey.pem`（pinned Ed25519 公钥）、`worker/releases/<ver>/`
- serv：`config/worker-signing-key.json`（Ed25519，不走库）、`scripts/build-worker-release.js`
  （打包 + manifest.json + manifest.sig 签名）、`/api/worker/manifest.json`、
  `/api/worker/manifest.sig`（裸 base64）、`/api/worker/release/<file>`
- 更新流程：register → 拉 manifest+签名 → 验签/防过期/防降级/防重试 failed 版本 →
  下载校 sha256 → 解到 releases/<ver> → 原子写 current.json → 退出 42 → launcher 重启
- 健康检查：新版本 90 秒内没标 good（或 20 秒内崩溃）→ launcher 回退 previous 并上报 failed
- 实测：
  - v3→v4、v4→v5、v5→v7 自动更新成功（DB version、update_status=ok）
  - 坏版本 v6：自动回退 v5 + update_status=failed，随后 v7 恢复
  - 队列快照：POST /api/worker/queue-snapshot 首报 added=1，重报 duplicates=1（去重成功）
  - 连接：GET /api/workers 返回 connections + events（connect/update_ok/update_failed）
- 表：worker_connections（当前连接/版本/更新状态）、worker_connection_events（连接与更新历史）、
  comfy_queue_seen（显卡队列快照，prompt_id 主键去重）
- web：监控页「Worker 连接」卡片（连接数/在线数、主机名·IP、版本、仅失败时显示「更新失败」）
- 注意：git 推送到 GitHub 因本机无凭据失败（已本地提交）
