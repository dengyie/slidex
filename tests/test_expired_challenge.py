"""过期挑战识别与恢复（0.16.9）。

根因（2026-11-30 z.ai 17 连败取证）：
  z.ai 的 initAliyunCaptcha 配置 `timeout: 1e4`——**挑战会话 10s 过期**；
  调用方 ~/.zfind/slider_remote.py 给人工 30s 窗口（ZAI_SLIDER_MANUAL_WAIT），
  人工接手时挑战早已过期。旧流程：
    detect() 仍命中 popup → provider 被选中 → locate_elements() 抛
    "aliyunCaptcha slider knob not found" → _solve_with_provider 返回 False
    → 落 legacy 路径（#nc_1_n1z/.btn_slide/.sm-btn 永远匹配不到 aliyun knob）
    → slider_wait failed reason=slider_not_found → 300s manual_wait 烧满预算。

SDK 权威依据（dynamicJS/3.29.0/pe.089.*.js 反编译 + 生产截图双重实证）：
  - 超时文案 key = OVERTIME_TIP（popup：「验证超时，请关闭后重试」）
    / OVERTIME_TIP_BOX（embed：「验证超时，请点击重试」）
  - 超时时 **nY(nq("#aliyunCaptcha-btn-refresh")) 把刷新按钮整个移除**
    → 过期态的恢复入口只能是「关闭 → 重新触发」，不是「刷新重掷素材」
  - knob（#aliyunCaptcha-sliding-slider）被移除；只剩 #aliyunCaptcha-btn-close
"""

from unittest.mock import AsyncMock

import pytest

from slidex.providers import CaptchaProvider, ProviderElements, ProviderRegistry, SolveResult
from slidex.solver import SliderSolver


# ── 过期态判定（纯函数，无需浏览器）─────────────────────────────────────────

class TestExpiredStateDetection:
    """判定必须同时吃住「文案判据」与「结构判据」，且不误伤成功态。"""

    def _expired(self, **over):
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

        state = {
            "popup_present": True,
            "popup_visible": True,
            "knob_present": False,
            "knob_visible": False,
            "sliding_text": None,
            "sliding_text_box": None,
            "error_tip": None,
            "captcha_text": None,
            "btn_refresh_present": False,
            "btn_refresh_visible": False,
            "btn_close_present": True,
            "btn_close_visible": True,
            "bg_src": "data:image/png;base64,AAA",
        }
        state.update(over)
        return AliyunCaptchaJsProvider._looks_expired(state)

    def test_overtime_tip_text_is_expired(self):
        """SDK OVERTIME_TIP 原文（popup 模式）→ 过期。"""
        assert self._expired(
            sliding_text_box="验证超时，请关闭后重试",
            sliding_text="验证超时，请关闭后重试",
        ) is True

    def test_overtime_tip_box_text_is_expired(self):
        """SDK OVERTIME_TIP_BOX 原文（embed 模式）→ 过期。"""
        assert self._expired(sliding_text_box="验证超时，请点击重试") is True

    def test_production_screenshot_text_is_expired(self):
        """生产截图口径（11-30 实弹）→ 过期。"""
        assert self._expired(sliding_text_box="超时，请关闭后重试") is True

    def test_english_overtime_is_expired(self):
        """英文环境（z.ai upLang.en）→ 过期。"""
        assert self._expired(sliding_text_box="Timed out. Close and retry.") is True

    def test_structural_signal_without_text(self):
        """文案缺失时的兜底：弹窗可见 + knob 无 + 刷新按钮无 → 过期。"""
        assert self._expired() is True

    def test_knob_missing_but_refresh_present_is_not_expired(self):
        """弹窗刚渲染、knob 还没填（活态）→ **不能**误判成过期。

        活态刷新按钮是常驻的（SDK 模板 eF 内置），只在超时时被移除——
        所以「knob 无 + 刷新有」= 还在加载，不是过期。误判会导致误关弹窗。
        """
        assert self._expired(
            knob_present=False,
            btn_refresh_present=True,
            btn_refresh_visible=True,
        ) is False

    def test_live_challenge_is_not_expired(self):
        """正常活挑战（knob 在、文案是拖动提示）→ 不算过期。"""
        assert self._expired(
            knob_present=True,
            knob_visible=True,
            sliding_text_box="请拖动滑块还原整张图片",
            btn_refresh_present=True,
            btn_refresh_visible=True,
        ) is False

    def test_success_state_is_not_expired(self):
        """验证通过后 SDK 也收走 knob，但文案是「验证通过」→ 不能判成过期。"""
        assert self._expired(
            knob_present=False,
            sliding_text_box="验证通过!",
            sliding_text="验证通过!",
        ) is False

    def test_none_state_is_not_expired(self):
        assert self._expired_state_none() is False

    @staticmethod
    def _expired_state_none():
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

        return AliyunCaptchaJsProvider._looks_expired(None)

    def test_blank_text_is_not_expired(self):
        """空文案不算过期（避免把加载中的空白弹窗误判）。"""
        assert self._expired(
            knob_present=True,
            knob_visible=True,
            sliding_text_box="   ",
            sliding_text="",
            error_tip="",
            captcha_text="",
        ) is False


