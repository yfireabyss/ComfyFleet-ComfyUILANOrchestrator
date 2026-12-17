import sys

import wmi

sys.stdout.reconfigure(encoding="utf-8")
cq = wmi.WMI(namespace="root/LibreHardwareMonitor")

print("=== 所有硬件的属性 ===")
for hw in cq.Hardware():
    attrs = []
    for attr in ("Name", "Identifier", "HardwareType", "Index", "Disk", "MountPoint"):
        try:
            v = getattr(hw, attr)
            attrs.append(f"{attr}={v!r}")
        except Exception:
            pass
    print("  " + " | ".join(attrs))

print()
print("=== 存储类硬件的 Sensor 与 Parent ===")
for sensor in cq.Sensor():
    parent = str(sensor.Parent or "")
    if parent.startswith("/nvme/") or parent.startswith("/hdd/"):
        print(f"  Parent={parent} Name={sensor.Name!r} Type={sensor.SensorType} Value={sensor.Value}")
