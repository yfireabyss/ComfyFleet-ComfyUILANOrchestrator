#!/bin/bash
# ComfyFleet 缩略图回填（t430 主机，系统 ffmpeg/ffprobe）
# 单次全量扫描：为缺失缩略图/时长的产物补齐 thumbs/<相对路径>.jpg 与 .duration，然后退出。
# 由 comfyfleet-thumbs.timer 定时执行；新产物由 comfyfleet-thumbs-watch.service（inotify）实时处理。
# 低优先级运行（nice 19 + ionice idle），flock 保证同一时刻只有一份。
nice -n 19 ionice -c 3 -p $$ 2>/dev/null || true
exec 9>/tmp/comfyfleet-thumbs-scan.lock
flock -n 9 || exit 0

cd /var/comfyfleet/artifacts || exit 1

process_one() {
  local f="${1#./}"
  [ -f "$f" ] || return 0
  local t="thumbs/${f}.jpg" d="thumbs/${f}.duration"
  case "${f,,}" in
    *.mp4|*.webm|*.mov|*.mkv|*.mp3|*.wav|*.flac|*.m4a|*.aac)
      if [ ! -s "$d" ]; then
        local du
        du=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$f" </dev/null 2>/dev/null | head -1)
        case "$du" in ''|*[!0-9.]*) ;; *) mkdir -p "$(dirname "$d")" && echo "$du" > "$d" ;; esac
      fi ;;
  esac
  [ -s "$t" ] && return 0
  mkdir -p "$(dirname "$t")" || return 0
  local tmp="${t}.tmp.$$.jpg"
  case "${f,,}" in
    *.mp4|*.webm|*.mov|*.mkv)
      # -ss 超过时长时 ffmpeg 返回码仍是 0 但不会写文件 → 回退判据看文件是否非空
      ffmpeg -v error -y -ss 0.5 -i "$f" -frames:v 1 -vf "scale=480:-2" -q:v 5 "$tmp" </dev/null >/dev/null 2>&1
      if [ ! -s "$tmp" ]; then
        rm -f "$tmp"
        ffmpeg -v error -y -i "$f" -frames:v 1 -vf "scale=480:-2" -q:v 5 "$tmp" </dev/null >/dev/null 2>&1
      fi ;;
    *)
      ffmpeg -v error -y -i "$f" -frames:v 1 -vf "scale=480:-2" -q:v 5 "$tmp" </dev/null >/dev/null 2>&1 ;;
  esac
  if [ -s "$tmp" ]; then mv -f "$tmp" "$t"; else rm -f "$tmp"; fi
}

find . -type f \( -iname '*.mp4' -o -iname '*.webm' -o -iname '*.mov' -o -iname '*.mkv' \
    -o -iname '*.png' -o -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.webp' -o -iname '*.gif' -o -iname '*.bmp' \
    -o -iname '*.mp3' -o -iname '*.wav' -o -iname '*.flac' -o -iname '*.m4a' -o -iname '*.aac' \) \
    -not -path './thumbs/*' -printf '%P\n' 2>/dev/null | while IFS= read -r f; do
  process_one "$f"
done
