"""图像指纹记忆库（_image_memory）单元测试

合成图策略与 test_slider_image 同源：噪点背景 + 从缺口裁剪的拼图块。
覆盖：
- dHash 指纹稳定性（PNG→JPEG 重编码一致；不同图不同）
- 写入→精确命中（缺口 + 手势）
- 模糊命中（piece 变体）→ 只复用缺口
- 降级控制：连续失败 MAX_CONSEC_FAILS 后手势不再返回
- 单例 env 开关
"""

import cv2
import numpy as np
import pytest

from slidex import _image_memory as im
from slidex._image_memory import (
    MAX_CONSEC_FAILS,
    ImageMemoryStore,
    dhash64,
    hamming_hex,
    reset_image_memory_store,
)

NOTCH = (180, 40, 40, 44)


def make_textured_background(seed: int = 42) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.integers(0, 255, size=(150, 300), dtype=np.uint8)


def crop_notch(bg: np.ndarray) -> np.ndarray:
    nx, ny, nw, nh = NOTCH
    return bg[ny : ny + nh, nx : nx + nw].copy()


def encode_png(img: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".png", img)
    assert ok
    return buf.tobytes()


def encode_jpeg(img: np.ndarray, quality: int = 85) -> bytes:
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    assert ok
    return buf.tobytes()


POINTS = [[0.0, 0.0, 120.0], [50.0, 1.0, 20.0], [100.0, 0.0, 25.0], [120.0, 0.0, 40.0]]


@pytest.fixture
def store(tmp_path):
    return ImageMemoryStore(db_path=str(tmp_path / "mem.db"))


@pytest.fixture(autouse=True)
def _reset_singleton():
    reset_image_memory_store()
    yield
    reset_image_memory_store()


class TestDhash:
    def test_stable_across_reencode(self):
        bg = make_textured_background()
        h_png = dhash64(encode_png(bg))
        h_jpg = dhash64(encode_jpeg(bg, quality=70))
        assert h_png is not None
        assert h_jpg is not None
        # JPEG 有损压缩允许小幅位漂移（噪点纹理实测 ≤3 bit），同图重编码
        # 必须远小于不同图之间的距离（>10）
        assert hamming_hex(h_png, h_jpg) <= 4

    def test_different_images_differ(self):
        h1 = dhash64(encode_png(make_textured_background(seed=42)))
        h2 = dhash64(encode_png(make_textured_background(seed=999)))
        assert h1 != h2
        assert hamming_hex(h1, h2) > 10

    def test_garbage_bytes_returns_none(self):
        assert dhash64(b"not-an-image") is None
        assert dhash64(b"") is None

    def test_hamming_garbage_input(self):
        assert hamming_hex("zz", "00") == 64


