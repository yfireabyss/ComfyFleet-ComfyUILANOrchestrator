/**
 * 监控聚合与历史存储。
 *
 * 架构：worker（跑在被监控机器上）→ serv（这里）→ web
 *
 * serv 做三件事：
 *   1. 定时拉各 worker 的 /metrics，拿到全量快照
 *   2. 把快照存成时序数据，供曲线图查询
 *   3. 把最新状态广播给前端（SSE）
 *
 * 时序存储分三层，避免内存爆掉：
 *   实时段  1 小时内   5 秒一帧
 *   短期    6 小时内   30 秒一帧
 *   中期    7 天内     5 分钟一帧
 * 每层的容量是固定的，满了就把上一层的点聚合进来再丢弃。
 */

import fs from 'node:fs';
import { enrichSnapshot } from './eta.js';
import path from 'node:path';

const HISTORY_DIR = process.env.CF_HISTORY_DIR || 'history';

/** 各层：名字、容量（点数）、聚合步长（秒） */
const TIERS = [
  { name: 'live', seconds: 5, capacity: 720 },        // 1 小时
  { name: 'short', seconds: 30, capacity: 720 },       // 6 小时
  { name: 'mid', seconds: 300, capacity: 2016 },       // 7 天
];

/** 从一帧里挑出要画曲线的数值。字段名保持扁平，方便前端取值。 */
function flatten(frame, machine) {
  const host = frame.host || {};
  const cpu = host.cpu || {};
  const mem = host.memory || {};
  const out = {
    t: frame.at,
    m: machine,
    cpu: cpu.total ?? null,
    mem: mem.percent ?? null,
    memUsed: mem.used_gb ?? null,
    boardTemp: host.temps?.max_c ?? null,
    proc: host.processes ?? null,
  };
  // GPU 逐卡：gpu0 / gpu1 …
  (frame.gpus || []).forEach((g, i) => {
    out[`g${i}Util`] = g.util_pct ?? null;
    out[`g${i}Temp`] = g.temp_c ?? null;
    out[`g${i}Power`] = g.power_w ?? null;
    // mem_pct 现在是显存占用率（已用 ÷ 总量）；
    // 旧数据没有这个字段时自己算一遍，别再拿带宽利用率当占用率。
    out[`g${i}Mem`] = g.mem_pct ?? (g.mem_total_mb
      ? Math.min(100, Math.max(0, (g.mem_used_mb / g.mem_total_mb) * 100))
      : null);
  });
  return out;
}

/** 一层的环形缓冲。满了就把点按步长聚合，交给上一层。 */
class Tier {
  constructor(spec, onOverflow) {
    this.spec = spec;
    this.points = [];
    this.onOverflow = onOverflow;
  }

  /** 写入一帧。返回 true 表示这帧被接受了。 */
  push(point, at) {
    // 同一时刻只留一帧
    const last = this.points[this.points.length - 1];
    if (last && at - last.t < this.spec.seconds * 1000) {
      last.v = point;
      return false;
    }
    this.points.push({ t: at, v: point });
    while (this.points.length > this.spec.capacity) {
      const old = this.points.shift();
      this.onOverflow(old);
    }
    return true;
  }

  /** 取最近 n 毫秒内的点。 */
  since(sinceMs) {
    return this.points.filter((p) => p.t >= sinceMs).map((p) => p.v);
  }

  /** 最近的点数。 */
  get size() {
    return this.points.length;
  }
}

export class MonitorStore {
  constructor({ machines = [], pollInterval = 3000 } = {}) {
    this.machines = machines;
    this.pollInterval = pollInterval;
    this.timer = null;

    /** worker 名 → 最新快照 */
    this.latest = new Map();
    /** worker 名 → 上次是否在线 */
    this.online = new Map();
    /** 每台机器的时序数据 */
    this.tiers = new Map();
    /** 落盘文件句柄缓存 */
    this.files = new Map();
    /** 每轮成功拉取后的回调（假死预警等分析） */
    this.onSnapshot = null;

    this.tiers.forEach(() => {});
    for (const name of machines.map((m) => m.name)) {
      this.tiers.set(name, this._makeTiers());
    }
  }

  /** 建一台机器的三层缓冲。溢出时从高层往低层传。 */
  _makeTiers() {
    const chain = [];
    for (const spec of TIERS) {
      const tier = new Tier(spec, (old) => {
        // 溢出时交给更高一层（更粗粒度）保存
        const idx = TIERS.indexOf(spec);
        const next = chain[idx + 1];
        if (next) next.push(old.v, old.t);
      });
      chain.push(tier);
    }
    return chain;
  }

  /** 设置要监控的机器列表。 */
  setMachines(machines) {
    this.machines = machines;
    for (const m of machines) {
      if (!this.tiers.has(m.name)) this.tiers.set(m.name, this._makeTiers());
    }
    // 移除已经不存在的机器
    for (const name of [...this.tiers.keys()]) {
      if (!machines.some((m) => m.name === name)) {
        this.tiers.delete(name);
        this.latest.delete(name);
      }
    }
  }

