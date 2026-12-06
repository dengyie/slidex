"""0.16.15：挑战判据唯一真源（slidex/challenge.py）的纯函数单测。

判据原先内联在 ``SliderSolver._fallback_or_fail`` 里，与 asyncio/浏览器
生命周期耦合，只能靠端到端弹窗夹具覆盖；改一处判据无法证明没改坏另一处。
0.16.15 把它抽成 ``slidex/challenge.py``，本文件把「什么算通过 / 什么算
页面没有验证码」逐条钉死。

生产根因背景（2026-12-05）：0.16.13 的拼图判据只认**英文**文案，而 z.ai
的验证码是**中文**（upLang.cn 实弹 POPUP_TITLE='请完成安全验证'）→ 中文
页面上「浮窗消失 + 无文案」在第一次轮询就成立 → 268ms 内假报 pass! →
200 空壳 success（无 captchaVerifyParam、无 x5sec），调用方无法区分真假
成功。
"""

import pytest

from slidex.challenge import (
    CAPTCHA_HOOK_SELECTORS,
    CHALLENGE_STATE_JS,
    CHALLENGE_SUCCESS_MARKERS,
    CHALLENGE_TEXT_MARKERS,
    CHALLENGE_UI_SELECTORS,
    FAIL_REASON_CHALLENGE_TEXT,
    FAIL_REASON_CHALLENGE_UI,
    FAIL_REASON_CLOSED,
    FAIL_REASON_NO_EVIDENCE,
    FAIL_REASON_NO_STATE,
    NO_CHALLENGE_GRACE_S,
    NO_CHALLENGE_MIN_POLLS,
    PASS_REASON_PASSED,
    PASS_REASON_PASSED_TEXT,
    challenge_state_js,
    judge_jigsaw_pass,
    page_has_captcha_hooks,
    page_has_no_captcha_evidence,
)


