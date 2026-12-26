// 队列页缓存键自动随 mtime 变化 + 已完成按完成时间排前
import fs from 'node:fs';
let passed=0, failed=0; const failures=[];
function check(n,ok,d=''){ if(ok){passed++;console.log('  ok  ',n);} else {failed++;failures.push(n);console.log('  FAIL',n,d);} }
const server=fs.readFileSync(new URL('../src/server.js',import.meta.url),'utf8');
const app=fs.readFileSync(new URL('../public/app.js',import.meta.url),'utf8');
check('缓存键按 app.js mtime 自动生成', server.includes("verOf('app.js')") && server.includes("html.replace(/app\\.js\\?v="), '');
check('缓存键按 styles.css mtime 自动生成', server.includes("verOf('styles.css')"), '');
check('前端已完成按完成时间倒序', app.includes("bucket: 6, time: Number(it.finished_at"), '');
check('前端未完成按 updated_at 倒序', app.includes("Number(it.updated_at || it.created_at || 0)"), '');
console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if(failed){console.log(failures.join('\n'));process.exit(1);}
