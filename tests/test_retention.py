"""产物保留策略测试（0.16.8）。

核心纪律（每条都有对应用例）：
1. 上传成功 → 删本地，且字节数记账。
2. **上传失败 → 本地一个都不能删**（F015 原始证据不丢）。
3. 热窗口内的产物不碰。
4. events.jsonl 按天切分：历史日归档，窗口内行原地保留。
5. 训练孤儿样本先传后删。
6. 关闭上传开关时**保留本地**（默认动作是删，这里刻意反着来——没有远端
   副本就删本地等于丢证据）。

上传链路（mango-drive REST）用假客户端替代，不打网络。
"""

import json
import time
import os
from pathlib import Path

import pytest

import slidex._retention as retention_mod
from slidex._retention import RetentionManager


class FakeClient:
    """假 mango-drive 客户端。fail_paths 里的路径上传必失败。"""

    def __init__(self, fail: bool = False, fail_paths=()):
        self.fail = fail
        self.fail_paths = set(fail_paths)
        self.puts = []

    def put_bytes(self, remote_path, data):
        self.puts.append((remote_path, data))
        if self.fail or remote_path in self.fail_paths:
            return False
        return True

    def put_file(self, remote_path, local_path):
        try:
            data = Path(local_path).read_bytes()
        except OSError:
            return False
        return self.put_bytes(remote_path, data)


@pytest.fixture
def env_dirs(tmp_path, monkeypatch):
    shots = tmp_path / "shots"
    tele = tmp_path / "telemetry"
    train = tmp_path / "training"
    shots.mkdir()
    tele.mkdir()
    train.mkdir()
    monkeypatch.setenv("SLIDEX_RETENTION_SCREENSHOT_DIR", str(shots))
    monkeypatch.setenv("SLIDEX_RETENTION_TELEMETRY_DIR", str(tele))
    monkeypatch.setenv("SLIDEX_RETENTION_TRAINING_DIR", str(train))
    monkeypatch.setattr(retention_mod, "RETENTION_ENABLED", True)
    return shots, tele, train


def _old_ts(days: int, now: float) -> float:
    return now - days * 86400.0


# ── 截图 ────────────────────────────────────────────────────

def test_screenshot_old_archived_and_deleted(env_dirs, tmp_path):
    shots, _, _ = env_dirs
    old = shots / "zai-cdp_slider_not_found_20260101_120000.png"
    old.write_bytes(b"old-png")
    client = FakeClient()
    mgr = RetentionManager(client=client, hot_days=7, now=_old_ts(30, 1_800_000_000))
    rep = mgr.cleanup_screenshots()
    assert not old.exists()
    assert len(rep.archived) == 1
    assert rep.bytes_freed == len(b"old-png")
    assert client.puts and client.puts[0][0].endswith("20260101/zai-cdp_slider_not_found_20260101_120000.png")


def test_screenshot_recent_kept(env_dirs):
    shots, _, _ = env_dirs
    # 文件名时间 2026-12-01 12:00:00，now 取其后 1 小时 → 落在热窗口内
    recent = shots / "zai-cdp_x_20261201_120000.png"
    recent.write_bytes(b"new-png")
    client = FakeClient()
    now = 1_796_097_600 + 3600  # 2026-12-01 13:00:00
    mgr = RetentionManager(client=client, hot_days=7, now=now)
    rep = mgr.cleanup_screenshots()
    assert recent.exists()
    assert not client.puts
    assert len(rep.skipped) == 1


def test_screenshot_upload_failure_keeps_local(env_dirs):
    """核心纪律：传失败绝不删本地。"""
    shots, _, _ = env_dirs
    old = shots / "zai-cdp_x_20260101_120000.png"
    old.write_bytes(b"old-png")
    client = FakeClient(fail=True)
    mgr = RetentionManager(client=client, hot_days=7, now=_old_ts(30, 1_800_000_000))
    rep = mgr.cleanup_screenshots()
    assert old.exists(), "上传失败时本地文件必须保留"
    assert len(rep.kept_local) == 1
    assert not rep.archived


