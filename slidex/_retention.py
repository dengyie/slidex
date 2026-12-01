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

import json
import logging
import os
import shutil
import time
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
    ) -> None:
        self.client = client
        self.hot_days = hot_days if hot_days is not None else HOT_DAYS
        self.upload = upload if upload is not None else UPLOAD_ENABLED
        self.dry_run = dry_run
        self.now = now if now is not None else time.time()

    # ── 内部工具 ──────────────────────────────────────────────

    def _remote(self, *parts: str) -> str:
        return "/".join([REMOTE_PREFIX] + [p for p in parts if p])

    def _upload_and_delete(
        self, local: Path, remote_path: str, report: RetentionReport
    ) -> None:
        """上传 → 成功才删本地。上传失败则保留本地（核心纪律）。"""
        size = _file_size(local)
        if self.dry_run:
            report.archived.append(str(local))
            report.bytes_freed += size
            return
        if self.upload:
            if self.client is None:
                report.kept_local.append(str(local))
                report.errors.append(f"no upload client for {local}")
                return
            ok = self.client.put_file(remote_path, local)
            if not ok:
                # 传失败 → 绝不删
                report.kept_local.append(str(local))
                return
        else:
            report.errors.append(
                f"upload disabled, local kept: {local}"
            )
            report.kept_local.append(str(local))
            return
        try:
            local.unlink()
        except OSError as exc:
            report.kept_local.append(str(local))
            report.errors.append(f"delete failed {local}: {exc}")
            return
        report.archived.append(str(local))
        report.bytes_freed += size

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

        ``events.jsonl`` 是 append-only 全量流（4MB / 11186 行）。做法：
        读全文 → 按行内 timestamp 归日 → 完整的历史日单独成片上传删除
        → 窗口内（含今天）的行留在原文件里重写。

        **并发安全（0.16.8 关键修复）**：整个「读 → 上传 → 替换」在
        ``events.jsonl.lock`` 的排他锁内完成。``os.replace`` 换的是
        **inode**——不持锁时，求解进程若在替换前 open 了旧 inode、
        替换后才写入，那几行会写进已被 unlink 的旧 inode，**凭空消失**。
        写入方（``solver._write_telemetry_record``）用同一把锁，
        锁文件 inode 恒定 → 清理释放后写入方 open 到的是新 inode。
        """
        report = RetentionReport()
        base = telemetry_dir()
        path = base / "events.jsonl"
        if not path.is_file():
            return report
        with file_lock(path):
            return self._cleanup_events_locked(path, report)

    def _cleanup_events_locked(self, path: Path, report: RetentionReport) -> RetentionReport:
        cutoff = _cutoff_ts(self.hot_days, self.now)
        cutoff = _cutoff_ts(self.hot_days, self.now)
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            report.errors.append(f"read events.jsonl failed: {exc}")
            return report
        lines = raw.splitlines()
        if not lines:
            return report
        buckets: Dict[str, List[str]] = {}
        keep: List[str] = []
        for line in lines:
            if not line.strip():
                continue
            ts = self._line_ts(line)
            if ts is None or ts >= cutoff:
                # 解析不出/在窗口内 → 保留
                keep.append(line)
                continue
            buckets.setdefault(_day_key(ts), []).append(line)
        if not buckets:
            report.skipped.append(str(path))
            return report
        # 逐日上传；某日失败 → 该日全部留在本地（重写时并回 keep）
        for day in sorted(buckets):
            body = ("\n".join(buckets[day]) + "\n").encode("utf-8")
            if self.dry_run:
                report.archived.append(f"{path}#{day}")
                report.bytes_freed += len(body)
                continue
            if self.upload:
                if self.client is None:
                    report.kept_local.append(f"{path}#{day}")
                    report.errors.append("no upload client for events")
                    keep.extend(buckets[day])
                    continue
                ok = self.client.put_bytes(
                    self._remote("telemetry", "events", f"{day}.jsonl"), body
                )
                if not ok:
                    report.kept_local.append(f"{path}#{day}")
                    keep.extend(buckets[day])
                    continue
            else:
                report.kept_local.append(f"{path}#{day}")
                report.errors.append("upload disabled, events kept")
                keep.extend(buckets[day])
                continue
            report.archived.append(f"{path}#{day}")
            report.bytes_freed += len(body)
        if self.dry_run:
            report.skipped.append(f"{path} (kept {len(keep)} recent lines)")
            return report
        if not keep:
            # 全部都是冷数据：上传完即可删原文件
            try:
                path.unlink()
            except OSError as exc:
                report.errors.append(f"delete events.jsonl failed: {exc}")
            return report
        # 只剩热数据 → 原子重写
        tmp = path.with_suffix(".jsonl.tmp")
        try:
            tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            report.errors.append(f"rewrite events.jsonl failed: {exc}")
            try:
                tmp.unlink()
            except OSError:
                pass
        report.skipped.append(f"{path} (kept {len(keep)} recent lines)")
        return report

    @staticmethod
    def _line_ts(line: str) -> Optional[float]:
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
        （目录里有 meta.json 且 age 超窗），先尝试上传，成功才删。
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
            # 先算字节数（删完就统计不到了）
            files = [d / n for n in ("meta.json", "trajectory.json", "bg.png", "piece.png")]
            files = [f for f in files if f.exists()]
            size = sum(_file_size(f) for f in files)
            ok = True
            for fp in files:
                remote = self._remote("training", d.name, fp.name)
                if self.dry_run:
                    report.archived.append(str(fp))
                    report.bytes_freed += _file_size(fp)
                    continue
                if not self.upload or self.client is None:
                    report.kept_local.append(str(fp))
                    ok = False
                    continue
                if not self.client.put_file(remote, fp):
                    report.kept_local.append(str(fp))
                    ok = False
            if not ok:
                # 有文件没传上去 → 整个样本目录保留，不删
                continue
            if self.dry_run:
                continue
            shutil.rmtree(d, ignore_errors=True)
            report.bytes_freed += size
            report.archived.append(str(d))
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
