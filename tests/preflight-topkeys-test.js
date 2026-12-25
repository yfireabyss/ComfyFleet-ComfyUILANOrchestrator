// 预检回归：顶层非节点键 + 小视频不被改派清空校验实例
// 背景（2026-12-25 #577/#578）：SaveVideo 的 video/format/format.codec 被误写到顶层，
// ComfyUI /prompt 直接 500；而小视频 correctTargetInstanceForPrompt 把 target 改成留空
// → /api/validate-prompt 把校验实例也清空 → 预检 skipped=true 全部漏过。
import fs from 'node:fs';
import assert from 'node:assert/strict';

let passed = 0, failed = 0; const failures = [];
function check(name, ok, detail = '') {
  if (ok) { passed++; console.log('  ok  ', name); }
  else { failed++; failures.push(name); console.log('  FAIL', name, detail); }
}

const store = fs.readFileSync(new URL('../src/store.js', import.meta.url), 'utf8');
const server = fs.readFileSync(new URL('../src/server.js', import.meta.url), 'utf8');
const mcp = fs.readFileSync(new URL('../mcp/task_core.py', import.meta.url), 'utf8');
const t577 = JSON.parse(fs.readFileSync(new URL('../.tmp/2026-12-25/r9/t577.json', import.meta.url), 'utf8'));

console.log('\n【一】顶层非节点键必须拦下');
check('validatePromptAgainstObjectInfo 收集 badTopKeys', store.includes('badTopKeys'), '');
check('返回 bad_top_keys', store.includes('bad_top_keys: badTopKeys'), '');
check('ok 包含 badTopKeys.length === 0', store.includes('badTopKeys.length === 0'), '');
check('577 工作流确实有顶层坏键', !!(t577.prompt.format || t577.prompt.video || t577.prompt['format.codec']), '');
check('577 的 SaveVideo 缺必需 video 输入', !('video' in (t577.prompt['92']?.inputs || {})), '');

console.log('\n【二】校验实例不能被自动改派清空');
check('validate-prompt 用 checkInst 独立定死', server.includes('const checkInst = inst;'), '');
check('validatePromptAgainstObjectInfo 用 checkInst', server.includes('validatePromptAgainstObjectInfo(b.prompt, checkInst)'), '');
check('提交入口 bad_top_keys 透传', server.includes('bad_top_keys: vr.bad_top_keys'), '');
check('MCP 错误文本含 bad_top_keys', mcp.includes('bad_top_keys'), '');

console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if (failed) { console.log(failures.join('\n')); process.exit(1); }
