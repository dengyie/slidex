"""挑战判据唯一真源（0.16.17）。

0.16.14 之前，滑块「是否通过」的判据散落在 ``slidex/solver.py`` 内部：
文案标记、UI 选择器、页面态 JS 快照、以及三段组合判据，全部内联在
``SliderSolver._fallback_or_fail`` 的 CDP 人工等待分支里。后果有两个：

1. **不可单测**——判据与 asyncio/浏览器生命周期耦合，只能靠端到端弹窗
   夹具覆盖；改一处判据无法证明没改坏另一处。
2. **重复实现**——调用方 ``~/.zfind/slider_remote.py`` 为了独立判断
   「浮窗是否收起」，不得不自己抄一份文案标记（且只抄了英文，中文页恒
   false → 假通过风险）。两份口径必然漂移。

0.16.15 把判据抽到本模块，成为**唯一真源**：
``solver.py`` 引用这里的常量与纯函数；调用方按需 import 同一份文案口径。
本模块不依赖 playwright / asyncio，可直接单测。

三段组合判据（``judge_jigsaw_pass``）——0.16.17 起收紧为：

① SDK 已改成成功文案（``passed``）→ 直接通过，且**不要求** seen_challenge
  （成功文案本身就是正向证据）；
② 关掉动作否决：``close_clicked`` 为真且无成功文案 → 不通过
  （``closed_without_pass``）——用户点弹窗 X / 按 Esc 时 SDK 清理会移除
  DOM，「见过挑战 + UI 消失 + 无文案」不能算作通过；
③ 无成功文案时，**只有** ``seen_challenge``（曾见过挑战 UI）才可作为
  「UI 消失即通过」的证据；``provider_selected`` 不再单独放行（provider
  过期恢复会自己关掉弹窗，留下的正是「UI 已消失、无文案」的空壳态）；
④ 页面无验证文案（中英双语 + 过期态）；
⑤ 挑战 UI 已收起，**或** SDK 已把文案改成成功文案。

缺 ①/③ → 从未出现过挑战的页面在第一次轮询就判 pass（0.16.13 的 268ms
假成功 → 200 空壳 success，无 param 无 x5sec）；缺 ④ → 浮窗被 X 关掉但
文案仍在时误判通过；缺 ⑤ → 人拖通过但浮窗仍在时误判失败。0.16.17 新增
的关闭观察器（``CHALLENGE_STATE_JS`` 里一次注册、capture 监听）正是为了
堵住「点 X / Esc 关弹窗」与「provider 自行关弹窗」两条假成功路径。

另附 **fail-fast** 判据（``page_has_captcha_hooks`` +
``NO_CHALLENGE_MIN_POLLS`` / ``NO_CHALLENGE_GRACE_S``）：页面压根没有
验证码痕迹时不必烧满人工等待预算（0.16.14 实测 145.9s 诚实失败，
调用方 ``SOLVE_TIMEOUT_S=180`` 因此没有余量去试备站）。
"""

from __future__ import annotations

import json
from typing import Any

__all__ = [
    "CAPTCHA_HOOK_SELECTORS",
    "CHALLENGE_STATE_JS",
    "CHALLENGE_SUCCESS_MARKERS",
    "CHALLENGE_TEXT_MARKERS",
    "CHALLENGE_UI_SELECTORS",
    "NO_CHALLENGE_GRACE_S",
    "NO_CHALLENGE_MIN_POLLS",
    "FAIL_REASON_CHALLENGE_TEXT",
    "FAIL_REASON_CHALLENGE_UI",
    "FAIL_REASON_CLOSED",
    "FAIL_REASON_NO_EVIDENCE",
    "FAIL_REASON_NO_STATE",
    "PASS_REASON_PASSED",
    "PASS_REASON_PASSED_TEXT",
    "challenge_state_js",
    "judge_jigsaw_pass",
    "page_has_captcha_hooks",
    "page_has_no_captcha_evidence",
]


