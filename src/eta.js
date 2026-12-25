/**
 * serv 端 ETA 预测（worker 只采集原始数据：eta_raw）。
 * 视频按帧 / 图片按步 / 阶段历史均值 / 经验先验；多采样节点按「(当前段-1+当前段比例)/总段数」算总体进度。
 */
const DEFAULTS = { 加载模型: 8.0, 编码提示词: 2.0, 'VAE 解码': 3.0, 保存输出: 1.0 };
const OTHER = 1.0;
const SEG_FACTOR = 0.10;

function num(v, d = 0) { const n = Number(v); return Number.isFinite(n) ? n : d; }
function isSamplerType(ct) { ct = String(ct || ''); return !!ct && !ct.startsWith('KSamplerSelect') && /^(KSampler|SamplerCustom|KSamplerAdvanced)/.test(ct); }

/**
 * 计算 ETA。
 * 数据来源约定（serv 端权威数据优先）：
 *   - opts.elapsedS：已运行秒数（serv 队列任务的 claimed_at，与看板「已运行」同口径）
 *   - opts.phaseStats：各阶段历史均值（serv tasks 表档案汇总，不读 worker 本地文件）
 *   - 未传 opts 时退回 raw 里的字段（兼容旧快照 / 单测）
 */
export function computeEta(raw, nowMs, opts = {}) {
  if (!raw) return null;
  const now = num(nowMs, Date.now());
  const cur = raw.current || null;
  const curPhase = cur ? (cur.phase || null) : null;
  const phaseStats = opts.phaseStats !== undefined ? (opts.phaseStats || {}) : (raw.phase_stats || {});
  const taskStart = num(raw.task_start, 0) || now;
  const _elapsedOpt = Number(opts.elapsedS);
  let elapsedS = Number.isFinite(_elapsedOpt) && _elapsedOpt >= 0
    ? Math.round(_elapsedOpt)
    : Math.max(0, Math.round((now - taskStart) / 1000));
  const phaseStarted = num(raw.phase_started, 0) || taskStart;
  const pendingPhases = raw.pending_phases || {};
  const pendingCount = Object.values(pendingPhases).reduce((a, b) => a + num(b), 0);
  const graphSteps = num(raw.graph_steps, 0);
  const graphFrames = num(raw.graph_frames, 0);
  const segCount = Math.max(1, num(raw.segment_count, 1));
  const videoWork = !!raw.video_work;
  let stepRate = null, stepSrc = '', rateConf = 'low';

  // 本次采样的段数/步数（通用，不写死段数；来自 current.sampler_total/steps 或任务图统计）
  const _stotGuess = Math.max(1, num(cur && cur.sampler_total, 0) || Math.max(1, num(raw.segment_count, 1)));
  let _curSteps = num(cur && cur.total_steps, 0) > 0 ? num(cur.total_steps) : ((cur && num(cur.steps) > 0) ? num(cur.steps) : (graphSteps > 0 ? graphSteps / _stotGuess : 0));
  const _sidxGuess = Math.max(1, num(cur && cur.sampler_index, 1));
  let _stepNow = cur ? (num(cur.total_steps, 0) > 0 && cur.cur_step !== null && cur.cur_step !== undefined ? num(cur.cur_step, 0) : num(cur.step, 0)) : 0;
  // 兜底：worker 旧数据把帧数当步数（如 1066/1066 vs 20 步）时按比例换算
  if (graphSteps > 0 && _curSteps > graphSteps && Number.isFinite(_stepNow)) {
    const fr = Math.min(1, Math.max(0, _stepNow / _curSteps));
    _curSteps = graphSteps;
    _stepNow = fr * graphSteps;
  }
  const _fracNow = (_curSteps > 0) ? Math.min(1, Math.max(0, _stepNow / _curSteps)) : (cur && Number.isFinite(num(cur.percent, NaN)) ? Math.min(1, Math.max(0, num(cur.percent, 0) / 100)) : 0);
  const _doneSteps = Math.max(0, (_sidxGuess - 1) * _curSteps + _stepNow);
  const _elapsedAll = elapsedS > 0 ? elapsedS : 0;
  // 全过程平均步速：已运行总时间 ÷ 已完成总步数（覆盖全程，换段/单步抖动不影响，最稳）
  const _inSampling = !!(cur && (cur.phase === '采样' || isSamplerType(cur.class_type)) && _stepNow > 0);
  if (_inSampling && _doneSteps >= 1 && _elapsedAll > 0) {
    stepRate = _elapsedAll / _doneSteps;
    stepSrc = '全过程平均';
    rateConf = 'high';
  }

  const live = raw.live || {};
  // ⚠ 全程平均口径（2026-12-25 定，硬约束）：剩余时间**永远**按全程平均步速
  // （已用总时间 ÷ 已完成总步数）估算，绝不用窗口瞬时步速 live.rate_s 替换，
  // 避免最后几步抖动导致 ETA 一遍遍往后移、让 agent 误判假死撤回快完成的 #591。
  // live.rate_s 唯一用途：当 elapsedS 明显被截断（worker 重启丢 task_start）时，
  // 用「已完成步数 × 日志实测步速」修复已用总时间，再照常走全程平均公式。
  // 判据：elapsedS < 已完成步数 × 经验下限步速（默认 44s/步）→ 已用时不可信。
  const _empFloor = num(raw.default_step_s, 44) || 44;
  if (stepSrc === '全过程平均' && num(live.rate_s) > 0
      && _doneSteps > 0 && elapsedS < _doneSteps * _empFloor * 0.8) {
    const repaired = Math.round(_doneSteps * num(live.rate_s));
    if (repaired > elapsedS) {
      elapsedS = repaired;
      stepRate = num(live.rate_s);
      stepSrc = '全程平均（重启修正已用时）';
      rateConf = 'high';
    }
  }
  if (!stepRate) { const hr = num((phaseStats['采样'] || {}).avg_step_s, 0); if (hr > 0) { stepRate = hr; stepSrc = '历史平均步速'; rateConf = 'medium'; } }
  let _rateMeasured = false;
  if (stepRate && stepSrc === '全过程平均') _rateMeasured = true;
  if (!stepRate) { stepRate = num(raw.default_step_s, 44) || 44; stepSrc = '经验步速'; }
  if (stepSrc === '实测步速（日志）' || stepSrc === '历史平均步速') _rateMeasured = true;
  if (stepSrc === '全程平均（重启修正已用时）') _rateMeasured = true;

  const breakdown = [];
  let totalLeft = 0, liveSamplingUsed = false, rate = null, sawSampling = false;

  function samplingCurrent() {
    let steps = num(cur && cur.total_steps, 0) > 0 ? num(cur.total_steps) : num(cur && cur.steps, 0);
    let step = num(cur && cur.total_steps, 0) > 0 && cur.cur_step !== null && cur.cur_step !== undefined ? num(cur.cur_step, NaN) : num(cur && cur.step, NaN);
    const pct = num(cur && cur.percent, NaN);
    if (graphSteps > 0 && steps > graphSteps && Number.isFinite(step)) {
      const fr = Math.min(1, Math.max(0, step / steps));
      steps = graphSteps;
      step = fr * graphSteps;
    }
    let frac = 0;
    if (steps > 0 && Number.isFinite(step)) frac = Math.min(1, Math.max(0, step / steps));
    else if (Number.isFinite(pct)) frac = Math.min(1, Math.max(0, pct / 100));
    const sidx = Math.max(1, num(cur && cur.sampler_index, 1));
    const stot = Math.max(1, num(cur && cur.sampler_total, 1));
    if (videoWork && graphFrames && graphSteps > 0) {
      const measured = _rateMeasured;
      if (measured) liveSamplingUsed = true;
      if (measured && steps > 0 && stot > 0) {
        // ⚠ 全程平均口径：总预估采样时长 = 全程平均步速 × 总采样步数；
        // 剩余 = 总预估 - 已运行（扣掉开头加载/编码等前置开销，用全程平均推算整体节奏），
        // 绝不用「最后几步的瞬时速度」反复后移 ETA。
        const totalSteps = steps * stot;
        const doneSteps = (sidx - 1) * steps + frac * steps;
        const remainSteps = Math.max(0, totalSteps - doneSteps);
        // 全程平均：按已完成步数×平均步速估出总耗时，剩余 = 总耗时 - 已运行；
        // 逐步推进时该值单调减少（不会因最后一步变慢而不断后移）。
        const totalEst = totalSteps * stepRate;
        const left = stepSrc === '全程平均（重启修正已用时）'
          ? Math.max(0, totalSteps - doneSteps) * stepRate
          : Math.max(Math.min(remainSteps, Math.max(1, steps * 0.1)) * stepRate, totalEst - elapsedS);
        totalLeft += left; rate = Math.round(stepRate * 100) / 100;
        breakdown.push({ phase: '采样', kind: 'current',
          detail: `全程平均 ${stepRate.toFixed(1)} 秒/步 × 总 ${totalSteps.toFixed(0)} 步 − 已用 ${elapsedS}s（${stepSrc}）`,
          seconds: Math.round(left * 10) / 10 });
      } else {
        // 无实测步速：按「步速 × 整条工作流步数 ÷ 总帧数」折算每帧耗时（不再读 worker 本地历史帧率）
        const perFrame = stepRate * graphSteps / graphFrames;
        const doneFrames = Math.min(graphFrames, ((sidx - 1) + frac) / stot * graphFrames);
        const left = Math.max(0, (graphFrames - doneFrames) * perFrame);
        totalLeft += left; rate = Math.round(perFrame * 1000) / 1000;
        breakdown.push({ phase: '采样', kind: 'current', detail: `剩 ${Math.round(graphFrames - doneFrames)}/${graphFrames} 帧 × ${perFrame.toFixed(2)} 秒/帧（按${stepSrc}折算）`, seconds: Math.round(left * 10) / 10 });
      }
    } else {
      const totalSteps = steps > 0 ? steps : (graphSteps || num(raw.total_steps, 0));
      const done = steps > 0 && Number.isFinite(step) ? step : frac * totalSteps;
      const left = Math.max(0, (totalSteps - done) * stepRate);
      totalLeft += left; rate = Math.round(stepRate * 1000) / 1000;
      breakdown.push({ phase: '采样', kind: 'current', detail: `剩 ${Math.max(0, Math.round(totalSteps - done))}/${totalSteps} 步 × ${stepRate.toFixed(2)} 秒/步（${stepSrc}）`, seconds: Math.round(left * 10) / 10 });
    }
    sawSampling = true;
  }

  if (curPhase === '采样' || (cur && isSamplerType(cur.class_type))) samplingCurrent();
  else if (curPhase) {
    const stat = phaseStats[curPhase];
    const budget = (stat && num(stat.avg_s) > 0) ? num(stat.avg_s) : DEFAULTS[curPhase];
    if (budget !== undefined) {
      const spent = Math.max(0, (now - phaseStarted) / 1000);
      const left = Math.max(0, budget - spent);
      totalLeft += left;
      breakdown.push({ phase: curPhase, kind: 'current', detail: `该阶段${stat && num(stat.avg_s) > 0 ? '历史平均' : '经验值'} ${num(budget).toFixed(1)} 秒（已用 ${Math.round(spent)} 秒）`, seconds: Math.round(left * 10) / 10 });
    }
  }

  for (const phase of Object.keys(pendingPhases)) {
    const count = num(pendingPhases[phase], 0);
    if (!count) continue;
    if (phase === '采样') {
      if (sawSampling) continue;
      // 当前不是采样节点：按「已完成第几个采样节点」算剩余段比例
      const csidx = Math.max(0, num(cur && cur.sampler_index, 0));
      const cstot = Math.max(0, num(cur && cur.sampler_total, 0));
      const remFrac = (csidx > 0 && cstot > 0) ? Math.max(0, (cstot - csidx) / cstot) : 1;
      if (remFrac <= 0) continue;
      if (videoWork && graphFrames && graphSteps > 0) {
        const perFrame = stepRate * graphSteps / graphFrames;
        const left = graphFrames * remFrac * perFrame;
        totalLeft += left;
        breakdown.push({ phase, kind: 'pending', detail: `剩 ${Math.round(graphFrames * remFrac)}/${graphFrames} 帧 × ${perFrame.toFixed(2)} 秒/帧`, seconds: Math.round(left * 10) / 10 });
        continue;
      }
      const totalSteps = graphSteps || num(raw.total_steps, 0);
      if (totalSteps) { const left = totalSteps * remFrac * stepRate; totalLeft += left; breakdown.push({ phase, kind: 'pending', detail: `剩 ${Math.round(totalSteps * remFrac)}/${totalSteps} 步 × ${stepRate.toFixed(2)} 秒/步（${stepSrc}）`, seconds: Math.round(left * 10) / 10 }); continue; }
    }
    const stat = phaseStats[phase];
    let left, detail;
    if (stat && num(stat.avg_s) > 0) { left = num(stat.avg_s); detail = `该阶段历史平均 ${num(stat.avg_s).toFixed(1)} 秒（${count} 个节点）`; }
    else if (DEFAULTS[phase] !== undefined) { left = DEFAULTS[phase]; detail = `该阶段经验值 ${left.toFixed(1)} 秒（${count} 个节点）`; }
    else { left = OTHER * count; detail = `${count} 个节点 × 粗算 ${OTHER.toFixed(1)} 秒`; }
    totalLeft += left;
    breakdown.push({ phase, kind: 'pending', detail, seconds: Math.round(left * 10) / 10 });
  }

  const phaseConf = Object.keys(phaseStats).length ? 'medium' : 'low';
  let confidence = liveSamplingUsed ? 'high' : (sawSampling ? rateConf : phaseConf);
  if (confidence === 'high' && rateConf !== 'high' && sawSampling && !liveSamplingUsed) confidence = rateConf;
  let basis;
  if (sawSampling && videoWork && graphFrames) basis = liveSamplingUsed ? `按全程平均时间推算（${stepSrc}，${graphFrames} 帧）` : `按总帧数推算（${graphFrames} 帧，全程平均折算）`;
  else if (sawSampling) basis = `按${stepSrc}推算`;
  else if (Object.keys(phaseStats).length) basis = '按各阶段历史耗时逐段估算';
  else basis = '按经验值粗略估算';
  let left = Math.round(totalLeft);
  if (!breakdown.length) {
    left = Math.round(DEFAULTS['加载模型'] * 4 + (num(raw.total_steps, 0) || graphSteps) * stepRate + DEFAULTS['VAE 解码'] * 4);
    basis = '按经验值粗略估算'; confidence = 'low';
  }
  return { eta_end: now + left * 1000, eta_s: left, confidence, basis, remaining_nodes: pendingCount, rate,
    elapsed_s: elapsedS, task_elapsed_s: elapsedS, breakdown };
}

export function enrichSnapshot(data) {
  if (!data || !Array.isArray(data.comfy)) return data;
  const now = Date.now();
  for (const c of data.comfy) {
    if (!c || !c.eta_raw) continue;
    const eta = computeEta(c.eta_raw, now);
    if (eta) { c.eta = eta; if (c.current) c.current.task_elapsed_s = eta.task_elapsed_s; }
    if (c.current) {
      // 总体进度（跨全部采样节点）：((当前第几段-1) + 当前段比例) / 总段数
      const cur = c.current;
      const stot = num(cur.sampler_total, 0), sidx = num(cur.sampler_index, 0);
      if (stot > 0 && sidx > 0) {
        const steps = num(cur.steps, 0), step = num(cur.step, NaN);
        let frac = 0;
        if (steps > 0 && Number.isFinite(step)) frac = Math.min(1, Math.max(0, step / steps));
        else if (Number.isFinite(num(cur.percent, NaN))) frac = Math.min(1, Math.max(0, num(cur.percent, 0) / 100));
        cur.overall_percent = Math.round(((sidx - 1) + frac) / stot * 1000) / 10;
      }
    }
  }
  return data;
}
