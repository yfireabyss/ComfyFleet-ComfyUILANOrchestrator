// 预检拦截：云端 API 节点 + task_kind 与工作流结构不符
// 背景：2026-12-24 #393/#395 FluxProExpandNode（api_node=true）未登录 ComfyUI 云端，
// 提交白跑两轮；#395 还把图片工作流声明成 video_long 派到了 4070。
import { taskKindMismatch, inferTaskKind } from '../src/store.js';

let passed = 0, failed = 0;
const failures = [];
function check(name, ok, detail = '') {
  if (ok) { passed++; console.log('  ok  ', name); }
  else { failed++; failures.push(name); console.log('  FAIL', name, detail); }
}

// 图片工作流（#395 形状）：LoadImage → FluxProExpandNode → SaveImage
const imgGraph = {
  '10': { class_type: 'LoadImage', inputs: { image: 'a.jpg' } },
  '20': { class_type: 'FluxProExpandNode', inputs: { image: ['10', 0], prompt: 'x' } },
  '30': { class_type: 'SaveImage', inputs: { images: ['20', 0] } },
};

console.log('\n【一】task_kind 与工作流结构不符要拦');
check('图片工作流推断为 image', inferTaskKind(imgGraph) === 'image', inferTaskKind(imgGraph));
check('声明 video_long → 报错', taskKindMismatch(imgGraph, 'video_long').includes('video_long'));
check('声明 image → 不报错', taskKindMismatch(imgGraph, 'image') === '');
check('不声明 task_kind → 不报错', taskKindMismatch(imgGraph, '') === '');

console.log('\n【二】video_short / video_long 之间不较真');
const vidGraph = {
  '1': { class_type: 'UNETLoader', inputs: {} },
  '2': { class_type: 'MiniMaxH3ReferenceToVideo', inputs: { length: 124 } },
  '3': { class_type: 'SaveVideo', inputs: {} },
};
check('视频工作流推断为 video_short/long', /video_/.test(inferTaskKind(vidGraph)), inferTaskKind(vidGraph));
check('声明 video_long 不报错', taskKindMismatch(vidGraph, 'video_long') === '');
check('声明 image → 报错', taskKindMismatch(vidGraph, 'image') !== '');

console.log('\n【三】blender 任务不参与比对');
check('声明 blender 不报错', taskKindMismatch(imgGraph, 'blender') === '');

console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if (failed) { console.log(failures.join('\n')); process.exit(1); }
