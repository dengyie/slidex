"""训练数据采集器测试（0.14.3）。

覆盖：开关关闭零落盘 / 采集三段式（图片→轨迹→结果）合并落盘 / SQLite 索引 /
淘汰上限 / update 补记不覆盖已有价值 / 采集器异常不影响求解链路。
上传链路（mango-drive REST）不在单测覆盖——真实验证走部署后 dryrun。
"""

import asyncio
import json

import pytest

import slidex._training as training_mod
from slidex._training import TrainingCollector


@pytest.fixture
def collector_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("SLIDEX_TRAINING_COLLECTOR", "1")
    monkeypatch.setenv("SLIDEX_TRAINING_DIR", str(tmp_path / "training"))
    monkeypatch.setattr(training_mod, "COLLECTOR_ENABLED", True)
    # 上传默认关（单测无网络依赖）
    monkeypatch.setenv("SLIDEX_TRAINING_UPLOAD", "0")
    return tmp_path / "training"


async def _drain(collector):
    """等待 worker 把队列清空并落盘。"""
    for _ in range(50):
        if collector._queue.empty():
            break
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.05)


def test_training_dir_expands_home_for_custom_path(tmp_path, monkeypatch):
    monkeypatch.setenv("SLIDEX_TRAINING_DIR", "~/slidex-training-test")
    monkeypatch.setattr(training_mod.os.path, "expanduser", lambda value: value.replace("~", str(tmp_path), 1))
    assert training_mod.training_dir() == tmp_path / "slidex-training-test"


@pytest.mark.asyncio
async def test_disabled_collector_returns_id_without_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("SLIDEX_TRAINING_COLLECTOR", "0")
    monkeypatch.setattr(training_mod, "COLLECTOR_ENABLED", False)
    c = TrainingCollector()
    aid = c.record_attempt(provider="p", solve_mode="cdp", page_url="https://x/",
                           bg_bytes=b"bg")
    assert aid
    assert not (tmp_path / "training").exists()


@pytest.mark.asyncio
async def test_three_stage_sample_merges(collector_enabled):
    """图片 → 轨迹 → 结果 三段补记后，单个 attempt 目录齐整、字段合并。"""
    c = TrainingCollector()
    aid = c.record_attempt(
        provider="aliyun_captcha_js", solve_mode="cdp", page_url="https://chat.z.ai/",
        bg_bytes=b"\x89PNG-bg", piece_bytes=b"\x89PNG-piece",
        gap_x=137.5, confidence=0.72, travel=130,
    )
    await _drain(c)
    c.record_attempt(
        provider="aliyun_captcha_js", solve_mode="cdp", page_url="https://chat.z.ai/",
        attempt_id=aid, update=True,
        trajectory=[[0, 0, 0], [50, 2, 80], [130, 1, 260]],
        archetype="ballistic", travel=130,
    )
    c.record_attempt(
        provider="aliyun_captcha_js", solve_mode="cdp", page_url="https://chat.z.ai/",
        attempt_id=aid, update=True,
        slide_code=-2, upstream_code="F001", success=False, extra={"attempt": 1},
    )
    await _drain(c)
    d = collector_enabled / aid
    assert (d / "bg.png").read_bytes() == b"\x89PNG-bg"
    assert (d / "piece.png").read_bytes() == b"\x89PNG-piece"
    traj = json.loads((d / "trajectory.json").read_text())
    assert traj[-1][0] == 130
    meta = json.loads((d / "meta.json").read_text())
    assert meta["confidence"] == 0.72          # 初记保留
    assert meta["success"] is False             # 补记覆盖
    assert meta["slide_code"] == -2
    assert meta["archetype"] == "ballistic"
    assert meta["has_bg"] and meta["has_piece"] and meta["has_trajectory"]


@pytest.mark.asyncio
async def test_sqlite_index_rows(collector_enabled):
    c = TrainingCollector()
    aid = c.record_attempt(provider="p", solve_mode="cdp", page_url="",
                           confidence=0.5)
    await _drain(c)
    import sqlite3
    conn = sqlite3.connect(str(collector_enabled / "training.db"))
    rows = conn.execute("SELECT attempt_id, confidence, uploaded FROM attempts").fetchall()
    conn.close()
    assert rows and rows[0][0] == aid and rows[0][1] == 0.5 and rows[0][2] == 0


@pytest.mark.asyncio
async def test_eviction_cap(collector_enabled, monkeypatch):
    monkeypatch.setattr(training_mod, "_MAX_FILES", 3)
    c = TrainingCollector()
    for _ in range(5):
        c.record_attempt(provider="p", solve_mode="cdp", page_url="")
        await _drain(c)
    dirs = [d for d in collector_enabled.iterdir() if d.is_dir()]
    assert len(dirs) <= 3


@pytest.mark.asyncio
async def test_worker_exception_never_raises(collector_enabled, monkeypatch):
    """磁盘写失败（模拟只读）被吞掉，record_attempt 不向求解链路抛异常。"""
    c = TrainingCollector()
    monkeypatch.setattr(c, "_persist", lambda sample: (_ for _ in ()).throw(RuntimeError("disk full")))
    aid = c.record_attempt(provider="p", solve_mode="cdp", page_url="")
    await asyncio.sleep(0.1)  # 让 worker 吃掉异常
    assert aid
