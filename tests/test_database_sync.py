import hashlib
import json
import sqlite3
from contextlib import contextmanager

import pytest

import slidex._database_sync as sync_mod
from slidex._database_sync import DatabaseSyncError, sync_databases


class MemoryDrive:
    def __init__(self, *, fail_put=None, corrupt_read=None, fail_remove=None):
        self.files = {}
        self.directories = set()
        self.fail_put = fail_put
        self.corrupt_read = corrupt_read
        self.fail_remove = fail_remove
        self.removed = []
        self.delayed_puts = {}
        self.reads = {}

    def ensure_dir(self, path, *, timeout_s=None):
        path = path.rstrip("/")
        self.directories.add(path)
        while "/" in path.strip("/"):
            path = path.rsplit("/", 1)[0]
            self.directories.add(path)
        return True

    def put_bytes(self, path, data, *, timeout_s=None):
        if path == self.fail_put:
            return False
        if path in self.delayed_puts and path in self.files:
            self.delayed_puts[path] = (bytes(data), self.delayed_puts[path][1])
            self.reads[path] = 0
        else:
            self.files[path] = bytes(data)
        return True

    def get_bytes(self, path, *, timeout_s=None):
        if path in self.delayed_puts:
            data, reads_before_commit = self.delayed_puts[path]
            self.reads[path] = self.reads.get(path, 0) + 1
            if self.reads[path] >= reads_before_commit:
                self.files[path] = data
                del self.delayed_puts[path]
        data = self.files.get(path)
        if data is not None and path == self.corrupt_read:
            return bytes([data[0] ^ 0xFF]) + data[1:]
        return data

    def list_dir(self, path, *, timeout_s=None):
        prefix = path.rstrip("/") + "/"
        names = set()
        for directory in self.directories:
            if directory.startswith(prefix):
                tail = directory[len(prefix):]
                if tail and "/" not in tail:
                    names.add((tail, True))
        for full_path in self.files:
            if full_path.startswith(prefix):
                tail = full_path[len(prefix):]
                if tail:
                    names.add((tail.split("/", 1)[0], False))
        return [{"name": name, "is_dir": is_dir}
                for name, is_dir in sorted(names)]

    def remove(self, path, *, timeout_s=None):
        if path == self.fail_remove:
            return False
        self.removed.append(path)
        prefix = path.rstrip("/") + "/"
        for key in list(self.files):
            if key == path or key.startswith(prefix):
                del self.files[key]
        self.directories = {
            directory for directory in self.directories
            if directory != path and not directory.startswith(prefix)
        }
        return True


def _make_db(path, *, journal_mode="DELETE", rows=1, suffix=""):
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA journal_mode={journal_mode}")
    conn.execute("CREATE TABLE sample (value TEXT NOT NULL)")
    conn.executemany("INSERT INTO sample VALUES (?)", [(f"{i}{suffix}",) for i in range(rows)])
    conn.commit()
    return conn


def _db_payload(tmp_path, name, value):
    path = tmp_path / f"{name}.db"
    conn = _make_db(path, suffix=value)
    conn.close()
    return path.read_bytes()


def _seed_snapshot(drive, snapshot_id, created_at, *, training=b"training", image=b"image"):
    base = f"/db-backups/{snapshot_id}"
    drive.ensure_dir(base)
    files = []
    for name, raw in (("training.db", training), ("image_memory.db", image)):
        drive.files[f"{base}/{name}"] = raw
        files.append({
            "name": name,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size_bytes": len(raw),
            "user_version": 0,
            "tables": {"sample": 1},
        })
    drive.files[f"{base}/manifest.json"] = json.dumps({
        "format_version": 1,
        "snapshot_id": snapshot_id,
        "created_at": created_at,
        "files": files,
    }).encode()
    return base


def _sources(tmp_path, *, wal=False):
    training = tmp_path / "training.db"
    image_memory = tmp_path / "image_memory.db"
    training_conn = _make_db(training)
    image_conn = _make_db(image_memory, journal_mode="WAL" if wal else "DELETE")
    if wal:
        image_conn.execute("INSERT INTO sample VALUES ('committed-in-wal')")
        image_conn.commit()
    return training, image_memory, training_conn, image_conn


