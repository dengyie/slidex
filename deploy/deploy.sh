#!/usr/bin/env bash
# 一键发布：本地构建 wheel → 上传 gz-cvm → 安装 → 重启 → sha 校验 → deep_check。
# 用法：./deploy/deploy.sh [version]     # 无参 = 用当前工作区（含未提交改动）
set -euo pipefail

REMOTE="${SLIDEX_DEPLOY_REMOTE:-mesh-huawei}"      # ssh 主机别名
REMOTE_DIR="${SLIDEX_DEPLOY_DIR:-/opt/slidex-captcha}"
VENV="${SLIDEX_DEPLOY_VENV:-$REMOTE_DIR/.venv}"
CHECK_DIR="${SLIDEX_DEPLOY_CHECK:-$REMOTE_DIR/check}"
BUILD_VENV="${SLIDEX_BUILD_VENV:-/tmp/slidex-build}"
# 各机器服务绑定的 mesh IP（health 检查与 deep_check 的 SLIDEX_BASE 都用它）
# huawei-sh = 华为云上海 10.144.144.9（gz-cvm 2026-11-10 到期后的接替机）
case "$REMOTE" in
  gz-cvm)    MESH_IP="${SLIDEX_MESH_IP:-10.144.144.8}" ;;
  mesh-huawei|huawei-sh) MESH_IP="${SLIDEX_MESH_IP:-10.144.144.9}" ;;
  *)         MESH_IP="${SLIDEX_MESH_IP:-}" ;;   # 未登记机器需显式给 SLIDEX_MESH_IP
esac
if [ -z "$MESH_IP" ]; then
  echo "unknown REMOTE '$REMOTE': set SLIDEX_MESH_IP=<service bind ip>" >&2
  exit 1
fi
# 部分机器（如 mesh-huawei）直接 root 登录、没有 sudo；有 sudo 才用
SUDO=$(ssh "$REMOTE" 'command -v sudo >/dev/null 2>&1 && echo sudo || true')

cd "$(dirname "$0")/.."
VERSION="${1:-$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')}"
WHEEL="dist/slidex-$VERSION-py3-none-any.whl"

# 可复现构建：wheel 是 zip，条目时间戳默认取源文件 mtime —— 同一份源码两次
# 构建 sha256 不同（2026-12-06 实测 7e10ce3f vs 29ad68b4）。而求解机发版脚本
# 用 slidex-wheel.sha256 清单逐字校 sha，清单与 wheel 就永远对不上。
# 固定 SOURCE_DATE_EPOCH（seed 缺省 = 当前 HEAD 提交时间，工作区版本用
# SLIDEX_BUILD_EPOCH 覆盖）后两次构建逐字节一致（实测 7dc4de20 两次相同）。
export SOURCE_DATE_EPOCH="${SLIDEX_BUILD_EPOCH:-$(git log -1 --format=%ct 2>/dev/null || date +%s)}"

echo "==> [1/6] build wheel (version $VERSION, SOURCE_DATE_EPOCH=$SOURCE_DATE_EPOCH)"
if [ -n "${1:-}" ] && ! git diff-index --quiet HEAD -- 2>/dev/null; then
  echo "    WARNING: 工作区有未提交改动，指定版本发布时请先提交/tag" >&2
fi
[ -x "$BUILD_VENV/bin/python" ] || { echo "missing build venv: $BUILD_VENV" >&2; exit 1; }
rm -rf dist build/slidex
"$BUILD_VENV/bin/python" -m build --wheel --outdir dist >/dev/null
[ -f "$WHEEL" ] || { echo "wheel not found: $WHEEL" >&2; exit 1; }

echo "==> [2/6] upload"
scp -q "$WHEEL" "$REMOTE:/tmp/"

# 单元模板入仓（H5）：旧 deploy/slidex-captcha.service 写死退役机 gz-cvm 的
# 10.144.144.8，且 deploy.sh 从不安装它 → 线上单元与仓库常年漂移，新机照
# 仓库装也起不来。现在 repo 是唯一真源：模板 @SLIDEX_BIND_HOST@ 按本机 mesh
# IP 渲染后幂等安装（内容相同跳过，变了先备份再换），daemon-reload 后再重启。
echo "==> [2.5/6] render + install slidex-captcha.service (idempotent, backup)"
RENDERED=$(mktemp -t slidex-captcha.service.XXXXXX)
sed "s|@SLIDEX_BIND_HOST@|$MESH_IP|g" deploy/slidex-captcha.service > "$RENDERED"
if grep -q '@SLIDEX_BIND_HOST@' "$RENDERED"; then
  echo "    render failed: @SLIDEX_BIND_HOST@ still present (MESH_IP='$MESH_IP')" >&2
  rm -f "$RENDERED"; exit 1