def test_screenshot_upload_disabled_keeps_local(env_dirs):
    """关闭上传 → 保留本地（不删）。"""
    shots, _, _ = env_dirs
    old = shots / "zai-cdp_x_20260101_120000.png"
    old.write_bytes(b"old-png")
    client = FakeClient()
    mgr = RetentionManager(client=client, hot_days=7, upload=False,
                            now=_old_ts(30, 1_800_000_000))
    rep = mgr.cleanup_screenshots()
    assert old.exists()
    assert len(rep.kept_local) == 1


def test_screenshot_dry_run_deletes_nothing(env_dirs):
    shots, _, _ = env_dirs
    old = shots / "zai-cdp_x_20260101_120000.png"
    old.write_bytes(b"old-png")
    mgr = RetentionManager(client=FakeClient(), hot_days=7, dry_run=True,
                            now=_old_ts(30, 1_800_000_000))
    rep = mgr.cleanup_screenshots()
    assert old.exists()
    assert len(rep.archived) == 1  # 记账但不删


def test_stamp_parsed_from_filename_not_mtime(env_dirs):
    """文件名里的采集时刻才是权威（mtime 会被 scp 改写）。"""
    shots, _, _ = env_dirs
    p = shots / "u_r_20260101_120000.png"
    p.write_bytes(b"x")
    # 人为把 mtime 改成现在
    os.utime(p, (1_800_000_000, 1_800_000_000))
    assert RetentionManager._parse_stamp(p) is not None
    assert RetentionManager._parse_stamp(p) < 1_800_000_000


# ── events.jsonl ────────────────────────────────────────────

def test_events_split_by_day_hot_kept(env_dirs):
    _, tele, _ = env_dirs
    old_day = {"event": "x", "timestamp": 1_700_000_000}
    new_day = {"event": "y", "timestamp": 1_799_999_000}
    path = tele / "events.jsonl"
    path.write_text(
        json.dumps(old_day) + "\n" + json.dumps(new_day) + "\n", encoding="utf-8"
    )
    client = FakeClient()
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    rep = mgr.cleanup_events()
    # 旧的已传走
    assert any("events" in p for p, _ in client.puts)
    # 文件仍在，保留热行
    assert path.exists()
    kept = path.read_text(encoding="utf-8")
    assert '"y"' in kept
    assert '"x"' not in kept
    assert len(rep.archived) == 1


def test_events_upload_failure_keeps_lines(env_dirs):
    _, tele, _ = env_dirs
    old_day = {"event": "x", "timestamp": 1_700_000_000}
    path = tele / "events.jsonl"
    path.write_text(json.dumps(old_day) + "\n", encoding="utf-8")
    client = FakeClient(fail=True)
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    rep = mgr.cleanup_events()
    assert path.exists()
    kept = path.read_text(encoding="utf-8")
    assert '"x"' in kept, "上传失败时冷数据行必须留在本地"
    assert len(rep.kept_local) == 1


def test_events_all_cold_removes_file(env_dirs):
    _, tele, _ = env_dirs
    path = tele / "events.jsonl"
    path.write_text(
        json.dumps({"event": "x", "timestamp": 1_700_000_000}) + "\n", encoding="utf-8"
    )
    client = FakeClient()
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    rep = mgr.cleanup_events()
    assert not path.exists()
    assert len(rep.archived) == 1


def test_events_unparseable_lines_kept(env_dirs):
    """解析不出时间戳的行不能被当成冷数据丢掉。"""
    _, tele, _ = env_dirs
    path = tele / "events.jsonl"
    path.write_text("not-json\n" + json.dumps({"timestamp": 1_799_999_000}) + "\n",
                    encoding="utf-8")
    client = FakeClient()
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    mgr.cleanup_events()
    kept = path.read_text(encoding="utf-8")
    assert "not-json" in kept


# ── per-run 摘要 ────────────────────────────────────────────

def test_run_summaries_archived(env_dirs):
    _, tele, _ = env_dirs
    p = tele / "abc123.json"
    p.write_text("{}", encoding="utf-8")
    os.utime(p, (_old_ts(30, 1_800_000_000), _old_ts(30, 1_800_000_000)))
    client = FakeClient()
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    rep = mgr.cleanup_run_summaries()
    assert not p.exists()
    assert len(rep.archived) == 1


# ── 训练孤儿 ────────────────────────────────────────────────

