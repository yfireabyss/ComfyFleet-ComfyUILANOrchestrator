#!/bin/bash
# interop 自检 + 自愈：WSL 的 Windows exe 调用（interop）失效时自动修。
#
# 背景：2026-12-23 实测 r9000p 的 WSL 出现「所有 Windows exe 调用报 Invalid argument」——
#   根因是 /etc/wsl.conf 没写 [interop] enabled=true，WSL 用上了失效的旧 interop socket。
#   影响：worker 无法重启 ComfyUI、无法做确定性修复（pip 装模块）。
#   修法：补 [interop] 段 + wsl --shutdown 重启 WSL。
#
# ComfyUI 本身不受影响 —— 它由 Windows 计划任务（ComfyUI Local Server / Watchdog）管，
# WSL 重启后 watchdog 会自动拉起。
set -u
LOG=/var/log/comfyfleet-interop-guard.log
ok() { echo "[$(date '+%F %T')] $*" >> "$LOG" 2>/dev/null || true; }

if /mnt/c/Windows/System32/cmd.exe /c echo ok >/dev/null 2>&1; then
  exit 0   # interop 正常，无需处理
fi

log "interop 失效，检查 /etc/wsl.conf"
if ! grep -q '\[interop\]' /etc/wsl.conf 2>/dev/null; then
  printf '\n[interop]\nenabled=true\nappendWindowsPath=false\n' >> /etc/wsl.conf
  log "已补 [interop] 段，需重启 WSL 才生效"
  echo "NEEDS_WSL_RESTART"
  exit 2
fi
log "配置已有 [interop] 但仍失效 —— 多半是旧 interop socket 残留，需 wsl --shutdown"
echo "NEEDS_WSL_RESTART"
exit 2
