#!/bin/bash
# 把 dsh-host 的 ComfyUI 输出目录持续同步到 t430 的 legacy 目录（rsync 增量，每 30 秒）
# 在 dsh-host（WSL）上运行：dsh-host 可 ssh 到 t430（见 ~/.ssh/config）
SRC=/mnt/e/BaiduSyncdisk/01-comfyui-output/
DST=t430:/var/comfyfleet/artifacts/legacy/
while true; do
  rsync -az --ignore-existing "$SRC" "$DST" 2>/dev/null
  sleep 30
done
