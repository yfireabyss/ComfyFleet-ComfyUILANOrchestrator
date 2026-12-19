#!/bin/bash
# ComfyFleet（智能任务调度管理系统）MySQL 备份脚本
#
# 规则（2026-12-20 定）：
#   - 数据库不对外暴露：只允许 serv 通过本机 127.0.0.1 访问，worker / mcp / web 一律走 API
#   - 每半小时备份一次（root crontab: */30 * * * *）
#   - 轮换：GFS 分层保留（每日/每三日/每周/每季度/半年，各自份数见 prune-mysql-backups.py）
#
# 安装（t430）：
#   sudo cp scripts/backup-mysql.sh /usr/local/bin/comfyfleet-db-backup.sh && sudo chmod 755 ...
#   (crontab -l 2>/dev/null | grep -v comfyfleet-db-backup; echo "*/30 * * * * /usr/local/bin/comfyfleet-db-backup.sh >> /var/log/comfyfleet-db-backup.log 2>&1") | crontab -
set -u

DB_NAME=comfyfleet
BACKUP_DIR=/var/backups/comfyfleet
CFG=/home/fireabyss/comfyfleet-dev/config/mysql.json
MYSQLDUMP=/www/server/mysql/bin/mysqldump

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

read_cfg() {
  python3 - "$1" <<'PY' 2>/dev/null || echo ""
import json, sys
try:
    d = json.load(open("/home/fireabyss/comfyfleet-dev/config/mysql.json", encoding="utf-8"))
    print(d.get(sys.argv[1], ""))
except Exception:
    pass
PY
}

DB_USER=$(read_cfg user); DB_USER=${DB_USER:-comfyfleet}
DB_PASS=$(read_cfg password)

TS=$(date +%Y%m%d-%H%M%S)
OUT="$BACKUP_DIR/${DB_NAME}-${TS}.sql.gz"
TMP="$OUT.tmp"

"$MYSQLDUMP" -h127.0.0.1 -u"$DB_USER" -p"$DB_PASS" \
  --single-transaction --routines --triggers --skip-lock-tables \
  --default-character-set=utf8mb4 "$DB_NAME" 2>/dev/null | gzip -c > "$TMP"
RC=${PIPESTATUS[0]}
if [ "$RC" -ne 0 ] || [ ! -s "$TMP" ]; then
  echo "$(date '+%F %T') 备份失败 rc=$RC"
  rm -f "$TMP"
  exit 1
fi
mv "$TMP" "$OUT"
chmod 600 "$OUT"
echo "$(date '+%F %T') 备份完成 $(basename "$OUT") $(du -h "$OUT" | cut -f1)"

# 轮换：GFS 分层保留（最近 24h 全留 + 每日 14 + 每三日 10 + 每周 12 + 每季度 8 + 半年 5）
python3 /usr/local/bin/comfyfleet-prune-backups.py "$BACKUP_DIR" --apply 2>&1 | tail -1
