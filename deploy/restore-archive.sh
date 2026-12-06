#!/usr/bin/env bash
# restore-archive.sh — 从 mango-drive（OpenList）恢复分片归档。
#
# 配套 deploy/upload-chunked.py：上传时把大文件切 32MB part 并发传，
# 全部 part 校验通过后写 <名>.manifest.json（含整体 sha256 + part 列表）。
# 本脚本按 manifest 依次下载 part → 校验整体 sha256 → 输出还原文件。
#
# 用法：
#   ./restore-archive.sh <远端目录> <归档名> [输出路径]
#   ./restore-archive.sh /archive/decidex love-archive-20261201.tar.gz /opt/out.tar.gz
#
# 例：
#   ./restore-archive.sh /archive/decidex love-archive-20261201.tar.gz
#     → 下载到 ./love-archive-20261201.tar.gz 并校验 sha256
#
# 0.16.17 硬化（review 部署域）：
#   - 密码/JSON 不再用 shell 拼字符串（密码含 " 或 \ 会破坏 JSON，且密码经
#     `$(cat ...)` 落进 curl argv 对同机所有用户可见）。登录改在 Python 内读文件；
#     API 调用一律 urllib + 请求头，token 只经子进程环境传递。
#   - 原先 manifest 的 raw_url 取回有两条互斥分支（curl -o 失败才走 fs/get），
#     实际网络错误被当成"文件为空"；现在每一步失败都显式报错退出。
set -u
BASE="${MANGO_DRIVE_URL:-http://10.144.144.3:5244}"
PASS_FILE="${MANGO_DRIVE_PASS_FILE:-/root/.slidex/mango-drive-app.pass}"
TOKEN_FILE="${MANGO_DRIVE_TOKEN_FILE:-/root/.slidex/mango-drive-token.txt}"
PY="${PYTHON_BIN:-/opt/slidex-captcha/.venv/bin/python}"

REMOTE_DIR="${1:?用法: restore-archive.sh <远端目录> <归档名> [输出路径]}"
NAME="${2:?用法: restore-archive.sh <远端目录> <归档名> [输出路径]}"
OUT="${3:-$NAME}"

if [ ! -f "$PASS_FILE" ] && [ ! -f "$TOKEN_FILE" ]; then
    echo "找不到凭据：$PASS_FILE 或 $TOKEN_FILE" >&2
    exit 1
fi

TOKEN=$(cat "$TOKEN_FILE" 2>/dev/null)
if [ -z "$TOKEN" ]; then
    # 密码只在该 python 进程内读取，不进 argv、不进环境。
    TOKEN=$("$PY" - "$BASE" "$PASS_FILE" <<'PYEOF'
import json
import sys
import urllib.request

base, pass_file = sys.argv[1], sys.argv[2]
with open(pass_file, encoding="utf-8") as fh:
    body = json.dumps({"username": "app-slidex", "password": fh.read().strip()})
req = urllib.request.Request(
    base.rstrip("/") + "/api/auth/login",
    data=body.encode("utf-8"),
    headers={"Content-Type": "application/json"},
    method="POST",
)
with urllib.request.urlopen(req, timeout=60) as resp:
    data = (json.load(resp) or {}).get("data") or {}
print(data.get("token", ""))
PYEOF
)
    [ -n "$TOKEN" ] || { echo "获取 token 失败" >&2; exit 1; }
    install -m 600 /dev/null "$TOKEN_FILE" && printf '%s' "$TOKEN" > "$TOKEN_FILE"
fi

WORKDIR=$(mktemp -d)
trap 'rm -rf "$WORKDIR"' EXIT

# 所有远端调用集中在一次 Python 里：token 经环境传递（argv 对同机其他用户可见，
# 环境仅同 uid/root 可读），避免每个 curl 都把 token 放进命令行。
export MANGO_BASE="$BASE" MANGO_TOKEN="$TOKEN" \
       MANGO_REMOTE_DIR="$REMOTE_DIR" MANGO_NAME="$NAME" \
       MANGO_OUT="$OUT" MANGO_WORKDIR="$WORKDIR"
"$PY" - <<'PYEOF'
import hashlib
import json
import os
import sys
import urllib.request

