import clr
import sys

sys.stdout.reconfigure(encoding="utf-8")
clr.AddReference(r"E:\06-Python\LibreHardwareMonitorLib.dll")
from System import Type, Activator, Reflection, UInt32

asm = Reflection.Assembly.LoadFrom(r"E:\06-Python\LibreHardwareMonitorLib.dll")
ring0 = asm.GetType("LibreHardwareMonitor.Hardware.Ring0")

print("=== Ring0.Open ===")
try:
    ring0.GetMethod("Open").Invoke(None, [])
    print("Open 调用完成")
    is_open = ring0.GetMethod("get_IsOpen").Invoke(None, [])
    print("IsOpen =", is_open)
except Exception as e:
    print("Open 失败:", e)
    raise SystemExit(1)

print("=== GetReport ===")
try:
    print(str(ring0.GetMethod("GetReport").Invoke(None, []))[:400])
except Exception as e:
    print("GetReport 失败:", e)

print("=== ReadMsr 0x19C (IA32_THERM_STATUS) ===")
# 按签名找：ReadMsr(UInt32, UInt32&, UInt32&)
for m in ring0.GetMethods():
    if m.Name == "ReadMsr":
        print("  候选:", [(p.ParameterType.FullName, p.Name) for p in m.GetParameters()])
        try:
            eax = UInt32(0)
            edx = UInt32(0)
            ok = m.Invoke(None, [UInt32(0x19C), eax, edx])
            eax = UInt32(0); edx = UInt32(0)
            ok = m.Invoke(None, [UInt32(0x19C), eax, edx])
            print("  调用结果:", ok)
            print("  eax =", hex(int(eax)), " edx =", hex(int(edx)))
            if ok:
                val = (int(eax) >> 16) & 0xFF
                print("  >>> 温度(TDIO):", val, "C")
                # IA32_THERM_STATUS bit 19 = Digital Readout valid
                print("  >>> DigitalReadout 有效位:", bool((int(eax) >> 19) & 1))
                # 包温度：MSR 0x1B1

        except Exception as e:
            print("  调用失败:", e)
