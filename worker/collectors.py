"""主机与 GPU 指标采集。

跑在 Windows 上（不是 WSL），因为温度、CPU 逐核占用、内存这些指标只有
Windows 侧拿得到 —— WSL 里看不见宿主机的 ACPI 传感器。

用到的库都是现成的：
- psutil  CPU 逐核、内存、磁盘、网络
- wmi     主板各位置温度（ACPI ThermalZone）
- pynvml  GPU 温度、功耗、利用率、显存、风扇
"""

import json
import os
import platform
import shutil
import socket
import threading
import time

try:
    import psutil
except ImportError:  # pragma: no cover - 缺库时给出可读的提示
    psutil = None

try:
    import wmi
except ImportError:  # pragma: no cover
    wmi = None

try:
    import pynvml
except ImportError:  # pragma: no cover
    pynvml = None


def _log(message):
    """采集器的日志。写到 stdout，worker 进程会把 stdout 重定向到文件。"""
    try:
        import sys
        print(f"[collector] {message}", file=sys.stdout, flush=True)
    except Exception:
        pass


# 温度读数有内置缓存：WMI 查询不便宜，每秒查一次足够
def _valid_max(values):
    """取一组温度里的最大值，忽略无效读数。

    驱动没接上时 WMI 会返回 255 或 -127 这种占位值，
    不过滤的话「最高温度」会变成 255 度。
    """
    good = []
    for value in values:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if 0 < number < 200:
            good.append(number)
    return round(max(good), 1) if good else None


def _read_lhm_cpu_temps():
    """从 LibreHardwareMonitor 的 WMI 命名空间读 CPU 温度。

    为什么需要它：
    Windows 自带的 `MSAcpi_ThermalZoneTemperature` 只给 ACPI 热区温度
    （TZ00 之类），那是 BIOS 报的笼统环境读数 ——
    满载时也就 28~30°C（就是室温），**根本不是 CPU 温度**。
    真正的 CPU 核心温度与封装温度只有 LibreHardwareMonitor 能拿到。

    前置条件（都实测过）：
    - LHM 的 exe 必须常驻（它是 root/LibreHardwareMonitor 命名空间的提供者）
    - 同目录要有 WinRing0x64.sys 驱动
    - 依赖文件齐全：Aga.Controls.dll、OxyPlot.dll、OxyPlot.WindowsForms.dll
    - 缺任何一个，LHM 启动时会弹 MessageBox —— 无头环境下会卡死

    读不到就返回空字典，采集器会退回 ACPI 温度。
    """
    if wmi is None:
        return {}
    try:
        # WMI 查询放在后台线程里跑 —— pywin32 的 COM 在多线程下要 CoInitialize
        result = {}

        def _query():
            try:
                # ⚠ 必须在本线程里初始化 COM ——
                # pywin32 的 WMI 对象不能跨线程用，
                # 放到后台线程却不 CoInitialize 会直接抛异常。
                try:
                    import pythoncom
                    pythoncom.CoInitialize()
                except Exception:
                    pass
                cq = wmi.WMI(namespace="root/LibreHardwareMonitor")
                # ⚠ 必须按**硬件类型**过滤，不能按传感器名字 ——
                # 名字里混着主板（Temperature #1）、显卡（GPU Core）、
                # 硬盘（Temperature 2）等等，光看名字分不出来。
                # 硬件类型 Cpu 的那个才是处理器（"Intel Core i5-10600KF"）。
                # ⚠ 不能用 `hardware.Sensors` —— pywin32 的动态 COM 包装
                # 在 Hardware 上取不到 Sensors 属性（实测报 AttributeError）。
                # 只能全量遍历 Sensor()，再靠 sensor.Parent 判断它属于哪个硬件。
                for sensor in cq.Sensor():
                    if str(sensor.SensorType) != "Temperature":
                        continue
                    # ⚠ sensor.Parent 返回的是**路径字符串**（如 '/intelcpu/0'），
                    # 不是硬件对象 —— 拿它当对象用会抛异常。
                    # 处理器是 '/intelcpu/...'，其余是 '/lpc/...'（主板）、
                    # '/nvme/...'（硬盘）、'/gpu/...'（显卡）等等。
                    parent = str(sensor.Parent or "")
                    if not parent.startswith("/intelcpu/"):
                        continue
                    cpu_name = "CPU"
                    name = str(sensor.Name)
                    # 「Distance to TjMax」是「离最高温还有多远」，不是温度
                    if "Distance" in name or "TjMax" in name:
                        continue
                    value = sensor.Value
                    if value is None:
                        continue
                    # 无效读数（驱动没接上时会返回 255 或 -127）
                    value = float(value)
                    if value <= 0 or value >= 200:
                        continue
                    # 统一前缀，界面上能一眼看出是 CPU 的
                    label = name.replace("CPU ", "").replace("Core ", "核心")
                    result[f"{cpu_name} {label}"] = round(value, 1)
            except Exception as exc:
                # ⚠ 不要静默吞掉 —— 之前这里吞过一次，
                # 导致「CPU 温度读不到」却查不出原因。
                _log(f"读取 LibreHardwareMonitor 温度失败: {exc}")

        thread = threading.Thread(target=_query)
        thread.daemon = True
        thread.start()
        thread.join(timeout=3)
        return result
    except Exception:
        return {}