fi
scp -q "$RENDERED" "$REMOTE:/tmp/slidex-captcha.service.new"
rm -f "$RENDERED"
ssh "$REMOTE" "set -e
  cur=/etc/systemd/system/slidex-captcha.service
  new=/tmp/slidex-captcha.service.new
  if [ -f \"\$cur\" ] && cmp -s \"\$cur\" \"\$new\"; then
    echo '    unit unchanged'
  else
    if [ -f \"\$cur\" ]; then
      $SUDO cp -a \"\$cur\" \"\$cur.bak-\$(date +%Y%m%d_%H%M%S)\"
    fi
    $SUDO install -m 644 \"\$new\" \"\$cur\"
    echo '    unit installed (backup kept)'
  fi
  rm -f \"\$new\"
  $SUDO systemctl daemon-reload"

echo "==> [3/6] install + restart"
ssh "$REMOTE" "set -e
  # 安装器自适应：pip venv（gz-cvm 时代）用 pip；uv venv（mesh-huawei，无 pip 模块）回退 uv
  if $VENV/bin/python -m pip --version >/dev/null 2>&1; then
    $SUDO $VENV/bin/python -m pip install --force-reinstall --no-deps -q /tmp/$(basename "$WHEEL")
  elif command -v uv >/dev/null 2>&1; then
    $SUDO uv pip install --python $VENV/bin/python --force-reinstall --no-deps -q /tmp/$(basename "$WHEEL")
  else
    echo 'neither pip nor uv available in venv/host' >&2; exit 1
  fi
  $SUDO systemctl restart slidex-captcha
  sleep 3
  systemctl is-active slidex-captcha >/dev/null || { journalctl -u slidex-captcha -n 30 --no-pager; exit 1; }
  $VENV/bin/python -c 'import importlib.metadata as m; print(\"    version:\", m.version(\"slidex\"))'"

echo "==> [4/6] sha verify (local vs remote solver.py)"
# 0.16.14：此前这里校验的是 slidex/px/solver.py（PerimeterX press-token
# 产品），不是真正被服务加载的 slidex/solver.py —— 主体求解器漂移永远
# 校验不到（与 zcode-hub 的 captcha_node/ 发版盲区同一类问题）。改为
# 同时校验两者，主体 solver.py 为必需项。
LOCAL_SHA=$(shasum -a 256 slidex/solver.py | cut -d' ' -f1)
REMOTE_SHA=$(ssh "$REMOTE" "sha256sum $VENV/lib/python3.*/site-packages/slidex/solver.py | cut -d' ' -f1")
if [ "$LOCAL_SHA" != "$REMOTE_SHA" ]; then
  echo "    SHA MISMATCH (slidex/solver.py): $LOCAL_SHA vs $REMOTE_SHA" >&2; exit 1
fi
echo "    sha ok: ${LOCAL_SHA:0:16}…"
LOCAL_PX_SHA=$(shasum -a 256 slidex/px/solver.py | cut -d' ' -f1)
REMOTE_PX_SHA=$(ssh "$REMOTE" "sha256sum $VENV/lib/python3.*/site-packages/slidex/px/solver.py | cut -d' ' -f1")
if [ "$LOCAL_PX_SHA" != "$REMOTE_PX_SHA" ]; then
  echo "    SHA MISMATCH (slidex/px/solver.py): $LOCAL_PX_SHA vs $REMOTE_PX_SHA" >&2; exit 1
fi
echo "    sha ok (px): ${LOCAL_PX_SHA:0:16}…"

# wheel 重装（--no-deps）不会带回浏览器缓存；换机/清缓存后 /health 照绿但
# 求解全挂（2026-11-14 线上验收实锤：deep_check 9/23，14 项 browser_launch_failed）。
# 双二进制校验：solver 走 launch(headless=True) 用 headless shell（必须存在）；
# 完整 chromium（executable_path 指向的）缺失时仅告警——有头模式才用。
# 注意 executable_path 永远指完整 chromium，直接拿它判会漏报 headless 缺失。
echo "==> [4.5/6] playwright browser preflight"
ssh -T "$REMOTE" "$VENV/bin/python - <<'PYEOF' 2>&1
import glob, os, sys
try:
    from playwright.sync_api import sync_playwright
except ImportError as e:
    print(f'    playwright import failed: {e}', file=sys.stderr)
    sys.exit(1)
with sync_playwright() as p:
    full = p.chromium.executable_path
cache = os.path.dirname(os.path.dirname(os.path.dirname(full)))  # …/ms-playwright
# rev 不能从 executable_path 倒数第二级取——完整 chromium 缺失时该路径是期望值
# （…/chrome-linux64/chrome），那一级是平台名不是 rev。headless shell 目录名
# 自带 rev（chromium_headless_shell-<rev>），直接 glob。
shell_dirs = sorted(glob.glob(os.path.join(cache, 'chromium_headless_shell-*', 'chrome-headless-shell-*')))
shell = [os.path.join(d, 'chrome-headless-shell') for d in shell_dirs if os.path.isdir(d)]
shell_exists = bool(shell) and any(os.path.exists(s) for s in shell)
if not shell_exists:
    print(f'    HEADLESS SHELL MISSING: no chromium_headless_shell-*/ under {cache}', file=sys.stderr)
    print('    fix: playwright CDN is blocked from this host — download locally'
          ' (resumable curl loop through proxy), scp, unzip into'
          f' {cache}/chromium_headless_shell-<rev>/ keeping inner dir layout,'
          ' touch INSTALLATION_COMPLETE + chmod +x chrome-headless-shell', file=sys.stderr)
    sys.exit(1)
print(f'    headless shell ok: {shell[0]}')
if not os.path.exists(full):
    print(f'    WARNING: full chromium missing ({full}) — headless=False / 有头模式不可用', file=sys.stderr)
PYEOF
"

echo "==> [5/6] health"
# 硬门禁：curl -f 拒非 2xx，且响应必须含 "ok":true。旧实现只打印（失败照发），
# 服务没起来也继续走 [6/6]，最后靠 deep_check 才暴露——排障绕远。开 http_proxy
# 的环境会经代理直出而探不到 mesh IP，故显式 --noproxy '*'。
HEALTH=$(ssh "$REMOTE" "curl -fsS --noproxy '*' --max-time 8 http://$MESH_IP:8077/health" 2>&1) || {
  echo "    health request failed: $HEALTH" >&2; exit 1; }
echo "    $HEALTH" | head -c 200; echo
echo "$HEALTH" | grep -q '"ok":true' || {
  echo "    health not ok (missing \"ok\":true): $(echo "$HEALTH" | head -c 200)" >&2; exit 1; }

echo "==> [6/6] deep_check"
# check 脚本以本仓为唯一真源：每次部署先把 repo 版本同步到目标机，
# 防止 server 侧热修导致 repo 副本漂移（review P3-3）。
ssh "$REMOTE" "$SUDO mkdir -p $CHECK_DIR && $SUDO tee $CHECK_DIR/deep_check.py >/dev/null" < deploy/check/deep_check.py
ssh "$REMOTE" "$SUDO tee $CHECK_DIR/cycle_check.py >/dev/null" < deploy/cycle_check.py
# 退出码门禁（review P2-1）：remote 无 pipefail 时 ssh 退出码取 tail 的 0，
# deep_check 失败会被吞掉——必须 set -o pipefail 让验收失败令部署失败。
ssh "$REMOTE" "set -o pipefail; SLIDEX_BASE=http://$MESH_IP:8077 $SUDO $VENV/bin/python $CHECK_DIR/deep_check.py 2>&1 | tail -2"

# 数据库同步 timer 独立于 retention，避免清理任务与快照任务相互影响。
# 先传单元文件，再安装启用；任一步失败都让部署显式失败。
# 备机（热备）必须 SLIDEX_SKIP_DB_SYNC=1：两台机器同时往同一个 MangoDrive
# 前缀上传快照会互相覆盖（备机库基本是空的，覆盖 = 备份失真）。
if [ "${SLIDEX_SKIP_DB_SYNC:-0}" = "1" ]; then
  # 只 echo 是不够的：上一次以主站身份部署时装过并 enable 的 timer 会继续按点
  # 上传，两台机器往同一 MangoDrive 前缀写 → 互相覆盖（备机库基本是空的，
  # 覆盖 = 备份失真）。retention 也会往同一个 /archive 根写归档，同样要停。
  echo "==> database sync + retention timers: DISABLED (SLIDEX_SKIP_DB_SYNC=1，热备不上传不归档)"
  ssh "$REMOTE" "$SUDO systemctl disable --now slidex-database-sync.timer 2>/dev/null || true; $SUDO systemctl disable --now slidex-retention.timer 2>/dev/null || true"
else
  echo "==> install database sync timer"
  scp -q deploy/slidex-database-sync.service deploy/slidex-database-sync.timer "$REMOTE:/tmp/"
  ssh "$REMOTE" "$SUDO install -m 644 /tmp/slidex-database-sync.service /etc/systemd/system/slidex-database-sync.service && $SUDO install -m 644 /tmp/slidex-database-sync.timer /etc/systemd/system/slidex-database-sync.timer && rm -f /tmp/slidex-database-sync.service /tmp/slidex-database-sync.timer && $SUDO systemctl daemon-reload && $SUDO systemctl enable slidex-database-sync.timer && $SUDO systemctl restart slidex-database-sync.timer"

  # 产物保留 timer（0.16.8 上线）此前只手工装过，deploy.sh 从不安装 → 新机/
  # 重装后清理任务静默缺失，磁盘重新长满。与 db-sync 同款幂等安装。
  echo "==> install retention timer"
  scp -q deploy/slidex-retention.service deploy/slidex-retention.timer "$REMOTE:/tmp/"
  ssh "$REMOTE" "$SUDO install -m 644 /tmp/slidex-retention.service /etc/systemd/system/slidex-retention.service && $SUDO install -m 644 /tmp/slidex-retention.timer /etc/systemd/system/slidex-retention.timer && rm -f /tmp/slidex-retention.service /tmp/slidex-retention.timer && $SUDO systemctl daemon-reload && $SUDO systemctl enable slidex-retention.timer && $SUDO systemctl restart slidex-retention.timer"
fi

# 不在发布门禁中强制上传数据库：若线上尚无库或 MangoDrive 暂时不可达，
# 仍先保证应用版本可回滚；timer 会在下一次调度重试并由 journal 报错。

# HA 探针入仓（H4）：探针脚本与 ha-probe.{service,timer} 此前只活在 huawei
# 主机上（/opt/nace-egress/），全仓 0 命中——「主机即真源」导致改探针无人
# 知晓、备机永远缺。现在 repo 是唯一真源，deploy.sh 幂等安装（内容相同跳过，
# 变了先备份）。探针自身按 nace-egress 是否 active 自跳过，故同装到无 nace
# 的备机也安全。
echo "==> install HA probe (health_probe.sh + ha-probe.service/timer)"
scp -q deploy/ha/health_probe.sh deploy/ha/ha-probe.service deploy/ha/ha-probe.timer "$REMOTE:/tmp/"
ssh "$REMOTE" "set -e
  probe=/opt/nace-egress/health_probe.sh
  $SUDO install -d -m 755 /opt/nace-egress
  if [ -f \"\$probe\" ] && cmp -s \"\$probe\" /tmp/health_probe.sh; then
    echo '    probe unchanged'
    rm -f /tmp/health_probe.sh
  else
    if [ -f \"\$probe\" ]; then $SUDO cp -a \"\$probe\" \"\$probe.bak-\$(date +%Y%m%d_%H%M%S)\"; fi
    $SUDO install -m 700 /tmp/health_probe.sh \"\$probe\"
    rm -f /tmp/health_probe.sh
    echo '    probe installed (backup kept)'
  fi
  for u in ha-probe.service ha-probe.timer; do
    cur=/etc/systemd/system/\$u; new=/tmp/\$u
    if [ -f \"\$cur\" ] && cmp -s \"\$cur\" \"\$new\"; then
      echo \"    \$u unchanged\"
    else
      if [ -f \"\$cur\" ]; then $SUDO cp -a \"\$cur\" \"\$cur.bak-\$(date +%Y%m%d_%H%M%S)\"; fi
      $SUDO install -m 644 \"\$new\" \"\$cur\"
      echo \"    \$u installed (backup kept)\"
    fi
    rm -f \"\$new\"
  done
  $SUDO systemctl daemon-reload
  $SUDO systemctl enable --now ha-probe.timer >/dev/null 2>&1 || true
  $SUDO systemctl restart ha-probe.timer
  systemctl is-active ha-probe.timer"

if [ "${SLIDEX_SKIP_DB_SYNC:-0}" = "1" ]; then
  echo "✔ deployed $VERSION (HA probe installed; database-sync + retention timers disabled by SLIDEX_SKIP_DB_SYNC=1)"
else
  echo "✔ deployed $VERSION (database sync + retention timers + HA probe installed)"
fi
