/**
 * ComfyUI 假死预警（serv 侧，读 worker 轮询到的快照）。
 *
 * 判据（实测经验）：正常满载采样时 GPU 功耗接近 TDP（limit 的 70%~100%）；
 * 若「GPU 核心利用率高（≥85%）+ 显存占用高（≥50%）+ 整卡功耗异常低
 * （≤ limit 的 25%）」持续 N 次轮询（默认 10 次 ≈ 30 秒），判定疑似假死。
 * 没有在跑的任务（current 为空）时不判 —— 空闲低功耗是正常的。
 *
 * 每次假死记一条 alert（comfy_hang_alerts）：开始时间、恢复时间、当时的
 * GPU 指标、实例/prompt 信息；同一 GPU 一次连续假死只记一条。
 */
import * as taskStore from './store.js';

/** 阈值每次判定时读取（便于测试/运行时调参）：占用≥85% + 显存≥50% + 功耗≤25%×limit 持续 10 次轮询 */
function cfg() {
  return {
    utilMin: Number(process.env.CF_HANG_UTIL) || 85,
    memMin: Number(process.env.CF_HANG_MEM) || 50,
    powerRatio: Number(process.env.CF_HANG_POWER_RATIO) || 0.25,
    samples: Number(process.env.CF_HANG_SAMPLES) || 10,
  };
}

export class HangWatcher {
  constructor({ store = taskStore } = {}) {
    this.store = store;
    /** `${worker}:${gpu}` → { streak, alertId } */
    this.state = new Map();
  }

  async onSnapshot(worker, data) {
    const gpus = data?.gpus || [];
    const comfy = data?.comfy || [];
    const activeTask = comfy.find((c) => c && c.current && c.current.prompt_id) || null;
    const { utilMin, memMin, powerRatio, samples } = cfg();
    const now = Date.now();
    for (const g of gpus) {
      const key = `${worker}:${g.index ?? g.name}`;
      const util = Number(g.util_pct);
      const mem = Number(g.mem_pct);
      const power = Number(g.power_w);
      const limit = Number(g.power_limit_w);
      const usable = !!activeTask && Number.isFinite(util) && Number.isFinite(mem)
        && Number.isFinite(power) && Number.isFinite(limit) && limit > 0;
      const bad = usable && util >= utilMin && mem >= memMin && power <= limit * powerRatio;
      const st = this.state.get(key) || { streak: 0, alertId: 0 };
      if (bad) {
        st.streak += 1;
        if (!st.alertId && st.streak >= samples) {
          try {
            st.alertId = await this.store.createHangAlert({
              worker,
              gpu_index: g.index ?? null,
              gpu_name: g.name || '',
              instance: activeTask.name || '',
              prompt_id: String(activeTask.current?.prompt_id || ''),
              util_pct: util, mem_pct: mem, power_w: power, power_limit_w: limit, at: now,
              detail: `GPU ${util}% / 显存 ${mem}% 但功耗 ${power}/${limit}W（≤${Math.round(powerRatio * 100)}%）持续 ${st.streak} 次轮询`,
            });
          } catch { /* 库不可用就下次再试 */ }
        } else if (st.alertId) {
          await this.store.touchHangAlert(st.alertId, { util_pct: util, mem_pct: mem, power_w: power, at: now })
            .catch(() => {});
        }
      } else if (st.streak || st.alertId) {
        st.streak = 0;
        if (st.alertId) {
          await this.store.closeHangAlert(st.alertId, now).catch(() => {});
          st.alertId = 0;
        }
      }
      this.state.set(key, st);
    }
  }
}
