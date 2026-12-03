"""Additional integration tests for error handling"""

import pytest
from unittest.mock import AsyncMock, MagicMock
from slidex import SliderSolver, CaptchaProvider, ProviderElements
from slidex.providers import ProviderRegistry, SolveResult
from typing import Optional, Tuple


@pytest.fixture(autouse=True)
def cleanup_test_providers():
    """每个测试后清理测试用 provider"""
    yield
    # 清理测试 provider
    test_providers = [
        "failing-init",
        "failing-gap",
        "crashing-detect",
        "cleanup-tracking",
        "slide-failure-cleanup",
        "dispatch-fail",
        "f015-retry",
        "travel0-retry",
    ]
    for name in test_providers:
        if name in ProviderRegistry._providers:
            del ProviderRegistry._providers[name]
            ProviderRegistry._detection_order = [
                (p, n) for p, n in ProviderRegistry._detection_order if n != name
            ]


class FailingInitProvider(CaptchaProvider):
    """Provider that fails during on_init()"""

    name = "failing-init"

    async def detect(self, page):
        return True

    async def on_init(self, page):
        raise RuntimeError("Simulated init failure")

    async def locate_elements(self, page):
        return ProviderElements(
            slider_btn=AsyncMock(),
            slider_track=AsyncMock(),
            bg_img=None,
            piece_img=None,
            track_width_px=300
        )

    async def extract_images(self, page, elements):
        return b"fake", b"fake"

    async def perform_slide(self, page, elements, gap_x, trajectory, cdp_session=None):
        pass

    def validate_response(self, response):
        return None


class FailingGapProvider(CaptchaProvider):
    """Provider that fails during find_gap()"""

    name = "failing-gap"

    async def detect(self, page):
        return True

    async def locate_elements(self, page):
        return ProviderElements(
            slider_btn=AsyncMock(),
            slider_track=AsyncMock(),
            bg_img=None,
            piece_img=None,
            track_width_px=300
        )

    async def extract_images(self, page, elements):
        return b"fake_bg", b"fake_piece"

    async def find_gap(self, bg_bytes: bytes, piece_bytes: bytes) -> Tuple[Optional[int], float]:
        raise ValueError("Simulated image decode failure")

    async def perform_slide(self, page, elements, gap_x, trajectory, cdp_session=None):
        pass

    def validate_response(self, response):
        return None


