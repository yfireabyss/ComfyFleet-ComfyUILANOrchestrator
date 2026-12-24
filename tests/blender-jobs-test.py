"""Blender 渲染任务（worker 侧 blender_jobs.py）的单元测试。

不依赖真实 Blender / 计划任务 —— 只验证纯函数与作业单解析：
  · 路径换算（WSL /mnt/x ↔ Windows X:\\）
  · 帧范围解析（[1,120] / "1-120" / start_frame, end_frame）
  · 白模 --python-expr（Workbench 灰模 shading + 分辨率 + fps）
  · 输出帧收集与自然排序、PNG 尺寸解析
  · 作业单整理（缺 blend/script 应报错；缺省 outdir 落到默认产物目录下）
  · Windows 批处理参数引用

运行：
    python tests/blender-jobs-test.py
"""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "worker"))

import blender_jobs as bj  # noqa: E402

passed = 0
failed = 0
failures = []


def check(name, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        failures.append(f"{name} :: {detail}")
        print(f"  FAIL {name}  {detail}")


# ── 路径换算 ────────────────────────────────────────────────────────────
check("WSL->Win: /mnt/d/a/b -> D:\\a\\b",
      bj._to_win_path("/mnt/d/a/b") == r"D:\a\b", bj._to_win_path("/mnt/d/a/b"))
check("Win->WSL: D:\\a\\b -> /mnt/d/a/b",
      bj._to_wsl_path(r"D:\a\b") == "/mnt/d/a/b", bj._to_wsl_path(r"D:\a\b"))
check("Win->WSL 已是 WSL 路径时原样", bj._to_wsl_path("/mnt/c/x") == "/mnt/c/x")
check("Win 路径原样保留", bj._to_win_path(r"C:\x\y") == r"C:\x\y")

# ── 帧范围解析 ──────────────────────────────────────────────────────────
check("frames=[1,120]", bj._parse_frames({"frames": [1, 120]}) == (1, 120))
check("frames='1-120'", bj._parse_frames({"frames": "1-120"}) == (1, 120))
check("start_frame/end_frame", bj._parse_frames({"start_frame": 3, "end_frame": 9}) == (3, 9))
check("没有帧范围 -> (None,None)", bj._parse_frames({}) == (None, None))
check("坏格式 -> (None,None)", bj._parse_frames({"frames": "abc"}) == (None, None))

# ── 白模 python-expr ────────────────────────────────────────────────────
expr = bj._build_expr({}, True, [1344, 768], 24)
check("白模 expr 含 BLENDER_WORKBENCH", "BLENDER_WORKBENCH" in expr, expr)
check("白模 expr 含 SINGLE/单色 0.72", "SINGLE" in expr and "0.72" in expr)
check("white 需带分辨率", "resolution_x=1344" in expr and "resolution_y=768" in expr)
check("white 需带 fps", "fps=24" in expr)
expr2 = bj._build_expr({}, False, None, None)
check("非白模无选项目 expr 为空", expr2 == "", expr2)

# ── 默认产物目录归一化 ──────────────────────────────────────────────────
check("linux 默认 /tmp/ -> /tmp", bj._resolve_default_outdir("/tmp/", "linux") == "/tmp")
check("windows 默认 /tmp\\ -> C:\\tmp",
      bj._resolve_default_outdir("/tmp\\", "wsl") == "C:\\tmp",
      bj._resolve_default_outdir("/tmp\\", "wsl"))
check("windows 绝对路径归一化反斜杠",
      bj._resolve_default_outdir("/tmp/x", "wsl") == "C:\\tmp\\x")
check("// 相对目录视为未识别", bj._resolve_default_outdir("//", "linux") == "")

# ── 输出帧收集/排序 ─────────────────────────────────────────────────────
td = tempfile.mkdtemp(prefix="cf-blender-test-")
for n in ("frame_0010.png", "frame_0002.png", "frame_0001.png", "not_a_frame.txt"):
    with open(os.path.join(td, n), "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 30)
files = [os.path.basename(x) for x in bj._frame_files(td)]
check("帧收集只收图片并按自然序排序",
      files == ["frame_0001.png", "frame_0002.png", "frame_0010.png"], files)

# ── PNG 尺寸解析 ────────────────────────────────────────────────────────
png = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + (640).to_bytes(4, "big")
       + (360).to_bytes(4, "big") + b"\x08\x06\x00\x00\x00")
p = os.path.join(td, "size.png")
with open(p, "wb") as fh:
    fh.write(png)
check("PNG 尺寸解析 640x360", bj._png_size(p) == (640, 360), bj._png_size(p))

# ── 作业单整理 ──────────────────────────────────────────────────────────
_orig_detect = bj.detect
bj._DET_CACHE["val"] = {
    "installed": True, "mode": "linux", "exe": sys.executable,
    "version": "5.2.5", "default_outdir": "/tmp", "at": 0,
}
bj._DET_CACHE["at"] = 1e18
bj._mode = lambda: "linux"
try:
    try:
        bj._make_job({"id": 7, "task_no": 7, "prompt": {"fps": 24}})
        check("缺 blend/script 应报错", False, "没有抛错")
    except RuntimeError as exc:
        check("缺 blend/script 应报错", "blend" in str(exc) or "script" in str(exc), str(exc))
    with open(os.path.join(td, "scene.blend"), "wb") as fh:
        fh.write(b"BLENDER")
    job = bj._make_job({"id": 8, "task_no": 8, "prompt": {
        "blend": os.path.join(td, "scene.blend"), "white_model": True, "frames": [1, 3], "fps": 12,
    }})
    check("缺省 outdir 落在默认产物目录下", job["outdir_wsl"].startswith("/tmp/comfyfleet-blender-8"), job["outdir_wsl"])
    check("fps 默认/解析", job["fps"] == 12, job["fps"])
    check("白模引擎自动写入 expr", "BLENDER_WORKBENCH" in job["expr"], job["expr"])
    check("无 script -> script_mode=False", job["script_mode"] is False)
    # 默认 fps=24
    job2 = bj._make_job({"id": 9, "task_no": 9, "prompt": {"blend": os.path.join(td, "scene.blend")}})
    check("fps 缺省 24", job2["fps"] == 24, job2["fps"])
    # script 模式
    job3 = bj._make_job({"id": 10, "task_no": 10, "prompt": {
        "blend": os.path.join(td, "scene.blend"), "script": os.path.join(td, "white.py"),
    }})
    check("script 模式", job3["script_mode"] is True and job3["expr"] == "", job3["expr"])
finally:
    bj.detect = _orig_detect
    bj._DET_CACHE["val"] = None

# ── Windows 批处理参数引用 ──────────────────────────────────────────────
check("含空格参数加引号", bj._quote_win_arg("C:\\a b\\x") == '"C:\\a b\\x"')
check("普通参数不加引号", bj._quote_win_arg("-b") == "-b")

# ── 清理 ────────────────────────────────────────────────────────────────
import shutil
shutil.rmtree(td, ignore_errors=True)

print(f"\n{passed} passed, {failed} failed")
if failures:
    for f in failures:
        print("  FAIL:", f)
    sys.exit(1)
