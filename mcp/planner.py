"""视频任务分段与选卡规划器（纯函数，无 LLM 依赖）。

依据 serv 上报的各 worker 能力（capabilities）做真实匹配，不臆造主机/显存。

任务类型（task_kind）与分工规约：
  image       图片/定妆照       → 优先 8G 的 4060（r9000p）
  tts         语音合成          → 优先 4060
  asr         语音识别          → 优先 4060
  video_short 单段 ≤5s 短视频   → 4070/5060ti 大卡（4060 不接任何视频）
  video_long  多段长视频/续接   → 12G+ 大卡（4070/5060ti）；4070 每段 <277 帧（5+17k 最高 260），362 帧/段只发 5060ti
  H3 默认必须挂 turbo LoRA：R2V/ControlNet/Multiframe 用 minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors（4 步）；T2V/I2V/FL2V 用 minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors（8 步）；确需非 turbo 传 allow_no_turbo=true（无 turbo 最多 12 步）；提交时 MCP 校验，超限拒绝（除非 allow_high_steps=true）

分段规则：
  - 总时长 ≤ 每段时长 → 单段 video_short
  - 总时长 > 每段时长 → 切成 N 段，每段 video_short；
    段间衔接（H3 潜变量掩码续接 / 上下文窗口）需要 video_long 能力的大卡承接。
  - 帧数按 H3 帧网格对齐：frames = 5 + 17*k，取最接近「时长 × fps」的合法值。
"""

from typing import Any, Dict, List, Optional

# H3 帧网格：合法帧数 = 5 + 17k（k≥1）
FRAME_BASE = 5
FRAME_STEP = 17
MIN_FRAMES = 5 + 17  # 单段最小（约 0.9s @24fps）

# 各任务类型的优先选卡策略：小显存优先（把大卡留给长视频）
KIND_VRAM_PREF = {
    "image": "small",
    "tts": "small",
    "asr": "small",
    "video_short": "large",
    "video_long": "large",
}

# 单段视频默认时长（秒）
DEFAULT_SEGMENT_SECONDS = 5.0
# 默认帧率
DEFAULT_FPS = 24.0


def align_frames(seconds: float, fps: float = DEFAULT_FPS) -> int:
    """把时长对齐到 H3 帧网格（5+17k），返回合法帧数。"""
    raw = max(1.0, float(seconds) * float(fps))
    k = max(1, round((raw - FRAME_BASE) / FRAME_STEP))
    return FRAME_BASE + FRAME_STEP * k


def _worker_kinds(w: Dict[str, Any]) -> List[str]:
    caps = w.get("capabilities") or {}
    kinds = caps.get("kinds") or []
    if isinstance(kinds, str):
        try:
            import json
            kinds = json.loads(kinds)
        except Exception:
            kinds = []
    return [str(k) for k in kinds if k]


def _worker_vram(w: Dict[str, Any]) -> float:
    caps = w.get("capabilities") or {}
    try:
        return float(caps.get("vram_gb") or 0)
    except (TypeError, ValueError):
        return 0.0


def _pick_worker(kind: str, workers: List[Dict[str, Any]], explicit: str = "") -> Optional[Dict[str, Any]]:
    """按能力 + 显存偏好选一台主机。explicit 非空时按主机名精确匹配。"""
    if explicit:
        for w in workers:
            if str(w.get("name") or "") == explicit:
                if kind in _worker_kinds(w):
                    return w
        return None
    cands = [w for w in workers if kind in _worker_kinds(w)]
    if not cands:
        return None
    pref = KIND_VRAM_PREF.get(kind, "large")
    if pref == "small":
        # 小显存优先，同显存按名字排序保证稳定
        cands.sort(key=lambda w: (_worker_vram(w), str(w.get("name") or "")))
    else:
        cands.sort(key=lambda w: (-_worker_vram(w), str(w.get("name") or "")))
    return cands[0]


