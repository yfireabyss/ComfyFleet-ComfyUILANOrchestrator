/**
 * 监控看板的前端渲染。
 *
 * 数据来源：
 *   - SSE 的 monitor 事件（服务端每次轮询 worker 后广播）
 *   - /api/monitor/series 拿历史曲线
 *
 * 界面上分四块：
 *   监控  每台机器的主机指标、GPU、服务状态
 *   任务  跨机器的 ComfyUI 执行任务、ETA、队列
 *   曲线  历史趋势
 *   调度  第二阶段的派活功能，当前只有入口
 */

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const esc = (text) =>
  String(text ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const state = {
  monitor: { machines: [] },
  series: {},
  auto: true,
  tab: 'monitor',
  chartMachine: '',
  chartRange: 60,
  expanded: new Set(),
  archive: [],
  phaseStats: null,
  archiveInstance: '',
  // 「最近完成」翻页 —— 档案永久保存，能翻到更早的产物
  outputs: [],
  outputsTotal: 0,
  outputsPage: 0,
  outputsLimit: 20,
  // 最近失败的任务（任务页「最近失败」卡片）
  failures: [],
  failuresTotal: 0,
  // worker 登记信息（/api/workers 的 connections）
  hostSelected: '',
  workerConns: [],
  workerEvents: [],
  mcps: [],
  jobs: [],
  queueTasks: [],
  queueJobs: [],
  expandedQueue: new Set(),
  queueTotal: 0,
  queuePage: 0,
  queueLimit: 20,
  queueDateFrom: '',
  queueDateTo: '',
  products: [],
  productsTotal: 0,
  productsPage: 0,
  productsLimit: 20,
  productsDateFrom: '',
  productsDateTo: '',
  launchConfigs: [],
  restartCommands: [],
  hangAlerts: [],
  incidents: [],
  manifest: null,
  // 这次会话里已经点过重跑的 prompt_id —— 避免重复提交
  rerunSent: new Set(),
};

/**
 * 界面的本地状态。
 *
 * 刷新页面要停在原来的位置，不能弹回第一页 —— 尤其曲线页，
 * 那页往往要看很久。所以页签、曲线页的机器与时间范围、滚动位置都存下来。
 */
const UI_KEY = 'cf-ui';

function saveUi() {
  try {
    localStorage.setItem(UI_KEY, JSON.stringify({
      tab: state.tab,
      hostSelected: state.hostSelected,
      chartMachine: state.chartMachine,
      chartRange: state.chartRange,
      auto: state.auto,
      scrollY: window.scrollY || 0,
    }));
  } catch { /* 无痕模式存不了，忽略 */ }
}

function loadUi() {
  try {
    const raw = localStorage.getItem(UI_KEY);
    if (!raw) return {};
    const saved = JSON.parse(raw);
    return saved && typeof saved === 'object' ? saved : {};
  } catch {
    return {};
  }
}

const CHART_METRICS = [
  // 一套颜色全图通用 —— 每张卡/主机都是独立图表，不会互相混淆：
  //   占用 = 蓝、温度 = 红、显存/内存占用 = 黄
  // 这样在每张图里，不管看的是哪张卡，颜色含义都一样，不用重新认。
  { key: 'cpu', label: 'CPU 总占用', unit: '%', max: 100, color: '#007aff', group: '占用率' },
  { key: 'mem', label: '内存占用', unit: '%', max: 100, color: '#ffd60a', group: '显存 / 内存' },
  { key: 'cpuTemp', label: 'CPU 温度', unit: '°C', max: null, color: '#ff3b30', group: '温度' },
  { key: 'g0Util', label: 'GPU0 利用率', unit: '%', max: 100, color: '#007aff', group: '占用率' },
  { key: 'g0Temp', label: 'GPU0 温度', unit: '°C', max: null, color: '#ff3b30', group: '温度' },
  { key: 'g0Mem', label: 'GPU0 显存', unit: '%', max: 100, color: '#ffd60a', group: '显存 / 内存' },
  { key: 'g1Util', label: 'GPU1 利用率', unit: '%', max: 100, color: '#007aff', group: '占用率' },
  { key: 'g1Temp', label: 'GPU1 温度', unit: '°C', max: null, color: '#ff3b30', group: '温度' },
  { key: 'g1Mem', label: 'GPU1 显存', unit: '%', max: 100, color: '#ffd60a', group: '显存 / 内存' },
];

// 图例按**语义**合并，不再一个指标一个标签。
// 之前 9 个指标排成 3 行、9 个圆角块，手机上占掉一大块地方，
// 而且颜色已经统一了，逐条列出来没有意义。
// 现在只有 3 个标签：占用率（蓝）、温度（红）、显存/内存（黄），
// 具体包含哪些指标放在 title 悬停提示里。
const CHART_LEGEND = [
  { name: '占用率', color: '#007aff', hint: 'CPU 总占用、GPU0/GPU1 利用率' },
  { name: '温度', color: '#ff3b30', hint: 'CPU 温度、GPU0/GPU1 温度' },
  { name: '显存 / 内存', color: '#ffd60a', hint: '内存占用、GPU0/GPU1 显存' },
];

// ─────────────────────────────────────────────── 工具

function fmtDuration(seconds) {
  if (seconds === null || seconds === undefined || seconds < 0) return '—';
  const s = Math.round(seconds);
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m${s % 60}s`;
  const h = Math.floor(s / 3600);
  return `${h}h${Math.floor((s % 3600) / 60)}m`;
}

function fmtBytes(n) {
  if (!n && n !== 0) return '—';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let v = Number(n);
  let i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  return `${v.toFixed(i ? 1 : 0)} ${units[i]}`;
}

/** 短时间：月-日 时:分。
 *
 * 用于「最近完成」那栏显示任务完成时刻。
 * ComfyUI 给的是**毫秒**时间戳（不是秒）——
 * 直接 new Date(1797518956315) 才是 2026-12-17，
 * 当成秒处理会变成 1970 年。
 */
function shortTime(ms) {
  if (!ms) return '—';
  const d = new Date(Number(ms));
  if (Number.isNaN(d.getTime())) return '—';
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

/** 「最近完成」那栏左侧显示什么。
 *
 * 显示**产物文件名** —— 那一串 prompt_id 对人没意义，
 * 看的人想知道的是「生成出来的是个什么东西」。
 * 没有文件名时才退回 prompt_id 前 12 位。
 */
function recentLabel(rec) {
  const file = (rec?.files || [])[0];
  if (!file) return String(rec?.prompt_id || '').slice(0, 12) || '—';
  // 新版 files 里存的是对象（带 subfolder/type/kind），旧版是纯字符串，都要兼容
  return typeof file === 'string' ? file : (file.filename || '—');
}

/** 从档案记录里取出产物列表。
 *
 * 档案里带的是 ComfyUI 的完整 history（comfy_history），
 * outputs 里按节点分组，每组有 images / gifs / videos / audio。
 */
function archiveOutputs(rec) {
  const groups = ((rec?.comfy_history || {}).outputs) || {};
  const list = [];
  for (const nodeOut of Object.values(groups)) {
    for (const kind of ['images', 'gifs', 'videos', 'audio']) {
      for (const item of (nodeOut?.[kind] || [])) {
        if (!item?.filename) continue;
        list.push({
          filename: item.filename,
          subfolder: item.subfolder || '',
          type: item.type || 'output',
          kind,
        });
      }
    }
  }
  return list;
}

/** 产物的访问地址。
 *
 * 走 serv 的代理：浏览器 → serv → worker → ComfyUI 的 /view。
 * machine 是 worker 名（如 10600），instance 是 ComfyUI 实例名（如 5060ti）——
 * 两个实例端口不同，必须带上才能从跑出它的那个实例取文件。
 */
function outputUrl(machine, instance, file) {
  const q = new URLSearchParams({
    filename: file.filename || '',
    subfolder: file.subfolder || '',
    type: file.type || 'output',
    instance: instance || '',
  });
  return `api/machines/${encodeURIComponent(machine)}/output?${q}`;
}

/** 打开产物预览弹窗。
 *
 * 图片直接看，视频与音频用浏览器原生播放器 ——
 * 原生控件自带暂停、拖动时间轴、音量，不用自己写播放器。
 * 「下载」放在标题栏里、关闭按钮左边 ——
 * 底部再来一整块按钮区太占地方，看着很空。
 */
// ─────────────────────────────────────────────── 文本类产物（ASR 转写 / 字幕 / 日志）

// 文本类扩展名：这些产物要在页内直接看内容，而不是点开变下载。
const TEXT_EXTS = ['txt', 'md', 'json', 'srt', 'vtt', 'csv', 'tsv', 'log'];

/** 文件名是不是文本类。 */
function isTextName(fn) {
  const ext = (String(fn || '').split('.').pop() || '').toLowerCase();
  return TEXT_EXTS.includes(ext);
}

/** 打开文本预览弹窗：页内 fetch 内容直接读，不跳新标签、不下载。
 *
 * 大文件只显示前 1 MB 并提示，避免一次读进几 MB 卡住页面。
 */
async function openTextPreview(url, name) {
  const root = $('#modal-root');
  if (!root || !url) return;
  const MAX = 1024 * 1024;
  root.innerHTML = `
    <div class="backdrop">
      <div class="sheet preview-sheet" role="dialog" aria-modal="true">
        <div class="sheet-head">
          <div class="flex items-start justify-between gap-3">
            <div class="min-w-0">
              <h3 class="text-[15px] font-semibold truncate" title="${esc(name)}">${esc(name)}</h3>
              <p class="mt-0.5 text-[11px] text-ios-gray">文本预览</p>
            </div>
            <div class="flex shrink-0 items-center gap-2">
              <a class="btn-tiny" href="${esc(url)}" download="${esc(name)}"
                title="下载 ${esc(name)}">下载</a>
              <button class="btn-tiny" data-preview-close>关闭</button>
            </div>
          </div>
        </div>
        <div class="sheet-body preview-body"><p class="p-8 text-center text-[13px] text-ios-gray">正在读取…</p></div>
      </div>
    </div>`;
  const close = () => {
    root.innerHTML = '';
    root.onclick = null;
    document.removeEventListener('keydown', onKey);
  };
  const onKey = (e) => { if (e.key === 'Escape') close(); };
  root.onclick = (e) => {
    if (e.target.classList.contains('backdrop') || e.target.closest('[data-preview-close]')) close();
  };
  document.addEventListener('keydown', onKey);
  try {
    const headers = {};
    if (window.__CF_TOKEN__) headers['X-CF-Token'] = window.__CF_TOKEN__;
    const resp = await fetch(url, { headers });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const size = Number(resp.headers.get('content-length') || 0);
    let text = await resp.text();
    let cut = false;
    if (text.length > MAX) { text = text.slice(0, MAX); cut = true; }
    const body = root.querySelector('.preview-body');
    if (!body) return;
    body.innerHTML = `
      ${cut || size > MAX
        ? `<p class="mb-2 text-[11px] text-ios-gray">文件较大${size ? `（${Math.round(size / 1024)} KB）` : ''}，只显示前 ${Math.round(MAX / 1024)} KB。</p>`
        : ''}
      <pre class="text-file-view">${esc(text) || '（空文件）'}</pre>`;
  } catch (err) {
    const body = root.querySelector('.preview-body');
    if (body) body.innerHTML = `<p class="p-8 text-center text-[13px] text-ios-gray">读取失败：${esc(String(err.message || err))}</p>`;
  }
}

function openOutputPreview(machine, instance, file) {
  const root = $('#modal-root');
  if (!root) return;
  const url = outputUrl(machine, instance, file);
  const name = file.filename || '产物';
  const ext = (name.split('.').pop() || '').toLowerCase();
  const isImage = ['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp'].includes(ext);
  const isVideo = ['mp4', 'webm', 'mov', 'mkv', 'avi'].includes(ext);
  const isAudio = ['mp3', 'wav', 'ogg', 'flac', 'm4a', 'aac'].includes(ext);
  // 文本类（ASR 转写 / 字幕 / 日志）：页内直接读内容
  if (isTextName(name)) { openTextPreview(url, name); return; }

  let media;
  if (isImage) {
    media = `<img class="preview-media" src="${esc(url)}" alt="${esc(name)}">`;
  } else if (isVideo) {
    media = `<video class="preview-media" controls preload="metadata" playsinline src="${esc(url)}"></video>`;
  } else if (isAudio) {
    media = `<div class="p-6"><audio class="w-full" controls preload="metadata" src="${esc(url)}"></audio></div>`;
  } else {
    media = `<p class="p-8 text-center text-[13px] text-ios-gray">这类文件不支持在线预览，点下面的按钮下载后查看。</p>`;
  }

  const where = [machine, instance, file.subfolder].filter(Boolean).map(esc).join(' · ');
  root.innerHTML = `
    <div class="backdrop">
      <div class="sheet preview-sheet" role="dialog" aria-modal="true">
        <div class="sheet-head">
          <div class="flex items-start justify-between gap-3">
            <div class="min-w-0">
              <h3 class="text-[15px] font-semibold truncate" title="${esc(name)}">${esc(name)}</h3>
              <p class="mt-0.5 text-[11px] text-ios-gray">${where}</p>
            </div>
            <div class="flex shrink-0 items-center gap-2">
              <a class="btn-tiny" href="${esc(url)}" download="${esc(name)}"
                title="下载 ${esc(name)}">下载</a>
              <button class="btn-tiny" data-preview-close>关闭</button>
            </div>
          </div>
        </div>
        <div class="sheet-body preview-body">${media}</div>
      </div>
    </div>`;

  // 点背景或「关闭」或 Esc 收起；点弹窗内部不动
  const close = () => {
    root.innerHTML = '';
    root.onclick = null;
    document.removeEventListener('keydown', onKey);
  };
  const onKey = (e) => { if (e.key === 'Escape') close(); };
  root.onclick = (e) => {
    if (e.target.classList.contains('backdrop') || e.target.closest('[data-preview-close]')) {
      close();
    }
  };
  document.addEventListener('keydown', onKey);
}

/**
 * 队列任务撤回流程（用户点「撤回」按钮后）：
 *   1. 二次确认
 *   2. POST 撤回 → serv 建撤回指令并下发给 worker
 *   3. **轮询等 worker 真正把任务从 ComfyUI 现场撤回**（worker 确认 prompt 已离开队列）
 *   4. 撤回成功 → 弹「撤回成功」对话框，点确定关闭
 *   5. 撤回失败 → 弹「撤回失败」并说明原因
 * 任务本身不会被移除出队列，状态标为「已撤回」。
 */
async function cancelQueueTaskFlow(id, no) {
  const ok = await confirmDialog({
    title: '撤回任务',
    message: `确定撤回队列任务 #${no}？撤回后 worker 会到 ComfyUI 现场中断它，显卡随即释放。`,
    okText: '撤回', cancelText: '再想想',
  });
  if (!ok) return;
  let r;
  try {
    r = await api(`api/queue-tasks/${id}/cancel`, { method: 'POST', body: {} });
  } catch (err) {
    await confirmDialog({ title: '撤回失败', message: String(err.message || err), okText: '知道了', cancelText: '' });
    return;
  }
  // 已被 worker 领走 → 有撤回指令，要等 worker 确认；否则任务根本还没跑，直接算成功
  const hasCmd = Number(r?.cancel_command || 0) > 0;
  if (hasCmd) {
    const done = await waitCancelConfirmed(id, 90);
    if (!done.ok) {
      await confirmDialog({
        title: '撤回未完成',
        message: `任务 #${no} 的撤回指令已下发，但 worker 没能确认任务已从 ComfyUI 队列移除${done.message ? '：\n' + done.message : ''}。\n它可能仍占用显卡，请稍后刷新查看。`,
        okText: '知道了', cancelText: '',
      });
      loadQueueTasks();
      return;
    }
  }
  await confirmDialog({
    title: '撤回成功',
    message: `任务 #${no} 已撤回${hasCmd ? '，ComfyUI 已释放该任务占用的显卡' : ''}。\n任务仍保留在队列中，状态为「已撤回」。`,
    okText: '确定', cancelText: '', kind: 'good',
  });
  loadQueueTasks();
}

/** 轮询撤回指令状态，直到 worker 确认（done/failed）。 */
async function waitCancelConfirmed(id, maxWaitSec = 90) {
  const t0 = Date.now();
  while (Date.now() - t0 < maxWaitSec * 1000) {
    let st;
    try { st = await api(`api/queue-tasks/${id}/cancel-status`); }
    catch (err) { return { ok: false, message: String(err.message || err) }; }
    if (st?.state === 'done') return { ok: true, message: '' };
    if (st?.state === 'failed') return { ok: false, message: String(st.message || '') };
    await new Promise((r) => setTimeout(r, 1200));
  }
  return { ok: false, message: '等待 worker 确认超时' };
}

function toast(message, kind = '') {
  const box = $('#toasts');
  if (!box) return;
  // 同一时刻只留一条 —— 之前连点几次「刷新」就叠成一列，
  // 把页面上方的任务卡片全挡住了（实测）。
  box.replaceChildren();
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.textContent = message;
  box.append(el);
  // 旧定时器只会在旧的（已被移除的）节点上调用 remove，不影响新 toast
  setTimeout(() => el.remove(), 2000);
}

/**
 * 通用确认弹窗：返回 Promise<boolean>。
 * 点「确定」/「取消」/点遮罩 → resolve；Esc 也 resolve(false)。
 */
