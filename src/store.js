import crypto from 'node:crypto';
/**
 * 任务记录存储 —— t430 的 MySQL（库 comfyfleet）。
 *
 * 2026-12-20 架构调整（智能任务调度管理系统）：
 *   任务管理（任务记录 / 产物列表 / 失败列表 / 放弃标记）统一放 serv，
 *   不再依赖 worker 本地档案 —— 将来多个 worker 时它俩无法互相同步。
 *   worker 仍负责采集并把档案在本地落盘，但任务完成后会上报给 serv 入库
 *   （worker → POST /api/task-records）。
 *
 * 表 tasks：一行 = 一个历史任务档案（prompt_id 为主键）
 *   record    完整档案 JSON（graph、comfy_history、耗时…，重跑/回溯用）
 *   outputs   产物数组 JSON（列表查询不用解析大 record）
 *   status    ComfyUI 状态（success / error）
 *   error     失败原因摘要（status=error 时）
 *   dismissed 「放弃 / 已处理」标记（1 不再进失败列表）
 */
import fs from 'node:fs';
import mysql from 'mysql2/promise';
const ARTIFACT_DIR = process.env.CF_ARTIFACTS_DIR || '/app/artifacts';
/** 读服务端 ffprobe 生成的媒体时长文件（thumbs/<rel>.duration，含视频与音频）。 */
function readVideoDuration(rel) {
  try {
    const raw = fs.readFileSync(`${ARTIFACT_DIR}/thumbs/${rel}.duration`, 'utf8').trim();
    const n = Number(raw);
    return isFinite(n) && n > 0 ? Math.round(n * 100) / 100 : 0;
  } catch { return 0; }
}


/** 数据库凭据：**不入库** —— 环境变量优先，其次 config/mysql.json（gitignore）。 */
function loadCreds() {
  const cfg = {
    host: process.env.CF_MYSQL_HOST || '127.0.0.1',
    port: Number(process.env.CF_MYSQL_PORT) || 3306,
    user: process.env.CF_MYSQL_USER || 'comfyfleet',
    password: '',
    database: process.env.CF_MYSQL_DB || 'comfyfleet',
  };
  try {
    const raw = JSON.parse(fs.readFileSync(new URL('../config/mysql.json', import.meta.url), 'utf8'));
    if (raw && typeof raw === 'object') Object.assign(cfg, raw);
  } catch { /* 没配置文件就走环境变量 / 默认值 */ }
  if (process.env.CF_MYSQL_PASSWORD) cfg.password = process.env.CF_MYSQL_PASSWORD;
  return cfg;
}

const CFG = {
  ...loadCreds(),
  waitForConnections: true,
  connectionLimit: 6,
  charset: 'utf8mb4',
};

let pool = null;

export function ready() {
  return !!pool;
}

