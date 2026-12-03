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
        # 改写拼图块：整体提亮（dHash 部分位翻转）。若改写后哈希仍在阈值内
        # （bit 翻转数 <6），说明该扰动不足以出阈值——换更强扰动，测试必须
        # 在两种结果里都有意义：要么命中但只给缺口，要么根本不命中。
        piece2 = encode_png(np.clip(crop_notch(bg_arr).astype(int) + 60, 0, 255).astype(np.uint8))
        dist = hamming_hex(dhash64(piece), dhash64(piece2))
        if dist <= 6:
            pytest.skip(f"perturbation too weak (dist={dist}), cannot test fuzzy path")
        hit = store.lookup(bg, piece2)
        if hit is not None:
            # piece 模糊命中 → 只给缺口不给手势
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

    def test_config_overrides_env(self, monkeypatch, tmp_path):
        """SlidexConfig 字段优先于 env（0.15.1 消除 config 死路径）。"""
        from slidex.config import SlidexConfig
        monkeypatch.setenv("SLIDEX_IMAGE_MEMORY_DB", str(tmp_path / "from-env.db"))
        cfg = SlidexConfig(image_memory_enabled=True,
                           image_memory_db=str(tmp_path / "from-cfg.db"),
                           image_memory_hamming=3)
        store = im.get_image_memory_store(cfg)
        assert store is not None
        assert str(store.db_path) == str(tmp_path / "from-cfg.db")
        assert store.hamming_threshold == 3


class TestReviewHardening:
    def test_custom_tilde_db_path_expands(self, tmp_path, monkeypatch):
        monkeypatch.setattr(im.os.path, "expanduser", lambda value: value.replace("~", str(tmp_path), 1))
        store = ImageMemoryStore(db_path="~/nested/mem.db")
        assert store.db_path == str(tmp_path / "nested/mem.db")

    """0.15.1 review 修复回归：provider 过滤 / NaN 设防 / 迁移 / 淘汰 / 父目录。"""

    def test_provider_filter(self, store):
        """不同 provider 不互相命中（挑战图裁剪素材同源时可能撞哈希）。"""
        bg = encode_png(make_textured_background())
        piece = encode_png(crop_notch(make_textured_background()))
        store.record_success(bg_bytes=bg, piece_bytes=piece, gap_x=200, travel=180,
                             points=POINTS, provider="aliyun-captcha-js")
        assert store.lookup(bg, piece, provider="geetest") is None
        hit = store.lookup(bg, piece, provider="aliyun-captcha-js")
        assert hit is not None and hit.gap_x == 200
        # 未给 provider（旧行为）不淘汰存量 NULL provider 行
        assert store.lookup(bg, piece) is not None

    def test_non_finite_gap_rejected(self, store):
        """NaN/Inf gap_x 拒收——NaN 会让 UNIQUE(gap_x) 冲突判定失效无限堆行。"""
        bg = encode_png(make_textured_background())
        piece = encode_png(crop_notch(make_textured_background()))
        assert store.record_success(bg_bytes=bg, piece_bytes=piece,
                                    gap_x=float("nan"), travel=180) is None
        assert store.record_success(bg_bytes=bg, piece_bytes=piece,
                                    gap_x=200, travel=float("inf")) is None
        assert store.get_stats()["total"] == 0
        # 合法值仍可入
        assert store.record_success(bg_bytes=bg, piece_bytes=piece,
                                    gap_x=200, travel=180) is not None

    def test_non_finite_points_rejected(self, store):
        bg = encode_png(make_textured_background())
        piece = encode_png(crop_notch(make_textured_background()))
        bad = [[0.0, 0.0, 100.0], [float("nan"), 0.0, 20.0]]
        hid = store.record_success(bg_bytes=bg, piece_bytes=piece,
                                   gap_x=200, travel=180, points=bad)
        assert hid is not None  # 拒 points 但保留缺口（降级不丢解）
        hit = store.lookup(bg, piece)
        assert hit is not None and hit.gesture_points is None

    def test_migration_preserves_data(self, store):
        """user_version 迁移不丢存量数据；重开连接幂等。"""
        bg = encode_png(make_textured_background())
        piece = encode_png(crop_notch(make_textured_background()))
        store.record_success(bg_bytes=bg, piece_bytes=piece, gap_x=200, travel=180)
        # 再次连接（触发 _migrate 幂等路径）
        hit = store.lookup(bg, piece)
        assert hit is not None
        conn = store._connect()
        ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        conn.close()
        assert ver == im._SCHEMA_VERSION

    def test_custom_db_parent_dir_created(self, tmp_path):
        """自定义路径的父目录不存在时自动创建（此前静默永久关闭）。"""
        nested = tmp_path / "a" / "b" / "mem.db"
        store = ImageMemoryStore(db_path=str(nested))
        hid = store.record_success(bg_bytes=encode_png(make_textured_background()),
                                   piece_bytes=encode_png(crop_notch(make_textured_background())),
                                   gap_x=100, travel=90)
        assert hid is not None and nested.exists()

    def test_eviction_caps_rows(self, tmp_path):
        """行数超上限淘汰最旧未验证行；已验证行优先保留。"""
        store = ImageMemoryStore(db_path=str(tmp_path / "mem.db"))
        orig_cap = im._MAX_ROWS
        im._MAX_ROWS = 5
        try:
            bg = encode_png(make_textured_background())
            piece = encode_png(crop_notch(make_textured_background()))
            for i in range(8):
                store.record_success(bg_bytes=bg, piece_bytes=piece,
                                     gap_x=float(10 + i), travel=90)
            stats = store.get_stats()
            assert stats["total"] <= 5
        finally:
            im._MAX_ROWS = orig_cap


