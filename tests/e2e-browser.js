/**
 * 端到端浏览器测试：用真实浏览器验证看板的前端行为。
 *
 * 为什么不用 DOM 桩：
 *   DOM 桩里的 requestAnimationFrame 是同步执行的，测不出「初始化把
 *   已恢复的页签又改回第一项」这类**时序问题**。2026-12-17 的页签高亮
 *   bug 就是这样漏掉的 —— 桩测试全绿，用户实际看到高亮跑到第 1 页。
 *
 * 本测试用 Edge 的 CDP 协议（Chrome DevTools Protocol）驱动真实浏览器：
 *   - 零第三方依赖（用 Node 内置的 WebSocket 与 fetch）
 *   - 真实的事件循环、真实的 rAF 时序、真实的 localStorage
 *
 * 用法：
 *   node tests/e2e-browser.js [看板地址]
 *   默认 http://127.0.0.1:8787/
 */

import { spawn } from 'node:child_process';
import { mkdtempSync, mkdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';

const BASE_URL = process.argv[2] || 'http://127.0.0.1:8787/';
const EDGE = process.env.EDGE_BIN || '/usr/bin/microsoft-edge';

let passed = 0;
let failed = 0;
const failures = [];

function check(name, ok, detail = '') {
  if (ok) { passed += 1; console.log(`  ok   ${name}`); }
  else { failed += 1; failures.push(`${name} ${detail}`); console.log(`  FAIL ${name} ${detail}`); }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/**
 * 轮询等待条件成立。
 *
 * 看板数据靠定时轮询（默认 3 秒）刷新，页面元素要等下一轮才有内容。
 * 固定 sleep 会让测试时灵时不灵 —— 必须等条件本身成立。
 */
async function waitFor(client, expression, { timeout = 15000, interval = 250 } = {}) {
  const deadline = Date.now() + timeout;
  let last = null;
  while (Date.now() < deadline) {
    try {
      last = await client.eval(expression);
      if (last) return last;
    } catch {
      // 执行上下文可能刚好在刷新，等下一轮
    }
    await sleep(interval);
  }
  return last;
}

// ─────────────────────────────────────────────── 极简 CDP 客户端

class CdpClient {
  constructor(ws) {
    this.ws = ws;
    this.id = 0;
    this.pending = new Map();
    ws.addEventListener('message', (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(`${msg.error.message} (${JSON.stringify(msg.error.data ?? '')})`));
        else resolve(msg.result);
      }
    });
  }

  send(method, params = {}) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
      setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          reject(new Error(`CDP 超时：${method}`));
        }
      }, 30000);
    });
  }

  /** 在页面里执行表达式，返回值。 */
  async eval(expression) {
    const res = await this.send('Runtime.evaluate', {
      expression,
      returnByValue: true,
      awaitPromise: true,
    });
    if (res.exceptionDetails) {
      throw new Error(`页面异常：${res.exceptionDetails.text} ${res.exceptionDetails.exception?.description || ''}`);
    }
    return res.result.value;
  }
}

