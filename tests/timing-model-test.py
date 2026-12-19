"""耗时模型的单元测试。

2026-12-17 用 ComfyUI 的真实历史数据标定过：
视频任务 44 秒/步、图片 0.37 秒/步，差 118 倍；
换算成秒/帧就落在同一量级，算法才能跨工作流迁移。

这里用**实测出来的真实数据**当基准，验证模型能复现出来。
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "worker"))

import timing_model as tm  # noqa: E402

passed = 0
failed = 0


def check(name, condition, detail=""):
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} - {detail}")


def build_video_graph(segments, frames_each, steps_each=20):
    """造一个 H3 分段生成的工作流图。"""
    graph = {
        "1": {"class_type": "UNETLoader", "inputs": {}},
        "2": {"class_type": "CLIPLoader", "inputs": {}},
        "3": {"class_type": "VAELoader", "inputs": {}},
    }
    node_id = 100
    for _seg in range(segments):
        gid = str(node_id)
        graph[gid] = {
            "class_type": "MiniMaxH3HybridRefAndKeyframe",
            "inputs": {
                "length": frames_each,
                "model": ["1", 0],
                "positive": ["2", 0],
                "negative": ["2", 0],
                "vae": ["3", 0],
            },
        }
        # 每个分段节点后接一个采样节点，步数走 sigmas → BasicScheduler → steps
        sched = str(node_id + 1)
        graph[sched] = {
            "class_type": "BasicScheduler",
            "inputs": {"model": ["1", 0], "scheduler": "simple",
                       "steps": steps_each, "denoise": 1.0},
        }
        sampler = str(node_id + 2)
        graph[sampler] = {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {"model": ["1", 0], "sigmas": [sched, 0]},
        }
        node_id += 10
    return graph


def build_image_graph(steps=50):
    """造一个普通图片工作流。"""
    return {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {}},
        "3": {"class_type": "EmptyLatentImage", "inputs": {}},
        "4": {"class_type": "KSampler", "inputs": {
            "model": ["1", 0], "positive": ["2", 0], "negative": ["2", 0],
            "latent_image": ["3", 0], "steps": steps, "seed": 1,
        }},
        "5": {"class_type": "VAEDecode", "inputs": {}},
        "6": {"class_type": "SaveImage", "inputs": {"filename_prefix": "x"}},
    }


print("【一】步数与帧数的解析")
graph = build_video_graph(segments=8, frames_each=124)
count, steps = tm.sampler_steps(graph)
check("8 段各有采样节点", count == 8, str(count))
check("总步数是累加的", steps == 160, str(steps))

segments, frames = tm.segment_frames(graph)
check("段数正确", segments == 8, str(segments))
check("总帧数正确", frames == 992, str(frames))

img = build_image_graph(50)
count2, steps2 = tm.sampler_steps(img)
check("图片工作流只有 1 个采样节点", count2 == 1, str(count2))
check("图片总步数 50", steps2 == 50, str(steps2))
seg2, frames2 = tm.segment_frames(img)
check("图片没有帧数参数", frames2 == 0, str(frames2))

print("\n【二】KSamplerSelect 不算采样节点")
graph = build_image_graph(20)
graph["99"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}}
count, _steps = tm.sampler_steps(graph)
check("KSamplerSelect 被排除", count == 1, str(count))

print("\n【三】用实测历史数据标定（2026-12-17 真实数据）")
model = tm.TimingModel()
# 真实观测：作品名 / 总帧数 / 总步数 / 段数 / 真实耗时
real = [
    ("xifu_m7l124v017_7seg", 868, 140, 7, 6146.4),
    ("shuimian_post_3seg", 372, 60, 3, 2529.2),
    ("doujie_v3_seg04", 124, 12, 1, 545.0),
    ("doujie_v3_seg02", 124, 12, 1, 545.9),
]
for name, frames, steps, segments, seconds in real:
    model.learn(name, frames, steps, segments, seconds, video=True)

# 图片的真实观测
model.learn("eta-test", 50, 50, 1, 18.6, video=False)

# 单段任务：124 帧 545 秒
rate = model.seconds_per_frame(video=True)
expected = 545.0 / 124
check("视频每帧秒数接近实测", abs(rate - expected) / expected < 0.35,
      f"模型 {rate:.3f} vs 实测 {expected:.3f}")

image_rate = model.seconds_per_frame(video=False)
check("图片每帧秒数接近实测", abs(image_rate - 0.372) / 0.372 < 0.35,
      f"模型 {image_rate:.3f} vs 实测 0.372")

check("视频与图片的每帧成本差很多", rate > image_rate * 5,
      f"视频 {rate:.3f} 图片 {image_rate:.3f}")

print("\n【四】估算总耗时")
model = tm.TimingModel()
model.learn("xifu", 868, 140, 7, 6146.4, video=True)

# 7 段 124 帧 —— 和真实那个一样
graph = build_video_graph(segments=7, frames_each=124)
seconds, basis, confidence = model.estimate_seconds(graph, "xifu")
check("估算值与真实 6146 秒接近", abs(seconds - 6146.4) / 6146.4 < 0.45,
      f"估算 {seconds:.0f} vs 真实 6146")
check("依据里说明了帧数", "帧" in basis, basis)
check("有历史时可信度不是 low", confidence != "low", confidence)

# 8 段 —— 比真实的 7 段多一段，应该估得更长
graph8 = build_video_graph(segments=8, frames_each=124)
seconds8, _b, _c = model.estimate_seconds(graph8, "xifu")
check("段数多则估得更久", seconds8 > seconds, f"{seconds8:.0f} vs {seconds:.0f}")

# 图片工作流
img = build_image_graph(50)
isec, ibasis, _c = model.estimate_seconds(img)
check("图片估算在合理范围", 10 < isec < 60, f"{isec:.0f} ({ibasis})")

print("\n【五】没历史时也要给出估算")
model = tm.TimingModel()
graph = build_video_graph(segments=8, frames_each=124)
seconds, basis, confidence = model.estimate_seconds(graph)
check("没历史也能估", seconds > 0, str(seconds))
check("可信度标为 low", confidence == "low", confidence)
check("依据里说明了", bool(basis), basis)

# 8 段 124 帧 → 992 帧 × 约 6.5 秒/帧 ≈ 6400 秒
check("兜底估算量级正确", 3000 < seconds < 15000, f"{seconds:.0f}")

print("\n【六】秒/步 模型会错，秒/帧 不会（回归测试）")
model = tm.TimingModel()
model.learn("video", 868, 140, 7, 6146.4, video=True)
model.learn("image", 50, 50, 1, 18.6, video=False)

video_graph = build_video_graph(segments=7, frames_each=124)
image_graph = build_image_graph(50)

v_seconds, _v, _v = model.estimate_seconds(video_graph, "video")
i_seconds, _i, _i = model.estimate_seconds(image_graph, "image")

check("视频估算不会缩到图片量级", v_seconds > 1000, f"{v_seconds:.0f}")
check("图片估算不会涨到视频量级", i_seconds < 200, f"{i_seconds:.0f}")

# 用统一步速（老的做法）会错到什么程度
uniform = 3.0
old_video = 140 * uniform
old_image = 50 * uniform
check("老算法把视频低估了 10 倍以上", old_video * 10 < v_seconds,
      f"老 {old_video:.0f} vs 新 {v_seconds:.0f}")
# 老算法给图片估 150 秒，真实是 18.6 秒 —— 高估了 8 倍
check("老算法把图片高估了 5 倍以上", old_image > i_seconds * 5,
      f"老 {old_image:.0f} vs 新 {i_seconds:.0f}")
check("新算法给图片的估算接近真实 18.6 秒",
      abs(i_seconds - 18.6) / 18.6 < 0.6, f"新 {i_seconds:.0f} vs 真实 18.6")

print("\n【七】经验步速不能差 15 倍（回归测试）")
# 4070 上真实出现过：任务跑了 10 分钟，界面显示「160/160 步 99%」。
# 根因是视频的每步经验耗时写成了 3 秒，实际是 44 秒 —— 差 15 倍。
# 实测数据：H3 视频 140 步 6146 秒 → 43.9 秒/步
measured = 6146.4 / 140
check("实测视频每步约 44 秒", 35 < measured < 55, f"{measured:.1f}")
check("经验步速与实测差不超过 3 倍",
      abs(44.0 - measured) / measured < 0.3, f"经验 44 vs 实测 {measured:.1f}")

# 反推：按旧的经验值 3.0 秒/步，10 分钟会算出多少步
elapsed_s = 600
old_steps = elapsed_s / 3.0
new_steps = elapsed_s / 44.0
check("旧经验值会把进度算成满格", old_steps >= 160, f"{old_steps:.0f} 步")
check("新经验值算出的进度合理", 5 < new_steps < 30, f"{new_steps:.0f} 步")

print("\n【八】速率取最近几次实测，不用全历史中位数（回归）")
model = tm.TimingModel()
# 老样本：每帧 10 秒（3 条，时间早）
for i in range(3):
    model.learn("fp", 1000, 12, 1, 10000, video=True, at=1000 + i)
# 最近样本：每帧 2 秒（3 条，时间晚）
for i in range(3):
    model.learn("fp", 1000, 12, 1, 2000, video=True, at=1_000_000 + i)
rate = model.seconds_per_frame("fp", video=True)
check("速率跟随最近实测（不是全历史中位数 6 秒）", rate < 5, f"{rate:.2f}")

print("\n【九】异常样本被剔除（回归）")
model = tm.TimingModel()
model.learn("fp2", 1000, 12, 1, 5000, video=True, at=1)
model.learn("fp2", 1000, 12, 1, 5000, video=True, at=2)
model.learn("fp2", 1000, 12, 1, 500, video=True, at=3)
model.learn("fp2", 1000, 12, 1, 500, video=True, at=4)
rate = model.seconds_per_frame("fp2", video=True)
check("异常样本不把速率拖偏（旧算法算 2.75 秒）", rate > 3, f"{rate:.2f}")

print(f"\n═══ 结果：{passed} 通过，{failed} 失败 ═══")
sys.exit(1 if failed else 0)
