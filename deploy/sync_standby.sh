#!/usr/bin/env bash
# 热备同步：把 wheel / env / check / HA 探针 / systemd 单元拉齐到备机，保证随时可切。
# 主 = mesh-huawei（华为云上海，10.144.144.9）；备 = mesh-tencent
# （腾讯云轻量 tencent-lh，10.144.144.1）。
# 2026-11-27：旧备机 mango2（10.144.144.88）EasyTier 被平台 DPI 封号，mesh 通道
# **永久消失**（冷备即 fiction）——换成 tencent-lh 热备（常驻空闲，切换=只改调用方 base）。
# 探针/单元以 repo 为唯一真源（不再 ssh ACTIVE | ssh STANDBY 主机互传，修 H4）。
# 用法：./deploy/sync_standby.sh          # 全量同步 + 备机自检
#       ./deploy/sync_standby.sh --check  # 只自检不传输（实测 GET /health + 浏览器）
set -euo pipefail

STANDBY="${SLIDEX_STANDBY_REMOTE:-mesh-tencent}"
STANDBY_MESH_IP="${SLIDEX_STANDBY_MESH_IP:-10.144.144.1}"
ACTIVE="${SLIDEX_ACTIVE_REMOTE:-mesh-huawei}"
REMOTE_DIR="${SLIDEX_DEPLOY_DIR:-/opt/slidex-captcha}"
VENV="$REMOTE_DIR/.venv"
CHECK_DIR="$REMOTE_DIR/check"
NACE_DIR="/opt/nace-egress"
STANDBY_VENV="$REMOTE_DIR/.venv"

cd "$(dirname "$0")/.."

VERSION=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')

# 备机可达性预检：ssh 超时只留一行含糊错误是旧行为的坑（H1 教训：死地址上
# 静默续租）。这里先显式探一次，不可达就**响亮失败**并给出排查方向。
standby_reachable() {
  if ! ssh -o ConnectTimeout=8 -o BatchMode=yes "$STANDBY" true 2>/dev/null; then
    echo "✗ 备机 $STANDBY 不可达（mesh 通道断了？）——切换即失守，先修通道再谈 HA" >&2
    echo "  排查：ssh -v $STANDBY / EasyTier 状态 / 备机是否在线" >&2
    return 1
  fi
}

