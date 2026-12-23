/**
 * 规约版本号自动递增（当日序号制）。
 *
 * 版本号格式：`YYYY.MM.DD-N`
 *   · `YYYY.MM.DD` = 该次改动的日期（本机时区，北京时间）
 *   · `N` = **当日第几次规约改动**，每天从 1 重新开始（当日单调递增、跨天重置）
 *     例：`2026.12.24-1` = 12-24 当天的第 1 版
 *   · N 由「当天改过 rules/mcp-rules.md 的提交数 + 1」算出（当前这次还没提交）
 *   · 历史上有过「全局序号」口径（-18…-28 跨天不重置），**从 2026-12-24 起改为当日序号**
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
const Y = NOW.getFullYear(), M = pad(NOW.getMonth() + 1), D = pad(NOW.getDate());
const date = `${Y}.${M}.${D}`;        // 版本号里的日期
const dateDash = `${Y}-${M}-${D}`;    // git log --date 用的日期

/** 今天已经对 rules 做过几次提交（= 今天已经发到第几版） */
function todayRulesCommits() {
  try {
    const log = execFileSync('git', ['log', '--format=%ad', '--date=format:%Y-%m-%d', '--', 'rules/mcp-rules.md'], {
      cwd: process.cwd(), encoding: 'utf8', maxBuffer: 8 * 1024 * 1024,
    });
    return log.split('\n').filter((x) => x.trim() === dateDash).length;
  } catch { return 0; }
}

const next = `${date}-${todayRulesCommits() + 1}`;
if (process.argv.includes('--check')) {
  console.log(next);
  process.exit(0);
}

const tz = -NOW.getTimezoneOffset();
const tzSign = tz >= 0 ? '+' : '-';
const tzStr = `${tzSign}${pad(Math.floor(Math.abs(tz) / 60))}:${pad(Math.abs(tz) % 60)}`;
const stamp = `${Y}-${M}-${D}T${pad(NOW.getHours())}:${pad(NOW.getMinutes())}:${pad(NOW.getSeconds())}${tzStr}`;
let text = fs.readFileSync(FILE, 'utf8');
text = text.replace(/^\s*version:.*$/m, `version: ${next}`);
text = text.replace(/^\s*updated_at:.*$/m, `updated_at: ${stamp}`);
fs.writeFileSync(FILE, text);
console.log(`规约版本 → ${next}（今日第 ${todayRulesCommits()} + 1 版）`);
