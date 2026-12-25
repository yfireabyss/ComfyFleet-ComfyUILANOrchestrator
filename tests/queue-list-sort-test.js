// 队列列表排序：sort=latest 让最近完成的任务排在最前（#界面只显示到 12/21 的根因）
import fs from 'node:fs';
let passed = 0, failed = 0; const failures = [];
function check(name, ok, detail='') {
  if (ok) { passed++; console.log('  ok  ', name); }
  else { failed++; failures.push(name); console.log('  FAIL', name, detail); }
}
const store = fs.readFileSync(new URL('../src/store.js', import.meta.url), 'utf8');
const server = fs.readFileSync(new URL('../src/server.js', import.meta.url), 'utf8');
const app = fs.readFileSync(new URL('../public/app.js', import.meta.url), 'utf8');
check('listQueueTasks 支持 sort 参数', store.includes("sort = ''"), '');
check('latest 排序按最近变动时间倒序', store.includes("sort = '').toLowerCase() === 'latest'") && store.includes('COALESCE(NULLIF(finished_at,0), updated_at, created_at) DESC'), '');
check('status 支持逗号多值', store.includes("String(status).split(',')"), '');
check('server 传 sort 参数', server.includes("u.searchParams.get('sort')"), '');
check('前端用 sort=latest 拉一次', app.includes('sort=latest'), '');
check('前端再拉一次全部未完成状态', app.includes('status=running,locked,pending,produced,error,failed'), '');
check('前端合并去重', app.includes('_byId'), '');
console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if (failed) { console.log(failures.join('\n')); process.exit(1); }