# ════════════════════════════════════════════════════════════
#  挑战文案标记
# ════════════════════════════════════════════════════════════
# 0.16.14 根因：拼图通过判据只认**英文**文案
# （'Please complete security verification' / 'Please drag the slider to
# complete the puzzle'），而 z.ai 的验证码是**中文**（SDK upLang.cn 实弹：
# POPUP_TITLE='请完成安全验证'、PUZZLE_TIP='请拖动滑块完成拼图'、
# INPAINTING_TIP='请拖动滑块还原整张图片'）。中文页面上 ask 恒为 false
# → 「浮窗消失 + 无文案」在**第一次轮询**就成立 → 268ms 内假报 pass!
# （生产实弹：legacy 失败 02:18:24.360 → pass! 02:18:24.628），返回的
# 200 {"result":"success"} 里既无 captchaVerifyParam 也无 x5sec——调用方
# 无法区分真假成功（空壳成功）。
#
# 这里补齐中英双语 + 过期态标记（口径对齐
# providers/aliyun_captcha_js.py::_EXPIRED_TIP_MARKERS 与
# tools/probe_expired_sdk.py 的 upLang.cn 权威串，不另造常量）。
CHALLENGE_TEXT_MARKERS = (
    # ── 中文（z.ai upLang.cn 权威口径）──
    "请完成安全验证",
    "请拖动滑块完成拼图",
    "请拖动滑块还原整张图片",
    "请按住滑块",
    "点击开始验证",
    # ── 失败态（0.16.16；对齐 provider _FAIL_PAT 的**精确**串：页面-wide
    #    扫描不能收裸「失败」——会被「领取失败」一类无关文案污染，永远判不过）──
    "验证失败",
    "verification failed",
    # ── 过期态（对齐 _EXPIRED_TIP_MARKERS）──
    "验证超时",
    "超时，请",
    "请关闭后重试",
    "请点击重试",
    # ── 英文（保留旧口径）──
    "please complete security verification",
    "please drag the slider to complete the puzzle",
    "timed out",
    "close and retry",
    "click to retry",
)

# 成功文案（对齐 providers/aliyun_captcha_js.py::_SUCCESS_PAT）：
# 通过后 SDK 可能**保留**浮窗只把文案改成「验证通过」——所以「浮窗还在」
# 不等于没过，这些串是「已经过了」的正向证据，必须与挑战文案区分开。
CHALLENGE_SUCCESS_MARKERS = (
    "验证通过",
    "验证成功",
    "verification success",
    "verified",
)

# 挑战 UI 选择器（语言无关）：
#   aliyunCaptcha.js —— 弹窗浮窗 + knob
#   经典 AWSC nc.js  —— legacy knob（判「挑战仍在」用，见 _legacy_path_is_useless）
CHALLENGE_UI_SELECTORS = {
    "popup": "#aliyunCaptcha-window-float, #aliyunCaptcha-window-popup",
    "knob": "#aliyunCaptcha-sliding-slider, #aliyunCaptcha-sliding-body",
    "legacy_knob": "#nc_1_n1z, .nc_iconfont, .btn_slide, .sm-btn",
}

# 0.16.15：**语言无关**的「页面存在验证码痕迹」钩子（DOM 存在性，不是可见性）。
#
# 用途：fail-fast——页面压根没有验证码时，人工等待分支没有等下去的意义
# （0.16.14 实测白烧 145.9s）。文案匹配做不到这件事：文案是**动态**的，
# 挑战还没弹出来时页面上自然没有文案；DOM 钩子则只要 SDK 挂载过就存在。
#
# 与 CHALLENGE_UI_SELECTORS 的区别：
#   UI_SELECTORS  = 「挑战**正挂在屏幕上**」（判通过用，要看可见性）
#   HOOK_SELECTORS = 「页面**曾经加载过**验证码 SDK」（判有无挑战用，只看存在性）
#
# 命中口径对齐 provider 的 DOM 前缀（providers/aliyun_captcha_js.py）：
# aliyunCaptcha-* 一族 + 经典 AWSC nc.js 一族。window.AliyunCaptcha 全局
# 也算痕迹——SDK 被引入即说明本页登记了验证码能力。
CAPTCHA_HOOK_SELECTORS = (
    # aliyunCaptcha.js 2.0（弹窗拼图）
    "#aliyunCaptcha-window-float",
    "#aliyunCaptcha-window-popup",
    "#aliyunCaptcha-sliding-slider",
    "#aliyunCaptcha-sliding-body",
    "#aliyunCaptcha-captcha-text",
    "#aliyunCaptcha-errorTip",
    "#aliyunCaptcha-sliding-text-box",
    "#aliyunCaptcha-sliding-text",
    "#aliyunCaptcha-img",
    "#aliyunCaptcha-puzzle",
    "#aliyunCaptcha-btn-close",
    "#aliyunCaptcha-btn-refresh",
    # 经典 AWSC nc.js
    "#nc_1_n1z",
    ".nc_iconfont",
    ".btn_slide",
    ".sm-btn",
    ".nc-container",
)

