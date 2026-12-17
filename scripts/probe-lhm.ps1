$ErrorActionPreference = 'Continue'
$exe = 'E:\06-Python\LibreHardwareMonitor.exe'
Write-Output "=== 尝试启动 LHM ==="
try {
    $p = Start-Process -FilePath $exe -PassThru -ErrorAction Stop
    Start-Sleep -Seconds 8
    if ($p.HasExited) {
        Write-Output "进程已退出，退出码 $($p.ExitCode)"
    } else {
        Write-Output "运行中 PID $($p.Id)"
    }
} catch {
    Write-Output "启动异常: $($_.Exception.Message)"
}

Write-Output "=== 应用日志里的 Libre 错误 ==="
try {
    Get-WinEvent -LogName Application -MaxEvents 10 -ErrorAction SilentlyContinue |
        Where-Object { $_.Message -like '*Libre*' -or $_.Message -like '*HardwareMonitor*' } |
        Select-Object -First 3 TimeCreated, Id, Message |
        Format-List
} catch {
    Write-Output "读日志失败: $($_.Exception.Message)"
}

Write-Output "=== .NET 运行时版本 ==="
try {
    $key = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full' -ErrorAction Stop
    Write-Output "Release: $($key.Release)  (>=461808 即可)"
} catch {
    Write-Output "读注册表失败: $($_.Exception.Message)"
}

Write-Output "=== 命名空间是否注册 ==="
foreach ($ns in @('root/LibreHardwareMonitor', 'root/OpenHardwareMonitor')) {
    try {
        $null = Get-CimInstance -Namespace $ns -ClassName __NAMESPACE__ -ErrorAction Stop
        Write-Output "$ns 存在"
    } catch {
        Write-Output "$ns 不存在"
    }
}
