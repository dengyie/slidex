"""0.6.16: 手动通过收割 — bx-x5sec 票据不得随失败路径丢弃。

CDP 模式下真人在外部浏览器拖过滑块时，checkCookie 链在页面层走通、
bx-x5sec 票据被 _on_response 捕获；但 provider 结果等待器只认自己流水线
的完成信号（生产日志：timeout waiting for result），legacy 循环又只见
"滑块已消失"，最后 _fallback_or_fail 把已捕获的票据当失败丢弃
（2026-09-25 生产实测，账号 1926782908）。失败出口必须先尝试结算票据，
x5sec 落地才返回成功；同时每个 solve 入口重置 _bx_voucher，防止上一轮
残留票据造成跨轮误判。
"""
from unittest import mock

import pytest

from slidex.solver import SliderSolver


class _LivePage:
    def is_closed(self):
        return False


def _make_solver() -> SliderSolver:
    solver = SliderSolver.__new__(SliderSolver)
    solver.pure_user_id = "t"
    solver._emit_step = mock.MagicMock()
    solver._emit_telemetry_event = mock.MagicMock()
    solver._finalize_telemetry = mock.MagicMock()
    solver._is_cdp_mode = True
    solver._bx_voucher = None
    solver.trajectory_mode = "auto"
    solver.page = None
    # 0.16.14：人工等待期的轮询间隔压到毫秒级——原先硬编码 1.5s 时，
    # 「N 轮后才出现通过信号」的用例只能靠墙钟预算兜底，跑满文件时因
    # 负载抖动而 flaky（0.16.14 收尾实测：单跑通过、整文件跑失败）。
    solver.MANUAL_POLL_INTERVAL_S = 0.02
    return solver


@pytest.mark.asyncio
async def test_fallback_or_fail_harvests_captured_voucher():
    solver = _make_solver()
    solver._bx_voucher = "x5sec=abc_def; Path=/;"

    async def _fake_cookies():
        return {"unb": "1"}

    async def _fake_settle(page, cookies):
        return {"unb": "1", "x5sec": "abc_def"}

    solver._get_cookies = _fake_cookies
    solver._settle_x5sec = _fake_settle

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert ok is True
    assert cookies == {"unb": "1", "x5sec": "abc_def"}
    names = [c.args[0] for c in solver._emit_telemetry_event.call_args_list]
    assert "voucher_harvested" in names
    assert "fallback_skipped" not in names


@pytest.mark.asyncio
async def test_fallback_or_fail_without_voucher_cdp_returns_failure():
    solver = _make_solver()
    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)
    names = [c.args[0] for c in solver._emit_telemetry_event.call_args_list]
    assert "voucher_harvested" not in names


@pytest.mark.asyncio
async def test_fallback_or_fail_voucher_without_x5sec_still_fails():
    solver = _make_solver()
    solver._bx_voucher = "other=1; Path=/;"

    async def _fake_cookies():
        return {"unb": "1"}

    async def _fake_settle(page, cookies):
        return {"unb": "1"}

    solver._get_cookies = _fake_cookies
    solver._settle_x5sec = _fake_settle

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)


@pytest.mark.asyncio
async def test_fallback_or_fail_settle_exception_returns_failure():
    solver = _make_solver()
    solver._bx_voucher = "x5sec=abc; Path=/;"

    async def _boom():
        raise RuntimeError("context closed")

    solver._get_cookies = _boom

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)


