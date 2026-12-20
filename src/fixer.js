/**
 * job-mcp 任务触发器（serv 侧）。
 *
 * serv 的 jobs 表是唯一事实源；提交 job 后按 config/dsh-fixer.json 的 url
 * （本机 dev 的 job-mcp，如 http://192.168.188.108:8799/fix 或 .../）调
 * POST <base>/job {job, callback}；job-mcp 用 DSH headless（goal 模式）执行，
 * 过程回调：POST /api/jobs/:id/status {status:'running'}，
 * 结束回调：POST /api/jobs/:id/result {ok, summary, session}。
 * 取消失败/取消请求：POST <base>/job/:id/cancel。
 */
import fs from 'node:fs';
import path from 'node:path';
import * as taskStore from './store.js';

let rootDir = process.cwd();

export function configureFixer(root) {
  rootDir = root;
}

function cfg() {
  try {
    return JSON.parse(fs.readFileSync(path.join(rootDir, 'config', 'dsh-fixer.json'), 'utf8'));
  } catch {
    return {};
  }
}

/** job-mcp 的 HTTP 基址（配置里的 url 去掉末尾 /fix、/）。 */
export function jobMcpBase() {
  const c = cfg();
  return String(c.url || '').trim().replace(/\/fix\/?$/, '').replace(/\/$/, '');
}

/** 把 job 交给 job-mcp。返回是否成功提交。 */
export async function triggerJob(job) {
  const base = jobMcpBase();
  if (!base) return false;
  try {
    const resp = await fetch(`${base}/job`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ job, callback: `/api/jobs/${job.id}/result` }),
      signal: AbortSignal.timeout(Number(cfg().timeout_ms) || 15000),
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return true;
  } catch (err) {
    await taskStore.updateJobStatus(job.id, 'pending', {
      error: `触发 job-mcp 失败：${String(err?.message || err)}`,
    }).catch(() => {});
    return false;
  }
}

/** 通知 job-mcp 取消/终止运行中的 job。 */
export async function cancelJobMcp(jobId) {
  const base = jobMcpBase();
  if (!base) return false;
  try {
    const resp = await fetch(`${base}/job/${Number(jobId)}/cancel`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
      signal: AbortSignal.timeout(8000),
    });
    return resp.ok;
  } catch {
    return false;
  }
}