class _TempCache:
    """ACPI 温度缓存。主板温度变化很慢，1 秒刷新一次足够。"""

    def __init__(self, ttl=1.0):
        self.ttl = ttl
        self.value = {}
        self.at = 0.0

    def get(self):
        now = time.time()
        if now - self.at < self.ttl and self.value:
            return self.value
        self.at = now
        self.value = self._read()
        return self.value

    def _read(self):
        if wmi is None:
            return {}
        out = {}
        try:
            cq = wmi.WMI(namespace="root/wmi")
            for zone in cq.MSAcpi_ThermalZoneTemperature():
                name = str(zone.InstanceName).split("_")[0]
                name = name.replace("ACPI\\ThermalZone\\", "")
                out[name] = round(int(zone.CurrentTemperature) / 10.0 - 273.15, 1)
        except Exception as exc:
            _log(f"ACPI 温度读取失败: {exc}")
            # COM 没初始化时查询会抛这类错，记下来方便排查
            try:
                import pythoncom
                pythoncom.CoInitialize()
                cq = wmi.WMI(namespace="root/wmi")
                for zone in cq.MSAcpi_ThermalZoneTemperature():
                    name = str(zone.InstanceName).split("_")[0]
                    name = name.replace("ACPI\\ThermalZone\\", "")
                    out[name] = round(int(zone.CurrentTemperature) / 10.0 - 273.15, 1)
            except Exception as exc2:
                _log(f"ACPI 重试也失败: {exc2}")
        if not out:
            # 退路：Windows 的性能计数器命名空间，有的驱动只在这里给温度
            try:
                cq2 = wmi.WMI()
                for zone in cq2.Win32_PerfFormattedData_Counters_ThermalZoneInformation():
                    name = str(zone.Name).split("_")[0]
                    out[name] = round(int(zone.Temperature) / 10.0 - 273.15, 1)
            except Exception as exc:
                _log(f"性能计数器温度读取失败: {exc}")
        # ⚠ 原来这里会无差别地把 LHM 的**所有**温度传感器
        # （主板 Temperature #1、显卡 GPU Core、硬盘 Temperature 2……）
        # 都塞成 "cpu_" 前缀。结果 cpu_max_c 会变成 255（显卡的无效读数），
        # 界面上「CPU 温度」显示的却是一堆主板与硬盘的温度。
        #
        # 现在 CPU 温度由专门的 _read_lhm_cpu_temps() 负责 ——
        # 它按硬件路径（/intelcpu/）精确过滤，只留处理器自己的传感器。
        return out


_TEMPS = _TempCache()
_BOOT = time.time()


def _cpu_percent():
    """CPU 逐核占用。

    这里用**阻塞采样**（interval=0.5）而不是 interval=None：
    - interval=None 返回的是「与上次调用相比」的百分比，而 API 请求是并发来的，
      两次调用挨得太近就会算出接近 0 的值，看起来像没负载
    - 阻塞采样自己带 0.5 秒的观察窗，结果绝对可靠，代价只是采集线程多等半秒
    """
    if psutil is None:
        return {"total": 0.0, "cores": [], "core_count": 0}
    cores = psutil.cpu_percent(interval=0.5, percpu=True)
    total = psutil.cpu_percent(interval=None)
    return {
        "total": round(total, 1),
        "cores": [round(c, 1) for c in cores],
        "core_count": len(cores),
    }


def _memory():
    if psutil is None:
        return {}
    m = psutil.virtual_memory()
    return {
        "total_gb": round(m.total / 1024 ** 3, 1),
        "used_gb": round(m.used / 1024 ** 3, 1),
        "available_gb": round(m.available / 1024 ** 3, 1),
        "percent": m.percent,
        "swap_used_gb": round(psutil.swap_memory().used / 1024 ** 3, 1),
    }


