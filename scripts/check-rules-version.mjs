/**
 * 规约版本号自检：确认 rules/mcp-rules.md 的版本号 == 当日序号制算出的值。
 *
 * 版本号格式 `YYYY.MM.DD-N`，N = 当日第几次改动（每天从 1 开始）。
 * 用法：node scripts/check-rules-version.mjs
 * 退出码 0 = 正确；1 = 不对（该改还没改 / 手写错了）。
 */
import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';

const FILE = path.join(process.cwd(), 'rules', 'mcp-rules.md');
const text = fs.readFileSync(FILE, 'utf8');
const cur = (text.match(/^\s*version:\s*(\S+)\s*$/m) || [])[1] || '';

const NOW = new Date();
const pad = (n) => String(n).padStart(2, '0');
const Y = NOW.getFullYear(), M = pad(NOW.getMonth() + 1), D = pad(NOW.getDate());
const date = `${Y}.${M}.${D}`;
const dateDash = `${Y}-${M}-${D}`;

let todayCommits = 0;
try {
  const log = execFileSync('git', ['log', '--format=%ad', '--date=format:%Y-%m-%d', '--', 'rules/mcp-rules.md'], {
    cwd: process.cwd(), encoding: 'utf8', maxBuffer: 8 * 1024 * 1024,
  });
  todayCommits = log.split('\n').filter((x) => x.trim() === dateDash).length;
} catch { /* 无 git 历史时按 0 */ }

const m = cur.match(/^(\d{4})\.(\d{2})\.(\d{2})-(\d+)$/);
if (!m) {
  console.error(`✗ 版本号格式不对：当前 ${cur || '(空)'}，应为 YYYY.MM.DD-N（N=当日序号）`);
  process.exit(1);
}
const curDate = `${m[1]}.${m[2]}.${m[3]}`;
const curN = Number(m[4]);

if (curDate !== date) {
  // 今天还没改规约 → 当前版本是上一次改动留下的，不要求等于今天
  console.log(`✓ 今天（${date}）尚未改动规约；当前版本 ${cur}`);
  process.exit(0);
}
// 已提交 → 序号 = 今天已提交数；未提交（改动在工作区）→ 序号 = 今天已提交数 + 1
if (curN === todayCommits || curN === todayCommits + 1) {
  console.log(`✓ 版本号正确：${cur}（今日第 ${curN} 版${curN === todayCommits ? '，已提交' : '，待提交'}）`);
  process.exit(0);
}
console.error(`✗ 版本号不对：当前 ${cur}（今日第 ${curN} 版），今天已提交 ${todayCommits} 次规约改动，应为 ${date}-${todayCommits + 1}`);
console.error(`  修正：node scripts/bump-rules-version.mjs`);
process.exit(1);