@pytest.mark.asyncio
async def test_solve_on_existing_impl_resets_stale_voucher():
    solver = _make_solver()
    solver._bx_voucher = "x5sec=stale; Path=/;"
    seen = {}

    async def _fake_connect(endpoint, page_url, attach_url_match=""):
        return None

    async def _fake_loop(verify_url):
        seen["voucher"] = solver._bx_voucher
        seen["t0"] = getattr(solver, "_solve_t0", None)
        return True, {"x5sec": "1"}

    async def _fake_close():
        return None

    solver._connect_existing_browser = _fake_connect
    solver._run_solve_loop = _fake_loop
    solver._close_cdp_only = _fake_close

    ok, cookies = await solver._solve_on_existing_impl("http://127.0.0.1:9222", "")
    assert (ok, cookies) == (True, {"x5sec": "1"})
    assert seen["voucher"] is None
    assert seen["t0"] is not None  # 0.6.20: 入口必须记录起算时间供人工等待预算截断


@pytest.mark.asyncio
async def test_cdp_manual_wait_settles_voucher_when_user_drags():
    """0.6.17: 自动拖动耗尽后进入人工等待期，等待期间票据到达 → 收割成功。"""
    solver = _make_solver()
    solver.MANUAL_VOUCHER_WAIT_S = 5.0

    calls = {"n": 0}

    async def _fake_cookies():
        calls["n"] += 1
        # 第 2 次轮询时模拟用户拖过：票据头已被 _on_response 捕获
        if calls["n"] >= 2:
            solver._bx_voucher = "x5sec=manual_pass; Path=/;"
        return {"unb": "1"}

    async def _fake_settle(page, cookies):
        return {"unb": "1", "x5sec": "manual_pass"}

    solver._get_cookies = _fake_cookies
    solver._settle_x5sec = _fake_settle
    solver.page = _LivePage()

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert ok is True
    assert cookies == {"unb": "1", "x5sec": "manual_pass"}
    steps = [c.args[1:3] for c in solver._emit_step.call_args_list]
    assert ("manual_wait", "ok") in steps


@pytest.mark.asyncio
async def test_cdp_manual_wait_harvests_x5sec_from_jar():
    """人工拖过后 checkCookie 把 x5sec 写进 jar（无票据头）→ 轮询捕获。"""
    solver = _make_solver()
    solver.MANUAL_VOUCHER_WAIT_S = 5.0

    calls = {"n": 0}

    async def _fake_cookies():
        calls["n"] += 1
        if calls["n"] >= 2:
            return {"unb": "1", "x5sec": "jar_pass"}
        return {"unb": "1"}

    async def _fake_settle(page, cookies):
        raise AssertionError("settle should not be called without voucher")

    solver._get_cookies = _fake_cookies
    solver._settle_x5sec = _fake_settle
    solver.page = _LivePage()

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert ok is True
    assert cookies == {"unb": "1", "x5sec": "jar_pass"}


@pytest.mark.asyncio
async def test_cdp_manual_wait_expires_returns_failure():
    """等待期内用户始终没拖 → 超时返回失败，流程照旧降级。"""
    import time as _time
    solver = _make_solver()
    solver.MANUAL_VOUCHER_WAIT_S = 0.5

    async def _fake_cookies():
        return {"unb": "1"}

    solver._get_cookies = _fake_cookies
    solver.page = _LivePage()

    t0 = _time.monotonic()
    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)
    assert _time.monotonic() - t0 >= 0.4


@pytest.mark.asyncio
async def test_cdp_manual_wait_exits_when_page_closed():
    """用户中途关掉 Chrome → 立即退出等待，不再空转。"""
    solver = _make_solver()
    solver.MANUAL_VOUCHER_WAIT_S = 30.0

    async def _fake_cookies():
        return {"unb": "1"}

    class _ClosedPage:
        def is_closed(self):
            return True

    solver._get_cookies = _fake_cookies
    solver.page = _ClosedPage()

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)


