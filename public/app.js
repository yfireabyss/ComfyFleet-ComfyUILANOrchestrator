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
  { key: 'cpu', label: 'CPU 总占用', unit: '%', max: 100, color: '#007aff' },
  { key: 'mem', label: '内存占用', unit: '%', max: 100, color: '#af52de' },
  { key: 'boardTemp', label: '主机温度', unit: '°C', max: null, color: '#ff9500' },
  { key: 'g0Util', label: 'GPU0 利用率', unit: '%', max: 100, color: '#34c759' },
  { key: 'g0Temp', label: 'GPU0 温度', unit: '°C', max: null, color: '#ff3b30' },
  { key: 'g1Util', label: 'GPU1 利用率', unit: '%', max: 100, color: '#30b0c7' },
  { key: 'g1Temp', label: 'GPU1 温度', unit: '°C', max: null, color: '#ff2d55' },
];

// ─────────────────────────────────────────────── 工具

function fmtDuration(seconds) {
  if (seconds === null || seconds === undefined || seconds < 0) return '—';
  const s = Math.round(seconds);
  if (s < 60) return `${s} 秒`;
  if (s < 3600) return `${Math.floor(s / 60)} 分 ${s % 60} 秒`;
  const h = Math.floor(s / 3600);
  return `${h} 小时 ${Math.floor((s % 3600) / 60)} 分`;
}

function fmtBytes(n) {
  if (!n && n !== 0) return '—';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let v = Number(n);
  let i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  return `${v.toFixed(i ? 1 : 0)} ${units[i]}`;
}

function toast(message, kind = '') {
  const box = $('#toasts');
  if (!box) return;
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.textContent = message;
  box.append(el);
  setTimeout(() => el.remove(), 3600);
}