def test_sync_snapshots_wal_database_and_publishes_verified_manifest(tmp_path):
    training, image_memory, train_conn, image_conn = _sources(tmp_path, wal=True)
    drive = MemoryDrive()
    snapshot_id = "dbsync-20261203T180000Z-00000001"

    result = sync_databases(
        client=drive,
        source_paths={"training.db": training, "image_memory.db": image_memory},
        remote_prefix="/db-backups",
        snapshot_id=snapshot_id,
        poll_interval_s=0,
        lock_path=tmp_path / "sync-lock",
    )

    prefix = f"/db-backups/{snapshot_id}"
    manifest = json.loads(drive.files[f"{prefix}/manifest.json"])
    assert manifest["snapshot_id"] == result.snapshot_id == snapshot_id
    assert len(result.files) == 2
    for item in manifest["files"]:
        raw = drive.files[f"{prefix}/{item['name']}"]
        assert len(raw) == item["size_bytes"]
        assert hashlib.sha256(raw).hexdigest() == item["sha256"]
        copied = tmp_path / f"copy-{item['name']}"
        copied.write_bytes(raw)
        conn = sqlite3.connect(copied)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        if item["name"] == "image_memory.db":
            assert conn.execute("SELECT value FROM sample ORDER BY rowid DESC LIMIT 1").fetchone()[0] == "committed-in-wal"
        conn.close()
    assert not drive.removed
    image_conn.close()
    train_conn.close()


def test_sync_keeps_previous_snapshot_when_new_upload_fails(tmp_path):
    training, image_memory, train_conn, image_conn = _sources(tmp_path)
    drive = MemoryDrive()
    old_id = "dbsync-20261203T170000Z-00000000"
    old_time = "2026-12-03T17:00:00+00:00"
    _seed_snapshot(drive, old_id, old_time)
    new_id = "dbsync-20261203T180000Z-00000002"
    drive.fail_put = f"/db-backups/{new_id}/image_memory.db"

    with pytest.raises(DatabaseSyncError, match="upload"):
        sync_databases(
            client=drive,
            source_paths={"training.db": training, "image_memory.db": image_memory},
            remote_prefix="/db-backups",
            snapshot_id=new_id,
            poll_interval_s=0,
            lock_path=tmp_path / "sync-lock",
        )

    assert f"/db-backups/{old_id}/manifest.json" in drive.files
    assert f"/db-backups/{old_id}" not in drive.removed
    train_conn.close()
    image_conn.close()


def test_sync_does_not_publish_manifest_if_remote_readback_is_corrupt(tmp_path):
    training, image_memory, train_conn, image_conn = _sources(tmp_path)
    new_id = "dbsync-20261203T180000Z-00000003"
    drive = MemoryDrive(corrupt_read=f"/db-backups/{new_id}/training.db")
    old_id = "dbsync-20261203T170000Z-00000000"
    _seed_snapshot(drive, old_id, "2026-12-03T17:00:00+00:00")

    with pytest.raises(DatabaseSyncError, match="SHA-256"):
        sync_databases(
            client=drive,
            source_paths={"training.db": training, "image_memory.db": image_memory},
            remote_prefix="/db-backups",
            snapshot_id=new_id,
            verify_timeout_s=0.02,
            poll_interval_s=0.001,
            lock_path=tmp_path / "sync-lock",
        )

    assert f"/db-backups/{new_id}/manifest.json" not in drive.files
    assert f"/db-backups/{old_id}" not in drive.removed
    train_conn.close()
    image_conn.close()


def test_sync_retires_verified_older_snapshot_but_preserves_unknown_data(tmp_path, monkeypatch):
    training, image_memory, train_conn, image_conn = _sources(tmp_path)
    drive = MemoryDrive()
    old_id = "dbsync-20261203T170000Z-00000000"
    _seed_snapshot(drive, old_id, "2026-12-03T01:00:00+00:00")
    drive.ensure_dir("/db-backups/important-user-data")
    drive.files["/db-backups/important-user-data/keep.txt"] = b"keep"
    new_id = "dbsync-20261203T180000Z-00000004"
    monkeypatch.setattr(sync_mod, "_snapshot_id_time", lambda value: 1_700_000_000 if value == old_id else 1_800_003_600)

    sync_databases(
        client=drive,
        source_paths={"training.db": training, "image_memory.db": image_memory},
        remote_prefix="/db-backups",
        snapshot_id=new_id,
        poll_interval_s=0,
        lock_path=tmp_path / "sync-lock",
    )

    assert f"/db-backups/{old_id}" in drive.removed
    assert f"/db-backups/{old_id}/manifest.json" not in drive.files
    assert "/db-backups/important-user-data/keep.txt" in drive.files
    assert json.loads(drive.files[f"/db-backups/{new_id}/manifest.json"])["snapshot_id"] == new_id
    train_conn.close()
    image_conn.close()


