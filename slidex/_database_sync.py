"""Create verified SQLite snapshots in MangoDrive with safe rotation."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from slidex._filelock import file_lock

logger = logging.getLogger(__name__)

_SNAPSHOT_RE = re.compile(r"dbsync-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}")
_REQUIRED_FILES = ("training.db", "image_memory.db")


class DatabaseSyncError(RuntimeError):
    """Snapshot, upload, verification, or rotation failure."""


@dataclass
class DatabaseFileSummary:
    name: str
    sha256: str
    size_bytes: int
    user_version: int
    tables: Dict[str, int]


@dataclass
class DatabaseSyncResult:
    snapshot_id: str
    files: list[DatabaseFileSummary]
    retired_snapshots: list[str]


def default_database_paths() -> Dict[str, Path]:
    from slidex._training import training_dir

    training = Path(os.path.expanduser(str(training_dir()))) / "training.db"
    image_memory = Path(os.path.expanduser(
        os.environ.get("SLIDEX_IMAGE_MEMORY_DB", "~/.slidex/image_memory.db")
    ))
    return {"training.db": training, "image_memory.db": image_memory}


def _snapshot(source: Path, destination: Path, name: str) -> DatabaseFileSummary:
    if not source.is_file():
        raise DatabaseSyncError(f"database missing: {name}")

    src: Optional[sqlite3.Connection] = None
    dst: Optional[sqlite3.Connection] = None
    try:
        src = sqlite3.connect(str(source), timeout=15.0)
        dst = sqlite3.connect(str(destination), timeout=15.0)
        src.execute("PRAGMA busy_timeout=15000")
        src.backup(dst, pages=256, sleep=0.05)
        dst.commit()
        integrity = dst.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise DatabaseSyncError(f"snapshot integrity_check failed: {name}")
        user_version = int(dst.execute("PRAGMA user_version").fetchone()[0] or 0)
        tables: Dict[str, int] = {}
        names = dst.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        for (table,) in names:
            quoted = '"' + table.replace('"', '""') + '"'
            tables[str(table)] = int(dst.execute(
                f"SELECT COUNT(*) FROM {quoted}"
            ).fetchone()[0])
    except DatabaseSyncError:
        raise
    except sqlite3.Error as exc:
        raise DatabaseSyncError(f"SQLite snapshot failed: {name}: {exc}") from exc
    finally:
        if dst is not None:
            dst.close()
        if src is not None:
            src.close()

    raw = destination.read_bytes()
    return DatabaseFileSummary(
        name=name,
        sha256=hashlib.sha256(raw).hexdigest(),
        size_bytes=len(raw),
        user_version=user_version,
        tables=tables,
    )


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _call_with_deadline(client: Any, method: str, *args: Any, deadline: float) -> Any:
    remaining = _remaining(deadline)
    if remaining <= 0:
        raise DatabaseSyncError("database sync verification deadline exceeded")
    return getattr(client, method)(*args, timeout_s=remaining)


def _get_bytes(client: Any, path: str, *, deadline: Optional[float] = None) -> Optional[bytes]:
    try:
        if deadline is None:
            raw = client.get_bytes(path)
        else:
            raw = _call_with_deadline(client, "get_bytes", path, deadline=deadline)
    except DatabaseSyncError:
        raise
    except Exception as exc:
        raise DatabaseSyncError(f"remote read failed: {path}: {exc}") from exc
    if raw is None:
        return None
    if not isinstance(raw, bytes):
        raise DatabaseSyncError(f"remote read returned invalid data: {path}")
    return raw


def _put_verified(
    client: Any,
    path: str,
    payload: bytes,
    *,
    deadline: float,
    poll_interval_s: float,
) -> None:
    try:
        uploaded = _call_with_deadline(
            client, "put_bytes", path, payload, deadline=deadline
        )
    except DatabaseSyncError:
        raise
    except Exception as exc:
        raise DatabaseSyncError(f"upload failed: {path}: {exc}") from exc
    if not uploaded:
        raise DatabaseSyncError(f"upload failed: {path}")

    expected = hashlib.sha256(payload).hexdigest()
    while True:
        if _remaining(deadline) <= 0:
            raise DatabaseSyncError(f"remote size/SHA-256 verification failed: {path}")
        remote = _get_bytes(client, path, deadline=deadline)
        if remote is not None:
            if len(remote) == len(payload) and hashlib.sha256(remote).hexdigest() == expected:
                return
            # OpenList can expose the previous same-size object while an async PUT
            # is still being committed. Keep polling until the shared deadline.
        remaining = _remaining(deadline)
        if remaining <= 0:
            raise DatabaseSyncError(f"remote size/SHA-256 verification failed: {path}")
        time.sleep(min(max(0.0, poll_interval_s), remaining))


def _manifest_items(manifest: Any, snapshot_id: str) -> Optional[Dict[str, dict]]:
    if not isinstance(manifest, dict):
        return None
    if manifest.get("format_version") != 1 or manifest.get("snapshot_id") != snapshot_id:
        return None
    if not isinstance(manifest.get("created_at"), str):
        return None
    try:
        datetime.fromisoformat(manifest["created_at"].replace("Z", "+00:00"))
    except ValueError:
        return None
    files = manifest.get("files")
    if not isinstance(files, list) or not files or len(files) > len(_REQUIRED_FILES):
        return None
    items: Dict[str, dict] = {}
    for item in files:
        if not isinstance(item, dict):
            return None
        name = item.get("name")
        digest = item.get("sha256")
        size = item.get("size_bytes")
        if name not in _REQUIRED_FILES or name in items:
            return None
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            return None
        if not isinstance(item.get("user_version"), int) or not isinstance(item.get("tables"), dict):
            return None
        items[name] = item
    return items or None


def _read_manifest(
    client: Any, path: str, snapshot_id: str, *, deadline: Optional[float] = None
) -> tuple[str, Optional[tuple[dict, Dict[str, dict]]]]:
    raw = _get_bytes(client, f"{path}/manifest.json", deadline=deadline)
    if raw is None:
        return "missing", None
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "invalid", None
    items = _manifest_items(manifest, snapshot_id)
    return ("valid", (manifest, items)) if items is not None else ("invalid", None)


def _entry_is_dir(entry: dict) -> bool:
    return bool(entry.get("is_dir")) or entry.get("type") in ("dir", "directory")


def _parse_snapshot_stamp(snapshot_id: str) -> datetime | None:
    """解析 snapshot_id 内嵌的 UTC 时间戳，非法/无法解析返回 None。

    只靠 ``_SNAPSHOT_RE`` 的 ``[0-9]{8}`` 不够：``20261301T250000Z``（月 13、
    时 25）也能匹配正则，却是非法日期。必须用 ``datetime.strptime`` 实际解析，
    否则非法日期会污染退役判断（0.16.X 复盘：stale-run 保护被非法日期绕过）。
    """
    if not isinstance(snapshot_id, str) or not _SNAPSHOT_RE.fullmatch(snapshot_id):
        return None
    try:
        stamp = snapshot_id.removeprefix("dbsync-")[:16]
        return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _snapshot_id_time(snapshot_id: str) -> float | None:
    dt = _parse_snapshot_stamp(snapshot_id)
    return dt.timestamp() if dt is not None else None


def _remove_verified(
    client: Any,
    remote_prefix: str,
    name: str,
    *,
    deadline: float,
    poll_interval_s: float,
) -> None:
    path = f"{remote_prefix.rstrip('/')}/{name}"
    try:
        if not _call_with_deadline(client, "remove", path, deadline=deadline):
            raise DatabaseSyncError(f"cannot remove old snapshot {name}")
    except DatabaseSyncError:
        raise
    except Exception as exc:
        raise DatabaseSyncError(f"cannot remove old snapshot {name}: {exc}") from exc
    while True:
        entries = _call_with_deadline(
            client, "list_dir", remote_prefix, deadline=deadline
        )
        if entries is None:
            raise DatabaseSyncError(f"cannot verify removal of old snapshot {name}")
        if not any(isinstance(item, dict) and item.get("name") == name for item in entries):
            return
        remaining = _remaining(deadline)
        if remaining <= 0:
            raise DatabaseSyncError(f"old snapshot still present after removal: {name}")
        time.sleep(min(max(0.0, poll_interval_s), remaining))


def _retire_old_snapshots(
    client: Any,
    remote_prefix: str,
    current_id: str,
    current_created_at: str,
    current_files: set[str],
    *,
    deadline: float,
    poll_interval_s: float,
    orphan_age_s: float,
) -> list[str]:
    try:
        entries = _call_with_deadline(
            client, "list_dir", remote_prefix, deadline=deadline
        )
    except Exception as exc:
        raise DatabaseSyncError(f"cannot list old snapshots: {exc}") from exc
    if entries is None:
        raise DatabaseSyncError("cannot list old snapshots")

    try:
        current_time = datetime.fromisoformat(current_created_at.replace("Z", "+00:00")).timestamp()
    except ValueError as exc:
        raise DatabaseSyncError("invalid current manifest timestamp") from exc
    # 目录-ID 时间腿的对比基准是**当前 run 自己的快照 ID 时间**，不是当前
    # manifest created_at（真实时钟）。manifest created_at 在 run 开工前捕获，
    # 恒为「now」——旧快照的 ID 时间永远在过去，拿它跟 now 比永远不会触发
    # 保留，防线沦为死代码（0.16.15 复盘：stale run 复现测试自 12-04 起稳定
    # 失败，正是该腿失效的实证）。run 卡死晚完成时其 ID 时间仍停留在开工
    # 时刻，晚于它的快照 ID 会在此被保留。
    current_id_time = _snapshot_id_time(current_id)
    if current_id_time is None:
        # fail-closed：当前 run 的 ID 时间无法解析时，不能退回 current_time 当
        # 基准（那会让 stale-run 的目录-ID 时间腿退化为死代码）。宁可整轮不删。
        logger.warning(
            "database sync: current snapshot id time unparseable (%s); "
            "skipping retirement (no snapshots removed)", current_id,
        )
        return []
    now = time.time()
    removed: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict) or not _entry_is_dir(entry):
            continue
        name = str(entry.get("name") or "")
        if not name or name == current_id or not _SNAPSHOT_RE.fullmatch(name):
            continue
        path = f"{remote_prefix.rstrip('/')}/{name}"
        try:
            child_entries = _call_with_deadline(
                client, "list_dir", path, deadline=deadline
            )
        except Exception:
            # Remote state is unknown; preserve the old snapshot.
            continue
        if child_entries is None:
            continue
        manifest_present = any(
            isinstance(item, dict) and item.get("name") == "manifest.json"
            for item in child_entries
        )
        state, manifest_data = (
            _read_manifest(client, path, name, deadline=deadline)
            if manifest_present else ("missing", None)
        )
        if state == "invalid":
            logger.warning("database sync: invalid manifest in %s; preserving directory", name)
            continue
        if state == "missing" and manifest_present:
            # The directory listing and object read disagree; remote state is uncertain.
            continue
        created_at = manifest_data[0]["created_at"] if manifest_data else None
        old_files = set(manifest_data[1]) if manifest_data else set()
        if state == "valid":
            if not old_files.issubset(current_files):
                logger.info("database sync: preserving %s; it contains databases absent from the new snapshot", name)
                continue
            verified = True
            for db_name, item in manifest_data[1].items():
                try:
                    raw = _get_bytes(client, f"{path}/{db_name}", deadline=deadline)
                except DatabaseSyncError:
                    verified = False
                    break
                if (
                    raw is None
                    or len(raw) != item["size_bytes"]
                    or hashlib.sha256(raw).hexdigest() != item["sha256"]
                ):
                    verified = False
                    break
            if not verified:
                logger.warning("database sync: snapshot verification failed for %s; preserving directory", name)
                continue
            try:
                old_time = datetime.fromisoformat(created_at.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            id_time = _snapshot_id_time(name)
            if id_time is None or old_time >= current_time or id_time >= current_id_time:
                continue
        else:
            # Only clean incomplete directories in our reserved namespace after
            # their timestamp is safely outside the orphan grace period.
            old_time = _snapshot_id_time(name)
            if old_time is None or old_time >= current_id_time or now - old_time < orphan_age_s:
                continue
        _remove_verified(
            client, remote_prefix, name,
            deadline=deadline, poll_interval_s=poll_interval_s,
        )
        removed.append(name)
    return removed


def _sync_databases_locked(
    *,
    client: Any,
    source_paths: Mapping[str, Path],
    remote_prefix: str,
    snapshot_id: str,
    verify_timeout_s: float,
    poll_interval_s: float,
    orphan_age_s: float,
    deadline: float,
) -> DatabaseSyncResult:
    created_at = datetime.now(timezone.utc).isoformat()
    with tempfile.TemporaryDirectory(prefix="slidex-db-sync-") as tmp:
        temp_dir = Path(tmp)
        summaries = [
            _snapshot(Path(source_paths[name]).expanduser(), temp_dir / name, name)
            for name in _REQUIRED_FILES
            if name in source_paths and Path(source_paths[name]).expanduser().is_file()
        ]
        if not summaries:
            raise DatabaseSyncError("no slidex database files exist yet")
        try:
            if not _call_with_deadline(
                client, "ensure_dir", remote_prefix, deadline=deadline
            ) or not _call_with_deadline(
                client, "ensure_dir", f"{remote_prefix}/{snapshot_id}", deadline=deadline
            ):
                raise DatabaseSyncError("cannot create remote snapshot directory")
        except DatabaseSyncError:
            raise
        except Exception as exc:
            raise DatabaseSyncError(f"cannot create remote snapshot directory: {exc}") from exc

        for item in summaries:
            _put_verified(
                client,
                f"{remote_prefix}/{snapshot_id}/{item.name}",
                (temp_dir / item.name).read_bytes(),
                deadline=deadline,
                poll_interval_s=poll_interval_s,
            )

        manifest = {
            "format_version": 1,
            "snapshot_id": snapshot_id,
            "created_at": created_at,
            "files": [asdict(item) for item in summaries],
        }
        _put_verified(
            client,
            f"{remote_prefix}/{snapshot_id}/manifest.json",
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8"),
            deadline=deadline,
            poll_interval_s=poll_interval_s,
        )

    new_path = f"{remote_prefix}/{snapshot_id}"
    new_state, new_manifest = _read_manifest(
        client, new_path, snapshot_id, deadline=deadline
    )
    if new_state != "valid" or new_manifest is None:
        raise DatabaseSyncError("new snapshot manifest cannot be verified")
    for name, item in new_manifest[1].items():
        raw = _get_bytes(client, f"{new_path}/{name}", deadline=deadline)
        if raw is None or len(raw) != item["size_bytes"]:
            raise DatabaseSyncError(f"new snapshot file cannot be verified: {name}")
        if hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise DatabaseSyncError(f"new snapshot file SHA-256 mismatch: {name}")

    retired = _retire_old_snapshots(
        client, remote_prefix, snapshot_id, created_at,
        set(new_manifest[1]),
        deadline=deadline, poll_interval_s=poll_interval_s,
        orphan_age_s=orphan_age_s,
    )
    return DatabaseSyncResult(snapshot_id, summaries, retired)


def sync_databases(
    *,
    client: Any,
    source_paths: Optional[Mapping[str, Path]] = None,
    remote_prefix: Optional[str] = None,
    snapshot_id: Optional[str] = None,
    verify_timeout_s: float = 300.0,
    poll_interval_s: float = 2.0,
    lock_path: Optional[Path] = None,
    orphan_age_s: float = 86400.0,
) -> DatabaseSyncResult:
    """Create, verify, and safely rotate one two-database snapshot set."""
    paths = dict(source_paths or default_database_paths())
    if set(paths) != set(_REQUIRED_FILES):
        raise DatabaseSyncError("source_paths must contain training.db and image_memory.db")

    prefix = (remote_prefix or os.environ.get(
        "SLIDEX_DATABASE_SYNC_REMOTE_PREFIX", "/backups/slidex/databases"
    )).rstrip("/")
    if not prefix:
        raise DatabaseSyncError("remote prefix must not be empty")
    snapshot_id = (
        "dbsync-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-" + uuid.uuid4().hex[:8]
    ) if snapshot_id is None else snapshot_id
    if not isinstance(snapshot_id, str) or not _SNAPSHOT_RE.fullmatch(snapshot_id):
        raise DatabaseSyncError("invalid snapshot id")
    if _parse_snapshot_stamp(snapshot_id) is None:
        raise DatabaseSyncError(
            f"invalid snapshot id {snapshot_id!r}: embedded timestamp is not a "
            "valid UTC datetime"
        )
    if verify_timeout_s <= 0:
        raise DatabaseSyncError("verify_timeout_s must be positive")

    target = Path(lock_path or os.environ.get(
        "SLIDEX_DATABASE_SYNC_LOCK", "~/.slidex/database-sync"
    )).expanduser()
    deadline = time.monotonic() + float(verify_timeout_s)
    with file_lock(target, timeout_s=min(30.0, float(verify_timeout_s))) as acquired:
        if not acquired:
            raise DatabaseSyncError("another database sync is already running")
        return _sync_databases_locked(
            client=client,
            source_paths=paths,
            remote_prefix=prefix,
            snapshot_id=snapshot_id,
            verify_timeout_s=verify_timeout_s,
            poll_interval_s=poll_interval_s,
            orphan_age_s=orphan_age_s,
            deadline=deadline,
        )


__all__ = [
    "DatabaseFileSummary",
    "DatabaseSyncError",
    "DatabaseSyncResult",
    "default_database_paths",
    "sync_databases",
]