async function api(path, { method = 'GET', body } = {}) {
  const resp = await fetch(path, {
    method,
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
  return data;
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

function bindSegmented(group, onPick, attribute) {
  if (!group) return;
  const items = Array.from(group.querySelectorAll('.seg-item'));
  const thumb = group.querySelector('.seg-thumb');
  const select = (item) => {
    items.forEach((i) => i.setAttribute('aria-selected', String(i === item)));
    if (thumb) {
      const parent = group.getBoundingClientRect();
      const rect = item.getBoundingClientRect();
      thumb.style.width = `${rect.width}px`;
      thumb.style.transform = `translateX(${rect.left - parent.left}px)`;
    }
    onPick(item.getAttribute(attribute));
  };
  items.forEach((item) => item.addEventListener('click', () => select(item)));
  const first = items.find((i) => i.getAttribute('aria-selected') === 'true') || items[0];
  if (first) requestAnimationFrame(() => select(first));
}

function selectTab(tab) {
  state.tab = tab;
  $$('[data-panel]').forEach((p) => p.classList.toggle('hidden', p.dataset.panel !== tab));
  saveUi();
  if (tab === 'charts') loadSeries();
}

// ─────────────────────────────────────────────── 总览

function renderOverview() {
  const box = $('#overview');
  if (!box) return;
  const machines = state.monitor.machines || [];
  if (!machines.length) {
    box.innerHTML = '<p class="col-span-4 py-6 text-center text-[12px] text-ios-gray">还没有收到数据，检查 worker 是否在运行。</p>';
    return;
  }
  const online = machines.filter((m) => m.online).length;
  let maxCpu = 0;
  let maxGpuTemp = 0;
  let running = 0;
  let queued = 0;
  for (const m of machines) {
    const host = m.host || {};
    maxCpu = Math.max(maxCpu, host.cpu?.total || 0);
    for (const g of m.gpus || []) maxGpuTemp = Math.max(maxGpuTemp, g.temp_c || 0);
    for (const c of m.comfy || []) {
      running += c.queue_running?.length || 0;
      queued += c.queue_pending?.length || 0;
    }
  }
  const cards = [
    { label: '在线机器', value: `${online}/${machines.length}`, tone: online === machines.length ? 'good' : 'bad' },
    { label: 'CPU 峰值', value: `${Math.round(maxCpu)}%`, tone: maxCpu > 85 ? 'warn' : '' },
    { label: 'GPU 最高温', value: maxGpuTemp ? `${Math.round(maxGpuTemp)}°` : '—', tone: maxGpuTemp > 85 ? 'bad' : maxGpuTemp > 75 ? 'warn' : 'good' },
    { label: '运行/排队', value: `${running}/${queued}`, tone: running ? 'good' : '' },
  ];
  box.innerHTML = cards.map((c) =>
    `<div class="stat ${c.tone}"><span class="stat-value">${esc(c.value)}</span>` +
    `<span class="stat-label">${esc(c.label)}</span></div>`).join('');

  const summary = $('#cluster-summary');
  if (summary) {
    summary.classList.toggle('hidden', machines.length === 0);
    const dot = summary.querySelector('span[data-count]');
    if (dot) dot.textContent = `${online}/${machines.length} 在线 · ${running} 个任务在跑`;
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
    <span class="text-ios-gray">${esc(label)}</span>
    <span class="font-mono">${esc(value)}</span></div>${extra}`;
}

function gpuBlock(gpu, index) {
  const temp = gpu.temp_c;
  const tempTone = temp > 85 ? 'text-ios-red' : temp > 75 ? 'text-ios-orange' : '';
  const power = gpu.power_limit_w ? `${gpu.power_w} / ${gpu.power_limit_w} W` : `${gpu.power_w} W`;
  return `<div class="rounded-xl bg-black/3 dark:bg-white/6 p-2.5">
    <div class="flex items-baseline justify-between gap-2">
      <span class="truncate text-[12px] font-medium">GPU${index} · ${esc(gpu.name)}</span>
      <span class="font-mono text-[13px] font-semibold ${tempTone}">${temp}°C</span>
    </div>
    <div class="mt-1.5 space-y-1.5">
      ${metricRow('利用率', `${gpu.util_pct ?? 0}%`, bar(gpu.util_pct, 'bg-ios-green'))}
      ${metricRow('显存', `${gpu.mem_used_mb} / ${gpu.mem_total_mb} MB`, bar(gpu.mem_pct, 'bg-ios-purple'))}
      ${metricRow('功耗', power, bar(gpu.power_limit_w ? (gpu.power_w / gpu.power_limit_w) * 100 : 0, 'bg-ios-orange'))}
      ${metricRow('核心频率', `${gpu.clock_sm_mhz ?? '—'} MHz`)}
    </div>
  </div>`;
}

function comfyBlock(comfy) {
  const cur = comfy.current;
  const eta = comfy.eta || {};
  const phase = cur ? cur.phase : (comfy.queue_running?.length ? '运行中（阶段未知）' : '空闲');
  const pct = cur?.percent;

  const etaText = eta.eta_s !== null && eta.eta_s !== undefined
    ? `${fmtDuration(eta.eta_s)}<span class="text-ios-gray"> · ${esc(eta.basis || '')}</span>`
    : '<span class="text-ios-gray">还在估算</span>';

  const nodeInfo = cur?.class_type
    ? `节点 ${cur.node} · ${esc(cur.class_type)}`
    : '';

  return `<div class="rounded-xl bg-black/3 dark:bg-white/6 p-2.5">
    <div class="flex flex-wrap items-baseline justify-between gap-2">
      <span class="text-[12px] font-medium">${esc(comfy.name)}</span>
      <span class="text-[11px] ${comfy.online ? 'text-ios-green' : 'text-ios-red'}">${comfy.online ? '在线' : '离线'}</span>
    </div>
    <div class="mt-1 text-[13px] font-semibold">${esc(phase)}</div>
    ${nodeInfo ? `<div class="text-[11px] text-ios-gray">${nodeInfo}</div>` : ''}
    ${pct !== null && pct !== undefined ? `<div class="mt-1.5">${bar(pct)}</div>
      <div class="mt-1 text-[11px] text-ios-gray">${cur.step}/${cur.steps} 步 · ${pct}%</div>` : ''}
    <div class="mt-1.5 flex items-baseline justify-between gap-2 text-[11px]">
      <span class="text-ios-gray">预计还要</span>
      <span class="font-mono">${etaText}</span>
    </div>
    <div class="mt-1 flex items-baseline justify-between gap-2 text-[11px] text-ios-gray">
      <span>运行 ${comfy.queue_running?.length || 0} · 排队 ${comfy.queue_pending?.length || 0}</span>
      <span>v${esc(comfy.version || '?')}</span>
    </div>
  </div>`;
}

function hostCard(machine) {
  const host = machine.host || {};
  const cpu = host.cpu || {};
  const mem = host.memory || {};
  const temps = host.temps || {};
  const boardTemps = Object.entries(temps.board || {});
  const cpuTemps = Object.entries(temps.cpu || {});

  const tempEntries = boardTemps.length
    ? boardTemps.map(([k, v]) => `${esc(k)} ${v}°C`).join(' · ')
    : '无温度数据';

  const online = machine.online !== false;

  return `<div class="card">
    <div class="card-head flex items-start gap-3">
      <div class="min-w-0 flex-1">
        <h2 class="card-title flex items-center gap-2">
          <span class="size-2 shrink-0 rounded-full ${online ? 'bg-ios-green' : 'bg-ios-red'}"></span>
          <span class="truncate">${esc(machine.workerLabel || machine.name)}</span>
        </h2>
        <p class="card-sub">${esc(host.hostname || machine.name)} · ${esc(host.os || '')}${machine.latencyMs !== undefined ? ` · 延迟 ${machine.latencyMs}ms` : ''}</p>
      </div>
    </div>

    <div class="space-y-3 p-4 pt-0">
      <!-- 主机 -->
      <div class="rounded-xl bg-black/3 dark:bg-white/6 p-2.5">
        <div class="mb-2 text-[12px] font-semibold">主机</div>
        <div class="space-y-1.5">
          ${metricRow(`CPU 占用（${cpu.core_count || 0} 核）`, `${cpu.total ?? 0}%`, bar(cpu.total, 'bg-ios-blue'))}
          <div class="mt-1.5">${cpuCores(cpu.cores)}</div>
          <div class="flex justify-between text-[10px] text-ios-gray"><span>0%</span><span>逐核占用</span><span>100%</span></div>
          ${metricRow('内存', `${mem.used_gb ?? '—'} / ${mem.total_gb ?? '—'} GB (${mem.percent ?? 0}%)`, bar(mem.percent, 'bg-ios-purple'))}
          ${metricRow('温度', tempEntries)}
          ${cpuTemps.length ? metricRow('CPU 核心温度', cpuTemps.map(([k, v]) => `${esc(k)} ${v}°C`).join(' · ')) : ''}
          ${host.disks?.length ? metricRow('磁盘', host.disks.map((d) => `${esc(d.path)} ${Math.round(d.percent)}%`).join(' · ')) : ''}
          ${metricRow('进程数', String(host.processes ?? '—'))}
        </div>
      </div>

      <!-- GPU -->
      ${machine.gpus?.length ? `<div>
        <div class="mb-1.5 text-[12px] font-semibold">显卡</div>
        <div class="grid gap-2 sm:grid-cols-2">${machine.gpus.map(gpuBlock).join('')}</div>
      </div>` : ''}

      <!-- ComfyUI -->
      ${machine.comfy?.length ? `<div>
        <div class="mb-1.5 text-[12px] font-semibold">ComfyUI</div>
        <div class="grid gap-2 sm:grid-cols-2">${machine.comfy.map(comfyBlock).join('')}</div>
      </div>` : ''}

      <!-- speech -->
      ${machine.speech ? `<div class="rounded-xl bg-black/3 dark:bg-white/6 p-2.5">
        <div class="mb-1.5 text-[12px] font-semibold">语音服务</div>
        ${metricRow('状态', machine.speech.status === 'ok' ? '正常' : (machine.speech.status || '不可用'))}
        ${machine.speech.default_model ? metricRow('ASR 模型', machine.speech.default_model) : ''}
        ${machine.speech.tts ? metricRow('TTS', machine.speech.tts) : ''}
        ${machine.speech.tts_voices !== undefined ? metricRow('音色数', String(machine.speech.tts_voices)) : ''}
      </div>` : ''}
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
  box.innerHTML = machines.map(hostCard).join('');
}

// ─────────────────────────────────────────────── 任务页

function renderTasks() {
  const live = $('#live-tasks');
  const queue = $('#queue-list');
  const recent = $('#recent-list');
  if (!live) return;

  const machines = state.monitor.machines || [];
  const items = [];
  const queues = [];
  const recents = [];

  for (const m of machines) {
    for (const c of m.comfy || []) {
      const cur = c.current;
      const running = c.queue_running?.length || 0;
      if (cur || running) {
        items.push({ machine: m, comfy: c, cur });
      }
      for (const q of c.queue_running || []) queues.push({ machine: m.workerLabel || m.name, comfy: c, item: q, running: true });
      for (const q of c.queue_pending || []) queues.push({ machine: m.workerLabel || m.name, comfy: c, item: q, running: false });
      for (const r of c.recent || []) recents.push({ machine: m.workerLabel || m.name, comfy: c, rec: r });
    }
  }

  live.innerHTML = items.length ? items.map(({ machine, comfy, cur }) => {
    const eta = comfy.eta || {};
    const pct = cur?.percent;
    const etaText = eta.eta_s !== null && eta.eta_s !== undefined
      ? fmtDuration(eta.eta_s) : '估算中';
    return `<div class="task-row">
      <div class="task-top">
        <span class="task-name">${esc(machine.workerLabel || machine.name)}</span>
        <span class="task-meta">${esc(comfy.name)}</span>
        <span class="task-meta">${esc(cur ? cur.phase : '运行中')}</span>
        ${cur?.class_type ? `<span class="task-meta">${esc(cur.class_type)}</span>` : ''}
      </div>
      ${pct !== null && pct !== undefined ? `<div class="task-bar"><div style="width:${pct}%"></div></div>
        <div class="text-[11px] text-ios-gray">${cur.step}/${cur.steps} 步 · ${pct}%</div>` : ''}
      <div class="flex items-baseline justify-between gap-2 text-[12px]">
        <span class="text-ios-gray">预计还要</span>
        <span class="font-mono font-semibold">${esc(etaText)}
          <span class="text-[11px] font-normal text-ios-gray">${esc(eta.basis || '')}</span></span>
      </div>
    </div>`;
  }).join('') : '<p class="text-[12px] text-ios-gray">当前没有正在执行的任务。</p>';

  queue.innerHTML = queues.length ? queues.map((q) =>
    `<div class="queue-row">
      <span class="task-meta">${esc(String(q.item.prompt_id || '').slice(0, 12))}</span>
      <span>${esc(q.machine)}</span>
      <span class="text-ios-gray">${q.running ? '执行中' : '排队中'} · ${esc(q.comfy.name)}</span>
    </div>`).join('') : '<p class="text-[12px] text-ios-gray">队列为空。</p>';

  recent.innerHTML = recents.length ? recents.slice(0, 20).map((r) =>
    `<div class="queue-row">
      <span class="task-meta">${esc(String(r.rec.prompt_id || '').slice(0, 12))}</span>
      <span>${esc(r.machine)}</span>
      <span class="text-ios-gray">${esc(r.comfy.name)} · ${r.rec.file_count || 0} 个文件</span>
    </div>`).join('') : '<p class="text-[12px] text-ios-gray">还没有已完成的任务记录。</p>';
}

// ─────────────────────────────────────────────── 曲线图

/**
 * 画一张 SVG 折线图。
 *
 * 自己画而不是引图表库：项目要求零运行时依赖，而且这里只需要最朴素的折线，
 * 自己画还能控制手机上的字号与触摸精度。
 */
function drawChart(points, metrics, height = 140) {
  if (!points.length) return '<p class="py-8 text-center text-[12px] text-ios-gray">这段时间还没有采样数据。</p>';

  const W = 600;
  const H = height;
  const PAD = { l: 34, r: 8, t: 10, b: 20 };
  const innerW = W - PAD.l - PAD.r;
  const innerH = H - PAD.t - PAD.b;

  const times = points.map((p) => p.t);
  const tMin = Math.min(...times);
  const tMax = Math.max(...times);
  const span = Math.max(1, tMax - tMin);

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

  const grid = [];
  for (let i = 0; i <= 3; i += 1) {
    const gy = PAD.t + (innerH / 3) * i;
    const val = Math.round(yMax - (yMax / 3) * i);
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

  const timeLabels = [
    { t: tMin, anchor: 'start' },
    { t: tMax, anchor: 'end' },
  ].map((l) => {
    const d = new Date(l.t);
    const hh = String(d.getHours()).padStart(2, '0');
    const mm = String(d.getMinutes()).padStart(2, '0');
    return `<text x="${x(l.t).toFixed(1)}" y="${H - 5}" text-anchor="${l.anchor}" font-size="9" fill="currentColor" fill-opacity="0.5">${hh}:${mm}</text>`;
  }).join('');

  return `<svg viewBox="0 0 ${W} ${H}" class="w-full" style="height:${height}px" preserveAspectRatio="none">
    ${grid.join('')}${lines}${timeLabels}
  </svg>`;
}

async function loadSeries() {
  const machines = (state.monitor.machines || []).map((m) => m.name);
  if (!machines.length) return;
  if (!state.chartMachine || !machines.includes(state.chartMachine)) {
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
  const groups = [
    { title: '主机', metrics: CHART_METRICS.filter((m) => ['cpu', 'mem', 'boardTemp'].includes(m.key)) },
    { title: '显卡', metrics: CHART_METRICS.filter((m) => m.key.startsWith('g0') || m.key.startsWith('g1')) },
  ];

  try {
    const data = await api(`api/machines/${encodeURIComponent(state.chartMachine)}/history?minutes=${state.chartRange}`);
    const points = data.points || [];
    area.innerHTML = groups.map((g) => `
      <div>
        <div class="mb-1 text-[12px] font-semibold">${esc(g.title)}</div>
        <div class="rounded-xl bg-black/3 dark:bg-white/6 p-2">${drawChart(points, g.metrics)}</div>
      </div>`).join('');

    if (legend) {
      legend.innerHTML = CHART_METRICS.map((m) =>
        `<span class="flex items-center gap-1 rounded-full bg-black/5 dark:bg-white/10 px-2 py-0.5 text-[11px]">
          <span class="size-2 rounded-full" style="background:${m.color}"></span>${esc(m.label)}</span>`).join('');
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
    text.textContent = machines.length
      ? `API 正常 · ${online}/${machines.length} 个 worker 在线`
      : 'API 正常 · 暂无 worker';
  }
  if (url) {
    url.textContent = `访问地址：${window.location.origin}`;
  }
}

function renderAll() {
  renderOverview();
  renderHosts();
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
    renderAll();
    if (state.tab === 'charts') loadSeries();
  } catch (err) {
    // 静默重试，不打断用户
  }
}

function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(poll, 3000);
}

// ─────────────────────────────────────────────── 启动

async function boot() {
  try {
    const saved = localStorage.getItem('cf-theme');
    applyTheme(saved || (window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'));
  } catch { applyTheme('light'); }

  // 先把上次的位置读回来，再绑定页签控件
  const ui = loadUi();
  if (ui.tab && ['monitor', 'tasks', 'charts', 'workflow'].includes(ui.tab)) state.tab = ui.tab;
  if (ui.chartMachine) state.chartMachine = ui.chartMachine;
  if (ui.chartRange) state.chartRange = Number(ui.chartRange) || 60;
  if (typeof ui.auto === 'boolean') state.auto = ui.auto;

  $('#theme-toggle')?.addEventListener('click', toggleTheme);
  $('#tabs') && bindSegmented($('#tabs'), selectTab, 'data-tab');
  window.addEventListener('resize', () => $$('.segmented').forEach(moveThumb));

  // 恢复页签：bindSegmented 会把第一项设为选中，这里按保存的页签重选
  if (state.tab !== 'monitor') {
    const target = $(`#tabs .seg-item[data-tab="${state.tab}"]`);
    if (target) target.click();
  }
  const autoBtn = $('#auto-toggle');
  if (autoBtn) autoBtn.textContent = `自动刷新：${state.auto ? '开' : '关'}`;

  document.addEventListener('click', (event) => {
    const action = event.target.closest('[data-action]')?.dataset.action;
    if (!action) return;
    if (action === 'refresh-monitor') refreshMonitor();
    if (action === 'toggle-auto') {
      state.auto = !state.auto;
      $('#auto-toggle').textContent = `自动刷新：${state.auto ? '开' : '关'}`;
      saveUi();
      if (state.auto) poll();
    }
    // 第二阶段的调度功能还没接
    if (action === 'browse-workflow' || action === 'save-job'
        || action === 'browse-destination' || action === 'open-destination') {
      toast('派活调度是第二阶段的功能，还没接入', 'error');
    }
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

boot();
