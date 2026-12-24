"""Blender 渲染占卡检测的单元测试。

不依赖真实显卡 —— 直接构造「各卡进程表 + 显卡指标」，验证判定规则：
  · 卡上有 Blender 进程 + 该卡利用率高 → 判忙（渲染中）
  · 卡上有 Blender 进程但利用率低（只是开着 UI）→ 不判忙
  · 卡上没有 Blender → 永远不判忙
  · 迟滞：连续命中 2 次才判忙，连续回落 3 次才判空闲
  · 显式指定 4060 的任务不受影响（派单侧另有通道）

运行：
    python tests/gpu-busy-test.py
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'worker'))

import gpu_busy  # noqa: E402

passed = 0
failed = 0
failures = []


def check(name, ok, detail=''):
    global passed, failed
    if ok:
        passed += 1
        print(f'  ok   {name}')
    else:
        failed += 1
        failures.append(f'{name} :: {detail}')
        print(f'  FAIL {name}  {detail}')


def _reset():
    gpu_busy._STATE['busy'] = {}
    gpu_busy._STATE['hits'] = {}
    gpu_busy._STATE['misses'] = {}
    gpu_busy._STATE['procs'] = {}
    gpu_busy._STATE['mem_base'] = {}
    gpu_busy._blender_cpu_cores = lambda: 1.2  # 默认模拟「Blender 真在渲染」


def _patch_procs(procs):
    gpu_busy.gpu_processes = lambda: procs


def _gpu(util=None, used=0, total=12282):
    return {"util_pct": util, "mem_used_mb": used, "mem_total_mb": total}


BLENDER = {"pid": 13360, "name": "D:\\Blender\\blender-5.2.5-windows-x64\\blender.exe"}


def main():
    global passed, failed

    print('Blender 占卡检测：')

    # 1) 有 Blender + 利用率高 → 判忙
    _reset()
    _patch_procs({0: [BLENDER]})
    gpus = [{'util_pct': 95, 'mem_used_mb': 6000, 'mem_total_mb': 12282}]
    for _ in range(3):
        st = gpu_busy.collect(gpus)
    check('Blender + 利用率 95% → 判忙', st.get(0, {}).get('busy') is True, str(st))
    check('忙的原因标成 blender_render', st.get(0, {}).get('reason') == 'blender_render', str(st))

    # 2) 有 Blender 但 CPU 几乎不动（只是开着 UI）→ 不判忙
    _reset()
    _patch_procs({0: [BLENDER]})
    gpu_busy._blender_cpu_cores = lambda: 0.05
    gpus = [{'util_pct': 3, 'mem_used_mb': 900, 'mem_total_mb': 12282}]
    for _ in range(5):
        st = gpu_busy.collect(gpus)
    check('Blender + 利用率 3% → 不判忙', not st.get(0), str(st))

    # 3) 没有 Blender → 不判忙
    _reset()
    _patch_procs({0: [{'pid': 1, 'name': 'C:\\Windows\\explorer.exe'}]})
    gpus = [{'util_pct': 90, 'mem_used_mb': 6000, 'mem_total_mb': 12282}]
    for _ in range(5):
        st = gpu_busy.collect(gpus)
    check('没有 Blender → 不判忙', not st.get(0), str(st))

    # 4) 迟滞：只命中一次不算忙
    _reset()
    _patch_procs({0: [BLENDER]})
    gpus = [{'util_pct': 95, 'mem_used_mb': 6000, 'mem_total_mb': 12282}]
    st1 = gpu_busy.collect(gpus)
    check('第 1 次命中还不算忙（迟滞）', not st1.get(0), str(st1))
    st2 = gpu_busy.collect(gpus)
    check('第 2 次命中判忙（迟滞）', bool(st2.get(0)), str(st2))

    # 5) 迟滞回落：一次回落不清，连续 3 次才清
    _reset()
    _patch_procs({0: [BLENDER]})
    gpus = [{'util_pct': 95, 'mem_used_mb': 6000, 'mem_total_mb': 12282}]
    for _ in range(3):
        gpu_busy.collect(gpus)
    idle = [{'util_pct': 2, 'mem_used_mb': 900, 'mem_total_mb': 12282}]
    gpu_busy._blender_cpu_cores = lambda: 0.05
    s = gpu_busy.collect(idle)
    check('回落第 1 次仍算忙', bool(s.get(0)), str(s))
    gpu_busy.collect(idle)
    s = gpu_busy.collect(idle)
    check('回落第 3 次才判空闲', not s.get(0), str(s))

    # 6) 多卡：Blender 在 GPU1，不影响 GPU0
    _reset()
    _patch_procs({1: [BLENDER]})
    gpus = [{'util_pct': 2, 'mem_used_mb': 800, 'mem_total_mb': 12282},
            {'util_pct': 97, 'mem_used_mb': 7000, 'mem_total_mb': 12282}]
    for _ in range(3):
        st = gpu_busy.collect(gpus)
    check('Blender 在 GPU1 → 只判 GPU1 忙', bool(st.get(1)) and not st.get(0), str(st))

    # 7) instance_busy：按实例对应显卡判定
    class _T:
        def __init__(self, idx):
            self._idx = idx

        def _gpu_index_for_instance(self):
            return self._idx

    _reset()
    _patch_procs({1: [BLENDER]})
    gpus = [{'util_pct': 2, 'mem_used_mb': 800, 'mem_total_mb': 12282},
            {'util_pct': 97, 'mem_used_mb': 7000, 'mem_total_mb': 12282}]
    for _ in range(3):
        gpu_busy.collect(gpus)
    b1 = gpu_busy.instance_busy('5060ti', _T(1))
    b0 = gpu_busy.instance_busy('4070', _T(0))
    check('5060ti（GPU1）判忙', b1.get('busy') is True, str(b1))
    check('4070（GPU0）不忙', b0.get('busy') is False, str(b0))
    check('拿不到显卡索引时按不忙处理（不卡死派单）',
          gpu_busy.instance_busy('x', _T(None)).get('busy') is False)

    # 8) Linux 分支：NVML 给每进程显存 → 直接按显存判忙
    _reset()
    _patch_procs({0: [{'pid': 42, 'name': 'blender', 'mem_mb': 4096}]})
    gpus = [{'util_pct': 10, 'mem_used_mb': 5000, 'mem_total_mb': 12282}]
    for _ in range(3):
        st = gpu_busy.collect(gpus)
    check('每进程显存 4GB → 判忙（利用率不高也算）', bool(st.get(0)), str(st))

    # 9) CPU 测不到时：利用率 ≥30% 且 显存比基线多 ≥1G 才判忙
    _reset()
    _patch_procs({})
    gpus = [{'util_pct': 1, 'mem_used_mb': 2000, 'mem_total_mb': 12282}]
    gpu_busy.collect(gpus)          # 无 Blender → 记基线 2000MB
    _patch_procs({0: [BLENDER]})
    gpu_busy._blender_cpu_cores = lambda: None
    gpus = [{'util_pct': 95, 'mem_used_mb': 3600, 'mem_total_mb': 12282}]
    for _ in range(3):
        st = gpu_busy.collect(gpus)
    check('CPU 测不到 + 利用率 95% + 显存涨 1.6G → 判忙', bool(st.get(0)), str(st))

    # 10) CPU 测不到 + 利用率低 → 不判忙（避免误报）
    _reset()
    _patch_procs({})
    gpus = [{'util_pct': 1, 'mem_used_mb': 2000, 'mem_total_mb': 12282}]
    gpu_busy.collect(gpus)
    _patch_procs({0: [BLENDER]})
    gpu_busy._blender_cpu_cores = lambda: None
    gpus = [{'util_pct': 5, 'mem_used_mb': 3600, 'mem_total_mb': 12282}]
    for _ in range(3):
        st = gpu_busy.collect(gpus)
    check('CPU 测不到 + 利用率只有 5% → 不判忙', not st.get(0), str(st))

    # 11) 回归：ComfyUI 正在跑 + Blender 只开着 UI → 不能判忙（dsh-host #351 实测）
    _reset()
    _patch_procs({0: [BLENDER]})
    gpus = [{'util_pct': 100, 'mem_used_mb': 15707, 'mem_total_mb': 16311}]
    for _ in range(3):
        st = gpu_busy.collect(gpus, comfy_busy_by_gpu={0: True})
    check('ComfyUI 正在跑时，不把卡忙归因给 Blender', not st.get(0), str(st))

    # 12) 回归：ComfyUI 空闲 + Blender 在跑（CPU ≈ 1.2 核）→ 判忙
    _reset()
    _patch_procs({0: [BLENDER]})
    gpu_busy._blender_cpu_cores = lambda: 1.2
    gpus = [{'util_pct': 95, 'mem_used_mb': 8000, 'mem_total_mb': 16311}]
    for _ in range(3):
        st = gpu_busy.collect(gpus, comfy_busy_by_gpu={0: False})
    check('ComfyUI 空闲 + Blender CPU 1.2 核 → 判忙', bool(st.get(0)), str(st))

    # 13) 回归：ComfyUI 空闲 + Blender 只开着 UI（CPU 0.05 核）→ 不判忙
    _reset()
    _patch_procs({0: [BLENDER]})
    gpu_busy._blender_cpu_cores = lambda: 0.05
    gpus = [{'util_pct': 2, 'mem_used_mb': 1200, 'mem_total_mb': 16311}]
    for _ in range(3):
        st = gpu_busy.collect(gpus, comfy_busy_by_gpu={0: False})
    check('ComfyUI 空闲 + Blender CPU 0.05 核（只开 UI）→ 不判忙', not st.get(0), str(st))

    print()
    print(f'通过 {passed} 项，失败 {failed} 项')
    if failures:
        for f in failures:
            print('  -', f)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
