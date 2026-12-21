// serv 端 ETA 计算测试（src/eta.js）
import { computeEta, enrichSnapshot } from '../src/eta.js';
let passed = 0, failed = 0;
function check(name, ok, detail = '') { if (ok) { passed++; console.log('  ok  ', name); } else { failed++; console.log('  FAIL', name, detail); } }
const base = { graph_steps: 120, graph_frames: 1356, segment_count: 6, video_work: true, frame_rate: 6.5, default_step_s: 44, live: {}, pending_phases: { 加载模型: 1 } };

// 1) 采样段切换：step 20→1，当前段只有 1 步 → 应使用上一段连续步速（~100s/步），不能落到 live rate 143
{
  const step_times = [14, 15, 16, 17, 18, 19, 20].map((s, i) => ({ step: s, at: 1000000 + i * 100000 }))
    .concat([{ step: 1, at: 1000000 + 7 * 100000 + 5000 }]); // 新段第 1 步（与上段间隔含换段开销）
  const raw = { ...base, current: { phase: '采样', sampler_index: 5, sampler_total: 6, step: 1, steps: 20, percent: 5 },
    step_times, live: { rate_s: 143, rate_stable: true }, task_start: 1900000 };
  const eta = computeEta(raw, 10000000);
  check('全过程平均步速≈100 秒/步（非 live 143）', Math.abs(eta.rate - 100) < 2, String(eta.rate));
  // 剩余帧 = (1 - (4+0.05)/6)*1356 ≈ 441 → 441*8.85 ≈ 3900s
  check('剩余时间合理（剩 39 步×100 秒≈3900s）', eta.eta_s > 3700 && eta.eta_s < 4100, String(eta.eta_s));
}
// 2) 新段已有 2 步（1→2）→ 优先当前段实测步速（2×100s = 100s/步）
{
  const step_times = [{ step: 20, at: 0 }, { step: 1, at: 500000 }, { step: 2, at: 600000 }];
  const raw = { ...base, current: { phase: '采样', sampler_index: 5, sampler_total: 6, step: 2, steps: 20, percent: 10 },
    step_times, live: { rate_s: 143 }, task_start: 1800000 };
  const eta = computeEta(raw, 10000000);
  check('当前段 2 步时全过程平均步速仍≈100 秒/步', Math.abs(eta.rate - 100) < 2, String(eta.rate));
}
// 3) 非采样阶段：pending 采样按剩余段比例（已完 5/6 → 剩 1/6 帧）
{
  const raw = { ...base, current: { phase: 'VAE 解码', sampler_index: 5, sampler_total: 6 }, step_times: [], live: {},
    pending_phases: { 采样: 1, 'VAE 解码': 1 }, task_start: 1 };
  const eta = computeEta(raw, 1000 + 1000);
  const samp = (eta.breakdown || []).find((b) => b.phase === '采样');
  check('非采样阶段剩余采样按 1/6 帧算（226/1356 帧）', !!samp && samp.detail.includes('226/1356') && samp.seconds === 880, JSON.stringify(samp));
}
// 4) overall_percent / task_elapsed_s（enrichSnapshot）
{
  const data = { comfy: [{ current: { phase: '采样', sampler_index: 3, sampler_total: 4, step: 5, steps: 20, percent: 25 }, eta_raw: { ...base, graph_steps: 80, graph_frames: 955, segment_count: 4,
    current: { phase: '采样', sampler_index: 3, sampler_total: 4, step: 5, steps: 20, percent: 25 }, step_times: [{ step: 3, at: 0 }, { step: 4, at: 100000 }, { step: 5, at: 200000 }], task_start: 1000 } }] };
  enrichSnapshot(data, 1000 + 100000);
  const c = data.comfy[0].current;
  check('overall_percent = (3-1+0.25)/4*100 = 56.3', Math.abs(c.overall_percent - 56.3) < 0.2, String(c.overall_percent));
  check('sampler_index/total 不变', c.sampler_index === 3 && c.sampler_total === 4);
}
// 5) 无采样信息：回退经验值（不崩、有 eta_end）
{
  const raw = { ...base, current: null, queue_running: true, step_times: [], live: {}, pending_phases: {}, task_start: 1 };
  const eta = computeEta(raw, 1000);
  check('无采样信息也有兜底 ETA', !!eta && eta.eta_s > 0 && eta.confidence === 'low', JSON.stringify(eta && { s: eta.eta_s, c: eta.confidence }));
}
// 6) worker 重启后 task_start 被重置得很新（模拟数据目录丢失）：
//    全过程平均只有 ~21 秒/步，但日志实测 107.57 秒/步 → 必须以实测为准，否则 ETA 乐观 5~15 倍
{
  const raw = { ...base, graph_steps: 80, graph_frames: 955, segment_count: 4,
    current: { phase: '采样', sampler_index: 2, sampler_total: 4, step: 14, steps: 20, percent: 70 },
    step_times: [], live: { rate_s: 107.57, rate_stable: false }, task_start: 1797843210397 };
  const eta = computeEta(raw, 1797843210397 + Math.round(12.1 * 60 * 1000));
  check('task_start 被重置时回退实测步速（ETA 不乐观 5 倍）',
    Math.abs(eta.rate - 107.57) < 0.5 && eta.eta_s > 4500,
    JSON.stringify({ rate: eta.rate, s: eta.eta_s }));
}
// 7) serv 侧权威输入：已运行时长用 opts.elapsedS（队列 claimed_at），阶段历史用 opts.phaseStats（serv 档案）
{
  const raw = { ...base, graph_steps: 80, graph_frames: 955, segment_count: 4,
    current: { phase: '采样', sampler_index: 2, sampler_total: 4, step: 14, steps: 20, percent: 70 },
    live: {}, task_start: 1, phase_stats: { 采样: { avg_step_s: 999 } } };
  const now = 1797843936633;
  const eta = computeEta(raw, now, { elapsedS: 3792, phaseStats: { 采样: { avg_step_s: 100 } } });
  // 已完成 34 步；3792 / 34 ≈ 111.53 秒/步
  check('opts.elapsedS 生效（用 serv 已运行时长，不用 raw.task_start）', Math.abs(eta.rate - 111.5) < 1.5, String(eta.rate));
  const eta2 = computeEta({ ...raw, current: { phase: '加载模型' }, pending_phases: { 加载模型: 1 } }, now,
    { elapsedS: 10, phaseStats: { 加载模型: { avg_s: 12 } } });
  check('opts.phaseStats 生效（忽略 raw.phase_stats 的本地值）',
    JSON.stringify(eta2.breakdown || []).includes('12.0'), JSON.stringify(eta2.breakdown));
}
console.log(`\n结果：${passed} 通过，${failed} 失败`);
if (failed) process.exit(1);
