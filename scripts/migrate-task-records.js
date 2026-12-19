/**
 * 把 worker 本地任务档案迁进 serv 的 MySQL（任务管理在 serv）。
 *
 * 架构调整（2026-12-20）：任务记录 / 产物 / 失败列表统一由 serv 的 MySQL 管理，
 * worker 以前落在本地 data/tasks/*.jsonl 的档案要灌进去。可重复执行（按 prompt_id upsert）。
 *
 * 用法：
 *   node scripts/migrate-task-records.js [serv] [worker]
 * 默认 serv=http://127.0.0.1:8787 worker=http://192.168.188.7:9760
 */
const SERV = (process.argv[2] || 'http://127.0.0.1:8787').replace(/\/$/, '');
const WORKER = (process.argv[3] || 'http://192.168.188.7:9760').replace(/\/$/, '');

async function main() {
  const health = await (await fetch(`${WORKER}/health`, { signal: AbortSignal.timeout(10000) })).json();
  const worker = health.name || '?';
  const full = await (await fetch(`${WORKER}/tasks?limit=1000`, { signal: AbortSignal.timeout(60000) })).json();
  const light = await (await fetch(`${WORKER}/tasks?limit=1000&light=1`, { signal: AbortSignal.timeout(30000) })).json();
  const dismissedIds = new Set((light.records || []).filter((r) => r.dismissed).map((r) => r.prompt_id));
  const records = full.records || [];
  console.log(`worker=${worker} 档案 ${records.length} 条，其中已放弃 ${dismissedIds.size} 条`);
  let ok = 0;
  let fail = 0;
  for (const rec of records) {
    try {
      const res = await fetch(`${SERV}/api/task-records`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ worker, record: rec, dismissed: dismissedIds.has(rec.prompt_id) }),
        signal: AbortSignal.timeout(30000),
      });
      if (res.ok) ok += 1;
      else { fail += 1; console.log('  FAIL', rec.prompt_id, res.status); }
    } catch (err) {
      fail += 1;
      console.log('  ERR', rec.prompt_id, String(err));
    }
  }
  console.log(`迁移完成：成功 ${ok}，失败 ${fail}`);
  process.exit(fail ? 1 : 0);
}
main().catch((err) => { console.error('迁移脚本出错:', err); process.exit(2); });
