"""DSH web（standard preset）会话通知/唤醒：从 web 日志取启动 token → 换 Cookie → POST /api/session/prompt。

headless 的 `dsh --profile headless --session-id` 不能 compose standard preset 的 web 会话，
所以 web 会话用这个模块兜底（不需要浏览器/人工操作）。
"""
import json
import os
import re
import time
import urllib.error
import urllib.request
import uuid

LOG = os.environ.get('CF_DSH_WEB_LOG') or os.path.expanduser('~/.dsh-web-3080.log')
BASE = (os.environ.get('CF_DSH_WEB_URL') or 'http://127.0.0.1:3080').rstrip('/')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _tokens(limit=6):
    try:
        with open(LOG, 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 300000))
            data = f.read()
    except Exception:
        return []
    out, seen = [], set()
    for t in reversed(re.findall(rb'token=([A-Za-z0-9_-]{8,})', data)):
        tok = t.decode()
        if tok in seen:
            continue
        seen.add(tok)
        out.append(tok)
        if len(out) >= limit:
            break
    return out


def get_cookie():
    """用日志里最近的启动 token 换一个有效的 dsh-auth-* Cookie。"""
    for tok in _tokens():
        try:
            op = urllib.request.build_opener(_NoRedirect)
            sc = ''
            try:
                r = op.open(urllib.request.Request(f'{BASE}/?token={tok}'), timeout=8)
                sc = r.headers.get('set-cookie', '')
            except urllib.error.HTTPError as e:
                sc = e.headers.get('set-cookie', '')
                if e.code not in (301, 302, 303, 307, 308):
                    continue
            c = sc.split(';')[0].strip()
            if c.startswith('dsh-auth-') and '=' in c:
                return c
        except Exception:
            continue
    return ''


def notify(session_id, text, timeout=30):
    """给 web 会话追加一条用户消息（queue 模式）。返回 (ok, message)。"""
    sid = str(session_id or '').strip()
    if not sid:
        return False, 'no conversation_id'
    cookie = get_cookie()
    if not cookie:
        return False, 'web 认证失败（日志里没有可用 token）'
    body = {
        'type': 'client-request',
        'rpcId': str(uuid.uuid4()),
        'method': 'session/prompt',
        'payload': {'args': {'request': {
            'requestId': 'cf-notify-' + str(int(time.time() * 1000)),
            'sessionId': sid,
            'mode': 'queue',
            'content': [{'type': 'text', 'text': str(text)}],
            'clientTimeZone': 'Asia/Shanghai',
        }}},
    }
    req = urllib.request.Request(
        f'{BASE}/api/session/prompt', data=json.dumps(body).encode(),
        headers={'Content-Type': 'application/json', 'Cookie': cookie}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode() or '{}')
    except Exception as exc:
        return False, f'web 通知失败: {exc}'
    res = data.get('result') or {}
    if res.get('ok'):
        return True, f'已通过 web 网关通知会话 {sid}'
    err = res.get('error') or {}
    return False, f"web 通知失败: {err.get('code', '')} {err.get('message', '')}".strip()