@pytest.mark.asyncio
async def test_cdp_manual_wait_capped_by_watchdog_budget():
    """0.6.20: 自动阶段吃掉看门狗预算后，人工等待按剩余时间截断，
    不能等到一半被看门狗 cancel（cancel 出口不结算票据，成果整体丢弃）。"""
    import time as _time
    solver = _make_solver()
    solver.MANUAL_VOUCHER_WAIT_S = 300.0
    solver.SOLVE_WATCHDOG_TIMEOUT_S = 600.0
    # 自动阶段已耗 590s：剩余 10s 再扣 15s 余量 → 等待应立即让位（0s）
    solver._solve_t0 = _time.monotonic() - 590.0

    async def _fake_cookies():
        return {"unb": "1"}

    solver._get_cookies = _fake_cookies
    solver.page = _LivePage()

    t0 = _time.monotonic()
    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)
    assert _time.monotonic() - t0 < 5.0  # 未按 300s 空等


@pytest.mark.asyncio
async def test_cdp_manual_wait_capped_by_service_budget():
    """0.16.10: service 硬预算（170s）远小于看门狗（600s）与 manual_wait（300s）
    时，人工等待必须以 service 预算为界——否则 wait_for(170s) 会中途 cancel，
    把 300s 空等变成无结论的 solve_timeout（2026-12-02 实弹：submit t=17s、
    返回 t=187s，全程无结论）。"""
    import time as _time
    solver = _make_solver()
    solver.MANUAL_VOUCHER_WAIT_S = 300.0
    solver.SOLVE_WATCHDOG_TIMEOUT_S = 600.0
    solver.service_budget_s = 170.0
    # 自动阶段已耗 30s：按 170s 预算剩余 115s、按 600s 看门狗剩余 545s
    solver._solve_t0 = _time.monotonic() - 30.0

    async def _fake_cookies():
        return {"unb": "1"}

    solver._get_cookies = _fake_cookies

    class _ClosedPage:
        def is_closed(self):
            return True  # 闭环即 break，不真等 115s

    solver.page = _ClosedPage()

    t0 = _time.monotonic()
    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)
    assert _time.monotonic() - t0 < 5.0  # 未按 300s 空等

    started = [
        c for c in solver._emit_step.call_args_list
        if c.args == ("solve", "manual_wait", "started")
    ]
    assert started, "manual_wait started 未触发"
    timeout_s = started[-1].kwargs.get("timeout_s")
    # 剩余 = 170-30-25 = 115；若误用 600 看门狗则为 min(545,300)=300
    assert timeout_s == pytest.approx(115.0, abs=3.0), (
        f"manual_wait 未按 service 预算截断: timeout_s={timeout_s}"
    )


@pytest.mark.asyncio
async def test_cdp_manual_wait_uncapped_when_budget_plenty():
    """自动阶段很快（典型 ~90s）时，人工等待仍是足额配置值（此处用 1.2s 验证不被截断逻辑波及）。"""
    import time as _time
    solver = _make_solver()
    solver.MANUAL_VOUCHER_WAIT_S = 1.2
    solver.SOLVE_WATCHDOG_TIMEOUT_S = 600.0
    solver._solve_t0 = _time.monotonic() - 90.0  # 剩余 495s > 1.2s，不截断

    async def _fake_cookies():
        return {"unb": "1"}

    solver._get_cookies = _fake_cookies
    solver.page = _LivePage()

    t0 = _time.monotonic()
    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)
    assert _time.monotonic() - t0 >= 1.0  # 足额等待，未被预算逻辑提前砍掉


@pytest.mark.asyncio
async def test_provider_fail_with_voucher_skips_legacy_ceremony():
    """0.6.23: provider 拖动挣到票据但结果等待器没等到 → 直接收割，
    不再进 legacy 空耗 ~40s（15s 找滑块 + 重试轮；生产实测 17:59:04→17:59:47）。"""
    solver = _make_solver()
    solver._use_provider_mode = True
    solver.page = object()
    solver._provider = mock.MagicMock()
    solver._provider.name = "fake"

    async def _fake_detect(page):
        return True

    async def _fake_provider_solve(page):
        solver._bx_voucher = "x5sec=auto_pass; Path=/;"
        return False, None

    async def _legacy_should_not_run(url):
        raise AssertionError("legacy ceremony must be skipped when voucher captured")

    async def _fake_fallback(url):
        return True, {"unb": "1", "x5sec": "auto_pass"}

    solver._detect_and_init_provider = _fake_detect
    solver._solve_with_provider = _fake_provider_solve
    solver._run_legacy_solve_loop = _legacy_should_not_run
    solver._fallback_or_fail = _fake_fallback

    ok, cookies = await solver._run_solve_loop("https://x/punish?x5secdata=1")
    assert ok is True
    assert cookies == {"unb": "1", "x5sec": "auto_pass"}