export async function ensureSchema() {
  if (!pool) pool = mysql.createPool(CFG);
  await pool.query(`CREATE TABLE IF NOT EXISTS tasks (
    prompt_id VARCHAR(64) NOT NULL PRIMARY KEY,
    worker VARCHAR(64) NULL,
    instance VARCHAR(32) NULL,
    status VARCHAR(16) NULL,
    error VARCHAR(800) NULL,
    finished_at BIGINT NULL,
    duration_s DOUBLE NULL,
    outputs LONGTEXT NULL,
    has_graph TINYINT(1) NOT NULL DEFAULT 0,
    record LONGTEXT NOT NULL,
    dismissed TINYINT(1) NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL,
    KEY idx_status_finished (status, finished_at),
    KEY idx_finished (finished_at)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
  // worker 连接登记（启动时 register → 记主机/版本/时间；自动更新结果也记这里）
  await pool.query(`CREATE TABLE IF NOT EXISTS worker_connections (
    worker VARCHAR(64) NOT NULL PRIMARY KEY,
    hostname VARCHAR(128) NULL,
    ip VARCHAR(64) NULL,
    version VARCHAR(32) NULL,
    started_at BIGINT NULL,
    last_seen BIGINT NULL,
    update_status VARCHAR(16) NULL,
    update_error VARCHAR(400) NULL,
    instances LONGTEXT NULL
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
  try { await pool.query('ALTER TABLE worker_connections ADD COLUMN instances LONGTEXT NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE worker_connections ADD COLUMN capabilities LONGTEXT NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE worker_connections ADD COLUMN gpu_idle LONGTEXT NULL'); } catch { /* 已有 */ }
  // worker 连接/更新历史事件（上线、更新成功/失败）
  await pool.query(`CREATE TABLE IF NOT EXISTS worker_connection_events (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    worker VARCHAR(64) NULL,
    event VARCHAR(24) NULL,
    detail VARCHAR(400) NULL,
    at BIGINT NULL,
    KEY idx_worker_at (worker, at)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
  // ComfyUI 启动参数版本（多版本、可切换；每个 worker+instance 只有一个 active）
  await pool.query(`CREATE TABLE IF NOT EXISTS comfy_launch_configs (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    worker VARCHAR(64) NOT NULL,
    instance VARCHAR(32) NOT NULL,
    name VARCHAR(64) NOT NULL,
    args TEXT NULL,
    note VARCHAR(255) NULL,
    active TINYINT(1) NOT NULL DEFAULT 0,
    created_at BIGINT NULL,
    KEY idx_wi (worker, instance)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
  // ComfyUI 重启指令（web 提交申请 → serv 下发 → worker 执行 → 状态反馈）
  await pool.query(`CREATE TABLE IF NOT EXISTS comfy_restart_commands (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    worker VARCHAR(64) NOT NULL,
    instance VARCHAR(32) NOT NULL,
    config_id BIGINT NULL,
    config_name VARCHAR(64) NULL,
    args TEXT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    message VARCHAR(600) NULL,
    requested_by VARCHAR(64) NULL,
    created_at BIGINT NULL,
    updated_at BIGINT NULL,
    finished_at BIGINT NULL,
    KEY idx_worker_status (worker, status),
    KEY idx_when (created_at)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
  // ComfyUI 假死预警记录（高 GPU 占用 + 高显存 + 低功耗，持续一段时间）
  await pool.query(`CREATE TABLE IF NOT EXISTS comfy_hang_alerts (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    worker VARCHAR(64) NOT NULL,
    gpu_index INT NULL,
    gpu_name VARCHAR(120) NULL,
    instance VARCHAR(32) NULL,
    prompt_id VARCHAR(64) NULL,
    util_pct DOUBLE NULL,
    mem_pct DOUBLE NULL,
    power_w DOUBLE NULL,
    power_limit_w DOUBLE NULL,
    detected_at BIGINT NULL,
    last_seen_at BIGINT NULL,
    ended_at BIGINT NULL,
    active TINYINT(1) NOT NULL DEFAULT 1,
    detail VARCHAR(400) NULL,
    KEY idx_worker (worker),
    KEY idx_active (active)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
  // 通用 jobs（job-mcp 任务：手动提交或 ComfyUI 报错自动修复）
  await pool.query(`CREATE TABLE IF NOT EXISTS jobs (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    kind VARCHAR(32) NOT NULL DEFAULT 'task',
    title VARCHAR(200) NULL,
    description TEXT NULL,
    payload LONGTEXT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    result TEXT NULL,
    dsh_session VARCHAR(128) NULL,
    error VARCHAR(600) NULL,
    source VARCHAR(16) NULL,
    worker VARCHAR(64) NULL,
    instance VARCHAR(32) NULL,
    prompt_id VARCHAR(64) NULL,
    created_at BIGINT NULL,
    started_at BIGINT NULL,
    finished_at BIGINT NULL,
    conversation_id VARCHAR(128) NULL,
    wake_status VARCHAR(16) NULL,
    wake_detail VARCHAR(600) NULL,
    woken_at BIGINT NULL,
    KEY idx_status (status),
    KEY idx_when (created_at)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
  try { await pool.query('ALTER TABLE jobs ADD COLUMN conversation_id VARCHAR(128) NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE jobs ADD COLUMN wake_status VARCHAR(16) NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE jobs ADD COLUMN wake_detail VARCHAR(600) NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE jobs ADD COLUMN woken_at BIGINT NULL'); } catch { /* 已有 */ }
  // 生成任务队列（ComfyUI workflow 任务）：serv 持有队列，worker 领取后提交给本机 ComfyUI
  await pool.query(`CREATE TABLE IF NOT EXISTS queue_tasks (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    prompt_json LONGTEXT NOT NULL,
    worker VARCHAR(64) NULL,
    instance VARCHAR(32) NULL,
    target_worker VARCHAR(64) NULL,
    target_instance VARCHAR(32) NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    attempts INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL DEFAULT 3,
    comfy_prompt_id VARCHAR(64) NULL,
    conversation_id VARCHAR(128) NULL,
    conversation_title VARCHAR(200) NULL,
    source VARCHAR(16) NULL,
    message VARCHAR(1000) NULL,
    error VARCHAR(1000) NULL,
    artifacts LONGTEXT NULL,
    created_at BIGINT NULL,
    claimed_at BIGINT NULL,
    produced_at BIGINT NULL,
    verified_at BIGINT NULL,
    finished_at BIGINT NULL,
    updated_at BIGINT NULL,
    wake_status VARCHAR(16) NULL,
    wake_detail VARCHAR(600) NULL,
    woken_at BIGINT NULL,
    KEY idx_status (status),
    KEY idx_when (created_at),
    KEY idx_comfy (comfy_prompt_id)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
  // 环境部署指令（serv 下发 → worker 拉取执行 → 回传日志/错误）
  await pool.query(`CREATE TABLE IF NOT EXISTS deploy_jobs (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    worker VARCHAR(64) NULL,
    kind VARCHAR(32) NOT NULL,
    payload LONGTEXT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    log LONGTEXT NULL,
    error VARCHAR(1000) NULL,
    created_at BIGINT NULL,
    started_at BIGINT NULL,
    finished_at BIGINT NULL,
    updated_at BIGINT NULL,
    KEY idx_dworker (worker),
    KEY idx_dstatus (status)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
  await pool.query(`CREATE TABLE IF NOT EXISTS history_archive (
    kind VARCHAR(16) NOT NULL,
    ref_id VARCHAR(64) NOT NULL,
    data LONGTEXT NULL,
    archived_at BIGINT NULL,
    reason VARCHAR(32) NULL,
    PRIMARY KEY (kind, ref_id)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`).catch(() => {});
  await pool.query(`CREATE TABLE IF NOT EXISTS worker_snapshots (
    worker VARCHAR(64) NOT NULL PRIMARY KEY,
    snapshot LONGTEXT NULL,
    at BIGINT NULL
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`).catch(() => {});
  // 显卡被外部渲染进程（Blender）占用 → worker 上报，serv 据此不派活给这张卡
  await pool.query(`CREATE TABLE IF NOT EXISTS worker_gpu_state (
    worker VARCHAR(64) NOT NULL,
    instance VARCHAR(64) NOT NULL,
    gpu_index INT NULL,
    busy TINYINT NOT NULL DEFAULT 0,
    reason VARCHAR(64) NULL,
    detail LONGTEXT NULL,
    at BIGINT NULL,
    PRIMARY KEY (worker, instance)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`).catch(() => {});
  await pool.query(`CREATE TABLE IF NOT EXISTS job_sessions (
    name VARCHAR(64) NOT NULL PRIMARY KEY,
    session_id VARCHAR(128) NOT NULL,
    active TINYINT NULL DEFAULT 1,
    updated_at BIGINT NULL
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`).catch(() => {});
  try { await pool.query('ALTER TABLE jobs ADD COLUMN slot VARCHAR(48) NULL'); } catch { /* 已有 */ }
  // attempts：job 被重新触发的次数（provider 临时故障时自动重试用）
  try { await pool.query('ALTER TABLE jobs ADD COLUMN attempts INT NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE jobs ADD COLUMN artifacts LONGTEXT NULL'); } catch { /* 已有 */ }
  await pool.query(`CREATE TABLE IF NOT EXISTS product_deletions (
    del_key VARCHAR(600) NOT NULL PRIMARY KEY,
    deleted_at BIGINT NULL
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`).catch(() => {});
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN wake_status VARCHAR(16) NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN wake_detail VARCHAR(600) NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN woken_at BIGINT NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN cancelled_at BIGINT NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN title VARCHAR(200) NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN linked_job_id BIGINT NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN task_uid VARCHAR(64) NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN task_no INT NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN task_kind VARCHAR(24) NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN attachments LONGTEXT NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN video_width INT NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN video_height INT NULL'); } catch { /* 已有 */ }
  // Blender 渲染任务：产物目录名 <YYYYMMDD>-<NNNN>（每日从 0001 开始），artifact 存到 blender/<该值>/
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN blender_dir VARCHAR(32) NULL'); } catch { /* 已有 */ }
  // 参考素材注册表：上传的参考图/视频记录在这里（名字/md5/大小），任务提交或上传时自动按文件名匹配并登记到
  // queue_tasks.attachments，worker 领取任务时按任务记录里的附件清单一并拉取。
  await pool.query(`CREATE TABLE IF NOT EXISTS inputs (
    name VARCHAR(200) NOT NULL PRIMARY KEY,
    md5 VARCHAR(32) NULL,
    bytes BIGINT NULL,
    created_at BIGINT NULL,
    updated_at BIGINT NULL
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
  try { await pool.query('ALTER TABLE jobs ADD COLUMN job_no INT NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN conversation_title VARCHAR(200) NULL'); } catch { /* 已有 */ }
  try { await pool.query('ALTER TABLE queue_tasks ADD COLUMN conversation_host VARCHAR(32) NULL'); } catch { /* 已有 */ }
  // 单调递增编号（不循环；最小 3 位显示：095→999→1000→10000）：队列任务 task_no / job job_no（唯一识别码仍用 task_uid / DB id）
  try {
    await pool.query('CREATE TABLE IF NOT EXISTS cf_counters (name VARCHAR(64) PRIMARY KEY, value INT NOT NULL)');
    await _backfillSeq('queue_tasks', 'task_no', 'queue_task_no');
    await _backfillSeq('jobs', 'job_no', 'job_no');
  } catch { /* ignore */ }
  await pool.query(`CREATE TABLE IF NOT EXISTS worker_cancel_commands (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    worker VARCHAR(64) NULL, instance VARCHAR(48) NULL, task_id BIGINT NULL,
    comfy_prompt_id VARCHAR(128) NULL, status VARCHAR(16) NULL DEFAULT 'pending',
    message VARCHAR(300) NULL, created_at BIGINT NULL, updated_at BIGINT NULL
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`).catch(() => {});
  // ComfyUI 服务端口事件（down / auto-start / repair / recovered）
  await pool.query(`CREATE TABLE IF NOT EXISTS comfy_service_events (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    worker VARCHAR(64) NULL,
    instance VARCHAR(32) NULL,
    host VARCHAR(128) NULL,
    ip VARCHAR(64) NULL,
    port INT NULL,
    args TEXT NULL,
    error VARCHAR(600) NULL,
    attempts INT NULL,
    event VARCHAR(16) NULL,
    status VARCHAR(16) NULL,
    job_id BIGINT NULL,
    attempt INT NULL,
    ok TINYINT(1) NULL,
    created_at BIGINT NULL,
    updated_at BIGINT NULL,
    KEY idx_wi (worker, instance),
    KEY idx_when (created_at)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
  // MCP 修复服务连接登记（本机 dev 上的 MCP 服务启动/心跳时上报）
  await pool.query(`CREATE TABLE IF NOT EXISTS mcp_connections (
    name VARCHAR(64) NOT NULL PRIMARY KEY,
    hostname VARCHAR(128) NULL,
    ip VARCHAR(64) NULL,
    version VARCHAR(32) NULL,
    started_at BIGINT NULL,
    last_seen BIGINT NULL,
    update_status VARCHAR(16) NULL,
    update_error VARCHAR(400) NULL
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
  // ComfyUI 报错 → 自动拉起 DSH 对话修复的事件记录
  await pool.query(`CREATE TABLE IF NOT EXISTS comfy_error_incidents (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    worker VARCHAR(64) NULL,
    instance VARCHAR(32) NULL,
    prompt_id VARCHAR(64) NULL,
    error VARCHAR(800) NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    dsh_session VARCHAR(128) NULL,
    summary VARCHAR(800) NULL,
    created_at BIGINT NULL,
    updated_at BIGINT NULL,
    fixed_at BIGINT NULL,
    KEY idx_prompt (prompt_id),
    KEY idx_status (status)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
  // worker 上报的显卡 ComfyUI 队列快照（按 prompt_id 去重，已存在直接丢弃）
  await pool.query(`CREATE TABLE IF NOT EXISTS comfy_queue_seen (
    prompt_id VARCHAR(64) NOT NULL PRIMARY KEY,
    worker VARCHAR(64) NULL,
    instance VARCHAR(32) NULL,
    state VARCHAR(16) NULL,
    first_seen BIGINT NULL,
    last_seen BIGINT NULL,
    KEY idx_instance (instance)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`);
}

function extractOutputs(rec) {
  const items = [];
  const groups = rec?.comfy_history?.outputs || {};
  for (const nodeOut of Object.values(groups)) {
    for (const kind of ['images', 'gifs', 'videos', 'audio']) {
      for (const it of nodeOut?.[kind] || []) {
        if (!it?.filename) continue;
        // ComfyUI 的 SaveVideo 会把视频文件归到 history 的 images 组（实测 #339 的 mp4 落在这里），
        // 按扩展名纠正分类，否则产物列表/前端筛选会把它当图片。
        const ext = String(it.filename).split('.').pop()?.toLowerCase() || '';
        const realKind = (kind === 'images' && /^(mp4|webm|mov|mkv)$/.test(ext)) ? 'videos'
          : (kind === 'images' && /^(mp3|wav|m4a|flac)$/.test(ext)) ? 'audio' : kind;
        items.push({
          filename: it.filename,
          subfolder: it.subfolder || '',
          type: it.type || 'output',
          kind: realKind,
        });
      }
    }
  }
  return items;
}

function errorSummary(rec) {
  const messages = rec?.comfy_history?.status?.messages || [];
  for (const ev of messages) {
    if (Array.isArray(ev) && ev.length >= 2 && ev[0] === 'execution_error') {
      const info = ev[1] || {};
      const msg = String(info.exception_message || '').trim();
      const node = String(info.node_type || info.node_id || '').trim();
      return (node && msg ? `${node}：${msg}` : msg || node).slice(0, 600);
    }
  }
  for (const ev of messages) {
    if (Array.isArray(ev) && ev.length >= 2 && ev[0] === 'execution_interrupted') {
      const info = ev[1] || {};
      const node = String(info.node_type || '').trim();
      return ('被中断' + (node ? `（${node}）` : '')).slice(0, 600);
    }
  }
  return '';
}

/** 插入或更新一条任务档案（worker 上报 / 迁移都走这里）。 */
export async function upsertRecord(worker, rec, dismissed) {
  const pid = String(rec?.prompt_id || '').trim();
  if (!pid) return false;
  const status = String(rec?.comfy_history?.status?.status_str || '');
  const err = status === 'error' ? errorSummary(rec) : '';
  const outs = extractOutputs(rec);
  const hasGraph = rec?.graph && Object.keys(rec.graph).length ? 1 : 0;
  const diss = dismissed === true ? 1 : 0;
  await pool.query(
    `INSERT INTO tasks (prompt_id, worker, instance, status, error, finished_at,
                        duration_s, outputs, has_graph, record, dismissed, created_at)
     VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
     ON DUPLICATE KEY UPDATE
       worker=VALUES(worker), instance=VALUES(instance), status=VALUES(status),
       error=VALUES(error), finished_at=VALUES(finished_at),
       duration_s=VALUES(duration_s), outputs=VALUES(outputs),
       has_graph=VALUES(has_graph), record=VALUES(record),
       dismissed=GREATEST(dismissed, VALUES(dismissed))`,
    [
      pid, worker || null, rec?.instance || null, status, err || null,
      Number(rec?.finished_at) || 0, Number(rec?.duration_s) || 0,
      JSON.stringify(outs), hasGraph, JSON.stringify(rec), diss, Date.now(),
    ],
  );
  return true;
}

/** 产物列表（分页）—— 读 outputs 列，按任务完成时间倒序。 */
export async function queryOutputs(limit, offset) {
  const [rows] = await pool.query(
    `SELECT worker, instance, finished_at, outputs FROM tasks
     WHERE outputs IS NOT NULL AND outputs <> '[]'
     ORDER BY finished_at DESC`,
  );
  const items = [];
  for (const r of rows) {
    let outs = [];
    try { outs = JSON.parse(r.outputs || '[]'); } catch { outs = []; }
    for (const o of outs) {
      items.push({
        ...o,
        machine: r.worker || '',
        instance: r.instance || '',
        completed: Number(r.finished_at) || 0,
      });
    }
  }
  return { total: items.length, items: items.slice(offset, offset + limit) };
}

/** 失败列表（dismissed=0 的 error 记录）。 */
export async function queryFailures(limit) {
  const [countRows] = await pool.query(
    "SELECT COUNT(*) AS n FROM tasks WHERE status = 'error' AND dismissed = 0",
  );
  const [rows] = await pool.query(
    `SELECT prompt_id, worker, instance, finished_at, duration_s, error, has_graph
     FROM tasks WHERE status = 'error' AND dismissed = 0
     ORDER BY finished_at DESC LIMIT ?`, [limit],
  );
  return {
    total: Number(countRows?.[0]?.n) || 0,
    items: rows.map((r) => ({
      prompt_id: r.prompt_id,
      machine: r.worker || '',
      instance: r.instance || '',
      finished_at: Number(r.finished_at) || 0,
      duration_s: Number(r.duration_s) || 0,
      error: r.error || '',
      has_graph: !!r.has_graph,
    })),
  };
}

/** 标记「放弃 / 已处理」—— 不再进失败列表。 */
export async function dismiss(promptId) {
  const [res] = await pool.query(
    'UPDATE tasks SET dismissed = 1 WHERE prompt_id = ?', [String(promptId)],
  );
  return Number(res?.affectedRows) || 0;
}

/** worker 启动登记（主机标识/主机名/IP/版本）。 */
export async function workerRegister(p) {
  const now = Date.now();
  const instances = p?.instances && typeof p.instances === 'object' ? JSON.stringify(p.instances) : null;
  const capabilities = p?.capabilities && typeof p.capabilities === 'object' ? JSON.stringify(p.capabilities) : null;
  await pool.query(
    `INSERT INTO worker_connections (worker, hostname, ip, version, started_at, last_seen, instances, capabilities)
     VALUES (?,?,?,?,?,?,?,?)
     ON DUPLICATE KEY UPDATE hostname=VALUES(hostname), ip=VALUES(ip),
       version=VALUES(version), started_at=VALUES(started_at), last_seen=VALUES(last_seen),
       instances=COALESCE(VALUES(instances), instances),
       capabilities=COALESCE(VALUES(capabilities), capabilities)`,
    [String(p.name || '?'), String(p.hostname || ''), String(p.ip || ''),
     String(p.version || ''), now, now, instances, capabilities],
  );
  await pool.query(
    'INSERT INTO worker_connection_events (worker, event, detail, at) VALUES (?,?,?,?)',
    [String(p.name || '?'), 'connect', String(p.version || ''), now],
  );
}

export async function workerHeartbeat(name) {
  await pool.query('UPDATE worker_connections SET last_seen = ? WHERE worker = ?', [Date.now(), String(name)]);
}

/** 自动更新结果：ok → 记 ok；失败 → update_status='failed' + 原因。 */
export async function workerUpdateResult(p) {
  const ok = p.ok === true;
  await pool.query(
    `UPDATE worker_connections SET update_status = ?, update_error = ?, last_seen = ? WHERE worker = ?`,
    [ok ? 'ok' : 'failed', ok ? null : String(p.error || '').slice(0, 380), Date.now(), String(p.name || '')],
  );
  await pool.query(
    'INSERT INTO worker_connection_events (worker, event, detail, at) VALUES (?,?,?,?)',
    [String(p.name || '?'), ok ? 'update_ok' : 'update_failed',
     ok ? `${p.from || ''} → ${p.to || ''}` : String(p.error || '').slice(0, 380), Date.now()],
  );
}

export async function queryWorkerEvents(limit = 50) {
  const [rows] = await pool.query(
    'SELECT worker, event, detail, at FROM worker_connection_events ORDER BY at DESC, id DESC LIMIT ?', [limit],
  );
  return rows.map((r) => ({ worker: r.worker, event: r.event, detail: r.detail || '', at: Number(r.at) || 0 }));
}

/** worker 连接清单（web 显示连接数/主机/版本/更新失败）。 */
export async function queryWorkers() {
  const [rows] = await pool.query('SELECT * FROM worker_connections ORDER BY last_seen DESC');
  return rows.map((r) => ({
    name: r.worker, hostname: r.hostname || '', ip: r.ip || '', version: r.version || '',
    started_at: Number(r.started_at) || 0, last_seen: Number(r.last_seen) || 0,
    update_status: r.update_status || '', update_error: r.update_error || '',
    instances: (() => { try { return JSON.parse(r.instances || '{}'); } catch { return {}; } })(),
    capabilities: (() => { try { return JSON.parse(r.capabilities || '{}'); } catch { return {}; } })(),
    gpu_idle: (() => { try { return JSON.parse(r.gpu_idle || 'null'); } catch { return null; } })(),
  }));
}

/** worker 声明的能力（可承接的任务类型/显存/模型/平台）。 */
async function workerCapabilities(worker) {
  const [rows] = await pool.query('SELECT capabilities FROM worker_connections WHERE worker=?', [String(worker || '')]);
  if (!rows || !rows[0]?.capabilities) return null;
  try { return JSON.parse(rows[0].capabilities); } catch { return null; }
}

/** worker 上报显卡 ComfyUI 队列快照：按 prompt_id 去重，已存在的丢弃。 */
export async function queueSnapshot(worker, items) {
  let added = 0;
  let duplicates = 0;
  const now = Date.now();
  for (const it of items || []) {
    const pid = String(it?.prompt_id || '').trim();
    if (!pid) continue;
    const [res] = await pool.query(
      `INSERT IGNORE INTO comfy_queue_seen (prompt_id, worker, instance, state, first_seen, last_seen)
       VALUES (?,?,?,?,?,?)`,
      [pid, String(worker || ''), String(it.instance || ''), String(it.state || ''), now, now],
    );
    if (res.affectedRows > 0) added += 1;
    else duplicates += 1;
  }
  return { added, duplicates };
}

/** 任务档案列表（/api/tasks）—— 从 tasks 表读完整 record JSON（任务管理在 serv）。 */
export async function listRecords(limit = 100, instance = '') {
  const where = instance ? 'WHERE instance = ? OR worker = ?' : '';
  const args = instance ? [instance, instance] : [];
  const [[cnt]] = await pool.query(`SELECT COUNT(*) AS n FROM tasks ${where}`, args);
  const [rows] = await pool.query(
    `SELECT prompt_id, worker, instance, record FROM tasks ${where} ORDER BY finished_at DESC LIMIT ?`,
    [...args, limit],
  );
  const records = [];
  for (const r of rows) {
    let rec = null;
    try { rec = JSON.parse(r.record); } catch { continue; }
    if (!rec || typeof rec !== 'object') continue;
    rec.worker = r.worker || rec.worker || '';
    if (!rec.instance) rec.instance = r.instance || '';
    records.push(rec);
  }
  return { count: Number(cnt?.n) || 0, records };
}

/** 各阶段耗时统计（/api/tasks/phases）—— 从 tasks 表的档案里算（原 worker 本地统计迁到 serv）。 */
export async function phaseStats(limit = 200) {
  const [rows] = await pool.query('SELECT record FROM tasks ORDER BY finished_at DESC LIMIT ?', [limit]);
  const agg = {};
  let records = 0;
  for (const r of rows) {
    let rec = null;
    try { rec = JSON.parse(r.record); } catch { continue; }
    if (!rec) continue;
    records += 1;
    for (const [phase, entry] of Object.entries(rec.phases || {})) {
      const it = agg[phase] || (agg[phase] = { tasks: 0, total_s: 0, count: 0, step_total: 0, step_tasks: 0 });
      it.tasks += 1;
      it.total_s += entry.avg_s || 0;
      it.count += entry.count || 0;
      if (entry.avg_step_s) { it.step_total += entry.avg_step_s; it.step_tasks += 1; }
    }
  }
  const phases = {};
  for (const [phase, it] of Object.entries(agg)) {
    const row = { tasks: it.tasks, nodes: it.count };
    if (it.tasks) row.avg_s = Number((it.total_s / it.tasks).toFixed(2));
    if (it.step_tasks) row.avg_step_s = Number((it.step_total / it.step_tasks).toFixed(3));
    phases[phase] = row;
  }
  return { phases, task_count: records };
}

// ───────────────────────────── ComfyUI 启动参数版本 & 重启指令 ─────────────────────────────

export async function listLaunchConfigs(worker, instance) {
  const where = [];
  const args = [];
  if (worker) { where.push('worker = ?'); args.push(String(worker)); }
  if (instance) { where.push('instance = ?'); args.push(String(instance)); }
  const w = where.length ? 'WHERE ' + where.join(' AND ') : '';
  const [rows] = await pool.query(`SELECT * FROM comfy_launch_configs ${w} ORDER BY worker, instance, id DESC`, args);
  return rows.map((r) => ({
    id: Number(r.id), worker: r.worker, instance: r.instance, name: r.name,
    args: r.args || '', note: r.note || '', active: !!r.active, created_at: Number(r.created_at) || 0,
  }));
}

/** 新建或更新一个启动参数版本（同 worker+instance+name 覆盖 args/note）。 */
export async function saveLaunchConfig({ worker, instance, name, args, note }) {
  const w = String(worker || '').trim();
  const inst = String(instance || '').trim();
  const nm = String(name || '').trim();
  if (!w || !inst || !nm) throw new Error('缺少 worker / instance / name');
  const [rows] = await pool.query(
    'SELECT id FROM comfy_launch_configs WHERE worker=? AND instance=? AND name=?', [w, inst, nm]);
  if (rows.length) {
    await pool.query('UPDATE comfy_launch_configs SET args=?, note=?, created_at=? WHERE id=?',
      [String(args ?? ''), String(note ?? '').slice(0, 240), Date.now(), rows[0].id]);
    return Number(rows[0].id);
  }
  const [res] = await pool.query(
    'INSERT INTO comfy_launch_configs (worker, instance, name, args, note, active, created_at) VALUES (?,?,?,?,?,0,?)',
    [w, inst, nm, String(args ?? ''), String(note ?? '').slice(0, 240), Date.now()]);
  return Number(res.insertId);
}

/** 切换某个 worker+instance 的生效启动参数版本。 */
export async function activateLaunchConfig(id) {
  const [rows] = await pool.query('SELECT * FROM comfy_launch_configs WHERE id=?', [Number(id)]);
  if (!rows.length) throw new Error('启动参数版本不存在');
  const r = rows[0];
  const conn = await pool.getConnection();
  try {
    await conn.beginTransaction();
    await conn.query('UPDATE comfy_launch_configs SET active=0 WHERE worker=? AND instance=?', [r.worker, r.instance]);
    await conn.query('UPDATE comfy_launch_configs SET active=1 WHERE id=?', [r.id]);
    await conn.commit();
  } catch (err) {
    await conn.rollback();
    throw err;
  } finally {
    conn.release();
  }
  return { id: Number(r.id), worker: r.worker, instance: r.instance, name: r.name };
}

/** web 提交重启申请：生成一条 pending 指令（带启动参数快照）。 */
export async function createRestartCommand({ worker, instance, config_id, args, requested_by }) {
  const w = String(worker || '').trim();
  const inst = String(instance || '').trim();
  if (!w || !inst) throw new Error('缺少 worker / instance');
  let cfg = null;
  if (config_id) {
    const [rows] = await pool.query('SELECT * FROM comfy_launch_configs WHERE id=?', [Number(config_id)]);
    cfg = rows[0] || null;
  } else {
    const [rows] = await pool.query(
      'SELECT * FROM comfy_launch_configs WHERE worker=? AND instance=? AND active=1 LIMIT 1', [w, inst]);
    cfg = rows[0] || null;
  }
  const arg = String(cfg ? (cfg.args || '') : (args || '')).trim();
  if (!arg) throw new Error('没有可用的启动参数（先保存/激活一个启动参数版本）');
  const now = Date.now();
  const [res] = await pool.query(
    `INSERT INTO comfy_restart_commands (worker, instance, config_id, config_name, args, status, message, requested_by, created_at, updated_at)
     VALUES (?,?,?,?,?, 'pending', '已提交，等待 worker 执行', ?, ?, ?)`,
    [w, inst, cfg ? cfg.id : null, cfg ? cfg.name : 'inline', arg, String(requested_by || 'web'), now, now]);
  return { id: Number(res.insertId), status: 'pending' };
}

/** worker 轮询待执行指令：取 pending → 标记 sent 并返回。 */
export async function takePendingCommands(worker) {
  const w = String(worker || '').trim();
  const [rows] = await pool.query(
    "SELECT * FROM comfy_restart_commands WHERE worker=? AND status='pending' ORDER BY id ASC LIMIT 5", [w]);
  if (!rows.length) return [];
  const ids = rows.map((r) => r.id);
  await pool.query(
    `UPDATE comfy_restart_commands SET status='sent', updated_at=? WHERE id IN (${ids.map(() => '?').join(',')})`,
    [Date.now(), ...ids]);
  return rows.map((r) => ({
    id: Number(r.id), worker: r.worker, instance: r.instance, config_name: r.config_name,
    args: r.args || '', action: 'restart',
  }));
}

/** worker 上报指令执行状态：running / done / failed。 */
export async function updateCommandStatus(id, status, message) {
  const st = String(status || '').trim();
  if (!['sent', 'running', 'done', 'failed'].includes(st)) throw new Error('非法状态');
  const now = Date.now();
  const terminal = st === 'done' || st === 'failed';
  await pool.query(
    `UPDATE comfy_restart_commands SET status=?, message=?, updated_at=?, finished_at=? WHERE id=?`,
    [st, String(message || '').slice(0, 580), now, terminal ? now : null, Number(id)]);
  return { ok: true };
}

export async function listRestartCommands(worker, limit = 20) {
  const w = String(worker || '').trim();
  const args = [];
  const where = w ? 'WHERE worker = ?' : '';
  if (w) args.push(w);
  args.push(Math.min(100, Math.max(1, Number(limit) || 20)));
  const [rows] = await pool.query(
    `SELECT * FROM comfy_restart_commands ${where} ORDER BY id DESC LIMIT ?`, args);
  return rows.map((r) => ({
    id: Number(r.id), worker: r.worker, instance: r.instance, config_name: r.config_name || '',
    args: r.args || '', status: r.status, message: r.message || '',
    requested_by: r.requested_by || '', created_at: Number(r.created_at) || 0,
    updated_at: Number(r.updated_at) || 0, finished_at: Number(r.finished_at) || 0,
  }));
}

// ───────────────────────────── ComfyUI 假死预警 ─────────────────────────────

export async function createHangAlert(a) {
  const now = Date.now();
  const at = Number(a.at) || now;
  const [res] = await pool.query(
    `INSERT INTO comfy_hang_alerts (worker, gpu_index, gpu_name, instance, prompt_id,
      util_pct, mem_pct, power_w, power_limit_w, detected_at, last_seen_at, active, detail)
     VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?)`,
    [String(a.worker || ''), a.gpu_index ?? null, String(a.gpu_name || ''), String(a.instance || ''),
     String(a.prompt_id || ''), a.util_pct ?? null, a.mem_pct ?? null, a.power_w ?? null,
     a.power_limit_w ?? null, at, at, String(a.detail || '').slice(0, 380)]);
  return Number(res.insertId);
}

export async function touchHangAlert(id, m) {
  await pool.query(
    'UPDATE comfy_hang_alerts SET last_seen_at=?, util_pct=?, mem_pct=?, power_w=? WHERE id=?',
    [Number(m.at) || Date.now(), m.util_pct ?? null, m.mem_pct ?? null, m.power_w ?? null, Number(id)]);
}

export async function closeHangAlert(id, at) {
  const t = Number(at) || Date.now();
  await pool.query('UPDATE comfy_hang_alerts SET active=0, ended_at=?, last_seen_at=? WHERE id=?', [t, t, Number(id)]);
}

export async function listHangAlerts(limit = 20) {
  const lim = Math.min(100, Math.max(1, Number(limit) || 20));
  const [rows] = await pool.query('SELECT * FROM comfy_hang_alerts ORDER BY id DESC LIMIT ?', [lim]);
  return rows.map((r) => ({
    id: Number(r.id), worker: r.worker, gpu_index: r.gpu_index, gpu_name: r.gpu_name || '',
    instance: r.instance || '', prompt_id: r.prompt_id || '',
    util_pct: r.util_pct, mem_pct: r.mem_pct, power_w: r.power_w, power_limit_w: r.power_limit_w,
    detected_at: Number(r.detected_at) || 0, last_seen_at: Number(r.last_seen_at) || 0,
    ended_at: Number(r.ended_at) || 0, active: !!r.active, detail: r.detail || '',
  }));
}

// ───────────────────────────── ComfyUI 报错自动修复事件 ─────────────────────────────

/** 记一条报错事件（同一 prompt_id 只记一次）。返回 { id, isNew }。 */
export async function recordErrorIncident({ worker, instance, prompt_id, error }) {
  const pid = String(prompt_id || '').trim();
  if (!pid) return { id: 0, isNew: false };
  const [rows] = await pool.query('SELECT id FROM comfy_error_incidents WHERE prompt_id=? LIMIT 1', [pid]);
  if (rows.length) return { id: Number(rows[0].id), isNew: false };
  const now = Date.now();
  const [res] = await pool.query(
    `INSERT INTO comfy_error_incidents (worker, instance, prompt_id, error, status, created_at, updated_at)
     VALUES (?,?,?,?, 'pending', ?, ?)`,
    [String(worker || ''), String(instance || ''), pid, String(error || '').slice(0, 780), now, now]);
  return { id: Number(res.insertId), isNew: true };
}

export async function setIncidentStatus(id, status, extra = {}) {
  const ok = { status, updated_at: Date.now() };
  if (extra.summary !== undefined) ok.summary = String(extra.summary || '').slice(0, 780);
  if (extra.session !== undefined) ok.dsh_session = String(extra.session || '').slice(0, 120);
  if (status === 'fixed') ok.fixed_at = Date.now();
  const cols = Object.keys(ok).map((k) => `${k}=?`).join(', ');
  await pool.query(`UPDATE comfy_error_incidents SET ${cols} WHERE id=?`,
    [...Object.values(ok), Number(id)]);
}

export async function listErrorIncidents(limit = 20) {
  const lim = Math.min(100, Math.max(1, Number(limit) || 20));
  const [rows] = await pool.query('SELECT * FROM comfy_error_incidents ORDER BY id DESC LIMIT ?', [lim]);
  return rows.map((r) => ({
    id: Number(r.id), worker: r.worker || '', instance: r.instance || '', prompt_id: r.prompt_id || '',
    error: r.error || '', status: r.status || '', dsh_session: r.dsh_session || '', summary: r.summary || '',
    created_at: Number(r.created_at) || 0, updated_at: Number(r.updated_at) || 0, fixed_at: Number(r.fixed_at) || 0,
  }));
}

// ───────────────────────────── MCP 修复服务登记 ─────────────────────────────

export async function mcpRegister(p) {
  const now = Date.now();
  await pool.query(
    `INSERT INTO mcp_connections (name, hostname, ip, version, started_at, last_seen)
     VALUES (?,?,?,?,?,?)
     ON DUPLICATE KEY UPDATE hostname=VALUES(hostname), ip=VALUES(ip),
       version=VALUES(version), started_at=VALUES(started_at), last_seen=VALUES(last_seen)`,
    [String(p.name || '?'), String(p.hostname || ''), String(p.ip || ''),
     String(p.version || ''), now, now]);
}

export async function mcpHeartbeat(name, version) {
  await pool.query(
    `UPDATE mcp_connections SET last_seen=?, version=COALESCE(?, version) WHERE name=?`,
    [Date.now(), version ? String(version) : null, String(name)]);
}

export async function mcpUpdateResult(p) {
  const ok = p.ok === true;
  await pool.query(
    'UPDATE mcp_connections SET update_status=?, update_error=? WHERE name=?',
    [ok ? 'ok' : 'failed', ok ? null : String(p.error || '').slice(0, 380), String(p.name || '')]);
}

export async function queryMcps() {
  const [rows] = await pool.query('SELECT * FROM mcp_connections ORDER BY last_seen DESC');
  return rows.map((r) => ({
    name: r.name, hostname: r.hostname || '', ip: r.ip || '', version: r.version || '',
    started_at: Number(r.started_at) || 0, last_seen: Number(r.last_seen) || 0,
    update_status: r.update_status || '', update_error: r.update_error || '',
  }));
}

// ───────────────────────────── 通用 jobs（job-mcp） ─────────────────────────────

function jobRow(r) {
  let payload = {};
  try { payload = JSON.parse(r.payload || '{}'); } catch { payload = {}; }
  return {
    id: Number(r.id), job_no: Number(r.job_no) || 0, kind: r.kind || 'task', title: r.title || '', description: r.description || '',
    payload, status: r.status || '', result: r.result || '', dsh_session: r.dsh_session || '',
    error: r.error || '', source: r.source || '', worker: r.worker || '', instance: r.instance || '',
    prompt_id: r.prompt_id || '', created_at: Number(r.created_at) || 0,
    started_at: Number(r.started_at) || 0, finished_at: Number(r.finished_at) || 0,
    conversation_id: r.conversation_id || '', wake_status: r.wake_status || '',
    wake_detail: r.wake_detail || '', woken_at: Number(r.woken_at) || 0,
    slot: r.slot || '',
    artifacts: (() => { try { return JSON.parse(r.artifacts || '[]'); } catch { return []; } })(),
  };
}

export async function createJob(j) {
  const now = Date.now();
  const jobNo = await _allocSeq('job_no');
  const [res] = await pool.query(
    `INSERT INTO jobs (kind, title, description, payload, status, source, worker, instance, prompt_id, created_at, conversation_id, job_no)
     VALUES (?,?,?,?, 'pending', ?,?,?,?,?,?,?)`,
    [String(j.kind || 'task'), String(j.title || '').slice(0, 180), String(j.description || ''),
     JSON.stringify(j.payload || {}), String(j.source || 'api'), String(j.worker || ''),
     String(j.instance || ''), String(j.prompt_id || ''), now, String(j.conversation_id || ''), jobNo]);
  return { id: Number(res.insertId), status: 'pending', job_no: jobNo };
}

export async function listJobs(limit = 20, status = '') {
  const lim = Math.min(100, Math.max(1, Number(limit) || 20));
  const args = [];
  let where = '';
  if (status) { where = 'WHERE status = ?'; args.push(String(status)); }
  args.push(lim);
  const [rows] = await pool.query(`SELECT * FROM jobs ${where} ORDER BY id DESC LIMIT ?`, args);
  return rows.map(jobRow);
}

export async function getJob(id) {
  const [rows] = await pool.query('SELECT * FROM jobs WHERE id=?', [Number(id)]);
  return rows.length ? jobRow(rows[0]) : null;
}

export async function updateJobStatus(id, status, extra = {}) {
  const now = Date.now();
  // 终态保护：cancelled / deleted 的 job 不允许被迟到的结果上报改回 pending/failed/done。
  // （实测：job #9013 已被取消，但重试器触发的那次跑完回报「provider 故障」，
  //   又把它改回 pending，于是它继续被重试 —— 已经在 cancel 的 job 还在烧配额。）
  try {
    const [cur] = await pool.query('SELECT status FROM jobs WHERE id=?', [Number(id)]);
    const curStatus = String((cur || [])[0]?.status || '');
    if (['cancelled', 'deleted'].includes(curStatus) && curStatus !== String(status)) {
      // 已经是终态 → 只更新结果文本，不改状态
      await pool.query(
        `UPDATE jobs SET result=?, error=?, dsh_session=? WHERE id=?`,
        [String(extra.result ?? '').slice(0, 4000), String(extra.error ?? '').slice(0, 580),
         String(extra.session ?? '').slice(0, 120), Number(id)]);
      return { ok: false, skipped: true, reason: `job 已是 ${curStatus}，忽略迟到状态 ${status}` };
    }
  } catch { /* 查不到就按正常流程走 */ }
  const fields = { status: String(status), };
  if (status === 'running') fields.started_at = now;
  if (['done', 'failed', 'cancelled'].includes(status)) fields.finished_at = now;
  if (extra.result !== undefined) fields.result = String(extra.result || '');
  if (extra.error !== undefined) fields.error = String(extra.error || '').slice(0, 580);
  if (extra.session !== undefined) fields.dsh_session = String(extra.session || '').slice(0, 120);
  const sets = Object.keys(fields).map((k) => `${k}=?`).join(', ');
  await pool.query(`UPDATE jobs SET ${sets} WHERE id=?`, [...Object.values(fields), Number(id)]);
}

// ───────────────────────────── ComfyUI 服务端口事件 ─────────────────────────────

export async function recordComfyServiceEvent(p) {
  const now = Date.now();
  const [res] = await pool.query(
    `INSERT INTO comfy_service_events (worker, instance, host, ip, port, args, error, attempts,
       event, status, attempt, ok, created_at, updated_at)
     VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)`,
    [String(p.worker || ''), String(p.instance || ''), String(p.host || ''), String(p.ip || ''),
     p.port ?? null, String(p.args || ''), String(p.error || '').slice(0, 580),
     p.attempts ?? null, String(p.event || ''), String(p.status || p.event || ''),
     p.attempt ?? null, p.ok === undefined ? null : (p.ok ? 1 : 0), now, now]);
  return Number(res.insertId);
}

export async function updateComfyServiceEvent(id, fields = {}) {
  const now = Date.now();
  const f = { updated_at: now };
  if (fields.status !== undefined) f.status = String(fields.status);
  if (fields.job_id !== undefined) f.job_id = Number(fields.job_id) || null;
  if (fields.error !== undefined) f.error = String(fields.error || '').slice(0, 580);
  const sets = Object.keys(f).map((k) => `${k}=?`).join(', ');
  await pool.query(`UPDATE comfy_service_events SET ${sets} WHERE id=?`, [...Object.values(f), Number(id)]);
}

/** 端口恢复：把该 worker+instance 尚未结束的事件标成 recovered。 */
export async function markComfyServiceRecovered(worker, instance) {
  const now = Date.now();
  await pool.query(
    `UPDATE comfy_service_events SET status='recovered', updated_at=?
     WHERE worker=? AND instance=? AND status IN ('down','repairing','auto-start','auto-start-ok')`,
    [now, String(worker || ''), String(instance || '')]);
}

export async function listComfyServiceEvents(limit = 20) {
  const lim = Math.min(100, Math.max(1, Number(limit) || 20));
  const [rows] = await pool.query('SELECT * FROM comfy_service_events ORDER BY id DESC LIMIT ?', [lim]);
  return rows.map((r) => ({
    id: Number(r.id), worker: r.worker || '', instance: r.instance || '', host: r.host || '',
    ip: r.ip || '', port: r.port ?? null, args: r.args || '', error: r.error || '',
    attempts: r.attempts ?? null, event: r.event || '', status: r.status || '',
    job_id: r.job_id ? Number(r.job_id) : 0, attempt: r.attempt ?? null,
    ok: r.ok === null || r.ok === undefined ? null : !!r.ok,
    created_at: Number(r.created_at) || 0, updated_at: Number(r.updated_at) || 0,
  }));
}

// ───────────────────────────── 生成任务队列（ComfyUI queue_tasks） ─────────────────────────────

function queueRow(r) {
  let prompt = null;
  try { prompt = JSON.parse(r.prompt_json || 'null'); } catch { prompt = r.prompt_json || null; }
  let artifacts = [];
  try { artifacts = JSON.parse(r.artifacts || '[]'); } catch { artifacts = []; }
  // 视频任务补算分辨率/步数：库里存了就用，没存（存量任务）就按 prompt 现场解析
  const isVideo = ['video_short', 'video_long'].includes(String(r.task_kind || ''));
  let vw = Number(r.video_width) || 0, vh = Number(r.video_height) || 0, vs = Number(r.video_steps) || 0;
  // 帧数：每段帧数（详情页显示）+ 各段之和。4070 每段必须 <277 帧（规约第 43 行），
  // 页面上能直接看出这个任务能不能上 12G 的 4070。
  const fr = isVideo && prompt ? parseVideoFrames(prompt) : { frames: 0, segments: [], total: 0, count: 0 };
  if (isVideo && prompt && (!vw || !vh || !vs)) {
    const sz = parseVideoSize(prompt);
    if (!vw) vw = sz.width;
    if (!vh) vh = sz.height;
    if (!vs) vs = parseVideoSteps(prompt);
  }
  return {
    id: Number(r.id), prompt, prompt_json: r.prompt_json || '',
    worker: r.worker || '', instance: r.instance || '',
    target_worker: r.target_worker || '', target_instance: r.target_instance || '',
    status: r.status || '', attempts: Number(r.attempts) || 0,
    max_attempts: Number(r.max_attempts) || 3, comfy_prompt_id: r.comfy_prompt_id || '',
    conversation_id: r.conversation_id || '', conversation_title: r.conversation_title || '', conversation_host: r.conversation_host || '', source: r.source || '',
    message: r.message || '', error: r.error || '', artifacts,
    created_at: Number(r.created_at) || 0, claimed_at: Number(r.claimed_at) || 0,
    produced_at: Number(r.produced_at) || 0, verified_at: Number(r.verified_at) || 0,
    finished_at: Number(r.finished_at) || 0, updated_at: Number(r.updated_at) || 0,
    wake_status: r.wake_status || '', wake_detail: r.wake_detail || '', woken_at: Number(r.woken_at) || 0,
    cancelled_at: Number(r.cancelled_at) || 0,
    title: r.title || r.message || '',
    task_uid: r.task_uid || '',
    task_no: Number(r.task_no) || 0,
    number: Number(r.task_no) ? String(Number(r.task_no)).padStart(3, '0') : '',
    task_kind: r.task_kind || '',
    // 视频分辨率（提交时从工作流解析）：低分辨率任务（<=832x480）在大卡都占用时可派 4060
    // 存量任务（提交时还没存这两列）在这里按 prompt 实时补算，详情照样能看到分辨率与步数
    video_width: vw,
    video_height: vh,
    video_steps: vs,
    video_frames: fr.frames,
    video_segments: fr.segments,
    video_total_frames: fr.total,
    attachments: (() => { try { const a = JSON.parse(r.attachments || '[]'); return Array.isArray(a) ? a : []; } catch { return []; } })(),
    linked_job_id: Number(r.linked_job_id) || 0,
    // Blender 渲染任务的产物目录名（<YYYYMMDD>-<NNNN>，每日从 0001 开始）
    blender_dir: r.blender_dir || '',
  };
}

/** 提交一个生成任务到队列。prompt 为 ComfyUI API 格式 workflow（对象或 JSON 字符串）。 */
/** 从 workflow 里推任务名：取 SaveVideo/SaveImage 节点的 filename_prefix 文件名部分。 */
/** 机器型名字（UUID / 哈希 / 纯编号 / T-任务ID）不能当任务名称。 */
const MACHINE_TITLE_RE = /^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{16,}|T-\d{8}-[0-9a-zA-Z]+|job#?\d+|#?\d+)$/i;
export function looksLikeMachineTitle(t) {
  return MACHINE_TITLE_RE.test(String(t || '').trim());
}
/** 占位/对话名/类型名不算任务名称：必须说明任务内容（如「男孩打拳 v010 第2版」）。 */
const GENERIC_TITLE_RE = /^(?:未命名.*|(?:图片|视频|短视频|语音|识别|音乐|生成)任务|.*·(?:图片|视频|短视频|语音|识别|音乐|生成)任务|.*·(?:图片|视频|短视频|语音|识别|音乐|生成)|.*（名称待补）)$/;
export function looksLikePlaceholderTitle(t, convTitle = '') {
  const s = String(t || '').trim();
  if (!s || looksLikeMachineTitle(s)) return true;
  if (GENERIC_TITLE_RE.test(s)) return true;
  const c = String(convTitle || '').trim();
  if (c && (s === c || s.startsWith(c + '·'))) return true;
  return false;
}
function deriveContentTitle(promptObj, taskKind = '') {
  // 从工作流 prompt 内容提取可读任务名（旧客户端/UUID/占位/缺标题时兜底；不用 UUID/对话名/类型占位）
  // Blender 渲染任务：用 blend 文件名（或 prompt.title）当任务名
  if (promptObj && typeof promptObj === 'object' && (String(taskKind || '') === 'blender' || promptObj.kind === 'blender' || typeof promptObj.blend === 'string')) {
    const t0 = String(promptObj.title || '').trim();
    if (t0) return t0.slice(0, 60);
    const f = String(promptObj.blend || '').split(/[\\/]/).pop() || '';
    const base = f.replace(/\.blend$/i, '').trim();
    if (base) return ('Blender·' + base).slice(0, 60);
    return 'Blender 渲染';
  }
  const classes = []; const texts = [];
  try {
    for (const node of Object.values(promptObj || {})) {
      if (!node || typeof node !== 'object') continue;
      classes.push(String(node.class_type || ''));
      const ins = node.inputs || {};
      for (const k of ['prompt', 'subject_definitions', 'text', 'caption', 'lyrics', 'tags']) {
        const v = ins[k];
        if (typeof v === 'string' && v.trim() && !texts.includes(v.trim())) texts.push(v.trim());
      }
    }
  } catch { /* ignore */ }
  const low = texts.join(' ').toLowerCase(); const ct = classes.join(' ');
  if (low.includes('dusk urban canyon') || low.includes('wet rain-slick asphalt')) return '黄昏雨后城市峡谷·FPV视频';
  if (low.includes('golden-hour downtown street canyon') || low.includes('downtown street canyon')) return '黄金时刻城市峡谷·FPV视频';
  if (low.includes('top edge of a tall downtown tower')) return (ct.includes('SaveVideo') || ct.includes('MiniMaxH3')) ? '黄金时刻高楼顶俯瞰·FPV视频' : '黄金时刻高楼顶俯瞰';
  if (low.includes('establishing view of a modern downtown city canyon')) return '黄金时刻城市峡谷全景';
  if (ct.includes('MiniMaxMusic3') || ct.includes('Music')) {
    if (low.includes('taiko')) return '南拳训练打击乐·太鼓版（纯器乐）';
    if (low.includes('kung fu') || low.includes('kung-fu') || low.includes('percussion')) return '南拳训练打击乐（纯器乐）';
    return '器乐配乐';
  }
  if (ct.includes('GetVideoComponents') && ct.includes('ImageFromBatch') && ct.includes('LoadVideo')) return '视频抽帧';
  for (const t of texts) {
    const tt = String(t).trim().replace(/\n/g, ' ');
    if (/^subject_definitions/i.test(tt) || looksLikeMachineTitle(tt)) continue;
    const m = /[\u4e00-\u9fff][^。！？\n]{1,40}/.exec(tt);
    if (m) {
      const cand = m[0].replace(/[，。；;\s]+$/g, '');
      if (cand && !looksLikePlaceholderTitle(cand)) return cand.slice(0, 30);
    }
  }
  for (const t of texts) {
    const tt = String(t).trim().replace(/\n/g, ' ');
    if (/^subject_definitions/i.test(tt) || tt.length < 6 || looksLikeMachineTitle(tt)) continue;
    const cand = tt.split(/\s+/).slice(0, 7).join(' ').slice(0, 48).replace(/[ ,.;:]+$/g, '');
    if (cand) return cand;
  }
  if (/SaveVideo|CreateVideo|MiniMaxH3/.test(ct)) return '视频生成';
  if (/MiniMaxMusic3|Music/.test(ct)) return '器乐配乐';
  if (/SaveAudio|SpeechKokoroTTS|LoadAudio/.test(ct)) return '语音生成';
  if (/SaveImage|LoadImage|UNETLoader|CLIPTextEncode/.test(ct)) return '图片生成';
  return '生成内容';
}

function deriveTaskTitle(promptObj) {
  try {
    for (const node of Object.values(promptObj || {})) {
      const fp = node?.inputs?.filename_prefix;
      if (typeof fp === 'string' && fp.trim()) {
        const base = fp.trim().split(/[\\/]/).pop();
        // 跳过 UUID/哈希/编号：canvas 的 nodeId 不是任务名称
        if (base && !looksLikeMachineTitle(base)) return base.slice(0, 160);
      }
    }
  } catch { /* ignore */ }
  return '';
}

async function _allocSeq(name, max = 0) {
  // 单调递增、不循环（max 保留旧参数兼容，但不再回绕；999 之后就是 1000、10000…）
  await pool.query('CREATE TABLE IF NOT EXISTS cf_counters (name VARCHAR(64) PRIMARY KEY, value BIGINT NOT NULL)');
  await pool.query('INSERT IGNORE INTO cf_counters (name, value) VALUES (?, 0)', [name]);
  await pool.query('UPDATE cf_counters SET value = value + 1 WHERE name=?', [name]);
  const [[r]] = await pool.query('SELECT value FROM cf_counters WHERE name=?', [name]);
  return Number(r?.value) || 1;
}

async function _backfillSeq(table, col, counter) {
  await pool.query('CREATE TABLE IF NOT EXISTS cf_counters (name VARCHAR(64) PRIMARY KEY, value INT NOT NULL)');
  const [[mx]] = await pool.query(`SELECT COALESCE(MAX(${col}),0) m FROM ${table}`);
  await pool.query('INSERT IGNORE INTO cf_counters (name, value) VALUES (?, ?)', [counter, Number(mx?.m) || 0]);
  const [rows] = await pool.query(`SELECT id FROM ${table} WHERE ${col} IS NULL ORDER BY id ASC`);
  for (const r of rows) {
    await pool.query('UPDATE cf_counters SET value = value + 1 WHERE name=?', [counter]);
    const [[v]] = await pool.query('SELECT value FROM cf_counters WHERE name=?', [counter]);
    await pool.query(`UPDATE ${table} SET ${col}=? WHERE id=?`, [Number(v?.value) || 1, Number(r.id)]);
  }
}

/** 任务类型自动识别（供提交时自动派卡）：asr / tts / video_short / video_long / image / '' */
const FRAME_INPUT_KEYS = ['length', 'num_frames', 'frames', 'video_length', 'frame_count', 'n_frames'];
const VIDEO_CLASS_HINTS = ['minimaxh3', 'videogeneration', 'animatediff', 'hunyuanvideo', 'wan', 'ltxvideo', 'svd'];
export function inferTaskKind(prompt) {
  try {
    if (!prompt || typeof prompt !== 'object') return '';
    // Blender 渲染任务（白模渲染）：prompt 不是 ComfyUI 工作流，而是花括号里的作业单
    // （含 blend 字段 / kind==='blender' / task==='blender' 任一即可识别）
    if (String(prompt.kind || '') === 'blender' || String(prompt.task || '') === 'blender'
        || typeof prompt.blend === 'string' || prompt.blender === true) return 'blender';
    const nodes = Object.values(prompt).filter((n) => n && typeof n === 'object');
    const classes = nodes.map((n) => String(n.class_type || ''));
    if (classes.some((c) => /ASR|SenseVoice|Whisper|SpeechRecognition/i.test(c))) return 'asr';
    if (classes.some((c) => /TTS|TextToSpeech|Kokoro|CosyVoice|SpeechSynthes/i.test(c))) return 'tts';
    const videoHint = VIDEO_CLASS_HINTS.some((h) => classes.some((c) => c.toLowerCase().includes(h)));
    let segs = 0;
    let frames = 0;
    for (const n of nodes) {
      const low = String(n.class_type || '').toLowerCase();
      const inputs = n.inputs || {};
      let f = 0;
      for (const k of FRAME_INPUT_KEYS) {
        const v = inputs[k];
        if (typeof v === 'number' && Number.isFinite(v) && v > 0) { f = v; break; }
      }
      if (!f) continue;
      if (/(context|trim|concat|combine|save)/.test(low)) continue;
      segs += 1;
      frames += f;
    }
    if (videoHint || (segs > 0 && frames > 0)) {
      // ≤150 帧（约 5~6 秒 @24fps）且只有 1 段 → 单段短视频；否则多段长视频
      if (segs <= 1 && frames <= 150) return 'video_short';
      return 'video_long';
    }
    if (classes.some((c) => /SaveImage|KSampler|SamplerCustom|Flux|QwenImage/i.test(c))) return 'image';
    return '';
  } catch { return ''; }
}

/**
 * 声明 task_kind 与工作流实际推断不一致 → 返回错误说明，否则 ''。
 * 实测 #395：FluxProExpand + SaveImage（图片工作流）被声明成 video_long，
 * 于是绕过「图片固定 4060」的规则派到了 4070，白占一张大卡还失败。
 * 只有推断得出明确类型（image/tts/asr/video_short/video_long）时才比对。
 */
export function taskKindMismatch(promptObj, declared) {
  const d = String(declared || '').trim();
  if (!d) return '';
  if (d === 'blender') return '';
  const inferred = inferTaskKind(promptObj);
  if (!inferred) return '';
  const video = (k) => k === 'video_short' || k === 'video_long';
  if (inferred === d) return '';
  if (video(inferred) && video(d)) return '';   // short/long 之间不较真
  return `task_kind 写的是 ${d}，但按工作流结构推断应为 ${inferred}`
    + '（声明与工作流不符会让派卡走错档位，实测 #395 图片工作流声明 video_long 被派到 4070）';
}

/** 任务类型对应的显卡角色：只有 image/TTS/ASR 固定 4060；视频（video_short/video_long）一律交给 4070/5060ti（target_instance 留空，谁空谁接）。 */
// 低分辨率视频：宽 <= 832 且 高 <= 480。
// 这类任务允许在 4070/5060ti 都占用时落到 4060（4060 上已装好 H3 模型，只是慢）。
export const LOWRES_VIDEO_MAX_W = 832;
export const LOWRES_VIDEO_MAX_H = 480;

/** 判断是不是低分辨率视频任务（宽高都要在阈值内）。 */
export function isLowResVideo(width, height) {
  const w = Number(width) || 0, h = Number(height) || 0;
  return w > 0 && h > 0 && w <= LOWRES_VIDEO_MAX_W && h <= LOWRES_VIDEO_MAX_H;
}

/** 从工作流里解析视频尺寸（宽、高）。
 *
 * H3 视频节点（MiniMaxH3*ToVideo）的 width/height 可能是数字，
 * 也可能是 ["节点id", 0] 指向一个 PrimitiveInt（尺寸在别的节点上）。
 * 多段工作流里各段尺寸可能不同，取面积最小的那段（最保守）。
 */
export function parseVideoSize(promptObj) {
  if (!promptObj || typeof promptObj !== 'object') return { width: 0, height: 0 };
  const valOf = (v) => {
    if (typeof v === 'number' && Number.isFinite(v)) return Math.round(v);
    if (typeof v === 'string' && /^\d+$/.test(v.trim())) return parseInt(v.trim(), 10);  // 数字字符串也认
    if (Array.isArray(v) && v.length === 2 && typeof v[0] === 'string' && typeof v[1] === 'number') {
      const src = promptObj[v[0]];
      // PrimitiveInt 的值在 inputs.value（输出槽 0 只是引用），其他节点按槽位取值
      const sv = src && src.inputs
        ? (src.inputs[v[1]] !== undefined ? src.inputs[v[1]] : src.inputs.value)
        : undefined;
      if (typeof sv === 'number' && Number.isFinite(sv)) return Math.round(sv);
      if (typeof sv === 'string' && /^\d+$/.test(sv)) return parseInt(sv, 10);
    }
    return 0;
  };
  let width = 0, height = 0;
  for (const node of Object.values(promptObj)) {
    if (!node || typeof node !== 'object') continue;
    const ct = String(node.class_type || '');
    if (!/video/i.test(ct)) continue;              // 只认视频节点
    const ins = node.inputs || {};
    if (!('width' in ins) || !('height' in ins)) continue;
    const w = valOf(ins.width), h = valOf(ins.height);
    if (!w || !h) continue;
    if (!width || !height || w * h < width * height) { width = w; height = h; }
  }
  return { width, height };
}

/** 从工作流里解析采样步数。
 *
 * H3 的步数链是「sigmas → BasicScheduler → steps → PrimitiveInt」，
 * 所以找带 steps 输入的调度器节点（BasicScheduler / KSampler 等），顺着引用取到数值。
 */
export function parseVideoSteps(promptObj) {
  if (!promptObj || typeof promptObj !== 'object') return 0;
  const valOf = (v) => {
    if (typeof v === 'number' && Number.isFinite(v)) return Math.round(v);
    if (typeof v === 'string' && /^\d+$/.test(v.trim())) return parseInt(v.trim(), 10);   // 数字字符串也认
    if (Array.isArray(v) && v.length === 2 && typeof v[0] === 'string' && typeof v[1] === 'number') {
      const src = promptObj[v[0]];
      const sv = src && src.inputs
        ? (src.inputs[v[1]] !== undefined ? src.inputs[v[1]] : src.inputs.value)
        : undefined;
      if (typeof sv === 'number' && Number.isFinite(sv)) return Math.round(sv);
      if (typeof sv === 'string' && /^\d+$/.test(sv)) return parseInt(sv, 10);
    }
    return 0;
  };
  const steps = new Set();
  for (const node of Object.values(promptObj)) {
    if (!node || typeof node !== 'object') continue;
    const ins = node.inputs || {};
    const ct = String(node.class_type || '');
    // 调度器类节点的 steps；KSampler 类节点自身也有 steps
    if (!('steps' in ins)) continue;
    if (!/scheduler|sampler/i.test(ct)) continue;
    const v = valOf(ins.steps);
    if (v > 0) steps.add(v);
  }
  if (!steps.size) return 0;
  // 多段工作流里各段步数一般相同；不一致时取最小（最保守）
  return Math.min(...steps);
}

/**
 * 从工作流里解析视频帧数（每段）。
 *
 * H3 多段工作流每段一个 MiniMaxH3ReferenceToVideo 节点，inputs.length 是该段帧数；
 * 帧网格合法值是 5+17k（最高 260 帧的 4070 限制见规约第 43 行）。
 * 返回 { frames, segments, total, count }：
 *   · segments = 各段帧数（按节点顺序）
 *   · frames   = 单段时等于该段帧数；多段时取最大值（保守，最能代表显存压力）
 *   · total    = 各段帧数之和
 */
export function parseVideoFrames(promptObj) {
  const empty = { frames: 0, segments: [], total: 0, count: 0 };
  if (!promptObj || typeof promptObj !== 'object') return empty;
  const valOf = (v) => {
    if (typeof v === 'number' && Number.isFinite(v)) return Math.round(v);
    // 数字字符串也认：工作流里 length 常写成 '141'（实测 #342 就是字符串），
    // 不认的话帧数解析成 0 → 帧数上限判定与详情页帧数全部失效
    if (typeof v === 'string' && /^\d+$/.test(v.trim())) return parseInt(v.trim(), 10);
    if (Array.isArray(v) && v.length === 2 && typeof v[0] === 'string' && typeof v[1] === 'number') {
      const src = promptObj[v[0]];
      const sv = src && src.inputs
        ? (src.inputs[v[1]] !== undefined ? src.inputs[v[1]] : src.inputs.value)
        : undefined;
      if (typeof sv === 'number' && Number.isFinite(sv)) return Math.round(sv);
      if (typeof sv === 'string' && /^\d+$/.test(sv)) return parseInt(sv, 10);
    }
    return 0;
  };
  const LEN_KEYS = ['length', 'num_frames', 'frame_count', 'frames', 'video_length', 'n_frames'];
  const segments = [];
  for (const node of Object.values(promptObj)) {
    if (!node || typeof node !== 'object') continue;
    const ins = node.inputs || {};
    const ct = String(node.class_type || '');
    // 视频类节点：H3 系列 / 类名含 video / 采样器带 length
    const looksVideo = /video|minimax|h3/i.test(ct);
    for (const key of LEN_KEYS) {
      if (!(key in ins)) continue;
      if (!looksVideo && !/video/i.test(ct)) continue;
      const v = valOf(ins[key]);
      if (v > 0) { segments.push(v); break; }
    }
  }
  if (!segments.length) return empty;
  // ⚠ 不能去重：多段工作流里多段可能同长（实测 #329 有两段 277、两段 192），
  //   去重会漏算总帧数（1995 被算成 1526）。按节点顺序保留全部段。
  const list = segments.slice().sort((a, b) => b - a);   // 降序：最大段排前面，便于看显存压力
  return {
    frames: Math.max(...list),
    segments: list,
    total: list.reduce((a, b) => a + b, 0),
    count: list.length,
  };
}

/**
 * 工作流里有没有 ControlNet 节点（视频任务不派 4060）。
 *
 * 依据（2026-12-24 实测）：
 *   · 4060 跑同类任务（124 帧 / 20 步）要 47~72 分钟，5060ti 只要 15 分钟、4070 27 分钟
 *     → 4060 慢 3~4.7 倍；再叠加 ControlNet 的额外模型与推理，只会更慢
 *   · 真正带 ControlNet 节点的任务（MiniMaxH3FunControlNetApply）实测在 4070 上跑（#70）
 *   · 三台卡都装了 26 个 ControlNet 节点，所以是「慢」而不是「跑不了」
 */
export function hasControlNetNode(promptObj) {
  if (!promptObj || typeof promptObj !== 'object') return false;
  for (const n of Object.values(promptObj)) {
    if (n && typeof n === 'object' && /controlnet/i.test(String(n.class_type || ''))) return true;
  }
  return false;
}

export function roleTargetInstance(taskKind) {
  if (['image', 'tts', 'asr'].includes(String(taskKind || ''))) return '4060';
  return '';
}

export async function createQueueTask(p) {
  const promptObj = typeof p.prompt === 'string' ? JSON.parse(p.prompt) : p.prompt;
  if (!promptObj || typeof promptObj !== 'object' || Array.isArray(promptObj)) {
    throw new Error('prompt 必须是对象（ComfyUI API 格式的 workflow 或 Blender 渲染作业单）');
  }
  const now = Date.now();
  let title = String(p.title || '').trim();
  const message = String(p.message || '').slice(0, 900);
  // 唯一识别码：优先用调用方传入的 task_id / task_uid；没有就自动生成 T-YYYYMMDD-xxxxxx
  const _d = new Date(now + 8 * 3600 * 1000);
  const _ymd = `${_d.getUTCFullYear()}${String(_d.getUTCMonth() + 1).padStart(2, '0')}${String(_d.getUTCDate()).padStart(2, '0')}`;
  const _rand = Math.random().toString(16).slice(2, 8).padEnd(6, '0');
  const taskUid = String(p.task_id || p.task_uid || `T-${_ymd}-${_rand}`).slice(0, 64);
  const taskNo = await _allocSeq('queue_task_no');
  // 任务类型：调用方没填时由 serv 从工作流结构自动识别（图/语音/单段短视频/长视频）
  let taskKind = String(p.task_kind || '').trim().slice(0, 24);
  if (!taskKind) taskKind = inferTaskKind(promptObj);
  // 显卡任务分配：image/TTS/ASR → 4060；所有视频（video_short/video_long）→ 4070/5060ti（4060 不接视频）
  let targetInst = String(p.target_instance || '').trim();
  const roleInst = roleTargetInstance(taskKind);
  if (taskKind === 'blender') targetInst = 'blender';         // Blender 渲染任务固定派给 worker 的 blender 实例
  else if (roleInst) targetInst = roleInst;                   // image/TTS/ASR 固定 4060（即使提交方写错成 4070）
  // 视频默认不派 4060；但**显式指定** target_instance=4060 时保留（测试/运维通道，
  // 如「4060 能不能跑 1344×768」这类能力边界测试）。
  else if ((taskKind === 'video_long' || taskKind === 'video_short') && targetInst === '4060') targetInst = '4060';
  // 目标显卡自动修正（兜底）：含 >=277 帧 H3 段的工作流只能发 5060ti（16G），
  // 12G 的 4070 会显存换页死锁。提交入口已改，这里再兜一层防别的调用路径漏过。
  {
    const _corr = correctTargetInstanceForPrompt(promptObj, taskKind, targetInst);
    if (_corr.auto_corrected) targetInst = _corr.instance;
  }
  // 任务名称应说明内容；UUID/编号/对话名/类型占位/缺失时从 prompt 内容提取（旧插件也能自动得到内容名）
  if (looksLikePlaceholderTitle(title, p.conversation_title)) title = deriveContentTitle(promptObj, taskKind) || '';
  if (!title || looksLikePlaceholderTitle(title, p.conversation_title)) {
    title = ({ image: '图片生成', tts: '语音生成', asr: '语音识别', video_short: '短视频生成', video_long: '视频生成', blender: 'Blender 渲染' })[String(taskKind || '')] || '生成内容';
  }
  title = title.slice(0, 180);
  // 自动从 prompt 提取的标题常重名（如多个「黄昏雨后城市峡谷·FPV视频」）——加队列号后缀区分
  if (p.title_auto && taskNo) title = `${title} #${taskNo}`.slice(0, 180);
  // 短任务已按规约固定 4060：若调用方同时钉了 target_worker（如旧插件钉 10600 × 4060 实例不存在），
  // 两者会自相矛盾导致任务永远匹配不到；此时以规约为准，忽略 target_worker。
  const targetWorker = (roleInst && taskKind !== 'blender') ? '' : String(p.target_worker || '').trim();
  // Blender 渲染任务：产物目录名 <YYYYMMDD>-<NNNN>（每日从 0001 开始；存 serv artifacts/blender/<该值>/）
  let blenderDir = '';
  if (taskKind === 'blender') {
    const _seq = await _allocSeq('blender_no_' + _ymd);
    blenderDir = `${_ymd}-${String(_seq).padStart(4, '0')}`;
  }
  // 附件：自动匹配 serv 素材注册表里被这个工作流引用的文件名；也支持调用方直接传 attachments
  let attachments = _mergeAttachments([], Array.isArray(p.attachments) ? p.attachments : []);
  try {
    const reg = await listInputsRegistry();
    const auto = attachmentsForPrompt(promptObj, reg);
    if (auto.length) attachments = _mergeAttachments(attachments, auto);
    // 自动补登记：工作流引用了某个素材文件名，但注册表里没有（文件却在素材库里）→
    // 登记它并加进附件，worker 领任务时就会自动拉取。
    // 不做这一步的话，ComfyUI 那边会报 "Invalid image file"（实测 #286~#288 就是这么来的）。
    const regNames = new Set(reg.map((r) => r.name));
    const missing = promptReferencedFiles(promptObj).filter((n) => !regNames.has(n));
    if (missing.length) {
      const storeFiles = await listInputStoreFiles();
      const byName = new Map(storeFiles.map((f) => [f.name, f]));
      const added = [];
      for (const nm of missing) {
        const f = byName.get(nm);
        if (!f) continue;
        try { await upsertInput(nm, f.md5, f.bytes); } catch { /* 登记失败不挡提交 */ }
        added.push({ name: nm, md5: f.md5, bytes: f.bytes });
      }
      if (added.length) attachments = _mergeAttachments(attachments, added);
    }
  } catch { /* 忽略 */ }
  // 视频尺寸：低分辨率任务（宽<=832 且 高<=480）在大卡都占用时允许落到 4060
  const vsize = (taskKind === 'video_long' || taskKind === 'video_short') ? parseVideoSize(promptObj) : { width: 0, height: 0 };
  const [res] = await pool.query(
    `INSERT INTO queue_tasks (prompt_json, target_worker, target_instance, status, attempts, max_attempts,
       conversation_id, conversation_title, conversation_host, source, title, message, created_at, updated_at, task_uid, task_no, task_kind, attachments,
       video_width, video_height, blender_dir)
     VALUES (?,?,?, 'pending', 0, ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`,
    [JSON.stringify(promptObj), targetWorker, targetInst,
     Math.max(1, Math.min(10, Number(p.max_attempts) || 3)),
     String(p.conversation_id || ''), String(p.conversation_title || ''), String(p.conversation_host || ''), String(p.source || 'api'), title, message, now, now, taskUid, taskNo, taskKind,
     JSON.stringify(attachments), vsize.width || null, vsize.height || null, blenderDir || null]);
  return { id: Number(res.insertId), status: 'pending', title, task_uid: taskUid, task_no: taskNo, task_kind: taskKind,
    target_instance: targetInst, blender_dir: blenderDir, conversation_id: String(p.conversation_id || ''), conversation_title: String(p.conversation_title || ''), attachments };
}

/** 列表查询的轻量列集：不含 prompt_json（工作流 JSON，单条约 30~70KB）。 */
const QUEUE_LIST_COLS = `id, worker, instance, target_worker, target_instance, status, attempts, max_attempts,
  comfy_prompt_id, conversation_id, source, message, error, artifacts, created_at, claimed_at, produced_at,
  verified_at, finished_at, updated_at, wake_status, wake_detail, woken_at, cancelled_at, title,
  linked_job_id, task_uid, task_no, task_kind, attachments, conversation_title, conversation_host, video_width, video_height,
  blender_dir`;

export async function listQueueTasks(limit = 20, status = '', offset = 0, dateFrom = '', dateTo = '', dateLegacy = '', includePrompt = false, sort = '') {
  // 上限 300：前端固定请求 limit=200，而队列条数已 291 —— 原来的 100 上限
  // 会把排序靠后的 withdrawn（已撤回）任务整个挤出页面，用户永远看不到「已撤回」标记。
  const lim = Math.min(300, Math.max(1, Number(limit) || 20));
  const off = Math.max(0, Number(offset) || 0);
  const conds = [];
  const args = [];
  if (status) {
    // 支持逗号分隔的多状态（前端一次拉全部未完成状态）
    const list = String(status).split(',').map((x) => x.trim()).filter(Boolean);
    if (list.length === 1) { conds.push('status = ?'); args.push(list[0]); }
    else if (list.length > 1) {
      conds.push(`status IN (${list.map(() => '?').join(',')})`);
      args.push(...list);
    }
  }
  // 日期范围检索（北京时间 UTC+8 自然日；date 为旧参数，等同 from=to=date）
  const reDate = /^\d{4}-\d{2}-\d{2}$/;
  const from = reDate.test(String(dateFrom || '')) ? String(dateFrom) : (reDate.test(String(dateLegacy || '')) ? String(dateLegacy) : '');
  const to = reDate.test(String(dateTo || '')) ? String(dateTo) : from;
  if (from) {
    const start = new Date(`${from}T00:00:00+08:00`).getTime();
    conds.push('created_at >= ?');
    args.push(start);
  }
  if (to) {
    const end = new Date(`${to}T00:00:00+08:00`).getTime() + 24 * 3600 * 1000;
    conds.push('created_at < ?');
    args.push(end);
  }
  const where = conds.length ? 'WHERE ' + conds.join(' AND ') : '';
  const [[cnt]] = await pool.query(`SELECT COUNT(*) AS n FROM queue_tasks ${where}`, args);
  // 排序：进行中 → 排队（待领取）→ 已产出待校验 → 失败 → 已完成 → 已取消；同状态内新任务在前
  // 默认不查 prompt_json：列表页每 3 秒轮询一次，200 条 × ~35KB 工作流 = 7.4MB/次（实测 4 秒/次），
  // 前端队列页完全不使用 prompt；只有显式 include_prompt=1（如 MCP list_tasks(include_prompt=true)）才带。
  const cols = includePrompt ? '*' : QUEUE_LIST_COLS + ', NULL AS prompt_json';
  // sort='latest'：**按最近变动时间倒序**（verified/cancelled 等终态用 finished_at，
  // 未完成用 updated_at），让「刚完成的任务」排在最前。
  // 默认排序把 withdrawn 排在 verified 前面（实测 withdrawn 199 条把 verified 全挤到
  // limit 之外 → 前端「已完成」只显示到 12/21 的老任务，最近完成的看不到）。
  const orderSql = String(sort || '').toLowerCase() === 'latest'
    ? `ORDER BY COALESCE(NULLIF(finished_at,0), updated_at, created_at) DESC, id DESC`
    : `ORDER BY FIELD(status, 'running', 'locked', 'pending', 'produced', 'error', 'failed',
                    'withdrawn', 'cancelled', 'verified', 'deleted'), id DESC`;
  const [rows] = await pool.query(
    `SELECT ${cols} FROM queue_tasks ${where}
     ${orderSql}
     LIMIT ? OFFSET ?`, [...args, lim, off]);
  return { total: Number(cnt?.n) || 0, tasks: rows.map(queueRow) };
}

/** 按队列显示的三位编号（task_no）查任务；循环编号可能重复，优先进行中/最新。 */
export async function getQueueTaskByNo(taskNo) {
  const [rows] = await pool.query(
    `SELECT * FROM queue_tasks WHERE task_no=? ORDER BY
       (status IN ('pending','locked','running','produced')) DESC, id DESC LIMIT 1`,
    [Number(taskNo)]);
  return rows.length ? queueRow(rows[0]) : null;
}

export async function getQueueTask(id) {
  const [rows] = await pool.query('SELECT * FROM queue_tasks WHERE id=?', [Number(id)]);
  return rows.length ? queueRow(rows[0]) : null;
}

/** worker 领取一个任务（事务 + FOR UPDATE SKIP LOCKED）：匹配 worker/instance 或任意实例。 */
export async function claimQueueTask(worker, instance, opts = {}) {
  const conn = await pool.getConnection();
  try {
    await conn.beginTransaction();
    // 能力过滤：任务声明 task_kind 时，只有声明该 kind 的 worker 才领（kind 为空 = 通用任务）。
    const caps = await workerCapabilities(worker);
    const kinds = Array.isArray(caps?.kinds) && caps.kinds.length ? caps.kinds.map(String) : null;
    const kindCond = kinds
      ? `AND (task_kind IS NULL OR task_kind='' OR task_kind IN (${kinds.map(() => '?').join(',')}))`
      : '';
    const kindArgs = kinds ? kinds : [];
    // Blender 渲染任务与 ComfyUI 的卡实例严格隔离：
    //   · instance='blender' 只领 task_kind='blender'
    //   · 其它实例（4060/4070/5060ti）绝不领 task_kind='blender'
    const isBlenderInst = String(instance || '') === 'blender';
    const blenderCond = isBlenderInst
      ? "AND task_kind = 'blender'"
      : "AND (task_kind IS NULL OR task_kind='' OR task_kind <> 'blender')";
    // 三卡角色规则：
    //   · 任务按类型派卡——image/tts/asr 固定 target=4060；video_short/video_long 交给 4070/5060ti（target 留空；4060 不接视频）
    //   · 本卡任务优先；空 target 的任务谁空闲谁领
    //   · 软约束：5060ti(16G) 可接 4070(12G) 的任务（反向不行，防 OOM）
    //   · 溢出：4060 忙/离线时，大卡可接原本派给 4060 的 image/TTS/ASR 任务（opts.allowOverflow4060=1），避免大卡空转
    //   · 能力过滤：只领自己声明能承接的 task_kind
    const allowOverflow = opts && opts.allowOverflow4060 ? 1 : 0;
    // 4060 在大卡还空闲时先不领视频任务（大卡优先；大卡都忙了才轮到 4060 接低分辨率视频）
    // 同上：显式指定 4060 的任务不受「大卡空闲时 4060 不领视频」限制
    const excludeVideoCond = (opts && opts.excludeVideoKinds)
      ? "AND (task_kind IS NULL OR task_kind='' OR task_kind NOT IN ('video_short','video_long') OR target_instance = '4060')"
      : '';
    const [rows] = await conn.query(
      `SELECT * FROM queue_tasks
       WHERE status='pending'
         AND (target_worker IS NULL OR target_worker='' OR target_worker=?)
         AND (target_instance IS NULL OR target_instance='' OR target_instance=?
              OR (?='5060ti' AND target_instance='4070')
              OR (?=1 AND target_instance='4060'))
         ${kindCond}
         ${blenderCond}
         AND ((task_kind IS NULL OR task_kind='' OR task_kind NOT IN ('image','tts','asr')) OR ? >= 6)
         -- 视频能否派给本实例：4060 放宽到「小视频/低分辨率/显式指定」，具体是否派由 JS（_pickDispatchCandidate）判断
         AND ((task_kind IS NULL OR task_kind='' OR task_kind NOT IN ('video_short','video_long')) OR ? >= 12
              OR (COALESCE(video_width,0)>0 AND COALESCE(video_width,0)<=832
                  AND COALESCE(video_height,0)>0 AND COALESCE(video_height,0)<=480)
              OR target_instance = '4060'
              OR ? = '4060')
         -- 4060 的任务分工（2026-12-24 定）：
         --   · 视频任务（video_short/video_long）：4060 忙/离线时**允许** 4070/5060ti 溢出接走
         --     （走 allowOverflow4060=1 那条 OR；4060 空闲时只有 4060 领）
         --   · 图片/TTS/ASR：**只能由 4060 完成** —— 4060 忙时就在队列里等，大卡不许接
         AND NOT (target_instance = '4060' AND ? <> '4060'
                  AND (task_kind IS NULL OR task_kind = ''
                       OR task_kind NOT IN ('video_short','video_long')))
         ${excludeVideoCond}
       ORDER BY
         CASE WHEN target_instance = ? THEN 0
              WHEN target_instance IS NULL OR target_instance='' THEN 1
              ELSE 2 END,
         CASE WHEN task_kind IS NULL OR task_kind='' THEN 0 ELSE 1 END,
         created_at ASC, id ASC
       LIMIT 20 FOR UPDATE SKIP LOCKED`,
      [String(worker || ''), String(instance || ''), String(instance || ''), allowOverflow,
       ...kindArgs, Number(caps?.vram_gb) || 0, Number(caps?.vram_gb) || 0, String(instance || ''), String(instance || ''),
       String(instance || '')]);
    if (!rows.length) {
      await conn.commit();
      return null;
    }
    // 4070（12G）帧数硬约束（与 dispatchTaskToIdle 同规则）：
    // 含 >=277 帧的 MiniMaxH3ReferenceToVideo 段的任务只能发 5060ti（16G），
    // **哪怕提交时指定了 4070 也不派 4070** —— 否则会显存换页死锁假死（实测 #329）。
    const nowMs = Date.now();
    let ctx = { now: nowMs };
    if (String(instance || '') === '4060') {
      try { ctx.bigFreeAtMs = await _bigGpuFreeAtMs(conn, nowMs); } catch { /* 查不到按 now */ }
      ctx.bigGpuOnline = opts && opts.bigGpuOnline ? opts.bigGpuOnline : {};
      ctx.bigGpuBusy = opts && opts.bigGpuBusy ? opts.bigGpuBusy : {};
    }
    const r = _pickDispatchCandidate(rows, String(instance || ''), ctx);
    if (!r) {
      await conn.commit();
      return null;
    }
    const now = nowMs;
    const attempts = (Number(r.attempts) || 0) + 1;
    // 领取 = 已锁定（标注锁定的 worker/显卡），提交 ComfyUI 后再由 progress 改为 running 正在执行
    await conn.query(
      "UPDATE queue_tasks SET status='locked', worker=?, instance=?, attempts=?, claimed_at=?, updated_at=? WHERE id=?",
      [String(worker || ''), String(instance || ''), attempts, now, now, r.id]);
    await conn.commit();
    return queueRow({ ...r, status: 'locked', worker: String(worker || ''), instance: String(instance || ''),
      attempts, claimed_at: now, updated_at: now });
  } catch (err) {
    await conn.rollback().catch(() => {});
    throw err;
  } finally {
    conn.release();
  }
}

export async function updateQueueProgress(id, { comfy_prompt_id, message } = {}) {
  const sets = ['updated_at=?'];
  const args = [Date.now()];
  if (comfy_prompt_id) { sets.push('comfy_prompt_id=?'); args.push(String(comfy_prompt_id)); }
  if (message !== undefined) { sets.push('message=?'); args.push(String(message || '').slice(0, 400)); }
  // 已锁定 → 正在执行（提交 ComfyUI 成功）
  sets.push("status = IF(status IN ('locked','pending'), 'running', status)");
  args.push(Number(id));
  await pool.query(`UPDATE queue_tasks SET ${sets.join(', ')} WHERE id=?`, args);
}

export async function finishQueueTask(id, { ok, error, artifacts, comfy_prompt_id }) {
  const [rows] = await pool.query('SELECT * FROM queue_tasks WHERE id=?', [Number(id)]);
  if (!rows.length) throw new Error('任务不存在');
  const r = rows[0];
  const now = Date.now();
  if (['withdrawn', 'cancelled', 'deleted'].includes(r.status)) return { status: r.status };
  if (ok) {
    const arts = Array.isArray(artifacts) ? artifacts : JSON.parse(r.artifacts || '[]');
    // 竞态保护：verify 可能已先把任务标成 verified（MCP 校验快于 worker result 上报），
    // 此时晚到的 produced 不能再把 status 回退成 produced，否则页面永远显示「待校验」。
    // SQL 层防护：即使读取 r 时 verify 尚未发生，DB 层也保证 verified 不被 produced 回退。
    // 用 CASE 按当前行状态决定最终 status，避免竞态窗口（#148/#197 就是这么卡住的）。
    const [res] = await pool.query(
      `UPDATE queue_tasks SET
         status = CASE WHEN status IN ('verified','withdrawn','cancelled','deleted') THEN status ELSE 'produced' END,
         produced_at = ?, updated_at=?, error='',
         comfy_prompt_id=COALESCE(NULLIF(?, ''), comfy_prompt_id), artifacts=?
       WHERE id=?`,
      [now, now, String(comfy_prompt_id || ''), JSON.stringify(arts), Number(id)]);
    const finalStatus = (await pool.query('SELECT status FROM queue_tasks WHERE id=?', [Number(id)]))[0]?.[0]?.status || 'produced';
    return { status: finalStatus };
  }
  const attempts = Number(r.attempts) || 0;
  const maxAttempts = Number(r.max_attempts) || 3;
  if (attempts < maxAttempts) {
    await pool.query(
      `UPDATE queue_tasks SET status='pending', error=?, updated_at=?, worker='', instance='',
         comfy_prompt_id='', message='' WHERE id=?`,
      [String(error || '').slice(0, 900), now, Number(id)]);
    return { status: 'pending', retry: true };
  }
  await pool.query(
    `UPDATE queue_tasks SET status='failed', error=?, updated_at=?, finished_at=? WHERE id=?`,
    [String(error || '').slice(0, 900), now, now, Number(id)]);
  return { status: 'failed' };
}

/** 产物校验结果：ok → verified；不合法 → 可重试则 pending，否则 failed。 */
export async function verifyQueueTask(id, { ok, reason }) {
  const [rows] = await pool.query('SELECT * FROM queue_tasks WHERE id=?', [Number(id)]);
  if (!rows.length) throw new Error('任务不存在');
  const r = rows[0];
  const now = Date.now();
  if (ok) {
    await pool.query(
      `UPDATE queue_tasks SET status='verified', verified_at=?, finished_at=?, updated_at=?, error='' WHERE id=?`,
      [now, now, now, Number(id)]);
    // 恢复任务关联了原 job：把产物挂回该 job（job 卡片也能「预览产物」）
    if (Number(r.linked_job_id) > 0) {
      try {
        const arts = JSON.parse(r.artifacts || '[]');
        const jid = Number(r.linked_job_id);
        const [ex] = await pool.query('SELECT id FROM jobs WHERE id=?', [jid]);
        if (!ex.length) {
          // 原 job 被「清理失败信息」归档了 → 从历史库恢复该 job 行并直接标完成
          const [arch] = await pool.query('SELECT * FROM history_archive WHERE kind=? AND ref_id=?', ['job', String(jid)]);
          if (arch.length) {
            let d = {}; try { d = JSON.parse(arch[0].data || '{}'); } catch { d = {}; }
            await pool.query(
              'REPLACE INTO jobs (id, kind, title, description, payload, status, source, worker, instance, prompt_id, created_at, finished_at, conversation_id, artifacts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
              [jid, d.kind || 'task', d.title || '', d.description || '',
               typeof d.payload === 'string' ? d.payload : JSON.stringify(d.payload || {}), 'done',
               d.source || 'api', d.worker || '', d.instance || '', d.prompt_id || '',
               Number(d.created_at) || now, now, d.conversation_id || '', JSON.stringify(arts)]);
            await pool.query('DELETE FROM history_archive WHERE kind=? AND ref_id=?', ['job', String(jid)]);
          }
        }
        await pool.query("UPDATE jobs SET artifacts=?, status='done', error='', finished_at=COALESCE(finished_at, ?) WHERE id=?",
          [JSON.stringify(arts), now, jid]);
      } catch { /* ignore */ }
    }
    return { status: 'verified' };
  }
  const attempts = Number(r.attempts) || 0;
  const maxAttempts = Number(r.max_attempts) || 3;
  if (attempts < maxAttempts) {
    await pool.query(
      `UPDATE queue_tasks SET status='pending', error=?, updated_at=?, worker='', instance='',
         comfy_prompt_id='', message='' WHERE id=?`,
      [String(reason || '产物校验不合法').slice(0, 900), now, Number(id)]);
    return { status: 'pending', retry: true };
  }
  await pool.query(
    `UPDATE queue_tasks SET status='error', error=?, updated_at=?, finished_at=? WHERE id=?`,
    [String(reason || '产物校验不合法').slice(0, 900), now, now, Number(id)]);
  return { status: 'error' };
}

export async function cancelQueueTask(id) {
  const [rows] = await pool.query('SELECT * FROM queue_tasks WHERE id=?', [Number(id)]);
  if (!rows.length) return null;
  const r = rows[0];
  if (['verified', 'withdrawn', 'cancelled', 'deleted'].includes(r.status)) return { status: r.status };
  const now = Date.now();
  await pool.query(
    "UPDATE queue_tasks SET status='withdrawn', error='已撤回', updated_at=?, finished_at=?, cancelled_at=? WHERE id=?",
    [now, now, now, Number(id)]);
  let cancelCommand = null;
  // 已被 worker 取走 → 下发取消指令，让 worker 到 ComfyUI 现场中断/删排队
  if (r.worker && (r.comfy_prompt_id || ['locked', 'running', 'produced'].includes(r.status))) {
    const [res] = await pool.query(
      `INSERT INTO worker_cancel_commands (worker, instance, task_id, comfy_prompt_id, status, created_at, updated_at)
       VALUES (?,?,?,?,'pending',?,?)`,
      [String(r.worker), String(r.instance || ''), Number(id), String(r.comfy_prompt_id || ''), now, now]);
    cancelCommand = Number(res.insertId) || 0;
  }
  if (r.comfy_prompt_id) {
    try {
      await pool.query("UPDATE tasks SET status='cancelled', error='已撤回' WHERE prompt_id=? AND status<>'cancelled'",
        [String(r.comfy_prompt_id)]);
    } catch { /* ignore */ }
  }
  return { status: 'withdrawn', cancel_command: cancelCommand };
}

/**
 * 某个队列任务的撤回指令状态（供前端等 worker 真正撤回完成）。
 * 返回 {state, message, at}：state = none（没下发过）/ pending / sent / done / failed
 */
export async function getQueueTaskCancelState(id) {
  await ensureSchema();
  const [rows] = await pool.query(
    `SELECT status, message, created_at, updated_at FROM worker_cancel_commands
      WHERE task_id=? ORDER BY id DESC LIMIT 1`,
    [Number(id)]);
  const r = (rows || [])[0];
  if (!r) return { state: 'none', message: '', at: 0 };
  return { state: String(r.status || 'pending'), message: String(r.message || ''),
    at: Number(r.updated_at) || Number(r.created_at) || 0 };
}

/** worker 轮询待执行的取消指令（pending → sent）。 */
export async function listCancelCommands(worker) {
  const [rows] = await pool.query(
    "SELECT * FROM worker_cancel_commands WHERE worker=? AND status='pending' ORDER BY id ASC LIMIT 20",
    [String(worker || '')]);
  const out = rows.map((r) => ({ id: Number(r.id), worker: r.worker || '', instance: r.instance || '',
    task_id: Number(r.task_id) || 0, comfy_prompt_id: r.comfy_prompt_id || '', status: r.status || 'pending' }));
  if (out.length) {
    await pool.query(
      "UPDATE worker_cancel_commands SET status='sent', updated_at=? WHERE id IN (" + out.map(() => '?').join(',') + ")",
      [Date.now(), ...out.map((c) => c.id)]);
  }
  return out;
}
export async function updateCancelCommand(id, status, message = '') {
  await pool.query('UPDATE worker_cancel_commands SET status=?, message=?, updated_at=? WHERE id=?',
    [String(status || 'done').slice(0, 15), String(message || '').slice(0, 280), Date.now(), Number(id)]);
}

export async function addQueueArtifact(id, art) {
  const [rows] = await pool.query('SELECT artifacts FROM queue_tasks WHERE id=?', [Number(id)]);
  if (!rows.length) throw new Error('任务不存在');
  let list = [];
  try { list = JSON.parse(rows[0].artifacts || '[]'); } catch { list = []; }
  if (!list.some((a) => a.name === art.name)) list.push(art);
  await pool.query('UPDATE queue_tasks SET artifacts=?, updated_at=? WHERE id=?',
    [JSON.stringify(list), Date.now(), Number(id)]);
  return list;
}

/** 删除/重排前记录 wake 结果（job-mcp 唤醒对话后回调）。 */
export async function setQueueWake(id, { ok, detail }) {
  const now = Date.now();
  await pool.query(
    'UPDATE queue_tasks SET wake_status=?, wake_detail=?, woken_at=?, updated_at=? WHERE id=?',
    [ok ? 'ok' : 'failed', String(detail || '').slice(0, 560), ok ? now : null, now, Number(id)]);
}

/** worker 重启回收：把它名下 running 的任务退回队列（comfy_prompt_id 未上报的立即回收）。 */
export async function recoverWorkerQueueTasks(worker) {
  const now = Date.now();
  const [res] = await pool.query(
    `UPDATE queue_tasks SET status='pending', worker='', instance='', comfy_prompt_id='',
       error='worker 重启回收，重新排队', updated_at=?
     WHERE status='running' AND worker=?`,
    [now, String(worker || '')]);
  return Number(res.affectedRows) || 0;
}

/** 定时 reaper：running 但长时间没进展 / 超过上限的任务退回队列重试。
 *  ⚠ 回收前先给原 worker 发取消指令，中断/删除原 ComfyUI prompt ——
 *  否则会被重排后由另一张卡再跑一遍，原来那个 prompt 变成「未走队列」的孤儿仍在跑。 */
export async function reapStaleQueueTasks() {
  const now = Date.now();
  // produced（待校验）也要有超时兜底：正常由 job-mcp 每 4 秒校验一次并 verify，
  // 但若 job-mcp 挂了/重启窗口刚好卡住，任务会永久停在「待校验」（实测 #574）。
  // 超过 10 分钟仍未 verified → 退回 pending 由 serv 重新派发（重复生成优于永久卡死）。
  const cond = `((status='locked' OR (status='running' AND (comfy_prompt_id IS NULL OR comfy_prompt_id='')))
       AND updated_at < ?) OR (status='running' AND updated_at < ?)
       OR (status='produced' AND produced_at < ?)`;
  const args = [now - 2 * 60 * 1000, now - 4 * 3600 * 1000, now - 10 * 60 * 1000];
  let rows = [];
  try {
    const [r] = await pool.query(
      `SELECT id, worker, instance, comfy_prompt_id, status FROM queue_tasks WHERE ${cond}`, args);
    rows = r || [];
  } catch { rows = []; }
  let recovered = 0;
  for (const r of rows) {
    // 有原 worker + 原 prompt 的运行中任务：先插取消指令（worker 会到 ComfyUI 现场 interrupt/delete）
    try {
      if (r.worker && r.comfy_prompt_id) {
        await pool.query(
          `INSERT INTO worker_cancel_commands (worker, instance, task_id, comfy_prompt_id, status, created_at, updated_at)
           VALUES (?,?,?,?,'pending',?,?)`,
          [String(r.worker), String(r.instance || ''), Number(r.id), String(r.comfy_prompt_id), now, now]);
      }
    } catch { /* 忽略：取消指令失败也照样回收 */ }
    try {
      const [res] = await pool.query(
        `UPDATE queue_tasks SET status='pending', worker='', instance='', comfy_prompt_id='',
           error=IF(status='produced', '待校验超时（校验服务未响应），退回重排', '执行超时/无进展回收重排（已中断原 ComfyUI prompt）'),
           message='', updated_at=?
         WHERE id=?`,
        [now, Number(r.id)]);
      recovered += Number(res.affectedRows) || 0;
    } catch { /* 忽略单个 */ }
  }
  return recovered;
}

/** job-mcp 启动时回收：把上次进程中断遗留的 running job 标成 failed。 */
export async function recoverRunningJobs(reason = 'job-mcp 重启中断') {
  const now = Date.now();
  const [res] = await pool.query(
    `UPDATE jobs SET status='failed', error=?, finished_at=? WHERE status='running'`,
    [String(reason || 'job-mcp 重启中断').slice(0, 580), now]);
  return Number(res.affectedRows) || 0;
}

/** 定时 reaper：running 超过 40 分钟没更新（DSH 单次上限 30 分钟）→ 标 failed。 */
export async function reapStaleJobs() {
  const now = Date.now();
  const [res] = await pool.query(
    `UPDATE jobs SET status='failed', error='执行超时回收（8 小时无更新）', finished_at=?
     WHERE status='running' AND COALESCE(started_at, created_at, 0) < ?`,
    [now, now - 8 * 3600 * 1000]);
  return Number(res.affectedRows) || 0;
}

/** job-mcp 完成后唤醒提交对话的结果记录。 */
export async function setJobWake(id, { ok, detail }) {
  const now = Date.now();
  await pool.query(
    'UPDATE jobs SET wake_status=?, wake_detail=?, woken_at=? WHERE id=?',
    [ok ? 'ok' : 'failed', String(detail || '').slice(0, 560), ok ? now : null, Number(id)]);
}

/** 日期范围（北京时间自然日）→ [startMs, endExclusiveMs)。 */
function rangeMs(dateFrom, dateTo) {
  const re = /^\d{4}-\d{2}-\d{2}$/;
  const out = {};
  if (re.test(String(dateFrom || ''))) out.start = new Date(`${dateFrom}T00:00:00+08:00`).getTime();
  if (re.test(String(dateTo || ''))) out.end = new Date(`${dateTo}T00:00:00+08:00`).getTime() + 24 * 3600 * 1000;
  return out;
}

/** 统一产物列表：队列产物（serv 集中存储）+ 历史成品（tasks 表里的 comfy_history.outputs）。 */
export async function listProducts({ dateFrom = '', dateTo = '', limit = 20, offset = 0 } = {}) {
  const lim = Math.min(100, Math.max(1, Number(limit) || 20));
  const off = Math.max(0, Number(offset) || 0);
  const { start, end } = rangeMs(dateFrom, dateTo);
  const items = [];
  let deletedSet = new Set();
  try {
    const [dr] = await pool.query('SELECT del_key FROM product_deletions');
    deletedSet = new Set(dr.map((r) => String(r.del_key)));
  } catch { deletedSet = new Set(); }
  // 1) 队列任务产物
  {
    const conds = ["artifacts IS NOT NULL", "artifacts <> '[]'"];
    const args = [];
    if (start !== undefined) { conds.push('COALESCE(produced_at, created_at) >= ?'); args.push(start); }
    if (end !== undefined) { conds.push('COALESCE(produced_at, created_at) < ?'); args.push(end); }
    // 只取产物列表需要的列：不要 SELECT *（prompt_json 单条几十 KB，7 天窗口实测 3.6MB 无用数据）
    const [rows] = await pool.query(`SELECT id, worker, instance, produced_at, created_at, task_no, artifacts
      FROM queue_tasks WHERE ${conds.join(' AND ')} ORDER BY id DESC`, args);
    for (const r of rows) {
      const at = Number(r.produced_at || r.created_at) || 0;
      let arts = [];
      try { arts = JSON.parse(r.artifacts || '[]'); } catch { arts = []; }
      for (const a of arts) {
        const nm = a.name || a.filename || '';
        const isMedia = /\.(mp4|webm|mov|mkv|png|jpe?g|webp|gif|bmp|mp3|wav|flac|m4a|aac)$/i.test(String(a.filename || nm));
        if (deletedSet.has(`queue:${r.id}/${nm}`)) continue;
        // 新产物路径 tasks/<task_no>-<task_uid>/<file>（a.rel）；旧产物按数据库 id 目录
        const rel = String(a.rel || `${r.id}/${nm}`);
        items.push({ source: 'queue', key: `${r.id}/${nm}`, task_id: Number(r.id),
          task_no: Number(r.task_no) || 0, task_label: r.task_no ? `#${String(r.task_no).padStart(3, '0')}` : '',
          filename: a.filename || a.name || '',
          name: a.name || '', kind: a.kind || '', url: a.url || '', worker: r.worker || '',
          instance: r.instance || '', completed: at, size: Number(a.size) || 0,
          thumb: isMedia ? '/api/artifacts/thumbs/' + encodeURI(`${rel}.jpg`) : '',
          duration: (isMedia && /\.(mp4|webm|mov|mkv|mp3|wav|flac|m4a|aac)$/i.test(String(a.filename || nm))) ? readVideoDuration(rel) : 0 });
      }
    }
  }
  // 队列产物里已有的文件名（legacy 副本同名的就不重复列，避免新产物出现两次）
  const queueFileNames = new Set(items.filter((it) => it.source === 'queue').map((it) => it.filename).filter(Boolean));
  // 2) 历史成品（tasks 表 record JSON 里的 comfy_history.outputs）
  {
    const conds = ["outputs IS NOT NULL", "outputs <> '[]'"];
    const args = [];
    if (start !== undefined) { conds.push('finished_at >= ?'); args.push(start); }
    if (end !== undefined) { conds.push('finished_at < ?'); args.push(end); }
    const [rows] = await pool.query(`SELECT prompt_id, worker, instance, finished_at, outputs FROM tasks WHERE ${conds.join(' AND ')} ORDER BY finished_at DESC`, args);
    // 历史成品的任务编号：用 tasks.prompt_id 反查 queue_tasks.comfy_prompt_id
    const noMap = new Map();
    try {
      const pids = rows.map((r) => r.prompt_id).filter(Boolean);
      if (pids.length) {
        const [qr] = await pool.query(
          `SELECT comfy_prompt_id, task_no FROM queue_tasks
            WHERE comfy_prompt_id IS NOT NULL AND comfy_prompt_id <> '' AND comfy_prompt_id IN (?)`, [pids]);
        for (const q of qr) noMap.set(String(q.comfy_prompt_id), Number(q.task_no) || 0);
      }
    } catch { /* 反查失败就不显示编号 */ }
    for (const r of rows) {
      let outs = [];
      try { outs = JSON.parse(r.outputs || '[]'); } catch { outs = []; }
      for (const o of outs) {
        const rel = o.subfolder ? `${o.subfolder}/${o.filename || ''}` : (o.filename || '');
        const isMedia = /\.(mp4|webm|mov|mkv|png|jpe?g|webp|gif|bmp)$/i.test(String(o.filename || ''));
        if (deletedSet.has(`legacy:${rel}`)) continue;
        if (queueFileNames.has(o.filename || '')) continue;   // 与队列产物重复的跳过
        // 只列 t430 上真实存在的 legacy 副本（新产物走 queue artifacts，不再重复出现 404 的 legacy 项）
        try { if (!fs.existsSync(`${ARTIFACT_DIR}/legacy/${rel}`)) continue; } catch { continue; }
        const legacyNo = noMap.get(String(r.prompt_id || '')) || 0;
        items.push({ source: 'legacy', key: `legacy:${rel}`, rel, filename: o.filename || '', subfolder: o.subfolder || '',
          type: o.type || 'output', kind: o.kind || '', worker: r.worker || '',
          task_no: legacyNo, task_label: legacyNo ? `#${String(legacyNo).padStart(3, '0')}` : '',
          instance: r.instance || '', completed: Number(r.finished_at) || 0,
          url: '/api/artifacts/legacy/' + encodeURI(rel),
          thumb: isMedia ? '/api/artifacts/thumbs/' + encodeURI(`legacy/${rel}.jpg`) : '',
          duration: (isMedia && /\.(mp4|webm|mov|mkv|mp3|wav|flac|m4a|aac)$/i.test(String(o.filename || ''))) ? readVideoDuration(`legacy/${rel}`) : 0 });
      }
    }
  }
  // 同名产物只保留一条：queue 优先于 legacy，同源取较新；避免列表重复
  const seen = new Map();
  for (const it of items) {
    const key = `${it.filename || it.name || ''}`;
    if (!key) continue;
    const prev = seen.get(key);
    if (!prev) { seen.set(key, it); continue; }
    if (it.source === 'queue' && prev.source !== 'queue') seen.set(key, it);
    else if (it.source === prev.source && (it.completed || 0) >= (prev.completed || 0)) seen.set(key, it);
  }
  const deduped = [...seen.values()];
  deduped.sort((a, b) => (b.completed || 0) - (a.completed || 0));
  return { total: deduped.length, items: deduped.slice(off, off + lim) };
}

/** MCP 自动发现提交对话后回填对照（jobs / queue_tasks）。 */
export async function setJobConversation(id, conversationId) {
  await pool.query('UPDATE jobs SET conversation_id=? WHERE id=?', [String(conversationId || ''), Number(id)]);
}
export async function setQueueTaskConversation(id, conversationId, conversationTitle = '', conversationHost = '') {
  await pool.query(
    "UPDATE queue_tasks SET conversation_id=?, conversation_title=COALESCE(NULLIF(?, ''), conversation_title), "
    + "conversation_host=COALESCE(NULLIF(?, ''), conversation_host) WHERE id=?",
    [String(conversationId || ''), String(conversationTitle || ''), String(conversationHost || ''), Number(id)]);
}
/** 任务 ↔ 对话 id 对照表（全部在 serv：jobs + queue_tasks 里 conversation_id 非空的行）。 */
export async function listConversationMap(limit = 50) {
  const lim = Math.min(200, Math.max(1, Number(limit) || 50));
  const [jobs] = await pool.query(
    `SELECT id, kind, title, status, conversation_id, COALESCE(finished_at, created_at) AS at
     FROM jobs WHERE conversation_id IS NOT NULL AND conversation_id <> '' ORDER BY id DESC LIMIT ?`, [lim]);
  const [tasks] = await pool.query(
    `SELECT id, kind, COALESCE(NULLIF(message,''), '') AS title, status, conversation_id,
       COALESCE(produced_at, finished_at, created_at) AS at
     FROM queue_tasks WHERE conversation_id IS NOT NULL AND conversation_id <> '' ORDER BY id DESC LIMIT ?`, [lim]);
  const out = [
    ...jobs.map((r) => ({ map_kind: 'job', id: Number(r.id), kind: r.kind || '', title: r.title || '',
      status: r.status || '', conversation_id: r.conversation_id || '', at: Number(r.at) || 0 })),
    ...tasks.map((r) => ({ map_kind: 'queue_task', id: Number(r.id), kind: r.kind || '', title: r.title || '',
      status: r.status || '', conversation_id: r.conversation_id || '', at: Number(r.at) || 0 })),
  ].sort((a, b) => (b.at || 0) - (a.at || 0)).slice(0, lim);
  return out;
}

/** job 唤醒抢占：只有 wake_status 为空时才能抢到（防止重复唤醒）。 */
export async function claimJobWake(id) {
  // 终态保护：已取消/删除的 job 不再唤醒对话。
  // 迟到的结果上报会让 job-mcp 走一遍 wake 流程，向**已经结束的对话**推通知 ——
  // 实测 2026-12-23 的 #9014 就因此在取消后仍 wake 了一次。
  const [cur] = await pool.query('SELECT status FROM jobs WHERE id=?', [Number(id)]);
  const st = String((cur || [])[0]?.status || '');
  if (['cancelled', 'deleted'].includes(st)) return false;
  const [res] = await pool.query(
    "UPDATE jobs SET wake_status='waking' WHERE id=? AND (wake_status IS NULL OR wake_status='')",
    [Number(id)]);
  return Number(res.affectedRows) > 0;
}

/** 重试失败/取消的队列任务：清空执行信息、attempts 归零、重新排队。 */
/**
 * 按当前规则重算目标显卡并落库（存量任务修正用）。
 *
 * 什么时候用得上：规则口径调整后，**已经入库但还没开始跑**的存量任务，
 * 按提交时的旧口径留在队列里。新的自动改派只作用于「提交那一刻」，
 * 存量任务不会自己变，所以需要一个兜底重算的口子。
 *   · scope='pending'（默认）：把所有 pending 任务按当前规则重算一遍
 *   · id 给了：只重算这一条
 * 已 running 的任务不改（跑着的东西不动它）。
 */
export async function retargetQueueTask(id) {
  const t = await getQueueTask(id);
  if (!t) return null;
  if (!['pending', 'locked', 'failed', 'error', 'withdrawn'].includes(String(t.status || ''))) {
    return { error: `任务状态 ${t.status} 不允许改派（只有未开始的任务能改）` };
  }
  const promptObj = t.prompt || (() => {
    try { return JSON.parse(t.prompt_json || 'null'); } catch { return null; }
  })();
  const corr = correctTargetInstanceForPrompt(promptObj, t.task_kind || '', t.target_instance || '');
  await pool.query('UPDATE queue_tasks SET target_instance=?, updated_at=? WHERE id=?',
    [corr.instance, Date.now(), Number(id)]);
  const after = await getQueueTask(id);
  return { task_no: after.task_no, from: t.target_instance || '(未指定)', to: corr.instance,
    auto_corrected: corr.auto_corrected, task: after };
}

/** 批量重算：把所有 pending 任务按当前规则重算目标显卡。 */
export async function retargetPendingTasks() {
  const [rows] = await pool.query(
    "SELECT id, task_no, target_instance FROM queue_tasks WHERE status='pending' ORDER BY id");
  const changed = [];
  for (const r of rows) {
    const t = await getQueueTask(Number(r.id));
    if (!t) continue;
    const promptObj = t.prompt || (() => {
      try { return JSON.parse(t.prompt_json || 'null'); } catch { return null; }
    })();
    const corr = correctTargetInstanceForPrompt(promptObj, t.task_kind || '', t.target_instance || '');
    if (corr.instance !== (t.target_instance || '')) {
      await pool.query('UPDATE queue_tasks SET target_instance=?, updated_at=? WHERE id=?',
        [corr.instance, Date.now(), Number(r.id)]);
      changed.push({ id: Number(r.id), task_no: t.task_no, from: t.target_instance || '(未指定)', to: corr.instance });
    }
  }
  return { scanned: rows.length, changed };
}

export async function retryQueueTask(id) {
  const now = Date.now();
  const [res] = await pool.query(
    `UPDATE queue_tasks SET status='pending', worker='', instance='', comfy_prompt_id='', error='',
       attempts=0, claimed_at=NULL, produced_at=NULL, verified_at=NULL, finished_at=NULL, cancelled_at=NULL,
       wake_status=NULL, wake_detail=NULL, woken_at=NULL, updated_at=?
     WHERE id=? AND status IN ('failed', 'error', 'withdrawn', 'cancelled')`, [now, Number(id)]);
  if (!Number(res.affectedRows)) return null;
  // 重试时也做目标显卡自动改派（同提交入口）：含 >=277 帧 H3 段的工作流只能 5060ti，
  // 否则重试后仍会派给 4070 再次假死（实测 #329）。
  try {
    const t = await getQueueTask(id);
    if (t) {
      const promptObj = t.prompt || (() => {
        try { return JSON.parse(t.prompt_json || 'null'); } catch { return null; }
      })() || {};
      const _c = correctTargetInstanceForPrompt(promptObj, t.task_kind || '', t.target_instance || '');
      if (_c.auto_corrected) {
        await pool.query('UPDATE queue_tasks SET target_instance=?, updated_at=? WHERE id=?',
          [_c.instance, Date.now(), Number(id)]);
        return getQueueTask(id);
      }
    }
  } catch { /* 改派失败不挡重试 */ }
  return getQueueTask(id);
}

/** 从队列任务的产物列表里移除一个产物（删除文件后同步）。 */
export async function removeQueueArtifact(taskId, name) {
  const t = await getQueueTask(taskId);
  if (!t) return null;
  const list = (t.artifacts || []).filter((a) => a.name !== name);
  await pool.query('UPDATE queue_tasks SET artifacts=?, updated_at=? WHERE id=?',
    [JSON.stringify(list), Date.now(), Number(taskId)]);
  return list;
}

/** 记录产物已删除（legacy 成品靠这张表从列表隐藏）。 */
export async function hideProduct(key) {
  await pool.query('INSERT IGNORE INTO product_deletions (del_key, deleted_at) VALUES (?, ?)', [String(key).slice(0, 580), Date.now()]);
}

/** 三个 serv 执行对话（11/12/13-serv任务N）登记到 serv。 */
export async function setJobSessions(slots) {
  const now = Date.now();
  for (const s of slots || []) {
    if (!s?.name || !s?.session_id) continue;
    await pool.query(
      `INSERT INTO job_sessions (name, session_id, active, updated_at) VALUES (?,?,1,?)
       ON DUPLICATE KEY UPDATE session_id=VALUES(session_id), active=1, updated_at=VALUES(updated_at)`,
      [String(s.name).slice(0, 60), String(s.session_id).slice(0, 120), now]);
  }
  return listJobSessions();
}
export async function listJobSessions() {
  const [rows] = await pool.query('SELECT name, session_id, active, updated_at FROM job_sessions ORDER BY name');
  return rows.map((r) => ({ name: r.name, session_id: r.session_id, active: !!r.active, updated_at: Number(r.updated_at) || 0 }));
}
/** job 分配到某个 serv 对话（slot + session）。 */
export async function setJobSlot(id, slot, session) {
  await pool.query('UPDATE jobs SET slot=?, dsh_session=? WHERE id=?',
    [String(slot || '').slice(0, 44), String(session || '').slice(0, 120), Number(id)]);
}

/** worker 对账用：按 comfy prompt_id 批量查 serv 里是否有对应任务及其状态。 */
/** 查一批 prompt_id 是否真的好产物（tasks.outputs 非空）。 */
export async function promptOutputsMap(ids) {
  const list = (ids || []).map((x) => String(x)).filter(Boolean).slice(0, 100);
  const out = {};
  if (!list.length) return out;
  const [rows] = await pool.query(
    `SELECT prompt_id, outputs FROM tasks WHERE prompt_id IN (${list.map(() => '?').join(',')})`, list);
  for (const r of rows) {
    let outs = []; try { outs = JSON.parse(r.outputs || '[]'); } catch { outs = []; }
    out[String(r.prompt_id)] = Array.isArray(outs) ? outs.length : 0;
  }
  return out;
}

export async function queueTasksByPromptIds(ids, worker = '', instance = '') {
  // 只用完整 prompt_id 核对（不做前缀匹配），可选叠加 worker+instance 三元组，
  // 防止同一 UUID 被重复接管/误判归属。
  const list = (ids || []).map((x) => String(x).trim()).filter((x) => /^[0-9a-f]{8}-[0-9a-f-]{20,}$/i.test(x)).slice(0, 200);
  const out = {};
  if (!list.length) return out;
  const conds = [`comfy_prompt_id IN (${list.map(() => '?').join(',')})`];
  const args = [...list];
  if (worker) { conds.push('worker=?'); args.push(String(worker)); }
  if (instance) { conds.push('instance=?'); args.push(String(instance)); }
  const [rows] = await pool.query(
    `SELECT id, task_no, comfy_prompt_id, status, worker, instance FROM queue_tasks WHERE ${conds.join(' AND ')} ORDER BY id ASC`,
    args);
  for (const r of rows) out[String(r.comfy_prompt_id)] = {
    task_id: Number(r.id), task_no: Number(r.task_no) || 0, status: r.status,
    worker: r.worker || '', instance: r.instance || '',
  };
  return out;
}

/** 服务端进度/快照缓存：worker 上传的最后一帧快照落库（断链/重启后仍可按缓存显示显卡进度）。 */
export async function saveWorkerSnapshot(worker, snapshot) {
  const now = Date.now();
  await pool.query(
    `INSERT INTO worker_snapshots (worker, snapshot, at) VALUES (?,?,?)
     ON DUPLICATE KEY UPDATE snapshot=VALUES(snapshot), at=VALUES(at)`,
    [String(worker).slice(0, 60), JSON.stringify(snapshot || {}), now]);
}
export async function loadWorkerSnapshots() {
  const [rows] = await pool.query('SELECT worker, snapshot, at FROM worker_snapshots');
  return rows.map((r) => {
    let snap = {};
    try { snap = JSON.parse(r.snapshot || '{}'); } catch { snap = {}; }
    return { worker: r.worker, snapshot: snap, at: Number(r.at) || 0 };
  });
}

/** 清理失败信息：不删除数据 —— 失败/错误的队列任务与 job 归档到 history_archive（历史库）后从活动表移走；
 *  失败任务档案 tasks（status='error', dismissed=0）同样归档并标 dismissed=1（保留在 tasks 表，只是 web 失败列表不再显示）。 */
export async function clearFailedInfo() {
  const now = Date.now();
  const counts = { queue_tasks: 0, jobs: 0, tasks: 0 };
  const [qt] = await pool.query("SELECT * FROM queue_tasks WHERE status IN ('failed','error')");
  for (const r of qt) {
    await pool.query(
      'INSERT INTO history_archive (kind, ref_id, data, archived_at, reason) VALUES (?,?,?,?,?) ON DUPLICATE KEY UPDATE data=VALUES(data), archived_at=VALUES(archived_at), reason=VALUES(reason)',
      ['queue_task', String(r.id), JSON.stringify(r), now, 'clear-failed']);
  }
  if (qt.length) {
    const [res] = await pool.query("DELETE FROM queue_tasks WHERE status IN ('failed','error')");
    counts.queue_tasks = Number(res.affectedRows) || 0;
  }
  const [jb] = await pool.query("SELECT * FROM jobs WHERE status = 'failed'");
  for (const r of jb) {
    await pool.query(
      'INSERT INTO history_archive (kind, ref_id, data, archived_at, reason) VALUES (?,?,?,?,?) ON DUPLICATE KEY UPDATE data=VALUES(data), archived_at=VALUES(archived_at), reason=VALUES(reason)',
      ['job', String(r.id), JSON.stringify(r), now, 'clear-failed']);
  }
  if (jb.length) {
    const [res] = await pool.query("DELETE FROM jobs WHERE status = 'failed'");
    counts.jobs = Number(res.affectedRows) || 0;
  }
  const [tk] = await pool.query("SELECT * FROM tasks WHERE status = 'error' AND dismissed = 0");
  for (const r of tk) {
    await pool.query(
      'INSERT INTO history_archive (kind, ref_id, data, archived_at, reason) VALUES (?,?,?,?,?) ON DUPLICATE KEY UPDATE data=VALUES(data), archived_at=VALUES(archived_at), reason=VALUES(reason)',
      ['task', String(r.prompt_id), JSON.stringify(r), now, 'clear-failed']);
  }
  if (tk.length) {
    const [res] = await pool.query("UPDATE tasks SET dismissed = 1 WHERE status = 'error' AND dismissed = 0");
    counts.tasks = Number(res.affectedRows) || 0;
  }
  return counts;
}

/** 历史库查询（归档的失败信息）。 */
export async function listHistoryArchive(kind = '', limit = 50) {
  const lim = Math.min(200, Math.max(1, Number(limit) || 50));
  const args = [];
  let where = '';
  if (kind) { where = 'WHERE kind=?'; args.push(String(kind)); }
  args.push(lim);
  const [rows] = await pool.query(`SELECT * FROM history_archive ${where} ORDER BY archived_at DESC LIMIT ?`, args);
  return rows.map((r) => ({ kind: r.kind, ref_id: r.ref_id, archived_at: Number(r.archived_at) || 0,
    reason: r.reason || '', data: (() => { try { return JSON.parse(r.data || '{}'); } catch { return {}; } })() }));
}

/** 接管显卡上正在跑但 serv 没记录的直提任务（建一条 running 状态队列任务，结束时由 worker 按 prompt_id 回报）。 */
export async function adoptQueueTask({ worker, instance, comfy_prompt_id, prompt, message, title }) {
  const now = Date.now();
  // 幂等兜底：同一个 comfy_prompt_id 已在队列里登记过（含 running/verified/withdrawn）
  // 就绝不重复建单 —— 实测 worker 传截断的 8 位 prompt_id 导致 queue-known 查不到，
  // 同一条 ComfyUI 现场任务被接管两次（#1227 与 #1235 共用 f52fbe73...）。
  if (comfy_prompt_id) {
    const pid = String(comfy_prompt_id).trim();
    const [ex] = await pool.query(
      "SELECT id, task_no FROM queue_tasks WHERE comfy_prompt_id=? ORDER BY id ASC LIMIT 1", [pid]);
    if (ex.length) return getQueueTask(Number(ex[0].id));
  }
  const p = prompt || {};
  // 接管直提任务必须补全派卡元数据（task_kind / 分辨率 / 步数 / 帧数），
  // 否则失败退回 pending 后 SQL 按 task_kind 过滤不到、任务永久滞留（实测 #576）。
  let kind = '';
  try { kind = inferTaskKind(p) || ''; } catch { kind = ''; }
  let vw = 0, vh = 0;
  try {
    const sz = parseVideoSize(p); vw = sz.width || 0; vh = sz.height || 0;
  } catch { /* 解析失败留 0 */ }
  const [res] = await pool.query(
    `INSERT INTO queue_tasks (prompt_json, worker, instance, status, attempts, max_attempts, comfy_prompt_id,
       source, title, message, created_at, claimed_at, updated_at,
       task_kind, video_width, video_height)
     VALUES (?,?,?,'running',1,3,?,'adopt',?,?,?,?,?,?,?,?)`,
    [JSON.stringify(p), String(worker || ''), String(instance || ''), String(comfy_prompt_id || ''),
     String(title || deriveTaskTitle(p) || message || '生成任务').slice(0, 180), String(message || '').slice(0, 300),
     now, now, now, kind, vw, vh]);
  return getQueueTask(Number(res.insertId));
}

/** 本 worker 名下 running/locked 的队列任务（worker 重启时用来判断重挂还是回收）。 */
export async function queueRunningTasksByWorker(worker) {
  const [rows] = await pool.query(
    "SELECT id, worker, instance, status, comfy_prompt_id, attempts, max_attempts, claimed_at, created_at, title, task_no, task_uid FROM queue_tasks WHERE worker=? AND status IN ('locked','running') ORDER BY id ASC",
    [String(worker || '')]);
  return rows.map((r) => ({ id: Number(r.id), worker: r.worker || '', instance: r.instance || '', status: r.status,
    comfy_prompt_id: r.comfy_prompt_id || '', attempts: Number(r.attempts) || 0, max_attempts: Number(r.max_attempts) || 3,
    claimed_at: Number(r.claimed_at) || 0, created_at: Number(r.created_at) || 0,
    title: r.title || '', task_no: Number(r.task_no) || 0, task_uid: r.task_uid || '' }));
}

/** 由 tasks 记录 outputs 生成 legacy 产物项（t430 统一存储的旧成品文件）。 */
function legacyArtifactFromOutput(o) {
  const fn = o?.filename || '';
  const rel = o?.subfolder ? `${o.subfolder}/${fn}` : fn;
  return { name: fn, filename: fn, kind: o?.kind || '', subfolder: o?.subfolder || '',
    type: o?.type || 'output', size: Number(o?.size) || 0, url: '/api/artifacts/legacy/' + encodeURI(rel) };
}

/** job 完成后按结果/描述里提到的 prompt_id 挂接产物（预览产物用）。 */
export async function attachJobArtifactsByText(jobId, text) {
  const pids = [...new Set(String(text || '').match(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/g) || [])];
  if (!pids.length) return 0;
  const arts = [];
  const seen = new Set();
  for (const pid of pids) {
    const [rows] = await pool.query('SELECT outputs FROM tasks WHERE prompt_id=?', [pid]);
    for (const row of rows) {
      let outs = []; try { outs = JSON.parse(row.outputs || '[]'); } catch { outs = []; }
      for (const o of outs) {
        const a = legacyArtifactFromOutput(o);
        if (a.url && !seen.has(a.url)) { seen.add(a.url); arts.push(a); }
      }
    }
  }
  if (!arts.length) return 0;
  const [cur] = await pool.query('SELECT artifacts FROM jobs WHERE id=?', [Number(jobId)]);
  const existing = (() => { try { return JSON.parse(cur[0]?.artifacts || '[]'); } catch { return []; } })();
  for (const e of existing) seen.add(e.url);
  const merged = [...existing, ...arts.filter((a) => !seen.has(a.url) || seen.has(a.url) && !existing.some((e) => e.url === a.url))];
  await pool.query('UPDATE jobs SET artifacts=? WHERE id=?', [JSON.stringify(merged), Number(jobId)]);
  return merged.length;
}

/** 一次性回填：旧队列任务标题（workflow filename_prefix）、队列/已完成 job 的产物挂接（不删除任何数据）。 */
export async function backfillTaskMeta() {
  const out = { titles: 0, queue_artifacts: 0, job_artifacts: 0 };
  const [trows] = await pool.query("SELECT id, prompt_json FROM queue_tasks WHERE title IS NULL OR title=''");
  for (const r of trows) {
    let p = {}; try { p = JSON.parse(r.prompt_json || '{}'); } catch { p = {}; }
    const t = deriveTaskTitle(p);
    if (t) { await pool.query('UPDATE queue_tasks SET title=? WHERE id=?', [t, r.id]); out.titles++; }
  }
  const [qrows] = await pool.query(
    "SELECT * FROM queue_tasks WHERE (artifacts IS NULL OR artifacts='' OR artifacts='[]') AND comfy_prompt_id IS NOT NULL AND comfy_prompt_id<>'' AND status IN ('produced','verified')");
  for (const r of qrows) {
    const [tr] = await pool.query('SELECT outputs FROM tasks WHERE prompt_id=? LIMIT 1', [String(r.comfy_prompt_id)]);
    if (!tr.length) continue;
    let outs = []; try { outs = JSON.parse(tr[0].outputs || '[]'); } catch { outs = []; }
    const arts = [];
    const seen = new Set();
    for (const o of outs) { const a = legacyArtifactFromOutput(o); if (a.url && !seen.has(a.url)) { seen.add(a.url); arts.push(a); } }
    if (arts.length) { await pool.query('UPDATE queue_tasks SET artifacts=? WHERE id=?', [JSON.stringify(arts), r.id]); out.queue_artifacts++; }
  }
  const [jrows] = await pool.query(
    "SELECT * FROM jobs WHERE status IN ('done','failed') AND (artifacts IS NULL OR artifacts='' OR artifacts='[]')");
  for (const j of jrows) {
    const text = `${j.result || ''} ${j.description || ''}`;
    const pids = [...new Set(text.match(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/g) || [])];
    let arts = [];
    const seen = new Set();
    for (const pid of pids) {
      const [tr] = await pool.query('SELECT outputs FROM tasks WHERE prompt_id=?', [pid]);
      for (const row of tr) {
        let outs = []; try { outs = JSON.parse(row.outputs || '[]'); } catch { outs = []; }
        for (const o of outs) { const a = legacyArtifactFromOutput(o); if (a.url && !seen.has(a.url)) { seen.add(a.url); arts.push(a); } }
      }
    }
    if (!arts.length) {
      const from = Number(j.started_at || j.created_at || 0);
      const to = Number(j.finished_at || Date.now()) + 300000;
      const [rows] = await pool.query(
        "SELECT outputs FROM tasks WHERE finished_at BETWEEN ? AND ? AND outputs IS NOT NULL AND outputs<>'[]'", [from, to]);
      for (const row of rows) {
        let outs = []; try { outs = JSON.parse(row.outputs || '[]'); } catch { outs = []; }
        for (const o of outs) { const a = legacyArtifactFromOutput(o); if (a.url && !seen.has(a.url)) { seen.add(a.url); arts.push(a); } }
      }
    }
    if (arts.length) { await pool.query('UPDATE jobs SET artifacts=? WHERE id=?', [JSON.stringify(arts), j.id]); out.job_artifacts++; }
  }
  return out;
}

/** 从历史库归档恢复：queue_task → 重新入队（pending）；job → 重新排队（pending）；task → 恢复失败列表（dismissed=0）。 */
export async function restoreArchived(kind, refId) {
  const [rows] = await pool.query('SELECT * FROM history_archive WHERE kind=? AND ref_id=?',
    [String(kind), String(refId)]);
  if (!rows.length) return null;
  let data = {};
  try { data = JSON.parse(rows[0].data || '{}'); } catch { data = {}; }
  const now = Date.now();
  if (kind === 'queue_task') {
    const cols = ['id', 'prompt_json', 'worker', 'instance', 'target_worker', 'target_instance', 'status',
      'attempts', 'max_attempts', 'comfy_prompt_id', 'conversation_id', 'source', 'message', 'error', 'artifacts',
      'created_at', 'claimed_at', 'produced_at', 'verified_at', 'finished_at', 'updated_at',
      'wake_status', 'wake_detail', 'woken_at', 'cancelled_at', 'title', 'linked_job_id'];
    await pool.query(`REPLACE INTO queue_tasks (${cols.join(',')}) VALUES (${cols.map(() => '?').join(',')})`, [
      Number(data.id) || Number(refId), data.prompt_json || '{}', '', '', data.target_worker || '', data.target_instance || '',
      'pending', 0, Number(data.max_attempts) || 3, '', data.conversation_id || '', data.source || 'api',
      '', '', '[]', now, null, null, null, null, now, null, null, null, null,
      data.title || '', data.linked_job_id || null]);
  } else if (kind === 'job') {
    await pool.query(
      'REPLACE INTO jobs (id, kind, title, description, payload, status, source, worker, instance, prompt_id, created_at, conversation_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
      [Number(data.id) || Number(refId), data.kind || 'task', data.title || '', data.description || '',
       typeof data.payload === 'string' ? data.payload : JSON.stringify(data.payload || {}), 'pending',
       data.source || 'api', data.worker || '', data.instance || '', data.prompt_id || '', now, data.conversation_id || '']);
  } else if (kind === 'task') {
    await pool.query('UPDATE tasks SET dismissed=0 WHERE prompt_id=?', [String(data.prompt_id || refId)]);
  } else {
    return null;
  }
  await pool.query('DELETE FROM history_archive WHERE kind=? AND ref_id=?', [String(kind), String(refId)]);
  return { ok: true, kind, ref_id: String(refId) };
}

/* ---------- 环境部署指令（serv 下发 → worker 执行） ---------- */

/** 创建部署指令。 */
export async function createDeployJob(p) {
  const now = Date.now();
  const kind = String(p.kind || '').slice(0, 32);
  if (!kind) throw new Error('缺少 kind（部署指令类型）');
  const payload = p.payload && typeof p.payload === 'object' ? JSON.stringify(p.payload) : '{}';
  const [res] = await pool.query(
    `INSERT INTO deploy_jobs (worker, kind, payload, status, created_at, updated_at)
     VALUES (?,?,?,'pending',?,?)`,
    [String(p.worker || ''), kind, payload, now, now]);
  return { id: Number(res.insertId), kind, status: 'pending', worker: String(p.worker || '') };
}

/** worker 拉取待执行的部署指令（取一条并置为 running）。 */
export async function claimDeployJob(worker) {
  const conn = await pool.getConnection();
  try {
    await conn.beginTransaction();
    const [rows] = await conn.query(
      `SELECT * FROM deploy_jobs
       WHERE status='pending' AND (worker IS NULL OR worker='' OR worker=?)
       ORDER BY created_at ASC, id ASC LIMIT 1 FOR UPDATE SKIP LOCKED`,
      [String(worker || '')]);
    if (!rows.length) { await conn.commit(); return null; }
    const r = rows[0];
    const now = Date.now();
    await conn.query(
      "UPDATE deploy_jobs SET status='running', started_at=?, updated_at=? WHERE id=?",
      [now, now, r.id]);
    await conn.commit();
    return {
      id: Number(r.id), kind: r.kind, worker: r.worker || '',
      payload: (() => { try { return JSON.parse(r.payload || '{}'); } catch { return {}; } })(),
    };
  } catch (err) {
    await conn.rollback().catch(() => {});
    throw err;
  } finally {
    conn.release();
  }
}

/** worker 回传部署日志（追加）。 */
export async function appendDeployLog(id, line) {
  const now = Date.now();
  const text = String(line || '').slice(0, 8000);
  await pool.query(
    "UPDATE deploy_jobs SET log=CONCAT(COALESCE(log,''), ?), updated_at=? WHERE id=?",
    [`${text}\n`, now, Number(id)]);
}

/** worker 回传部署结果。 */
export async function finishDeployJob(id, status, error) {
  const now = Date.now();
  const st = ['done', 'failed', 'cancelled'].includes(String(status)) ? String(status) : 'failed';
  await pool.query(
    'UPDATE deploy_jobs SET status=?, error=?, finished_at=?, updated_at=? WHERE id=?',
    [st, String(error || '').slice(0, 1000) || null, now, now, Number(id)]);
}

/** 部署指令清单。 */
export async function listDeployJobs(limit = 20, worker = '') {
  const lim = Math.min(100, Math.max(1, Number(limit) || 20));
  const args = [];
  let where = '';
  if (worker) { where = 'WHERE worker=?'; args.push(String(worker)); }
  const [rows] = await pool.query(
    `SELECT * FROM deploy_jobs ${where} ORDER BY id DESC LIMIT ?`, [...args, lim]);
  return rows.map((r) => ({
    id: Number(r.id), worker: r.worker || '', kind: r.kind, status: r.status,
    payload: (() => { try { return JSON.parse(r.payload || '{}'); } catch { return {}; } })(),
    log: String(r.log || '').slice(-4000), error: r.error || '',
    created_at: Number(r.created_at) || 0, started_at: Number(r.started_at) || 0,
    finished_at: Number(r.finished_at) || 0,
  }));
}

/* ---------- ETA 用的阶段历史（从 serv 任务档案 tasks 表汇总，不读 worker 本地数据） ---------- */

/** 把若干档案的 phases 汇总成阶段均值（与 worker 旧口径一致）。 */
function summarizePhases(recs) {
  const stats = {};
  for (const rec of recs || []) {
    for (const [phase, entry] of Object.entries(rec.phases || {})) {
      if (!entry || typeof entry !== 'object') continue;
      const agg = stats[phase] || (stats[phase] = { samples: 0, total_s: 0, count: 0, step_total: 0, step_samples: 0 });
      agg.samples += 1;
      agg.total_s += Number(entry.avg_s) || 0;
      agg.count += Number(entry.count) || 0;
      if (Number(entry.avg_step_s) > 0) {
        agg.step_total += Number(entry.avg_step_s);
        agg.step_samples += 1;
      }
    }
  }
  const out = {};
  for (const [phase, a] of Object.entries(stats)) {
    const item = { samples: a.samples };
    if (a.count) item.avg_s = Math.round((a.total_s / a.samples) * 1000) / 1000;
    if (a.step_samples) item.avg_step_s = Math.round((a.step_total / a.step_samples) * 1000) / 1000;
    out[phase] = item;
  }
  return out;
}

/**
 * 从 serv 自己的任务档案（tasks.record 里的 phases）汇总各阶段历史均值。
 * 给了 fingerprint 且库里有同工作流样本时优先用同类；否则用最近全部样本。
 */
export async function recentPhaseStats(fingerprint = '', limit = 200) {
  const lim = Math.min(500, Math.max(10, Number(limit) || 200));
  let rows = [];
  try {
    const [r] = await pool.query(
      `SELECT JSON_UNQUOTE(JSON_EXTRACT(record, '$.fingerprint')) AS fp,
              JSON_EXTRACT(record, '$.phases') AS phases
       FROM tasks WHERE record IS NOT NULL ORDER BY finished_at DESC LIMIT ?`, [lim]);
    rows = r || [];
  } catch { return {}; }
  const parse = (v) => {
    if (v == null) return null;
    if (typeof v === 'object') return v;
    try { return JSON.parse(v); } catch { return null; }
  };
  const all = [];
  const same = [];
  for (const r of rows) {
    const phases = parse(r.phases);
    if (!phases || typeof phases !== 'object') continue;
    all.push({ phases });
    if (fingerprint && String(r.fp || '') === String(fingerprint)) same.push({ phases });
  }
  // 同工作流指纹的样本优先，缺的阶段回退到全局样本
  const glob = summarizePhases(all);
  if (!same.length) return glob;
  return { ...glob, ...summarizePhases(same) };
}




/* ---------- 参考素材附件（登记在任务记录 queue_tasks.attachments 里，自动匹配） ---------- */

/** 合并附件列表：同名覆盖，其他保留。 */
function _mergeAttachments(base, extra) {
  const out = Array.isArray(base) ? base.slice() : [];
  for (const a of (extra || [])) {
    const name = String((a && a.name) || '').trim();
    if (!name) continue;
    const item = { name, md5: String((a && a.md5) || ''), bytes: Number((a && a.bytes) || 0) };
    const i = out.findIndex((x) => x.name === name);
    if (i >= 0) out[i] = item; else out.push(item);
  }
  return out;
}

/** 从 prompt 图里收集所有「完整字符串值」（用来匹配素材文件名）。 */
function promptStringValues(promptJson) {
  const out = new Set();
  const walk = (v) => {
    if (typeof v === 'string') { out.add(v); return; }
    if (Array.isArray(v)) { for (const x of v) walk(x); return; }
    if (v && typeof v === 'object') { for (const x of Object.values(v)) walk(x); }
  };
  walk(promptJson);
  return out;
}

/** 按 prompt 引用的文件名，从素材注册表里匹配出附件清单。 */
/** 素材库里实际存在的文件（名字 → md5/大小）。
 *
 * 素材库的「注册表」是 inputs 表；文件本体在 serv 的素材目录里。
 * 两者可能不同步：文件直接落盘但没登记 → worker 就不会拉取它，
 * ComfyUI 那边报 "Invalid image file"（实测 #286~#288）。
 */
async function listInputStoreFiles() {
  try {
    const { INPUT_STORE_DIR } = await import('./paths.js');
    const fs = await import('node:fs');
    const path = await import('node:path');
    const crypto = await import('node:crypto');
    const dir = INPUT_STORE_DIR;
    if (!dir || !fs.existsSync(dir)) return [];
    const out = [];
    for (const f of fs.readdirSync(dir)) {
      if (f.startsWith('.') || f.endsWith('.part')) continue;
      const fp = path.join(dir, f);
      try {
        const st = fs.statSync(fp);
        if (!st.isFile()) continue;
        const h = crypto.createHash('md5');
        h.update(fs.readFileSync(fp));
        out.push({ name: f, md5: h.digest('hex'), bytes: st.size });
      } catch { /* 忽略 */ }
    }
    return out;
  } catch { return []; }
}

/** 工作流里引用的素材文件名（LoadImage/LoadVideo/LoadAudio 等的字符串输入）。 */
function promptReferencedFiles(promptObj) {
  const names = new Set();
  for (const node of Object.values(promptObj || {})) {
    if (!node || typeof node !== 'object') continue;
    for (const v of Object.values(node.inputs || {})) {
      if (typeof v !== 'string' || !v) continue;
      const base = v.replace(/\\/g, '/').split('/').pop();
      if (base && /\.(png|jpe?g|webp|gif|bmp|mp4|webm|mov|mkv|wav|mp3|flac|m4a|ogg)$/i.test(base)) {
        names.add(base);
      }
    }
  }
  return [...names];
}

function attachmentsForPrompt(promptJson, registry) {
  try {
    const vals = promptStringValues(promptJson);
    const out = [];
    for (const r of registry || []) {
      if (!r || !r.name) continue;
      if (vals.has(String(r.name))) {
        out.push({ name: String(r.name), md5: String(r.md5 || ''), bytes: Number(r.bytes) || 0 });
      }
    }
    return out;
  } catch { return []; }
}

/** 上传的参考素材登记到 inputs 注册表。 */
export async function upsertInput(name, md5, bytes) {
  const now = Date.now();
  await pool.query(
    `INSERT INTO inputs (name, md5, bytes, created_at, updated_at) VALUES (?,?,?,?,?)
     ON DUPLICATE KEY UPDATE md5=VALUES(md5), bytes=VALUES(bytes), updated_at=VALUES(updated_at)`,
    [String(name || '').slice(0, 200), String(md5 || ''), Number(bytes) || 0, now, now]);
}

/** 素材注册表全部条目。 */
async function listInputsRegistry() {
  try {
    const [rows] = await pool.query('SELECT name, md5, bytes FROM inputs');
    return (rows || []).map((r) => ({ name: r.name || '', md5: r.md5 || '', bytes: Number(r.bytes) || 0 }));
  } catch { return []; }
}

/** 把一个附件登记到已存在的任务记录（queue_tasks.attachments）。 */
async function appendQueueTaskAttachment(taskId, att) {
  const conn = await pool.getConnection();
  try {
    await conn.beginTransaction();
    const [rows] = await conn.query('SELECT id, status, attachments FROM queue_tasks WHERE id=? FOR UPDATE', [Number(taskId)]);
    if (!rows.length) { await conn.rollback(); return { ok: false, error: '任务不存在' }; }
    const r = rows[0];
    let list = [];
    try { const a = JSON.parse(r.attachments || '[]'); list = Array.isArray(a) ? a : []; } catch { list = []; }
    const next = _mergeAttachments(list, [att]);
    await conn.query('UPDATE queue_tasks SET attachments=?, updated_at=? WHERE id=?',
      [JSON.stringify(next), Date.now(), Number(taskId)]);
    await conn.commit();
    return { ok: true, attachments: next, status: r.status || '' };
  } catch (err) {
    await conn.rollback().catch(() => {});
    throw err;
  } finally { conn.release(); }
}

function _likeEscape(text) {
  return String(text || '').replace(/([\\%_])/g, '\\$1');
}

/**
 * 上传后自动关联：找出还没结束/还可能重试的、prompt 里引用了该文件名的任务，
 * 把附件登记进它们的任务记录（worker 领取时就会带上）。
 */
export async function attachInputToPendingTasks(name, att) {
  const nm = String(name || '');
  if (!nm) return [];
  let rows = [];
  try {
    const [r] = await pool.query(
      `SELECT id, prompt_json, attachments FROM queue_tasks
       WHERE status IN ('pending','locked','error','failed') AND prompt_json LIKE ?`,
      ['%' + _likeEscape(nm) + '%']);
    rows = r || [];
  } catch { return []; }
  const out = [];
  for (const r of rows) {
    try {
      let pj = r.prompt_json;
      try { pj = JSON.parse(pj || 'null'); } catch { continue; }
      if (!pj) continue;
      if (!promptStringValues(pj).has(nm)) continue;
      const res = await appendQueueTaskAttachment(r.id, att);
      if (res.ok) out.push(Number(r.id));
    } catch { /* 跳过单个任务 */ }
  }
  return out;
}


/* ---------- 闲置显卡上报 + 服务端匹配派发（推送式调度） ---------- */

/** 记录 worker 上报的闲置显卡信息（型号/显存/实例/时间）。 */
export async function workerIdleReport(worker, info) {
  const payload = {
    instance: String(info?.instance || ''),
    gpu_model: String(info?.gpu_model || ''),
    vram_gb: Number(info?.vram_gb) || 0,
    cuda: info?.cuda != null ? String(info.cuda) : '',
    port: Number(info?.port) || 0,
    at: Number(info?.at) || Date.now(),
  };
  try {
    await pool.query('UPDATE worker_connections SET gpu_idle=? WHERE worker=?',
      [JSON.stringify(payload), String(worker || '')]);
  } catch { /* 忽略 */ }
  return payload;
}

/**
 * 记录 worker 上报的「某实例对应显卡是否被外部渲染进程（Blender）占用」。
 * @param {string} worker
 * @param {Array<{instance,gpu_index,busy,reason,pids,names,util_pct}>} items
 */
export async function recordWorkerGpuStates(worker, items) {
  const wk = String(worker || '');
  if (!wk || !Array.isArray(items)) return [];
  const at = Date.now();
  const out = [];
  for (const it of items) {
    const inst = String(it?.instance || '');
    if (!inst) continue;
    const busy = it?.busy ? 1 : 0;
    const reason = String(it?.reason || '').slice(0, 64);
    const detail = JSON.stringify({
      pids: it?.pids || [], names: it?.names || [], util_pct: it?.util_pct ?? null,
    });
    try {
      await pool.query(
        `INSERT INTO worker_gpu_state (worker, instance, gpu_index, busy, reason, detail, at)
         VALUES (?,?,?,?,?,?,?)
         ON DUPLICATE KEY UPDATE gpu_index=VALUES(gpu_index), busy=VALUES(busy),
           reason=VALUES(reason), detail=VALUES(detail), at=VALUES(at)`,
        [wk, inst, it?.gpu_index != null ? Number(it.gpu_index) : null, busy, reason, detail, at]);
      out.push({ instance: inst, busy: !!busy, reason });
    } catch { /* 单条失败不挡其他 */ }
  }
  return out;
}

/** 读某 worker 各实例的显卡占用状态：{instance: {busy, reason, ...}}。 */
export async function workerGpuStates(worker) {
  try {
    const [rows] = await pool.query(
      'SELECT instance, gpu_index, busy, reason, detail, at FROM worker_gpu_state WHERE worker=?',
      [String(worker || '')]);
    const out = {};
    for (const r of rows || []) {
      let detail = {};
      try { detail = JSON.parse(r.detail || '{}'); } catch { detail = {}; }
      out[String(r.instance)] = {
        busy: !!r.busy, reason: r.reason || '', gpu_index: r.gpu_index,
        at: Number(r.at || 0), ...detail,
      };
    }
    return out;
  } catch { return {}; }
}

/** 某 worker 的某实例，显卡是否被外部渲染进程占用（忙）。 */
export async function workerGpuBusy(worker, instance) {
  const states = await workerGpuStates(worker);
  const st = states[String(instance || '')];
  if (!st || !st.busy) return false;
  // 状态过期（worker 崩了/网络断了没更新）→ 不当作忙，避免整台机器卡死
  const age = Date.now() - (Number(st.at) || 0);
  if (age > 120000) return false;
  return true;
}

/**
 * 服务端为「上报了闲置 GPU 的 worker/实例」匹配并锁定一个任务（推送式，不再由 worker 主动 claim）。
 * 匹配依据：worker 声明的 capabilities.kinds + 本次上报的显存规格（vram_gb）+ 任务派卡规则：
 *   · task_kind 必须在 worker 能力范围内
 *   · video_short/video_long 需要显存 >= 12G（且 4060 一律不接视频）；image/tts/asr 需要显存 >= 6G
 *   · target_instance 匹配本实例 / 空 / 5060ti 可接 4070 / 4060 忙时大卡可溢出
 *   · 6G/8G 小卡不接任何视频；16G 大卡不抢 4060 空闲时的 image/TTS/ASR 任务
 * 并发安全：事务 + SELECT ... FOR UPDATE SKIP LOCKED，多个闲置上报同时来只会各自锁到不同任务。
 */
/**
 * 4070（12G）单段帧数上限 —— **帧数 × 步数**联合判据（实测口径）。
 *
 * 实测依据（serv 库全量统计，2026-12-24）：
 *   · 4 步 turbo：verified max=277（49 例），328 帧假死（#329、#319）
 *   · 8 步：verified max=277（3 例）
 *   · **12 步无 turbo：verified max=260（3 例，#10/#88/#298）** ← #351 的 277 帧 12 步撞死的
 *   · 20 步：verified max=243（8 例）
 *   · 25 步：verified max=124（2 例）
 * 规律：步数越多，每步激活驻留越大，换页余量越小 → 允许的单段帧数越少。
 * 超限 → 19983MB 模型在 12G 显存里 dynamic VRAM loading 换页死锁
 * （GPU 100% / 功耗仅 44W / 日志长时间不动，实测 #329、#351）。
 * 只能发 5060ti（16G）。
 */
export const H3_4070_MAX_SEGMENT = 277;                 // 4 步 turbo 档上限（默认基准）

/** 4060 能跑的视频：单段≤141 帧（1344×768 实测已过），或低分辨率≤832×480（158 帧已过）。 */
export const H3_4060_MAX_SEGMENT = 141;

/**
 * H3 耗时估算系数：秒 /（总帧数 × 步数 × 百万像素），**按采样步数分档**。
 * 2026-12-24 标定：
 *   · 4 步 turbo 档 —— verified 样本中位数：4060 1.109（n=6）、4070 0.433（n=31）、5060ti 0.498（n=14）
 *   · 9 步以上档 —— 由运行中任务的实时帧进度反推：4070 0.662（#357）、5060ti 0.659（#351）
 *     （12 步时每步更贵，不是固定开销摊薄 —— 用 4 步系数会把 12 步任务低估约 1.5 倍）
 *   · 4060 的 9+ 步档是**推算值**（按大卡步数比 0.66/0.43 套用），等有 verified 样本再替换。
 * 用途：派发时比较「4060 立刻做」vs「等大卡空出来再做」谁先交付（交付时间优先）。
 */
export const H3_ESTIMATE_K = {
  '4步': { '4060': 1.109, '4070': 0.433, '5060ti': 0.498 },
  '9+步': { '4060': 1.690, '4070': 0.662, '5060ti': 0.659 },
};

/** 取估算系数（按步数档）。 */
export function estimateK(steps, instance) {
  const tbl = (Number(steps) || 0) > 8 ? H3_ESTIMATE_K['9+步'] : H3_ESTIMATE_K['4步'];
  return tbl[String(instance || '')] || tbl['5060ti'];
}

/** 估算某 H3 视频任务在指定实例上的总耗时（秒）；缺信息返回 null。 */
export function estimateH3Seconds(promptObj, instance) {
  if (!promptObj || typeof promptObj !== 'object') return null;
  const fr = parseVideoFrames(promptObj);
  const steps = parseVideoSteps(promptObj);
  const sz = parseVideoSize(promptObj);
  if (!fr.total || !steps || !sz.width || !sz.height) return null;
  const mp = (sz.width * sz.height) / 1e6;
  return estimateK(steps, instance) * fr.total * steps * mp;
}

/** 按采样步数取 4070 单段帧数上限（实测分档）。 */
export function h3MaxSegmentForSteps(steps) {
  const n = Number(steps) || 0;
  if (n <= 0) return H3_4070_MAX_SEGMENT;
  if (n <= 8) return 277;        // 4 步 turbo / 8 步
  if (n <= 12) return 260;       // 12 步无 turbo（实测 verified 上限 260）
  if (n <= 20) return 243;       // 20 步（verify max 243）
  return 243;                    // 25 步以上：保守用 243（实测 verified 只到 124）
}

/**
 * 4070 单段上限还要看**工作流形态**：`ref_videos`（参考视频输入）+ 多段掩码续接链
 * 比「纯参考图/单段」多驻留一份参考视频 latent 与续接上下文，安全线明显更低。
 *
 * 实测（serv 库 4070 全量 H3 任务）：
 *   · #379 5 段 × 141 帧、4 步 turbo、带 ref_videos → verified（约 44 分钟）
 *   · #380 同结构 5 段 × 192 帧、4 步 turbo、带 ref_videos → 假死
 *     （GPU 100%/功耗 44W，日志停在 0/4 Model Initializing 近 3 小时）
 *   · #338 3 段、单段 209 帧、4 步 turbo、无 ref_videos → verified
 *   · #254/#257/#259/#260 12 段 × 277 帧 → 低分辨率 832×480 且无 turbo，不是同档位样本
 * 所以「277 帧」那条只适用于低分辨率 / 无参考视频的档位，不能套到参考视频链上。
 */
// 带参考视频（ref_videos）的 H3 工作流单段上限（2026-12-26 实测校准）：
// 4070 141 帧（#379/#375 成功，#894 158 帧与 #380 192 帧假死）；
// 5060ti 175 帧（#950 成功，#951 243 帧与 #385 192 帧假死）。
export const H3_4070_MAX_SEGMENT_REFVIDEO = 141;
export const H3_4070_MAX_SEGMENT_REFVIDEO_MULTIIMG = 124;   // 1 视频 + ≥3 张参考图（#1125 141 帧假死，#1124 90 帧成功）
export const H3_5060TI_MAX_SEGMENT_REFVIDEO = 175;
export const H3_4060_MAX_SEGMENT_REFVIDEO = 124;

/** 工作流里 ref_images* 输入个数（参考图张数）。 */
export function countRefImages(promptObj) {
  if (!promptObj || typeof promptObj !== 'object') return 0;
  let n = 0;
  for (const node of Object.values(promptObj)) {
    const ins = (node && node.inputs) || {};
    for (const k of Object.keys(ins)) if (k.startsWith('ref_images')) n += 1;
  }
  return n;
}

/** 工作流里有没有参考视频输入（ref_videos 系列键）。 */
export function hasRefVideoInput(promptObj) {
  if (!promptObj || typeof promptObj !== 'object') return false;
  for (const n of Object.values(promptObj)) {
    const ins = (n && n.inputs) || {};
    if (Object.keys(ins).some((k) => k.startsWith('ref_videos'))) return true;
  }
  return false;
}

/** 工作流是不是多段掩码续接链（≥3 段 + 有 GeneratedAVMaskedContext）。 */
export function isMaskedContinuationChain(promptObj) {
  if (!promptObj || typeof promptObj !== 'object') return false;
  let segs = 0;
  let masks = 0;
  for (const n of Object.values(promptObj)) {
    if (!n || typeof n !== 'object') continue;
    if (n.class_type === 'MiniMaxH3ReferenceToVideo') segs += 1;
    if (String(n.class_type || '').includes('GeneratedAVMaskedContext')) masks += 1;
  }
  return segs >= 3 && masks >= 1;
}

/** 工作流里有没有「单段帧数 > 该步数档上限」的 H3 段（4070 装不下，会假死）。 */
export function hasOverlongH3Segment(promptObj) {
  if (!promptObj || typeof promptObj !== 'object') return false;
  let steps = 0;
  try { steps = parseVideoSteps(promptObj); } catch { steps = 0; }
  const limit = h3MaxSegmentForPrompt(promptObj, steps);
  for (const n of Object.values(promptObj)) {
    if (!n || n.class_type !== 'MiniMaxH3ReferenceToVideo') continue;
    // length 可能是数字，也可能是指向 PrimitiveInt 的连线 ["节点id", 0]（实测 #380 是数字，
    // 但别的工作流会写成连线 —— 只认数字会漏判）
    if (resolveIntInput(promptObj, n.inputs?.length) > limit) return true;
  }
  return false;
}

/** 解析一个输入值（数字 / 数字字符串 / ["节点id", 槽位] 连线）。 */
function resolveIntInput(promptObj, v) {
  if (typeof v === 'number' && Number.isFinite(v)) return Math.round(v);
  if (typeof v === 'string' && /^\d+$/.test(v.trim())) return parseInt(v.trim(), 10);
  if (Array.isArray(v) && v.length === 2 && typeof v[0] === 'string' && typeof v[1] === 'number') {
    const src = promptObj[v[0]];
    const sv = src && src.inputs
      ? (src.inputs[v[1]] !== undefined ? src.inputs[v[1]] : src.inputs.value)
      : undefined;
    if (typeof sv === 'number' && Number.isFinite(sv)) return Math.round(sv);
    if (typeof sv === 'string' && /^\d+$/.test(sv)) return parseInt(sv, 10);
  }
  return 0;
}

/**
 * 4070 单段上限（步数档 + 工作流形态）。
 * 带参考视频（ref_videos）时按更严的 158 帧；其余按步数档。
 */
export function h3MaxSegmentForPrompt(promptObj, steps) {
  // 统一走实例矩阵（4070 口径，含多参考图收紧）—— 杜绝提交/派发/领取/预检各用一套上限
  return h3MaxSegmentForInstance(promptObj, '4070', steps);
}

/** 按目标显卡 + 参考视频形态算单段帧数上限（2026-12-26 实测矩阵）。 */
export function h3MaxSegmentForInstance(promptObj, instance, steps) {
  let n = Number(steps) || 0;
  if (!n) { try { n = parseVideoSteps(promptObj); } catch { n = 0; } }
  const inst = String(instance || '').trim();
  if (hasRefVideoInput(promptObj)) {
    if (inst === '4070') {
      const cap = countRefImages(promptObj) >= 3 ? H3_4070_MAX_SEGMENT_REFVIDEO_MULTIIMG : H3_4070_MAX_SEGMENT_REFVIDEO;
      return Math.min(h3MaxSegmentForSteps(n), cap);
    }
    if (inst === '5060ti') return Math.min(338, H3_5060TI_MAX_SEGMENT_REFVIDEO);
    if (inst === '4060') return Math.min(141, H3_4060_MAX_SEGMENT_REFVIDEO);
    return Math.min(H3_4070_MAX_SEGMENT_REFVIDEO, H3_5060TI_MAX_SEGMENT_REFVIDEO);
  }
  if (inst === '4060') return Math.min(h3MaxSegmentForSteps(n), 141);
  if (inst === '4070') return h3MaxSegmentForSteps(n);
  if (inst === '5060ti') return Math.min(338, h3MaxSegmentForSteps(n));
  return h3MaxSegmentForSteps(n);
}

/** 返回 4070 违规的具体信息（哪个节点、超了多少、步数档上限多少）；无违规返回 null。 */
export function overlongH3Detail(promptObj) {
  if (!promptObj || typeof promptObj !== 'object') return null;
  let steps = 0;
  try { steps = parseVideoSteps(promptObj); } catch { steps = 0; }
  const limit = h3MaxSegmentForPrompt(promptObj, steps);
  const over = [];
  for (const [nid, n] of Object.entries(promptObj)) {
    if (!n || n.class_type !== 'MiniMaxH3ReferenceToVideo') continue;
    const v = resolveIntInput(promptObj, n.inputs?.length);
    if (v > limit) over.push({ node: nid, length: v });
  }
  if (!over.length) return null;
  return { steps, limit, max: Math.max(...over.map((x) => x.length)), nodes: over.slice(0, 8) };
}

/** 解析任务行的 prompt（兼容 prompt_json / prompt 两种字段）。 */
function _rowPromptObj(row) {
  for (const key of ['prompt_json', 'prompt']) {
    const raw = row && row[key];
    if (!raw) continue;
    try {
      const p = typeof raw === 'string' ? JSON.parse(raw) : raw;
      if (p && typeof p === 'object') return p;
    } catch { /* 跳过非法 JSON */ }
  }
  return null;
}

/** 任务行是不是视频类任务（看 task_kind，缺省时看 prompt 结构）。 */
function _rowIsVideo(row) {
  const k = String((row && row.task_kind) || '');
  if (k === 'video_short' || k === 'video_long') return true;
  if (k === 'image' || k === 'tts' || k === 'asr') return false;
  const p = _rowPromptObj(row);
  return !!(p && parseVideoFrames(p).total > 0);
}

/** 4060 能不能跑这条视频（小视频：单段≤141 帧 或 低分辨率≤832×480；不含 ControlNet）。 */
function _videoEligibleFor4060(row) {
  if (_rowHasControlNet(row)) return false;
  if (String((row && row.target_instance) || '') === '4060') return true;  // 显式指定（测试通道）
  const p = _rowPromptObj(row);
  if (!p) return false;
  const sz = parseVideoSize(p);
  const lowRes = sz.width > 0 && sz.height > 0 && sz.width <= 832 && sz.height <= 480;
  const fr = parseVideoFrames(p);
  const small = fr.frames > 0 && fr.frames <= H3_4060_MAX_SEGMENT;
  return lowRes || small;
}

/** 大卡（4070/5060ti）预计空闲时刻（ms）：在跑任务按估算剩余，空闲=now。 */
async function _bigGpuFreeAtMs(conn, now) {
  const out = { '4070': now, '5060ti': now };
  try {
    const [rows] = await conn.query(
      "SELECT instance, prompt_json, claimed_at FROM queue_tasks WHERE status IN ('running','locked') AND instance IN ('4070','5060ti')");
    for (const r of rows) {
      const inst = String(r.instance || '');
      if (!(inst in out)) continue;
      const p = _rowPromptObj(r);
      const est = p ? estimateH3Seconds(p, inst) : null;
      if (est == null) continue;
      const elapsed = Math.max(0, (now - Number(r.claimed_at || now)) / 1000);
      out[inst] = Math.max(out[inst], now + Math.max(0, est - elapsed) * 1000);
    }
  } catch { /* 查不到按空闲算 */ }
  return out;
}

/** 判断任务行里是否含 ControlNet 节点（dispatch 用，兼容 prompt/prompt_json 两种字段）。 */
function _rowHasControlNet(row) {
  for (const key of ['prompt_json', 'prompt']) {
    const raw = row && row[key];
    if (!raw) continue;
    try {
      const p = typeof raw === 'string' ? JSON.parse(raw) : raw;
      if (hasControlNetNode(p)) return true;
    } catch { /* 不是合法 JSON 就跳过这个字段 */ }
  }
  return false;
}

/** 判断任务行里是否有超限 H3 段（dispatch 用，兼容 prompt/prompt_json 两种字段）。 */
function _hasOverlongH3Segment(row) {
  return _hasOverlongForInstance(row, '4070');
}

/** 按指定显卡的实际上限判断任务行是否超限（提交/派发/领取/retarget 统一口径）。 */
function _hasOverlongForInstance(row, instance) {
  for (const key of ['prompt_json', 'prompt']) {
    const raw = row && row[key];
    if (!raw) continue;
    try {
      const p = typeof raw === 'string' ? JSON.parse(raw) : raw;
      if (!p || typeof p !== 'object') continue;
      let steps = 0;
      try { steps = parseVideoSteps(p); } catch { steps = 0; }
      const limit = h3MaxSegmentForInstance(p, instance, steps);
      for (const n of Object.values(p)) {
        if (!n || n.class_type !== 'MiniMaxH3ReferenceToVideo') continue;
        if (resolveIntInput(p, n.inputs?.length) > limit) return true;
      }
    } catch { /* 不是合法 JSON 就跳过 */ }
  }
  return false;
}

/** 工作流最大单段帧数（用于决定哪张卡能跑）。 */
function _maxSegmentFrames(promptObj) {
  let mx = 0;
  for (const n of Object.values(promptObj || {})) {
    if (!n || n.class_type !== 'MiniMaxH3ReferenceToVideo') continue;
    const v = resolveIntInput(promptObj, n.inputs?.length);
    if (v > mx) mx = v;
  }
  return mx;
}

/**
 * 提交时自动修正目标显卡：含 >=277 帧 H3 段的工作流只能发 5060ti（16G）。
 * 12G 的 4070 装不下 19983MB 的 H3 模型 —— dynamic VRAM loading 会换页死锁：
 * GPU 利用率 100% 但功耗只有 44W、日志长时间不动（实测 #329 假死）。
 * 不报错让 agent 重提，而是直接把目标改到 5060ti 并在响应里告知。
 * 返回 { instance, auto_corrected }（没问题时 auto_corrected 为 null）
 */
export function correctTargetInstanceForPrompt(promptObj, taskKind, targetInst) {
  const want = String(targetInst || '').trim();
  const kind = String(taskKind || '').trim();
  const isVideo = kind === 'video_long' || kind === 'video_short' || !kind;
  if (!isVideo) return { instance: want, auto_corrected: null };   // image/tts/asr → 4060，不动
  // ControlNet 视频不派 4060（实测 4060 慢 3~4.7 倍）
  if (hasControlNetNode(promptObj) && (want === '4060' || want === '')) {
    return { instance: '', auto_corrected: {
      field: 'target_instance', from: want || '(未指定)', to: '(留空，由大卡接)',
      reason: '工作流含 ControlNet 节点：4060（8G）跑同类任务比 5060ti 慢 3~4.7 倍，已不派 4060',
    } };
  }
  // ⚠ 按任务实际形态（ref_videos / ref_images 张数 / 帧数 / 步数）逐卡判定，绝不按 target 标签盲派。
  let steps = 0;
  try { steps = parseVideoSteps(promptObj); } catch { steps = 0; }
  const seg = _maxSegmentFrames(promptObj);
  const l4060 = h3MaxSegmentForInstance(promptObj, '4060', steps);
  const l4070 = h3MaxSegmentForInstance(promptObj, '4070', steps);
  const l5060 = h3MaxSegmentForInstance(promptObj, '5060ti', steps);
  const desc = `${steps || '?'} 步档${hasRefVideoInput(promptObj) ? `（带 ref_videos，${countRefImages(promptObj)} 张参考图）` : ''}`
    + `单段上限：4060 ≤${l4060}、4070 ≤${l4070}、5060ti ≤${l5060} 帧，本工作流最大段 ${seg} 帧`;

  // 任何卡都跑不了 → 交给预检直接拦下（不让它入队后卡死）
  if (seg > l5060) {
    return { instance: '5060ti', auto_corrected: {
      field: 'target_instance', from: want || '(未指定)', to: '5060ti（仍超限，预检会拒绝）',
      reason: `${desc}；超过所有显卡上限，必须缩短段长`,
    } };
  }
  // 只有 5060ti 能跑 → 强制钉 5060ti（4010 之前的「小视频留空」「优先 4070」都不能覆盖它）
  if (seg > l4070) {
    if (want === '5060ti') return { instance: want, auto_corrected: null };
    return { instance: '5060ti', auto_corrected: {
      field: 'target_instance', from: want || '(未指定)', to: '5060ti',
      reason: `${desc}；4070 会显存换页死锁（0/4 Model Initializing，实测 #894/#1125/#1189），已按实际形态改派 5060ti（16G）`,
    } };
  }
  // 4060 能跑的小视频（单段 ≤141 且不带 ref_videos 或参考图很少）→ target 留空，
  // 由派发时按「交付时间优先」比较 4060 与大卡谁更早完成
  {
    const sz = parseVideoSize(promptObj);
    const fr = parseVideoFrames(promptObj);
    const lowRes = sz.width > 0 && sz.height > 0 && sz.width <= 832 && sz.height <= 480;
    const small = fr.frames > 0 && fr.frames <= H3_4060_MAX_SEGMENT && seg <= l4060;
    if (lowRes || small) {
      if (want === '4060') return { instance: '4060', auto_corrected: null };
      if (want === '4070' || want === '5060ti') {
        return { instance: '', auto_corrected: {
          field: 'target_instance', from: want, to: '(留空，按交付时间在 4060/大卡之间选)',
          reason: `${lowRes ? `低分辨率（${sz.width}×${sz.height}）` : `小视频（单段 ${fr.frames} 帧 ≤ ${H3_4060_MAX_SEGMENT}）`}：`
                + 'target 留空，由派发比较「4060 立刻做」和「等大卡空出来做」谁更早完成再决定',
        } };
      }
      return { instance: want, auto_corrected: null };
    }
  }
  // 4070 和 5060ti 都能跑：尊重显式指定；未指定时优先 4070（腾出 5060ti 给大任务）
  if (want === '4070' || want === '5060ti') return { instance: want, auto_corrected: null };
  if (want === '') {
    return { instance: '4070', auto_corrected: {
      field: 'target_instance', from: '(未指定)', to: '4070',
      reason: `${desc}；4070 可直接胜任，优先派 4070 腾出 5060ti（4070 忙时 5060ti 仍可接手）`,
    } };
  }
  return { instance: want, auto_corrected: null };
}

/**
 * 从候选行里挑一条本实例能做的任务（派发/领取共用）。
 *   · 4070：跳过单段帧数超该步数档上限的（会显存换页死锁假死，实测 #329/#351）
 *   · 4060：跳过含 ControlNet 节点的（实测比 5060ti 慢 3~4.7 倍）
 */
function _pickDispatchCandidate(rows, instance, ctx = {}) {
  if (instance === '4070' || instance === '5060ti') {
    return rows.find((row) => !_hasOverlongForInstance(row, instance)) || null;
  }
  if (instance === '4060') {
    const now = ctx.now || Date.now();
    const bigFree = ctx.bigFreeAtMs || {};
    const bigOnline = ctx.bigGpuOnline || {};
    for (const row of rows) {
      if (_rowHasControlNet(row)) continue;
      if (!_rowIsVideo(row)) return row;           // 图片/TTS/ASR 照常归 4060
      if (!_videoEligibleFor4060(row)) continue;   // 大视频不归 4060 判断
      if (String(row.target_instance || '') === '4060') return row;  // 显式指定（测试）
      // 交付时间优先：4060 立刻做 vs 等大卡空出来再做，谁更早交付
      const p = _rowPromptObj(row);
      const est4060 = p ? estimateH3Seconds(p, '4060') : null;
      if (est4060 == null) continue;
      const finish4060 = now + est4060 * 1000;
      let bestBigFinish = Infinity;
      for (const bi of ['4070', '5060ti']) {
        if (bigOnline[bi] !== true) continue;           // 离线/未知的大卡不算候选（否则会挡住 4060 接单）
        if (ctx.bigGpuBusy && ctx.bigGpuBusy[bi]) continue;  // 被 Blender 等外部渲染占着 → 现在接不了，也不排它
        const free = Number(bigFree[bi]) || now;
        const estB = p ? estimateH3Seconds(p, bi) : null;
        if (estB == null) continue;
        const fin = free + estB * 1000;
        if (fin < bestBigFinish) bestBigFinish = fin;
      }
      if (bestBigFinish === Infinity || finish4060 < bestBigFinish) return row;
      // 4060 不会更早 → 不派给它，留给大卡
    }
    return null;
  }
  return rows[0];
}

export async function dispatchTaskToIdle(worker, instance, info = {}) {
  const conn = await pool.getConnection();
  try {
    await conn.beginTransaction();
    const caps = await workerCapabilities(worker);
    const kinds = Array.isArray(caps?.kinds) && caps.kinds.length ? caps.kinds.map(String) : null;
    const kindCond = kinds
      ? `AND (task_kind IS NULL OR task_kind='' OR task_kind IN (${kinds.map(() => '?').join(',')}))`
      : '';
    const kindArgs = kinds ? kinds : [];
    const vram = Number(info.vram_gb) || Number(caps?.vram_gb) || 0;
    // 与 claimQueueTask 同规则：blender 实例只领 blender 任务，卡实例不领 blender 任务
    const isBlenderInst = String(instance || '') === 'blender';
    const blenderCond = isBlenderInst
      ? "AND task_kind = 'blender'"
      : "AND (task_kind IS NULL OR task_kind='' OR task_kind <> 'blender')";
    const allowOverflow = info && info.allowOverflow4060 ? 1 : 0;
    // 同 claim：4060 在大卡还空闲时不领视频任务
    // 4060 在大卡空闲时不抢视频任务；但**显式指定 4060** 的任务（能力边界测试）不在此限
    const excludeVideoCond = (info && info.excludeVideoKinds)
      ? "AND (task_kind IS NULL OR task_kind='' OR task_kind NOT IN ('video_short','video_long') OR target_instance = '4060')"
      : '';
    const [rows] = await conn.query(
      `SELECT * FROM queue_tasks
       WHERE status='pending'
         AND (target_worker IS NULL OR target_worker='' OR target_worker=?)
         AND (target_instance IS NULL OR target_instance='' OR target_instance=?
              OR (?='5060ti' AND target_instance='4070')
              OR (?=1 AND target_instance='4060'))
         ${kindCond}
         ${blenderCond}
         AND ((task_kind IS NULL OR task_kind='' OR task_kind NOT IN ('image','tts','asr')) OR ? >= 6)
         -- 视频能否派给本实例：4060 放宽到「小视频/低分辨率/显式指定」，具体是否派由 JS（_pickDispatchCandidate）判断
         AND ((task_kind IS NULL OR task_kind='' OR task_kind NOT IN ('video_short','video_long')) OR ? >= 12
              OR (COALESCE(video_width,0)>0 AND COALESCE(video_width,0)<=832
                  AND COALESCE(video_height,0)>0 AND COALESCE(video_height,0)<=480)
              OR target_instance = '4060'
              OR ? = '4060')
         -- 4060 的任务分工（2026-12-24 定）：
         --   · 视频任务（video_short/video_long）：4060 忙/离线时**允许** 4070/5060ti 溢出接走
         --     （走 allowOverflow4060=1 那条 OR；4060 空闲时只有 4060 领）
         --   · 图片/TTS/ASR：**只能由 4060 完成** —— 4060 忙时就在队列里等，大卡不许接
         AND NOT (target_instance = '4060' AND ? <> '4060'
                  AND (task_kind IS NULL OR task_kind = ''
                       OR task_kind NOT IN ('video_short','video_long')))
         ${excludeVideoCond}
       ORDER BY
         CASE WHEN target_instance = ? THEN 0
              WHEN target_instance IS NULL OR target_instance='' THEN 1
              ELSE 2 END,
         CASE WHEN task_kind IS NULL OR task_kind='' THEN 0 ELSE 1 END,
         created_at ASC, id ASC
       LIMIT 50 FOR UPDATE SKIP LOCKED`,
      [String(worker || ''), String(instance || ''), String(instance || ''), allowOverflow,
       ...kindArgs, vram, vram, String(instance || ''), String(instance || ''), String(instance || '')]);
    if (!rows.length) {
      await conn.commit();
      return null;
    }
    // 4070 帧数硬约束（规约第 43 行）：12G 显存装不下 >=277 帧的 H3 段，
    // 会进入 dynamic VRAM loading 换页死锁（实测 #329 假死）。
    // 精确解析工作流过滤，超限的留给 5060ti（16G）接。
    const nowMs = Date.now();
    let ctx = { now: nowMs };
    if (String(instance || '') === '4060') {
      try { ctx.bigFreeAtMs = await _bigGpuFreeAtMs(conn, nowMs); } catch { /* 查不到按 now */ }
      ctx.bigGpuOnline = info && info.bigGpuOnline ? info.bigGpuOnline : {};
      ctx.bigGpuBusy = info && info.bigGpuBusy ? info.bigGpuBusy : {};
    }
    const r = _pickDispatchCandidate(rows, String(instance || ''), ctx);
    if (!r) {
      await conn.commit();
      return null;
    }
    const now = nowMs;
    const attempts = (Number(r.attempts) || 0) + 1;
    await conn.query(
      "UPDATE queue_tasks SET status='locked', worker=?, instance=?, attempts=?, claimed_at=?, updated_at=? WHERE id=?",
      [String(worker || ''), String(instance || ''), attempts, now, now, r.id]);
    await conn.commit();
    return queueRow({ ...r, status: 'locked', worker: String(worker || ''), instance: String(instance || ''),
      attempts, claimed_at: now, updated_at: now });
  } catch (err) {
    await conn.rollback().catch(() => {});
    throw err;
  } finally { conn.release(); }
}


/* ---------- ComfyUI /object_info（worker 探测上报 → serv 记录 + 推送给 job-mcp） ---------- */
let _objInfoTableReady = null;
async function _ensureObjectInfoTable() {
  if (_objInfoTableReady) return _objInfoTableReady;
  // 历史表：每次 worker 上报都留一条记录，不覆盖 —— 可追溯「节点/模型清单什么时候变的、变了什么」
  pool.query(`CREATE TABLE IF NOT EXISTS comfy_object_info_history (
    id BIGINT NOT NULL AUTO_INCREMENT,
    worker VARCHAR(64) NOT NULL,
    instance VARCHAR(48) NOT NULL,
    host VARCHAR(128) NULL,
    port INT NULL,
    cuda VARCHAR(16) NULL,
    gpu_model VARCHAR(160) NULL,
    vram_gb DECIMAL(6,1) NULL,
    sha256 VARCHAR(64) NULL,
    node_count INT NULL,
    fetched_at BIGINT NULL,
    changed TINYINT NULL,
    recorded_at BIGINT NULL,
    PRIMARY KEY (id),
    KEY idx_oi_hist (worker, instance, recorded_at),
    KEY idx_oi_hist_sha (sha256)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`).catch(() => {});
  _objInfoTableReady = pool.query(`CREATE TABLE IF NOT EXISTS comfy_object_info (
    worker VARCHAR(64) NOT NULL,
    instance VARCHAR(48) NOT NULL,
    host VARCHAR(128) NULL,
    port INT NULL,
    cuda VARCHAR(16) NULL,
    gpu_model VARCHAR(160) NULL,
    vram_gb DECIMAL(6,1) NULL,
    sha256 VARCHAR(64) NULL,
    fetched_at BIGINT NULL,
    updated_at BIGINT NULL,
    object_info LONGTEXT NULL,
    host_id VARCHAR(64) NULL,
    PRIMARY KEY (worker, instance)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`).catch((err) => { _objInfoTableReady = null; throw err; });
  pool.query('ALTER TABLE comfy_object_info ADD COLUMN host_id VARCHAR(64) NULL').catch(() => { /* 已有 */ });
  return _objInfoTableReady;
}

/** 保存 worker 上报的 /object_info；返回 {changed, sha256, ...}。同一个 worker/instance 只保留最新。 */
export async function saveComfyObjectInfo(p) {
  await _ensureObjectInfoTable();
  const worker = String(p?.worker || '').trim().slice(0, 64);
  const instance = String(p?.instance || '').trim().slice(0, 48);
  const obj = p?.object_info;
  if (!worker || !instance || !obj || typeof obj !== 'object') throw new Error('需要 worker / instance / object_info');
  const raw = JSON.stringify(obj);
  const sha = String(p?.sha256 || crypto.createHash('sha256').update(raw).digest('hex')).slice(0, 64);
  const now = Date.now();
  const host = String(p?.host || '').slice(0, 128);
  const port = Number(p?.port) || 0;
  const cuda = String(p?.cuda ?? '').slice(0, 16);
  const gpuModel = String(p?.gpu_model || '').slice(0, 160);
  const vramGb = Number(p?.vram_gb) || 0;
  const fetchedAt = Number(p?.fetched_at) || now;
  const [oldRows] = await pool.query('SELECT sha256 FROM comfy_object_info WHERE worker=? AND instance=?', [worker, instance]);
  const changed = !oldRows.length || String(oldRows[0].sha256 || '') !== sha;
  // 每次上报都留历史（不覆盖）：changed 只表示「与上一条是否不同」，
  // 但历史记录本身必须每次都追加 —— 否则无法追溯清单何时变化。
  try {
    await pool.query(
      `INSERT INTO comfy_object_info_history
        (worker,instance,host,port,cuda,gpu_model,vram_gb,sha256,node_count,fetched_at,changed,recorded_at)
       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)`,
      [worker, instance, host, port, cuda, gpuModel, vramGb, sha,
        Object.keys(obj || {}).length, fetchedAt, changed ? 1 : 0, now]);
  } catch (err) {
    console.log('[object_info] 写历史失败:', String(err?.message || err));
  }
  if (changed) {
    await pool.query(
      `INSERT INTO comfy_object_info (worker,instance,host,port,cuda,gpu_model,vram_gb,sha256,fetched_at,updated_at,object_info,host_id)
       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
       ON DUPLICATE KEY UPDATE host=VALUES(host), port=VALUES(port), cuda=VALUES(cuda), gpu_model=VALUES(gpu_model),
         vram_gb=VALUES(vram_gb), sha256=VALUES(sha256), fetched_at=VALUES(fetched_at), updated_at=VALUES(updated_at),
         object_info=VALUES(object_info), host_id=VALUES(host_id)`,
      [worker, instance, host, port, cuda, gpuModel, vramGb, sha, fetchedAt, now, raw, String(p?.host_id || '').slice(0, 64)]);
  } else {
    await pool.query(
      `UPDATE comfy_object_info SET host=?, port=?, cuda=?, gpu_model=?, vram_gb=?, fetched_at=?, updated_at=?,
         host_id=COALESCE(NULLIF(?, ''), host_id)
       WHERE worker=? AND instance=?`,
      [host, port, cuda, gpuModel, vramGb, fetchedAt, now, String(p?.host_id || '').slice(0, 64), worker, instance]);
  }
  return { changed, worker, instance, sha256: sha, fetched_at: fetchedAt, updated_at: now,
    host, port, cuda, gpu_model: gpuModel, vram_gb: vramGb };
}

/**
 * worker ↔ instance 绑定：按**主机硬件标识**绑定，而不是按 worker 名硬记实例清单。
 *
 * 为什么改：原先是「某个 worker 名一旦绑了实例 A/B，就不接受新实例 C」——
 * 那样一来**新加主机**（或给现有主机加实例）就会被误判为非法。
 * 现在改成：绑定关系记在「主机标识 → 实例集合」上，主机标识来自 /etc/machine-id
 * 派生的稳定编码（换机器、扩实例都不会误伤；同名不同机才是真的串了）。
 *
 * 判定：同一 host_id 若此前已绑定**别的**实例，且本次实例名在别的 host_id 下也出现过
 *       → 说明是「实例名撞了」，拒绝（否则两个主机的同名实例会互相覆盖清单）。
 *       其余情况一律放行 —— 新主机、新实例都自然支持。
 */
export async function checkWorkerInstanceBinding(worker, instance, hostId) {
  await _ensureObjectInfoTable();
  const wk = String(worker || '').trim();
  const ins = String(instance || '').trim();
  const hid = String(hostId || '').trim();
  if (!wk || !ins) return { ok: false, reason: '缺少 worker / instance' };
  // 同名实例在**其他** host_id 下已存在 → 撞名，拒绝。
  // ⚠ host_id 为 NULL 的历史行**不参与**撞名判定 —— 否则旧数据会把新上报全部误判成冲突
  // （实测：库里 host_id 还是 NULL 时，新上报一律 409，上报全断）。
  const [clash] = await pool.query(
    `SELECT DISTINCT worker FROM comfy_object_info
      WHERE instance=? AND host_id IS NOT NULL AND host_id<>'' AND host_id<>? LIMIT 1`,
    [ins, hid]);
  if (clash.length && hid) {
    return { ok: false, reason: `实例名 ${ins} 已属于另一台主机（${clash[0].worker}），请用不同实例名` };
  }
  return { ok: true, bound: [] };
}

/** 某个实例的 object_info 上报历史（新→旧），可选限量。 */
export async function listComfyObjectInfoHistory(worker, instance, limit = 50) {
  await _ensureObjectInfoTable();
  const lim = Math.max(1, Math.min(500, Number(limit) || 50));
  const where = [];
  const args = [];
  if (worker) { where.push('worker=?'); args.push(String(worker)); }
  if (instance) { where.push('instance=?'); args.push(String(instance)); }
  const sql = `SELECT id, worker, instance, host, port, cuda, gpu_model, vram_gb, sha256, node_count,
      fetched_at, changed, recorded_at FROM comfy_object_info_history
      ${where.length ? 'WHERE ' + where.join(' AND ') : ''}
      ORDER BY recorded_at DESC, id DESC LIMIT ${lim}`;
  const [rows] = await pool.query(sql, args);
  return rows.map((r) => ({ id: Number(r.id), worker: r.worker, instance: r.instance,
    host: r.host || '', port: Number(r.port) || 0, cuda: r.cuda || '', gpu_model: r.gpu_model || '',
    vram_gb: Number(r.vram_gb) || 0, sha256: r.sha256 || '', node_count: Number(r.node_count) || 0,
    fetched_at: Number(r.fetched_at) || 0, changed: !!r.changed, recorded_at: Number(r.recorded_at) || 0 }));
}

/**
 * 可重试的 job：status='pending' 且是 provider 临时故障导致的（error 里带标记）。
 * 用于 serv 侧定时重新触发 —— provider 的认证/限流是临时故障，不该永久丢掉修复机会。
 */
export async function listRetryableJobs(limit = 10) {
  await ensureSchema();
  const lim = Math.max(1, Math.min(50, Number(limit) || 10));
  // 可重试的 job 类型：
  //   · comfy-fix / comfy-repair / repair / fix —— 自动修复类，一直都在名单里；
  //   · goal / task —— 普通 agent 任务：撞 provider 限流/认证后也要能自动恢复，
  //     否则它会永远挂在 pending（实测 2026-12-25 job #9026 挂着「待执行」永不重跑）。
  //     重试次数与退避由调用方的 CF_JOB_RETRY_MAX / 指数退避控制，不会无限烧配额。
  const kinds = (process.env.CF_JOB_RETRY_KINDS || 'goal,task,comfy-fix,comfy-repair,repair,fix')
    .split(',').map((s) => s.trim()).filter(Boolean);
  const [rows] = await pool.query(
    `SELECT id, job_no, kind, title, description, payload, worker, instance, prompt_id,
            attempts, error, created_at, started_at, finished_at, conversation_id
       FROM jobs
      WHERE status='pending' AND error IS NOT NULL AND error LIKE '%provider 临时故障%'
        AND kind IN (${kinds.map(() => '?').join(',')})
      ORDER BY created_at ASC LIMIT ${lim}`, kinds);
  return (rows || []).map((r) => ({
    id: Number(r.id), job_no: Number(r.job_no) || 0, kind: r.kind || '', title: r.title || '',
    description: r.description || '', payload: r.payload || {}, worker: r.worker || '',
    instance: r.instance || '', prompt_id: r.prompt_id || '',
    attempts: Number(r.attempts) || 0, error: r.error || '',
    created_at: Number(r.created_at) || 0,
    // 「上次失败/更新时间」：jobs 表没有 updated_at，用这三个里最新的一个当基准
    last_at: Math.max(Number(r.created_at) || 0, Number(r.started_at) || 0, Number(r.finished_at) || 0),
    conversation_id: r.conversation_id || '',
  }));
}

/** 给 job 累加重试次数。 */
export async function bumpJobAttempts(id) {
  await ensureSchema();
  await pool.query('UPDATE jobs SET attempts = COALESCE(attempts,0) + 1 WHERE id=?', [Number(id)]);
  const [rows] = await pool.query('SELECT attempts FROM jobs WHERE id=?', [Number(id)]);
  return Number((rows || [])[0]?.attempts) || 0;
}

/** worker 主机地址：name → {ip, hostname, last_seen}。serv 调 worker HTTP 接口用。 */
export async function getWorkerHost(name) {
  await ensureSchema();
  const [rows] = await pool.query(
    'SELECT worker, hostname, ip, last_seen FROM worker_connections WHERE worker=? LIMIT 1',
    [String(name || '')]);
  const r = (rows || [])[0];
  if (!r) return null;
  return { worker: r.worker, hostname: r.hostname || '', ip: r.ip || '',
    last_seen: Number(r.last_seen) || 0 };
}

export async function listComfyObjectInfoIndex() {
  await _ensureObjectInfoTable();
  const [rows] = await pool.query(
    `SELECT worker, instance, host, port, cuda, gpu_model, vram_gb, sha256, fetched_at, updated_at
     FROM comfy_object_info ORDER BY worker, instance`);
  return rows.map((r) => ({ worker: r.worker, instance: r.instance, host: r.host || '', port: Number(r.port) || 0,
    cuda: r.cuda || '', gpu_model: r.gpu_model || '', vram_gb: Number(r.vram_gb) || 0,
    sha256: r.sha256 || '', fetched_at: Number(r.fetched_at) || 0, updated_at: Number(r.updated_at) || 0 }));
}

export async function getComfyObjectInfo(worker, instance) {
  await _ensureObjectInfoTable();
  const [rows] = await pool.query('SELECT * FROM comfy_object_info WHERE worker=? AND instance=?',
    [String(worker || ''), String(instance || '')]);
  if (!rows.length) return null;
  const r = rows[0];
  let obj = null;
  try { obj = JSON.parse(r.object_info || 'null'); } catch { obj = null; }
  return { worker: r.worker, instance: r.instance, host: r.host || '', port: Number(r.port) || 0,
    cuda: r.cuda || '', gpu_model: r.gpu_model || '', vram_gb: Number(r.vram_gb) || 0,
    sha256: r.sha256 || '', fetched_at: Number(r.fetched_at) || 0, updated_at: Number(r.updated_at) || 0,
    object_info: obj };
}


/** 取任务执行记录（tasks.record，含阶段耗时/步耗/GPU/模型等）——供 get_task_feedback 用。 */
export async function getTaskRecordByPromptId(promptId) {
  const pid = String(promptId || '').trim();
  if (!pid) return null;
  const [rows] = await pool.query(
    'SELECT prompt_id, worker, instance, status, error, finished_at, duration_s, created_at, record FROM tasks WHERE prompt_id=? LIMIT 1', [pid]);
  if (!rows.length) return null;
  const r = rows[0];
  let record = null;
  try { record = JSON.parse(r.record || 'null'); } catch { record = null; }
  return { prompt_id: r.prompt_id || '', worker: r.worker || '', instance: r.instance || '', status: r.status || '',
    error: r.error || '', finished_at: Number(r.finished_at) || 0, duration_s: Number(r.duration_s) || 0,
    created_at: Number(r.created_at) || 0, record };
}


/* ---------- 提交预校验：用 object_info 检查模型/节点是否在目标实例可用 ---------- */
// 只校验"静态安装"的模型类节点。资源型节点（LoadImage/LoadAudio/LoadVideo/潜变量）不在此列：
// 它们是运行时由 worker 领任务时从 serv 素材库动态拉取的，派卡前本地 input 目录还没有，
// 若按静态 combo 校验会误伤刚上传的新参考图（41-studio S04 首帧 950f10d7 就被迫 validate=false 绕过）。
const MODEL_INPUT_KEYS = {
  UNETLoader: ['unet_name'], CLIPLoader: ['clip_name'], VAELoader: ['vae_name'],
  LoraLoader: ['lora_name'], LoraLoaderModelOnly: ['lora_name'],
  CheckpointLoaderSimple: ['ckpt_name'], ControlNetLoader: ['control_net_name'],
};

/** 从 object_info 的 required/optional 里取某输入的可选项列表（combo 形如 [[...]]）。 */
function _objEnum(obj, classType, inputName) {
  const n = obj?.[classType];
  if (!n) return null;
  const inp = n.input || {};
  for (const group of ['required', 'optional']) {
    const spec = inp[group]?.[inputName];
    if (Array.isArray(spec)) {
      // combo: [["a","b",...]] 或 ["a","b"]
      const arr = Array.isArray(spec[0]) ? spec[0] : spec;
      if (arr.length && arr.every((x) => typeof x === 'string')) return arr;
    }
  }
  return null;
}

/**
 * 校验 prompt 引用的模型/节点在目标实例是否可用。
 * 返回 { ok, errors:[{node,class,input,value,available?}], missing_nodes:[...] }。
 * 只在有该实例 object_info 时校验；没有记录时放行（不阻塞提交）。
 */
export async function validatePromptAgainstObjectInfo(promptObj, targetInstance) {
  const inst = String(targetInstance || '').trim();
  if (!inst || !promptObj || typeof promptObj !== 'object') return { ok: true, skipped: true };
  const [rows] = await pool.query('SELECT * FROM comfy_object_info WHERE instance=? ORDER BY fetched_at DESC LIMIT 1', [inst]).catch(() => [[]]);
  const raw = rows && rows[0] ? rows[0] : null;
  let rec = null;
  if (raw) {
    let obj = null;
    try { obj = JSON.parse(raw.object_info || 'null'); } catch { obj = null; }
    rec = { worker: raw.worker, instance: raw.instance, object_info: obj, sha256: raw.sha256, fetched_at: raw.fetched_at };
  }
  if (!rec || !rec.object_info || typeof rec.object_info !== 'object') return { ok: true, skipped: true, note: '该实例暂无 object_info，跳过预校验' };
  const obj = rec.object_info;
  const errors = [];
  const missingNodes = [];
  // 顶层非节点键：ComfyUI API 格式的 prompt 必须是「节点ID → {class_type, inputs}」字典。
  // 若把节点的输入键（如 video / format / format.codec）误写到顶层，预检此前完全不检查，
  // ComfyUI /prompt 会直接 500（实测 #577/#578 SaveVideo 的输入被拆到顶层）。
  const badTopKeys = [];
  for (const [nid, node] of Object.entries(promptObj)) {
    if (!node || typeof node !== 'object' || !('class_type' in node) || typeof node.class_type !== 'string') {
      badTopKeys.push({ key: nid, type: typeof node,
        reason: `顶层键 "${nid}" 不是合法节点（必须是 {class_type, inputs} 对象；常见成因是节点输入被误写到顶层）` });
      continue;
    }
    const ct = String(node.class_type || '');
    if (!ct) continue;
    if (!obj[ct]) { missingNodes.push({ node: nid, class_type: ct }); continue; }
    const keys = MODEL_INPUT_KEYS[ct] || [];
    for (const key of keys) {
      const v = node.inputs?.[key];
      if (typeof v !== 'string' || !v || /[\\/]/.test(v)) continue;  // 跳过路径型（资源引用，由 worker 上传）
      const opts = _objEnum(obj, ct, key);
      if (!opts || !opts.length) continue;  // 非 combo（自定义输入）不校验
      if (!opts.includes(v)) errors.push({ node: nid, class_type: ct, input: key, value: v, available: opts.slice(0, 40) });
    }
  }
  // 连线类型校验：解析 ["节点id", 槽位] 引用，检查源输出类型 vs 目标输入类型
  const typeErrors = [];
  const _typeName = (spec) => {
    if (typeof spec === 'string') return spec;
    if (Array.isArray(spec)) {
      const t = typeof spec[0] === 'string' ? spec[0] : (spec[0] && typeof spec[0] === 'object' ? spec[0][0] : null);
      if (typeof t === 'string' && t !== 'COMFY_AUTOGROW_V3') return t;
      if (spec[0] === 'COMFY_AUTOGROW_V3' && spec[1] && spec[1].template) {
        const req = spec[1].template.input?.required || {};
        const first = Object.values(req)[0];
        if (Array.isArray(first) && typeof first[0] === 'string') return first[0];
      }
    }
    return null;
  };
  const outputsOf = (nid) => {
    const node = promptObj[nid];
    if (!node || typeof node !== 'object') return null;
    const spec = obj[String(node.class_type || '')];
    if (!spec || !Array.isArray(spec.output)) return null;
    return spec.output.map((x) => (typeof x === 'string' ? x : null));
  };
  const inputTypeOf = (ct, key) => {
    const nodeSpec = obj[ct];
    if (!nodeSpec) return null;
    const inp = nodeSpec.input || {};
    for (const group of ['required', 'optional']) {
      const g = inp[group] || {};
      if (g[key]) return _typeName(g[key]);
      const dot = key.indexOf('.');
      if (dot > 0 && g[key.slice(0, dot)]) return _typeName(g[key.slice(0, dot)]);
    }
    return null;
  };
  // 必须有输出节点：ComfyUI 的 validate_prompt 里 outputs 为空会报 prompt_no_outputs
  // （实测 #273：工作流只有采样器没有 SaveVideo，直接 400）。
  const noOutput = [];
  let hasOutput = false;
  for (const [nid, node] of Object.entries(promptObj)) {
    if (!node || typeof node !== 'object') continue;
    const ct = String(node.class_type || '');
    const spec = obj[ct];
    if (!spec) continue;
    // object_info 里 output_node 标记为 true 的才是真输出节点（SaveImage/SaveVideo/PreviewImage…）
    if (spec.output_node === true || spec.output_node === 'True' || spec.output_node === 1) {
      hasOutput = true;
      break;
    }
    // 兼容：部分节点没有 output_node 标记，但有输出类型且不是上游中间节点
    if (Array.isArray(spec.output) && spec.output.length && /^(Save|Preview|Export|Write|Output)/i.test(ct)) {
      hasOutput = true;
      break;
    }
  }
  if (!hasOutput) {
    noOutput.push({ reason: '工作流没有输出节点（ComfyUI 会报 prompt_no_outputs）',
      nodes: Object.entries(promptObj).filter(([, n]) => n && typeof n === 'object')
        .map(([nid, n]) => `${nid}:${n.class_type}`).slice(0, 20) });
  }
  // 连线槽位索引必须是整数：ComfyUI 的 validate_inputs 里 `r[val[1]]` 直接用它做元组索引，
  // 写成字符串（["1","0"]）会抛 "tuple indices must be integers or slices, not str"。
  // 实测 2026-12-23：#289~#292 全是这个格式问题，工作流根本进不了队列。
  const slotErrors = [];
  for (const [nid, node] of Object.entries(promptObj)) {
    if (!node || typeof node !== 'object') continue;
    const ct = String(node.class_type || '');
    for (const [key, val] of Object.entries(node.inputs || {})) {
      if (!Array.isArray(val) || val.length !== 2) continue;
      if (typeof val[0] !== 'string') continue;
      if (typeof val[1] === 'number' && Number.isInteger(val[1]) && val[1] >= 0) continue;
      slotErrors.push({ node: nid, class_type: ct, input: key, value: JSON.stringify(val),
        reason: `连线槽位索引必须是整数，实际是 ${typeof val[1]}（${JSON.stringify(val[1])}）` });
    }
  }
  for (const [nid, node] of Object.entries(promptObj)) {
    if (!node || typeof node !== 'object') continue;
    const ct = String(node.class_type || '');
    if (!ct || !obj[ct]) continue;
    for (const [key, val] of Object.entries(node.inputs || {})) {
      if (!Array.isArray(val) || val.length !== 2 || typeof val[0] !== 'string' || typeof val[1] !== 'number') continue;
      const wantType = inputTypeOf(ct, key);
      if (!wantType || wantType === '*' || wantType === 'COMBO') continue;
      const srcTypes = outputsOf(val[0]);
      if (!srcTypes) continue;
      const gotType = srcTypes[val[1]];
      if (!gotType || gotType === '*' || gotType === 'COMBO') continue;
      if (wantType !== gotType) typeErrors.push({ node: nid, class_type: ct, input: key, expected: wantType,
        received: gotType, source_node: val[0], source_slot: val[1], source_class: promptObj[val[0]]?.class_type || '' });
    }
  }
  // 参考素材缺失：工作流引用了某个文件名，但素材库里既没登记也没有文件 →
  // worker 不会拉取它，ComfyUI 会报 "Invalid image file"（实测 #286~#288）。
  const missingFiles = [];
  try {
    const refs = promptReferencedFiles(promptObj);
    if (refs.length) {
      const reg = await listInputsRegistry();
      const regNames = new Set(reg.map((r) => r.name));
      const storeFiles = await listInputStoreFiles();
      const storeNames = new Set(storeFiles.map((f) => f.name));
      for (const nm of refs) {
        if (!regNames.has(nm) && !storeNames.has(nm)) {
          missingFiles.push({ name: nm, reason: '参考素材既未登记也未存在于素材库，worker 不会拉取，ComfyUI 会报 Invalid image file' });
        }
      }
    }
  } catch { /* 忽略 */ }
  // ── 必需输入缺失（ComfyUI 会报 required_input_missing，提交时就能拦下）──
  // 实测 #337：ImageFromBatch 的必需输入名是 image（单数），写成 images → HTTP 400，
  // 任务白跑一轮才暴露。预检直接对照 object_info 的 input.required 清单逐节点核对。
  // 带 default 的输入不算缺（ComfyUI 会自动填默认值）。
  const requiredMissing = [];
  const requiredNamesOf = (spec) => {
    const req = spec && spec.input && spec.input.required;
    const out = [];
    if (!req) return out;
    if (Array.isArray(req)) {
      for (const item of req) {
        if (typeof item === 'string') out.push({ name: item, hasDefault: false });
        else if (Array.isArray(item)) out.push({ name: String(item[0]),
          hasDefault: !!(item[1] && typeof item[1] === 'object' && 'default' in item[1]) });
      }
    } else if (typeof req === 'object') {
      for (const [name, def] of Object.entries(req)) {
        out.push({ name: String(name),
          hasDefault: !!(Array.isArray(def) && def[1] && typeof def[1] === 'object' && 'default' in def[1]) });
      }
    }
    return out;
  };
  for (const [nid, node] of Object.entries(promptObj)) {
    if (!node || typeof node !== 'object') continue;
    const ct = String(node.class_type || '');
    const spec = obj[ct];
    if (!spec) continue;                       // 节点不存在 → 由 missing_nodes 报
    const ins = node.inputs || {};
    const insKeys = Object.keys(ins);
    const miss = requiredNamesOf(spec).filter((x) => {
      if (x.hasDefault) return false;
      if (x.name === 'unique_id' || x.name === 'control_after_generate') return false;   // ComfyUI 的 widget 伴随项
      if (x.name in ins) return false;
      // COMFY_AUTOGROW / COMFY_AUTOGROW_V3 自动增长列表：prompt 里键名展开成
      // 「<name>.video0」「<name>.video1」…（实测 ConcatenateVideo 的 videos）
      return !insKeys.some((k) => k.startsWith(x.name + '.'));
    }).map((x) => x.name);
    if (miss.length) {
      requiredMissing.push({ node: nid, class_type: ct, missing: miss,
        reason: `${ct} 缺少必需输入 ${miss.join('、')}（ComfyUI 会报 required_input_missing）` });
    }
  }

  // ── 云端 API 节点（api_node / partner 分类）──
  // 这些节点要 ComfyUI 登录/API Key（ComfyUI 云端 partner 节点），本机未登录时
  // ComfyUI 直接报 "Unauthorized: Please login first to use this node"（实测 #393/#395
  // FluxProExpandNode 白跑两轮）。提交前就拦下，别浪费一次排队。
  const apiNodes = [];
  for (const [nid, node] of Object.entries(promptObj)) {
    if (!node || typeof node !== 'object') continue;
    const ct = String(node.class_type || '');
    const spec = obj[ct];
    if (!spec) continue;
    const cat = String(spec.category || '');
    if (spec.api_node === true || cat.startsWith('partner/')) {
      apiNodes.push({ node: nid, class_type: ct, category: cat });
    }
  }
  const apiNodeErrors = [];
  if (apiNodes.length) {
    apiNodeErrors.push({
      reason: `工作流含云端 API 节点 ${apiNodes.map((x) => x.class_type).join('、')}（category=${apiNodes[0].category}）：`
            + '这类节点要 ComfyUI 账号登录/API Key，本机未登录时 ComfyUI 报 "Unauthorized: Please login first to use this node"'
            + '（实测 #393/#395 FluxProExpandNode）。请改用本地节点（如 KSampler/Flux 本地模型）或先登录 ComfyUI 云端账号',
      nodes: apiNodes.slice(0, 10),
    });
  }

  // H3 单段帧数硬约束（2026-12-26 实测矩阵）：
  //   带 ref_videos + ref_images（参考视频生参考视频/图）时，多加载一路视频 VAE/TE 与参考编码，
  //   显存开销远高于纯文生视频，任何卡都不能按无参考视频的帧数上限来跑：
  //     4070(12G) ≤141、5060ti(16G) ≤175、4060(8G) ≤124
  //   不带 ref_videos 时按步数档：4070 277/260/243、5060ti 338、4060 141
  // 超过 5060ti 上限 = 没有任何卡能跑 → 提交前直接拦下，避免又卡死在 0/4 Model Initializing。
  const frameErrors = [];
  {
    let videoSteps = 0;
    try { videoSteps = parseVideoSteps(promptObj); } catch { videoSteps = 0; }
    const refvid = hasRefVideoInput(promptObj);
    const lim4070 = h3MaxSegmentForInstance(promptObj, '4070', videoSteps);
    const lim5060 = h3MaxSegmentForInstance(promptObj, '5060ti', videoSteps);
    const lim4060 = h3MaxSegmentForInstance(promptObj, '4060', videoSteps);
    const over = [];
    for (const [nid, node] of Object.entries(promptObj)) {
      if (!node || typeof node !== 'object') continue;
      const ct = String(node.class_type || '');
      const v = Number((node.inputs || {}).length);
      if (ct === 'MiniMaxH3ReferenceToVideo' && Number.isFinite(v) && v > lim5060) {
        over.push({ node: nid, class_type: ct, length: v });
      }
    }
    if (over.length) {
      frameErrors.push({
        reason: `${videoSteps || '?'} 步档${refvid ? '（带 ref_videos 参考视频+参考图）' : ''}下单段帧数上限：`
              + `4070 ≤${lim4070}、5060ti ≤${lim5060}、4060 ≤${lim4060}；`
              + `本工作流有 ${over.length} 段超限（最大 ${Math.max(...over.map(x => x.length))} 帧），`
              + `任何显卡都会触发显存换页死锁/假死（实测 #329/#351/#380/#894/#951），`
              + `必须把每段缩短到 ≤${lim5060} 帧（5060ti）或 ≤${lim4070} 帧（4070）`,
        nodes: over.slice(0, 10),
      });
    }
  }
  return { ok: errors.length === 0 && missingNodes.length === 0 && typeErrors.length === 0
      && slotErrors.length === 0 && noOutput.length === 0 && missingFiles.length === 0
      && frameErrors.length === 0 && requiredMissing.length === 0 && apiNodeErrors.length === 0
      && badTopKeys.length === 0,
    errors, missing_nodes: missingNodes, type_errors: typeErrors, slot_errors: slotErrors,
    no_output: noOutput, missing_files: missingFiles, frame_errors: frameErrors,
    missing_required: requiredMissing, api_nodes: apiNodeErrors, bad_top_keys: badTopKeys,
    instance: inst, worker: rec.worker, sha256: rec.sha256, fetched_at: rec.fetched_at };
}
