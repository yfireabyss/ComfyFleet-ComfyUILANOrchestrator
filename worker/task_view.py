"""任务档案的轻量视图与失败原因提取。

单独成模块是因为：worker 本体 monitor.py 依赖 fastapi / uvicorn，
测试环境（开发机）没有装 —— 把这些纯函数放这里，单测可以直接导入。

失败任务要能在看板上看到「为什么失败」并且能一键重跑 ——
重跑需要档案里的完整 prompt 图（`graph` 字段）。
"""

import json
import os


def error_summary(status):
    """从 ComfyUI 的 status.messages 里提炼一句失败原因。

    两类失败：
      - execution_error：带 node_type + exception_message
        （实测如 hostbuf_file_reader_read failed、CPU 内存不够）
      - execution_interrupted：被中断（ComfyUI 挂掉 / 手动取消），没有异常文本
    """
    messages = (status or {}).get("messages") or []
    for ev in messages:
        if isinstance(ev, (list, tuple)) and len(ev) >= 2 and ev[0] == "execution_error":
            info = ev[1] or {}
            msg = str(info.get("exception_message") or "").strip()
            node = str(info.get("node_type") or info.get("node_id") or "").strip()
            text = f"{node}：{msg}" if node and msg else (msg or node)
            return text[:300]
    for ev in messages:
        if isinstance(ev, (list, tuple)) and len(ev) >= 2 and ev[0] == "execution_interrupted":
            info = ev[1] or {}
            node = str(info.get("node_type") or "").strip()
            return ("被中断" + (f"（{node}）" if node else ""))[:300]
    return ""


def light_record(rec):
    """档案的轻量视图：产物列表 + 失败列表用得到的字段。

    完整档案带 comfy_history（含整个 prompt 图），几百条好几 MB ——
    serv 拉一次要 4~5 秒，点「刷新」看着像没反应。
    这里只留产物、状态、失败原因，以及「有没有图可重跑」。
    """
    hist = rec.get("comfy_history") or {}
    status = hist.get("status") or {}
    status_str = str(status.get("status_str") or "")
    out = {
        "prompt_id": rec.get("prompt_id"),
        "instance": rec.get("instance"),
        "finished_at": rec.get("finished_at"),
        "duration_s": rec.get("duration_s"),
        "status": status_str,
        "has_graph": bool(rec.get("graph")),
    }
    # 只要 outputs —— 那是产物文件名、subfolder、kind 的来源。
    outputs = hist.get("outputs") or {}
    out["comfy_history"] = {"outputs": outputs} if outputs else {}
    if status_str == "error":
        out["error"] = error_summary(status)
    return out


def load_dismissed(path):
    """读取「已放弃」的 prompt_id 集合（看板「最近失败」里被点掉的）。

    存在单独的小 JSON 文件里，**不动任务档案本身** ——
    档案是永久记录（还带 prompt 图，用于重跑），改它有并发写风险也没必要。
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, list):
            return {str(x) for x in raw if x}
        if isinstance(raw, dict):
            return {str(k) for k in raw}
    except Exception:
        pass
    return set()


def save_dismissed(path, ids):
    """原子写回「已放弃」集合（先写临时文件再 replace，避免写一半）。"""
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(sorted(ids), fh, ensure_ascii=False)
    os.replace(tmp, path)


def mark_dismissed(path, prompt_id):
    """把一条失败任务记为已处理（加入 dismissed 集合），返回最新集合。

    「放弃」按钮直接调它；「重跑」提交成功后也调它 ——
    否则重跑完原来的失败记录还挂在「最近失败」里，用户点了却看不到变化。
    """
    ids = load_dismissed(path)
    ids.add(str(prompt_id))
    save_dismissed(path, ids)
    return ids


def find_task_record(prompt_id, task_dir):
    """按 prompt_id 在任务档案里找一条完整记录（最近优先）。

    一键重跑需要记录里的 `graph`（完整 prompt 图）。
    """
    if not prompt_id or not task_dir:
        return None
    try:
        files = sorted(
            (f for f in os.listdir(task_dir) if f.endswith(".jsonl")),
            reverse=True,
        )
    except Exception:
        return None
    for name in files:
        path = os.path.join(task_dir, name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                lines = fh.readlines()
        except Exception:
            continue
        for line in reversed(lines):
            line = line.strip()
            if not line or prompt_id not in line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if str(rec.get("prompt_id")) == prompt_id:
                return rec
    return None