@pytest.mark.asyncio
async def test_provider_fail_without_voucher_still_falls_back_to_legacy():
    """无票据时保持原语义：provider 失败仍进 legacy。"""
    solver = _make_solver()
    solver._use_provider_mode = True
    solver.page = object()
    solver._provider = mock.MagicMock()
    solver._provider.name = "fake"

    async def _fake_detect(page):
        return True

    async def _fake_provider_solve(page):
        return False, None

    async def _fake_legacy(url):
        return False, None

    solver._detect_and_init_provider = _fake_detect
    solver._solve_with_provider = _fake_provider_solve
    solver._run_legacy_solve_loop = _fake_legacy

    ok, cookies = await solver._run_solve_loop("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)


@pytest.mark.asyncio
async def test_generated_loop_harvests_voucher_mid_retries():
    """legacy 重试轮中票据出现（拖动实际已过、outcome 等待器没看到）→ 立即收割。"""
    solver = _make_solver()
    solver.page = object()
    solver.selectors = {"success_code": 0}
    solver.MAX_RETRIES = 3
    solver.trajectory_mode = "generated"  # 跳过 Phase A，直接进 generated 循环

    async def _true_wait(*a, **k):
        return True

    async def _noop_tap(page):
        return None

    async def _distance():
        return 258

    async def _noop_slide(distance, attempt, plan=None):
        return None

    attempts = {"n": 0}

    async def _fail_outcome(timeout, success_code):
        attempts["n"] += 1
        if attempts["n"] >= 2:
            solver._bx_voucher = "x5sec=mid_retry; Path=/;"
        return False, -1

    async def _fake_fallback(url):
        return True, {"unb": "1", "x5sec": "mid_retry"}

    solver._wait_slider = _true_wait
    solver._install_net_tap = _noop_tap
    solver._calc_distance_multi_source = _distance
    solver._do_slide = _noop_slide
    solver._wait_slide_outcome = _fail_outcome
    solver._fallback_or_fail = _fake_fallback

    ok, cookies = await solver._run_legacy_solve_loop("https://x/punish?x5secdata=1")
    assert ok is True
    assert cookies == {"unb": "1", "x5sec": "mid_retry"}
    assert attempts["n"] == 2  # 第 2 次失败后即短路，不再烧第 3 次


# ════════════════════════════════════════════════════════════
#  0.16.14：拼图通过判据的「曾见过挑战」前置 + 中英双语文案
# ════════════════════════════════════════════════════════════
# 生产根因（2026-12-05）：`_fallback_or_fail` 的拼图判据只认**英文**文案，
# z.ai 的验证码是**中文** → 「浮窗消失 + 无英文文案」在**第一次轮询**就成立
# → 268ms 内假报 pass! → 返回 200 空壳 success（无 captchaVerifyParam、无
# x5sec），调用方无法区分真假成功。
#
# 修复后的判据（三段组合，复用 ~/.zfind/slider_remote.py 已验证语义）：
#   ① 有挑战存在的证据（曾见过挑战 UI，或 provider 曾选中）
#   ② 当前无挑战 UI
#   ③ 页面无验证文案（中英双语 + 过期态）


class _StatePage:
    """按脚本回放 page.evaluate 返回的页面态快照。"""

    def __init__(self, states):
        self._states = list(states)
        self._i = 0

    def is_closed(self):
        return False

    async def evaluate(self, *args, **kwargs):
        if self._i < len(self._states):
            state = self._states[self._i]
            self._i += 1
            return state
        return self._states[-1]


def _state(popup=False, knob=False, legacy=False, challenge=None, passed=False,
           hooks_present=None, sdk_loaded=None, close_clicked=False):
    """构造一份页面态快照（字段与 challenge_state_js() 的返回一致）。

    0.16.15：新增 ``hooks_present``（DOM 痕迹）与 ``sdk_loaded``（SDK 全局）
    两个字段——fail-fast 判据要用。不显式传时按「挑战 UI 可见 ⇒ 有痕迹」
    推导：挑战在页面上，SDK 自然也加载了。
    0.16.17：新增 ``close_clicked``（用户点 X / Esc 关过弹窗），默认 False。
    """
    if hooks_present is None:
        hooks_present = bool(popup or knob or legacy)
    if sdk_loaded is None:
        sdk_loaded = bool(hooks_present)
    return {
        "popup_visible": popup,
        "knob_visible": knob,
        "legacy_knob_visible": legacy,
        "challenge": challenge,
        "passed": passed,
        "close_clicked": close_clicked,
        "scanned": True,
        "hooks_present": hooks_present,
        "sdk_loaded": sdk_loaded,
    }


def _make_manual_wait_solver(states, provider=None):
    solver = _make_solver()
    # 轮询间隔已在 _make_solver 里压到 20ms，0.5s 预算足够观察多轮态变化
    solver.MANUAL_VOUCHER_WAIT_S = 0.5
    solver.SOLVE_WATCHDOG_TIMEOUT_S = 600.0
    solver._provider = provider

    async def _fake_cookies():
        return {"unb": "1"}

    solver._get_cookies = _fake_cookies
    solver.page = _StatePage(states)
    return solver


@pytest.mark.asyncio
async def test_jigsaw_no_challenge_ever_seen_must_not_pass():
    """回归 0.16.14 生产根因：页面**从未出现过**挑战 → 不得判 pass。

    旧判据（浮窗消失 + 无英文文案）在第一次轮询就成立 → 268ms 假报
    pass! → 200 空壳 success。修复后必须一路等到 manual wait 超时。
    """
    solver = _make_manual_wait_solver([_state(popup=False, knob=False)])

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)
    names = [c.args[0] for c in solver._emit_telemetry_event.call_args_list]
    assert "fallback_skipped" in names


