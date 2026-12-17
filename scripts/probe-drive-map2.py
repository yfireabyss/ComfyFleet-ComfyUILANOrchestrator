import sys

import wmi

sys.stdout.reconfigure(encoding="utf-8")
cq = wmi.WMI()

print("=== Win32_LogicalDiskToPartition ===")
try:
    for assoc in cq.Win32_LogicalDiskToPartition():
        drive = assoc.Antecedent
        part = assoc.Dependent
        print(f"  盘={drive.DeviceID!r} 型号={part.Model!r} 盘型={part.Type!r} 大小={part.Size}")
except Exception as exc:
    print(f"  失败: {exc}")

print()
print("=== Win32_DiskDriveToDiskPartition ===")
try:
    for assoc in cq.Win32_DiskDriveToDiskPartition():
        drive = assoc.Antecedent
        part = assoc.Dependent
        print(f"  物理盘={drive.Model!r}(Index={drive.Index}) 分区={part.Model!r}")
except Exception as exc:
    print(f"  失败: {exc}")
