// 4070 单段帧数上限（步数档 + 工作流形态）测试
// 背景：2026-12-24 #380（5 段×192 帧、4 步 turbo、带 ref_videos）在 4070 上显存换页假死。
// 原规则只看步数档（≤8 步 → 277 帧），但 277 的样本是 832×480 且无 turbo 的，
// 不能套到 1344×768 + 参考视频 + 掩码续接链上。
import { h3MaxSegmentForSteps, h3MaxSegmentForPrompt, hasRefVideoInput,
  hasOverlongH3Segment, overlongH3Detail, correctTargetInstanceForPrompt,
  H3_4070_MAX_SEGMENT_REFVIDEO } from '../src/store.js';

let passed = 0, failed = 0;
const failures = [];
function check(name, ok, detail = '') {
  if (ok) { passed++; console.log('  ok  ', name); }
  else { failed++; failures.push(name); console.log('  FAIL', name, detail); }
}

// 造一个 H3 工作流：n 段 × len 帧、steps 步、可选 ref_videos
function graph({ segments = 1, len = 141, steps = 4, refVideo = false } = {}) {
  const g = {};
  g['1'] = { class_type: 'UNETLoader', inputs: { unet_name: 'm.safetensors' } };
  g['2'] = { class_type: 'PrimitiveInt', inputs: { value: steps } };
  g['3'] = { class_type: 'BasicScheduler', inputs: { steps: ['2', 0], scheduler: 'simple' } };
  g['4'] = { class_type: 'PrimitiveInt', inputs: { value: len } };
  for (let i = 0; i < segments; i++) {
    const nid = String(1000 + i);
    const inputs = { length: ['4', 0], width: 1344, height: 768 };
    if (refVideo) inputs['ref_videos.ref_video_0'] = ['900', 0];
    g[nid] = { class_type: 'MiniMaxH3ReferenceToVideo', inputs };
    if (i > 0) {
      g[String(2000 + i)] = { class_type: 'MiniMaxH3GeneratedAVMaskedContext', inputs: {} };
    }
  }
  if (refVideo) g['900'] = { class_type: 'LoadVideo', inputs: { file: 'x.mp4' } };
  return g;
}

console.log('\n【一】步数档基础上限（未变）');
check('4 步档 277', h3MaxSegmentForSteps(4) === 277, String(h3MaxSegmentForSteps(4)));
check('12 步档 260', h3MaxSegmentForSteps(12) === 260, String(h3MaxSegmentForSteps(12)));
check('20 步档 243', h3MaxSegmentForSteps(20) === 243, String(h3MaxSegmentForSteps(20)));

console.log('\n【二】参考视频收紧到 158');
check('带 ref_videos 的工作流被识别', hasRefVideoInput(graph({ refVideo: true })) === true);
check('不带 ref_videos 的工作流不被误判', hasRefVideoInput(graph()) === false);
check('4 步 + ref_videos → 158', h3MaxSegmentForPrompt(graph({ refVideo: true }), 4) === H3_4070_MAX_SEGMENT_REFVIDEO,
  String(h3MaxSegmentForPrompt(graph({ refVideo: true }), 4)));
check('4 步 无 ref_videos → 277', h3MaxSegmentForPrompt(graph(), 4) === 277, String(h3MaxSegmentForPrompt(graph(), 4)));

console.log('\n【三】#380 形状（5 段 × 192 帧、4 步、ref_videos）必须超限');
{
  const g = graph({ segments: 5, len: 192, steps: 4, refVideo: true });
  check('#380 形状被判超限', hasOverlongH3Segment(g) === true);
  const d = overlongH3Detail(g);
  check('超限明细 limit=158 / max=192', d && d.limit === 158 && d.max === 192, JSON.stringify(d));
  const c = correctTargetInstanceForPrompt(g, 'video_long', '');
  check('自动改派 5060ti', c.instance === '5060ti', JSON.stringify(c));
  check('改派理由说明参考视频收紧', !!(c.auto_corrected && c.auto_corrected.reason.includes('ref_videos')));
}

console.log('\n【四】#379 形状（5 段 × 141 帧、4 步、ref_videos）不超限');
{
  const g = graph({ segments: 5, len: 141, steps: 4, refVideo: true });
  check('#379 形状不超限', hasOverlongH3Segment(g) === false, JSON.stringify(overlongH3Detail(g)));
}

console.log('\n【五】无参考视频的大段（如 #338：3 段 209 帧 4 步）仍按 277');
{
  const g = graph({ segments: 3, len: 209, steps: 4, refVideo: false });
  check('3 段 209 帧无 ref_videos 不超限', hasOverlongH3Segment(g) === false, JSON.stringify(overlongH3Detail(g)));
}

console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if (failed) { console.log(failures.join('\n')); process.exit(1); }