@pytest.mark.asyncio
async def test_jigsaw_seen_then_gone_without_text_passes():
    """见过浮窗 → 收起 + 无验证文案 → 判 pass（正常人工拖过路径）。"""
    solver = _make_manual_wait_solver([
        _state(popup=True, knob=True),
        _state(popup=False, knob=False, challenge=None),
    ])

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert ok is True
    assert cookies == {"unb": "1"}
    steps = [c.args[1:3] for c in solver._emit_step.call_args_list]
    assert ("manual_wait", "ok") in steps


@pytest.mark.asyncio
async def test_jigsaw_seen_then_gone_with_chinese_text_must_not_pass():
    """见过浮窗 → 收起但**中文**验证文案仍在 → 不得判 pass。

    旧判据只认英文，中文文案恒被漏掉 → 误判通过。
    """
    solver = _make_manual_wait_solver([
        _state(popup=True, knob=True),
        _state(popup=False, knob=False, challenge="请完成安全验证"),
    ])

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)


@pytest.mark.asyncio
async def test_jigsaw_expired_tip_must_not_pass():
    """过期态文案「验证超时」→ 不得判 pass（挑战已失效，不是通过）。"""
    solver = _make_manual_wait_solver([
        _state(popup=True, knob=True),
        _state(popup=False, knob=False, challenge="验证超时"),
    ])

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)


