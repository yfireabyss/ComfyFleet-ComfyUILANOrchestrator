#!/bin/bash
# 把分段下载的 SD1.5 合并成单文件，并校验总大小。
#
# 背景：hf-mirror 对单连接限速约 200KB/s，4GB 模型单线程要 6 小时。
# 分段并发能把总带宽用满，但必须按偏移量精确拼接，顺序错了文件就废了。
#
# 用法：在存放 part0..part15 的目录里执行。
set -u

TOTAL=${1:-4265146304}   # 期望的最终字节数
N=${2:-16}               # 分段数量
OUT=${3:-v1-5-pruned-emaonly.safetensors}

CHUNK=$(( (TOTAL + N - 1) / N ))
echo "分段数 $N，每段 $((CHUNK / 1024 / 1024))MB，目标大小 $TOTAL"

# 先确认每段都下满了，否则拼出来的文件中间会有空洞
for s in $(seq 0 $((N - 1))); do
  S=$((s * CHUNK)); E=$((S + CHUNK - 1))
  [ $E -ge $TOTAL ] && E=$((TOTAL - 1))
  WANT=$((E - S + 1))
  HAVE=$(stat -c%s "part$s" 2>/dev/null || echo 0)
  if [ "$HAVE" -lt "$WANT" ]; then
    echo "part$s 未完成：$HAVE / $WANT 字节，先补下载"
    exit 1
  fi
done
echo "所有分段已完整"

cat $(for i in $(seq 0 $((N - 1))); do echo "part$i"; done) > "$OUT"

SIZE=$(stat -c%s "$OUT" 2>/dev/null || echo 0)
echo "合并完成：$SIZE 字节"
if [ "$SIZE" = "$TOTAL" ]; then
  echo "OK 大小校验通过"
  rm -f part*
  exit 0
fi
echo "FAIL 大小不符（期望 $TOTAL），保留分段以便排查"
exit 1
