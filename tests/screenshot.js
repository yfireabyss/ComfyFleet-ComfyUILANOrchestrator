/**
 * 截图脚本：把看板某个页签截成图，用来肉眼看渲染效果。
 *
 * 用法：node tests/screenshot.js <地址> <页签> [输出文件] [宽] [高]
 * 例：  node tests/screenshot.js http://192.168.188.11:8787/ charts /home/.../charts.png 900 1400
 */

import { spawn } from 'node:child_process';
import { mkdtempSync, mkdirSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';

const BASE = process.argv[2] || 'http://192.168.188.11:8787/';
const TAB = process.argv[3] || 'monitor';
const OUT = process.argv[4] || path.join(process.cwd(), 'shot.png');
const W = Number(process.argv[5] || 900);
const H = Number(process.argv[6] || 1400);

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const home = mkdtempSync(path.join(tmpdir(), 'cf-shot-'));
mkdirSync(path.join(home, '.config'), { recursive: true });
const proc = spawn('/usr/bin/microsoft-edge', [
  '--headless=new', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
  '--disable-crash-reporter', '--disable-breakpad', '--no-first-run',
  `--window-size=${W},${H}`,
  '--remote-debugging-port=0', `--user-data-dir=${path.join(home, 'p')}`, 'about:blank',
], {
  env: {
    ...process.env,
    HOME: home,
    XDG_CONFIG_HOME: path.join(home, '.config'),
    XDG_CACHE_HOME: path.join(home, '.cache'),
  },
  stdio: ['ignore', 'pipe', 'pipe'],
});

const port = await new Promise((resolve, reject) => {
  let buf = '';
  proc.stderr.on('data', (c) => {
    buf += c.toString();
    const m = buf.match(/DevTools listening on ws:\/\/[^:]+:(\d+)\//);
    if (m) resolve(Number(m[1]));
  });
  setTimeout(() => reject(new Error('等 Edge 启动超时')), 30000);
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
await send('Emulation.setDeviceMetricsOverride', {
  width: W, height: H, deviceScaleFactor: 1, mobile: W < 500,
});
await send('Page.navigate', { url: BASE });
await sleep(2500);

// 切到指定页签
await evaluate(`document.querySelector('#tabs .seg-item[data-tab="${TAB}"]')?.click(); true`);
await sleep(3500);

const metrics = await evaluate(`(() => {
  const svgs = Array.from(document.querySelectorAll('#chart-area svg'));
  return svgs.map((s) => ({
    height: Math.round(s.getBoundingClientRect().height),
    width: Math.round(s.getBoundingClientRect().width),
  }));
})()`);
console.log('图表尺寸:', JSON.stringify(metrics));

const shot = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true });
writeFileSync(OUT, Buffer.from(shot.data, 'base64'));
console.log('已保存:', OUT);

proc.kill('SIGKILL');
process.exit(0);
