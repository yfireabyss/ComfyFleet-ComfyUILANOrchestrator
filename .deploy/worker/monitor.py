"""ComfyFleet 监控 worker。

跑在被监控的机器上（本例是 10600 的 Windows），把三样东西收在一起交给上层：

  1. 主机指标   CPU 逐核占用、内存、磁盘、网络、主板与 GPU 温度
  2. GPU 指标   温度、功耗、利用率、显存、风扇（NVML 直读）
  3. 服务状态   ComfyUI 实例（队列 + 执行到哪一步）、speech 语音服务

它本身不存任何历史，只负责「现在的状态」。历史由服务端负责。

启动：
    python monitor.py --port 9760 --comfy 10600-5060ti=http://127.0.0.1:8189 \\
                      --comfy 10600-4070=http://127.0.0.1:8188 \\
                      --speech http://127.0.0.1:8090
"""

import argparse
import json
import os
import sys
import threading
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Windows 控制台默认用 GBK，日志里的中文会变成乱码。强制用 UTF-8。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import collectors  # noqa: E402
from comfy_tracker import ComfyTracker  # noqa: E402

try:
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import JSONResponse, Response
    import uvicorn
except ImportError:  # pragma: no cover
    print("缺少 fastapi / uvicorn：pip install fastapi uvicorn", file=sys.stderr)
    raise


STATE = {
    "name": "",
    "started_at": int(time.time() * 1000),
    "collect_interval": 2.0,
}
TRACKERS = []
SPEECH_URL = ""
HOST_CACHE = {"at": 0.0, "value": None}
GPU_CACHE = {"at": 0.0, "value": None}


def _host_snapshot():
    """主机指标。采集在专用线程里做，这里只读结果。"""
    return HOST_CACHE["value"] or {}


def _gpu_snapshot():
    return GPU_CACHE["value"] or []


def _speech_snapshot():
    """探 speech 服务的健康接口。探不到就报「不可用」，不要让整个采集挂掉。"""
    if not SPEECH_URL:
        return {"enabled": False}
    try:
        req = urllib.request.Request(SPEECH_URL.rstrip("/") + "/health",
                                     headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        data["enabled"] = True
        data["url"] = SPEECH_URL
        return data
    except Exception as exc:
        return {"enabled": True, "url": SPEECH_URL, "status": "down",
                "error": str(exc)[:200]}


def _refresh_loop():
    """后台采集循环。

    所有采集都在这一条线程里做，有两个原因：
    1. psutil 的 cpu_percent 是模块级状态，多线程并发调用会互相干扰
    2. WMI 走 COM，Windows 上必须在初始化过 COM 的线程里用

    所以 API 只读缓存，不做实际采集。
    """
    # WMI 走 COM，Windows 上每个用 COM 的线程都要先初始化一次，
    # 否则在后台线程里查温度会静默返回空。
    try:
        import pythoncom
        pythoncom.CoInitialize()
    except Exception:
        pass

    while True:
        started = time.time()
        try:
            HOST_CACHE["value"] = collectors.collect_host()
            HOST_CACHE["at"] = time.time()
        except Exception as exc:
            print(f"[worker] 主机采集失败: {exc}", flush=True)
        try:
            GPU_CACHE["value"] = collectors.collect_gpus()
            GPU_CACHE["at"] = time.time()
        except Exception as exc:
            print(f"[worker] GPU 采集失败: {exc}", flush=True)
        for tracker in TRACKERS:
            try:
                tracker._refresh_object_info()
                tracker._refresh_stats()
                tracker._refresh_queue()
                tracker._refresh_history()
            except Exception:
                pass
        # 采集本身要花 0.5 秒（CPU 阻塞采样），剩下的时间睡掉
        elapsed = time.time() - started
        time.sleep(max(0.5, STATE["collect_interval"] - elapsed))


app = FastAPI(title="ComfyFleet Monitor Worker", docs_url="/docs")


@app.get("/health")
def health():
    return {
        "ok": True,
        "name": STATE["name"],
        "uptime_s": int(time.time() * 1000 - STATE["started_at"]) // 1000,
        "comfy": len(TRACKERS),
    }


@app.get("/metrics")
def metrics():
    """完整指标。服务端拉这个。"""
    return {
        "at": int(time.time() * 1000),
        "name": STATE["name"],
        "host": _host_snapshot(),
        "gpus": _gpu_snapshot(),
        "comfy": [t.snapshot() for t in TRACKERS],
        "speech": _speech_snapshot(),
    }


@app.get("/metrics/host")
def metrics_host():
    """只要主机与 GPU，不带 ComfyUI。刷新快、代价小。"""
    return {
        "at": int(time.time() * 1000),
        "name": STATE["name"],
        "host": _host_snapshot(),
        "gpus": _gpu_snapshot(),
    }


@app.get("/metrics/comfy")
def metrics_comfy():
    return {"at": int(time.time() * 1000), "comfy": [t.snapshot() for t in TRACKERS]}


def main():
    global SPEECH_URL

    parser = argparse.ArgumentParser(description="ComfyFleet 监控 worker")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=9760)
    parser.add_argument("--name", default=os.environ.get("COMPUTERNAME", "worker"))
    parser.add_argument("--comfy", action="append", default=[],
                        help="ComfyUI 实例，格式 名称=地址，可重复")
    parser.add_argument("--speech", default="", help="speech 服务的地址")
    parser.add_argument("--interval", type=float, default=2.0, help="采集间隔秒数")
    args = parser.parse_args()

    STATE["name"] = args.name
    STATE["collect_interval"] = max(0.5, args.interval)
    SPEECH_URL = args.speech

    for spec in args.comfy:
        name, _, url = spec.partition("=")
        if not url:
            name, url = spec, spec
        tracker = ComfyTracker(name, url)
        tracker.start()
        TRACKERS.append(tracker)
        print(f"[worker] ComfyUI {name} -> {url}", flush=True)

    threading.Thread(target=_refresh_loop, daemon=True).start()

    print(f"[worker] {args.name} 启动，监听 {args.host}:{args.port}", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
