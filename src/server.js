/**
 * The web UI's back end: a small JSON API plus a server-sent-events stream that
 * pushes log lines and progress to the browser while a run is going.
 */

import crypto from 'node:crypto';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import zlib from 'node:zlib';
import { exec } from 'node:child_process';

import { clientFor, ComfyClient } from './client.js';
import {
  COLLECT_DEFAULTS, ConfigError, baseUrl, emptyFleet, loadFleet, normalizeJob, resolveAssignments, saveFleet,
} from './config.js';
import { DEFAULT_PORTS, scan } from './discover.js';
import { FleetSupervisor } from './fleet.js';
import * as taskStore from './store.js';
import * as fixer from './fixer.js';
import { HangWatcher } from './hang.js';
import { APP_ROOT, FLEET_PATH, JOBS_DIR, PUBLIC_DIR, UI_STATE_PATH, UPLOAD_DIR, WORKFLOW_DIR, INPUT_STORE_DIR } from './paths.js';
fixer.configureFixer(APP_ROOT);
import { pick } from './picker.js';
import { checkMachine, describeMissing, summarize } from './preflight.js';
import { restartMachine } from './restart.js';
import { HistoryStore } from './history.js';
import { ZOMBIE_STALE_AFTER, clearZombies, findZombies, zombieWatcher } from './zombie.js';
import { MonitorStore } from './monitor.js';
import { MetricsStore } from './metrics.js';
import { assetNames, safeName, safePathPart } from './runner.js';
import { Workflow, WorkflowError } from './workflow.js';
import { ProxyError, forward as proxyForward } from './proxy.js';
import { computeEta } from './eta.js';

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.ico': 'image/x-icon',
  '.webmanifest': 'application/manifest+json',
};

const LOG_LIMIT = 3000;

let cachedVersion = null;
function appVersion() {
  if (cachedVersion === null) {
    try {
      cachedVersion = JSON.parse(fs.readFileSync(path.join(APP_ROOT, 'package.json'), 'utf8')).version || '?';
    } catch {
      cachedVersion = '?';
    }
  }
  return cachedVersion;
}

/* ------------------------------------------------------------ run state */

const run = {
  runner: null,
  runId: null,
  busy: false,
  kind: null, // 'run' | 'check'
  log: [],
  manifest: null,
  progress: null,
};

const listeners = new Set();

/**
 * One supervisor for the whole server. It owns the machines and their queues, so work
 * carries on between requests and several machines can be busy with different things.
 */
/** 历史任务存储：JSONL 追加，最多保留 500 条。 */
const history = new HistoryStore(path.join(APP_ROOT, 'history', 'batches.jsonl'));

/**
 * 监控：worker 列表写在配置的 workers 段。
 * 第一阶段只有监控，调度相关的功能后面再接。
 */
const monitorConfig = loadFleet();
const monitor = new MonitorStore({
  machines: (monitorConfig.workers || []).map((w) => ({
    name: w.name,
    label: w.label || w.name,
    url: w.url,
    timeout: w.timeout || 8000,
  })),
  pollInterval: monitorConfig.monitor?.pollInterval || 3000,
});
// API 模式：服务端不主动推数据，客户端按需来取。
monitor.start();

/** 假死预警：每轮 monitor 快照 → 检测高占用/高显存/低功耗持续 → 记 MySQL */
const hangWatcher = new HangWatcher();
// 进度/快照缓存：worker 上传成功时把整帧快照落 MySQL（节流 5 秒）；断链后网页仍能按最后缓存显示显卡进度
const _snapSavedAt = new Map();
monitor.onSnapshot = (name, data) => {
  hangWatcher.onSnapshot(name, data).catch(() => {});
  const now = Date.now();
  if ((_snapSavedAt.get(name) || 0) + 5000 > now) return;
  _snapSavedAt.set(name, now);
  taskStore.saveWorkerSnapshot(name, data).catch(() => {});
};

const fleet = new FleetSupervisor({
  log: (line) => pushLog(line),
  onChange: (snapshot) => broadcast({ type: 'fleet', ...snapshot }),
  // 批次结束时做两件事：把 manifest 推给前端（界面弹完成提示），
  // 以及写进历史文件（重启后还能查到，这是上游缺的）。
  onBatchDone: ({ batchId, manifest }) => {
    broadcast({ type: 'done', manifest });
    try {
      const batch = fleet.batches.get(batchId);
      if (batch) {
        history.append({
          batchId: batch.id,
          workflow: batch.workflowName,
          machines: batch.machines,
          startedAt: batch.startedAt,
          finishedAt: batch.finishedAt,
          total: batch.total,
          done: batch.done,
          failed: batch.failed,
          cancelled: batch.cancelled,
          files: batch.files,
          results: batch.results,
        });
      }
    } catch {
      /* 历史落盘失败不影响调度 */
    }
  },
});
try {
  fleet.configure(loadFleet());
} catch {
  /* a broken config is reported through /api/state instead */
}

/**
 * 指标采集：每 5 分钟抓一次各机器的显存与队列，只在内存里留 7 天。
 * 依赖 fleet.workers（配置加载后才存在），所以放在 configure 之后创建。
 */
const metrics = new MetricsStore({
  machines: () => [...fleet.workers.values()].map((w) => ({ name: w.name, client: w.client })),
  log: (line) => pushLog(line),
});
metrics.start();

function broadcast(event) {
  const payload = `data: ${JSON.stringify(event)}\n\n`;
  for (const res of listeners) {
    try {
      res.write(payload);
    } catch {
      listeners.delete(res);
    }
  }
}

function pushLog(line) {
  const entry = { line: String(line), at: Date.now() };
  run.log.push(entry);
  if (run.log.length > LOG_LIMIT) run.log.splice(0, run.log.length - LOG_LIMIT);
  broadcast({ type: 'log', ...entry });
}

/* -------------------------------------------------------------- helpers */

/** 阶段历史缓存：fingerprint → { at, stats }（60 秒） */
const _etaPhaseCache = new Map();

/** 取 serv 任务档案汇总的阶段历史（不读 worker 本地文件）。 */
async function servPhaseStats(fingerprint) {
  const fp = String(fingerprint || '');
  const now = Date.now();
  const hit = _etaPhaseCache.get(fp);
  if (hit && now - hit.at < 60000) return hit.stats;
  let stats = {};
  try {
    stats = await taskStore.recentPhaseStats(fp, 200);
  } catch {
    stats = hit ? hit.stats : {};
  }
  _etaPhaseCache.set(fp, { at: now, stats });
  return stats;
}

/**
 * 用 serv 自己的记录富化一台机器快照（写回 data）：
 *   - 已运行时长 = 队列任务 claimed_at（与看板「已运行」同口径，worker 重启不会重置）
 *   - ETA 的阶段历史 = serv tasks 表档案汇总（不再用 worker 本地 tasks 文件）
 *   - ETA 的已运行时长也用 claimed_at（不用 worker 本地的 task_start）
 */
async function enrichMachineWithServEta(data) {
  if (!data) return data;
  let running = [];
  try { running = await taskStore.queueRunningTasksByWorker(data.name || ''); } catch { running = []; }
  const byPrompt = new Map();
  for (const t of running || []) {
    if (t.comfy_prompt_id) byPrompt.set(String(t.comfy_prompt_id), t);
  }
  const now = Date.now();
  for (const c of data.comfy || []) {
    const cur = c && c.current;
    const pid = cur?.prompt_id ? String(cur.prompt_id) : '';
    const t = pid ? byPrompt.get(pid) : null;
    if (cur) {
      if (t) {
        cur.task_elapsed_s = Math.max(0, Math.round((now - (Number(t.claimed_at) || 0)) / 1000));
        cur.task_title = t.title || '';
        cur.task_no = Number(t.task_no) || 0;
        cur.task_uid = t.task_uid || '';
      } else {
        // 队列里没有匹配的 prompt（直提 ComfyUI、绕过队列）
        const wn = (c.eta_raw && c.eta_raw.workflow_name) ? String(c.eta_raw.workflow_name) : '';
        cur.task_title = wn ? `未走队列 · ${wn}` : '未走队列';
      }
    }
    // 进度停滞（疑似显存换页假死）：不再按假进度算 ETA，
    // 否则界面会显示「预计完成 18:11」而任务其实一小时没动。
    if (cur && cur.progress_stalled) { c.eta = null; continue; }
    const raw = c && c.eta_raw;
    if (!raw) continue;
    try {
      const stats = await servPhaseStats(raw.fingerprint || '');
      const opts = { phaseStats: stats };
      if (t && Number(t.claimed_at) > 0) {
        opts.elapsedS = Math.max(0, Math.round((now - Number(t.claimed_at)) / 1000));
      }
      const eta = computeEta(raw, now, opts);
      if (eta) {
        c.eta = eta;
        if (cur && t) cur.task_elapsed_s = eta.task_elapsed_s;
      }
    } catch { /* 保留原有 eta */ }
  }
  return data;
}

/** 大卡（4070/5060ti）是否在线（派发 ETA 比较用；离线的大卡不作为候选）。 */
function _bigGpuOnlineMap() {
  const out = {};
  const BIG = ['4070', '5060ti'];
  for (const m of monitor.machines || []) {
    const d = monitor.latest?.get?.(m.name);
    const workerOnline = monitor.online.get(m.name) !== false;
    for (const c of (d && d.comfy) || []) {
      const nm = String((c && c.name) || '');
      if (!BIG.includes(nm)) continue;
      out[nm] = workerOnline && c.online !== false;
    }
  }
  return out;
}

/** 大卡是否被外部渲染进程（Blender）占用：{4070: bool, 5060ti: bool}。 */
function _bigGpuBusyMap() {
  const out = {};
  const BIG = ['4070', '5060ti'];
  for (const m of monitor.machines || []) {
    const d = monitor.latest?.get?.(m.name);
    for (const c of (d && d.comfy) || []) {
      const nm = String((c && c.name) || '');
      if (!BIG.includes(nm)) continue;
      out[nm] = !!c.gpu_busy;
    }
  }
  return out;
}

/** 4060 空闲/在线时，大卡不接它的短任务；4060 忙或离线时才允许溢出。 */
function _allowOverflow4060(instNow) {
  if (!instNow || instNow === '4060') return 0;
  let f4060 = null;
  for (const m of monitor.machines) {
    const d = monitor.latest.get(m.name);
    for (const c of (d && d.comfy) || []) {
      if (c && c.name === '4060') f4060 = { m, c };
    }
  }
  const online4060 = !!(f4060 && f4060.c.online !== false && monitor.online.get(f4060.m.name) !== false);
  const busy4060 = !!(f4060 && (f4060.c.current
    || (f4060.c.queue_running || []).length || (f4060.c.queue_pending || []).length));
  return (!online4060 || busy4060) ? 1 : 0;
}

/** 大卡（4070 / 5060ti）里是否还有空闲的。
 *
 * 派卡规矩：低分辨率视频（宽<=832 且 高<=480）在 4070/5060ti 都占用时才可以落到 4060；
 * 只要还有一张大卡闲着，就让大卡先领，4060 本轮不碰视频任务（图片/TTS/ASR 不受影响）。
 */
function _hasIdleBigGpu() {
  const BIG = ['4070', '5060ti'];
  for (const m of monitor.machines || []) {
    const d = monitor.latest?.get?.(m.name);
    for (const c of (d && d.comfy) || []) {
      if (!c || !BIG.includes(String(c.name || ''))) continue;
      if (c.online === false) continue;                     // 离线的大卡不算空闲
      if (c.gpu_busy) continue;                            // 显卡被 Blender 等外部渲染占着 → 不算空闲
      const busy = (c.queue_running?.length || 0) + (c.queue_pending?.length || 0) > 0;
      if (!busy) return true;                               // 有一张大卡空闲
    }
  }
  return false;
}

/** 队列任务的对外编号：统一使用三位编号 task_no（如 #095），不暴露数据库自增 id。 */
function taskNoLabel(t) {
  const n = Number(t && t.task_no);
  return n ? '#' + String(n).padStart(3, '0') : '';
}

/** 新产物目录：tasks/<三位队列编号>-<task_uid>（不暴露数据库 id；task_no 循环也不冲突）。 */
function artifactDirName(t) {
  const no = String(Number(t && t.task_no) || 0).padStart(3, '0');
  const uid = String((t && t.task_uid) || '').replace(/[^\w.\-]/g, '');
  return no + (uid ? '-' + uid : '');
}

function sendJson(res, status, body) {
  const text = JSON.stringify(body);
  // 队列列表等服务端 JSON 可能很大（几百 KB~MB）：浏览器声明支持 gzip 时压缩后再发。
  // 实测 /api/queue-tasks?limit=200 原文 7.4MB → gzip 后约 0.97MB；配合列表瘦身降到几十 KB。
  const head = { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' };
  if (text.length > 1024 && /\bgzip\b/i.test(String((res.req && res.req.headers && res.req.headers['accept-encoding']) || ''))) {
    const gz = zlib.gzipSync(Buffer.from(text, 'utf8'), { level: 6 });
    head['Content-Encoding'] = 'gzip';
    head['Vary'] = 'Accept-Encoding';
    res.writeHead(status, head);
    res.end(gz);
    return;
  }
  res.writeHead(status, head);
  res.end(text);
}

const ARTIFACT_ROOT = path.join(APP_ROOT, 'artifacts');
// 参考素材（参考图/参考视频/参考音频）集中存放目录：上传只落 serv，worker 领任务时再拉取到本机 input 目录
// INPUT_STORE_DIR 从 paths.js 统一导出（store.js 的自动补登记也要用同一个目录）
// 允许作为 ComfyUI 参考素材的扩展名
const INPUT_EXTS = new Set(['.png', '.jpg', '.jpeg', '.webp', '.bmp', '.gif',
  '.mp4', '.mov', '.m4v', '.webm', '.mkv', '.avi', '.mp3', '.wav', '.flac', '.m4a', '.aac', '.ogg']);

function _inputStoreFileMd5(file) {
  return new Promise((resolve, reject) => {
    const h = crypto.createHash('md5');
    const rs = fs.createReadStream(file);
    rs.on('data', (c) => h.update(c));
    rs.on('error', reject);
    rs.on('end', () => resolve(h.digest('hex')));
  });
}

// ── API Token 鉴权（防任意对话/进程直接 curl serv 取消/操作他人任务）──
/**
 * MCP 提交签名：HMAC-SHA256(共享密钥, 请求体)。
 *
 * 目的：只允许 job-mcp 提交队列任务 —— agent 直接 curl/urllib 打 serv 的
 * /api/queue-tasks 会被拒（那类提交绕过了 MCP 的预检与规约，
 * 实测 2026-12-23 有一批工作流因为格式错、附件没登记而白白失败 8 次）。
 *
 * 共享密钥来自 CF_MCP_SIGN_KEY 环境变量或 config/mcp-sign-key 文件；
 * 未配置时本机制不启用（保持兼容），配置后强制校验。
 */
function mcpSignKey() {
  const env = String(process.env.CF_MCP_SIGN_KEY || '').trim();
  if (env) return env;
  try {
    const f = path.join(APP_ROOT, 'config', 'mcp-sign-key');
    if (fs.existsSync(f)) return fs.readFileSync(f, 'utf8').trim();
  } catch { /* 忽略 */ }
  return '';
}

/** 校验 MCP 提交签名；返回 true 表示放行。 */
function mcpSignOk(req, rawBody) {
  const key = mcpSignKey();
  if (!key) return true;                       // 未配置 → 不启用
  const sig = String(req.headers['x-cf-mcp-sign'] || '').trim();
  if (!sig) return false;
  try {
    const want = crypto.createHmac('sha256', key).update(String(rawBody || ''), 'utf8').digest('hex');
    const a = Buffer.from(want, 'utf8');
    const b = Buffer.from(sig.toLowerCase(), 'utf8');
    if (a.length !== b.length) return false;
    return crypto.timingSafeEqual(a, b);
  } catch { return false; }
}

function getApiToken() {
  if (process.env.CF_DISABLE_AUTH === '1') return '';   // 仅测试/本地调试用
  if (process.env.CF_API_TOKEN) return String(process.env.CF_API_TOKEN).trim();
  try {
    const f = path.join(APP_ROOT, '.cf-token');
    if (fs.existsSync(f)) return fs.readFileSync(f, 'utf8').trim();
  } catch { /* ignore */ }
  try {
    const f = path.join(process.env.HOME || '/home/fireabyss', '.cf-token');
    if (fs.existsSync(f)) return fs.readFileSync(f, 'utf8').trim();
  } catch { /* ignore */ }
  return '';
}
function tokenAuthorized(req, url, token) {
  if (!token) return true;
  const h = req.headers || {};
  if (String(h['x-cf-token'] || '') === token) return true;
  if (String(h.authorization || '') === `Bearer ${token}`) return true;
  const c = String(h.cookie || '');
  if (new RegExp(`(?:^|;\\s*)cf_token=${token.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(?:;|$)`).test(c)) return true;
  if (url && url.searchParams.get('token') === token) return true;
  return false;
}


/** 任务状态变更通知：serv → MCP（/notify）→ 源对话（追加一条消息唤醒对话）。fire & forget。 */
function notifyMcpConversation(kind, conversationId, text, taskId = 0) {
  if (!conversationId) return;
  // task 工具已并入 job-mcp（dev:8799），job 与 task 通知都走同一个 MCP 服务
  const base = process.env.CF_JOB_MCP_URL || 'http://192.168.188.108:8799';
  const url = String(base).replace(/\/fix$/, '').replace(/\/$/, '') + '/notify';
  fetch(url, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ conversation_id: conversationId, text: String(text || ''),
      kind, task_id: Number(taskId) || 0 }),
    signal: AbortSignal.timeout(130000),
  }).then((r) => r.json().catch(() => ({})))
    .then((j) => {
      if (j.ok) console.log(`[notify] ${kind} ${conversationId} 通知成功`);
      else console.log(`[notify] ${kind} ${conversationId} 通知未成功: ${JSON.stringify(j).slice(0, 160)}`);
      if (Number(taskId) > 0) {
        // 回写 wake_status/wake_detail，让失败唤醒可追溯（此前 fire-and-forget 无回执）
        taskStore.setQueueWake(Number(taskId), { ok: !!j.ok, detail: j.message || j.error || '' })
          .catch(() => {});
      }
    })
    .catch((e) => {
      console.log(`[notify] ${kind} ${conversationId} 通知异常: ${String(e).slice(0, 160)}`);
      if (Number(taskId) > 0) taskStore.setQueueWake(Number(taskId), { ok: false, detail: String(e).slice(0, 500) }).catch(() => {});
    });
}

/** 产物已生成/校验通过 → 推送 MCP，由 MCP 自动下载到自己的产物缓存目录并通知对话取回。 */
function notifyMcpProductReady(task) {
  if (!task) return;
  const base = process.env.CF_JOB_MCP_URL || 'http://192.168.188.108:8799';
  const url = String(base).replace(/\/fix$/, '').replace(/\/$/, '') + '/product-ready';
  const payload = {
    task_id: Number(task.id), task_no: Number(task.task_no) || 0, task_uid: task.task_uid || '',
    title: task.title || '', instance: task.instance || '', worker: task.worker || '',
    conversation_id: task.conversation_id || '', artifacts: task.artifacts || [],
  };
  fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload), signal: AbortSignal.timeout(30000) })
    .then((r) => r.json().catch(() => ({})))
    .then((j) => { if (!j.ok) console.log(`[product-ready] ${taskNoLabel(task)} MCP 未接受: ${JSON.stringify(j).slice(0, 160)}`); })
    .catch((err) => console.log(`[product-ready] ${taskNoLabel(task)} 推送 MCP 失败: ${String(err).slice(0, 160)}`));
}

/** /object_info 变动 → 推送 job-mcp（MCP 落盘到本地，agent 通过 get_object_info 获取最新版）。 */
/**
 * 让 worker 对已知故障做确定性修复（不经过 LLM）。
 * 找不到 worker / worker 不支持 / 修不了 → 返回 null（调用方退回 LLM 兜底）。
 */
