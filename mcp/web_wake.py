"""DSH web（standard preset）会话通知/唤醒：从 web 日志取启动 token → 换 Cookie → POST /api/session/prompt。

headless 的 `dsh --profile headless --session-id` 不能 compose standard preset 的 web 会话，
所以 web 会话用这个模块兜底（不需要浏览器/人工操作）。

2026-12-25：用户把 DSH 会话迁到 dsh-docker 容器（宿主 ~/.dsh 里找不到这些会话），
唤醒走 13080（直通容器 3080，无 Basic Auth）。容器启动 token 每次重启都变，
且 dsh-web.log 会累积历史 token；后台线程每 30 秒校验当前 token 能否换 cookie，
换 token / 容器重启 / 日志滚动后自动修复，无需人工干预。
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
DOCKER_FALLBACK_IP = '172.17.0.2'
DOCKER_BASE = (os.environ.get('CF_DSH_DOCKER_WEB_URL') or '').rstrip('/')
DOCKER_FALLBACK_BASE = (os.environ.get('CF_DSH_DOCKER_WEB_FALLBACK') or 'http://127.0.0.1:13080').rstrip('/')


def docker_base():
    """动态读 dsh-docker 的 bridge IP，直连容器 3080（不经过宿主端口映射）。

    容器重建换 IP 时自动跟随；读不到时回退 172.17.0.2，再不行用 13080 映射。
    """
    explicit = os.environ.get('CF_DSH_DOCKER_WEB_URL')
    if explicit:
        return explicit.rstrip('/')
    try:
        import subprocess
        ip = subprocess.check_output(
            ['docker', 'inspect', 'dsh-docker', '--format',
             '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}'],
            text=True, timeout=5, stderr=subprocess.DEVNULL).strip()
        if ip:
            return f'http://{ip}:3080'
    except Exception:
        pass
    return f'http://{DOCKER_FALLBACK_IP}:3080' if DOCKER_FALLBACK_IP else DOCKER_FALLBACK_BASE
DOCKER_HOME = os.environ.get('CF_DSH_DOCKER_HOME') or '/var/docker-files/dsh-docker/dsh-home'

# 已验证可用的当前 cookie 缓存（token → cookie），避免每次唤醒都重新握手
_COOKIE_CACHE = {'token': '', 'cookie': '', 'at': 0}
_LAST_ERROR = ''
_REPAIR_INTERVAL = float(os.environ.get('CF_DSH_WEB_REPAIR_INTERVAL', '30') or 30)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _tokens_from_text(data, limit=12):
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


def _docker_tokens(limit=12):
    # dsh-web.log 最后一次打印的 token = 当前容器进程 token
    toks = _tokens_from_text(_read_tail(DOCKER_LOG), limit)
    try:
        saved = open(os.path.join(DOCKER_HOME, '.dsh-launch-token'), encoding='utf-8').read().strip()
        if saved and saved not in toks:
            toks.append(saved)
    except Exception:
        pass
    return toks


def _tokens(limit=12):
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


def _repair_docker_link():
    """自动修复 13080 链路：重新从 dsh-web.log 读最新 token 并验证换 cookie。

    返回 (ok, message)。换 token、容器重启、日志滚动都会被这里自动纠正。
    """
    global _LAST_ERROR
    toks = _docker_tokens()
    for base in (docker_base(), DOCKER_FALLBACK_BASE):
        cookie = _get_cookie_for(base, toks)
        if cookie:
            _COOKIE_CACHE.update({'token': toks[0] if toks else '', 'cookie': cookie,
                                  'base': base, 'at': time.time()})
            _LAST_ERROR = ''
            return True, f'docker 3080 链路正常（{base}，token {str(toks[0] if toks else "")[:8]}）'
    _LAST_ERROR = f'docker 3080 认证失败（日志里没有可用 token，读取 {DOCKER_LOG}，找到 {len(toks)} 个候选）'
    return False, _LAST_ERROR


def repair_loop():
    """后台守护：每 30 秒校验并自动修复 13080 的 token/cookie 链路。"""
    while True:
        try:
            ok, msg = _repair_docker_link()
            if not ok:
                print(f'[web-wake] 自动修复告警: {msg}', flush=True)
        except Exception as exc:
            print(f'[web-wake] 自动修复异常: {exc}', flush=True)
        time.sleep(_REPAIR_INTERVAL)


def _valid_docker_cookie():
    """返回当前有效的 (base, cookie)；缓存失效或过期时自动重读 token 修复。"""
    now = time.time()
    c = _COOKIE_CACHE
    if c.get('cookie') and now - c.get('at', 0) < _REPAIR_INTERVAL:
        return c.get('base') or docker_base(), c['cookie']
    ok, _msg = _repair_docker_link()
    if ok:
        return c.get('base') or docker_base(), c['cookie']
    return '', ''


def notify(session_id, text, timeout=30):
    """给 web 会话追加一条用户消息（queue 模式）。返回 (ok, message)。

    会话在 dsh-docker 容器内时优先走 13080（自动刷新 token），失败再试兜底网关。
    """
    sid = str(session_id or '').strip()
    if not sid:
        return False, 'no conversation_id'
    endpoints = []
    if session_in_docker(sid):
        # 先走自动修复的 13080 链路，失败则实时重读 token 再试全部候选
        base, cookie = _valid_docker_cookie()
        if base and cookie:
            endpoints.append((base, [cookie]))
        toks = _docker_tokens()
        endpoints.append((docker_base(), toks))
        endpoints.append((DOCKER_FALLBACK_BASE, toks))
    else:
        endpoints.append((BASE, _tokens()))
        endpoints.append((docker_base(), _docker_tokens()))
    last = ''
    for base, tokens in endpoints:
        # tokens 里若是已换好的 dsh-auth-* cookie 直接复用
        if tokens and str(tokens[0]).startswith('dsh-auth-'):
            cookie = tokens[0]
        else:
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
