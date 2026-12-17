"""分析 ComfyUI 历史任务的耗时规律。

用 /api/jobs 的 execution_start_time / execution_end_time 拿到真实执行时长，
用 /history 的 prompt 图算出总采样步数，
验证「耗时 ∝ 总步数」这个假设能不能跨工作流迁移。

用法：python3 analyze-timing.py [端口]
"""

import json
import statistics
import sys
import urllib.request

HOST = "127.0.0.1"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8189

SAMPLER = ("KSampler", "SamplerCustom", "KSamplerAdvanced")


def fetch(path):
    url = f"http://{HOST}:{PORT}{path}"
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.load(resp)


def resolve_scalar(graph, link, depth=0):
    """把 ComfyUI 的连线引用解析成实际数值。"""
    if depth > 6:
        return None
    if isinstance(link, bool):
        return None
    if isinstance(link, (int, float)):
        return int(link)
    if isinstance(link, (list, tuple)) and link:
        node = graph.get(str(link[0]))
        if not isinstance(node, dict):
            return None
        cls = node.get("class_type", "")
        inputs = node.get("inputs") or {}
        if cls.startswith(("Primitive", "Int", "Float")):
            value = inputs.get("value")
            return int(value) if isinstance(value, (int, float)) else None
        if "steps" in inputs:
            return resolve_scalar(graph, inputs["steps"], depth + 1)
    return None


def sampler_info(graph):
    """返回 (采样节点数, 总步数)。"""
    total = 0
    count = 0
    for node in (graph or {}).values():
        if not isinstance(node, dict):
            continue
        cls = node.get("class_type", "")
        if not any(cls.startswith(s) for s in SAMPLER):
            continue
        inputs = node.get("inputs") or {}
        if not any(k in inputs for k in ("steps", "sigmas", "sigmas_from_model")):
            continue
        count += 1
        if "steps" in inputs:
            value = resolve_scalar(graph, inputs["steps"])
            if value:
                total += value
            continue
        for key in ("sigmas", "sigmas_from_model"):
            link = inputs.get(key)
            if isinstance(link, (list, tuple)) and link:
                upstream = graph.get(str(link[0]))
                if isinstance(upstream, dict):
                    up_inputs = upstream.get("inputs") or {}
                    if "steps" in up_inputs:
                        value = resolve_scalar(graph, up_inputs["steps"])
                        if value:
                            total += value
    return count, total


def main():
    jobs = fetch("/api/jobs").get("jobs", [])
    hist = fetch("/history")
    print(f"jobs {len(jobs)} 条, history {len(hist)} 条\n")

    rows = []
    header = f"{'作品':<30}{'节点':>5}{'采样节点':>8}{'总步数':>8}{'执行秒':>9}{'秒/步':>8}"
    print(header)
    print("-" * 88)
    for job in jobs:
        start = job.get("execution_start_time")
        end = job.get("execution_end_time")
        if not (start and end):
            continue
        duration = (end - start) / 1000.0
        prompt = (hist.get(job["id"], {}) or {}).get("prompt")
        graph = prompt[2] if isinstance(prompt, list) and len(prompt) > 2 else (
            prompt if isinstance(prompt, dict) else {})
        prefix = ""
        for node in (graph or {}).values():
            if isinstance(node, dict):
                value = (node.get("inputs") or {}).get("filename_prefix")
                if value:
                    prefix = value
                    break
        count, steps = sampler_info(graph)
        per_step = duration / steps if steps else 0
        rows.append({
            "prefix": prefix or job["id"][:10],
            "nodes": len(graph or {}),
            "samplers": count,
            "steps": steps,
            "duration": duration,
            "per_step": per_step,
            "status": job.get("status"),
        })
        print(f"{rows[-1]['prefix']:<30}{rows[-1]['nodes']:>5}{count:>8}{steps:>8}"
              f"{duration:>9.1f}{per_step:>8.2f}")

    good = [r for r in rows if r["steps"] and r["duration"] >= 60]
    if len(good) >= 2:
        pers = [r["per_step"] for r in good]
        print(f"\n秒/步：均值 {statistics.mean(pers):.2f}  中位 {statistics.median(pers):.2f}"
              f"  极差 {max(pers) - min(pers):.2f}")
        print("（极差小 = 耗时确实 ∝ 总步数，算法就能跨工作流迁移）")
    print("\nJSON:", json.dumps(rows, ensure_ascii=False))


if __name__ == "__main__":
    main()