async function launchEdge() {
  // Edge 的 crashpad 要往 ~/.config 写东西，而那目录在本机是只读的。
  // 把 HOME 指到临时目录，否则浏览器一起来就崩。
  const home = mkdtempSync(path.join(tmpdir(), 'cf-e2e-'));
  mkdirSync(path.join(home, '.config'), { recursive: true });
  const userDir = path.join(home, 'profile');

  const proc = spawn(EDGE, [
    '--headless=new',
    '--no-sandbox',
    '--disable-gpu',
    '--disable-dev-shm-usage',
    '--disable-crash-reporter',
    '--disable-breakpad',
    '--no-first-run',
    '--no-default-browser-check',
    '--remote-debugging-port=0',
    `--user-data-dir=${userDir}`,
    'about:blank',
  ], {
    env: {
      ...process.env,
      HOME: home,
      XDG_CONFIG_HOME: path.join(home, '.config'),
      XDG_CACHE_HOME: path.join(home, '.cache'),
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });

  // 从 stderr 里抠出调试端口
  const port = await new Promise((resolve, reject) => {
    let buf = '';
    const timer = setTimeout(() => reject(new Error('等 Edge 启动超时')), 30000);
    proc.stderr.on('data', (chunk) => {
      buf += chunk.toString();
      const m = buf.match(/DevTools listening on ws:\/\/[^:]+:(\d+)\//);
      if (m) { clearTimeout(timer); resolve(Number(m[1])); }
    });
    proc.on('exit', (code) => { clearTimeout(timer); reject(new Error(`Edge 退出，代码 ${code}`)); });
  });

  return { proc, home, port };
}

async function connect(port) {
  const res = await fetch(`http://127.0.0.1:${port}/json/list`);
  const targets = await res.json();
  const page = targets.find((t) => t.type === 'page');
  if (!page) throw new Error('找不到可用的页面目标');
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    ws.addEventListener('open', resolve, { once: true });
    ws.addEventListener('error', () => reject(new Error('CDP 连接失败')), { once: true });
  });
  return new CdpClient(ws);
}

async function navigate(client, url) {
  await client.send('Page.enable');
  await client.send('Page.navigate', { url });
  // 等页面真正加载完：轮询 document.readyState，
  // 比死等固定毫秒数可靠 —— 机器慢的时候固定等待会不够。
  for (let i = 0; i < 60; i += 1) {
    await sleep(100);
    try {
      const state = await client.eval('document.readyState');
      if (state === 'complete') break;
    } catch {
      // 导航期间执行上下文会短暂失效，重试即可
    }
  }
  // 再等一拍，让 boot() 与首屏渲染跑完
  await sleep(600);
}

// ─────────────────────────────────────────────── 测试

async function main() {
  console.log('\n═══ 端到端浏览器测试 ═══');
  console.log(`看板地址：${BASE_URL}\n`);

  // 先确认看板能访问
  try {
    const probe = await fetch(BASE_URL);
    if (!probe.ok) throw new Error(`HTTP ${probe.status}`);
  } catch (err) {
    console.error(`无法访问看板 ${BASE_URL}：${err.message}`);
    console.error('请先启动服务：docker restart comfyfleet-dev');
    process.exit(2);
  }

  const { proc, home, port } = await launchEdge();
  const cleanup = () => {
    try { proc.kill('SIGKILL'); } catch { /* 已退出 */ }
    try { rmSync(home, { recursive: true, force: true }); } catch { /* 忽略 */ }
  };
  process.on('exit', cleanup);

  const client = await connect(port);

  try {
    await runTests(client);
  } finally {
    cleanup();
  }

  console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
  if (failures.length) {
    console.log('\n失败明细：');
    for (const f of failures) console.log(`  - ${f}`);
  }
  console.log('');
  process.exit(failed ? 1 : 0);
}

