// adoptQueueTask 必须补全派卡元数据（task_kind/分辨率/步数）
import fs from 'node:fs';
let passed = 0, failed = 0; const failures = [];
function check(name, ok, detail='') {
  if (ok) { passed++; console.log('  ok  ', name); }
  else { failed++; failures.push(name); console.log('  FAIL', name, detail); }
}
const src = fs.readFileSync(new URL('../src/store.js', import.meta.url), 'utf8');
const i = src.indexOf('export async function adoptQueueTask');
const body = src.slice(i, i + 1500);
check('adopt 推断 task_kind', body.includes('inferTaskKind(p)'), '');
check('adopt 解析分辨率', body.includes('parseVideoSize(p)'), '');
check('adopt 解析步数', body.includes('parseVideoSteps(p)'), '');
check('adopt INSERT 含 task_kind', body.includes('task_kind, video_width, video_height, video_steps'), '');
console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if (failed) { console.log(failures.join('\n')); process.exit(1); }
