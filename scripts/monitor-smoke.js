/**
 * 第一阶段监控功能的验收测试。
 *
 * 打的是真实运行的服务（默认 http://127.0.0.1:8787），不是 mock。
 * 用法：
 *   node scripts/monitor-smoke.js [服务地址]
 *
 * 测什么：
 *   1. 全部 REST 接口的可用性与状态码
 *   2. 返回数据的结构与取值是否合理（不是空、不是 NaN）
 *   3. 错误处理（不存在的机器要 404，坏的参数要 400）
 *   4. 前端页面与静态资源
 */

const BASE = (process.argv[2] || 'http://127.0.0.1:8787').replace(/\/$/, '');

let passed = 0;
let failed = 0;
const failures = [];

function check(name, ok, detail = '') {
  if (ok) {
    passed += 1;
    console.log(`  ok   ${name}`);
  } else {
    failed += 1;
    failures.push(`${name} ${detail}`);
    console.log(`  FAIL ${name} ${detail}`);
  }
}

async function get(path) {
  const resp = await fetch(BASE + path);
  let body = null;
  try { body = await resp.json(); } catch { body = null; }
  return { status: resp.status, body };
}

function isNum(v) {
  return typeof v === 'number' && Number.isFinite(v);
}

async function run() {
  console.log(`\n═══ 第一阶段监控验收（${BASE}）═══\n`);

  // ── 一、服务自身 ──
  console.log('【一】服务健康');
  {
    const r = await get('/api/health');
    check('GET /api/health 返回 200', r.status === 200, `status=${r.status}`);
    check('健康接口含 ok 字段', r.body?.ok === true, JSON.stringify(r.body));
    check('健康接口报告 worker 数量', isNum(r.body?.workers), JSON.stringify(r.body));
  }

  // ── 二、REST 资源层级 ──
  console.log('\n【二】REST 资源层级');
  const list = await get('/api/machines');
  check('GET /api/machines 返回 200', list.status === 200, `status=${list.status}`);
  check('列表含 machines 数组', Array.isArray(list.body?.machines), JSON.stringify(list.body).slice(0, 120));
  check('列表含 count', isNum(list.body?.count), JSON.stringify(list.body).slice(0, 120));

  const workers = await get('/api/workers');
  check('GET /api/workers 返回 200', workers.status === 200, `status=${workers.status}`);
  check('worker 清单非空', (workers.body?.workers || []).length > 0, JSON.stringify(workers.body));

  const machines = list.body?.machines || [];
  if (!machines.length) {
    console.log('\n⚠ 没有任何 worker 在线，后续接口测试跳过');
    report();
    return;
  }
  const name = machines[0].name;
  const enc = encodeURIComponent(name);

  // ── 三、单台机器的各个子资源 ──
  console.log(`\n【三】单台机器的子资源（${name}）`);
  const detail = await get(`/api/machines/${enc}`);
  check('GET /api/machines/:name 返回 200', detail.status === 200, `status=${detail.status}`);
  check('详情含主机信息', !!detail.body?.host, JSON.stringify(detail.body).slice(0, 120));
  check('详情含 GPU 列表', Array.isArray(detail.body?.gpus), JSON.stringify(detail.body).slice(0, 120));
  check('详情含 ComfyUI 列表', Array.isArray(detail.body?.comfy), JSON.stringify(detail.body).slice(0, 120));

  const metrics = await get(`/api/machines/${enc}/metrics`);
  check('GET .../metrics 返回 200', metrics.status === 200, `status=${metrics.status}`);
  {
    const cpu = metrics.body?.host?.cpu || {};
    check('CPU 有核心数', isNum(cpu.core_count) && cpu.core_count > 0, JSON.stringify(cpu));
    check('CPU 逐核数据条数与核心数一致', (cpu.cores || []).length === cpu.core_count,
      `cores=${(cpu.cores || []).length} count=${cpu.core_count}`);
    check('CPU 逐核取值在 0-100', (cpu.cores || []).every((c) => c >= 0 && c <= 100), JSON.stringify(cpu.cores));
    check('CPU 总占用是有效数字', isNum(cpu.total), String(cpu.total));
    const mem = metrics.body?.host?.memory || {};
    check('内存总量大于 0', isNum(mem.total_gb) && mem.total_gb > 0, JSON.stringify(mem));
    check('内存占用率在 0-100', isNum(mem.percent) && mem.percent >= 0 && mem.percent <= 100, String(mem.percent));
    check('主机温度是有效数字或为 null',
      metrics.body?.host?.temps?.max_c === null || isNum(metrics.body?.host?.temps?.max_c),
      JSON.stringify(metrics.body?.host?.temps));
  }
  {
    const gpus = metrics.body?.gpus || [];
    check('至少有一张 GPU', gpus.length > 0, `gpus=${gpus.length}`);
    for (const g of gpus) {
      check(`GPU${g.index} 有温度`, isNum(g.temp_c), JSON.stringify(g));
      check(`GPU${g.index} 有利用率`, isNum(g.util_pct), JSON.stringify(g));
      check(`GPU${g.index} 显存总量大于 0`, isNum(g.mem_total_mb) && g.mem_total_mb > 0, JSON.stringify(g));
      check(`GPU${g.index} 显存用量不超过总量`, g.mem_used_mb <= g.mem_total_mb, JSON.stringify(g));
    }
  }

  const tasks = await get(`/api/machines/${enc}/tasks`);
  check('GET .../tasks 返回 200', tasks.status === 200, `status=${tasks.status}`);
  check('任务接口含 instances', Array.isArray(tasks.body?.instances), JSON.stringify(tasks.body).slice(0, 120));
  for (const inst of tasks.body?.instances || []) {
    check(`${inst.name} 有版本号`, typeof inst.version === 'string' && inst.version.length > 0, JSON.stringify(inst));
    check(`${inst.name} 的 eta 字段存在`, inst.eta === null || typeof inst.eta === 'object', JSON.stringify(inst.eta));
  }

  const queue = await get(`/api/machines/${enc}/queue`);
  check('GET .../queue 返回 200', queue.status === 200, `status=${queue.status}`);
  check('队列接口含 instances', Array.isArray(queue.body?.instances), JSON.stringify(queue.body).slice(0, 120));

  const services = await get(`/api/machines/${enc}/services`);
  check('GET .../services 返回 200', services.status === 200, `status=${services.status}`);
  check('服务接口含 speech 字段', 'speech' in (services.body || {}), JSON.stringify(services.body).slice(0, 120));

  // ── 四、历史曲线 ──
  console.log('\n【四】历史曲线');
  const history = await get(`/api/machines/${enc}/history?minutes=10`);
  check('GET .../history 返回 200', history.status === 200, `status=${history.status}`);
  check('曲线点是非空数组', Array.isArray(history.body?.points), JSON.stringify(history.body).slice(0, 120));
  {
    const pts = history.body?.points || [];
    check('曲线有数据点', pts.length > 0, `points=${pts.length}`);
    if (pts.length) {
      const last = pts[pts.length - 1];
      check('曲线点含时间戳', isNum(last.t), JSON.stringify(last));
      check('曲线点含 CPU 值', isNum(last.cpu), JSON.stringify(last));
      check('时间戳递增', pts.every((p, i) => i === 0 || p.t >= pts[i - 1].t), '时间戳乱序');
    }
  }
  const filtered = await get(`/api/machines/${enc}/history?minutes=10&metric=cpu,temp`);
  check('按 metric 过滤曲线返回 200', filtered.status === 200, `status=${filtered.status}`);
  {
    const pts = filtered.body?.points || [];
    check('过滤后只保留指定字段',
      pts.every((p) => Object.keys(p).every((k) => ['t', 'cpu', 'temp'].includes(k))),
      JSON.stringify(pts[0] || {}));
  }

  // ── 四·二、产物与失败列表 ──
  console.log('\n【四·二】产物与失败列表');
  {
    const outputs = await get('/api/outputs?limit=5&offset=0');
    check('GET /api/outputs 返回 200', outputs.status === 200, `status=${outputs.status}`);
    check('产物列表含 total', isNum(outputs.body?.total), JSON.stringify(outputs.body).slice(0, 120));
    check('产物条目带 machine 与文件名',
      (outputs.body?.items || []).every((it) => it.machine && typeof it.filename === 'string'),
      JSON.stringify((outputs.body?.items || [])[0] || {}));

    const failures = await get('/api/failures?limit=5');
    check('GET /api/failures 返回 200', failures.status === 200, `status=${failures.status}`);
    check('失败列表含 total 与 items',
      isNum(failures.body?.total) && Array.isArray(failures.body?.items),
      JSON.stringify(failures.body).slice(0, 120));
    const fitems = failures.body?.items || [];
    check('失败条目带 prompt_id 与错误说明',
      fitems.every((it) => it.prompt_id && it.machine && typeof it.error === 'string'),
      JSON.stringify(fitems[0] || {}));
    check('失败条目带 has_graph 标记（重跑需要）',
      fitems.every((it) => typeof it.has_graph === 'boolean'), JSON.stringify(fitems[0] || {}));
  }

  // ── 五、错误处理 ──
  console.log('\n【五】错误处理');
  {
    const missing = await get('/api/machines/does-not-exist');
    check('不存在的机器返回 404', missing.status === 404, `status=${missing.status}`);
    check('404 带错误说明', typeof missing.body?.error === 'string', JSON.stringify(missing.body));
    const bad = await get(`/api/machines/${enc}/history?minutes=99999`);
    check('超范围 minutes 被夹到上限', bad.status === 200 && bad.body?.minutes <= 7 * 24 * 60,
      `minutes=${bad.body?.minutes}`);
  }

  // ── 六、页面与静态资源 ──
  console.log('\n【六】页面与静态资源');
  {
    const page = await fetch(BASE + '/');
    const html = await page.text();
    check('首页返回 200', page.status === 200, `status=${page.status}`);
    check('页面是中文的', html.includes('监控台'), '标题不是「监控台」');
    check('页面有监控页签', html.includes('data-tab="monitor"'), '缺少 monitor 页签');
    check('页面有任务页签', html.includes('data-tab="tasks"'), '缺少 tasks 页签');
    check('页面有曲线页签', html.includes('data-tab="charts"'), '缺少 charts 页签');
    check('页面没有底部固定栏', !html.includes('fixed inset-x-0 bottom-0'), '底部固定栏还在');
    check('页面有最近失败卡片', html.includes('id="failures-card"'), '缺少 failures-card');

    for (const asset of ['/app.js', '/styles.css', '/vendor/tailwind.js']) {
      const r = await fetch(BASE + asset);
      check(`静态资源 ${asset} 可访问`, r.status === 200, `status=${r.status}`);
    }
    const appJs = await (await fetch(BASE + '/app.js')).text();
    check('前端不含 SSE 推送（已是 API 模式）', !appJs.includes('EventSource'), '还在用 EventSource');
    check('前端调用的是 /api/machines', appJs.includes('/api/machines'), '没调用 /api/machines');
  }

  report();
}

function report() {
  console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
  if (failures.length) {
    console.log('\n失败明细：');
    for (const f of failures) console.log(`  - ${f}`);
  }
  console.log('');
  process.exit(failed ? 1 : 0);
}

run().catch((err) => {
  console.error('\n测试脚本本身出错：', err.message);
  process.exit(2);
});