# 页面态快照——一次 evaluate 拿全「浮窗/knob/legacy knob 可见性 + 验证文案
# + 成功文案 + 验证码痕迹」，避免多次 querySelector 往返（0.14.2 起的短路
# 优化保留：挑战 UI 还在时**不**扫全 DOM 文案，那是最重的一步）。
#
# 可见性口径**对齐 provider**（providers/aliyun_captcha_js.py::_EXPIRED_STATE_JS
# 的 vis()）：getBoundingClientRect 几何 + display/visibility。
# 不能单押 `offsetParent`——它对 `position: fixed` 元素恒为 null，而
# aliyunCaptcha 的浮窗（#aliyunCaptcha-window-float）正是 fixed 定位：
# 用 offsetParent 会把「浮窗明明在」判成「不在」→ 既采不到「曾见过挑战」
# 的证据，又会误放行假通过。
CHALLENGE_STATE_JS = """() => {
    const vis = e => { if (!e) return false;
        const r = e.getBoundingClientRect(); const cs = getComputedStyle(e);
        return r.width > 0 && r.height > 0 && cs.display !== 'none'
               && cs.visibility !== 'hidden'; };
    const q = s => document.querySelector(s);
    // 0.16.17：一次性关闭动作观察器（window.__slidexCloseWatch 防重复注册）。
    // 用户点弹窗 X / 按 Esc 时 SDK 清理会移除挑战 DOM——不记录这个动作，
    // 「见过挑战 + UI 消失 + 无文案」会被误判成通过（页面根本没通过）。
    // capture 阶段监听：SDK 清理挑战元素后，冒泡阶段可能收不到事件。
    if (!window.__slidexCloseWatch) {
        window.__slidexCloseWatch = true;
        window.__slidexChallengeCloseClicked = false;
        const closeHit = t => {
            if (!t || !t.closest) return false;
            if (t.closest('#aliyunCaptcha-btn-close')) return true;
            if (t.closest('.aliyunCaptcha-close')) return true;
            // 经典 AWSC nc.js：滑块附近的关闭类元素（在 nc 容器内）
            if (t.closest('.nc-container') && t.closest('[class*="close"]')) return true;
            return false;
        };
        document.addEventListener('click', e => {
            try {
                if (closeHit(e.target)) window.__slidexChallengeCloseClicked = true;
            } catch (_) {}
        }, true);
        document.addEventListener('keydown', e => {
            try {
                if (e.key === 'Escape' || e.key === 'Esc')
                    window.__slidexChallengeCloseClicked = true;
            } catch (_) {}
        }, true);
    }
    const popup = q('%POPUP%');
    const knob = q('%KNOB%');
    const legacy = q('%LEGACY%');
    const popup_visible = vis(popup);
    const knob_visible = vis(knob);
    const legacy_knob_visible = vis(legacy);
    // 成功文案（provider 同款口径 _SUCCESS_PAT）：验证通过/验证成功。
    // 通过后 SDK 可能**保留**浮窗只改文案——所以「浮窗还在」不等于没过。
    // 四个文案槽位**分别**读（对齐 provider 的 sliding_text /
    // sliding_text_box / error_tip / captcha_text 四路），不能合成一条
    // querySelectorAll —— 逗号选择器只返回文档序第一个命中元素，会漏掉
    // 真正承载成功/挑战文案的那一个。
    const succ_markers = %SUCCESS%;
    const challenge_markers = %MARKERS%;
    const slot_texts = [];
    for (const sel of ['#aliyunCaptcha-captcha-text', '#aliyunCaptcha-errorTip',
                       '#aliyunCaptcha-sliding-text-box', '#aliyunCaptcha-sliding-text']) {
        const e = q(sel);
        if (e) {
            const t = (e.textContent || '').trim();
            if (t) slot_texts.push(t.toLowerCase());
        }
    }
    let passed = slot_texts.some(t => succ_markers.some(m => t.includes(m)));
    // 0.16.15：验证码痕迹（**存在性**，不看可见性）——必须在挑战 UI 可见的
    // 短路**之前**算。短路分支 scanned:false 时挑战 UI 明明在（痕迹当然
    // 在），但若只在短路之后才计算，这个分支就拿不到痕迹信息；更关键的是
    // 「浮窗已收起」时元素可能已被 SDK 移除，此时只剩全局对象能作证。
    let hooks_present = false;
    for (const sel of %HOOKS%) {
        if (q(sel)) { hooks_present = true; break; }
    }
    // SDK 全局与 DOM 痕迹是**两个强度不同**的信号，不能混为一谈：
    //   hooks_present —— DOM 痕迹（SDK 已经渲染过验证码组件）
    //   sdk_loaded    —— SDK 只是被引入（全局存在），挑战**仍可能随时弹出**
    // fail-fast 要求两者**同时**缺席才敢判「这页没有验证码」。
    // 0.16.16：补经典 AWSC nc.js 的 window.nc / window.AWSC——漏掉这两个全局，
    // 该族页面「SDK 已引入、挑战还没弹」时会被 fail-fast 误杀。
    const sdk_loaded = (typeof window.AliyunCaptcha !== 'undefined')
                       || (typeof window.initAliyunCaptcha !== 'undefined')
                       || (typeof window.initGeeTest !== 'undefined')
                       || (typeof window.initNoCaptcha !== 'undefined')
                       || (typeof window.nc !== 'undefined')
                       || (typeof window.AWSC !== 'undefined');
    if (popup_visible || knob_visible || legacy_knob_visible) {
        // 挑战 UI 仍在 → 无需问「页面还有没有验证文案」，跳过全 DOM 扫描
        return {popup_visible: popup_visible, knob_visible: knob_visible,
                legacy_knob_visible: legacy_knob_visible, challenge: null,
                passed: passed, close_clicked: !!window.__slidexChallengeCloseClicked,
                scanned: false, hooks_present: hooks_present,
                sdk_loaded: sdk_loaded};
    }
    // 挑战 UI 已收起 → 扫验证文案。
    // ① SDK 语言无关钩子（provider 已在用，最精确）；
    // ② 全 DOM 文案兜底（中英双语）。
    let challenge = null;
    for (const t of slot_texts) {
        if (succ_markers.some(m => t.includes(m))) continue;  // 成功文案不算挑战
        if (challenge_markers.some(m => t.includes(m))) { challenge = t; break; }
    }
    if (!challenge) {
        const ask = [...document.querySelectorAll('div,span,p,label,li')].some(e => {
            const s = (e.textContent || '').trim().toLowerCase();
            if (!s) return false;
            return challenge_markers.some(m => s === m || s.includes(m));
        });
        if (ask) challenge = 'text';
    }
    return {popup_visible: false, knob_visible: false, legacy_knob_visible: false,
            challenge: challenge, passed: passed,
            close_clicked: !!window.__slidexChallengeCloseClicked, scanned: true,
            hooks_present: hooks_present, sdk_loaded: sdk_loaded};
}"""