async function runTests(client) {
  console.log('【一】首屏加载');
  await navigate(client, BASE_URL);
  const title = await client.eval('document.title');
  check('页面有标题', typeof title === 'string' && title.length > 0, String(title));

  const tabCount = await client.eval(
    'document.querySelectorAll(\'#tabs .seg-item\').length',
  );
  check('页签数量 >= 5', tabCount >= 5, String(tabCount));

  console.log('\n【二】点页签 → 状态写入');
  // 点「任务」页签
  await client.eval(
    'document.querySelector(\'#tabs .seg-item[data-tab="tasks"]\').click(); true',
  );
  await sleep(400);
  const stored = await client.eval('localStorage.getItem("cf-ui")');
  check('localStorage 写入了', !!stored, String(stored));
  const parsed = stored ? JSON.parse(stored) : {};
  check('存的是 tasks 页签', parsed.tab === 'tasks', String(parsed.tab));

  const highlighted = await client.eval(
    'document.querySelector(\'#tabs .seg-item[data-tab="tasks"]\').getAttribute("aria-selected")',
  );
  check('tasks 页签高亮', highlighted === 'true', String(highlighted));

  const panelVisible = await client.eval(
    '!document.querySelector(\'[data-panel="tasks"]\').classList.contains("hidden")',
  );
  check('任务面板可见', panelVisible === true, String(panelVisible));

  console.log('\n【三】浏览器刷新 → 停在原页签（关键回归）');
  // 真正的刷新：重新导航到同一地址，localStorage 保留
  await navigate(client, BASE_URL);
  await sleep(800);

  const afterReload = await client.eval(
    'document.querySelector(\'#tabs .seg-item[data-tab="tasks"]\').getAttribute("aria-selected")',
  );
  check('刷新后 tasks 页签仍高亮', afterReload === 'true', String(afterReload));

  const afterPanel = await client.eval(
    '!document.querySelector(\'[data-panel="tasks"]\').classList.contains("hidden")',
  );
  check('刷新后任务面板仍可见', afterPanel === true, String(afterPanel));

  const monitorHighlight = await client.eval(
    'document.querySelector(\'#tabs .seg-item[data-tab="monitor"]\').getAttribute("aria-selected")',
  );
  check('monitor 页签没有被误高亮', monitorHighlight !== 'true', String(monitorHighlight));

  console.log('\n【四】每个页签逐个切换并刷新验证');
  for (const tab of ['monitor', 'tasks', 'charts', 'archive', 'workflow']) {
    await client.eval(
      `document.querySelector('#tabs .seg-item[data-tab="${tab}"]').click(); true`,
    );
    await sleep(350);
    const ok = await client.eval(
      `document.querySelector('#tabs .seg-item[data-tab="${tab}"]').getAttribute("aria-selected") === "true"`,
    );
    check(`切到 ${tab} 高亮正确`, ok === true, '');

    await navigate(client, BASE_URL);
    await sleep(700);
    const stillOk = await client.eval(
      `document.querySelector('#tabs .seg-item[data-tab="${tab}"]').getAttribute("aria-selected") === "true"`,
    );
    check(`刷新后仍是 ${tab}`, stillOk === true, '');
  }

  console.log('\n【五】监控页与任务页的排队数一致');
  // 这是用户实际反馈的问题：监控页显示排队 4，任务页显示 6。
  // 两处必须指向同一份数据、算出同一个数。
  await client.eval(
    'document.querySelector(\'#tabs .seg-item[data-tab="monitor"]\').click(); true',
  );
  await waitFor(client,
    'document.querySelectorAll("#overview .stat").length > 0');
  const monitorStat = await client.eval(`
    (() => {
      const cards = Array.from(document.querySelectorAll('#overview .stat'));
      for (const c of cards) {
        const label = c.querySelector('.stat-label')?.textContent || '';
        if (label.includes('运行')) {
          return { text: c.querySelector('.stat-value')?.textContent || '' };
        }
      }
      return null;
    })()
  `);
  check('监控页有运行/排队统计卡', !!monitorStat, JSON.stringify(monitorStat));

  await client.eval(
    'document.querySelector(\'#tabs .seg-item[data-tab="tasks"]\').click(); true',
  );
  // 等实例卡片真的渲染出来（数据靠轮询，固定等待不可靠）
  const waited = await waitFor(client,
    'document.querySelectorAll("#live-tasks .task-row").length > 0');
  if (!waited) {
    const diag = await client.eval(`({
      liveRows: document.querySelectorAll('#live-tasks .task-row').length,
      liveChildren: document.querySelectorAll('#live-tasks > *').length,
      liveText: (document.querySelector('#live-tasks')?.textContent || '').slice(0, 200),
      panelHidden: document.querySelector('[data-panel="tasks"]')?.classList.contains('hidden'),
      tabSel: document.querySelector('#tabs .seg-item[data-tab="tasks"]')?.getAttribute('aria-selected'),
    })`);
    console.log('  诊断：', JSON.stringify(diag, null, 2));
  }
  // 用 DOM 取值而不是正则 —— 正则里的转义在模板字符串与页面之间容易出岔子
  const taskCounts = await client.eval(`
    (() => {
      const out = [];
      document.querySelectorAll('#live-tasks .task-row').forEach((el) => {
        const spans = Array.from(el.querySelectorAll('.task-meta'));
        const q = spans.find((s) => (s.textContent || '').indexOf('运行') >= 0);
        if (!q) return;
        const nums = (q.textContent || '').match(/[0-9]+/g) || [];
        out.push({
          label: (q.textContent || '').trim(),
          running: Number(nums[0] || 0),
          pending: Number(nums[1] || 0),
        });
      });
      return out;
    })()
  `);

  // 页面显示的数字来自轮询快照，拿「实时接口」比它必然差一拍。
  // 所以要比就跟**页面自己的那份数据**比 —— 那才检验「渲染是否忠实」。
  const apiCounts = await client.eval(`
    (() => {
      const machines = window.__cfState?.monitor?.machines || [];
      const out = [];
      for (const m of machines) {
        for (const c of m.comfy || []) {
          out.push({
            name: c.name,
            running: (c.queue_running || []).length,
            pending: (c.queue_pending || []).length,
            hasCurrent: !!c.current,
          });
        }
      }
      return out;
    })()
  `);
  const stable = true;

  check('接口能取到队列数据', Array.isArray(apiCounts) && apiCounts.length > 0,
    JSON.stringify(apiCounts));

  if (Array.isArray(apiCounts) && apiCounts.length) {
    const apiRunning = apiCounts.reduce((a, b) => a + b.running, 0);
    const apiPending = apiCounts.reduce((a, b) => a + b.pending, 0);

    if (monitorStat) {
      const m = monitorStat.text.match(/(\d+)\s*\/\s*(\d+)/);
      check('监控页统计卡格式是 运行/排队', !!m, monitorStat.text);
      if (m) {
        check('监控页运行数与接口一致', Number(m[1]) === apiRunning,
          `页面 ${m[1]} vs 接口 ${apiRunning}`);
        check('监控页排队数与接口一致', Number(m[2]) === apiPending,
          `页面 ${m[2]} vs 接口 ${apiPending}`);
      }
    }

    const taskRunning = taskCounts.reduce((a, b) => a + b.running, 0);
    const taskPending = taskCounts.reduce((a, b) => a + b.pending, 0);
    // 任务页只显示**有任务**的实例（当前有任务 或 队列里有东西），
    // 没任务的实例不会占一张卡片
    const busyInstances = apiCounts.filter((c) => c.hasCurrent || c.running > 0);
    check('任务页实例数与页面数据一致', taskCounts.length === busyInstances.length,
      `页面 ${taskCounts.length} vs 有任务的实例 ${busyInstances.length}（总 ${apiCounts.length}）`);
    check('任务页运行数与页面数据一致', taskRunning === apiRunning,
      `页面 ${taskRunning} vs 数据 ${apiRunning}`);
    check('任务页排队数与页面数据一致', taskPending === apiPending,
      `页面 ${taskPending} vs 数据 ${apiPending}`);
    check('两页排队数一致',
      monitorStat && monitorStat.text.includes(String(apiPending))
      && taskPending === apiPending,
      `监控 ${monitorStat?.text} / 任务 ${taskPending} / 数据 ${apiPending}`);
  }

  console.log('\n【六】页面无 JS 报错');
  const errors = await client.eval(
    'window.__cfErrors ? window.__cfErrors.length : 0',
  );
  check('没有未捕获的页面错误', errors === 0, String(errors));

  console.log('\n【七】关键接口在页面上可用');
  const apiOk = await client.eval(`
    (async () => {
      const r = await fetch('/api/health');
      const j = await r.json();
      return r.ok && j.ok === true && typeof j.workers === 'number';
    })()
  `);
  check('/api/health 正常', apiOk === true, String(apiOk));

  const tasksOk = await client.eval(`
    (async () => {
      const r = await fetch('/api/tasks');
      const j = await r.json();
      return r.ok && typeof j.count === 'number';
    })()
  `);
  check('/api/tasks 正常', tasksOk === true, String(tasksOk));
}

main().catch((err) => {
  console.error('\n测试崩溃：', err);
  process.exit(2);
});