def test_sync_preserves_newer_snapshot_when_stale_run_finishes_late(tmp_path):
    training, image_memory, train_conn, image_conn = _sources(tmp_path)
    drive = MemoryDrive()
    newer_id = "dbsync-20261203T190000Z-00000000"
    _seed_snapshot(drive, newer_id, "2026-12-03T19:00:00+00:00")
    stale_id = "dbsync-20261203T180000Z-00000005"

    sync_databases(
        client=drive,
        source_paths={"training.db": training, "image_memory.db": image_memory},
        remote_prefix="/db-backups",
        snapshot_id=stale_id,
        poll_interval_s=0,
        lock_path=tmp_path / "sync-lock",
    )

    assert f"/db-backups/{newer_id}/manifest.json" in drive.files
    assert f"/db-backups/{newer_id}" not in drive.removed
    train_conn.close()
    image_conn.close()


def test_sync_retires_older_snapshot_when_current_id_is_newer(tmp_path):
    """ID 时间腿的正常退役路径：当前 ID 比旧快照新时，旧快照应被回收。

    与 stale-run 用例互为反面——修 0.16.15 双时间校验 bug 时防矫枉过正
    （防线改成「永不删」会让远端快照无限堆积）。
    """
    training, image_memory, train_conn, image_conn = _sources(tmp_path)
    drive = MemoryDrive()
    older_id = "dbsync-20261203T080000Z-00000000"
    _seed_snapshot(drive, older_id, "2026-12-03T08:00:00+00:00")
    current_id = "dbsync-20261203T180000Z-00000009"

    sync_databases(
        client=drive,
        source_paths={"training.db": training, "image_memory.db": image_memory},
        remote_prefix="/db-backups",
        snapshot_id=current_id,
        poll_interval_s=0,
        lock_path=tmp_path / "sync-lock",
    )

    assert f"/db-backups/{older_id}" in drive.removed
    assert f"/db-backups/{older_id}/manifest.json" not in drive.files
    train_conn.close()
    image_conn.close()


def test_sync_polls_same_id_until_delayed_overwrite_is_visible(tmp_path):
    training, image_memory, train_conn, image_conn = _sources(tmp_path)
    drive = MemoryDrive()
    snapshot_id = "dbsync-20261203T180000Z-00000006"
    base = f"/db-backups/{snapshot_id}"
    _seed_snapshot(drive, snapshot_id, "2026-12-03T17:00:00+00:00")
    drive.delayed_puts[f"{base}/training.db"] = (b"placeholder", 3)
    # Put replacement data into the test double only after two stale reads.
    drive.files[f"{base}/training.db"] = b"old-bytes"

    result = sync_databases(
        client=drive,
        source_paths={"training.db": training, "image_memory.db": image_memory},
        remote_prefix="/db-backups",
        snapshot_id=snapshot_id,
        verify_timeout_s=3,
        poll_interval_s=0.001,
        lock_path=tmp_path / "sync-lock",
    )

    item = next(x for x in result.files if x.name == "training.db")
    assert hashlib.sha256(drive.files[f"{base}/training.db"]).hexdigest() == item.sha256
    train_conn.close()
    image_conn.close()


def test_sync_allows_one_database_not_yet_created(tmp_path):
    training = tmp_path / "training.db"
    image_memory = tmp_path / "image_memory.db"
    _make_db(image_memory).close()
    drive = MemoryDrive()
    snapshot_id = "dbsync-20261203T180000Z-00000007"

    result = sync_databases(
        client=drive,
        source_paths={"training.db": training, "image_memory.db": image_memory},
        remote_prefix="/db-backups",
        snapshot_id=snapshot_id,
        poll_interval_s=0,
        lock_path=tmp_path / "sync-lock",
    )

    manifest = json.loads(drive.files[f"/db-backups/{snapshot_id}/manifest.json"])
    assert [item["name"] for item in manifest["files"]] == ["image_memory.db"]
    assert [item.name for item in result.files] == ["image_memory.db"]


def test_sync_fails_if_no_databases_exist(tmp_path):
    drive = MemoryDrive()
    missing = {"training.db": tmp_path / "training.db", "image_memory.db": tmp_path / "image_memory.db"}
    with pytest.raises(DatabaseSyncError, match="no slidex database files"):
        sync_databases(
            client=drive,
            source_paths=missing,
            remote_prefix="/db-backups",
            snapshot_id="dbsync-20261203T180000Z-00000008",
            lock_path=tmp_path / "sync-lock",
        )
    assert not drive.files


