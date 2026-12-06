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
import os
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

import slidex._retention as retention_mod
from slidex._filelock import file_lock
from slidex._retention import RetentionManager


class FakeClient:
    """假 mango-drive 客户端。fail_paths 里的路径上传必失败。

    ``verify_fail`` / ``verify_fail_paths`` 模拟「PUT 成功但远端 readback
    不一致」——这一档必须让调用方保留本地（只信 verified 结果）。
    """

    def __init__(self, fail: bool = False, fail_paths=(), *, verify_fail: bool = False,
                 verify_fail_paths=()):
        self.fail = fail
        self.fail_paths = set(fail_paths)
        self.verify_fail = verify_fail
        self.verify_fail_paths = set(verify_fail_paths)
        self.puts = []
        self.verified_puts = []

    def ensure_dir(self, remote_path):
        return True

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

    def put_bytes_verified(self, remote_path, data):
        self.verified_puts.append((remote_path, data))
        if self.verify_fail or remote_path in self.verify_fail_paths:
            return False
        return self.put_bytes(remote_path, data)

    def put_file_verified(self, remote_path, local_path):
        try:
            data = Path(local_path).read_bytes()
        except OSError:
            return False
        return self.put_bytes_verified(remote_path, data)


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


def test_events_slow_upload_releases_lock_writer_keeps_lines(env_dirs):
    """P1 回归：上传慢时必须先释放锁，写入方在上传窗口内追加的行不丢。

    旧实现把网络上传放在锁内，慢网络超 30s 等锁超时后写入方拿不到锁会
    跳过写入 → 丢行。新实现上传阶段不持锁，写入方可自由拿锁。
    """
    _, tele, _ = env_dirs
    path = tele / "events.jsonl"
    cold = json.dumps({"event": "cold", "timestamp": 1_700_000_000})
    hot = json.dumps({"event": "hot", "timestamp": 1_799_999_000})
    path.write_text(cold + "\n" + hot + "\n", encoding="utf-8")

    upload_started = threading.Event()
    writer_done = threading.Event()
    release_upload = threading.Event()
    writer_acquired = {}

    class SlowClient(FakeClient):
        def put_bytes_verified(self, remote_path, data):
            upload_started.set()
            assert release_upload.wait(5.0), "test timeout waiting for release"
            return super().put_bytes_verified(remote_path, data)

    client = SlowClient()
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000,
                           lock_timeout_s=1.0)

    def writer():
        assert upload_started.wait(5.0)
        with file_lock(path, timeout_s=2.0) as got:
            writer_acquired["got"] = got
            if got:
                with path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"event": "new", "timestamp": 1_800_000_000}) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
        writer_done.set()

    cleaner = threading.Thread(target=mgr.cleanup_events)
    wt = threading.Thread(target=writer)
    cleaner.start()
    wt.start()
    assert upload_started.wait(5.0), "上传应已开始"
    assert writer_done.wait(5.0), "上传期间写入方必须完成"
    release_upload.set()
    cleaner.join(10)

    assert writer_acquired.get("got") is True, "上传慢时写入方必须能拿到锁"
    content = path.read_text(encoding="utf-8")
    assert "cold" not in content, "已确认上传的冷行应被裁掉"
    assert "hot" in content, "窗口内热行必须保留"
    assert content.count('"event": "new"') == 1, "上传窗口内新写入的行不能丢"


def test_events_second_lock_timeout_keeps_all(env_dirs, monkeypatch):
    """第二次拿不到锁 → 保守保留全部，不删本地（远端已有副本，幂等）。"""
    _, tele, _ = env_dirs
    path = tele / "events.jsonl"
    cold = json.dumps({"event": "cold", "timestamp": 1_700_000_000})
    hot = json.dumps({"event": "hot", "timestamp": 1_799_999_000})
    path.write_text(cold + "\n" + hot + "\n", encoding="utf-8")

    calls = {"n": 0}

    @contextmanager
    def fake_lock(target, *, timeout_s=30.0):
        calls["n"] += 1
        yield calls["n"] == 1  # 仅第一次（快照）拿得到锁

    monkeypatch.setattr(retention_mod, "file_lock", fake_lock)
    client = FakeClient()
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    rep = mgr.cleanup_events()

    # 文件必须原样保留（冷行 + 热行都在），没有删任何本地行
    content = path.read_text(encoding="utf-8")
    assert "cold" in content and "hot" in content
    assert not rep.archived, "第二次锁拿不到时不应把日记账记为已删"
    assert rep.kept_local, "保守保留应有 kept_local 记账"
    assert rep.errors


def test_events_phase1_lock_timeout_keeps_local(env_dirs, monkeypatch):
    """快照阶段就拿不到锁 → 整轮跳过，绝不读/改本地。"""
    _, tele, _ = env_dirs
    path = tele / "events.jsonl"
    path.write_text(json.dumps({"timestamp": 1_700_000_000}) + "\n", encoding="utf-8")

    @contextmanager
    def fake_lock(target, *, timeout_s=30.0):
        yield False

    monkeypatch.setattr(retention_mod, "file_lock", fake_lock)
    client = FakeClient()
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    rep = mgr.cleanup_events()
    assert not client.puts
    assert path.exists()
    assert rep.skipped


