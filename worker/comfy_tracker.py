"""ComfyUI 执行状态与步骤追踪。

ComfyUI 只在 WebSocket 里推送「当前在哪个节点」「采样到第几步」，
HTTP 接口拿不到这些。所以这里连它的 WS，把事件翻译成人能看懂的中文阶段。

节点类型 → 阶段 的映射表
------------------------
ComfyUI 的 class_type 是英文的（KSampler、VAEDecode、LoadImage……），
直接显示给用户没有意义。这里按业务含义归类：

    加载模型   加载 checkpoint / UNet / VAE / CLIP
    加载输入   读图片、视频、音频
    编码提示词 CLIPTextEncode
    采样       KSampler 真正在算的阶段，最耗时
    VAE 解码   把潜空间解码成像素
    保存       写文件
    控制项     ControlNet / IPAdapter 之类
"""

import json
import threading
import time
import urllib.request

try:
    import websocket  # websocket-client
except ImportError:  # pragma: no cover
    websocket = None


def _log(message):
    try:
        import sys
        print(f"[comfy:{name_hint}] {message}", file=sys.stdout, flush=True)
    except Exception:
        pass


# _log 在类外用不到实例名，这里用一个模块级变量记下最近一次的实例名
name_hint = "?"


def _set_hint(value):
    global name_hint
    name_hint = value


# class_type → 中文阶段。按「先命中先算」处理，所以更具体的写在前面。
PHASE_RULES = [
    (("SaveImage", "SaveAnimated", "SaveVideo", "VideoCombine", "SaveAudio",
      "PreviewImage", "SaveAnimatedWEBP", "SaveAnimatedPNG"), "保存输出"),
    (("VAEDecode", "VAEDecodeTiled"), "VAE 解码"),
    (("KSampler", "SamplerCustom", "KSamplerAdvanced", "KSamplerSelect",
      "SamplerCustomAdvanced"), "采样"),
    (("CheckpointLoader", "UNETLoader", "VAELoader", "CLIPLoader", "DualCLIPLoader",
      "TripleCLIPLoader", "ImageOnlyCheckpointLoader", "LoraLoader",
      "LoraLoaderModelOnly", "UNETLoaderGGUF"), "加载模型"),
    (("LoadImage", "LoadImageMask", "LoadImageOutput", "LoadVideo", "LoadAudio",
      "LoadVideoInput", "VHS_LoadVideo", "VHS_LoadAudio"), "加载输入"),
    (("CLIPTextEncode", "CLIPTextEncodeSDXL", "BNK_CLIPTextEncode",
      "TextEncodeQwenImageEdit", "TextEncodeQwenImageEditPlus"), "编码提示词"),
    (("ControlNet", "IPAdapter", "T2IAdapter", "InstantID", "Redux"), "控制项"),
    (("Face", "ReActor", "InstantIDApply"), "人脸处理"),
    (("RIFE", "Video", "VHS_"), "视频处理"),
]

# 采样阶段的补充信息：第几步 / 共几步
SAMPLER_CLASSES = ("KSampler", "SamplerCustom", "KSamplerAdvanced", "KSamplerSelect",
                   "SamplerCustomAdvanced")


def phase_for(class_type):
    """class_type → 中文阶段名。认不出来就返回英文原名，总比空着强。"""
    if not class_type:
        return "执行中"
    for keys, label in PHASE_RULES:
        for key in keys:
            if class_type == key or class_type.startswith(key):
                return label
    return class_type


