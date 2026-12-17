import clr
import sys

sys.stdout.reconfigure(encoding="utf-8")
clr.AddReference(r"E:\06-Python\LibreHardwareMonitorLib.dll")
from System import Type, Activator, Reflection, UInt32, UInt64, UInt16

asm = Reflection.Assembly.LoadFrom(r"E:\06-Python\LibreHardwareMonitorLib.dll")
ring0 = asm.GetType("LibreHardwareMonitor.Hardware.Ring0")
ga_type = asm.GetType("LibreHardwareMonitor.Hardware.GroupAffinity")

ring0.GetMethod("Open").Invoke(None, [])
print("Ring0 IsOpen =", ring0.GetMethod("get_IsOpen").Invoke(None, []))

read_msr = None
for m in ring0.GetMethods():
    if m.Name == "ReadMsr" and len(m.GetParameters()) == 4:
        read_msr = m
        break

print("=== 逐个核心读 MSR 0x19C (IA32_THERM_STATUS) ===")
for core in range(12):
    # group=0, mask=1<<core —— 绑到具体核心才能读它的 MSR
    ga = Activator.CreateInstance(ga_type, [UInt16(0), UInt64(1 << core)])
    eax = UInt32(0)
    edx = UInt32(0)
    try:
        ok = read_msr.Invoke(None, [UInt32(0x19C), eax, edx, ga])
    except Exception as e:
        print(f"  核心 {core}: 调用失败 {str(e)[:80]}")
        continue
    value = int(eax)
    temp = (value >> 16) & 0xFF
    valid = bool((value >> 19) & 1)
    status = (value >> 0) & 0x7
    print(f"  核心 {core}: ok={ok} eax=0x{value:x} 温度={temp}C 有效={valid} 状态={status}")

print()
print("=== 读 MSR 0x1B1 (IA32_PACK_THERM_STATUS) ===")
for core in (0, 1):
    ga = Activator.CreateInstance(ga_type, [UInt16(0), UInt64(1 << core)])
    eax = UInt32(0)
    edx = UInt32(0)
    try:
        ok = read_msr.Invoke(None, [UInt32(0x1B1), eax, edx, ga])
        value = int(eax)
        print(f"  核心 {core}: ok={ok} eax=0x{value:x} 温度={(value >> 16) & 0xFF}C 有效={bool((value >> 20) & 1)}")
    except Exception as e:
        print(f"  核心 {core}: 失败 {str(e)[:80]}")
