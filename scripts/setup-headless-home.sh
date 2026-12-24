#!/usr/bin/env bash
# 初始化 job-mcp headless 执行对话用的**独立 DSH_HOME**（默认 ~/.dsh-headless）。
#
# 为什么需要（2026-12-25 实测）：
#   DSH web 服务（3080）会对它见过的会话长期持有 flock 写锁，job-mcp 用
#   --session-id 复用 slot 执行对话时报
#     "session ... is already owned by an active write handle"（slot 11/12/13 全中）。
#   根因是 slot 会话与 web 共用 ~/.dsh/sessions 同一份存储。
#   隔离后：web 看不到 slot 会话 → 不抢锁 → 三个固定执行对话能稳定复用；
#   副作用正好是我们要的：执行对话不再出现在用户的会话列表里，不产生垃圾对话。
#
# 做法：把 ~/.dsh 下除「会话/存储类」之外的条目全部软链过去（凭据、账号池、插件配置），
#   sessions/ 与 storages/ 保持真实独立目录。
#
# 用法：sudo bash scripts/setup-headless-home.sh [目标目录]
# 注意：目录属主必须是运行 job-mcp 的用户（默认 fireabyss），
#   否则 dsh 会报 "EACCES: permission denied, scandir .../session_projcache"（实测踩过）。
set -euo pipefail

SRC="${1:-$HOME/.dsh}"
DST="${2:-$HOME/.dsh-headless}"
OWNER="${SERVICE_USER:-fireabyss}"

[ -d "$SRC" ] || { echo "源 DSH_HOME 不存在：$SRC" >&2; exit 1; }

echo "源：$SRC"
echo "目标：$DST"

# 这些目录必须独立（不能软链），否则会和 web 实例共享会话存储 → 写锁冲突
INDEPENDENT=(sessions storages attachments cache logs backup authoritative history)

mkdir -p "$DST"
for entry in "$SRC"/.* "$SRC"/*; do
  name="$(basename "$entry")"
  [ "$name" = "." ] && continue
  [ "$name" = ".." ] && continue
  skip=0
  for ind in "${INDEPENDENT[@]}"; do
    [ "$name" = "$ind" ] && skip=1
  done
  [ "$skip" = "1" ] && continue
  [ -e "$DST/$name" ] && continue
  ln -s "$entry" "$DST/$name"
done

for ind in "${INDEPENDENT[@]}"; do
  mkdir -p "$DST/$ind"
done

# 属主：目录本体与独立子目录都要归运行服务的账号（软链目标不动）
chown -h "$OWNER":"$OWNER" "$DST"
chown -R "$OWNER":"$OWNER" "$DST/sessions" "$DST/storages"

echo "完成。独立 DSH_HOME：$DST"
echo "  · 软链条目：$(find "$DST" -maxdepth 1 -type l | wc -l)"
echo "  · 独立目录：sessions/ storages/（及 attachments cache logs backup）"
echo "  · 属主：$OWNER"
echo
echo "验证：DSH_HOME=$DST dsh --profile headless --json \"只回复 OK\""
