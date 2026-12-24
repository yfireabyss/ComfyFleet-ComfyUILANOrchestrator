// 发布版本号规约测试：`YYYY.MM.DD-N`（日期 + 当日编号，每天从 1 重新开始）
import { isDailyVersion, nextDailyVersion, parseVersion, ymdFromDate } from '../scripts/version-util.mjs';

let passed = 0;
let failed = 0;
const failures = [];
function check(name, ok, detail = '') {
  if (ok) { passed += 1; console.log('  ok  ', name); }
  else { failed += 1; failures.push(name); console.log('  FAIL', name, detail); }
}

console.log('\n【一】格式判定');
check('2026.12.24-1 合法', isDailyVersion('2026.12.24-1') === true);
check('2026.12.20-90 合法', isDailyVersion('2026.12.20-90') === true);
check('2.1.0 不合法', isDailyVersion('2.1.0') === false);
check('2026-12-24 不合法', isDailyVersion('2026-12-24') === false);
check('空值不合法', isDailyVersion('') === false);

console.log('\n【二】解析');
{
  const p = parseVersion('2026.12.24-7');
  check('date=2026.12.24', p && p.date === '2026.12.24', JSON.stringify(p));
  check('n=7', p && p.n === 7, JSON.stringify(p));
}

console.log('\n【三】当天取号（跨天重置、同天递增）');
check('当天没有 → -1', nextDailyVersion([], '2026.12.24') === '2026.12.24-1');
check('只有昨天的 90 → 仍是 -1', nextDailyVersion(['2026.12.23-90'], '2026.12.24') === '2026.12.24-1');
check('当天 1、3 → -4', nextDailyVersion(['2026.12.24-1', '2026.12.24-3'], '2026.12.24') === '2026.12.24-4');
check('混入旧日期取当天最大', nextDailyVersion(['2026.12.20-90', '2026.12.24-2'], '2026.12.24') === '2026.12.24-3');
check('非法版本号忽略', nextDailyVersion(['garbage', '2026.12.24-2'], '2026.12.24') === '2026.12.24-3');

console.log('\n【四】日期前缀');
check('2026-12-24 → 2026.12.24', ymdFromDate(new Date(2026, 11, 24)) === '2026.12.24',
  ymdFromDate(new Date(2026, 11, 24)));

console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if (failed) { console.log(failures.join('\n')); process.exit(1); }
