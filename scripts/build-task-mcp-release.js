/**
 * 构建 task-mcp（生成任务提交 MCP）发布包 + 签名清单（在 serv 所在主机/容器里跑）。
 *
 *   node scripts/build-worker-release.js <version> [notes]
 * 例：node scripts/build-worker-release.js 2026.12.20-4 "修了 XX"
 *
 * 产物（/<repo>/worker-releases/）：
 *   task-mcp-<version>.tar.gz   worker/*.py（不含 launcher.py；version.py 改成该版本）
 *   manifest.json            {version, file, sha256, released_at, expires, notes}
 *   manifest.sig             Ed25519 签名（base64，对 manifest.json 原文）
 * 密钥：config/worker-signing-key.json（不存在则生成；公钥要钉进 worker/launcher_pubkey.pem）
 */
import crypto from 'node:crypto';
import fs from 'node:fs';
import { execFileSync } from 'node:child_process';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const version = process.argv[2];
if (!version) {
  console.error('用法: node scripts/build-worker-release.js <version> [notes]');
  process.exit(2);
}
const notes = process.argv[3] || '';
const relDir = path.join(ROOT, 'task-mcp-releases');
const workerDir = path.join(ROOT, 'task-mcp');
fs.mkdirSync(relDir, { recursive: true });

// 1) 暂存目录：worker/*.py（不含 launcher.py），version.py 改写
const stage = fs.mkdtempSync(path.join(os.tmpdir(), 'worker-rel-'));
for (const name of fs.readdirSync(workerDir)) {
  if (!name.endsWith('.py') || name === 'launcher.py') continue;
  let data = fs.readFileSync(path.join(workerDir, name), 'utf8');
  if (name === 'version.py') {
    data = data.replace(/VERSION\s*=\s*"[^"]*"/, `VERSION = "${version}"`);
  }
  fs.writeFileSync(path.join(stage, name), data);
}
const tarName = `task-mcp-${version}.tar.gz`;
const tarPath = path.join(relDir, tarName);
execFileSync('tar', ['czf', tarPath, '-C', stage, ...fs.readdirSync(stage)], { stdio: 'inherit' });
fs.rmSync(stage, { recursive: true, force: true });

// 2) manifest + 签名
const sha256 = crypto.createHash('sha256').update(fs.readFileSync(tarPath)).digest('hex');
const manifest = {
  version,
  file: tarName,
  sha256,
  released_at: Date.now(),
  expires: Math.floor(Date.now() / 1000) + 180 * 24 * 3600,
  notes,
};
const manifestBytes = Buffer.from(JSON.stringify(manifest, null, 2) + '\n', 'utf8');

const keyFile = path.join(ROOT, 'config', 'worker-signing-key.json');
let key;
try { key = JSON.parse(fs.readFileSync(keyFile, 'utf8')); } catch { key = null; }
if (!key?.private_key_pem) {
  const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519');
  key = {
    private_key_pem: privateKey.export({ type: 'pkcs8', format: 'pem' }),
    public_key_pem: publicKey.export({ type: 'spki', format: 'pem' }),
  };
  fs.mkdirSync(path.dirname(keyFile), { recursive: true });
  fs.writeFileSync(keyFile, JSON.stringify(key, null, 2));
}
const privateKey = crypto.createPrivateKey(key.private_key_pem);
const sig = crypto.sign(null, manifestBytes, privateKey).toString('base64');

fs.writeFileSync(path.join(relDir, 'manifest.json'), manifestBytes);
fs.writeFileSync(path.join(relDir, 'manifest.sig'), sig + '\n');
console.log('发布包:', tarPath);
console.log('manifest:', JSON.stringify(manifest));
console.log('公钥（worker/launcher_pubkey.pem 内容）:\n' + key.public_key_pem);
