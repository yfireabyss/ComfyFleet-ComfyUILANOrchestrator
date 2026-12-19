# ComfyFleet worker 看门狗
#
# worker 进程会因为各种原因静默消失（COM/WMI 崩溃、机器休眠、误杀…），
# 掉线后看板就一直是「0/1 在线」。这个脚本每 5 分钟检查一次，
# 9760 不通就把 worker 拉起来。
#
# 注册（Windows 侧，管理员不需要）：
#   schtasks /Create /TN "ComfyFleet-WorkerWatchdog" /TR "powershell.exe -NoProfile -ExecutionPolicy Bypass -File E:\06-Python\worker-watchdog.ps1" /SC MINUTE /MO 5 /F
#
# 手动跑一次看看有没有问题：
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File E:\06-Python\worker-watchdog.ps1

$ErrorActionPreference = 'Continue'

# 9760 有没有人听 —— 有就说明 worker 活着，退出
$listen = Get-NetTCPConnection -LocalPort 9760 -State Listen -ErrorAction SilentlyContinue
if ($listen) {
    Write-Output ("{0} worker 正常（PID {1}）" -f (Get-Date -Format 'HH:mm:ss'), $listen.OwningProcess)
    exit 0
}

Write-Output ("{0} worker 没在跑，重新启动" -f (Get-Date -Format 'HH:mm:ss'))

$start = 'E:\06-Python\worker-start.ps1'
if (-not (Test-Path $start)) {
    Write-Output "找不到启动脚本：$start"
    exit 1
}

& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $start
