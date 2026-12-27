#!/bin/bash
# ComfyFleet 缩略图自动生成（t430 主机，使用系统 ffmpeg）
# 扫描 /var/comfyfleet/artifacts 下所有图片/视频产物，为缺失缩略图的生成 thumbs/<相对路径>.jpg
cd /var/comfyfleet/artifacts || exit 1
while true; do
  find . -type f \( -iname '*.mp4' -o -iname '*.webm' -o -iname '*.mov' -o -iname '*.mkv' \
      -o -iname '*.png' -o -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.webp' -o -iname '*.gif' -o -iname '*.bmp' \
      -o -iname '*.mp3' -o -iname '*.wav' -o -iname '*.flac' -o -iname '*.m4a' -o -iname '*.aac' \) \
      -not -path './thumbs/*' 2>/dev/null | while IFS= read -r f; do
    f=${f#./}
    t="thumbs/${f}.jpg"
    d="thumbs/${f}.duration"
    case "${f,,}" in
      *.mp4|*.webm|*.mov|*.mkv|*.mp3|*.wav|*.flac|*.m4a|*.aac)
        if [ ! -s "$d" ]; then
          du=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$f" </dev/null 2>/dev/null | head -1)
          case "$du" in ''|*[!0-9.]*) ;; *) mkdir -p "$(dirname "$d")" && echo "$du" > "$d" ;; esac
        fi ;;
    esac
    [ -s "$t" ] && continue
    mkdir -p "$(dirname "$t")" || continue
    tmp="${t}.tmp.jpg"
    case "${f,,}" in
      *.mp4|*.webm|*.mov|*.mkv)
        # 注意：-ss 超过时长时 ffmpeg 返回码仍是 0 但不会写文件（实测 0.2s 短视频 -ss 0.5 → rc=0、无产物），
        # 所以回退判据必须看文件是否非空，不能看返回码。
        ffmpeg -v error -y -ss 0.5 -i "$f" -frames:v 1 -vf "scale=480:-2" -q:v 5 "$tmp" </dev/null >/dev/null 2>&1
        if [ ! -s "$tmp" ]; then
          rm -f "$tmp"
          ffmpeg -v error -y -i "$f" -frames:v 1 -vf "scale=480:-2" -q:v 5 "$tmp" </dev/null >/dev/null 2>&1
        fi ;;
      .png|*.jpg|*.jpeg|*.webp|*.gif|*.bmp)
        ffmpeg -v error -y -i "$f" -frames:v 1 -vf "scale=480:-2" -q:v 5 "$tmp" </dev/null >/dev/null 2>&1 ;;
      *)
        ffmpeg -v error -y -i "$f" -frames:v 1 -vf "scale=480:-2" -q:v 5 "$tmp" </dev/null >/dev/null 2>&1 ;;
    esac
    if [ -s "$tmp" ]; then mv -f "$tmp" "$t"; else rm -f "$tmp"; fi
  done
  sleep 8
done
