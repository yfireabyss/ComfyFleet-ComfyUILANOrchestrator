"""DSH web（standard preset）会话通知/唤醒：从各容器 web 日志取启动 token → 换 Cookie → POST /api/session/prompt。

headless 的 `dsh --profile headless --session-id` 不能 compose standard preset 的 web 会话，
所以 web 会话用这个模块兜底（不需要浏览器/人工操作）。

支持多容器：按会话目录自动定位所属容器（dsh-docker / dsh-news-studio 等），
动态 docker inspect 读该容器 bridge IP 直连 3080，从该容器 dsh-web.log 读当前 token 换 cookie。
容器启动 token 每次重启都变，且日志会累积历史 token；后台线程每 30 秒校验并刷新，
换 token / 容器重启 / 日志滚动 / 容器重建换 IP 后自动修复，无需人工干预。
"""
import glob
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
import uuid

LOG = os.environ.get('CF_DSH_WEB_LOG') or os.path.expanduser('~/.dsh-web-3080.log')
BASE = (os.environ.get('CF_DSH_WEB_URL') or 'http://127.0.0.1:3080').rstrip('/')

# 容器 home 根目录（父目录名 = docker 容器名，如 dsh-docker / dsh-news-studio）。
# 新增容器只需在此追加路径，无需改唤醒逻辑。
_CONTAINER_ROOT = os.environ.get('CF_DSH_CONTAINER_ROOT') or '/var/docker-files'
CONTAINER_NAMES = [
    n.strip() for n in (os.environ.get('CF_DSH_CONTAINER_NAMES') or 'dsh-docker,dsh-news-studio').split(',')
    if n.strip()
]
CONTAINER_HOMES = {
    name: os.path.join(_CONTAINER_ROOT, name, 'dsh-home')
    for name in CONTAINER_NAMES
}
# 兼容旧调用方：
DOCKER_HOME = os.environ.get('CF_DSH_DOCKER_HOME') or CONTAINER_HOMES.get('dsh-docker', '')
DOCKER_LOG = os.environ.get('CF_DSH_DOCKER_WEB_LOG') or os.path.join(DOCKER_HOME, 'dsh-web.log')
DOCKER_FALLBACK_IP = '172.17.0.2'
DOCKER_BASE = (os.environ.get('CF_DSH_DOCKER_WEB_URL') or '').rstrip('/')
DOCKER_FALLBACK_BASE = (os.environ.get('CF_DSH_DOCKER_WEB_FALLBACK') or 'http://127.0.0.1:13080').rstrip('/')

# 已验证可用的当前 cookie 缓存（key: container_name 或 'host'）
_COOKIE_CACHE = {}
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


def container_ip(name):
    """动态读容器 bridge IP；读不到时回退已知 IP（dsh-docker=172.17.0.2, news=172.17.0.4）。"""
    try:
        ip = subprocess.check_output(
            ['docker', 'inspect', name, '--format',
             '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}'],
            text=True, timeout=5, stderr=subprocess.DEVNULL).strip()
        if ip:
            return ip
    except Exception:
        pass
    return {'dsh-docker': '172.17.0.2', 'dsh-news-studio': '172.17.0.4'}.get(name, '')


def container_base(name):
    """容器直连 3080 地址（不经宿主端口映射）。"""
    cname = str(name or 'dsh-docker')
    if cname == 'dsh-docker' and os.environ.get('CF_DSH_DOCKER_WEB_URL'):
        return os.environ['CF_DSH_DOCKER_WEB_URL'].rstrip('/')
    if cname == 'dsh-docker' and not container_ip('dsh-docker'):
        return DOCKER_FALLBACK_BASE
    ip = container_ip(cname)
    return f'http://{ip}:3080' if ip else ''


def docker_base():
    """兼容旧接口：dsh-docker 的直连 3080 地址。"""
    return container_base('dsh-docker') or f'http://{DOCKER_FALLBACK_IP}:3080'


def container_tokens(name):
    """读指定容器 dsh-web.log 里最新的启动 token（最后一次打印 = 当前进程 token）。"""
    home = CONTAINER_HOMES.get(name)
    if not home and name == 'dsh-docker':
        home = DOCKER_HOME
    if not home:
        return []
    toks = _tokens_from_text(_read_tail(os.path.join(home, 'dsh-web.log')), 12)
    try:
        with open(os.path.join(home, '.dsh-launch-token'), encoding='utf-8') as fh:
            saved = fh.read().strip()
        if saved and saved not in toks:
            toks.append(saved)
    except Exception:
        pass
    return toks


