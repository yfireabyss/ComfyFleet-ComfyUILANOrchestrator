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

    def __init__(self, name, base_url, client_id=None, on_task_done=None):
        self.name = name
        # 任务完成回调：用来把完整档案落盘
        self.on_task_done = on_task_done or (lambda record: None)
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

        # ── 阶段级耗时统计 ──
        # 每个 prompt 一次执行的完整时间线，是 ETA 精确估算与任务留档的基础。
        #   timeline  节点级：{node, class_type, phase, start, end, duration_s}
        #   step_times 采样步级：每个采样步的时间戳，用来算「每步多久」
        self.timeline = []          # 当前执行中的节点时间线
        self.step_times = []        # 当前执行中的采样步时间戳 [{step, at}]
        self.task_graph = {}        # 当前任务的 prompt 图快照（任务结束后图就没了）
        self.task_fingerprint = ""

        # 每个 prompt 第一次在队列里出现的时刻。worker 中途启动时，
        # 正在跑的任务是「没见过开头」的，只能用它出现的时间估已用时长。
        self.first_seen = {}
        self._last_prompt_id = ""
        # 任务执行期间采到的主机指标，任务结束时一起存档
        self._host_samples = []
        self._last_sample_at = 0
        # 轮询兜底用
        self._poll_node_index = 0
        self._poll_phase_start = 0
        self._poll_sampling_start = 0
        self._tracked_prompt_id = ""   # 当前跟踪的是哪个 prompt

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
        prev_running = list(self.queue_running)
        self.queue_running = self._parse_queue(data.get("queue_running"))
        self.queue_pending = self._parse_queue(data.get("queue_pending"))

        # 之前在跑、现在不在了 → 任务结束了。
        # WS 的 execution_success 只发给提交者，外部提交的任务收不到，
        # 所以这里靠队列变化来判断结束，落档案。
        if prev_running and not self.queue_running and self.task_start:
            done = self.build_task_record(self._host_samples)
            self._finish_history()
            try:
                self.on_task_done(done)
            except Exception as exc:
                _log(f"任务档案处理失败: {exc}", self.name)
            self.task_start = 0
            self.sampling_start = 0
            self.nodes_done = 0
            self.timeline = []
            self.step_times = []
            self.task_graph = {}
            self._host_samples = []
            self._poll_node_index = 0
            self._poll_phase_start = 0
            self._poll_sampling_start = 0
            self._tracked_prompt_id = ""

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
            prompt_id = str(running_raw[0][1]) if len(running_raw[0]) > 1 else ""
            # 判断是不是新任务：**要靠 prompt_id，不能靠图的内容**。
            # 同一个工作流跑第二次时图完全一样，dict 比较按内容，
            # graph != self.graph 会是 False，新任务就被漏掉了。
            is_new = prompt_id and prompt_id != self._tracked_prompt_id
            if isinstance(graph, dict) and graph:
                self.graph = graph
                self.graph_nodes = len(graph)
                self.fingerprint = self._fingerprint(graph)
            if is_new or (not self.task_start and prompt_id):
                # 新任务开始（或者 worker 中途启动，第一次看到队列里有东西）
                self._tracked_prompt_id = prompt_id
                self.task_start = int(time.time() * 1000)
                self.task_graph = dict(self.graph)
                self.task_fingerprint = self.fingerprint
                self._last_prompt_id = prompt_id
                self.timeline = []
                self.step_times = []
                self.nodes_done = 0
                self._host_samples = []
                self._last_sample_at = 0
                # 不知道当前在哪个节点，从头开始按节点序估算
                self._poll_node_index = 0
                self._poll_phase_start = 0
                self._poll_sampling_start = 0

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
            if not isinstance(entry, dict):
                continue
            status = entry.get("status") or {}
            # status.completed 在 ComfyUI 0.46 里是布尔值，完成时刻要从
            # messages 最后一条的 timestamp 里取
            raw_completed = status.get("completed")
            done_at = None
            if isinstance(raw_completed, dict):
                done_at = raw_completed.get("completed")
            elif raw_completed:
                messages = status.get("messages")
                if isinstance(messages, list) and messages:
                    last = messages[-1]
                    if isinstance(last, list) and len(last) > 1 and isinstance(last[1], dict):
                        done_at = last[1].get("timestamp")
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
                "completed": done_at,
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
        try:
            self._handle(msg)
        except Exception as exc:
            # websocket 库会把回调里的异常吞掉，不接住就什么都看不到
            import traceback
            _log(f"处理消息出错: {exc}\n{traceback.format_exc()[:600]}", self.name)

    def _handle(self, msg):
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
                self.timeline = []
                self.step_times = []
                self.task_graph = dict(self.graph)
                self.task_fingerprint = self.fingerprint
                self._last_prompt_id = prompt_id or ""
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
                    self._close_last_node(int(time.time() * 1000))
                    self.current = None
                else:
                    # 节点 id → class_type 要从 prompt 图里查。
                    # /object_info 的键是 class_type 本身，不是节点 id，用它查不到。
                    class_type = self._class_of(node)
                    # 换节点 = 上一个节点跑完了
                    previous = self.current.get("node")
                    if previous is not None and previous != node:
                        self._close_last_node(int(time.time() * 1000))
                        self.nodes_done += 1
                    # 新节点开始，记进时间线
                    self.timeline.append({
                        "node": str(node),
                        "class_type": class_type,
                        "phase": phase_for(class_type),
                        "start": int(time.time() * 1000),
                        "end": None,
                        "duration_s": None,
                    })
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
                    # 采样步的时间戳：走到第 2 步就能算出「每步多久」，
                    # 这是 ETA 精确估算的关键
                    if not self.step_times or self.step_times[-1]["step"] != value:
                        self.step_times.append({"step": value, "at": int(time.time() * 1000)})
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
                record = self.build_task_record(self._host_samples)
                self._finish_history()
                self.current = None
            # 档案落盘在锁外做，别卡住事件处理
            try:
                self.on_task_done(record)
            except Exception as exc:
                _log(f"任务档案处理失败: {exc}", self.name)

    # ------------------------------------------------------------------ ETA

    def sample_host(self, host, gpus, at):
        """任务执行期间，每隔一会儿记一帧主机指标，任务结束时一起存档。

        这样事后能回看：这个任务跑的时候机器是什么状态、显存占多少、CPU 多少。
        同时用 GPU 活跃度判断「当前是不是在采样」—— 外部提交的任务收不到
        WS 执行事件，只能靠这个信号推断阶段。
        """
        if not self.task_start:
            return
        # 每 2 秒一帧，够看趋势又不会太多
        if at - self._last_sample_at < 2000:
            return
        self._last_sample_at = at
        sample = {"at": at}
        cpu = (host or {}).get("cpu") or {}
        mem = (host or {}).get("memory") or {}
        sample["cpu"] = cpu.get("total")
        sample["mem"] = mem.get("percent")
        sample["temp"] = ((host or {}).get("temps") or {}).get("max_c")
        max_util = 0
        for i, g in enumerate(gpus or []):
            sample[f"g{i}Temp"] = g.get("temp_c")
            sample[f"g{i}Util"] = g.get("util_pct")
            sample[f"g{i}Mem"] = g.get("mem_pct")
            sample[f"g{i}Power"] = g.get("power_w")
            max_util = max(max_util, g.get("util_pct") or 0)
        sample["gpuMax"] = max_util
        self._host_samples.append(sample)
        # 一个任务最多留 2000 帧，防止超长任务把内存吃满
        if len(self._host_samples) > 2000:
            self._host_samples = self._host_samples[-2000:]

    def _infer_phases_from_samples(self):
        """没有节点级时间线时，用 GPU 活跃度推断阶段耗时。

        采样阶段 GPU 一定在满载干活（利用率 > 30%），加载模型、解码这些阶段
        GPU 相对闲（< 30%）。所以按这个阈值把任务时间切成两段：
        「采样」与「其他阶段」。

        不如 WS 事件精确，但不需要任何历史就能出统计。
        """
        samples = self._host_samples
        if len(samples) < 2:
            return {}
        sampling_s = 0.0
        other_s = 0.0
        for i in range(1, len(samples)):
            gap = (samples[i]["at"] - samples[i - 1]["at"]) / 1000.0
            util = samples[i].get("gpuMax") or 0
            if util >= 30:
                sampling_s += gap
            else:
                other_s += gap
        phases = {}
        if sampling_s > 0:
            phases["采样"] = {"count": 1, "total_s": round(sampling_s, 3), "avg_s": round(sampling_s, 3)}
        if other_s > 0:
            phases["其他阶段"] = {"count": 1, "total_s": round(other_s, 3), "avg_s": round(other_s, 3)}
        return phases

    # ------------------------------------------------------- 轮询兜底追踪

    def poll_advance(self, now=None):
        """没有 WS 事件时的兜底推进。

        ComfyUI 只把执行事件推给「提交这个 prompt 的那个 client_id」。
        别人提交的任务我们收不到事件 —— 但队列里能看到它在跑。

        这时用两个信号推断进度：
        1. **GPU 活跃度**：采样阶段 GPU 一定在跑，利用率会明显高于空闲
        2. **历史阶段耗时**：按阶段顺序，用历史平均时长往后推

        精度不如 WS 事件，但比什么都不显示强，而且随着历史积累会越来越准。
        """
        if self.current is not None:
            return  # WS 已经在跟了，不插手
        if not self.queue_running or not self.task_start:
            return

        now = now or int(time.time() * 1000)
        graph = self.task_graph or self.graph
        if not graph:
            return

        # 按节点 id 排序，得到一个稳定的执行顺序
        node_ids = sorted(graph.keys(), key=lambda k: (len(str(k)), str(k)))
        if self._poll_node_index >= len(node_ids):
            return

        current_id = node_ids[self._poll_node_index]
        node = graph.get(current_id)
        if not isinstance(node, dict):
            self._poll_node_index += 1
            return
        class_type = node.get("class_type", "")
        phase = phase_for(class_type)

        # 用最近的 GPU 活跃度判断当前是不是在采样
        gpu_busy = self._recent_gpu_busy()
        if gpu_busy is None:
            # 还没有足够的样本，先显示「执行中」
            if self.current is None:
                self.current = {
                    "prompt_id": self._last_prompt_id,
                    "node": current_id,
                    "class_type": class_type,
                    "phase": phase,
                    "step": None, "steps": None, "percent": None,
                    "since": self.task_start,
                    "estimated": True,
                }
            return

        # GPU 在满载 → 采样阶段
        sampling = gpu_busy >= 30
        shown_phase = "采样" if sampling else phase
        if not self._poll_phase_start:
            self._poll_phase_start = now

        # 采样阶段在推进的话，把百分比算出来
        percent = None
        if sampling:
            started = self._poll_sampling_start or self._poll_phase_start
            self._poll_sampling_start = self._poll_sampling_start or now
            expected = (self._phase_stats(self._history_for()).get("采样") or {}).get("avg_s")
            if expected:
                percent = min(99, round(((now - started) / 1000.0 / expected) * 100, 1))

        if self.current is None or self.current.get("phase") != shown_phase:
            self.current = {
                "prompt_id": self._last_prompt_id,
                "node": current_id,
                "class_type": class_type if not sampling else "KSampler",
                "phase": shown_phase,
                "step": None,
                "steps": None,
                "percent": percent,
                "since": self._poll_phase_start,
                "estimated": True,
            }
        elif percent is not None:
            self.current["percent"] = percent
            self.current["phase"] = shown_phase

    def _recent_gpu_busy(self):
        """最近几帧的 GPU 最高利用率。样本不够时返回 None。"""
        if len(self._host_samples) < 2:
            return None
        recent = self._host_samples[-3:]
        values = [s.get("gpuMax") for s in recent if s.get("gpuMax") is not None]
        if not values:
            return None
        return max(values)

    def _poll_phase_offset(self):
        """当前阶段已经过去的秒数（按历史均值累加前面阶段的时长）。"""
        records = self._history_for()
        stats = self._phase_stats(records)
        total = 0.0
        graph = self.task_graph or self.graph
        node_ids = sorted(graph.keys(), key=lambda k: (len(str(k)), str(k)))
        for nid in node_ids[:self._poll_node_index]:
            node = graph.get(nid)
            if not isinstance(node, dict):
                continue
            phase = phase_for(node.get("class_type", ""))
            total += (stats.get(phase) or {}).get("avg_s") or 0
        return total

    def _timeline_append(self, node_id, class_type, phase, start, end):
        self.timeline.append({
            "node": str(node_id),
            "class_type": class_type,
            "phase": phase,
            "start": start,
            "end": end,
            "duration_s": round((end - start) / 1000.0, 3),
        })

    def _close_last_node(self, at):
        """闭合时间线里最后一个还没结束的节点。"""
        if not self.timeline:
            return
        last = self.timeline[-1]
        if last.get("end") is None:
            last["end"] = at
            last["duration_s"] = round((at - last["start"]) / 1000.0, 3)

    # ---------------------------------------------------------- 阶段耗时统计

    @staticmethod
    def phase_summary(timeline, step_times):
        """把节点时间线汇总成「各阶段花了多久」。

        采样阶段额外算「每步多久」—— 走到第 2 步就能定出来，
        这是 ETA 精确估算的根据。
        """
        phases = {}
        for node in timeline:
            phase = node.get("phase") or "未知"
            duration = node.get("duration_s")
            if duration is None:
                continue
            entry = phases.setdefault(phase, {"count": 0, "total_s": 0.0})
            entry["count"] += 1
            entry["total_s"] = round(entry["total_s"] + duration, 3)

        if step_times and len(step_times) >= 2:
            first = step_times[0]
            last = step_times[-1]
            span_steps = last["step"] - first["step"]
            if span_steps > 0:
                span_s = (last["at"] - first["at"]) / 1000.0
                entry = phases.setdefault("采样", {"count": 0, "total_s": 0.0})
                entry["steps"] = last["step"]
                entry["avg_step_s"] = round(span_s / span_steps, 3)

        for entry in phases.values():
            if entry["count"]:
                entry["avg_s"] = round(entry["total_s"] / entry["count"], 3)
        return phases

    def build_task_record(self, host_samples=None):
        """组装一个任务的完整档案。

        内容：工作流指纹、每个节点的起止时间、每个采样步的时间戳、
        各阶段耗时汇总，以及任务期间的主机指标采样。
        落盘后永久保存，不删。
        """
        timeline = []
        for node in self.timeline:
            item = dict(node)
            if item.get("duration_s") is not None:
                item["duration_s"] = round(item["duration_s"], 3)
            timeline.append(item)

        duration = round((int(time.time() * 1000) - self.task_start) / 1000.0, 3) if self.task_start else 0.0
        phases = self.phase_summary(timeline, self.step_times)
        if not phases:
            # 没有节点级时间线（外部提交的任务收不到 WS 事件）
            # 用 GPU 活跃度推断出粗略的阶段划分
            phases = self._infer_phases_from_samples()

        return {
            "prompt_id": (self.current or {}).get("prompt_id") or self._last_prompt_id,
            "instance": self.name,
            "fingerprint": self.task_fingerprint,
            "started_at": self.task_start,
            "finished_at": int(time.time() * 1000),
            "duration_s": duration,
            "total_nodes": len(self.task_graph) or self.graph_nodes,
            "nodes_done": self.nodes_done,
            "timeline": timeline,
            "step_times": list(self.step_times),
            "phases": phases,
            "host_samples": host_samples or [],
        }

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

    def _record_history(self, duration_s, sampling_share, avg_node_s, phases=None, nodes=0):
        """任务完成后记一笔，下次同工作流好做参考。

        存的是「各阶段花了多久」和「采样每步多久」，
        ETA 逐段估算时直接用这些历史均值。
        """
        if not self.fingerprint or duration_s <= 0:
            return
        records = self.history.setdefault(self.fingerprint, [])
        records.append({
            "duration": round(duration_s, 1),
            "sampling_share": round(sampling_share, 3),
            "avg_node": round(avg_node_s, 2),
            "phases": phases or {},
            "nodes": nodes,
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
        phases = self.phase_summary(self.timeline, self.step_times)
        self._record_history(duration, share, avg_node, phases, len(self.timeline))
        self.task_start = 0
        self.sampling_start = 0
        self.nodes_done = 0

    def estimate_eta(self):
        """预测当前任务还要多久。

        **按阶段逐段算**，不是简单的线性外推：

        1. 当前阶段
           - 正在采样：步速是可测的。走到第 2 步就能算出「每步多久」，
             剩余步数 × 步速 = 采样阶段的剩余时间
           - 其他阶段（加载模型、VAE 解码…）：用历史里该阶段的平均时长
        2. 后续阶段
           从 prompt 图算出还没跑的节点，按阶段分组，
           每个阶段用历史平均时长 × 该阶段的节点数
        3. 历史里没有的阶段：用全局平均节点时长兜底

        返回 {eta_s, confidence, basis, remaining_nodes, rate, breakdown}。
        breakdown 列出每一段的预估，界面上可以展开看依据。
        """
        if not self.current and not self.queue_running:
            return None

        now = int(time.time() * 1000)
        cur = self.current
        task_start = self.task_start
        if not task_start and cur:
            task_start = self.first_seen.get(cur.get("prompt_id", ""), 0)
        if not task_start and self.first_seen:
            task_start = min(self.first_seen.values())
        if not task_start:
            return None

        elapsed_s = (now - task_start) / 1000.0
        records = self._history_for()
        phase_stats = self._phase_stats(records)
        global_avg_node = None
        if records:
            total = sum(r.get("duration", 0) for r in records)
            nodes = sum(r.get("nodes", 0) or 1 for r in records)
            if nodes:
                global_avg_node = total / nodes

        # 图里还没跑的节点。
        # 当前正在执行的那个节点要排除 —— 它由 current 分支单独算，
        # 不排除的话会重复计算（加载模型被算两次）。
        done_nodes = {n["node"] for n in self.timeline if n.get("end") is not None}
        current_node = str(cur.get("node")) if cur and cur.get("node") is not None else None
        pending = []
        for node_id, node in (self.task_graph or self.graph).items():
            if not isinstance(node, dict):
                continue
            if str(node_id) in done_nodes:
                continue
            if current_node is not None and str(node_id) == current_node:
                continue
            cls = node.get("class_type", "")
            pending.append({"node": str(node_id), "class_type": cls, "phase": phase_for(cls)})

        breakdown = []
        total_left = 0.0

        # ── 当前阶段 ──
        cur_phase = cur.get("phase") if cur else None
        step = cur.get("step") if cur else None
        steps = cur.get("steps") if cur else None

        if cur_phase == "采样" and step and steps and len(self.step_times) >= 2:
            # 采样中：用实测步速
            first = self.step_times[0]
            last = self.step_times[-1]
            span_steps = last["step"] - first["step"]
            if span_steps > 0:
                span_s = (last["at"] - first["at"]) / 1000.0
                per_step = span_s / span_steps
                left = max(0, (steps - step) * per_step)
                total_left += left
                breakdown.append({
                    "phase": "采样", "kind": "current",
                    "detail": f"剩 {steps - step} 步 × {per_step:.2f} 秒/步",
                    "seconds": round(left, 1),
                })
                rate = round(per_step, 3)
        elif cur_phase:
            # 当前在别的阶段：用历史该阶段均值
            stat = phase_stats.get(cur_phase)
            if stat and stat.get("avg_s"):
                left = stat["avg_s"]
                total_left += left
                breakdown.append({
                    "phase": cur_phase, "kind": "current",
                    "detail": f"该阶段历史平均 {stat['avg_s']:.1f} 秒",
                    "seconds": round(left, 1),
                })

        # ── 后续阶段 ──
        by_phase = {}
        for p in pending:
            by_phase.setdefault(p["phase"], []).append(p)
        for phase, nodes in by_phase.items():
            stat = phase_stats.get(phase)
            if stat and stat.get("avg_s"):
                left = stat["avg_s"] * len(nodes)
                detail = f"{len(nodes)} 个节点 × 历史平均 {stat['avg_s']:.1f} 秒"
            elif global_avg_node:
                left = global_avg_node * len(nodes)
                detail = f"{len(nodes)} 个节点 × 全局平均 {global_avg_node:.1f} 秒"
            else:
                continue
            total_left += left
            breakdown.append({"phase": phase, "kind": "pending",
                              "detail": detail, "seconds": round(left, 1)})

        if not breakdown:
            # 什么依据都没有 —— 退回用同类工作流的总耗时
            if records:
                avg_total = sum(r["duration"] for r in records) / len(records)
                return {
                    "eta_s": int(max(0, avg_total - elapsed_s)),
                    "confidence": "low",
                    "basis": "按同类工作流历史总耗时",
                    "remaining_nodes": len(pending),
                    "rate": None,
                    "elapsed_s": int(elapsed_s),
                    "breakdown": [],
                }
            return {
                "eta_s": None, "confidence": "none",
                "basis": "刚开始，还没有可参照的历史数据",
                "remaining_nodes": len(pending), "rate": None,
                "elapsed_s": int(elapsed_s), "breakdown": [],
            }

        # 有实测步速就是 high；只有历史均值是 medium
        sampling_live = any(b.get("kind") == "current" and b["phase"] == "采样" for b in breakdown)
        confidence = "high" if sampling_live else "medium"
        if sampling_live:
            basis = "按采样速度推算"
        else:
            basis = "按各阶段历史耗时逐段估算"
        return {
            "eta_s": int(total_left),
            "confidence": confidence,
            "basis": basis,
            "remaining_nodes": len(pending),
            "rate": None,
            "elapsed_s": int(elapsed_s),
            "breakdown": breakdown,
        }

    @staticmethod
    def _phase_stats(records):
        """从历史记录里汇总出「各阶段平均时长」。

        历史记录里存的是每个任务的 phases（阶段耗时汇总），
        这里按阶段跨任务平均。
        """
        stats = {}
        for rec in records:
            for phase, entry in (rec.get("phases") or {}).items():
                agg = stats.setdefault(phase, {"samples": 0, "total_s": 0.0, "count": 0,
                                               "step_total": 0.0, "step_samples": 0})
                agg["samples"] += 1
                agg["total_s"] += entry.get("avg_s", 0) or 0
                agg["count"] += entry.get("count", 0) or 0
                if entry.get("avg_step_s"):
                    agg["step_total"] += entry["avg_step_s"]
                    agg["step_samples"] += 1
        out = {}
        for phase, agg in stats.items():
            item = {"samples": agg["samples"]}
            if agg["count"]:
                item["avg_s"] = round(agg["total_s"] / agg["samples"], 3)
            if agg["step_samples"]:
                item["avg_step_s"] = round(agg["step_total"] / agg["step_samples"], 3)
            out[phase] = item
        return out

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