def challenge_state_js() -> str:
    """把选择器与文案标记渲染进 CHALLENGE_STATE_JS。

    0.16.14：常量与 JS 模板分离，模板里用 %POPUP%/%KNOB%/%LEGACY%/%MARKERS%
    /%SUCCESS% 占位，避免在 Python 字符串里手拼 JS 字面量（引号转义地狱）。
    0.16.15：新增 %HOOKS% 占位（验证码痕迹选择器）。
    """
    return (
        CHALLENGE_STATE_JS
        .replace("%POPUP%", CHALLENGE_UI_SELECTORS["popup"])
        .replace("%KNOB%", CHALLENGE_UI_SELECTORS["knob"])
        .replace("%LEGACY%", CHALLENGE_UI_SELECTORS["legacy_knob"])
        .replace("%MARKERS%", json.dumps(list(CHALLENGE_TEXT_MARKERS), ensure_ascii=False))
        .replace("%SUCCESS%", json.dumps(list(CHALLENGE_SUCCESS_MARKERS), ensure_ascii=False))
        .replace("%HOOKS%", json.dumps(list(CAPTCHA_HOOK_SELECTORS), ensure_ascii=False))
    )


def page_has_captcha_hooks(state: dict[str, Any] | None) -> bool:
    """页面是否留有**DOM 痕迹**（SDK 已渲染过验证码组件）。

    ``state`` 为 ``challenge_state_js()`` 的快照（dict）；非 dict 一律按
    「无痕迹」处理（拿不到页面态时不能凭空断言有挑战，也不能凭空断言没有
    —— 调用方靠轮询次数与宽限期兜底）。
    """
    if not isinstance(state, dict):
        return False
    return bool(state.get("hooks_present"))