# 备机自检：版本 + env + check 工具 + 探针（含 slidex_browser 预检、无笔误端口）
standby_ok() {
  ssh "$STANDBY" "set -e
    [ -x $STANDBY_VENV/bin/python ]
    ver=\$($STANDBY_VENV/bin/python -c 'import importlib.metadata as m; print(m.version(\"slidex\"))' 2>/dev/null)
    [ \"\$ver\" = \"$1\" ] || { echo \"    version mismatch: \$ver != $1\" >&2; exit 1; }
    [ -f /etc/slidex-captcha.env ] && [ -f $CHECK_DIR/deep_check.py ]
    [ -f $NACE_DIR/health_probe.sh ] || { echo '    probe missing' >&2; exit 1; }
    grep -q 'slidex_browser' $NACE_DIR/health_probe.sh || { echo 'probe v2.1 or older: browser preflight missing' >&2; exit 1; }
    if grep -q '10.144.144.9:9999' $NACE_DIR/health_probe.sh; then echo 'stale probe with typo port 9999' >&2; exit 1; fi
    echo \"    standby ok: slidex \$ver + env + check + probe v2.2\"
    [ -f /etc/systemd/system/ha-probe.timer ] && echo '    standby ok: ha-probe.timer present' || { echo '    ha-probe.timer missing' >&2; exit 1; }"
}

# 浏览器预检：备机浏览器缺失 = 切换即死（/health 照绿）。
# 2026-11-15 HA 盘点实锤：sync --check 四项全绿但备机 chromium 缺失。
# 判定与 deploy.sh [4.5/6]、ha-probe v2.2 同款（glob chromium_headless_shell-*）。
browser_ok() {
  ssh "$STANDBY" "$STANDBY_VENV/bin/python - <<'PYEOF'
import glob, os, sys
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    full = p.chromium.executable_path
cache = os.path.dirname(os.path.dirname(os.path.dirname(full)))
shell = [os.path.join(d, 'chrome-headless-shell')
         for d in sorted(glob.glob(os.path.join(cache, 'chromium_headless_shell-*', 'chrome-headless-shell-*')))
         if os.path.isdir(d)]
if not any(os.path.exists(s) for s in shell):
    print(f'    BROWSER MISSING on standby: no chromium_headless_shell-*/ under {cache}', file=sys.stderr)
    sys.exit(1)
print(f'    standby ok: browser {shell[0]}')
PYEOF"
}

# 服务实测：GET /health 真返回 ok:true（旧 --check 只验文件存在，服务死了照绿）。
health_ok() {
  if ssh "$STANDBY" "curl -sf --noproxy '*' --max-time 8 http://$STANDBY_MESH_IP:8077/health" 2>/dev/null | grep -q '"ok":true'; then
    echo "    standby ok: GET http://$STANDBY_MESH_IP:8077/health → ok"
  else
    echo "✗ 备机服务未响应 http://$STANDBY_MESH_IP:8077/health（systemctl is-active slidex-captcha?）" >&2
    return 1
  fi
}

if [ "${1:-}" = "--check" ]; then
  standby_reachable || exit 1
  standby_ok "$VERSION" || { echo "standby NOT in sync (want $VERSION)" >&2; exit 1; }
  browser_ok || { echo "standby browser missing — 切换即死，先按 deploy/README.md 装回" >&2; exit 1; }
  health_ok || exit 1
  echo "✔ standby check PASS ($STANDBY = slidex $VERSION)"
  exit 0
fi

standby_reachable || exit 1
# 备机可能 root 直登（tencent-lh，无 sudo）或有 sudo（旧 pxed 系）：自适应
SUDO=$(ssh "$STANDBY" 'command -v sudo >/dev/null 2>&1 && echo sudo || true')
STANDBY_SUDO="$SUDO"

echo "==> [1/5] wheel $VERSION 同步（默认按当前源码可复现重建 → 备机安装；uv venv 走 uv pip）"
# 旧实现直接复用 dist/ 里已有的同名 wheel：工作区改了代码但没 bump 版本时，
# 备机装的是**上一次构建的字节**（版本号相同、代码不同）——切换即跑旧逻辑。
# 默认每次重建；SOURCE_DATE_EPOCH 与 deploy.sh 同款，整条链可复现。
# 只有显式 SLIDEX_REUSE_WHEEL=1 才复用（离线/无 build venv 的应急路径）。
export SOURCE_DATE_EPOCH="${SLIDEX_BUILD_EPOCH:-$(git log -1 --format=%ct 2>/dev/null || date +%s)}"
WHEEL="dist/slidex-$VERSION-py3-none-any.whl"
if [ "${SLIDEX_REUSE_WHEEL:-0}" = "1" ] && [ -f "$WHEEL" ]; then
  echo "    reuse existing $WHEEL (SLIDEX_REUSE_WHEEL=1)"
else
  [ -x /tmp/slidex-build/bin/python ] || { echo "missing build venv /tmp/slidex-build (or set SLIDEX_REUSE_WHEEL=1)" >&2; exit 1; }
  rm -rf dist
  /tmp/slidex-build/bin/python -m build --wheel --outdir dist >/dev/null
  [ -f "$WHEEL" ] || { echo "wheel not found after build: $WHEEL" >&2; exit 1; }
fi
LOCAL_SHA=$(shasum -a 256 slidex/solver.py | cut -d' ' -f1)
echo "    wheel sha256=$(shasum -a 256 "$WHEEL" | cut -d' ' -f1)  solver.py sha=${LOCAL_SHA:0:16}…"
scp -q "$WHEEL" "$STANDBY:/tmp/"
ssh "$STANDBY" "set -e
  if $STANDBY_VENV/bin/python -m pip --version >/dev/null 2>&1; then
    $STANDBY_VENV/bin/python -m pip install --force-reinstall --no-deps -q /tmp/$(basename "$WHEEL")
  elif command -v uv >/dev/null 2>&1; then
    uv pip install --python $STANDBY_VENV/bin/python --force-reinstall --no-deps -q /tmp/$(basename "$WHEEL")
  else
    echo 'neither pip nor uv available in venv/host' >&2; exit 1
  fi
  rm -f /tmp/$(basename "$WHEEL")"
# 版本号相同不等于代码相同（未提交改动不 bump 版本）。以 solver.py 字节为准，
# 与 deploy.sh [4/6] 同门禁：备机装了旧 wheel 就当场失败，而不是切换后才发现。
REMOTE_SHA=$(ssh "$STANDBY" "sha256sum $STANDBY_VENV/lib/python3.*/site-packages/slidex/solver.py | cut -d' ' -f1")
if [ "$LOCAL_SHA" != "$REMOTE_SHA" ]; then
  echo "    SHA MISMATCH (slidex/solver.py on standby): $LOCAL_SHA vs $REMOTE_SHA" >&2; exit 1
fi
echo "    standby solver.py sha ok"

echo "==> [2/5] env 同步（经本机内存管道，不落本地盘）"
ssh "$ACTIVE" 'cat /etc/slidex-captcha.env' | ssh "$STANDBY" "$STANDBY_SUDO tee /etc/slidex-captcha.env >/dev/null && $STANDBY_SUDO chmod 600 /etc/slidex-captcha.env"

echo "==> [3/5] 单元 + check + HA 探针（全部以 repo 为唯一真源）"
# 3a. systemd 单元：按备机 mesh IP 渲染模板后幂等安装（先备份）
RENDERED=$(mktemp -t slidex-captcha.service.XXXXXX)
sed "s|@SLIDEX_BIND_HOST@|$STANDBY_MESH_IP|g" deploy/slidex-captcha.service > "$RENDERED"
grep -q '@SLIDEX_BIND_HOST@' "$RENDERED" && { echo "render failed (STANDBY_MESH_IP='$STANDBY_MESH_IP')" >&2; rm -f "$RENDERED"; exit 1; }
scp -q "$RENDERED" "$STANDBY:/tmp/slidex-captcha.service.new"; rm -f "$RENDERED"
# 3b. check 工具 + 探针脚本 + 探针单元
scp -q deploy/check/deep_check.py deploy/cycle_check.py deploy/ha/health_probe.sh \
       deploy/ha/ha-probe.service deploy/ha/ha-probe.timer "$STANDBY:/tmp/"
ssh "$STANDBY" "set -e
  cur=/etc/systemd/system/slidex-captcha.service; new=/tmp/slidex-captcha.service.new
  if [ -f \"\$cur\" ] && cmp -s \"\$cur\" \"\$new\"; then echo '    slidex-captcha.service unchanged'; else
    if [ -f \"\$cur\" ]; then $STANDBY_SUDO cp -a \"\$cur\" \"\$cur.bak-\$(date +%Y%m%d_%H%M%S)\"; fi
    $STANDBY_SUDO install -m 644 \"\$new\" \"\$cur\"; echo '    slidex-captcha.service installed (backup kept)'
  fi
  rm -f \"\$new\"
  $STANDBY_SUDO mkdir -p $CHECK_DIR
  $STANDBY_SUDO mv /tmp/deep_check.py /tmp/cycle_check.py $CHECK_DIR/
  $STANDBY_SUDO install -d -m 755 $NACE_DIR
  if [ -f $NACE_DIR/health_probe.sh ] && cmp -s $NACE_DIR/health_probe.sh /tmp/health_probe.sh; then
    echo '    probe unchanged'; rm -f /tmp/health_probe.sh
  else
    if [ -f $NACE_DIR/health_probe.sh ]; then $STANDBY_SUDO cp -a $NACE_DIR/health_probe.sh $NACE_DIR/health_probe.sh.bak-\$(date +%Y%m%d_%H%M%S); fi
    $STANDBY_SUDO install -m 700 /tmp/health_probe.sh $NACE_DIR/health_probe.sh; rm -f /tmp/health_probe.sh
    echo '    probe installed (backup kept)'
  fi
  for u in ha-probe.service ha-probe.timer; do
    cur=/etc/systemd/system/\$u; new=/tmp/\$u
    if [ -f \"\$cur\" ] && cmp -s \"\$cur\" \"\$new\"; then echo \"    \$u unchanged\"; else
      if [ -f \"\$cur\" ]; then $STANDBY_SUDO cp -a \"\$cur\" \"\$cur.bak-\$(date +%Y%m%d_%H%M%S)\"; fi
      $STANDBY_SUDO install -m 644 \"\$new\" \"\$cur\"; echo \"    \$u installed (backup kept)\"
    fi
    rm -f \"\$new\"
  done
  $STANDBY_SUDO systemctl daemon-reload
  $STANDBY_SUDO systemctl enable --now ha-probe.timer >/dev/null 2>&1 || true
  $STANDBY_SUDO systemctl restart ha-probe.timer"

echo "==> [4/5] 备机服务重启（env/版本变更后必须重载；key 是 import 时读的）"
ssh "$STANDBY" "$STANDBY_SUDO systemctl restart slidex-captcha >/dev/null && sleep 3 && systemctl is-active slidex-captcha"

echo "==> [5/5] 备机自检"
standby_ok "$VERSION"
browser_ok
health_ok

echo "✔ standby in sync ($STANDBY = slidex $VERSION, http://$STANDBY_MESH_IP:8077 已响应)"
echo "  切换：调用方 CAPTCHA_RUN_BASE 改指 http://$STANDBY_MESH_IP:8077（备机已常驻，无需手动启服务）"
