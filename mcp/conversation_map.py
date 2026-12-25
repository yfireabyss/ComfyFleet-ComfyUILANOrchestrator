"""自动发现 MCP 调用所在的 DSH 对话（= 会话 id），维护「任务 ↔ 对话」对照表。

DSH 的 MCP 客户端不会把对话 id 传给 MCP 服务。本模块在提交任务后：
  1. 扫描本机与 dsh-docker 容器两侧的 DSH 会话日志，按修改时间从新到旧
  2. 找最近一次调用该提交工具（submit_job / submit_task）且参数里带提交文本片段的会话
  3. 返回 (session_id, host)，host ∈ {'host', 'docker'}，标明对话**所属主机/环境**
  4. 把「任务 id → 对话 id + 所属主机」写进本地对照表 JSON 并回填 serv

为什么必须记所属主机（2026-12-25）：用户同时用「宿主 DSH（3080）」和「dsh-docker 容器
（13081）」两套会话，两边会话 id 互不通用。唤醒时若不知道归属，headless 在宿主找不到
容器会话 → 再 fallback 到宿主 web 网关 → 永远唤醒不了容器里的对话。
"""
import glob
import json
import os
import subprocess
import time

SESSIONS_ROOT = os.environ.get("CF_DSH_SESSIONS", os.path.expanduser("~/.dsh/sessions"))
DOCKER_SESSIONS_ROOT = os.environ.get(
    "CF_DSH_DOCKER_SESSIONS", "/var/docker-files/dsh-docker/dsh-home/sessions")
_ZSTD = "zstdcat"


def session_roots():
    """所有可能的 DSH 会话存储根，带环境标签。"""
    return [("host", SESSIONS_ROOT), ("docker", DOCKER_SESSIONS_ROOT)]


def _read_session(path, timeout=12):
    try:
        r = subprocess.run([_ZSTD, path], capture_output=True, timeout=timeout)
        return r.stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def _scan_root(host, root, tool_name, needles, max_age_s, now):
    hits = []
    try:
        dirs = glob.glob(os.path.join(root, "*", "session-*"))
    except Exception:
        return hits
    cands = []
    for d in dirs:
        f = os.path.join(d, "session.v4.jsonl.zstd")
        try:
            m = os.path.getmtime(f)
        except Exception:
            continue
        if now - m <= max_age_s:
            cands.append((m, d, f))
    cands.sort(reverse=True)
    for _m, d, f in cands[:24]:
        text = _read_session(f)
        if tool_name not in text:
            continue
        for line in reversed(text.splitlines()):
            if tool_name not in line:
                continue
            if needles and not any(n in line for n in needles):
                continue
            hits.append((_m, os.path.basename(d), host))
            break
    return hits


def find_conversation(tool_name, needles=None, max_age_s=1800):
    """扫描两侧会话，找调用了 tool_name 的对话；返回 (session_id, host)，找不到返回 ('', '')。"""
    needles = [n for n in (needles or []) if isinstance(n, str) and len(n.strip()) >= 6]
    now = time.time()
    hits = []
    for host, root in session_roots():
        hits.extend(_scan_root(host, root, tool_name, needles, max_age_s, now))
    if not hits:
        return "", ""
    hits.sort(reverse=True)   # 最新的提交优先
    return hits[0][1], hits[0][2]


def save_mapping(path, task_id, conversation_id, conversation_host="", extra=None):
    """本地对照表（JSON）：任务 id → 对话 id + 所属主机。"""
    data = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
            if isinstance(d, dict):
                data = d
    except Exception:
        data = {}
    data[str(task_id)] = {"conversation_id": str(conversation_id),
                          "conversation_host": str(conversation_host or ""),
                          "at": int(time.time() * 1000), **(extra or {})}
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        pass


def discover_and_report(tool_name, needles, local_map_path, report_url, task_id, extra=None, max_age_s=1800):
    """发现对话 → 写本地对照表 → 回填 serv（含 conversation_host）。失败静默返回 ('', '')。"""
    try:
        conv, host = find_conversation(tool_name, needles, max_age_s=max_age_s)
        if not conv:
            return "", ""
        save_mapping(local_map_path, task_id, conv, host, extra)
        try:
            import urllib.request
            body = json.dumps({"conversation_id": conv, "conversation_host": host}).encode("utf-8")
            req = urllib.request.Request(report_url, data=body,
                                         headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=10) as r:
                r.read()
        except Exception:
            pass
        return conv, host
    except Exception:
        return "", ""