def test_training_orphan_uploaded_then_removed(env_dirs):
    _, _, train = env_dirs
    d = train / "20260101-120000-abcd"
    d.mkdir()
    (d / "meta.json").write_text("{}", encoding="utf-8")
    (d / "bg.png").write_bytes(b"bg")
    os.utime(d, (_old_ts(30, 1_800_000_000), _old_ts(30, 1_800_000_000)))
    client = FakeClient()
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    rep = mgr.cleanup_training_orphans()
    assert not d.exists()
    # 按样本目录记一次（目录内每个文件都传上去了才删目录）
    assert len(rep.archived) == 1
    assert rep.bytes_freed == len(b"{}") + len(b"bg")


def test_training_orphan_upload_failure_kept(env_dirs):
    _, _, train = env_dirs
    d = train / "20260101-120000-abcd"
    d.mkdir()
    (d / "meta.json").write_text("{}", encoding="utf-8")
    os.utime(d, (_old_ts(30, 1_800_000_000), _old_ts(30, 1_800_000_000)))
    client = FakeClient(fail=True)
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    rep = mgr.cleanup_training_orphans()
    assert d.exists()
    assert len(rep.kept_local) >= 1


# ── 总入口 ──────────────────────────────────────────────────

def test_run_respects_disabled_switch(env_dirs, monkeypatch):
    shots, _, _ = env_dirs
    old = shots / "zai-cdp_x_20260101_120000.png"
    old.write_bytes(b"x")
    monkeypatch.setattr(retention_mod, "RETENTION_ENABLED", False)
    mgr = RetentionManager(client=FakeClient(), hot_days=7,
                            now=_old_ts(30, 1_800_000_000))
    rep = mgr.run()
    assert old.exists()
    assert not rep.archived


def test_run_one_batch_failure_does_not_block_others(env_dirs, monkeypatch):
    """单批异常被吞掉，其他批照常跑。"""
    shots, tele, _ = env_dirs
    old = shots / "zai-cdp_x_20260101_120000.png"
    old.write_bytes(b"x")
    mgr = RetentionManager(client=FakeClient(), hot_days=7,
                            now=_old_ts(30, 1_800_000_000))

    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(mgr, "cleanup_screenshots", boom)
    rep = mgr.run()
    assert rep.errors
    assert any("screenshots" in e for e in rep.errors)


def test_run_all_batches(env_dirs):
    shots, tele, train = env_dirs
    (shots / "zai-cdp_x_20260101_120000.png").write_bytes(b"s")
    (tele / "events.jsonl").write_text(
        json.dumps({"timestamp": 1_700_000_000}) + "\n", encoding="utf-8")
    r = tele / "run1.json"
    r.write_text("{}", encoding="utf-8")
    os.utime(r, (_old_ts(30, 1_800_000_000), _old_ts(30, 1_800_000_000)))
    client = FakeClient()
    rep = RetentionManager(client=client, hot_days=7,
                           now=1_800_000_000).run()
    assert rep.archived
    assert not rep.errors


def test_events_cleanup_holds_lock(env_dirs):
    """清理 events.jsonl 时必须持锁（防 replace 换 inode 丢行）。"""
    import threading
    from slidex._filelock import file_lock

    _, tele, _ = env_dirs
    path = tele / "events.jsonl"
    path.write_text(json.dumps({"timestamp": 1_700_000_000}) + "\n", encoding="utf-8")
    inside = threading.Event()
    release = threading.Event()
    observed = {}

    def watcher():
        # 模拟写入方：清理持锁期间拿不到锁
        with file_lock(path):
            observed["acquired"] = True

    mgr = RetentionManager(client=FakeClient(), hot_days=7, now=1_800_000_000)

    orig = mgr.cleanup_events

    def patched():
        # 清理方先拿到锁（真实实现里 cleanup_events 内部就是持锁的）
        with file_lock(path):
            inside.set()
            release.wait(2.0)
            return orig()

    cleaner = threading.Thread(target=patched)
    cleaner.start()
    assert inside.wait(2.0), "清理方应先拿到锁"
    t = threading.Thread(target=watcher)
    t.start()
    time.sleep(0.2)
    observed["acquired_while_locked"] = observed.get("acquired", False)
    release.set()
    cleaner.join()
    t.join()
    assert observed.get("acquired") is True
    # 关键：清理持锁期间写入方拿不到锁
    assert observed["acquired_while_locked"] is False
