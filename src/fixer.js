/**
 * ComfyUI 报错自动修复触发器（serv 侧）。
 *
 * 报错任务 → serv 记一条 comfy_error_incidents → HTTP 调 t430 上的 DSH 修复桥
 * （scripts/dsh-fix-bridge.py，127.0.0.1:8799）：桥在项目目录下运行
 * `dsh --profile headless ...`（headless profile 已带 goal 工具）用 goal 模式修复；
 * 修复完成后桥回调 POST /api/incidents/:id/fix-result，serv 把事件标成 fixed/failed。
 *
 * 桥地址在 config/dsh-fixer.json：{ "url": "http://127.0.0.1:8799/fix", "timeout_ms": 15000 }
 * 没有配置 url 时只记录事件、不触发（安全默认）。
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

/** 触发修复桥。返回是否成功把事件交给了桥。 */
export async function triggerFix(incident) {
  const c = cfg();
  const url = String(c.url || '').trim();
  if (!url) return false;
  try { await taskStore.setIncidentStatus(incident.id, 'fixing'); } catch { /* ignore */ }
  try {
    const resp = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        incident,
        callback: `/api/incidents/${incident.id}/fix-result`,
      }),
      signal: AbortSignal.timeout(Number(c.timeout_ms) || 15000),
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return true;
  } catch (err) {
    await taskStore.setIncidentStatus(incident.id, 'pending', {
      summary: `触发修复桥失败：${String(err?.message || err)}`,
    }).catch(() => {});
    return false;
  }
}
