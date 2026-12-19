# ComfyFleet worker 启动脚本（Windows 原生）
#
# 为什么不用 WSL 里的 `setsid nohup`：
# 那是在 WSL 会话里启动 Windows exe，ssh 一断开，worker 就被连带杀掉 ——
# 实测 worker.log 最后写入时刻与 ssh 会话结束时刻完全吻合（03:25:12）。
# Start-Process 是 Windows 原生方式，进程彻底脱离当前会话，不会被带走。
#
# 用法（在 WSL 里）：
#   ssh dsh-host 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "E:\\06-Python\\worker-start.ps1"'

$ErrorActionPreference = 'Continue'

$py    = 'E:\06-Python\venv\Scripts\python.exe'
$main  = 'E:\06-Python\worker\monitor.py'
$log   = 'E:\06-Python\worker.log'

if (-not (Test-Path $py)) {
    Write-Output "找不到 python：$py"
    exit 1
}

# 已经在跑就别重复起 —— 两个 worker 抢 9760 会互相踢
$existing = Get-NetTCPConnection -LocalPort 9760 -State Listen -ErrorAction SilentlyContinue
if ($existing) {
    Write-Output "9760 已被占用（PID $($existing.OwningProcess)），worker 已在运行"
    exit 0
}

Write-Output "启动 worker..."
$p = Start-Process -FilePath $py `
    -ArgumentList @($main, '--port', '9760', '--name', '10600',
                    '--comfy', '5060ti=http://127.0.0.1:8189',
                    '--comfy', '4070=http://127.0.0.1:8188',
                    '--speech', 'http://127.0.0.1:8090') `
    -WorkingDirectory 'E:\06-Python' `
    -RedirectStandardOutput $log `
    -RedirectStandardError 'E:\06-Python\worker.err.log' `
    -WindowStyle Hidden `
    -PassThru

Write-Output "已启动，PID $($p.Id)"
Start-Sleep -Seconds 12
$listen = Get-NetTCPConnection -LocalPort 9760 -State Listen -ErrorAction SilentlyContinue
if ($listen) {
    Write-Output "正常：9760 已监听（PID $($listen.OwningProcess)）"
} else {
    Write-Output "异常：9760 没起来，看 E:\06-Python\worker.err.log"
    Get-Content 'E:\06-Python\worker.err.log' -Tail 15 -ErrorAction SilentlyContinue
    exit 1
}