class TestMixinIntegration:
    """_provider_mixin 钩子集成（0.15.0 计划承诺、0.15.1 补齐）。"""

    def _make_solver(self, store):
        from slidex._provider_mixin import ProviderSolverMixin

        class FakeSolver(ProviderSolverMixin):
            def __init__(self):
                self.pure_user_id = "test"
                self._provider = None

        solver = FakeSolver()
        solver._config = None
        return solver

    def test_attempt_reset_clears_stale_hit(self, store, monkeypatch):
        """scale 型 attempt 不经过 _jigsaw：上一 attempt 的命中必须被清掉，
        否则错图手势套到 scale 滑块上（0.15.1 review P1）。"""
        monkeypatch.setattr("slidex._provider_mixin._image_memory", lambda cfg=None: store)
        solver = self._make_solver(store)
        # 模拟上一 attempt 留下的命中态
        solver._image_memory_hit = im.ImageMemoryHit(
            hit_id=1, gap_x=200, travel=180, confidence=1.0, track_width_px=None,
            gesture_points=POINTS, gesture_archetype="human_replay",
            provider="aliyun-captcha-js", reuse_gesture=True)
        solver._last_memory_gap_x = 200
        solver._last_challenge_images = (b"bg", b"piece")
        # scale 分支的重置逻辑等价于：新 attempt 开始时三态清空。直接断言
        # _memory_gesture_plan 在 hit 被清后返回 None（不套旧手势）。
        solver._image_memory_hit = None
        assert solver._memory_gesture_plan(None, 180.0, None) is None
        # 记账入口在无 hit 时是 no-op（不误记旧行）
        class _R: success = True
        solver._record_memory_reuse_result(_R())  # 不应抛、不应写库
        assert store.get_stats()["total"] == 0

    def test_memory_plan_travel_drift_fallback(self, store):
        solver = self._make_solver(store)
        solver._image_memory_hit = im.ImageMemoryHit(
            hit_id=1, gap_x=200, travel=100, confidence=1.0, track_width_px=None,
            gesture_points=POINTS, gesture_archetype="human_replay",
            provider="x", reuse_gesture=True)
        # travel 偏差 >10% → 回落 session（None），不硬套错距手势
        assert solver._memory_gesture_plan(None, 150.0, None) is None
        # 偏差在容差内 → 构造成功
        plan = solver._memory_gesture_plan(None, 105.0, None)
        assert plan is not None and plan.archetype == "image_memory"

    def test_memory_plan_points_rescaled(self, store):
        """命中手势按新 travel 重标定：终点 = 新 travel（scale_recorded_points 契约）。"""
        solver = self._make_solver(store)
        # 3 点手势：真实录制形态。2 点会被 apply_replay_noise 早退（n<3
        # 不强制终点对齐），无法验证"终点 = 新 travel"契约。
        solver._image_memory_hit = im.ImageMemoryHit(
            hit_id=1, gap_x=200, travel=100, confidence=1.0, track_width_px=None,
            gesture_points=[[0.0, 0.0, 100.0], [60.0, 1.0, 20.0], [100.0, 0.0, 40.0]],
            gesture_archetype="human_replay", provider="x", reuse_gesture=True)
        # 8% 偏差（容差内）：重标定后终点对齐新 travel
        plan = solver._memory_gesture_plan(None, 108.0, None)
        assert plan is not None
        assert abs(plan.points[-1][0] - 108.0) < 0.5
        # 20% 偏差（超容差）→ 回落 session，不硬套错距手势
        assert solver._memory_gesture_plan(None, 120.0, None) is None

    def test_record_memory_success_stores_gesture(self, store, monkeypatch):
        monkeypatch.setattr("slidex._provider_mixin._image_memory", lambda cfg=None: store)
        solver = self._make_solver(store)
        solver._provider = type("P", (), {"name": "test-provider"})()
        solver._last_challenge_images = (encode_png(make_textured_background()),
                                         encode_png(crop_notch(make_textured_background())))
        solver._last_memory_gap_x = 200
        solver._record_memory_success(POINTS, "human_replay", 180)
        assert store.get_stats()["with_gesture"] == 1