BASE = os.environ["MANGO_BASE"].rstrip("/")
TOKEN = os.environ["MANGO_TOKEN"]
REMOTE_DIR = os.environ["MANGO_REMOTE_DIR"].rstrip("/")
NAME = os.environ["MANGO_NAME"]
OUT = os.environ["MANGO_OUT"]
WORKDIR = os.environ["MANGO_WORKDIR"]


_partial = None


def die(msg):
    print(msg, file=sys.stderr)
    # 中途失败时清掉半成品，别把 OUT.partial 留在盘上（调用方可能误当结果）。
    if _partial and os.path.exists(_partial):
        try:
            os.unlink(_partial)
        except OSError:
            pass
    sys.exit(1)


def api(path, payload):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": TOKEN},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.load(resp)
    except Exception as exc:  # 网络/鉴权/JSON 全在这里变成可读错误
        die("API 调用失败 %s: %s" % (path, exc))


def fetch(url, dest):
    try:
        with urllib.request.urlopen(url, timeout=300) as resp, open(dest, "wb") as fh:
            for blk in iter(lambda: resp.read(4 * 1024 * 1024), b""):
                fh.write(blk)
    except Exception as exc:
        die("下载失败 %s: %s" % (url, exc))


def raw_url_of(path):
    data = (api("/api/fs/get", {"path": path, "password": ""}) or {}).get("data") or {}
    return data.get("raw_url") or ""


manifest_name = NAME + ".manifest.json"
print("下载 manifest: %s/%s" % (REMOTE_DIR, manifest_name))
manifest_path = os.path.join(WORKDIR, "manifest.json")

listing = (api("/api/fs/list", {"path": REMOTE_DIR, "password": ""}) or {}).get("data")
if isinstance(listing, dict):
    listing = listing.get("content") or []
entry = next(
    (it for it in (listing or []) if isinstance(it, dict) and it.get("name") == manifest_name),
    None,
)
if entry is None:
    die("manifest 不存在: %s" % manifest_name)
if entry.get("raw_url"):
    fetch(entry["raw_url"], manifest_path)
else:
    url = raw_url_of(REMOTE_DIR + "/" + manifest_name)
    if not url:
        die("manifest 存在但 API 未返回 raw_url")
    fetch(url, manifest_path)

try:
    manifest = json.load(open(manifest_path, encoding="utf-8"))
except Exception as exc:
    die("manifest 解析失败: %s" % exc)

parts = manifest.get("parts") or []
if not parts:
    die("manifest 没有 part 列表")
print("按 manifest 下载并拼接 %d 个 part…" % len(parts))

digest = hashlib.sha256()
total = len(parts)
# 先写临时文件，校验通过再原子替换 OUT：原实现直接写最终路径，sha 不匹配时
# 也会留下一个半成品/错内容文件，调用方很容易误用（"sha256 不匹配"只打在 stderr）。
partial = OUT + ".partial"
_partial = partial
try:
    sink = open(partial, "wb")
except Exception as exc:
    die("无法写输出文件 %s: %s" % (partial, exc))
try:
    for i, part in enumerate(parts, 1):
        name = part["name"]
        url = raw_url_of(REMOTE_DIR + "/" + name)
        if not url:
            die("part %d/%d %s 取 raw_url 失败" % (i, total, name))
        local = os.path.join(WORKDIR, name)
        fetch(url, local)
        with open(local, "rb") as fh:
            for blk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                sink.write(blk)
                digest.update(blk)
        os.unlink(local)
        print("  part %d/%d %s ok" % (i, total, name))
finally:
    sink.close()

want = (manifest.get("sha256") or "").lower()
got = digest.hexdigest()
if not want:
    # 清单缺 sha256 = 无法证明完整性。旧实现 `if want and want != got` 会直接
    # 放行并打印"校验通过"——恢复出的字节可能是坏的。缺摘要一律失败。
    die("manifest 缺少 sha256，拒绝认成功（无法证明完整性）")
if want != got:
    die("sha256 不匹配: 期望 %s 实得 %s" % (want, got))
os.replace(partial, OUT)
print("完成: %s (%d bytes) sha256=%s 校验通过" % (OUT, os.path.getsize(OUT), got))
PYEOF
rc=$?
if [ $rc -eq 0 ]; then
    echo "恢复成功: $OUT"
else
    echo "恢复失败 (rc=$rc)" >&2
fi
exit $rc