class TestProviderErrorHandling:
    """Test error handling in provider system"""

    @pytest.mark.asyncio
    async def test_provider_on_init_failure_fallback(self):
        """Provider on_init() 失败应该回退到 legacy 模式"""
        SliderSolver.register_provider("failing-init", FailingInitProvider, detection_priority=1)

        solver = SliderSolver(
            provider="failing-init",
            selectors={"slider_btn": ".fallback-btn"}  # 提供 legacy 配置
        )

        page = AsyncMock()
        result = await solver._detect_and_init_provider(page)

        # on_init 失败应该返回 False，触发 legacy 回退
        assert result is False
        assert solver._provider is None

    @pytest.mark.asyncio
    async def test_find_gap_exception_handled(self):
        """find_gap() 抛出异常应该被捕获，返回 (False, None)"""
        SliderSolver.register_provider("failing-gap", FailingGapProvider, detection_priority=1)

        solver = SliderSolver(provider="failing-gap")

        # Mock page with context
        page = AsyncMock()
        page.context.cookies = AsyncMock(return_value=[])

        # 初始化 provider（不会失败）
        await solver._detect_and_init_provider(page)
        assert solver._provider is not None

        # 尝试求解（find_gap 会失败）
        success, cookies = await solver._solve_with_provider(page)

        # 应该优雅处理异常
        assert success is False
        assert cookies is None

    @pytest.mark.asyncio
    async def test_provider_detect_exception_handled(self):
        """Provider detect() 抛出异常应该被视为检测失败"""
        from slidex import CaptchaProvider

        class CrashingDetectProvider(CaptchaProvider):
            name = "crashing-detect"

            async def detect(self, page):
                raise Exception("Simulated detection crash")

            async def locate_elements(self, page):
                pass

            async def extract_images(self, page, elements):
                pass

            async def perform_slide(self, page, elements, gap_x, trajectory, cdp_session=None):
                pass

            def validate_response(self, response):
                return None

        SliderSolver.register_provider("crashing-detect", CrashingDetectProvider, detection_priority=1)

        solver = SliderSolver(provider="auto")
        page = AsyncMock()

        # auto 检测应该跳过崩溃的 provider
        result = await solver._detect_and_init_provider(page)

        # 可能检测到其他 provider 或失败
        # 关键是不应该崩溃
        assert isinstance(result, bool)

    @pytest.mark.asyncio
    async def test_provider_cleanup_on_close(self):
        """Solver close() 应该调用 provider.on_cleanup()"""
        from slidex import CaptchaProvider

        cleanup_called = False

        class CleanupTrackingProvider(CaptchaProvider):
            name = "cleanup-tracking"

            async def detect(self, page):
                return True

            async def on_cleanup(self):
                nonlocal cleanup_called
                cleanup_called = True

            async def locate_elements(self, page):
                pass

            async def extract_images(self, page, elements):
                pass

            async def perform_slide(self, page, elements, gap_x, trajectory, cdp_session=None):
                pass

            def validate_response(self, response):
                return None

        SliderSolver.register_provider("cleanup-tracking", CleanupTrackingProvider)

        solver = SliderSolver(provider="cleanup-tracking")
        page = AsyncMock()

        await solver._detect_and_init_provider(page)
        assert solver._provider is not None

        await solver.close()

        # on_cleanup 应该被调用
        assert cleanup_called is True

    @pytest.mark.asyncio
    async def test_cleanup_after_result_runs_when_slide_fails(self):
        """perform_slide() 抛出异常时也应该清理 provider 临时资源"""
        cleanup_called = False

        class SlideFailureCleanupProvider(CaptchaProvider):
            name = "slide-failure-cleanup"

            async def detect(self, page):
                return True

            async def locate_elements(self, page):
                return ProviderElements(
                    slider_btn=AsyncMock(),
                    slider_track=AsyncMock(),
                    bg_img=None,
                    piece_img=None,
                    track_width_px=300,
                )

            async def extract_images(self, page, elements):
                return b"fake_bg", b"fake_piece"

            async def find_gap(self, bg_bytes: bytes, piece_bytes: bytes) -> Tuple[Optional[int], float]:
                return 120, 0.95

            async def perform_slide(self, page, elements, gap_x, trajectory, cdp_session=None):
                raise RuntimeError("Simulated slide failure")

            async def cleanup_after_result(self, page):
                nonlocal cleanup_called
                cleanup_called = True

            async def validate_response(self, response):
                return None

        SliderSolver.register_provider("slide-failure-cleanup", SlideFailureCleanupProvider)

        solver = SliderSolver(provider="slide-failure-cleanup")
        page = AsyncMock()

        await solver._detect_and_init_provider(page)
        success, cookies = await solver._solve_with_provider(page)

        assert success is False
        assert cookies is None
        assert cleanup_called is True

    @pytest.mark.asyncio
    async def test_drag_dispatch_error_aborts_without_family_lock(self):
        from slidex._drag import DragDispatchError

        class DispatchFailProvider(CaptchaProvider):
            name = "dispatch-fail"

            def __init__(self):
                super().__init__()
                self.slide_calls = 0

            async def detect(self, page):
                return True

            async def locate_elements(self, page):
                return ProviderElements(
                    slider_btn=AsyncMock(),
                    slider_track=AsyncMock(),
                    bg_img=None,
                    piece_img=None,
                    track_width_px=300,
                )

            async def extract_images(self, page, elements):
                return b"fake_bg", b"fake_piece"

            async def find_gap(self, bg_bytes: bytes, piece_bytes: bytes) -> Tuple[Optional[int], float]:
                return 120, 0.95

            async def perform_slide(self, page, elements, gap_x, trajectory, cdp_session=None):
                self.slide_calls += 1
                raise DragDispatchError("cdp closed")

            async def validate_response(self, response):
                return None

        SliderSolver.register_provider("dispatch-fail", DispatchFailProvider)
        solver = SliderSolver(provider="dispatch-fail")
        page = AsyncMock()
        await solver._detect_and_init_provider(page)
        success, cookies = await solver._solve_with_provider(page)
        assert success is False
        assert cookies is None
        assert solver._provider.slide_calls == 1


