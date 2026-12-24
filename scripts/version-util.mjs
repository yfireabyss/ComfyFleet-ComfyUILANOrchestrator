/**
 * 发布版本号规约工具（2026-12-24 定）：`YYYY.MM.DD-N`
 *   · `YYYY.MM.DD` = 发布当天（本机时区）
 *   · `N` = 当天第几个版本（每个发布物各自独立计数，每天从 1 重新开始）
 * 适用于 serv（package.json）/ job-mcp 发布包 / worker 发布包；
 * 与 `rules/mcp-rules.md` 的规约版本号（`scripts/bump-rules-version.mjs`）互不相干。
 */

/** 当天日期前缀 `YYYY.MM.DD`（本机时区）。 */
export function ymdFromDate(d = new Date()) {
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}.${pad(d.getMonth() + 1)}.${pad(d.getDate())}`;
}

const VERSION_RE = /^(\d{4})\.(\d{2})\.(\d{2})-(\d+)$/;

/** 解析 `YYYY.MM.DD-N`；不符合返回 null。 */
export function parseVersion(v) {
  const m = VERSION_RE.exec(String(v || '').trim());
  if (!m) return null;
  return { date: `${m[1]}.${m[2]}.${m[3]}`, n: Number(m[4]) };
}

/** 是否符合 `YYYY.MM.DD-N` 格式。 */
export function isDailyVersion(v) {
  return parseVersion(v) !== null;
}

/**
 * 给定已有版本号列表，算今天的下一个版本号：
 * 当天最大序号 + 1；今天还没有 → 1。其他日期的旧号不算数。
 */
export function nextDailyVersion(existing = [], date = ymdFromDate()) {
  let max = 0;
  for (const v of existing) {
    const p = parseVersion(v);
    if (p && p.date === date && p.n > max) max = p.n;
  }
  return `${date}-${max + 1}`;
}
