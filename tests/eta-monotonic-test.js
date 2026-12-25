// ETA 全程平均口径：最后几步变慢不能让预计完成时间一遍遍往后移（#591 误撤回根因）
import { computeEta } from '../src/eta.js';
let passed = 0, failed = 0; const failures = [];
function check(name, ok, detail='') {
  if (ok) { passed++; console.log('  ok  ', name); }
  else { failed++; failures.push(name); console.log('  FAIL', name, detail); }
}
const base = { graph_steps: 120, graph_frames: 124, segment_count: 1, video_work: true,
  default_step_s: 44, live: {}, pending_phases: {} };
// 12 步 × 100s/步 = 1200s 总采样；step 逐步推进，live.rate_s 最后一步突然飙到 500（瞬时抖动）
let prev = Infinity;
let monotonic = true;
for (const step of [1, 4, 8, 11, 12]) {
  const elapsed = step * 100;
  const raw = { ...base, current: { phase: '采样', sampler_index: 1, sampler_total: 1, step, steps: 12, percent: step/12*100 },
    live: step >= 11 ? { rate_s: 500, rate_stable: true } : {}, task_start: 1 };
  const eta = computeEta(raw, 1000 + elapsed * 1000, { elapsedS: elapsed });
  console.log(`  step=${step} elapsed=${elapsed}s eta_s=${eta.eta_s} rate=${eta.rate} basis=${eta.basis}`);
  if (eta.eta_s > prev + 30) monotonic = false;
  prev = eta.eta_s;
}
check('全程平均口径下 ETA 单调不后移（最后一步瞬时抖动不影响）', monotonic, '');
check('basis 写全程平均', computeEta({ ...base, current: { phase: '采样', sampler_index: 1, sampler_total: 1, step: 11, steps: 12, percent: 92 }, live: { rate_s: 500 }, task_start: 1 }, 1000 + 1100*1000, { elapsedS: 1100 }).basis.includes('全程平均'), '');
console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if (failed) { console.log(failures.join('\n')); process.exit(1); }
