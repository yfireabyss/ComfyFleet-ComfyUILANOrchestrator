// reaper 必须覆盖 produced（待校验）超时，避免永久卡死
import fs from 'node:fs';
let passed = 0, failed = 0; const failures = [];
function check(name, ok, detail = '') {
  if (ok) { passed++; console.log('  ok  ', name); }
  else { failed++; failures.push(name); console.log('  FAIL', name, detail); }
}
const src = fs.readFileSync(new URL('../src/store.js', import.meta.url), 'utf8');
const i = src.indexOf('export async function reapStaleQueueTasks');
const body = src.slice(i, i + 1800);
check('reaper 覆盖 produced', body.includes("status='produced'"), '');
check('produced 超时 10 分钟', body.includes('10 * 60 * 1000'), '');
check('超时退回 pending', body.includes("status='pending'"), '');
console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if (failed) { console.log(failures.join('\n')); process.exit(1); }