# ── provider 恢复原语 ───────────────────────────────────────────────────────

class _ExpiredTarget:
    """过期弹窗替身：evaluate 认得状态快照 JS 与关闭弹窗 JS。"""

    def __init__(self, state, close_result="btn-close"):
        self.state = state
        self.close_result = close_result
        self.closed = 0

    async def evaluate(self, js):
        # 状态快照 JS 与关闭弹窗 JS 都要认。靠**特征串**区分，不能靠
        # "aliyunCaptcha-btn-close" —— 两段 JS 里都出现这个 id。
        if "popup_present" in js:
            return self.state
        if "b.click()" in js:
            self.closed += 1
            return self.close_result
        return None

    async def query_selector(self, selector):
        return None

    async def wait_for_timeout(self, ms):
        return None


class TestProviderRecoveryPrimitives:
    """close_popup / recover_expired 的行为契约。"""

    def _provider(self, state, close_result="btn-close"):
        from slidex.providers.aliyun_captcha_js import AliyunCaptchaJsProvider

        provider = AliyunCaptchaJsProvider()
        target = _ExpiredTarget(state, close_result)
        provider._challenge_scope = target
        return provider, target

    @pytest.mark.asyncio
    async def test_is_expired_reads_state(self):
        provider, _ = self._provider({
            "popup_present": True,
            "popup_visible": True,
            "knob_present": False,
            "sliding_text_box": "验证超时，请关闭后重试",
        })
        assert await provider.is_expired(None) is True

    @pytest.mark.asyncio
    async def test_close_popup_clicks_sdk_close_button(self):
        provider, target = self._provider({"popup_present": True})
        assert await provider.close_popup(None) is True
        assert target.closed == 1

    @pytest.mark.asyncio
    async def test_close_popup_reports_failure_when_no_button(self):
        provider, _ = self._provider({"popup_present": True}, close_result=None)
        assert await provider.close_popup(None) is False

    @pytest.mark.asyncio
    async def test_recover_expired_closes_then_rearms(self):
        """恢复顺序：先关弹窗，再 rearm（等新挑战就位）。"""
        provider, target = self._provider({"popup_present": True})
        rearm = AsyncMock(return_value=True)
        provider.rearm = rearm
        assert await provider.recover_expired(None) is True
        assert target.closed == 1, "必须先关掉过期弹窗"
        assert rearm.await_count == 1

    @pytest.mark.asyncio
    async def test_recover_expired_reports_rearm_failure(self):
        provider, _ = self._provider({"popup_present": True})
        provider.rearm = AsyncMock(return_value=False)
        assert await provider.recover_expired(None) is False


# ── mixin 接线：过期挑战不再落 legacy ──────────────────────────────────────

