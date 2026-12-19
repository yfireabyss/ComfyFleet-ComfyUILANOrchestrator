/**
 * 产物预览的真实浏览器验证。
 *
 * 验证：点「最近完成」里的产物名 → 弹窗 → 媒体能加载 → 下载按钮在 → 关闭。
 * 用 Edge 的 CDP 协议，零依赖。
 *
 * 用法：node tests/preview-browser-test.js [地址]
 */
import { spawn } from 'node:child_process';
import { mkdtempSync, mkdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';

const BASE = process.argv[2] || 'http://192.168.188.11:8787/';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const home = mkdtempSync(path.join(tmpdir(), 'cf-preview-'));
mkdirSync(path.join(home, '.config'), { recursive: true });
const proc = spawn('/usr/bin/microsoft-edge', [
  '--headless=new', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
  '--disable-crash-reporter', '--disable-breakpad', '--no-first-run',
  '--window-size=900,1200', '--remote-debugging-port=0',
  `--user-data-dir=${path.join(home, 'p')}`, 'about:blank',
], {
  env: { ...process.env, HOME: home,
    XDG_CONFIG_HOME: path.join(home, '.config'), XDG_CACHE_HOME: path.join(home, '.cache') },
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
  const res = await send('Runtime.evaluate', {
    expression: expr, returnByValue: true, awaitPromise: true,
  });
  if (res.exceptionDetails) throw new Error(res.exceptionDetails.text);
  return res.result?.value;
};

let pass = 0;
let fail = 0;
const check = (name, ok, detail = '') => {
  console.log(`  ${ok ? 'ok  ' : 'FAIL'} ${name}${detail ? ' — ' + detail : ''}`);
  if (ok) pass++; else fail++;
};

await send('Page.enable');
await send('Emulation.setDeviceMetricsOverride', {
  width: 900, height: 1200, deviceScaleFactor: 1, mobile: false,
});
await send('Page.navigate', { url: BASE });
await sleep(2500);
await evaluate(`document.querySelector('#tabs .seg-item[data-tab="outputs"]')?.click(); true`);
await sleep(3500);

const links = await evaluate(`document.querySelectorAll('.recent-link').length`);
check('最近完成里有可点击的产物', links > 0, `${links} 个`);
const dlBtns = await evaluate(`document.querySelectorAll('.recent-download').length`);
check('每个产物横栏都有下载按钮', dlBtns === links && links > 0, `${dlBtns}/${links}`);
const previewBtns = await evaluate(`document.querySelectorAll('.recent-preview').length`);
check('每个产物横栏都有预览按钮', previewBtns === links && links > 0, `${previewBtns}/${links}`);

// 鼠标样式：可点击的元素移上去要是手型
const cursors = await evaluate(`(() => {
  const sels = [
    '#tabs .seg-item',
    '[data-action="outputs-refresh"]',
    '[data-action="outputs-prev"]',
    '.recent-link',
    '.recent-preview',
    '.recent-download',
  ];
  return sels.map((s) => {
    const el = document.querySelector(s);
    return el ? getComputedStyle(el).cursor : 'missing';
  });
})()`);
check('可点击元素都是手型光标', cursors.every((c) => c === 'pointer'), cursors.join(','));

// 翻页：下一页 / 上一页
const pager1 = await evaluate(`document.querySelector('#recent-page')?.textContent || ''`);
check('页码指示器存在', /第\s*\d+\s*\/\s*\d+\s*页/.test(pager1), pager1);
const firstFile = await evaluate(`document.querySelector('.recent-link')?.textContent || ''`);
await evaluate(`document.querySelector('[data-action="outputs-next"]')?.click(); true`);
// 轮询等页码变化 —— 产物多了以后接口要 1~2 秒，
// 固定 sleep(1300) 会误报「没翻页」
let pager2 = pager1;
for (let i = 0; i < 15; i++) {
  await sleep(400);
  pager2 = await evaluate(`document.querySelector('#recent-page')?.textContent || ''`);
  if (pager2 !== pager1) break;
}
check('下一页生效', pager2 !== pager1, pager2);
const secondFile = await evaluate(`document.querySelector('.recent-link')?.textContent || ''`);
check('翻页后产物确实换了', secondFile !== firstFile);
await evaluate(`document.querySelector('[data-action="outputs-prev"]')?.click(); true`);
let pager3 = pager2;
for (let i = 0; i < 15; i++) {
  await sleep(400);
  pager3 = await evaluate(`document.querySelector('#recent-page')?.textContent || ''`);
  if (pager3 === pager1) break;
}
check('上一页回到第一页', pager3 === pager1, pager3);

if (links > 0) {
  await evaluate(`document.querySelector('.recent-preview').click(); true`);
  await sleep(1000);

  const sheet = await evaluate(`document.querySelectorAll('.preview-sheet').length`);
  check('点击后弹出预览弹窗', sheet === 1, `${sheet} 个`);

  const media = await evaluate(`(() => {
    const el = document.querySelector('.preview-body img, .preview-body video, .preview-body audio');
    if (!el) return null;
    return { tag: el.tagName, src: el.getAttribute('src'), controls: el.hasAttribute('controls') };
  })()`);
  check('弹窗里有媒体元素', !!media, media ? `${media.tag}` : '没有');
  if (media) {
    check('媒体地址走 serv 产物代理', /api\/machines\/.*\/output\?/.test(media.src || ''),
      (media.src || '').slice(0, 90));
    if (media.tag === 'VIDEO') {
      check('视频带原生控件（暂停/拖动时间轴）', media.controls === true);
    }
  }

  const dl = await evaluate(`(() => {
    const a = document.querySelector('.preview-sheet .sheet-head a[download]');
    return a ? { text: a.textContent.trim(), href: a.getAttribute('href') } : null;
  })()`);
  check('弹窗里有下载按钮', !!dl && dl.text === '下载', dl ? dl.text : '没有');
  const noFoot = await evaluate(`!document.querySelector('.preview-sheet .sheet-foot')`);
  check('弹窗底部不再占一大块空间', noFoot);

  // 图片要真的加载出来（naturalWidth > 0）
  const loaded = await evaluate(`new Promise((resolve) => {
    const img = document.querySelector('.preview-body img');
    if (!img) return resolve('not-image');
    if (img.complete) return resolve(img.naturalWidth > 0 ? 'ok' : 'broken');
    img.onload = () => resolve(img.naturalWidth > 0 ? 'ok' : 'broken');
    img.onerror = () => resolve('broken');
    setTimeout(() => resolve('timeout'), 20000);
  })`);
  check('图片能真实加载', loaded === 'ok' || loaded === 'not-image', loaded);

  // Esc 关闭
  await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
  await sleep(400);
  const closed = await evaluate(`document.querySelectorAll('.preview-sheet').length === 0`);
  check('Esc 能关闭弹窗', closed);

  // 视频产物：验证原生控件、元数据、拖动时间轴
  const videoIdx = await evaluate(`(() => {
    const links = Array.from(document.querySelectorAll('.recent-link'));
    return links.findIndex((el) => /\\.(mp4|webm|mov)$/i.test(el.getAttribute('title') || ''));
  })()`);
  if (videoIdx >= 0) {
    await evaluate(`document.querySelectorAll('.recent-link')[${videoIdx}].click(); true`);
    await sleep(1200);
  } else {
    // 这一页不一定有视频（最近跑的可能是图片）——
    // 翻下一页找 mp4 的产物按钮
    console.log('  这一页没有 mp4，翻页找视频产物');
    await evaluate(`document.querySelector('[data-action="outputs-next"]')?.click(); true`);
    await sleep(1400);
    const chipIdx = await evaluate(`(() => {
      const links = Array.from(document.querySelectorAll('.recent-link'));
      return links.findIndex((el) => /\\.(mp4|webm|mov)$/i.test(el.getAttribute('title') || ''));
    })()`);
    if (chipIdx >= 0) {
      await evaluate(`document.querySelectorAll('.recent-link')[${chipIdx}].click(); true`);
      await sleep(1200);
    } else {
      console.log('  其他页也没找到 mp4，跳过视频验证');
    }
  }

  // 不管从哪条路径打开，下面验证播放器
  const hasVideo = await evaluate(`!!document.querySelector('.preview-body video')`);
  if (!hasVideo) {
    console.log('  没有可验证的视频产物，跳过播放器检查');
  } else {
    const v = await evaluate(`new Promise((resolve) => {
      const el = document.querySelector('.preview-body video');
      if (!el) return resolve(null);
      const snap = () => ({
        controls: el.hasAttribute('controls'),
        duration: el.duration,
        seekable: el.seekable?.length > 0,
        readyState: el.readyState,
      });
      if (el.readyState >= 1) return resolve(snap());
      el.onloadedmetadata = () => resolve(snap());
      setTimeout(() => resolve({ timeout: true }), 20000);
    })`);
    check('视频产物能打开播放器', !!v, v ? `duration=${v.duration}` : '没有 video 元素');
    if (v && !v.timeout) {
      check('视频带原生控件（暂停/时间轴）', v.controls === true);
      check('视频元数据可读（时长有效）', Number.isFinite(v.duration) && v.duration > 0,
        `${v.duration}s`);
      check('视频时间轴可拖动', v.seekable === true);
      // 真拖一下时间轴，看 currentTime 有没有跟上
      const seek = await evaluate(`new Promise((resolve) => {
        const el = document.querySelector('.preview-body video');
        if (!el || !Number.isFinite(el.duration) || el.duration < 2) return resolve('skip');
        const target = Math.min(1, el.duration / 3);
        el.currentTime = target;
        setTimeout(() => resolve(Math.abs(el.currentTime - target) < 0.6 ? 'ok' : 'fail'), 600);
      })`);
      check('拖动时间轴生效', seek === 'ok' || seek === 'skip', seek);
    }
    const vshot = await send('Page.captureScreenshot', { format: 'png' });
    const { writeFileSync } = await import('node:fs');
    writeFileSync('/home/fireabyss/31-Projects/comfyfleet-dev/.shots/video-preview.png',
      Buffer.from(vshot.data, 'base64'));
    console.log('  视频弹窗截图已保存');
    await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
    await sleep(300);
  }
}

// 成品页「刷新」必须有反馈：按钮变「刷新中…」并禁用，完成后有提示。
// 以前点了按钮什么都不变、页面不动（接口要 4~5 秒），像坏了。
await evaluate(`document.querySelector('#tabs .seg-item[data-tab="outputs"]')?.click(); true`);
await sleep(800);
const busyState = await evaluate(`(() => {
  const b = document.querySelector('[data-action="outputs-refresh"]');
  if (!b) return null;
  b.click();
  return { text: b.textContent, disabled: b.disabled };
})()`);
check('点刷新后按钮显示刷新中', busyState && busyState.disabled && /刷新/.test(busyState.text),
  JSON.stringify(busyState));
// 等它完成
let refreshed = false;
for (let i = 0; i < 20; i++) {
  await sleep(500);
  const done = await evaluate(`(() => {
    const b = document.querySelector('[data-action="outputs-refresh"]');
    return b && !b.disabled && b.textContent.trim() === '刷新';
  })()`);
  if (done) { refreshed = true; break; }
}
check('刷新完成后按钮恢复', refreshed);
const refreshToast = await evaluate(`Array.from(document.querySelectorAll('#toasts .toast')).map(t => t.textContent).join('|')`);
check('刷新完成有提示', /已刷新/.test(refreshToast), refreshToast);

// 下拉框必须有向下的三角 —— 不然跟普通输入框一模一样，看不出能展开
await evaluate(`document.querySelector('#tabs .seg-item[data-tab="charts"]')?.click(); true`);
await sleep(1200);
const selectArrow = await evaluate(`(() => {
  const el = document.querySelector('select.field');
  if (!el) return null;
  const cs = getComputedStyle(el);
  return {
    img: cs.backgroundImage && cs.backgroundImage !== 'none',
    pad: cs.paddingRight,
  };
})()`);
check('下拉框有向下三角', selectArrow && selectArrow.img, JSON.stringify(selectArrow));
check('下拉框右侧留了三角位置', selectArrow && parseFloat(selectArrow.pad) >= 24,
  selectArrow ? selectArrow.pad : 'none');

// toast 不堆叠：连点三次刷新，页面上最多只能有一条提示
await evaluate(`document.querySelector('#tabs .seg-item[data-tab="tasks"]')?.click(); true`);
await sleep(400);

// 宽屏下进度条必须可见（之前被 flex 挤扁，几乎看不见）。
// ⚠ 不能依赖真实任务 —— 任务随时可能跑完，界面就没进度条了。
// 往任务面板注入一个和真实结构一样的假行，量它的计算样式。
const bar = await evaluate(`(() => {
  const live = document.querySelector('#live-tasks');
  if (!live) return null;
  const probe = document.createElement('div');
  probe.className = 'task-row';
  probe.innerHTML = '<div class="task-top"><span class="task-name">探针</span></div>'
    + '<div class="task-bar"><div style="width:42%"></div></div>'
    + '<div class="text-[11px] text-ios-gray">42%</div>'
    + '<div class="task-eta"><span class="task-eta-label">预计完成</span></div>';
  live.appendChild(probe);
  const el = probe.querySelector('.task-bar');
  const r = el.getBoundingClientRect();
  const out = { w: Math.round(r.width), h: Math.round(r.height) };
  probe.remove();
  return out;
})()`);
check('宽屏下进度条可见', bar && bar.w > 100 && bar.h >= 8,
  bar ? `${bar.w}x${bar.h}` : '没有进度条');

await evaluate(`(() => {
  const b = document.querySelector('[data-action="refresh-monitor"]');
  if (b) { b.click(); b.click(); b.click(); }
  return true;
})()`);
await sleep(1200);
const toastCount = await evaluate(`document.querySelectorAll('#toasts .toast').length`);
check('连点刷新不堆叠 toast', toastCount <= 1, `${toastCount} 条`);

console.log(`\n═══ 结果：${pass} 通过，${fail} 失败 ═══`);
proc.kill('SIGKILL');
process.exit(fail ? 1 : 0);