class ComfyTracker:
    """跟踪一个 ComfyUI 实例的执行状态。

    一个实例一条线程，负责：
    - 维持 WebSocket 连接（断了自动重连）
    - 记住当前在跑哪个 prompt、哪个节点、采样到第几步
    - 定期拉 /queue 和 /history 拿队列与最近完成的任务
    """

    def __init__(self, name, base_url, client_id=None):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id or f"comfyfleet-worker-{name}"
        self.lock = threading.Lock()
        self.stop_flag = False

        # 节点 id → class_type 的映射，来自 /object_info
        self.node_types = {}
        self.object_info_at = 0.0

        # 当前执行状态
        self.current = None      # {prompt_id, node, class_type, phase, step, steps, percent, since}
        self.queue_running = []
        self.queue_pending = []
        self.recent = []         # 最近完成的任务
        self.online = False
        self.error = ""
        self.version = ""
        self.gpu = ""

        self._thread = None
        self._ws = None

    # ------------------------------------------------------------------ HTTP

    def _get(self, path, timeout=6):
        url = self.base_url + path
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    def _refresh_object_info(self):
        """节点类型映射。每 10 分钟刷新一次就够 —— 工作流结构很少变。"""
        now = time.time()
        if now - self.object_info_at < 600 and self.node_types:
            return
        try:
            info = self._get("/object_info", timeout=12)
        except Exception:
            return
        mapping = {}
        for class_type, spec in info.items():
            if isinstance(spec, dict):
                # /object_info 的键是 class_type，值里有 class_type 字段
                mapping[class_type] = spec.get("class_type", class_type)
        if mapping:
            self.node_types = mapping
            self.object_info_at = now

    def _refresh_queue(self):
        """拉队列状态。"""
        try:
            data = self._get("/queue", timeout=6)
        except Exception as exc:
            self.online = False
            self.error = str(exc)[:200]
            return

        self.online = True
        self.error = ""
        self.queue_running = self._parse_queue(data.get("queue_running"))
        self.queue_pending = self._parse_queue(data.get("queue_pending"))

    @staticmethod
    def _parse_queue(entries):
        out = []
        for entry in entries or []:
            if not isinstance(entry, list) or len(entry) < 2:
                continue
            out.append({"prompt_id": str(entry[1]), "number": entry[0]})
        return out

    def _refresh_stats(self):
        """版本和显卡信息。"""
        try:
            data = self._get("/system_stats", timeout=6)
        except Exception:
            return
        system = data.get("system", {})
        self.version = system.get("comfyui_version", "")
        devices = data.get("devices") or []
        if devices:
            self.gpu = str(devices[0].get("name", ""))[:80]

    def _refresh_history(self):
        """最近完成的任务。"""
        try:
            data = self._get("/history?max_items=10", timeout=8)
        except Exception:
            return
        out = []
        for prompt_id, entry in (data or {}).items():
            status = (entry.get("status") or {})
            completed = status.get("completed") or {}
            outputs = entry.get("outputs") or {}
            files = []
            for node_out in outputs.values():
                for kind in ("images", "gifs", "videos", "audio"):
                    for item in node_out.get(kind) or []:
                        if isinstance(item, dict) and item.get("filename"):
                            files.append(item["filename"])
            out.append({
                "prompt_id": prompt_id,
                "files": files[:4],
                "file_count": len(files),
                "completed": completed.get("completed") or None,
            })
        out.sort(key=lambda x: x.get("completed") or 0, reverse=True)
        self.recent = out[:8]

    # --------------------------------------------------------------- WebSocket

    def _ws_loop(self):
        """维持 WebSocket 连接，接收执行事件。"""
        if websocket is None:
            return
        ws_url = self.base_url.replace("http://", "ws://").replace("https://", "wss://")
        ws_url += f"/ws?clientId={self.client_id}"
        _set_hint(self.name)
        attempt = 0
        while not self.stop_flag:
            try:
                def on_open(_ws):
                    _log("WebSocket 已连接")
                    globals()['_ws_open'] = True

                def on_error(_ws, err):
                    _log(f"WebSocket 错误: {str(err)[:150]}")

                def on_close(_ws, code, msg):
                    _log(f"WebSocket 断开 code={code} {str(msg)[:100]}")

                self._ws = websocket.WebSocketApp(
                    ws_url,
                    on_message=self._on_message,
                    on_error=on_error,
                    on_close=on_close,
                    on_open=on_open,
                )
                self._ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:
                _log(f"WebSocket 异常: {str(exc)[:150]}")
            attempt += 1
            if attempt <= 3 or attempt % 20 == 0:
                _log(f"第 {attempt} 次重连")
            time.sleep(3)

    def _on_message(self, _ws, raw):
        try:
            msg = json.loads(raw)
        except Exception:
            return
        kind = msg.get("type")
        data = msg.get("data") or {}

        if kind in ("execution_start", "execution_success", "execution_error", "progress"):
            if kind == "progress":
                # progress 事件很密集，只在前几条打
                if not getattr(self, "_logged_progress", 0) < 2:
                    self._logged_progress = getattr(self, "_logged_progress", 0) + 1
                    _log(f"progress 事件 node={data.get('node')} {data.get('value')}/{data.get('max')}")
            else:
                _log(f"{kind} node={data.get('node')} prompt={str(data.get('prompt_id'))[:8]}")

        if kind == "execution_start":
            prompt_id = data.get("prompt_id")
            with self.lock:
                self.current = {
                    "prompt_id": prompt_id,
                    "node": None,
                    "class_type": "",
                    "phase": "准备中",
                    "step": None,
                    "steps": None,
                    "percent": None,
                    "since": int(time.time() * 1000),
                }

        elif kind == "executing":
            prompt_id = data.get("prompt_id")
            node = data.get("node")
            with self.lock:
                if self.current is None or (prompt_id and self.current.get("prompt_id") != prompt_id):
                    if node is None:
                        self.current = None
                        return
                    self.current = {
                        "prompt_id": prompt_id,
                        "node": node,
                        "class_type": "",
                        "phase": "准备中",
                        "step": None,
                        "steps": None,
                        "percent": None,
                        "since": int(time.time() * 1000),
                    }
                if node is None:
                    # node 为 null 表示这个 prompt 跑完了
                    self.current = None
                else:
                    class_type = self.node_types.get(str(node), "")
                    self.current["node"] = node
                    self.current["class_type"] = class_type
                    self.current["phase"] = phase_for(class_type)

        elif kind == "progress":
            value = data.get("value")
            maximum = data.get("max")
            node = data.get("node")
            with self.lock:
                if self.current is None:
                    return
                if maximum:
                    self.current["step"] = value
                    self.current["steps"] = maximum
                    self.current["percent"] = round((value / maximum) * 100, 1)
                if node is not None:
                    class_type = self.node_types.get(str(node), "")
                    if class_type:
                        self.current["class_type"] = class_type
                        self.current["phase"] = phase_for(class_type)

        elif kind == "execution_error":
            with self.lock:
                self.current = None

        elif kind == "execution_success":
            with self.lock:
                self.current = None

    # ------------------------------------------------------------------ 生命周期

    def start(self):
        self._thread = threading.Thread(target=self._ws_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self.stop_flag = True

    def snapshot(self):
        """给上层看的一份。"""
        with self.lock:
            current = dict(self.current) if self.current else None
        if current:
            current["elapsed_s"] = int((time.time() * 1000 - current["since"]) / 1000)
            current["class_type"] = current.get("class_type") or ""
        return {
            "name": self.name,
            "url": self.base_url,
            "online": self.online,
            "error": self.error,
            "version": self.version,
            "gpu": self.gpu,
            "current": current,
            "queue_running": list(self.queue_running),
            "queue_pending": list(self.queue_pending),
            "recent": list(self.recent),
        }
