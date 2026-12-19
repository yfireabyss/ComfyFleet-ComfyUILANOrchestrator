"""ComfyUI 耗时模型。

2026-12-17 实测得出的结论（用 /api/jobs 的 execution_start_time /
execution_end_time 拿真实执行时长，与 /history 的 prompt 图交叉验证）：

**耗时 ∝ 总帧数，不是 ∝ 总步数。**

| 作品                        | 采样节点 | 总步数 | 总帧数 | 真实耗时 | 秒/步 | 秒/帧 |
|-----------------------------|---------|--------|--------|---------|-------|-------|
| xifu_m7l124v017_7seg        |    7    |   140  |   868  | 6146.4s | 43.90 | 7.08 |
| shuimian_post_3seg          |    3    |    60  |   372  | 2529.2s | 42.15 | 6.80 |
| doujie_v3_seg04             |    1    |    12  |   124  |  545.0s | 45.41 | 4.40 |
| doujie_v3_seg02             |    1    |    12  |   124  |  545.9s | 45.50 | 4.40 |
| eta-test（图片，1 帧/步）    |    1    |    50  |    50  |   18.6s |  0.37 | 0.37 |

看「秒/步」这一列：图片 0.37，视频 43.90，**差 118 倍**。
用同一个经验步速去估，两边必然一边差几十倍。
但看「秒/帧」这一列：视频任务落在 4.40 ~ 7.08（差 1.6 倍），
图片任务是 0.37（因为图片本来就是 1 帧/步）。

所以**必须按帧算**，而且**图片与视频要分开** ——
视频的每帧很贵（要跑 VAE 解码、时序注意力），图片的每帧很便宜。

秒/帧的差异来源也很清楚：
- 单段生成（doujie）：4.40 秒/帧，没有跨段上下文开销
- 多段生成（xifu 7 段）：7.08 秒/帧，每段都要重建上下文
所以段数越多，每帧越贵。

据此得出估算公式：

    总耗时 ≈ 总帧数 × 每帧秒数 × 段数系数

其中每帧秒数优先从**同类历史任务**归纳（按工作流指纹），
没有就用全局中位数兜底。

---

排队等待时间同样要算进去 —— ComfyUI 是**严格串行**的，
队列里第 N 个任务要等前面 N-1 个全部跑完。
这一点以前完全漏了，导致 7 个任务排队时
看板却说「当前这个 20 分钟后完成」，实际最后一个要等 2 小时。
"""

import json
import statistics

# 采样执行节点的类名特征。
# 注意：KSamplerSelect 只是「选采样器」，不算采样执行 —— 排除它，
# 否则会多算一个节点。
SAMPLER_PREFIXES = ("KSampler", "SamplerCustom")

# 生成视频帧数的输入参数名（不同节点叫法不一样）
FRAME_INPUT_NAMES = ("length", "num_frames", "frames", "video_length",
                     "frame_count", "n_frames")

# 视频模型特征：类名里带 MiniMaxH3 / Video / AnimateDiff 之类
VIDEO_CLASS_HINTS = ("minimaxh3", "videogeneration", "animatediff",
                     "hunyuanvideo", "wan", "ltxvideo", "svd")

# 兜底常数（实测得来的中位数量级，仅在没有历史时用）
FALLBACK_IMAGE_SECONDS_PER_FRAME = 0.40   # 图片：约 0.4 秒/帧
FALLBACK_VIDEO_SECONDS_PER_FRAME = 6.50   # 视频：约 6.5 秒/帧
# 多段生成的额外开销系数。
# ⚠ 公式是 **1 + 系数 × (段数 - 1)**，不是「系数 × 段数」——
# 后者会把 8 段算成 8 倍开销，估算直接翻 4 倍。
#
# 实测标定：单段 4.40 秒/帧，7 段 7.08 秒/帧。
# 反推：7.08 / 4.40 = 1.61 → 系数 = 0.61 / 6 ≈ 0.10
FALLBACK_VIDEO_SEGMENT_FACTOR = 0.10      # 多段生成的额外开销

# 每段生成的前置开销（加载模型、编码提示词、VAE 解码等）。
#
# ⚠ 这个常数**不能**加到总耗时里 ——
# 前置开销在 ETA 的「阶段」估算里已经单独算过了，
# 这里再加一遍就是重复计算。
# 实测：一次 8 段视频的总耗时里，非采样部分约占 3~5 分钟；
# 但那些时间是按阶段单独估的，不该混进「采样耗时」里。
#
# 保留这个常量只为文档说明，estimate_seconds 里不再加它。
FIXED_OVERHEAD_SECONDS = 0.0


