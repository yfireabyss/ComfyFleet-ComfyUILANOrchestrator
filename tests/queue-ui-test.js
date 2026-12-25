// 队列页渲染逻辑测试（node 模拟 DOM，真实加载 public/app.js）
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const APP = path.resolve(__dirname, '..', 'public', 'app.js');

let passed = 0; let failed = 0; const failures = [];
function check(name, ok, detail = '') {
  if (ok) { passed += 1; console.log(`  ok   ${name}`); }
  else { failed += 1; failures.push(`${name} ${detail}`); console.log(`  FAIL ${name} ${detail}`); }
}

function makeEnv() {
  const els = {};
  const mk = (id) => ({ id, innerHTML: '', textContent: '', classList: { add() {}, remove() {}, toggle() {} },
    dataset: {}, value: '', setAttribute() {}, addEventListener() {}, querySelector() { return null; },
    querySelectorAll() { return []; }, appendChild() {} });
  const document = {
    querySelector(sel) { const id = sel.replace('#', ''); return els[id] || (els[id] = mk(id)); },
    querySelectorAll() { return []; },
    getElementById(id) { return els[id] || (els[id] = mk(id)); },
    addEventListener() {}, createElement() { return mk('tmp'); },
  };
  return { document, els, window: { addEventListener() {}, matchMedia() { return { matches: false }; } } };
}
function loadApp(env) {
  let src = fs.readFileSync(APP, 'utf8').replace(/\n(?:await )?boot\(\);\s*$/, '\n');
  const fn = new Function('document', 'window', 'localStorage', 'fetch', 'EventSource',
    'requestAnimationFrame', 'setInterval', 'clearInterval', 'setTimeout', 'clearTimeout', 'console',
    `${src}\n; return { renderQueueTasks, state, bjToday };`);
  return fn(env.document, env.window, { getItem() { return null; }, setItem() {} },
    async () => ({}), function () {}, (f) => f(), () => 0, () => {}, (f) => 0, () => {}, console);
}
const T = (id, o = {}) => ({ id, status: 'pending', worker: '', instance: '', attempts: 0, max_attempts: 3,
  comfy_prompt_id: '', conversation_id: '', source: 't', title: `Q${id}`, message: '', error: '', artifacts: [],
  created_at: 1000 + id, claimed_at: 0, produced_at: 0, verified_at: 0, finished_at: 0, cancelled_at: 0, ...o });
const J = (id, o = {}) => ({ id, status: 'pending', kind: 'task', title: `J${id}`, description: '', result: '', error: '',
  artifacts: [], created_at: 1000 + id, started_at: 0, finished_at: 0, dsh_session: '', slot: '', conversation_id: '', ...o });

console.log('【零】有 job 时队列页也能渲染（防 r is not defined 复活）');
{
  const env = makeEnv(); const api = loadApp(env);
  api.state.queueTasks = [T(1, { status: 'pending', title: '队列里的任务' })];
  api.state.queueJobs = [J(9, { status: 'pending', error: 'provider 临时故障（认证/限流），待重试' })];
  let err = null;
  try { api.renderQueueTasks(); } catch (e) { err = e; }
  check('renderQueueTasks 不抛错', !err, err && err.message);
  const html = env.els['queue-task-list'].innerHTML;
  check('任务行渲染出来了', html.includes('队列里的任务'), '');
  const stats = env.els['queue-stats'].innerHTML;
  check('统计条含「等 provider 恢复」', stats.includes('等 provider 恢复'), stats.slice(0, 120));
}