function confirmDialog({ title = '确认', message = '', okText = '确定', cancelText = '取消', kind = '' } = {}) {
  return new Promise((resolve) => {
    const root = $('#modal-root');
    if (!root) { resolve(true); return; }
    root.innerHTML = `
      <div class="backdrop">
        <div class="sheet" role="dialog" aria-modal="true" style="max-width:22rem">
          <div class="sheet-head">
            <h3 class="text-[15px] font-semibold ${kind === 'good' ? 'text-[#34c759]' : ''}">${esc(title)}</h3>
            ${message ? `<p class="mt-1 text-[13px] text-ios-gray leading-relaxed">${esc(message)}</p>` : ''}
          </div>
          <div class="sheet-foot">
            ${cancelText ? `<button class="btn" data-dlg-cancel>${esc(cancelText)}</button>` : ''}
            <button class="btn ${kind === 'good' ? 'btn-primary' : ''}" data-dlg-ok>${esc(okText)}</button>
          </div>
        </div>
      </div>`;
    const done = (v) => { root.innerHTML = ''; root.onclick = null; resolve(v); };
    root.onclick = (e) => {
      if (e.target.closest('[data-dlg-ok]')) return done(true);
      if (e.target.closest('[data-dlg-cancel]')) return done(false);
      if (e.target.classList.contains('backdrop')) return done(false);
    };
    const onKey = (e) => {
      if (e.key === 'Escape') { document.removeEventListener('keydown', onKey); done(false); }
      if (e.key === 'Enter') { document.removeEventListener('keydown', onKey); done(true); }
    };
    document.addEventListener('keydown', onKey);
  });
}