def _state(popup=False, knob=False, legacy=False, challenge=None, passed=False,
           hooks_present=None, sdk_loaded=None, close_clicked=False):
    """构造一份页面态快照（字段与 challenge_state_js() 的返回一致）。

    ``hooks_present`` / ``sdk_loaded`` 默认跟随「挑战 UI 是否可见」推导，
    便于只关心判据的用例；需要单独控制时显式传参。
    ``close_clicked`` 默认 False（0.16.17 新增：用户点 X / Esc 关掉挑战）。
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


# ════════════════════════════════════════════════════════════
#  文案口径
# ════════════════════════════════════════════════════════════


def test_challenge_markers_cover_chinese_and_expired():
    """中文 + 失败态 + 过期态 + 英文四套口径都得在（0.16.13 只认英文 → 假成功）。"""
    for cn in ("请完成安全验证", "请拖动滑块完成拼图", "请拖动滑块还原整张图片",
               "请按住滑块", "点击开始验证"):
        assert cn in CHALLENGE_TEXT_MARKERS
    # 失败态：拖了但没过（provider _FAIL_PAT 的精确子集）——缺了它，
    # 「验证失败」文案 + 浮窗收起会被判成通过。
    for failed in ("验证失败", "verification failed"):
        assert failed in CHALLENGE_TEXT_MARKERS
    for expired in ("验证超时", "请关闭后重试", "请点击重试"):
        assert expired in CHALLENGE_TEXT_MARKERS
    for en in ("please complete security verification",
               "please drag the slider to complete the puzzle"):
        assert en in CHALLENGE_TEXT_MARKERS
    # 页面-wide 扫描不得收裸「失败」：账号页的「领取失败」通知会让判据永远不过。
    assert "失败" not in CHALLENGE_TEXT_MARKERS


def test_success_markers_are_disjoint_from_challenge_markers():
    """成功文案不得同时是挑战文案——否则「已通过」永远被当成「仍在挑战」。"""
    assert not (set(CHALLENGE_SUCCESS_MARKERS) & set(CHALLENGE_TEXT_MARKERS))


def test_state_js_renders_all_placeholders():
    """模板占位符必须全部被替换（漏一个就是 JS 语法错误）。"""
    js = challenge_state_js()
    for ph in ("%POPUP%", "%KNOB%", "%LEGACY%", "%MARKERS%", "%SUCCESS%", "%HOOKS%"):
        assert ph not in js, f"占位符 {ph} 未被渲染"
    assert CHALLENGE_UI_SELECTORS["popup"] in js
    assert CHALLENGE_UI_SELECTORS["knob"] in js
    assert CHALLENGE_UI_SELECTORS["legacy_knob"] in js


def test_state_js_computes_hooks_before_ui_short_circuit():
    """验证码痕迹必须在「挑战 UI 可见」的短路**之前**计算。

    短路分支（scanned:false）里挑战 UI 明明在，若痕迹只算在短路之后，
    该分支就永远拿不到痕迹信息。
    """
    js = CHALLENGE_STATE_JS
    assert "hooks_present" in js
    hooks_at = js.index("let hooks_present = false;")
    short_at = js.index("scanned: false")
    assert hooks_at < short_at, "hooks_present 必须早于挑战 UI 短路分支"


def test_state_js_reads_four_text_slots_separately():
    """四个文案槽位分别读——逗号选择器只返回文档序第一个命中元素。"""
    js = challenge_state_js()
    for sel in ("#aliyunCaptcha-captcha-text", "#aliyunCaptcha-errorTip",
                "#aliyunCaptcha-sliding-text-box", "#aliyunCaptcha-sliding-text"):
        assert sel in js


def test_state_js_installs_once_close_watcher():
    """0.16.17：快照 JS 必须带一次性关闭观察器（防重复注册 + capture 监听
    click/keydown + close_clicked 回传）。缺了它，「点 X / Esc 关弹窗」
    会被旧判据当成通过（0.16.17 假成功路径 a）。"""
    js = challenge_state_js()
    # 一次性注册闸
    assert "__slidexCloseWatch" in js
    # 命中关闭元素 / Esc → 置位标记
    assert "__slidexChallengeCloseClicked" in js
    assert "#aliyunCaptcha-btn-close" in js
    assert ".aliyunCaptcha-close" in js
    assert "Escape" in js
    # capture 阶段监听（挑战 DOM 在 SDK 清理时移除后事件仍能到 document）
    assert "document.addEventListener('click'" in js
    assert "document.addEventListener('keydown'" in js
    # 快照回传
    assert "close_clicked" in js


# ════════════════════════════════════════════════════════════
#  三段组合判据
# ════════════════════════════════════════════════════════════


def test_no_evidence_never_passes():
    """从未见过挑战且 provider 未选中 → 绝不判过（0.16.13 假成功根因）。"""
    ok, reason = judge_jigsaw_pass(
        _state(), seen_challenge=False, provider_selected=False)
    assert ok is False
    assert reason == FAIL_REASON_NO_EVIDENCE


def test_seen_challenge_then_cleared_passes():
    """见过浮窗 → 收起 + 无验证文案 → 判过（正常人工拖过路径）。"""
    ok, reason = judge_jigsaw_pass(
        _state(), seen_challenge=True, provider_selected=False)
    assert ok is True
    assert reason == PASS_REASON_PASSED


def test_provider_selected_alone_is_not_sufficient():
    """provider 曾选中不再单独放行（0.16.17）。

    provider 过期后自己会去关弹窗恢复——「UI 已消失 + 无文案」此时更可能
    是 provider 关掉了弹窗而不是人拖过了。只有 ``seen_challenge`` 才能做
    「UI 消失即通过」的证据；provider 选中只作为辅助信息保留。
    """
    ok, reason = judge_jigsaw_pass(
        _state(), seen_challenge=False, provider_selected=True)
    assert ok is False
    assert reason == FAIL_REASON_NO_EVIDENCE
    # 有 UC 证据仍可通过——provider 只是不再**单独**放行
    ok, reason = judge_jigsaw_pass(
        _state(), seen_challenge=True, provider_selected=True)
    assert ok is True
    assert reason == PASS_REASON_PASSED


@pytest.mark.parametrize("text", [
    "请完成安全验证",          # 中文（0.16.13 漏掉的就是它）
    "请拖动滑块完成拼图",
    "请拖动滑块还原整张图片",
    "验证超时",                # 过期态：挑战失效，不是通过
    "请关闭后重试",
    "验证失败",                # 失败态：拖了但没过，不是通过
    "verification failed",
    "please complete security verification",
])
def test_residual_challenge_text_blocks_pass(text):
    """见过挑战 → 收起但验证文案仍在 → 不得判过（中英双语 + 过期态）。"""
    ok, reason = judge_jigsaw_pass(
        _state(challenge=text), seen_challenge=True, provider_selected=False)
    assert ok is False
    assert reason == FAIL_REASON_CHALLENGE_TEXT


def test_visible_challenge_ui_blocks_pass():
    """挑战 UI 仍在且无成功文案 → 不得判过。"""
    ok, reason = judge_jigsaw_pass(
        _state(popup=True, knob=True), seen_challenge=True, provider_selected=False)
    assert ok is False
    assert reason == FAIL_REASON_CHALLENGE_UI


def test_success_text_passes_while_challenge_ui_still_visible():
    """SDK 通过后可能**保留**浮窗只改文案 → 「浮窗还在」不等于没过。"""
    ok, reason = judge_jigsaw_pass(
        _state(popup=True, knob=True, passed=True),
        seen_challenge=True, provider_selected=False)
    assert ok is True
    assert reason == PASS_REASON_PASSED_TEXT


def test_missing_state_is_not_a_pass():
    """拿不到页面态 → 一律不判过（宁缺勿假）。"""
    ok, reason = judge_jigsaw_pass(None, seen_challenge=True, provider_selected=True)
    assert ok is False
    assert reason == FAIL_REASON_NO_STATE


# ════════════════════════════════════════════════════════════
#  0.16.17：关闭动作观察器 —— 点 X / Esc 关弹窗不得被判成功
# ════════════════════════════════════════════════════════════
# 风险路径 a：用户点弹窗 X / 按 Esc 关闭挑战（SDK 清理会移除 DOM）——
# 「见过挑战 + UI 消失 + 无文案」在旧判据下直接通过，但页面根本没通过。
# 风险路径 b：provider 过期恢复关闭弹窗后，UI 已消失、无文案 → 第一次
# 轮询就判通过（空壳成功）。两 path 都由 close_clicked 收紧。


def test_close_clicked_without_pass_text_must_not_pass():
    """close_clicked 为真且无成功文案 → 不得判过（点 X / Esc 关弹窗）。"""
    ok, reason = judge_jigsaw_pass(
        _state(close_clicked=True), seen_challenge=True, provider_selected=False)
    assert ok is False
    assert reason == FAIL_REASON_CLOSED


def test_close_clicked_does_not_override_success_text():
    """已出现成功文案时，关闭动作不影响通过（SDK 报成功后浮窗可被关掉）。"""
    ok, reason = judge_jigsaw_pass(
        _state(close_clicked=True, passed=True),
        seen_challenge=True, provider_selected=False)
    assert ok is True
    assert reason == PASS_REASON_PASSED_TEXT


def test_close_clicked_without_any_evidence_reports_closed():
    """没证据 + 关过弹窗 → 仍按 closed_without_pass 归因（比 no_evidence 更准）。"""
    ok, reason = judge_jigsaw_pass(
        _state(close_clicked=True), seen_challenge=False, provider_selected=True)
    assert ok is False
    assert reason == FAIL_REASON_CLOSED


def test_missing_close_clicked_key_treated_as_false():
    """旧版快照没有 close_clicked 键 → 按 False 处理（向后兼容）。"""
    state = _state()
    state.pop("close_clicked")
    ok, reason = judge_jigsaw_pass(
        state, seen_challenge=True, provider_selected=False)
    assert ok is True
    assert reason == PASS_REASON_PASSED


# ════════════════════════════════════════════════════════════
#  fail-fast 判据（页面彻底没有验证码 → 不必烧满人工等待预算）
# ════════════════════════════════════════════════════════════


def test_no_evidence_requires_both_signals_absent():
    """DOM 痕迹与 SDK 全局**同时**缺席，才算「这页没有验证码」。"""
    assert page_has_no_captcha_evidence(_state(hooks_present=False, sdk_loaded=False)) is True
    # SDK 只是被引入 → 挑战仍可能随时弹出，不能判「没有验证码」
    assert page_has_no_captcha_evidence(_state(hooks_present=False, sdk_loaded=True)) is False
    # DOM 里已有验证码组件 → 显然不是「没有验证码」
    assert page_has_no_captcha_evidence(_state(hooks_present=True, sdk_loaded=False)) is False


def test_no_evidence_refuses_to_guess_when_keys_missing():
    """缺键的页面态（第三方拼接 / 旧版快照）→ 不作「没有验证码」的断言。

    否则 fail-fast 会把一个真在解的挑战误杀。
    """
    assert page_has_no_captcha_evidence({"popup_visible": False}) is False
    assert page_has_no_captcha_evidence(None) is False
    assert page_has_no_captcha_evidence("not-a-dict") is False


def test_captcha_hooks_reports_dom_trace():
    """hooks = DOM 痕迹（SDK 渲染过验证码组件），与 SDK 全局是两回事。"""
    assert page_has_captcha_hooks(_state(hooks_present=True, sdk_loaded=False)) is True
    assert page_has_captcha_hooks(_state(hooks_present=False, sdk_loaded=True)) is False
    assert page_has_captcha_hooks(None) is False


def test_hook_selectors_cover_both_sdk_families():
    """钩子必须同时覆盖 aliyunCaptcha 2.0 与经典 AWSC nc.js 两族。"""
    joined = " ".join(CAPTCHA_HOOK_SELECTORS)
    assert "aliyunCaptcha" in joined
    assert "nc_1_n1z" in joined


def test_sdk_loaded_covers_all_known_globals():
    """SDK 全局探测必须覆盖四族：AliyunCaptcha / GeeTest / NoCaptcha /
    经典 AWSC nc（window.nc / window.AWSC）。

    少一个全局 = 该族页面「SDK 只在但挑战还没弹」时被 fail-fast 误杀
    （hooks_present 与 sdk_loaded 同时缺席是 fail-fast 的充要条件）。
    """
    js = CHALLENGE_STATE_JS
    for g in ("window.AliyunCaptcha", "window.initAliyunCaptcha",
              "window.initGeeTest", "window.initNoCaptcha",
              "window.nc", "window.AWSC"):
        assert g in js, f"SDK 全局 {g} 未纳入 sdk_loaded"


def test_fail_fast_thresholds_are_sane():
    """门槛不得松到「一次轮询就放弃」或紧到「比等待预算还长」。"""
    assert NO_CHALLENGE_MIN_POLLS >= 2
    assert 0 < NO_CHALLENGE_GRACE_S <= 60
