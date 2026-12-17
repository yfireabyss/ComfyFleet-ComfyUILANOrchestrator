"""恢复被中断的 ComfyUI 任务。

从 ComfyUI 的 /history 取被中断任务的完整 prompt，原样重新提交。

用法：
    python3 resubmit.py <prompt_id前缀> [端口]
"""

import json
import sys
import urllib.request

HOST = "127.0.0.1"
port = int(sys.argv[2]) if len(sys.argv) > 2 else 8189
prefix = sys.argv[1] if len(sys.argv) > 1 else "1d375d4e"


def fetch(path, timeout=20):
    url = f"http://{HOST}:{port}{path}"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.load(resp)


def main():
    hist = fetch("/history")
    target = None
    for pid, entry in hist.items():
        if pid.startswith(prefix):
            target = (pid, entry)
            break
    if not target:
        print(f"history 里找不到 {prefix}")
        return 1

    pid, entry = target
    prompt = entry.get("prompt")
    if isinstance(prompt, list) and len(prompt) > 2:
        graph = prompt[2]
        client_id = prompt[1] if len(prompt) > 1 else "comfyui-mcp"
    else:
        graph = prompt
        client_id = "comfyui-mcp"

    print(f"原任务 {pid}")
    print(f"图节点数 {len(graph)}  原提交者 {client_id}")

    for nid, node in graph.items():
        if isinstance(node, dict):
            inputs = node.get("inputs") or {}
            prefix_name = inputs.get("filename_prefix")
            if prefix_name:
                print(f"  文件名前缀 {prefix_name}")

    body = json.dumps({"prompt": graph, "client_id": "comfyui-mcp"}).encode()
    req = urllib.request.Request(
        f"http://{HOST}:{port}/prompt", data=body,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=40) as resp:
        result = json.read if False else resp.read().decode()
    print("重新提交结果:", result[:200])
    return 0


if __name__ == "__main__":
    sys.exit(main())