async function callWorkerDeterministicFix(worker, instance, errorText) {
  // worker 的地址从 worker_connections 表取（worker 上报时登记的 IP）；
  // monitor.machines 里只有示例配置，不能拿来定位真实 worker。
  let host = null;
  try {
    host = await taskStore.getWorkerHost(worker);
  } catch { /* 忽略 */ }
  const ip = String(host?.ip || '').trim();
  if (!ip) return null;
  const port = 9760;   // worker 的固定 HTTP 端口
  try {
    const resp = await fetch(`http://${ip}:${port}/deterministic-fix`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ instance, error: errorText }),
      signal: AbortSignal.timeout(180_000),   // pip 装模型可能要几分钟
    });
    if (!resp.ok) return null;
    return await resp.json();
  } catch {
    return null;
  }
}

function notifyMcpObjectInfo(rec) {
  if (!rec || !rec.object_info) return;
  const base = process.env.CF_JOB_MCP_URL || 'http://192.168.188.108:8799';
  const url = String(base).replace(/\/fix$/, '').replace(/\/$/, '') + '/object-info';
  fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(rec), signal: AbortSignal.timeout(90000) })
    .then((r) => r.json().catch(() => ({})))
    .then((j) => { if (!j.ok) console.log(`[object-info] ${rec.worker}/${rec.instance} MCP 未接受: ${JSON.stringify(j).slice(0, 160)}`); })
    .catch((err) => console.log(`[object-info] ${rec.worker}/${rec.instance} 推送 MCP 失败: ${String(err).slice(0, 160)}`));
}

function _fbDiff(a, b) {
  a = Number(a) || 0; b = Number(b) || 0;
  if (!a || !b || b < a) return null;
  return Math.round((b - a) / 10) / 100;
}

/** 任务执行反馈：队列时间线/耗时 + worker 落盘 record 的阶段/步耗/GPU 摘要（不返回巨型 graph/host_samples）。 */
async function buildQueueTaskFeedback(task) {
  const t = task || {};
  const timings = {
    queue_wait_s: _fbDiff(t.created_at, t.claimed_at),
    run_s: _fbDiff(t.claimed_at, t.produced_at),
    verify_s: _fbDiff(t.produced_at, t.verified_at),
    total_s: _fbDiff(t.created_at, t.finished_at || t.verified_at || t.produced_at || t.cancelled_at || t.updated_at),
  };
  let recRow = null;
  if (t.comfy_prompt_id) {
    try { recRow = await taskStore.getTaskRecordByPromptId(t.comfy_prompt_id); } catch { recRow = null; }
  }
  const rec = recRow && recRow.record && typeof recRow.record === 'object' ? recRow.record : null;
  let feedback = null;
  if (rec) {
    const meta = rec.workflow_meta && typeof rec.workflow_meta === 'object' ? rec.workflow_meta : {};
    feedback = {
      record_found: true,
      prompt_id: rec.prompt_id || t.comfy_prompt_id || '',
      instance: rec.instance || '',
      started_at: Number(rec.started_at) || 0,
      submitted_at: Number(rec.submitted_at) || 0,
      completed_at: Number(rec.completed_at) || 0,
      finished_at: Number(rec.finished_at) || 0,
      duration_s: Number(rec.duration_s) || 0,
      total_nodes: Number(rec.total_nodes) || 0,
      nodes_done: Number(rec.nodes_done) || 0,
      workflow_meta: { models: meta.models || [], samplers: meta.samplers || [], steps: meta.steps || [], size: meta.size || [] },
      phase_durations: rec.phase_durations || {},
      avg_step_seconds: rec.avg_step_seconds ?? null,
      step_durations: Array.isArray(rec.step_durations) ? rec.step_durations : [],
      step_times: Array.isArray(rec.step_times) ? rec.step_times : [],
      phases: rec.phases || {},
      timeline: Array.isArray(rec.timeline) ? rec.timeline : [],
      gpu: rec.gpu || null,
      per_step_detail_available: (Array.isArray(rec.step_durations) && rec.step_durations.length > 0) || (Array.isArray(rec.step_times) && rec.step_times.length > 0),
      host_samples_count: Array.isArray(rec.host_samples) ? rec.host_samples.length : 0,
      has_comfy_history: !!rec.comfy_history,
    };
  } else if (recRow) {
    feedback = { record_found: false, note: '有 tasks 记录但 record 为空或无法解析', status: recRow.status || '', duration_s: recRow.duration_s || 0 };
  } else {
    feedback = { record_found: false, note: t.comfy_prompt_id ? 'tasks 表暂无该 prompt 的执行记录（可能刚开始/未上报）' : '任务还未提交到 ComfyUI（无 prompt_id）' };
  }
  return {
    ok: true,
    task: {
      task_no: Number(t.task_no) || 0, number: t.number || '', task_uid: t.task_uid || '', title: t.title || '',
      status: t.status || '', task_kind: t.task_kind || '', source: t.source || '',
      worker: t.worker || '', instance: t.instance || '', target_worker: t.target_worker || '', target_instance: t.target_instance || '',
      attempts: Number(t.attempts) || 0, max_attempts: Number(t.max_attempts) || 0, comfy_prompt_id: t.comfy_prompt_id || '',
      message: t.message || '', error: t.error || '',
      conversation_id: t.conversation_id || '', conversation_title: t.conversation_title || '',
      created_at: Number(t.created_at) || 0, claimed_at: Number(t.claimed_at) || 0, produced_at: Number(t.produced_at) || 0,
      verified_at: Number(t.verified_at) || 0, finished_at: Number(t.finished_at) || 0,
      cancelled_at: Number(t.cancelled_at) || 0, updated_at: Number(t.updated_at) || 0,
      artifacts: Array.isArray(t.artifacts) ? t.artifacts : [],
    },
    timings,
    feedback,
    wake: { wake_status: t.wake_status || '', wake_detail: t.wake_detail || '', woken_at: Number(t.woken_at) || 0 },
  };
}

/** 读取原始请求体（字节），用于 HMAC 签名校验。 */
async function readRaw(req, limit = 64 * 1024 * 1024) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > limit) throw new Error('request body too large');
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

async function readBody(req, limit = 32 * 1024 * 1024) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > limit) throw new Error('request body too large');
    chunks.push(chunk);
  }
  if (!chunks.length) return {};
  try {
    return JSON.parse(Buffer.concat(chunks).toString('utf8'));
  } catch {
    throw new Error('request body is not valid JSON');
  }
}

const ARTIFACT_CTYPES = { '.mp4': 'video/mp4', '.webm': 'video/webm', '.png': 'image/png', '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.gif': 'image/gif', '.wav': 'audio/wav', '.mp3': 'audio/mpeg',
  // 文本类产物（ASR 转写、字幕、日志）：给正确的 MIME，浏览器才会当文本读而不是下载
  '.txt': 'text/plain; charset=utf-8', '.md': 'text/plain; charset=utf-8', '.log': 'text/plain; charset=utf-8',
  '.csv': 'text/plain; charset=utf-8', '.tsv': 'text/plain; charset=utf-8', '.srt': 'text/plain; charset=utf-8',
  '.vtt': 'text/plain; charset=utf-8', '.json': 'application/json; charset=utf-8' };

/** 流式返回产物文件，支持 HTTP Range（<video> 预览/拖动进度条必须）—— 不再整文件 readFileSync 进内存。 */
function serveArtifactFile(req, res, file) {
  let stat;
  try { stat = fs.statSync(file); } catch { return false; }
  if (!stat.isFile()) return false;
  const ctype = ARTIFACT_CTYPES[path.extname(file).toLowerCase()] || 'application/octet-stream';
  // 产物按内容寻址（路径里带任务号/文件名），同路径内容不会变 → 允许浏览器强缓存，
  // 这样切换页面/刷新时不必重下缩略图和媒体（原来 Cache-Control: no-store → 每轮刷新全部重下）。
  const etag = `"${stat.size.toString(16)}-${Math.round(stat.mtimeMs).toString(16)}"`;
  const cacheHead = { 'ETag': etag, 'Cache-Control': 'public, max-age=604800, stale-while-revalidate=86400' };
  if (req.headers['if-none-match'] === etag) {
    res.writeHead(304, { ...cacheHead, 'Content-Type': ctype });
    res.end();
    return true;
  }
  const range = req.headers.range ? String(req.headers.range).trim() : '';
  const m = /^bytes=(\d*)-(\d*)$/.exec(range);
  if (m) {
    let start = m[1] === '' ? null : parseInt(m[1], 10);
    let end = m[2] === '' ? null : parseInt(m[2], 10);
    if (start === null && end !== null) { start = Math.max(0, stat.size - end); end = stat.size - 1; }
    if (start === null) start = 0;
    if (end === null || end >= stat.size) end = stat.size - 1;
    if (start > end || start >= stat.size) {
      res.writeHead(416, { 'Content-Range': `bytes */${stat.size}` });
      res.end();
      return true;
    }
    res.writeHead(206, {
      'Content-Type': ctype, 'Content-Length': end - start + 1,
      'Content-Range': `bytes ${start}-${end}/${stat.size}`,
      'Accept-Ranges': 'bytes', ...cacheHead,
    });
    if (req.method === 'HEAD') { res.end(); return true; }
    fs.createReadStream(file, { start, end }).pipe(res);
    return true;
  }
  res.writeHead(200, {
    'Content-Type': ctype, 'Content-Length': stat.size,
    'Accept-Ranges': 'bytes', ...cacheHead,
  });
  if (req.method === 'HEAD') { res.end(); return true; }
  fs.createReadStream(file).pipe(res);
  return true;
}

async function readRawBody(req, limit = 512 * 1024 * 1024) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > limit) throw new Error('request body too large');
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

function readUiState() {
  try {
    return JSON.parse(fs.readFileSync(UI_STATE_PATH, 'utf8'));
  } catch {
    return {};
  }
}

function writeUiState(state) {
  fs.mkdirSync(path.dirname(UI_STATE_PATH), { recursive: true });
  fs.writeFileSync(UI_STATE_PATH, `${JSON.stringify(state, null, 2)}\n`, 'utf8');
}

function clientsFor(config, names) {
  const wanted = names?.length ? new Set(names) : null;
  return config.machines
    .filter((m) => m.enabled && (!wanted || wanted.has(m.name)))
    .map((m) => clientFor(m, { timeout: config.fleet.requestTimeout }));
}

/**
 * Build everything a run or a check needs from what the browser sent.
 * Throws ConfigError / WorkflowError with a message meant for a human.
 */
function prepare(payload) {
  const config = loadFleet();
  const collect = {
    ...COLLECT_DEFAULTS,
    ...config.collect,
    ...(payload.collect || {}),
  };

  const job = normalizeJob(
    {
      name: payload.name || 'job',
      workflows: payload.workflows,
      // still accepted so older saved jobs and scripts keep working
      workflow: payload.workflow,
      assets: payload.assets,
      overrides: payload.overrides,
      assignments: payload.assignments || {},
      mode: payload.mode || 'shard',
      count: payload.count || 1,
      seed: payload.seed ?? 'random',
      collectDestination: collect.destination,
    },
    { baseDir: WORKFLOW_DIR },
  );

  // Load each graph once and apply its own overrides, so a bad override is reported
  // before anything is queued anywhere.
  const applied = [];
  for (const spec of job.workflows) {
    spec.graph = Workflow.load(spec.path);
    for (const line of spec.graph.applyOverrides(spec.overrides)) {
      applied.push(`[${spec.name}] ${line}`);
    }
  }

  const clients = clientsFor(config, payload.machines);
  if (!clients.length) throw new ConfigError('No machines are selected. Add one on the Machines tab and switch it on.');

  // A single workflow with nothing assigned runs everywhere - that is the obvious intent
  // and keeps the simple case simple.
  if (!Object.keys(job.assignments).length) {
    if (job.workflows.length > 1) {
      throw new ConfigError('Assign a workflow to each machine on the Machines tab before running.');
    }
    for (const client of clients) job.assignments[client.name] = job.workflows[0].id;
  }

  const { unassigned } = resolveAssignments(job, clients.map((c) => c.name));
  const usable = clients.filter((c) => job.assignments[c.name]);
  if (!usable.length) {
    throw new ConfigError('No machine has a workflow assigned. Pick one for each machine on the Machines tab.');
  }

  return { config: { ...config, collect }, job, clients: usable, applied, unassigned };
}

/* ------------------------------------------------------------- actions */

/** Check every machine against the workflow it is actually going to run. */
function checkAssigned(job, clients) {
  return Promise.all(
    clients.map(async (client) => {
      const spec = job.workflows.find((w) => w.id === job.assignments[client.name]);
      const report = await checkMachine(client, spec.graph, assetNames(spec));
      return { ...report, workflow: spec.name };
    }),
  );
}

async function startCheck(payload) {
  const { job, clients } = prepare(payload);
  run.busy = true;
  run.kind = 'check';
  broadcast({ type: 'busy', busy: true, kind: 'check' });
  pushLog('');
  pushLog(`checking ${clients.length} machine(s) against the workflow each one will run ...`);

  try {
    const reports = await checkAssigned(job, clients);
    for (const report of [...reports].sort((a, b) => a.machine.localeCompare(b.machine))) {
      if (!report.reachable) {
        pushLog(`  ! ${report.machine}: ${report.error}`);
        continue;
      }
      if (report.ok) {
        pushLog(`  + ${report.machine}: ready for '${report.workflow}' (ComfyUI ${report.comfyuiVersion}, ${report.gpu})`);
        continue;
      }
      pushLog(`  ! ${report.machine}: not ready for '${report.workflow}'`);
      for (const cls of report.missingClasses) pushLog(`      missing custom node: ${cls}`);
      for (const missing of report.missingValues) pushLog(`      ${describeMissingLine(missing)}`);
    }
    const { ready, blocked } = summarize(reports);
    pushLog(`${ready.length} ready, ${blocked.length} not ready`);
    broadcast({ type: 'check', reports });
    return reports;
  } finally {
    run.busy = false;
    run.kind = null;
    broadcast({ type: 'busy', busy: false });
  }
}

/** Advice that matches what actually went wrong, rather than one catch-all sentence. */
function hintsFor(reports) {
  const missing = reports.flatMap((r) => r.missingValues);
  const hints = [];
  if (missing.some((m) => m.kind === 'input')) {
    hints.push("add the input files listed above under Input files, or put them in that machine's ComfyUI\\input folder");
  }
  if (missing.some((m) => m.kind === 'model')) {
    hints.push('copy the missing models to the same relative path under ComfyUI\\models on that machine');
  }
  if (missing.some((m) => m.kind === 'setting')) {
    hints.push('that machine\'s ComfyUI is missing an option this workflow uses - it is usually an older or newer build, or a custom node version difference');
  }
  if (reports.some((r) => r.missingClasses.length)) {
    hints.push('install the missing custom nodes with ComfyUI Manager and restart ComfyUI on that machine');
  }
  hints.push('to run anyway, switch off "Check machines before running" on the Output tab');
  return hints;
}

const describeMissingLine = describeMissing;

/**
 * Register the workflows the browser sent and queue work on the chosen machines.
 * Returns immediately: the supervisor keeps running in the background, and other
 * machines carry on with whatever they were already doing.
 */
async function startWork(payload) {
  const { config, job, clients, applied } = prepare(payload);

  if (config.collect.enabled) {
    try {
      fs.mkdirSync(config.collect.destination, { recursive: true });
    } catch (err) {
      throw new ConfigError(
        `Cannot write to the output location ${config.collect.destination}: ${err.message}. ` +
          'Pick a different folder on the Output tab.',
      );
    }
  }

  fleet.configure(config);
  for (const spec of job.workflows) fleet.setWorkflow(spec);
  for (const line of applied) pushLog(`override: ${line}`);

  if (payload.preflight !== false) {
    const reports = await checkAssigned(job, clients);
    const { ready } = summarize(reports);
    for (const report of reports) {
      if (report.ok) continue;
      pushLog(`  ! skipping ${report.machine} ('${report.workflow}'):`);
      if (report.error) pushLog(`      ${report.error}`);
      for (const cls of report.missingClasses) pushLog(`      custom node not installed: ${cls}`);
      for (const missing of report.missingValues) pushLog(`      ${describeMissing(missing)}`);
    }
    if (!ready.length) {
      pushLog('nothing started - no machine passed the check');
      for (const hint of hintsFor(reports)) pushLog(`hint: ${hint}`);
      throw new ConfigError('No machine passed the check. See the log for what is missing.');
    }
    clients.splice(0, clients.length, ...clients.filter((c) => ready.includes(c.name)));
  }

  // One batch per workflow, carrying each machine's own generation count.
  const batches = [];
  const byWorkflow = new Map();
  for (const client of clients) {
    const id = job.assignments[client.name];
    if (!id) continue;
    if (!byWorkflow.has(id)) byWorkflow.set(id, []);
    byWorkflow.get(id).push(client.name);
  }
  for (const [workflowId, machines] of byWorkflow) {
    // machines can each ask for a different number of generations
    const groups = new Map();
    for (const machine of machines) {
      const count = Math.max(1, Number(payload.counts?.[machine]) || job.count);
      if (!groups.has(count)) groups.set(count, []);
      groups.get(count).push(machine);
    }
    for (const [count, group] of groups) {
      batches.push(fleet.enqueue({ workflowId, machines: group, count, seed: job.seed }));
    }
  }
  return { batches: batches.map((b) => ({ id: b.id, total: b.total, machines: b.machines })) };
}

/* ---------------------------------------------------------------- routes */

function workerReleaseManifest() {
  try {
    const raw = JSON.parse(fs.readFileSync(path.join(APP_ROOT, 'worker-releases', 'manifest.json'), 'utf8'));
    return raw && typeof raw === 'object' ? raw : null;
  } catch { return null; }
}

/** 发布签名密钥（Ed25519）：首次自动生成到 config/worker-signing-key.json（不入库）。 */
function workerSigningKey() {
  const file = path.join(APP_ROOT, 'config', 'worker-signing-key.json');
  try {
    const key = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (key?.private_key_pem) return key;
  } catch { /* 生成新的 */ }
  try {
    const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519');
    const out = {
      private_key_pem: privateKey.export({ type: 'pkcs8', format: 'pem' }),
      public_key_pem: publicKey.export({ type: 'spki', format: 'pem' }),
    };
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, JSON.stringify(out, null, 2));
    return out;
  } catch (err) {
    console.error('生成 worker 签名密钥失败:', err.message);
    return null;
  }
}

function signWorkerManifest(manifestBytes) {
  const key = workerSigningKey();
  if (!key) return null;
  const privateKey = crypto.createPrivateKey(key.private_key_pem);
  return crypto.sign(null, Buffer.from(manifestBytes), privateKey).toString('base64');
}

