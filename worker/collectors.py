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
        # 有装 LibreHardwareMonitor / OpenHardwareMonitor 的话能拿到 CPU 核心温度
        for ns, sensor_cls in (
            ("root/LibreHardwareMonitor", "Sensor"),
            ("root/OpenHardwareMonitor", "Sensor"),
        ):
            try:
                hw = wmi.WMI(namespace=ns)
                for sensor in getattr(hw, sensor_cls)():
                    if str(sensor.SensorType) == "Temperature" and sensor.Value:
                        out.setdefault("cpu_" + str(sensor.Name), round(float(sensor.Value), 1))
                break
            except Exception:
                continue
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
                "mem_pct": safe(lambda: util.memory),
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
            # 全部温度里的最大值
            "max_c": round(max(temps.values()), 1) if temps else None,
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