def test_screenshot_verified_readback_failure_keeps_local(env_dirs):
    """P2 回归：verified 读回不一致时本地证据绝不删。"""
    shots, _, _ = env_dirs
    old = shots / "zai-cdp_x_20260101_120000.png"
    old.write_bytes(b"old-png")
    client = FakeClient(verify_fail=True)
    mgr = RetentionManager(client=client, hot_days=7, now=_old_ts(30, 1_800_000_000))
    rep = mgr.cleanup_screenshots()
    assert old.exists(), "verified 失败必须保留本地"
    assert len(rep.kept_local) == 1
    assert not rep.archived


# ── 训练孤儿（P2：枚举全部文件 + rmdir，禁 rmtree）──────────

def test_training_orphan_uploads_all_regular_files(env_dirs):
    """P2 回归：目录内出现固定 4 文件之外的普通文件也必须传走，不丢。"""
    _, _, train = env_dirs
    d = train / "20260101-120000-abcd"
    d.mkdir()
    (d / "meta.json").write_text("{}", encoding="utf-8")
    (d / "bg.png").write_bytes(b"bg")
    (d / "notes.txt").write_bytes(b"extra-evidence")
    os.utime(d, (_old_ts(30, 1_800_000_000), _old_ts(30, 1_800_000_000)))
    client = FakeClient()
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    rep = mgr.cleanup_training_orphans()
    assert not d.exists()
    assert len(rep.archived) == 1
    uploaded = [r for r, _ in client.verified_puts]
    assert any(r.endswith("notes.txt") for r in uploaded), "额外文件必须上传"
    assert len(uploaded) == 3


def test_training_orphan_partial_failure_keeps_directory(env_dirs):
    """P2 回归：任一文件无法确认上传 → 整个目录保留（已确认的也不删）。"""
    _, _, train = env_dirs
    d = train / "20260101-120000-abcd"
    d.mkdir()
    (d / "meta.json").write_text("{}", encoding="utf-8")
    (d / "bg.png").write_bytes(b"bg")
    os.utime(d, (_old_ts(30, 1_800_000_000), _old_ts(30, 1_800_000_000)))
    bad_remote = f"{retention_mod.REMOTE_PREFIX}/training/{d.name}/bg.png"
    client = FakeClient(verify_fail_paths=[bad_remote])
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    rep = mgr.cleanup_training_orphans()
    assert d.exists(), "部分上传失败时目录必须保留"
    assert (d / "meta.json").exists(), "即使已确认上传的文件也不删"
    assert (d / "bg.png").exists()
    assert not rep.archived
    assert rep.kept_local


def test_training_orphan_hot_window_kept(env_dirs):
    """mtime 在热窗口内 → 整个目录保留，不上传。"""
    _, _, train = env_dirs
    d = train / "20260101-120000-abcd"
    d.mkdir()
    (d / "meta.json").write_text("{}", encoding="utf-8")
    os.utime(d, (1_800_000_000, 1_800_000_000))  # 现在
    client = FakeClient()
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    rep = mgr.cleanup_training_orphans()
    assert d.exists()
    assert not client.verified_puts
    assert len(rep.skipped) == 1


def test_training_orphan_success_deletes_via_rmdir_not_rmtree(env_dirs, monkeypatch):
    """P2 回归：成功路径只用 rmdir 删空目录，禁止 shutil.rmtree。"""
    import shutil
    def boom(*args, **kwargs):
        raise AssertionError("rmtree 不得被 retention 使用")
    monkeypatch.setattr(shutil, "rmtree", boom)

    _, _, train = env_dirs
    d = train / "20260101-120000-abcd"
    d.mkdir()
    (d / "meta.json").write_text("{}", encoding="utf-8")
    os.utime(d, (_old_ts(30, 1_800_000_000), _old_ts(30, 1_800_000_000)))
    client = FakeClient()
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    rep = mgr.cleanup_training_orphans()
    assert not d.exists(), "全部确认后目录应被 rmdir 删掉"
    assert len(rep.archived) == 1


def test_training_orphan_uploads_nested_files_before_empty_directory_removal(env_dirs):
    """P2 回归：目录内还有子目录等非普通文件时，rmdir 失败 → 整目录保留。"""
    _, _, train = env_dirs
    d = train / "20260101-120000-abcd"
    d.mkdir()
    (d / "meta.json").write_text("{}", encoding="utf-8")
    sub = d / "nested"
    sub.mkdir()
    (sub / "x").write_text("x", encoding="utf-8")
    os.utime(d, (_old_ts(30, 1_800_000_000), _old_ts(30, 1_800_000_000)))
    client = FakeClient()
    mgr = RetentionManager(client=client, hot_days=7, now=1_800_000_000)
    rep = mgr.cleanup_training_orphans()
    assert not d.exists()
    assert any(remote.endswith("/nested/x") and data == b"x"
               for remote, data in client.verified_puts)
    assert rep.archived