def _is_sampler_exec(node):
    """判断节点是不是**采样执行**节点。

    KSamplerSelect 只是选采样算法，不执行采样 —— 必须排除，
    否则节点数会多算一个。
    """
    if not isinstance(node, dict):
        return False
    cls = node.get("class_type", "") or ""
    if "SamplerSelect" in cls:
        return False
    return any(cls.startswith(p) for p in SAMPLER_PREFIXES)


def _resolve_scalar(graph, link, depth=0):
    """把 ComfyUI 的连线引用解析成实际数值。

    步数的链是：sigmas → BasicScheduler → steps → PrimitiveInt.value
    H3 的 SamplerCustomAdvanced 没有 steps 输入，得顺着 sigmas 找。
    """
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
        cls = node.get("class_type", "") or ""
        inputs = node.get("inputs") or {}
        if cls.startswith(("Primitive", "Int", "Float")):
            value = inputs.get("value")
            return int(value) if isinstance(value, (int, float)) else None
        if "steps" in inputs:
            return _resolve_scalar(graph, inputs["steps"], depth + 1)
    return None


def sampler_steps(graph):
    """返回 (采样节点数, 总步数)。

    H3 这类分段生成有**多个**采样节点，各段各有步数 ——
    总步数要**加起来**，取最大的那个会严重低估。
    """
    count = 0
    total = 0
    for node in (graph or {}).values():
        if not _is_sampler_exec(node):
            continue
        inputs = (node.get("inputs") or {})
        if not any(k in inputs for k in ("steps", "sigmas", "sigmas_from_model")):
            continue
        count += 1
        if "steps" in inputs:
            value = _resolve_scalar(graph, inputs["steps"])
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
                        value = _resolve_scalar(graph, up_inputs["steps"])
                        if value:
                            total += value
    return count, total


def segment_frames(graph):
    """返回 (生成视频的段数, 总帧数)。

    段数 = 带帧数参数的生成节点个数（多段生成就是多个节点）。
    总帧数 = 各段帧数加起来。
    """
    segments = 0
    total = 0
    for node in (graph or {}).values():
        if not isinstance(node, dict):
            continue
        cls = node.get("class_type", "") or ""
        inputs = node.get("inputs") or {}
        frames = None
        for key in FRAME_INPUT_NAMES:
            value = inputs.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                frames = int(value)
                break
        if not frames:
            continue
        # 只算「生成」节点，排除 context/trim 这类处理节点
        low = cls.lower()
        if any(h in low for h in ("context", "trim", "concat", "combine", "save")):
            continue
        segments += 1
        total += frames
    return segments, total


def is_video_workflow(graph):
    """判断这是不是一个视频生成工作流。"""
    for node in (graph or {}).values():
        if not isinstance(node, dict):
            continue
        cls = (node.get("class_type", "") or "").lower()
        if any(hint in cls for hint in VIDEO_CLASS_HINTS):
            return True
    # 有帧数参数也说明是视频
    segments, frames = segment_frames(graph)
    return bool(segments and frames)