def test_sync_rejects_snapshot_id_with_impossible_calendar_date(tmp_path):
    """快照 ID 正则合法但日历时间非法时，在任何上传/清理前明确拒绝。"""
    training, image_memory, train_conn, image_conn = _sources(tmp_path)
    drive = MemoryDrive()
    with pytest.raises(DatabaseSyncError, match="valid UTC datetime"):
        sync_databases(
            client=drive,
            source_paths={"training.db": training, "image_memory.db": image_memory},
            remote_prefix="/db-backups",
            snapshot_id="dbsync-20260230T180000Z-00000014",
            lock_path=tmp_path / "sync-lock",
        )
    assert not drive.files
    train_conn.close()
    image_conn.close()


def test_snapshot_id_time_returns_none_for_unparseable_timestamp():
    assert sync_mod._snapshot_id_time("dbsync-20261301T250000Z-00000001") is None


def test_sync_skips_all_retirement_if_current_id_time_unparseable(
    tmp_path, monkeypatch
):
    """运行中遇到无法解析的 ID 时间时整轮跳过退役，不回退 current_time。"""
    training, image_memory, train_conn, image_conn = _sources(tmp_path)
    drive = MemoryDrive()
    old_id = "dbsync-20261203T170000Z-00000000"
    _seed_snapshot(drive, old_id, "2026-12-03T01:00:00+00:00")
    # 输入 ID 日历格式本身合法；仅模拟运行期时间解析器不确定/失败。
    monkeypatch.setattr(sync_mod, "_snapshot_id_time", lambda _value: None)
    new_id = "dbsync-20261203T180000Z-00000015"

    result = sync_databases(
        client=drive,
        source_paths={"training.db": training, "image_memory.db": image_memory},
        remote_prefix="/db-backups",
        snapshot_id=new_id,
        poll_interval_s=0,
        lock_path=tmp_path / "sync-lock",
    )

    assert not result.retired_snapshots
    assert f"/db-backups/{old_id}" not in drive.removed
    assert f"/db-backups/{old_id}/manifest.json" in drive.files
    train_conn.close()
    image_conn.close()


def test_sync_fails_when_another_local_sync_holds_lock(tmp_path, monkeypatch):
    training, image_memory, train_conn, image_conn = _sources(tmp_path)

    @contextmanager
    def busy_lock(*args, **kwargs):
        yield False

    monkeypatch.setattr(sync_mod, "file_lock", busy_lock)
    with pytest.raises(DatabaseSyncError, match="already running"):
        sync_databases(
            client=MemoryDrive(),
            source_paths={"training.db": training, "image_memory.db": image_memory},
            remote_prefix="/db-backups",
            lock_path=tmp_path / "sync-lock",
        )
    train_conn.close()
    image_conn.close()


def test_sync_reports_old_snapshot_removal_failure(tmp_path, monkeypatch):
    training, image_memory, train_conn, image_conn = _sources(tmp_path)
    old_id = "dbsync-20261203T170000Z-00000000"
    drive = MemoryDrive(fail_remove=f"/db-backups/{old_id}")
    _seed_snapshot(drive, old_id, "2026-12-03T01:00:00+00:00")
    new_id = "dbsync-20261203T180000Z-00000009"
    monkeypatch.setattr(sync_mod, "_snapshot_id_time", lambda value: 1_700_000_000 if value == old_id else 1_800_003_600)

    with pytest.raises(DatabaseSyncError, match="remove old snapshot"):
        sync_databases(
            client=drive,
            source_paths={"training.db": training, "image_memory.db": image_memory},
            remote_prefix="/db-backups",
            snapshot_id=new_id,
            poll_interval_s=0,
            lock_path=tmp_path / "sync-lock",
        )

    assert f"/db-backups/{new_id}/manifest.json" in drive.files
    assert f"/db-backups/{old_id}/manifest.json" in drive.files
    train_conn.close()
    image_conn.close()


