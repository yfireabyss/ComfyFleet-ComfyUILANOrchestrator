// job 重试白名单测试：普通 task/goal job 撞 provider 限流后也要能自动恢复
// 背景（2026-12-25）：job #9026（kind='goal'）撞 provider 401/429 后一直是 pending，
// serv 的重试器白名单只有 comfy-fix 类 → 永远不重试，界面上一直挂「待执行」。
import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';

const src = readFileSync(new URL('../src/store.js', import.meta.url), 'utf8');

let passed = 0, failed = 0;
const failures = [];
function check(name, ok, detail = '') {
  if (ok) { passed += 1; console.log('  ok  ', name); }
  else { failed += 1; failures.push(name); console.log('  FAIL', name, detail); }
}

console.log('\n【一】白名单默认包含普通 job 类型');
check('默认名单含 goal', /'goal,task,comfy-fix,comfy-repair,repair,fix'/.test(src), '');
check('旧的只含 comfy-fix 的白名单已移除',
  !/kind IN \('comfy-fix','comfy-repair','repair','fix'\)/.test(src), '');

console.log('\n【二】白名单可由环境变量覆盖');
check('支持 CF_JOB_RETRY_KINDS', src.includes('CF_JOB_RETRY_KINDS'), '');
check('用了参数化占位符（防注入）', src.includes("kinds.map(() => '?').join(',')"), '');

console.log('\n【三】前端标签：卡 provider 的 job 不再显示「待执行」');
{
  const app = readFileSync(new URL('../public/app.js', import.meta.url), 'utf8');
  check('有 jobStatusBadge 函数', app.includes('function jobStatusBadge'), '');
  check('区分「等 provider 恢复」', app.includes('等 provider 恢复'), '');
  check('渲染处已改用 jobStatusBadge', /jobStatusBadge\(/.test(app), '');
}

console.log('\n【四】provider 限流重试要有耐心（账号恢复窗口以小时计）');
{
  const srv = readFileSync(new URL('../src/server.js', import.meta.url), 'utf8');
  check('默认重试上限提到 20', /CF_JOB_RETRY_MAX \|\| 20/.test(srv), '');
}

console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if (failed) { console.log(failures.join('\n')); process.exit(1); }