console.log('【一】同状态按完成时间倒序');
{
  const env = makeEnv(); const api = loadApp(env);
  api.state.queueTasks = [T(1, { status: 'verified', finished_at: 100 }), T(2, { status: 'verified', finished_at: 300 }),
    T(3, { status: 'verified', finished_at: 200 })];
  api.state.queueJobs = [J(9, { status: 'done', finished_at: 250 })];
  api.renderQueueTasks();
  const html = env.els['queue-task-list'].innerHTML;
  const order = [...html.matchAll(/font-mono text-\[11px\] font-semibold"[^>]*>[^<]*?(?:#|job#)(\d+)/g)].map((m) => String(Number(m[1])));
  check('完成时间倒序（#2 300 > J9 250 > #3 200 > #1 100）', JSON.stringify(order) === JSON.stringify(['2', '9', '3', '1']), JSON.stringify(order));
}

console.log('【二】分页每页 20 条 + 页码');
{
  const env = makeEnv(); const api = loadApp(env);
  api.state.queueTasks = Array.from({ length: 45 }, (_, i) => T(i + 1, { status: 'verified', finished_at: 1000 + i }));
  api.state.queueJobs = [];
  api.renderQueueTasks();
  const rows1 = (env.els['queue-task-list'].innerHTML.match(/rounded-xl/g) || []).length;
  check('第 1 页 20 条', rows1 === 20, String(rows1));
  check('页码 第 1 / 3 页 · 共 45 条', env.els['queue-page'].textContent === '第 1 / 3 页 · 共 45 条', env.els['queue-page'].textContent);
  api.state.queuePage = 2; api.renderQueueTasks();
  const rows3 = (env.els['queue-task-list'].innerHTML.match(/rounded-xl/g) || []).length;
  check('第 3 页 5 条', rows3 === 5, String(rows3));
  check('页码 第 3 / 3 页', env.els['queue-page'].textContent === '第 3 / 3 页 · 共 45 条', env.els['queue-page'].textContent);
  api.state.queuePage = 9; api.renderQueueTasks();
  check('越界自动夹到最后一页', env.els['queue-page'].textContent === '第 3 / 3 页 · 共 45 条', env.els['queue-page'].textContent);
}

console.log('【三】job 与显卡任务状态标签区分');
{
  const env = makeEnv(); const api = loadApp(env);
  api.state.queueTasks = [T(1, { status: 'running', instance: '4070' }), T(2, { status: 'pending' })];
  api.state.queueJobs = [J(5, { status: 'running' }), J(6, { status: 'pending' })];
  api.renderQueueTasks();
  const html = env.els['queue-task-list'].innerHTML;
  const stats = env.els['queue-stats'].innerHTML;
  check('显卡任务 running → 执行中', html.includes('执行中') && (html.includes('#001') || html.includes('#1')));
  check('job running → 对话执行中', html.includes('对话执行中') && (html.includes('job#005') || html.includes('job#5')));
  check('job pending → 待执行', html.includes('待执行'));
  check('统计分开：执行中 1 与 对话执行中 1', stats.includes('执行中 1') && stats.includes('对话执行中 1'), stats.replace(/<[^>]+>/g, ' '));
}

console.log('【四】已完成带产物才有「预览产物」按钮');
{
  const env = makeEnv(); const api = loadApp(env);
  api.state.queueTasks = [
    T(1, { status: 'verified', artifacts: [{ name: 'a.mp4', url: '/x' }] }),
    T(2, { status: 'verified', artifacts: [] }),
  ];
  api.state.queueJobs = [J(7, { status: 'done', artifacts: [{ name: 'b.mp4', url: '/y' }] }), J(8, { status: 'done', artifacts: [] })];
  api.renderQueueTasks();
  const html = env.els['queue-task-list'].innerHTML;
  const btns = [...html.matchAll(/data-action="preview-task-artifacts"[^>]*data-task-kind="(\w+)" data-task-id="(\d+)"/g)].map((m) => `${m[1]}:${m[2]}`);
  check('只有带产物的已完成项有预览按钮', JSON.stringify(btns.sort()) === JSON.stringify(['job:7', 'queue:1']), JSON.stringify(btns));
}

console.log('【五】红字只在失败/错误显示；撤回/取消标签');
{
  const env = makeEnv(); const api = loadApp(env);
  api.state.queueTasks = [
    T(1, { status: 'pending', error: '领取后长期未提交 ComfyUI，回收重排' }),
    T(2, { status: 'failed', error: 'ComfyUI 任务失败：OOM' }),
    T(3, { status: 'error', error: '产物校验不通过' }),
    T(4, { status: 'withdrawn' }), T(5, { status: 'cancelled' }),
  ];
  api.state.queueJobs = [];
  api.renderQueueTasks();
  const html = env.els['queue-task-list'].innerHTML;
  check('pending 不显示红字错误', !html.includes('领取后长期未提交'));
  check('failed 显示红字错误', html.includes('ComfyUI 任务失败：OOM'));
  check('error 显示红字错误', html.includes('产物校验不通过'));
  check('撤回/取消标签', html.includes('已撤回') && html.includes('已取消'));
}

console.log('【五-2】未完成显示提交时间按状态排，已完成显示完成时间按时间倒序');
{
  const env = makeEnv(); const api = loadApp(env);
  api.state.queueTasks = [
    T(1, { status: 'verified', finished_at: 5000, created_at: 3000 }),
    T(2, { status: 'pending', created_at: 4000 }),
    T(3, { status: 'verified', finished_at: 9000, created_at: 1000 }),
  ];
  api.state.queueJobs = [];
  api.renderQueueTasks();
  const html = env.els['queue-task-list'].innerHTML;
  const iPending = html.indexOf('#002'); const iV1 = html.indexOf('#001'); const iV3 = html.indexOf('#003');
  check('待领取排在已完成前面', iPending < iV1 && iPending < iV3);
  check('已完成按完成时间倒序（#3 9000 > #1 5000）', iV3 < iV1);
  check('时间前不再显示灰色「提交/完成」文字', !html.includes('提交 ') && !html.includes('完成 '));
}

console.log('【六】状态统计放页面底部元素');
{
  const env = makeEnv(); const api = loadApp(env);
  api.state.queueTasks = [T(1, { status: 'verified' }), T(2, { status: 'failed' })];
  api.state.queueJobs = [];
  api.renderQueueTasks();
  check('stats 在 #queue-stats', env.els['queue-stats'].innerHTML.includes('已完成 1') && env.els['queue-stats'].innerHTML.includes('失败 1'));
  check('顶部只显示总数', env.els['queue-summary'].textContent === '共 2 条', env.els['queue-summary'].textContent);
}

console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if (failed) { console.log('失败明细：'); for (const f of failures) console.log('  - ' + f); process.exit(1); }