def _docker_tokens(limit=12):
    """兼容旧接口：dsh-docker 的 token 列表。"""
    return container_tokens('dsh-docker')[:limit]


def _tokens(limit=12):
    return _tokens_from_text(_read_tail(LOG), limit)


def session_container(session_id):
    """按会话目录定位所属容器名；宿主会话返回 ''。"""
    sid = str(session_id or '').strip()
    if not sid.startswith('session-'):
        return ''
    for name, home in CONTAINER_HOMES.items():
        if glob.glob(os.path.join(home, 'sessions', '*', sid)):
            return name
    if DOCKER_HOME and DOCKER_HOME != CONTAINER_HOMES.get('dsh-docker'):
        if glob.glob(os.path.join(DOCKER_HOME, 'sessions', '*', sid)):
            return 'dsh-docker'
    return ''


def session_in_docker(session_id):
    """会话位于任意 DSH 容器内 → True。"""
    return bool(session_container(session_id))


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


def _repair_container(name):
    """修复单个容器链路：重新读其 IP + token 并验证换 cookie。"""
    global _LAST_ERROR
    toks = container_tokens(name)
    base = container_base(name)
    cands = [base] if base else []
    if name == 'dsh-docker' and DOCKER_FALLBACK_BASE not in cands:
        cands.append(DOCKER_FALLBACK_BASE)
    for b in cands:
        cookie = _get_cookie_for(b, toks)
        if cookie:
            _COOKIE_CACHE[name] = {'token': toks[0] if toks else '', 'cookie': cookie,
                                   'base': b, 'at': time.time()}
            return True, f'{name} 3080 链路正常（{b}，token {str(toks[0] if toks else "")[:8]}）'
    msg = f'{name} 3080 认证失败（日志里没有可用 token，找到 {len(toks)} 个候选）'
    _LAST_ERROR = msg
    return False, msg


def _repair_docker_link():
    """兼容旧接口：修复 dsh-docker 链路。"""
    return _repair_container('dsh-docker')


def _repair_all_links():
    """后台守护：刷新所有容器链路。"""
    ok_all = True
    msgs = []
    for name in CONTAINER_HOMES:
        ok, msg = _repair_container(name)
        ok_all = ok_all and ok
        msgs.append(msg)
    return ok_all, '; '.join(msgs)


def repair_loop():
    """后台守护：每 30 秒校验并自动修复所有容器的 IP/token/cookie 链路。"""
    while True:
        try:
            ok, msg = _repair_all_links()
            if not ok:
                print(f'[web-wake] 自动修复告警: {msg}', flush=True)
        except Exception as exc:
            print(f'[web-wake] 自动修复异常: {exc}', flush=True)
        time.sleep(_REPAIR_INTERVAL)


def _valid_container_cookie(name):
    """返回指定容器当前有效的 (base, cookie)；缓存失效时即时重读 token 修复。"""
    now = time.time()
    c = _COOKIE_CACHE.get(name) or {}
    if c.get('cookie') and now - c.get('at', 0) < _REPAIR_INTERVAL:
        return c.get('base') or container_base(name), c['cookie']
    ok, _msg = _repair_container(name)
    if ok:
        c = _COOKIE_CACHE.get(name) or {}
        return c.get('base') or container_base(name), c.get('cookie', '')
    return '', ''


def _valid_docker_cookie():
    """兼容旧接口。"""
    return _valid_container_cookie('dsh-docker')


def notify(session_id, text, timeout=30):
    """给 web 会话追加一条用户消息（queue 模式）。返回 (ok, message)。

    按会话目录自动定位所属容器（dsh-docker / dsh-news-studio ...），
    直连容器 3080 并自动刷新 IP/token/cookie；未命中任何容器再试宿主 3080 与全部容器兜底。
    """
    sid = str(session_id or '').strip()
    if not sid:
        return False, 'no conversation_id'
    endpoints = []
    cname = session_container(sid)
    if cname:
        base, cookie = _valid_container_cookie(cname)
        if base and cookie:
            endpoints.append((base, [cookie]))
        toks = container_tokens(cname)
        b = container_base(cname)
        if b:
            endpoints.append((b, toks))
        if cname == 'dsh-docker' and DOCKER_FALLBACK_BASE:
            endpoints.append((DOCKER_FALLBACK_BASE, toks))
    else:
        endpoints.append((BASE, _tokens()))
        # 兜底：宿主找不到会话目录时（projcache 尚未落盘）逐个试所有容器
        for name in CONTAINER_HOMES:
            b = container_base(name)
            if b:
                endpoints.append((b, container_tokens(name)))
    last = ''
    for base, tokens in endpoints:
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