class F015RetryProvider(CaptchaProvider):
    """get_result 恒返回指定 upstream_code 的失败（0.16.7 rearm 接线验证）"""

    name = "f015-retry"

    def __init__(self, upstream_code="F015", rearm_ok=True):
        super().__init__()
        self.upstream_code = upstream_code
        self.rearm = AsyncMock(return_value=rearm_ok)
        self.get_result_calls = 0

    async def detect(self, page):
        return True

    async def locate_elements(self, page):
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
        pass

    async def get_result(self, page, timeout_ms=5000):
        self.get_result_calls += 1
        return SolveResult(
            success=False,
            cookies=None,
            error=f"rejected (upstream_code={self.upstream_code})",
            verified=False,
            upstream_code=self.upstream_code,
            reason=self.upstream_code,
        )

    def validate_response(self, response):
        return None


class TestRearmAfterF015:
    """0.16.7：F015 后 SDK 关弹窗 → 重武装全新挑战再重试（红线落地）。

    实弹实证（2026-11-29 z.ai）：旧路径 F015 → slider gone → attempt 2 放弃
    → legacy 兜底 → 300s manual wait 烧满预算 → 1002。
    """

    def _solver(self, provider):
        """以闭包子类注入实例配置（registry 存类、solver 负责实例化）。"""
        code, rearm_ok = provider.upstream_code, bool(provider.rearm.return_value)

        class _P(F015RetryProvider):
            name = "f015-retry"

            def __init__(self):
                super().__init__(upstream_code=code, rearm_ok=rearm_ok)

        SliderSolver.register_provider("f015-retry", _P, detection_priority=1)
        solver = SliderSolver(provider="f015-retry")
        provider.rearm.return_value = rearm_ok
        provider.upstream_code = code
        return solver, solver._provider

    @pytest.mark.asyncio
    async def test_f015_triggers_rearm_and_retries(self):
        solver, _ = self._solver(F015RetryProvider(upstream_code="F015"))
        page = AsyncMock()
        page.context.cookies = AsyncMock(return_value=[])
        await solver._detect_and_init_provider(page)
        provider = solver._provider
        # F015 路径直接 rearm（内部已等 knob 可见），**不得**调用 legacy
        # _wait_slider——其选择器匹配不到 aliyun knob，恒 False 会误停
        # （0.16.7 实弹实证）。mock 恒 False 以证明路径不依赖它。
        solver._wait_slider = AsyncMock(return_value=False)
        success, cookies = await solver._solve_with_provider(page)
        assert success is False  # get_result 恒失败，但重试链路必须走通
        assert provider.rearm.await_count == 2, (
            f"F015 后必须重武装（attempt 2/3 各一次），got {provider.rearm.await_count}"
        )
        assert solver._wait_slider.await_count == 0, (
            "F015 路径不得走 legacy _wait_slider（选择器不匹配 aliyun knob）"
        )
        assert provider.get_result_calls == 3

    @pytest.mark.asyncio
    async def test_f014_triggers_rearm_and_retries(self):
        """0.16.11：F014（控制会话失效）与 F015 同族——certifyId 已不可用，
        唯一出路是重武装换全新挑战。0.16.10 实弹实证：遗留 tab 挑战超 20min
        寿命，拖拽回 F014 后旧逻辑落 legacy _wait_slider → 只 1 次尝试就停。"""
        solver, _ = self._solver(F015RetryProvider(upstream_code="F014"))
        page = AsyncMock()
        page.context.cookies = AsyncMock(return_value=[])
        await solver._detect_and_init_provider(page)
        provider = solver._provider
        solver._wait_slider = AsyncMock(return_value=False)
        success, cookies = await solver._solve_with_provider(page)
        assert success is False
        assert provider.rearm.await_count == 2, (
            f"F014 后必须重武装（attempt 2/3 各一次），got {provider.rearm.await_count}"
        )
        assert solver._wait_slider.await_count == 0
        assert provider.get_result_calls == 3

    @pytest.mark.asyncio
    async def test_non_f015_failure_does_not_rearm(self):
        """F001 风控类/无码失败：重拖只会追加风控样本，不得 rearm。"""
        solver, _ = self._solver(F015RetryProvider(upstream_code="F001"))
        page = AsyncMock()
        page.context.cookies = AsyncMock(return_value=[])
        await solver._detect_and_init_provider(page)
        provider = solver._provider
        solver._wait_slider = AsyncMock(return_value=False)
        success, cookies = await solver._solve_with_provider(page)
        assert success is False
        provider.rearm.assert_not_awaited()
        assert provider.get_result_calls == 1  # slider gone 即停

    @pytest.mark.asyncio
    async def test_rearm_failure_stops_retry(self):
        """rearm 失败（如 start 元素不存在）→ 不再空转 attempt。"""
        solver, _ = self._solver(F015RetryProvider(upstream_code="F015", rearm_ok=False))
        page = AsyncMock()
        page.context.cookies = AsyncMock(return_value=[])
        await solver._detect_and_init_provider(page)
        provider = solver._provider
        solver._wait_slider = AsyncMock(return_value=False)
        success, cookies = await solver._solve_with_provider(page)
        assert success is False
        assert provider.rearm.await_count == 1
        assert provider.get_result_calls == 1  # 重武装失败即停，不进 attempt 2


