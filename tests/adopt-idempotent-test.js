// 自动接管必须按完整 UUID + worker/instance 三元组幂等，禁止重复建单
import fs from 'node:fs';
let passed=0,failed=0;
function check(n,ok){if(ok){passed++;console.log('  ok  ',n);}else{failed++;console.log('  FAIL',n);}}
const store=fs.readFileSync(new URL('../src/store.js',import.meta.url),'utf8');
const server=fs.readFileSync(new URL('../src/server.js',import.meta.url),'utf8');
const worker=fs.readFileSync(new URL('../worker/task_queue.py',import.meta.url),'utf8');
check('queueTasksByPromptIds 只认完整 UUID', store.includes('/^[0-9a-f]{8}-[0-9a-f-]{20,}$/i'));
check('queueTasksByPromptIds 支持 worker/instance', store.includes('worker = \'\', instance = \'\''));
check('adoptQueueTask 按完整 UUID 幂等', store.includes('SELECT id, task_no FROM queue_tasks WHERE comfy_prompt_id=?'));
check('server 透传 worker/instance', server.includes("u.searchParams.get('worker') || ''"));
check('worker 二次核对完整 UUID', worker.includes('跳过重复接管'));
check('worker 三元组核对', worker.includes('"worker": worker_name, "instance": inst'));
console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if(failed) process.exit(1);
