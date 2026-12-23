#!/bin/bash
# WSL interop 自检 + 自愈触发。
#
# 背景（2026-12-23 实测 r9000p）：WSL 长期运行后 interop socket 老化失效，
#   所有 Windows exe 调用报 "Invalid argument"：
#     /mnt/c/Windows/System32/nvidia-smi.exe: Invalid argument
#     /mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe: Invalid argument
#   影响：worker 无法重启 ComfyUI、无法做确定性修复（pip 装模块）。
#   注：/etc/wsl.conf 的 [interop] enabled=true 只是**开关**，
#       真正决定能不能用的是每次 WSL 启动时新建的 /run/WSL/*_interop socket。
#       socket 老化 → 必须重启 WSL 才能恢复。
#
# ComfyUI 不受影响 —— 它由 Windows 计划任务（ComfyUI Local Server / Watchdog）管，
#   WSL 重启后 watchdog 会自动拉起，正在跑的任务不会因此中断。
#
# 本脚本做的事：
#   1) 正常 → 退出 0
#   2) 失效 → 写标记文件到 E 盘（Windows 侧可见），由 Windows 计划任务
#      「ComfyFleet Interop Repair」读取并执行 wsl --shutdown；没有该计划任务时
#      打印 NEEDS_WSL_RESTART 让人来管。
set -u
FLAG_DIR=${CF_INTEROP_FLAG_DIR:-/mnt/e/ComfyUI/01-run}
FLAG="$FLAG_DIR/interop-repair-needed.flag"
mkdir -p "$FLAG_DIR" 2>/dev/null || true

if /mnt/c/Windows/System32/cmd.exe /c echo ok >/dev/null 2>&1; then
  # 恢复正常 → 清掉标记
  rm -f "$FLAG" 2>/dev/null || true
  exit 0
fi

# 先试最小自愈（2026-12-23 实测）：interop 失效时 /proc/sys/fs/binfmt_misc/WSLInterop
# 常常是被内核丢了，把注册项补回来即可恢复，**不必重启 WSL**（重启会杀掉 worker）。
if [ ! -e /proc/sys/fs/binfmt_misc/WSLInterop ]; then
  echo ":WSLInterop:M::MZ::/init:PF" > /proc/sys/fs/binfmt_misc/register 2>/dev/null || true
  if /mnt/c/Windows/System32/cmd.exe /c echo ok >/dev/null 2>&1; then
    rm -f "$FLAG" 2>/dev/null || true
    echo "SELF_HEALED_BINFMT（已补回 WSLInterop 注册，无需重启 WSL）"
    exit 0
  fi
fi

# 失效：写标记（内容含原因与时间，便于排查）
{
  echo "time=$(date '+%F %T')"
  echo "host=$(hostname)"
  echo "reason=Windows exe 调用返回 Invalid argument（interop socket 失效）"
  echo "action=wsl --shutdown（从 Windows 侧执行；WSL 重启后计划任务会拉起 ComfyUI）"
} > "$FLAG" 2>/dev/null || true

echo "NEEDS_WSL_RESTART"
exit 2
