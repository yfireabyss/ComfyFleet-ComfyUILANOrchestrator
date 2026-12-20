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
import subprocess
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
# worker 的数据目录（与 monitor.py 保持一致）
_DATA_DIR = os.environ.get("CF_WORKER_DATA", r"E:\06-Python\worker\data")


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


def _read_lhm_sensors():
    """从 LibreHardwareMonitor 的 WMI 命名空间读硬件传感器。

    为什么需要它：
    Windows 自带的 `MSAcpi_ThermalZoneTemperature` 只给 ACPI 热区温度
    （TZ00 之类），那是 BIOS 报的笼统环境读数 ——
    满载时也就 28~30°C（就是室温），**根本不是 CPU 温度**。
    真正的 CPU 核心温度、封装温度、频率、功耗、风扇转速、
    硬盘温度只有 LibreHardwareMonitor 能拿到。

    前置条件（都实测过）：
    - LHM 的 exe 必须常驻（它是 root/LibreHardwareMonitor 命名空间的提供者）
    - 同目录要有 WinRing0x64.sys 驱动
    - 依赖文件齐全：Aga.Controls.dll、OxyPlot.dll、OxyPlot.WindowsForms.dll
    - 缺任何一个，LHM 启动时会弹 MessageBox —— 无头环境下会卡死

    **一次查询取全部** —— WMI 查询很贵，不能为每项单独查一遍。

    返回结构：
    {
      "cpu": {"temps": {...}, "clock_mhz": ..., "power_w": ...},
      "fans": {"Fan #1": 1209.7, ...},
      "disks": {"/nvme/1": {"name": ..., "temp_c": ...}},
    }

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
                # 硬件路径 → 型号名（如 '/nvme/1' → 'Samsung SSD 970 EVO 1TB'）。
                # Hardware.Identifier 就是 Sensor.Parent 的那个路径，
                # 有了它才能把硬盘温度精确对到盘符上。
                hw_names = {}
                for hw in cq.Hardware():
                    try:
                        hw_names[str(hw.Identifier)] = str(hw.Name)
                    except Exception:
                        continue
                # ⚠ 不能用 `hardware.Sensors` —— pywin32 的动态 COM 包装
                # 在 Hardware 上取不到 Sensors 属性（实测报 AttributeError）。
                # 只能全量遍历 Sensor()，再靠 sensor.Parent 判断它属于哪个硬件。
                # ⚠ sensor.Parent 返回的是**路径字符串**（如 '/intelcpu/0'），
                # 不是硬件对象 —— 拿它当对象用会抛异常。
                # 处理器是 '/intelcpu/...'，主板是 '/lpc/...'，
                # 硬盘是 '/nvme/...'、'/hdd/...'，显卡是 '/gpu-nvidia/...'。
                for sensor in cq.Sensor():
                    sensor_type = str(sensor.SensorType)
                    parent = str(sensor.Parent or "")
                    name = str(sensor.Name)
                    value = sensor.Value
                    if value is None:
                        continue
                    try:
                        value = float(value)
                    except (TypeError, ValueError):
                        continue

                    if parent.startswith("/intelcpu/"):
                        _pick_cpu(result, sensor_type, name, value)
                    elif parent.startswith("/lpc/") and sensor_type == "Fan":
                        # 主板风扇转速（RPM）
                        if value > 0:
                            result.setdefault("fans", {})[name] = round(value, 1)
                    elif sensor_type == "Temperature" and (
                        parent.startswith("/nvme/") or parent.startswith("/hdd/")
                    ):
                        # 硬盘温度 —— 按**型号名**归档，
                        # 这样才能和 Windows 的盘符对应上（型号名两边完全一致）
                        if 0 < value < 200:
                            model = hw_names.get(parent, parent)
                            result.setdefault("disk_temps", {})[model] = round(value, 1)
                    elif sensor_type == "Clock" and parent.startswith("/intelcpu/"):
                        # CPU 频率 —— 多个核心，取最高的那个（睿频峰值）
                        cpu = result.setdefault("cpu", {})
                        best = cpu.get("clock_mhz") or 0
                        if value > best:
                            cpu["clock_mhz"] = round(value, 1)
                    elif sensor_type == "Power" and parent.startswith("/intelcpu/"):
                        # CPU 功耗 —— 取封装功率（CPU Package）
                        if name.strip().lower() == "cpu package":
                            result.setdefault("cpu", {})["power_w"] = round(value, 1)

                # CPU 型号（Intel Core i5-10600KF 之类）与主板型号。
                # ⚠ 主板的传感器挂在 '/lpc/...' 下（SuperIO 芯片），
                # 所以不能靠传感器的 Parent 找主板 —— 得按硬件类型找。
                for hw in cq.Hardware():
                    try:
                        hw_type = str(hw.HardwareType)
                        hw_name = str(hw.Name)
                    except Exception:
                        continue
                    if hw_type == "Cpu" and not result.get("cpu_model"):
                        result["cpu_model"] = hw_name
                    elif hw_type == "Motherboard" and not result.get("board_model"):
                        result["board_model"] = hw_name
            except Exception as exc:
                # ⚠ 不要静默吞掉 —— 之前这里吞过一次，
                # 导致「CPU 温度读不到」却查不出原因。
                _log(f"读取 LibreHardwareMonitor 传感器失败: {exc}")

        thread = threading.Thread(target=_query)
        thread.daemon = True
        thread.start()
        thread.join(timeout=3)
        return result
    except Exception:
        return {}


def _pick_cpu(result, sensor_type, name, value):
    """把一个 CPU 传感器归到 result["cpu"] 里。"""
    cpu = result.setdefault("cpu", {})

    if sensor_type == "Temperature":
        # 「Distance to TjMax」是「离最高温还有多远」，不是温度
        if "Distance" in name or "TjMax" in name:
            return
        # 无效读数（驱动没接上时会返回 255 或 -127）
        if value <= 0 or value >= 200:
            return
        temps = cpu.setdefault("temps", {})
        # 统一前缀，界面上能一眼看出是 CPU 的
        label = name.replace("CPU ", "").replace("Core ", "核心")
        temps[f"CPU {label}"] = round(value, 1)
    elif sensor_type == "Clock":
        best = cpu.get("clock_mhz") or 0
        if value > best:
            cpu["clock_mhz"] = round(value, 1)
    elif sensor_type == "Power":
        if name.strip().lower() == "cpu package":
            cpu["power_w"] = round(value, 1)


def _read_lhm_cpu_temps():
    """兼容旧调用：只取 CPU 温度。"""
    return _read_lhm_sensors().get("cpu", {}).get("temps", {})


def _read_acpi_via_powershell():
    """WSL 下没有 pywin32 的 wmi 模块：通过 Windows PowerShell 读 ACPI 热区温度（环境温度，非 CPU 核心温度）。"""
    ps = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
    if not os.path.exists(ps):
        return {}
    cmd = [ps, "-NoProfile", "-Command",
           "Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature | "
           "ForEach-Object { $_.InstanceName + '|' + $_.CurrentTemperature }"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
    except Exception:
        return {}
    out = {}
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if "|" not in line:
            continue
        name, _, val = line.partition("|")
        try:
            c = round(int(val.strip()) / 10.0 - 273.15, 1)
        except Exception:
            continue
        if 0 < c < 120:
            nm = name.split("_")[0].replace("ACPI\\ThermalZone\\", "").strip() or "TZ"
            out[nm] = c
    return out


class _TempCache:
    """ACPI 温度缓存。主板温度变化很慢，1 秒刷新一次足够。"""

    def __init__(self, ttl=1.0):
        self.ttl = ttl
        self.value = {}
        self.at = 0.0
        self.disabled = False

    def get(self):
        now = time.time()
        if wmi is None:
            # WSL：pywin32 wmi 不可用 → 走 Windows PowerShell 查 ACPI 热区（缓存 15 秒）
            if self.value and now - self.at < 15.0:
                return self.value
            self.at = now
            self.value = _read_acpi_via_powershell()
            return self.value
        if now - self.at < self.ttl and self.value:
            return self.value
        self.at = now
        if self.disabled:
            # 之前卡过一次就别再试 —— 不能让假温度拖死整个采集线程
            self.value = {}
            return self.value

        # ⚠ WMI 服务异常时 `wmi.WMI()` 会**永久卡住**（不是抛异常），
        # 把采集线程拖死：worker 进程还活着、health 正常，
        # 但 metrics 里 host/gpus/comfy 全空 —— 实测踩过。
        # 所以放到后台线程并限时，卡住就禁用这一路。
        result = {}

        def _read():
            try:
                result.update(self._read())
            except Exception:
                pass

        thread = threading.Thread(target=_read, daemon=True)
        thread.start()
        thread.join(timeout=2.0)
        if thread.is_alive():
            self.disabled = True
            _log("ACPI 温度读取超时，已禁用（CPU 温度由 LibreHardwareMonitor 提供）")
            self.value = {}
        else:
            self.value = result
        return self.value

    def _read(self):
        if wmi is None:
            return {}
        out = {}
        # 后台线程用 COM 必须先初始化，否则 WMI 查询会静默失败或卡住
        try:
            import pythoncom
            pythoncom.CoInitialize()
        except Exception:
            pass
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


def _os_string():
    """操作系统的描述字符串。

    ⚠ **不能每次采集都调 platform.system()**：
    在 Windows 上它会走 `platform._win32_ver` → `_wmi_query`，
    也就是一条 WMI 查询（Win32_OperatingSystem）。
    WMI 一旦挂起，这一行会**永久阻塞** —— 实测把整个采集线程卡死，
    看板 host 全空、ComfyUI 显示离线，而 worker 进程还活着。

    这个值启动后不会变，缓存一次就行；
    Windows 下优先用 `sys.getwindowsversion()`（本地 API，不查 WMI）。
    """
    if _OS_STRING["value"]:
        return _OS_STRING["value"]
    if os.name == "nt":
        try:
            import sys as _sys
            v = _sys.getwindowsversion()
            _OS_STRING["value"] = f"Windows {v.major}.{v.minor}.{v.build}"
            return _OS_STRING["value"]
        except Exception:
            _OS_STRING["value"] = "Windows"
            return _OS_STRING["value"]
    try:
        _OS_STRING["value"] = f"{platform.system()} {platform.release()}"
    except Exception:
        _OS_STRING["value"] = "Unknown"
    return _OS_STRING["value"]


_OS_STRING = {"value": ""}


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


def _gpus_cli():
    """WSL 等没有 pynvml/NVML 的环境：用 Windows 的 nvidia-smi.exe 取同一组 GPU 指标。"""
    import shutil as _sh
    import subprocess as _sp
    exe = _sh.which("nvidia-smi.exe") or ""
    if not exe and os.path.isfile("/mnt/c/Windows/System32/nvidia-smi.exe"):
        exe = "/mnt/c/Windows/System32/nvidia-smi.exe"
    if not exe:
        return []
    fields = ("index,name,temperature.gpu,utilization.gpu,memory.used,memory.total,"
              "power.draw,power.limit,clocks.current.sm,fan.speed,utilization.memory")
    try:
        r = _sp.run([exe, f"--query-gpu={fields}", "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=8)
    except Exception:
        return []
    if r.returncode != 0:
        return []

    def _num(v):
        try:
            return float(str(v).strip())
        except Exception:
            return None

    out = []
    for line in (r.stdout or "").splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 11:
            continue
        idx, name = _num(parts[0]), parts[1]
        temp, util = _num(parts[2]), _num(parts[3])
        mu, mt = _num(parts[4]), _num(parts[5])
        pw, pl = _num(parts[6]), _num(parts[7])
        clk, fan, bw = _num(parts[8]), _num(parts[9]), _num(parts[10])
        out.append({
            "index": int(idx) if idx is not None else len(out),
            "name": name,
            "temp_c": round(temp, 1) if temp is not None else None,
            "util_pct": util,
            "mem_pct": round(mu / mt * 100, 1) if (mu is not None and mt) else None,
            "mem_bandwidth_pct": bw,
            "mem_used_mb": int(mu) if mu is not None else None,
            "mem_total_mb": int(mt) if mt is not None else None,
            "power_w": pw,
            "power_limit_w": pl,
            "clock_sm_mhz": clk,
            "fan_pct": fan,
            "sm_percent": int(util) if util is not None else None,
        })
    return out


def _gpus():
    """每张卡的温度、功耗、利用率、显存、风扇。"""
    out = []
    if pynvml is not None:
        return _gpus_nvml()
    return _gpus_cli()


def _gpus_nvml():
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
                # ⚠ mem_pct 必须是**显存占用率**（已用 ÷ 总量），
                # 不是 NVML 的显存带宽利用率 —— 后者是「这会儿有多少带宽
                # 在被读写」，跟占用率完全两回事。
                # 以前界面拿带宽利用率当占用率画曲线，显存明明快满了
                # 曲线却只有 30%，看着像没占满。
                # 带宽利用率单独放 mem_bandwidth_pct，别再混用。
                "mem_pct": safe(lambda: round(mem.used / mem.total * 100, 1) if mem.total else None),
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


_DISK_MAP = {"at": 0, "value": {}}


def _drive_models():
    """盘符 → 物理盘型号名。

    用来把硬盘温度精确对到分区上。
    例：{'C:': 'Samsung SSD 970 EVO 1TB', 'E:': 'Teclast 1TB SSD'}

    ⚠ 为什么不在 Python 里直接查 WMI：
    pywin32 的动态 COM 包装取不到关联类 —— `logical.associations(...)`
    直接报「<unknown>.associations」。但 PowerShell 的
    Get-CimAssociatedInstance 完全正常，所以这一步交给 PowerShell 做一次，
    结果落成 JSON 缓存给 Python 读（硬件不变，映射也基本不变）。

    缓存 6 小时；文件不在或读失败时现场调一次 PowerShell 重新生成。
    """
    global _DISK_MAP
    now = time.time()
    if now - _DISK_MAP["at"] < 6 * 3600 and _DISK_MAP["value"]:
        return _DISK_MAP["value"]

    path = os.path.join(_DATA_DIR, "disk-map.json")
    value = {}
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            value = {str(k): str(v) for k, v in raw.items()}
    except Exception:
        value = {}

    if not value:
        # 缓存不在或坏了 —— 现场调一次 PowerShell 生成
        try:
            script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "..", "scripts", "gen-disk-map.ps1")
            script = os.path.normpath(script)
            if os.path.exists(script):
                subprocess.run(
                    ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                     "-File", script, path],
                    capture_output=True, timeout=30,
                )
                with open(path, "r", encoding="utf-8-sig") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    value = {str(k): str(v) for k, v in raw.items()}
        except Exception as exc:
            _log(f"生成盘符映射失败: {exc}")

    _DISK_MAP = {"at": now, "value": value}
    return value



_PS_EXE = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
_WIN_HOST = {"at": 0.0, "value": None}


def _is_wsl():
    try:
        return os.path.exists(_PS_EXE)
    except Exception:
        return False


def _read_windows_host():
    """WSL 下从 Windows PowerShell 采 Windows 真机的 CPU/内存（psutil 在 WSL 里只能看到虚拟机自己的数据）。"""
    now = time.time()
    if now - _WIN_HOST["at"] < 6.0:
        return _WIN_HOST["value"]
    _WIN_HOST["at"] = now
    try:
        import base64
        script = """
