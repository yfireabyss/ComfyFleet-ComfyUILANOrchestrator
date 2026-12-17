"""从 DSH 会话记录里提取 comfyui-mcp 提交过的 ComfyUI 任务。

用途：ComfyUI 的 /history 只有已完成的、/api/jobs 只有执行过的，
被从队列里删掉的排队任务在 ComfyUI 那边彻底没了。
但 MCP 提交任务时的完整 prompt 会留在 DSH 会话记录里 —— 从那里捞回来重跑。

用法：
    python3 extract-submitted.py <会话目录> [起时间戳] [止时间戳]
    python3 extract-submitted.py ~/.dsh/sessions/--home-fireabyss-35-AIMovies-- 1797508800000 1797513400000
"""

import json
import os
import re
import subprocess
import sys

SESSION_DIR = os.path.expanduser(
    sys.argv[1] if len(sys.argv) > 1
    else "~/.dsh/sessions/--home-fireabyss-35-AIMovies--"
)
SINCE = int(sys.argv[2]) if len(sys.argv) > 2 else 0
UNTIL = int(sys.argv[3]) if len(sys.argv) > 3 else 2 ** 53

PREFIX_RE = re.compile(r'filename_prefix["\s:]+"([^"\\]{1,120})"')


def iter_lines(path):
    """解开 zstd 并逐行吐出来。"""
    if path.endswith(".zstd"):
        proc = subprocess.Popen(["zstdcat", path], stdout=subprocess.PIPE)
        for raw in proc.stdout:
            yield raw.decode("utf-8", "replace")
        proc.stdout.close()
        proc.wait()
    else:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                yield raw


def find_prompt_blobs(text):
    """从一段文本里找出 ComfyUI 的 prompt 图。

    MCP 提交任务时，prompt 是一大坨 JSON。
    这里用「节点 class_type 出现次数」来识别，
    宁可多捞也不要漏。
    """
    blobs = []
    # 找 {"1": {"class_type": ... 这种图结构
    for match in re.finditer(r'\{(?:"\d+"\s*:\s*\{\s*"class_type")', text):
        start = match.start()
        depth = 0
        in_str = False
        esc = False
        for i in range(start, min(len(text), start + 400000)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    blobs.append(text[start:i + 1])
                    break
    return blobs


def main():
    files = []
    for root, _dirs, names in os.walk(SESSION_DIR):
        for name in names:
            if name.startswith("session.v4.jsonl"):
                files.append(os.path.join(root, name))
    files.sort()

    found = {}
    total = 0
    for path in files:
        try:
            for line in iter_lines(path):
                total += 1
                if '"time":' not in line:
                    continue
                try:
                    event = json.loads(line)
                except Exception:
                    continue
                ts = event.get("time") or 0
                if not (SINCE <= ts <= UNTIL):
                    continue
                text = line
                prefixes = PREFIX_RE.findall(text)
                if not prefixes:
                    continue
                for blob in find_prompt_blobs(text):
                    try:
                        graph = json.loads(blob)
                    except Exception:
                        continue
                    if not isinstance(graph, dict) or len(graph) < 3:
                        continue
                    # 取文件名前缀做标识
                    name = ""
                    for node in graph.values():
                        if isinstance(node, dict):
                            inputs = node.get("inputs") or {}
                            value = inputs.get("filename_prefix")
                            if isinstance(value, str) and value:
                                name = value
                                break
                    if not name:
                        continue
                    key = (name, len(graph))
                    if key not in found or ts < found[key]["time"]:
                        found[key] = {"time": ts, "graph": graph, "file": path}
        except Exception:
            continue

    print(f"扫描 {len(files)} 个会话文件，{total} 条事件")
    print(f"时间窗口 {SINCE} → {UNTIL}")
    print(f"找到 {len(found)} 个任务 prompt:\n")
    for (name, nodes), info in sorted(found.items(), key=lambda kv: kv[1]["time"]):
        import time
        print(f"  {time.strftime('%m-%d %H:%M:%S', time.localtime(info['time'] / 1000))}"
              f"  {name:<42} 节点={nodes}")
        out = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "..", "recovered-tasks",
            f"{name.replace('/', '_').replace(':', '-')}.json",
        )
        out = os.path.normpath(out)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(info["graph"], fh, ensure_ascii=False, indent=1)
    print(f"\n已保存到 recovered-tasks/")


if __name__ == "__main__":
    main()
