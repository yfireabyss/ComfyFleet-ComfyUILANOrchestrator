import collections
import sys

import wmi

sys.stdout.reconfigure(encoding="utf-8")
cq = wmi.WMI(namespace="root/LibreHardwareMonitor")

types = collections.Counter()
samples = collections.defaultdict(list)
for sensor in cq.Sensor():
    st = str(sensor.SensorType)
    types[st] += 1
    if len(samples[st]) < 6:
        samples[st].append(f"{sensor.Name}={sensor.Value} ({sensor.Parent})")

print("=== LHM 传感器类型统计 ===")
for st, n in types.most_common():
    print(f"  {st}: {n}")

print()
for st in ("Load", "Clock", "Power", "Fan", "Data", "Temperature"):
    if st in samples:
        print(f"=== {st} 样本 ===")
        for s in samples[st]:
            print("   ", s)
        print()
