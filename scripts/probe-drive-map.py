import sys

import psutil
import wmi

sys.stdout.reconfigure(encoding="utf-8")
cq = wmi.WMI()

print("=== psutil 分区 ===")
for p in psutil.disk_partitions(all=False):
    print(f"  device={p.device!r} mountpoint={p.mountpoint!r} fstype={p.fstype!r}")

print()
print("=== Win32_DiskDrive ===")
for d in cq.Win32_DiskDrive():
    print(f"  Index={d.Index} DeviceID={d.DeviceID!r} Model={d.Model!r}")

print()
print("=== LogicalDisk 的关联类 ===")
for ld in cq.Win32_LogicalDisk():
    if int(ld.DriveType or 0) != 3:
        continue
    print(f"  {ld.DeviceID}")
    try:
        assoc = ld.associations(wri_result_class="Win32_DiskPartition")
        print(f"    关联数: {len(assoc)}")
    except Exception as exc:
        print(f"    associations 失败: {exc}")
    try:
        assoc2 = ld.associations(wmi_result_class="Win32_DiskPartition")
        print(f"    wmi_result_class 关联数: {len(assoc2)}")
    except Exception as exc:
        print(f"    wmi_result_class 失败: {exc}")
