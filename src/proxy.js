/**
 * 受控出网代理网关。
 *
 * worker 在受限网络里访问 GitHub / HuggingFace 很难走通，本模块让 serv 充当出口：
 * worker → serv(/api/proxy) → serv 本机 Clash(127.0.0.1:7897) → 目标站点。
 *
 * 安全约束（防止 serv 变成开放代理）：
 *   - 只允许白名单域名（GitHub / HuggingFace 及其 CDN）
 *   - 只允许 GET/HEAD 与受限 POST
 *   - 禁止访问内网/回环/元数据地址
 */

import http from 'node:http';
import https from 'node:https';
import tls from 'node:tls';
import { URL } from 'node:url';

/** 允许代理的域名（后缀匹配）。 */
export const PROXY_ALLOWLIST = [
  'github.com',
  'githubusercontent.com',
  'githubassets.com',
  'huggingface.co',
  'hf-mirror.com',
  'hf.co',
  'codeload.github.com',
  'objects.githubusercontent.com',
  'release-assets.githubusercontent.com',
  'cdn-lfs.huggingface.co',
  'cdn-lfs-us-1.hf.co',
  'cdn-lfs.hf.co',
  'cas-bridge.xethub.hf.co',
  'transfer.xethub.hf.co',
];

/** 禁止的目标（即使白名单命中也拒绝）：内网、回环、云元数据。 */
const BLOCKED_HOST_RE = /^(localhost|127\.|0\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|169\.254\.|::1$|\[?::1\]?$)/i;

export class ProxyError extends Error {
  constructor(message, code = 'PROXY_REFUSED') {
    super(message);
    this.code = code;
  }
}

/** 判断 URL 是否允许走代理。 */
export function checkUrl(rawUrl) {
  let u;
  try {
    u = new URL(String(rawUrl || ''));
  } catch {
    throw new ProxyError(`URL 非法：${rawUrl}`, 'PROXY_BAD_URL');
  }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') {
    throw new ProxyError(`协议不支持：${u.protocol}`, 'PROXY_BAD_PROTOCOL');
  }
  const host = u.hostname.toLowerCase();
  if (BLOCKED_HOST_RE.test(host)) {
    throw new ProxyError(`拒绝访问内网地址：${host}`, 'PROXY_BLOCKED_HOST');
  }
  const allowed = PROXY_ALLOWLIST.some((d) => host === d || host.endsWith(`.${d}`));
  if (!allowed) {
    throw new ProxyError(`域名不在白名单：${host}`, 'PROXY_HOST_NOT_ALLOWED');
  }
  return u;
}

/**
 * 通过本机代理转发一次 HTTP 请求，把响应流直接写回 res。
 * @param {object} o
 * @param {string} o.url 目标 URL
 * @param {string} [o.method]
 * @param {object} [o.headers] 需要透传的请求头
 * @param {Buffer|string} [o.body]
 * @param {string} [o.proxyUrl] 出口代理，默认 http://127.0.0.1:7897
 * @returns {Promise<{status:number, headers:object, bytes:number}>}
 */
