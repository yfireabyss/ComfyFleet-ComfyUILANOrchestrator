"""语音节点模型完整性自检的单元测试。

背景（job #9008，2026-12-21）：r9000p 的 E:\\05-Models\\speech\\sensevoice\\model.pt
在**未完成的拷贝**过程中被执行 —— 当时只有 422MB（正常 936MB），尾部全是 0，
torch.load 抛的是
  "PytorchStreamReader failed reading zip archive: failed finding central directory"
完全看不出「文件没拷完」，白排查了一轮。

现在 _check_torch_archive 在加载前读文件末尾 64KB 自检，把根因直接写进报错。
本测试用真实的坏文件形态（截断 + 尾部补零）验证：
  - 旧行为（不加自检，直接 torch.load）会抛 PytorchStreamReader 晦涩错误；
  - 新行为抛中文可读错误，且点名「尾部全 0 / 大小不符」。
"""

import importlib.util
import os
import sys
import tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")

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


def load_nodes():
    """按文件路径加载 comfyui-speech/nodes.py（它不是包，不能直接 import）。"""
    path = os.path.join(ROOT, "comfyui-speech", "nodes.py")
    spec = importlib.util.spec_from_file_location("cf_speech_nodes_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_valid_zip(path, payload_bytes=200000):
    """造一个真正的 zip 存档（结构等价于 torch 的 .pt 容器）。"""
    import zipfile

    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("model/data.pkl", b"\x80\x02}q\x00.")
        zf.writestr("model/data/0", b"\x00" * payload_bytes)
    return os.path.getsize(path)


def make_truncated_with_zero_tail(path, valid_size, keep_ratio=0.45, total_size=None):
    """模拟「拷贝到一半」的坏文件：前面是有效数据，后面整段补 0。"""
    total = total_size if total_size is not None else valid_size
    keep = int(valid_size * keep_ratio)
    with open(path, "wb") as fh:
        fh.write(b"\x00" * total)
        fh.seek(0)
    # 把有效部分写回去（保留 zip 头，但中央目录已被 0 覆盖）
    src = path + ".src"
    make_valid_zip(src)
    with open(src, "rb") as s, open(path, "r+b") as d:
        d.write(s.read(keep))
    os.unlink(src)
    return total


def make_truncated_no_zero(path, keep_bytes):
    """模拟「文件被截断」：既没有中央目录，尾部也不是 0。"""
    src = path + ".src"
    make_valid_zip(src)
    with open(src, "rb") as s:
        head = s.read(keep_bytes)
    with open(path, "wb") as d:
        d.write(head)
    os.unlink(src)
    return len(head)


def expect_runtime_error(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except RuntimeError as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001 - 记录非预期异常类型
        return f"__WRONG_TYPE__{type(exc).__name__}: {exc}"
    return ""


def main():
    nodes = load_nodes()
    check_fn = getattr(nodes, "_check_torch_archive", None)
    check("nodes.py 暴露 _check_torch_archive", callable(check_fn))
    if not callable(check_fn):
        return finish()

    tmp = tempfile.mkdtemp(prefix="speech-model-integrity-")
    try:
        # 1. 完好存档：不报错
        good = os.path.join(tmp, "good.pt")
        good_size = make_valid_zip(good)
        msg = expect_runtime_error(check_fn, good, "SenseVoice", good_size)
        check("完好存档不报错", msg == "", f"实际：{msg[:120]}")

        # 2. 旧行为复现：不加自检直接 torch.load 截断文件会抛 PytorchStreamReader
        broken = os.path.join(tmp, "broken.pt")
        # 真实形态（job #9008）：拷到 45% 就被执行 —— 文件比正常小，且尾部整段是 0
        make_truncated_with_zero_tail(
            broken, good_size, keep_ratio=0.45, total_size=int(good_size * 0.45)
        )
        legacy_err = ""
        try:
            import torch  # noqa: F401  仅用于复现旧行为，缺 torch 时跳过
            torch.load(broken, map_location="cpu", weights_only=True)
        except ImportError:
            legacy_err = "__NO_TORCH__"
        except Exception as exc:  # noqa: BLE001
            legacy_err = f"{type(exc).__name__}: {exc}"
        if legacy_err == "__NO_TORCH__":
            print("  skip 旧行为复现（本机无 torch）")
        else:
            check(
                "旧行为：torch.load 抛 PytorchStreamReader 晦涩错误",
                "PytorchStreamReader" in legacy_err or "zip" in legacy_err.lower(),
                f"实际：{legacy_err[:150]}",
            )

        # 3. 新行为：自检给出中文可读错误，并点名「尾部全 0」与大小不符
        msg = expect_runtime_error(check_fn, broken, "SenseVoice", good_size)
        check("截断+补零文件被拦下", msg != "" and not msg.startswith("__WRONG_TYPE__"), msg[:120])
        check("报错里点名「尾部」全 0", "尾部" in msg and "0" in msg, msg[:200])
        check("报错里点名大小不符", "期望" in msg, msg[:200])
        check("报错里给出修复指引", "重新拷贝" in msg or "核对" in msg, msg[:200])
        check(
            "报错里不再只出现 torch 的英文原文",
            "PytorchStreamReader" not in msg,
            msg[:200],
        )

        # 4. 纯截断（尾部非 0）：靠「找不到中央目录」判出来
        trunc = os.path.join(tmp, "trunc.pt")
        trunc_size = make_truncated_no_zero(trunc, max(1024, good_size // 2))
        msg = expect_runtime_error(check_fn, trunc, "Kokoro", 0)
        check("纯截断文件被拦下", msg != "" and not msg.startswith("__WRONG_TYPE__"), msg[:120])
        check("纯截断报「中央目录」缺失", "中央目录" in msg, msg[:200])

        # 5. 文件不存在
        msg = expect_runtime_error(check_fn, os.path.join(tmp, "nope.pt"), "SenseVoice", 0)
        check("文件不存在有明确报错", "不存在" in msg, msg[:150])

        # 6. expected_bytes 传 0 时不因大小误报（换模型场景）
        good2 = os.path.join(tmp, "good2.pt")
        make_valid_zip(good2, payload_bytes=1000)
        msg = expect_runtime_error(check_fn, good2, "Kokoro", 0)
        check("expected_bytes=0 时不校验大小", msg == "", f"实际：{msg[:120]}")
    finally:
        for name in os.listdir(tmp):
            try:
                os.unlink(os.path.join(tmp, name))
            except OSError:
                pass
        try:
            os.rmdir(tmp)
        except OSError:
            pass

    return finish()


def finish():
    print(f"\n{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
