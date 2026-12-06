#!/usr/bin/env bash
# post-unfreeze-check.sh — EIP 解冻后的一键复核（2026-12-02）。
#
# 在**本机 Mac** 执行（不是站点上），因为它要查华为云 EIP 状态 + 探测站点可达性：
#   bash deploy/post-unfreeze-check.sh
#
# 做三件事：
#   1. 查 EIP status / lock_status（解冻的权威判据）
#   2. 探测站点可达性（公网 SSH + mesh SSH）
#   3. 两项都通 → 触发站点上的 resume-archives.sh 续传剩余归档
set -u

export PATH="$HOME/.local/bin:$PATH"
EIP_ID=333c74fc-5a97-4792-aa0a-e63413f85554
STATION=huawei-vps

log() { echo "[$(date '+%H:%M:%S')] $*"; }

# ---- 1. EIP 状态 ----
eip_json=$(hcloud EIP ShowPublicip --publicip_id="$EIP_ID" --cli-output=json 2>/dev/null)
status=$(echo "$eip_json" | grep -oE '"status": "[A-Z]+"' | head -1 | awk -F'"' '{print $4}')
lock=$(echo "$eip_json" | grep -oE '"lock_status": "[^"]*"' | head -1 | awk -F'"' '{print $4}')
log "EIP status=$status lock=${lock:-none}"

if [ "$status" != "ACTIVE" ] && [ "$status" != "NORMAL" ]; then
  log "EIP 仍未解冻（$status / ${lock:-none}）—— 请先在华为云控制台充值"
  log "  欠费账户会连带锁 EIP；解冻后本脚本会自动恢复后续传"
  exit 2
fi
log "✅ EIP 已解冻"

# ---- 2. 站点可达性 ----
pub_ok=0
mesh_ok=0
if ssh -o ConnectTimeout=10 -o BatchMode=yes "$STATION" 'echo REACHABLE' 2>/dev/null | grep -q REACHABLE; then
  pub_ok=1
fi
if ssh -o ConnectTimeout=10 -o BatchMode=yes mesh-huawei 'echo REACHABLE' 2>/dev/null | grep -q REACHABLE; then
  mesh_ok=1
fi
log "公网 SSH: $([ $pub_ok -eq 1 ] && echo OK || echo FAIL)  mesh SSH: $([ $mesh_ok -eq 1 ] && echo OK || echo FAIL)"

if [ "$pub_ok" -ne 1 ] && [ "$mesh_ok" -ne 1 ]; then
  log "站点两条通道都不通 —— 等待解冻生效（华为云解冻有延迟，可能 5-30 分钟）"
  exit 3
fi

# ---- 3. 续传剩余归档 ----
log "触发站点续传剩余两份归档…"
# 旧写法 `pkill -f upload-chunked.py` 的模式出现在本 ssh 命令自身的 cmdline 里
# （sshd 起的 shell 参数），会把自己的 shell 匹配掉 → 续传从未被真正触发，
# 且错误被 2>/dev/null 吞掉、误报 RESUME_ARMED。用方括号技巧让模式文本不再
# 自匹配（正则 [u]pload 不匹配字面量 "[u]pload"）；并保留 pkill 的真实退出码
# 供上层判定（pkill 无匹配返回 1，正常）。
ssh -o ConnectTimeout=15 "$STATION" \
  'rc=0; pkill -f "[u]pload-chunked[.]py" || rc=$?; [ $rc -le 1 ] || exit $rc; sleep 1; nohup setsid /opt/resume-archives.sh > /tmp/resume.log 2>&1 & echo RESUME_ARMED' \
  || { log "SSH 触发失败"; exit 4; }
log "✅ 已触发 resume-archives.sh（站点上 /tmp/resume.log）"
log "预计：第二份补 10 片 + 第三份 19 片 ≈ 2 小时（~190 KB/s 链路上限）"
log "监控：ssh $STATION 'tail -f /tmp/resume.log'"
exit 0
