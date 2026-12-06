"""文件锁测试（0.16.8）：append-only 文件重写期间并发写入不丢行。

**回归的 bug**：产物清理把 ``events.jsonl`` 原子替换（``os.replace``
换 inode）时，求解进程若在替换前 open 了旧 inode、替换后才写入，
那几行会写进已被 unlink 的旧 inode——**凭空消失**。

对策：写入方与清理方共用 ``events.jsonl.lock`` 的 flock。

用例覆盖：
- 持锁期间另一方阻塞等待（不并发写坏）
- 清理替换后，写入方写进**新 inode**（行没丢）
- 无 fcntl 环境降级为无锁但不抛异常
"""

import json
import os
import threading
import time
from pathlib import Path

from slidex._filelock import file_lock, lock_path_for


def test_lock_path_sibling():
    assert lock_path_for(Path("/a/events.jsonl")).name == "events.jsonl.lock"


def test_lock_is_exclusive(tmp_path):
    target = tmp_path / "f.txt"
    order = []

    def holder():
        with file_lock(target) as got:
            order.append(("holder-acquired", got))
            time.sleep(0.3)
            order.append(("holder-released", True))

    def waiter():
        time.sleep(0.05)
        with file_lock(target) as got:
            order.append(("waiter-acquired", got))

    t1 = threading.Thread(target=holder)
    t2 = threading.Thread(target=waiter)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    names = [o[0] for o in order]
    # waiter 必须在 holder 释放锁之后才拿到锁（互斥生效）
    assert names.index("holder-acquired") < names.index("waiter-acquired")
    assert names.index("holder-released") < names.index("waiter-acquired")


def test_write_during_replace_not_lost(tmp_path):
    """关键回归：清理 replace 之后并发写入的行必须还在文件里。"""
    events = tmp_path / "events.jsonl"
    events.write_text(json.dumps({"timestamp": 1_700_000_000}) + "\n", encoding="utf-8")

    written = []

    def writer():
        # 模拟 solver 的写入：持锁 → open(append) → 写 → 释放
        with file_lock(events):
            with events.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": 1_800_000_000}) + "\n")
                f.flush()
                os.fsync(f.fileno())
            written.append(True)

    t = threading.Thread(target=writer)
    t.start()
    # 清理方：持锁 → 读 → os.replace（新 inode）
    with file_lock(events):
        data = events.read_text(encoding="utf-8")
        tmp = events.with_suffix(".jsonl.tmp")
        tmp.write_text(data, encoding="utf-8")
        os.replace(tmp, events)
    t.join()
    assert written
    content = events.read_text(encoding="utf-8")
    # 两行都必须还在：替换前的旧行 + 替换后写入的新行
    lines = [l for l in content.splitlines() if l.strip()]
    assert len(lines) == 2, f"行数不对（应 2）：{content!r}"
    assert '"timestamp": 1800000000' in lines[1], \
        "替换后写入的行必须落在新 inode 上，不能丢"


def test_lock_never_raises_on_bad_target(tmp_path):
    """目标不可写时不能抛异常（遥测写入绝不能因锁失败打断求解）。"""
    with file_lock(Path("/proc/nonexistent-dir/x")) as got:
        assert got in (True, False)


def test_timeout_returns_not_acquired(tmp_path, monkeypatch):
    """拿不到锁时 yield False，且不抛异常。"""
    target = tmp_path / "f.txt"
    # 先占住锁
    holder_ready = threading.Event()
    release = threading.Event()

    def holder():
        with file_lock(target):
            holder_ready.set()
            release.wait(2.0)

    t = threading.Thread(target=holder)
    t.start()
    holder_ready.wait(2.0)
    try:
        with file_lock(target, timeout_s=0.2) as got:
            assert got is False
    finally:
        release.set()
        t.join()


def test_timeout_yields_false_without_deleting_lock(tmp_path):
    """超时后必须 yield False，且不得删除/破坏锁文件（调用方据此保守写入）。"""
    target = tmp_path / "f.txt"
    lk = lock_path_for(target)
    holder_ready = threading.Event()
    release = threading.Event()

    def holder():
        with file_lock(target) as got:
            assert got is True
            holder_ready.set()
            release.wait(2.0)

    t = threading.Thread(target=holder)
    t.start()
    assert holder_ready.wait(2.0)
    try:
        with file_lock(target, timeout_s=0.15) as got:
            assert got is False
        assert lk.is_file(), "超时不得删除锁文件"
        # 持锁方仍未释放时，再来一次也必须拿不到（不能误解锁）
        with file_lock(target, timeout_s=0.15) as got2:
            assert got2 is False
    finally:
        release.set()
        t.join()
    # 持锁方释放后恢复正常
    with file_lock(target, timeout_s=0.5) as got3:
        assert got3 is True


def test_stale_lock_file_does_not_block_new_holder(tmp_path):
    """陈旧锁文件本身不构成死锁：flock 随 fd 关闭自动释放，无需清理器。"""
    target = tmp_path / "f.txt"
    lk = lock_path_for(target)
    lk.write_text("stale", encoding="utf-8")
    os.utime(lk, (1, 1))
    with file_lock(target, timeout_s=0.5) as got:
        assert got is True
    # 锁文件保留（inode 恒定才能互斥），但下一次仍能拿到
    assert lk.is_file()
    with file_lock(target, timeout_s=0.5) as got2:
        assert got2 is True
