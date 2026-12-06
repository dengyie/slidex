#!/usr/bin/env bash
# resume-archives.sh — EIP 解冻后一键续传两份 ip-pool 归档（2026-12-02）。
#
# 背景：2026-12-02 华为云 EIP 因账户欠费被锁（status=FREEZED, lock_status=ARREAR），
# 整机公网失联（实例本身健康）。第二份归档传到 12/22 片时被打断，第三份未启动。
# 华为云没有解冻 API，只能账户侧充值；解冻后用本脚本续传。
#
# 幂等：upload-chunked.py --resume 会跳过远端已存在且大小一致的 part，
#       重复执行安全。
#
# 用法（在 huawei-vps 上）：
#   nohup setsid /opt/resume-archives.sh > /tmp/resume.log 2>&1 &
set -u

PY=/opt/slidex-captcha/.venv/bin/python
UPLOADER=/opt/upload-chunked.py
DEST=/archive/ip-pool

# 待传两份（按顺序；第二份必须先完，第三份才能接力）
JOBS=(
  "/opt/ip-pool-archived-db-20261201.tar.gz"
  "/opt/ip-pool-dbarch-20261201.tar"
)

log() { echo "[$(date -Is)] $*"; }

for SRC in "${JOBS[@]}"; do
  if [ ! -f "$SRC" ]; then
    log "SKIP 本地不存在: $SRC"
    continue
  fi
  log "=== 开始上传 $SRC ==="
  "$PY" "$UPLOADER" "$SRC" "$DEST" --part-mb 32 --jobs 4 --resume
  rc=$?
  log "=== 结束 $SRC rc=$rc ==="
  if [ "$rc" -ne 0 ]; then
    log "FAILED: $SRC —— 保留本地分片，下次重跑会 --resume 续传"
  fi
done

log "=== 全部归档处理完毕 ==="
log "远端清单（$DEST）:"
# token 经环境传给子进程（同 uid/root 可读），不再 `-H "Authorization: $TOKEN"`
# 落进 curl argv（同机任意用户 ps 可见）。
TOKEN=$(cat /root/.slidex/mango-drive-token.txt 2>/dev/null)
MANGO_BASE=http://10.144.144.3:5244 MANGO_TOKEN="$TOKEN" MANGO_DEST="$DEST" \
  "$PY" - <<'PYEOF'
import json
import os
import urllib.request

base = os.environ["MANGO_BASE"]
token = os.environ.get("MANGO_TOKEN", "")
dest = os.environ["MANGO_DEST"]
if not token:
    print("  (no token file - skip listing)")
    raise SystemExit(0)
req = urllib.request.Request(
    base + "/api/fs/list",
    data=json.dumps({"path": dest, "password": ""}).encode(),
    headers={"Content-Type": "application/json", "Authorization": token},
    method="POST",
)
try:
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = (json.load(resp) or {}).get("data") or {}
except Exception as exc:
    print("  列出远端失败: %s" % exc)
    raise SystemExit(0)
if isinstance(data, dict):
    data = data.get("content") or []
names = sorted(i.get("name", "") for i in data if isinstance(i, dict))
print("  parts:", len([n for n in names if ".part" in n]))
print("  manifests:", [n for n in names if "manifest" in n])
PYEOF
