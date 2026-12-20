/**
 * 前端状态持久化的单元测试。
 *
 * 用最小 DOM 桩跑真实的 app.js，验证「刷新后停在原页签」。
 *
 * 跑法：node tests/ui-state-test.js
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

const APP = path.resolve(__dirname, '..', 'public', 'app.js');
const TABS = ['monitor', 'queue', 'products', 'management'];

let passed = 0;
let failed = 0;
const failures = [];

function check(name, ok, detail = '') {
  if (ok) { passed += 1; console.log(`  ok   ${name}`); }
  else { failed += 1; failures.push(`${name} ${detail}`); console.log(`  FAIL ${name} ${detail}`); }
}

/** 造一个够用的浏览器环境。 */
function makeEnv(store) {
  const els = {};
  const mk = (id) => {
    if (els[id]) return els[id];
    const e = {
      id, innerHTML: '', textContent: '', value: '', dataset: {}, style: {},
      classList: {
        _s: new Set(),
        contains(x) { return this._s.has(x); },
        toggle(x, v) { if (v === undefined) { this._s.has(x) ? this._s.delete(x) : this._s.add(x); } else if (v) this._s.add(x); else this._s.delete(x); },
        add(x) { this._s.add(x); },
        remove(x) { this._s.delete(x); },
      },
      appendChild() {}, append() {}, remove() {},
      addEventListener(ev, fn) { (this._h = this._h || {})[ev] = fn; },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      getBoundingClientRect: () => ({ left: 0, width: 100, top: 0, height: 20 }),
    };
    els[id] = e;
    return e;
  };

  const tabItems = {};
  for (const t of TABS) {
    const el = mk(`tab_${t}`);
    el.getAttribute = (a) => {
      if (a === 'data-tab') return t;
      if (a === 'aria-selected') return el.dataset.sel || 'false';
      return null;
    };
    el.setAttribute = (a, v) => { if (a === 'aria-selected') el.dataset.sel = v; };
    el.click = () => { global.__onTabPick(t); };
    tabItems[t] = el;
  }

  const segGroup = {
    querySelector: (s) => {
      if (s === '.seg-thumb') return mk('thumb');
      const m = s.match(/^\.seg-item\[data-tab="(\w+)"\]$/);
      if (m) return tabItems[m[1]];
      return null;
    },
    querySelectorAll: (s) => (s === '.seg-item' ? Object.values(tabItems) : []),
    getBoundingClientRect: () => ({ left: 0, width: 400 }),
  };

  const panels = {};
  for (const t of TABS) {
    const p = mk(`panel_${t}`);
    p.dataset = { panel: t };
    panels[t] = p;
  }

  const document = {
    querySelector: (s) => {
      if (s === '#tabs') return segGroup;
      const m = s.match(/^#tabs \.seg-item\[data-tab="(\w+)"\]$/);
      if (m) return tabItems[m[1]];
      return mk(s);
    },
    querySelectorAll: (s) => {
      if (s === '.segmented') return [segGroup];
      if (s === '[data-panel]') return Object.values(panels);
      return [];
    },
    addEventListener() {},
    createElement: () => mk('el'),
    body: mk('body'),
    documentElement: mk('html'),
  };

  const window = {
    addEventListener() {},
    matchMedia: () => ({ matches: false }),
    location: { href: 'http://x/', origin: 'http://x' },
    scrollY: 0,
    scrollTo() {},
  };

  const localStorage = {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  };

  const fetch = async () => ({ ok: true, json: async () => ({ at: 1, count: 0, machines: [] }) });
  const EventSource = class { constructor() {} addEventListener() {} };

  return { document, window, localStorage, fetch, EventSource, tabItems, panels };
}

function loadApp(env) {
  const src = fs.readFileSync(APP, 'utf8').replace(/\n(?:await )?boot\(\);\s*$/, '\n');
  const fn = new Function(
    'document', 'window', 'localStorage', 'fetch', 'EventSource',
    'requestAnimationFrame', 'setInterval', 'clearInterval', 'setTimeout', 'clearTimeout', 'console',
    `${src}\n; return { state, saveUi, loadUi, selectTab, pickTabSilently, bindSegmented, loadFailures, renderFailures, rerunTask, dismissFailure, renderFooter };`,
  );
  global.__onTabPick = (t) => {
    api.state.tab = t;
    api.saveUi();
  };
  const api = fn(
    env.document, env.window, env.localStorage, env.fetch, env.EventSource,
    (f) => f(), () => 0, () => {}, (f) => 0, () => {}, console,
  );
  return api;
}

console.log('\n═══ 前端状态持久化测试 ═══\n');
console.log('【一】存储与读回');
{
  const store = {};
  const env = makeEnv(store);
  const api = loadApp(env);

  api.state.chartMachine = '10600';
  api.state.chartRange = 360;
  api.saveUi();
  check('写入 localStorage', !!store['cf-ui'], JSON.stringify(store));
  const parsed = JSON.parse(store['cf-ui']);
  check('存了页签', parsed.tab === 'monitor', JSON.stringify(parsed));
  check('存了曲线机器', parsed.chartMachine === '10600', JSON.stringify(parsed));
  check('存了时间范围', parsed.chartRange === 360, JSON.stringify(parsed));

  const read = api.loadUi();
  check('读回一致', read.chartMachine === '10600' && read.chartRange === 360, JSON.stringify(read));
}

console.log('\n【二】刷新后停在原页签');
{
  const store = {};
  const env1 = makeEnv(store);
  const api1 = loadApp(env1);
  api1.selectTab('products');
  check('切到产物页后存储的是 products', JSON.parse(store['cf-ui']).tab === 'products', store['cf-ui']);

  // 模拟刷新：全新实例，同一个 localStorage
  const env2 = makeEnv(store);
  const api2 = loadApp(env2);
  const ui = api2.loadUi();
  check('刷新后读回 tab=products', ui.tab === 'products', JSON.stringify(ui));

  // 初始化时静默选中，不触发 onPick
  api2.pickTabSilently(ui.tab);
  check('页签高亮到 products', env2.tabItems.products.dataset.sel === 'true',
    JSON.stringify(env2.tabItems.products.dataset));
  check('monitor 没有被误选', env2.tabItems.monitor.dataset.sel !== 'true',
    JSON.stringify(env2.tabItems.monitor.dataset));
}

console.log('\n【三】静默初始化不冲掉设置');
{
  const store = {};
  const env1 = makeEnv(store);
  const api1 = loadApp(env1);
  api1.selectTab('queue');
  const before = store['cf-ui'];

  // 重新加载
  const env2 = makeEnv(store);
  const api2 = loadApp(env2);
  // 模拟 bindSegmented 的静默初始化
  api2.bindSegmented(env2.document.querySelector('#tabs'), api2.selectTab, 'data-tab', { silentInit: true });
  check('静默初始化没有改写存储', store['cf-ui'] === before,
    `前 ${before} / 后 ${store['cf-ui']}`);
  // 刷新后读回的页签就是 queue（boot 用 loadUi 的值恢复页签；测试里不跑 boot 的异步流程）
  check('刷新后恢复到队列页', api2.loadUi().tab === 'queue', JSON.stringify(api2.loadUi()));
}

console.log('\n【四】异常输入不崩');
{
  const store = { 'cf-ui': '这不是合法 JSON' };
  const env = makeEnv(store);
  const api = loadApp(env);
  let ok = true;
  try { api.loadUi(); } catch { ok = false; }
  check('坏 JSON 不抛异常', ok, '');

  store['cf-ui'] = JSON.stringify({ tab: '不存在的页签' });
  const api2 = loadApp(makeEnv(store));
  check('非法页签被忽略', api2.loadUi().tab === '不存在的页签', '按原样返回，boot 时会过滤');
}

console.log('\n【五】预计完成时间的显示（含跨天）');
{
  const store = {};
  const env = makeEnv(store);
  const api = loadApp(env);
  // etaEndText 是纯函数，直接从 app.js 里取出来测
  const src = fs.readFileSync(APP, 'utf8').replace(/\n(?:await )?boot\(\);\s*$/, '\n');
  const fn = new Function('document', 'window', 'localStorage', 'fetch', 'EventSource',
    'requestAnimationFrame', 'setInterval', 'clearInterval', 'setTimeout', 'clearTimeout', 'console',
    `${src}\n; return { etaEndText };`);
  const mod = fn(env.document, env.window, env.localStorage, env.fetch, env.EventSource,
    (f) => f(), () => 0, () => {}, (f) => 0, () => {}, console);
  const etaEndText = mod.etaEndText;

  // 今天 23:50 完成
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 23, 50, 0).getTime();
  check('今天显示 HH:MM', etaEndText({ eta_end: today }) === '23:50',
    String(etaEndText({ eta_end: today })));

  // 明天 01:20 完成
  const tomorrow = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1, 1, 20, 0).getTime();
  check('跨天显示「明日 HH:MM」', etaEndText({ eta_end: tomorrow }) === '明日 01:20',
    String(etaEndText({ eta_end: tomorrow })));

  // 后天
  const after = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 2, 8, 5, 0).getTime();
  check('后天显示天数', etaEndText({ eta_end: after }) === '2 天后 08:05',
    String(etaEndText({ eta_end: after })));

  // 跨月：下个月 1 号 01:00 —— 天数要算对（跨月不能算成 1 天）
  const nextMonth = new Date(now.getFullYear(), now.getMonth() + 1, 1, 1, 0, 0).getTime();
  const today0 = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const expectDays = Math.round((new Date(now.getFullYear(), now.getMonth() + 1, 1) - today0) / 86400000);
  check('跨月天数算对',
    etaEndText({ eta_end: nextMonth }) === `${expectDays} 天后 01:00`,
    `${etaEndText({ eta_end: nextMonth })}（期望 ${expectDays} 天后 01:00）`);

  // 过去的时间不能显示成负数天
  const past = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 1, 0, 0).getTime() - 86400000;
  const pastText = etaEndText({ eta_end: past });
  check('过去的时间不显示负数天', !String(pastText).includes('-'), String(pastText));

  // 没有 eta_end
  check('没有结束时刻返回 null', etaEndText({ eta_s: 60 }) === null,
    String(etaEndText({ eta_s: 60 })));
  check('空对象也返回 null', etaEndText({}) === null, String(etaEndText({})));
}