class Travel0RetryProvider(CaptchaProvider):
    """首次 find_gap 返回 gap=0（travel=0 检测失败），其后正常（0.16.7）"""

    name = "travel0-retry"

    def __init__(self):
        super().__init__()
        self.refresh_challenge = AsyncMock(return_value=True)
        self.rearm = AsyncMock(return_value=True)
        self.find_gap_calls = 0

    async def detect(self, page):
        return True

    async def locate_elements(self, page):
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
        self.find_gap_calls += 1
        if self.find_gap_calls == 1:
            return 0, 0.94  # gap=0 → travel=0
        return 150, 0.8

    async def perform_slide(self, page, elements, gap_x, trajectory, cdp_session=None):
        self._result = True  # base get_result 轮询该标记

    def validate_response(self, response):
        return True


@pytest.mark.asyncio
async def test_travel0_refreshes_and_retries():
    """travel=0 检测失败 → 弹窗内刷新重掷素材 → attempt 2 成功（0.16.7）。

    旧路径 travel=0 直接 return 落 legacy 烧预算（实弹 21:46 取证）。
    """
    SliderSolver.register_provider("travel0-retry", Travel0RetryProvider, detection_priority=1)
    solver = SliderSolver(provider="travel0-retry")
    page = AsyncMock()
    page.context.cookies = AsyncMock(return_value=[])
    await solver._detect_and_init_provider(page)
    provider = solver._provider
    success, cookies = await solver._solve_with_provider(page)
    assert success is True
    provider.refresh_challenge.assert_awaited_once()
    provider.rearm.assert_not_awaited()  # 检测类失败走刷新，不走重武装
    assert provider.find_gap_calls == 2
