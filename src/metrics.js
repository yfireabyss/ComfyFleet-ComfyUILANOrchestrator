/**
 * 指标采集与短期趋势。
 *
 * ComfyUI 只暴露「此刻」的 /system_stats，没有历史。看板上要回答「显存是不是一直在涨」
 * 「这台机器今天卡过几次」这类问题，就得自己按固定间隔采样并留存一段时间。
 *
 * 设计取舍：
 * - 只在内存里保留最近 N 个采样点（默认 7 天 / 5 分钟一个点 = 2016 点/机器），
 *   不落盘。指标是高频易变的观测数据，落盘收益低、写放大明显；
 *   真正需要长期留存的是任务历史，那在 history.js 里单独做。
 * - 采样失败不清空旧数据，只在点上记 online:false，这样断线在趋势里是可见的。
 */

/** 采样间隔：5 分钟。 */
const SAMPLE_INTERVAL_MS = 5 * 60 * 1000;
/** 保留时长：7 天。 */
const RETENTION_MS = 7 * 24 * 60 * 60 * 1000;
/** 每台机器最多保留的点数，兜住异常情况下的内存增长。 */
const MAX_POINTS = Math.ceil(RETENTION_MS / SAMPLE_INTERVAL_MS) + 10;

export class MetricsStore {
  /**
   * @param {object} options
   * @param {() => object[]} options.machines 返回当前机器列表（含 client）
   * @param {(msg: string) => void} [options.log]
   * @param {number} [options.intervalMs]
   */
  constructor({ machines, log = () => {}, intervalMs = SAMPLE_INTERVAL_MS }) {
    this.machines = machines;
    this.log = log;
    this.intervalMs = intervalMs;
    /** machine name -> 采样点数组，按时间升序 */
    this.series = new Map();
    this.timer = null;
  }

  start() {
    if (this.timer) return;
    // 启动时先采一次，看板立刻有数据，不用等第一个周期
    this.sample().catch(() => {});
    this.timer = setInterval(() => this.sample().catch(() => {}), this.intervalMs);
    // 采样定时器不该拖住进程退出
    if (typeof this.timer.unref === 'function') this.timer.unref();
  }

  stop() {
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
  }

  /** 采一轮：对每台机器取一次 /system_stats。失败的机器也记一个点（online:false）。 */
  async sample() {
    const list = this.machines() || [];
    const at = Date.now();
    for (const machine of list) {
      const name = machine.name;
      let point;
      try {
        const info = await machine.client.ping();
        point = {
          at,
          online: true,
          vramFreeGb: info.vramFreeGb,
          vramTotalGb: info.vramTotalGb,
          queue: info.queue,
        };
      } catch (err) {
        point = { at, online: false, error: err.message };
      }
      this.push(name, point);
    }
    this.prune(at);
  }

  push(name, point) {
    let list = this.series.get(name);
    if (!list) {
      list = [];
      this.series.set(name, list);
    }
    list.push(point);
    if (list.length > MAX_POINTS) list.splice(0, list.length - MAX_POINTS);
  }

  /** 丢掉超过保留期的点。 */
  prune(now = Date.now()) {
    const cutoff = now - RETENTION_MS;
    for (const [name, list] of this.series) {
      let drop = 0;
      while (drop < list.length && list[drop].at < cutoff) drop += 1;
      if (drop) list.splice(0, drop);
      if (!list.length) this.series.delete(name);
    }
  }

  /**
   * 取一台机器的趋势。
   * @param {string} name
   * @param {number} [minutes] 只取最近多少分钟，默认全部保留期
   */
  get(name, minutes) {
    const list = this.series.get(name) || [];
    if (!minutes) return list;
    const cutoff = Date.now() - minutes * 60 * 1000;
    return list.filter((p) => p.at >= cutoff);
  }

  /** 所有机器的摘要：最新点 + 断线次数 + 显存最低值。 */
  summary() {
    const out = [];
    for (const [name, list] of this.series) {
      if (!list.length) continue;
      const latest = list[list.length - 1];
      const offline = list.filter((p) => !p.online).length;
      const onlinePoints = list.filter((p) => p.online);
      const minFree = onlinePoints.length
        ? Math.min(...onlinePoints.map((p) => p.vramFreeGb))
        : null;
      const peakQueue = onlinePoints.length
        ? Math.max(...onlinePoints.map((p) => p.queue || 0))
        : null;
      out.push({
        name,
        points: list.length,
        latest,
        offlineSamples: offline,
        vramFreeMinGb: minFree,
        queuePeak: peakQueue,
        since: list[0].at,
      });
    }
    return out;
  }
}
