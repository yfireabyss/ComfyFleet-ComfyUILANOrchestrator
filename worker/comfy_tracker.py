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


def _log(message, tag="?"):
    try:
        import sys
        print(f"[comfy:{tag}] {message}", file=sys.stdout, flush=True)
    except Exception:
        pass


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

        # ── 预计完成时间（ETA）需要的东西 ──
        self.graph = {}          # 当前任务的 prompt 图：节点 id → {class_type}
        self.graph_nodes = 0     # 总节点数
        self.nodes_done = 0      # 已完成的节点数
        self.sampling_start = 0  # 采样阶段开始的时刻
        self.task_start = 0      # 任务开始的时刻
        self.fingerprint = ""    # 工作流指纹，用来查历史同类任务的耗时
        # 历史：指纹 → 最近的耗时记录，用来校正预测
        self.history = {}
        # 每个 prompt 第一次在队列里出现的时刻。worker 中途启动时，
        # 正在跑的任务是「没见过开头」的，只能用它出现的时间估已用时长。
        self.first_seen = {}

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

        # 运行中的任务，队列里带着完整的 prompt 图 —— 靠它知道总共多少节点、
        # 哪些是采样节点，才能预测还要多久。
        running_raw = data.get("queue_running") or []
        # 记下每个任务第一次被看到的时间
        now_ms = int(time.time() * 1000)
        for entry in running_raw + (data.get("queue_pending") or []):
            if isinstance(entry, list) and len(entry) > 1:
                self.first_seen.setdefault(str(entry[1]), now_ms)
        if running_raw and isinstance(running_raw[0], list) and len(running_raw[0]) > 2:
            graph = running_raw[0][2]
            if isinstance(graph, dict) and graph and graph != self.graph:
                self.graph = graph
                self.graph_nodes = len(graph)
                self.fingerprint = self._fingerprint(graph)
                if not self.task_start:
                    # 队列里有任务但我们没看到 execution_start（worker 中途启动的）
                    self.task_start = int(time.time() * 1000)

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
        attempt = 0
        while not self.stop_flag:
            try:
                def on_open(_ws):
                    _log("WebSocket 已连接", self.name)
                    globals()['_ws_open'] = True

                def on_error(_ws, err):
                    _log(f"WebSocket 错误: {str(err)[:150]}", self.name)

                def on_close(_ws, code, msg):
                    _log(f"WebSocket 断开 code={code} {str(msg)[:100]}", self.name)

                self._ws = websocket.WebSocketApp(
                    ws_url,
                    on_message=self._on_message,
                    on_error=on_error,
                    on_close=on_close,
                    on_open=on_open,
                )
                self._ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:
                _log(f"WebSocket 异常: {str(exc)[:150]}", self.name)
            attempt += 1
            if attempt <= 3 or attempt % 20 == 0:
                _log(f"第 {attempt} 次重连", self.name)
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
                    _log(f"progress node={data.get('node')} {data.get('value')}/{data.get('max')}", self.name)
            else:
                _log(f"{kind} node={data.get('node')} prompt={str(data.get('prompt_id'))[:8]}", self.name)

        if kind == "execution_start":
            prompt_id = data.get("prompt_id")
            with self.lock:
                self.task_start = int(time.time() * 1000)
                self.sampling_start = 0
                self.nodes_done = 0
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
                    # 节点 id → class_type 要从 prompt 图里查。
                    # /object_info 的键是 class_type 本身，不是节点 id，用它查不到。
                    class_type = self._class_of(node)
                    # 换节点 = 上一个节点跑完了
                    previous = self.current.get("node")
                    if previous is not None and previous != node:
                        self.nodes_done += 1
                    self.current["node"] = node
                    self.current["class_type"] = class_type
                    self.current["phase"] = phase_for(class_type)
                    # 第一次进入采样节点，记下采样开始的时刻
                    if not self.sampling_start and any(
                            class_type.startswith(s) for s in SAMPLER_CLASSES):
                        self.sampling_start = int(time.time() * 1000)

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
                    if not self.sampling_start:
                        self.sampling_start = int(time.time() * 1000)
                if node is not None:
                    class_type = self._class_of(node)
                    if class_type:
                        self.current["class_type"] = class_type
                        self.current["phase"] = phase_for(class_type)

        elif kind == "execution_error":
            with self.lock:
                self.current = None
                self.task_start = 0

        elif kind == "execution_success":
            with self.lock:
                self._finish_history()
                self.current = None

    # ------------------------------------------------------------------ ETA

    def _class_of(self, node_id):
        """节点 id → class_type。

        来源是当前任务的 prompt 图（从 /queue 拿到的）。
        /object_info 的键是 class_type 本身，不是节点 id，靠它查节点类型是查不到的。
        """
        node = self.graph.get(str(node_id))
        if isinstance(node, dict):
            return node.get("class_type", "")
        return ""

    @staticmethod
    def _fingerprint(graph):
        """工作流指纹：节点 id 与 class_type 的组合，用来识别「同一个工作流」。"""
        parts = []
        for node_id, node in sorted(graph.items()):
            if isinstance(node, dict):
                parts.append(f"{node_id}:{node.get('class_type', '')}")
        return "|".join(parts)[:400]

    def _sampler_count(self):
        """图里有几个采样节点。"""
        count = 0
        for node in self.graph.values():
            if not isinstance(node, dict):
                continue
            cls = node.get("class_type", "")
            if any(cls.startswith(s) for s in SAMPLER_CLASSES):
                count += 1
        return count

    def _history_for(self):
        """当前工作流的历史耗时记录。"""
        return self.history.get(self.fingerprint, [])

    def _record_history(self, duration_s, sampling_share, avg_node_s):
        """任务完成后记一笔，下次同工作流好做参考。"""
        if not self.fingerprint or duration_s <= 0:
            return
        records = self.history.setdefault(self.fingerprint, [])
        records.append({
            "duration": round(duration_s, 1),
            "sampling_share": round(sampling_share, 3),
            "avg_node": round(avg_node_s, 2),
            "at": int(time.time() * 1000),
        })
        # 只留最近 20 条
        while len(records) > 20:
            records.pop(0)

    def _finish_history(self):
        """任务结束时记一笔历史，供下次预测参考。"""
        if not self.task_start or not self.fingerprint:
            return
        duration = (int(time.time() * 1000) - self.task_start) / 1000.0
        sampling = 0.0
        if self.sampling_start:
            sampling = (int(time.time() * 1000) - self.sampling_start) / 1000.0
        share = min(0.98, max(0.1, sampling / duration)) if duration > 0 else 0.75
        avg_node = duration / max(1, self.nodes_done) if self.nodes_done else 0
        self._record_history(duration, share, avg_node)
        self.task_start = 0
        self.sampling_start = 0
        self.nodes_done = 0

    def estimate_eta(self):
        """预测当前任务还要多久。

        三种算法，按可靠程度排：

        1. **正在采样**：采样速度是可测的（步/秒），用速度算剩余采样时间，
           再按历史里「采样占总时间的比例」推算采样之后的收尾时间。最准。
        2. **在加载模型这类短阶段**：用平均每节点耗时 × 剩余节点数。
        3. **刚开头**：什么都不准，就用历史同类任务的总耗时当参考。

        返回 {eta_s, confidence, basis, remaining_nodes, rate}。
        """
        now = int(time.time() * 1000)
        cur = self.current
        # 没有正在执行的任务就不显示预测
        if cur is None and not self.queue_running:
            return None
        # 任务起点：优先用 execution_start 的时刻；没有就用第一次在队列里看到的时刻
        task_start = self.task_start
        if not task_start and cur:
            task_start = self.first_seen.get(cur.get("prompt_id", ""), 0)
        if not task_start and self.graph:
            # 兜底：取当前运行任务里最早被看到的那个
            starts = [t for pid, t in self.first_seen.items()]
            task_start = min(starts) if starts else 0
        if not task_start:
            return None

        elapsed_s = (now - task_start) / 1000.0
        total_nodes = self.graph_nodes or 0
        remaining_nodes = max(0, total_nodes - self.nodes_done)
        records = self._history_for()

        # ── 1. 正在采样：按采样速度算 ──
        step = cur.get("step") if cur else None
        steps = cur.get("steps") if cur else None
        if step and steps and self.sampling_start:
            sampling_elapsed = (now - self.sampling_start) / 1000.0
            if sampling_elapsed > 0.5 and step > 0:
                rate = step / sampling_elapsed           # 步/秒
                sampling_left = max(0, (steps - step) / rate)
                # 采样占整个任务的比例：同类工作流的历史说了算，没有就按 0.75 估
                share = 0.75
                if records:
                    share = sum(r["sampling_share"] for r in records) / len(records)
                # 已经花掉的非采样时间，按同样比例推算收尾还要多久
                non_sampling_elapsed = max(0.0, elapsed_s - sampling_elapsed)
                post_left = non_sampling_elapsed * (1 - share) / max(share, 0.1)
                eta = sampling_left + post_left
                return {
                    "eta_s": int(eta),
                    "confidence": "high" if records else "medium",
                    "basis": "按采样速度推算",
                    "remaining_nodes": remaining_nodes,
                    "rate": round(rate, 2),
                    "step": step,
                    "steps": steps,
                    "elapsed_s": int(elapsed_s),
                }

        # ── 2. 平均每节点耗时 × 剩余节点 ──
        avg_node = None
        if records:
            avg_node = sum(r["avg_node"] for r in records) / len(records)
        elif self.nodes_done > 0:
            avg_node = elapsed_s / self.nodes_done

        # 没节点进度时，如果知道采样进度，至少能按采样占的比例估
        if avg_node and remaining_nodes > 0:
            return {
                "eta_s": int(avg_node * remaining_nodes),
                "confidence": "medium" if records else "low",
                "basis": "按平均每节点耗时推算",
                "remaining_nodes": remaining_nodes,
                "rate": None,
                "elapsed_s": int(elapsed_s),
            }

        # ── 3. 历史同类任务的总耗时 ──
        if records:
            avg_total = sum(r["duration"] for r in records) / len(records)
            return {
                "eta_s": int(avg_total - elapsed_s),
                "confidence": "low",
                "basis": "按同类工作流历史耗时",
                "remaining_nodes": remaining_nodes,
                "rate": None,
                "elapsed_s": int(elapsed_s),
            }

        return {
            "eta_s": None,
            "confidence": "none",
            "basis": "刚开始，还算不出来",
            "remaining_nodes": remaining_nodes,
            "rate": None,
            "elapsed_s": int(elapsed_s),
        }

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
            "eta": self.estimate_eta(),
            "total_nodes": self.graph_nodes,
            "nodes_done": self.nodes_done,
            "queue_running": list(self.queue_running),
            "queue_pending": list(self.queue_pending),
            "recent": list(self.recent),
        }
