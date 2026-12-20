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
import re
import threading
import time
import urllib.request
from datetime import datetime

try:
    from . import timing_model
except ImportError:
    # 直接以脚本方式运行时（python monitor.py），没有包上下文
    import os as _os
    import sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    import timing_model

try:
    import websocket  # websocket-client
except ImportError:  # pragma: no cover
    websocket = None


# ComfyUI /internal/logs 里的 tqdm 进度行，形如
#   " 1/12 [03:23<37:16, 203.32s/it]" 或 " 12/20 [02:10<00:00,  9.81it/s]"
_TQDM_STEP_RE = re.compile(r"(\d+)/(\d+)\s*\[")
_TQDM_RATE_RE = re.compile(r"([\d.]+)\s*(s/it|it/s)")


def _parse_log_ts(text):
    """解析 ComfyUI 日志条目的本地时间戳 → 毫秒（解析失败返回 0）。"""
    try:
        return int(datetime.fromisoformat(str(text)).timestamp() * 1000)
    except Exception:
        return 0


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
# ── 经验先验 ──────────────────────────────────────────────────────────
# 历史数据的价值主要在「归纳加载与 VAE 阶段的速度」——
# 这两段加起来也就两分钟左右，误差不敏感。
# 大头是采样阶段，而采样步速**可以实时测**（走到第 2 步就有），
# 不该依赖历史。
#
# 所以下面这些先验值只在「连历史都没有」时兜底用一次，
# 一旦有真实数据就自动换成实测值。
DEFAULT_STEP_SECONDS = 0.40      # 图片模型每步经验耗时（1024×1024 SDXL 量级）
# ⚠ 视频模型的「每步经验耗时」是**按帧折算**的，不是采样器的一次迭代。
#
# 实测（2026-12-17）：H3 视频 44 秒/步，图片 0.37 秒/步。
# 原来这里写 3.0 秒/步 —— 差了 15 倍，导致：
#   跑了 10 分钟的任务，界面显示「160/160 步 99%」，
#   而它其实才跑了 1/15 的进度。
#
# 视频每步 20 步/段，一段 124 帧 → 每步 6.2 帧，
# 按实测 6.8 秒/帧 → 每步约 42 秒。这里取 44（实测值）。
DEFAULT_VIDEO_STEP_SECONDS = 44.0
DEFAULT_PHASE_SECONDS = {
    "加载模型": 8.0,
    "编码提示词": 2.0,
    "VAE 解码": 3.0,
    "保存输出": 1.0,
}
# 没有专门先验的阶段（控制项、参数处理等）按每个节点 1 秒粗算。
# 宁可给个粗略的数，也不要漏算 —— 漏掉几十个节点会让 ETA 严重偏小。
DEFAULT_OTHER_SECONDS = 1.0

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
        self._known_running = set()    # 上一轮看到在跑的 prompt_id 集合
        self._history_full = {}        # prompt_id → ComfyUI 的完整任务记录
        self._gpu_names = {}           # GPU 序号 → 型号名
        self._device_name = ""         # 本实例的 GPU 型号（来自 /system_stats）
        self._gpu_index = None         # 本实例对应第几张卡
        self._recovered = False        # 这条追踪是不是重启后恢复的
        self._boot_at = int(time.time() * 1000)
        self._boot_pending = True      # 启动后还没做过一次队列刷新（恢复只认首轮）
        # 启动后第一次看到队列有任务时，用这个回调判断它是不是 worker 启动前
        # 就在跑了（返回落盘 GPU 日志里「本次开始忙」的时刻，或 None）
        self.recover_start_provider = None
        self._poll_per_step = 0.0      # 轮询模式下估算出的每步耗时
        # 从 /internal/logs 的 tqdm 行解析出的**当前任务实测采样进度与步速**
        # （外部提交的任务收不到 WS progress，这是唯一的实测入口）
        self._live_sampling = None

        # ── 耗时模型（2026-12-17）──
        # 耗时 ∝ 总帧数，不是 ∝ 总步数。
        # 图片与视频的每帧成本差 100 多倍，用同一个步速估必然错得离谱。
        self.timing = timing_model.TimingModel()
        self._timing_learned_at = 0.0
        # 已经学过的 job id —— 防止每 10 分钟重复学同一批任务
        self._timing_job_ids = set()
        # 队列里每个任务的 prompt 图（算排队耗时要用）
        self.queue_graphs = {}       # prompt_id → 图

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

        # ── 判断任务结束，落档案 ──
        # WS 的 execution_success 只发给提交者，外部提交的任务收不到，
        # 所以这里靠队列变化来判断结束。
        #
        # 判据是「**我们正在跟踪的那个 prompt_id 从运行列表里消失了**」。
        # 不能用「任何 prompt 消失了就算结束」—— H3 这类分段生成会连续
        # 提交好几个 prompt，前一个结束就归档重置的话，
        # 采样进度会被清零，ETA 每次都跳回起点。
        now_running = {str(q.get("prompt_id")) for q in (self.queue_running or [])
                       if isinstance(q, dict) and q.get("prompt_id")}
        tracked_gone = (self._tracked_prompt_id
                        and self._tracked_prompt_id not in now_running)

        # ⚠ 补充判据：ComfyUI 的 history 里已标记 completed 的 prompt 就是跑完了。
        # 只看队列变化会漏掉这种情况 —— worker 中途启动、_tracked_prompt_id
        # 为空、或分段生成时 prompt_id 对不上，任务明明在 history 里完成了，
        # 看板却一直挂着「正在执行」，ETA 也一直算（实测挂了一两个小时）。
        # 自愈：current 里 prompt_id 可能为空（worker 中途重启/重新挂接时）→ 用 _tracked_prompt_id / 运行中队列补上
        if self.current is not None and not self.current.get("prompt_id"):
            pid_fix = self._tracked_prompt_id or (sorted(now_running)[0] if now_running else "")
            if pid_fix:
                self.current["prompt_id"] = pid_fix
        current_prompt = str((self.current or {}).get("prompt_id") or "")
        finished_in_history = (
            current_prompt
            and current_prompt in (self._history_full or {})
            and bool(((self._history_full.get(current_prompt) or {}).get("status") or {})
                     .get("completed"))
        )
        self._known_running = now_running

        if (tracked_gone or finished_in_history) and self.task_start:
            # 任务刚结束时 ComfyUI 的 history 可能还没更新，
            # 单独拉一次，把 ComfyUI 记下的**全部**信息存进档案。
            finished_prompt = self._tracked_prompt_id or current_prompt
            full_entry = self._history_full.get(finished_prompt)
            if not full_entry:
                try:
                    raw = self._get(f"/history/{finished_prompt}", timeout=8)
                    if isinstance(raw, dict):
                        full_entry = raw.get(finished_prompt) or raw
                except Exception:
                    full_entry = None
            done = self.build_task_record(self._host_samples)
            if full_entry:
                done["comfy_history"] = full_entry
            self._finish_history()
            try:
                self.on_task_done(done)
            except Exception as exc:
                _log(f"任务档案处理失败: {exc}", self.name)
            self.task_start = 0
            self.sampling_start = 0
            self.nodes_done = 0
            # ⚠ 必须把 current 清掉 —— 不清的话任务明明已经结束，
            # 看板还挂着「当前任务」，ETA 也还在算，
            # 会出现「0 运行 0 排队，却说还要 30 分钟」。
            self.current = None
            self.timeline = []
            self.step_times = []
            self.task_graph = {}
            self._host_samples = []
            self._poll_node_index = 0
            self._poll_phase_start = 0
            self._poll_sampling_start = 0
            self._tracked_prompt_id = ""
            self._live_sampling = None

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
                prev_tracked = self._tracked_prompt_id
                # ⚠ 上一个任务的指纹要**先存下来**再覆盖。
                # 下面判「是不是完全不同的工作流」时要跟它比；
                # 如果先覆盖了 task_fingerprint，Comparison 永远相等，
                # 采样进度就永远清不掉 —— 于是新任务会顶着上一个任务的步数显示。
                prev_fingerprint = self.task_fingerprint
                # 启动后第一次刷新就看到队列里有任务：它可能是 worker 启动前
                # 就在跑的（重启恢复）。不能把 task_start 当成「现在」——
                # 那样进度会从 211/724 回撤到 0（实测踩过）。
                # 用落盘 GPU 日志的「本次开始忙」时刻判断：早于 worker 启动时间
                # 才当恢复起点（用 recover_running_task 同样的口径）。
                recover_from = None
                if (not self.task_start and not prev_tracked and self._boot_pending
                        and self.recover_start_provider):
                    try:
                        cand = self.recover_start_provider()
                    except Exception:
                        cand = None
                    if cand and int(cand) < self._boot_at - 5000:
                        recover_from = int(cand)
                self._tracked_prompt_id = prompt_id
                self.task_start = recover_from or int(time.time() * 1000)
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
                self._live_sampling = None
                # ⚠ 采样进度**不清零** ——
                # H3 这类分段生成会连续提交好几个 prompt，
                # 每个 prompt 是一个独立任务但属于同一件作品。
                # 清零的话每次分段切换都会让 ETA 跳回起点。
                # 只有换了**完全不同的工作流**才重置。
                if prev_tracked and prev_tracked != prompt_id:
                    if self.fingerprint != prev_fingerprint:
                        self._poll_sampling_start = 0
                        # 换了别的作品，current 上的进度也必须清掉 ——
                        # 否则新任务会顶着上一个任务的步数显示
                        # （实测：4070 新任务显示 160/160 步 99%，其实是 5060ti 的进度）
                        self.current = None
                        self._poll_phase_start = 0
                if recover_from:
                    # 重启恢复：起点接回落盘日志里的开工时刻（不能从 0 重来）
                    self._poll_phase_start = recover_from
                    self._poll_sampling_start = recover_from
                    self._recovered = True
                    _log(f"已恢复对运行中任务的追踪（起点 {int((time.time() * 1000 - recover_from) / 1000)} 秒前）", self.name)

        self._refresh_live_sampling()
        self._boot_pending = False

    @staticmethod
    def _parse_queue(entries):
        """解析队列条目。

        **必须保留 prompt 图** —— 队列 ETA 要靠它算每个任务的总步数。
        以前只留 prompt_id 和 number，排队任务就没法估时长了。
        """
        out = []
        for entry in entries or []:
            if not isinstance(entry, list) or len(entry) < 2:
                continue
            item = {"prompt_id": str(entry[1]), "number": entry[0]}
            # 队列条目里带着完整的 prompt 图 —— 排队等待时间就是靠它算的。
            # ComfyUI 的队列格式：[序号, prompt_id, prompt, extra, 输出过滤]
            if len(entry) > 2 and isinstance(entry[2], dict):
                item["graph"] = entry[2]
            out.append(item)
        return out

    def _refresh_live_sampling(self):
        """从 ComfyUI 的 /internal/logs 里读**当前任务真实的采样步进度与步速**。

        为什么必须这样：ComfyUI 只把 progress 事件推给**提交任务那个 client_id**
        （服务端 `send_sync(..., server.client_id)`），别的客户端提交的任务，
        worker 的 WS 一条进度也收不到。所以外部任务一直只能按历史平均速率猜 ——
        实测出现「看板 763/763 满格，ComfyUI 实际才 2/12 步」。

        ComfyUI 0.46 的 `/internal/logs/raw` 里有 stdout 的 tqdm 进度行
        （带时间戳，形如 ` 1/12 [03:23<37:16, 203.32s/it]`）——
        这是能读到外部任务真实步数的唯一只读入口。

        多段生成每个采样节点各有一条进度条，走完一条会从 0 重新开始
        （`12/12` 之后又出现 `0/12`）—— 检测到步数回落就把上一段的步数累加。

        读不到（旧版 ComfyUI / 离线 / 失败）就静默返回。
        """
        if not self.task_start or not self.queue_running:
            self._live_sampling = None
            return
        try:
            data = self._get("/internal/logs/raw", timeout=4)
        except Exception:
            return
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return

        since = self.task_start - 1000
        rows = []
        for e in entries:
            if not isinstance(e, dict):
                continue
            msg = str(e.get("m") or "")
            if "it/s" not in msg and "s/it" not in msg:
                continue
            m = _TQDM_STEP_RE.search(msg)
            if not m:
                continue
            ts = _parse_log_ts(e.get("t"))
            if not ts or ts < since:
                continue
            try:
                k, mx = int(m.group(1)), int(m.group(2))
            except ValueError:
                continue
            if mx <= 0:
                continue
            rows.append((k, mx, ts, msg))

        if not rows:
            return

        base = 0
        prev_k = 0
        prev_max = 0
        samples = []          # (累计已完成步数, 时间戳ms)
        for k, mx, ts, _msg in rows:
            if prev_max and k < prev_k:
                base += prev_max
            samples.append((base + k, ts))
            prev_k, prev_max = k, mx

        gaps = []
        for i in range(1, len(samples)):
            d_step = samples[i][0] - samples[i - 1][0]
            d_s = (samples[i][1] - samples[i - 1][1]) / 1000.0
            if d_step > 0 and d_s > 0:
                gaps.append(d_s / d_step)

        rate = None
        stable = False
        if gaps:
            gaps.sort()
            rate = gaps[len(gaps) // 2]
            stable = len(gaps) >= 2
        else:
            # 只有一个进度点：用 tqdm 行自带的速率（如 203.32s/it）
            rm = _TQDM_RATE_RE.search(rows[-1][3])
            if rm:
                try:
                    value = float(rm.group(1))
                except ValueError:
                    value = 0
                if value > 0:
                    rate = value if rm.group(2) == "s/it" else (1.0 / value)

        done_steps, at_ms = samples[-1]
        self._live_sampling = {
            "at": at_ms,
            "done": done_steps,
            "rate_s": round(rate, 3) if rate else None,
            "rate_stable": stable,
            "bar_max": prev_max,
        }

    def _learn_timing(self):
        """从 ComfyUI 的历史任务里学耗时模型。

        数据来源：
        - `GET /api/jobs` —— 有 execution_start_time / execution_end_time，
          即**真实执行时长**（比我们自己测的准）
        - `GET /history` —— 有完整的 prompt 图，能算出总帧数

        算的是「秒/帧」而不是「秒/步」——
        实测视频是 44 秒/步、图片是 0.37 秒/步，差 118 倍；
        但换算成秒/帧就落在同一个量级，算法才能跨工作流迁移。
        """
        now = int(time.time() * 1000)
        # 10 分钟学一次就够 —— 历史数据不会变得很快
        if now - self._timing_learned_at < 600000:
            return
        self._timing_learned_at = now

        try:
            jobs = (self._get("/api/jobs", timeout=12) or {}).get("jobs") or []
        except Exception:
            return
        if not jobs:
            return

        # 取这些任务的 prompt 图
        try:
            history = self._get("/history", timeout=15) or {}
        except Exception:
            return

        # 按结束时间排序 —— 样本按时间顺序落进模型，
        # 「最近几次」才有意义
        jobs = sorted(jobs, key=lambda j: (j.get("execution_end_time") or 0))
        learned = 0
        for job in jobs:
            job_id = job.get("id")
            if not job_id:
                continue
            # **只学成功完成的任务**。
            # failed / cancelled 是中途被打断的，耗时不代表正常任务 ——
            # 实测 7 个 failed 任务混进来，把每帧耗时从 ~7 秒拉低到 4.8 秒。
            if job.get("status") != "completed":
                continue
            # 同一个 job 别重复学 —— 每 10 分钟会重新拉一遍全量 jobs，
            # 不去重的话样本里全是同一批任务的重复
            if job_id in self._timing_job_ids:
                continue
            start = job.get("execution_start_time")
            end = job.get("execution_end_time")
            if not (start and end):
                continue
            seconds = (end - start) / 1000.0
            # 太短的（秒级）是缓存命中或测试任务，没有参考价值
            if seconds < 60:
                continue
            entry = history.get(job_id) or {}
            prompt = entry.get("prompt")
            graph = prompt[2] if isinstance(prompt, list) and len(prompt) > 2 else (
                prompt if isinstance(prompt, dict) else {})
            if not graph:
                continue
            _count, steps = timing_model.sampler_steps(graph)
            segments, frames = timing_model.segment_frames(graph)
            video = timing_model.is_video_workflow(graph)
            if not frames and not steps:
                continue
            self.timing.learn(self._fingerprint(graph), frames, steps, segments,
                               seconds, video, at=end)
            self._timing_job_ids.add(job_id)
            learned += 1
        if learned:
            _log(f"已从 {learned} 条历史任务学到耗时模型", self.name)

    def _queue_wait_seconds(self):
        """估算「队列里某个任务要等多久才轮到它」。

        ComfyUI 是**严格串行**的 —— 队列里第 N 个任务，
        要等前面 N-1 个全部跑完。

        ⚠ 这个函数的结果是给**排队中的任务**用的，
        **绝不能**加到 estimate_eta() 里那个「正在运行任务」的 ETA 上 ——
        正在跑的任务不需要等后面的任务。
        之前加错了地方，出现「采样到最后一帧（剩 0 秒），
        ETA 却说还要 72 分钟」——那 72 分钟是后面 2 个排队任务的时间。
        """
        wait = 0.0
        details = []
        for item in (self.queue_pending or []):
            graph = item.get("graph")
            if not graph:
                continue
            seconds, basis, _conf = self.timing.estimate_seconds(
                graph, self._fingerprint(graph))
            wait += seconds
            details.append({
                "prompt_id": item.get("prompt_id"),
                "seconds": round(seconds, 1),
                "basis": basis,
            })
        return wait, details

    def _refresh_stats(self):
        """版本和显卡信息。"""
        try:
            data = self._get("/system_stats", timeout=6)
        except Exception:
            return
        system = data.get("system", {})
        self.version = system.get("comfyui_version", "")
        # 记下本实例用的 GPU 型号，用来判断「是不是我这张卡在忙」
        devices = data.get("devices") or []
        for device in devices:
            name = device.get("name") or ""
            if name and "cuda" not in name.lower():
                self._device_name = name
                self._gpu_index = None      # 型号变了要重新反查
                break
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
                            # ⚠ 只存文件名不够 —— 产物可能在子目录里
                            # （video/、doujie/ 这种），预览时必须把 subfolder
                            # 一起传给 ComfyUI 的 /view 才能取到文件。
                            files.append({
                                "filename": item["filename"],
                                "subfolder": item.get("subfolder") or "",
                                "type": item.get("type") or "output",
                                "kind": kind,
                            })
            # 完整条目也缓存起来 —— 归档时要把 ComfyUI 记的全部信息存下来
            self._history_full[prompt_id] = entry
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
                    self._mark_sampler()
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
                    # 进度事件的 value/max 对 H3 是「帧」不是采样步数：用任务图 steps 换算成步数
                    _total_steps = self._graph_steps()
                    if _total_steps and maximum > _total_steps:
                        self.current["unit"] = "步"
                        self.current["total_steps"] = _total_steps
                        self.current["cur_step"] = min(_total_steps, int(round((value / maximum) * _total_steps)))
                    else:
                        self.current.pop("total_steps", None)
                        self.current.pop("cur_step", None)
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
                        self._mark_sampler()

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
            if g.get("name"):
                self._gpu_names[i] = g["name"]
            sample[f"g{i}Temp"] = g.get("temp_c")
            sample[f"g{i}Util"] = g.get("util_pct")
            # 显存曲线要画**占用率**（已用 ÷ 总量），
            # 不是 NVML 的带宽利用率 —— 后者在跑任务时忽高忽低，
            # 跟「显存快满了」这种直觉完全对不上。
            total_mb = g.get("mem_total_mb") or 0
            used_mb = g.get("mem_used_mb") or 0
            sample[f"g{i}Mem"] = (round(used_mb / total_mb * 100, 1) if total_mb
                                 else g.get("mem_pct"))
            sample[f"g{i}MemUsed"] = used_mb
            sample[f"g{i}MemTotal"] = total_mb
            sample[f"g{i}Power"] = g.get("power_w")
            max_util = max(max_util, g.get("util_pct") or 0)
        sample["gpuMax"] = max_util
        self._host_samples.append(sample)
        # 一个任务最多留 2000 帧，防止超长任务把内存吃满
        if len(self._host_samples) > 2000:
            self._host_samples = self._host_samples[-2000:]

    # 采样执行节点的判定：class_type 要像采样器，**而且**得有步数或
    # sigmas 输入。像 KSamplerSelect 这种「只负责选采样算法」的节点
    # 不算 —— 否则会被当成采样节点，把时间算重。
    SAMPLER_STEP_KEYS = ("steps", "sigmas", "sigmas_from_model")

    def _is_sampler_exec(self, node):
        cls = node.get("class_type", "")
        if not any(cls.startswith(s) for s in SAMPLER_CLASSES):
            return False
        inputs = node.get("inputs") or {}
        return any(k in inputs for k in self.SAMPLER_STEP_KEYS)

    def _resolve_scalar(self, graph, link, depth=0):
        """把 inputs 里的一条「连线」解析成实际数值。

        ComfyUI 的输入有两种写法：
          直接给值      → 42
          连到别的节点   → ["936", 0]  表示取 936 号节点的第 0 个输出

        PrimitiveInt 这类节点的输出就是它 inputs.value；
        BasicScheduler 这类节点的输出是算出来的，但它有 steps 输入，
        所以顺着 steps 往下找就能拿到步数。
        """
        if depth > 6:
            return None
        if isinstance(link, bool):
            return None
        if isinstance(link, (int, float)):
            return int(link)
        if isinstance(link, (list, tuple)) and link:
            nid = str(link[0])
            node = graph.get(nid)
            if not isinstance(node, dict):
                return None
            cls = node.get("class_type", "")
            inputs = node.get("inputs") or {}
            if cls.startswith("Primitive") or cls.startswith("Int") or cls.startswith("Float"):
                value = inputs.get("value")
                return int(value) if isinstance(value, (int, float)) else None
            if "steps" in inputs:
                return self._resolve_scalar(graph, inputs["steps"], depth + 1)
            return None
        return None

    def _steps_of(self, graph, node, depth=0):
        """取一个采样节点的总步数。

        直接有 steps 就用；没有就顺着 sigmas → BasicScheduler → steps
        → PrimitiveInt.value 这条链找。
        """
        if depth > 6:
            return None
        inputs = node.get("inputs") or {}
        if "steps" in inputs:
            value = self._resolve_scalar(graph, inputs["steps"], depth)
            if value:
                return value
        for key in ("sigmas", "sigmas_from_model"):
            if key in inputs:
                link = inputs[key]
                if isinstance(link, (list, tuple)) and link:
                    nid = str(link[0])
                    upstream = graph.get(nid)
                    if isinstance(upstream, dict):
                        got = self._steps_of(graph, upstream, depth + 1)
                        if got:
                            return got
        return None

    def _default_step_seconds(self):
        """没有历史时的经验步速。

        图片模型（单个 KSampler）和视频模型（多个 SamplerCustomAdvanced
        分段生成）差着一个数量级，不能用同一个值。
        """
        samplers = self._sampler_nodes()
        if not samplers:
            return DEFAULT_STEP_SECONDS
        is_video = (len(samplers) > 1
                    or any("SamplerCustom" in cls for cls, _ in samplers))
        return DEFAULT_VIDEO_STEP_SECONDS if is_video else DEFAULT_STEP_SECONDS

    def _fixed_step_rate(self):
        """当前可用的**固定**步速（秒/步）。

        优先级：历史归纳 > 经验值。
        绝不能用「本次采样时长 ÷ 总步数」当步速 ——
        那个值会随时间变大，用它算 ETA 会越算越多。
        """
        stats = self._phase_stats(self._history_for())
        rate = (stats.get("采样") or {}).get("avg_step_s")
        if rate:
            return rate
        return self._default_step_seconds()

    def _sampler_nodes(self):
        """列出图里所有**采样执行**节点及其总步数。

        返回 [(class_type, steps), ...]。
        注意：H3 这类分段生成的工作流有**多个**采样节点，
        每段各有步数 —— 总步数是它们**加起来**，不是取最大的那个。
        只取最大值会严重低估采样时间（而采样是大头）。
        """
        graph = self.task_graph or self.graph
        if not graph:
            return []
        out = []
        for node in graph.values():
            if not isinstance(node, dict):
                continue
            if not self._is_sampler_exec(node):
                continue
            steps = self._steps_of(graph, node)
            out.append((node.get("class_type", ""), steps))
        return out

    def _total_steps(self):
        """图里所有采样节点的总步数。"""
        samplers = self._sampler_nodes()
        if not samplers:
            return None
        total = 0
        for _cls, steps in samplers:
            if steps:
                total += steps
        return total or None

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
        if self.current is not None and not self.current.get("estimated"):
            return  # WS 在精确跟踪，不插手
        # estimated 模式下要**继续更新**当前阶段 ——
        # 第一次判定时 GPU 可能还没忙，之后就再也不更新了，
        # 阶段会一直停在「加载模型」，ETA 也就不递减。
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
        #
        # ⚠ 百分比必须和「步数/总步数」用**同一个**速率算 ——
        # 以前步数用 _fixed_step_rate()、百分比用 _default_step_seconds()，
        # 两个不同的速率，于是界面出现「1/20 步 · 7.5%」这种自相矛盾的数字
        # （1 ÷ 20 = 5%，不是 7.5%）。
        #
        # 视频任务还应该用**帧**当单位 ——
        # H3 一个 141 帧的任务只有 20 步，用「步」看不出真实进度；
        # 而 8 段生成是 992 帧、160 步，两者的「步」完全不是一回事。
        percent = None
        if sampling:
            started = self._poll_sampling_start or self._poll_phase_start
            self._poll_sampling_start = self._poll_sampling_start or now
            # 进度与百分比**一起算**，保证口径一致。
            # （以前这里用一套速率算百分比、另一处用另一套算步数，
            #  于是出现「1/20 步 · 7.5%」这种自相矛盾的显示）
            probe = {}
            self._set_sampling_progress(probe, now)
            percent = probe.get("percent")

        if self.current is None or self.current.get("phase") != shown_phase:
            self.current = {
                "prompt_id": self._last_prompt_id,
                "node": current_id,
                "class_type": class_type,
                "phase": shown_phase,
                "step": None,
                "steps": None,
                "percent": percent,
                "since": self._poll_phase_start,
                "estimated": True,
            }
            # 采样阶段给出估算的进度，别让界面显示「null/null 步」
            if sampling:
                self._set_sampling_progress(self.current, now)
        elif percent is not None:
            self.current["percent"] = percent
            self.current["phase"] = shown_phase
            # 采样阶段同步更新进度（来自实测）
            if sampling:
                self._set_sampling_progress(self.current, now)
        elif sampling and self.current is not None:
            # 还没检测到实测步数：percent/step 保持为空，但 steps/unit 要填上
            # （界面要显示「共 N 帧」，并标明在等进度检测）
            self._set_sampling_progress(self.current, now)

    def _set_sampling_progress(self, current, now):
        """给 current 填上采样进度（step / steps / unit）。

        ⚠ **只填实测数据**（来自定时检测）：
          - /internal/logs 的 tqdm 进度行解析出的步数（self._live_sampling）
          - WS progress 事件（WS 路径本来就直接写 current.step，不走这里）
        没检测到真实进度就不填数字（step/percent 留空）——
        以前拿「已用时间 ÷ 历史均值」推算帧数，那是数据拟合/猜
        （实测出现看板 211/724 而真实只走了几步）。没数据就显示「等待进度检测」。

        视频用帧、图片用步 —— 单位跟百分比用同一份 done/total 算，不会自相矛盾。
        """
        graph = self.task_graph or self.graph
        _count, steps = timing_model.sampler_steps(graph)
        _segments, frames = timing_model.segment_frames(graph)
        video_work = timing_model.is_video_workflow(graph)
        live = self._live_sampling or {}

        if video_work and frames:
            if steps and live.get("done") is not None:
                done = min(frames, live["done"] / steps * frames)
                current["step"] = int(done)
                current["steps"] = frames
                current["unit"] = "帧"
                current["percent"] = min(99, max(0, round(done / frames * 100, 1)))
                return
            current["step"] = None
            current["steps"] = frames
            current["unit"] = "帧"
            current["percent"] = None
            return

        total = steps or self._total_steps()
        if not total:
            return
        if live.get("done") is not None:
            done = min(total, live["done"])
            current["step"] = int(done)
            current["steps"] = total
            current["unit"] = "步"
            current["percent"] = min(99, max(1, round((done / total) * 100, 1)))
            return
        current["step"] = None
        current["steps"] = total
        current["unit"] = "步"
        current["percent"] = None

    def _gpu_index_for_instance(self):
        """这个 ComfyUI 实例用的是第几张卡。

        从 /system_stats 的 device name 反查 —— 4070 的 ComfyUI 报的是
        「NVIDIA GeForce RTX 4070」，采集器里也是同样的名字。

        为什么要分清楚：gpuMax 是**整机**最高利用率，
        5060ti 在跑任务时，4070 那个实例的队列明明是空的，
        看板却显示「采样中」—— 那是别人的卡在忙。
        """
        if self._gpu_index is not None:
            return self._gpu_index
        name = (self._device_name or "").lower()
        if not name:
            return None
        for index, gpu_name in self._gpu_names.items():
            if gpu_name and gpu_name.lower() in name:
                self._gpu_index = index
                return index
        # 名字对不上（驱动改名了之类）—— 退而求其次：用显存占用最多的那张
        # （ComfyUI 跑任务时显存占用会明显升高）
        return None

    def _recent_gpu_busy(self):
        """最近几帧里，**本实例那张卡**的利用率。样本不够时返回 None。

        找不到对应的卡就退回 gpuMax（整机最高）——
        总比没有信号强，但会串台，所以优先用逐卡数据。
        """
        if len(self._host_samples) < 2:
            return None
        recent = self._host_samples[-3:]
        index = self._gpu_index_for_instance()
        if index is not None:
            key = f"g{index}Util"
            values = [s.get(key) for s in recent if s.get(key) is not None]
            if values:
                return max(values)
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

    def recover_running_task(self, busy_start_at=None):
        """worker 重启后，把正在跑的任务的进度接上。

        重启会让追踪状态清零 —— 正在跑的任务会变成「刚开始」，
        ETA 归零重来，档案里的耗时也记错。

        这里用落盘日志里「GPU 最近一次开始忙的时刻」当作任务起点，
        至少把进度和耗时接回来。
        """
        if not self.queue_running or self.task_start:
            return False
        prompt_id = str((self.queue_running[0] or {}).get("prompt_id") or "")
        if not prompt_id:
            return False
        now = int(time.time() * 1000)
        start = int(busy_start_at) if busy_start_at else now
        # 起点不能比现在还晚，也不能离谱地早（超过 6 小时的多半是脏数据）
        start = min(start, now)
        if now - start > 6 * 3600 * 1000:
            start = now

        self.task_start = start
        self._tracked_prompt_id = prompt_id
        self._last_prompt_id = prompt_id
        self.task_graph = dict(self.graph)
        self.task_fingerprint = self.fingerprint
        self.timeline = []
        self.step_times = []
        self.nodes_done = 0
        # 采样进度也从这里接上
        self._poll_sampling_start = start
        self._poll_phase_start = start
        self._live_sampling = None
        self._recovered = True
        _log(f"已恢复对运行中任务的追踪（起点 {int((now - start) / 1000)} 秒前）", self.name)
        return True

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
            # 稳态步速：**从第 2 步开始算**，排除第 1→2 步那个间隔 ——
            # 它里面混着采样启动的开销，不算稳态。
            # 走到第 3 步时，就有两个稳态间隔了，步速已经可靠。
            first = step_times[0]
            last = step_times[-1]
            if len(step_times) >= 3:
                base = step_times[1]
                stable = True
            else:
                base = first
                stable = False
            span_steps = last["step"] - base["step"]
            if span_steps > 0:
                span_s = (last["at"] - base["at"]) / 1000.0
                entry = phases.setdefault("采样", {"count": 0, "total_s": 0.0})
                entry["steps"] = last["step"]
                entry["avg_step_s"] = round(span_s / span_steps, 3)
                entry["step_stable"] = stable
                # **每一步各自用了多久** —— 不只是平均。
                # 有的步特别慢（比如跨步的注意力），光看平均会掩盖掉。
                durations = []
                for i in range(1, len(step_times)):
                    gap = (step_times[i]["at"] - step_times[i - 1]["at"]) / 1000.0
                    durations.append(round(gap, 3))
                entry["step_durations"] = durations
                if durations:
                    entry["max_step_s"] = round(max(durations), 3)
                    entry["min_step_s"] = round(min(durations), 3)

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

        # 采样步速：没有 WS 步数时，用「采样阶段实际时长 ÷ 总步数」归纳。
        # 这样历史里的平均步速会被真实任务逐步校准，
        # 不再靠猜的经验值 —— ETA 也就越用越准。
        sampling = phases.get("采样") or {}
        if not sampling.get("avg_step_s"):
            total_steps = self._total_steps()
            sampling_s = sampling.get("total_s") or 0
            if total_steps and sampling_s > 0:
                sampling["avg_step_s"] = round(sampling_s / total_steps, 3)

        return {
            "prompt_id": (self.current or {}).get("prompt_id") or self._last_prompt_id,
            "instance": self.name,
            "fingerprint": self.task_fingerprint,
            "started_at": self.task_start,
            "finished_at": int(time.time() * 1000),
            "duration_s": duration,
            "total_nodes": len(self.task_graph) or self.graph_nodes,
            "nodes_done": self.nodes_done,
            # 完整的工作流内容 —— 节点图与每个节点的输入。
            # 有了它就能复现任务、能统计用了哪些模型/分辨率/步数，
            # 也能在 ComfyUI 里直接加载回来改。
            "graph": self._graph_snapshot(),
            "workflow_meta": self._workflow_meta(),
            # 下面这些是给人直接看的关键信息，一眼能看全
            "submitted_at": self._submitted_at(),
            "completed_at": int(time.time() * 1000),
            "phase_durations": self._phase_durations(phases),
            "avg_step_seconds": (phases.get("采样") or {}).get("avg_step_s"),
            # 每一步各自用了多久
            "step_durations": (phases.get("采样") or {}).get("step_durations") or [],
            "gpu": self._busy_gpu(host_samples or []),
            "timeline": timeline,
            "step_times": list(self.step_times),
            "phases": phases,
            "host_samples": host_samples or [],
        }

    def _submitted_at(self):
        """任务真正提交/开始的时刻。

        优先用 ComfyUI 自己记的 execution_start 时间戳 ——
        那才是准确的时间，我们本地看到的时刻可能有延迟。
        """
        entry = self._history_full.get(self._last_prompt_id) or {}
        status = entry.get("status") if isinstance(entry, dict) else None
        messages = (status or {}).get("messages") if isinstance(status, dict) else None
        if isinstance(messages, list):
            for msg in messages:
                if isinstance(msg, list) and len(msg) > 1 and msg[0] == "execution_start":
                    ts = (msg[1] or {}).get("timestamp")
                    if ts:
                        return int(ts)
        return self.task_start or None

    def _phase_durations(self, phases):
        """各阶段的耗时，名字统一好读。"""
        out = {}
        for phase, entry in (phases or {}).items():
            out[phase] = entry.get("avg_s")
        return out

    def _busy_gpu(self, host_samples):
        """这个任务主要跑在哪张卡上。

        看任务期间哪张卡利用率最高 —— 那就是干活的卡。
        """
        if not host_samples:
            return None
        totals = {}
        counts = {}
        for sample in host_samples:
            for key, value in sample.items():
                if key.startswith("g") and key.endswith("Util") and value is not None:
                    idx = key[1:-4]
                    totals[idx] = totals.get(idx, 0) + value
                    counts[idx] = counts.get(idx, 0) + 1
        if not totals:
            return None
        best = max(totals, key=lambda k: totals[k] / max(1, counts[k]))
        avg = round(totals[best] / max(1, counts[best]), 1)
        idx = int(best) if best.isdigit() else best
        return {"index": idx, "avg_util": avg, "name": self._gpu_names.get(idx)}

    def _graph_snapshot(self):
        """工作流图的快照（节点 id → 类型 + 输入）。"""
        graph = self.task_graph or self.graph
        if not graph:
            return {}
        out = {}
        for node_id, node in graph.items():
            if not isinstance(node, dict):
                continue
            inputs = node.get("inputs")
            out[str(node_id)] = {
                "class_type": node.get("class_type", ""),
                "inputs": inputs if isinstance(inputs, dict) else {},
            }
        return out

    def _workflow_meta(self):
        """工作流的关键参数摘要 —— 便于统计与检索。"""
        graph = self.task_graph or self.graph
        meta = {"models": [], "samplers": [], "steps": [], "size": [], "class_counts": {}}
        if not graph:
            return meta
        for node in graph.values():
            if not isinstance(node, dict):
                continue
            cls = node.get("class_type", "")
            inputs = node.get("inputs") or {}
            meta["class_counts"][cls] = meta["class_counts"].get(cls, 0) + 1
            for key in ("ckpt_name", "unet_name", "vae_name", "clip_name", "model_name"):
                value = inputs.get(key)
                if isinstance(value, str) and value and value not in meta["models"]:
                    meta["models"].append(value)
            for key in ("sampler_name", "scheduler"):
                value = inputs.get(key)
                if isinstance(value, str) and value and value not in meta["samplers"]:
                    meta["samplers"].append(value)
            steps = inputs.get("steps")
            if isinstance(steps, int) and steps not in meta["steps"]:
                meta["steps"].append(steps)
            width = inputs.get("width")
            height = inputs.get("height")
            if isinstance(width, int) and isinstance(height, int):
                pair = f"{width}x{height}"
                if pair not in meta["size"]:
                    meta["size"].append(pair)
        return meta

    @staticmethod
    def _is_sampler_type(ct):
        """真正的采样执行节点（排除 KSamplerSelect 这种辅助节点）。"""
        ct = str(ct or "")
        if not ct or ct.startswith("KSamplerSelect"):
            return False
        return any(ct.startswith(s) for s in SAMPLER_CLASSES)

    def _sampler_ids(self):
        g = getattr(self, "task_graph", None) or getattr(self, "graph", None) or {}
        ids = [str(nid) for nid, n in (g or {}).items()
               if isinstance(n, dict) and self._is_sampler_type(n.get("class_type"))]
        def _key(x):
            return (0, int(x)) if str(x).isdigit() else (1, str(x))
        return sorted(ids, key=_key)

    def _sampler_total(self):
        return len(self._sampler_ids())

    def _sampler_index(self):
        ids = self._sampler_ids()
        node = str((self.current or {}).get("node") or "")
        if node and node in ids:
            return ids.index(node) + 1
        # 兜底：按已开始过的采样节点数（去重）
        seen = set()
        for t in (self.timeline or []):
            if self._is_sampler_type(t.get("class_type")):
                seen.add(str(t.get("node")))
        return max(1, len(seen))

    def _mark_sampler(self):
        """给 current 打上「共几次采样 / 当前第几次采样」标注。"""
        if not self.current:
            return
        ct = str(self.current.get("class_type") or "")
        if self._is_sampler_type(ct):
            total = self._sampler_total()
            if total:
                self.current["sampler_total"] = total
                self.current["sampler_index"] = max(1, self._sampler_index())

    def _graph_steps(self):
        """从任务图里取采样步数（BasicScheduler/KSampler 的 inputs.steps）。"""
        g = getattr(self, "task_graph", None) or getattr(self, "graph", None) or {}
        for n in (g or {}).values():
            if not isinstance(n, dict):
                continue
            inp = n.get("inputs") or {}
            st = inp.get("steps")
            if isinstance(st, (int, float)) and st >= 2:
                return int(st)
        return 0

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

        关键：返回的是**预计结束时刻** eta_end，不是剩余秒数。
        剩余时间由前端按 eta_end - 现在 实时算出来，
        这样倒计时会自己走，而不是每轮轮询都拿一个恒定值盖回去。

        返回 {eta_end, eta_s, confidence, basis, remaining_nodes, rate, breakdown}。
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

        # ⚠ 这里原来算了一个 global_avg_node = 总耗时 ÷ 节点数，
        # 然后拿它去估**每个 pending 节点**的耗时。
        # 这是错的：总耗时里 99% 是采样，把它摊到每个节点上
        # 得到「3457 秒/节点」这种荒唐的值 ——
        # 一个 20 步的视频，采样明明只要 1.6 小时，
        # 十几类节点乘下来却算出「两天后完成」（实测踩过）。
        # 非采样节点都是控制项/参数处理，每个也就一秒级别，
        # 根本不该用整个任务的平均耗时去估。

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

        # 采样步速从哪来？按可靠程度排：
        #   1. 实测步速（WS progress 事件，走到第 2 步就有）—— 最准
        #   2. 本次任务的推算（采样时长 ÷ 总步数）—— 边跑边估
        #   3. 历史平均步速 —— 同类工作流归纳来的
        #   4. 经验先验 —— 兜底
        # 前置与 VAE 阶段用历史均值；历史没有就用先验。
        step_rate = None
        step_rate_src = None
        # 可信度由「依据的强弱」决定，不能一刀切。
        # 采样是大头，所以采样步速的来源直接决定整体可信度。
        rate_confidence = "low"
        if len(self.step_times) >= 2:
            # 稳态步速：从第 2 步算起（排除含启动开销的首个间隔）。
            # 走到第 3 步就完全可靠 —— 那时已经有第 2→3 这个稳定间隔。
            last = self.step_times[-1]
            if len(self.step_times) >= 3:
                base = self.step_times[1]
                stable = True
            else:
                base = self.step_times[0]
                stable = False
            span_steps = last["step"] - base["step"]
            if span_steps > 0:
                step_rate = ((last["at"] - base["at"]) / 1000.0) / span_steps
                step_rate_src = "实测稳态步速" if stable else "实测步速（尚含启动开销）"
                rate_confidence = "high" if stable else "medium"
        # 注意：这里**不能**用「本次采样时长 ÷ 总步数」来推算步速。
        # 那个值会随时间变大（采样越久，除出来的平均步速越大），
        # 拿它算剩余时间就会越算越多，倒计时反而往上涨。
        # 步速必须是**固定值**：实测的、历史归纳的、或者经验值。
        # 实测步速（日志）—— 外部提交的任务收不到 WS progress，
        # 只能从 /internal/logs 的 tqdm 行解析；比历史平均值准。
        if step_rate is None:
            live = self._live_sampling or {}
            live_rate = live.get("rate_s")
            if live_rate and live_rate > 0:
                step_rate = live_rate
                step_rate_src = "实测步速（日志）"
                rate_confidence = "high" if live.get("rate_stable") else "medium"
        if step_rate is None:
            hist_rate = (phase_stats.get("采样") or {}).get("avg_step_s")
            if hist_rate:
                step_rate = hist_rate
                step_rate_src = "历史平均步速"
                rate_confidence = "medium"
        if step_rate is None:
            step_rate = self._default_step_seconds()
            step_rate_src = "经验步速"
            rate_confidence = "low"

        # 非采样阶段用历史均值算，可信度中；用经验值算，可信度低
        phase_confidence = "medium"
        if not phase_stats:
            phase_confidence = "low"

        # ── 采样段的总耗时（用帧模型，不是步速模型）──
        #
        # 2026-12-17 实测：耗时 ∝ 总帧数，不是 ∝ 总步数。
        # 视频 44 秒/步、图片 0.37 秒/步，差 118 倍 —— 用统一步速必然错到几十倍。
        # 换成秒/帧就落在同一量级，算法才能跨工作流迁移。
        sampler_count, graph_steps = timing_model.sampler_steps(self.task_graph or self.graph)
        _seg_count, graph_frames = timing_model.segment_frames(self.task_graph or self.graph)
        video_work = timing_model.is_video_workflow(self.task_graph or self.graph)
        frame_rate = self.timing.seconds_per_frame(self.task_fingerprint or self.fingerprint,
                                                   video=video_work)

        # 本次 ETA 的采样段是否用了实测速率（后面 basis 文案要用）
        live_sampling_used = False
        if cur_phase == "采样":
            # 采样是大头。
            # 注意：采样段**只在这里算一次** —— 后面 pending 循环里
            # 会跳过采样，否则总步数被算两遍，ETA 翻倍。
            total_steps = steps or graph_steps or self._total_steps()
            if video_work and graph_frames:
                # 视频：按帧算。
                # 优先用**当前任务实测步速**（从 /internal/logs 的 tqdm 进度行解析）；
                # 没有实测才退回历史每帧耗时 —— 历史只是平均值，同工作流实测
                # 能差 2.3 倍（3.38 ~ 7.85 秒/帧），拿平均去估就会快一半。
                segment_factor = 1 + timing_model.FALLBACK_VIDEO_SEGMENT_FACTOR * max(0, _seg_count - 1)
                live = self._live_sampling or {}
                live_done = live.get("done")
                live_rate = live.get("rate_s")
                # 多采样节点（H3 多段）：graph_steps 是「单段」步数，graph_frames 是「全任务」帧数。
                # 总体进度 = ((当前第几段 - 1) + 当前段完成比例) / 总段数
                _sidx = max(1, int((self.current or {}).get("sampler_index") or 1))
                _stot = max(1, int((self.current or {}).get("sampler_total") or 1))
                done_frames = None
                _frac = None
                if live_done is not None and graph_steps:
                    _frac = min(1.0, max(0.0, live_done / graph_steps))
                    done_frames = min(float(graph_frames),
                                      ((_sidx - 1) + _frac) / _stot * graph_frames)
                if live_rate and live_rate > 0 and graph_steps:
                    # 实测每步秒数 → 每帧秒数（单段步数 × 段数 才对应全任务总帧数）
                    per_frame = live_rate * graph_steps * _stot / graph_frames
                    source = "实测步速"
                    live_sampling_used = True
                else:
                    per_frame = frame_rate * segment_factor
                    source = "历史归纳"
                if done_frames is None:
                    done_frames = 0.0
                    if self._poll_sampling_start:
                        sampled_s = (now - self._poll_sampling_start) / 1000.0
                        seg_frames = max(1.0, graph_frames / _stot)
                        _frac = min(1.0, sampled_s / max(1.0, per_frame * seg_frames))
                        done_frames = min(float(graph_frames),
                                          ((_sidx - 1) + _frac) / _stot * graph_frames)
                left = max(0.0, (graph_frames - done_frames) * per_frame)
                total_left += left
                breakdown.append({
                    "phase": "采样", "kind": "current",
                    "detail": (f"剩 {int(graph_frames - done_frames)}/{graph_frames} 帧"
                               f" × {per_frame:.2f} 秒/帧（{source}）"),
                    "seconds": round(left, 1),
                })
                rate = round(per_frame, 3)
            elif total_steps:
                if step:
                    # 有实时步数（WS 精确追踪）：直接算还剩多少步
                    done_steps = step
                elif self._poll_sampling_start:
                    # 没有实时步数：用「已采样时长 ÷ 固定步速」反推已完成步数。
                    # 步速固定，所以剩余时间 = 总步数×步速 - 已用时间，
                    # 会随时间自然递减 —— 这正是倒计时要的。
                    sampled_s = (now - self._poll_sampling_start) / 1000.0
                    done_steps = min(total_steps, sampled_s / step_rate)
                else:
                    done_steps = 0
                left = max(0.0, (total_steps - done_steps) * step_rate)
                total_left += left
                breakdown.append({
                    "phase": "采样", "kind": "current",
                    "detail": f"剩 {total_steps - int(done_steps)}/{total_steps} 步 × {step_rate:.2f} 秒/步（{step_rate_src}）",
                    "seconds": round(left, 1),
                })
                rate = round(step_rate, 3)
        elif cur_phase:
            # 当前在别的阶段：用历史该阶段均值，没有就用经验值
            stat = phase_stats.get(cur_phase)
            if stat and stat.get("avg_s"):
                budget = stat["avg_s"]
                detail = f"该阶段历史平均 {budget:.1f} 秒"
            elif cur_phase in DEFAULT_PHASE_SECONDS:
                budget = DEFAULT_PHASE_SECONDS[cur_phase]
                detail = f"该阶段经验值 {budget:.1f} 秒"
                phase_confidence = "low"
            else:
                budget = None
                detail = None
            if budget is not None:
                # **扣掉已经待掉的时间** ——
                # 这一段已经跑了 3 分钟，就不能还按整段时长算。
                # 不扣的话，预计结束时刻会一直往后推，
                # 前端倒计时每次轮询都被重置，数字永远不动。
                spent = 0.0
                phase_started = self._poll_phase_start or task_start
                if phase_started and now > phase_started:
                    spent = (now - phase_started) / 1000.0
                left = max(0.0, budget - spent)
                total_left += left
                breakdown.append({
                    "phase": cur_phase, "kind": "current",
                    "detail": f"{detail}（已用 {spent:.0f} 秒）",
                    "seconds": round(left, 1),
                })

        # ── 后续阶段 ──
        # 历史均值优先，没有就用经验先验。
        # 加载与 VAE 这些阶段加起来也就两分钟左右，
        # 就算用先验值，误差也不敏感 —— 关键是不能不估。
        by_phase = {}
        for p in pending:
            by_phase.setdefault(p["phase"], []).append(p)
        for phase, nodes in by_phase.items():
            # 采样只算一次 —— 前面 current 段如果已经在算采样，
            # 这里就不能再加一遍（否则总步数被算两倍，ETA 翻倍）。
            if phase == "采样":
                if any(b.get("phase") == "采样" for b in breakdown):
                    continue
                if video_work and graph_frames:
                    # 视频：同样按帧算
                    segment_factor = 1 + timing_model.FALLBACK_VIDEO_SEGMENT_FACTOR * max(0, _seg_count - 1)
                    per_frame = frame_rate * segment_factor
                    done_frames = 0
                    if self._poll_sampling_start:
                        sampled_s = (now - self._poll_sampling_start) / 1000.0
                        done_frames = min(graph_frames, sampled_s / per_frame)
                    left = max(0.0, (graph_frames - done_frames) * per_frame)
                    total_left += left
                    breakdown.append({
                        "phase": phase, "kind": "pending",
                        "detail": f"{graph_frames} 帧 × {per_frame:.2f} 秒/帧（历史归纳）",
                        "seconds": round(left, 1),
                    })
                    continue
                total_steps = self._total_steps()
                if total_steps:
                    # 采样可能已经开始了，只是当前阶段的判断还没切过去。
                    # 一样要扣掉已采样时长 —— 否则阶段切换的那一瞬间，
                    # ETA 会从「全额」跳到「剩余」，差出好几十秒。
                    done_steps = 0
                    if self._poll_sampling_start:
                        sampled_s = (now - self._poll_sampling_start) / 1000.0
                        done_steps = min(total_steps, sampled_s / step_rate)
                    left = (total_steps - done_steps) * step_rate
                    total_left += left
                    breakdown.append({
                        "phase": phase, "kind": "pending",
                        "detail": f"{total_steps} 步 × {step_rate:.2f} 秒/步（{step_rate_src}）",
                        "seconds": round(left, 1),
                    })
                    continue
            stat = phase_stats.get(phase)
            if stat and stat.get("avg_s"):
                # avg_s 已经是**整个阶段**的历史平均耗时（见 phase_summary），
                # 不能再乘节点数 —— 乘了就等于把同一个阶段算了 N 遍。
                left = stat["avg_s"]
                detail = f"该阶段历史平均 {stat['avg_s']:.1f} 秒（{len(nodes)} 个节点）"
            elif phase in DEFAULT_PHASE_SECONDS:
                # 常量也是「每阶段」的经验值（加载模型 8 秒、VAE 解码 3 秒…），
                # 同样不能乘节点数。
                left = DEFAULT_PHASE_SECONDS[phase]
                detail = f"该阶段经验值 {left:.1f} 秒（{len(nodes)} 个节点）"
            else:
                # 没有先验的阶段（控制项、参数处理等）按每节点 1 秒粗算。
                # 只有这一类是「每节点」语义 —— 因为它们确实是按节点逐个执行的。
                left = DEFAULT_OTHER_SECONDS * len(nodes)
                detail = f"{len(nodes)} 个节点 × 粗算 {DEFAULT_OTHER_SECONDS:.1f} 秒"
            total_left += left
            breakdown.append({"phase": phase, "kind": "pending",
                              "detail": detail, "seconds": round(left, 1)})

        if not breakdown:
            # 什么依据都没有 —— 退回用同类工作流的总耗时
            if records:
                avg_total = sum(r["duration"] for r in records) / len(records)
                left = int(max(0, avg_total - elapsed_s))
                return {
                    "eta_end": now + left * 1000,
                    "eta_s": left,
                    "confidence": "low",
                    "basis": "按同类工作流历史总耗时",
                    "remaining_nodes": len(pending),
                    "rate": None,
                    "elapsed_s": int(elapsed_s),
                    "breakdown": [],
                }
            # 连历史都没有 —— 但也要给个结束时刻，
            # 不然前端会退回「剩余秒数快照」，每次刷新都跳一下。
            left = int(DEFAULT_PHASE_SECONDS["加载模型"] * 4
                       + (self._total_steps() or 0) * self._fixed_step_rate()
                       + DEFAULT_PHASE_SECONDS["VAE 解码"] * 4)
            return {
                "eta_end": now + left * 1000,
                "eta_s": left,
                "confidence": "low",
                "basis": "按经验值粗略估算",
                "remaining_nodes": len(pending), "rate": None,
                "elapsed_s": int(elapsed_s), "breakdown": [],
            }

        # 可信度：采样步速的来源定基调（采样是大头），
        # 当前若不在采样阶段，就看当前阶段的依据。
        sampling_live = any(b.get("kind") == "current" and b["phase"] == "采样" for b in breakdown)
        if sampling_live:
            confidence = rate_confidence
            basis = {
                "high": "按实测稳态步速推算",
                "medium": "按实测步速推算（尚含启动开销）",
                "low": "按经验步速估算",
            }[rate_confidence]
        else:
            confidence = phase_confidence
            basis = ("按各阶段历史耗时逐段估算" if phase_confidence == "medium"
                     else "按经验值粗略估算")

        # 视频任务用帧模型 —— 依据要说清楚
        #
        # ⚠ 这里**不含排队等待**：estimate_eta() 算的是「当前正在跑的任务」
        # 还要多久完成，它已经在执行了，不需要等后面排队的任务。
        # 之前把 queue_pending 里所有任务的时间全加进来，
        # 出现「采样到最后一帧（剩 0 秒），ETA 却说还要 72 分钟」——
        # 那 72 分钟是后面 2 个排队任务的时间，被错误地算到了当前任务头上。
        if video_work and graph_frames:
            if live_sampling_used:
                basis = f"按实测步速推算（{graph_frames} 帧）"
                confidence = "high"
            else:
                basis = f"按总帧数推算（{graph_frames} 帧，历史归纳的每帧耗时）"
                confidence = "medium" if self.timing.samples else "low"
        # 预计结束时刻 —— 前端拿它做倒计时，
        # 剩余时间由前端按「结束时刻 - 现在」实时算，
        # 所以数字会自己往下走，而不是每次轮询被重置。
        return {
            "eta_end": now + int(total_left * 1000),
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

        # ⚠ ComfyUI 连不上时，current / queue 是**上次连上时缓存的旧数据**。
        # 不能对外报成「正在执行」—— 实测 4070 的 ComfyUI 进程挂了
        # （8188 无监听），看板却还显示「采样 100/362 帧、执行中、还要 4 小时」。
        # 内存里的状态**保留**（恢复后能接上、档案也能正常落），
        # 只是这一份对外快照不暴露旧任务。
        if not self.online:
            return {
                "name": self.name,
                "url": self.base_url,
                "online": False,
                "error": self.error,
                "version": self.version,
                "gpu": self.gpu,
                "current": None,
                "eta": None,
                "total_nodes": self.graph_nodes,
                "nodes_done": self.nodes_done,
                "queue_running": [],
                "queue_pending": [],
                "recent": list(self.recent),
            }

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