class TimingModel:
    """从历史任务里学出来的耗时模型。

    数据来源：ComfyUI 的 `GET /api/jobs`（含 execution_start_time /
    execution_end_time，即真实执行时长）+ `GET /history`（含完整 prompt 图）。

    按**工作流指纹**分组 —— 同结构的任务互相可迁移。
    指纹算不出来时退回全局统计。
    """

    def __init__(self):
        # 指纹 → {"seconds", "frames", "steps", "segments", "at", "samples"}
        self.by_fingerprint = {}
        # 全局样本：每条是 {"frames", "seconds", "segments", "video"}
        self.samples = []

    # ---------------------------------------------------------------- 学习

    # 只取最近这么多次实测来估速率。
    # 机器状态会变（显存压力、别的任务抢占），老样本会把速率拉偏 ——
    # 同一个 3 段 763 帧工作流，实测每帧在 3.38 ~ 7.85 秒之间波动。
    RECENT_SAMPLES = 5

    def learn(self, fingerprint, frames, steps, segments, seconds, video, at=None):
        """记一条历史观测。

        `at` 是这条观测的结束时刻（毫秒时间戳），用来判断「最近几次」；
        没有就按写入顺序算（后写的算更新）。
        """
        if not seconds or seconds <= 0:
            return
        sample = {
            "frames": frames or 0,
            "steps": steps or 0,
            "segments": segments or 0,
            "seconds": float(seconds),
            "video": bool(video),
        }
        if at is not None:
            sample["at"] = float(at)
        self.samples.append(dict(sample))
        # 只保留最近 200 条，防止无限增长
        if len(self.samples) > 200:
            self.samples = self.samples[-200:]
        if not fingerprint:
            return
        entry = self.by_fingerprint.setdefault(
            fingerprint, {"samples": [], "at": 0})
        entry["samples"].append(dict(sample))
        if len(entry["samples"]) > 20:
            entry["samples"] = entry["samples"][-20:]
        entry["at"] = max(entry["at"], int(seconds))

    # ---------------------------------------------------------------- 查询

    def _median(self, values):
        values = [v for v in values if v and v > 0]
        return statistics.median(values) if values else None

    def _robust_median(self, rates):
        """中位数 + 离群剔除。

        同一个 3 段 763 帧工作流，实测每帧在 3.38 ~ 7.85 秒之间
        （机器负载不同），偶尔还有失败/中断任务给出的离谱值
        （实测 0.80 秒/帧）。直接取全量中位数会被这些样本拖偏。

        规则：样本不少于 3 条时，先算中位数，把偏离中位数 2.5 倍
        以上的丢掉，再对剩下的取中位数。
        """
        values = [v for v in rates if v and v > 0]
        if not values:
            return None
        m = statistics.median(values)
        if len(values) < 3 or not m or m <= 0:
            return m
        kept = [v for v in values if m / 2.5 <= v <= m * 2.5]
        return statistics.median(kept) if kept else m

    def seconds_per_frame(self, fingerprint=None, video=True):
        """估计「每帧多少秒」。

        优先用**同类历史**（同指纹），没有就用同类型的全局样本，
        再没有就用兜底常数。

        **只取最近几次实测**（`RECENT_SAMPLES` 条，按结束时刻排序）——
        机器状态（显存压力、别的任务抢占）会变，太老的样本不反映现在。

        多段生成的每帧更贵（要重建上下文），所以这里按段数修正：
        段数 1 的基准，段数 N 乘一个系数。
        """
        pool = []
        if fingerprint and fingerprint in self.by_fingerprint:
            pool = [s for s in self.by_fingerprint[fingerprint]["samples"]
                    if s["frames"] and s["video"] == video]
        if not pool:
            pool = [s for s in self.samples if s["frames"] and s["video"] == video]

        # 按观测时刻取最近的几条；没有时间戳的按写入顺序（后写的更新）
        pool = sorted(enumerate(pool),
                      key=lambda it: (it[1].get("at") or 0, it[0]))
        pool = [s for _i, s in pool][-self.RECENT_SAMPLES:]

        rates = []
        for s in pool:
            if not s["frames"]:
                continue
            per_frame = s["seconds"] / s["frames"]
            # 把历史样本归一到「单段基准」：多段生成的每帧里含上下文开销，
            # 除以段数系数才能跟单段样本放在一起比
            if s["segments"] > 1:
                per_frame /= (1 + FALLBACK_VIDEO_SEGMENT_FACTOR * (s["segments"] - 1))
            rates.append(per_frame)
        rate = self._robust_median(rates)
        if rate is None:
            rate = (FALLBACK_VIDEO_SECONDS_PER_FRAME if video
                    else FALLBACK_IMAGE_SECONDS_PER_FRAME)
        return rate

    def estimate_seconds(self, graph, fingerprint=None):
        """估算一个任务的总耗时（秒）。

        返回 (秒数, 依据说明, 可信度)。
        """
        sampler_count, total_steps = sampler_steps(graph)
        segments, total_frames = segment_frames(graph)
        video = is_video_workflow(graph)

        if video and total_frames:
            rate = self.seconds_per_frame(fingerprint, video=True)
            # 多段生成每帧更贵
            factor = 1 + FALLBACK_VIDEO_SEGMENT_FACTOR * max(0, segments - 1)
            seconds = total_frames * rate * factor
            basis = (f"{segments} 段 × {total_frames // max(1, segments)} 帧 = {total_frames} 帧"
                     f" × {rate:.2f} 秒/帧"
                     + (f" × {factor:.2f}（多段开销）" if segments > 1 else ""))
            confidence = "medium" if self.samples else "low"
            return seconds, basis, confidence

        if total_steps:
            rate = self.seconds_per_frame(fingerprint, video=False)
            seconds = total_steps * rate
            basis = f"{total_steps} 步 × {rate:.3f} 秒/步"
            confidence = "medium" if self.samples else "low"
            return seconds, basis, confidence

        # 什么都不知道 —— 粗算
        return 60.0, "无法解析（粗算）", "low"

    # ---------------------------------------------------------------- 存档

    def to_dict(self):
        return {
            "by_fingerprint": self.by_fingerprint,
            "samples": self.samples[-200:],
        }

    def load_dict(self, data):
        if not isinstance(data, dict):
            return
        self.by_fingerprint = data.get("by_fingerprint") or {}
        self.samples = data.get("samples") or []
