/**
 * serv 版本号自增（日期 + 当日编号：`YYYY.MM.DD-N`）。
 *
 * 用法：node scripts/bump-serv-version.mjs [--check]
 *   --check  只打印下一个版本号，不写文件
 *
 * 读 package.json 当前 version：
 *   · 日期是今天 → 当日序号 + 1
 *   · 否则     → 今天-1
 * 同时改 package-lock.json 的两处版本号（顶层 + packages[""]）。
 * 部署 serv 前跑一次，并把 package.json 一起同步到 t430（否则线上 /api/state.version 还是旧号）。
 */
import fs from 'node:fs';
import path from 'node:path';
import { nextDailyVersion, ymdFromDate } from './version-util.mjs';

const root = process.cwd();
const pkgPath = path.join(root, 'package.json');
const pkgRaw = fs.readFileSync(pkgPath, 'utf8');
const pkg = JSON.parse(pkgRaw);
const next = nextDailyVersion([pkg.version], ymdFromDate());
if (process.argv.includes('--check')) {
  console.log(next);
  process.exit(0);
}
pkg.version = next;
fs.writeFileSync(pkgPath, JSON.stringify(pkg, null, 2) + (pkgRaw.endsWith('\n') ? '\n' : ''));

const lockPath = path.join(root, 'package-lock.json');
if (fs.existsSync(lockPath)) {
  const lockRaw = fs.readFileSync(lockPath, 'utf8');
  const lock = JSON.parse(lockRaw);
  lock.version = next;
  if (lock.packages && lock.packages['']) lock.packages[''].version = next;
  fs.writeFileSync(lockPath, JSON.stringify(lock, null, 2) + (lockRaw.endsWith('\n') ? '\n' : ''));
}
console.log(`serv 版本 → ${next}`);
