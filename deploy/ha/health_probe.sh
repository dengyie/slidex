#!/usr/bin/env bash
# 双服务健康探针：异常时 systemctl restart，连续失败由 systemd StartLimit 兜底。
# slidex: 本机 /health 轻探（ok 字段），连 3 败 restart。
# slidex browser: headless shell 存在性检查（2026-11-15 增补）——/health 绿但
#   浏览器缺失时求解全挂而探针失明（线上实锤 deep_check 9/23 事故）。
#   缺失连 3 轮 restart 一次（browser 不会自愈，restart 只能救"缓存被挂载
#   延迟"类瞬时态），连 6 轮升级为 logger 告警提醒人工装回。
# nace: 8 口轮换探活。单口失败 = 该口自身/链路问题，只记数不重启（mihomo 无辜）；
#       连续 2 轮全数口失败（16 连败）才判定 mihomo 本身异常 → restart。
#       （跨境出口单口链路抖动常见，全口同死才是代理进程问题）
# 0.16.17 硬化（review 部署域）：
#   - slidex 探针的 SELF_IP **不再回退**到写死的主站 .9（主备同装探针，硬回退会
#     让备机探主机、mesh 断时探死地址）→ 取不到就 logger 告警并跳过；
#   - 浏览器预检加 `timeout 60`（playwright 卡住不再挂死整个 oneshot 探针）；
#   - nace 探测 curl 加 -f + IPv4 正则（502/错误页不再被当成"出口健康"）。
set -u
STATE=/run/ha-probe
mkdir -p "$STATE"

fail_inc() { # $1=name $2=max_consecutive
  local n=0
  [ -f "$STATE/$1" ] && n=$(cat "$STATE/$1")
  n=$((n+1)); echo "$n" > "$STATE/$1"
  [ "$n" -ge "$2" ]
}
fail_reset() { echo 0 > "$STATE/$1"; }

# ---- slidex ----
# mesh IP = easytier 网段 10.144.144.0/24 内本机地址（多网卡机器 hostname -I 会取到 172.31 内网）。
# 绝不回退到写死的主站 IP：本探针同装主/备两机，硬编码 10.144.144.9 会让备机去探
# 主机、或主机 mesh 断了去探一个已消失的地址——「本机服务挂了」被探成绿灯，甚至
# 对别的机器执行 restart。取不到就**响亮跳过**并留痕，等 mesh 恢复（SLIDEX_SELF_IP
# 可显式覆盖，供 unit 注入或手工排障）。
SELF_IP="${SLIDEX_SELF_IP:-}"
if [ -z "$SELF_IP" ]; then
  SELF_IP=$(ip -4 -o addr show to 10.144.144.0/24 2>/dev/null | awk '{split($4,a,"/"); print a[1]; exit}')
fi
if [ -z "$SELF_IP" ]; then
  logger -t ha-probe "ALERT: no 10.144.144.0/24 address and SLIDEX_SELF_IP unset - skipping slidex probe"
  fail_reset slidex
elif curl -fsS --noproxy '*' --max-time 8 "http://${SELF_IP}:8077/health" 2>/dev/null | grep -q '"ok":true'; then
  fail_reset slidex
else
  if fail_inc slidex 3; then
    systemctl restart slidex-captcha
    logger -t ha-probe "slidex unhealthy x3, restarted"
    fail_reset slidex
  fi
fi

# ---- slidex browser preflight（v2.2 增补）----
# 让 playwright 自己解析期望路径，再验证 headless shell 二进制存在。
# solver 走 launch(headless=True) 用 headless shell；/health 探不到它。
# 浏览器预检必须带超时：playwright 卡在驱动启动/lock 上会挂住整个 oneshot 探针，
# 下一轮 timer 又被 systemd 拒（同 unit 未结束）→ 探针链路静默停摆。`timeout`
# 缺失（极简镜像）时不加前缀，退化为旧行为而不是把命令整个跑挂。
VENV=/opt/slidex-captcha/.venv
RUN_TIMEOUT=""
command -v timeout >/dev/null 2>&1 && RUN_TIMEOUT="timeout 60"
if ! $RUN_TIMEOUT $VENV/bin/python - <<'PYEOF' >/dev/null 2>&1
import glob, os, sys
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    full = p.chromium.executable_path
cache = os.path.dirname(os.path.dirname(os.path.dirname(full)))
shell_dirs = sorted(glob.glob(os.path.join(cache, "chromium_headless_shell-*", "chrome-headless-shell-*")))
ok = any(os.path.exists(os.path.join(d, "chrome-headless-shell")) for d in shell_dirs if os.path.isdir(d))
sys.exit(0 if ok else 1)
PYEOF
then
  if fail_inc slidex_browser 3; then
    systemctl restart slidex-captcha
    logger -t ha-probe "slidex browser missing x3, restarted (cache may remount)"
    fail_reset slidex_browser
    if fail_inc slidex_browser_alert 2; then
      logger -t ha-probe "ALERT: browser still missing after restart - install chromium_headless_shell manually"
      fail_reset slidex_browser_alert
    fi
  fi
else
  fail_reset slidex_browser
  fail_reset slidex_browser_alert
fi

# ---- nace-egress：8 口轮换探活，单口抖动不重启，全口连败才重启 ----
if ! systemctl is-active --quiet nace-egress; then
  fail_reset nace
  fail_reset nace_alive
else
  PORTS=(18011 18012 18013 18014 18015 18016 18017 18018)
  idx=$(cat "$STATE/nace_idx" 2>/dev/null || echo 0)
  idx=$(( (idx+1) % ${#PORTS[@]} )); echo "$idx" > "$STATE/nace_idx"
  p=${PORTS[$idx]}
  # curl 必须 -f：不加 -f 时 502/连接拒绝也返回 0，错误页正文被当成"出口 IP"
  # → 死口被判健康。再加 IPv4 正则，拒绝任何非 IP 响应体。
  if ip=$(curl -fsS --max-time 12 -x "http://127.0.0.1:$p" http://ipinfo.io/ip 2>/dev/null) \
       && [[ "$ip" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; then
    fail_reset nace
  else
    # 单口失败：换一个口当轮复测。复测成功 = mihomo 无辜（单口死只影响该出口）；
    # 复测也失败 = mihomo 或整机出口异常，连 2 轮双口失败才 restart。
    other=$(( (idx + 1) % ${#PORTS[@]} ))
    q=${PORTS[$other]}
    if ip2=$(curl -fsS --max-time 12 -x "http://127.0.0.1:$q" http://ipinfo.io/ip 2>/dev/null) \
         && [[ "$ip2" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; then
      logger -t ha-probe "nace port $p dead but $q ok ($ip2) - single exit down, no restart"
      fail_reset nace
    else
      if fail_inc nace 2; then
        # 直连 sanity check：目标站直连也不通 = 外部故障，不动 mihomo
        if curl -fsS --max-time 6 http://ipinfo.io/ip >/dev/null 2>&1; then
          systemctl restart nace-egress
          logger -t ha-probe "nace $p and $q both dead x2 rounds (direct net ok), restarted mihomo"
        else
          logger -t ha-probe "nace probes dead but direct egress also down - external outage, skip restart"
        fi
        fail_reset nace
      fi
    fi
  fi
fi

# ---- 磁盘水位（>85% 记警）----
df_pct=$(df --output=pcent / | tail -1 | tr -dc "0-9")
if [ "$df_pct" -ge 85 ]; then
  logger -t ha-probe "disk usage ${df_pct}% >= 85%, investigate"
fi
