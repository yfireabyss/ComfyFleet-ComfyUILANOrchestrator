$ErrorActionPreference = 'Continue'

# LHM（LibreHardwareMonitor）必须常驻 ——
# 它是 root/LibreHardwareMonitor 这个 WMI 命名空间的提供者，
# worker 靠它读 CPU 核心温度与封装温度。
# 缺了它，看板上的 CPU 温度就只剩 ACPI 热区温度（TZ00，27~30°C，假的）。

Write-Output '=== 清理旧进程 ==='
Get-Process -Name LibreHardwareMonitor -ErrorAction SilentlyContinue |
    ForEach-Object {
        Write-Output "  停 PID $($_.Id)"
        Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
    }
Start-Sleep -Seconds 3

Write-Output '=== 检查文件 ==='
$need = @('LibreHardwareMonitor.exe', 'LibreHardwareMonitorLib.dll',
          'WinRing0x64.sys', 'WinRing0.sys', 'Aga.Controls.dll',
          'OxyPlot.dll', 'OxyPlot.WindowsForms.dll')
$missing = @()
foreach ($f in $need) {
    if (Test-Path "E:\06-Python\$f") {
        Write-Output "  有 $f"
    } else {
        Write-Output "  缺 $f"
        $missing += $f
    }
}
if ($missing.Count -gt 0) {
    Write-Output "缺文件，放弃启动"
    exit 1
}

Write-Output '=== 启动 ==='
$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = 'E:\06-Python\LibreHardwareMonitor.exe'
$psi.WorkingDirectory = 'E:\06-Python'
$psi.UseShellExecute = $false
$psi.WindowStyle = 'Hidden'
$p = [System.Diagnostics.Process]::Start($psi)
Start-Sleep -Seconds 12

if ($p.HasExited) {
    Write-Output "启动后退出，退出码 $($p.ExitCode)"
    exit 1
}
Write-Output "运行中 PID $($p.Id)"

Write-Output '=== 验证命名空间 ==='
try {
    $s = Get-CimInstance -Namespace 'root/LibreHardwareMonitor' -ClassName Sensor -ErrorAction Stop
    $cpu = $s | Where-Object {
        $_.SensorType -eq 'Temperature' -and
        $_.Identifier -like '/intelcpu/*' -and
        $_.Name -notlike '*Distance*'
    }
    Write-Output "CPU 温度传感器 $($cpu.Count) 个"
    $cpu | Select-Object Name, Value | Format-Table -AutoSize
} catch {
    Write-Output "命名空间不可用: $($_.Exception.Message)"
    exit 1
}
