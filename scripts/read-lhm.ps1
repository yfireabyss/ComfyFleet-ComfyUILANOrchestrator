$ErrorActionPreference = 'Continue'
Write-Output '=== 以管理员读 LHM 传感器 ==='
try {
    $sensors = Get-CimInstance -Namespace 'root/LibreHardwareMonitor' -ClassName Sensor -ErrorAction Stop
    Write-Output "传感器总数: $($sensors.Count)"
    $temps = $sensors | Where-Object { $_.SensorType -eq 'Temperature' }
    Write-Output "温度传感器: $($temps.Count)"
    $temps | Select-Object -First 20 Name, Value, Identifier | Format-Table -AutoSize
} catch {
    Write-Output "读失败: $($_.Exception.Message)"
}