@pytest.mark.asyncio
async def test_jigsaw_provider_selected_alone_no_longer_passes():
    """0.16.17：provider 曾选中只是辅助证据，不能单独放行。

    过期恢复关闭弹窗后 UI 已消失、无文案 → 0.16.15 判据会在第一次轮询
    就判通过（空壳成功）。只有 seen_challenge（UI 曾可见）才是「UI 消失
    即通过」的充分证据。
    """
    provider = mock.MagicMock()
    provider.name = "aliyun"
    solver = _make_manual_wait_solver(
        [_state(popup=False, knob=False, challenge=None)],
        provider=provider,
    )

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)
    reasons = _wait_abort_reasons(solver)
    assert "no_manual_pass" in reasons


@pytest.mark.asyncio
async def test_jigsaw_success_text_with_popup_still_visible_passes():
    """SDK 通过后可能**保留**浮窗只把文案改成「验证通过」→ 判 pass。

    对齐 provider 口径（_SUCCESS_PAT）。浮窗可见但 SDK 已报成功时，
    不能因为「浮窗还在」就把已通过的页面当没通过，白等满 300s。
    """
    solver = _make_manual_wait_solver([
        _state(popup=True, knob=True),
        _state(popup=True, knob=False, challenge=None, passed=True),
    ])

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert ok is True
    assert cookies == {"unb": "1"}


@pytest.mark.asyncio
async def test_jigsaw_popup_visible_without_success_text_must_not_pass():
    """浮窗还在、文案也不是成功文案 → 挑战未结束 → 不得判 pass。"""
    solver = _make_manual_wait_solver([
        _state(popup=True, knob=True),
        _state(popup=True, knob=False, challenge=None, passed=False),
    ])

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)


@pytest.mark.asyncio
async def test_jigsaw_close_clicked_after_seen_challenge_must_not_pass():
    """0.16.17：用户点 X / Esc 关掉弹窗（SDK 清理移除 DOM）→ 不得判 pass。

    旧判据下「见过挑战 + UI 消失 + 无文案」会被判成功，但页面根本没通过。
    """
    solver = _make_manual_wait_solver([
        _state(popup=True, knob=True),
        _state(popup=False, knob=False, challenge=None, close_clicked=True),
    ])

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)
    assert "no_manual_pass" in _wait_abort_reasons(solver)


@pytest.mark.asyncio
async def test_jigsaw_close_clicked_with_success_text_still_passes():
    """SDK 已报成功文案时，用户随后关掉浮窗不影响通过。"""
    solver = _make_manual_wait_solver([
        _state(popup=True, knob=True),
        _state(popup=True, knob=False, challenge=None, passed=True, close_clicked=True),
    ])

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert ok is True
    assert cookies == {"unb": "1"}


@pytest.mark.asyncio
async def test_challenge_state_js_renders_markers_and_selectors():
    """模板占位必须被渲染成合法 JS（选择器 + 中文标记 + 成功文案）。"""
    from slidex.solver import _challenge_state_js

    js = _challenge_state_js()
    assert "%POPUP%" not in js
    assert "%KNOB%" not in js
    assert "%LEGACY%" not in js
    assert "%MARKERS%" not in js
    assert "%SUCCESS%" not in js
    assert "#aliyunCaptcha-window-float" in js
    assert "#nc_1_n1z" in js
    assert "请完成安全验证" in js
    assert "验证超时" in js
    assert "验证通过" in js


@pytest.mark.asyncio
async def test_challenge_state_js_reads_each_text_slot_separately():
    """四个文案槽位必须**分别**读——逗号选择器只返回文档序第一个命中元素。

    0.16.14：合成一条 querySelector 会漏掉真正承载成功/挑战文案的那一个
    （provider 自己就是四路分开读的：sliding_text / sliding_text_box /
    error_tip / captcha_text）。
    """
    from slidex.solver import _CHALLENGE_STATE_JS

    for sel in ("#aliyunCaptcha-captcha-text", "#aliyunCaptcha-errorTip",
                "#aliyunCaptcha-sliding-text-box", "#aliyunCaptcha-sliding-text"):
        assert sel in _CHALLENGE_STATE_JS, f"缺少文案槽位 {sel}"
    # 不得用逗号合成一条选择器取文案
    assert "'#aliyunCaptcha-captcha-text, #aliyunCaptcha-errorTip'" not in _CHALLENGE_STATE_JS


