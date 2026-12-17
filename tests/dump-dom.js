/**
 * 临时调试脚本：把看板各页签的实际 DOM 内容 dump 出来。
 * 用法：node tests/dump-dom.js http://192.168.188.11:8787/
 */
import { spawn } from 'node:child_process';
import { mkdtempSync, mkdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';

const BASE = process.argv[2] || 'http://192.168.188.11:8787/';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const home = mkdtempSync(path.join(tmpdir(), 'cf-dump-'));
mkdirSync(path.join(home, '.config'), { recursive: true });
const proc = spawn('/usr/bin/microsoft-edge', [
  '--headless=new', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
  '--disable-crash-reporter', '--disable-breakpad', '--no-first-run',
  '--remote-debugging-port=0', `--user-data-dir=${path.join(home, 'p')}`, 'about:blank',
], { env: { ...process.env, HOME: home, XDG_CONFIG_HOME: path.join(home, '.config'), XDG_CACHE_HOME: path.join(home, '.cache') }, stdio: ['ignore', 'pipe', 'pipe'] });

const port = await new Promise((resolve, reject) => {
  let buf = '';
  proc.stderr.on('data', (c) => {
    buf += c.toString();
    const m = buf.match(/DevTools listening on ws:\/\/[^:]+:(\d+)\//);
    if (m) resolve(Number(m[1]));
  });
  setTimeout(() => reject(new Error('超时')), 30000);
});

const list = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
const page = list.find((t) => t.type === 'page');
const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((r) => ws.addEventListener('open', r, { once: true }));

let id = 0;
const pending = new Map();
ws.addEventListener('message', (ev) => {
  const m = JSON.parse(ev.data);
  if (m.id && pending.has(m.id)) { pending.get(m.id)(m.result); pending.delete(m.id); }
});
const send = (method, params = {}) => new Promise((r) => {
  pending.set(++id, r);
  ws.send(JSON.stringify({ id, method, params }));
});
const evaluate = async (expr) => {
  const res = await send('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true });
  return res.result?.value;
};

await send('Page.enable');
await send('Page.navigate', { url: BASE });
await sleep(3000);

console.log('=== 监控页 #overview 文本 ===');
console.log(await evaluate('document.querySelector("#overview")?.innerText?.slice(0,600)'));

console.log('\n=== 监控页统计卡 ===');
console.log(await evaluate(`
  Array.from(document.querySelectorAll('#overview .stat')).map(c => ({
    label: c.querySelector('.stat-label')?.textContent,
    value: c.querySelector('.stat-value')?.textContent,
  }))
`));

await evaluate('document.querySelector(\'#tabs .seg-item[data-tab="tasks"]\').click(); true');
await sleep(2000);
console.log('\n=== 任务页 #live-tasks 文本 ===');
console.log(await evaluate('document.querySelector("#live-tasks")?.innerText?.slice(0,900)'));

console.log('\n=== #live-tasks 的完整文本 ===');
console.log(await evaluate('document.querySelector("#live-tasks")?.innerText'));

console.log('\n=== #live-tasks 的 HTML 片段 ===');
console.log(await evaluate('document.querySelector("#live-tasks")?.innerHTML?.slice(0,700)'));

console.log('\n=== .task-row 数量 ===');
console.log(await evaluate('document.querySelectorAll(".task-row").length'));
console.log(await evaluate('document.querySelectorAll("#live-tasks > *").length'));

console.log('\n=== 直接测那个正则 ===');
console.log(await evaluate(`
  (() => {
    const out = [];
    document.querySelectorAll('#live-tasks .task-row').forEach((el) => {
      const txt = el.textContent || '';
      const m = txt.match(/运行\\s*(\\d+)\\s*·\\s*排队\\s*(\\d+)/);
      out.push({ raw: txt.slice(0,80), matched: m ? [m[1], m[2]] : null });
    });
    return out;
  })()
`));

console.log('\n=== 页面里 state.monitor 的 comfy 字段 ===');
console.log(await evaluate(`
  (() => {
    const s = window.__cfState;
    if (!s) return '没有 __cfState 暴露';
    return (s.monitor.machines || []).map(m => ({
      name: m.name,
      comfy: (m.comfy || []).map(c => ({
        name: c.name,
        qr: c.queue_running?.length, qp: c.queue_pending?.length,
        running: c.running, pending: c.pending,
      })),
    }));
  })()
`));

console.log('\n=== 页面里 state 的键 ===');
console.log(await evaluate('Object.keys(window).filter(k => k.startsWith("__cf"))'));

proc.kill('SIGKILL');
process.exit(0);
