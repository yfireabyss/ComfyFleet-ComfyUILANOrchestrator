#!/usr/bin/env python3
"""MySQL 备份轮换（GFS 分层保留）。

备份每 30 分钟一份：`comfyfleet-YYYYMMDD-HHMMSS.sql.gz`。
按 GFS（Grandfather-Father-Son）思路分层 —— 每层按「桶」保留最新一份，各有份数上限：

  最近 24 小时   每 30 分钟一份全留            48 份
  每日           每个自然日 1 份（取当天最后一份） 14 份（2 周）
  每三日         每 3 天 1 份                   10 份（约 1 个月）
  每周           每个 ISO 周 1 份                12 份（约 3 个月）
  每季度         每个季度 1 份                   8 份（约 2 年）
  半年           每半年 1 份                    5 份（约 2.5 年）

口径来自通行 GFS 做法（Acronis GFS：每日最低 1 周、每周默认 4 周；
Veeam GFS：weekly / monthly / quarterly / yearly 长期归档层）。
一份备份可以同时属于多个层 —— 任一层的保留集合包含它就留下，都不包含就删掉。

用法：
  python3 prune-mysql-backups.py <备份目录>          # 干跑：只打印
  python3 prune-mysql-backups.py <备份目录> --apply  # 真删
"""
import os
import re
import sys
from datetime import datetime

PAT = re.compile(r'^comfyfleet-(\d{8})-(\d{6})\.sql\.gz$')

KEEP_RAW = 48        # 最近 24 小时（每 30 分钟一份）
KEEP_DAILY = 14      # 每日 1 份 × 14 天
KEEP_3DAY = 10       # 每三日 1 份 × 10（约 1 个月）
KEEP_WEEKLY = 12     # 每周 1 份 × 12（约 3 个月）
KEEP_QUARTER = 8     # 每季度 1 份 × 8（约 2 年）
KEEP_HALFYEAR = 5    # 每半年 1 份 × 5（约 2.5 年）

TIERS = (
    ('daily', KEEP_DAILY),
    ('3day', KEEP_3DAY),
    ('weekly', KEEP_WEEKLY),
    ('quarter', KEEP_QUARTER),
    ('halfyear', KEEP_HALFYEAR),
)


def list_backups(folder):
    """返回 [(datetime, filename)]，新的在前。"""
    out = []
    for name in os.listdir(folder):
        m = PAT.match(name)
        if not m:
            continue
        try:
            dt = datetime.strptime(m.group(1) + m.group(2), '%Y%m%d%H%M%S')
        except ValueError:
            continue
        out.append((dt, name))
    out.sort(reverse=True)
    return out


def bucket_key(dt, kind):
    if kind == 'daily':
        return dt.date()
    if kind == '3day':
        return dt.date().toordinal() // 3
    if kind == 'weekly':
        iso = dt.isocalendar()
        return (iso[0], iso[1])
    if kind == 'quarter':
        return (dt.year, (dt.month - 1) // 3)
    if kind == 'halfyear':
        return (dt.year, 0 if dt.month <= 6 else 1)
    return None


def select_keep(items):
    """从 [(dt, name)]（新→旧）里选出要保留的文件名集合。"""
    keep = set()
    keep.update(name for _dt, name in items[:KEEP_RAW])
    for kind, limit in TIERS:
        seen = set()
        for dt, name in items:          # 新的在前 → 每桶第一份就是该桶最新的
            key = bucket_key(dt, kind)
            if key in seen:
                continue
            seen.add(key)
            keep.add(name)
            if len(seen) >= limit:
                break
    return keep


def main():
    if len(sys.argv) < 2:
        print('用法: prune-mysql-backups.py <备份目录> [--apply]')
        return 2
    folder = sys.argv[1]
    apply = '--apply' in sys.argv[2:]
    items = list_backups(folder)
    keep = select_keep(items)
    removed = 0
    for _dt, name in items:
        if name in keep:
            continue
        path = os.path.join(folder, name)
        if apply:
            try:
                os.remove(path)
                removed += 1
            except OSError as exc:
                print('删除失败', name, exc)
        else:
            print('将删除', name)
    print('备份 %d 份 → 保留 %d 份%s' % (
        len(items), len(keep),
        ('，已删 %d 份' % removed) if apply else '（干跑）'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