# ════════════════════════════════════════════════════════════
#  0.16.15：fail-fast —— 页面彻底没有验证码时不必烧满人工等待预算
# ════════════════════════════════════════════════════════════
# 0.16.14 实测：页面无挑战时人工等待烧满 ~128s 才诚实失败（整体 145.9s），
# 调用方 SOLVE_TIMEOUT_S=180 因此没有余量去试备站。0.16.15 在「页面彻底
# 没有验证码」（DOM 痕迹与 SDK 全局都缺席）+ 从未见过挑战 + provider 未选中
# 时提前放弃。


def _make_fail_fast_solver(states, provider=None):
    solver = _make_manual_wait_solver(states, provider=provider)
    solver.MANUAL_VOUCHER_WAIT_S = 1.0       # 预算足够：只有 fail-fast 能让它提前返回
    solver.NO_CHALLENGE_MIN_POLLS = 3
    solver.NO_CHALLENGE_GRACE_S = 0.0        # 宽限期归零：只验轮次门槛
    return solver


def _wait_abort_reasons(solver):
    """取出 manual_wait 失败时上报的 reason（_emit_step 的 keyword 传参）。"""
    return [c.kwargs.get("reason") for c in solver._emit_step.call_args_list
            if c.args and c.args[1] == "manual_wait"]


@pytest.mark.asyncio
async def test_manual_wait_fails_fast_when_page_has_no_captcha_at_all():
    """页面彻底没有验证码 → 提前放弃（归因 no_challenge_present），不烧满预算。"""
    solver = _make_fail_fast_solver([
        _state(popup=False, knob=False, hooks_present=False, sdk_loaded=False),
    ])

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)
    assert "no_challenge_present" in _wait_abort_reasons(solver)


@pytest.mark.asyncio
async def test_manual_wait_does_not_fail_fast_when_sdk_loaded_but_no_challenge_yet():
    """SDK 已加载但挑战还没弹 → **不得**提前放弃（挑战可能随时出现）。

    只看 DOM 痕迹会误杀这一档：SDK 在、挑战还没渲染，DOM 里当然没有痕迹。
    """
    solver = _make_fail_fast_solver([
        _state(popup=False, knob=False, hooks_present=False, sdk_loaded=True),
    ])

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert (ok, cookies) == (False, None)
    reasons = _wait_abort_reasons(solver)
    assert "no_challenge_present" not in reasons
    assert "no_manual_pass" in reasons


@pytest.mark.asyncio
async def test_manual_wait_does_not_fail_fast_after_seen_challenge():
    """曾见过挑战 → 即使痕迹随后消失，也**不得**提前放弃（浮窗收起正是通过信号）。"""
    solver = _make_fail_fast_solver([
        _state(popup=True, knob=True),
        _state(popup=False, knob=False, hooks_present=False, sdk_loaded=False),
    ])

    ok, cookies = await solver._fallback_or_fail("https://x/punish?x5secdata=1")
    assert ok is True
    assert cookies == {"unb": "1"}


# ════════════════════════════════════════════════════════════
#  0.16.17：remote fallback 成功必须标记 outcome
# ════════════════════════════════════════════════════════════
# _success_record 依赖 outcome 归因（provider_pass / legacy_pass / remote_pass
# 等）。remote 兜底是最常见的成功出口之一，漏标会让 successes.jsonl 里的
# outcome 记成 "unknown"，复盘时无法区分「自动通过」与「远程人工通过」。


