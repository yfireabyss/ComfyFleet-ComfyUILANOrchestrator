"""自动发现 MCP 调用所在的 DSH 对话（= 会话 id），维护「任务 ↔ 对话 id」对照表。

DSH 的 MCP 客户端不会把对话 id 传给 MCP 服务。本模块在提交任务后：
  1. 扫描本机 DSH 会话日志（~/.dsh/sessions/*/session-*/session.v4.jsonl.zstd，按修改时间从新到旧）
  2. 找最近一次调用该提交工具（submit_job / submit_task）且参数里带提交文本片段的会话
  3. 把「任务 id → 对话 id」写入本地对照表 JSON（conversation_map.json，本地日志）
  4. 调用方再把对照回填到 serv（POST /api/jobs|queue-tasks/:id/conversation）
产物生成/任务完成后，job-mcp / task-mcp 按 serv 上的对话 id 用 --session-id 唤醒该对话。
"""
import glob
import json
import os
import subprocess
import time

SESSIONS_ROOT = os.environ.get("CF_DSH_SESSIONS", os.path.expanduser("~/.dsh/sessions"))
_ZSTD = "zstdcat"


def _read_session(path, timeout=12):
    try:
        r = subprocess.run([_ZSTD, path], capture_output=True, timeout=timeout)
        return r.stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def find_conversation(tool_name, needles=None, max_age_s=1800, max_files=24):
    """扫描最近会话，找调用了 tool_name（且参数含 needles 片段）的对话；返回 session-... 或 ''。"""
    needles = [n for n in (needles or []) if isinstance(n, str) and len(n.strip()) >= 6]
    try:
        dirs = glob.glob(os.path.join(SESSIONS_ROOT, "*", "session-*"))
    except Exception:
        return ""
    now = time.time()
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
    for _m, d, f in cands[:max_files]:
        text = _read_session(f)
        if tool_name not in text:
            continue
        for line in reversed(text.splitlines()):
            if tool_name not in line:
                continue
            if needles and not any(n in line for n in needles):
                continue
            return os.path.basename(d)
    return ""


def save_mapping(path, task_id, conversation_id, extra=None):
    """本地对照表（JSON）：任务 id → 对话 id。"""
    data = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
            if isinstance(d, dict):
                data = d
    except Exception:
        data = {}
    data[str(task_id)] = {"conversation_id": str(conversation_id), "at": int(time.time() * 1000), **(extra or {})}
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        pass


def discover_and_report(tool_name, needles, local_map_path, report_url, task_id, extra=None, max_age_s=1800):
    """发现对话 → 写本地对照表 → 回填 serv。失败静默返回 ''。"""
    try:
        conv = find_conversation(tool_name, needles, max_age_s=max_age_s)
        if not conv:
            return ""
        save_mapping(local_map_path, task_id, conv, extra)
        try:
            import urllib.request
            body = json.dumps({"conversation_id": conv}).encode("utf-8")
            req = urllib.request.Request(report_url, data=body,
                                         headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=10) as r:
                r.read()
        except Exception:
            pass
        return conv
    except Exception:
        return ""