async function handleApi(req, res, url) {
  const route = url.pathname;

  // ── worker 自动更新与连接登记（2026-12-20）──
  // worker 启动时 POST /api/worker/register（带主机标识 name + 版本），
  // serv 回最新版本信息；worker 自己下载 /api/worker/release/<file> 校验 sha256 后切换。
  // MCP 修复服务登记 / 心跳 / 更新结果 / 列表（web 管理页显示已连接 MCP 数量与信息）
  if (route === '/api/mcp/register' && req.method === 'POST') {
    const b = await readBody(req);
    let ip = String(b?.ip || '');
    const remote = String(req.socket?.remoteAddress || '').replace(/^::ffff:/, '');
    if (remote && remote !== '127.0.0.1' && remote !== '::1') ip = remote;
    try { await taskStore.mcpRegister({ ...(b || {}), ip }); } catch { /* 忽略 */ }
    return sendJson(res, 200, { ok: true });
  }
  if (route === '/api/mcp/heartbeat' && req.method === 'POST') {
    const b = await readBody(req);
    try { await taskStore.mcpHeartbeat(String(b?.name || ''), b?.version); } catch { /* 忽略 */ }
    return sendJson(res, 200, { ok: true });
  }
  if (route === '/api/mcp/update-result' && req.method === 'POST') {
    const b = await readBody(req);
    try { await taskStore.mcpUpdateResult(b || {}); } catch { /* 忽略 */ }
    return sendJson(res, 200, { ok: true });
  }
  if (route === '/api/mcps' && req.method === 'GET') {
    try { return sendJson(res, 200, { services: await taskStore.queryMcps() }); }
    catch (err) { return sendJson(res, 500, { error: `MCP 列表读取失败：${String(err)}` }); }
  }

  // ── MCP 修复服务的发布链路（与 worker 同样的签名清单 + 发布包；本机 dev 上的 MCP 服务自动更新）──
  if (route === '/api/mcp/manifest.json' && req.method === 'GET') {
    try {
      const data = fs.readFileSync(path.join(APP_ROOT, 'mcp-releases', 'manifest.json'));
      res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8', 'Content-Length': data.length, 'Cache-Control': 'no-store' });
      return res.end(data);
    } catch { return sendJson(res, 404, { error: '没有 MCP 发布清单' }); }
  }
  if (route === '/api/mcp/manifest.sig' && req.method === 'GET') {
    try {
      const data = fs.readFileSync(path.join(APP_ROOT, 'mcp-releases', 'manifest.json'));
      const sig = signWorkerManifest(data);
      if (!sig) return sendJson(res, 500, { error: '没有签名密钥' });
      res.writeHead(200, { 'Content-Type': 'text/plain; charset=utf-8', 'Content-Length': Buffer.byteLength(sig), 'Cache-Control': 'no-store' });
      return res.end(sig);
    } catch { return sendJson(res, 404, { error: '没有 MCP 发布清单' }); }
  }
  if (route.startsWith('/api/mcp/release/') && req.method === 'GET') {
    const file = decodeURIComponent(route.slice('/api/mcp/release/'.length));
    if (!/^[\w.\-]+$/.test(file)) return sendJson(res, 400, { error: '非法文件名' });
    try {
      const data = fs.readFileSync(path.join(APP_ROOT, 'mcp-releases', file));
      res.writeHead(200, { 'Content-Type': 'application/gzip', 'Content-Length': data.length, 'Cache-Control': 'no-store' });
      return res.end(data);
    } catch { return sendJson(res, 404, { error: '没有这个 MCP 发布文件' }); }
  }

  if (route === '/api/worker/register' && req.method === 'POST') {
    const body = await readBody(req);
    const name = String(body?.name || '').trim();
    if (!name) return sendJson(res, 400, { error: '缺少 name（主机标识）' });
    // IP 以连接来源为准（worker 连 serv 用的网卡地址，如 192.168.188.7）；
    // body.ip 仅作本机回环/代理场景的回退
    let ip = String(body?.ip || '');
    const remote = String(req.socket?.remoteAddress || '').replace(/^::ffff:/, '');
    if (remote && remote !== '127.0.0.1' && remote !== '::1') ip = remote;
    try { await taskStore.workerRegister({ ...(body || {}), ip }); } catch { /* 库暂不可用也不挡登记 */ }
    const manifest = workerReleaseManifest();
    const current = String(body?.version || '');
    const out = { ok: true, version: manifest?.version || '' };
    if (manifest && manifest.version && manifest.version !== current) {
      out.update = true;
      out.version = manifest.version;
      out.url = '/api/worker/release/' + encodeURIComponent(manifest.file || '');
      out.sha256 = manifest.sha256 || '';
    }
    return sendJson(res, 200, out);
  }
  if (route === '/api/worker/heartbeat' && req.method === 'POST') {
    const body = await readBody(req);
    try { await taskStore.workerHeartbeat(String(body?.name || '')); } catch { /* 忽略 */ }
    return sendJson(res, 200, { ok: true });
  }
  /* ---------- 受控出网代理（worker 经 serv 访问 GitHub / HuggingFace） ---------- */
  if (route === '/api/proxy' && req.method === 'POST') {
    const body = await readBody(req);
    try {
      const result = await proxyForward(req, res, {
        url: body?.url,
        method: body?.method || 'GET',
        headers: body?.headers && typeof body.headers === 'object' ? body.headers : {},
        body: body?.body,
        timeoutMs: Number(body?.timeout_ms) || 600000,
      });
      return result;
    } catch (err) {
      const code = err instanceof ProxyError ? err.code : 'PROXY_ERROR';
      if (!res.headersSent) return sendJson(res, 400, { error: String(err.message || err), code });
      try { res.end(); } catch { /* 已断开 */ }
      return undefined;
    }
  }
  /* ---------- 环境部署指令：serv 下发 → worker 拉取执行 ---------- */
  /* ---------- 任务预计完成时间（ETA）查询：按任务 id / worker / instance / prompt_id ---------- */
  // 任务执行反馈（任何状态，含已完成）：队列时间线/耗时 + worker record 阶段/步耗/GPU 摘要
  {
    const fbM = route.match(/^\/api\/queue-tasks\/by-no\/(\d+)\/feedback$/);
    if (fbM && req.method === 'GET') {
      try {
        const t = await taskStore.getQueueTaskByNo(Number(fbM[1]));
        if (!t) return sendJson(res, 404, { ok: false, error: `任务编号不存在：${fbM[1]}` });
        return sendJson(res, 200, await buildQueueTaskFeedback(t));
      } catch (err) { return sendJson(res, 500, { ok: false, error: String(err) }); }
    }
    const fbiM = route.match(/^\/api\/queue-tasks\/(\d+)\/feedback$/);
    if (fbiM && req.method === 'GET') {
      try {
        const t = await taskStore.getQueueTask(Number(fbiM[1]));
        if (!t) return sendJson(res, 404, { ok: false, error: `任务不存在：${fbiM[1]}` });
        return sendJson(res, 200, await buildQueueTaskFeedback(t));
      } catch (err) { return sendJson(res, 500, { ok: false, error: String(err) }); }
    }
  }
  if (route === '/api/task-eta' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    const qid = Number(u.searchParams.get('id') || 0);
    const qnoRaw = String(u.searchParams.get('task_no') || u.searchParams.get('no') || '').replace(/^#/, '').trim();
    const qno = qnoRaw ? Number(qnoRaw) : 0;
    const qWorker = (u.searchParams.get('worker') || '').trim();
    const qInst = (u.searchParams.get('instance') || '').trim();
    const qPid = (u.searchParams.get('prompt_id') || '').trim();
    let task = null;
    if (qno) {
      try { task = await taskStore.getQueueTaskByNo(qno); } catch { task = null; }
      if (!task) return sendJson(res, 404, { ok: false, error: `任务编号不存在：${qno}` });
    } else if (qid) {
      try { task = await taskStore.getQueueTask(qid); } catch { task = null; }
      if (!task) return sendJson(res, 404, { ok: false, error: `任务不存在：${qid}` });
    }
    const wantWorker = (task && task.worker) || qWorker;
    const wantInst = (task && task.instance) || qInst;
    const wantPid = (task && task.comfy_prompt_id) || qPid;
    const items = [];
    for (const m of monitor.machines) {
      if (wantWorker && m.name !== wantWorker) continue;
      const data = monitor.latest.get(m.name);
      if (!data) continue;
      await enrichMachineWithServEta(data);
      for (const c of data.comfy || []) {
        const cur = c.current || null;
        if (!cur) continue;
        const pid = cur.prompt_id ? String(cur.prompt_id) : '';
        if (wantPid && pid !== wantPid) continue;
        if (!wantPid && wantInst && c.name !== wantInst) continue;
        const eta = c.eta || null;
        const item = {
          worker: m.name,
          instance: c.name,
          prompt_id: pid,
          task_title: cur.task_title || (task ? task.title : '') || '',
          current: {
            phase: cur.phase || null,
            step: cur.step ?? null,
            steps: cur.steps ?? null,
            sampler_index: cur.sampler_index ?? null,
            sampler_total: cur.sampler_total ?? null,
            overall_percent: cur.overall_percent ?? null,
            elapsed_s: cur.task_elapsed_s ?? cur.elapsed_s ?? null,
          },
          eta: eta ? {
            eta_end: eta.eta_end,
            eta_end_text: '',
            eta_s: eta.eta_s,
            confidence: eta.confidence,
            basis: eta.basis,
            rate: eta.rate,
            elapsed_s: eta.elapsed_s,
            breakdown: eta.breakdown,
          } : null,
        };
        if (task) {
          item.task_id = task.id;
          item.task_no = task.task_no || undefined;
          item.task_uid = task.task_uid || undefined;
        } else if (cur.task_no || cur.task_uid) {
          item.task_no = cur.task_no || undefined;
          item.task_uid = cur.task_uid || undefined;
        }
        if (item.eta && item.eta.eta_end) {
          // 容器时区是 UTC；统一按北京时间（UTC+8）输出可读时间
          const d = new Date(item.eta.eta_end + 8 * 3600 * 1000);
          const p2 = (n) => String(n).padStart(2, '0');
          item.eta.eta_end_text = `${d.getUTCFullYear()}-${p2(d.getUTCMonth() + 1)}-${p2(d.getUTCDate())} `
            + `${p2(d.getUTCHours())}:${p2(d.getUTCMinutes())}:${p2(d.getUTCSeconds())}`;
          item.eta.eta_end_tz = 'UTC+8';
        }
        items.push(item);
      }
    }
    const body = { ok: true, now: Date.now(), items, count: items.length };
    if (task) {
      body.task = {
        id: task.id, title: task.title || '', status: task.status,
        worker: task.worker || '', instance: task.instance || '',
        task_no: task.task_no || 0, task_uid: task.task_uid || '',
        comfy_prompt_id: task.comfy_prompt_id || '',
      };
      if (!items.length) {
        body.message = (task.status === 'running' || task.status === 'locked')
          ? '任务在队列中标记为运行，但未在当前快照中找到对应实例（可能 worker 离线或快照尚未刷新）'
          : `任务状态为 ${task.status}，暂无预计完成时间；已完成任务的执行耗时/每步数据请用 MCP 工具 get_task_feedback(task_no) 查询`;
      }
    } else if (!items.length) {
      body.message = '当前没有运行中的任务（或没有匹配的实例）';
    }
    return sendJson(res, 200, body);
  }

  if (route === '/api/deploy' && req.method === 'POST') {
    const body = await readBody(req);
    try {
      const job = await taskStore.createDeployJob({
        worker: body?.worker || '', kind: body?.kind || '', payload: body?.payload || {},
      });
      return sendJson(res, 200, { ok: true, id: job.id, kind: job.kind, status: job.status });
    } catch (err) { return sendJson(res, 400, { error: String(err.message || err) }); }
  }
  if (route === '/api/deploy' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try {
      return sendJson(res, 200, {
        jobs: await taskStore.listDeployJobs(
          Number(u.searchParams.get('limit')) || 20,
          u.searchParams.get('worker') || ''),
      });
    } catch (err) { return sendJson(res, 500, { error: String(err.message || err) }); }
  }
  if (route === '/api/deploy/claim' && req.method === 'POST') {
    const body = await readBody(req);
    try {
      const job = await taskStore.claimDeployJob(String(body?.worker || ''));
      return sendJson(res, 200, { job });
    } catch (err) { return sendJson(res, 500, { error: String(err.message || err) }); }
  }
  if (route === '/api/deploy/log' && req.method === 'POST') {
    const body = await readBody(req);
    try {
      await taskStore.appendDeployLog(Number(body?.id), String(body?.line || ''));
      return sendJson(res, 200, { ok: true });
    } catch (err) { return sendJson(res, 500, { error: String(err.message || err) }); }
  }
  if (route === '/api/deploy/status' && req.method === 'POST') {
    const body = await readBody(req);
    try {
      await taskStore.finishDeployJob(Number(body?.id), body?.status || 'failed', body?.error || '');
      return sendJson(res, 200, { ok: true });
    } catch (err) { return sendJson(res, 500, { error: String(err.message || err) }); }
  }
  if (route === '/api/worker/update-result' && req.method === 'POST') {
    const body = await readBody(req);
    try { await taskStore.workerUpdateResult(body || {}); } catch { /* 忽略 */ }
    return sendJson(res, 200, { ok: true });
  }
  // 签名发布清单（worker 用 pinned 公钥验签）：manifest.json 原文 + 分离签名 manifest.sig
  if (route === '/api/worker/manifest.json' && req.method === 'GET') {
    try {
      const data = fs.readFileSync(path.join(APP_ROOT, 'worker-releases', 'manifest.json'));
      res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8', 'Content-Length': data.length, 'Cache-Control': 'no-store' });
      return res.end(data);
    } catch {
      return sendJson(res, 404, { error: '没有发布清单' });
    }
  }
  if (route === '/api/worker/manifest.sig' && req.method === 'GET') {
    try {
      const data = fs.readFileSync(path.join(APP_ROOT, 'worker-releases', 'manifest.json'));
      const sig = signWorkerManifest(data);
      if (!sig) return sendJson(res, 500, { error: '没有签名密钥' });
      // 裸 base64 文本（worker 直接 base64.b64decode；包 JSON 会让它解出 89 长度错误）
      res.writeHead(200, { 'Content-Type': 'text/plain; charset=utf-8', 'Content-Length': Buffer.byteLength(sig), 'Cache-Control': 'no-store' });
      return res.end(sig);
    } catch {
      return sendJson(res, 404, { error: '没有发布清单' });
    }
  }
  // worker 上报各显卡 ComfyUI 队列快照（按 prompt_id 去重，已存在则丢弃）
  if (route === '/api/worker/queue-snapshot' && req.method === 'POST') {
    const body = await readBody(req);
    try {
      const r = await taskStore.queueSnapshot(String(body?.worker || ''), body?.items || []);
      return sendJson(res, 200, { ok: true, ...r });
    } catch (err) {
      return sendJson(res, 500, { error: `队列快照入库失败：${String(err)}` });
    }
  }
  if (route === '/api/worker/latest' && req.method === 'GET') {
    const manifest = workerReleaseManifest();
    const cur = new URL(req.url, 'http://x').searchParams.get('version') || '';
    if (!manifest) return sendJson(res, 200, { update: false, version: cur });
    const out = { update: false, version: manifest.version || '' };
    if (manifest.version && manifest.version !== cur) {
      out.update = true;
      out.url = '/api/worker/release/' + encodeURIComponent(manifest.file || '');
      out.sha256 = manifest.sha256 || '';
    }
    return sendJson(res, 200, out);
  }
  if (route.startsWith('/api/worker/release/') && req.method === 'GET') {
    const file = decodeURIComponent(route.slice('/api/worker/release/'.length));
    if (!/^[\w.\-]+$/.test(file)) return sendJson(res, 400, { error: '非法文件名' });
    try {
      const data = fs.readFileSync(path.join(APP_ROOT, 'worker-releases', file));
      res.writeHead(200, { 'Content-Type': 'application/gzip', 'Content-Length': data.length, 'Cache-Control': 'no-store' });
      return res.end(data);
    } catch {
      return sendJson(res, 404, { error: '没有这个发布文件' });
    }
  }

  if (route === '/api/state' && req.method === 'GET') {
    let config;
    let configError = null;
    try {
      config = loadFleet();
      // If the config was broken when the server started (or was fixed on disk since),
      // pick it up now rather than staying empty until someone presses Save.
      if (!fleet.workers.size && config.machines.length) fleet.configure(config);
    } catch (err) {
      config = emptyFleet();
      configError = err.message;
    }
    return sendJson(res, 200, {
      config,
      ui: readUiState(),
      configError,
      fleet: fleet.snapshot(),
      busy: run.busy,
      kind: run.kind,
      log: run.log.slice(-400),
      platform: process.platform,
      version: appVersion(),
      // false on a headless server: the browser must upload instead of asking for a dialog
      nativeDialogs: process.platform === 'win32' && process.env.COMFYFLEET_PICKER !== 'off',
      paths: { fleet: FLEET_PATH, workflows: WORKFLOW_DIR, jobs: JOBS_DIR },
    });
  }

  if (route === '/api/fleet' && req.method === 'PUT') {
    const body = await readBody(req);
    const saved = saveFleet(body);
    fleet.configure(saved); // machines added or removed take effect straight away
    return sendJson(res, 200, { config: saved, fleet: fleet.snapshot() });
  }

  if (route === '/api/ui' && req.method === 'PUT') {
    const body = await readBody(req);
    writeUiState(body);
    return sendJson(res, 200, { ok: true });
  }

  if (route === '/api/status' && req.method === 'POST') {
    const config = loadFleet();
    const results = await Promise.all(
      config.machines.map(async (machine) => {
        const client = clientFor(machine, { timeout: 8000 });
        try {
          const info = await client.ping();
          return { name: machine.name, online: true, ...info };
        } catch (err) {
          return { name: machine.name, online: false, error: err.message };
        }
      }),
    );
    return sendJson(res, 200, { machines: results });
  }

  if (route === '/api/discover' && req.method === 'POST') {
    const body = await readBody(req);
    const ports = (body.ports || DEFAULT_PORTS).map(Number).filter(Boolean);
    const found = await scan(body.range, { ports, timeout: Number(body.timeout) || 1500 });
    return sendJson(res, 200, { found });
  }

  if (route === '/api/workflow' && req.method === 'POST') {
    const body = await readBody(req);
    let workflow;
    let file = body.path || '';
    if (body.data) {
      // dropped into the browser: keep a copy so runs and job files can refer to it
      workflow = Workflow.parse(body.data);
      fs.mkdirSync(WORKFLOW_DIR, { recursive: true });
      // Drop the extension the browser gave us before adding our own, or a dropped
      // "trimmer.json" is saved as "trimmer.json.json".
      const base = safeName(String(body.name || 'dropped').replace(/\.json$/i, ''), 'workflow');
      file = path.join(WORKFLOW_DIR, `${base}.json`);
      fs.writeFileSync(file, `${JSON.stringify(body.data, null, 2)}\n`, 'utf8');
      workflow.source = file;
    } else {
      workflow = Workflow.load(file);
    }
    return sendJson(res, 200, {
      path: file,
      name: path.basename(file),
      nodeCount: workflow.nodes().length,
      classCount: workflow.classTypes().size,
      seedWidgets: workflow.seedNodes().length,
      assetRefs: [...new Set(workflow.assetRefs().map((r) => r.value))],
      outline: workflow.outline(),
    });
  }

  if (route === '/api/check' && req.method === 'POST') {
    const body = await readBody(req);
    const reports = await startCheck(body);
    return sendJson(res, 200, { reports });
  }

  if (route === '/api/run' && req.method === 'POST') {
    const body = await readBody(req);
    return sendJson(res, 200, await startWork(body));
  }

  if (route === '/api/machine' && req.method === 'POST') {
    const body = await readBody(req);
    const { machine, action } = body;
    if (!machine || !action) return sendJson(res, 400, { error: 'machine and action are required' });
    if (action === 'pause') fleet.pause(machine);
    else if (action === 'resume') fleet.resume(machine);
    else if (action === 'stop') await fleet.stop(machine);
    else return sendJson(res, 400, { error: `unknown action "${action}"` });
    return sendJson(res, 200, { ok: true, fleet: fleet.snapshot() });
  }

  if (route === '/api/cancel' && req.method === 'POST') {
    pushLog('stopping every machine ...');
    await fleet.stopAll();
    return sendJson(res, 200, { ok: true, fleet: fleet.snapshot() });
  }

  if (route === '/api/free' && req.method === 'POST') {
    const config = loadFleet();
    const body = await readBody(req).catch(() => ({}));
    const results = await Promise.all(
      clientsFor(config, body.machines).map(async (client) => {
        try {
          await client.freeMemory();
          return `  ${client.name}: models unloaded, VRAM freed`;
        } catch (err) {
          return `  ${client.name}: ${err.message}`;
        }
      }),
    );
    results.forEach(pushLog);
    return sendJson(res, 200, { ok: true });
  }

  if (route === '/api/history' && req.method === 'GET') {
    // 历史任务：默认最近 50 条，最新的在前。?limit=N 可调，?batch=<id> 查单条。
    const limit = Math.min(500, Math.max(1, Number(url.searchParams.get('limit')) || 50));
    const batchId = url.searchParams.get('batch');
    if (batchId) {
      const found = history.find(batchId);
      return found ? sendJson(res, 200, { batch: found }) : sendJson(res, 404, { error: `没有这个批次：${batchId}` });
    }
    return sendJson(res, 200, { batches: history.recent(limit), total: history.records.length });
  }

  if (route === '/api/metrics' && req.method === 'GET') {
    // 指标趋势：?machine=<名> 取单台曲线（?minutes=N 限定窗口），不带则返回各机摘要。
    const machine = url.searchParams.get('machine');
    const minutes = Number(url.searchParams.get('minutes')) || 0;
    if (machine) {
      return sendJson(res, 200, { machine, points: metrics.get(machine, minutes) });
    }
    return sendJson(res, 200, { summary: metrics.summary(), intervalMs: metrics.intervalMs });
  }

  // ── 监控 API ─────────────────────────────────────────────────────────
  // 标准 REST：客户端要数据就来拿，服务端不主动推。
  // 资源层级：/api/machines → /api/machines/:name → /api/machines/:name/xxx
  // ── ComfyUI 报错自动修复事件（DSH goal 修复桥） ──
  if (route === '/api/incidents' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try {
      return sendJson(res, 200, { items: await taskStore.listErrorIncidents(u.searchParams.get('limit') || 20) });
    } catch (err) { return sendJson(res, 500, { error: `错误事件读取失败：${String(err)}` }); }
  }
  // 桥修复完成后回调：POST /api/incidents/:id/fix-result { ok, summary, session }
  if (route.startsWith('/api/incidents/') && route.endsWith('/fix-result') && req.method === 'POST') {
    const id = Number(route.slice('/api/incidents/'.length, -'/fix-result'.length));
    const b = await readBody(req);
    if (!Number.isFinite(id) || id <= 0) return sendJson(res, 400, { error: '非法事件 id' });
    try {
      await taskStore.setIncidentStatus(id, b?.ok === true ? 'fixed' : 'failed', {
        summary: String(b?.summary || ''), session: String(b?.session || ''),
      });
      return sendJson(res, 200, { ok: true });
    } catch (err) { return sendJson(res, 500, { error: `修复结果写入失败：${String(err)}` }); }
  }

  // GET /api/hang-alerts —— 假死预警记录
  if (route === '/api/hang-alerts' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try {
      const items = await taskStore.listHangAlerts(u.searchParams.get('limit') || 20);
      return sendJson(res, 200, { items, active: items.filter((x) => x.active).length });
    } catch (err) { return sendJson(res, 500, { error: `假死预警读取失败：${String(err)}` }); }
  }

  // ── worker 上报 ComfyUI 服务端口事件：down / auto-start / repair / recovered ──
  if (route === '/api/worker/comfy-event' && req.method === 'POST') {
    const b = await readBody(req);
    const ev = String(b?.event || '');
    const worker = String(b?.worker || '');
    const instance = String(b?.instance || '');
    if (!worker || !instance || !ev) return sendJson(res, 400, { error: '缺少 worker/instance/event' });
    try {
      const base = {
        worker, instance, host: b?.host || '', ip: b?.ip || '', port: b?.port ?? null,
        args: b?.args || '', error: b?.error || '', attempts: b?.attempts ?? null,
        event: ev, attempt: b?.attempt ?? null, ok: b?.ok,
      };
      if (ev === 'recovered') {
        await taskStore.markComfyServiceRecovered(worker, instance);
        const evId = await taskStore.recordComfyServiceEvent({ ...base, status: 'recovered' });
        return sendJson(res, 200, { ok: true, event_id: evId });
      }
      if (ev === 'repair') {
        const evId = await taskStore.recordComfyServiceEvent({ ...base, status: 'repairing' });
        const desc = [
          'ComfyUI 服务异常，请用 goal 模式排查并修复：',
          `- 主机：${worker}（主机名 ${base.host}）`,
          `- 主机 IP（192.168.188 网段）：${base.ip}`,
          `- 服务：GPU 实例 ${instance}（端口 ${base.port ?? '?'}）`,
          `- 上次启动参数：${base.args || '（无记录）'}`,
          `- 自动拉起：已尝试 ${base.attempts ?? 3} 次均失败`,
          `- 错误：${base.error || '未知'}`,
        ].join('\n');
        const job = await taskStore.createJob({
          kind: 'comfy-repair',
          title: `ComfyUI 服务修复：${instance} @ ${worker}（${base.ip}）`,
          description: desc,
          payload: { event_id: evId, worker, instance, host: base.host, ip: base.ip,
            port: base.port, args: base.args, error: base.error, attempts: base.attempts },
          source: 'comfy-repair', worker, instance,
        });
        const full = await taskStore.getJob(job.id);
        const dispatched = await fixer.triggerJob(full);
        await taskStore.updateComfyServiceEvent(evId, { job_id: job.id });
        return sendJson(res, 200, { ok: true, event_id: evId, job_id: job.id, dispatched });
      }
      const status = ev === 'down' ? 'down'
        : (ev === 'auto-start' ? (b?.ok ? 'auto-start-ok' : 'auto-start') : ev);
      const evId = await taskStore.recordComfyServiceEvent({ ...base, status });
      return sendJson(res, 200, { ok: true, event_id: evId });
    } catch (err) { return sendJson(res, 500, { error: `服务事件处理失败：${String(err)}` }); }
  }
  if (route === '/api/comfy-service-events' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try {
      return sendJson(res, 200, { events: await taskStore.listComfyServiceEvents(u.searchParams.get('limit') || 20) });
    } catch (err) { return sendJson(res, 500, { error: `服务事件读取失败：${String(err)}` }); }
  }

  // ── 任务 ↔ 提交对话 对照表（MCP 自动发现后回填；全部任务都记在 serv） ──
  if (route === '/api/conversation-map' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try { return sendJson(res, 200, { items: await taskStore.listConversationMap(u.searchParams.get('limit') || 50) }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  if (route.startsWith('/api/jobs/') && route.endsWith('/conversation') && req.method === 'POST') {
    const id = Number(route.slice('/api/jobs/'.length, -'/conversation'.length));
    const b = await readBody(req);
    try { await taskStore.setJobConversation(id, b?.conversation_id || ''); return sendJson(res, 200, { ok: true }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  const qconvM = route.match(/^\/api\/queue-tasks\/(\d+)\/conversation$/);
  if (qconvM && req.method === 'POST') {
    const id = Number(qconvM[1]);
    const b = await readBody(req);
    try { await taskStore.setQueueTaskConversation(id, b?.conversation_id || '', b?.conversation_title || '', b?.conversation_host || ''); return sendJson(res, 200, { ok: true }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }

  // ── 产物删除（长按产物 → 删除）：删 t430 上的副本文件 + 缩略图，并从产物列表隐藏 ──
  if (route === '/api/products/delete' && req.method === 'POST') {
    const b = await readBody(req);
    try {
      const source = String(b?.source || '');
      if (source === 'queue') {
        const taskId = Number(b?.task_id || 0);
        const name = path.basename(String(b?.name || ''));
        if (!taskId || !name) return sendJson(res, 400, { error: '参数不全' });
        const task = await taskStore.getQueueTask(taskId);
        const art = (task?.artifacts || []).find((a) => (a.name === name || a.filename === name));
        const rel = art && art.rel ? String(art.rel) : '';
        if (rel) {
          const base = path.join(ARTIFACT_ROOT, 'tasks');
          const file = path.resolve(base, rel.replace(/^tasks\//, ''));
          if (file.startsWith(base + path.sep)) { try { fs.unlinkSync(file); } catch { /* 可能已丢 */ } }
          try { fs.unlinkSync(path.join(ARTIFACT_ROOT, 'thumbs', rel + '.jpg')); } catch { /* 可能未生成 */ }
          try { fs.unlinkSync(path.join(ARTIFACT_ROOT, 'thumbs', rel + '.duration')); } catch { /* 可能未生成 */ }
        }
        try { fs.unlinkSync(path.join(ARTIFACT_ROOT, String(taskId), name)); } catch { /* 旧路径 */ }
        try { fs.unlinkSync(path.join(ARTIFACT_ROOT, 'thumbs', String(taskId), name + '.jpg')); } catch { /* ignore */ }
        await taskStore.removeQueueArtifact(taskId, name);
        return sendJson(res, 200, { ok: true });
      }
      if (source === 'legacy') {
        const rel = String(b?.rel || '').replace(/^\/+/, '');
        const base = path.join(ARTIFACT_ROOT, 'legacy');
        const file = path.resolve(base, rel);
        if (!rel || !file.startsWith(base + path.sep)) return sendJson(res, 400, { error: '非法路径' });
        try { fs.unlinkSync(file); } catch { /* 文件可能已丢 */ }
        try { fs.unlinkSync(path.join(ARTIFACT_ROOT, 'thumbs', 'legacy', rel + '.jpg')); } catch { /* ignore */ }
        await taskStore.hideProduct('legacy:' + rel);
        return sendJson(res, 200, { ok: true });
      }
      return sendJson(res, 400, { error: 'source 必须是 queue 或 legacy' });
    } catch (err) { return sendJson(res, 500, { error: `删除失败：${String(err)}` }); }
  }
  // 维护：回填队列任务标题 / 队列与 job 的产物挂接
  if (route === '/api/maintenance/backfill' && req.method === 'POST') {
    try { return sendJson(res, 200, { ok: true, ...(await taskStore.backfillTaskMeta()) }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  // 清理失败信息：归档到历史库（不删除），web 不再显示
  if (route === '/api/clear-failures' && req.method === 'POST') {
    try { return sendJson(res, 200, { ok: true, ...(await taskStore.clearFailedInfo()) }); }
    catch (err) { return sendJson(res, 500, { error: `清理失败信息失败：${String(err)}` }); }
  }
  if (route === '/api/history-archive/restore' && req.method === 'POST') {
    const b = await readBody(req);
    try {
      const r = await taskStore.restoreArchived(b?.kind, b?.ref_id);
      if (!r) return sendJson(res, 404, { error: '历史库没有这条归档' });
      if (b?.kind === 'job') {
        const full = await taskStore.getJob(Number(b.ref_id));
        if (full) fixer.triggerJob(full).catch(() => {});
      }
      return sendJson(res, 200, r);
    } catch (err) { return sendJson(res, 500, { error: `恢复失败：${String(err)}` }); }
  }
  if (route === '/api/history-archive' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try { return sendJson(res, 200, { items: await taskStore.listHistoryArchive(u.searchParams.get('kind') || '', u.searchParams.get('limit') || 50) }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  // ── 产物（统一列表：队列产物 + 历史成品；支持日期范围与翻页） ──
  if (route === '/api/products' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try {
      return sendJson(res, 200, await taskStore.listProducts({
        dateFrom: u.searchParams.get('date_from') || '', dateTo: u.searchParams.get('date_to') || '',
        limit: u.searchParams.get('limit') || 20, offset: u.searchParams.get('offset') || 0,
      }));
    } catch (err) { return sendJson(res, 500, { error: `产物读取失败：${String(err)}` }); }
  }

  // ── 生成任务队列：提交 / 查询 / 取消 / 领取 / 上报 / 产物（ComfyUI workflow 任务） ──
  if (route === '/api/queue-tasks' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try {
      const _incP = u.searchParams.get('include_prompt') === '1' || u.searchParams.get('include_prompt') === 'true';
      const r = await taskStore.listQueueTasks(
        u.searchParams.get('limit') || 20, u.searchParams.get('status') || '',
        u.searchParams.get('offset') || 0,
        u.searchParams.get('date_from') || '', u.searchParams.get('date_to') || '',
        u.searchParams.get('date') || '', _incP, u.searchParams.get('sort') || '');
      // 列表默认不带 prompt（工作流 JSON 单条几十 KB）；需要时显式 include_prompt=1
      return sendJson(res, 200, { tasks: r.tasks, total: r.total, prompt_included: _incP });
    } catch (err) { return sendJson(res, 500, { error: `队列读取失败：${String(err)}` }); }
  }
  // 独立预检：只检测不入库（MCP validate_workflow 用）。agent 构建/改完工作流后先调用，修好再提交。
  if (route === '/api/validate-prompt' && req.method === 'POST') {
    const b = await readBody(req, 64 * 1024 * 1024);
    try {
      if (!b?.prompt) return sendJson(res, 400, { ok: false, error: '缺少 prompt' });
      const kind = String(b.task_kind || '').trim() || (taskStore.inferTaskKind ? taskStore.inferTaskKind(b.prompt) : '');
      // Blender 渲染任务不是 ComfyUI 工作流：跳过 object_info 工作流预检，直接放行
      if (kind === 'blender') {
        return sendJson(res, 200, { ok: true, task_kind: 'blender', instance: 'blender', detail: '',
          auto_corrected: null, checked_at: Date.now(),
          hint: 'Blender 渲染任务：无需 ComfyUI 工作流预检，可直接 submit_task 提交' });
      }
      let inst = String(b.instance || b.target_instance || '').trim();
      if (!inst) {
        if (['image', 'tts', 'asr'].includes(kind)) inst = '4060';
        else {
          const idx = await taskStore.listComfyObjectInfoIndex();
          inst = ((idx || []).find((x) => x.instance === '5060ti') || (idx || []).find((x) => x.instance === '4070') || (idx || [])[0] || {}).instance || '';
        }
      }
      // 校验用实例必须在自动改派之前定死：小视频会被 correctTargetInstanceForPrompt
      // 改成「target 留空」，若把它也清空，validatePromptAgainstObjectInfo 会直接
      // skipped=true 跳过全部预检（实测 #577/#578 损坏工作流因此漏过、ComfyUI 500）。
      const checkInst = inst;
      // 自动改派：含 >=277 帧 H3 段的工作流只能发 5060ti（16G）；12G 的 4070 会显存换页死锁。
      // 提交入口也会做同样修正，这里让预检直接按「修正后的目标」校验并把修正结果告诉 agent。
      const _corr0 = taskStore.correctTargetInstanceForPrompt(b.prompt, kind, inst);
      const autoCorrected = _corr0.auto_corrected;
      if (autoCorrected) inst = _corr0.instance;
      // 预检始终用 checkInst（有 object_info 的真实实例），改派结果只作为提示返回。
      const r = await taskStore.validatePromptAgainstObjectInfo(b.prompt, checkInst);
      // 声明 task_kind 与工作流结构不符（实测 #395：图片工作流声明 video_long → 派到 4070 白跑）
      const _kindErr = taskStore.taskKindMismatch ? taskStore.taskKindMismatch(b.prompt, b.task_kind || '') : '';
      if (_kindErr) {
        r.kind_errors = [{ reason: _kindErr }];
        r.ok = false;
      }
      const bad = (r.errors || []).map((e) => `${e.node}:${e.class_type}.${e.input}=${e.value}`).join('; ');
      const miss = (r.missing_nodes || []).map((n) => `${n.node}:${n.class_type}`).join('; ');
      const badType = (r.type_errors || []).map((e) => `${e.node}:${e.class_type}.${e.input} 期望${e.expected} 但来源${e.source_node}(${e.source_class})是${e.received}`).join('; ');
      const badSlot = (r.slot_errors || []).map((e) => `${e.node}:${e.class_type}.${e.input}=${e.value} ${e.reason}`).join('; ');
      const badNoOut = (r.no_output || []).map((e) => e.reason).join('; ');
      const badFile = (r.missing_files || []).map((e) => `缺少参考素材 ${e.name}：${e.reason}`).join('; ');
      const badFrame = (r.frame_errors || []).map((e) => e.reason).join('; ');
      const badReq = (r.missing_required || []).map((e) => e.reason).join('; ');
      const badApi = (r.api_nodes || []).map((e) => e.reason).join('; ');
      const badKind = (r.kind_errors || []).map((e) => e.reason).join('; ');
      const badTop = (r.bad_top_keys || []).map((e) => e.reason).join('; ');
      return sendJson(res, 200, { ...r, task_kind: kind, instance: inst, auto_corrected: autoCorrected,
        detail: [badTop, badKind, badApi, badReq, badFrame, badNoOut, badFile, badSlot, badType, bad, miss].filter(Boolean).join(' | '),
        checked_at: Date.now(),
        hint: r.ok ? (autoCorrected ? `预检通过，可以提交（目标已自动改派到 ${inst}）` : '预检通过，可以提交')
                   : '预检未通过：请按 errors/missing_nodes/type_errors/slot_errors 修正后重新预检或提交' });
    } catch (err) { return sendJson(res, 500, { ok: false, error: String(err) }); }
  }
  if (route === '/api/queue-tasks' && req.method === 'POST') {
    // MCP 提交签名校验：只允许 job-mcp 提交（agent 直提 serv 一律拒绝）。
    // 直提会绕过 MCP 的预检与规约（实测 2026-12-23 有 8 个任务因此白跑）。
    const raw = await readRaw(req, 64 * 1024 * 1024);
    if (!mcpSignOk(req, raw)) {
      return sendJson(res, 403, { error: '拒绝非 MCP 提交：队列任务只能通过 job-mcp 的 submit_task 提交',
        hint: '直提 serv 会绕过提交前预检（模型/节点/连线类型/槽位/输出节点/参考素材）与 H3 规约；请改用 MCP submit_task' });
    }
    let b;
    try { b = JSON.parse(raw.toString('utf-8') || '{}'); }
    catch { return sendJson(res, 400, { error: 'request body is not valid JSON' }); }
    try {
      if (!b?.prompt) return sendJson(res, 400, { error: '缺少 prompt（ComfyUI API 格式 workflow 对象）' });
      // 目标显卡自动修正（提交时改，而不是报错让 agent 重提）：
      // 含 >=277 帧的 MiniMaxH3ReferenceToVideo 段的工作流只能发 5060ti（16G）——
      // 12G 的 4070 装不下 19983MB 的 H3 模型，会进入 dynamic VRAM loading 换页死锁
      // （实测 #329：GPU 利用率 100% 但功耗仅 44W、日志 36 分钟不动）。
      let autoCorrected = null;
      {
        const _k0 = String(b.task_kind || '').trim() || (taskStore.inferTaskKind ? taskStore.inferTaskKind(b.prompt) : '');
        const _c0 = taskStore.correctTargetInstanceForPrompt(b.prompt, _k0, b.target_instance || '');
        if (_c0.auto_corrected) {
          autoCorrected = _c0.auto_corrected;
          b.target_instance = _c0.instance;
          console.log(`[auto-correct] ${autoCorrected.reason}`);
        }
      }
      // 声明 task_kind 与工作流结构不符 → 直接拒绝（实测 #395 图片工作流声明 video_long 被派到 4070）
      {
        const _km = taskStore.taskKindMismatch ? taskStore.taskKindMismatch(b.prompt, b.task_kind || '') : '';
        if (_km) return sendJson(res, 400, { error: '提交预校验失败：' + _km, kind_errors: [{ reason: _km }] });
      }
      const _kind0b = String(b.task_kind || '').trim() || (taskStore.inferTaskKind ? taskStore.inferTaskKind(b.prompt) : '');
      // 预校验：用 worker 上报的 /object_info 检查模型/节点在目标实例是否存在（绕过 MCP 直接提交也拦得住）
      // Blender 渲染任务不是 ComfyUI 工作流 → 跳过
      if (b.validate !== false && _kind0b !== 'blender') {
        let targetInst = String(b.target_instance || '').trim();
        // 与 createQueueTask 的 roleTargetInstance 一致：image/tts/asr → 4060；视频留空由大卡接
        const kind = _kind0b;
        if (['image', 'tts', 'asr'].includes(kind)) targetInst = '4060';
        // 视频任务 targetInst 留空（由大卡接），但连线类型/模型校验与具体卡无关，
        // 选任意一个已上报 object_info 的实例做校验，避免视频任务跳过预校验（#203/#209 就是这么漏过去的）。
        if (!targetInst && (kind === 'video_long' || kind === 'video_short')) {
          try {
            const idx = await taskStore.listComfyObjectInfoIndex();
            const pick = (idx || []).find((x) => x.instance === '5060ti') || (idx || []).find((x) => x.instance === '4070') || (idx || [])[0];
            if (pick) targetInst = pick.instance;
          } catch { /* 没有 object_info 时跳过 */ }
        }
        if (targetInst) {
          const vr = await taskStore.validatePromptAgainstObjectInfo(b.prompt, targetInst).catch((e) => {
            console.log('[validate] 预校验异常:', String(e));
            return { ok: true, validate_error: String(e) };
          });
          if (!vr.ok) {
            const bad = (vr.errors || []).map((e) => `${e.node}:${e.class_type}.${e.input}=${e.value}`).join('; ');
            const miss = (vr.missing_nodes || []).map((n) => `${n.node}:${n.class_type}`).join('; ');
            const badType = (vr.type_errors || []).map((e) => `${e.node}:${e.class_type}.${e.input} 期望${e.expected} 但来源${e.source_node}(${e.source_class})是${e.received}`).join('; ');
            const badSlot = (vr.slot_errors || []).map((e) => `${e.node}:${e.class_type}.${e.input}=${e.value} ${e.reason}`).join('; ');
            const badNoOut = (vr.no_output || []).map((e) => e.reason).join('; ');
            const badFile = (vr.missing_files || []).map((e) => `缺少参考素材 ${e.name}：${e.reason}`).join('; ');
            const badFrame = (vr.frame_errors || []).map((e) => e.reason).join('; ');
            const badReq = (vr.missing_required || []).map((e) => e.reason).join('; ');
            const badApi = (vr.api_nodes || []).map((e) => e.reason).join('; ');
            const badTop = (vr.bad_top_keys || []).map((e) => e.reason).join('; ');
            return sendJson(res, 400, { error: '提交预校验失败：目标实例 ' + targetInst + ' 不具备工作流所需的模型/节点',
              invalid_models: vr.errors || [], missing_nodes: vr.missing_nodes || [], type_errors: vr.type_errors || [],
              slot_errors: vr.slot_errors || [], no_output: vr.no_output || [], missing_files: vr.missing_files || [],
              frame_errors: vr.frame_errors || [], missing_required: vr.missing_required || [],
              api_nodes: vr.api_nodes || [], bad_top_keys: vr.bad_top_keys || [],
              detail: [badTop, badApi, badReq, badFrame, badNoOut, badFile, badSlot, badType, bad, miss].filter(Boolean).join(' | '),
              hint: '请调用 MCP get_object_info(worker, instance, class_type) 查看该实例可用模型/节点后修正 prompt；确需绕过传 validate=false' });
          }
        }
      }
      const t = await taskStore.createQueueTask({
        prompt: b.prompt, target_worker: b.target_worker || '', target_instance: b.target_instance || '',
        conversation_id: b.conversation_id || '', conversation_title: b.conversation_title || '', source: b.source || 'api',
        title: b.title || '', title_auto: !!b.title_auto, message: b.message || '', max_attempts: b.max_attempts,
        task_id: b.task_id || b.task_uid || '',
        task_kind: b.task_kind || '',
        });
      return sendJson(res, 200, { ok: true, id: t.id, status: t.status, task_uid: t.task_uid, task_no: t.task_no,
        title: t.title || '', number: t.number || String(t.task_no || 0).padStart(3, '0'),
        task_kind: t.task_kind || '', target_instance: t.target_instance || '',
        auto_corrected: autoCorrected,
        conversation_id: t.conversation_id || '', conversation_title: t.conversation_title || '' });
    } catch (err) { return sendJson(res, 400, { error: String(err.message || err) }); }
  }
  if (route.startsWith('/api/queue-tasks/') && route.endsWith('/retarget') && req.method === 'POST') {
    const id = Number(route.split('/')[3]);
    try {
      // 批量模式：POST /api/queue-tasks/retarget  （把所有 pending 按当前规则重算）
      if (!id) {
        const r = await taskStore.retargetPendingTasks();
        return sendJson(res, 200, { ok: true, scope: 'pending', scanned: r.scanned, changed: r.changed });
      }
      const r = await taskStore.retargetQueueTask(id);
      if (!r) return sendJson(res, 404, { error: '任务不存在' });
      if (r.error) return sendJson(res, 400, { error: r.error });
      const t = r.task;
      return sendJson(res, 200, { ok: true, id: t.id, task_no: t.task_no, status: t.status,
        target_instance: t.target_instance, from: r.from, to: r.to, auto_corrected: r.auto_corrected });
    } catch (err) { return sendJson(res, 400, { error: String(err.message || err) }); }
  }
  if (route === '/api/queue-tasks/adopt' && req.method === 'POST') {
    const b = await readBody(req, 64 * 1024 * 1024);
    try {
      const t = await taskStore.adoptQueueTask({ worker: b?.worker, instance: b?.instance,
        comfy_prompt_id: b?.comfy_prompt_id, prompt: b?.prompt, message: b?.message, title: b?.title });
      return sendJson(res, 200, { ok: true, id: t.id, task_no: t.task_no, number: t.number || String(t.task_no || 0).padStart(3, '0'), status: t.status });
    } catch (err) { return sendJson(res, 400, { error: String(err) }); }
  }
  const qtNoM = route.match(/^\/api\/queue-tasks\/by-no\/(\d+)$/);
  if (qtNoM && req.method === 'GET') {
    try {
      const t = await taskStore.getQueueTaskByNo(Number(qtNoM[1]));
      if (!t) return sendJson(res, 404, { error: `任务编号不存在：${qtNoM[1]}` });
      return sendJson(res, 200, t);
    } catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  if (route === '/api/worker/queue-running' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try { return sendJson(res, 200, { tasks: await taskStore.queueRunningTasksByWorker(u.searchParams.get('worker') || '') }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  const qtM = route.match(/^\/api\/queue-tasks\/(\d+)(?:\/(cancel-scoped|cancel-status|cancel|result|verify|wake|conversation|artifact|retry))?$/);
  if (qtM) {
    const qid = Number(qtM[1]);
    const act = qtM[2] || '';
    try {
      if (!act && req.method === 'GET') {
        const t = await taskStore.getQueueTask(qid);
        if (!t) return sendJson(res, 404, { error: '任务不存在' });
        return sendJson(res, 200, t);
      }
      if (act === 'cancel-scoped' && req.method === 'POST') {
        // 受限取消：必须带 conversation_id，且必须与任务提交对话一致。
        // 给 MCP 用 —— agent 只能取消本对话提交的任务，不能取消别人的。
        const cbody = await readBody(req).catch(() => ({}));
        const conv = String(cbody?.conversation_id || '').trim();
        if (!conv) return sendJson(res, 400, { error: '取消请求必须带 conversation_id（受限取消）' });
        const before = await taskStore.getQueueTask(qid);
        if (!before) return sendJson(res, 404, { error: '任务不存在' });
        if (!before.conversation_id) {
          return sendJson(res, 403, { error: '该任务没有归属对话记录，不允许通过受限通道取消；请让用户在 队列 页面手动取消' });
        }
        if (String(before.conversation_id) !== conv) {
          console.log(`[cancel-denied] qid=${qid} owner=${before.conversation_id} requester=${conv}`);
          return sendJson(res, 403, { error: '只能取消本对话提交的任务（任务归属对话不一致）' });
        }
        console.log(`[cancel-scoped] qid=${qid} title=${before.title || ''} owner=${conv} reason=${cbody?.reason || '-'}`);
        const r = await taskStore.cancelQueueTask(qid);
        if (!r) return sendJson(res, 404, { error: '任务不存在' });
        if (r.status === 'withdrawn') {
          notifyMcpConversation('queue_task', before.conversation_id,
            `任务 ${taskNoLabel(before)}「${before.title || before.message || ''}」${before.task_uid ? '（任务ID ' + before.task_uid + '）' : ''}已被撤回。`);
        }
        return sendJson(res, 200, { ok: true, ...r });
      }
      if (act === 'cancel' && req.method === 'POST') {
        const cbody = await readBody(req).catch(() => ({}));
        const before = await taskStore.getQueueTask(qid);
        // 归属校验：带 conversation_id 的取消请求必须与任务提交对话一致
        if (before && before.conversation_id && cbody?.conversation_id && String(cbody.conversation_id) !== String(before.conversation_id)) {
          return sendJson(res, 403, { error: '只能取消本对话提交的任务（任务归属对话不一致）' });
        }
        // 取消审计日志（谁取消的：conversation_id / by / reason）
        console.log(`[cancel] qid=${qid} title=${before?.title || ''} owner=${before?.conversation_id || '-'} by=${cbody?.conversation_id || cbody?.by || 'web/api'} reason=${cbody?.reason || '-'} status_before=${before?.status || '-'}`);
        const r = await taskStore.cancelQueueTask(qid);
        if (!r) return sendJson(res, 404, { error: '任务不存在' });
        if (before?.conversation_id && r.status === 'withdrawn') {
          notifyMcpConversation('queue_task', before.conversation_id,
            `任务 ${taskNoLabel(before)}「${before.title || before.message || ''}」${before.task_uid ? '（任务ID ' + before.task_uid + '）' : ''}已被撤回。`);
        }
        // 撤回指令状态：前端据此等 worker 真正撤回完成后再提示「撤回成功」
        const cstate = await taskStore.getQueueTaskCancelState(qid).catch(() => ({ state: 'none' }));
        return sendJson(res, 200, { ok: true, ...r, cancel_state: cstate });
      }
      if (act === 'cancel-status' && req.method === 'GET') {
        // 前端轮询：等 worker 真正把任务从 ComfyUI 现场撤回（done）后才提示「撤回成功」
        try {
          const st = await taskStore.getQueueTaskCancelState(qid);
          const t = await taskStore.getQueueTask(qid);
          return sendJson(res, 200, { ok: true, ...st,
            status: t?.status || '', instance: t?.instance || '',
            comfy_prompt_id: t?.comfy_prompt_id || '' });
        } catch (err) { return sendJson(res, 500, { error: String(err?.message || err) }); }
      }
      if (act === 'retry' && req.method === 'POST') {
        const r = await taskStore.retryQueueTask(qid);
        if (!r) return sendJson(res, 409, { error: '只有失败或已取消的任务可以重试' });
        return sendJson(res, 200, { ok: true, id: r.id, status: r.status });
      }
      if (act === 'result' && req.method === 'POST') {
        const b = await readBody(req, 16 * 1024 * 1024);
        const before = await taskStore.getQueueTask(qid);
        const r = await taskStore.finishQueueTask(qid, {
          ok: b?.ok === true, error: b?.error || '', artifacts: b?.artifacts,
          comfy_prompt_id: b?.comfy_prompt_id || '',
        });
        if (before?.conversation_id && ['failed', 'error'].includes(r.status)) {
          notifyMcpConversation('queue_task', before.conversation_id,
            `你提交的 ComfyUI 任务 ${taskNoLabel(before)}「${before.title || before.message || ''}」`
            + `${before.task_uid ? '（任务ID ' + before.task_uid + '）' : ''}`
            + `已结束（${r.status === 'failed' ? '失败' : '出错'}，实例 ${before.instance || before.worker || '未知'}，`
            + `尝试 ${before.attempts || 0}/${before.max_attempts || 3} 次）。`
            + `失败原因：${String(b?.error || r.error || '未知').slice(0, 500)}。`, qid);
        }
        return sendJson(res, 200, { ok: true, ...r });
      }
      if (act === 'verify' && req.method === 'POST') {
        const b = await readBody(req);
        const before = await taskStore.getQueueTask(qid);
        const r = await taskStore.verifyQueueTask(qid, { ok: b?.ok === true, reason: b?.reason || '' });
        if (r && r.status === 'verified' && before && before.status !== 'verified') {
          try {
            const full = await taskStore.getQueueTask(qid);
            notifyMcpProductReady(full || before);
          } catch (err) { console.log(`[product-ready] 读取任务失败: ${String(err).slice(0, 160)}`); }
        }
        return sendJson(res, 200, { ok: true, ...r });
      }
      if (act === 'wake' && req.method === 'POST') {
        const b = await readBody(req);
        await taskStore.setQueueWake(qid, { ok: b?.ok === true, detail: b?.detail || '' });
        return sendJson(res, 200, { ok: true });
      }
      if (act === 'artifact' && (req.method === 'PUT' || req.method === 'POST')) {
        const u = new URL(req.url, 'http://x');
        const name = String(u.searchParams.get('name') || '').replace(/[^\w.\-]/g, '_');
        if (!name) return sendJson(res, 400, { error: '缺少 name' });
        const raw = await readRawBody(req, 512 * 1024 * 1024);
        const task = await taskStore.getQueueTask(qid);
        // Blender 渲染任务的产物统一落在 artifacts/blender/<YYYYMMDD>-<NNNN>/（每日从 0001 开始）
        const isBlenderTask = String(task?.task_kind || '') === 'blender';
        const dirName = isBlenderTask
          ? (String(task?.blender_dir || '').trim() || artifactDirName(task || {}))
          : artifactDirName(task || {});
        const relBase = isBlenderTask ? 'blender' : 'tasks';
        const rel = path.posix.join(relBase, dirName, name);
        const dir = path.join(ARTIFACT_ROOT, relBase, dirName);
        fs.mkdirSync(dir, { recursive: true });
        fs.writeFileSync(path.join(dir, name), raw);
        const list = await taskStore.addQueueArtifact(qid, {
          name, filename: String(u.searchParams.get('filename') || name),
          kind: String(u.searchParams.get('kind') || ''), size: raw.length,
          subfolder: String(u.searchParams.get('subfolder') || ''),
          type: String(u.searchParams.get('type') || 'output'),
          rel,
          url: `/api/artifacts/${relBase}/${encodeURIComponent(dirName)}/${encodeURIComponent(name)}`,
        });
        return sendJson(res, 200, { ok: true, artifacts: list });
      }
    } catch (err) { return sendJson(res, 400, { error: String(err.message || err) }); }
  }
  // 视频缩略图（t430 本机 ffmpeg 生成，落在 artifacts/thumbs/<相对路径>.jpg）
  if (route.startsWith('/api/artifacts/thumbs/') && (req.method === 'GET' || req.method === 'HEAD')) {
    let rel = '';
    try { rel = decodeURIComponent(route.slice('/api/artifacts/thumbs/'.length)); } catch { rel = ''; }
    const base = path.join(ARTIFACT_ROOT, 'thumbs');
    const file = path.resolve(base, rel);
    if (!file.startsWith(base + path.sep)) return sendJson(res, 400, { error: '非法路径' });
    if (!serveArtifactFile(req, res, file)) return sendJson(res, 404, { error: '缩略图未生成' });
    return;
  }
  // 历史成品（迁移到 t430 /var/comfyfleet/artifacts/legacy）—— 统一由 serv 提供
  if (route.startsWith('/api/artifacts/legacy/') && (req.method === 'GET' || req.method === 'HEAD')) {
    let rel = '';
    try { rel = decodeURIComponent(route.slice('/api/artifacts/legacy/'.length)); } catch { rel = ''; }
    const base = path.join(ARTIFACT_ROOT, 'legacy');
    const file = path.resolve(base, rel);
    if (!file.startsWith(base + path.sep)) return sendJson(res, 400, { error: '非法路径' });
    if (!serveArtifactFile(req, res, file)) return sendJson(res, 404, { error: '产物不存在（可能还在迁移中）' });
    return;
  }
  // 新式产物路径：/api/artifacts/tasks/<三位编号>-<task_uid>/<文件名>
  if (route.startsWith('/api/artifacts/tasks/') && (req.method === 'GET' || req.method === 'HEAD')) {
    const rest = route.slice('/api/artifacts/tasks/'.length);
    const slash = rest.indexOf('/');
    if (slash <= 0) return sendJson(res, 400, { error: '非法产物路径' });
    let dirName = '', name = '';
    try {
      dirName = decodeURIComponent(rest.slice(0, slash));
      name = decodeURIComponent(rest.slice(slash + 1));
    } catch { return sendJson(res, 400, { error: '非法产物路径' }); }
    if (!/^[\w.\-]+$/.test(dirName)) return sendJson(res, 400, { error: '非法产物路径' });
    name = path.basename(name);
    const base = path.join(ARTIFACT_ROOT, 'tasks', dirName);
    const file = path.join(base, name);
    if (!file.startsWith(base + path.sep)) return sendJson(res, 400, { error: '非法产物路径' });
    if (!serveArtifactFile(req, res, file)) return sendJson(res, 404, { error: '产物不存在' });
    return;
  }
  // Blender 渲染任务产物：/api/artifacts/blender/<YYYYMMDD>-<NNNN>/<文件名>
  if (route.startsWith('/api/artifacts/blender/') && (req.method === 'GET' || req.method === 'HEAD')) {
    const rest = route.slice('/api/artifacts/blender/'.length);
    const slash = rest.indexOf('/');
    if (slash <= 0) return sendJson(res, 400, { error: '非法产物路径' });
    let dirName = '', name = '';
    try {
      dirName = decodeURIComponent(rest.slice(0, slash));
      name = decodeURIComponent(rest.slice(slash + 1));
    } catch { return sendJson(res, 400, { error: '非法产物路径' }); }
    if (!/^[\w.\-]+$/.test(dirName)) return sendJson(res, 400, { error: '非法产物路径' });
    name = path.basename(name);
    const base = path.join(ARTIFACT_ROOT, 'blender', dirName);
    const file = path.join(base, name);
    if (!file.startsWith(base + path.sep)) return sendJson(res, 400, { error: '非法产物路径' });
    if (!serveArtifactFile(req, res, file)) return sendJson(res, 404, { error: '产物不存在' });
    return;
  }
  if (route.startsWith('/api/artifacts/') && (req.method === 'GET' || req.method === 'HEAD')) {
    const m = route.match(/^\/api\/artifacts\/(\d+)\/(.+)$/);
    if (!m) return sendJson(res, 400, { error: '非法产物路径' });
    let name = '';
    try { name = decodeURIComponent(m[2]); } catch { name = m[2]; }
    name = path.basename(name);
    const file = path.join(ARTIFACT_ROOT, m[1], name);
    if (!serveArtifactFile(req, res, file)) return sendJson(res, 404, { error: '产物不存在' });
    return;
  }
  // 让 worker 重新拉一次 /object_info 并上报（ComfyUI 运行期间装了新节点/新模型时用）
  if (route === '/api/worker/refresh-object-info' && req.method === 'POST') {
    const b = await readBody(req).catch(() => ({}));
    const worker = String(b?.worker || '').trim();
    const targets = worker ? [worker] : (monitor.machines || []).map((m) => m.name);
    const out = [];
    for (const wk of targets) {
      try {
        // worker 的端口从配置里取（monitor.machines 存的是机器配置，含 host/port）
        const mc = (monitor.machines || []).find((m) => m.name === wk);
        const port = Number(mc?.port || 9760);
        const resp = await fetch(`http://127.0.0.1:${port}/refresh-object-info`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({}), signal: AbortSignal.timeout(15000),
        });
        out.push({ worker: wk, ok: resp.ok, status: resp.status });
      } catch (err) {
        out.push({ worker: wk, ok: false, error: String(err?.message || err) });
      }
    }
    return sendJson(res, 200, { ok: true, results: out,
      hint: '已触发各 worker 重新探测 /object_info；稍候再查 get_object_info 看 sha256 是否变化' });
  }
  // worker 上报「某实例的显卡被 Blender 等外部渲染进程占用」→ 记录下来，派单时避开这张卡
  if (route === '/api/worker/gpu-state' && req.method === 'POST') {
    const b = await readBody(req);
    const worker = String(b?.worker || '').trim();
    const items = Array.isArray(b?.items) ? b.items : [];
    if (!worker) return sendJson(res, 400, { ok: false, error: '缺少 worker' });
    try {
      const saved = await taskStore.recordWorkerGpuStates(worker, items);
      const busyList = saved.filter((x) => x.busy).map((x) => `${x.instance}(${x.reason || 'busy'})`);
      return sendJson(res, 200, { ok: true, saved: saved.length, busy: busyList });
    } catch (err) {
      return sendJson(res, 500, { error: `记录显卡占用状态失败：${String(err)}` });
    }
  }
  if (route === '/api/worker/queue-claim' && req.method === 'POST') {
    const b = await readBody(req);
    try {
      // 三卡角色：短任务固定给 4060；4060 忙/离线时，大卡（4070/5060ti）才允许溢出接短任务
      const instNow = String(b?.instance || '');
      let allowOverflow4060 = 0;
      if (instNow && instNow !== '4060') {
        let f4060 = null;
        for (const m of monitor.machines) {
          const d = monitor.latest.get(m.name);
          for (const c of (d && d.comfy) || []) {
            if (c && c.name === '4060') f4060 = { m, c };
          }
        }
        const online4060 = !!(f4060 && f4060.c.online !== false && monitor.online.get(f4060.m.name) !== false);
        const busy4060 = !!(f4060 && (f4060.c.current
          || (f4060.c.queue_running || []).length || (f4060.c.queue_pending || []).length));
        allowOverflow4060 = (!online4060 || busy4060) ? 1 : 0;
      }
      const inst = String(b?.instance || '');
      // 显卡被外部渲染进程（Blender）占用 → 不派活（worker 侧也会拦，这里是兜底）
      if (await taskStore.workerGpuBusy(b?.worker || '', inst)) {
        return sendJson(res, 200, { task: null, gpu_busy: true, reason: '显卡被外部渲染进程占用' });
      }
      // 视频派不派给 4060 改由「交付时间优先」的 ETA 比较决定（见 store._pickDispatchCandidate）
      const excludeVideoKinds = false;
      const bigGpuOnline = _bigGpuOnlineMap();
      const bigGpuBusy = _bigGpuBusyMap();
      const task = await taskStore.claimQueueTask(b?.worker || '', inst, { allowOverflow4060, excludeVideoKinds, bigGpuOnline, bigGpuBusy });
      if (!task) return sendJson(res, 200, { task: null });
      // 参考素材附件：直接取任务记录里的 attachments（上传时已登记），worker 领到后拉取到本机 input 目录
      return sendJson(res, 200, { task: { id: task.id, prompt: task.prompt, prompt_json: task.prompt_json,
        instance: task.instance, attempts: task.attempts, max_attempts: task.max_attempts,
        attachments: task.attachments || [] } });
    } catch (err) { return sendJson(res, 500, { error: `领取任务失败：${String(err)}` }); }
  }
  // 推送式调度：worker 上报「本机某实例的显卡闲置 + 型号/显存」→ serv 匹配并锁定任务后随响应下发
  if (route === '/api/worker/idle-report' && req.method === 'POST') {
    const b = await readBody(req);
    const worker = String(b?.worker || '').trim();
    const inst = String(b?.instance || '').trim();
    if (!worker || !inst) return sendJson(res, 400, { ok: false, error: '缺少 worker 或 instance' });
    const gpuModel = String(b?.gpu_model || '').trim();
    const vramGb = Number(b?.vram_gb) || 0;
    try {
      await taskStore.workerIdleReport(worker, {
        instance: inst, gpu_model: gpuModel, vram_gb: vramGb,
        cuda: b?.cuda, port: b?.port, at: Date.now(),
      });
    } catch { /* 上报记录失败不挡派发 */ }
    let task = null;
    try {
      // 显卡被外部渲染进程（Blender）占用 → 不派活（worker 侧也会拦，这里是兜底）
      if (await taskStore.workerGpuBusy(worker, inst)) {
        return sendJson(res, 200, { ok: true, task: null, gpu_busy: true, reason: '显卡被外部渲染进程占用' });
      }
      // 视频派不派给 4060 改由「交付时间优先」的 ETA 比较决定（见 store._pickDispatchCandidate）
      const excludeVideoKinds = false;
      const bigGpuOnline = _bigGpuOnlineMap();
      const bigGpuBusy = _bigGpuBusyMap();
      task = await taskStore.dispatchTaskToIdle(worker, inst, {
        gpu_model: gpuModel, vram_gb: vramGb,
        allowOverflow4060: _allowOverflow4060(inst),
        excludeVideoKinds,
        bigGpuOnline,
        bigGpuBusy,
      });
    } catch (err) { return sendJson(res, 500, { ok: false, error: `派发失败：${String(err)}` }); }
    if (!task) return sendJson(res, 200, { ok: true, task: null });
    pushLog(`→ 派发任务 ${taskNoLabel(task)}「${task.title || ''}」给 ${worker}/${inst}（${gpuModel || 'GPU'} ${vramGb || '?'}G）`);
    return sendJson(res, 200, { ok: true, task: { id: task.id, task_no: task.task_no,
      number: task.number || String(task.task_no || 0).padStart(3, '0'),
      prompt: task.prompt, prompt_json: task.prompt_json,
      instance: task.instance, attempts: task.attempts, max_attempts: task.max_attempts,
      attachments: task.attachments || [] } });
  }
  // worker 对账显卡排队任务：serv 认识哪些 prompt（不存在 = 绕过队列直提的 → worker 删掉）
  // 这是 worker 主动认领（idle-report）之外的**对账**通道，两者都在用。
  if (route === '/api/worker/queue-known' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try {
      const ids = (u.searchParams.get('ids') || '').split(',').map((x) => x.trim()).filter(Boolean);
      return sendJson(res, 200, { known: await taskStore.queueTasksByPromptIds(
        ids, u.searchParams.get('worker') || '', u.searchParams.get('instance') || '') });
    } catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  // worker 轮询取消指令（撤回链条：serv 下发 → worker 到 ComfyUI 现场中断/删排队）
  if (route === '/api/worker/cancel-commands' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try { return sendJson(res, 200, { commands: await taskStore.listCancelCommands(u.searchParams.get('worker') || '') }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  if (route === '/api/worker/cancel-commands/status' && req.method === 'POST') {
    const b = await readBody(req);
    try { await taskStore.updateCancelCommand(b?.id, b?.status || 'done', b?.message || ''); return sendJson(res, 200, { ok: true }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  if (route === '/api/worker/queue-recover' && req.method === 'POST') {
    const b = await readBody(req);
    try {
      const n = await taskStore.recoverWorkerQueueTasks(b?.worker || '');
      return sendJson(res, 200, { ok: true, recovered: n });
    } catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  if (route === '/api/worker/queue-progress' && req.method === 'POST') {
    const b = await readBody(req);
    try {
      const t = await taskStore.getQueueTask(b?.task_id);
      if (!t) return sendJson(res, 404, { error: '任务不存在' });
      await taskStore.updateQueueProgress(b.task_id, { comfy_prompt_id: b?.comfy_prompt_id, message: b?.message });
      // 启动不通知提交对话（只更新状态）；结束/失败/撤回才通知
      return sendJson(res, 200, { ok: true });
    } catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }

  // ── 通用 jobs（job-mcp 任务提交 / 查询 / 取消 / 回调） ──
  // job-mcp 启动时调用：回收上一次 job-mcp 进程中断遗留的 running job
  // 三个 serv 执行对话（11/12/13-serv任务N）登记/查询
  if (route === '/api/job-sessions' && req.method === 'GET') {
    try { return sendJson(res, 200, { slots: await taskStore.listJobSessions() }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  if (route === '/api/job-sessions' && req.method === 'POST') {
    const b = await readBody(req);
    try { return sendJson(res, 200, { ok: true, slots: await taskStore.setJobSessions(b?.slots || []) }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  if (route.startsWith('/api/jobs/') && route.endsWith('/assign') && req.method === 'POST') {
    const id = Number(route.slice('/api/jobs/'.length, -'/assign'.length));
    const b = await readBody(req);
    try { await taskStore.setJobSlot(id, b?.slot || '', b?.session || ''); return sendJson(res, 200, { ok: true }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  if (route.startsWith('/api/jobs/') && route.endsWith('/wake-claim') && req.method === 'POST') {
    const id = Number(route.slice('/api/jobs/'.length, -'/wake-claim'.length));
    try { return sendJson(res, 200, { ok: true, claimed: await taskStore.claimJobWake(id) }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  if (route.startsWith('/api/jobs/') && route.endsWith('/wake') && req.method === 'POST') {
    const id = Number(route.slice('/api/jobs/'.length, -'/wake'.length));
    const b = await readBody(req);
    try {
      await taskStore.setJobWake(id, { ok: b?.ok === true, detail: b?.detail || '' });
      return sendJson(res, 200, { ok: true });
    } catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  if (route === '/api/jobs/recover' && req.method === 'POST') {
    const b = await readBody(req);
    try {
      const n = await taskStore.recoverRunningJobs(b?.reason || 'job-mcp 重启中断，请重新提交');
      return sendJson(res, 200, { ok: true, recovered: n });
    } catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  if (route === '/api/jobs' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try {
      return sendJson(res, 200, { jobs: await taskStore.listJobs(u.searchParams.get('limit') || 20, u.searchParams.get('status') || '') });
    } catch (err) { return sendJson(res, 500, { error: `jobs 读取失败：${String(err)}` }); }
  }
  if (route === '/api/jobs' && req.method === 'POST') {
    const b = await readBody(req);
    const desc = String(b?.description || '').trim();
    if (!desc) return sendJson(res, 400, { error: '缺少 description（任务内容）' });
    // 拒绝旧直提方式（绕过队列的 cf run / 直接 POST /prompt）——生成任务必须走队列
    const legacyDirect = /bin\/cf\.js\s+run|\bcf\.js\s+run|\bcf\s+run\s+\S*jobs\/|POST\s+[^\n]*\/prompt\b/i
      .test(`${b?.title || ''}\n${desc}`);
    if (legacyDirect && (b?.kind || 'task') === 'task') {
      return sendJson(res, 400, { error: '已废弃的直提方式（cf run / 直接 POST /prompt）：生成任务请改用 submit_task 或 POST /api/queue-tasks（prompt / target_instance / title）' });
    }
    try {
      const job = await taskStore.createJob({
        kind: b?.kind || 'task', title: b?.title || '', description: desc,
        payload: b?.payload || {}, source: b?.source || 'api',
        worker: b?.worker || '', instance: b?.instance || '', prompt_id: b?.prompt_id || '',
        conversation_id: b?.conversation_id || '',
      });
      const full = await taskStore.getJob(job.id);
      const ok = await fixer.triggerJob(full);
      return sendJson(res, 200, { ok: true, id: job.id, job_no: job.job_no, status: 'pending', dispatched: ok });
    } catch (err) { return sendJson(res, 500, { error: `job 创建失败：${String(err)}` }); }
  }
  if (route.startsWith('/api/jobs/') && req.method === 'GET') {
    const id = Number(route.slice('/api/jobs/'.length));
    try {
      const job = await taskStore.getJob(id);
      if (!job) return sendJson(res, 404, { error: 'job 不存在' });
      return sendJson(res, 200, job);
    } catch (err) { return sendJson(res, 500, { error: `job 读取失败：${String(err)}` }); }
  }
  if (route.startsWith('/api/jobs/') && route.endsWith('/status') && req.method === 'POST') {
    const id = Number(route.slice('/api/jobs/'.length, -'/status'.length));
    const b = await readBody(req);
    try {
      const job = await taskStore.getJob(id);
      if (!job) return sendJson(res, 404, { error: 'job 不存在' });
      if (job.status === 'cancelled') return sendJson(res, 200, { ok: true, ignored: true });
      await taskStore.updateJobStatus(id, String(b?.status || 'running'), { session: b?.session });
      // job 开始不通知提交对话（只更新状态）；结束时才通知
      return sendJson(res, 200, { ok: true });
    } catch (err) { return sendJson(res, 500, { error: `job 状态更新失败：${String(err)}` }); }
  }
  if (route.startsWith('/api/jobs/') && route.endsWith('/result') && req.method === 'POST') {
    const id = Number(route.slice('/api/jobs/'.length, -'/result'.length));
    const b = await readBody(req);
    try {
      const job = await taskStore.getJob(id);
      if (!job) return sendJson(res, 404, { error: 'job 不存在' });
      let ok = b?.ok === true;
      let summary = String(b?.summary || '').slice(0, 600);
      let deliverableError = '';
      // 「已完成」必须有实物：job 如果提交了 ComfyUI prompt 但没有任何产物记录 → 不算完成
      if (ok && job.kind === 'task') {
        const pids = [...new Set(`${summary} ${job.description || ''}`.match(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/g) || [])];
        if (pids.length) {
          const map = await taskStore.promptOutputsMap(pids);
          const hasOut = pids.some((pid) => (map[pid] || 0) > 0);
          if (!hasOut) { ok = false; deliverableError = '未产生产物：只提交了 prompt，未等生成完成/无产物记录'; }
        }
      }
      if (deliverableError) summary = `${summary}\n${deliverableError}`.slice(0, 600);
      // provider 临时故障（认证/限流）→ 标 pending 等重试，不记 failed。
      // 这类失败不是「修不好」，而是模型服务临时不可用；记 failed 会永久丢掉重试机会
      // （实测 2026-12-23：job#9009 撞 401 access_rejected、job#9010 撞 429 RATE_LIMIT）。
      const providerFault = b?.provider_fault === true;
      if (job.status === 'cancelled') {
        await taskStore.updateJobStatus(id, 'cancelled', { result: summary, session: b?.session });
      } else if (providerFault) {
        await taskStore.updateJobStatus(id, 'pending', {
          result: summary, error: `provider 临时故障（认证/限流），待重试：${summary}`,
          session: b?.session });
      } else {
        await taskStore.updateJobStatus(id, ok ? 'done' : 'failed', {
          result: summary, error: ok ? undefined : (deliverableError || summary), session: b?.session });
      }
      // job 完成后按结果/描述里的 prompt_id 挂接产物（预览产物按钮用）
      taskStore.attachJobArtifactsByText(id, `${summary} ${job.description || ''}`).catch(() => {});
      if (job.payload?.incident_id) {
        // provider 故障 → 故障单保持 fixing（等重试），不置 failed
        const incStatus = ok ? 'fixed' : (providerFault ? 'fixing' : 'failed');
        await taskStore.setIncidentStatus(job.payload.incident_id, incStatus, {
          summary, session: b?.session }).catch(() => {});
      }
      if (job.payload?.event_id) {
        await taskStore.updateComfyServiceEvent(job.payload.event_id, {
          status: ok ? 'fixed' : 'failed', error: ok ? undefined : summary }).catch(() => {});
      }
      return sendJson(res, 200, { ok: true });
    } catch (err) { return sendJson(res, 500, { error: `job 结果写入失败：${String(err)}` }); }
  }
  if (route.startsWith('/api/jobs/') && route.endsWith('/cancel') && req.method === 'POST') {
    const id = Number(route.slice('/api/jobs/'.length, -'/cancel'.length));
    try {
      const job = await taskStore.getJob(id);
      if (!job) return sendJson(res, 404, { error: 'job 不存在' });
      if (['done', 'failed', 'cancelled'].includes(job.status)) {
        return sendJson(res, 200, { ok: true, status: job.status });
      }
      await fixer.cancelJobMcp(id).catch(() => {});
      await taskStore.updateJobStatus(id, 'cancelled', { result: '已取消' });
      if (job.payload?.incident_id) {
        await taskStore.setIncidentStatus(job.payload.incident_id, 'failed', { summary: '已取消' }).catch(() => {});
      }
      return sendJson(res, 200, { ok: true, status: 'cancelled' });
    } catch (err) { return sendJson(res, 500, { error: `job 取消失败：${String(err)}` }); }
  }

  // ── ComfyUI 启动参数版本 & 重启指令（2026-12-20）──
  if (route === '/api/comfy-launch-configs' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try {
      const configs = await taskStore.listLaunchConfigs(
        u.searchParams.get('worker') || '', u.searchParams.get('instance') || '');
      return sendJson(res, 200, { configs });
    } catch (err) { return sendJson(res, 500, { error: `启动参数读取失败：${String(err)}` }); }
  }
  if (route === '/api/comfy-launch-configs' && req.method === 'POST') {
    const b = await readBody(req);
    try {
      const id = await taskStore.saveLaunchConfig(b || {});
      return sendJson(res, 200, { ok: true, id });
    } catch (err) { return sendJson(res, 400, { error: String(err.message || err) }); }
  }
  if (route === '/api/comfy-launch-configs/activate' && req.method === 'POST') {
    const b = await readBody(req);
    try { return sendJson(res, 200, { ok: true, ...(await taskStore.activateLaunchConfig(b?.id)) }); }
    catch (err) { return sendJson(res, 400, { error: String(err.message || err) }); }
  }
  // web 提交重启申请：serv 生成 pending 指令，worker 轮询领取后执行并回报状态
  if (route === '/api/comfy-instance/restart' && req.method === 'POST') {
    const b = await readBody(req);
    try { const cmd = await taskStore.createRestartCommand(b || {}); return sendJson(res, 200, { ok: true, ...cmd }); }
    catch (err) { return sendJson(res, 400, { error: String(err.message || err) }); }
  }
  if (route === '/api/comfy-restart-commands' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try {
      const commands = await taskStore.listRestartCommands(
        u.searchParams.get('worker') || '', u.searchParams.get('limit') || 20);
      return sendJson(res, 200, { commands });
    } catch (err) { return sendJson(res, 500, { error: `重启指令读取失败：${String(err)}` }); }
  }
  // worker 轮询待执行指令（pending → sent）
  if (route === '/api/worker/commands' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try { return sendJson(res, 200, { commands: await taskStore.takePendingCommands(u.searchParams.get('worker') || '') }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  // worker 上报指令执行状态：running / done / failed
  if (route === '/api/worker/commands/status' && req.method === 'POST') {
    const b = await readBody(req);
    try { await taskStore.updateCommandStatus(b?.id, b?.status, b?.message); return sendJson(res, 200, { ok: true }); }
    catch (err) { return sendJson(res, 400, { error: String(err.message || err) }); }
  }

  if (route.startsWith('/api/machines')) {
    const url = new URL(req.url, 'http://x');
    const parts = route.split('/').filter(Boolean); // ['api','machines',name?,sub?]
    const name = parts[2] ? decodeURIComponent(parts[2]) : '';
    const sub = parts[3] || '';
    const minutes = Math.max(1, Math.min(7 * 24 * 60, Number(url.searchParams.get('minutes')) || 60));
    const metric = url.searchParams.get('metric') || '';

    // GET /api/machines —— 机器清单 + 每台的最新状态摘要
    if (!name && req.method === 'GET') {
      const snap = monitor.snapshot();
      return sendJson(res, 200, {
        at: snap.at,
        count: snap.machines.length,
        machines: snap.machines.map((m) => monitor.summary(m)),
      });
    }

    const machine = monitor.machines.find((m) => m.name === name);
    if (!machine) return sendJson(res, 404, { error: `没有这台机器：${name}` });

    // GET /api/machines/:name/output —— 代理产物文件（图片/视频/音频）
    // 产物只有 worker 那边的 ComfyUI 能取到，服务端只做转发：
    // 浏览器 → serv(:8787) → worker(:9760) → ComfyUI(:8188/8189) 的 /view。
    if (sub === 'output' && req.method === 'GET') {
      const qs = url.searchParams.toString();
      try {
        // ⚠ 视频拖动时间轴靠 HTTP Range —— 浏览器 seek 时的 Range 头
        // 必须一路透传到 ComfyUI，206/Content-Range 也要原样返回。
        const range = req.headers.range;
        const resp = await fetch(`${machine.url.replace(/\/$/, '')}/output?${qs}`, {
          signal: AbortSignal.timeout(90000),
          headers: range ? { Range: range } : undefined,
        });
        if (!resp.ok) {
          // 206 是正常的部分内容，别当成错误
          if (resp.status !== 206) {
            return sendJson(res, resp.status, { error: `产物读取失败：HTTP ${resp.status}` });
          }
        }
        const body = Buffer.from(await resp.arrayBuffer());
        const headers = {
          'Content-Type': resp.headers.get('content-type') || 'application/octet-stream',
          'Content-Length': body.length,
          'Cache-Control': 'public, max-age=3600',
          'Accept-Ranges': 'bytes',
        };
        for (const key of ['content-range', 'etag', 'last-modified']) {
          const value = resp.headers.get(key);
          if (value) headers[key] = value;
        }
        res.writeHead(resp.status, headers);
        return res.end(body);
      } catch (err) {
        return sendJson(res, 502, { error: `产物代理失败：${String(err)}` });
      }
    }

    // GET /api/machines/:name —— 单台完整快照
    if (!sub && req.method === 'GET') {
      const data = monitor.latest.get(name);
      if (!data) return sendJson(res, 503, { error: '还没有采集到数据', machine: name });
      await enrichMachineWithServEta(data);
      return sendJson(res, 200, data);
    }

    // GET /api/machines/:name/metrics —— 主机与 GPU 指标
    if (sub === 'metrics' && req.method === 'GET') {
      const data = monitor.latest.get(name);
      if (!data) return sendJson(res, 503, { error: '还没有采集到数据', machine: name });
      return sendJson(res, 200, {
        at: data.at,
        machine: name,
        host: data.host || {},
        gpus: data.gpus || [],
      });
    }

    // GET /api/machines/:name/tasks —— ComfyUI 执行任务与 ETA
    if (sub === 'tasks' && req.method === 'GET') {
      const data = monitor.latest.get(name);
      await enrichMachineWithServEta(data);
      const comfy = data?.comfy || [];
      return sendJson(res, 200, {
        at: data?.at || Date.now(),
        machine: name,
        instances: comfy.map((c) => ({
          name: c.name,
          url: c.url,
          online: c.online,
          version: c.version,
          current: c.current,
          eta: c.eta,
          total_nodes: c.total_nodes,
          nodes_done: c.nodes_done,
        })),
      });
    }

    // GET /api/machines/:name/queue —— 各实例的队列
    if (sub === 'queue' && req.method === 'GET') {
      const data = monitor.latest.get(name);
      const instances = (data?.comfy || []).map((c) => ({
        name: c.name,
        running: c.queue_running || [],
        pending: c.queue_pending || [],
      }));
      return sendJson(res, 200, { at: data?.at || Date.now(), machine: name, instances });
    }

    // GET /api/machines/:name/services —— 机器上的其他服务（speech 等）
    if (sub === 'services' && req.method === 'GET') {
      const data = monitor.latest.get(name);
      return sendJson(res, 200, {
        at: data?.at || Date.now(),
        machine: name,
        speech: null, // 旧 speech 服务已下线（TTS/ASR 迁到 ComfyUI，其余工具并入 job-mcp）
      });
    }

    // GET /api/machines/:name/history —— 历史曲线
    //   ?minutes=60            时间范围
    //   ?metric=cpu,mem        指定指标（不给则返回全部）
    if (sub === 'history' && req.method === 'GET') {
      // 合并 worker 落盘的历史 —— 服务端内存里的时序重启后会清空，
      // worker 那边按小时落盘保留 7 天，合并后曲线才有完整的一小时。
      const points = await mergeWorkerHistory(name, minutes, monitor.series(name, minutes));
      // 带上请求的时间范围 —— 前端要按这个范围画坐标轴，
      // 数据不足的部分留白，而不是把轴缩到数据实际范围。
      const now = Date.now();
      // 请求范围：从 minutes 分钟前到现在
      const from = now - minutes * 60 * 1000;
      const range = { from, to: now, minutes };
      if (metric) {
        const keys = metric.split(',').map((k) => k.trim()).filter(Boolean);
        return sendJson(res, 200, {
          machine: name, minutes, metric: keys, ...range,
          points: points.map((p) => {
            const out = { t: p.t };
            for (const k of keys) out[k] = p[k] ?? null;
            return out;
          }),
        });
      }
      return sendJson(res, 200, { machine: name, minutes, ...range, points });
    }

    // POST /api/machines/:name/refresh —— 立刻拉一次该 worker
    if (sub === 'refresh' && req.method === 'POST') {
      const data = await monitor.pollOne(machine);
      return sendJson(res, 200, data);
    }

    // POST /api/machines/:name/rerun —— 重跑一条失败的任务。
    // ⚠ 这是 serv 唯一会往 ComfyUI 队列写东西的接口（经 worker 转发 POST /prompt），
    // 只在用户在看板上点了「重跑」按钮时调用，不会自动重试。
    if (sub === 'rerun' && req.method === 'POST') {
      const body = await readBody(req);
      const promptId = String(body?.prompt_id || '').trim();
      if (!promptId) return sendJson(res, 400, { error: '缺少 prompt_id' });
      try {
        const resp = await fetch(`${machine.url.replace(/\/$/, '')}/rerun`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ prompt_id: promptId }),
          signal: AbortSignal.timeout(60000),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          return sendJson(res, resp.status, { error: data.error || `重跑失败：HTTP ${resp.status}` });
        }
        // 重跑成功后把原失败记录在数据库里标成已处理（不再进失败列表）
        try { await taskStore.dismiss(promptId); } catch { /* 库暂不可用时前端仍可用 */ }
        return sendJson(res, 200, data);
      } catch (err) {
        return sendJson(res, 502, { error: `重跑失败：${String(err)}` });
      }
    }

    // POST /api/machines/:name/dismiss —— 把一条失败任务标成「放弃」。
    // 任务管理在 serv：直接改 MySQL 的 dismissed 标记（不再问 worker）。
    if (sub === 'dismiss' && req.method === 'POST') {
      const body = await readBody(req);
      const promptId = String(body?.prompt_id || '').trim();
      if (!promptId) return sendJson(res, 400, { error: '缺少 prompt_id' });
      try {
        await taskStore.dismiss(promptId);
        return sendJson(res, 200, { ok: true, prompt_id: promptId });
      } catch (err) {
        return sendJson(res, 500, { error: `放弃失败：${String(err)}` });
      }
    }
  }

  // GET /api/workers —— worker 清单 + 连接登记（主机标识/主机名/IP/版本/更新状态）
  // ComfyUI /object_info 上报（worker 探测）与查询（MCP 同步）
  if (route === '/api/worker/object-info' && req.method === 'POST') {
    const b = await readBody(req, 64 * 1024 * 1024);
    try {
      // 校验：同名实例是不是属于另一台主机（按 /etc/machine-id 派生的 host_id 判定）。
      // 新加主机 / 给现有主机加实例都自然放行 —— 不按 worker 名硬记实例清单。
      try {
        const bind = await taskStore.checkWorkerInstanceBinding(b?.worker, b?.instance, b?.host_id);
        if (!bind.ok) {
          return sendJson(res, 409, { error: `object_info 上报的实例归属不合法：${bind.reason}` });
        }
      } catch (err) {
        console.log('[object-info] 归属校验异常:', String(err));
      }
      const rec = await taskStore.saveComfyObjectInfo(b || {});
      if (rec.changed) {
        const full = await taskStore.getComfyObjectInfo(rec.worker, rec.instance);
        notifyMcpObjectInfo(full || rec);
      }
      return sendJson(res, 200, { ok: true, changed: rec.changed, sha256: rec.sha256, fetched_at: rec.fetched_at });
    } catch (err) { return sendJson(res, 400, { ok: false, error: String(err) }); }
  }
  if (route === '/api/object-info/history' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    try {
      const items = await taskStore.listComfyObjectInfoHistory(
        (u.searchParams.get('worker') || '').trim(),
        (u.searchParams.get('instance') || '').trim(),
        u.searchParams.get('limit') || 50);
      return sendJson(res, 200, { ok: true, count: items.length, items });
    } catch (err) {
      return sendJson(res, 500, { ok: false, error: String(err?.message || err) });
    }
  }
  if (route === '/api/object-info/index' && req.method === 'GET') {
    try { return sendJson(res, 200, { items: await taskStore.listComfyObjectInfoIndex() }); }
    catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  if (route === '/api/object-info' && req.method === 'GET') {
    const u = new URL(req.url, 'http://x');
    const worker = (u.searchParams.get('worker') || '').trim();
    const instance = (u.searchParams.get('instance') || '').trim();
    try {
      if (worker && instance) {
        const rec = await taskStore.getComfyObjectInfo(worker, instance);
        if (!rec) return sendJson(res, 404, { error: `暂无 object_info：${worker}/${instance}` });
        return sendJson(res, 200, rec);
      }
      return sendJson(res, 200, { items: await taskStore.listComfyObjectInfoIndex() });
    } catch (err) { return sendJson(res, 500, { error: String(err) }); }
  }
  // MCP 对外规约文档（版本化、可单独更新；改文档无需重发 MCP/重启 serv）
  if (route === '/api/rules' && req.method === 'GET') {
    return sendJson(res, 200, readRulesDoc());
  }
  if (route === '/api/rules' && req.method === 'PUT') {
    const b = await readBody(req).catch(() => ({}));
    const content = String(b?.content || '');
    const version = String(b?.version || '').trim();
    if (!content.trim() || !version) return sendJson(res, 400, { ok: false, error: '需要 version 与 content' });
    try {
      const doc = writeRulesDoc(version, String(b?.updated_at || new Date().toISOString()), content);
      return sendJson(res, 200, { ok: true, ...doc });
    } catch (err) { return sendJson(res, 500, { ok: false, error: String(err) }); }
  }
  if (route === '/api/workers' && req.method === 'GET') {
    let connections = [];
    let events = [];
    try { connections = await taskStore.queryWorkers(); } catch { /* 库不可用就不带连接信息 */ }
    try { events = await taskStore.queryWorkerEvents(20); } catch { /* 同上 */ }
    return sendJson(res, 200, { workers: monitor.machines, connections, events });
  }

  // GET /api/outputs —— 历史产物列表（分页）
  // 「最近完成」只显示最近 20 条，更早的产物靠这个接口翻页看。
  // 数据源是任务档案里的 comfy_history.outputs —— 档案永久保存，
  // 所以这里能翻到 worker 重启之前、几个月前的产物。
  // POST /api/task-records —— worker 上报任务完成档案（入库 MySQL）。
  // 任务管理在 serv：所有任务记录统一在这里留存，多个 worker 也能汇总。
  if (route === '/api/task-records' && req.method === 'POST') {
    const body = await readBody(req, 64 * 1024 * 1024);
    const worker = String(body?.worker || '').trim() || '?';
    const rec = body?.record;
    if (!rec || typeof rec !== 'object' || !rec.prompt_id) {
      return sendJson(res, 400, { error: '缺少 record（含 prompt_id）' });
    }
    try {
      await taskStore.upsertRecord(worker, rec, body?.dismissed === true);
    } catch (err) {
      return sendJson(res, 500, { error: `任务入库失败：${String(err)}` });
    }
    // ComfyUI 报错 → 记一条错误事件 → 建一个 kind=comfy-fix 的 job → 交给 job-mcp（DSH goal 模式修复）
    if (rec?.comfy_history?.status?.status_str === 'error') {
      try {
        const msgs = rec.comfy_history.status.messages || [];
        let errText = '';
        let interrupted = false;
        for (const ev of msgs) {
          if (!Array.isArray(ev)) continue;
          if (ev[0] === 'execution_interrupted') interrupted = true;
          if (ev[0] === 'execution_error') {
            errText = `${ev[1]?.node_type || ''}：${ev[1]?.exception_message || ''}`.slice(0, 700);
            break;
          }
        }
        // 被主动中断（撤回/取消/重启）不是程序错误：不记报错事件、不建报错修复 job
        if (interrupted && !errText) {
          return sendJson(res, 200, { ok: true, prompt_id: rec.prompt_id, interrupted: true });
        }
        if (!errText) errText = 'ComfyUI 任务执行失败';
        const inc = await taskStore.recordErrorIncident({
          worker, instance: rec.instance || '', prompt_id: rec.prompt_id, error: errText,
        });
        if (inc.isNew) {
          try { await taskStore.setIncidentStatus(inc.id, 'fixing'); } catch { /* ignore */ }
          // ⚡ 确定性修复快路径：已知故障（缺 Python 模块这类）直接在 worker 上修，
          // 不经过 LLM —— provider 限流/认证失败时 LLM 修不了，但 pip 装个模块不受影响。
          let det = null;
          try {
            det = await callWorkerDeterministicFix(worker, rec.instance || '', errText);
          } catch (err) {
            console.log('[det-fix] 确定性修复调用异常:', String(err?.message || err));
          }
          if (det && det.handled && det.ok) {
            // 修好了：记 fixed，不再建 LLM job
            await taskStore.setIncidentStatus(inc.id, 'fixed', {
              summary: `确定性修复成功：${det.action || ''} ${String(det.detail || '').slice(0, 300)}` });
            console.log(`[det-fix] ${worker}/${rec.instance} 确定性修复成功：${det.action}`);
            return sendJson(res, 200, { ok: true, prompt_id: rec.prompt_id, deterministic_fix: det });
          }
          if (det && det.handled && !det.ok) {
            // 试过但没成 → 记下，继续走 LLM 兜底
            console.log(`[det-fix] ${worker}/${rec.instance} 确定性修复未成功：${String(det.detail || '').slice(0, 200)}`);
            await taskStore.setIncidentStatus(inc.id, 'fixing', {
              summary: `确定性修复未成功（${det.action || ''}）：${String(det.detail || '').slice(0, 300)}` });
          }
          const job = await taskStore.createJob({
            kind: 'comfy-fix',
            title: `ComfyUI 报错修复（${rec.instance || ''}）`,
            description: `ComfyUI 任务报错，请用 goal 模式定位并修复：\n- worker: ${worker}\n- 实例: ${rec.instance || ''}\n- prompt_id: ${rec.prompt_id}\n- 报错: ${errText}`,
            payload: { incident_id: inc.id, worker, instance: rec.instance || '', prompt_id: rec.prompt_id, error: errText },
            source: 'comfy-error', worker, instance: rec.instance || '', prompt_id: rec.prompt_id,
          });
          // ⚠ 必须把完整 job（含 description/title/payload）交给 job-mcp ——
          // createJob 只返回 {id, status}，直接传会导致任务内容为空（实测踩过）
          const fullJob = await taskStore.getJob(job.id);
          fixer.triggerJob(fullJob).then((ok) => {
            if (!ok) return;
          }).catch(() => {});
        }
      } catch { /* 事件记录失败不影响任务入库 */ }
    }
    return sendJson(res, 200, { ok: true, prompt_id: rec.prompt_id });
  }

  // GET /api/outputs —— 历史产物列表（分页）。读 serv 的 MySQL（任务管理在 serv）。
  if (route === '/api/outputs' && req.method === 'GET') {
    const url = new URL(req.url, 'http://x');
    const limit = Math.max(1, Math.min(50, Number(url.searchParams.get('limit')) || 20));
    const offset = Math.max(0, Number(url.searchParams.get('offset')) || 0);
    try {
      const { total, items } = await taskStore.queryOutputs(limit, offset);
      return sendJson(res, 200, { total, limit, offset, items });
    } catch (err) {
      return sendJson(res, 500, { error: `产物列表读取失败：${String(err)}` });
    }
  }

  // GET /api/failures —— 最近失败的任务。
  // 之前失败是「无声无息」的：档案里有 error 记录，但看板只看 outputs，
  // 用户既看不到失败、也不知道原因。这里把 error 记录列出来，
  // 前端在「任务」页显示，并可一键重跑（POST .../rerun）。
  if (route === '/api/failures' && req.method === 'GET') {
    const limit = Math.max(1, Math.min(100, Number(new URL(req.url, 'http://x').searchParams.get('limit')) || 20));
    try {
      const { total, items } = await taskStore.queryFailures(limit);
      return sendJson(res, 200, { total, items });
    } catch (err) {
      return sendJson(res, 500, { error: `失败列表读取失败：${String(err)}` });
    }
  }

  // GET /api/tasks —— 任务档案（读 serv 的 MySQL，不再问 worker 本地档案）
  if (route === '/api/tasks' && req.method === 'GET') {
    const url = new URL(req.url, 'http://x');
    const limit = Math.max(1, Math.min(500, Number(url.searchParams.get('limit')) || 100));
    const instance = url.searchParams.get('instance') || '';
    try {
      return sendJson(res, 200, await taskStore.listRecords(limit, instance));
    } catch (err) {
      return sendJson(res, 500, { error: `任务档案读取失败：${String(err)}` });
    }
  }

  // GET /api/tasks/phases —— 各阶段耗时统计（从 serv 的 MySQL 档案算）
  if (route === '/api/tasks/phases' && req.method === 'GET') {
    try {
      return sendJson(res, 200, await taskStore.phaseStats(200));
    } catch (err) {
      return sendJson(res, 500, { error: `阶段统计读取失败：${String(err)}` });
    }
  }

  /**
   * 把 worker 落盘的历史合并进曲线数据。
   *
   * 服务端的内存时序在重启后会清空（容器一重启就没了），
   * 但 worker 那边按小时落了盘、保留 7 天。
   * 合并后曲线能画出服务重启之前的数据。
   */
  async function mergeWorkerHistory(machine, minutes, livePoints) {
    const machineInfo = monitor.machines.find((m) => m.name === machine);
    if (!machineInfo) return livePoints;
    let diskPoints = [];
    try {
      const url = `${machineInfo.url.replace(/\/$/, '')}/history?minutes=${minutes}`;
      // 超时给足 —— 历史点多时 JSON 有几百 KB，8 秒容易不够
      const resp = await fetch(url, { signal: AbortSignal.timeout(20000) });
      if (resp.ok) {
        const data = await resp.json();
        diskPoints = data.points || [];
      }
    } catch {
      // worker 不可达就用内存里的
    }
    if (!diskPoints.length) return livePoints;

    // 按时间戳合并，同一时刻以内存数据为准
    const map = new Map();
    for (const p of diskPoints) map.set(p.t, p);
    for (const p of livePoints) map.set(p.t, { ...(map.get(p.t) || {}), ...p });
    return [...map.values()].sort((a, b) => a.t - b.t);
  }

  // GET /api/health —— 服务自身健康
  if (route === '/api/health' && req.method === 'GET') {
    return sendJson(res, 200, {
      ok: true,
      uptime_s: Math.round(process.uptime()),
      workers: monitor.machines.length,
      online: monitor.machines.filter((m) => monitor.online.get(m.name) !== false).length,
      at: Date.now(),
    });
  }

  if (route === '/api/zombie') {
    // 僵尸任务：GET 只查看，POST 顺手清掉。
    // 「僵尸」= ComfyFleet 没在追踪、并且在队列里卡住不动超过阈值的 prompt。
    // 正常在跑的任务、用户手动提交的任务都不会被算进来。
    const config = loadFleet();
    const body = req.method === 'POST' ? await readBody(req).catch(() => ({})) : {};
    const wanted = body.machines && body.machines.length
      ? config.machines.filter((m) => body.machines.includes(m.name))
      : config.machines.filter((m) => m.enabled);

    const reports = [];
    for (const machine of wanted) {
      const client = clientFor(machine, { timeout: fleet.settings.requestTimeout });
      const worker = fleet.workers.get(machine.name);
      const tracked = new Set((worker?.inflight || []).map((i) => i.promptId));
      try {
        const found = await findZombies(client, tracked);
        if (req.method === 'POST' && found.zombies.length) {
          const result = await clearZombies(client, found.zombies, (line) => pushLog(line));
          reports.push({ machine: machine.name, ...found, cleared: result, cleaned: true });
        } else {
          reports.push({ machine: machine.name, ...found, cleaned: false });
        }
      } catch (err) {
        reports.push({ machine: machine.name, error: err.message, zombies: [] });
      }
    }
    const total = reports.reduce((sum, r) => sum + (r.zombies?.length || 0), 0);
    return sendJson(res, 200, { ok: true, total, reports, staleAfter: ZOMBIE_STALE_AFTER });
  }

  if (route === '/api/restart' && req.method === 'POST') {
    // 重启一台或多台机器的 ComfyUI。命令来自 config 的 restart 字段；
    // 过程通过 SSE 的 restart 事件推送，前端据此显示启动进度。
    const config = loadFleet();
    const body = await readBody(req).catch(() => ({}));
    const wanted = body.machines && body.machines.length
      ? config.machines.filter((m) => body.machines.includes(m.name))
      : config.machines.filter((m) => m.enabled);
    if (!wanted.length) throw new ConfigError('没有匹配到要重启的机器');

    const results = [];
    for (const machine of wanted) {
      const url = baseUrl(machine);
      const outcome = await restartMachine({
        name: machine.name,
        url,
        command: machine.restart,
        log: (line) => pushLog(line),
        onState: (state) => broadcast({ type: 'restart', ...state }),
      });
      results.push({ machine: machine.name, ...outcome });
    }
    return sendJson(res, 200, { ok: results.every((r) => r.ok), results });
  }

  /* ---------- 参考素材：serv 接收上传 → 存素材库/注册表 → 自动登记到引用该文件的任务记录 ---------- */
  if (route === '/api/inputs' && req.method === 'POST') {
    const q = new URL(req.url, 'http://x').searchParams;
    const rawName = q.get('name') || 'upload';
    const name = path.basename(String(rawName).replace(/\\/g, '/')).trim();
    if (!name || name.startsWith('.') || name.includes('/') || name.includes('\\')) {
      req.resume();
      return sendJson(res, 400, { ok: false, error: '非法文件名' });
    }
    const ext = path.extname(name).toLowerCase();
    if (!INPUT_EXTS.has(ext)) {
      req.resume();
      return sendJson(res, 400, { ok: false, error: `不支持的文件类型：${ext || '无扩展名'}` });
    }
    const wantMd5 = String(q.get('md5') || '').trim().toLowerCase();
    fs.mkdirSync(INPUT_STORE_DIR, { recursive: true });
    const token = crypto.randomBytes(6).toString('hex');
    const tmp = path.join(INPUT_STORE_DIR, `.up-${token}.part`);
    const dest = path.join(INPUT_STORE_DIR, name);
    const hash = crypto.createHash('md5');
    let size = 0;
    const limit = 4 * 1024 ** 3;
    const out = fs.createWriteStream(tmp);
    try {
      for await (const chunk of req) {
        size += chunk.length;
        if (size > limit) throw new Error('文件超过 4GB 上限');
        hash.update(chunk);
        if (!out.write(chunk)) await new Promise((resolve) => out.once('drain', resolve));
      }
      await new Promise((resolve, reject) => out.end((err) => (err ? reject(err) : resolve())));
    } catch (err) {
      out.destroy();
      fs.rmSync(tmp, { force: true });
      return sendJson(res, 400, { ok: false, error: `接收失败：${err.message}` });
    }
    if (size === 0) {
      fs.rmSync(tmp, { force: true });
      return sendJson(res, 400, { ok: false, error: '文件为空' });
    }
    const md5 = hash.digest('hex');
    if (wantMd5 && wantMd5 !== md5) {
      fs.rmSync(tmp, { force: true });
      return sendJson(res, 409, { ok: false, error: 'md5 与上传方声明不一致', md5, expected: wantMd5 });
    }
    try {
      fs.renameSync(tmp, dest);
    } catch (err) {
      fs.rmSync(tmp, { force: true });
      return sendJson(res, 500, { ok: false, error: `保存失败：${err.message}` });
    }
    try {
      const real = fs.existsSync(dest) ? await _inputStoreFileMd5(dest) : '';
      if (!fs.existsSync(dest) || fs.statSync(dest).size !== size || real !== md5) {
        return sendJson(res, 500, { ok: false, error: '写入 serv 素材库后校验失败', md5, real });
      }
    } catch (err) {
      return sendJson(res, 500, { ok: false, error: `校验异常：${err.message}` });
    }
    // 1) 素材注册表（名字/md5/大小）—— 之后 submit_task 提交时会自动按文件名匹配
    try { await taskStore.upsertInput(name, md5, size); } catch { /* 注册表失败不影响文件已存 */ }
    // 2) 已经提交但还没跑完/还可能重试的任务，若引用了这个文件名 → 自动补登记到任务记录
    let attached = [];
    try { attached = await taskStore.attachInputToPendingTasks(name, { name, md5, bytes: size }); } catch { attached = []; }
    pushLog(`  ↑ serv 素材库已存 ${name}（${(size / 1024 ** 2).toFixed(1)} MB, md5 ${md5.slice(0, 8)}）`
      + (attached.length ? `，自动关联任务 ${attached.join('/')}` : ''));
    return sendJson(res, 200, {
      ok: true, name, md5, bytes: size, stored: true, verified: true,
      attached_tasks: attached,
      message: '上传成功：已存入 serv 素材库并自动登记引用该文件的任务记录；worker 领取任务时会自动拉取到本机 ComfyUI input 目录并校验 md5',
    });
  }

  if (route === '/api/inputs' && req.method === 'GET') {
    try {
      fs.mkdirSync(INPUT_STORE_DIR, { recursive: true });
      const files = [];
      for (const f of fs.readdirSync(INPUT_STORE_DIR)) {
        if (f.startsWith('.') || f.endsWith('.part')) continue;
        try {
          const st = fs.statSync(path.join(INPUT_STORE_DIR, f));
          if (!st.isFile()) continue;
          files.push({ name: f, bytes: st.size, md5: await _inputStoreFileMd5(path.join(INPUT_STORE_DIR, f)), mtime: st.mtimeMs });
        } catch { /* 忽略 */ }
      }
      return sendJson(res, 200, { ok: true, count: files.length, files });
    } catch (err) { return sendJson(res, 500, { ok: false, error: String(err.message || err) }); }
  }

  if (route.startsWith('/api/inputs/') && req.method === 'GET') {
    let name = '';
    try { name = decodeURIComponent(route.slice('/api/inputs/'.length)); } catch { name = ''; }
    name = path.basename(String(name || '').replace(/\\/g, '/')).trim();
    if (!name || name.startsWith('.') || name.includes('/') || name.includes('\\')) {
      return sendJson(res, 400, { ok: false, error: '非法文件名' });
    }
    const file = path.join(INPUT_STORE_DIR, name);
    if (!fs.existsSync(file)) return sendJson(res, 404, { ok: false, error: `素材不存在：${name}` });
    try {
      const st = fs.statSync(file);
      const md5 = await _inputStoreFileMd5(file);
      res.writeHead(200, {
        'Content-Type': 'application/octet-stream',
        'Content-Length': st.size,
        'Content-Disposition': `attachment; filename*=UTF-8''${encodeURIComponent(name)}`,
        'X-CF-MD5': md5,
      });
      const rs = fs.createReadStream(file);
      rs.on('error', () => { try { res.end(); } catch { /* 已断开 */ } });
      rs.pipe(res);
      return undefined;
    } catch (err) { return sendJson(res, 500, { ok: false, error: String(err.message || err) }); }
  }

  if (route === '/api/upload' && req.method === 'POST') {
    // The browser sends raw bytes with the name in the query string. No multipart parsing,
    // no dependency, and the body is streamed straight to disk so a 2 GB video does not
    // have to fit in memory.
    const raw = url.searchParams.get('name') || 'upload';
    const name = safePathPart(path.basename(raw), 'upload');
    fs.mkdirSync(UPLOAD_DIR, { recursive: true });

    let dest = path.join(UPLOAD_DIR, name);
    const ext = path.extname(name);
    const stem = path.basename(name, ext);
    for (let n = 1; fs.existsSync(dest); n += 1) dest = path.join(UPLOAD_DIR, `${stem}_${n}${ext}`);

    const limit = 4 * 1024 ** 3;
    let size = 0;
    const file = fs.createWriteStream(dest);
    try {
      for await (const chunk of req) {
        size += chunk.length;
        if (size > limit) throw new Error('file is larger than 4 GB');
        if (!file.write(chunk)) await new Promise((resolve) => file.once('drain', resolve));
      }
      await new Promise((resolve, reject) => file.end((err) => (err ? reject(err) : resolve())));
    } catch (err) {
      file.destroy();
      fs.rmSync(dest, { force: true });
      return sendJson(res, 400, { error: `upload failed: ${err.message}` });
    }
    pushLog(`  ↑ received ${path.basename(dest)} (${(size / 1024 ** 2).toFixed(1)} MB)`);
    return sendJson(res, 200, { path: dest, name: path.basename(dest), bytes: size });
  }

  if (route === '/api/pick' && req.method === 'POST') {
    const body = await readBody(req);
    try {
      const paths = await pick({
        kind: body.kind || 'file',
        filter: body.filter || 'any',
        initial: body.initial || '',
        title: body.title || 'Select',
      });
      return sendJson(res, 200, { paths, cancelled: paths.length === 0 });
    } catch (err) {
      // No dialog available (headless server, or the UI opened from another machine):
      // the browser falls back to letting the person type a path.
      return sendJson(res, 200, { paths: [], unavailable: true, error: err.message });
    }
  }

  if (route === '/api/open' && req.method === 'POST') {
    const body = await readBody(req);
    const target = String(body.path || '');
    if (!target) return sendJson(res, 400, { error: 'no path' });
    try {
      fs.mkdirSync(target, { recursive: true });
    } catch {
      /* opening is best effort */
    }
    const command = process.platform === 'win32' ? 'explorer' : process.platform === 'darwin' ? 'open' : 'xdg-open';
    exec(`${command} "${target}"`, () => {});
    return sendJson(res, 200, { ok: true });
  }

  if (route === '/api/job' && req.method === 'POST') {
    // Save the current setup as a job file that `cf run` can use later.
    const body = await readBody(req);
    const { job } = prepare(body);
    fs.mkdirSync(JOBS_DIR, { recursive: true });
    const file = path.join(JOBS_DIR, `${safeName(job.name)}.json`);
    fs.writeFileSync(file, `${JSON.stringify(job, null, 2)}\n`, 'utf8');
    pushLog(`job saved to ${file} - run it later with:  cf run "${file}"`);
    return sendJson(res, 200, { path: file });
  }

  return sendJson(res, 404, { error: `no route ${route}` });
}

function handleEvents(req, res) {
  res.writeHead(200, {
    'Content-Type': 'text/event-stream',
    'Cache-Control': 'no-cache',
    Connection: 'keep-alive',
    'X-Accel-Buffering': 'no',
  });
  res.write(': connected\n\n');
  listeners.add(res);
  const heartbeat = setInterval(() => {
    try {
      res.write(': ping\n\n');
    } catch {
      clearInterval(heartbeat);
    }
  }, 20000);
  req.on('close', () => {
    clearInterval(heartbeat);
    listeners.delete(res);
  });
}

function serveStatic(req, res, url, apiToken = '') {
  const requested = url.pathname === '/' ? '/index.html' : url.pathname;
  const file = path.join(PUBLIC_DIR, path.normalize(requested).replace(/^([/\\])+/, ''));
  if (!file.startsWith(PUBLIC_DIR)) {
    res.writeHead(403).end('forbidden');
    return;
  }
  fs.readFile(file, (err, data) => {
    if (err) {
      res.writeHead(404, { 'Content-Type': 'text/plain' }).end('not found');
      return;
    }
    // no-store, not no-cache: this is served from the same machine, so there is nothing to
    // gain from caching, and a stale index.html/app.js after an update is very confusing.
    const isHtml = path.extname(file).toLowerCase() === '.html';
    let out = data;
    const headers = {
      'Content-Type': MIME[path.extname(file).toLowerCase()] || 'application/octet-stream',
      'Content-Length': data.length,
      'Cache-Control': 'no-store, must-revalidate',
    };
    if (isHtml) {
      let html = String(data);
      // 静态资源缓存键按文件 mtime 自动生成：每次部署 app.js/styles.css 后 URL 自动变化，
      // 手机浏览器（含微信/Edge 的强缓存）必然重新下载，不会再跑 12/21 的旧版队列页。
      const verOf = (name) => {
        try { return Math.round(fs.statSync(path.join(PUBLIC_DIR, name)).mtimeMs).toString(36); }
        catch { return '0'; }
      };
      html = html.replace(/app\.js\?v=[^"'\s]*/g, `app.js?v=${verOf('app.js')}`);
      html = html.replace(/styles\.css\?v=[^"'\s]*/g, `styles.css?v=${verOf('styles.css')}`);
      if (apiToken) {
        // 页面自动下发 token：注入 window.__CF_TOKEN__ + Set-Cookie（同源 fetch/EventSource/media 自动带 Cookie）
        html = html.replace('<head>', `<head><script>window.__CF_TOKEN__=${JSON.stringify(apiToken)};</script>`);
        headers['Set-Cookie'] = `cf_token=${apiToken}; Path=/; SameSite=Lax; Max-Age=31536000`;
      }
      out = Buffer.from(html, 'utf8');
      headers['Content-Length'] = out.length;
    }
    res.writeHead(200, headers);
    res.end(out);
  });
}

export function createServer() {
  // 任务记录统一存 t430 的 MySQL —— 任务管理在 serv，不在 worker
  taskStore.ensureSchema()
    .then(() => taskStore.loadWorkerSnapshots())
    .then((rows) => {
      // 把落库的最后快照灌进内存缓存 → 断链/重启后仍能显示（标离线+缓存时间）
      for (const r of rows || []) {
        if (!r.snapshot || !Object.keys(r.snapshot).length) continue;
        if (monitor.latest.get(r.worker)) continue;
        const data = { ...r.snapshot, offline: true, offlineSince: r.at || Date.now(), cached: true, at: r.snapshot.at || r.at };
        monitor.latest.set(r.worker, data);
      }
    })
    .catch((err) => console.error('任务库初始化失败:', err.message));
  // provider 故障重试器：把因模型服务临时故障（认证/限流）而 pending 的 job 重新触发。
  // provider 的限流/认证是**临时**故障，不该像真失败那样永久丢掉修复机会
  // （实测 2026-12-23：job#9009 撞 401 access_rejected、job#9010 撞 429 RATE_LIMIT）。
  const retryJob = async () => {
    try {
      // 重试上限：撞的是 provider 限流/认证，账号恢复窗口常以「小时」计
      // （实测 2026-12-25 workbuddy 8 个账号全部 429，重置时间在 09:17~18:15，
      //  默认 5 次机会只有 ~31 分钟，账号还没恢复就把机会耗光了 → job 永远挂着）。
      // 20 次 × 指数退避（封顶 30 分钟）≈ 覆盖 9 小时，够账号恢复。
      const MAX_ATTEMPTS = Number(process.env.CF_JOB_RETRY_MAX || 20);
      const jobs = await taskStore.listRetryableJobs(10);
      for (const j of jobs || []) {
        const attempts = Number(j.attempts) || 0;
        if (attempts >= MAX_ATTEMPTS) {
          // 试够了：标 failed 并说明原因，别再无限重试（撞限流时每次都会真的跑一次 DSH，很烧配额）
          await taskStore.updateJobStatus(j.id, 'failed', {
            error: `provider 临时故障重试 ${attempts} 次仍失败，停止重试：${j.error || ''}` });
          console.log(`[job-retry] job #${j.id} 已重试 ${attempts} 次仍失败，停止`);
          continue;
        }
        // 指数退避：第 n 次重试等 2^n 分钟（2/4/8/16…），别一撞限流就立刻再撞。
        // 基准是**上次失败时间**（updated_at），不是创建时间 —— 否则老 job 会立刻被重试。
        const backoffMs = Math.min(30 * 60_000, 60_000 * Math.pow(2, attempts));
        const lastFailAt = Number(j.last_at) || Number(j.created_at) || 0;
        if (Date.now() - lastFailAt < backoffMs) continue;
        await taskStore.bumpJobAttempts(j.id);
        const ok = await fixer.triggerJob({ ...j, id: j.id });
        console.log(`[job-retry] job #${j.id} provider 故障重试（第 ${attempts + 1} 次）：${ok ? '已重新触发' : '触发失败'}`);
      }
    } catch (err) {
      console.log('[job-retry] 重试器异常:', String(err?.message || err));
    }
  };
  const retryTimer = setInterval(retryJob, 120_000);      // 每 2 分钟扫一次
  if (retryTimer.unref) retryTimer.unref();

  // 队列 reaper：running 但长期没进展的任务回收重排（每 60 秒）
  const reaper = setInterval(() => {
    taskStore.reapStaleQueueTasks().catch(() => {});
    taskStore.reapStaleJobs().catch(() => {});
  }, 60 * 1000);
  if (reaper.unref) reaper.unref();
  // 服务看门狗：worker / job-mcp 连接超过 10 分钟没有心跳 → 调 job-mcp /recover 主动拉起对应服务
  const WATCHDOG_DOWN_MS = Number(process.env.CF_WATCHDOG_DOWN_MS || 10 * 60 * 1000);
  const RECOVER_URL = process.env.CF_RECOVER_URL || 'http://192.168.188.108:8799/recover';
  const _recoverAt = new Map();
  const watchdog = setInterval(async () => {
    const now = Date.now();
    try {
      const targets = [];
      for (const w of await taskStore.queryWorkers()) {
        if (w.last_seen && now - w.last_seen > WATCHDOG_DOWN_MS) {
          targets.push({ target: 'worker', key: `worker:${w.name}`, name: w.name, down_ms: now - w.last_seen });
        }
      }
      for (const m of await taskStore.queryMcps()) {
        if (m.name === 'job-mcp' && m.last_seen && now - m.last_seen > WATCHDOG_DOWN_MS) {
          targets.push({ target: 'job-mcp', key: 'job-mcp', name: m.name, down_ms: now - m.last_seen });
        }
      }
      for (const t of targets) {
        if ((_recoverAt.get(t.key) || 0) + 5 * 60 * 1000 > now) continue;
        _recoverAt.set(t.key, now);
        console.log(`[watchdog] ${t.key} 已 ${Math.round(t.down_ms / 60000)} 分钟无心跳，尝试拉起`);
        try {
          const r = await fetch(RECOVER_URL, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ target: t.target, name: t.name, reason: `no heartbeat > ${Math.round(WATCHDOG_DOWN_MS / 60000)}min` }),
            signal: AbortSignal.timeout(20000),
          });
          const j = await r.json().catch(() => ({}));
          console.log(`[watchdog] ${t.key} 拉起结果: ${r.status} ${JSON.stringify(j).slice(0, 200)}`);
        } catch (err) {
          console.log(`[watchdog] ${t.key} 拉起请求失败: ${String(err).slice(0, 200)}`);
        }
      }
    } catch { /* ignore */ }
  }, 60 * 1000);
  if (watchdog.unref) watchdog.unref();
  return http.createServer(async (req, res) => {
    const url = new URL(req.url, `http://${req.headers.host || 'localhost'}`);
    try {
      const apiToken = getApiToken();
      // 自动更新用的公开只读路由（worker/mcp 拉新版时需要，否则改 token 后无法自更新）
      const publicRelease = req.method === 'GET' && /^\/api\/(mcp|worker)\/(manifest\.(json|sig)|release\/)/.test(url.pathname);
      if (apiToken && url.pathname.startsWith('/api/') && !publicRelease && !tokenAuthorized(req, url, apiToken)) {
        res.writeHead(401, { 'Content-Type': 'application/json; charset=utf-8' });
        res.end(JSON.stringify({ error: '未授权：缺少或错误的 X-CF-Token（从 ~/.cf-token 或网页登录态获取）' }));
        return;
      }
      if (url.pathname === '/api/events') return handleEvents(req, res);
      if (url.pathname.startsWith('/api/')) return await handleApi(req, res, url);
      return serveStatic(req, res, url, apiToken);
    } catch (err) {
      const known = err instanceof ConfigError || err instanceof WorkflowError;
      if (!known) console.error(err);
      return sendJson(res, known ? 400 : 500, { error: err.message || String(err) });
    }
  });
}

export function startWeb({ port = 8787, host = '127.0.0.1', open = false } = {}) {
  const server = createServer();
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, host, () => {
      const shown = host === '0.0.0.0' ? localAddress() : host;
      console.log(`\n  ComfyFleet is running:  http://${shown}:${port}\n`);
      if (host === '0.0.0.0') {
        console.log('  Reachable from other machines on this network. The API has no password,');
        console.log('  so only do this on a trusted internal network.\n');
      }
      console.log('  Press Ctrl+C to stop.\n');
      if (open) {
        const command = process.platform === 'win32' ? 'start ""' : process.platform === 'darwin' ? 'open' : 'xdg-open';
        exec(`${command} http://${host === '0.0.0.0' ? '127.0.0.1' : host}:${port}`, () => {});
      }
      resolve(server);
    });
  });
}

function localAddress() {
  for (const entries of Object.values(os.networkInterfaces())) {
    for (const entry of entries || []) {
      if (entry.family === 'IPv4' && !entry.internal) return entry.address;
    }
  }
  return 'localhost';
}

export { ComfyClient };


/* ---------- MCP 对外规约文档（config/mcp-rules.md） ---------- */
function _rulesPath() { return path.join(APP_ROOT, 'rules', 'mcp-rules.md'); }

function readRulesDoc() {
  const file = _rulesPath();
  try {
    const raw = fs.readFileSync(file, 'utf8');
    let version = '', updated_at = '', content = raw;
    const m = raw.match(/^---\r?\n([\s\S]*?)\r?\n---\r?\n?/);
    if (m) {
      for (const line of m[1].split(/\r?\n/)) {
        const idx = line.indexOf(':');
        if (idx < 0) continue;
        const k = line.slice(0, idx).trim();
        const v = line.slice(idx + 1).trim().replace(/^["']|["']$/g, '');
        if (k === 'version') version = v;
        if (k === 'updated_at') updated_at = v;
      }
      content = raw.slice(m[0].length).trimStart();
    }
    return { version: version || 'unversioned', updated_at: updated_at || '', content, file: 'rules/mcp-rules.md' };
  } catch (err) {
    return { version: '', updated_at: '', content: '', error: String(err) };
  }
}

function writeRulesDoc(version, updatedAt, content) {
  const file = _rulesPath();
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const body = String(content || '').replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n?/, '').trimStart();
  const raw = '---\nversion: ' + version + '\nupdated_at: ' + updatedAt + '\n---\n' + body;
  const tmp = file + '.tmp';
  fs.writeFileSync(tmp, raw, 'utf8');
  fs.renameSync(tmp, file);
  return readRulesDoc();
}
