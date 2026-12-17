$ErrorActionPreference = 'Continue'

# 注册 LibreHardwareMonitor 为开机自启（最高权限）。
#
# 为什么必须常驻：LHM 的 exe 是 root/LibreHardwareMonitor 这个 WMI 命名空间的
# 提供者。worker 靠它读 CPU 核心温度与封装温度 ——
# 没有它，Windows 自带的只有 ACPI 热区温度（TZ00，27~30°C，那是环境温度，假的）。

$taskName = 'ComfyFleet-LibreHardwareMonitor'
$exe = 'E:\06-Python\LibreHardwareMonitor.exe'

Write-Output '=== 删掉旧任务（如果有） ==='
& schtasks.exe /Delete /TN $taskName /F 2>&1 | Out-Null

Write-Output '=== 注册新任务 ==='
# /SC ONLOGON 开机登录时启动
# /RL HIGHEST 最高权限（读传感器需要）
# /RU SYSTEM 以系统身份跑（不受用户登录状态影响）
$result = & schtasks.exe /Create `
    /TN $taskName `
    /TR "`"$exe`"" `
    /SC ONLOGON `
    /RL HIGHEST `
    /RU SYSTEM `
    /F 2>&1
Write-Output $result

Write-Output '=== 验证 ==='
& schtasks.exe /Query /TN $taskName /V /FO LIST 2>&1 |
    Select-String -Pattern 'TaskName|Status|Task To Run|Run As User' |
    ForEach-Object { Write-Output "  $_" }
