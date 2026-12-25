// createQueueTask 的 INSERT 列数/VALUES 项/参数数必须严格一致
import fs from 'node:fs';
let passed = 0, failed = 0; const failures = [];
function check(name, ok, detail='') {
  if (ok) { passed++; console.log('  ok  ', name); }
  else { failed++; failures.push(name); console.log('  FAIL', name, detail); }
}
const s = fs.readFileSync(new URL('../src/store.js', import.meta.url), 'utf8');
const i = s.indexOf('INSERT INTO queue_tasks (prompt_json');
const j = s.indexOf('return { id:', i);
const seg = s.slice(i, j);
const cols = seg.slice(seg.indexOf('(')+1, seg.indexOf(')')).split(',').map(x=>x.trim()).filter(Boolean);
const v = seg.slice(seg.indexOf('VALUES (')+8, seg.indexOf(')`', seg.indexOf('VALUES (')));
const valuesCount = v.split(',').length;
const arr = seg.slice(seg.indexOf('[JSON.stringify(promptObj)')+1, seg.indexOf(']);'));
let depth=0, instr=false, esc=false, parts=[], cur='';
for (const ch of arr) {
  if (esc) { esc=false; cur+=ch; continue; }
  if (ch==='\\') { esc=true; cur+=ch; continue; }
  if (ch==="'") { instr=!instr; cur+=ch; continue; }
  if (!instr) {
    if (ch==='(' || ch==='[') depth++;
    if (ch===')' || ch===']') depth--;
    if (ch===',' && depth===0) { parts.push(cur.trim()); cur=''; continue; }
  }
  cur+=ch;
}
if (cur.trim()) parts.push(cur.trim());
console.log(`  列数=${cols.length}  VALUES项=${valuesCount}  参数数=${parts.length}`);
check('列数 = VALUES 项数', cols.length === valuesCount, `${cols.length} vs ${valuesCount}`);
check('VALUES 的 ? 数 = 参数数', (valuesCount - 2) === parts.length, `${valuesCount - 2} vs ${parts.length}`);
check('VALUES 项为 21', valuesCount === 21, String(valuesCount));
check('21 列 = 19 个 ? + 2 固定值', valuesCount - 2 === 19 && parts.length === 19, '');
console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if (failed) { console.log(failures.join('\n')); process.exit(1); }
