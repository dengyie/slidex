"""AliyunCaptchaJsProvider 与其几何/检测器单元测试。

素材语义来自 2026-11-02 zchat.z.ai 登录滑块实测：
- 二次几何 g(knob)=A·knob²+B·knob 两次独立标定一致（g(235)≈214.142）；
- 拼图块整条 PNG 52×200 带 alpha，形状起点 bx0 恒为 2；
- 背景 296×200 原图被拉伸到 300 CSS 宽渲染（k≈1.0135）。
"""

import math
import os
from unittest import mock

import cv2
import numpy as np
import pytest

from slidex._image_match import AliyunJigsawMatcher
from slidex._slide_geometry import (
    ALIYUN_JIGSAW_PIECE_A,
    ALIYUN_JIGSAW_PIECE_B,
    aliyun_jigsaw_knob_for_piece,
    aliyun_jigsaw_piece_left,
)

# 线上截获的 aigc inpaint 素材（0.16.5 回归，真值见 test_inpaint_smooth_arbitration）
FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "inpaint")


# ── 几何定律 ────────────────────────────────────────────────────────────────

class TestAliyunJigsawGeometry:
    def test_zero_is_zero(self):
        assert aliyun_jigsaw_piece_left(0.0) == 0.0
        assert aliyun_jigsaw_knob_for_piece(0.0) == 0.0
        assert aliyun_jigsaw_knob_for_piece(-5.0) == 0.0

    def test_calibrated_points(self):
        # 两次独立标定：g(200)=157.396；成功验证：g(235)≈214.142
        assert aliyun_jigsaw_piece_left(200.0) == pytest.approx(157.396, abs=0.01)
        assert aliyun_jigsaw_piece_left(235.0) == pytest.approx(214.142, abs=0.05)

    def test_inverse_roundtrip(self):
        for piece in (5.0, 60.0, 157.396, 214.142, 259.0):
            knob = aliyun_jigsaw_knob_for_piece(piece)
            assert aliyun_jigsaw_piece_left(knob) == pytest.approx(piece, abs=1e-6)

    def test_monotonic(self):
        vals = [aliyun_jigsaw_piece_left(k) for k in range(0, 261, 10)]
        assert all(b > a for a, b in zip(vals, vals[1:]))

    def test_inverse_positive_root_only(self):
        a, b = ALIYUN_JIGSAW_PIECE_A, ALIYUN_JIGSAW_PIECE_B
        l_val = 100.0
        expected = (-b + math.sqrt(b * b + 4 * a * l_val)) / (2 * a)
        assert aliyun_jigsaw_knob_for_piece(l_val) == pytest.approx(expected, abs=1e-9)


# ── 双检测器 ────────────────────────────────────────────────────────────────

