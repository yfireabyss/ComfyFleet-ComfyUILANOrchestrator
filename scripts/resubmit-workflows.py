"""把指定的工作流 JSON 重新提交到 ComfyUI 队列。

用于恢复被误删的排队任务：工作流 JSON 是完整的 prompt 图，
素材只要还在 input 目录就能原样重跑（seed 不变，ComfyUI 会复用已算好的缓存）。

用法：
    python3 resubmit-workflows.py <工作流目录> <端口> [文件...]
    # 跨机器提交：COMFY_HOST=192.168.188.7
    python3 resubmit-workflows.py ~/35-AIMovies/doubao_video 8189 wf_m8_v019.json wf_ring_test.json
"""

import json
import os
import sys
import urllib.request

HOST = os.environ.get("COMFY_HOST", "127.0.0.1")


def submit(graph, port, client_id="comfyui-mcp"):
    body = json.dumps({"prompt": graph, "client_id": client_id}).encode()
    req = urllib.request.Request(
        f"http://{HOST}:{port}/prompt", data=body,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def main():
    workdir = os.path.expanduser(sys.argv[1])
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 8189
    names = sys.argv[3:] or ["wf_m8_v019.json"]

    for name in names:
        path = os.path.join(workdir, name)
        try:
            graph = json.load(open(path, encoding="utf-8"))
        except Exception as exc:
            print(f"  跳过 {name}: {exc}")
            continue
        if not isinstance(graph, dict):
            print(f"  跳过 {name}: 不是 dict")
            continue
        prefix = ""
        for node in graph.values():
            if isinstance(node, dict):
                value = (node.get("inputs") or {}).get("filename_prefix")
                if isinstance(value, str) and value:
                    prefix = value
                    break
        try:
            result = submit(graph, port)
        except Exception as exc:
            body = ""
            if hasattr(exc, "read"):
                try:
                    body = exc.read().decode()[:300]
                except Exception:
                    pass
            print(f"  失败 {name} ({prefix}): {exc} {body}")
            continue
        print(f"  已提交 {name:<24} {prefix:<30} prompt_id={result.get('prompt_id')} "
              f"队列号={result.get('number')}")
        if result.get("node_errors"):
            print(f"      节点错误: {json.dumps(result['node_errors'], ensure_ascii=False)[:300]}")


if __name__ == "__main__":
    main()
