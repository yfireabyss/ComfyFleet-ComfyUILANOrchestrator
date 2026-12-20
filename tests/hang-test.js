/**
 * 假死预警判定测试（src/hang.js）。
 * 规则：有任务在跑 + GPU 占用≥85% + 显存≥50% + 功耗≤limit*25% 连续 N 次 → 记一条 alert；
 * 恢复后关闭；同一段连续假死只记一条；没有任务时不判（空闲低功耗正常）。
 */
import { HangWatcher } from '../src/hang.js';

let pass = 0; let fail = 0;
function check(name, cond, detail = '') {
  if (cond) { pass += 1; console.log('  ok  ', name); }
  else { fail += 1; console.log('  FAIL', name, detail); }
}

function fakeStore() {
  let nextId = 1;
  const alerts = [];
  return {
    alerts,
    async createHangAlert(a) {
      const id = nextId++;
      alerts.push({ id, ...a, active: true, ended_at: 0, last_seen_at: a.at || 0 });
      return id;
    },
    async touchHangAlert(id, m) {
      const a = alerts.find((x) => x.id === id);
      if (a) { a.ended_at = a.ended_at; a.last_seen_at = m.at || a.last_seen_at; }
    },
    async closeHangAlert(id, at) {
      const a = alerts.find((x) => x.id === id);
      if (a) { a.active = false; a.ended_at = at; }
    },
  };
}

const COMFY_TASK = { name: '4070', current: { prompt_id: 'p-1', phase: '采样' } };
function snap({ util = 100, mem = 90, power = 20, limit = 200, task = true } = {}) {
  return {
    gpus: [{ index: 0, name: 'NVIDIA GeForce RTX 4070', util_pct: util, mem_pct: mem, power_w: power, power_limit_w: limit }],
    comfy: task ? [COMFY_TASK] : [{ name: '4070', current: null }],
  };
}

// 用环境变量把判定样本数调小到 3
process.env.CF_HANG_SAMPLES = '3';
const { HangWatcher: HW } = await import('../src/hang.js?t=' + Date.now());

async function main() {
  console.log('【一】连续假死 N 次 → 记一条 alert，恢复后关闭');
  {
    const store = fakeStore();
    const w = new HangWatcher({ store });
    for (let i = 0; i < 3; i += 1) await w.onSnapshot('10600', snap());
    check('达到样本数后创建 1 条 alert', store.alerts.length === 1, `got ${store.alerts.length}`);
    check('alert 带实例与 prompt', store.alerts[0]?.instance === '4070' && store.alerts[0]?.prompt_id === 'p-1', JSON.stringify(store.alerts[0]));
    check('alert 处于 active', store.alerts[0]?.active === true);
    for (let i = 0; i < 5; i += 1) await w.onSnapshot('10600', snap());
    check('同一段假死仍只有 1 条', store.alerts.length === 1, `got ${store.alerts.length}`);
    await w.onSnapshot('10600', snap({ power: 190 }));
    check('功耗恢复正常后 alert 关闭', store.alerts[0]?.active === false);
    check('结束时间已记录', store.alerts[0]?.ended_at > 0);
  }

  console.log('【二】没有任务时不判假死（空闲低功耗正常）');
  {
    const store = fakeStore();
    const w = new HangWatcher({ store });
    for (let i = 0; i < 5; i += 1) await w.onSnapshot('10600', snap({ task: false }));
    check('空闲不创建 alert', store.alerts.length === 0, `got ${store.alerts.length}`);
  }

  console.log('【三】短暂抖动不到样本数不记');
  {
    const store = fakeStore();
    const w = new HangWatcher({ store });
    await w.onSnapshot('10600', snap());
    await w.onSnapshot('10600', snap());
    await w.onSnapshot('10600', snap({ util: 10, power: 30 }));
    for (let i = 0; i < 3; i += 1) await w.onSnapshot('10600', snap());
    check('中断后重新计数达到样本数 → 1 条', store.alerts.length === 1, `got ${store.alerts.length}`);
  }

  console.log(`\n═══ 结果：${pass} 通过，${fail} 失败 ═══`);
  process.exit(fail ? 1 : 0);
}
main();