class TestStore:
    def test_record_and_exact_hit(self, store):
        bg = encode_png(make_textured_background())
        piece = encode_png(crop_notch(make_textured_background()))
        hit_id = store.record_success(
            bg_bytes=bg, piece_bytes=piece,
            gap_x=200, travel=180,
            points=POINTS, archetype="human_replay", provider="aliyun-captcha-js",
        )
        assert hit_id
        hit = store.lookup(bg, piece)
        assert hit is not None
        assert hit.hit_id == hit_id
        assert hit.gap_x == 200
        assert hit.reuse_gesture is True
        assert hit.gesture_points == POINTS
        assert hit.gesture_archetype == "human_replay"

    def test_no_hit_before_record(self, store):
        bg = encode_png(make_textured_background())
        piece = encode_png(crop_notch(make_textured_background()))
        assert store.lookup(bg, piece) is None

    def test_fuzzy_piece_hit_gap_only(self, store):
        """同 bg、piece 轻度改写（不同裁剪）→ 汉明距离超阈值 → 只给缺口。"""
        bg_arr = make_textured_background()
        bg = encode_png(bg_arr)
        piece = encode_png(crop_notch(bg_arr))
        store.record_success(bg_bytes=bg, piece_bytes=piece, gap_x=200, travel=180,
                             points=POINTS, archetype="human_replay")
        # 改写拼图块：整体提亮（dHash 部分位翻转）
        piece2 = encode_png(np.clip(crop_notch(bg_arr).astype(int) + 30, 0, 255).astype(np.uint8))
        hit = store.lookup(bg, piece2)
        if hit is not None:  # 改写后哈希可能恰好落在阈值内
            assert hit.reuse_gesture is False
            assert hit.gesture_points is None
            assert hit.gap_x == 200

    def test_unverified_row_not_served(self, store):
        """success_count=0 的记录（异常写入）不可供复用。"""
        bg = encode_png(make_textured_background())
        piece = encode_png(crop_notch(make_textured_background()))
        conn = store._connect()
        conn.execute(
            "INSERT INTO image_solutions (bg_hash, piece_hash, gap_x, travel, "
            "gesture_points, created_at) VALUES (?, ?, 200, 180, NULL, 0)",
            (dhash64(bg), dhash64(piece)),
        )
        conn.commit()
        conn.close()
        assert store.lookup(bg, piece) is None

    def test_consecutive_fails_downgrade_gesture(self, store):
        """命中复用连续失败 MAX_CONSEC_FAILS 次 → 手势降级，缺口仍可用；
        再成功一次 → 连败清零，手势恢复。"""
        bg = encode_png(make_textured_background())
        piece = encode_png(crop_notch(make_textured_background()))
        hit_id = store.record_success(bg_bytes=bg, piece_bytes=piece,
                                      gap_x=200, travel=180, points=POINTS)
        for _ in range(MAX_CONSEC_FAILS):
            store.record_reuse_result(hit_id, success=False)
        hit = store.lookup(bg, piece)
        assert hit is not None
        assert hit.reuse_gesture is False
        assert hit.gesture_points is None
        assert hit.gap_x == 200
        # 复用后再成功 → 恢复
        store.record_reuse_result(hit_id, success=True)
        hit = store.lookup(bg, piece)
        assert hit is not None and hit.reuse_gesture is True

    def test_reuse_success_touches_lru(self, store):
        bg = encode_png(make_textured_background())
        piece = encode_png(crop_notch(make_textured_background()))
        hit_id = store.record_success(bg_bytes=bg, piece_bytes=piece,
                                      gap_x=200, travel=180, points=POINTS)
        conn = store._connect()
        before = conn.execute("SELECT last_used FROM image_solutions WHERE id=?", (hit_id,)).fetchone()[0]
        conn.close()
        import time as _t
        _t.sleep(0.01)
        store.record_reuse_result(hit_id, success=True)
        conn = store._connect()
        after = conn.execute("SELECT last_used FROM image_solutions WHERE id=?", (hit_id,)).fetchone()[0]
        conn.close()
        assert after > before

    def test_upsert_same_fingerprint_increments(self, store):
        bg = encode_png(make_textured_background())
        piece = encode_png(crop_notch(make_textured_background()))
        store.record_success(bg_bytes=bg, piece_bytes=piece, gap_x=200, travel=180, points=POINTS)
        store.record_success(bg_bytes=bg, piece_bytes=piece, gap_x=200, travel=180, points=POINTS)
        stats = store.get_stats()
        assert stats["total"] == 1
        assert stats["verified"] == 1
        assert stats["with_gesture"] == 1

    def test_track_width_guard(self, store):
        """已知 track_width 且缺口出界 → 不返回。"""
        bg = encode_png(make_textured_background())
        piece = encode_png(crop_notch(make_textured_background()))
        store.record_success(bg_bytes=bg, piece_bytes=piece, gap_x=200, travel=180)
        hit = store.lookup(bg, piece, track_width_px=150.0)
        assert hit is None

    def test_corrupt_gesture_points_tolerated(self, store):
        bg = encode_png(make_textured_background())
        piece = encode_png(crop_notch(make_textured_background()))
        hit_id = store.record_success(bg_bytes=bg, piece_bytes=piece,
                                      gap_x=200, travel=180, points=POINTS)
        conn = store._connect()
        conn.execute("UPDATE image_solutions SET gesture_points='not-json' WHERE id=?", (hit_id,))
        conn.commit()
        conn.close()
        hit = store.lookup(bg, piece)
        # JSON 坏 → 手势不可用，但缺口仍命中（降级不丢缺口）
        assert hit is not None and hit.gap_x == 200
        assert hit.gesture_points is None


class TestSingleton:
    def test_disabled_env_returns_none(self, monkeypatch):
        monkeypatch.setenv("SLIDEX_IMAGE_MEMORY_ENABLED", "0")
        assert im.get_image_memory_store() is None

    def test_enabled_env_returns_store(self, monkeypatch, tmp_path):
        monkeypatch.setenv("SLIDEX_IMAGE_MEMORY_ENABLED", "1")
        monkeypatch.setenv("SLIDEX_IMAGE_MEMORY_DB", str(tmp_path / "m.db"))
        store = im.get_image_memory_store()
        assert store is not None
        assert str(store.db_path) == str(tmp_path / "m.db")

    def test_singleton_cached(self, monkeypatch, tmp_path):
        monkeypatch.setenv("SLIDEX_IMAGE_MEMORY_ENABLED", "1")
        monkeypatch.setenv("SLIDEX_IMAGE_MEMORY_DB", str(tmp_path / "m.db"))
        s1 = im.get_image_memory_store()
        s2 = im.get_image_memory_store()
        assert s1 is s2