def page_has_no_captcha_evidence(state: dict[str, Any] | None) -> bool:
    """页面是否**彻底没有**验证码可能（DOM 痕迹与 SDK 全局都缺席）。

    fail-fast 的唯一依据。注意与 ``page_has_captcha_hooks`` 的区别：

    - ``hooks_present`` —— DOM 里已有验证码组件（SDK 渲染过）
    - ``sdk_loaded``    —— SDK 只是被引入，挑战**仍可能随时弹出**

    只看 ``hooks_present`` 会误杀「SDK 在、挑战还没弹」的页面；只看
    ``sdk_loaded`` 会误杀「SDK 从没加载」的页面。两者**同时**缺席才是
    「这页压根没有验证码、也不可能再有」的可靠结论。

    两个键**必须显式存在**才算数：缺键说明这份页面态不是本模块产出的
    （旧版快照 / 第三方拼接），此时不能断言「这页没有验证码」——否则
    fail-fast 会把一个真在解的挑战误杀。
    """
    if not isinstance(state, dict):
        # 拿不到页面态 → 不作「没有验证码」的断言（保守：继续等）
        return False
    if "hooks_present" not in state or "sdk_loaded" not in state:
        return False
    return not state.get("hooks_present") and not state.get("sdk_loaded")


# 判通过的原因码（供日志 / _emit_step 归因；稳定契约，勿随意改名）
PASS_REASON_PASSED = "passed"                 # 挑战 UI 已收起 + 无挑战文案
PASS_REASON_PASSED_TEXT = "passed_text"       # SDK 把文案改成了成功文案
FAIL_REASON_NO_EVIDENCE = "no_evidence"       # 从未见过挑战（provider 选中不再单独放行）
FAIL_REASON_CLOSED = "closed_without_pass"    # 用户点 X / Esc 关掉挑战且无成功文案
FAIL_REASON_CHALLENGE_TEXT = "challenge_text"  # 页面仍有验证文案（含过期态）
FAIL_REASON_CHALLENGE_UI = "challenge_ui"     # 挑战 UI 仍在且无成功文案
FAIL_REASON_NO_STATE = "no_state"             # 拿不到页面态快照


def judge_jigsaw_pass(
    state: dict[str, Any] | None,
    *,
    seen_challenge: bool,
    provider_selected: bool,
) -> tuple[bool, str]:
    """三段组合判据的唯一实现。

    返回 ``(是否通过, 原因码)``。原因码是稳定契约，见本模块常量。

    :param state: ``challenge_state_js()`` 的页面态快照
    :param seen_challenge: 本次等待期内**曾经**见过挑战 UI
    :param provider_selected: provider 是否曾被选中。0.16.17 起它**不再**
        单独放行——provider 过期恢复会自己关掉弹窗，留下的「UI 已消失 +
        无文案」与用户点 X 关掉无法区分。该参数仅保留作调用契约，判定
        必须依赖 ``seen_challenge``（或 ``passed`` 成功文案）。
    """
    if not isinstance(state, dict):
        return False, FAIL_REASON_NO_STATE

    # ① 成功文案是正向证据：不受关闭动作影响，也不要求 seen_challenge。
    if state.get("passed"):
        return True, PASS_REASON_PASSED_TEXT

    # ② 关闭动作否决：点 X / Esc 把挑战关掉（SDK 移除 DOM）不是通过。
    if state.get("close_clicked"):
        return False, FAIL_REASON_CLOSED

    # ③ 无成功文案时，只有「曾见过挑战」可作「UI 消失即通过」的证据。
    if not seen_challenge:
        return False, FAIL_REASON_NO_EVIDENCE

    # ④ 页面无验证文案（中英双语 + 过期态）
    if state.get("challenge"):
        return False, FAIL_REASON_CHALLENGE_TEXT

    # ⑤ 挑战 UI 已收起
    popup_visible = bool(state.get("popup_visible"))
    knob_visible = bool(state.get("knob_visible"))
    legacy_knob_visible = bool(state.get("legacy_knob_visible"))
    if popup_visible or knob_visible or legacy_knob_visible:
        return False, FAIL_REASON_CHALLENGE_UI

    return True, PASS_REASON_PASSED


# ── fail-fast 判据 ────────────────────────────────────────────
# 页面无任何验证码痕迹、且从未见过挑战、且 provider 未选中 → 没有真人可
# 拖、没有挑战可解，人工等待分支没有继续等下去的意义。
#
# 两个门槛缺一不可：
#   NO_CHALLENGE_MIN_POLLS —— 至少连续这么多次轮询都没痕迹（单次 evaluate
#     可能因页面正在跳转/渲染而取到空 DOM）
#   NO_CHALLENGE_GRACE_S   —— 至少给出这么长的宽限期，给「挑战正在加载」
#     留出时间（z.ai 弹窗通常在页面 settle 后 1~2s 内弹出）
NO_CHALLENGE_MIN_POLLS = 3
NO_CHALLENGE_GRACE_S = 8.0