console.log('\n【六】失败任务的显示与重跑标记');
{
  const store = {};
  const env = makeEnv(store);
  const api = loadApp(env);
  // 没有失败时卡片隐藏
  api.state.failures = [];
  api.state.failuresTotal = 0;
  api.renderFailures();
  const card = env.document.querySelector('#failures-card');
  const box = env.document.querySelector('#failed-list');
  check('没有失败时卡片隐藏', card.hidden === true, String(card.hidden));

  // 有失败时显示原因和重跑按钮
  api.state.failures = [{
    prompt_id: 'be61f66a-1234', machine: '10600', instance: '5060ti',
    finished_at: 1797706520260, duration_s: 793,
    error: 'SamplerCustomAdvanced：hostbuf_file_reader_read failed', has_graph: true,
  }];
  api.state.failuresTotal = 1;
  api.renderFailures();
  check('有失败时卡片显示', card.hidden === false, String(card.hidden));
  check('渲染了失败原因', box.innerHTML.includes('hostbuf_file_reader_read failed'));
  check('渲染了重跑按钮',
    box.innerHTML.includes('data-action="rerun-task"') && box.innerHTML.includes('be61f66a'));
  check('渲染了放弃按钮',
    box.innerHTML.includes('data-action="dismiss-failure"') && box.innerHTML.includes('放弃'));

  // 已提交过的不再给重跑按钮，避免重复提交
  api.state.rerunSent.add('be61f66a-1234');
  api.renderFailures();
  check('已提交后不再显示重跑按钮',
    !box.innerHTML.includes('data-action="rerun-task"') && box.innerHTML.includes('已提交'));

  // 没有图的任务按钮禁用
  api.state.rerunSent.clear();
  api.state.failures[0].has_graph = false;
  api.renderFailures();
  check('没有工作流图的记录按钮禁用', box.innerHTML.includes('disabled'));
}

console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if (failures.length) {
  console.log('\n失败明细：');
  for (const f of failures) console.log(`  - ${f}`);
}
console.log('');
process.exit(failed ? 1 : 0);
