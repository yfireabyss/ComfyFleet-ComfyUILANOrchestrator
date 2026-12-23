/**
 * 规约版本号自动递增（避免手数漏号）。
 *
 * 版本号格式：YYYY.MM.DD-N —— N 是**全局递增序号**（跨天连续，不重置），
 * 与 MCP/worker 发布版本号（如 2026.12.20-74）同一套规则，可直接比较大小。
 *
 * 用法：node scripts/bump-rules-version.mjs [--check]
 *   --check  只报告下一个版本号，不写文件（提交前自检用）
 */
import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';

const FILE = path.join(process.cwd(), 'rules', 'mcp-rules.md');
const NOW = new Date();
const pad = (n) => String(n).padStart(2, '0');
// 日期用**运行机器的本地时区**（dev 是 Asia/Shanghai）。
// 早先硬编码 +8 小时偏移，在 UTC+8 机器上会把 00:00~08:00 的日期算成第二天。
const date = `${NOW.getFullYear()}.${pad(NOW.getMonth() + 1)}.${pad(NOW.getDate())}`;

// 扫全部历史版本号，取全局最大序号
let maxN = 0;
try {
  const log = execFileSync('git', ['log', '-p', '--', 'rules/mcp-rules.md'], {
    cwd: process.cwd(), encoding: 'utf8', maxBuffer: 64 * 1024 * 1024,
  });
  for (const m of log.matchAll(/^\+version:\s*(\d{4})\.(\d{2})\.(\d{2})-(\d+)\s*$/gm)) {
    const n = Number(m[4]);
    if (n > maxN) maxN = n;
  }
} catch { /* 没有 git 历史时从当前文件取 */ }

const cur = fs.readFileSync(FILE, 'utf8').match(/^version:\s*(\S+)\s*$/m);
const curN = cur ? Number((cur[1].match(/-(\d+)$/) || [])[1] || 0) : 0;
if (curN > maxN) maxN = curN;

const next = `${date}-${maxN + 1}`;
if (process.argv.includes('--check')) {
  console.log(next);
  process.exit(0);
}

const tz = -NOW.getTimezoneOffset();
const tzSign = tz >= 0 ? '+' : '-';
const tzStr = `${tzSign}${pad(Math.floor(Math.abs(tz) / 60))}:${pad(Math.abs(tz) % 60)}`;
const stamp = `${NOW.getFullYear()}-${pad(NOW.getMonth() + 1)}-${pad(NOW.getDate())}T${pad(NOW.getHours())}:${pad(NOW.getMinutes())}:${pad(NOW.getSeconds())}${tzStr}`;
let text = fs.readFileSync(FILE, 'utf8');
text = text.replace(/^version:\s*\S+\s*$/m, `version: ${next}`);
text = text.replace(/^updated_at:\s*\S+\s*$/m, `updated_at: ${stamp}`);
fs.writeFileSync(FILE, text);
console.log(`规约版本 → ${next}`);