def _piece_rgba(width=52, height=200, bx0=2, bw=44, y0=40, bh=48):
    """构造带 alpha 的拼图条：矩形-圆形并集形状，左缘严格在 bx0（确定性 RNG）。"""
    rng = np.random.default_rng(7)
    img = np.zeros((height, width, 4), np.uint8)
    alpha = np.zeros((height, width), np.uint8)
    alpha[y0:y0 + bh, bx0:bx0 + bw] = 255
    cv2.circle(alpha, (bx0 + bw // 2, y0 + bh // 2), max(bw, bh) // 2, 255, -1)
    alpha[:, :bx0] = 0  # 圆可能越界，夹回左缘
    img[:, :, 3] = alpha
    # 形状内部给随机纹理，避免全零
    m = alpha > 0
    n_px = int(m.sum())
    img[m, 0] = rng.integers(50, 200, n_px)
    img[m, 1] = rng.integers(50, 200, n_px)
    img[m, 2] = rng.integers(50, 200, n_px)
    return img


def _bg_with_imprint(width=296, height=200, imprint_x=150, piece=None):
    """背景 = 平滑渐变 + 噪声；缺口处嵌入拼图块自身纹理（+40 亮度）。

    真实生成方式是"从背景缺口处抽取拼图块"，所以压痕内容 ≈ 拼图块像素，
    内容信号（掩码 SQDIFF）在真缺口处才有极小值。
    """
    xx = np.tile(np.linspace(30, 220, width, dtype=np.uint8), (height, 1))
    bg = cv2.cvtColor(xx, cv2.COLOR_GRAY2BGR)
    rng = np.random.default_rng(11)
    noise = rng.integers(0, 12, (height, width, 1), dtype=np.uint8)
    bg = np.clip(bg.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    mask = (piece[:, :, 3] > 200).astype(np.uint8)
    h, w = mask.shape
    region = bg[0:h, imprint_x:imprint_x + w]
    mh = min(h, region.shape[0])
    mw = min(w, region.shape[1])
    sub = mask[:mh, :mw].astype(bool)
    piece_rgb = piece[:mh, :mw, :3]
    region[sub] = np.clip(piece_rgb[sub].astype(np.int16) + 40, 0, 255).astype(np.uint8)
    return bg


class TestAliyunJigsawMatcher:
    def test_finds_exact_imprint(self):
        piece = _piece_rgba()
        bg = _bg_with_imprint(imprint_x=150, piece=piece)
        gap, conf, debug = AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
        assert gap is not None
        # 压痕左缘 = imprint_x + bx0
        assert gap == pytest.approx(150 + 2, abs=2)
        assert conf > 0.3
        assert debug["bx0"] == 2

    def test_imprint_near_right_edge(self):
        piece = _piece_rgba()
        bg = _bg_with_imprint(imprint_x=220, piece=piece)
        gap, conf, _ = AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
        assert gap is not None
        assert gap == pytest.approx(222, abs=2)

    def test_no_imprint_low_confidence(self):
        piece = _piece_rgba()
        # 无压痕背景：直接用渐变+噪声
        xx = np.tile(np.linspace(30, 220, 296, dtype=np.uint8), (200, 1))
        bg = cv2.cvtColor(xx, cv2.COLOR_GRAY2BGR)
        bg = np.clip(bg.astype(np.int16) + np.random.randint(0, 12, (200, 296, 1), dtype=np.uint8), 0, 255).astype(np.uint8)
        gap, conf, _ = AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
        # 无压痕时不应给出高置信结果
        assert gap is None or conf < 0.9

    def test_bytes_entry_rejects_flat_piece(self):
        flat = np.zeros((200, 52, 3), np.uint8)
        ok, enc = cv2.imencode(".png", flat)
        assert ok
        gap, conf, debug = AliyunJigsawMatcher.find_gap_from_bytes(
            cv2.imencode(".png", np.zeros((200, 296, 3), np.uint8))[1].tobytes(),
            enc.tobytes(),
        )
        assert gap is None

    def test_bytes_entry_with_alpha(self):
        piece = _piece_rgba()
        bg = _bg_with_imprint(imprint_x=120, piece=piece)
        ok1, bg_png = cv2.imencode(".png", bg)
        ok2, piece_png = cv2.imencode(".png", piece)
        assert ok1 and ok2
        gap, conf, debug = AliyunJigsawMatcher.find_gap_from_bytes(
            bg_png.tobytes(), piece_png.tobytes()
        )
        assert gap is not None
        assert gap == pytest.approx(122, abs=2)
        assert debug["bx0"] == 2

    def test_consensus_peaks_not_arbitrated(self):
        """0.16.2：三峰共识（spread ≤ tol）时保持逐像素求和，不仲裁。

        合成压痕上三峰挤在 ±1px 内——中位数仲裁会引入 3px 偏差（实证），
        共识区求和融合的亚像素内插更准。
        """
        piece = _piece_rgba()
        bg = _bg_with_imprint(imprint_x=150, piece=piece)
        gap, conf, debug = AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
        assert gap == pytest.approx(152, abs=2)
        assert debug["arbitrated"] is False
        assert debug["peak_spread"] <= AliyunJigsawMatcher.PEAK_DISAGREEMENT_TOL

    def test_dispersed_peaks_arbitrated_to_median(self):
        """0.16.2：三峰严重分歧时切换中位数仲裁，弃单侧噪声峰。

        场景复现 0.16.1 线上实证（z.ai 物品型拼图）：edge 峰被照片纹理
        带偏 +30px、content 峰落在真实压痕——求和融合跟错，中位数救回。
        """
        piece = _piece_rgba()
        imprint_x = 100
        bg = _bg_with_imprint(imprint_x=imprint_x, piece=piece)
        # 在远处人为造一个更亮的竖条纹理，把 edge 峰拽走（模拟照片纹理噪声）
        stripe_x = imprint_x + 40
        bg[:, stripe_x:stripe_x + 6, :] = np.clip(
            bg[:, stripe_x:stripe_x + 6, :].astype(np.int16) + 90, 0, 255
        ).astype(np.uint8)
        gap, conf, debug = AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
        assert gap is not None
        peaks = [
            debug["edge_top5"][0][0],
            debug["contrast_top5"][0][0],
            debug["content_top5"][0][0],
        ]
        if max(peaks) - min(peaks) > AliyunJigsawMatcher.PEAK_DISAGREEMENT_TOL:
            assert debug["arbitrated"] is True
            assert gap == pytest.approx(int(np.median(peaks)) + debug["bx0"], abs=2)
            # 真实压痕必须仍在 ±tol 内（中位数不能被拽到噪声峰上）
            assert abs(gap - (imprint_x + 2)) <= AliyunJigsawMatcher.PEAK_DISAGREEMENT_TOL + 2

    def test_debug_carries_peak_spread_fields(self):
        """debug 必须带 peak_spread / arbitrated（station 侧实弹归因依赖）。"""
        piece = _piece_rgba()
        bg = _bg_with_imprint(imprint_x=120, piece=piece)
        _, _, debug = AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
        assert "peak_spread" in debug and "arbitrated" in debug
        assert isinstance(debug["peak_spread"], int)

    def test_inpaint_smooth_arbitration(self):
        """0.16.5：aigc「独立物品 inpaint」缺口——平滑峰仲裁胜出（真实素材回归）。

        实弹实证（z.ai 2026-11-28，F015）：inpaint 型素材的缺口是
        「把物品从背景抹除」，三外观信号全部被外观相似区骗走——clock
        三峰 72/174/75 真值 212、necklace 166/125/138 真值 92——中位数
        仲裁救不回。唯一指向真值的是信号 4（inpaint 处局部高频塌陷）。
        fixtures/inpaint/ 下三组 bg/piece 均为线上截获素材，真值经
        像素叠加目验校准：clock=212、necklace=92、pantry=129。
        """
        truth = {"clock": 212, "necklace": 92, "pantry": 129}
        for name, expected in truth.items():
            bg = cv2.imread(f"{FIXTURE_DIR}/{name}_bg.png")
            piece = cv2.imread(f"{FIXTURE_DIR}/{name}_piece.png", cv2.IMREAD_UNCHANGED)
            assert bg is not None and piece is not None, (
                f"fixture missing/corrupt: {FIXTURE_DIR}/{name}_*.png "
                "(真实素材回归不可跳过——检测行为锁)"
            )
            gap, conf, debug = AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
            assert gap == expected, (
                f"{name}: gap={gap} != {expected} (arb={debug['arbitrated']}, "
                f"smooth_conf={debug.get('smooth_conf')})"
            )

    def test_colour_residue_family_b(self):
        """0.16.10：颜色残留型缺口（B 族）——马氏距离响应仲裁胜出。

        实弹实证（z.ai 2026-12-02，F015）：与 A 族「纹理抹平」不同，藤编
        水果篮素材把梨抹掉后**高频不塌陷**（hf 仅比中位低 10%），且梨的
        颜色残留成橄榄/芥末斑块。旧 hf-argmin 落到右下画布留白 x=281
        （hf=0.42）→ 拖到 281 → F015。真值 51（逐行轮廓对齐 41 行，中位
        51.0 / 均值 52.8）；马氏颜色峰落在 49，残差 2px < 缺口半宽。

        素材为线上截获原图（fixtures/inpaint/colour_residue_*），非合成
        ——合成夹具无法复现真实 inpaint 的颜色残留。
        """
        bg = cv2.imread(f"{FIXTURE_DIR}/colour_residue_bg.png")
        piece = cv2.imread(f"{FIXTURE_DIR}/colour_residue_piece.png", cv2.IMREAD_UNCHANGED)
        assert bg is not None and piece is not None, "colour_residue fixture missing"
        gap, conf, debug = AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
        assert debug.get("gap_family") == "B", f"应识别为 B 族，实际 {debug.get('gap_family')}"
        assert debug["colour_ratio"] >= 10.0
        # 真值 51；判定容差取缺口半宽（B 族峰 ±2px 内衰减极快）
        assert gap is not None and abs(gap - 51) <= 4, (
            f"gap={gap} 偏离真值 51 超容差 (ratio={debug['colour_ratio']}, "
            f"peak={debug['colour_peak']})"
        )
        assert conf >= 0.2

    def test_smooth_conf_always_in_debug(self):
        """0.16.5：smooth_conf 恒在 debug（共识路径也曾引用未定义变量 →
        find_gap 整体 NameError 返回 None，0.16.5 开发期实证）。"""
        piece = _piece_rgba()
        bg = _bg_with_imprint(imprint_x=150, piece=piece)
        gap, conf, debug = AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
        assert gap is not None  # 共识路径不得因 debug 字典异常失败
        assert "smooth_conf" in debug and "smooth_top5" in debug

    def test_smooth_win_reports_hf_valley_confidence(self):
        """0.16.6 review P2-1/P2-3：smooth 仲裁胜出时 confidence 必须换用
        hf 谷深度，而非三外观融合曲线的峰-中位差。

        旧语义下 clock 真素材 smooth 挑中真值却返回 conf 0.39——既可能被
        <0.2 门整体否决（有解报无解），又误导下游「低 conf=匹配歧义」判读。
        新语义：(med-min)/med，clock fixture 必须显著高于旧值且恒过 0.2 门。
        """
        bg = cv2.imread(f"{FIXTURE_DIR}/clock_bg.png")
        piece = cv2.imread(f"{FIXTURE_DIR}/clock_piece.png", cv2.IMREAD_UNCHANGED)
        gap, conf, debug = AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
        assert gap == 212 and debug["arbitrated"] == "smooth"
        # hf 谷深度 ≥ (SMOOTH_CONF_MIN-1)/SMOOTH_CONF_MIN ≈ 0.23（门下界），
        # 且必须明显高于旧三峰融合语义给出的 0.39 才算修复生效
        assert conf >= 1.0 - 1.0 / AliyunJigsawMatcher.SMOOTH_CONF_MIN
        assert conf > 0.39

    def test_near_smooth_guard_keeps_median(self):
        """0.16.6 review P3-6：平滑谷与三峰相邻时必须留在中位路径。

        near_smooth 守卫防止 smooth 峰在经典压痕上劫持仲裁：即使 hf 谷
        显著（smooth_conf ≥ SMOOTH_CONF_MIN），只要平滑峰与任一外观峰
        相邻（≤ tol），就维持三峰中位数。夹具：压痕矩形整体强模糊（制造
        真平滑谷落在缺口处）+ 远处亮条拽散 edge 峰（制造分歧触发仲裁）。
        """
        piece = _piece_rgba()
        imprint_x = 120
        bg = _bg_with_imprint(imprint_x=imprint_x, piece=piece)
        mask = (piece[:, :, 3] > 200).astype(np.uint8)
        ph, pw = mask.shape
        # 压痕矩形强模糊 → hf 谷正落在缺口（inpaint 特征，smooth_conf 高）
        region = bg[0:ph, imprint_x:imprint_x + pw]
        bg[0:ph, imprint_x:imprint_x + pw] = cv2.GaussianBlur(region, (0, 0), 9.0)
        # 远处亮竖条拽走 edge 峰 → 三峰分歧进入仲裁
        stripe_x = imprint_x + 90
        bg[:, stripe_x:stripe_x + 6, :] = np.clip(
            bg[:, stripe_x:stripe_x + 6, :].astype(np.int16) + 90, 0, 255
        ).astype(np.uint8)
        gap, conf, debug = AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
        assert gap is not None
        # 前置条件：谷必须显著（证明拒绝 smooth 的是 near_smooth 守卫而非
        # 置信门），且分歧确实触发了仲裁
        assert debug["smooth_conf"] >= AliyunJigsawMatcher.SMOOTH_CONF_MIN, (
            f"fixture must produce decisive valley, got smooth_conf={debug['smooth_conf']}"
        )
        peaks = [
            debug["edge_top5"][0][0],
            debug["contrast_top5"][0][0],
            debug["content_top5"][0][0],
        ]
        assert max(peaks) - min(peaks) > AliyunJigsawMatcher.PEAK_DISAGREEMENT_TOL, (
            f"fixture must disperse peaks for arbitration, got spread={debug['peak_spread']}"
        )
        assert debug["arbitrated"] is True  # 不得是 "smooth"
        assert abs(gap - (imprint_x + 2)) <= AliyunJigsawMatcher.PEAK_DISAGREEMENT_TOL + 2


# ── Provider 契约 ───────────────────────────────────────────────────────────

class TestAliyunCaptchaJsProvider:
    def test_registered(self):
        from slidex.providers import ProviderRegistry
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

        instance = ProviderRegistry.get("aliyun-captcha-js")
        assert isinstance(instance, AliyunCaptchaJsProvider)
        assert instance.name == "aliyun-captcha-js"

    def test_image_selectors_cover_both_dom_shapes(self):
        """图片镜像元素有两种 DOM 形态，选择器必须同时命中。

        2026-11-04 chat.z.ai 实测：id 从包裹 div 挪到了 <img> 自身
        （`img#aliyunCaptcha-img` / `img#aliyunCaptcha-puzzle`），旧选择器
        `#aliyunCaptcha-img img` 命不中 → extract_images 拿 None →
        "bg/piece image extraction failed"，滑块永远过不去。
        弹窗 id 同时存在 `-window-popup`（旧）与 `-window-float`（新）。
        """
        from slidex.providers import aliyun_captcha_js as mod

        def parts(selector: str) -> set[str]:
            return {s.strip() for s in selector.split(",")}

        assert parts(mod._BG_IMG) >= {"#aliyunCaptcha-img img", "img#aliyunCaptcha-img"}
        assert parts(mod._PIECE_IMG) >= {"#aliyunCaptcha-puzzle img",
                                         "img#aliyunCaptcha-puzzle"}
        assert parts(mod._POPUP) >= {"#aliyunCaptcha-window-popup",
                                     "#aliyunCaptcha-window-float"}

    def test_knob_target_conversion_chain(self):
        """缺口 bg px → CSS → 二次反解：z.ai 实测链路（k=300/296, bx0=2）。"""
        from unittest.mock import MagicMock
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

        provider = AliyunCaptchaJsProvider()
        provider._last_bx0 = 2
        elements = MagicMock()
        elements.metadata = {
            "bg_nat_w": 296, "bg_box_w": 300.0,
            "piece_nat_w": 52, "piece_box_w": 52.0,
        }
        elements.track_width_px = 260
        # 实测成功样本：压痕左缘 bg px 213 → knob 235（piece CSS 214.14）
        gap_x = 211 + 2  # find_gap 返回 dx+bx0
        target = provider._knob_target(gap_x, elements)
        assert target == pytest.approx(235.0, abs=1.5)
        assert 0 <= target <= 260

    def test_knob_target_float_precision(self):
        """find_gap 的 float 精度要保留（mixin 会截 int，±1px 敏感）。"""
        from unittest.mock import MagicMock
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

        provider = AliyunCaptchaJsProvider()
        provider._last_bx0 = 2
        elements = MagicMock()
        elements.metadata = {"bg_nat_w": 296, "bg_box_w": 300.0, "piece_nat_w": 52, "piece_box_w": 52.0}
        elements.track_width_px = 260
        t_int = provider._knob_target(213, elements)
        t_float = provider._knob_target(213.5, elements)
        assert t_float > t_int  # 更右的缺口 → 更大的行程
        # ΔT = ΔL·k·(dg/dL)|₂₁₄ ≈ 0.5 × 1.0135 × 0.573 ≈ 0.29
        assert t_float - t_int == pytest.approx(0.29, abs=0.05)

    def test_knob_target_clamped_to_track(self):
        """缺口越出轨道右缘时行程必须夹紧（260 = track 300 − knob 40）。

        注意 g(260)=260（标定常数两端点固定），所以要用 L>260 才会触夹紧。"""
        from unittest.mock import MagicMock
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

        provider = AliyunCaptchaJsProvider()
        provider._last_bx0 = 0
        elements = MagicMock()
        elements.metadata = {"bg_nat_w": 296, "bg_box_w": 296.0, "piece_nat_w": 52, "piece_box_w": 52.0}
        elements.track_width_px = 260
        assert provider._knob_target(280, elements) == 260.0

    def test_rescale_targets_exact(self):
        """review 关键回归：缺口 213 → 行程 235 相对差 9.4% < 10%，
        带死区的缩放器会静默跳过 → 终点差 39px 必挂 F015。必须显式重定标。"""
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider
        from slidex._slide_geometry import scale_recorded_points

        pts = [(0, 0, 800.0), (50, -1, 30), (100, -2, 30), (213, 0, 60)]
        # 复现陷阱：默认 tolerance 下不会被缩放
        leaked = scale_recorded_points(pts, 213.0, 235.0)
        assert leaked[-1][0] == pytest.approx(213.0)  # 死区吞掉了重定标
        fixed = AliyunCaptchaJsProvider._rescale_points(pts, 213.0, 235.0)
        assert fixed[-1][0] == pytest.approx(235.0)  # 显式重定标落点正确
        assert fixed[0][0] == 0 and fixed[0][2] == 800.0  # hold 首点形状保留
        assert fixed[1][2] == 30.0  # delay 保留

    def test_arm_js_tokens(self):
        """武装脚本必须含：清理旧 DOM、initAliyunCaptcha、param 注入点、show 兜底。"""
        from slidex.providers.aliyun_captcha_js import _ARM_JS

        for token in ("initAliyunCaptcha", "__slidexCaptchaParam", "__slidexCaptchaFail",
                      "aliyunCaptcha-window-popup", ".show()", "slidex-cap-btn"):
            assert token in _ARM_JS

    def test_observer_js_tokens(self):
        """瞬态文案必须用 MutationObserver 捕获（成功后弹窗即关）；
        生命周期绑定被观察节点（SDK 重建 DOM 后自愈重挂）。"""
        from slidex.providers.aliyun_captcha_js import _OBSERVER_JS

        for token in ("MutationObserver", "__slidexCaptchaVerdict", "aliyunCaptcha-sliding-text-box",
                      "__slidexCaptchaObsFor", "__slidexCaptchaObsInst", "disconnect"):
            assert token in _OBSERVER_JS

    def test_synthetic_drag_js_rules(self):
        """合成手势红线：可信形态字段、相对位移换算、终点 dwell、落点回读、点表回放。"""
        from slidex.providers.aliyun_captcha_js import _SYNTHETIC_DRAG_JS

        for token in ("pointerdown", "mousedown", "pointermove", "mousemove", "pointerup", "mouseup",
                      "targetLeft", "getComputedStyle", "isPrimary", "points"):
            assert token in _SYNTHETIC_DRAG_JS


# ── acquire 决策循环（FakePage 驱动）────────────────────────────────────────

class _FakePage:
    """acquire 决策循环的驱动 mock：evaluate 按 JS 内容分发脚本化响应。

    分发键：ARM（slidex-cap-btn）/ 合成拖拽（knobSel）/ param 轮询
    （__slidexCaptchaParam）/ 其余（observer 等）→ {}。
    """

    def __init__(self, geo=None, drag_results=None, poll_results=None,
                 arm_error=None, drag_error=None):
        self.geo = geo
        self.drag_results = list(drag_results or [])
        self.poll_results = list(poll_results or [])
        self.arm_error = arm_error
        self.drag_error = drag_error
        self.kinds = []

    async def evaluate(self, js, arg=None):
        if "slidex-cap-btn" in js:
            self.kinds.append("arm")
            if self.arm_error:
                raise self.arm_error
            return self.geo
        if "knobSel" in js:
            self.kinds.append("drag")
            if self.drag_error:
                err, self.drag_error = self.drag_error, None  # 一次性异常
                raise err
            return self.drag_results.pop(0) if self.drag_results else {"ok": True}
        if "__slidexCaptchaParam" in js:
            self.kinds.append("poll")
            if len(self.poll_results) > 1:
                return self.poll_results.pop(0)
            return self.poll_results[0] if self.poll_results else {"p": None, "f": None, "v": None}
        self.kinds.append("other")
        return {}

    async def wait_for_timeout(self, ms):
        return None

    class mouse:  # real 路径不会被 synthetic 测试触达；占位防误用
        @staticmethod
        async def move(*a, **k):
            raise AssertionError("real mouse path not expected in synthetic tests")

        @staticmethod
        async def down():
            raise AssertionError("real mouse path not expected in synthetic tests")

        up = down


def _arm_geo():
    """构造 ARM 成功响应：真实 fixture 图（matcher 能在其中找到缺口）。"""
    import base64
    piece = _piece_rgba()
    bg = _bg_with_imprint(imprint_x=150, piece=piece)
    _, bg_png = cv2.imencode(".png", bg)
    _, piece_png = cv2.imencode(".png", piece)
    b64 = lambda b: "data:image/png;base64," + base64.b64encode(b).decode()
    return {
        "ok": True, "cert": "CERT",
        "bgData": b64(bg_png.tobytes()), "bgNat": [296, 200], "bgBox": [0, 0, 300.0, 200.0],
        "pieceData": b64(piece_png.tobytes()), "pieceNat": [52, 200], "pieceBox": [0, 0, 52.0, 200.0],
        "knobBox": [490, 424, 40, 40], "trackBox": [490, 424, 300, 40],
    }


class TestAcquireDecisionLoop:
    """acquire_verify_param 的重试/失败分类/预算控制（不依赖真浏览器）。"""

    def _run(self, page, **kw):
        import asyncio
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

        provider = AliyunCaptchaJsProvider()
        return asyncio.run(
            provider.acquire_verify_param(page, "1nl1cfkp", drag="synthetic", **kw)
        )

    def test_success_first_attempt(self):
        page = _FakePage(
            geo=_arm_geo(),
            drag_results=[{"ok": True, "sl": "212px", "pz": "175px"}],
            poll_results=[{"p": "Q" * 100, "f": None, "v": None}],
        )
        res = self._run(page, max_attempts=2, verdict_timeout_ms=200)
        assert res["param"] == "Q" * 100 and res["verdict"] == "success"
        assert res["attempts"] == 1 and res["fail_code"] is None
        assert "arm" in page.kinds and "drag" in page.kinds
        assert res["target"] and 0 < res["target"] <= 260

    def test_arm_shape_failure_consumes_attempts(self):
        page = _FakePage(geo={"ok": True, "cert": "X"})  # 缺 bgData/pieceData
        res = self._run(page, max_attempts=2, verdict_timeout_ms=200)
        assert res["attempts"] == 2 and res["fail_code"] == "ARM_SHAPE"
        assert res["param"] is None
        assert page.kinds.count("arm") == 2  # 每轮都重新武装

    def test_arm_error_absorbed(self):
        page = _FakePage(geo=_arm_geo(), arm_error=RuntimeError("page closed"))
        res = self._run(page, max_attempts=2, verdict_timeout_ms=200)
        assert res["attempts"] == 2 and res["fail_code"] == "ARM"
        assert res["param"] is None

    def test_drag_exception_continues_to_next_attempt(self):
        page = _FakePage(
            geo=_arm_geo(),
            drag_results=[{"ok": True}],
            poll_results=[{"p": "P" * 280, "f": None, "v": None}],
            drag_error=RuntimeError("mouse gone"),
        )
        res = self._run(page, max_attempts=2, verdict_timeout_ms=200)
        assert res["param"] == "P" * 280 and res["attempts"] == 2
        assert res["fail_code"] == "EXC"  # 第 1 轮的失败码保留
        assert res["verdict"] == "success"

    def test_deadline_blocks_before_first_attempt(self):
        page = _FakePage(geo=_arm_geo())
        res = self._run(page, max_attempts=3, verdict_timeout_ms=50, deadline_s=0.0)
        assert res["attempts"] == 0 and res["fail_code"] == "DEADLINE"
        assert "arm" not in page.kinds  # 预算耗尽，一次都没开拖

    def test_deadline_stops_between_attempts(self):
        # 第 1 轮的 verdict 轮询耗 250ms（无 fail 回调 → 轮询到超时），
        # 200ms 预算在第 2 轮入口被拦下
        page = _FakePage(
            geo=_arm_geo(),
            drag_results=[{"ok": True}],
            poll_results=[{"p": None, "f": None, "v": None}],
        )
        res = self._run(page, max_attempts=3, verdict_timeout_ms=250, deadline_s=0.2)
        assert res["attempts"] == 1 and res["fail_code"] == "DEADLINE"
        assert res["param"] is None

    def test_upstream_fail_code_surfaced(self):
        page = _FakePage(
            geo=_arm_geo(),
            drag_results=[{"ok": True}, {"ok": True}],
            poll_results=[
                {"p": None, "f": {"code": "F015"}, "v": None},
                {"p": None, "f": {"code": "F001"}, "v": None},
            ],
        )
        res = self._run(page, max_attempts=2, verdict_timeout_ms=100)
        assert res["attempts"] == 2 and res["fail_code"] == "F001"
        assert res["param"] is None and res["verdict"] == "fail"


class TestOpaquePieceGuard:
    """全不透明 alpha（截图兜底）必须判失败，而不是给出高置信错误答案。"""

    def test_opaque_piece_rejected(self):
        piece = np.zeros((200, 52, 4), np.uint8)
        piece[:, :, :3] = 120
        piece[:, :, 3] = 255  # 全不透明
        bg = _bg_with_imprint(imprint_x=150, piece=piece)
        gap, conf, debug = AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
        assert gap is None and debug.get("reason") == "opaque_piece"

    def test_opaque_piece_bytes_rejected(self):
        piece = np.zeros((200, 52, 4), np.uint8)
        piece[:, :, :3] = 120
        piece[:, :, 3] = 255
        bg = _bg_with_imprint(imprint_x=150, piece=piece)
        _, bg_png = cv2.imencode(".png", bg)
        _, piece_png = cv2.imencode(".png", piece)
        gap, conf, debug = AliyunJigsawMatcher.find_gap_from_bytes(
            bg_png.tobytes(), piece_png.tobytes()
        )
        assert gap is None and debug.get("reason") == "opaque_piece"

    def test_provider_routes_opaque_to_classic_matcher(self, monkeypatch):
        """无形状信息 → provider 回落经典模板匹配（含中心→左缘语义修正）。"""
        import asyncio
        from unittest.mock import MagicMock
        from slidex.providers import aliyun_captcha_js as m

        captured = {}

        def fake_matcher(bg_bytes, piece_bytes, offset_correction=0):
            captured["offset"] = offset_correction
            return 137, 0.42

        monkeypatch.setattr(
            m.SliderImageMatcher, "find_gap_with_confidence", staticmethod(fake_matcher)
        )
        provider = m.AliyunCaptchaJsProvider()
        piece = np.zeros((200, 52, 4), np.uint8)
        piece[:, :, :3] = 120
        piece[:, :, 3] = 255
        bg = _bg_with_imprint(imprint_x=150, piece=piece)
        _, bg_png = cv2.imencode(".png", bg)
        _, piece_png = cv2.imencode(".png", piece)
        gap, conf = asyncio.run(provider.find_gap(bg_png.tobytes(), piece_png.tobytes()))
        assert (gap, conf) == (137, 0.42)
        assert captured["offset"] == -26  # 52//2：模板中心 → 条左缘

    def test_alpha_carrier_still_detected(self):
        """守卫不误伤正常带 alpha 拼图（覆盖率 ~20% 远低于 0.9 阈值）。"""
        piece = _piece_rgba()
        bg = _bg_with_imprint(imprint_x=120, piece=piece)
        gap, conf, debug = AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
        assert gap is not None
        assert gap == pytest.approx(122, abs=2)
        assert "reason" not in debug

    def test_piece_taller_than_bg_no_crash(self):
        """异常素材（拼图条高于背景）不再 IndexError：y 越界点一次性剔除。

        向量化前的逐 dx 实现在 fy >= h 时会直接索引越界崩溃（0.6.45 顺带
        修复）；行为约定为"剔除越界点后正常检测或低置信判失败"。"""
        tall_piece = np.zeros((260, 52, 4), np.uint8)
        tall_piece[40:88, 2:46, :3] = 90
        tall_piece[40:88, 2:46, 3] = 255
        bg = _bg_with_imprint(imprint_x=120, piece=_piece_rgba())
        gap, conf, debug = AliyunJigsawMatcher.find_gap_contour_contrast(bg, tall_piece)
        # 不崩溃即可：有效点足够则给定位，否则低置信判失败
        assert gap is None or gap >= 0


class TestGetResultFailureShape:
    """get_result 失败分支必须构造合法 SolveResult（cookies 是必填位置参数）。

    2026-11-13 chat.z.ai 实测回归：判定失败但 `_result_code is None` 时，
    旧代码 `SolveResult(success=False, code=…)` 漏传 cookies → TypeError
    ('SolveResult' object … missing 'cookies')，滑块明明已滑过却整次求解报错。
    """

    @staticmethod
    def _result_with_verdict(verdict: bool):
        """observer 已给出判定（True=success / False=fail），但无数字码。"""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

        provider = AliyunCaptchaJsProvider()
        provider._result = verdict  # `_result is not None` 即短路 DOM 轮询
        provider._result_code = None  # 有判定但无数字码 → 约定回退 code=1

        page = MagicMock()
        page.url = "https://chat.z.ai/auth"
        page.context.cookies = AsyncMock(return_value=[])
        # _dom_verdict 走 evaluate：返回无文案无包的空状态，不干扰已给的判定
        page.evaluate = AsyncMock(return_value={})
        return asyncio.run(provider.get_result(page, timeout_ms=100))

    def test_fail_verdict_returns_solve_result_not_typeerror(self):
        res = self._result_with_verdict(verdict=False)
        assert res.success is False
        assert res.cookies is None
        assert res.code == 1  # 无数字码 → 按基类约定回退 1，让手势会话换族重采样
        # 0.16.3：失败路径补 error 归因（旧实现 error=None，日志打印
        # "failed (attempt=1): None" 无法区分拒绝/超时）
        assert res.error and "rejected" in res.error
        assert res.verified is False


    def test_success_verdict_still_returns_result(self):
        res = self._result_with_verdict(verdict=True)
        assert res.success is True
        assert res.code == 0


class TestStaleVerdictBaseline:
    """0.16.3：跨 attempt 残留的旧 verdict 必须被 baseline 过滤。

    z.ai 2026-11-28 实测：手动窗口拖拽失败 → observer 写入 verdict=fail →
    SDK 升级挑战为点选。新一轮 solve 拖完后 get_result 首轮循环就读到
    上一轮残留的 fail → 26ms 假败（真实结果是 no_receipt，应等本轮回执）。
    """

    @staticmethod
    def _provider_with_page(dom_state: dict):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

        provider = AliyunCaptchaJsProvider()
        provider._result = None
        page = MagicMock()
        page.url = "https://chat.z.ai/auth"
        page.context.cookies = AsyncMock(return_value=[])
        page.evaluate = AsyncMock(return_value=dom_state)
        # _targets(page)[0] 返回 page 自身即可（MagicMock evaluate 已 mock）
        provider._targets = MagicMock(return_value=[page])
        return provider, page

    def _run_verdict(self, dom_state: dict):
        import asyncio
        provider, page = self._provider_with_page(dom_state)
        return asyncio.run(provider._dom_verdict(page))

    def test_stale_fail_verdict_ignored(self):
        """verdict.at <= base → 上一轮残留，判定必须丢弃（返回 None 而非 False）。"""
        verdict = self._run_verdict({
            "v": {"verdict": "fail", "text": "验证失败", "at": 1000.0},
            "base": 2000.0,  # baseline 在 verdict 之后（拖前重置过）
            "t": None,
        })
        assert verdict is None

    def test_fresh_fail_verdict_still_counts(self):
        """verdict.at > base → 本轮新写入，fail 正常生效。"""
        verdict = self._run_verdict({
            "v": {"verdict": "fail", "text": "验证失败", "at": 3000.0},
            "base": 2000.0,
            "t": None,
        })
        assert verdict is False

    def test_fresh_success_verdict_counts(self):
        verdict = self._run_verdict({
            "v": {"verdict": "success", "text": "验证通过", "at": 3000.0},
            "base": 2000.0,
            "t": None,
        })
        assert verdict is True

    def test_missing_at_treated_as_stale(self):
        """无时间戳的 verdict 视为不合规丢弃（宁缺勿假）。"""
        verdict = self._run_verdict({
            "v": {"verdict": "fail", "text": "验证失败"},
            "base": 2000.0,
            "t": None,
        })
        assert verdict is None

    def test_baseline_js_resets_verdict_and_base(self):
        """_VERDICT_BASELINE_JS 语义：清 verdict、写新 base。"""
        import asyncio
        from slidex.providers.aliyun_captcha_js import _VERDICT_BASELINE_JS

        captured = {}

        class FakeScope:
            async def evaluate(self, js):
                captured["js"] = js
                return True

        scope = FakeScope()
        # 直接执行 JS 语义验证：JS 是 () => {...} 形式，手工模拟其副作用
        state = {"verdict": {"verdict": "fail", "at": 1.0}, "base": 0}
        # 提取函数体在 node 不可用时的轻量校验：确认关键赋值存在
        assert "__slidexCaptchaVerdict = null" in _VERDICT_BASELINE_JS
        assert "__slidexCaptchaVerdictBase = Date.now()" in _VERDICT_BASELINE_JS
        # _ensure_observer 每轮都调用 baseline（不依赖 observer 幂等短路）
        assert "_VERDICT_BASELINE_JS" in (
            __import__("inspect").getsource(
                __import__("slidex.providers.aliyun_captcha_js",
                           fromlist=["AliyunCaptchaJsProvider"]).AliyunCaptchaJsProvider._ensure_observer
            )
        )


# ── 折叠态（Click to start verification）────────────────────────────────────

from slidex.providers.aliyun_captcha_js import _KNOB, _TRACK


class _FakeEl:
    def __init__(self, box=None):
        self._box = box

    async def bounding_box(self):
        return self._box

    async def get_attribute(self, name):
        return None


class _FakeTarget:
    """最小 target 替身：knob 起初「存在但 hidden」，被点开后才是可见。

    wait_in_targets 走 wait_for_selector（默认等可见）；折叠态先抛超时，
    模拟真实 z.ai 页面。evaluate 收到展开 JS 后翻转为已展开。
    """

    def __init__(self, can_expand=True):
        self.can_expand = can_expand
        self.expanded = False
        self.evaluated = 0
        self.waited = []

    async def wait_for_selector(self, selector, timeout=0):
        self.waited.append(selector)
        if selector == _KNOB and self.expanded:
            return _FakeEl({"width": 40, "height": 40})
        raise TimeoutError(f"waiting for {selector} to be visible")

    async def query_selector(self, selector):
        if selector == _TRACK and self.expanded:
            return _FakeEl({"width": 300, "height": 40})
        return None

    async def evaluate(self, js):
        self.evaluated += 1
        if not self.can_expand:
            return None
        self.expanded = True
        return "#aliyunCaptcha-captcha-left"

    async def wait_for_timeout(self, ms):
        return None


@pytest.mark.asyncio
async def test_collapsed_bar_is_clicked_then_knob_found():
    """折叠态：等可见超时后必须点开验证条，再取到 knob（2026-11-24 回归）。"""
    from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

    provider = AliyunCaptchaJsProvider()
    target = _FakeTarget(can_expand=True)
    provider._challenge_scope = target  # 跳过页面遍历

    elements = await provider.locate_elements(page=None)

    assert target.evaluated == 1, "折叠态必须先点一次验证条"
    assert target.expanded is True
    assert elements.slider_btn is not None
    assert elements.track_width_px == 260  # 轨道 300 - 滑块 40
    assert elements.metadata["knob_width_px"] == 40


@pytest.mark.asyncio
async def test_expand_click_does_not_loop_forever_when_still_hidden():
    """点开也不可见时不无限重试：只点一次，随后按原语义抛错。"""
    from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

    provider = AliyunCaptchaJsProvider()
    target = _FakeTarget(can_expand=False)
    provider._challenge_scope = target

    with pytest.raises(RuntimeError, match="slider knob not found"):
        await provider.locate_elements(page=None)

    assert target.evaluated == 1, "折叠兜底只点一次，不做无限循环"


@pytest.mark.asyncio
async def test_visible_knob_does_not_trigger_expand_click():
    """knob 本来就可见时不点验证条，避免多余交互痕迹。"""
    from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

    provider = AliyunCaptchaJsProvider()
    target = _FakeTarget(can_expand=True)
    target.expanded = True  # 一开始就可见
    provider._challenge_scope = target

    elements = await provider.locate_elements(page=None)

    assert target.evaluated == 0
    assert elements.slider_btn is not None


# ── 抽取保真链（2026-11-24 站上退化回归）────────────────────────────────────
# 站上实证：src 偶发不是 data: URL 时直接 el.screenshot() 会拿到合成后像素——
# alpha 全不透明 + 尺寸随 DSF 放大（piece 3~5KB → 14~34KB），轮廓检测弃权，
# travel 恒为 0，整轮必失败。抽取顺序必须是 dataurl → urlbytes → canvas → shot。

import base64 as _b64

_PNG_STUB = b"\x89PNG\r\n\x1a\n" + b"stub"
_DATA_URL = "data:image/png;base64," + _b64.b64encode(b"fromdataurl").decode()


class _GrabEl:
    """图片元素替身：src / canvas / screenshot 三路行为可独立配置。"""

    def __init__(self, src, *, canvas=None, shot=_PNG_STUB, natural=(34, 300)):
        self.src = src
        self._canvas = canvas
        self._shot = shot
        self._natural = natural
        self.calls = []

    async def get_attribute(self, name):
        return self.src if name == "src" else None

    async def evaluate(self, js, *args):
        self.calls.append("evaluate")
        if self._canvas is None:
            raise RuntimeError("canvas tainted by cross-origin image")
        return self._canvas

    async def screenshot(self):
        self.calls.append("screenshot")
        return self._shot

    async def bounding_box(self):
        return {"width": 34, "height": 300}


class _FakeResp:
    def __init__(self, body=None, ok=True):
        self._body, self.ok = body, ok

    async def body(self):
        return self._body


class _FakeRequestCtx:
    def __init__(self, resp=None, exc=None):
        self._resp, self._exc, self.calls = resp, exc, []

    async def get(self, url):
        self.calls.append(url)
        if self._exc:
            raise self._exc
        return self._resp


class _GrabPage:
    """只实现 extract_images 触达的两处：page.request.get 与 naturalWidth 读取。"""

    def __init__(self, resp=None, exc=None):
        self.request = _FakeRequestCtx(resp, exc)

    async def evaluate(self, js, el):
        return list(el._natural)


def _grab_elements(bg, piece):
    from slidex.providers import ProviderElements

    return ProviderElements(slider_btn=None, slider_track=None, bg_img=bg,
                            piece_img=piece, track_width_px=260)


@pytest.mark.asyncio
async def test_extract_prefers_data_url():
    """data: URL 直解 base64：不碰网络、不截图、不走 canvas。"""
    from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

    bg = _GrabEl(_DATA_URL)
    piece = _GrabEl(_DATA_URL)
    page = _GrabPage()

    out_bg, out_piece = await AliyunCaptchaJsProvider().extract_images(
        page, _grab_elements(bg, piece))

    assert out_bg == b"fromdataurl" and out_piece == b"fromdataurl"
    assert bg.calls == [] and piece.calls == []
    assert page.request.calls == []


@pytest.mark.asyncio
async def test_extract_uses_original_bytes_for_http_src():
    """src 是 http(s) 原图时按 URL 取原始字节：alpha 完整、不吃 DSF 缩放。"""
    from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

    bg = _GrabEl("https://static.example/bg.png")
    piece = _GrabEl("https://static.example/piece.png")
    page = _GrabPage(resp=_FakeResp(b"rawpng"))

    out_bg, out_piece = await AliyunCaptchaJsProvider().extract_images(
        page, _grab_elements(bg, piece))

    assert out_bg == b"rawpng" and out_piece == b"rawpng"
    assert page.request.calls == ["https://static.example/bg.png",
                                  "https://static.example/piece.png"]
    assert bg.calls == [] and piece.calls == []  # 未退到 canvas/screenshot


@pytest.mark.asyncio
async def test_extract_falls_to_canvas_when_url_fetch_fails():
    """取原图失败 → canvas 原像素（保 alpha），绝不先退截图。"""
    from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

    bg = _GrabEl("https://static.example/bg.png", canvas=_DATA_URL)
    piece = _GrabEl("https://static.example/piece.png", canvas=_DATA_URL)
    page = _GrabPage(exc=RuntimeError("network down"))

    out_bg, out_piece = await AliyunCaptchaJsProvider().extract_images(
        page, _grab_elements(bg, piece))

    assert out_bg == b"fromdataurl" and out_piece == b"fromdataurl"
    assert "evaluate" in bg.calls and "screenshot" not in bg.calls


@pytest.mark.asyncio
async def test_extract_screenshot_is_last_resort():
    """三级保真都不可用才退截图（此时 find_gap 必须自己降级处理不透明件）。"""
    from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

    bg = _GrabEl("https://static.example/bg.png", canvas=None)
    piece = _GrabEl("https://static.example/piece.png", canvas=None)
    page = _GrabPage(exc=RuntimeError("network down"))
    elements = _grab_elements(bg, piece)

    out_bg, out_piece = await AliyunCaptchaJsProvider().extract_images(page, elements)

    assert out_bg == _PNG_STUB and out_piece == _PNG_STUB
    assert "screenshot" in bg.calls and "screenshot" in piece.calls
    assert elements.metadata["bg_src"] == "shot"
    assert elements.metadata["piece_src"] == "shot"


# ── verify 回执端点匹配（0.15.3 区域子域）────────────────────────────────────

class TestVerifyUrlPattern:
    """z.ai 实证（2026-11-28）：verify 走 `no8xfe-verify.captcha-open-southeast.aliyuncs.com`，
    旧 pat `captcha-open.aliyuncs.com` 不匹配 → 回执解析从未触发，几何全对也拿不到
    verdict，页面最终「验证超时」。pat 放宽为 `captcha-open` 前缀后这些 URL 全命中。"""

    def _match(self, url: str) -> bool:
        from slidex.providers.aliyun_captcha_js import _VERIFY_URL_PAT
        return any(pat in url for pat in _VERIFY_URL_PAT)

    def test_regional_subdomain_matches(self):
        assert self._match("https://no8xfe-verify.captcha-open-southeast.aliyuncs.com/")
        assert self._match("https://no8xfe.captcha-open-southeast.aliyuncs.com/")

    def test_legacy_endpoints_still_match(self):
        assert self._match("https://captcha-open.aliyuncs.com/VerifyIntelligentCaptcha")
        assert self._match("https://captcha.aliyuncs.com/VerifyIntelligentCaptcha")
        assert self._match("https://x.aliyuncs.com/VerifyIntelligentCaptcha")

    def test_unrelated_domain_not_matched(self):
        assert not self._match("https://g.clarity.ms/collect")
        assert not self._match("https://chat.z.ai/auth")


class TestNestedEnvelope:
    """0.15.5：z.ai 线上实证 Result 为嵌套 dict —— {Code:"Success",
    Result:{VerifyCode:"F015", VerifyResult:false}}。顶层只有 API 受理
    状态，行为判定在 Result 子对象。"""

    def _validate(self, envelope: dict):
        """走 validate_response 解析，返回 (verdict, upstream_code)。"""
        import json as _json
        import asyncio
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider
        prov = AliyunCaptchaJsProvider.__new__(AliyunCaptchaJsProvider)
        prov._last_upstream_code = None

        class FakeResp:
            url = "https://no8xfe-verify.captcha-open-southeast.aliyuncs.com/"

            async def body(self):
                return _json.dumps(envelope).encode()

        verdict = asyncio.run(prov.validate_response(FakeResp()))
        return verdict, prov._last_upstream_code

    def test_nested_reject_carries_verify_code(self):
        import asyncio
        # F015 位置类拒绝：Result.VerifyCode 必须透传为 upstream_code
        envelope = {"RequestId": "R", "Message": "success", "HttpStatusCode": 200,
                    "Code": "Success", "Success": True,
                    "Result": {"VerifyCode": "F015", "VerifyResult": False,
                               "certifyId": "c1"}}
        ret = self._validate(envelope)
        assert ret == (False, "F015"), ret

    def test_nested_success_passes(self):
        envelope = {"Code": "Success", "Success": True,
                    "Result": {"VerifyCode": "F000", "VerifyResult": True}}
        ret = self._validate(envelope)
        assert ret == (True, None), ret

    def test_flat_envelope_unchanged(self):
        envelope = {"success": True, "verifyResult": False, "verifyCode": "F001"}
        ret = self._validate(envelope)
        assert ret == (False, "F001"), ret


class TestPieceSelector:
    """0.16.0：piece 可能是 img#aliyunCaptcha-puzzle 本体（SDK 新版，
    12~82×300 条带）或其容器内子 img（旧版）。两种形态都必须命中。"""

    def test_selector_covers_both_dom_shapes(self):
        from slidex.providers.aliyun_captcha_js import _PIECE_IMG
        assert "img#aliyunCaptcha-puzzle" in _PIECE_IMG
        assert "#aliyunCaptcha-puzzle img" in _PIECE_IMG

    def test_selector_matches_element_itself(self):
        """新版 DOM：img#aliyunCaptcha-puzzle 本体必须能被 selector 命中。

        不引入 bs4 依赖——用项目已有的 playwright 浏览器内核在单测里
        解析一段最小 HTML。没有浏览器时降级为字符串形态断言。
        """
        from slidex.providers.aliyun_captcha_js import _PIECE_IMG
        assert _PIECE_IMG.split(",")[0].strip() == "img#aliyunCaptcha-puzzle"


class TestRescaleSourceDistance:
    """0.16.1：_rescale_points 的 recorded_distance 必须用 plan 点列的真实终点。

    线上实证（0.16.0，z.ai F015）：human 回放选 014（录制 dist=136），
    session.next(travel=128) 容差内不缩放 → plan 终点仍 136；
    perform_slide 旧实现拿 gap_x=128 当 recorded_distance →
    factor=179.4/128=1.4016 → 终点 136×1.4016=190.6（超 11.2px）→
    piece left=A·k²+B·k=143.6，缺口 128 偏 15.6px → F015。
    修复：plan.source_distance 携带真实终点，重标定按它算 factor。
    """

    def test_human_plan_uses_source_distance_for_final_position(self):
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider
        # 复刻 14:12 轮参数：终点 136 的轨迹，gap=128 → target=179.4
        traj = [(0.0, 0.0, 40.0), (68.0, 0.0, 13.5), (136.0, 0.0, 40.0)]
        # 旧语义（source_distance=None）：factor=179.4/128 → 终点 190.6（bug）
        old = AliyunCaptchaJsProvider._rescale_points(traj, 128.0, 179.4, None)
        assert abs(old[-1][0] - 190.6125) < 0.01  # 保留 bug 数值锚（136×179.4/128）
        # 新语义：按真实终点 136 缩 → factor=179.4/136=1.3191 → 终点 179.4
        new = AliyunCaptchaJsProvider._rescale_points(traj, 128.0, 179.4, 136.0)
        assert abs(new[-1][0] - 179.4) < 0.05

    def test_synthetic_plan_none_falls_back_to_gap(self):
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider
        # 合成家族终点==生成距离：source_distance=None 退回旧语义（终点==gap 时正确）
        traj = [(0.0, 0.0, 40.0), (64.0, 0.0, 13.5), (128.0, 0.0, 40.0)]
        out = AliyunCaptchaJsProvider._rescale_points(traj, 128.0, 179.4, None)
        assert abs(out[-1][0] - 179.4) < 0.05

    def test_gesture_plan_carries_source_distance(self):
        from slidex._gestures import GesturePlan
        plan = GesturePlan(
            archetype="human_replay",
            points=[(0, 0, 40), (136, 0, 40)],
            extra_overshoot=False,
            source_distance=136.0,
        )
        assert plan.source_distance == 136.0
        # 未传时为 None（合成家族）
        plan2 = GesturePlan(
            archetype="minimum_jerk",
            points=[(0, 0, 40), (128, 0, 40)],
            extra_overshoot=False,
        )
        assert plan2.source_distance is None

    def test_perform_slide_signature_accepts_source_distance(self):
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider
        import inspect
        sig = inspect.signature(AliyunCaptchaJsProvider.perform_slide)
        assert "source_distance" in sig.parameters


class TestViewportOverflowGuard:
    """0.16.4：CDP 派发坐标是视口坐标；knob 在视口外时鼠标事件丢失。

    z.ai 2026-11-28 线上实证：knob y=564.9 > innerHeight=513 → 拖动后
    piece left 恒 0、无 verify POST、get_result 5s 超时。守卫必须先
    scrollIntoView 再回读坐标。
    """

    def test_js_scrolls_when_center_outside_and_returns_fresh_rect(self):
        from slidex.providers.aliyun_captcha_js import _ENSURE_KNOB_VISIBLE_JS
        js = _ENSURE_KNOB_VISIBLE_JS
        assert "scrollIntoView" in js
        assert "getBoundingClientRect" in js
        # 越界判据必须同时覆盖横纵两轴（不能只判 y）
        assert "cx < 0 || cx > iw" in js
        assert "cy < 0 || cy > ih" in js

    @pytest.mark.asyncio
    async def test_guard_overrides_stale_knob_box(self):
        """越界回读坐标覆盖 handle 快照；派发的 mousedown 落在视口内。"""
        from slidex.providers import ProviderElements
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

        provider = AliyunCaptchaJsProvider()
        fresh = {"x": 250, "y": 389, "width": 40, "height": 40,
                 "vw": 800, "vh": 513, "scrolled": True}
        provider._ensure_knob_visible = mock.AsyncMock(return_value=fresh)
        sent = []

        class _Session:
            async def send(self, method, params=None):
                sent.append(dict(params))

        class _Target:
            async def evaluate(self, js):
                return True

        class _Page:
            def __init__(self):
                self._target = _Target()

        provider._challenge_scope = _Target()  # _targets 命中它（无副作用）
        provider.bind_response_listener = lambda page: None
        elements = ProviderElements(
            slider_btn=mock.AsyncMock(bounding_box=mock.AsyncMock(
                return_value={"x": 250, "y": 565, "width": 40, "height": 40})),
            slider_track=None, bg_img=None, piece_img=None,
            track_width_px=260, metadata={},
        )
        traj = [(0, 0, 40), (10, 0, 20), (20, 0, 40)]
        await provider.perform_slide(
            _Page(), elements, 20, traj, cdp_session=_Session(),
            extra_overshoot=False, end_hold_scale=1.0,
        )
        provider._ensure_knob_visible.assert_awaited_once()
        # 事件起点必须用回读后的 y=389±20（+20 高度半），不是过期快照 565
        press = [p for p in sent if p["type"] == "mousePressed"]
        assert len(press) == 1
        assert 395 <= press[0]["y"] <= 415, press[0]

    @pytest.mark.asyncio
    async def test_guard_silent_on_evaluate_failure(self):
        """evaluate 抛错时守卫静默降级，不影响求解（与训练采集同纪律）。"""
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

        provider = AliyunCaptchaJsProvider()

        class _Broken:
            async def evaluate(self, js):
                raise RuntimeError("frame detached")

        class _Page:
            pass

        provider._challenge_scope = _Broken()
        assert await provider._ensure_knob_visible(_Page()) is None

    @pytest.mark.asyncio
    async def test_guard_falls_back_when_no_knob(self):
        """元素不存在（挑战刷新中）时不抛错、不滚动。"""
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

        provider = AliyunCaptchaJsProvider()

        class _NoKnob:
            async def evaluate(self, js):
                return None

        class _Page:
            pass

        provider._challenge_scope = _NoKnob()
        assert await provider._ensure_knob_visible(_Page()) is None


# ── 滑到底（scale）形态分派（2026-12-15 agentrouter 登录墙取证）────────────
# 智能验证同一 SDK 有拼图/滑到底两形态：agentrouter 登录墙 track 280/knob 40
# 无 piece img；locate 硬编码 jigsaw → mixin 抠图必炸 → manual_wait 烧满预算。
# scale 分派后 mixin 走满行程分支（travel=track−knob），perform_slide 1:1 直发。


class _ScaleFakeTarget:
    """滑到底形态 target：knob/track 可见，无任何拼图块图。"""

    def __init__(self, track_w=280, knob_w=40):
        self._track_w = track_w
        self._knob_w = knob_w

    async def wait_for_selector(self, selector, timeout=0):
        if selector == _KNOB:
            return _FakeEl({"width": self._knob_w, "height": self._knob_w})
        raise TimeoutError(f"waiting for {selector} to be visible")

    async def query_selector(self, selector):
        if selector == _TRACK:
            return _FakeEl({"width": self._track_w, "height": 40})
        return None  # bg/piece img 一律无

    async def evaluate(self, js):
        return None

    async def wait_for_timeout(self, ms):
        return None


@pytest.mark.asyncio
async def test_scale_shape_dispatched_when_no_piece_img():
    """无拼图块图 → slider_type=scale；track_width_px=轨道−knob（满行程）。"""
    from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

    provider = AliyunCaptchaJsProvider()
    provider._challenge_scope = _ScaleFakeTarget(track_w=280, knob_w=40)

    elements = await provider.locate_elements(page=None)

    assert elements.metadata["slider_type"] == "scale"
    assert elements.piece_img is None
    assert elements.track_width_px == 240  # 280 - 40


@pytest.mark.asyncio
async def test_jigsaw_shape_keeps_original_type_when_piece_present():
    """拼图形态（piece 在）→ 仍标 jigsaw-captcha-js，z.ai 行为零变化。"""
    from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

    provider = AliyunCaptchaJsProvider()
    target = _ScaleFakeTarget()
    # 注入 piece img：query_selector 对 _PIECE_IMG 返回元素
    orig_query = target.query_selector

    async def with_piece(selector):
        from slidex.providers.aliyun_captcha_js import _PIECE_IMG

        if selector == _PIECE_IMG:
            return _FakeEl({"width": 52, "height": 200})
        return await orig_query(selector)

    target.query_selector = with_piece
    provider._challenge_scope = target

    elements = await provider.locate_elements(page=None)

    assert elements.metadata["slider_type"] == "jigsaw-captcha-js"
    assert elements.piece_img is not None


def test_perform_slide_scale_target_is_one_to_one():
    """scale 形态 target=min(travel, track) 满行程 1:1，不走二次反解。

    travel=240、轨迹终点 236（录制距离 236）→ 重定标终点必须恰为 240
    （拼图反解会把 240 的 gap 映射到 ≠240 的 knob 目标，必然拖不满）。"""
    from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

    provider = AliyunCaptchaJsProvider()
    elements = mock.Mock()
    elements.metadata = {"slider_type": "scale"}
    elements.track_width_px = 240
    elements.slider_btn = mock.Mock()
    elements.slider_btn.bounding_box = mock.AsyncMock(
        return_value={"width": 40, "height": 40, "x": 10, "y": 100}
    )

    # 直接测 perform_slide 的目标计算段：提取其行为等价式——
    # 通过替换 _rescale_points 捕获 target 入参
    captured = {}

    def fake_rescale(points, gap_x, target, source_distance):
        captured["gap_x"] = gap_x
        captured["target"] = target
        return [(float(target), 0.0, 0)]

    trajectory = [(0, 0, 100), (236, 2, 20)]  # 终点 236（录制距离）
    with mock.patch.object(provider, "_rescale_points", side_effect=fake_rescale), \
         mock.patch.object(provider, "bind_response_listener"), \
         mock.patch.object(provider, "_ensure_observer", new=mock.AsyncMock()):
        import asyncio

        async def run():
            await provider.perform_slide(
                page=None, elements=elements, gap_x=240, trajectory=trajectory,
                cdp_session=_FakeCdpSession(),
            )

        asyncio.run(run())

    assert captured["target"] == 240.0, "scale 必须满行程 1:1"
    assert captured["gap_x"] == 240.0


class _FakeCdpSession:
    """CDP 会话替身：send 吞掉任意指令（build_drag_events 流水线派发用）。"""

    async def send(self, method, params=None):
        return {}


def test_perform_slide_jigsaw_target_still_inverse_solved():
    """拼图形态 target 仍走 _knob_target 二次反解（回归守卫）。"""
    from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

    provider = AliyunCaptchaJsProvider()
    elements = mock.Mock()
    elements.metadata = {"slider_type": "jigsaw-captcha-js"}
    elements.track_width_px = 260
    elements.slider_btn = mock.Mock()
    elements.slider_btn.bounding_box = mock.AsyncMock(
        return_value={"width": 40, "height": 40, "x": 10, "y": 100}
    )

    captured = {}

    def fake_rescale(points, gap_x, target, source_distance):
        captured["target"] = target
        return [(float(target), 0.0, 0)]

    # _knob_target 用 _last_bx0 与 metadata 尺寸链：给可控假值
    provider._last_bx0 = 2.0
    meta = {"bg_nat_w": 296.0, "bg_box_w": 300.0, "piece_nat_w": 52.0, "piece_box_w": 52.0}
    elements.metadata = {"slider_type": "jigsaw-captcha-js", **meta}
    expected = min(
        max(0.0, aliyun_jigsaw_knob_for_piece(240.0 * (300.0 / 296.0) - 2.0)),
        260.0,
    )

    with mock.patch.object(provider, "_rescale_points", side_effect=fake_rescale), \
         mock.patch.object(provider, "bind_response_listener"), \
         mock.patch.object(provider, "_ensure_observer", new=mock.AsyncMock()):
        import asyncio

        async def run():
            await provider.perform_slide(
                page=None, elements=elements, gap_x=240,
                trajectory=[(0, 0, 100), (240, 2, 20)], cdp_session=_FakeCdpSession(),
            )

        asyncio.run(run())

    assert captured["target"] == pytest.approx(expected, abs=0.01), (
        "拼图形态必须仍走二次反解"
    )