def test_sync_preserves_old_snapshot_with_malformed_manifest_and_old_timestamp(tmp_path):
    training, image_memory, train_conn, image_conn = _sources(tmp_path)
    drive = MemoryDrive()
    old_id = "dbsync-20200101T000000Z-00000010"
    old_base = _seed_snapshot(drive, old_id, "2020-01-01T00:00:00+00:00")
    drive.files[f"{old_base}/manifest.json"] = json.dumps({
        "snapshot_id": old_id,
        "created_at": "2020-01-01T00:00:00+00:00",
        "files": [],
    }).encode()
    new_id = "dbsync-20990101T000000Z-00000010"

    result = sync_databases(
        client=drive,
        source_paths={"training.db": training, "image_memory.db": image_memory},
        remote_prefix="/db-backups",
        snapshot_id=new_id,
        orphan_age_s=0,
        poll_interval_s=0,
        lock_path=tmp_path / "sync-lock",
    )

    assert old_id not in result.retired_snapshots
    assert f"/db-backups/{old_id}" not in drive.removed
    assert drive.files[f"{old_base}/manifest.json"] == json.dumps({
        "snapshot_id": old_id,
        "created_at": "2020-01-01T00:00:00+00:00",
        "files": [],
    }).encode()
    train_conn.close()
    image_conn.close()


@pytest.mark.parametrize("missing_name", ["manifest.json", "training.db"])
def test_sync_preserves_old_snapshot_when_listing_read_is_missing(
    tmp_path, monkeypatch, missing_name
):
    training, image_memory, train_conn, image_conn = _sources(tmp_path)
    drive = MemoryDrive()
    old_id = "dbsync-20200101T000000Z-00000011"
    _seed_snapshot(drive, old_id, "2020-01-01T00:00:00+00:00")
    missing_path = f"/db-backups/{old_id}/{missing_name}"
    original_get_bytes = drive.get_bytes

    def get_bytes(path, *, timeout_s=None):
        if path == missing_path:
            return None
        return original_get_bytes(path, timeout_s=timeout_s)

    monkeypatch.setattr(drive, "get_bytes", get_bytes)
    new_id = "dbsync-20990101T000000Z-00000011"

    result = sync_databases(
        client=drive,
        source_paths={"training.db": training, "image_memory.db": image_memory},
        remote_prefix="/db-backups",
        snapshot_id=new_id,
        orphan_age_s=0,
        poll_interval_s=0,
        lock_path=tmp_path / "sync-lock",
    )

    assert old_id not in result.retired_snapshots
    assert f"/db-backups/{old_id}" not in drive.removed
    assert f"/db-backups/{old_id}/manifest.json" in drive.files
    assert f"/db-backups/{old_id}/{missing_name}" in drive.files
    train_conn.close()
    image_conn.close()


def test_sync_preserves_full_old_snapshot_when_only_image_source_exists(tmp_path):
    training, image_memory, train_conn, image_conn = _sources(tmp_path)
    train_conn.close()
    training.unlink()
    drive = MemoryDrive()
    old_id = "dbsync-20200101T000000Z-00000012"
    _seed_snapshot(drive, old_id, "2020-01-01T00:00:00+00:00")
    new_id = "dbsync-20990101T000000Z-00000012"

    result = sync_databases(
        client=drive,
        source_paths={"training.db": training, "image_memory.db": image_memory},
        remote_prefix="/db-backups",
        snapshot_id=new_id,
        orphan_age_s=0,
        poll_interval_s=0,
        lock_path=tmp_path / "sync-lock",
    )

    assert [item.name for item in result.files] == ["image_memory.db"]
    assert old_id not in result.retired_snapshots
    assert f"/db-backups/{old_id}" not in drive.removed
    assert f"/db-backups/{old_id}/training.db" in drive.files
    assert json.loads(
        drive.files[f"/db-backups/{new_id}/manifest.json"]
    )["files"][0]["name"] == "image_memory.db"
    image_conn.close()


def test_sync_fails_if_remove_claims_success_but_old_snapshot_remains(
    tmp_path, monkeypatch
):
    training, image_memory, train_conn, image_conn = _sources(tmp_path)
    drive = MemoryDrive()
    old_id = "dbsync-20200101T000000Z-00000013"
    _seed_snapshot(drive, old_id, "2020-01-01T00:00:00+00:00")
    new_id = "dbsync-20990101T000000Z-00000013"

    def remove_without_deleting(path, *, timeout_s=None):
        return True

    monkeypatch.setattr(drive, "remove", remove_without_deleting)

    with pytest.raises(
        DatabaseSyncError,
        match="old snapshot still present after removal|verification deadline exceeded",
    ):
        sync_databases(
            client=drive,
            source_paths={"training.db": training, "image_memory.db": image_memory},
            remote_prefix="/db-backups",
            snapshot_id=new_id,
            verify_timeout_s=0.1,
            orphan_age_s=0,
            poll_interval_s=0.001,
            lock_path=tmp_path / "sync-lock",
        )

    assert f"/db-backups/{old_id}/manifest.json" in drive.files
    train_conn.close()
    image_conn.close()