class _ExpiredFirstProvider(CaptchaProvider):
    """第一次 locate 抛「knob not found」（过期态），恢复后正常。

    0.16.9 接线验证：过期 → recover_expired → attempt 2 成功。
    """

    name = "expired-first"

    def __init__(self):
        super().__init__()
        self.is_expired_calls = 0
        self.recover_calls = 0
        self.locate_calls = 0
        self.get_result_calls = 0
        self._expired = True

    async def detect(self, page):
        # 本 provider 只在**显式指定**（provider="expired-first"）时使用。
        # detect() 必须返回 False——否则它会进入 auto_detect 队列，污染
        # 其它测试文件对自动检测结果的断言（注册表是进程级全局）。
        return False

    async def is_expired(self, page):
        self.is_expired_calls += 1
        return self._expired

    async def recover_expired(self, page):
        self.recover_calls += 1
        self._expired = False
        return True

    async def locate_elements(self, page):
        self.locate_calls += 1
        if self._expired:
            raise RuntimeError("aliyunCaptcha slider knob not found")
        return ProviderElements(
            slider_btn=AsyncMock(),
            slider_track=AsyncMock(),
            bg_img=AsyncMock(),
            piece_img=AsyncMock(),
            track_width_px=260,
            metadata={"slider_type": "jigsaw-captcha-js"},
        )

    async def extract_images(self, page, elements):
        return b"fake_bg", b"fake_piece"

    async def find_gap(self, bg_bytes, piece_bytes):
        return 150, 0.8

    async def perform_slide(self, page, elements, gap_x, trajectory, cdp_session=None):
        self._result = True

    async def get_result(self, page, timeout_ms=5000):
        self.get_result_calls += 1
        return SolveResult(success=True, cookies={}, code=0, verified=True)

    def validate_response(self, response):
        return True


class TestExpiredChallengeRecoveryWiring:
    """过期挑战必须在 provider 链内恢复，绝不落 legacy。"""

    def _solver(self):
        # detection_priority 必须**低于**内置 provider（10/15/20）的自动检测
        # 顺序不受影响：这里用 999（末位），并且测试显式传 provider="expired-first"
        # 走「手动指定」分支，不依赖 auto_detect 的顺序。
        # （若用 priority=1，本文件按字母序排在 test_provider_integration.py
        #  之前，会把内置 provider 从自动检测队列里挤掉——那是测试污染，
        #  不是被测行为。）
        SliderSolver.register_provider(
            "expired-first", _ExpiredFirstProvider, detection_priority=999
        )
        solver = SliderSolver(provider="expired-first")
        return solver, solver._provider

    @pytest.mark.asyncio
    async def test_expired_challenge_is_recovered_in_provider_chain(self):
        solver, provider = self._solver()
        page = AsyncMock()
        page.context.cookies = AsyncMock(return_value=[])
        await solver._detect_and_init_provider(page)
        provider = solver._provider

        # legacy 路径必须没被调用（选择器匹配不到 aliyun knob）
        solver._wait_slider = AsyncMock(return_value=False)

        success, cookies = await solver._solve_with_provider(page)

        assert success is True, "过期挑战恢复后应当直接求解成功"
        assert provider.recover_calls == 1, "locate 失败且判定过期 → 必须恢复"
        assert provider.get_result_calls == 1
        assert solver._wait_slider.await_count == 0, "过期路径不得落 legacy"

    @pytest.mark.asyncio
    async def test_expired_check_runs_before_locate_on_retry(self):
        """attempt ≥2 时先查过期再定位（早于 locate 更好）。"""
        solver, provider = self._solver()
        page = AsyncMock()
        page.context.cookies = AsyncMock(return_value=[])
        await solver._detect_and_init_provider(page)
        provider = solver._provider
        provider._expired = False  # 不触发过期
        solver._wait_slider = AsyncMock(return_value=False)

        await solver._solve_with_provider(page)

        assert provider.is_expired_calls >= 1

    @pytest.mark.asyncio
    async def test_no_recovery_when_not_expired(self):
        """没过期就不许乱调恢复原语（避免无谓的关弹窗/重武装）。"""
        solver, provider = self._solver()
        page = AsyncMock()
        page.context.cookies = AsyncMock(return_value=[])
        await solver._detect_and_init_provider(page)
        provider = solver._provider
        provider._expired = False
        solver._wait_slider = AsyncMock(return_value=False)

        await solver._solve_with_provider(page)

        assert provider.recover_calls == 0


