#!/bin/bash
# 等 worker 落出第一份任务档案（MCP 的长任务结束后会自动归档）
for i in $(seq 1 60); do
  n=$(curl -s --max-time 10 http://127.0.0.1:9760/tasks 2>/dev/null | python3 -c "
import sys,json
try: print(json.load(sys.stdin).get('count',0))
except Exception: print(0)
" 2>/dev/null)
  if [ "${n:-0}" -gt 0 ]; then
    echo "已产生 $n 份档案"
    curl -s --max-time 10 http://127.0.0.1:9760/tasks 2>/dev/null | head -c 2000
    exit 0
  fi
  sleep 20
done
echo "等了 20 分钟还没有档案"