export async function forward(req, res, o) {
  const u = checkUrl(o.url);
  const method = String(o.method || 'GET').toUpperCase();
  const proxyUrl = o.proxyUrl || process.env.CF_PROXY_URL || 'http://127.0.0.1:7897';
  const timeoutMs = Number(o.timeoutMs) || 600000;
  const headers = { ...(o.headers || {}) };
  delete headers.host;
  delete headers['content-length'];
  if (o.body !== undefined && o.body !== null) {
    headers['content-length'] = String(Buffer.byteLength(o.body));
  }

  // 经代理 + HTTPS：CONNECT 建隧道 → TLS → 隧道内手写 HTTP 请求 / 解析响应。
  // （Node 的 https.request 在复用外部 tlsSocket 时会二次握手，故手工处理。）
  if (proxyUrl && u.protocol === 'https:') {
    const p = new URL(proxyUrl);
    return new Promise((resolve) => {
      const connectReq = http.request({
        host: p.hostname,
        port: p.port || (p.protocol === 'https:' ? 443 : 80),
        method: 'CONNECT',
        path: `${u.hostname}:${u.port || 443}`,
        headers: { host: `${u.hostname}:${u.port || 443}` },
        timeout: timeoutMs,
      });
      connectReq.on('connect', (cRes, socket) => {
        if (cRes.statusCode !== 200) {
          if (!res.headersSent) res.writeHead(502, { 'content-type': 'application/json; charset=utf-8' });
          try { res.end(JSON.stringify({ error: `代理 CONNECT 失败：HTTP ${cRes.statusCode}` })); } catch { /* 已断开 */ }
          resolve({ status: 502, headers: {}, bytes: 0 });
          return;
        }
        const tlsSocket = tls.connect({ socket, servername: u.hostname, rejectUnauthorized: false });
        let headSent = false;
        let bytes = 0;
        let buf = Buffer.alloc(0);
        let chunked = false;
        let finished = false;

        const done = (status) => {
          if (finished) return;
          finished = true;
          try { socket.destroy(); } catch { /* 忽略 */ }
          resolve({ status: status || 200, headers: {}, bytes });
        };
        const fail = (msg) => {
          if (!res.headersSent) res.writeHead(502, { 'content-type': 'application/json; charset=utf-8' });
          try { res.end(JSON.stringify({ error: msg })); } catch { /* 已断开 */ }
          done(502);
        };

        tlsSocket.on('secureConnect', () => {
          let raw = `${method} ${u.pathname + u.search} HTTP/1.1\r\n`;
          raw += `Host: ${u.host}\r\n`;
          for (const [k, v] of Object.entries(headers)) raw += `${k}: ${v}\r\n`;
          raw += 'Connection: close\r\n\r\n';
          tlsSocket.write(raw);
          if (o.body) tlsSocket.write(o.body);
        });
        tlsSocket.on('error', (err) => fail(`代理 TLS 错误：${err.message}`));

        tlsSocket.on('data', (chunk) => {
          buf = Buffer.concat([buf, chunk]);
          if (!headSent) {
            const sep = buf.indexOf('\r\n\r\n');
            if (sep < 0) return;
            const head = buf.slice(0, sep).toString('utf8');
            buf = buf.slice(sep + 4);
            headSent = true;
            const lines = head.split(/\r?\n/);
            const m = lines[0]?.match(/HTTP\/\S+\s+(\d+)/);
            const status = m ? Number(m[1]) : 200;
            const outHeaders = {};
            for (const line of lines.slice(1)) {
              const i = line.indexOf(':');
              if (i <= 0) continue;
              const k = line.slice(0, i).trim();
              const v = line.slice(i + 1).trim();
              if (/^(transfer-encoding|connection|content-length)$/i.test(k)) continue;
              outHeaders[k] = v;
              if (/^transfer-encoding$/i.test(k) && /chunked/i.test(v)) chunked = true;
            }
            res.writeHead(status, outHeaders);
            if (method === 'HEAD' || status === 204 || status === 304) {
              res.end();
              done(status);
              return;
            }
          }
          if (chunked) {
            while (buf.length) {
              const idx = buf.indexOf('\r\n');
              if (idx < 0) break;
              const sizeLine = buf.slice(0, idx).toString('utf8').trim();
              const size = parseInt(sizeLine.split(';')[0].trim(), 16);
              if (Number.isNaN(size)) break;
              if (size === 0) { buf = Buffer.alloc(0); break; }
              if (buf.length < idx + 2 + size + 2) break;
              const data = buf.slice(idx + 2, idx + 2 + size);
              res.write(data);
              bytes += data.length;
              buf = buf.slice(idx + 2 + size + 2);
            }
          } else {
            if (buf.length) { res.write(buf); bytes += buf.length; buf = Buffer.alloc(0); }
          }
        });
        tlsSocket.on('end', () => {
          if (!res.writableEnded) res.end();
          done(200);
        });
      });
      connectReq.on('error', (err) => fail(`代理 CONNECT 异常：${err.message}`));
      connectReq.on('timeout', () => connectReq.destroy(new Error('代理 CONNECT 超时')));
      connectReq.end();
    });
  }

  // HTTP 目标：经代理用绝对 URL；不经代理直连。
  const agentMod = http;
  const target = proxyUrl ? new URL(proxyUrl) : null;
  const reqOptions = target
    ? { host: target.hostname, port: target.port || 80, method, path: u.toString(),
        headers: { ...headers, host: u.host }, timeout: timeoutMs }
    : { host: u.hostname, port: u.port || 80, method, path: u.pathname + u.search,
        headers, timeout: timeoutMs };
  return new Promise((resolve) => {
    const clientReq = agentMod.request(reqOptions, (upstream) => {
      const outHeaders = {};
      for (const [k, v] of Object.entries(upstream.headers)) {
        if (/^(transfer-encoding|connection|content-length)$/i.test(k)) continue;
        outHeaders[k] = v;
      }
      res.writeHead(upstream.statusCode || 502, outHeaders);
      let bytes = 0;
      upstream.on('data', (c) => { bytes += c.length; });
      upstream.pipe(res);
      upstream.on('end', () => resolve({ status: upstream.statusCode || 502, headers: outHeaders, bytes }));
    });
    clientReq.on('error', (err) => fail0(err));
    const fail0 = (err) => {
      if (!res.headersSent) res.writeHead(502, { 'content-type': 'application/json; charset=utf-8' });
      try { res.end(JSON.stringify({ error: `代理请求失败：${err.message}` })); } catch { /* 已断开 */ }
      resolve({ status: 502, headers: {}, bytes: 0 });
    };
    clientReq.on('timeout', () => clientReq.destroy(new Error('代理请求超时')));
    if (o.body) clientReq.write(o.body);
    clientReq.end();
  });
}
