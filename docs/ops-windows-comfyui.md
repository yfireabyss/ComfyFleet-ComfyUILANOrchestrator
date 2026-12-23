# Windows 侧 ComfyUI 的启动与 WSL interop（r9000p / dsh-host）

## 为什么 ComfyUI 不能由 WSL 启动

ComfyUI 跑在 **Windows 原生**（`E:\ComfyUI\...`），WSL 只是监控与调度侧。
如果 ComfyUI 由 WSL 里的 worker 进程拉起，它就是 WSL 的子进程 —— WSL 一重启/挂起/升级，
Windows 进程会被连带杀掉，正在跑的任务直接中断。

**正确做法：由 Windows 计划任务管，WSL 完全不碰它的生命周期。**

## r9000p（192.168.188.8 / RTX 4060 Laptop / 8188）

| 计划任务 | 调用 | 触发 |
|---|---|---|
| `ComfyUI Local Server` | `cmd /c E:\ComfyUI\01-run\start_comfyui.bat` | 开机 +30s |
| `ComfyUI Watchdog` | `powershell -File D:\MiniMax\scripts\comfyui-watchdog.ps1` | 每 2 分钟巡检 |

- 启动脚本 `E:\ComfyUI\01-run\start_comfyui.bat`：带原子锁（`%TEMP%\comfyui_8188.lock`），
  参数写同一行（`^` 续行符在 S4U/chcp65001 下会吞参数）。
- Watchdog：8188 没监听就 `Start-Process` 拉起 bat，输出重定向到 `E:\ComfyUI\01-run\comfyui-autostart.log`。

**验证手段**：WSL 重启后 `curl http://127.0.0.1:8188/system_stats` 仍 200 ⇒ 说明确实是 Windows 侧在管。

## dsh-host（192.168.188.7 / 4070 + 5060Ti / 8188 + 8189）

| 实例 | 包装脚本 | 启动脚本 |
|---|---|---|
| 8189 (5060Ti) | `D:\01-WorkBuddy\sh\comfyui-autostart-8189.bat` | `E:\02-5060ti\01-run\run_nvidia_gpu_with_git.bat` |
| 8188 (4070) | `D:\01-WorkBuddy\sh\comfyui-autostart-8188.bat` | 同上目录 |

包装脚本用 VBS 隐藏窗口自拉起（`comfyui-autostart-hidden.vbs`），并带 `:force` 段
（杀端口占用进程后重启）。

## ⚠ WSL interop 失效（2026-12-23 实测）

**症状**：WSL 里所有 Windows exe 调用报 `Invalid argument`：
```
/mnt/c/Windows/System32/nvidia-smi.exe: Invalid argument
/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe: Invalid argument
```
**影响**：worker 无法重启 ComfyUI、无法做确定性修复（pip 装模块）。

**根因**：`/etc/wsl.conf` 缺 `[interop] enabled=true`，WSL 用上了失效的旧 interop socket
（`/run/WSL/1_interop` 指向 12-22 的旧 socket）。

**修法**：
```bash
# 1) 补配置
printf '\n[interop]\nenabled=true\nappendWindowsPath=false\n' >> /etc/wsl.conf
# 2) 从 Windows 侧重启 WSL（WSL 侧调不了 wsl.exe）
ssh r9000p-win 'wsl.exe --shutdown'
# 3) 等 WSL 回来后验证
ssh r9000p 'curl -s http://127.0.0.1:9760/interop-check'
```

**ComfyUI 不受影响** —— 计划任务 + watchdog 会自动拉起，任务不会中断。

**防复发**：
- worker 提供 `GET /interop-check`（返回 `{ok, detail, hint}`），可挂监控
- `worker/interop_guard.sh`：启动自检，失效时提示需要重启 WSL

## worker 侧调用 Windows 的注意事项

| 坑 | 正解 |
|---|---|
| WSL 里直接 exec `python.exe` / `cmd.exe` → `Invalid argument` | 走 PowerShell；且用 `-EncodedCommand`（Base64）而不是 `-Command` 传长字符串（引号会被吞） |
| PowerShell 输出是 GBK/CP936 | 用 `capture_output` 接 bytes，再按 utf-8→gbk→cp936→latin-1 依次尝试解码 |
| 直接 Start-Process 拉起的进程仍是 WSL 会话的子进程 | 用 `Invoke-CimMethod Win32_Process.Create`（父进程是 WmiPrvSE），脱离 WSL 生命周期 |
| 判断 Windows 路径是否存在 | `os.path.exists` 在 WSL 侧对 `E:\...` 恒为 False，要先转 `/mnt/e/...` |
