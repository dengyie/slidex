#!/usr/bin/env bash
# upload-chain.sh — 等当前 upload-chunked 退出后，串行上传下一份归档。
#
# ⚠️ 不能用裸 `pgrep -f "upload-chunked.py"`：pgrep -f 会自匹配调用它的 shell
#   （实测连本脚本的父 shell、ssh 包装的 bash -c 都会命中），
#   导致 while 永远等不到「结束」，第三个归档永不启动。
# 改为只认真正跑 python 解释器的进程：cmdline 第一段以 /python 结尾。
#
# 用法：nohup setsid /opt/upload-chain.sh > /tmp/up3.log 2>&1 &
set -u
PY=/opt/slidex-captcha/.venv/bin/python
SRC=/opt/ip-pool-dbarch-20261201.tar
DEST=/archive/ip-pool

running() {
  local pid cmd
  for pid in $(ls /proc | grep -E '^[0-9]+$'); do
    cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null) || continue
    case "$cmd" in
      */python*upload-chunked.py*) return 0 ;;
    esac
  done
  return 1
}

while running; do
  sleep 20
done
echo "[chain] 前一份上传结束 $(date -Is)"

"$PY" /opt/upload-chunked.py "$SRC" "$DEST" --part-mb 32 --jobs 4 --resume
echo "[chain] 第三份上传结束 rc=$? $(date -Is)"
