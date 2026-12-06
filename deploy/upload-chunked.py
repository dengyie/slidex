"""mango-drive 并发分片上传器（2026-12-01 深度清理配套）。

## 为什么分片

OpenList v4 的 ``/api/fs/put`` 单连接实测仅 ~71 KB/s（mesh RTT 250-400ms，
瓶颈在 OpenList → 阿里云盘侧，与本机无关）。实测并发聚合上限约 150-165 KB/s：

===========  ==========  ==============
并发数        聚合带宽     每连接
===========  ==========  ==============
1            ~71 KB/s     ~71 KB/s
4            ~142 KB/s    ~35 KB/s
8            ~163 KB/s    ~20 KB/s
===========  ==========  ==============

并发 4 之后收益趋平，取 4。OpenList 的 PUT 不支持 HTTP multipart，
故采用「切块成独立 part 文件 → 并发上传 → 恢复时按序拼接」。

## 正确性纪律

1. 每个 part 上传后**必须**回查远端 size 与本地一致（不信 http_code 单独成功）。
2. 全部 part 校验通过后才写 ``<目标名>.manifest.json``（含 sha256 + part 列表）。
3. 恢复脚本（``restore-archive.sh``）只在 manifest 齐全且 sha 匹配时才拼接。

用法::

    python3 upload-chunked.py <本地文件> <远端目录前缀> [--part-mb 32] [--jobs 4]

远端目录前缀形如 ``/archive/decidex``；最终落到 ``<前缀>/<名>.partNN`` 与
``<前缀>/<名>.manifest.json``。
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = "http://10.144.144.3:5244"
PASS_FILE = "/root/.slidex/mango-drive-app.pass"
TOKEN_FILE = "/root/.slidex/mango-drive-token.txt"
TOKEN_TTL_S = 3600 * 12


def log(msg: str) -> None:
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def _post(path: str, payload: dict, token: str = None, timeout: int = 60) -> dict:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = token
    req = urllib.request.Request(
        BASE + path, data=json.dumps(payload).encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def get_token() -> str:
    """取 token 并缓存到 0600 文件（12h 有效，避免每次登录多一次往返）。"""
    if os.path.exists(TOKEN_FILE):
        age = time.time() - os.path.getmtime(TOKEN_FILE)
        if age < TOKEN_TTL_S:
            with open(TOKEN_FILE) as fh:
                tok = fh.read().strip()
            if tok:
                return tok
    with open(PASS_FILE) as fh:
        pwd = fh.read().strip()
    res = _post("/api/auth/login", {"username": "app-slidex", "password": pwd})
    tok = (res.get("data") or {}).get("token", "")
    if not tok:
        raise SystemExit("无法获取 mango-drive token")
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(tok)
    return tok


def ensure_dir(token: str, path: str) -> None:
    _post("/api/fs/mkdir", {"path": path}, token)


def remote_size(token: str, remote_path: str):
    """查远端文件 size；不存在返回 None。"""
    d = remote_path.rsplit("/", 1)[0]
    name = remote_path.rsplit("/", 1)[1]
    res = _post("/api/fs/list", {"path": d, "password": ""}, token)
    data = res.get("data")
    if isinstance(data, dict):
        data = data.get("content") or []
    for item in data or []:
        if isinstance(item, dict) and item.get("name") == name:
            return item.get("size")
    return None


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _cfg_quote(value: str) -> str:
    """curl config 字符串字面量转义：反斜杠/双引号/换行。"""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def _put_file(token: str, remote_path: str, local_path: str, timeout: int) -> bool:
    """用 curl 配置从 stdin 传凭据与路径（不进 argv，避免 ps 泄漏）。

    ``ps -ef`` 对同一主机上所有用户可见；原先 ``-H "Authorization: <token>"``
    把登录 token 明文留在 argv 里，任何本地账号都能捞走。curl 支持 ``--config -``
    从 stdin 读取选项，凭据只在该进程的 stdin 管道中出现。
    """
    cfg = (
        'url = "%s"\n'
        'header = "Authorization: %s"\n'
        'header = "File-Path: %s"\n'
        'upload-file = "%s"\n'
        'output = "/dev/null"\n'
        'write-out = "%%{http_code}"\n'
        'silent\n'
    ) % (
        _cfg_quote(BASE + "/api/fs/put"),
        _cfg_quote(token),
        _cfg_quote(remote_path),
        _cfg_quote(local_path),
    )
    out = subprocess.run(["curl", "--config", "-"], input=cfg.encode("utf-8"),
                         capture_output=True, timeout=timeout)
    return out.stdout.decode(errors="replace").strip() == "200"


def put_bytes(token: str, remote_path: str, data: bytes) -> bool:
    """上传内存数据（用于 manifest）；经临时文件走同一条无 argv 泄漏路径。"""
    import tempfile
    with tempfile.NamedTemporaryFile(prefix="slidex-manifest-", delete=True) as fh:
        fh.write(data)
        fh.flush()
        return _put_file(token, remote_path, fh.name, 300)


def upload_part(token: str, remote_path: str, local_path: str, wait_s: int = 900) -> bool:
    """上传一个分片文件。

    OpenList 的 PUT 是**异步落盘**的：HTTP 200 只表示请求体收完并转交给
    阿里云盘驱动，远端文件要等驱动真正写完才出现在 list 里。所以不能
    上传完立刻查 size —— 那必然查不到（原实现因此误判 FAIL）。

    正确做法：轮询远端 size，直到出现且与本地一致。
    """
    local_size = os.path.getsize(local_path)
    try:
        ok = _put_file(token, remote_path, local_path, 14400)
    except subprocess.TimeoutExpired:
        return False
    if not ok:
        return False

    deadline = time.time() + wait_s
    while time.time() < deadline:
        rs = remote_size(token, remote_path)
        if rs == local_size:
            return True
        if rs is not None and rs > local_size:
            # 远端已出现且大于本地 → 校验不过，等它稳定
            time.sleep(5)
            continue
        time.sleep(4)
    return False


def split_file(src: str, part_dir: str, part_bytes: int):
    """切块到本地临时目录，返回 [(索引, 本地路径, 字节数), ...]。"""
    os.makedirs(part_dir, exist_ok=True)
    parts = []
    total = os.path.getsize(src)
    with open(src, "rb") as fh:
        idx = 0
        while True:
            chunk = fh.read(part_bytes)
            if not chunk:
                break
            p = os.path.join(part_dir, "part%03d" % idx)
            with open(p, "wb") as out:
                out.write(chunk)
            parts.append((idx, p, len(chunk)))
            idx += 1
    log("切块完成: %d 块 × %.0f MB (源 %.0f MB)"
        % (len(parts), part_bytes / 1024 / 1024, total / 1024 / 1024))
    return parts


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("local")
    ap.add_argument("remote_dir")
    ap.add_argument("--part-mb", type=int, default=32)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--keep-parts", action="store_true")
    ap.add_argument("--resume", action="store_true",
                    help="跳过远端已存在且大小一致的 part（重跑时不必重传）")
    args = ap.parse_args()

    if not os.path.isfile(args.local):
        print("本地文件不存在: %s" % args.local, file=sys.stderr)
        return 1

    token = get_token()
    ensure_dir(token, args.remote_dir)
    name = os.path.basename(args.local)

    part_dir = os.path.join("/opt", "_parts_%s" % name)
    parts = split_file(args.local, part_dir, args.part_mb * 1024 * 1024)

    total = sum(p[2] for p in parts)
    t0 = time.time()
    results = {}
    done_bytes = [0]
    lock = __import__("threading").Lock()

    def work(item):
        idx, path, size = item
        remote = "%s/%s.part%03d" % (args.remote_dir.rstrip("/"), name, idx)
        if args.resume:
            rs = remote_size(token, remote)
            if rs == size:
                with lock:
                    results[idx] = True
                    done_bytes[0] += size
                    done = done_bytes[0]
                log("part%03d SKIP (远端已是 %d bytes) %.1f%%"
                    % (idx, size, 100.0 * done / total))
                return True
        ok = upload_part(token, remote, path)
        with lock:
            results[idx] = ok
            if ok:
                done_bytes[0] += size
            done = done_bytes[0]
        log("part%03d %s %.1f%% (%.0f/%.0f MB)"
            % (idx, "OK" if ok else "FAIL",
               100.0 * done / total, done / 1024 / 1024, total / 1024 / 1024))
        return ok

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        list(pool.map(work, parts))

    failed = [i for i, ok in results.items() if not ok]
    if failed:
        log("FAILED parts: %s" % failed)
        return 1

    manifest = {
        "name": name,
        "size": total,
        "sha256": sha256_file(args.local),
        "part_size": args.part_mb * 1024 * 1024,
        "parts": [
            {"index": i, "name": "%s.part%03d" % (name, i), "size": parts[i][2]}
            for i in range(len(parts))
        ],
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    mpath = "%s/%s.manifest.json" % (args.remote_dir.rstrip("/"), name)
    ok = put_bytes(token, mpath, json.dumps(manifest, ensure_ascii=False, indent=2).encode())
    dt = time.time() - t0
    log("manifest %s -> %s (%.0f MB 用时 %.0fs, %.0f KB/s)"
        % ("OK" if ok else "FAIL", mpath, total / 1024 / 1024, dt, total / 1024 / dt))
    if not ok:
        return 1

    if not args.keep_parts:
        for _, p, _ in parts:
            try:
                os.unlink(p)
            except OSError:
                pass
        try:
            os.rmdir(part_dir)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