  /** 拉一台 worker 的指标。 */
  async pollOne(machine) {
    const started = Date.now();
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), machine.timeout || 8000);
      // 配置里通常只写主机地址，指标在 /metrics
      const url = /\/(metrics|health)$/.test(machine.url) ? machine.url : `${machine.url.replace(/\/$/, '')}/metrics`;
      const resp = await fetch(url, { signal: controller.signal });
      clearTimeout(timer);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      data.name = machine.name;
      data.workerLabel = machine.label || machine.name;
      data.latencyMs = Date.now() - started;
      // ETA 预测统一在 serv 端计算（worker 只发 eta_raw 原始采集数据）
      try { enrichSnapshot(data); } catch { /* 忽略 */ }
      this.latest.set(machine.name, data);
      this.online.set(machine.name, true);
      this._record(machine.name, data);
      try { if (this.onSnapshot) this.onSnapshot(machine.name, data); } catch { /* 忽略 */ }
      return data;
    } catch (err) {
      this.online.set(machine.name, false);
      const prev = this.latest.get(machine.name);
      if (prev) {
        prev.offline = true;
        prev.offlineSince = prev.offlineSince || Date.now();
        prev.error = err.message;
      } else {
        this.latest.set(machine.name, {
          name: machine.name,
          workerLabel: machine.label || machine.name,
          offline: true,
          error: err.message,
          latencyMs: Date.now() - started,
          at: Date.now(),
        });
      }
      return this.latest.get(machine.name);
    }
  }

  /** 拉全部 worker。 */
  async pollAll() {
    const results = await Promise.all(this.machines.map((m) => this.pollOne(m)));
    return results;
  }

  /** 把一帧写进时序缓冲并落盘。 */
  _record(machine, frame) {
    const chain = this.tiers.get(machine);
    if (!chain) return;
    const point = flatten(frame, machine);
    chain[0].push(point, frame.at);
    this._persist(machine, frame.at, point);
  }

  /** 落盘：按天分文件，一行一帧。 */
  _persist(machine, at, point) {
    try {
      const day = new Date(at).toISOString().slice(0, 10);
      const file = path.join(HISTORY_DIR, `frames-${day}.jsonl`);
      fs.mkdirSync(HISTORY_DIR, { recursive: true });
      fs.appendFileSync(file, `${JSON.stringify(point)}\n`, 'utf8');
    } catch {
      /* 落盘失败不该影响实时监控 */
    }
  }

  /** 取某台机器最近 n 分钟的曲线点。 */
  series(machine, minutes = 60) {
    const chain = this.tiers.get(machine);
    if (!chain) return [];
    const since = Date.now() - minutes * 60 * 1000;
    // 从最细的一层开始往后找，找到有数据的层
    for (const tier of chain) {
      const points = tier.since(since);
      if (points.length) return points;
    }
    return [];
  }

  /**
   * 一台机器的摘要 —— 列表接口用，比完整快照小得多。
   * 只要概览信息的话别拉完整快照。
   */
  summary(machine) {
    const data = this.latest.get(machine.name) || {};
    const host = data.host || {};
    const gpus = data.gpus || [];
    const comfy = data.comfy || [];
    let running = 0;
    let queued = 0;
    for (const c of comfy) {
      running += c.queue_running?.length || 0;
      queued += c.queue_pending?.length || 0;
    }
    return {
      name: machine.name,
      label: machine.label || machine.name,
      online: this.online.get(machine.name) !== false,
      at: data.at || null,
      latency_ms: data.latencyMs ?? null,
      error: data.error || null,
      hostname: host.hostname || null,
      os: host.os || null,
      cpu_percent: host.cpu?.total ?? null,
      cpu_cores: host.cpu?.cores || [],
      memory_percent: host.memory?.percent ?? null,
      memory_used_gb: host.memory?.used_gb ?? null,
      memory_total_gb: host.memory?.total_gb ?? null,
      temperature_c: host.temps?.max_c ?? null,
      gpus: gpus.map((g) => ({
        index: g.index, name: g.name, temp_c: g.temp_c,
        util_pct: g.util_pct, mem_pct: g.mem_pct,
        mem_used_mb: g.mem_used_mb, mem_total_mb: g.mem_total_mb,
        power_w: g.power_w, power_limit_w: g.power_limit_w,
        clock_sm_mhz: g.clock_sm_mhz, fan_pct: g.fan_pct,
        // 外部渲染进程（Blender）占卡的情况：进程表 + 是否在渲染
        procs: g.procs || [],
        external_busy: !!g.external_busy,
        external_busy_reason: g.external_busy_reason || '',
        external_busy_pids: g.external_busy_pids || [],
      })),
      // 字段名要和完整快照（/api/machines/:name）保持一致 ——
      // 前端会把摘要与完整快照合并，如果两边字段名不同，
      // 完整快照请求失败时会静默退化成读不到队列数（显示 0）。
      comfy: comfy.map((c) => ({
        name: c.name, online: c.online,
        // 显卡被外部渲染进程（Blender）占用 → 队列空着也不能派活
        gpu_busy: !!c.gpu_busy,
        gpu_busy_reason: c.gpu_busy_reason || '',
        gpu_busy_pids: c.gpu_busy_pids || [],
        queue_running: c.queue_running || [],
        queue_pending: c.queue_pending || [],
        // 兼容旧字段
        running: c.queue_running?.length || 0,
        pending: c.queue_pending?.length || 0,
        phase: c.current?.phase || null,
        eta_s: c.eta?.eta_s ?? null,
      })),
      running_tasks: running,
      queued_tasks: queued,
    };
  }

  /** 全部机器的最新快照。 */
  snapshot() {
    return {
      at: Date.now(),
      machines: this.machines.map((m) => {
        const data = this.latest.get(m.name);
        return {
          ...(data || { name: m.name, workerLabel: m.label || m.name }),
          online: this.online.get(m.name) !== false,
        };
      }),
    };
  }

  start(onPoll) {
    if (this.timer) return;
    const loop = async () => {
      await this.pollAll();
      if (onPoll) onPoll(this.snapshot());
      this.timer = setTimeout(loop, this.pollInterval);
    };
    loop();
  }

  stop() {
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
  }
}
