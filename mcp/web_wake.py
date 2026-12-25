"""DSH web（standard preset）会话通知/唤醒：从 web 日志取启动 token → 换 Cookie → POST /api/session/prompt。

headless 的 `dsh --profile headless --session-id` 不能 compose standard preset 的 web 会话，
所以 web 会话用这个模块兜底（不需要浏览器/人工操作）。

2026-12-25：用户把 DSH 会话迁到 dsh-docker 容器（宿主 ~/.dsh 里找不到这些会话），
唤醒必须走容器的 web 网关（13081，已去 Basic Auth + skipLaunchToken）。
容器启动 token 每次重启都变，且 dsh-web.log 里会累积历史 token —— 始终把「最新一次」
的 token 排在最前，保证拿到的是当前进程的有效 token。
"""
import glob
import json
import os
import re
import time
import urllib.error
import urllib.request
import uuid

LOG = os.environ.get('CF_DSH_WEB_LOG') or os.path.expanduser('~/.dsh-web-3080.log')
BASE = (os.environ.get('CF_DSH_WEB_URL') or 'http://127.0.0.1:3080').rstrip('/')

DOCKER_LOG = os.environ.get('CF_DSH_DOCKER_WEB_LOG') or '/var/docker-files/dsh-docker/dsh-home/dsh-web.log'
DOCKER_BASE = (os.environ.get('CF_DSH_DOCKER_WEB_URL') or 'http://127.0.0.1:13081').rstrip('/')
DOCKER_HOME = os.environ.get('CF_DSH_DOCKER_HOME') or '/var/docker-files/dsh-docker/dsh-home'


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _tokens_from_text(data, limit=6):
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


def _read_tail(path, size=300000):
    try:
        with open(path, 'rb') as f:
            f.seek(0, 2)
            end = f.tell()
            f.seek(max(0, end - size))
            return f.read()
    except Exception:
        return b''


def _docker_tokens(limit=6):
    # dsh-web.log 最后一次打印的 token = 当前容器进程 token
    toks = _tokens_from_text(_read_tail(DOCKER_LOG), limit)
    try:
        saved = open(os.path.join(DOCKER_HOME, '.dsh-launch-token'), encoding='utf-8').read().strip()
        if saved and saved not in toks:
            toks.append(saved)
    except Exception:
        pass
    return toks


def _tokens(limit=6):
    return _tokens_from_text(_read_tail(LOG), limit)


def session_in_docker(session_id):
    """会话目录位于容器 DSH_HOME 下 → True（宿主 headless 找不到它）。"""
    sid = str(session_id or '').strip()
    if not sid.startswith('session-'):
        return False
    return bool(glob.glob(os.path.join(DOCKER_HOME, 'sessions', '*', sid)))


def _get_cookie_for(base, tokens):
    for tok in tokens:
        try:
            op = urllib.request.build_opener(_NoRedirect)
            sc = ''
            try:
                r = op.open(urllib.request.Request(f'{base}/?token={tok}'), timeout=8)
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


def get_cookie(base=None, tokens=None):
    """用日志里最近的启动 token 换一个有效的 dsh-auth-* Cookie。"""
    return _get_cookie_for(base or BASE, tokens if tokens is not None else _tokens())


def _post_notify(base, cookie, session_id, text, timeout):
    body = {
        'type': 'client-request',
        'rpcId': str(uuid.uuid4()),
        'method': 'session/prompt',
        'payload': {'args': {'request': {
            'requestId': 'cf-notify-' + str(int(time.time() * 1000)),
            'sessionId': session_id,
            'mode': 'queue',
            'content': [{'type': 'text', 'text': str(text)}],
            'clientTimeZone': 'Asia/Shanghai',
        }}},
    }
    req = urllib.request.Request(
        f'{base}/api/session/prompt', data=json.dumps(body).encode(),
        headers={'Content-Type': 'application/json', 'Cookie': cookie}, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode() or '{}')
    res = data.get('result') or {}
    if res.get('ok'):
        return True, f'已通过 {base} 通知会话 {session_id}'
    err = res.get('error') or {}
    return False, f"web 通知失败: {err.get('code', '')} {err.get('message', '')}".strip()


def notify(session_id, text, timeout=30):
    """给 web 会话追加一条用户消息（queue 模式）。返回 (ok, message)。

    会话在 dsh-docker 容器内时走容器网关（13081），否则走宿主 3080。
    """
    sid = str(session_id or '').strip()
    if not sid:
        return False, 'no conversation_id'
    endpoints = []
    if session_in_docker(sid):
        endpoints.append((DOCKER_BASE, _docker_tokens()))
    else:
        endpoints.append((BASE, _tokens()))
        # 兜底：宿主找不到会话目录时（projcache 尚未落盘）也试一次容器网关
        endpoints.append((DOCKER_BASE, _docker_tokens()))
    last = ''
    for base, tokens in endpoints:
        cookie = _get_cookie_for(base, tokens)
        if not cookie:
            last = f'{base} 认证失败（日志里没有可用 token）'
            continue
        try:
            ok, msg = _post_notify(base, cookie, sid, text, timeout)
            if ok:
                return True, msg
            last = msg
        except Exception as exc:
            last = f'{base} web 通知失败: {exc}'
    return False, last
