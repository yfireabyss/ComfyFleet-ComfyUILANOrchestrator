"""自动给访问 ComfyFleet serv 的请求带上 X-CF-Token（token 来自环境变量或 ~/.cf-token）。"""
import os
import urllib.parse
import urllib.request

_installed = False


def token():
    t = os.environ.get('CF_API_TOKEN', '').strip()
    if t:
        return t
    for p in (os.path.expanduser('~/.cf-token'), '/home/fireabyss/.cf-token'):
        try:
            v = open(p, encoding='utf-8').read().strip()
            if v:
                return v
        except Exception:
            pass
    return ''


class _AuthHandler(urllib.request.BaseHandler):
    handler_order = 100

    def http_request(self, req):
        try:
            tk = token()
            if tk:
                host = urllib.parse.urlparse(req.full_url).netloc
                if any(h in host for h in ('192.168.188.11:8787', '127.0.0.1:8787', ':8787')):
                    req.add_header('X-CF-Token', tk)
        except Exception:
            pass
        return req


def install():
    global _installed
    if _installed:
        return
    try:
        urllib.request.install_opener(urllib.request.build_opener(_AuthHandler()))
        _installed = True
    except Exception:
        pass