$p = Get-CimInstance Win32_Processor | Select-Object -First 1 Name,NumberOfCores,NumberOfLogicalProcessors,LoadPercentage,CurrentClockSpeed
$o = Get-CimInstance Win32_OperatingSystem
$c = Get-Counter '\Processor(*)\% Processor Time' -SampleInterval 1 -MaxSamples 1 -ErrorAction SilentlyContinue
$per = @($c.CounterSamples | Where-Object { $_.InstanceName -match '^[0-9]+$' } | ForEach-Object { [math]::Round($_.CookedValue,1) })
[pscustomobject]@{name=$p.Name.Trim(); cores=$p.NumberOfCores; logicals=$p.NumberOfLogicalProcessors; load=$p.LoadPercentage; clock=$p.CurrentClockSpeed; memTotal=$o.TotalVisibleMemorySize; memFree=$o.FreePhysicalMemory; perCore=$per} | ConvertTo-Json -Compress
"""
        enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        r = subprocess.run([_PS_EXE, "-NoProfile", "-EncodedCommand", enc], capture_output=True, timeout=18)
        raw = (r.stdout or b"").decode("utf-8", "replace").strip()
        data = json.loads(raw.splitlines()[-1]) if raw else None
        if isinstance(data, dict):
            mem_total_kb = float(data.get("memTotal") or 0)
            mem_free_kb = float(data.get("memFree") or 0)
            used = max(0.0, mem_total_kb - mem_free_kb)
            val = {
                "cpu": {"total": round(float(data.get("load") or 0), 1),
                        "cores": [round(float(x), 1) for x in (data.get("perCore") or [])],
                        "core_count": int(data.get("logicals") or data.get("cores") or 0)},
                "memory": {"total_gb": round(mem_total_kb / 1048576.0, 1),
                           "used_gb": round(used / 1048576.0, 1),
                           "available_gb": round(mem_free_kb / 1048576.0, 1),
                           "percent": round((used / mem_total_kb * 100.0) if mem_total_kb else 0, 1),
                           "swap_used_gb": 0},
                "name": str(data.get("name") or "")[:80],
                "clock_mhz": float(data.get("clock") or 0) or None,
            }
            _WIN_HOST["value"] = val
            return val
    except Exception:
        pass
    _WIN_HOST["value"] = None
    return None



_LHM_WIN = {"at": 0.0, "value": None}


def _read_lhm_win_sensors():
    """WSL 下通过 Windows PowerShell 读 LibreHardwareMonitor WMI 的 CPU 温度/功耗（真机读数）。"""
    now = time.time()
    if now - _LHM_WIN["at"] < 6.0:
        return _LHM_WIN["value"]
    _LHM_WIN["at"] = now
    try:
        import base64
        script = r"""
