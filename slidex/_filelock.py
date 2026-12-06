"""文件锁（0.16.8）：跨进程互斥，保护 append-only 文件的重写。

**为什么需要**：产物清理要把 ``events.jsonl`` 这类 append-only 文件
「读全部 → 裁掉冷数据 → 原子替换」。替换（``os.replace``）换的是
**inode**——如果写入方在替换前 open 了旧 inode、替换后才写入，
那几行会写进已被 unlink 的旧 inode，**凭空消失**。

**修法**：用一个**独立的锁文件**（``events.jsonl.lock``）做
``fcntl.flock`` 排他锁。锁文件的 inode 永不改变，所以：
- 写入方：持锁 → open → 写 → 释放。清理期间（持锁）写入方阻塞，
  清理释放后写入方 open 到的是**新 inode**，行不会丢。
- 清理方：持锁快照 → 释放并上传 → 重新持锁重读/替换 → 释放。

**降级**：非 POSIX 平台（Windows）无 ``fcntl``，此时退化为
**无锁**（best-effort）。调用方拿不到锁不会报错——遥测写入与清理都
是「尽力而为」，绝不能因锁不可用而抛异常打断求解。

锁的持有时间：只包住「open + 一次写」或「读 + 替换」，都是毫秒级，
不会长时间阻塞求解写入。
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Iterator, Optional

try:  # POSIX
    import fcntl
    _HAVE_FCNTL = True
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
    _HAVE_FCNTL = False


def lock_path_for(target: Path) -> Path:
    """锁文件路径：``<target>.lock``（与被保护文件同目录）。"""
    return target.with_name(target.name + ".lock")


@contextlib.contextmanager
def file_lock(target: Path, *, timeout_s: float = 30.0) -> Iterator[bool]:
    """对 ``target`` 加排他锁。yield 出的布尔值表示是否真的拿到锁。

    拿不到锁（超时 / 无 fcntl）也**照常进入 with 体**——调用方的
    必须检查 acquired；需要互斥的读写在 False 时应保守跳过。
    flock 由内核在 fd 关闭或进程退出时释放，遗留锁文件不代表锁仍被占用。
    永不 unlink 锁文件，以免两个 inode 上的锁同时被持有。
    """
    lk = lock_path_for(target)
    acquired = False
    fd: Optional[int] = None
    if _HAVE_FCNTL:
        try:
            lk.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lk), os.O_CREAT | os.O_RDWR, 0o600)
            deadline = _now() + timeout_s
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    if _now() >= deadline:
                        break
                    _sleep(0.05)
        except Exception:
            # 拿不到锁就当没锁，不影响主流程
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                fd = None
    try:
        yield acquired
    finally:
        if fd is not None:
            try:
                if acquired:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def _now() -> float:
    import time
    return time.monotonic()


def _sleep(s: float) -> None:
    import time
    time.sleep(s)


__all__ = ["file_lock", "lock_path_for"]