@pytest.mark.asyncio
async def test_remote_fallback_success_sets_outcome(monkeypatch):
    from slidex.config import SlidexConfig
    from slidex.remote import captcha_controller

    solver = SliderSolver.__new__(SliderSolver)
    solver.pure_user_id = "t"
    solver.cookie_id = "t"
    solver._is_cdp_mode = False
    solver._provider = None
    solver._bx_voucher = None
    solver.page = object()
    solver._notification_callback = None
    solver._success_outcome = None
    solver._success_extra = None
    solver._telemetry_summary = {}
    solver.last_fallback_used = None
    solver._config = SlidexConfig(
        remote_captcha_timeout=1,
        remote_captcha_poll_interval=0,
    )
    solver._emit_step = mock.MagicMock()
    solver._emit_telemetry_event = mock.MagicMock()

    async def _fake_cookies():
        return {"unb": "1", "x5sec": "ticket"}

    solver._get_cookies = _fake_cookies
    solver._requires_validation_cookie = lambda url: True
    solver._has_validation_cookie = staticmethod(lambda cookies: True)

    monkeypatch.setattr(
        captcha_controller, "create_session",
        mock.AsyncMock(return_value={"token": "token"}),
    )
    monkeypatch.setattr(captcha_controller, "check_completion", mock.AsyncMock(return_value=True))
    monkeypatch.setattr(captcha_controller, "finish_recording", mock.Mock(return_value=None))
    monkeypatch.setattr(captcha_controller, "close_session", mock.AsyncMock())

    ok, cookies = await solver._fallback_to_remote("https://x/punish?x5secdata=1")

    assert ok is True
    assert cookies == {"unb": "1", "x5sec": "ticket"}
    assert solver._success_outcome == "remote_pass"


# ════════════════════════════════════════════════════════════
#  0.16.17：遥测写入在锁超时后必须丢弃（不得写进将替换的旧 inode）
# ════════════════════════════════════════════════════════════
# 产物清理会原子替换 events.jsonl（换 inode）。写入方拿不到锁时若仍
# open("a") 写入，那几行会落进已被 unlink 的旧 inode → 凭空消失。
# 拿不到锁时正确行为是丢弃本次写入（可告警），绝不抛异常。


@pytest.mark.asyncio
async def test_telemetry_write_discards_when_lock_not_acquired(tmp_path, monkeypatch):
    import contextlib

    import slidex.solver as solver_mod
    from slidex.config import SlidexConfig

    events_path = tmp_path / "events.jsonl"

    @contextlib.contextmanager
    def _denied_lock(target, **_kwargs):
        yield False  # 拿不到锁（超时 / 无 fcntl）

    monkeypatch.setattr(solver_mod, "file_lock", _denied_lock)
    # 每进程只告警一次：重置标记以便本用例可观察 warning
    monkeypatch.setattr(solver_mod, "_telemetry_lock_warned", False)

    config = SlidexConfig()
    config.telemetry_enabled = True
    config.get_telemetry_dir = lambda: str(tmp_path)

    solver = SliderSolver(provider="legacy", config=config)
    # 不抛异常
    solver._write_telemetry_record({"event": "probe", "run_id": "r1"})

    assert not events_path.exists(), "锁未获得时不得 open('a') 写入"


@pytest.mark.asyncio
async def test_telemetry_write_still_works_when_lock_acquired(tmp_path, monkeypatch):
    """拿得到锁时照常写（确认 acquired 检查没把正常路径写坏）。"""
    from slidex.config import SlidexConfig

    events_path = tmp_path / "events.jsonl"

    config = SlidexConfig()
    config.telemetry_enabled = True
    config.get_telemetry_dir = lambda: str(tmp_path)

    solver = SliderSolver(provider="legacy", config=config)
    solver._write_telemetry_record({"event": "probe", "run_id": "r1"})

    assert events_path.exists()
    assert '"event": "probe"' in events_path.read_text(encoding="utf-8")