try {
  $s = Get-CimInstance -Namespace root/LibreHardwareMonitor -ClassName Sensor -ErrorAction Stop
  $temps = @($s | Where-Object { $_.SensorType -eq 'Temperature' -and $_.Identifier -match '/(intelcpu|amdcpu)/' -and $_.Name -notmatch 'Distance' } | ForEach-Object { @{ n = $_.Name; v = [math]::Round([double]$_.Value, 1) } })
  $p = $s | Where-Object { $_.SensorType -eq 'Power' -and $_.Identifier -match '/(intelcpu|amdcpu)/' -and $_.Name -match 'Package' } | Select-Object -First 1
  $pw = if ($p -ne $null) { [math]::Round([double]$p.Value, 1) } else { $null }
  [pscustomobject]@{ temps = $temps; power = $pw } | ConvertTo-Json -Compress -Depth 4
} catch { "" }
"""
        enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        r = subprocess.run([_PS_EXE, "-NoProfile", "-EncodedCommand", enc], capture_output=True, timeout=15)
        raw = (r.stdout or b"").decode("utf-8", "replace").strip()
        if not raw:
            _LHM_WIN["value"] = None
            return None
        data = json.loads(raw.splitlines()[-1])
        out = {}
        for it in (data.get("temps") or []):
            n = str(it.get("n") or "").strip()
            try: v = float(it.get("v"))
            except Exception: continue
            if n and 0 < v < 120: out[n] = round(v, 1)
        if out:
            cores = [v for k, v in out.items() if "Core" in k]
            if cores: out["CPU Max"] = round(max(cores), 1)
            val = {"temps": out, "power": data.get("power")}
            _LHM_WIN["value"] = val
            return val
    except Exception:
        pass
    _LHM_WIN["value"] = None
    return None


def collect_host():
    """采一帧主机指标。"""
    temps = _TEMPS.get()
    board = {k: v for k, v in temps.items() if not k.startswith("cpu_")}

    # CPU 温度、频率、功耗、风扇转速、硬盘温度都从 LibreHardwareMonitor 取。
    # 没有才退回 ACPI 热区（那是环境温度，不是 CPU 温度）
    lhm = _read_lhm_sensors()
    lhm_cpu = lhm.get("cpu", {})
    cpu_temp = dict(lhm_cpu.get("temps", {}))
    lhmw = _read_lhm_win_sensors() if _is_wsl() else None
    if lhmw and lhmw.get("temps"):
        cpu_temp = dict(lhmw["temps"])
    cpu_power = (lhmw or {}).get("power")
    if cpu_power is None:
        cpu_power = lhm_cpu.get("power_w")
    fans = lhm.get("fans", {})
    disk_temps = lhm.get("disk_temps", {})

    disks = _disks()
    # 把硬盘温度挂到对应的分区上。
    # ⚠ 必须按**型号名**匹配 —— 之前按顺序取第一个有温度的，
    # 结果三个分区全显示同一个数，那是错的。
    if disk_temps:
        drive_models = _drive_models()
        for disk in disks:
            path = str(disk.get("path") or "")
            letter = path[:2] if len(path) >= 2 else ""
            model = drive_models.get(letter)
            disk["temp_c"] = disk_temps.get(model) if model else None
            disk["model"] = model

    win = _read_windows_host() if _is_wsl() else None
    return {
        "hostname": socket.gethostname(),
        "os": _os_string(),
        "uptime_s": int(time.time() - _BOOT),
        "cpu": (win["cpu"] if win else _cpu_percent()),
        "memory": (win["memory"] if win else _memory()),
        "disks": disks,
        "network": _network(),
        # CPU 型号（WSL 下取 Windows 真机 Win32_Processor；LHM 有则用 LHM）
        "cpu_model": ((win or {}).get("name") or lhm.get("cpu_model")),
        "board_model": lhm.get("board_model"),
        # CPU 频率（MHz）与功耗（W）—— 频率 WSL 下取 Win32_Processor，功耗要 LHM
        "cpu_clock_mhz": ((win or {}).get("clock_mhz") or lhm_cpu.get("clock_mhz")),
        "cpu_power_w": cpu_power,
        # 主板风扇转速（RPM）
        "fans": fans,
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