def _disks(paths=("C:/", "E:/", "D:/")):
    if psutil is None:
        return []
    out = []
    for path in paths:
        try:
            u = psutil.disk_usage(path)
        except Exception:
            continue
        out.append({
            "path": path,
            "total_gb": round(u.total / 1024 ** 3, 1),
            "used_gb": round(u.used / 1024 ** 3, 1),
            "percent": u.percent,
        })
    return out


def _network():
    if psutil is None:
        return {}
    io = psutil.net_io_counters()
    return {
        "sent_mb": round(io.bytes_sent / 1024 ** 2, 1),
        "recv_mb": round(io.bytes_recv / 1024 ** 2, 1),
    }


def _gpus():
    """每张卡的温度、功耗、利用率、显存、风扇。"""
    if pynvml is None:
        return []
    out = []
    try:
        pynvml.nvmlInit()
        for index in range(pynvml.nvmlDeviceGetCount()):
            handle = pynvml.nvmlDeviceGetHandleByIndex(index)
            util = pynvml.nvmlDeviceGetUtilizationRates(handle)
            mem = pynvml.nvmlDeviceGetMemoryInfo(handle)

            def safe(fn, default=None):
                try:
                    return fn()
                except Exception:
                    return default

            name = pynvml.nvmlDeviceGetName(handle)
            if isinstance(name, bytes):
                name = name.decode(errors="replace")

            item = {
                "index": index,
                "name": name,
                "temp_c": safe(lambda: pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)),
                "util_pct": safe(lambda: util.gpu),
                # ⚠ mem_pct 是 NVML 的**显存带宽利用率**（有多少带宽在被读写），
                # **不是显存占用率**！
                # 占用率要自己算：mem_used_mb / mem_total_mb。
                # 以前界面拿 mem_pct 当占用率画条，
                # 于是文字写着「11688 / 12282 MB」（快满了）、条却只有 30%。
                "mem_pct": safe(lambda: util.memory),
                "mem_bandwidth_pct": safe(lambda: util.memory),
                "mem_used_mb": mem.used // 1024 // 1024,
                "mem_total_mb": mem.total // 1024 // 1024,
                "power_w": safe(lambda: round(pynvml.nvmlDeviceGetPowerUsage(handle) / 1000.0, 1)),
                "power_limit_w": safe(lambda: round(pynvml.nvmlDeviceGetEnforcedPowerLimit(handle) / 1000.0, 1)),
                "clock_sm_mhz": safe(lambda: pynvml.nvmlDeviceGetClockInfo(handle, pynvml.NVML_CLOCK_SM)),
                "fan_pct": safe(lambda: pynvml.nvmlDeviceGetFanSpeed(handle)),
            }
            # SM 各流处理器的占用（显卡内部的并行单元），有就带上
            try:
                rates = pynvml.nvmlDeviceGetUtilizationRates(handle)
                item["sm_percent"] = int(rates.gpu)
            except Exception:
                item["sm_percent"] = None
            out.append(item)
    except Exception:
        return out
    return out


def collect_host():
    """采一帧主机指标。"""
    temps = _TEMPS.get()
    board = {k: v for k, v in temps.items() if not k.startswith("cpu_")}
    cpu_temp = {k[len("cpu_"):]: v for k, v in temps.items() if k.startswith("cpu_")}

    # CPU 温度优先用 LibreHardwareMonitor（真温度），
    # 没有才退回 ACPI 热区（那是环境温度，不是 CPU 温度）
    lhm = _read_lhm_cpu_temps()
    if lhm:
        cpu_temp.update(lhm)
    return {
        "hostname": socket.gethostname(),
        "os": f"{platform.system()} {platform.release()}",
        "uptime_s": int(time.time() - _BOOT),
        "cpu": _cpu_percent(),
        "memory": _memory(),
        "disks": _disks(),
        "network": _network(),
        "temps": {
            "board": board,
            "cpu": cpu_temp,
            # CPU 核心温度（要装了 LibreHardwareMonitor 才有）
            "cpu_max_c": round(max(cpu_temp.values()), 1) if cpu_temp else None,
            # 全部温度里的最大值。
            # ⚠ 必须排除无效读数 —— 驱动没接上时会返回 255 或 -127，
            # 不过滤的话 max_c 会变成 255，看着像「温度 255 度」。
            "max_c": _valid_max(list(cpu_temp.values()) + list(board.values())),
        },
        "processes": len(psutil.pids()) if psutil else 0,
    }


def collect_gpus():
    return _gpus()


def collect_all():
    """主机 + GPU 合成一份。"""
    return {
        "at": int(time.time() * 1000),
        "host": collect_host(),
        "gpus": collect_gpus(),
    }