async function api(path, { method = 'GET', body } = {}) {
  const headers = {};
  if (body) headers['Content-Type'] = 'application/json';
  if (window.__CF_TOKEN__) headers['X-CF-Token'] = window.__CF_TOKEN__;
  const resp = await fetch(path, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
  return data;
}

/** 给本地 /api/ 媒体/下载链接带上 token（<img>/<video>/<a download> 不会走 fetch 的 header；
 *  cookie 不可用或被拦截时也能正常加载产物）。 */
function withToken(url) {
  const u = String(url || '');
  if (!u || !window.__CF_TOKEN__) return u;
  if (!u.startsWith('/api/') && !u.startsWith(location.origin + '/api/')) return u;
  return u + (u.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(window.__CF_TOKEN__);
}

// ─────────────────────────────────────────────── 主题

function applyTheme(theme) {
  document.documentElement.classList.toggle('dark', theme === 'dark');
  const meta = document.querySelector('meta[name="theme-color"]:not([media])');
  if (meta) meta.content = theme === 'dark' ? '#000000' : '#f2f2f7';
  try { localStorage.setItem('cf-theme', theme); } catch { /* 无痕模式 */ }
}

function toggleTheme() {
  const next = document.documentElement.classList.contains('dark') ? 'light' : 'dark';
  applyTheme(next);
  toast(`外观：${next === 'dark' ? '深色' : '浅色'}`);
}

// ─────────────────────────────────────────────── 页签

function moveThumb(group) {
  if (!group) return;
  const active = group.querySelector('.seg-item[aria-selected="true"]');
  const thumb = group.querySelector('.seg-thumb');
  if (!active || !thumb) return;
  const parent = group.getBoundingClientRect();
  const rect = active.getBoundingClientRect();
  thumb.style.width = `${rect.width}px`;
  thumb.style.transform = `translateX(${rect.left - parent.left}px)`;
}

/**
 * 绑定分段控件。
 *
 * silentInit 为 true 时，初始化只摆好选中样式，不触发 onPick ——
 * 否则初始化会强制选中第一项，把「刷新后要停在原页签」的设置冲掉。
 */
function bindSegmented(group, onPick, attribute, { silentInit = false, initialTab = null } = {}) {
  if (!group) return;
  const items = Array.from(group.querySelectorAll('.seg-item'));
  const thumb = group.querySelector('.seg-thumb');
  const select = (item, silent = false) => {
    items.forEach((i) => i.setAttribute('aria-selected', String(i === item)));
    if (thumb) {
      const parent = group.getBoundingClientRect();
      const rect = item.getBoundingClientRect();
      thumb.style.width = `${rect.width}px`;
      thumb.style.transform = `translateX(${rect.left - parent.left}px)`;
    }
    if (!silent) onPick(item.getAttribute(attribute));
  };
  items.forEach((item) => item.addEventListener('click', () => select(item)));

  // 初始选中哪个页签？
  // 优先用 initialTab（刷新后要停在上次的页签），
  // 退化到 HTML 里标了 aria-selected 的那项，再退化到第一项。
  //
  // 这里**不能**用 requestAnimationFrame 延迟 —— 那会让初始化跑在
  // 恢复逻辑之后，把高亮又改回第一项。表现就是「刷新后停在第 2 页
  // 但标签高亮跑到第 1 页」。
  let target = null;
  if (initialTab) target = items.find((i) => i.getAttribute(attribute) === initialTab);
  if (!target) target = items.find((i) => i.getAttribute('aria-selected') === 'true');
  if (!target) target = items[0];
  if (target) select(target, silentInit);
}

/** 选中指定的页签（不经过 onPick，调用方自己处理）。 */
function pickTabSilently(tab) {
  const group = $('#tabs');
  if (!group) return false;
  const item = group.querySelector(`.seg-item[data-tab="${tab}"]`);
  if (!item) return false;
  const items = Array.from(group.querySelectorAll('.seg-item'));
  const thumb = group.querySelector('.seg-thumb');
  items.forEach((i) => i.setAttribute('aria-selected', String(i === item)));
  if (thumb) {
    const parent = group.getBoundingClientRect();
    const rect = item.getBoundingClientRect();
    thumb.style.width = `${rect.width}px`;
    thumb.style.transform = `translateX(${rect.left - parent.left}px)`;
  }
  return true;
}

function selectTab(tab) {
  state.tab = tab;
  $$('[data-panel]').forEach((p) => p.classList.toggle('hidden', p.dataset.panel !== tab));
  saveUi();
  if (tab === 'monitor') loadSeries();
  if (tab === 'queue') { state.queuePage = 0; loadQueueTasks(); }
  if (tab === 'products') { state.productsPage = 0; loadProducts(); }
  if (tab === 'management') { loadComfyMgmt(); loadFailures(); }
}

// ─────────────────────────────────────────────── 总览

function renderOverview() {
  const box = $('#overview');
  if (!box) return;
  const allMachines = state.monitor.machines || [];
  if (!allMachines.length) {
    box.innerHTML = '<p class="col-span-4 py-6 text-center text-[12px] text-ios-gray">还没有收到数据，检查 worker 是否在运行。</p>';
    return;
  }
  // 顶部：Worker 在线数 / 在跑任务数 = 全体真实总数（集群状态）；
  // CPU/内存/GPU 温度 = 所选主机（数据源跟随主机下拉）
  const chosenHost = allMachines.find((m) => m.name === state.hostSelected) || allMachines[0];
  const online = allMachines.filter((m) => m.online).length;
  let running = 0;
  for (const m of allMachines) {
    for (const c of m.comfy || []) if (c.current) running += 1;
  }
  let maxCpu = 0;
  let maxMem = 0;
  let maxGpuTemp = 0;
  if (chosenHost) {
    const host = chosenHost.host || {};
    maxCpu = host.cpu?.total ?? chosenHost.cpu_percent ?? 0;
    maxMem = host.memory?.percent ?? chosenHost.memory_percent ?? 0;
    for (const g of chosenHost.gpus || []) maxGpuTemp = Math.max(maxGpuTemp, g.temp_c || 0);
  }
  const cards = [
    { label: 'Worker 在线', value: `${online}/${allMachines.length}`, tone: online === allMachines.length ? 'good' : 'bad' },
    { label: 'CPU 占用', value: `${Math.round(maxCpu)}%`, tone: maxCpu > 85 ? 'warn' : '' },
    { label: '内存占用', value: `${Math.round(maxMem)}%`, tone: maxMem > 90 ? 'bad' : maxMem > 75 ? 'warn' : '' },
    { label: 'GPU 最高温', value: maxGpuTemp ? `${Math.round(maxGpuTemp)}°` : '—', tone: maxGpuTemp > 85 ? 'bad' : maxGpuTemp > 75 ? 'warn' : 'good' },
  ];
  box.innerHTML = cards.map((c) =>
    `<div class="stat ${c.tone}"><span class="stat-value">${esc(c.value)}</span>` +
    `<span class="stat-label">${esc(c.label)}</span></div>`).join('');

  const summary = $('#cluster-summary');
  if (summary) {
    summary.classList.toggle('hidden', allMachines.length === 0);
    const dot = summary.querySelector('span[data-count]');
    if (dot) dot.textContent = `Worker ${online}/${allMachines.length} 在线 · ${running} 个任务在跑`;
  }
}

// ─────────────────────────────────────────────── 主机卡片

function cpuCores(cores) {
  if (!cores || !cores.length) return '';
  // 每个核一个小方块，按占用上色
  const blocks = cores.map((v) => {
    const color = v > 85 ? 'bg-ios-red' : v > 60 ? 'bg-ios-orange' : v > 20 ? 'bg-ios-blue' : 'bg-black/12 dark:bg-white/15';
    return `<span class="h-3 flex-1 rounded-[3px] ${color}" title="${v}%"></span>`;
  }).join('');
  return `<div class="flex gap-[3px]">${blocks}</div>`;
}

function bar(pct, color = 'bg-ios-blue') {
  const v = Math.max(0, Math.min(100, Number(pct) || 0));
  return `<div class="h-1.5 w-full overflow-hidden rounded-full bg-black/8 dark:bg-white/12">
    <div class="h-full rounded-full ${color}" style="width:${v}%"></div></div>`;
}

function metricRow(label, value, extra = '') {
  return `<div class="flex items-baseline justify-between gap-2 text-[12px]">
    <span class="shrink-0 whitespace-nowrap text-ios-gray">${esc(label)}</span>
    <span class="min-w-0 text-right font-mono">${esc(value)}</span></div>${extra}`;
}

// 每张显卡一个固定配色，方便一眼分清是哪张卡
const GPU_COLORS = ['#007aff', '#ff9500', '#af52de', '#34c759', '#ff2d55', '#30b0c7'];

/** 按显卡型号名取一个稳定的颜色。
 *
 * 同一个型号在任何地方都是同一个颜色 ——
 * 曲线页的标题、任务页的标签都用它，一眼能对上。
 */
function gpuColorByName(name) {
  const key = String(name || '').trim();
  if (!key) return GPU_COLORS[0];
  const rules = [
    [/4070/i, '#007aff'],      // 蓝
    [/5060/i, '#ff9500'],       // 橙
    [/4090|4080/i, '#af52de'],  // 紫
    [/3090|3080/i, '#34c759'],  // 绿
    [/5090|5080/i, '#ff2d55'],  // 红
    [/a\d{4}|m[123]\d/i, '#30b0c7'],  // 青
  ];
  for (const rule of rules) {
    if (rule[0].test(key)) return rule[1];
  }
  // 认不出来就按名字哈希，保证同一个名字永远同一个颜色
  let hash = 0;
  for (let i = 0; i < key.length; i++) hash = (hash * 31 + key.charCodeAt(i)) >>> 0;
  return GPU_COLORS[hash % GPU_COLORS.length];
}

/** 去掉显卡型号名里那些啰嗦的前缀，只留好认的部分。 */
function shortGpuName(name) {
  const key = String(name || '').trim();
  const m = key.match(/RTX\s*([A-Z]*\d{4}\w*)/i);
  if (m) return `RTX ${m[1].toUpperCase()}`;
  return key || 'GPU';
}

function gpuModelName(name) {
  const s = String(name || '');
  const m = s.match(/RTX\s*(\d{4})\s*(Ti)?/i);
  if (m) return m[1] + (m[2] ? 'ti' : '');
  return s.replace(/^NVIDIA\s+/i, '') || 'GPU';
}

function gpuBlock(gpu, index) {
  const temp = gpu.temp_c;
  const tempTone = temp > 85 ? 'text-ios-red' : temp > 75 ? 'text-ios-orange' : '';
  const power = gpu.power_limit_w ? `${gpu.power_w} / ${gpu.power_limit_w} W` : `${gpu.power_w} W`;
  // 每张卡一个颜色，标题和进度条都用它，一眼能认出是哪张卡
  const color = gpuColorByName(gpu.name);

  // 显存条的百分比必须**自己算**「已用 ÷ 总量」。
  //
  // ⚠ 以前用的是 gpu.mem_pct —— 那是 NVML 的**显存带宽利用率**
  // （这会儿有多少显存带宽在被读写），**不是显存占用率**。
  // 于是文字写着「11688 / 12282 MB」（快满了），
  // 紫色条却只显示 30%，甚至一条几乎空的 —— 数字和条对不上。
  const memPct = gpu.mem_total_mb
    ? Math.min(100, Math.max(0, (gpu.mem_used_mb / gpu.mem_total_mb) * 100))
    : (gpu.mem_pct ?? 0);
  // 外部渲染进程（Blender）占卡：ComfyUI 队列是空的，但显卡被人用了 —— 不能派活
  const extBusy = gpu.external_busy
    ? `<div class="mt-1 text-[11px] text-ios-orange">Blender 渲染占用 · 不派活${(gpu.external_busy_pids || []).length ? ' · PID ' + gpu.external_busy_pids.join(', ') : ''}</div>`
    : '';
  return `<div class="rounded-xl bg-black/3 dark:bg-white/6 p-2.5">
    <div class="flex items-baseline justify-between gap-2">
      <span class="flex min-w-0 items-baseline gap-1.5 text-[12px] font-medium">
        <span class="inline-block h-3 w-1 shrink-0 rounded-full" style="background:${color}"></span>
        <span class="truncate" style="color:${color}" title="${esc(gpu.name)}">GPU${index} · ${esc(gpuModelName(gpu.name))}</span>
      </span>
      <span class="font-mono text-[13px] font-semibold ${tempTone}">${temp}°C</span>
    </div>
    ${extBusy}
    <div class="mt-1.5 space-y-1.5">
      ${metricRow('利用率', `${gpu.util_pct ?? 0}%`, bar(gpu.util_pct, 'bg-ios-green'))}
      ${metricRow('显存', `${memPct.toFixed(1)}%`,
                  bar(memPct, 'bg-ios-purple'))}
      ${metricRow('功耗', power, bar(gpu.power_limit_w ? (gpu.power_w / gpu.power_limit_w) * 100 : 0, 'bg-ios-orange'))}
      ${metricRow('核心频率', `${gpu.clock_sm_mhz ?? '—'} MHz`)}
    </div>
  </div>`;
}

function hostCard(machine) {
  const host = machine.host || {};
  const cpu = host.cpu || {};
  const mem = host.memory || {};
  const temps = host.temps || {};
  const cpuTemps = Object.entries(temps.cpu || {});
  const boardTemps = Object.entries(temps.board || {});

  // 温度显示：只要**一个数** —— CPU 最高核心温度。
  //
  // ⚠ 没有 CPU 温度时会退回显示 ACPI 热区温度（TZ00 这类）。
  // 那个**不是 CPU 温度** —— 它是 BIOS 报的一个笼统的环境/热区读数，
  // 满载时也就 27~30°C（就是室温），看着像「CPU 温度很低」，其实是误导。
  // 所以必须标清楚它是什么。
  //
  // 之前把六个核心全列出来，又铺了三行 —— 看的人根本抓不到重点。
  const tempEntries = cpuTemps.length
    ? (() => {
        const pick = (re) => cpuTemps.find(([k]) => re.test(k));
        // 优先「最高核心」，其次「封装温度」
        const hot = pick(/Max/i) || pick(/Package/i) || cpuTemps[0];
        return hot ? `${hot[1]}°C（CPU 最高）` : '—';
      })()
    : boardTemps.length
      ? boardTemps.map(([k, v]) => `${v}°C（ACPI 热区）`).join(' · ')
      : '无温度数据（未装 LibreHardwareMonitor）';

  const online = machine.online !== false;
  // 多主机适配：每台 worker（主机）都带自己的连接登记信息（IP / 版本 / 更新失败）
  const conn = (state.workerConns || []).find((c) => c.name === machine.name) || {};
  const hostname = host.hostname || conn.hostname || machine.name;
  const subParts = [hostname];
  if (conn.ip) subParts.push(conn.ip);
  if (conn.version) subParts.push(`v${conn.version}`);
  if (host.os) subParts.push(host.os);
  if (machine.latencyMs !== undefined) subParts.push(`延迟 ${machine.latencyMs}ms`);
  const updateFailed = conn.update_status === 'failed';

  return `<div class="card">
    ${updateFailed ? `<p class="card-sub p-4 pb-0 text-ios-red">更新失败${conn.update_error ? '：' + esc(conn.update_error) : ''}</p>` : ''}
    <div class="space-y-3 p-4">
      <!-- 任务进度（来自任务页「正在执行」—— 合并到监控页最上方） -->
      <div>
        <div class="mb-1.5 text-[12px] font-semibold">任务进度</div>
        ${(() => {
          const rows = (machine.comfy || []).filter((c) => c.current)
            .map((c) => comfyProgressBlock(machine, c)).join('');
          return rows ? `<div class="space-y-2">${rows}</div>`
            : '<p class="text-[12px] text-ios-gray">当前没有正在执行的任务。</p>';
        })()}
      </div>

      <!-- 显卡被外部渲染进程（Blender）占用 → 该实例暂停派活 -->
      ${(() => {
        const busyInsts = (machine.comfy || []).filter((c) => c.gpu_busy);
        if (!busyInsts.length) return '';
        return `<div class="rounded-lg bg-ios-orange/10 px-2.5 py-1.5 text-[12px] text-ios-orange">
          ${busyInsts.map((c) => `${esc(shortGpuName(c.name))} 显卡被 Blender 渲染占用，暂停派活`).join(' · ')}
        </div>`;
      })()}

      <!-- GPU -->
      ${machine.gpus?.length ? `<div>
        <div class="mb-1.5 text-[12px] font-semibold">显卡</div>
        <div class="grid gap-2 sm:grid-cols-2">${machine.gpus.map(gpuBlock).join('')}</div>
      </div>` : ''}

      <!-- CPU / 主机（放在显卡下面） -->
      <div class="rounded-xl bg-black/3 dark:bg-white/6 p-2.5">
        <div class="mb-2 text-[12px] font-semibold">主机</div>
        <div class="space-y-1.5">
          ${metricRow(`CPU 占用（${cpu.core_count || 0} 核）`, `${cpu.total ?? 0}%`, bar(cpu.total, 'bg-ios-blue'))}
          ${(host.cpu_clock_mhz || host.cpu_power_w) ? metricRow('CPU 频率 / 功耗', `${host.cpu_clock_mhz ? Math.round(host.cpu_clock_mhz) + ' MHz' : '—'}${host.cpu_power_w ? ' · ' + Number(host.cpu_power_w).toFixed(1) + ' W' : ''}`) : ''}
          <div class="mt-1.5">${cpuCores(cpu.cores)}</div>
          <div class="flex justify-between text-[10px] text-ios-gray"><span>0%</span><span>逐核占用</span><span>100%</span></div>
          ${metricRow('内存', `${mem.used_gb ?? '—'} / ${mem.total_gb ?? '—'} GB (${mem.percent ?? 0}%)`, bar(mem.percent, 'bg-ios-purple'))}
          ${metricRow('温度', tempEntries)}

        </div>
      </div>

    </div>
  </div>`;
}

function renderHosts() {
  const box = $('#host-list');
  if (!box) return;
  const machines = state.monitor.machines || [];
  if (!machines.length) {
    box.innerHTML = `<div class="card"><div class="flex flex-col items-center gap-3 px-6 py-12 text-center">
      <div class="grid size-12 place-items-center rounded-2xl bg-black/5 dark:bg-white/10">
        <svg class="size-6 fill-current opacity-40" viewBox="0 0 24 24"><path d="M4 5h16v10H4V5Zm0 12h16v2H4v-2Zm2-9v6h12V8H6Z"/></svg>
      </div>
      <div>
        <p class="text-[14px] font-semibold">还没有连上任何 worker</p>
        <p class="mt-1 text-[12px] text-ios-gray">在配置里加上 workers 段，或者检查 worker 是否在运行。</p>
      </div>
    </div></div>`;
    return;
  }
  // 主机下拉：选择要显示的主机（多 worker 时切换）；选项只在列表变化时重建
  const sel = $('#host-select');
  const sig = machines.map((m) => `${m.name}:${m.workerLabel || ''}`).join('|');
  if (sel) {
    if (state._hostSig !== sig) {
      sel.innerHTML = machines.map((m) =>
        `<option value="${esc(m.name)}">${esc(m.workerLabel || m.name)}</option>`).join('');
      state._hostSig = sig;
    }
    if (!state.hostSelected || !machines.some((m) => m.name === state.hostSelected)) {
      state.hostSelected = machines[0].name;
    }
    sel.value = state.hostSelected;
  }
  const cnt = $('#host-count');
  if (cnt) cnt.textContent = `共 ${machines.length} 台主机`;
  const chosen = machines.find((m) => m.name === state.hostSelected) || machines[0];
  box.innerHTML = hostCard(chosen);
}

// ─────────────────────────────────────────────── 任务页

// ─────────────────────────────────────────────── 预计完成时间

/**
 * 把「预计结束时刻」格式化成给人看的文本。
 *
 * 显示绝对完成时刻而不是倒计时 —— 倒计时在每次心跳刷新页面时
 * 会被重新校准，数字会跳；绝对时刻不会跳。
 *
 * 跨天要标出来：今天 23:50 跑完的任务，完成时刻是明天 01:20，
 * 光写「01:20」会让人以为已经过了。
 */
function etaEndText(eta) {
  const end = eta?.eta_end;
  if (!end) return null;
  const d = new Date(Number(end));
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');

  // 按「日期归零」算相差几天，跨月跨年都不会算错
  const now = new Date();
  const endDay = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const dayDiff = Math.round((endDay - today) / 86400000);

  if (dayDiff === 0) return `${hh}:${mm}`;
  if (dayDiff === 1) return `明日 ${hh}:${mm}`;
  if (dayDiff > 1) return `${dayDiff} 天后 ${hh}:${mm}`;
  // 已经是过去的时间（估过头了）—— 显示完整日期，
  // 千万别显示成「-320 天后」这种鬼话
  return `${d.getFullYear()}/${d.getMonth() + 1}/${d.getDate()} ${hh}:${mm}`;
}

// ─────────────────────────────────────────────── 预计完成时间
//
// 服务端给的是「预计结束时刻」（eta_end），界面直接显示这个时刻。
// 不显示倒计时 —— 倒计时每次心跳刷新都会被重新校准，
// 数字会来回跳（用户反馈过「刷新一下又从头开始」）。
// 绝对时刻不会跳，刷新页面看到的也是同一个值。
// 服务端每次心跳重算 eta_end，所以它反映的是真实进度。

/** 可信度小标签：只用一个色点 + 文字，不再铺开一堆明细。 */
function confidenceTag(confidence) {
  if (!confidence || confidence === 'none') {
    return '<span class="text-[12px] font-normal text-ios-gray">待估</span>';
  }
  const map = {
    high: { text: '较准', cls: 'text-emerald-600 dark:text-emerald-400' },
    medium: { text: '参考', cls: 'text-amber-600 dark:text-amber-400' },
    low: { text: '粗估', cls: 'text-ios-gray' },
  };
  const item = map[confidence] || map.low;
  return `<span class="text-[12px] font-normal ${item.cls}">${item.text}</span>`;
}

/** ETA 的分段明细（接口里保留，看板默认不铺开）。 */
function etaBreakdown(eta) {
  const parts = eta?.breakdown || [];
  if (!parts.length) return '';
  return `<div class="mt-1.5 space-y-0.5 rounded-lg bg-black/4 dark:bg-white/8 p-2">
    ${parts.map((b) => `<div class="flex items-baseline justify-between gap-2 text-[11px]">
      <span class="text-ios-gray">${b.kind === 'current' ? '当前' : '后续'} · ${esc(b.phase)}</span>
      <span class="font-mono">${esc(b.detail || '')}</span>
    </div>`).join('')}
  </div>`;
}

function comfyProgressBlock(machine, comfy) {
  const cur = comfy.current;
  const eta = comfy.eta || {};
  // 显示**预计完成时刻**，不是倒计时
  const endText = etaEndText(eta);
  const etaText = endText || '估算中';
  // 进度：只认定时检测到的实测数据（采样 step/steps/percent）；没有就显示等待检测
  const overallPct = (cur && cur.overall_percent !== null && cur.overall_percent !== undefined) ? Number(cur.overall_percent) : null;
  let pct = cur?.percent;
  let progressText = '';
  // 该任务的总帧数（来自 ETA 估算依据/明细里的「N 帧」），进度后面顺带显示
  const etaAll = `${eta.basis || ''} ${(eta.breakdown || []).map((b) => b.detail || '').join(' ')}`;
  const frameM = etaAll.match(/(\d+)\s*帧/);
  const stepsAreFrames = String(cur?.unit || '') === '帧' || String(frameM?.[1] || '') === String(cur?.steps ?? '');
  const frameNote = (frameM && !stepsAreFrames) ? ` · 共 ${frameM[1]} 帧` : '';
  if (pct === null || pct === undefined) {
    const spent = cur?.elapsed_s;
    const phase = cur?.phase || '执行中';
    progressText = phase === '采样'
      ? `采样中 · 等待进度检测 · 已用 ${fmtDuration(spent)}`
      : `${esc(phase)} · 已用 ${fmtDuration(spent)}`;
    pct = 0;
  } else if (cur.total_steps) {
    progressText = `采样 ${cur.cur_step ?? 0}/${cur.total_steps} 步 · ${pct}%${frameNote}`;
  } else if (cur.step !== null && cur.step !== undefined && cur.steps) {
    progressText = `${cur.step}/${cur.steps} ${esc(cur.unit || '步')} · ${pct}%${frameNote}`;
  } else {
    progressText = `${pct}%${frameNote}`;
  }
  if (overallPct !== null && progressText.includes(`${pct}%`)) {
    // 进度条与百分比用总体进度（跨所有采样节点）；单段步数仍显示在文案里
    progressText = progressText.replace(`${pct}%`, `进度 ${overallPct}%`);
    pct = overallPct;
  } else if (overallPct !== null) {
    pct = overallPct;
  }
  // 「第 k/N 次采样」标注（工作流里有多个采样节点时）
  if (cur && Number(cur.sampler_total) > 1) {
    progressText = `第 ${cur.sampler_index || 1}/${cur.sampler_total} 次采样 · ${progressText}`;
  }
  // 进度停滞（疑似显存换页假死）：ComfyUI 还在队列里但长时间没有任何进展
  // （实测 #380 在 4070 上 GPU 100%/功耗 44W，日志停 1 小时，界面只显示「执行中」）。
  // 这时不能继续给「预计完成」—— 那个时刻是拿假进度算出来的。
  const stalled = cur?.progress_stalled === true;
  const stalledS = Number(cur?.no_progress_s) || 0;
  return `<div class="task-row${stalled ? ' stalled' : ''}">
    <div class="task-top">
      <span class="shrink-0 text-[16px] font-bold" style="color:${gpuColorByName(comfy.name)}">${esc(shortGpuName(comfy.name))}</span>
      ${comfy.online === false ? '<span class="task-meta text-ios-red">ComfyUI 离线</span>' : ''}
      ${comfy.gpu_busy ? '<span class="task-meta text-ios-orange">Blender 占用 · 暂停派活</span>' : ''}
      ${stalled ? `<span class="task-meta text-ios-red">疑似假死 · ${esc(fmtDuration(stalledS))}无进展</span>` : ''}
      <span class="min-w-0 flex-1 truncate text-[13px] font-medium">${esc(cur?.task_title || '')}</span>
    </div>
    <div class="task-bar"><div style="width:${pct}%"></div></div>
    <div class="whitespace-nowrap overflow-hidden text-ellipsis text-[11px] text-ios-gray">${progressText}</div>
    ${cur && (cur.phase || cur.class_type) ? `<div class="mt-0.5 text-[11px] text-ios-gray">${esc(cur.phase || '运行中')}${cur.class_type ? ' · ' + esc(cur.class_type) : ''}</div>` : ''}
    <div class="task-eta">
      <span class="task-eta-label whitespace-nowrap">已运行 ${esc(fmtDuration(cur?.task_elapsed_s ?? cur?.elapsed_s))}</span>
      ${stalled
        ? `<span class="whitespace-nowrap font-semibold text-ios-red">进度已停滞，预计完成不可用</span>`
        : `<span class="whitespace-nowrap font-mono font-semibold">预计完成 ${esc(etaText)}${confidenceTag(eta.confidence)}</span>`}
    </div>
  </div>`;
}

function renderTasks() {
  const live = $('#live-tasks');
  const recent = $('#recent-list');
  if (!live) return;
  const machines = state.monitor.machines || [];
  const items = [];
  for (const m of machines) {
    for (const c of m.comfy || []) {
      if (c.current) items.push({ machine: m, comfy: c });
    }
  }
  live.innerHTML = items.length ? items.map(({ machine, comfy }) => comfyProgressBlock(machine, comfy)).join('')
    : '<p class="text-[12px] text-ios-gray">当前没有正在执行的任务。</p>';
  if (!recent) return;
  recent.innerHTML = state.outputs.length ? state.outputs.map((it) => {
    state.previewItems.push({ machine: it.machine, instance: it.instance, file: it });
    const idx = state.previewItems.length - 1;
    const url = outputUrl(it.machine, it.instance, it);
    return `<div class="recent-row">
      <button class="recent-file recent-link" data-preview="${idx}"
        title="${esc(it.filename)}">${esc(it.filename)}</button>
      <span class="recent-tail text-ios-gray">${it.machine ? esc(it.machine) + ' · ' : ''}${esc(it.instance)} · ${shortTime(it.completed)}</span>
      <span class="recent-actions">
        <button class="recent-preview" data-preview="${idx}"
          title="预览 ${esc(it.filename)}">预览</button>
        <a class="recent-download" href="${esc(url)}" download="${esc(it.filename)}"
          title="下载 ${esc(it.filename)}">下载</a>
      </span>
    </div>`;
  }).join('') : '<p class="text-[12px] text-ios-gray">还没有已完成的任务记录。</p>';
  renderOutputsPager();
}

/** 拉最近失败的任务（任务页「最近失败」卡片）。 */
async function loadFailures() {
  state._failuresAt = Date.now();
  try {
    const data = await api('api/failures?limit=8');
    state.failures = data.items || [];
    state.failuresTotal = data.total || 0;
    renderFailures();
    renderFooter();
  } catch {
    // 拉不到就保持原样，别把别的渲染打断
  }
}

function fmtFailTime(ms) {
  if (!ms) return '';
  const d = new Date(ms);
  const pad = (n) => String(n).padStart(2, '0');
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** 最近失败卡片：不显示空白卡片，没失败就隐藏。 */
function renderFailures() {
  const card = $('#failures-card');
  const box = $('#failed-list');
  if (!card || !box) return;
  const items = state.failures || [];
  if (!items.length) {
    card.hidden = true;
    box.innerHTML = '';
    return;
  }
  card.hidden = false;
  const summary = $('#failed-summary');
  if (summary) summary.textContent = `共 ${state.failuresTotal} 条`;
  box.innerHTML = items.map((it) => {
    const pid = String(it.prompt_id || '');
    const sent = state.rerunSent.has(pid);
    return `<div class="failed-row">
      <div class="min-w-0 flex-1">
        <div class="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-[12px]">
          <span class="font-mono font-medium">${esc(pid.slice(0, 8))}</span>
          <span class="text-ios-gray">${esc(it.machine || '')}${it.instance ? ' · ' + esc(it.instance) : ''}</span>
          <span class="text-ios-gray">${esc(fmtFailTime(it.finished_at))}</span>
          <span class="text-ios-gray">${esc(fmtDuration(it.duration_s))}</span>
        </div>
        <div class="failed-error">${esc(it.error || '失败（无错误信息）')}</div>
      </div>
      <div class="flex shrink-0 items-center gap-1.5">
        ${sent
          ? '<span class="text-[11px] text-ios-gray">已提交</span>'
          : `<button class="btn-tiny shrink-0" data-action="rerun-task"
              data-rerun-machine="${esc(it.machine)}" data-rerun-prompt="${esc(pid)}"
              ${it.has_graph ? '' : 'disabled title="档案里没有工作流图，无法重跑"'}>重跑</button>`}
        <button class="btn-tiny shrink-0" data-action="dismiss-failure"
          data-dismiss-machine="${esc(it.machine)}" data-dismiss-prompt="${esc(pid)}"
          title="忽略这条失败，不再显示">放弃</button>
      </div>
    </div>`;
  }).join('');
}

/**
 * 放弃一条失败任务 —— 只在看板「最近失败」里隐藏它，不改任务档案，
 * 之后仍可通过 /api/failures 以外的途径（档案）找到它。
 */
async function dismissFailure(btn) {
  if (!confirm('确定放弃这条失败任务？会从失败列表移除。')) return;
  if (!btn || btn.disabled) return;
  const machine = btn.dataset.dismissMachine;
  const promptId = btn.dataset.dismissPrompt;
  if (!machine || !promptId) return;
  btn.disabled = true;
  btn.textContent = '…';
  try {
    await api(`api/machines/${encodeURIComponent(machine)}/dismiss`, {
      method: 'POST',
      body: { prompt_id: promptId },
    });
    toast('已放弃这条失败，不再显示', 'good');
    await loadFailures();
  } catch (err) {
    toast(`放弃失败：${err.message}`, 'error');
    btn.disabled = false;
    btn.textContent = '放弃';
  }
}

/**
 * 一键重跑失败任务。
 * ⚠ 只有用户点了「重跑」这一下才会 POST /prompt（经 serv → worker 转发），
 * 不会自动重试。提交后标记「已提交」，避免重复点。
 */
async function rerunTask(btn) {
  if (!btn || btn.disabled) return;
  const machine = btn.dataset.rerunMachine;
  const promptId = btn.dataset.rerunPrompt;
  if (!machine || !promptId) return;
  btn.disabled = true;
  btn.textContent = '提交中…';
  try {
    const data = await api(`api/machines/${encodeURIComponent(machine)}/rerun`, {
      method: 'POST',
      body: { prompt_id: promptId },
    });
    state.rerunSent.add(promptId);
    toast(`已重新提交：${String(data.prompt_id || '').slice(0, 8)}`, 'good');
    renderFailures();
    // worker 已把原失败记录标成「已处理」—— 重新拉失败列表让它从卡片里消失
    await loadFailures();
    await poll();
  } catch (err) {
    toast(`重跑失败：${err.message}`, 'error');
    btn.disabled = false;
    btn.textContent = '重跑';
  }
}

/**
 * 拉一页历史产物。
 *
 * ⚠ 这个接口要穿两层：serv → worker 的 /tasks（几百条档案），
 * 实测要 4~5 秒。所以刷新时**必须有反馈** ——
 * 以前点了「刷新」按钮不变、页面不动、也没有提示，
 * 用户以为按钮坏了（实测反馈）。
 */
async function loadOutputs(opts = {}) {
  const btn = document.querySelector('[data-action="outputs-refresh"]');
  const showBusy = opts.busy !== false && btn;
  if (showBusy) {
    btn.disabled = true;
    btn.textContent = '刷新中…';
  }
  try {
    const offset = state.outputsPage * state.outputsLimit;
    const data = await api(`api/outputs?limit=${state.outputsLimit}&offset=${offset}`);
    state.outputs = data.items || [];
    state.outputsTotal = data.total || 0;
    renderTasks();
    if (opts.toast) {
      toast(`已刷新 · 共 ${state.outputsTotal} 个产物`, 'good');
    }
    return true;
  } catch (err) {
    toast(`刷新失败：${err.message}`, 'error');
    return false;
  } finally {
    if (showBusy) {
      btn.disabled = false;
      btn.textContent = '刷新';
    }
  }
}

/** 翻页指示器。 */
function renderOutputsPager() {
  const el = $('#recent-page');
  if (!el) return;
  const pages = Math.max(1, Math.ceil(state.outputsTotal / state.outputsLimit));
  el.textContent = `第 ${state.outputsPage + 1} / ${pages} 页 · 共 ${state.outputsTotal} 个产物`;
}

// ─────────────────────────────────────────────── 任务档案

/** 阶段耗时统计表。 */
function renderPhaseStats() {
  const box = $('#phase-stats');
  if (!box) return;
  const stats = state.phaseStats?.phases || {};
  const taskCount = state.phaseStats?.task_count || 0;
  if (!taskCount) {
    box.innerHTML = '<p class="text-[12px] text-ios-gray">还没有任务档案。等有任务跑完并归档后，这里会显示各阶段的平均耗时。</p>';
    return;
  }
  const rows = Object.entries(stats).sort((a, b) => (b[1].avg_s || 0) - (a[1].avg_s || 0));
  const max = Math.max(...rows.map((r) => r[1].avg_s || 0), 1);
  box.innerHTML = rows.map(([phase, item]) => `
    <div class="rounded-xl bg-black/3 dark:bg-white/6 p-2.5">
      <div class="flex items-baseline justify-between gap-2 text-[12px]">
        <span class="font-medium">${esc(phase)}</span>
        <span class="font-mono">${item.avg_s ?? '—'} 秒</span>
      </div>
      <div class="mt-1.5 h-1.5 overflow-hidden rounded-full bg-black/8 dark:bg-white/12">
        <div class="h-full rounded-full bg-ios-blue" style="width:${((item.avg_s || 0) / max * 100).toFixed(1)}%"></div>
      </div>
      <div class="mt-1 flex flex-wrap gap-x-3 text-[11px] text-ios-gray">
        <span>${item.tasks} 个任务</span>
        ${item.nodes ? `<span>${item.nodes} 个节点</span>` : ''}
        ${item.avg_step_s ? `<span>每步 ${item.avg_step_s} 秒</span>` : ''}
      </div>
    </div>`).join('');
}

/** 一个任务的工作流摘要。 */
function workflowMetaView(record) {
  const meta = record.workflow_meta || {};
  const bits = [];
  if (meta.models?.length) bits.push(`模型 ${meta.models.join('、')}`);
  if (meta.samplers?.length) bits.push(`采样器 ${meta.samplers.join('/')}`);
  if (meta.size?.length) bits.push(`尺寸 ${meta.size.join('、')}`);
  if (meta.steps?.length) bits.push(`步数 ${meta.steps.join('、')}`);
  const nodeCount = Object.keys(record.graph || {}).length;
  if (nodeCount) bits.push(`${nodeCount} 个节点`);
  if (!bits.length) return '';
  return `<div class="text-[11px] text-ios-gray">${esc(bits.join(' · '))}</div>`;
}

/** 一个任务的节点时间线。 */
function timelineView(record) {
  const timeline = record.timeline || [];
  if (!timeline.length) return '';
  return `<div class="mt-2 space-y-1">${timeline.map((n) => `
    <div class="flex items-baseline justify-between gap-2 text-[11px]">
      <span class="text-ios-gray">节点 ${esc(n.node)} · ${esc(n.class_type || '')}</span>
      <span class="font-mono">${n.duration_s != null ? `${n.duration_s}s` : '进行中'}</span>
    </div>`).join('')}</div>`;
}

/** 一个任务的采样步时间。 */
function stepView(record) {
  const steps = record.step_times || [];
  if (steps.length < 2) return '';
  const first = steps[0];
  const last = steps[steps.length - 1];
  const span = last.step - first.step;
  if (span <= 0) return '';
  const per = ((last.at - first.at) / 1000) / span;
  return `<div class="text-[11px] text-ios-gray">采样 ${last.step} 步 · 每步 ${per.toFixed(2)} 秒</div>`;
}

function renderArchive() {
  const box = $('#archive-list');
  if (!box) return;
  const records = state.archive || [];
  if (!records.length) {
    box.innerHTML = '<p class="text-[12px] text-ios-gray">还没有任务档案。</p>';
    return;
  }
  // 档案页也要点产物预览 —— 重建索引，下标和下面的按钮一一对应
  state.previewItems = [];
  box.innerHTML = records.map((r) => {
    const id = String(r.prompt_id || '').slice(0, 12);
    const when = r.finished_at ? new Date(r.finished_at).toLocaleString('zh-CN') : '';
    const phases = Object.entries(r.phases || {})
      .map(([k, v]) => `${esc(k)} ${v.avg_s ?? '—'}s`).join(' · ');
    const samples = (r.host_samples || []).length;
    const isOpen = state.expanded.has(id);
    const files = archiveOutputs(r);
    const chips = files.map((file) => {
      state.previewItems.push({ machine: r.worker || '', instance: r.instance || '', file });
      return `<button class="btn-tiny output-chip" data-preview="${state.previewItems.length - 1}"
        title="${esc(file.filename)}">${esc(file.filename)}</button>`;
    }).join('');
    return `<div class="rounded-xl bg-black/3 dark:bg-white/6 p-2.5">
      <div class="flex flex-wrap items-baseline justify-between gap-2">
        <span class="font-mono text-[12px]">${esc(id)}</span>
        <span class="text-[12px] font-semibold">${r.duration_s ?? '—'} 秒</span>
      </div>
      <div class="mt-1 flex flex-wrap gap-x-3 text-[11px] text-ios-gray">
        <span>${esc(r.worker || '')}${r.instance ? ' · ' + esc(r.instance) : ''}</span>
        ${when ? `<span>${esc(when)}</span>` : ''}
        <span>${(r.timeline || []).length} 个节点</span>
        ${samples ? `<span>${samples} 帧主机采样</span>` : ''}
      </div>
      ${phases ? `<div class="mt-1 text-[11px] text-ios-gray">${phases}</div>` : ''}
      ${workflowMetaView(r)}
      ${chips ? `<div class="mt-1.5 flex flex-wrap gap-1">${chips}</div>` : ''}
      ${stepView(r)}
      <button class="btn-tiny mt-1.5" data-archive-toggle="${esc(id)}">${isOpen ? '收起时间线' : '展开时间线'}</button>
      ${isOpen ? timelineView(r) : ''}
    </div>`;
  }).join('');
}

async function loadArchive() {
  try {
    const [tasks, phases] = await Promise.all([
      api('api/tasks'),
      api('api/tasks/phases'),
    ]);
    state.archive = tasks.records || [];
    state.phaseStats = phases;

    // 实例下拉
    const select = $('#archive-instance');
    if (select) {
      const instances = [...new Set(state.archive.map((r) => r.instance).filter(Boolean))];
      const current = state.archiveInstance;
      select.innerHTML = '<option value="">全部实例</option>'
        + instances.map((i) => `<option value="${esc(i)}">${esc(i)}</option>`).join('');
      select.value = current && instances.includes(current) ? current : '';
    }
    renderPhaseStats();
    renderArchive();
  } catch (err) {
    toast(err.message, 'error');
  }
}

// ─────────────────────────────────────────────── 曲线图

/**
 * 画一张 SVG 折线图。
 *
 * 自己画而不是引图表库：项目要求零运行时依赖，而且这里只需要最朴素的折线，
 * 自己画还能控制手机上的字号与触摸精度。
 */
/**
 * 画折线图。
 *
 * 坐标轴按**请求的时间范围**铺（通常是「近 1 小时」），
 * 数据不足的部分留白 —— 不能把轴缩到数据实际范围，
 * 否则只有 10 分钟数据时，两端时间标签会挤成同一个时刻，
 * 看着像「历史曲线」其实只是一个小点。
 */
function drawChart(points, metrics, height = 140, range = null) {
  const W = 600;
  const H = height;
  const PAD = { l: 34, r: 8, t: 10, b: 20 };
  const innerW = W - PAD.l - PAD.r;
  const innerH = H - PAD.t - PAD.b;

  // 时间轴范围：优先用请求的范围，其次才用数据范围
  let tMin;
  let tMax;
  if (range && range.from && range.to && range.to > range.from) {
    tMin = range.from;
    tMax = range.to;
  } else if (points.length) {
    const times = points.map((p) => p.t);
    tMin = Math.min(...times);
    tMax = Math.max(...times);
  } else {
    const now = Date.now();
    tMin = now - 3600000;
    tMax = now;
  }
  const span = Math.max(1, tMax - tMin);

  if (!points.length) {
    // 没有数据也画出空坐标系，让人知道「这段时间确实没数据」而不是没画
    return `<svg viewBox="0 0 ${W} ${H}" class="w-full" style="height:${height}px" preserveAspectRatio="none">
      <text x="${W / 2}" y="${H / 2}" text-anchor="middle" font-size="11" fill="currentColor" fill-opacity="0.45">这段时间还没有采样数据</text>
      ${timeAxisLabels(tMin, tMax, W, H, PAD, innerW, span)}
    </svg>`;
  }

  // 有固定量程的指标共用一个纵轴，这样 CPU 和温度不会互相压缩
  const fixedMax = metrics.find((m) => m.max);
  const values = [];
  for (const m of metrics) {
    for (const p of points) {
      const v = p[m.key];
      if (typeof v === 'number') values.push(v);
    }
  }
  let yMax = fixedMax ? fixedMax.max : 0;
  if (!fixedMax) {
    yMax = values.length ? Math.max(...values) : 1;
    yMax = Math.ceil((yMax * 1.15) / 10) * 10 || 10;
  }

  const x = (t) => PAD.l + ((t - tMin) / span) * innerW;
  const y = (v) => PAD.t + innerH - (Math.max(0, Math.min(yMax, v)) / yMax) * innerH;

  // 刻度数量跟着高度走 —— 图高了刻度要多，不然读不出数值
  const grid = [];
  const divisions = Math.max(3, Math.min(6, Math.round(innerH / 45)));
  for (let i = 0; i <= divisions; i += 1) {
    const gy = PAD.t + (innerH / divisions) * i;
    const val = Math.round(yMax - (yMax / divisions) * i);
    grid.push(`<line x1="${PAD.l}" y1="${gy}" x2="${W - PAD.r}" y2="${gy}" stroke="currentColor" stroke-opacity="0.12" stroke-width="1" />
      <text x="${PAD.l - 5}" y="${gy + 3}" text-anchor="end" font-size="9" fill="currentColor" fill-opacity="0.5">${val}</text>`);
  }

  const lines = metrics.map((m) => {
    const segs = [];
    let open = false;
    let d = '';
    for (const p of points) {
      const v = p[m.key];
      if (typeof v !== 'number') { open = false; continue; }
      const px = x(p.t).toFixed(1);
      const py = y(v).toFixed(1);
      d += `${open ? 'L' : 'M'}${px} ${py} `;
      open = true;
    }
    if (!d) return '';
    const last = [...points].reverse().find((p) => typeof p[m.key] === 'number');
    const dot = last ? `<circle cx="${x(last.t).toFixed(1)}" cy="${y(last[m.key]).toFixed(1)}" r="2.5" fill="${m.color}" />` : '';
    return `<path d="${d}" fill="none" stroke="${m.color}" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round" />${dot}`;
  }).join('');

  const timeLabels = timeAxisLabels(tMin, tMax, W, H, PAD, innerW, span);

  return `<svg viewBox="0 0 ${W} ${H}" class="w-full" style="height:${height}px" preserveAspectRatio="none">
    ${grid.join('')}${lines}${timeLabels}
  </svg>`;
}

/** 时间轴刻度：按范围均匀标 3 个点，中间那个标 HH:MM，两端标日期。 */
function timeAxisLabels(tMin, tMax, W, H, PAD, innerW, span) {
  const x = (t) => PAD.l + ((t - tMin) / span) * innerW;
  const fmt = (t, withDate) => {
    const d = new Date(t);
    const hh = String(d.getHours()).padStart(2, '0');
    const mm = String(d.getMinutes()).padStart(2, '0');
    if (!withDate) return `${hh}:${mm}`;
    return `${d.getMonth() + 1}/${d.getDate()} ${hh}:${mm}`;
  };
  const marks = [
    { t: tMin, anchor: 'start', label: fmt(tMin, true) },
    { t: tMin + span / 2, anchor: 'middle', label: fmt(tMin + span / 2, false) },
    { t: tMax, anchor: 'end', label: fmt(tMax, false) },
  ];
  return marks.map((l) =>
    `<text x="${x(l.t).toFixed(1)}" y="${H - 5}" text-anchor="${l.anchor}" font-size="9" fill="currentColor" fill-opacity="0.5">${l.label}</text>`,
  ).join('');
}

async function loadSeries() {
  const machines = (state.monitor.machines || []).map((m) => m.name);
  if (!machines.length) return;
  // 曲线主机跟随主机下拉（原来那个下拉已删）
  if (state.hostSelected && machines.includes(state.hostSelected)) {
    if (state.chartMachine !== state.hostSelected) { state.chartMachine = state.hostSelected; saveUi(); }
  } else if (!state.chartMachine || !machines.includes(state.chartMachine)) {
    state.chartMachine = machines[0];
    saveUi();
  }
  const select = $('#chart-machine');
  if (select && select.dataset.ready !== '1') {
    select.innerHTML = machines.map((m) => {
      const label = (state.monitor.machines.find((x) => x.name === m)?.workerLabel) || m;
      return `<option value="${esc(m)}">${esc(label)}</option>`;
    }).join('');
    select.dataset.ready = '1';
    select.value = state.chartMachine;
  }

  const area = $('#chart-area');
  if (!area) return;
  const legend = $('#chart-legend');

  // 显卡要**每张卡一个图**。
  // 以前两张卡画在一张图里，六条线挤在一起，
  // 利用率忽高忽低、温度又是另一个量纲，什么都看不出来。
  // 分开之后每张卡只有三条线，一眼就能读。
  const machine = state.monitor.machines.find((x) => x.name === state.chartMachine);
  const gpus = (machine?.gpus || []).map((g, index) => ({
    // ⚠ 用 gpus 数组里自带的 index，不要用 map 的下标 ——
    // 数组顺序不一定等于 NVML 编号
    index: typeof g.index === 'number' ? g.index : index,
    name: g.name || `GPU${index}`,
  }));

  // 图表高度统一 —— 主机和每张显卡一样高
  const CHART_HEIGHT = 190;

  // 顺序：**显卡在上面，主机在下面**。
  // 显卡是看监控时最关心的，主机（CPU/内存/温度）放最后。
  const groups = [];
  for (const gpu of gpus) {
    const prefix = `g${gpu.index}`;
    const metrics = CHART_METRICS.filter((m) => m.key.startsWith(prefix));
    if (!metrics.length) continue;
    groups.push({
      title: gpu.name,
      titleExtra: `（GPU${gpu.index}）`,
      height: CHART_HEIGHT,
      metrics,
    });
  }
  groups.push({
    title: '主机',
    titleExtra: '',
    titleColor: '#8e8e93',
    height: CHART_HEIGHT,
    metrics: CHART_METRICS.filter((m) => ['cpu', 'mem', 'cpuTemp'].includes(m.key)),
  });

  try {
    const data = await api(`api/machines/${encodeURIComponent(state.chartMachine)}/history?minutes=${state.chartRange}`);
    const points = data.points || [];
    const range = { from: data.from, to: data.to };
    area.innerHTML = groups.map((g) => `
      <div>
        <div class="mb-1 flex items-center gap-1.5 text-[12px] font-semibold">
          <span class="inline-block h-3 w-1 shrink-0 rounded-full" style="background:${g.titleColor}"></span>
          <span style="color:${g.titleColor}">${esc(g.title)}</span>
          ${g.titleExtra ? `<span class="text-ios-gray font-normal">${esc(g.titleExtra)}</span>` : ''}
        </div>
        <div class="rounded-xl bg-black/3 dark:bg-white/6 p-2">${drawChart(points, g.metrics, g.height, range)}</div>
      </div>`).join('');

    if (legend) {
      // 图例只列出**这次真正画了**的指标 ——
      // 没有的卡就别在图例里占位，看着像有数据其实没有。
      const used = new Set(groups.flatMap((g) => g.metrics.map((m) => m.key)));
      // 图例按语义合并成 3 个标签（颜色即含义）。
      // 只列出这次真画出来的语义组 —— 没数据的不占位。
      const usedGroups = new Set(CHART_METRICS.filter((m) => used.has(m.key)).map((m) => m.group));
      legend.innerHTML = CHART_LEGEND.filter((g) => usedGroups.has(g.name)).map((g) =>
        `<span class="flex items-center gap-1 rounded-full bg-black/5 dark:bg-white/10 px-2 py-0.5 text-[11px]"
              title="${esc(g.hint)}">
          <span class="size-2 rounded-full" style="background:${g.color}"></span>${esc(g.name)}</span>`).join('');
    }
  } catch (err) {
    area.innerHTML = `<p class="py-8 text-center text-[12px] text-ios-red">${esc(err.message)}</p>`;
  }
}

// ─────────────────────────────────────────────── 数据刷新

function renderFooter() {
  const dot = $('#conn-dot');
  const text = $('#conn-text');
  const url = $('#self-url');
  const machines = state.monitor.machines || [];
  const online = machines.filter((m) => m.online !== false).length;

  if (dot) dot.className = `size-2 shrink-0 rounded-full ${online ? 'bg-ios-green' : 'bg-ios-red'}`;
  if (text) {
    const failed = state.failuresTotal || 0;
    text.textContent = machines.length
      ? `API 正常 · ${online}/${machines.length} 个 worker 在线${failed ? ` · ${failed} 个任务失败` : ''}`
      : 'API 正常 · 暂无 worker';
  }
  if (url) {
    url.textContent = `访问地址：${window.location.origin}`;
  }
}

function renderWorkers() {
  const box = $('#worker-list');
  const cnt = $('#worker-count');
  if (!box) return;
  const conns = state.workerConns || [];
  const onlineByName = new Map((state.monitor.machines || []).map((m) => [m.name, m.online !== false]));
  const online = conns.filter((c) => onlineByName.get(c.name)).length;
  if (cnt) cnt.textContent = conns.length ? `已连接 ${conns.length} 台 · 在线 ${online} 台` : '';
  if (!conns.length) {
    box.innerHTML = '<p class="text-[12px] text-ios-gray">还没有 worker 登记。</p>';
    return;
  }
  box.innerHTML = conns.map((c) => {
    const isOnline = onlineByName.get(c.name);
    const failed = c.update_status === 'failed';
    return `<div class="queue-row">
      <span class="font-medium">${esc(c.name)}</span>
      <span class="${isOnline ? 'text-ios-green' : 'text-ios-red'} text-[11px]">${isOnline ? '在线' : '离线'}</span>
      <span class="text-ios-gray">${esc(c.hostname || '')}${c.ip ? ' · ' + esc(c.ip) : ''}</span>
      <span class="font-mono text-ios-gray">v${esc(c.version || '?')}</span>
      ${failed ? `<span class="failed-error">更新失败${c.update_error ? '：' + esc(c.update_error) : ''}</span>` : ''}
    </div>`;
  }).join('');
}

function renderRelease() {
  const box = $('#release-info');
  if (!box) return;
  const m = state.manifest;
  if (!m || !m.version) { box.innerHTML = '<p class="text-[12px] text-ios-gray">还没有发布清单。</p>'; return; }
  const when = m.released_at ? new Date(m.released_at).toLocaleString('zh-CN') : '';
  const exp = m.expires ? new Date(Number(m.expires) * 1000).toLocaleString('zh-CN') : '';
  box.innerHTML = `<div><span class="font-medium text-black dark:text-white">v${esc(m.version)}</span>`
    + `${when ? ' · 发布于 ' + esc(when) : ''}${exp ? ' · 有效期至 ' + esc(exp) : ''}</div>`
    + (m.notes ? `<div>${esc(m.notes)}</div>` : '')
    + `<div class="font-mono text-[10px] break-all">${esc(m.sha256 || '')}</div>`;
}

function renderWorkerEvents() {
  const box = $('#worker-events');
  if (!box) return;
  const evs = state.workerEvents || [];
  if (!evs.length) { box.innerHTML = '<p class="text-[12px] text-ios-gray">暂无历史记录。</p>'; return; }
  const label = { connect: '上线', update_ok: '更新成功', update_failed: '更新失败' };
  box.innerHTML = evs.map((e) => {
    const t = e.at ? new Date(e.at).toLocaleString('zh-CN') : '';
    const bad = e.event === 'update_failed';
    return `<div class="queue-row">
      <span class="font-medium">${esc(e.worker || '')}</span>
      <span class="${bad ? 'text-ios-red' : 'text-ios-gray'}">${esc(label[e.event] || e.event || '')}</span>
      <span class="text-ios-gray">${esc(e.detail || '')}</span>
      <span class="ml-auto font-mono text-[10px] text-ios-gray">${esc(t)}</span>
    </div>`;
  }).join('');
}

async function loadComfyMgmt() {
  try {
    const [cfgs, cmds, hangs, incs, mcps] = await Promise.all([
      api('api/comfy-launch-configs'),
      api('api/comfy-restart-commands?worker=&limit=12'),
      api('api/hang-alerts?limit=12').catch(() => ({ items: [] })),
      api('api/incidents?limit=10').catch(() => ({ items: [] })),
      api('api/mcps').catch(() => ({ services: [] })),
    ]);
    state.launchConfigs = cfgs.configs || [];
    state.restartCommands = cmds.commands || [];
    state.hangAlerts = hangs.items || [];
    state.incidents = incs.items || [];
    state.mcps = mcps.services || [];
    renderComfyMgmt();
    renderHangAlerts();
    renderIncidents();
    renderMcps();
  } catch {
    /* 忽略，下次轮询再试 */
  }
}

async function loadQueueTasks() {
  try {
    // 统一列表：队列任务 + jobs 全部拉下来（客户端过滤日期并按状态排序、分页）
    const from = state.queueDateFrom ? new Date(state.queueDateFrom + 'T00:00:00+08:00').getTime() : null;
    const to = state.queueDateTo ? new Date(state.queueDateTo + 'T00:00:00+08:00').getTime() + 86400000 : null;
    const inRange = (at) => {
      at = Number(at) || 0;
      if (from !== null && at < from) return false;
      if (to !== null && at >= to) return false;
      return true;
    };
    // ⚠ 两次取数（2026-12-26 修）：
    //   ① sort=latest → 按最近变动时间倒序，保证「刚完成的任务」一定在窗口里
    //      （默认排序把 withdrawn 排在 verified 前，实测 199 条 withdrawn 把全部
    //       verified 挤出 limit=200 → 界面「已完成」最旧只到 12/21 的老记录）；
    //   ② 未完成（running/locked/pending/produced/error/failed）→ 必拿全，不能被终态挤掉。
    const [qd, qu, jd] = await Promise.all([
      api('api/queue-tasks?limit=200&offset=0&sort=latest').catch(() => ({ tasks: [] })),
      api('api/queue-tasks?limit=200&offset=0&status=running,locked,pending,produced,error,failed').catch(() => ({ tasks: [] })),
      api('api/jobs?limit=200').catch(() => ({ jobs: [] })),
    ]);
    const _byId = new Map();
    for (const t of [...(qu.tasks || []), ...(qd.tasks || [])]) {
      if (t && t.id != null) _byId.set(Number(t.id), t);
    }
    state.queueTasks = [..._byId.values()].filter((t) => inRange(t.created_at));
    state.queueJobs = (jd.jobs || []).filter((j) => inRange(j.created_at));
    // 数据没变就不重绘：3 秒心跳每次都替换 innerHTML 会让页面闪一下、滚动位置和按钮焦点丢失。
    const sig = JSON.stringify([
      (state.queueTasks || []).map((t) => [t.id, t.status, t.attempts, t.message, t.error, t.updated_at, (t.artifacts || []).length]),
      (state.queueJobs || []).map((j) => [j.id, j.status, j.updated_at, j.result]),
      state.queuePage, state.expandedQueue.size, state.queueLimit, state.queueDateFrom, state.queueDateTo,
    ]);
    if (sig === state._queueRenderSig) return;
    state._queueRenderSig = sig;
    renderQueueTasks();
  } catch { /* ignore */ }
}

function renderComfyMgmt() {
  const box = $('#comfy-mgmt');
  if (!box) return;
  const machines = state.monitor.machines || [];
  const insts = [];
  for (const m of machines) {
    for (const c of m.comfy || []) {
      insts.push({ worker: m.name, workerLabel: m.workerLabel || m.name, instance: c.name });
    }
  }
  if (!insts.length) {
    box.innerHTML = '<p class="text-[12px] text-ios-gray">还没有可管理的 ComfyUI 实例。</p>';
    return;
  }
  const cfgs = state.launchConfigs || [];
  const cmds = state.restartCommands || [];
  box.innerHTML = insts.map(({ worker, workerLabel, instance }) => {
    const key = `${worker}|${instance}`;
    const list = cfgs.filter((c) => c.worker === worker && c.instance === instance);
    const active = list.find((c) => c.active);
    const lastCmd = cmds.find((c) => c.worker === worker && c.instance === instance);
    const options = list.map((c) =>
      `<option value="${c.id}" ${c.id === active?.id ? 'selected' : ''}>${esc(c.name)}${c.active ? '（生效中）' : ''}</option>`).join('');
    const cmdTone = lastCmd
      ? (lastCmd.status === 'failed' ? 'text-ios-red' : lastCmd.status === 'done' ? 'text-ios-green' : 'text-ios-gray')
      : '';
    // 实例的 GPU 绑定（来自 worker 登记的 comfy_instances.json；5060ti 用 CUDA_VISIBLE_DEVICES=1）
    const conn = (state.workerConns || []).find((c) => c.name === worker) || {};
    const meta = (conn.instances || {})[instance] || {};
    const gpuBind = meta.cuda !== undefined && meta.cuda !== null
      ? `CUDA_VISIBLE_DEVICES=${meta.cuda}` : '';
    return `<div class="rounded-xl bg-black/3 dark:bg-white/6 p-2.5 space-y-2" data-cfg-key="${esc(key)}">
      <div class="flex flex-wrap items-center gap-2">
        <span class="font-medium text-[13px]">${esc(workerLabel)} · ${esc(instance)}</span>
        ${gpuBind ? `<span class="text-[11px] text-ios-green font-mono">${esc(gpuBind)}</span>` : ''}
        <span class="text-[11px] text-ios-gray">生效版本：${active ? esc(active.name) : '未设置'}</span>
        ${lastCmd ? `<span class="text-[11px] ${cmdTone}">重启：${esc(lastCmd.status)}${lastCmd.message ? ' · ' + esc(lastCmd.message) : ''}</span>` : ''}
      </div>
      ${active ? `<div class="text-[11px] text-ios-gray break-all font-mono">${esc(active.args)}</div>` : ''}
      <div class="flex flex-wrap items-center gap-2">
        <select class="field !py-1 !text-[12px] w-auto" data-cfg-select="${esc(key)}">${options || '<option value="">（还没有版本）</option>'}</select>
        <button class="btn-tiny" data-action="activate-config">设为生效</button>
        <button class="btn-tiny" data-action="restart-comfy" data-worker="${esc(worker)}" data-instance="${esc(instance)}">重启 ComfyUI</button>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <input class="field !py-1 !text-[12px] w-28" placeholder="版本名（如 v2）" data-cfg-name />
        <input class="field !py-1 !text-[12px] flex-1 min-w-[200px]" placeholder="启动参数（如 --port 8188 --listen 0.0.0.0 …）" data-cfg-args value="${active ? esc(active.args) : ''}" />
        <button class="btn-tiny" data-action="save-config">保存新版本</button>
      </div>
    </div>`;
  }).join('');
}

function renderHangAlerts() {
  const box = $('#hang-list');
  const sum = $('#hang-summary');
  if (!box) return;
  const items = state.hangAlerts || [];
  const activeN = items.filter((x) => x.active).length;
  if (sum) sum.textContent = activeN ? `进行中 ${activeN} 条` : '';
  if (!items.length) {
    box.innerHTML = '<p class="text-[12px] text-ios-gray">暂无假死预警记录。</p>';
    return;
  }
  box.innerHTML = items.map((a) => {
    const t = a.detected_at ? new Date(a.detected_at).toLocaleString('zh-CN') : '';
    const end = a.ended_at ? new Date(a.ended_at).toLocaleString('zh-CN') : '';
    return `<div class="queue-row">
      <span class="font-medium">${esc(a.worker || '')}${a.instance ? ' · ' + esc(a.instance) : ''}</span>
      <span class="${a.active ? 'text-ios-red' : 'text-ios-gray'}">${a.active ? '疑似假死（进行中）' : '已恢复'}</span>
      <span class="text-ios-gray">GPU ${esc(String(a.util_pct ?? '—'))}% / 显存 ${esc(String(a.mem_pct ?? '—'))}% · 功耗 ${esc(String(a.power_w ?? '—'))}/${esc(String(a.power_limit_w ?? '—'))}W</span>
      ${a.prompt_id ? `<span class="font-mono text-[10px] text-ios-gray">${esc(a.prompt_id.slice(0, 8))}</span>` : ''}
      <span class="ml-auto font-mono text-[10px] text-ios-gray">${esc(t)}${end ? ' → ' + esc(end) : ''}</span>
    </div>`;
  }).join('');
}

function renderIncidents() {
  const box = $('#incident-list');
  const sum = $('#incident-summary');
  if (!box) return;
  const items = state.incidents || [];
  const label = { pending: '待修复', fixing: '修复中', fixed: '已修复', failed: '修复失败' };
  const pendingN = items.filter((x) => x.status === 'pending').length;
  const fixingN = items.filter((x) => x.status === 'fixing').length;
  const fixedN = items.filter((x) => x.status === 'fixed').length;
  if (sum) sum.textContent = items.length ? `待修复 ${pendingN} · 修复中 ${fixingN} · 已修复 ${fixedN}` : '';
  if (!items.length) {
    box.innerHTML = '<p class="text-[12px] text-ios-gray">暂无报错修复记录。</p>';
    return;
  }
  box.innerHTML = items.map((it) => {
    const t = it.created_at ? new Date(it.created_at).toLocaleString('zh-CN') : '';
    const tone = it.status === 'fixed' ? 'text-ios-green' : (it.status === 'failed' ? 'text-ios-red' : 'text-ios-gray');
    return `<div class="rounded-xl bg-black/3 dark:bg-white/6 p-2.5 space-y-1">
      <div class="flex flex-wrap items-baseline gap-2 text-[12px]">
        <span class="font-medium">${esc(it.worker || '')}${it.instance ? ' · ' + esc(it.instance) : ''}</span>
        <span class="font-mono text-[11px]">${esc((it.prompt_id || '').slice(0, 8))}</span>
        <span class="${tone}">${esc(label[it.status] || it.status)}</span>
        <span class="ml-auto font-mono text-[10px] text-ios-gray">${esc(t)}</span>
      </div>
      <div class="text-[11px] text-ios-gray break-all">${esc((it.error || '').slice(0, 200))}</div>
      ${it.summary ? `<div class="text-[11px] text-ios-gray break-all">修复反馈：${esc(it.summary.slice(0, 300))}</div>` : ''}
    </div>`;
  }).join('');
}

function renderMcps() {
  const box = $('#mcp-list');
  const cnt = $('#mcp-count');
  if (!box) return;
  const items = state.mcps || [];
  const now = Date.now();
  const online = items.filter((m) => now - (m.last_seen || 0) < 60000).length;
  if (cnt) cnt.textContent = items.length ? `已连接 ${items.length} 个 · 在线 ${online} 个` : '';
  if (!items.length) {
    box.innerHTML = '<p class="text-[12px] text-ios-gray">还没有 job-mcp 登记（dev 本机的 job-mcp 服务启动时会登记）。</p>';
    return;
  }
  box.innerHTML = items.map((m) => {
    const isOnline = now - (m.last_seen || 0) < 60000;
    const failed = m.update_status === 'failed';
    return `<div class="queue-row">
      <span class="font-medium">${esc(m.name)}</span>
      <span class="${isOnline ? 'text-ios-green' : 'text-ios-red'} text-[11px]">${isOnline ? '在线' : '离线'}</span>
      <span class="text-ios-gray">${esc(m.hostname || '')}${m.ip ? ' · ' + esc(m.ip) : ''}</span>
      <span class="font-mono text-ios-gray">v${esc(m.version || '?')}</span>
      ${failed ? `<span class="text-ios-red">更新失败${m.update_error ? '：' + esc(m.update_error) : ''}</span>` : ''}
    </div>`;
  }).join('');
}

function renderQueuePager() {
  const el = $('#queue-page');
  if (!el) return;
  const pages = Math.max(1, Math.ceil((state.queueTotal || 0) / state.queueLimit));
  el.textContent = `第 ${state.queuePage + 1} / ${pages} 页 · 共 ${state.queueTotal || 0} 条`;
}

const QUEUE_STATUS = {
  pending: { label: '排队中', bg: '#8e8e93' },
  locked: { label: '已锁定', bg: '#ff9f0a' },
  running: { label: '执行中', bg: '#0a84ff' },
  produced: { label: '待校验', bg: '#5e5ce6' },
  verified: { label: '已完成', bg: '#34c759' },
  done: { label: '已完成', bg: '#34c759' },
  failed: { label: '失败', bg: '#ff3b30' },
  error: { label: '错误', bg: '#c9342b' },
  withdrawn: { label: '已撤回', bg: '#af52de' },
  cancelled: { label: '已取消', bg: '#636366' },
  deleted: { label: '已删除', bg: '#636366' },
};
const QUEUE_PRIO = { running: 0, locked: 1, pending: 2, produced: 3, error: 4, failed: 5, verified: 6, done: 6, withdrawn: 7, cancelled: 8, deleted: 9 };
// job 是「DSH 对话执行的任务」（不在显卡上跑）；标签与颜色和显卡队列任务区分开
const JOB_STATUS = {
  pending: { label: '待执行', bg: '#8e8e93' },
  running: { label: '对话执行中', bg: '#30b0c7' },
  done: { label: '已完成', bg: '#34c759' },
  failed: { label: '失败', bg: '#ff3b30' },
  cancelled: { label: '已撤回', bg: '#af52de' },
};

/** job 状态标签：pending 且带 provider 故障的其实是「等 provider 恢复」，不是排队等执行。 */
function jobStatusBadge(j) {
  const st = String(j?.status || '');
  if (st === 'pending' && /provider 临时故障|credential-rejected|RATE_LIMIT/i.test(String(j?.error || ''))) {
    return { label: '等 provider 恢复', bg: '#ff9f0a' };
  }
  return JOB_STATUS[st] || { label: st, bg: '#8e8e93' };
}

function renderQueueTasks() {
  const box = $('#queue-task-list');
  const sum = $('#queue-summary');
  if (!box) return;
  const qtasks = state.queueTasks || [];
  const jobs = state.queueJobs || [];
  const allRows = [];
  for (const t of qtasks) allRows.push({ kind: 'queue', id: t.id, status: t.status, t });
  for (const j of jobs) allRows.push({ kind: 'job', id: j.id, status: j.status, j });
  const isDoneSt = (st) => st === 'verified' || st === 'done';
  // 排序（2026-12-26）：未完成按状态优先级 + 最近变动时间倒序；
  // 已完成（verified/done）按完成时间倒序（新的在前），不再按 created_at 让老任务霸屏。
  const sortKey = (r) => {
    const it = r.kind === 'queue' ? r.t : r.j;
    if (isDoneSt(r.status)) return { bucket: 6, time: Number(it.finished_at || it.verified_at || it.produced_at || it.updated_at || 0) };
    return { bucket: QUEUE_PRIO[r.status] ?? 9, time: Number(it.updated_at || it.created_at || 0) };
  };
  allRows.sort((a, b) => {
    const ka = sortKey(a); const kb = sortKey(b);
    return (ka.bucket - kb.bucket) || (kb.time - ka.time) || (b.id - a.id);
  });
  const total = allRows.length;
  const pages = Math.max(1, Math.ceil(total / state.queueLimit));
  if (state.queuePage >= pages) state.queuePage = pages - 1;
  if (state.queuePage < 0) state.queuePage = 0;
  const rows = allRows.slice(state.queuePage * state.queueLimit, (state.queuePage + 1) * state.queueLimit);
  if (sum) sum.textContent = total ? `共 ${total} 条` : '';
  const pg = $('#queue-page');
  if (pg) pg.textContent = total ? `第 ${state.queuePage + 1} / ${pages} 页 · 共 ${total} 条` : '—';
  const stats = $('#queue-stats');
  if (stats) {
    const counts = {};
    for (const r of allRows) { const k = `${r.kind}:${r.status}`; counts[k] = (counts[k] || 0) + 1; }
    stats.innerHTML = Object.keys(counts)
      .sort((a, b) => {
        const [ka, sa] = a.split(':'); const [kb, sb] = b.split(':');
        return ((QUEUE_PRIO[sa] ?? 9) - (QUEUE_PRIO[sb] ?? 9)) || (ka === 'queue' ? -1 : 1) || a.localeCompare(b);
      })
      .map((k) => {
        const [kind, st] = k.split(':');
        // 统计条只需要状态徽标：job 取任意一条该状态的记录，拿不到就用纯状态兜底
        const sampleJob = kind === 'job' ? (state.queueJobs || []).find((j) => j.status === st) : null;
        const c = kind === 'job' ? jobStatusBadge(sampleJob || { status: st })
                                 : (QUEUE_STATUS[st] || { label: st, bg: '#8e8e93' });
        return `<span class="font-semibold" style="color:${c.bg}">${esc(c.label)} ${counts[k]}</span>`;
      }).join('');
  }
  if (!rows.length) { box.innerHTML = '<p class="text-[12px] text-ios-gray">队列为空。</p>'; return; }
  box.innerHTML = rows.map((row) => {
    const isQ = row.kind === 'queue';
    const it = isQ ? row.t : row.j;
    const st = row.status;
    const c = isQ ? (QUEUE_STATUS[st] || { label: st, bg: '#8e8e93' }) : jobStatusBadge(it);
    const noLabel = String(isQ ? (it.task_no || it.id) : (it.job_no || it.id)).padStart(3, '0');
    const idLabel = isQ ? `#${noLabel}` : `job#${noLabel}`;
    const live = ['pending', 'locked', 'running', 'produced'].includes(st);
    const canRetry = isQ && ['failed', 'error', 'withdrawn', 'cancelled'].includes(st);
    const doneSt = isDoneSt(st);
    const whenMs = doneSt ? (it.finished_at || it.verified_at || it.produced_at || it.updated_at) : it.created_at;
    const when = whenMs ? new Date(Number(whenMs)) : null;
    const whenText = when ? `${when.getMonth() + 1}/${when.getDate()} ${String(when.getHours()).padStart(2, '0')}:${String(when.getMinutes()).padStart(2, '0')}` : '';
    // 卡片上只显示时间（不显示灰色「提交/完成」文字）
    const title = isQ ? (it.title || it.message || '') : (it.title || '');
    const progress = isQ && it.message && it.message !== title && !['pending', 'locked'].includes(st) ? it.message : '';
    const subParts = isQ
      ? [it.instance ? `实例 ${it.instance}` : '', `尝试 ${it.attempts}/${it.max_attempts}`,
         it.comfy_prompt_id ? `prompt ${it.comfy_prompt_id.slice(0, 8)}` : '']
      : [it.kind || 'job', it.slot || '', it.dsh_session ? `会话 ${String(it.dsh_session).slice(8, 16)}` : ''];
    const sub = subParts.filter(Boolean).join(' · ');
    const errText = ['failed', 'error'].includes(st) ? (isQ ? (it.error || '') : (it.error || it.result || '')).replace(/\s+/g, ' ') : '';
    const detail = (isQ ? [it.error, it.result] : [it.result, it.error]).filter(Boolean).join('\n');
    const cardKey = `${row.kind}:${it.id}`;
    const expanded = state.expandedQueue.has(cardKey);
    const fmtTime = (ms) => ms ? new Date(Number(ms)).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '—';
    // 帧数：多段工作流显示「总帧数（N 段：每段帧数…）」，单段显示「X 帧」
    const formatFrames = (it) => {
      const segs = Array.isArray(it.video_segments) ? it.video_segments.filter((x) => Number(x) > 0) : [];
      if (segs.length) {
        const total = Number(it.video_total_frames) || segs.reduce((a, b) => a + Number(b), 0);
        if (segs.length === 1) return `${segs[0]} 帧`;
        return `${total} 帧（${segs.length} 段：${segs.join('、')}）`;
      }
      return it.video_frames ? `${it.video_frames} 帧` : '—';
    };
    const fields = isQ ? [
      ['任务名称', it.title || '—'],
      ['状态', QUEUE_STATUS[st]?.label || st],
      ['任务ID', it.task_uid || '—'],
      ['目标', it.target_instance || '自动'],
      ['执行实例', it.instance || '—'],
      ['主机', it.worker || '—'],
      ['尝试', `${it.attempts}/${it.max_attempts}`],
      ['分辨率', (it.video_width && it.video_height) ? `${it.video_width}×${it.video_height}` : '—'],
      ['步数', it.video_steps ? `${it.video_steps} 步` : '—'],
      ['帧数', formatFrames(it)],
      ['prompt', it.comfy_prompt_id || '—'],
      ['来源', it.source || '—'],
      ['对话', it.conversation_title || (it.conversation_id ? '（未登记标题）' : '—')],
      ['创建', fmtTime(it.created_at)],
      ['领取', fmtTime(it.claimed_at)],
      ['产出', fmtTime(it.produced_at)],
      ['校验', fmtTime(it.verified_at)],
      ['完成', fmtTime(it.finished_at)],
      ['撤回', fmtTime(it.cancelled_at)],
      ['进度', it.message || '—'],
    ] : [
      ['任务名称', it.title || '—'],
      ['状态', QUEUE_STATUS[st]?.label || st],
      ['类型', it.kind || '—'],
      ['分配对话', it.slot || '—'],
      ['DSH 会话', it.dsh_session || '—'],
      ['提交对话', it.conversation_title || (it.conversation_id ? '（未登记标题）' : '—')],
      ['创建', fmtTime(it.created_at)],
      ['开始', fmtTime(it.started_at)],
      ['完成', fmtTime(it.finished_at)],
    ];
    const fieldsHtml = fields.map(([k, v]) => `<div class="flex gap-1 min-w-0"><span class="shrink-0 text-ios-gray">${esc(k)}</span><span class="min-w-0 break-all">${esc(String(v ?? '—'))}</span></div>`).join('');
    const expandedHtml = `<div class="mt-1 grid grid-cols-2 gap-x-3 gap-y-1 rounded-lg bg-black/5 p-2 text-[10px] sm:grid-cols-3">${fieldsHtml}</div>
      ${(isQ ? it.error : '') ? `<div class="mt-1 whitespace-pre-wrap break-all rounded-lg bg-black/5 p-2 text-[10px] text-ios-red">${esc((isQ ? it.error : it.error || it.result || '').slice(0, 600))}</div>` : ''}
      ${!isQ && (it.description || it.result) ? `<div class="mt-1 max-h-56 space-y-1 overflow-auto whitespace-pre-wrap break-all rounded-lg bg-black/5 p-2 text-[10px] text-ios-gray">${it.description ? `<div>描述：${esc(String(it.description).slice(0, 800))}</div>` : ''}${it.result ? `<div>结果：${esc(String(it.result).slice(0, 800))}</div>` : ''}</div>` : ''}`;
    const previewBtn = ((it.artifacts || []).length && (isQ ? ['verified', 'produced', 'running'].includes(st) : ['done', 'verified'].includes(st)))
      ? `<button class="btn-tiny" data-action="preview-task-artifacts" data-task-kind="${row.kind}" data-task-id="${it.id}">预览产物</button>` : '';
    const arts = isQ ? (it.artifacts || []).map((a) =>
      `<a class="underline" href="${esc(withToken(a.url || ''))}" target="_blank" rel="noopener">${esc(a.filename || a.name)}</a>`).join(' ') : '';
    const hasBtns = !!(previewBtn || canRetry || live);
    return `<div class="overflow-hidden rounded-xl" style="background:rgba(120,120,128,0.08)">
      <div class="min-w-0 px-2 py-1.5" data-action="toggle-queue-card" data-card-key="${esc(cardKey)}" role="button">
        <div class="flex items-center text-[12px] leading-5">
          <span class="mr-2 shrink-0 font-mono text-[11px] font-semibold" style="color:${c.bg}">${esc(c.label)}${idLabel}</span>
          <span class="min-w-0 flex-1 truncate font-medium">${esc(title || '（无标题）')}</span>
          <span class="shrink-0 font-mono text-[10px] text-ios-gray">${esc(whenText)}${expanded ? '▾' : '▸'}</span>
        </div>
        <div class="mt-0.5 flex items-start gap-2">
          <div class="min-w-0 flex-1">
            <div class="flex flex-wrap items-center gap-x-2 text-[10px] text-ios-gray">
              <span>${esc(sub)}</span>
              ${progress ? `<span class="truncate">· ${esc(progress)}</span>` : ''}
              ${arts ? `<span>${arts}</span>` : ''}
            </div>
            ${errText ? `<div class="mt-0.5 truncate text-[11px] text-ios-red">${esc(errText.slice(0, 80))}</div>` : ''}
          </div>
          ${hasBtns ? `<div class="flex shrink-0 flex-wrap items-center justify-end gap-1">
            ${previewBtn}
            ${canRetry ? `<button class="btn-tiny" data-action="retry-queue-task" data-queue-id="${it.id}" data-queue-no="${esc(noLabel)}">重试</button>` : ''}
            ${live ? `<button class="btn-tiny" data-action="cancel-${isQ ? 'queue-task' : 'job'}" data-${isQ ? 'queue' : 'job'}-id="${it.id}" data-queue-no="${esc(noLabel)}">取消</button>` : ''}
          </div>` : ''}
        </div>
        ${expanded ? expandedHtml : ''}
      </div>
    </div>`;
  }).join('');
}

function bjToday(offsetDays = 0) {
  return new Date(Date.now() + 8 * 3600 * 1000 - offsetDays * 86400 * 1000).toISOString().slice(0, 10);
}

/** 默认日期范围：近一周（今天往前 6 天 ~ 今天，北京时间）。 */
function initDateDefaults() {
  if (!state.queueDateFrom && !state.queueDateTo) { state.queueDateFrom = bjToday(6); state.queueDateTo = bjToday(0); }
  if (!state.productsDateFrom && !state.productsDateTo) { state.productsDateFrom = bjToday(6); state.productsDateTo = bjToday(0); }
  const qf = $('#queue-date-from'); if (qf) qf.value = state.queueDateFrom;
  const qt = $('#queue-date-to'); if (qt) qt.value = state.queueDateTo;
  const pf = $('#products-date-from'); if (pf) pf.value = state.productsDateFrom;
  const pt = $('#products-date-to'); if (pt) pt.value = state.productsDateTo;
}

function productUrl(it) {
  if (it.url) return withToken(it.url);   // queue：/api/artifacts/...；legacy：/api/artifacts/legacy/<path>（t430 统一存储）
  if (it.source === 'queue') return '';
  return outputUrl(it.worker, it.instance, { filename: it.filename, subfolder: it.subfolder || '', type: it.type || 'output', kind: it.kind });
}

async function loadProducts() {
  try {
    const off = state.productsPage * state.productsLimit;
    const q = new URLSearchParams({ limit: String(state.productsLimit), offset: String(off) });
    if (state.productsDateFrom) q.set('date_from', state.productsDateFrom);
    if (state.productsDateTo) q.set('date_to', state.productsDateTo);
    const data = await api('api/products?' + q.toString());
    const items = data.items || [];
    const total = Number(data.total) || 0;
    // 静默对比：数据没变就不重新渲染（否则每 3 秒替换整个 DOM → 图片/视频闪烁、页面整体刷新感）
    const sig = JSON.stringify({ total, items });
    const pages = Math.max(1, Math.ceil(total / state.productsLimit));
    if (state.productsPage >= pages) { state.productsPage = pages - 1; return loadProducts(); }
    const el = $('#products-page');
    if (el) el.textContent = `第 ${state.productsPage + 1} / ${pages} 页 · 共 ${total} 个`;
    if (sig === state._productsSig) return;
    state._productsSig = sig;
    state.products = items;
    state.productsTotal = total;
    renderProducts();
  } catch { /* ignore */ }
}

/** 产物卡片左上角的任务编号徽标（队列产物有 task_no，历史成品按 prompt_id 反查）。 */
function taskNoBadge(it) {
  const label = it.task_label || (it.task_no ? '#' + String(it.task_no).padStart(3, '0') : '');
  if (!label) return '';
  return `<span class="pointer-events-none absolute left-1.5 top-1.5 rounded bg-black/65 px-1.5 py-0.5 text-[10px] font-semibold text-white">${esc(label)}</span>`;
}

function renderProducts() {
  const grid = $('#product-grid');
  const sum = $('#products-summary');
  if (!grid) return;
  const items = state.products || [];
  if (sum) sum.textContent = state.productsTotal ? `共 ${state.productsTotal} 个` : '';
  if (!items.length) { grid.innerHTML = '<p class="col-span-full text-[12px] text-ios-gray">这段时间没有产物。</p>'; return; }
  grid.innerHTML = items.map((it, idx) => {
    const url = productUrl(it);
    const pidAttr = `data-product-idx="${idx}"`;
    const fn = it.filename || it.name || '';
    const kind = it.kind || '';
    const ext = (fn.split('.').pop() || '').toLowerCase();   // 扩展名（无点时为空串）
    const extVid = /\.(mp4|webm|mov|mkv)$/i.test(fn);
    const extImg = /\.(png|jpe?g|webp|gif|bmp)$/i.test(fn);
    const extAud = /\.(mp3|wav|m4a|flac)$/i.test(fn);
    const isVid = extVid || (!extImg && !extAud && kind === 'videos');
    const isImg = extImg || (!extVid && !extAud && (kind === 'images' || kind === 'gifs'));
    const isAud = extAud || (!extVid && !extImg && kind === 'audio');
    const isTxt = isTextName(fn);
    // 文本类产物：卡片上标明类型，点开在页内读内容
    if (url && isTxt) {
      return `<button type="button" ${pidAttr} data-action="product-text" data-url="${esc(url)}" data-name="${esc(fn)}" title="${esc(fn)}" class="flex h-[120px] w-full flex-col items-start justify-center gap-1.5 overflow-hidden rounded-xl bg-black/5 p-2.5 text-left">
        <span class="rounded-md bg-black/8 px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide">${esc(ext)}</span>
        <span class="line-clamp-3 text-[11px] leading-snug break-all text-ios-gray">${esc(fn)}</span>
      </button>`;
    }
    // 卡片只放预览本体（点击打开原文件），信息能省就省
    if (url && isImg) { const src = withToken(it.thumb || url);
      // 点击图片 → 页内弹窗预览（带「关闭」按钮和「下载」），不再开新标签裸图
      return `<button type="button" ${pidAttr} data-action="product-image" title="${esc(fn)}" class="relative block w-full overflow-hidden rounded-xl bg-black/5"><img src="${esc(src)}" loading="lazy" alt="${esc(fn)}" class="w-full object-cover" style="max-height:240px" onerror="if(this.dataset.f!==\'1\'){this.dataset.f=\'1\';this.src=\'${esc(url)}\';}" />${taskNoBadge(it)}</button>`; }
    if (url && isVid) {
      const thumb = withToken(it.thumb || '');
      const poster = thumb
        ? `<img src="${esc(thumb)}" loading="lazy" alt="" class="w-full object-cover" style="max-height:240px" onerror="this.style.display='none'" />`
        : `<video src="${esc(url)}" preload="metadata" muted playsinline class="pointer-events-none w-full object-contain" style="max-height:240px"></video>`;
      return `<button type="button" ${pidAttr} data-action="product-play" data-url="${esc(url)}" data-name="${esc(fn)}" title="${esc(fn)}" class="relative block w-full overflow-hidden rounded-xl bg-black">
        ${poster}
        ${taskNoBadge(it)}
        <span class="pointer-events-none absolute inset-0 flex items-center justify-center"><span class="flex h-11 w-11 items-center justify-center rounded-full bg-black/55 text-[18px] text-white">▶</span></span>
        ${Number(it.duration) > 0
          ? `<span class="pointer-events-none absolute bottom-1.5 left-1.5 rounded bg-black/65 px-1.5 py-0.5 text-[10px] font-medium text-white">${esc(fmtVideoDur(it.duration))}</span>`
          : `<span data-video-dur="${esc(url)}" class="pointer-events-none absolute bottom-1.5 left-1.5 hidden rounded bg-black/65 px-1.5 py-0.5 text-[10px] font-medium text-white"></span>`}
      </button>`;
    }
    if (url && isAud) return `<div ${pidAttr} class="relative"><a href="${esc(url)}" target="_blank" rel="noopener" title="${esc(fn)}" class="block rounded-xl bg-black/5 p-2"><audio src="${esc(url)}" controls preload="metadata" class="w-full"></audio></a>${taskNoBadge(it)}${Number(it.duration) > 0 ? `<span class="pointer-events-none absolute bottom-1.5 right-1.5 rounded bg-black/65 px-1.5 py-0.5 text-[10px] font-medium text-white">${esc(fmtVideoDur(it.duration))}</span>` : ''}</div>`;
    return `<div ${pidAttr}><a href="${url || '#'}" target="_blank" rel="noopener" title="${esc(fn)}" class="flex h-[120px] items-center justify-center overflow-hidden rounded-xl bg-black/5 p-2 text-[11px] text-ios-gray break-all">${esc(fn)}</a></div>`;
  }).join('');
  hydrateVideoDurations(grid);
}

function openProductMenu(idx) {
  const it = state.products?.[idx];
  const menu = $('#product-menu');
  if (!it || !menu) return;
  state._menuItem = it;
  const title = $('#product-menu-title');
  if (title) title.textContent = it.filename || it.name || '';
  const dl = $('#product-menu-download');
  if (dl) { dl.href = productUrl(it) || '#'; dl.setAttribute('download', it.filename || it.name || 'file'); }
  menu.classList.remove('hidden');
  menu.classList.add('flex');
}

function closeProductMenu() {
  const menu = $('#product-menu');
  if (!menu) return;
  menu.classList.add('hidden');
  menu.classList.remove('flex');
  state._menuItem = null;
}

async function loadClearedInfo() {
  const box = $('#cleared-list');
  if (!box) return;
  box.innerHTML = '<p class="text-ios-gray">加载中…</p>';
  try {
    const data = await api('api/history-archive?limit=100');
    const items = data.items || [];
    if (!items.length) { box.innerHTML = '<p class="text-ios-gray">还没有清理过的信息。</p>'; return; }
    const KIND = { queue_task: '队列任务', job: 'job', task: '任务档案' };
    box.innerHTML = items.map((it) => {
      const d = it.data || {};
      const title = d.message || d.title || d.description || '';
      const st = d.status || '';
      const when = it.archived_at ? new Date(it.archived_at).toLocaleString('zh-CN') : '';
      const err = (d.error || '').toString().replace(/\s+/g, ' ').slice(0, 80);
      return `<div class="rounded-xl p-2" style="background:rgba(120,120,128,0.08)">
        <div class="flex items-center gap-1.5">
          <span class="shrink-0 font-semibold text-ios-gray">${esc(KIND[it.kind] || it.kind)}</span>
          <span class="shrink-0 font-mono">#${esc(String(it.ref_id))}</span>
          <span class="min-w-0 flex-1 truncate font-medium">${esc(title || '（无标题）')}</span>
          <span class="ml-auto shrink-0 font-mono text-[10px] text-ios-gray">${esc(when)}</span>
        </div>
        <div class="mt-0.5 flex items-center gap-2 text-[10px] text-ios-gray">
          <span class="min-w-0 flex-1">原状态 ${esc(st)}${err ? ' · ' + esc(err) : ''}</span>
          <button class="btn-tiny shrink-0" data-action="restore-archived" data-kind="${esc(it.kind)}" data-ref="${esc(String(it.ref_id))}">恢复到队列</button>
        </div>
        <details class="mt-0.5 text-[10px] text-ios-gray"><summary class="cursor-pointer">原始记录</summary><pre class="max-h-40 overflow-auto whitespace-pre-wrap break-all">${esc(JSON.stringify(d).slice(0, 1500))}</pre></details>
      </div>`;
    }).join('');
  } catch (err) { box.innerHTML = `<p class="text-ios-red">读取失败：${esc(err.message || String(err))}</p>`; }
}

function openClearedModal() {
  const m = $('#cleared-modal'); if (!m) return;
  m.classList.remove('hidden'); m.classList.add('flex');
  loadClearedInfo();
}
function closeClearedModal() {
  const m = $('#cleared-modal'); if (!m) return;
  m.classList.add('hidden'); m.classList.remove('flex');
}

function fmtVideoDur(sec) {
  const n = Number(sec);
  if (!isFinite(n) || n <= 0) return '';
  const s = Math.round(n);
  const m = Math.floor(s / 60); const r = s % 60;
  return `${m}:${String(r).padStart(2, '0')}`;
}

/** 挂载视频时长角标：对页面上带 data-video-dur 的元素用隐藏 video 只拉 metadata。 */
function hydrateVideoDurations(root) {
  const scope = root || document;
  scope.querySelectorAll('[data-video-dur]').forEach((el) => {
    const src = el.dataset.videoDur; if (!src) return;
    if (el.textContent && el.textContent.trim()) return;
    const v = document.createElement('video');
    v.preload = 'metadata'; v.muted = true; v.playsInline = true;
    v.addEventListener('loadedmetadata', () => {
      const txt = fmtVideoDur(v.duration);
      if (txt) { el.textContent = txt; el.classList.remove('hidden'); }
      v.removeAttribute('src');
    }, { once: true });
    v.addEventListener('error', () => v.removeAttribute('src'), { once: true });
    v.src = src;
  });
}

function openArtifactModal(task) {
  const m = $('#artifact-modal'); const body = $('#artifact-modal-body'); const title = $('#artifact-modal-title');
  if (!m || !body) return;
  const arts = task.artifacts || [];
  if (title) title.textContent = `产物预览 · ${task.title || task.message || ('#' + task.id)}`;
  if (!arts.length) { body.innerHTML = '<p class="text-[12px] text-ios-gray">没有产物。</p>'; }
  else {
    body.innerHTML = arts.map((a) => {
      const url = withToken(a.url || '');
      const fn = a.filename || a.name || '';
      const isVid = /\.(mp4|webm|mov|mkv)$/i.test(fn) || a.kind === 'videos';
      const isImg = /\.(png|jpe?g|webp|gif|bmp)$/i.test(fn) || a.kind === 'images' || a.kind === 'gifs';
      const isAud = /\.(mp3|wav|m4a|flac)$/i.test(fn) || a.kind === 'audio';
      let media = '';
      if (isVid) media = `<div class="relative"><video src="${esc(url)}" controls playsinline preload="metadata" class="max-h-[55vh] w-full rounded-xl bg-black"></video><span data-video-dur="${esc(url)}" class="pointer-events-none absolute left-2 top-2 hidden rounded bg-black/60 px-1.5 py-0.5 text-[10px] font-medium text-white"></span></div>`;
      else if (isImg) media = `<img src="${esc(url)}" alt="${esc(fn)}" class="max-h-[55vh] w-full rounded-xl object-contain bg-black/10" />`;
      else if (isAud) media = `<audio src="${esc(url)}" controls class="w-full"></audio>`;
      return `<div class="space-y-1"><div>${media}</div>
        <div class="flex items-center gap-2 text-[11px]"><span class="min-w-0 flex-1 truncate">${esc(fn)}</span>
        ${url ? `<a class="shrink-0 font-medium text-ios-blue underline" href="${esc(url)}" download rel="noopener">下载</a>` : ''}</div></div>`;
    }).join('');
    hydrateVideoDurations(body);
  }
  m.classList.remove('hidden'); m.classList.add('flex');
}
function closeArtifactModal() {
  const m = $('#artifact-modal'); if (!m) return;
  m.classList.add('hidden'); m.classList.remove('flex');
  const body = $('#artifact-modal-body'); if (body) body.innerHTML = '';
}

function openPlayModal(url, name) {
  const modal = $('#play-modal');
  const video = $('#play-modal-video');
  url = withToken(url);
  if (!modal || !video || !url) return;
  const open = $('#play-modal-open'); if (open) open.href = url;
  const dl = $('#play-modal-download'); if (dl) { dl.href = url; dl.setAttribute('download', name || 'video.mp4'); }
  const durEl = $('#play-modal-duration');
  if (durEl) { durEl.textContent = ''; durEl.classList.add('hidden'); }
  video.onloadedmetadata = () => {
    if (durEl && isFinite(video.duration) && video.duration > 0) {
      durEl.textContent = '时长 ' + fmtVideoDur(video.duration);
      durEl.classList.remove('hidden');
    }
  };
  video.src = url;
  modal.classList.remove('hidden');
  modal.classList.add('flex');
  const p = video.play();
  if (p && p.catch) p.catch(() => {});
}

function closePlayModal() {
  const modal = $('#play-modal');
  const video = $('#play-modal-video');
  if (!modal || !video) return;
  try { video.pause(); } catch { /* ignore */ }
  video.removeAttribute('src');
  try { video.load(); } catch { /* ignore */ }
  modal.classList.add('hidden');
  modal.classList.remove('flex');
}

function renderAll() {
  renderOverview();
  renderHosts();
  renderWorkers();
  renderRelease();
  renderWorkerEvents();
  renderTasks();
  renderFooter();
  const updated = $('#monitor-updated');
  if (updated) {
    updated.textContent = state.monitor.at
      ? `更新于 ${new Date(state.monitor.at).toLocaleTimeString('zh-CN')}`
      : '';
  }
}

async function refreshMonitor() {
  try {
    const workers = await api('api/workers');
    await Promise.all((workers.workers || []).map((w) =>
      api(`api/machines/${encodeURIComponent(w.name)}/refresh`, { method: 'POST' })));
    await poll();
    await loadFailures();
    toast('已刷新', 'good');
  } catch (err) {
    toast(err.message, 'error');
  }
}

/**
 * 定时轮询 API。
 *
 * API 模式下服务端不主动推，前端按需来取。
 * 列表用 /api/machines 拉摘要（数据小），只有当前展开的机器才拉完整快照。
 */
let pollTimer = null;

async function poll() {
  if (!state.auto) return;
  try {
    const list = await api('api/machines');
    state.monitor = { at: list.at, machines: list.machines || [] };
    // 摘要里没有主机明细，需要单独拉
    await Promise.all((list.machines || []).map(async (m) => {
      const full = await api(`api/machines/${encodeURIComponent(m.name)}`);
      const idx = state.monitor.machines.findIndex((x) => x.name === m.name);
      if (idx >= 0) state.monitor.machines[idx] = { ...m, ...full };
    }));
    api('api/workers').then((w) => {
      state.workerConns = w.connections || [];
      state.workerEvents = w.events || [];
      renderWorkers();
      renderWorkerEvents();
    }).catch(() => {});
    api('api/worker/manifest.json').then((m) => { state.manifest = m; renderRelease(); }).catch(() => {});
    renderAll();
    if (state.tab === 'monitor') loadSeries();
    // 失败列表在任务页顺带刷新（15 秒一次，别每次心跳都打 worker）
    if (state.tab === 'queue') await loadQueueTasks();
    // 产物页不在 3 秒心跳里重拉：用下面独立的 20 秒慢刷新（且数据没变不重渲染）
    if (state.tab === 'management' && Date.now() - (state._failuresAt || 0) > 15000) loadFailures();
    if (state.tab === 'management') loadComfyMgmt();
  } catch (err) {
    // 静默重试，不打断用户
  }
}

let productsSlowTimer = null;
function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(poll, 3000);
  // 产物页慢刷新：20 秒一次，且数据没变时不重渲染（避免图片/视频闪烁、页面整体刷新的感觉）
  if (productsSlowTimer) clearInterval(productsSlowTimer);
  productsSlowTimer = setInterval(() => {
    if (state.tab === 'products' && !document.hidden && state.auto) loadProducts();
  }, 20000);
}

// 后台/切走再回来时浏览器会把 setInterval 节流到 1 分钟一次，
// 回到页面立刻补一拍刷新（队列/监控数据秒级出现，不用等下一个定时器）。
document.addEventListener('visibilitychange', () => {
  if (document.hidden || !state.auto) return;
  poll();
});
window.addEventListener('focus', () => {
  if (state.auto) poll();
});

// ─────────────────────────────────────────────── 启动

async function boot() {
  try {
    const saved = localStorage.getItem('cf-theme');
    applyTheme(saved || (window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'));
  } catch { applyTheme('light'); }

  // 先把上次的位置读回来，再绑定页签控件
  const ui = loadUi();
  const VALID_TABS = ['monitor', 'queue', 'products', 'management'];
  if (ui.tab && VALID_TABS.includes(ui.tab)) state.tab = ui.tab;
  // 支持 URL hash 直接指定页签（#queue / #products / #monitor / #management），便于分享与自动化验证
  const hashTab = String(location.hash || '').replace(/^#/, '');
  if (VALID_TABS.includes(hashTab)) state.tab = hashTab;
  if (ui.hostSelected) state.hostSelected = ui.hostSelected;
  if (ui.chartMachine) state.chartMachine = ui.chartMachine;
  if (ui.chartRange) state.chartRange = Number(ui.chartRange) || 60;
  if (typeof ui.auto === 'boolean') state.auto = ui.auto;

  $('#theme-toggle')?.addEventListener('click', toggleTheme);
  // 产物长按（触屏）/右键 → 弹出操作菜单（下载 / 删除）
  let _lpTimer = null;
  const clearLp = () => { if (_lpTimer) { clearTimeout(_lpTimer); _lpTimer = null; } };
  document.addEventListener('pointerdown', (e) => {
    const card = e.target.closest('[data-product-idx]');
    if (!card) return;
    const idx = Number(card.dataset.productIdx);
    clearLp();
    _lpTimer = setTimeout(() => {
      _lpTimer = null;
      state._suppressClick = true;
      setTimeout(() => { state._suppressClick = false; }, 600);
      openProductMenu(idx);
    }, 550);
  }, { passive: true });
  ['pointerup', 'pointercancel', 'pointerleave', 'scroll'].forEach((ev) => {
    document.addEventListener(ev, clearLp, { passive: true });
  });
  document.addEventListener('pointermove', (e) => { if (_lpTimer && Math.abs(e.movementX) + Math.abs(e.movementY) > 6) clearLp(); }, { passive: true });
  document.addEventListener('contextmenu', (e) => {
    const card = e.target.closest('[data-product-idx]');
    if (!card) return;
    e.preventDefault();
    openProductMenu(Number(card.dataset.productIdx));
  });
  $('#product-menu')?.addEventListener('click', (e) => { if (e.target === e.currentTarget) closeProductMenu(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeProductMenu(); });
  $('#play-modal-close')?.addEventListener('click', closePlayModal);
  $('#cleared-modal-close')?.addEventListener('click', closeClearedModal);
  $('#artifact-modal-close')?.addEventListener('click', closeArtifactModal);
  $('#artifact-modal')?.addEventListener('click', (e) => { if (e.target === e.currentTarget) closeArtifactModal(); });
  $('#cleared-modal-refresh')?.addEventListener('click', loadClearedInfo);
  $('#cleared-modal')?.addEventListener('click', (e) => { if (e.target === e.currentTarget) closeClearedModal(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeClearedModal(); });
  $('#play-modal')?.addEventListener('click', (e) => { if (e.target === e.currentTarget) closePlayModal(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closePlayModal(); });
  // 初始化时直接选中上次停留的页签，**不用 rAF 延迟**，
  // 否则高亮会被延迟的初始化改回第一项。
  $('#tabs') && bindSegmented($('#tabs'), selectTab, 'data-tab', {
    silentInit: true,
    initialTab: state.tab,
  });
  window.addEventListener('resize', () => $$('.segmented').forEach(moveThumb));

  // 手机端：左右滑动内容区切换页签（循环：监控 ⇄ 队列 ⇄ 产物 ⇄ 管理）
  (function initSwipeTabs() {
    const ORDER = ['monitor', 'queue', 'products', 'management'];
    const MODALS = ['#artifact-modal', '#play-modal', '#cleared-modal', '#product-menu'];
    let sx = 0, sy = 0, st = 0, active = false;
    const modalOpen = () => MODALS.some((sel) => {
      const el = document.querySelector(sel);
      return el && !el.classList.contains('hidden');
    });
    document.addEventListener('touchstart', (e) => {
      active = false;
      if (!e.touches || e.touches.length !== 1 || modalOpen()) return;
      const t = e.target;
      if (t && t.closest && t.closest('input,textarea,select,video,audio,iframe,.segmented,[data-no-swipe],.no-swipe')) return;
      sx = e.touches[0].clientX; sy = e.touches[0].clientY; st = Date.now(); active = true;
    }, { passive: true });
    document.addEventListener('touchend', (e) => {
      if (!active || !e.changedTouches || !e.changedTouches.length) return;
      active = false;
      const dx = e.changedTouches[0].clientX - sx;
      const dy = e.changedTouches[0].clientY - sy;
      const dt = Date.now() - st;
      if (dt > 800) return;
      if (Math.abs(dx) < 60 || Math.abs(dx) < Math.abs(dy) * 1.6) return;
      const idx = ORDER.indexOf(state.tab);
      if (idx < 0) return;
      const next = dx < 0 ? ORDER[(idx + 1) % ORDER.length] : ORDER[(idx - 1 + ORDER.length) % ORDER.length];
      pickTabSilently(next);   // 顶部页签高亮/滑块跟随
      selectTab(next);
      // 滑动过渡：左滑（下一 tab）→ 新页从右侧滑入；右滑（上一 tab）→ 从左侧滑入
      const panel = $$('[data-panel]').find((p) => p.dataset.panel === next);
      if (panel) {
        panel.classList.remove('cf-slide-in-left', 'cf-slide-in-right');
        void panel.offsetWidth;
        panel.classList.add(dx < 0 ? 'cf-slide-in-left' : 'cf-slide-in-right');
      }
    }, { passive: true });
  })();

  initDateDefaults();
  // 恢复上次停留的页签对应的内容
  if (state.tab !== 'monitor') {
    $$('[data-panel]').forEach((p) => p.classList.toggle('hidden', p.dataset.panel !== state.tab));
    if (state.tab === 'monitor') loadSeries();
    if (state.tab === 'queue') loadQueueTasks();
    if (state.tab === 'products') loadProducts();
  }
  const autoBtn = $('#auto-toggle');
  if (autoBtn) autoBtn.textContent = `自动刷新：${state.auto ? '开' : '关'}`;

  document.addEventListener('click', (event) => {
    // 产物预览：图片/视频/音频弹窗 + 下载
    const preview = event.target.closest('[data-preview]');
    if (preview) {
      const item = state.previewItems?.[Number(preview.dataset.preview)];
      if (item) openOutputPreview(item.machine, item.instance, item.file);
      return;
    }
    if (state._suppressClick) { state._suppressClick = false; return; }
    const action = event.target.closest('[data-action]')?.dataset.action;
    if (!action) return;
    if (action === 'refresh-monitor') refreshMonitor();
    if (action === 'rerun-task') {
      const runBtn = event.target.closest('[data-action="rerun-task"]');
      rerunTask(runBtn);
    }
    if (action === 'dismiss-failure') {
      const disBtn = event.target.closest('[data-action="dismiss-failure"]');
      dismissFailure(disBtn);
    }
    if (action === 'outputs-refresh') {
      // 刷新回到**第 1 页** —— 最新产物在最上面。
      // 停在第 2/3 页时刷新，内容还是老的那几页，看着像「没效果」。
      state.outputsPage = 0;
      loadOutputs({ toast: true });
    }
    // 历史产物翻页
    if (action === 'outputs-prev' && state.outputsPage > 0) {
      state.outputsPage--;
      loadOutputs();
    }
    if (action === 'outputs-next'
        && (state.outputsPage + 1) * state.outputsLimit < state.outputsTotal) {
      state.outputsPage++;
      loadOutputs();
    }

    // 展开/收起任务时间线
    const toggle = event.target.closest('[data-archive-toggle]');
    if (toggle) {
      const id = toggle.dataset.archiveToggle;
      if (state.expanded.has(id)) state.expanded.delete(id);
      else state.expanded.add(id);
      renderArchive();
    }
    if (action === 'product-play') {
      const btn = event.target.closest('[data-action="product-play"]');
      if (btn) {
        const pidx = Number(btn.dataset.productIdx);
        const pit = state.products?.[pidx];
        const pno = pit ? (pit.task_label || (pit.task_no ? '#' + String(pit.task_no).padStart(3, '0') : '')) : '';
        openPlayModal(btn.dataset.url, (pno ? pno + ' ' : '') + (btn.dataset.name || ''));
      }
      return;
    }
    if (action === 'product-text') {
      const btn = event.target.closest('[data-action="product-text"]');
      if (!btn) return;
      openTextPreview(btn.dataset.url, btn.dataset.name || '文本');
      return;
    }
    if (action === 'product-image') {
      const btn = event.target.closest('[data-action="product-image"]');
      if (!btn) return;
      const idx = Number(btn.dataset.productIdx);
      const it = state.products?.[idx];
      if (!it) return;
      const url = productUrl(it);
      const noLabel = it.task_label || (it.task_no ? '#' + String(it.task_no).padStart(3, '0') : '');
      openArtifactModal({ id: it.task_id || '', title: (noLabel ? noLabel + ' ' : '') + (it.filename || it.name || '图片预览'),
        artifacts: [{ filename: it.filename || it.name || '', url }] });
      return;
    }
    if (event.target.closest('#product-menu-delete')) {
      const it = state._menuItem;
      if (!it) return;
      if (!confirm(`确定删除产物「${it.filename || it.name || ''}」？\n（只删 t430 上的副本文件，列表里隐藏）`)) return;
      const body = it.source === 'queue'
        ? { source: 'queue', task_id: it.task_id, name: it.name || it.filename }
        : { source: 'legacy', rel: it.rel || it.filename };
      api('api/products/delete', { method: 'POST', body })
        .then(() => { toast('产物已删除', 'good'); closeProductMenu(); loadProducts(); })
        .catch((err) => toast(err.message, 'error'));
      return;
    }
    if (event.target.closest('#product-menu-cancel')) { closeProductMenu(); return; }
    if (action === 'retry-queue-task') {
      const btn = event.target.closest('[data-action="retry-queue-task"]');
      const id = btn?.dataset.queueId;
      if (!id) return;
      const no = btn?.dataset.queueNo || id;
      api(`api/queue-tasks/${id}/retry`, { method: 'POST', body: {} })
        .then(() => { toast(`任务 #${no} 已重新排队`, 'good'); loadQueueTasks(); })
        .catch((err) => toast(err.message, 'error'));
      return;
    }
    if (action === 'activate-config') {
      const row = event.target.closest('[data-cfg-key]');
      const key = row?.dataset.cfgKey || '';
      const [worker, instance] = key.split('|');
      const sel = row?.querySelector('[data-cfg-select]');
      const id = Number(sel?.value || 0);
      if (!id) { toast('先选择一个启动参数版本', 'error'); return; }
      if (!confirm(`确定把选中的启动参数版本设为 ${worker}/${instance} 的生效版本？\n（下次重启 ComfyUI 才会使用）`)) return;
      api('api/comfy-launch-configs/activate', { method: 'POST', body: { id } })
        .then(() => { toast('已切换生效版本', 'good'); loadComfyMgmt(); })
        .catch((err) => toast(err.message, 'error'));
      return;
    }
    if (action === 'restart-comfy') {
      const btn = event.target.closest('[data-action="restart-comfy"]');
      const worker = btn?.dataset.worker;
      const instance = btn?.dataset.instance;
      if (!worker || !instance) return;
      if (!confirm(`确定重启 ${worker} 的 ComfyUI（${instance}）？\n正在跑的任务会被中断。`)) return;
      api('api/comfy-instance/restart', { method: 'POST', body: { worker, instance, requested_by: 'web' } })
        .then((r) => { toast(`重启申请已提交（#${r.id}）· serv 会下发给 worker`, 'good'); loadComfyMgmt(); })
        .catch((err) => toast(err.message, 'error'));
      return;
    }
    if (action === 'save-config') {
      const row = event.target.closest('[data-cfg-key]');
      const key = row?.dataset.cfgKey || '';
      const [worker, instance] = key.split('|');
      const name = row?.querySelector('[data-cfg-name]')?.value.trim() || '';
      const args = row?.querySelector('[data-cfg-args]')?.value.trim() || '';
      if (!name || !args) { toast('版本名和启动参数都要填', 'error'); return; }
      api('api/comfy-launch-configs', { method: 'POST', body: { worker, instance, name, args, note: '' } })
        .then(() => { toast(`已保存启动参数版本 ${name}`, 'good'); loadComfyMgmt(); })
        .catch((err) => toast(err.message, 'error'));
      return;
    }
    if (action === 'submit-job') {
      const desc = ($('#job-desc')?.value || '').trim();
      const kind = ($('#job-kind')?.value || '').trim() || 'task';
      const title = ($('#job-title')?.value || '').trim();
      if (!desc) { toast('先填任务内容', 'error'); return; }
      if (!confirm('确定提交这个 job？\n它会让 DSH headless 以 goal 模式自动执行（可能修改代码/文件）。')) return;
      api('api/jobs', { method: 'POST', body: { kind, title, description: desc } })
        .then((r) => {
          toast(r.dispatched ? `job #${r.id} 已提交给 job-mcp` : `job #${r.id} 已创建（触发 job-mcp 失败，可稍后重试）`, r.dispatched ? 'good' : 'error');
          const d = $('#job-desc'); if (d) d.value = '';
          loadComfyMgmt();
        })
        .catch((err) => toast(err.message, 'error'));
      return;
    }
    if (action === 'cancel-job') {
      const btn = event.target.closest('[data-action="cancel-job"]');
      const id = btn?.dataset.jobId;
      if (!id) return;
      if (!confirm(`确定取消 job #${id}？`)) return;
      api(`api/jobs/${id}/cancel`, { method: 'POST', body: {} })
        .then(() => { toast(`job #${id} 已取消`, 'good'); loadComfyMgmt(); })
        .catch((err) => toast(err.message, 'error'));
      return;
    }
    if (action === 'cancel-queue-task') {
      const btn = event.target.closest('[data-action="cancel-queue-task"]');
      const id = btn?.dataset.queueId;
      if (!id) return;
      const no = btn?.dataset.queueNo || id;
      cancelQueueTaskFlow(id, no);
      return;
    }
    if (action === 'toggle-queue-card') {
      const key = event.target.closest('[data-card-key]')?.dataset.cardKey;
      if (key) {
        if (state.expandedQueue.has(key)) state.expandedQueue.delete(key); else state.expandedQueue.add(key);
        renderQueueTasks();
      }
      return;
    }
    if (action === 'preview-task-artifacts') {
      const el = event.target.closest('[data-task-id]');
      const id = Number(el?.dataset.taskId || 0);
      const kind = el?.dataset.taskKind || 'queue';
      const t = kind === 'job'
        ? (state.queueJobs || []).find((x) => Number(x.id) === id)
        : (state.queueTasks || []).find((x) => Number(x.id) === id);
      if (t) openArtifactModal(kind === 'job' ? { ...t, artifacts: t.artifacts || [] } : t);
      return;
    }
    if (action === 'show-cleared') { openClearedModal(); return; }
    if (action === 'restore-archived') {
      const el = event.target.closest('[data-action="restore-archived"]');
      const kind = el?.dataset.kind, ref = el?.dataset.ref;
      if (!kind || !ref) return;
      if (!confirm(`确定恢复这条已清理记录（${kind} #${ref}）？`)) return;
      api('api/history-archive/restore', { method: 'POST', body: { kind, ref_id: ref } })
        .then(() => { toast('已恢复', 'good'); loadClearedInfo(); loadQueueTasks(); loadFailures(); })
        .catch((err) => toast(err.message, 'error'));
      return;
    }
    if (action === 'clear-failures') {
      if (!confirm('确定清理失败信息？\n失败的任务/job 会归档到历史库（不删除），web 不再显示。')) return;
      api('api/clear-failures', { method: 'POST', body: {} })
        .then((r) => { toast(`已清理：队列 ${r.queue_tasks||0} · job ${r.jobs||0} · 失败记录 ${r.tasks||0}`, 'good'); loadQueueTasks(); loadFailures(); })
        .catch((err) => toast(err.message, 'error'));
      return;
    }
    if (action === 'queue-refresh') { loadQueueTasks(); return; }
    if (action === 'queue-prev' && state.queuePage > 0) { state.queuePage -= 1; renderQueueTasks(); return; }
    if (action === 'queue-next') {
      const totalRows = (state.queueTasks || []).length + (state.queueJobs || []).length;
      const pages = Math.max(1, Math.ceil(totalRows / state.queueLimit));
      if (state.queuePage + 1 < pages) { state.queuePage += 1; renderQueueTasks(); }
      return;
    }
    if (action === 'queue-date-week') {
      state.queueDateFrom = bjToday(6); state.queueDateTo = bjToday(0);
      const f = $('#queue-date-from'); if (f) f.value = state.queueDateFrom;
      const t = $('#queue-date-to'); if (t) t.value = state.queueDateTo;
      state.queuePage = 0;
      loadQueueTasks();
      return;
    }
    if (action === 'products-refresh') { loadProducts(); return; }
    if (action === 'products-prev' && state.productsPage > 0) { state.productsPage -= 1; loadProducts(); return; }
    if (action === 'products-next') {
      const pages = Math.max(1, Math.ceil((state.productsTotal || 0) / state.productsLimit));
      if (state.productsPage + 1 < pages) { state.productsPage += 1; loadProducts(); }
      return;
    }
    if (action === 'products-date-today') {
      state.productsDateFrom = bjToday(0); state.productsDateTo = bjToday(0);
      const f = $('#products-date-from'); if (f) f.value = state.productsDateFrom;
      const t = $('#products-date-to'); if (t) t.value = state.productsDateTo;
      state.productsPage = 0;
      loadProducts();
      return;
    }
    if (action === 'products-date-week') {
      state.productsDateFrom = bjToday(6); state.productsDateTo = bjToday(0);
      const f = $('#products-date-from'); if (f) f.value = state.productsDateFrom;
      const t = $('#products-date-to'); if (t) t.value = state.productsDateTo;
      state.productsPage = 0;
      loadProducts();
      return;
    }
    if (action === 'products-date-clear') {
      state.productsDateFrom = ''; state.productsDateTo = '';
      const f = $('#products-date-from'); if (f) f.value = '';
      const t = $('#products-date-to'); if (t) t.value = '';
      state.productsPage = 0;
      loadProducts();
      return;
    }
    if (action === 'queue-date-today') {
      // 今天（北京时间）快速选择：起止都设为今天
      const d = new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10);
      state.queueDateFrom = d; state.queueDateTo = d;
      const f = $('#queue-date-from'); if (f) f.value = d;
      const t = $('#queue-date-to'); if (t) t.value = d;
      state.queuePage = 0;
      loadQueueTasks();
      return;
    }
    if (action === 'queue-date-clear') {
      state.queueDateFrom = ''; state.queueDateTo = '';
      const f = $('#queue-date-from'); if (f) f.value = '';
      const t = $('#queue-date-to'); if (t) t.value = '';
      state.queuePage = 0;
      loadQueueTasks();
      return;
    }
    if (action === 'toggle-auto') {
      state.auto = !state.auto;
      $('#auto-toggle').textContent = `自动刷新：${state.auto ? '开' : '关'}`;
      saveUi();
      if (state.auto) poll();
    }
  });

  $('#archive-instance')?.addEventListener('change', (e) => {
    state.archiveInstance = e.target.value;
    const all = state.archive;
    state.archive = state.archiveInstance
      ? all.filter((r) => r.instance === state.archiveInstance)
      : all;
    renderArchive();
  });

  $('#products-date-from')?.addEventListener('change', (e) => {
    state.productsDateFrom = e.target.value || '';
    state.productsPage = 0;
    loadProducts();
  });
  $('#products-date-to')?.addEventListener('change', (e) => {
    state.productsDateTo = e.target.value || '';
    state.productsPage = 0;
    loadProducts();
  });
  $('#queue-date-from')?.addEventListener('change', (e) => {
    state.queueDateFrom = e.target.value || '';
    state.queuePage = 0;
    loadQueueTasks();
  });
  $('#queue-date-to')?.addEventListener('change', (e) => {
    state.queueDateTo = e.target.value || '';
    state.queuePage = 0;
    loadQueueTasks();
  });
  $('#host-select')?.addEventListener('change', (e) => {
    state.hostSelected = e.target.value;
    state.chartMachine = state.hostSelected;
    saveUi();
    renderHosts();
    renderOverview();
    loadSeries();
  });
  $('#chart-machine')?.addEventListener('change', (e) => {
    state.chartMachine = e.target.value;
    saveUi();
    loadSeries();
  });
  $('#chart-range')?.addEventListener('change', (e) => {
    state.chartRange = Number(e.target.value);
    saveUi();
    loadSeries();
  });

  await poll();
  // 历史产物单独拉一页 —— 它走档案，不随 3 秒心跳刷新，
  // 否则用户翻到第 5 页时会被心跳打回第一页。
  await loadOutputs();
  loadFailures();
  startPolling();

  // 恢复滚动位置（曲线页看久了，刷新不该弹回顶部）
  if (ui.scrollY) {
    requestAnimationFrame(() => window.scrollTo(0, ui.scrollY));
  }

  // 滚动与关闭前都记一下
  let scrollTimer = null;
  window.addEventListener('scroll', () => {
    if (scrollTimer) clearTimeout(scrollTimer);
    scrollTimer = setTimeout(saveUi, 400);
  }, { passive: true });
  window.addEventListener('beforeunload', saveUi);
  window.addEventListener('pagehide', saveUi);
}

// 把状态挂到 window 上，方便自动化测试读取真实数据。
// 页面显示的数字都是从这里来的，测试直接读它，
// 就不用拿「实时接口」去比「页面的轮询快照」——
// 那两者本来就差一拍，比出来的结果没有意义。
window.__cfState = state;

await boot();
