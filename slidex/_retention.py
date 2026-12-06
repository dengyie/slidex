"""产物保留策略（0.16.8）：热窗口 + 冷数据归档到 mango-drive。

**问题**：slidex 长期跑在 40G 磁盘的 mesh 主机上（2026-12-01 实测
``/`` 91% 已用），三类产物只增不减：

- ``~/.slidex/debug_screenshots/``  —— 失败现场 PNG（2026-11-21→11-30
  攒了 93 张 17MB），**从无清理策略**，只增不减。
- ``~/.slidex/telemetry/events.jsonl`` —— append-only 全量事件流
  （11186 行 4.0MB），**从不轮转**。
- ``~/.slidex/telemetry/<run_id>.json`` —— per-run 摘要，51 份。

**策略（用户 2026-12-01 定）**：按天归档 + 7 天热窗口。

    本地热窗口（默认 7 天）  ──►  冷数据：先传 mango-drive，**传成功才删本地**
    传失败                    ──►  本地原样保留（绝不丢证据）

**核心纪律——只删已确认在远端的**：

1. 上传失败 → 本地文件**一个都不能删**（这是 F015 排查的原始证据，
   丢了就再也复现不了）。
2. 上传成功但本地删除失败 → 下轮重试（幂等：远端同名覆盖即可）。
3. 整轮任何异常 → 该批次跳过，不影响其他批次；退出码非 0 让 timer
   能看出失败。

**不做的事**：

- 不删「正在写入」的文件（events.jsonl 末尾活跃行、per-run 摘要的
  本轮文件）——只处理已闭合的历史批次。
- 不动 ``image_memory.db`` / ``training.db`` / ``trajectories/``：
  那是**活数据**（记忆库、手势池），不是归档物，删了会丢能力。
- 不动 ``training/<attempt>/``：训练样本有自己的上传+淘汰链路
  （`_training.py`），本模块不重复管——但会兜住「上传失败堆积」
  的孤儿样本（`_cleanup_training_orphans`），避免它无限涨。

配置（env，与项目 ``SLIDEX_*`` 惯例一致）：

- ``SLIDEX_RETENTION_ENABLED``       —— 总开关，默认 1
- ``SLIDEX_RETENTION_HOT_DAYS``      —— 热窗口天数，默认 7
- ``SLIDEX_RETENTION_SCREENSHOT_DIR`` —— 截图目录（默认 ~/.slidex/debug_screenshots）
- ``SLIDEX_RETENTION_TELEMETRY_DIR`` —— 遥测目录（默认 ~/.slidex/telemetry）
- ``SLIDEX_RETENTION_TRAINING_DIR``  —— 训练目录（默认 ~/.slidex/training）
- ``SLIDEX_RETENTION_REMOTE_PREFIX`` —— 远端归档根（默认 /archive）
- ``SLIDEX_RETENTION_UPLOAD``        —— 是否上传（默认 1；0=只删不传，
  危险：会丢证据，仅供明确知道后果时用）
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from slidex._env import env_bool, env_int
from slidex._filelock import file_lock
from slidex._mangodrive import MangoDriveClient

logger = logging.getLogger(__name__)

RETENTION_ENABLED = env_bool("SLIDEX_RETENTION_ENABLED", True)
HOT_DAYS = env_int("SLIDEX_RETENTION_HOT_DAYS", 7, minimum=1)
UPLOAD_ENABLED = env_bool("SLIDEX_RETENTION_UPLOAD", True)
REMOTE_PREFIX = os.environ.get("SLIDEX_RETENTION_REMOTE_PREFIX", "/archive").rstrip("/")


def _home_dir(subdir: str, env_key: str) -> Path:
    raw = os.environ.get(env_key)
    if raw:
        return Path(os.path.expanduser(raw))
    return Path(os.path.expanduser("~")) / ".slidex" / subdir


def screenshot_dir() -> Path:
    return _home_dir("debug_screenshots", "SLIDEX_RETENTION_SCREENSHOT_DIR")


def telemetry_dir() -> Path:
    return _home_dir("telemetry", "SLIDEX_RETENTION_TELEMETRY_DIR")


def training_dir() -> Path:
    return _home_dir("training", "SLIDEX_RETENTION_TRAINING_DIR")


@dataclass
class RetentionReport:
    """一轮清理的账（脚本据此打印 + 退出码）。"""

    archived: List[str] = field(default_factory=list)   # 已上传+已删的本地路径
    kept_local: List[str] = field(default_factory=list) # 传失败保留的本地路径
    skipped: List[str] = field(default_factory=list)    # 跳过（活跃/窗口内）
    bytes_freed: int = 0
    errors: List[str] = field(default_factory=list)

    def merge(self, other: "RetentionReport") -> None:
        self.archived.extend(other.archived)
        self.kept_local.extend(other.kept_local)
        self.skipped.extend(other.skipped)
        self.bytes_freed += other.bytes_freed
        self.errors.extend(other.errors)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "archived": len(self.archived),
            "kept_local": len(self.kept_local),
            "skipped": len(self.skipped),
            "bytes_freed": self.bytes_freed,
            "errors": len(self.errors),
        }


def _day_key(ts: float) -> str:
    """按本地时区把时间戳归到 YYYYMMDD。"""
    return datetime.fromtimestamp(ts).strftime("%Y%m%d")


def _cutoff_ts(hot_days: int, now: Optional[float] = None) -> float:
    """热窗口截止时间戳：早于它的算冷数据。"""
    now = now if now is not None else time.time()
    return now - hot_days * 86400.0


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


class RetentionManager:
    """产物保留管理器。一次 ``run()`` 处理一轮。"""

    def __init__(
        self,
        *,
        client: Optional[MangoDriveClient] = None,
        hot_days: Optional[int] = None,
        upload: Optional[bool] = None,
        dry_run: bool = False,
        now: Optional[float] = None,
        lock_timeout_s: float = 30.0,
    ) -> None:
        self.client = client
        self.hot_days = hot_days if hot_days is not None else HOT_DAYS
        self.upload = upload if upload is not None else UPLOAD_ENABLED
        self.dry_run = dry_run
        self.now = now if now is not None else time.time()
        self.lock_timeout_s = lock_timeout_s

    # ── 内部工具 ──────────────────────────────────────────────

    def _remote(self, *parts: str) -> str:
        return "/".join([REMOTE_PREFIX] + [p for p in parts if p])

    def _upload_and_delete(
        self, local: Path, remote_path: str, report: RetentionReport
    ) -> None:
        """PUT 并通过远端 readback 确认 size 一致后才删本地。

        核心纪律：**只有确认远端存在且大小一致才 unlink**；任何无法确认
        （业务码失败、HTTP 失败、readback 大小不符、无客户端）一律保留本地
        并告警。绝不能仅凭 HTTP 200 就删证据。
        """
        try:
            original = local.stat()
        except OSError:
            report.kept_local.append(str(local))
            return
        size = original.st_size
        if self.dry_run:
            report.archived.append(str(local))
            report.bytes_freed += size
            return
        if not self.upload:
            report.errors.append(
                f"upload disabled, local kept: {local}"
            )
            report.kept_local.append(str(local))
            return
        if self.client is None:
            report.kept_local.append(str(local))
            report.errors.append(f"no upload client for {local}")
            return
        ok = self.client.put_file_verified(remote_path, local)
        if not ok:
            # 传失败或无法确认远端 → 绝不删
            report.kept_local.append(str(local))
            report.errors.append(
                f"upload not verified, local kept: {local} -> {remote_path}"
            )
            return
        try:
            current = local.stat()
            if self._file_version(current) != self._file_version(original):
                report.kept_local.append(str(local))
                report.errors.append(f"local changed during upload, kept: {local}")
                return
            local.unlink()
        except OSError as exc:
            report.kept_local.append(str(local))
            report.errors.append(f"delete failed {local}: {exc}")
            return
        report.archived.append(str(local))
        report.bytes_freed += size

    @staticmethod
    def _file_version(info: os.stat_result) -> tuple[int, int, int, int, int]:
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    # ── 1. 失败现场截图 ──────────────────────────────────────

    def cleanup_screenshots(self) -> RetentionReport:
        """按「文件名内嵌时间戳」归档超窗截图。

        文件名形如 ``<user>_<reason>_YYYYMMDD_HHMMSS[_ffffff].png``——
        时间戳在**扩展名前的最后一段**，用文件名解析而不是 mtime：
        mtime 会被 scp/rsync 改写，而文件名里的采集时刻不会。
        """
        report = RetentionReport()
        base = screenshot_dir()
        if not base.is_dir():
            return report
        cutoff = _cutoff_ts(self.hot_days, self.now)
        for path in sorted(base.iterdir()):
            if not path.is_file():
                continue
            stamp = self._parse_stamp(path)
            if stamp is None:
                # 解析不出时间戳 → 按 mtime 兜底
                stamp = path.stat().st_mtime
            if stamp >= cutoff:
                report.skipped.append(str(path))
                continue
            day = _day_key(stamp)
            self._upload_and_delete(
                path, self._remote("screenshots", day, path.name), report
            )
        return report

    @staticmethod
    def _parse_stamp(path: Path) -> Optional[float]:
        """从文件名解析采集时刻。

        线上文件名有两种形态（``stealth.py`` 的时间戳格式改过）：
        - ``..._YYYYMMDD_HHMMSS.png``            （无微秒）
        - ``..._YYYYMMDD_HHMMSS_ffffff.png``     （带微秒，当前格式）

        做法：把文件名按 ``_`` 切开，从**右往左**找相邻的
        「8 位日期 + 6 位时间」；再往右若还有一段 6 位数字则当微秒。
        用文件名而不是 mtime——mtime 会被 scp/rsync 改写。
        """
        parts = path.stem.split("_")
        for i in range(len(parts) - 1):
            date_part, time_part = parts[i], parts[i + 1]
            if len(date_part) != 8 or not date_part.isdigit():
                continue
            if len(time_part) != 6 or not time_part.isdigit():
                continue
            micro = ""
            if i + 2 < len(parts):
                nxt = parts[i + 2]
                if len(nxt) == 6 and nxt.isdigit():
                    micro = nxt
            try:
                dt = datetime.strptime(
                    f"{date_part}{time_part}", "%Y%m%d%H%M%S"
                )
            except ValueError:
                continue
            if micro:
                try:
                    dt = dt.replace(microsecond=int(micro))
                except ValueError:
                    pass
            return dt.timestamp()
        return None


    # ── 2. 遥测 events.jsonl ─────────────────────────────────

    def cleanup_events(self) -> RetentionReport:
        """按天切分 events.jsonl：整日归档 + 上传，活跃尾部原地保留。

        ``events.jsonl`` 是 append-only 全量流（4MB / 11186 行）。策略分三段，
        **持锁期间绝不做网络 IO**（0.16.8 修复：之前把逐日上传放在
        ``events.jsonl.lock`` 内，慢网络会超过写入方 30s 的等锁超时，写入方
        拿不到锁会跳过写入 → 丢行）：

        1. **持锁（毫秒级）**：读全文 → 按行内 timestamp 归日 → 算出待上传
           批次快照，立即释放锁。
        2. **不持锁**：逐日上传（网络慢也不再阻塞写入方）；只有 verified
           上传（远端存在且 size 一致）的日子才进入「可删」集合。
        3. **再持锁（毫秒级）**：重读**当前**文件，只删除「已确认上传」的
           具体行（用计数器精确匹配，不按日期一刀切），再原子替换/删除。
         - 上传窗口内新写入的行不在快照计数器里 → 绝不误删。
         - 第二次拿不到锁 → 保守保留全部（宁可不删，下轮幂等重传）。
        """
        report = RetentionReport()
        base = telemetry_dir()
        path = base / "events.jsonl"
        if not path.is_file():
            return report

        # Phase 1：持锁读取 + 计算（无网络 IO）
        with file_lock(path, timeout_s=self.lock_timeout_s) as acquired:
            if not acquired:
                report.errors.append(
                    "events lock timeout during snapshot; local kept"
                )
                report.skipped.append(str(path))
                return report
            buckets = self._snapshot_events(path, report)
        if buckets is None or not buckets:
            return report

        # Phase 2：释放锁后上传（慢网络不阻塞写入方）
        uploaded: dict[str, list[bytes]] = {}
        for day in sorted(buckets):
            if self.dry_run:
                body = b"".join(buckets[day])
                report.archived.append(f"{path}#{day}")
                report.bytes_freed += len(body)
                continue
            body = b"".join(buckets[day])
            if not self.upload:
                report.kept_local.append(f"{path}#{day}")
                report.errors.append("upload disabled, events kept")
                continue
            if self.client is None:
                report.kept_local.append(f"{path}#{day}")
                report.errors.append("no upload client for events")
                continue
            ok = self.client.put_bytes_verified(
                self._remote(
                    "telemetry", "events",
                    f"{day}-{hashlib.sha256(body).hexdigest()}.jsonl",
                ), body
            )
            if not ok:
                report.kept_local.append(f"{path}#{day}")
                report.errors.append(
                    f"events upload not verified, kept local: {path}#{day}"
                )
                continue
            uploaded[day] = buckets[day]

        if self.dry_run:
            report.skipped.append(
                f"{path} (kept {sum(len(v) for v in buckets.values())} cold lines in dry run)"
            )
            return report
        if not uploaded:
            report.skipped.append(f"{path} (nothing safely uploaded)")
            return report

        # Phase 3：重新持锁，重读当前文件，只删已确认上传的行
        with file_lock(path, timeout_s=self.lock_timeout_s) as acquired:
            if not acquired:
                # 保守：本地全保留（远端已有副本，下轮幂等重传）
                for day in uploaded:
                    report.kept_local.append(f"{path}#{day}")
                report.errors.append(
                    "events lock timeout before prune; uploaded days kept locally"
                )
                return report
            self._prune_events(path, uploaded, report)
        return report

    def _snapshot_events(
        self, path: Path, report: RetentionReport
    ) -> dict[str, list[bytes]] | None:
        """持锁读取：返回「冷数据日 → 行」快照；无冷数据返回空 dict。"""
        cutoff = _cutoff_ts(self.hot_days, self.now)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            report.errors.append(f"read events.jsonl failed: {exc}")
            return None
        buckets: dict[str, list[bytes]] = {}
        for line in raw.splitlines(keepends=True):
            if not line.endswith(b"\n") or not line.strip():
                continue
            ts = self._line_ts(line)
            if ts is None or ts >= cutoff:
                # 解析不出/在窗口内 → 一律保留
                continue
            buckets.setdefault(_day_key(ts), []).append(line)
        if not buckets:
            report.skipped.append(str(path))
            return {}
        return buckets

    def _prune_events(
        self,
        path: Path,
        uploaded: dict[str, list[bytes]],
        report: RetentionReport,
    ) -> None:
        """Re-read under the lock and remove only verified snapshot occurrences."""
        try:
            current = path.read_bytes()
        except OSError as exc:
            report.errors.append(f"re-read events.jsonl failed: {exc}")
            report.kept_local.extend(f"{path}#{day}" for day in uploaded)
            return
        remaining = Counter()
        day_for_line = {}
        for day, lines in uploaded.items():
            remaining.update(lines)
            day_for_line.update((line, day) for line in lines)
        keep = []
        removed_bytes = Counter()
        for line in current.splitlines(keepends=True):
            if remaining[line] > 0:
                remaining[line] -= 1
                removed_bytes[day_for_line[line]] += len(line)
            else:
                keep.append(line)
        if not removed_bytes:
            report.kept_local.extend(f"{path}#{day}" for day in uploaded)
            report.errors.append("events changed before prune; uploaded days kept locally")
            return
        tmp = path.with_suffix(".jsonl.tmp")
        try:
            if keep:
                tmp.write_bytes(b"".join(keep))
                os.replace(tmp, path)
            else:
                path.unlink()
        except OSError as exc:
            report.errors.append(f"rewrite events.jsonl failed: {exc}")
            report.kept_local.extend(f"{path}#{day}" for day in uploaded)
            try:
                tmp.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                logger.debug("retention: cannot remove temporary file: %s", cleanup_exc)
            return
        for day, size in removed_bytes.items():
            report.archived.append(f"{path}#{day}")
            report.bytes_freed += size
        report.skipped.append(f"{path} (kept {len(keep)} lines)")

    @staticmethod
    def _line_ts(line: str | bytes) -> float | None:
        """从事件行解析时间戳（timestamp 优先，其次 started_at/ts）。"""
        try:
            obj = json.loads(line)
        except Exception:
            return None
        if not isinstance(obj, dict):
            return None
        for key in ("timestamp", "ts", "started_at"):
            val = obj.get(key)
            if isinstance(val, (int, float)) and val > 1_000_000_000:
                return float(val)
        return None

    # ── 3. per-run 遥测摘要 ──────────────────────────────────

    def cleanup_run_summaries(self) -> RetentionReport:
        """per-run ``<run_id>.json``：按 mtime 超窗则归档删除。"""
        report = RetentionReport()
        base = telemetry_dir()
        if not base.is_dir():
            return report
        cutoff = _cutoff_ts(self.hot_days, self.now)
        for path in sorted(base.glob("*.json")):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime >= cutoff:
                report.skipped.append(str(path))
                continue
            day = _day_key(mtime)
            self._upload_and_delete(
                path, self._remote("telemetry", "runs", day, path.name), report
            )
        return report

    # ── 4. 训练样本孤儿兜底 ──────────────────────────────────

    def cleanup_training_orphans(self) -> RetentionReport:
        """兜住训练样本的上传失败堆积（不碰已传成功的）。

        ``_training.py`` 的正常链路是「上传成功即删本地」；若 mango-drive
        不可达，样本会留在本地无限堆积。本方法只处理**孤儿样本**
        （目录里有 meta.json 且 age 超窗）：

        - **枚举目录内全部普通文件**逐一 verified 上传（不再只盯固定的
          4 个文件名——样本格式新增文件时也不能漏）；
        - 任一文件无法确认上传 → **整个目录保留**（已确认的也不删）；
        - 全部确认后**只删已确认远端的单个文件**，最后 ``rmdir`` 空目录；
          禁止 ``shutil.rmtree``（目录内出现任何意外内容都宁可留下）。
        """
        report = RetentionReport()
        base = training_dir()
        if not base.is_dir():
            return report
        cutoff = _cutoff_ts(self.hot_days, self.now)
        for d in sorted(base.iterdir()):
            if not d.is_dir():
                continue
            meta = d / "meta.json"
            if not meta.is_file():
                continue
            try:
                mtime = d.stat().st_mtime
            except OSError:
                continue
            if mtime >= cutoff:
                report.skipped.append(str(d))
                continue
            # Include nested evidence, but never follow symlinks or special files.
            try:
                entries = sorted(d.rglob("*"))
                inventory = {fp: fp.lstat() for fp in entries}
            except OSError as exc:
                report.kept_local.append(str(d))
                report.errors.append(f"training scan failed, dir kept: {d}: {exc}")
                continue
            if any(
                not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                for info in inventory.values()
            ):
                report.kept_local.append(str(d))
                report.errors.append(f"unsupported training entry, dir kept: {d}")
                continue
            files = [fp for fp, info in inventory.items() if stat.S_ISREG(info.st_mode)]
            if any(inventory[fp].st_mtime >= cutoff for fp in files):
                report.skipped.append(str(d))
                continue
            if not files:
                continue
            size = sum(_file_size(fp) for fp in files)
            if self.dry_run:
                report.archived.append(str(d))
                report.bytes_freed += size
                continue
            if not self.upload or self.client is None:
                report.kept_local.append(str(d))
                report.errors.append(
                    f"training upload disabled/no client, dir kept: {d}"
                )
                continue
            # 先全量 verified 上传；任一失败 → 整个目录保留（已确认的也不删）
            confirmed: list[Path] = []
            all_ok = True
            for fp in files:
                remote = self._remote("training", d.name, fp.relative_to(d).as_posix())
                parent_ready = (
                    fp.parent == d
                    or self.client.ensure_dir(remote.rsplit("/", 1)[0])
                )
                if parent_ready and self.client.put_file_verified(remote, fp):
                    confirmed.append(fp)
                else:
                    report.kept_local.append(str(fp))
                    report.errors.append(
                        f"training upload not verified, file kept: {fp}"
                    )
                    all_ok = False
            if not all_ok:
                continue
            # A writer may have changed files while network IO was in progress.
            if sorted(d.rglob("*")) != entries or any(
                self._file_version(fp.lstat()) != self._file_version(info)
                for fp, info in inventory.items()
            ):
                report.kept_local.append(str(d))
                report.errors.append(f"training changed during upload, dir kept: {d}")
                continue
            # 全部确认 → 只删已确认的单个文件，最后 rmdir 空目录
            deleted_size = 0
            unlink_failed = False
            for fp in confirmed:
                fsize = _file_size(fp)
                try:
                    fp.unlink()
                    deleted_size += fsize
                except OSError as exc:
                    report.kept_local.append(str(fp))
                    report.errors.append(f"delete failed {fp}: {exc}")
                    unlink_failed = True
            if unlink_failed:
                # 目录没删干净 → 留下（下轮重试删除，远端已幂等）
                report.kept_local.append(str(d))
                continue
            try:
                for directory in sorted(
                    (fp for fp, info in inventory.items() if stat.S_ISDIR(info.st_mode)),
                    key=lambda fp: len(fp.parts), reverse=True,
                ):
                    directory.rmdir()
                d.rmdir()
            except OSError as exc:
                report.kept_local.append(str(d))
                report.errors.append(f"rmdir failed {d}: {exc}")
                continue
            report.archived.append(str(d))
            report.bytes_freed += deleted_size
        return report

    # ── 总入口 ──────────────────────────────────────────────

    def run(self) -> RetentionReport:
        """跑一轮全部清理。任何一批异常都被吞进 report.errors，不中断其他批次。"""
        total = RetentionReport()
        if not RETENTION_ENABLED:
            logger.info("retention: disabled by SLIDEX_RETENTION_ENABLED")
            return total
        for name, fn in (
            ("screenshots", self.cleanup_screenshots),
            ("events", self.cleanup_events),
            ("runs", self.cleanup_run_summaries),
            ("training", self.cleanup_training_orphans),
        ):
            try:
                rep = fn()
            except Exception as exc:  # 单批失败不影响其他批
                logger.warning(f"retention: {name} cleanup failed: {exc}")
                total.errors.append(f"{name}: {exc}")
                continue
            total.merge(rep)
            logger.info(
                f"retention: {name} archived={len(rep.archived)} "
                f"kept={len(rep.kept_local)} skipped={len(rep.skipped)}"
            )
        return total


def run_retention(*, dry_run: bool = False, client: Optional[MangoDriveClient] = None) -> RetentionReport:
    """脚本入口。"""
    mgr = RetentionManager(dry_run=dry_run, client=client)
    return mgr.run()


__all__ = [
    "RetentionManager",
    "RetentionReport",
    "run_retention",
    "screenshot_dir",
    "telemetry_dir",
    "training_dir",
]
