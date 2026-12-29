#!/bin/bash
# ComfyFleet 缩略图实时生成（inotify 事件驱动，替代 8 秒全盘轮询）
# 监听 /var/comfyfleet/artifacts 下所有目录的新建/写入/改名/移入事件，只对新增产物生成缩略图与时长。
# 由 comfyfleet-thumbs-watch.service 常驻；低优先级、单实例锁。
nice -n 19 ionice -c 3 -p $$ 2>/dev/null || true
exec 8>/tmp/comfyfleet-thumbs-watch.lock
flock -n 8 || exit 0

ROOT=/var/comfyfleet/artifacts
cd "$ROOT" || exit 1
THUMBS="$ROOT/thumbs"

process_one() {
  local rel="$1"
  rel="${rel#./}"
  [ -f "$rel" ] || return 0
  case "$rel" in thumbs/*) return 0 ;; esac
  local t="$THUMBS/${rel}.jpg" d="$THUMBS/${rel}.duration"
  case "${rel,,}" in
    *.mp4|*.webm|*.mov|*.mkv|*.mp3|*.wav|*.flac|*.m4a|*.aac)
      if [ ! -s "$d" ]; then
        local du
        du=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$rel" </dev/null 2>/dev/null | head -1)
        case "$du" in ''|*[!0-9.]*) ;; *) mkdir -p "$(dirname "$d")" && echo "$du" > "$d" ;; esac
      fi ;;
  esac
  [ -s "$t" ] && return 0
  mkdir -p "$(dirname "$t")" || return 0
  local tmp="${t}.tmp.$$.jpg"
  case "${rel,,}" in
    *.mp4|*.webm|*.mov|*.mkv)
      ffmpeg -v error -y -ss 0.5 -i "$rel" -frames:v 1 -vf "scale=480:-2" -q:v 5 "$tmp" </dev/null >/dev/null 2>&1
      if [ ! -s "$tmp" ]; then
        rm -f "$tmp"
        ffmpeg -v error -y -i "$rel" -frames:v 1 -vf "scale=480:-2" -q:v 5 "$tmp" </dev/null >/dev/null 2>&1
      fi ;;
    *)
      ffmpeg -v error -y -i "$rel" -frames:v 1 -vf "scale=480:-2" -q:v 5 "$tmp" </dev/null >/dev/null 2>&1 ;;
  esac
  if [ -s "$tmp" ]; then mv -f "$tmp" "$t"; else rm -f "$tmp"; fi
}

# inotifywait -m -r 输出 "目录 事件 文件名"；只看落盘类事件，逐个处理（每次只跑一个 ffmpeg）
inotifywait -m -r -q -e close_write -e moved_to --format '%w%f' "$ROOT" 2>/dev/null | while IFS= read -r f; do
  process_one "${f#$ROOT/}"
done
