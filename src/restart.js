/**
 * 远程重启 ComfyUI 并跟踪启动进度。
 *
 * ComfyUI 自身没有「重启」接口（只有 /free 卸载模型），所以重启只能靠外部命令：
 * 容器场景是 docker restart，Windows 场景是调用 .bat。配置里给每台机器写一条
 * restart 命令，这里负责执行它、轮询 /system_stats 判断是否已起来、并把过程
 * 通过回调实时抛出去，让界面能看到「正在重启 → 已启动」的进度。
 */

import { exec } from 'node:child_process';
import http from 'node:http';

/** 启动等待的上限：CPU 机器加载大模型可能很慢，给足时间。 */
const DEFAULT_TIMEOUT_MS = 300000;
/** 两次探活之间的间隔。 */
const DEFAULT_POLL_MS = 2000;

/**
 * 通过 Docker 的 unix socket 调用 REST API 重启容器。
 *
 * ComfyFleet 跑在容器里时没有 docker CLI，但通常挂了 /var/run/docker.sock。
 * 直接走 socket 比在镜像里装一个 docker 客户端轻得多。
 *
 * @param {string} container 容器名
 * @param {string} [sockPath] socket 路径
 * @returns {Promise<{code:number, stdout:string, stderr:string}>}
 */
export function dockerRestart(container, sockPath = '/var/run/docker.sock') {
  return new Promise((resolve) => {
    const req = http.request(
      { socketPath: sockPath, path: `/containers/${encodeURIComponent(container)}/restart`, method: 'POST' },
      (res) => {
        let body = '';
        res.on('data', (c) => { body += c; });
        res.on('end', () => {
          // 204 表示重启已受理
          resolve({ code: res.statusCode >= 200 && res.statusCode < 300 ? 0 : 1, stdout: body, stderr: res.statusCode >= 300 ? `HTTP ${res.statusCode} ${body}` : '' });
        });
      },
    );
    req.on('error', (err) => resolve({ code: 1, stdout: '', stderr: `docker socket 调用失败：${err.message}` }));
    req.setTimeout(120000, () => {
      req.destroy();
      resolve({ code: 1, stdout: '', stderr: 'docker socket 调用超时' });
    });
    req.end();
  });
}

/**
 * 执行一条 shell 命令，返回 { code, stdout, stderr }。
 * 不抛异常：调用方根据 code 判断成败，避免重启失败把整个请求打断。
 */
export function runCommand(command, { timeout = 120000 } = {}) {
  return new Promise((resolve) => {
    exec(command, { timeout, maxBuffer: 4 * 1024 * 1024 }, (err, stdout, stderr) => {
      resolve({
        code: err ? (typeof err.code === 'number' ? err.code : 1) : 0,
        stdout: String(stdout || '').trim(),
        stderr: String(stderr || err?.message || '').trim(),
      });
    });
  });
}

/** 探一次 /system_stats，通了就说明 ComfyUI 已经能接活了。 */
async function probe(url, timeout = 5000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    const res = await fetch(`${url}/system_stats`, { signal: controller.signal });
    if (!res.ok) return { up: false, reason: `HTTP ${res.status}` };
    const body = await res.json();
    return { up: true, stats: body };
  } catch (err) {
    return { up: false, reason: err.name === 'AbortError' ? '超时' : err.message };
  } finally {
    clearTimeout(timer);
  }
}

/**
 * 重启一台机器上的 ComfyUI。
 *
 * @param {object} options
 * @param {string} options.name      机器名，仅用于日志
 * @param {string} options.url       ComfyUI 根地址，例如 http://127.0.0.1:8188
 * @param {string} options.command   重启命令；为空则拒绝执行
 * @param {(msg: string) => void} [options.log]  过程日志回调
 * @param {(state: object) => void} [options.onState] 状态变更回调
 * @param {number} [options.timeoutMs] 等待启动的上限
 * @param {number} [options.pollMs]    探活间隔
 */
export async function restartMachine({
  name,
  url,
  command,
  log = () => {},
  onState = () => {},
  timeoutMs = DEFAULT_TIMEOUT_MS,
  pollMs = DEFAULT_POLL_MS,
}) {
  const emit = (phase, extra = {}) => {
    try {
      onState({ machine: name, phase, at: Date.now(), ...extra });
    } catch {
      /* 回调异常不影响重启流程 */
    }
  };

  if (!command) {
    const message = `${name} 没有配置重启命令（config 里的 restart 字段），无法重启`;
    log(message);
    emit('failed', { message });
    return { ok: false, phase: 'failed', message };
  }

  emit('stopping');
  log(`正在重启 ${name}：${command}`);
  const started = Date.now();
  // `docker:<容器名>` 走 unix socket，不需要容器里有 docker 客户端；
  // 其它写法按 shell 命令执行（Windows 的 .bat、systemctl 等）。
  const result = command.startsWith('docker:')
    ? await dockerRestart(command.slice('docker:'.length).trim())
    : await runCommand(command);
  if (result.stdout) log(`  ${name} 命令输出：${result.stdout.split('\n').slice(-3).join(' | ')}`);
  if (result.code !== 0) {
    const message = `重启命令执行失败（退出码 ${result.code}）：${result.stderr || '无输出'}`;
    log(message);
    emit('failed', { message });
    return { ok: false, phase: 'failed', message };
  }

  emit('starting');
  log(`${name} 命令已执行，等待 ComfyUI 恢复 ...`);

  // 先给它一点时间真正停下来，否则刚下发的探活会打到还没退出的旧进程上，
  // 误判成「已经起来了」。
  await new Promise((r) => setTimeout(r, Math.min(pollMs, 1500)));

  let lastReason = '';
  while (Date.now() - started < timeoutMs) {
    const check = await probe(url);
    if (check.up) {
      const seconds = Math.round((Date.now() - started) / 100) / 10;
      const version = check.stats?.system?.comfyui_version || '未知版本';
      log(`${name} 已恢复，用时 ${seconds}s（ComfyUI ${version}）`);
      emit('ready', { seconds, version });
      return { ok: true, phase: 'ready', seconds, version };
    }
    if (check.reason !== lastReason) {
      lastReason = check.reason;
      log(`  ${name} 还没起来：${check.reason}`);
    }
    emit('waiting', { elapsedSeconds: Math.round((Date.now() - started) / 1000) });
    await new Promise((r) => setTimeout(r, pollMs));
  }

  const message = `${name} 在 ${Math.round(timeoutMs / 1000)}s 内没有恢复（最后错误：${lastReason || '未知'}）`;
  log(message);
  emit('timeout', { message });
  return { ok: false, phase: 'timeout', message };
}
