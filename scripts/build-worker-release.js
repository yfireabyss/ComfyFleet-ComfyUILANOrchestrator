/**
 * 构建 worker 发布包 + 签名清单（在 serv 所在主机/容器里跑）。
 *
 * 版本号规约：`YYYY.MM.DD-N`（发布当天 + 当天第几个版本，N 每天从 1 开始）。
 *   node scripts/build-worker-release.js [version] [notes]
 *   不传 version 时自动取今天下一个号（推荐）；传了必须是今天的日期+原有编号。
 * 例：node scripts/build-worker-release.js "修了 XX"          → 自动取号
 *     node scripts/build-worker-release.js 2026.12.24-2 "说明" → 显式指定（必须是今天的号）
 *
 * 产物（/<repo>/worker-releases/）：
 *   worker-<version>.tar.gz   worker/*.py（不含 launcher.py；version.py 改成该版本）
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
import { isDailyVersion, nextDailyVersion, parseVersion, ymdFromDate } from './version-util.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const relDir = path.join(ROOT, 'worker-releases');
const workerDir = path.join(ROOT, 'worker');
fs.mkdirSync(relDir, { recursive: true });

// 版本号：不传就自动取今天下一个号；传了必须符合日期+当日编号规约
const rest = process.argv.slice(2);
let version = '';
if (rest[0] && isDailyVersion(rest[0])) version = rest.shift();
const notes = rest.join(' ');
if (version) {
  const p = parseVersion(version);
  if (p.date !== ymdFromDate()) {
    console.error(`版本号必须是今天的日期+当日编号（${ymdFromDate()}-N），收到 ${version}`);
    process.exit(2);
  }
  if (fs.existsSync(path.join(relDir, `worker-${version}.tar.gz`))) {
    console.error(`worker-${version}.tar.gz 已存在；去掉 version 参数会自动取下一个号`);
    process.exit(2);
  }
} else {
  const existing = fs.readdirSync(relDir)
    .map((n) => /^worker-(\d{4}\.\d{2}\.\d{2}-\d+)\.tar\.gz$/.exec(n))
    .filter(Boolean).map((m) => m[1]);
  try {
    const mf = JSON.parse(fs.readFileSync(path.join(relDir, 'manifest.json'), 'utf8'));
    if (mf?.version) existing.push(String(mf.version));
  } catch { /* 没有旧清单也没关系 */ }
  version = nextDailyVersion(existing, ymdFromDate());
}
console.log(`本次发布版本：${version}`);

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
const tarName = `worker-${version}.tar.gz`;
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