def _worker_brief(w: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not w:
        return {}
    caps = w.get("capabilities") or {}
    insts = w.get("instances") or {}
    if isinstance(insts, str):
        try:
            import json
            insts = json.loads(insts)
        except Exception:
            insts = {}
    return {
        "name": w.get("name") or "",
        "vram_gb": _worker_vram(w),
        "platform": caps.get("platform") or "",
        "kinds": _worker_kinds(w),
        # ComfyUI 实例名（如 4060 / 4070 / 5060ti）：target_instance 填这个
        "instances": sorted(insts.keys()) if isinstance(insts, dict) else [],
    }


def plan_video(total_seconds: float,
               segment_seconds: float = DEFAULT_SEGMENT_SECONDS,
               fps: float = DEFAULT_FPS,
               workers: Optional[List[Dict[str, Any]]] = None,
               explicit_short: str = "",
               explicit_long: str = "",
               title: str = "") -> Dict[str, Any]:
    """规划长视频分段。纯函数，只依据传入的能力清单。"""
    workers = workers or []
    total_seconds = float(total_seconds)
    segment_seconds = float(segment_seconds or DEFAULT_SEGMENT_SECONDS)
    if total_seconds <= 0:
        return {"ok": False, "error": "总时长必须 > 0"}

    # 分段：每段最多 segment_seconds 秒
    n_seg = max(1, int(-(-total_seconds // segment_seconds)))  # 向上取整
    segs = []
    for i in range(n_seg):
        start = i * segment_seconds
        end = min(total_seconds, start + segment_seconds)
        dur = end - start
        frames = align_frames(dur, fps)
        segs.append({
            "seg": i + 1,
            "start_s": round(start, 2),
            "end_s": round(end, 2),
            "duration_s": round(dur, 2),
            "frames": frames,
            "task_kind": "video_short",
        })

    multi = n_seg > 1
    short_w = _pick_worker("video_short", workers, explicit_short)
    long_w = _pick_worker("video_long", workers, explicit_long) if multi else None

    notes = []
    if not short_w:
        notes.append("没有可承接 video_short 的主机（需声明 video_short 能力且显存 ≥12G；4060 不接视频）")
    if multi and not long_w:
        notes.append("多段续接需要 video_long 主机（≥12G），当前没有可承接的主机")

    if notes:
        return {
            "ok": False,
            "error": "；".join(notes),
            "segments": segs,
            "hint": "可先用 list_workers_capabilities 查看各主机能力，或在片源主机下载模型后重报能力",
        }

    for s in segs:
        s["host"] = short_w.get("name") or ""
        s["target_instance"] = ""  # 留空，由 serv 按能力派卡

    out: Dict[str, Any] = {
        "ok": True,
        "title": title or "",
        "total_seconds": total_seconds,
        "segment_seconds": segment_seconds,
        "fps": fps,
        "segments": segs,
        "segment_host": _worker_brief(short_w),
        "multi_segment": multi,
        "submit_order": [
            "按 seg 顺序逐段 submit_task（每段 task_kind=video_short、title 用任务原文+段号）",
            "每段完成后由 video_long 主机做段间衔接与最终拼接",
        ],
    }
    if multi:
        out["continuation_host"] = _worker_brief(long_w)
        out["continuation_kind"] = "video_long"
    return out


def plan_media(kind: str, workers: List[Dict[str, Any]], explicit: str = "") -> Dict[str, Any]:
    """规划图片/TTS/ASR 类任务：选一台可承接的主机。"""
    kind = str(kind or "")
    if kind not in ("image", "tts", "asr"):
        return {"ok": False, "error": f"不支持的任务类型：{kind}（仅 image/tts/asr）"}
    w = _pick_worker(kind, workers, explicit)
    if not w:
        return {"ok": False, "error": f"没有可承接 {kind} 的主机"}
    return {
        "ok": True,
        "kind": kind,
        "task_kind": kind,
        "host": _worker_brief(w),
        "target_instance": "",
        "hint": "submit_task 时带 task_kind 并留空 target_instance，由 serv 按能力派卡",
    }


def capabilities_table(workers: List[Dict[str, Any]]) -> Dict[str, Any]:
    """把 /api/workers 的结果整理成能力清单。"""
    rows = []
    for w in workers or []:
        rows.append(_worker_brief(w))
    return {"ok": True, "workers": rows, "count": len(rows)}


def _demo():
    """自检：用模拟能力清单打印一个 18 秒 → 分段的结果。"""
    sample = [
        {"name": "r9000p", "capabilities": {"platform": "wsl", "vram_gb": 8, "kinds": ["tts", "asr", "image"]}},
        {"name": "10600", "capabilities": {"platform": "wsl", "vram_gb": 15.9, "kinds": ["tts", "asr", "image", "video_short", "video_long"]}},
    ]
    import json
    print("=== 18 秒视频分段 ===")
    print(json.dumps(plan_video(18, 5, 24, sample, title="演示"), ensure_ascii=False, indent=2))
    print("=== 单张图片 ===")
    print(json.dumps(plan_media("image", sample), ensure_ascii=False, indent=2))
    print("=== 能力清单 ===")
    print(json.dumps(capabilities_table(sample), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _demo()
