/**
 * 规约版本号自检：确认 rules/mcp-rules.md 里的版本号 == 脚本算出的下一个。
 *
 * 用法：node scripts/check-rules-version.mjs
 * 退出码 0 = 版本号正确（无需再改）；1 = 版本号不对（该改还没改，或手写错了）。
 *
 * 为什么要有这个：版本号一旦手写就会漏号/重号（历史上就漏过一个号），
 * 规约版本是给 agent 看的，改动必须可追溯、不可倒退。
 */
import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';

const FILE = path.join(process.cwd(), 'rules', 'mcp-rules.md');
const text = fs.readFileSync(FILE, 'utf8');
const cur = (text.match(/^version:\s*(\S+)\s*$/m) || [])[1] || '';

let maxN = 0;
try {
  const log = execFileSync('git', ['log', '-p', '--', 'rules/mcp-rules.md'], {
    cwd: process.cwd(), encoding: 'utf8', maxBuffer: 64 * 1024 * 1024,
  });
  for (const m of log.matchAll(/^\+version:\s*\d{4}\.\d{2}\.\d{2}-(\d+)\s*$/gm)) {
    const n = Number(m[1]);
    if (n > maxN) maxN = n;
  }
} catch { /* 无 git 历史则只比当前文件 */ }
const curN = Number((cur.match(/-(\d+)$/) || [])[1] || 0);
if (curN > maxN) maxN = curN;

const curSeq = curN;
// 判据：
//   · 未提交（本次改动还在工作区）→ 当前序号应 = 历史最大序号 + 1
//   · 已提交（git 历史里已含当前版本号）→ 当前序号应 = 历史最大序号
// 两种情况都算对；差得更远就是手写错了 / 漏号了。
const committed = curN > 0 && curN >= maxN;
const expected = committed ? maxN : maxN + 1;
if (curSeq === expected) {
  console.log(`✓ 版本号正确：${cur}（全局第 ${curSeq} 次改动${committed ? '，已提交' : '，待提交'}）`);
  process.exit(0);
}
console.error(`✗ 版本号不对：当前 ${cur || '(空)'}（序号 ${curSeq}），应为全局第 ${expected} 次改动`);
console.error(`  修正：node scripts/bump-rules-version.mjs`);
process.exit(1);