class TestLegacyPathShortCircuit:
    """aliyun 形态在页面上、legacy 选择器全不命中 → 跳过 legacy。"""

    @pytest.mark.asyncio
    async def test_legacy_selectors_unmatched_skips_legacy(self):
        solver = SliderSolver(provider="expired-first")
        solver._provider = _ExpiredFirstProvider()

        page = AsyncMock()
        page.evaluate = AsyncMock(
            return_value={"legacy_hits": [], "aliyun_present": True}
        )
        solver.page = page

        assert await solver._legacy_path_is_useless() is True

    @pytest.mark.asyncio
    async def test_legacy_selectors_matched_keeps_legacy(self):
        solver = SliderSolver(provider="expired-first")
        solver._provider = _ExpiredFirstProvider()

        page = AsyncMock()
        page.evaluate = AsyncMock(
            return_value={"legacy_hits": ["#nc_1_n1z"], "aliyun_present": True}
        )
        solver.page = page

        assert await solver._legacy_path_is_useless() is False

    @pytest.mark.asyncio
    async def test_no_aliyun_present_keeps_legacy(self):
        """页面上既没有 legacy 选择器、也没有 aliyun → 保守保留 legacy。"""
        solver = SliderSolver(provider="expired-first")
        solver._provider = _ExpiredFirstProvider()

        page = AsyncMock()
        page.evaluate = AsyncMock(
            return_value={"legacy_hits": [], "aliyun_present": False}
        )
        solver.page = page

        assert await solver._legacy_path_is_useless() is False

    @pytest.mark.asyncio
    async def test_evaluate_failure_keeps_legacy(self):
        """判据读不出来时保守走原路径，不擅自改变既有行为。"""
        solver = SliderSolver(provider="expired-first")
        solver._provider = _ExpiredFirstProvider()

        page = AsyncMock()
        page.evaluate = AsyncMock(side_effect=RuntimeError("boom"))
        solver.page = page

        assert await solver._legacy_path_is_useless() is False


class TestTelemetryProviderEventsPersisted:
    """0.16.9：provider_* 事件必须落盘 events.jsonl（此前是诊断盲区）。"""

    def test_provider_events_are_written_to_disk(self, tmp_path, monkeypatch):
        from slidex.config import SlidexConfig

        monkeypatch.setenv("SLIDEX_TELEMETRY_DIR", str(tmp_path))
        config = SlidexConfig()
        config.telemetry_enabled = True
        config.get_telemetry_dir = lambda: str(tmp_path)

        solver = SliderSolver(provider="expired-first", config=config)
        solver._emit_telemetry_event("provider_selected", provider_name="aliyun-captcha-js")
        solver._emit_telemetry_event("provider_locate_failed", reason="knob not found")
        solver._emit_telemetry_event("provider_challenge_expired", attempt=1)

        events_path = tmp_path / "events.jsonl"
        assert events_path.exists()
        text = events_path.read_text(encoding="utf-8")
        assert "provider_selected" in text
        assert "provider_locate_failed" in text
        assert "provider_challenge_expired" in text

    def test_step_events_are_not_duplicated(self, tmp_path, monkeypatch):
        """_emit_step 走 solver_step 事件名，不应被新规则重复写两份。"""
        from slidex.config import SlidexConfig

        monkeypatch.setenv("SLIDEX_TELEMETRY_DIR", str(tmp_path))
        config = SlidexConfig()
        config.telemetry_enabled = True
        config.get_telemetry_dir = lambda: str(tmp_path)

        solver = SliderSolver(provider="expired-first", config=config)
        solver._emit_step("solve", "solve_loop", "started")

        events_path = tmp_path / "events.jsonl"
        lines = [
            ln for ln in events_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        solver_steps = [ln for ln in lines if '"solver_step"' in ln]
        assert len(solver_steps) == 1, "solver_step 不应被写两次"
