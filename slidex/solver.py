import asyncio, json, os, re, socket, threading, time, random, shutil, psutil, uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, List, Callable
from urllib.parse import urlparse, parse_qs, quote
import urllib.request
from loguru import logger
from playwright.async_api import async_playwright

try:
    from patchright.async_api import async_playwright as patchright_async_playwright
except Exception:
    patchright_async_playwright = None

def _resolve_automation_backend() -> str:
    """与 stealth.py 相同的 XY_SLIDER_AUTOMATION_BACKEND 约定，供 solver 复用。"""
    backend_env = os.environ.get("XY_SLIDER_AUTOMATION_BACKEND", "").strip().lower()
    if backend_env == "patchright" and patchright_async_playwright is not None:
        return "patchright"
    return "playwright"


def _resolve_browser_channel() -> Optional[str]:
    """浏览器 channel：优先真 Google Chrome。

    容器自带 Chromium 的 `userAgentData.brands` 露 "Chromium"（真 Chrome 用户极少
    用 Chromium 上网），是强自动化信号；装 google-chrome-stable 后 auto 模式自动
    升级为 chrome channel。约定与 stealth.py 相同的 XY_SLIDER_BROWSER_CHANNEL env，
    显式设 chromium/none/off 可强制回自带 Chromium。
    """
    explicit = os.environ.get("XY_SLIDER_BROWSER_CHANNEL", "").strip().lower()
    if explicit:
        return None if explicit in ("chromium", "none", "off") else explicit
    if shutil.which("google-chrome-stable") or shutil.which("google-chrome"):
        return "chrome"
    return None

from slidex._stealth_patch import STEALTH_LAUNCH_ARGS, STEALTH_INIT_SCRIPT, ENV_CONSISTENCY_LAUNCH_ARGS, MEMORY_GUARD_LAUNCH_ARGS
from slidex._drag import DragDispatchError
from slidex._behavior_prep import (
    STEALTH_INIT_SCRIPT_V2,
    STEALTH_V2_ENABLED,
    WARMUP_ENABLED,
    pre_slide_warmup,
    hover_slider,
)
from slidex._env import env_bool, env_float
from slidex._nav import is_nav_timeout
from slidex._gestures import GestureSession, generate_archetype
from slidex._trajectory import slide_end_hold_range
from slidex._image_match import SliderImageMatcher
from slidex._trajectory_pool import SliderTrajectoryPool
from slidex._sanitize import sanitize_pure_user_id
from slidex._filelock import file_lock
from slidex.config import SlidexConfig
from slidex._provider_mixin import ProviderSolverMixin
from slidex._chromium_lifecycle import (
    ensure_profile_chromium_closed,
    record_chromium_pid,
    find_chromium_pid_by_user_data_dir,
    find_chromium_pids_by_user_data_dir,
    kill_chromium_process_tree,
)
from slidex._async_budget import await_with_budget
from slidex._cookies import cookie_domain_for_url, parse_cookie_header, select_cookies_for_url
from slidex._frames import iter_search_targets, query_in_targets, wait_in_targets
from slidex._slide_geometry import clamp_travel, points_from_recorded
from slidex._slide_result import (
    UPSTREAM_REJECT_CODE,
    interpret_slide_json,
    is_punish_slide_code,
)
from slidex._success_record import (
    FINGERPRINT_AUDIT_JS,
    SCHEMA_VERSION,
    build_success_record,
    capture_egress_ip,
    capture_fingerprint,
    persist_success_record,
)


# ════════════════════════════════════════════════════════════
#  默认选择器配置（Aliyun NoCaptcha）
# ════════════════════════════════════════════════════════════
DEFAULT_SELECTORS = {
    "slider_btn": "#nc_1_n1z",
    "slider_track": "#nc_1_n1t",
    "bg_img": "#nc_1_n1t img, .nc_scale img, img[id*=bg]",
    "piece_img": ".nc_iconfont, #nc_1_n1z img, img[id*=slide]",
    "track_width": ".nc_scale, [class*=track]",
    "slider_alt": (".nc_iconfont", ".btn_slide", ".sm-btn", "#nc_1_n1z"),
    "result_url_pattern": ("/slide?", "/_____tmd_____/slide"),
    "success_code": 0,
}


# ════════════════════════════════════════════════════════════
#  挑战文案标记（0.16.14）——「页面仍挂验证文案」的判据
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
_CHALLENGE_TEXT_MARKERS = (
    # ── 中文（z.ai upLang.cn 权威口径）──
    "请完成安全验证",
    "请拖动滑块完成拼图",
    "请拖动滑块还原整张图片",
    "请按住滑块",
    "点击开始验证",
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
_CHALLENGE_SUCCESS_MARKERS = (
    "验证通过",
    "验证成功",
    "verification success",
    "verified",
)

# 挑战 UI 选择器（语言无关）：
#   aliyunCaptcha.js —— 弹窗浮窗 + knob
#   经典 AWSC nc.js  —— legacy knob（判「挑战仍在」用，见 _legacy_path_is_useless）
_CHALLENGE_UI_SELECTORS = {
    "popup": "#aliyunCaptcha-window-float, #aliyunCaptcha-window-popup",
    "knob": "#aliyunCaptcha-sliding-slider, #aliyunCaptcha-sliding-body",
    "legacy_knob": "#nc_1_n1z, .nc_iconfont, .btn_slide, .sm-btn",
}

# 0.16.14：拼图形态的页面态快照——一次 evaluate 拿全「浮窗/knob/legacy knob
# 可见性 + 验证文案 + 成功文案」，避免多次 querySelector 往返（0.14.2 起的
# 短路优化保留：挑战 UI 还在时**不**扫全 DOM 文案，那是最重的一步）。
#
# 可见性口径**对齐 provider**（providers/aliyun_captcha_js.py::_EXPIRED_STATE_JS
# 的 vis()）：getBoundingClientRect 几何 + display/visibility。
# 不能单押 `offsetParent`——它对 `position: fixed` 元素恒为 null，而
# aliyunCaptcha 的浮窗（#aliyunCaptcha-window-float）正是 fixed 定位：
# 用 offsetParent 会把「浮窗明明在」判成「不在」→ 既采不到「曾见过挑战」
# 的证据，又会误放行假通过。
_CHALLENGE_STATE_JS = """() => {
    const vis = e => { if (!e) return false;
        const r = e.getBoundingClientRect(); const cs = getComputedStyle(e);
        return r.width > 0 && r.height > 0 && cs.display !== 'none'
               && cs.visibility !== 'hidden'; };
    const q = s => document.querySelector(s);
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
    if (popup_visible || knob_visible || legacy_knob_visible) {
        // 挑战 UI 仍在 → 无需问「页面还有没有验证文案」，跳过全 DOM 扫描
        return {popup_visible: popup_visible, knob_visible: knob_visible,
                legacy_knob_visible: legacy_knob_visible, challenge: null,
                passed: passed, scanned: false};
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
            challenge: challenge, passed: passed, scanned: true};
}"""


def _challenge_state_js() -> str:
    """把选择器与文案标记渲染进 _CHALLENGE_STATE_JS。

    0.16.14：常量与 JS 模板分离，模板里用 %POPUP%/%KNOB%/%LEGACY%/%MARKERS%
    /%SUCCESS% 占位，避免在 Python 字符串里手拼 JS 字面量（引号转义地狱）。
    """
    return (
        _CHALLENGE_STATE_JS
        .replace("%POPUP%", _CHALLENGE_UI_SELECTORS["popup"])
        .replace("%KNOB%", _CHALLENGE_UI_SELECTORS["knob"])
        .replace("%LEGACY%", _CHALLENGE_UI_SELECTORS["legacy_knob"])
        .replace("%MARKERS%", json.dumps(list(_CHALLENGE_TEXT_MARKERS), ensure_ascii=False))
        .replace("%SUCCESS%", json.dumps(list(_CHALLENGE_SUCCESS_MARKERS), ensure_ascii=False))
    )


class SliderSolver(ProviderSolverMixin):
    """滑块求解器

    支持三种运行模式:
      - solve(): 启动自己的浏览器
      - solve_on_existing_page(): 连接已有浏览器（CDP 模式）
      - provider mode: 通过 provider="auto" 或 provider="geetest" 使用 Provider 适配器

    向后兼容:
      - selectors={...}: legacy 模式，使用硬编码选择器求解
    """

    MAX_RETRIES = 3
    OFFSET_CORRECTION_DEFAULT = -35
    OFFSET_CORRECTION_LIMITS = (-100, 100)
    CLOSE_TIMEOUT_S = 30.0
    # 容器浏览器指纹自审计单次预算：一条 evaluate + 一行日志，超时视为审计失败不阻断 solve
    FINGERPRINT_AUDIT_TIMEOUT_S = 15.0
    # solve 全程硬看门狗：须大于内部各段预算之和（profile 锁等待 60 + 页面加载
    # ~60 + provider/legacy 重试 ~120 + remote 人工会话 180）。生产（1GB VPS）
    # 曾在死驱动连接上挂死 16h+，局部预算防不住挂在不同协议调用上的死等。
    # 类体（import 期）求值：坏 env 必须回落默认而不是让 import 失败；上限 3600s
    # 挡住 1e9 这类把看门狗事实关掉的值（那等于回到 16h 挂死的世界）。
    SOLVE_WATCHDOG_TIMEOUT_S = env_float("SLIDEX_SOLVE_WATCHDOG", 600.0,
                                         minimum=1.0, maximum=3600.0)
    SCREENSHOT_BUDGET_S = 10.0
    # CDP 模式人工等待期：自动拖动全部失败后，页面留在用户真实浏览器里，
    # 保持监听等人工拖过（真手通过率远高于合成轨迹）。须小于 solve 看门狗。
    MANUAL_VOUCHER_WAIT_S = env_float("SLIDEX_MANUAL_VOUCHER_WAIT", 300.0, minimum=0.0)
    # 人工等待期的轮询间隔。0.16.14：原先硬编码 1.5s，改成类属性以便
    # 回归测试把等待期压到毫秒级——硬编码间隔会让「N 轮之后才出现通过信号」
    # 的用例必须靠墙钟预算兜底，跑满文件时因负载抖动而 flaky。
    MANUAL_POLL_INTERVAL_S = env_float("SLIDEX_MANUAL_POLL_INTERVAL", 1.5,
                                        minimum=0.01, maximum=30.0)
    # 0.14.0 指纹加固：拖拽前行为预热开关（默认开）。预热在 _wait_slider 与
    # _do_slide 之间插入一次页面内浏览行为（微动鼠标/滚动/滑块 hover）——
    # 事件序列指纹不只在拖动本身，「零页内行为 + 即时精准抓取」是强信号。
    # 0.14.1：env 读取收口到 _behavior_prep.WARMUP_ENABLED（provider 同源），
    # 类属性只是再导出别名——既有 `SLIDEX_WARMUP=0` 语义与测试引用不变。
    WARMUP_ENABLED = WARMUP_ENABLED

    # CDP 互斥：同一外部浏览器（同一 endpoint）同时只允许一个 solve。并发管理器
    # 只覆盖容器内浏览器路径（stealth），CDP 并发进入会互抢页面、互注账号 cookie
    # （多账号同时被罚时会在同一真实浏览器里互相污染会话）。
    _cdp_solve_locks: dict = {}

    @classmethod
    def _cdp_solve_lock(cls, cdp_endpoint: str) -> asyncio.Lock:
        lock = cls._cdp_solve_locks.get(cdp_endpoint)
        if lock is None:
            lock = asyncio.Lock()
            cls._cdp_solve_locks[cdp_endpoint] = lock
        return lock

    # 同 profile（同账号浏览器目录）互斥：进程内串行化，防止并发求解互踩
    _profile_locks: Dict[str, asyncio.Lock] = {}
    _profile_locks_guard = threading.Lock()

    def __init__(self, cookie_id="default", cookies_str="", headless=True, proxy=None,
                 trajectory_mode: str = "auto",
                 config: Optional[SlidexConfig] = None,
                 notification_callback: Optional[Callable] = None,
                 selectors: Optional[Dict] = None,
                 provider: Optional[str] = None,
                 service_budget_s: Optional[float] = None):
        # Initialize provider mixin first (handles provider logic)
        super().__init__(provider=provider)

        self.cookie_id = cookie_id
        raw_id = cookie_id.split("_")[0] if "_" in cookie_id else cookie_id
        self.pure_user_id = sanitize_pure_user_id(raw_id)
        self.cookies_str = str(cookies_str or "").strip()
        self.headless = headless
        self.proxy = dict(proxy or {})
        self.trajectory_mode = trajectory_mode
        self.last_fallback_used = None
        self._config = config or SlidexConfig()
        self._notification_callback = notification_callback
        self._is_cdp_mode = False
        self._scale_slider = False
        self.selectors = {**DEFAULT_SELECTORS, **(selectors or {})}

        traj_dir = self._config.get_trajectory_dir()
        self._trajectory_pool = SliderTrajectoryPool.from_config(self._config, base_dir=traj_dir)

        profile_root = Path(self._config.get_browser_data_dir())
        self.profile_dir = profile_root / f"slider_{self.pure_user_id}"
        # profile_dir creation deferred to _init_browser (not needed in CDP mode)
        self._playwright = None
        self._cdp_owned_page = False
        self.context = None
        self.page = None
        self._cdp = None
        self._browser_pid = None
        self._profile_lock_held = False
        self._verify_url = ""
        self._slider_scope = None
        self._result_event = asyncio.Event()
        self._slide_code = None
        # 0.16.10：调用方（service）的硬预算。service 用 asyncio.wait_for 包住
        # 整个 solve，其预算（170s）**小于** CDP manual_wait 默认 300s，导致
        # 人工等待分支永远跑不完、只会在 170s 被 cancel 成 solve_timeout。
        # 有该值时 manual_wait 以它为上界，保证在预算内返回真实结论。
        self.service_budget_s = (
            float(service_budget_s) if service_budget_s and service_budget_s > 0 else None
        )
        self._slide_ok: Optional[bool] = None
        # R7：上游拒绝码（console 回执 verifyCode，F001/F015），供上层区分
        # 「风控拒 → 换新会话」与「几何未命中 → 重取图」
        self._slide_upstream_code: Optional[str] = None
        # 本轮 solve 内最近一次 /slide 判决码（300=other-punish 等），
        # 供宿主区分"风控惩罚拒绝"与"本地异常/轨迹质量失败"
        self.last_slide_code: Optional[int] = None
        # punish 票据旁路：x5sec 随校验 XHR 的 bx-x5sec / bx-x5sec-root 响应头下发，
        # 页面 checkCookie 回调才写进 document.cookie——环境不稳时回调不跑，票据
        # 就只能从这里自取（0.6.10）。
        self._bx_voucher: Optional[str] = None
        # 成功链路记录（_success_record，schema v1）：成功出口标记 outcome，
        # 求解入口统一组装，宿主读 self.success_record 同步入库
        self.success_record: Optional[Dict[str, Any]] = None
        self._success_outcome: Optional[str] = None
        self._success_extra: Optional[Dict[str, Any]] = None
        self._fingerprint_at_init: Optional[Dict[str, Any]] = None
        self._calibration = self._load_calibration()
        self._telemetry_run_id = uuid.uuid4().hex
        self._telemetry_events: List[Dict] = []
        self._telemetry_summary: Dict[str, object] = {
            "run_id": self._telemetry_run_id,
            "cookie_id": self.cookie_id,
            "pure_user_id": self.pure_user_id,
            "provider_mode": self._provider_name or "legacy",
            "trajectory_mode": self.trajectory_mode,
            "status": "running",
            "success": None,
            "fallback_used": None,
            "failure_reason": None,
            "distance": None,
            "distance_source": None,
            "provider_name": None,
            "slide_code": None,
            "cookie_count": 0,
            "remote_session_id": None,
            "started_at": time.time(),
            "elapsed_ms": None,
            "risk_log_id": None,
        }

    def _emit_step(self, phase: str, step: str, status: str = "started", **metadata):
        safe_metadata = self._redact_step_metadata(metadata)
        entry = self._emit_telemetry_event(
            "solver_step",
            phase=phase,
            step=step,
            status=status,
            **safe_metadata,
        )
        if entry:
            self._write_telemetry_record(entry)
            log_method = logger.info
            if status == "failed":
                log_method = logger.warning
            elif status == "skipped":
                log_method = logger.debug
            details = " ".join(f"{key}={value}" for key, value in safe_metadata.items() if value is not None)
            suffix = f" {details}" if details else ""
            log_method(f"[{self.pure_user_id}] step {phase}.{step} {status}{suffix}")
        return entry

    @classmethod
    def _redact_step_metadata(cls, value: Any):
        if isinstance(value, dict):
            safe = {}
            for key, item in value.items():
                key_text = str(key)
                lowered = key_text.lower()
                if key_text.endswith("_url") or lowered in {"url", "verify_url", "page_url", "response_url"}:
                    safe[key] = cls._sanitize_url(item)
                elif lowered in {"cookie_names", "cookie_count"}:
                    safe[key] = cls._redact_step_metadata(item)
                elif cls._is_sensitive_key(key_text):
                    safe[key] = "[redacted]"
                else:
                    safe[key] = cls._redact_step_metadata(item)
            return safe
        if isinstance(value, (list, tuple, set)):
            return [cls._redact_step_metadata(item) for item in value]
        if isinstance(value, str):
            return cls._redact_sensitive_string(value)
        return value

    @staticmethod
    def _is_sensitive_key(key: str) -> bool:
        lowered = key.lower()
        return any(
            token in lowered
            for token in (
                "cookie",
                "token",
                "secret",
                "password",
                "authorization",
                "x5sec",
                "x5secdata",
            )
        )

    @staticmethod
    def _sanitize_url(url_value: Any):
        if not isinstance(url_value, str):
            return url_value
        try:
            parsed = urlparse(url_value)
            query = parse_qs(parsed.query or "", keep_blank_values=True)
            return {
                "scheme": parsed.scheme,
                "host": parsed.netloc,
                "path": parsed.path,
                "query_keys": sorted(query.keys()),
            }
        except Exception:
            return "[redacted-url]"

    @staticmethod
    def _redact_sensitive_string(value: str) -> str:
        if not value:
            return value
        sensitive_names = (
            "x5secdata",
            "x5sec",
            "token",
            "access_token",
            "refresh_token",
            "authorization",
            "password",
            "secret",
            "cookie",
        )
        redacted = value
        for name in sensitive_names:
            redacted = re.sub(
                rf"(?i)({re.escape(name)}\s*[:=]\s*)([^&\s,;]+)",
                r"\1[redacted]",
                redacted,
            )
        return redacted

    def _emit_telemetry_event(self, event: str, **payload):
        if not self._config.telemetry_enabled:
            return None
        payload = self._redact_step_metadata(payload)

        entry = {
            "event": event,
            "run_id": self._telemetry_run_id,
            "cookie_id": self.cookie_id,
            "pure_user_id": self.pure_user_id,
            "timestamp": time.time(),
            **payload,
        }
        self._telemetry_events.append(entry)

        if event == "distance_detected":
            self._telemetry_summary["distance"] = payload.get("distance")
            self._telemetry_summary["distance_source"] = payload.get("source")
        elif event == "provider_selected":
            self._telemetry_summary["provider_name"] = payload.get("provider_name")
        elif event == "fallback_started":
            self._telemetry_summary["fallback_used"] = payload.get("fallback")
            self._telemetry_summary["remote_session_id"] = payload.get("session_id")
        elif event == "slide_result":
            self._telemetry_summary["slide_code"] = payload.get("slide_code")

        # 0.16.9：provider_* 事件落盘。此前只有 _emit_step 与 _finalize_telemetry
        # 写 events.jsonl，provider_selected / provider_locate_failed /
        # provider_detect_failed / provider_result 等**从不落盘**——线上只能看到
        # solver_step 与 solve_summary 两类事件，导致「检测失败」与「provider 求解
        # 失败」在 events.jsonl 里无法区分（2026-11-30 z.ai 17 连败取证被这个
        # 盲区拖了很久，只能靠 debug 截图 + 调用方日志倒推）。
        # 这些事件正是 provider 链路的诊断依据，必须可持久化检索。
        if event.startswith("provider_") or event in (
            "distance_detected",
            "slide_punish_stop",
            "slide_result",
        ):
            self._write_telemetry_record(entry)

        callback = self._config.on_risk_log_update
        if callback:
            try:
                callback(entry)
            except Exception as e:
                logger.debug(f"[{self.pure_user_id}] telemetry callback error: {e}")
        return entry

    def _write_telemetry_record(self, payload: Dict[str, object]):
        if not self._config.telemetry_enabled:
            return
        try:
            telemetry_dir = Path(self._config.get_telemetry_dir())
            telemetry_dir.mkdir(parents=True, exist_ok=True)
            events_path = telemetry_dir / "events.jsonl"
            # 持锁写入（0.16.8）：产物清理会原子替换 events.jsonl
            # （换 inode）。不持锁的话，open 旧 inode → 清理 replace →
            # 本次写入落进已被 unlink 的旧 inode → 那几行凭空消失。
            # 锁文件 inode 恒定，清理释放后写入方 open 到的是新 inode。
            with file_lock(events_path):
                with events_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] telemetry persist failed: {e}")

    def _write_telemetry_summary_file(self, payload: Dict[str, object]):
        """per-run 摘要落盘，使 VisionArtifact(artifacts=telemetry/{run_id}.json) 契约成立"""
        try:
            telemetry_dir = Path(self._config.get_telemetry_dir())
            telemetry_dir.mkdir(parents=True, exist_ok=True)
            path = telemetry_dir / f"{self._telemetry_run_id}.json"
            with path.open("w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] telemetry summary persist failed: {e}")

    def _finalize_telemetry(
        self,
        *,
        success: bool,
        status: str,
        cookies: Optional[dict] = None,
        extra: Optional[Dict[str, object]] = None,
    ) -> Dict[str, object]:
        self._telemetry_summary["success"] = success
        self._telemetry_summary["status"] = status
        self._telemetry_summary["elapsed_ms"] = round(
            max(0.0, (time.time() - float(self._telemetry_summary["started_at"])) * 1000), 1
        )
        self._telemetry_summary["cookie_count"] = len(cookies or {})
        if extra:
            self._telemetry_summary.update(extra)

        payload = {
            "event": "solve_summary",
            **self._telemetry_summary,
        }

        callback = self._config.on_risk_log
        if callback:
            try:
                risk_log_id = callback(**payload)
                if risk_log_id is not None:
                    self._telemetry_summary["risk_log_id"] = risk_log_id
                    payload["risk_log_id"] = risk_log_id
            except Exception as e:
                logger.debug(f"[{self.pure_user_id}] summary callback error: {e}")

        self._write_telemetry_record(payload)
        self._write_telemetry_summary_file(payload)
        return dict(self._telemetry_summary)

    def get_telemetry_summary(self) -> Dict[str, object]:
        return dict(self._telemetry_summary)

    def get_telemetry_dir(self) -> str:
        """telemetry 摘要的实际落盘目录（与 _write_telemetry_summary_file 一致）。

        声明给外层的 per-run 摘要 artifact 路径必须与这里对齐，否则报告里的
        telemetry/{run_id}.json 是 CWD 相对的幽灵路径、指向不存在的文件。
        """
        return self._config.get_telemetry_dir()

    # ════════════════════════════════════════════════════════════
    #  同 profile 并发治理
    # ════════════════════════════════════════════════════════════
    @classmethod
    def _get_profile_lock(cls, profile_dir: str) -> asyncio.Lock:
        with cls._profile_locks_guard:
            lock = cls._profile_locks.get(profile_dir)
            if lock is None:
                lock = asyncio.Lock()
                cls._profile_locks[profile_dir] = lock
            return lock

    async def _acquire_profile_lock(self, profile_dir: str) -> bool:
        """有界等待同 profile 互斥锁；超时返回 False（与 concurrency_manager.wait_for_slot 同语义）。

        不用 ``wait_for(lock.acquire())``：3.10 超时可能丢掉已完成的 acquire，锁被占死。
        也不用 ``wait_for(shield(acquire))``：3.11+ 超时会取消 shield 并一直等到它结束，
        而 shield 不会把取消传给 acquire，等于卡死。改成 ``asyncio.wait`` 与 sleep 竞速；
        所有权以 acquire Future 的 done 回调为准，超时/取消时若已拿到则立即释放。
        """
        lock = self._get_profile_lock(profile_dir)
        timeout = max(1.0, float(self._config.wait_timeout))
        acquired = False

        def _mark_acquired(fut: asyncio.Future) -> None:
            nonlocal acquired
            if fut.cancelled():
                return
            try:
                if fut.exception() is None:
                    acquired = True
            except (asyncio.CancelledError, Exception):
                return

        task = asyncio.ensure_future(lock.acquire())
        task.add_done_callback(_mark_acquired)
        timeout_waiter = asyncio.ensure_future(asyncio.sleep(timeout))
        try:
            await asyncio.wait(
                {task, timeout_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            await self._await_cancelled(timeout_waiter)
            await self._abandon_lock_acquire(lock, task, acquired)
            raise

        await self._await_cancelled(timeout_waiter)
        got_lock = False
        if task.done() and not task.cancelled():
            try:
                got_lock = task.exception() is None
            except (asyncio.CancelledError, Exception):
                got_lock = False
        if got_lock:
            self._profile_lock_held = True
            return True
        await self._abandon_lock_acquire(lock, task, acquired)
        return False

    @staticmethod
    async def _await_cancelled(fut: asyncio.Future) -> None:
        if not fut.done():
            fut.cancel()
        try:
            await fut
        except (asyncio.CancelledError, Exception):
            pass

    async def _abandon_lock_acquire(
        self,
        lock: asyncio.Lock,
        task: asyncio.Future,
        acquired: bool,
    ) -> None:
        """超时/取消后：若 acquire 仍在等则取消；若已经拿到锁则立刻释放。"""
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if not acquired and task.done() and not task.cancelled():
            try:
                acquired = task.exception() is None
            except (asyncio.CancelledError, Exception):
                acquired = False
        if acquired:
            try:
                lock.release()
            except RuntimeError:
                pass
        self._profile_lock_held = False

    def _release_profile_lock(self, profile_dir: str) -> None:
        if not getattr(self, "_profile_lock_held", False):
            return
        self._profile_lock_held = False
        lock = self._get_profile_lock(profile_dir)
        if lock.locked():
            try:
                lock.release()
            except RuntimeError:
                pass

    # ════════════════════════════════════════════════════════════
    #  主求解入口
    # ════════════════════════════════════════════════════════════
    async def solve(self, verify_url):
        """启动自己的浏览器求解

        全程硬看门狗：超预算即 cancel 求解任务（其 finally 里预算化清理与
        profile 锁释放通常仍会执行；若任务被遗弃则此处补发），并 OS 级强杀
        浏览器进程树后返回失败——调用方（编排器）随即降级 remote/DrissionPage，
        token 刷新不会因单个挂死的 solve 永久卡住。
        """
        result = await await_with_budget(
            self._solve_impl(verify_url), self.SOLVE_WATCHDOG_TIMEOUT_S
        )
        if result is None:
            logger.error(
                f"[{self.pure_user_id}] solve watchdog fired after "
                f"{self.SOLVE_WATCHDOG_TIMEOUT_S:.0f}s, hard-killing browser"
            )
            self._emit_step("solve", "solve_watchdog", "failed", timeout_s=self.SOLVE_WATCHDOG_TIMEOUT_S)
            self._emit_telemetry_event("solve_watchdog_fired", timeout_s=self.SOLVE_WATCHDOG_TIMEOUT_S)
            self._finalize_telemetry(
                success=False,
                status="watchdog_timeout",
                cookies=None,
                extra={"failure_reason": "solve_watchdog_timeout"},
            )
            await self._hard_kill_browser()
            self._release_profile_lock(str(self.profile_dir))
            return False, None
        return result

    async def _maybe_record_success(self, success, cookies):
        """成功时统一组装 success_record（schema v1，见 _success_record）。

        指纹在活页面补采一次（CDP/真机也采——只读、页面已通过、无检测风险），
        采集失败回退 browser_init 审计快照；随后挂 self.success_record（宿主
        同步入库的主通道）、并入遥测摘要、append successes.jsonl。
        任何失败都只降级为日志，绝不影响求解结果。
        """
        if not success or getattr(self, "success_record", None) is not None:
            return
        try:
            fingerprint = await capture_fingerprint(self.page) or self._fingerprint_at_init
            # 与主仓 _check_browser_outbound_ip_consistency 同源同默认：env 置空可关
            egress_ip = await capture_egress_ip(
                self.page,
                os.environ.get("XY_OUTBOUND_IP_PROBE_URL", "https://api.ipify.org?format=json"),
            )
            duration = None
            t0 = getattr(self, "_solve_t0", None)
            if t0 is not None:
                duration = time.monotonic() - t0
            record = build_success_record(
                self,
                self._success_outcome or "unknown",
                cookies,
                fingerprint,
                duration_s=duration,
                extra=self._success_extra,
                egress_ip=egress_ip,
            )
            self.success_record = record
            # 键名用 success_record：_finalize_telemetry 会写布尔 summary["success"]，
            # 同名会被覆盖（0.6.29 踩过）
            self._telemetry_summary["success_record"] = record
            persist_success_record(self._config.get_telemetry_dir(), record)
            logger.info(
                f"[{self.pure_user_id}] success record saved "
                f"(outcome={record['outcome']}, schema v{SCHEMA_VERSION}, "
                f"fp_keys={len(record['fingerprint'])})"
            )
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] success record build failed: {e}")

    async def _solve_impl(self, verify_url):
        self.last_fallback_used = None
        self._is_cdp_mode = False
        self._solve_mode = "browser"
        self._bx_voucher = None
        self._success_outcome = None
        self._success_extra = None
        self.last_slide_code = None
        self._solve_t0 = time.monotonic()
        self._emit_telemetry_event("solve_started", mode="browser", verify_url=verify_url)
        self._emit_step("solve", "solve_started", "started", mode="browser", verify_url=verify_url)
        logger.info(f"[{self.pure_user_id}] solving (mode={self.trajectory_mode})...")
        self._verify_url = verify_url or ""
        if not await self._acquire_profile_lock(str(self.profile_dir)):
            logger.warning(
                f"[{self.pure_user_id}] same-profile solve still running, "
                f"gave up after {self._config.wait_timeout}s"
            )
            self._emit_step("solve", "profile_lock", "failed", reason="same_profile_busy")
            self._finalize_telemetry(
                success=False,
                status="profile_lock_timeout",
                cookies=None,
                extra={"failure_reason": "profile_lock_timeout"},
            )
            return False, None
        try:
            await self._init_browser()
            await self._load_page(verify_url)
            success, cookies = await self._run_solve_loop(verify_url)
            await self._maybe_record_success(success, cookies)
            self._finalize_telemetry(
                success=success,
                status="success" if success else "failed",
                cookies=cookies,
                extra={"failure_reason": None if success else "solve_failed"},
            )
            return success, cookies
        except Exception as e:
            logger.error(f"[{self.pure_user_id}] error: {e}")
            self._emit_step("solve", "solve_exception", "failed", reason=str(e))
            success, cookies = await self._fallback_or_fail(verify_url)
            await self._maybe_record_success(success, cookies)
            self._finalize_telemetry(
                success=success,
                status="exception" if not success else "success",
                cookies=cookies,
                extra={"failure_reason": str(e) if not success else None},
            )
            return success, cookies
        finally:
            await self._close()
            self._release_profile_lock(str(self.profile_dir))

    async def solve_on_existing_page(
        self,
        cdp_endpoint: str,
        page_url: str = "",
        attach_url_match: str = "",
    ) -> Tuple[bool, Optional[dict]]:
        """连接已有浏览器求解（CDP 模式）

        同样受 solve 看门狗约束；外部浏览器不属于本实例，超时只做预算化断开
        （_close_cdp_only），绝不杀浏览器进程。

        Args:
            cdp_endpoint: CDP WebSocket 地址，如 ws://localhost:9222/devtools/browser/xxx
            page_url: 如果提供，先导航到此 URL
            attach_url_match: 如果提供，优先附着到 URL 含该串的既有标签页求解
                （服务端 slider_cdp 用法：滑块长在调用方持有的页面上，不能新开
                标签导航——表单状态会解耦）。附着页不属于本实例，solve 结束后
                不关闭、不导航；匹配不到回退 new_page 导航语义。

        Returns:
            (success, cookies)
        """
        # 同一外部浏览器串行。服务层（slider_cdp）预算只有 ~170s 且覆盖排队，
        # 静默排队会让第二个请求还没开拖就先撞 solve_timeout——直接快速失败，
        # retryable=true 让调用方稍后重试（库内直连调用方可设
        # SLIDEX_CDP_QUEUE_BUSY_WAIT=1 恢复旧排队语义）。
        lock = self._cdp_solve_lock(cdp_endpoint)
        if lock.locked():
            busy_wait = env_float("SLIDEX_CDP_QUEUE_BUSY_WAIT", 0.0, minimum=0.0)
            if busy_wait > 0:
                logger.warning(
                    f"[{self.pure_user_id}] CDP endpoint busy, queuing solve "
                    f"(wait up to {busy_wait:.0f}s, same external browser)"
                )
                try:
                    await asyncio.wait_for(lock.acquire(), timeout=busy_wait)
                except asyncio.TimeoutError:
                    raise RuntimeError(
                        "cdp endpoint busy: another solve is in progress"
                    ) from None
            else:
                logger.warning(
                    f"[{self.pure_user_id}] CDP endpoint busy, failing fast "
                    "(same external browser)"
                )
                raise RuntimeError("cdp endpoint busy: another solve is in progress")
        else:
            await lock.acquire()
        try:
            result = await await_with_budget(
                self._solve_on_existing_impl(cdp_endpoint, page_url, attach_url_match),
                self.SOLVE_WATCHDOG_TIMEOUT_S,
            )
        finally:
            lock.release()
        if result is None:
            logger.error(
                f"[{self.pure_user_id}] CDP solve watchdog fired after "
                f"{self.SOLVE_WATCHDOG_TIMEOUT_S:.0f}s"
            )
            self._emit_step("solve", "solve_watchdog", "failed", timeout_s=self.SOLVE_WATCHDOG_TIMEOUT_S, mode="cdp")
            self._emit_telemetry_event("solve_watchdog_fired", timeout_s=self.SOLVE_WATCHDOG_TIMEOUT_S, mode="cdp")
            try:
                await self._close_cdp_only()
            except Exception:
                pass
            self._finalize_telemetry(
                success=False,
                status="watchdog_timeout",
                cookies=None,
                extra={"failure_reason": "solve_watchdog_timeout"},
            )
            return False, None
        return result

    async def _solve_on_existing_impl(
        self,
        cdp_endpoint: str,
        page_url: str = "",
        attach_url_match: str = "",
    ) -> Tuple[bool, Optional[dict]]:
        self.last_fallback_used = None
        self._is_cdp_mode = True
        self._solve_mode = "cdp"
        self._bx_voucher = None
        self._success_outcome = None
        self._success_extra = None
        self.last_slide_code = None
        self._solve_t0 = time.monotonic()
        self._verify_url = page_url or ""
        self._emit_telemetry_event("solve_started", mode="cdp", page_url=page_url)
        self._emit_step("solve", "solve_started", "started", mode="cdp", page_url=page_url)
        logger.info(f"[{self.pure_user_id}] solving on existing page "
                    f"(cdp={cdp_endpoint[:60]}, mode={self.trajectory_mode})...")
        try:
            await self._connect_existing_browser(cdp_endpoint, page_url, attach_url_match)
            success, cookies = await self._run_solve_loop(page_url)
            if success:
                await self._export_human_drag_recording(page_url)
            await self._maybe_record_success(success, cookies)
            self._finalize_telemetry(
                success=success,
                status="success" if success else "failed",
                cookies=cookies,
                extra={"failure_reason": None if success else "solve_failed"},
            )
            return success, cookies
        except Exception as e:
            logger.error(f"[{self.pure_user_id}] CDP solve error: {e}")
            self._emit_step("solve", "solve_exception", "failed", reason=str(e))
            self._finalize_telemetry(
                success=False,
                status="exception",
                cookies=None,
                extra={"failure_reason": str(e)},
            )
            return False, None
        finally:
            await self._close_cdp_only()

    async def solve_on_page(self, page, page_url: str = "") -> Tuple[bool, Optional[dict]]:
        """在调用方持有的 Playwright Page 上求解，不接管浏览器生命周期。

        R7 回执语义：返回布尔值为「上游确认放行」(verified)——
        ``self.last_verified`` / ``self.last_upstream_code`` 提供归因：
        - verified=False + upstream_code=F001 类 → 换新会话重试（同会话重拖无意义）
        - verified=False + upstream_code=F015 类 → 重取图再拖
        - verified=None → 未取到任何回执通道（宁缺勿假，按失败处理）
        """
        self.last_fallback_used = None
        self._is_cdp_mode = True
        self._solve_mode = "playwright_page"
        self._bx_voucher = None
        self._success_outcome = None
        self._success_extra = None
        self.last_slide_code = None
        self.last_upstream_code = None
        self.last_verified = None
        self._solve_t0 = time.monotonic()
        self.page = page
        self.context = page.context
        self._verify_url = page_url or getattr(page, "url", "") or ""
        self._emit_telemetry_event("solve_started", mode="playwright_page", page_url=page_url)
        self._emit_step("solve", "solve_started", "started", mode="playwright_page", page_url=page_url)
        response_handler = self._on_response
        listener_registered = False
        try:
            self.page.on("response", response_handler)
            self.page.on("console", self._on_console)
            listener_registered = True
            try:
                self._cdp = await self.context.new_cdp_session(self.page)
                logger.debug(f"[{self.pure_user_id}] CDP session ready (provided page)")
            except Exception:
                self._cdp = None
                logger.warning(f"[{self.pure_user_id}] CDP session failed (provided page)")

            if page_url:
                self._emit_step("page", "page_load", "started", page_url=page_url)
                # 走 _goto_page：处罚页后台信标会让 networkidle 假超时，裸 goto 会
                # 把整个 solve 变成 Playwright page solve error 直接返回失败。
                await self._goto_page(self.page, page_url)
                await asyncio.sleep(3)
                self._emit_step("page", "page_load", "ok", page_url=page_url)

            success, cookies = await self._run_solve_loop(page_url)
            await self._maybe_record_success(success, cookies)
            self._finalize_telemetry(
                success=success,
                status="success" if success else "failed",
                cookies=cookies,
                extra={
                    "failure_reason": None if success else "solve_failed",
                    "verified": self.last_verified,
                    "upstream_code": self.last_upstream_code,
                },
            )
            return success, cookies
        except Exception as e:
            logger.error(f"[{self.pure_user_id}] Playwright page solve error: {e}")
            self._emit_step("solve", "solve_exception", "failed", reason=str(e))
            self._finalize_telemetry(
                success=False,
                status="exception",
                cookies=None,
                extra={"failure_reason": str(e)},
            )
            return False, None
        finally:
            if listener_registered:
                remove_listener = getattr(self.page, "remove_listener", None)
                if remove_listener:
                    try:
                        remove_listener("response", response_handler)
                    except Exception:
                        pass
                    try:
                        remove_listener("console", self._on_console)
                    except Exception:
                        pass
            await self._close_cdp_only()

    async def _run_solve_loop(self, verify_url: str):
        """核心求解循环 — Provider 模式 或 Legacy 模式"""

        # ── Provider 模式：尝试自动检测并使用 provider ──
        self._emit_step("solve", "solve_loop", "started", verify_url=verify_url)
        if self._use_provider_mode:
            if await self._detect_and_init_provider(self.page):
                logger.info(f"[{self.pure_user_id}] using provider mode: {self._provider.name}")
                self._emit_telemetry_event("provider_selected", provider_name=self._provider.name, selected_by="detect")
                success, cookies = await self._solve_with_provider(self.page)
                if success:
                    self._success_outcome = "provider_pass"
                    return True, cookies
                if self._bx_voucher:
                    # 拖动已挣到票据，但 provider 结果等待器只认自家流水线完成信号
                    # （"timeout waiting for result"）。跳过 legacy 全套仪式
                    # （15s 找滑块 + 重试轮）直达收割——生产实测这段白耗 ~40s。
                    logger.info(f"[{self.pure_user_id}] voucher captured during provider solve — skipping legacy ceremony")
                    return await self._fallback_or_fail(verify_url)
                _last_code = getattr(self, "last_slide_code", None)
                if is_punish_slide_code(_last_code):
                    # provider 循环已因 300 停止自动拖动:verifyRefresh 重建的挑战
                    # 属于同一惩罚周期,legacy 循环再等再拖只会追加风控确认样本。
                    # 跳过 legacy 直达被动恢复(票据收割 / 手动等待)。
                    logger.warning(
                        f"[{self.pure_user_id}] provider punish stop (code={_last_code}) — "
                        "skipping legacy ceremony, entering passive recovery"
                    )
                    return await self._fallback_or_fail(verify_url)
                # 0.16.9：provider 选中但失败时，**legacy 路径对 aliyun 形态是
                # 死路**——legacy 选择器（#nc_1_n1z / .nc_iconfont / .btn_slide /
                # .sm-btn）永远匹配不到 aliyunCaptcha 的 knob，落下去只会
                # slider_wait failed reason=slider_not_found → 300s manual_wait
                # 烧满预算（2026-11-30 z.ai 17 连败实证：每轮白等 50~90s 且
                # 从不恢复）。
                # 判据：provider 是 aliyun 形态（它自己报过 expired / locate
                # 失败于 knob），且页面上 legacy 选择器一个都没有 → 落 legacy
                # 纯属浪费预算，直接进被动恢复。
                if await self._legacy_path_is_useless():
                    logger.warning(
                        f"[{self.pure_user_id}] legacy selectors cannot match this "
                        f"challenge ({self._provider.name}) — skipping legacy ceremony"
                    )
                    self._emit_step("legacy", "slider_wait", "skipped", reason="legacy_selectors_unmatched")
                    return await self._fallback_or_fail(verify_url)
                logger.warning(f"[{self.pure_user_id}] provider mode failed, falling back to legacy")
            else:
                # 0.16.14：provider 都没识别出来时，legacy 也不一定是死路——
                # 但判据必须**看页面形态**而不是看 provider 名字（provider 未
                # 选中时没有名字可依赖）。_legacy_path_is_useless 正是形态判据：
                # legacy 选择器零命中 + aliyunCaptcha 痕迹在页 → legacy 必然
                # 匹配不到 knob，落下去只是白烧 15s 选择器等待 + 300s 人工等待
                # （2026-11-16 生产实弹：检测失败 → classic AWSC 仪式 → 什么
                # 都匹配不到 → 240s SIGKILL，归因不可得）。
                logger.warning(f"[{self.pure_user_id}] provider detection failed, using legacy mode")
                if await self._legacy_path_is_useless():
                    logger.warning(
                        f"[{self.pure_user_id}] legacy selectors cannot match this "
                        f"challenge (aliyunCaptcha shape) — skipping legacy ceremony"
                    )
                    self._emit_step("legacy", "slider_wait", "skipped", reason="legacy_selectors_unmatched")
                    return await self._fallback_or_fail(verify_url)

        # ── Legacy 模式：硬编码选择器 + 录制轨迹 ──
        return await self._run_legacy_solve_loop(verify_url)

    async def _legacy_path_is_useless(self) -> bool:
        """页面上的挑战形态与 legacy 选择器不匹配 → 落 legacy 是纯浪费。

        0.16.9：legacy 选择器（#nc_1_n1z / .nc_iconfont / .btn_slide /
        .sm-btn）属于**经典 AWSC nc.js 产品**，与 aliyunCaptcha.js 弹窗拼图是
        两个不同产品——两者 DOM 永不共存（provider docstring 已明示）。
        所以判据用**页面形态**而不是 provider 名字：
          - legacy 选择器一个都匹配不上，且
          - aliyunCaptcha 弹窗/knob 在页面上
        → legacy 必然失败，落下去只是白烧预算。

        0.16.9 实测形态（2026-11-30 z.ai 17 连败）：provider 选中 aliyun →
        locate 失败 → 落 legacy → slider_wait failed reason=slider_not_found
        → 300s manual_wait 烧满预算。
        """
        if self.page is None:
            return False
        selectors = getattr(self, "selectors", None) or DEFAULT_SELECTORS
        legacy_sels = [
            selectors.get("slider_btn", ""),
            *selectors.get("slider_alt", ()),
        ]
        legacy_sels = [s for s in legacy_sels if s]
        if not legacy_sels:
            return False
        try:
            shape = await self.page.evaluate(
                "(sels) => ({"
                " legacy_hits: sels.filter(s => { try { return !!document.querySelector(s); }"
                " catch (e) { return false; } }),"
                " aliyun_present: !!document.querySelector("
                "'#aliyunCaptcha-window-popup, #aliyunCaptcha-window-float,"
                " #aliyunCaptcha-sliding-slider, #aliyunCaptcha-sliding-body')"
                "})",
                legacy_sels,
            )
        except Exception:
            return False
        if not isinstance(shape, dict):
            return False
        if shape.get("legacy_hits"):
            return False
        return bool(shape.get("aliyun_present"))

    async def _run_legacy_solve_loop(self, verify_url: str):
        """Legacy 求解循环 — 录制回放 + 数学生成 + 重试"""
        self._emit_step("legacy", "slider_wait", "started", timeout_s=15.0)
        if not await self._wait_slider():
            logger.warning(f"[{self.pure_user_id}] slider not found on page")
            self._emit_step("legacy", "slider_wait", "failed", reason="slider_not_found")
            await self._save_debug_screenshot("slider_not_found")
            return await self._fallback_or_fail(verify_url)
        await self._install_net_tap(self.page)
        self._emit_step("legacy", "slider_wait", "ok")

        self._emit_step("legacy", "distance_detection", "started")
        distance = await self._calc_distance_multi_source()
        if distance is None or distance <= 0:
            logger.warning(f"[{self.pure_user_id}] cannot determine distance")
            self._emit_step("legacy", "distance_detection", "failed", distance=distance)
            return await self._fallback_or_fail(verify_url)
        self._emit_step("legacy", "distance_detection", "ok", distance=distance)

        success_code = self.selectors["success_code"]

        # 一次 solve 只建一个 GestureSession；环内每次 attempt 先 next 再只播 plan。
        session = GestureSession(
            getattr(self, "_trajectory_pool", None),
            getattr(self, "pure_user_id", "default"),
            getattr(self, "trajectory_mode", "auto"),
        )
        last_code = None
        logger.info(f"[{self.pure_user_id}] trying orthogonal gesture session...")
        for attempt in range(1, self.MAX_RETRIES + 1):
            plan = session.next(float(distance or 0.0), last_code)
            if plan is None:
                logger.warning(f"[{self.pure_user_id}] gesture session exhausted (mode={self.trajectory_mode})")
                return await self._fallback_or_fail(verify_url)
            self._active_plan = plan
            self._emit_step(
                "legacy",
                "slide_attempt",
                "started",
                mode=plan.archetype,
                attempt=attempt,
                distance=distance,
            )
            try:
                await self._do_slide(distance, attempt)
            except DragDispatchError as e:
                logger.warning(
                    f"[{self.pure_user_id}] CDP drag dispatch failed: {e}; "
                    "aborting rather than locking the same gesture family"
                )
                return await self._fallback_or_fail(verify_url)
            ok, code = await self._wait_slide_outcome(6.0, success_code)
            last_code = code if code is not None else -1
            self.last_slide_code = last_code
            # R7：归因按 attempt 粒度维护——本轮拿到拒绝回执才置
            # verified=False + 透传 F 码；本轮成功置 True；本轮失败且无新
            # 回执（捕获面 miss/超时）时清 verified，不把上一轮的 F001
            # 归因错安到本轮失败上（upstream_code 保留供日志对照）。
            if getattr(self, "_slide_upstream_code", None):
                self.last_upstream_code = self._slide_upstream_code
                self.last_verified = False
            elif ok:
                self.last_verified = True
                self.last_upstream_code = None
            else:
                self.last_verified = None
            logger.info(
                f"[{self.pure_user_id}] gesture {plan.archetype} attempt {attempt}: "
                f"ok={ok} code={code} "
                f"upstream={getattr(self, 'last_upstream_code', None) or '-'}"
            )
            self._emit_step(
                "legacy",
                "slide_attempt",
                "ok" if ok else "failed",
                mode=plan.archetype,
                attempt=attempt,
                slide_code=code,
            )
            if ok:
                cookies = await self._get_cookies()
                self._success_outcome = "legacy_pass"
                self._success_extra = {"archetype": getattr(plan, "archetype", None), "attempt": attempt}
                logger.success(f"[{self.pure_user_id}] pass! ({plan.archetype}, attempt={attempt})")
                cookies = await self._settle_x5sec(self.page, cookies)
                return True, cookies
            if is_punish_slide_code(code):
                # 300 = other-punish：设备/会话已被判罚，与轨迹无关。换手势再拖
                # 不会改变判决，只会追加风控确认样本并加深惩罚——立即停止自动
                # 拖动，转被动恢复（票据收割 / CDP 手动等待）。
                logger.warning(
                    f"[{self.pure_user_id}] slide code={code} (other-punish) — "
                    "device/session penalized, stopping auto drags; entering passive recovery"
                )
                self._emit_telemetry_event(
                    "slide_punish_stop", slide_code=code, attempt=attempt, mode="legacy"
                )
                break
            if last_code == UPSTREAM_REJECT_CODE:
                # R7：上游显式拒绝回执（F001 行为风控 / F015 位置错）。同会话
                # 原路重拖只会给风控追加确认样本——停止自动拖动，归因交给
                # 调用方（F001 类换新会话 / F015 类重取图）。
                logger.warning(
                    f"[{self.pure_user_id}] slide rejected by upstream receipt "
                    f"(code={self.last_upstream_code}) — stopping auto drags"
                )
                self._emit_telemetry_event(
                    "slide_reject_stop", slide_code=last_code,
                    upstream_code=self.last_upstream_code, attempt=attempt, mode="legacy",
                )
                break
            if self._bx_voucher:
                return await self._fallback_or_fail(verify_url)
            if attempt < self.MAX_RETRIES:
                await asyncio.sleep(2 + random.uniform(1, 2))
                if not await self._wait_slider(10.0):
                    break
                distance = await self._calc_distance_multi_source() or distance

        logger.warning(f"[{self.pure_user_id}] all auto retries exhausted")
        return await self._fallback_or_fail(verify_url)

    async def _export_human_drag_recording(self, verify_url: str = ""):
        """把用户在本标签页里手动拖过的真实动作录进轨迹池（0.6.27 学习闭环）。

        录制器（DRAG_RECORDER_JS）记录可信鼠标事件；读取最近一次完成的拖动，
        转换入池（success=True，source=human_cdp）。非真实拖动自动跳过。

        0.10.2：读到的记录立即从 sessionStorage 消费掉——本方法在成功路径与
        兜底路径都会被调一次，原实现因此把同一条拖动重复入库（线上实测两条
        相隔 25ms）。时序归一化在 human_events_to_points 里完成（录制墙钟
        13-17s 会被压回设计带，几何不变）。
        """
        if not (getattr(self, "page", None) and getattr(self, "_trajectory_pool", None)):
            return
        try:
            from slidex._drag import human_events_to_points
            raw = await self.page.evaluate(
                "() => { try { const v = sessionStorage.getItem('__slidexLastDrag'); "
                "sessionStorage.removeItem('__slidexLastDrag'); "
                "return JSON.parse(v || 'null'); } catch (e) { return null; } }"
            )
            if not raw or not raw.get("done"):
                return
            pts, distance, duration = human_events_to_points(raw.get("events") or [])
            if not pts:
                logger.debug(f"[{self.pure_user_id}] human drag recording skipped (not a real drag)")
                return
            saved = self._trajectory_pool.save_trajectory(
                pts, self.pure_user_id, distance, True, verify_url, duration, source="human_cdp"
            )
            if saved:
                logger.info(
                    f"[{self.pure_user_id}] human drag trajectory saved to pool "
                    f"(dist={distance:.0f}px, {len(pts)} pts, normalized motion={duration:.0f}ms) "
                    "— 自动拖动将优先回放真人轨迹"
                )
            else:
                # 闸门拒收（坐标轴坏 / 非有限数）也是正常路径：不打 success，
                # 否则靠日志判断"录制已入池"会得出相反结论。
                logger.info(
                    f"[{self.pure_user_id}] human drag trajectory NOT pooled "
                    f"(dist={distance:.0f}px, {len(pts)} pts, rejected by geometry gate)"
                )
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] human drag export failed: {e}")


    async def _fallback_or_fail(self, verify_url):
        # 手动通过收割：checkCookie 链已在页面层走通并发出 bx-x5sec 票据
        # （典型场景：CDP 模式下真人在外部浏览器拖过了滑块），但 provider 的
        # 结果等待器只认自己流水线的完成信号，legacy 循环又只见"滑块已消失"，
        # 全部重试耗尽走到这里 —— 页面层验证其实是成功的。此时绝不能把已捕获
        # 的票据当失败丢弃：结算成 x5sec 返回，bot 侧才能合并并重试 token API。
        if self._bx_voucher:
            logger.info(f"[{self.pure_user_id}] bx voucher captured — harvesting page-level pass")
            self._emit_telemetry_event("voucher_harvested", source="fallback_or_fail")
            self._emit_step("solve", "voucher_harvest", "started", reason="voucher_captured_before_fail")
            try:
                cookies = await self._get_cookies()
                cookies = await self._settle_x5sec(self.page, cookies)
            except Exception as e:
                logger.warning(f"[{self.pure_user_id}] voucher harvest settle failed: {e}")
                self._emit_step("solve", "voucher_harvest", "failed", reason=str(e))
                cookies = None
            if self._has_validation_cookie(cookies):
                # 标签澄清：该路径的票据绝大多数来自自动拖动（0.6.15-0.6.21 两战
                # 均全自动），"manual" 旧标签曾误导排查——"manual pass" 专属
                # CDP 人工等待期真人拖过的分支
                self._success_outcome = "voucher_harvest"
                logger.success(f"[{self.pure_user_id}] pass! (auto voucher harvest)")
                await self._export_human_drag_recording(verify_url)
                self._emit_step("solve", "voucher_harvest", "ok")
                return True, cookies
            logger.warning(f"[{self.pure_user_id}] voucher present but x5sec did not settle")
            self._emit_step("solve", "voucher_harvest", "failed", reason="x5sec_absent")
        if self._is_cdp_mode and self.page is not None:
            # CDP 模式最后一张牌：自动拖动耗尽后不立即放弃——页面开在用户
            # 真实浏览器里，人工随时可能拖过。保持响应监听轮询等待：
            # 票据头出现（checkCookie 链走通）或 x5sec 直接落 jar 即收割。
            # 人工拖动后若仍无果才返回失败。须留足 solve 看门狗预算。
            wait_s = max(0.0, self.MANUAL_VOUCHER_WAIT_S)
            # 人工等待必须让位外层预算：自动阶段已耗掉的时间从预算里扣。
            # 否则等待中途被 cancel，用户临门一脚的拖动成果随 cancel 丢弃
            # （看门狗出口不结算票据，直接 False/None）。
            # 0.16.10：外层预算取 min(本进程看门狗, service 硬预算)。service
            # 用 asyncio.wait_for(170s) 包住 solve，若只按看门狗 600s 算，
            # manual_wait 仍会跑满 300s → 必被 170s cancel 成 solve_timeout
            # （2026-12-02 实弹：submit t=17s、返回 t=187s，全程无结论）。
            _budget = self.SOLVE_WATCHDOG_TIMEOUT_S
            _svc_budget = getattr(self, "service_budget_s", None)
            if _svc_budget:
                _budget = min(_budget, _svc_budget)
            _t0 = getattr(self, "_solve_t0", None)
            if _t0 is not None:
                # 余量 25s：收割后的 _export_human_drag_recording、_maybe_record_success
                # （指纹/出口 IP 补采 ≤8s）与 _finalize_telemetry 都在预算内跑
                remaining = _budget - (time.monotonic() - _t0) - 25.0
                if remaining < wait_s:
                    wait_s = max(0.0, remaining)
                    logger.info(
                        f"[{self.pure_user_id}] manual wait capped to {wait_s:.0f}s "
                        f"by budget {_budget:.0f}s"
                    )
            logger.info(f"[{self.pure_user_id}] CDP mode: waiting up to {wait_s:.0f}s for manual pass on the visible page")
            self._emit_step("solve", "manual_wait", "started", timeout_s=wait_s)
            loop = asyncio.get_event_loop()
            deadline = loop.time() + wait_s
            # 0.16.14：「曾见过挑战」是拼图通过判据的必需前置条件。
            # 此前代码从未建立这个前提 → 页面根本没有验证码时，第一次轮询
            # 就满足「浮窗消失 + 无英文文案」→ 假报 pass!。
            seen_challenge = False
            while loop.time() < deadline:
                if self.page is not None and callable(getattr(self.page, "is_closed", None)) and self.page.is_closed():
                    logger.warning(f"[{self.pure_user_id}] page closed during manual wait")
                    self._emit_step("solve", "manual_wait", "failed", reason="page_closed")
                    break
                if self._bx_voucher:
                    try:
                        cookies = await self._get_cookies()
                        cookies = await self._settle_x5sec(self.page, cookies)
                    except Exception as e:
                        logger.warning(f"[{self.pure_user_id}] manual wait settle failed: {e}")
                        cookies = None
                    if self._has_validation_cookie(cookies):
                        self._success_outcome = "manual_pass_wait"
                        logger.success(f"[{self.pure_user_id}] pass! (manual pass during wait)")
                        await self._export_human_drag_recording(verify_url)
                        self._emit_step("solve", "manual_wait", "ok")
                        return True, cookies
                try:
                    jar = await self._get_cookies()
                except Exception:
                    jar = {}
                if jar.get("x5sec"):
                    self._success_outcome = "jar_landed"
                    logger.success(f"[{self.pure_user_id}] pass! (x5sec landed in jar during manual wait)")
                    await self._export_human_drag_recording(verify_url)
                    self._emit_step("solve", "manual_wait", "ok")
                    return True, jar
                # 拼图形态（jigsaw-captcha-js，z.ai 注册链 2026-11-19 实弹）成功
                # 信号：浮窗消失/隐藏且页面不再出现验证文案。该形态没有 x5sec
                # 票据与 bx voucher（成功只在页面 wrapper 打 console 🎉 参数），
                # 既有收割面全部 miss —— 人拖通过或回执竞态（get_result 5s
                # 超时先于 🎉 落地）都会把已通过的页面当失败白等 300s。
                # 浮窗在进入 manual wait 前已确认存在，此刻消失即视为通过。
                # 0.14.1：浮窗仍可见时短路跳过全页文案扫描（querySelectorAll
                # 全 DOM 遍历是本 loop 唯一重活，1.5s 一次白扫 300s）——浮窗
                # 在即未通过，无需问「页面还有没有验证文案」。
                # 0.14.2：可见性判定不再单押 `aliyunCaptcha-hidden` 类名
                # （review P2：该类名仅在 solver 此一处出现，无 SDK DOM 实证
                # 佐证；类名若漂移会导致浮窗已消失仍被判"在"，白等满 300s）。
                # 改 getComputedStyle display/visibility + offsetParent 三路
                # 兜底——任何一路判隐都算消失，与类名实现解耦。
                # 0.16.14：判据从「浮窗消失 + 无英文文案」升级为三段组合
                # （复用 ~/.zfind/slider_remote.py:wait_for_page_pass 已验证语义）：
                #   ① 有挑战存在的证据（曾见过挑战 UI，或 provider 曾选中）
                #   ② 页面无验证文案（中英双语 + 过期态）
                #   ③ 挑战 UI 已收起，**或** SDK 已把文案改成成功文案
                # 缺 ① 会把「从未出现过挑战的页面」在第一次轮询就判 pass
                # （生产实弹 268ms 假成功 → 200 空壳 success，无 param 无 x5sec）；
                # 缺 ② 会把「浮窗被 X 关掉但文案仍在」误判成通过。
                # ③ 里的「成功文案」分支对齐 provider 口径：通过后 SDK 可能
                # 保留浮窗只改文案（_SUCCESS_PAT「验证通过」），此时浮窗可见
                # 但挑战已结束——不能因为「浮窗还在」就把已通过当没通过。
                if self.page is not None and not self.page.is_closed():
                    try:
                        state = await self.page.evaluate(_challenge_state_js())
                    except Exception:
                        state = None
                    if isinstance(state, dict):
                        if state.get("popup_visible") or state.get("knob_visible") \
                                or state.get("legacy_knob_visible"):
                            seen_challenge = True
                        has_evidence = seen_challenge or getattr(self, "_provider", None) is not None
                        challenge_now = bool(state.get("challenge"))
                        ui_cleared = not (state.get("popup_visible")
                                          or state.get("knob_visible")
                                          or state.get("legacy_knob_visible"))
                        if has_evidence and not challenge_now and (ui_cleared or state.get("passed")):
                            self._success_outcome = "manual_pass_wait"
                            logger.success(
                                f"[{self.pure_user_id}] pass! (jigsaw modal dismissed during manual wait)")
                            await self._export_human_drag_recording(verify_url)
                            self._emit_step("solve", "manual_wait", "ok")
                            try:
                                cookies = await self._get_cookies()
                            except Exception:
                                cookies = None
                            return True, cookies
                await asyncio.sleep(self.MANUAL_POLL_INTERVAL_S)
            logger.warning(f"[{self.pure_user_id}] manual wait expired without a pass")
            self._emit_step("solve", "manual_wait", "failed", reason="no_manual_pass")
            self._emit_telemetry_event("fallback_skipped", reason="cdp_mode")
            self._emit_step("remote", "remote_fallback", "skipped", reason="cdp_mode")
            return False, None
        if self.trajectory_mode in ("auto", "recorded"):
            try:
                result = await self._fallback_to_remote(verify_url)
                if result[0]:
                    return result
                if result[1] is not None:
                    return result
            except Exception as e:
                logger.error(f"[{self.pure_user_id}] remote fallback failed: {e}")
                self._emit_step("remote", "remote_fallback", "failed", reason=str(e))
        return False, None

    # ════════════════════════════════════════════════════════════
    #  远程人工兜底
    # ════════════════════════════════════════════════════════════
    async def _fallback_to_remote(self, verify_url) -> Tuple[bool, Optional[dict]]:
        try:
            from slidex.remote import captcha_controller
        except ImportError:
            logger.warning(f"[{self.pure_user_id}] captcha_remote_control not available")
            self._emit_step("remote", "remote_fallback", "skipped", reason="remote_controller_unavailable")
            return False, None

        session_id = f"slider_fallback_{self.pure_user_id}_{int(time.time())}"
        logger.info(f"[{self.pure_user_id}] starting remote fallback session: {session_id}")
        self._emit_telemetry_event("fallback_started", fallback="remote", session_id=session_id)
        self._emit_step("remote", "remote_fallback", "started", session_id=session_id, verify_url=verify_url)

        if not self.page:
            if self._is_cdp_mode:
                logger.warning(f"[{self.pure_user_id}] CDP mode: cannot fallback without a page")
                self._emit_step("remote", "remote_fallback", "skipped", reason="cdp_without_page")
                return False, None
            try:
                await self._init_browser()
                await self._load_page(verify_url)
                await self._wait_slider()
            except Exception as e:
                logger.error(f"[{self.pure_user_id}] failed to init browser for remote: {e}")
                self._emit_step("remote", "remote_fallback", "failed", reason=str(e))
                return False, None

        session_created = False
        try:
            try:
                await captcha_controller.create_session(
                    session_id, self.page, cookie_id=self.pure_user_id
                )
                session_created = True
                self._emit_step("remote", "session_created", "ok", session_id=session_id)
            except Exception as e:
                logger.error(f"[{self.pure_user_id}] create remote session failed: {e}")
                self._emit_step("remote", "session_created", "failed", session_id=session_id, reason=str(e))
                return False, None

            # 发送通知（通过注入的回调）
            if self._notification_callback:
                try:
                    # 控制 URL 携带一次性 ticket 而非长期 token：token 不落入访问日志/
                    # Referer/浏览器历史，页面 GET 时由服务端换 ticket 入页面内存。
                    control_ticket = captcha_controller.issue_control_ticket(session_id)
                    control_path = f"/api/captcha/control/{session_id}?ticket={control_ticket}"
                    asyncio.ensure_future(
                        self._notification_callback(
                            self.cookie_id,
                            f"【滑块验证需要人工介入】\nCookie: {self.cookie_id}\nSession: {session_id}\nURL: {control_path}\n"
                            f"请访问滑块控制页面完成验证",
                            "滑块验证 - 人工介入"
                        )
                    )
                except Exception as e:
                    logger.warning(f"[{self.pure_user_id}] notification failed: {e}")

            self.last_fallback_used = "remote"
            timeout = self._config.remote_captcha_timeout
            poll_interval = self._config.remote_captcha_poll_interval
            deadline = time.time() + timeout

            while time.time() < deadline:
                try:
                    completed = await captcha_controller.check_completion(session_id)
                    if completed:
                        logger.success(f"[{self.pure_user_id}] remote solve completed!")
                        self._emit_step("remote", "remote_completion", "ok", session_id=session_id)
                        cookies = await self._get_cookies()
                        if self._requires_validation_cookie(verify_url) and not self._has_validation_cookie(cookies):
                            logger.warning(
                                f"[{self.pure_user_id}] remote completion missing validation cookie; "
                                "treating as unresolved"
                            )
                            self._emit_telemetry_event(
                                "fallback_validation_cookie_missing",
                                fallback="remote",
                                session_id=session_id,
                                cookie_names=sorted((cookies or {}).keys()),
                            )
                            self._emit_step(
                                "remote",
                                "validation_cookie",
                                "failed",
                                session_id=session_id,
                                cookie_names=sorted((cookies or {}).keys()),
                                verify_url=verify_url,
                            )
                            self._telemetry_summary["failure_reason"] = "x5_validation_cookie_missing"
                            return False, cookies
                        self._emit_telemetry_event("fallback_completed", fallback="remote", session_id=session_id)
                        self._emit_step(
                            "remote",
                            "validation_cookie",
                            "ok",
                            session_id=session_id,
                            cookie_names=sorted((cookies or {}).keys()),
                        )
                        try:
                            recording = captcha_controller.finish_recording(session_id)
                            if recording and recording.get("points"):
                                saved = self._trajectory_pool.save_trajectory(
                                    recording["points"], self.pure_user_id,
                                    recording.get("distance", 0), True, verify_url,
                                    recording.get("duration_ms", 0))
                                if saved:
                                    logger.info(f"[{self.pure_user_id}] trajectory recorded from remote solve")
                                else:
                                    logger.info(
                                        f"[{self.pure_user_id}] remote trajectory NOT pooled "
                                        "(rejected by geometry gate)"
                                    )
                        except Exception as e:
                            logger.warning(f"[{self.pure_user_id}] trajectory record failed: {e}")
                        return True, cookies
                    await asyncio.sleep(poll_interval)
                except Exception as e:
                    logger.warning(f"[{self.pure_user_id}] poll error: {e}")
                    self._emit_step("remote", "poll", "failed", session_id=session_id, reason=str(e))
                    await asyncio.sleep(poll_interval)

            logger.warning(f"[{self.pure_user_id}] remote fallback timed out after {timeout}s")
            self._emit_telemetry_event("fallback_timeout", fallback="remote", session_id=session_id, timeout_s=timeout)
            self._emit_step("remote", "remote_fallback", "failed", session_id=session_id, reason="timeout", timeout_s=timeout)
            return False, None
        finally:
            if session_created:
                try:
                    await captcha_controller.close_session(session_id)
                except Exception:
                    pass

    # ════════════════════════════════════════════════════════════
    #  多源距离计算（链式 fallback + 自适应校准）
    # ════════════════════════════════════════════════════════════
    async def _calc_distance_multi_source(self) -> Optional[float]:
        """缺口行程来自图像匹配；JS 轨道宽-按钮宽只是可滑动上限，不当缺口。
        scale 型（nc.js"拖到最右边"，无缺口）例外：满行程即目标，
        图像匹配出的"缺口"是背景纹理伪匹配（生产实测恒 87px/conf 0.31）。"""
        self._scale_slider = False
        js_dist = await self._calc_distance_js()
        logger.debug(f"[{self.pure_user_id}] JS max travel: {js_dist}")

        if self._scale_slider and js_dist and js_dist > 0:
            logger.info(
                f"[{self.pure_user_id}] scale slider detected: travel=full {js_dist:.0f}px "
                "(no gap to match — slide to end)"
            )
            self._emit_telemetry_event(
                "distance_detected", distance=float(js_dist), source="scale_full_travel"
            )
            return float(js_dist)

        img_dist = await self._calc_distance()
        if img_dist and img_dist > 0:
            travel = clamp_travel(img_dist, js_dist)
            if js_dist and js_dist > 0 and img_dist > js_dist:
                logger.warning(
                    f"[{self.pure_user_id}] image gap {img_dist:.0f}px exceeds JS max travel "
                    f"{js_dist:.0f}px, clamping"
                )
            self._emit_telemetry_event(
                "distance_detected",
                distance=travel,
                source="image_match",
                image_distance=img_dist,
                max_travel=js_dist,
            )
            return travel

        try:
            scope = self._challenge_scope()
            track_w = await scope.evaluate(
                """(sel) => {
                    const el = document.querySelector(sel);
                    return el ? el.offsetWidth : 0;
                }""", self.selectors["track_width"])
            if track_w and track_w > 0:
                estimated = clamp_travel(track_w * 0.85, js_dist)
                logger.warning(f"[{self.pure_user_id}] estimated distance from track: {estimated:.0f}px")
                self._emit_telemetry_event("distance_detected", distance=estimated, source="track_estimate")
                return estimated
        except Exception:
            pass

        return None

    async def _calc_distance(self):
        logger.debug(f"[{self.pure_user_id}] calculating distance via image match...")
        await asyncio.sleep(0.5)
        try:
            bg = await self._query_in_challenge_scope(self.selectors["bg_img"])
            piece = await self._query_in_challenge_scope(self.selectors["piece_img"])
            if not bg or not piece:
                logger.debug(f"[{self.pure_user_id}] image selectors not found bg={bool(bg)} piece={bool(piece)}")
                return None
            bb = await bg.screenshot(type="png")
            pb = await piece.screenshot(type="png")
            if bb and pb:
                offset = self._calibration.get("offset_correction", -35)
                d = SliderImageMatcher.find_gap_from_bytes(bb, pb, offset)
                if d and d > 0:
                    logger.info(f"[{self.pure_user_id}] image match distance: {d} (offset={offset})")
                    self._emit_telemetry_event("distance_detected", distance=float(d), source="image_match")
                    return float(d)
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] image match error: {e}")
        return None

    async def _calc_distance_js(self):
        try:
            scope = self._challenge_scope()
            d = await scope.evaluate("""(selectors) => {
                const b = document.querySelector(selectors.slider_btn);
                const t = document.querySelector(selectors.slider_track);
                if (!b || !t) return {js_dist: 0};
                const bw = b.getBoundingClientRect();
                const tw = t.getBoundingClientRect();
                const st = document.querySelector('#nc_1__scale_text, .nc_scale_text, .nc-lang-cnt, [id*=scale_text]');
                return {
                    js_dist: tw.width - bw.width,
                    track_width: tw.width,
                    btn_width: bw.width,
                    scale_slider: !!st || !document.querySelector(selectors.piece_img),
                };
            }""", {
                "slider_btn": self.selectors["slider_btn"],
                "slider_track": self.selectors["slider_track"],
                "piece_img": self.selectors["piece_img"],
            })
            if isinstance(d, dict):
                dist = float(d.get("js_dist", 0))
                if dist > 0:
                    logger.info(f"[{self.pure_user_id}] JS dist={dist:.0f}px "
                                f"(track={d.get('track_width',0):.0f}, btn={d.get('btn_width',0):.0f}, "
                                f"scale={bool(d.get('scale_slider'))})")
                    self._scale_slider = bool(d.get("scale_slider"))
                    return dist
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] JS calc error: {e}")
        return None

    # ════════════════════════════════════════════════════════════
    #  校准管理（只读已有 calibration.json；JS 已改为上限夹紧，不再学习 offset）
    # ════════════════════════════════════════════════════════════
    def _calibration_path(self):
        return Path(self._config.get_calibration_dir()) / self.pure_user_id / "calibration.json"

    def _load_calibration(self) -> dict:
        p = self._calibration_path()
        if p.exists():
            try:
                with open(p, "r") as f:
                    data = json.load(f)
                raw = int(data.get("offset_correction", self.OFFSET_CORRECTION_DEFAULT))
                low, high = self.OFFSET_CORRECTION_LIMITS
                if not (low <= raw <= high):
                    logger.warning(
                        f"[{self.pure_user_id}] calibration offset {raw} out of "
                        f"{self.OFFSET_CORRECTION_LIMITS}, resetting to default"
                    )
                    data["offset_correction"] = self.OFFSET_CORRECTION_DEFAULT
                return data
            except Exception:
                pass
        return {"offset_correction": self.OFFSET_CORRECTION_DEFAULT}

    def _save_calibration(self):
        p = self._calibration_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w") as f:
            json.dump(self._calibration, f)

    # ════════════════════════════════════════════════════════════
    #  浏览器初始化与页面加载
    # ════════════════════════════════════════════════════════════
    def _heal_stale_singleton_lock(self):
        """容器 recreate 时若上次验证还在跑，profile 卷里会留下指向旧容器
        hostname 的 SingletonLock——新 Chromium 拒绝启动且无对话框工具可
        提示（process_singleton_posix 'profile in use by another computer'）。
        这里在 launch 前自愈：锁目标 hostname 不是本机、或 pid 已无进程时清锁。"""
        try:
            profile = Path(str(self.profile_dir))
            lock = profile / "SingletonLock"
            if not lock.is_symlink():
                return
            target = os.readlink(str(lock))  # e.g. "oldhost-3486"
            host, _, pid_str = target.rpartition("-")
            stale = False
            if host and host != socket.gethostname():
                stale = True
            else:
                try:
                    stale = not psutil.pid_exists(int(pid_str))
                except ValueError:
                    stale = False
            if not stale:
                return
            for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
                p = profile / name
                try:
                    if p.is_symlink() or p.exists():
                        p.unlink()
                except Exception:
                    pass
            logger.warning(
                f"[{self.pure_user_id}] removed stale chromium SingletonLock "
                f"(target={target!r}, hostname={socket.gethostname()!r})"
            )
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] singleton lock heal skipped: {e}")

    async def _init_browser(self):
        self.automation_backend = _resolve_automation_backend()
        channel = _resolve_browser_channel()
        self.browser_channel = channel
        self._emit_step("browser", "browser_init", "started", headless=self.headless, proxy_enabled=bool(self.proxy), backend=self.automation_backend, channel=channel or "bundled-chromium")
        await ensure_profile_chromium_closed(str(self.profile_dir))
        self.profile_dir.mkdir(parents=True, exist_ok=True)

        pw = await (patchright_async_playwright if self.automation_backend == "patchright" else async_playwright)().start()
        self._playwright = pw
        kwargs = {"headless": self.headless,
                  "args": list(STEALTH_LAUNCH_ARGS) + list(ENV_CONSISTENCY_LAUNCH_ARGS) + list(MEMORY_GUARD_LAUNCH_ARGS)}
        if self.automation_backend == "patchright":
            # patchright 自带反检测注入与 launch 参数处理；多余的 init_script/启动参数
            # 反而扩大指纹面。只补环境一致性旗标与内存守卫，反检测面交给本体。
            kwargs["args"] = list(ENV_CONSISTENCY_LAUNCH_ARGS) + list(MEMORY_GUARD_LAUNCH_ARGS)
        if channel:
            kwargs["channel"] = channel
        proxy_host = self.proxy.get("proxy_host")
        proxy_port = self.proxy.get("proxy_port")
        if proxy_host and proxy_port:
            pt = str(self.proxy.get("proxy_type", "http")).lower()
            if pt in ("none", ""):
                pt = "http"
            kwargs["proxy"] = {"server": f"{pt}://{proxy_host}:{proxy_port}"}
        self._heal_stale_singleton_lock()
        launch_kwargs = {"user_data_dir": str(self.profile_dir), "viewport": {"width": 1920, "height": 1080}, **kwargs}
        try:
            self.context = await pw.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as e:
            # channel 启动失败（如 chrome 可执行路径解析异常）时回退自带 Chromium：
            # 滑块路径不能因升级引入的单点故障整体瘫痪；profile 锁类错误重试同样无益，原样抛出
            if channel and "channel" in kwargs and "profile in use" not in str(e).lower():
                logger.warning(f"[{self.pure_user_id}] channel={channel} launch failed ({e}); falling back to bundled chromium")
                self.browser_channel = None
                kwargs.pop("channel")
                self.context = await pw.chromium.launch_persistent_context(
                    user_data_dir=str(self.profile_dir),
                    viewport={"width": 1920, "height": 1080},
                    **kwargs,
                )
            else:
                raise
        self.page = await self.context.new_page()
        pid = find_chromium_pid_by_user_data_dir(str(self.profile_dir))
        if pid:
            record_chromium_pid(pid)
            self._browser_pid = pid

        if self.automation_backend != "patchright":
            # 0.14.0：注入 V2 反检测脚本（getter 链/toString/缺口探测加固版）。
            # SLIDEX_STEALTH_V2=0 回退 legacy 注入（逃生口，预期 V2 稳定后收口）。
            # 0.14.1：开关读取收口到 _behavior_prep.STEALTH_V2_ENABLED 单一事实源。
            if STEALTH_V2_ENABLED:
                await self.page.add_init_script(STEALTH_INIT_SCRIPT_V2)
            else:
                await self.page.add_init_script(STEALTH_INIT_SCRIPT)
        await self._inject_cookies()
        self.page.on("response", self._on_response)
        self.page.on("console", self._on_console)
        async def _on_nav(frame):
            if frame == self.page.main_frame:
                logger.debug(f"[{self.pure_user_id}] page navigated: {frame.url[:100]}")
        self.page.on("framenavigated", _on_nav)
        self.page.on("close", lambda: logger.warning(f"[{self.pure_user_id}] page closed!"))
        if self.automation_backend == "patchright":
            # patchright 下禁止创建 CDP 会话：Runtime.enable 正是其要规避的检测特征
            self._cdp = None
            self._emit_step("browser", "cdp_session", "skipped", reason="patchright_backend")
        else:
            try:
                self._cdp = await self.page.context.new_cdp_session(self.page)
                logger.debug(f"[{self.pure_user_id}] CDP session ready")
                self._emit_step("browser", "cdp_session", "ok")
            except Exception:
                self._cdp = None
                logger.warning(f"[{self.pure_user_id}] CDP session failed")
                self._emit_step("browser", "cdp_session", "failed")
        self._emit_step("browser", "browser_init", "ok", profile_dir=str(self.profile_dir))
        await self._audit_browser_fingerprint()

    # 指纹自审计：CDP 模式（用户真机）不跑——真机是对照组不是被审计对象。
    # JS 唯一事实源在 _success_record.FINGERPRINT_AUDIT_JS（成功链路记录共用同一常量）
    _FINGERPRINT_AUDIT_JS = FINGERPRINT_AUDIT_JS

    async def _audit_browser_fingerprint(self):
        """容器浏览器指纹自审计：把 UA/brands/WebGL 渲染串/字体/时区等硬信号量化进日志。

        容器路径的滑块被拒已定位为环境指纹问题（真人拖也 code=300，见部署文档
        0.6.15 节）；先看清容器浏览器在风控眼里长什么样，再决定下一轮迭代。
        一次性 evaluate + 一行 INFO，XY_SLIDER_FINGERPRINT_AUDIT=0 可关。
        成功链路记录（_success_record）复用此处快照作为成功时补采失败的回退。
        """
        if not env_bool("XY_SLIDER_FINGERPRINT_AUDIT", True):
            return
        if not getattr(self, "page", None):
            return
        try:
            info = await await_with_budget(
                self.page.evaluate(FINGERPRINT_AUDIT_JS), self.FINGERPRINT_AUDIT_TIMEOUT_S
            )
        except Exception as e:
            logger.warning(f"[{self.pure_user_id}] fingerprint audit failed: {e}")
            return
        if not isinstance(info, dict):
            logger.warning(f"[{self.pure_user_id}] fingerprint audit returned non-dict: {type(info).__name__}")
            return
        self._fingerprint_at_init = info
        order = (
            "ua", "brands", "uadPlatform", "platformVersion", "arch", "bitness", "uaFullVersion",
            "platform", "webdriver", "glVendor", "glRenderer", "languages", "timezone", "tzOffset",
            "hwConcurrency", "deviceMemory", "screen", "viewport", "plugins", "pdfViewer",
            "chromeKeys", "fonts",
        )
        parts = [f"{k}={info[k]}" for k in order if info.get(k) not in (None, "")]
        extra = [f"{k}={v}" for k, v in info.items() if k.endswith("Error")]
        logger.info(f"[{self.pure_user_id}] browser fingerprint | " + " | ".join(parts + extra))

    @staticmethod
    def _cdp_pre_activate_enabled() -> bool:
        """连接前主动唤醒冻结标签 —— 默认关闭,须显式 SLIDEX_CDP_PRE_ACTIVATE=1。

        唤醒手段是 /json/activate,它会把目标标签切到浏览器前台:目标越多、
        隧道 RTT 越大,用户就越会看到"打开前先被切一遍 tab"的抖动。真正的
        冻结标签(Chrome 内存节省/Memory Saver)应当在用户 PC 侧用启动参数
        关掉(见宿主 scripts/cdp_tunnel.ps1),而不是每次求解都靠切前台去唤醒。
        仅在无法关闭内存节省时才开启此开关作为兜底。
        """
        return env_bool("SLIDEX_CDP_PRE_ACTIVATE", False)

    @staticmethod
    def _cdp_probe_frozen_enabled() -> bool:
        """连接前冻结标签探针(0.6.37)—— 默认关闭,须显式 SLIDEX_CDP_PROBE_FROZEN=1。

        与 `SLIDEX_CDP_PRE_ACTIVATE` 的分工:后者是"连接前把所有 page 标签逐个切到
        前台",切得越多、隧道 RTT 越大,用户看到的抖动越明显。本探针反过来 —— 先用
        裸 WebSocket 对每个标签做一次 Runtime.evaluate 短超时探活,只对**确实无响应**
        的标签做 /json/activate 解冻。探针只读、不动标签顺序,因此可以安全地跑在
        connect **之前**:这正是 0.6.32 那把"默认关闭、只在吃满 45s 超时后才兜底"所缺
        的一环 —— 前置自愈,不白等一个完整握手超时。
        """
        return env_bool("SLIDEX_CDP_PROBE_FROZEN", False)

    @staticmethod
    def _cdp_rebuild_frozen_enabled() -> bool:
        """激活解冻后仍无响应的标签改用「关闭 + 重建」自愈 —— 默认关闭。

        重建会**关掉用户的标签页**(再以原 URL 新开一个),是有损操作,必须显式
        SLIDEX_CDP_REBUILD_FROZEN=1 才启用;且只对"激活解冻后仍探活失败"的目标动手,
        绝不因为探针一次判负就关标签。
        """
        return env_bool("SLIDEX_CDP_REBUILD_FROZEN", False)

    # /json/activate 兜底的预算:单请求 1s、最多 4 路并发、整体 3s。超出整体预算
    # 就不再等剩余结果(线程池收尾时各任务最多再各耗 1s)。
    _WAKE_REQUEST_TIMEOUT_S = 1.0
    _WAKE_TOTAL_BUDGET_S = 3.0
    _WAKE_MAX_WORKERS = 4

    # 冻结探针(0.6.37)预算:单个 Runtime.evaluate 往返 6s、最多 8 路并发。
    # 判据是"活标签能在预算内答话、冻结标签必然不答",所以预算必须大于这条链路
    # 上**活标签的实测往返**。0.6.37 定的 2s 是按局域网(毫秒级)想的,结果在生产
    # 的反向隧道上实测活标签握手要 2.05~2.12s —— 比预算还长,于是六个标签全判
    # "连不上",安全阀把探针整体降级为"无法判定",功能等于永不生效(还不如不做,
    # 只是白花 2s)。6s 给这条链路留了约 3 倍余量,而 8 路并发下即使全部标签都
    # 冻住,整体也只多等 6s,相对一次 45s 的握手超时仍然划算。预算可用
    # SLIDEX_CDP_PROBE_TIMEOUT 覆盖(见 _cdp_probe_timeout_s)。
    _PROBE_TIMEOUT_S = 6.0
    _PROBE_MAX_CONCURRENCY = 8
    _REBUILD_SETTLE_S = 0.5

    @staticmethod
    def _cdp_connect_timeout_s() -> float:
        """CDP 握手超时(秒),默认 45s;空值/非数字/非正数一律回落默认值。

        环境变量写错(如 SLIDEX_CDP_CONNECT_TIMEOUT= 或 =abc)不该让整条求解链路
        抛 ValueError——那属于最难排查的一类失败。0.6.42 起解析委托 _env.env_float
        （exclusive_minimum=0 表达「非正数回落」），契约不变。
        """
        return env_float("SLIDEX_CDP_CONNECT_TIMEOUT", 45.0, exclusive_minimum=0.0)

    @staticmethod
    def _cdp_probe_timeout_s() -> float:
        """冻结探针的单目标预算(秒),默认 6s;空值/非数字/非正数一律回落默认值。

        为什么要给这个旋钮:探针的判据是"预算内答不上话就算冻",而这个预算同时是
        这条链路的**延迟上限**。生产上容器经反向隧道连用户 PC 的 Chrome,活标签
        握手实测 2.05~2.12s;隧道更绕、或用户 PC 上行更差时只会更慢。硬编码一个
        按局域网想的数字,会让探针在慢链路上把所有标签都判成"连不上",安全阀随即
        把整次探测降级为"无法判定"—— 功能静默失效。给了 env 就能按实际链路调,
        而不用为了改一个常数发版。

        与 _cdp_connect_timeout_s 同样的容错,解析同样委托 _env.env_float。
        """
        return env_float("SLIDEX_CDP_PROBE_TIMEOUT", SliderSolver._PROBE_TIMEOUT_S,
                         exclusive_minimum=0.0)

    @staticmethod
    def _cdp_http_base(cdp_endpoint: str) -> Optional[str]:
        """从 CDP endpoint 推出 DevTools HTTP 根地址(ws(s) 同源映射到 http(s))。

        Playwright 的 endpoint 既可能是 ws://host:port/devtools/browser/<id>,也可能是
        裸 host:port 或 http://host:port;而 /json 一族只挂在 http(s)://host:port 上。

        裸 host:port 不走 urlparse 的结果:它对这种「不是 URL 的 URL」的切分随 Python
        版本而变 —— 3.11+ 因 scheme 必须以字母开头而整串落进 path,3.10 及更早却会把
        `127.0.0.1` 当成 scheme、只剩端口号落进 path(实测同一个 `127.0.0.1:9222`
        在两版上分别得到 `127.0.0.1:9222` 与 `9222`)。它本来就不是合法 URL,直接取
        原串的 authority 段反而稳定。
        """
        parsed = urlparse(cdp_endpoint)
        scheme = "https" if parsed.scheme in ("wss", "https") else "http"
        netloc = parsed.netloc
        if not netloc:
            netloc = cdp_endpoint.strip().lstrip("/").split("/", 1)[0]
        if not netloc:
            return None
        return f"{scheme}://{netloc}"

    @staticmethod
    def _fetch_cdp_json(cdp_endpoint: str, timeout_s: float = 3.0) -> Optional[List[Dict[str, Any]]]:
        """GET {base}/json 返回 target 列表;端点不可达或返回非列表时返回 None。"""
        base_url = SliderSolver._cdp_http_base(cdp_endpoint)
        if not base_url:
            return None
        req = urllib.request.Request(f"{base_url}/json", headers={"User-Agent": "slidex-cdp-probe"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            targets = json.loads(resp.read().decode("utf-8"))
        return targets if isinstance(targets, list) else None

    @staticmethod
    def _page_targets(targets: Optional[List[Dict[str, Any]]], require_ws: bool = False) -> List[Dict[str, Any]]:
        """筛出 type == "page" 且带 id 的目标;require_ws 再要求带 webSocketDebuggerUrl。"""
        out: List[Dict[str, Any]] = []
        for t in targets or []:
            if not isinstance(t, dict) or t.get("type") != "page" or not t.get("id"):
                continue
            if require_ws and not t.get("webSocketDebuggerUrl"):
                continue
            out.append(t)
        return out

    @staticmethod
    def _activate_cdp_target(base_url: str, target_id: str) -> bool:
        """GET {base}/json/activate/{id};成败以是否抛异常为准(HTTP 无有意义的返回体)。"""
        try:
            req = urllib.request.Request(
                f"{base_url}/json/activate/{target_id}",
                headers={"User-Agent": "slidex-cdp-wake"},
            )
            with urllib.request.urlopen(req, timeout=SliderSolver._WAKE_REQUEST_TIMEOUT_S):
                pass
            return True
        except Exception:
            return False

    @staticmethod
    def _activate_cdp_targets(base_url: str, target_ids: List[str]) -> int:
        """并发激活一批目标,返回成功数;整体预算 _WAKE_TOTAL_BUDGET_S 用尽即停。"""
        if not target_ids:
            return 0
        from concurrent.futures import ThreadPoolExecutor
        woken = 0
        deadline = time.monotonic() + SliderSolver._WAKE_TOTAL_BUDGET_S
        with ThreadPoolExecutor(max_workers=min(SliderSolver._WAKE_MAX_WORKERS, len(target_ids))) as pool:
            futures = [pool.submit(SliderSolver._activate_cdp_target, base_url, tid) for tid in target_ids]
            for fut in futures:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    if fut.result(timeout=remaining):
                        woken += 1
                except Exception:
                    pass
        return woken

    @staticmethod
    def _wake_cdp_targets(cdp_endpoint: str) -> int:
        """兜底唤醒外部 Chrome 的睡眠/冻结标签页(Memory Saver / 标签舍弃)。

        Playwright connect_over_cdp 时内部自动发送 Target.setAutoAttach(autoAttach=true)。
        若浏览器内存在被 Chrome 内存节省程序置于睡眠或冻结状态的后台标签页,该页面的
        渲染进程无法响应 Playwright 自动下发的 Page.enable / getFrameTree 等 RPC,
        导致整个 connect_over_cdp 挂满超时。Chrome 没有"只解冻、不切前台"的 HTTP 接口,
        唯一的事前手段就是 /json/activate,而它必然把目标标签切到前台。因此本函数只在
        connect 已经失败之后作为兜底调用一次,代价是用户前台 tab 会停在某个被激活的页上。

        不再做"跳过激活标签 + 结束时切回"的原因:Chrome 的 /json 序列化器
        (content/browser/devtools/devtools_http_handler.cc 的
        DevToolsHttpHandler::SerializeDescriptor)只输出 id / parentId / type / title /
        description / url / faviconUrl / webSocketDebuggerUrl / devtoolsFrontendUrl,
        **没有 active 字段**。原先基于 target["active"] 的判断恒为假,既跳不过当前标签,
        也不可能切回——那是死代码,不是优化。想根治切前台抖动请在用户 PC 侧用启动参数
        关掉内存节省(见宿主 scripts/cdp_tunnel.ps1),而不是靠切前台去解冻。

        返回真正激活成功的目标数;0 表示"什么都没做成"(端点不可达 / 无 page 目标),
        调用方据此决定是否值得再等一轮握手超时。
        """
        try:
            base_url = SliderSolver._cdp_http_base(cdp_endpoint)
            if not base_url:
                return 0
            page_ids = [t["id"] for t in SliderSolver._page_targets(SliderSolver._fetch_cdp_json(cdp_endpoint))]
            if not page_ids:
                return 0
            return SliderSolver._activate_cdp_targets(base_url, page_ids)
        except Exception as e:
            logger.debug(f"[wake_cdp_targets] probe failed or not applicable: {e}")
            return 0

    @staticmethod
    async def _probe_cdp_target_state(ws_url: str, timeout_s: Optional[float] = None) -> str:
        """探一个目标的状态:"alive" / "frozen" / "unknown"。

        判活标准不是"WebSocket 连得上"而是"能拿到应答":被内存节省冻结的标签,WS 握手
        常常仍能建立(浏览器进程代答),但渲染进程不处理 RPC,所以只有收到 {"id":1,...}
        才算活。需要 websockets(remote extra);未安装时返回 unknown。

        为什么是三态而不是布尔:"连不上"与"连得上但不答"必须分开。后者才是冻结标签的
        签名;前者更可能是目标已消失,或探针在这台机器上根本不可用(容器里的 websockets
        版本不兼容这套调用、端点被中间设备拦掉),把它也算成冻结会让自愈退化成"把所有
        标签都切一遍前台"—— 那正是本版要消灭的行为。所以连不上一律记 unknown,由调用方
        决定这份判定是否可信(见 _probe_frozen_cdp_targets 的安全阀)。
        """
        if not ws_url:
            return "unknown"
        try:
            import websockets
        except Exception as e:  # pragma: no cover - 仅在未装 remote extra 时走到
            logger.debug(f"[probe_cdp_target] websockets unavailable: {e}")
            return "unknown"
        budget = timeout_s if timeout_s and timeout_s > 0 else SliderSolver._cdp_probe_timeout_s()
        try:
            ws = await websockets.connect(ws_url, open_timeout=budget, close_timeout=budget)
        except Exception as e:
            logger.debug(f"[probe_cdp_target] {ws_url[:60]} handshake failed: {type(e).__name__}: {e}")
            return "unknown"
        try:
            await ws.send(json.dumps({
                "id": 1,
                "method": "Runtime.evaluate",
                "params": {"expression": "1", "returnByValue": True},
            }))
            raw = await asyncio.wait_for(ws.recv(), timeout=budget)
        except asyncio.TimeoutError:
            return "frozen"
        except Exception as e:
            logger.debug(f"[probe_cdp_target] {ws_url[:60]} no usable reply: {type(e).__name__}: {e}")
            return "frozen"
        finally:
            try:
                await ws.close()
            except Exception:
                pass
        try:
            msg = json.loads(raw)
        except Exception:
            return "frozen"
        return "alive" if isinstance(msg, dict) and msg.get("id") == 1 else "frozen"

    @staticmethod
    async def _probe_cdp_target_alive(ws_url: str, timeout_s: Optional[float] = None) -> bool:
        """_probe_cdp_target_state 的布尔视图:只有确证活着才算 True(unknown 不算活)。"""
        return await SliderSolver._probe_cdp_target_state(ws_url, timeout_s) == "alive"

    @staticmethod
    async def _probe_cdp_target_states(cdp_endpoint: str) -> List[Tuple[Dict[str, Any], str]]:
        """探测所有 page 目标,返回 (target, state) 对;判定不了时返回空列表。

        判定不了的情况(websockets 未安装、/json 不可达、没有带 ws 地址的 page 目标)
        一律返回空列表:自愈只应作用于**确证有问题**的标签,判定不了就什么都不做,
        退回原有"握手超时后兜底唤醒"的路径。

        **安全阀**:若所有目标都停在"连不上"(没有一个是 frozen 或 alive),说明问题出在
        探针这一侧而不是标签——容器里 websockets 版本不兼容、端点被中间设备拦掉等等。
        此时一律返回空列表:宁可不做,也不能把"探针坏掉"翻译成"所有标签都冻了"进而把
        用户的每个 tab 都切一遍前台。
        """
        try:
            import websockets  # noqa: F401
        except Exception:
            logger.debug("[probe_frozen] websockets not installed, skip frozen pre-probe")
            return []
        try:
            targets = SliderSolver._fetch_cdp_json(cdp_endpoint)
        except Exception as e:
            logger.debug(f"[probe_frozen] /json unreachable: {e}")
            return []
        pages = SliderSolver._page_targets(targets, require_ws=True)
        if not pages:
            return []
        sem = asyncio.Semaphore(SliderSolver._PROBE_MAX_CONCURRENCY)

        async def _one(target: Dict[str, Any]):
            async with sem:
                state = await SliderSolver._probe_cdp_target_state(target.get("webSocketDebuggerUrl") or "")
            return (target, state)

        results = await asyncio.gather(*(_one(t) for t in pages), return_exceptions=True)
        judged = [r for r in results if isinstance(r, tuple)]
        if not any(state != "unknown" for _, state in judged):
            logger.warning(
                f"[probe_frozen] {len(pages)} page target(s) 全部连不上 WS,探针无法判定"
                f"(websockets 不可用/版本不兼容?),跳过自愈以免误伤全部标签"
            )
            return []
        return judged

    @staticmethod
    async def _probe_frozen_cdp_targets(cdp_endpoint: str) -> List[Dict[str, Any]]:
        """需要处理的标签(非 alive):确证冻结的,以及探针可用时连不上的。

        探针可用(至少一个目标给了确定判定)时,连不上的目标同样可疑——它要么是渲染
        进程已消失,要么是会挂住 Playwright 附加的死目标,激活它无害且可能救命;
        真空洞的目标激活失败也无副作用。但**重建**只认确证冻结的(见
        _self_heal_frozen_cdp_tabs):有损操作需要最强证据。
        """
        states = await SliderSolver._probe_cdp_target_states(cdp_endpoint)
        return [t for t, state in states if state != "alive"]

    @staticmethod
    def _rebuild_cdp_target(cdp_endpoint: str, target: Dict[str, Any]) -> bool:
        """以原 URL 重开一个标签、再关掉那个已冻结的旧标签(先开后关,避免丢 URL)。

        有损操作 —— 会关掉用户的标签页 —— 因此只在 SLIDEX_CDP_REBUILD_FROZEN=1 且该
        标签**激活解冻后仍探活失败**时才被调用。Chrome 111+ 的 /json/new 只接受 PUT
        (GET 返回 405),且 URL 必须整段 quote,否则其中的 & / # 会被当成参数分隔符截断。
        旧标签关不掉不算失败:求解用的是新标签。
        """
        base_url = SliderSolver._cdp_http_base(cdp_endpoint)
        tid = (target or {}).get("id")
        if not base_url or not tid:
            return False
        url = (target.get("url") or "").strip() or "about:blank"
        try:
            new_req = urllib.request.Request(
                f"{base_url}/json/new?{quote(url, safe='')}",
                method="PUT",
                headers={"User-Agent": "slidex-cdp-rebuild"},
            )
            with urllib.request.urlopen(new_req, timeout=SliderSolver._WAKE_REQUEST_TIMEOUT_S * 2):
                pass
        except Exception as e:
            logger.debug(f"[rebuild_cdp_target] reopen {url[:60]} failed: {e}")
            return False
        try:
            close_req = urllib.request.Request(
                f"{base_url}/json/close/{tid}",
                headers={"User-Agent": "slidex-cdp-rebuild"},
            )
            with urllib.request.urlopen(close_req, timeout=SliderSolver._WAKE_REQUEST_TIMEOUT_S):
                pass
        except Exception as e:
            logger.debug(f"[rebuild_cdp_target] close {tid} failed (new tab已开): {e}")
        return True

    async def _self_heal_frozen_cdp_tabs(self, cdp_endpoint: str) -> int:
        """连接前自愈:探活 → 只解冻确证冻结的标签 →(可选)重建仍冻结的标签。

        与 0.6.32 的兜底唤醒的区别在**时机**与**范围**:这里是 connect 之前先探,
        只对真冻的标签动手,因此不必白等一个完整握手超时;激活解冻不可避免地会把
        这些标签切到前台,但数量从"全部 page"收敛到"真冻的那些"。

        返回最终处理(解冻或重建)的目标数。任何一步失败都只记日志、不抛出:
        自愈是纯优化,失败必须退回"照常握手",绝不能因为自愈本身把连接搞挂。
        """
        frozen = await self._probe_frozen_cdp_targets(cdp_endpoint)
        if not frozen:
            return 0
        base_url = self._cdp_http_base(cdp_endpoint)
        if not base_url:
            return 0
        logger.warning(
            f"[{self.pure_user_id}] detected {len(frozen)} frozen CDP page target(s) before connect; "
            f"activating only those (SLIDEX_CDP_PROBE_FROZEN=1)"
        )
        healed = await asyncio.to_thread(
            self._activate_cdp_targets, base_url, [t["id"] for t in frozen]
        )
        if not self._cdp_rebuild_frozen_enabled():
            return healed
        # 激活解冻是异步生效的(标签要重新调度渲染进程),留一点时间再复探。
        # 有损重建只认"复探仍无响应"(确证冻结)的标签 —— 连不上的目标不重建,
        # 否则一个刚被用户关掉的标签会被我们重新打开、变成一个多余的新 tab。
        await asyncio.sleep(self._REBUILD_SETTLE_S)
        states = await self._probe_cdp_target_states(cdp_endpoint)
        still = [t for t, state in states if state == "frozen"]
        if not still:
            return healed
        rebuilt = 0
        for target in still:
            ok = await asyncio.to_thread(self._rebuild_cdp_target, cdp_endpoint, target)
            rebuilt += 1 if ok else 0
        logger.info(
            f"[{self.pure_user_id}] rebuilt {rebuilt}/{len(still)} still-frozen CDP tab(s) "
            f"(SLIDEX_CDP_REBUILD_FROZEN=1: 用户标签被关闭并以原 URL 重开)"
        )
        return healed + rebuilt

    async def _connect_existing_browser(
        self, cdp_endpoint: str, page_url: str = "", attach_url_match: str = ""
    ):
        """连接已有浏览器(CDP 模式)— 不启动新浏览器"""
        # 连接前唤醒冻结标签会把用户的 tab 逐个切到前台(可见抖动),因此默认
        # 不做;只有显式开启 SLIDEX_CDP_PRE_ACTIVATE=1 时才主动唤醒一次。
        #
        # 0.6.37 起多一条更省的路径(同样默认关闭):SLIDEX_CDP_PROBE_FROZEN=1 时
        # 先探活、只解冻真冻的标签,不必等第一次握手吃满超时才发现问题。两者互斥,
        # 探针优先——它严格是"少切几个 tab"的超集行为。
        if self._cdp_probe_frozen_enabled():
            try:
                healed = await self._self_heal_frozen_cdp_tabs(cdp_endpoint)
                if healed:
                    logger.info(f"[{self.pure_user_id}] pre-connect self-heal handled {healed} frozen tab(s)")
            except Exception as heal_e:
                logger.debug(f"[{self.pure_user_id}] pre-connect frozen probe failed: {heal_e}")
        elif self._cdp_pre_activate_enabled():
            try:
                woken = await asyncio.to_thread(self._wake_cdp_targets, cdp_endpoint)
                if woken > 0:
                    logger.debug(f"[{self.pure_user_id}] pre-activated {woken} CDP page target(s)")
            except Exception as wake_e:
                logger.debug(f"[{self.pure_user_id}] pre-activate targets failed: {wake_e}")

        pw = await async_playwright().start()
        self._playwright = pw

        # connect_over_cdp 默认 180s:外部 Chrome 存在冻结标签(省内存模式)时附加
        # 阶段会挂满整个超时。收敛为可配置的超时(SLIDEX_CDP_CONNECT_TIMEOUT,默认 45s),
        # 快速失败交还周期。
        connect_timeout_s = self._cdp_connect_timeout_s()
        try:
            browser = await pw.chromium.connect_over_cdp(cdp_endpoint, timeout=connect_timeout_s * 1000)
        except Exception as connect_e:
            # 兜底:首次握手失败最常见的原因是外部 Chrome 含冻结标签(默认不开
            # SLIDEX_CDP_PRE_ACTIVATE,所以只有到这一步才唤醒)。唤醒成功才值得再等
            # 一轮握手;一个 page 目标都没激活(端点不可达 / 浏览器里没有 page 标签)
            # 说明失败与冻结标签无关,直接快速上抛,不再白等第二个完整超时。
            logger.warning(
                f"[{self.pure_user_id}] connect_over_cdp failed "
                f"({type(connect_e).__name__}), waking frozen tabs before one retry"
            )
            woken = 0
            try:
                woken = await asyncio.to_thread(self._wake_cdp_targets, cdp_endpoint)
            except Exception as wake_e:
                logger.debug(f"[{self.pure_user_id}] retry wake failed: {wake_e}")
            browser = None
            if woken > 0:
                logger.info(
                    f"[{self.pure_user_id}] woke {woken} CDP page target(s) "
                    f"(用户前台 tab 会停在其中之一), retrying handshake once"
                )
                try:
                    browser = await pw.chromium.connect_over_cdp(cdp_endpoint, timeout=connect_timeout_s * 1000)
                except Exception:
                    browser = None
            if browser is None:
                try:
                    await pw.stop()
                except Exception:
                    pass
                self._playwright = None
                raise connect_e
        if not browser.contexts:
            raise RuntimeError(f"No contexts found on CDP endpoint: {cdp_endpoint}")
        self.context = browser.contexts[0]

        # 附着模式（0.14.3）：URL 含 attach_url_match 的既有标签页上已有调用方
        # 的会话与表单状态（如注册页滑块），直接在其上求解；页面不归本实例
        # （_cdp_owned_page 保持 False，_close_cdp_only 绝不关它），也不导航、
        # 不注 cookie——注入反而会覆盖调用方会话。匹配不到回退下方 new_page
        # 导航语义，行为与旧版一致。
        attached_page = None
        match = (attach_url_match or "").strip()
        if match:
            for candidate in self.context.pages:
                try:
                    if match in (candidate.url or ""):
                        attached_page = candidate
                        break
                except Exception:
                    continue
        if attached_page is not None:
            self.page = attached_page
            self._cdp_owned_page = False
            logger.info(
                f"[{self.pure_user_id}] attached to existing page (url~={match!r}), "
                f"not owned by this instance"
            )
            # 附着模式也要人工拖动录制（0.14.3）：init script 对已加载页不生效，
            # 改用 evaluate 立即安装——只加 document 级监听器，不改动页面状态。
            # slider_cdp 是当前唯一真实生产链路，轨迹池/训练数据都依赖它。
            try:
                from slidex._drag import DRAG_RECORDER_JS
                await self.page.evaluate(DRAG_RECORDER_JS)
            except Exception as e:
                logger.debug(f"[{self.pure_user_id}] attach drag recorder inject failed: {e}")
            try:
                self._cdp = await self.context.new_cdp_session(self.page)
            except Exception:
                self._cdp = None
                logger.warning(f"[{self.pure_user_id}] CDP session failed (attached page)")
            self.page.on("response", self._on_response)
            self.page.on(
                "close",
                lambda: logger.warning(f"[{self.pure_user_id}] attached page closed (external browser)!"),
            )
            return

        # 专用标签页：不再复用 pages[0]——那会把用户已打开的页面导航到 punish
        # 页（原内容被顶掉），且 pages[0] 可能是被省内存模式冻结的页。solve
        # 结束后由 _close_cdp_only 关闭自开页。
        self.page = await self.context.new_page()
        self._cdp_owned_page = True

        # 0.14.0：CDP 模式同样注入 V2 脚本。外挂标签页跑在用户真实浏览器里，
        # 环境指纹层面优于容器，但 addInitScript 的暴露面（document 改写痕迹、
        # 事件分发路径上的预处理）与容器一致——统一收口到 V2 注入。
        # SLIDEX_STEALTH_V2=0 回退 legacy 注入。开关单一事实源同上。
        if STEALTH_V2_ENABLED:
            await self.page.add_init_script(STEALTH_INIT_SCRIPT_V2)
        else:
            await self.page.add_init_script(STEALTH_INIT_SCRIPT)
        self.page.on("response", self._on_response)
        self.page.on("close", lambda: logger.warning(f"[{self.pure_user_id}] page closed (external browser)!"))

        try:
            self._cdp = await self.context.new_cdp_session(self.page)
            logger.debug(f"[{self.pure_user_id}] CDP session ready (existing browser)")
        except Exception:
            self._cdp = None
            logger.warning(f"[{self.pure_user_id}] CDP session failed (existing browser)")

        if page_url:
            # CDP 模式也要带账号会话 cookie：punish 的 x5secdata 绑定 bot 侧会话，
            # 借外部真实浏览器（用户 PC Chrome）的是设备指纹，会话身份必须仍是
            # bot 账号——否则票据发到浏览器自己的会话上，bot 合并无效。
            try:
                await self._inject_cookies()
            except Exception as e:
                logger.warning(f"[{self.pure_user_id}] CDP cookie inject failed: {e}")
            # 人类拖动轨迹录制器（0.6.27）：页面级 init script，只作用于本专用
            # 标签页；记录可信拖动事件，成功后入轨迹池供自动拖动回放学习
            try:
                from slidex._drag import DRAG_RECORDER_JS
                await self.page.add_init_script(DRAG_RECORDER_JS)
            except Exception as e:
                logger.debug(f"[{self.pure_user_id}] drag recorder inject failed: {e}")
            await self._goto_page(self.page, page_url)
            await asyncio.sleep(3)

    async def _inject_cookies(self):
        if not self.cookies_str:
            return
        domain = cookie_domain_for_url(self._verify_url)
        cl = parse_cookie_header(self.cookies_str, domain)
        if cl:
            await self.context.add_cookies(cl)

    @staticmethod
    async def _goto_page(page, url: str, step_origin: str = "page"):
        """networkidle 优先；处罚页后台信标可能导致永不 idle，超时降级 domcontentloaded。
        页面是否真的渲染出滑块由后续 page_state 探测判定，导航等待不是成败判据。"""
        try:
            await page.goto(url, wait_until="networkidle", timeout=45000)
        except Exception as nav_exc:
            if not is_nav_timeout(nav_exc):
                raise
            logger.warning(f"goto networkidle timeout, falling back to domcontentloaded: {url[:80]}")
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            except Exception:
                pass
            await asyncio.sleep(8)

    async def _load_page(self, url):
        self._emit_step("page", "page_load", "started", verify_url=url)
        await self._goto_page(self.page, url)
        await asyncio.sleep(3)
        try:
            info = await self.page.evaluate("""(sel) => ({
                title: document.title,
                body_len: document.body ? document.body.innerHTML.length : 0,
                slider_btn_visible: !!document.querySelector(sel),
                all_divs: document.querySelectorAll("div").length,
                all_imgs: document.querySelectorAll("img").length,
                scripts: document.querySelectorAll("script").length,
            })""", self.selectors["slider_btn"])
            try:
                targets = await iter_search_targets(self.page)
                info["search_targets"] = len(targets)
                if not info.get("slider_btn_visible"):
                    handle, used = await query_in_targets(targets, self.selectors["slider_btn"])
                    if handle:
                        info["slider_btn_visible"] = True
                        self._slider_scope = used
            except Exception:
                pass
            logger.info(f"[{self.pure_user_id}] page state: {info}")
            self._emit_step("page", "page_state", "ok", **info)
        except Exception:
            self._emit_step("page", "page_state", "failed")
            pass
        self._emit_step("page", "page_load", "ok", verify_url=url)

    def _challenge_scope(self):
        return self._slider_scope or self.page

    def _slider_wait_selectors(self) -> List[str]:
        ordered = [self.selectors.get("slider_btn"), *(self.selectors.get("slider_alt") or ())]
        unique: List[str] = []
        for sel in ordered:
            if sel and sel not in unique:
                unique.append(sel)
        return unique

    async def _query_in_challenge_scope(self, selector: str):
        scope = self._challenge_scope()
        if scope is not None:
            try:
                handle = await scope.query_selector(selector)
                if handle:
                    return handle
            except Exception:
                pass
        if not self.page:
            return None
        try:
            handle, used = await query_in_targets(await iter_search_targets(self.page), selector)
        except Exception:
            return None
        if handle and used is not None:
            self._slider_scope = used
        return handle

    async def _wait_slider(self, timeout=15.0):
        logger.debug(f"[{self.pure_user_id}] waiting for slider (timeout={timeout}s)")
        if not self.page:
            return False
        selectors = self._slider_wait_selectors()
        if not selectors:
            return False
        try:
            targets = await iter_search_targets(self.page)
        except Exception:
            targets = [self.page]
        budget_ms = max(500.0, float(timeout) * 1000.0)
        per_selector = budget_ms / max(len(selectors), 1)
        for sel in selectors:
            handle, used = await wait_in_targets(targets, sel, timeout=per_selector)
            if handle:
                self._slider_scope = used
                if sel != self.selectors.get("slider_btn"):
                    logger.info(f"[{self.pure_user_id}] found slider via: {sel}")
                return True
        return False

    # ════════════════════════════════════════════════════════════
    #  滑动执行（统一入口）
    # ════════════════════════════════════════════════════════════
    async def _do_slide(self, distance, attempt, plan=None):
        btn = None
        try:
            btn = await self._query_in_challenge_scope(self.selectors["slider_btn"])
        except Exception:
            btn = None
        if not btn:
            logger.warning(f"[{self.pure_user_id}] slider button gone before slide")
            self._result_event.clear()
            self._slide_code = None
            self._slide_ok = None
            self._slide_upstream_code = None
            return

        # 0.14.0 指纹加固：拖拽前行为预热（每 attempt 一次）。从 slider_wait
        # 直接跳 bounding_box 按下的「零页内行为 + 即时精准抓取」是事件序列
        # 指纹层（非轨迹形状层）的强信号。预热器自身失败静默降级，永不阻断
        # 求解；CDP 真机模式（用户可见页面）也执行——可信事件路径无副作用，
        # 只有光标会短暂移动。SLIDEX_WARMUP=0 可整体关闭。
        # 0.14.2：预热必须在取 box **之前**——预热含 60% 概率滚轮（±60px），
        # 可滚动页面上会真实改变布局；先取框后预热会把过期坐标喂给拖拽起点
        # （review P1）。此处只做存在性预检（快速失败），最终坐标预热后重取。
        if self.WARMUP_ENABLED:
            await pre_slide_warmup(self.page, log_prefix=f"[{self.pure_user_id}] ")
        await hover_slider(self.page, btn)

        box = await btn.bounding_box()
        if not box:
            logger.warning(f"[{self.pure_user_id}] slider button box gone after warmup")
            self._result_event.clear()
            self._slide_code = None
            self._slide_ok = None
            self._slide_upstream_code = None
            return

        sx = box["x"] + box["width"] / 2 + random.uniform(-2.5, 2.5)
        sy = box["y"] + box["height"] / 2 + random.uniform(-2.5, 2.5)

        self._result_event.clear()
        self._slide_code = None
        self._slide_ok = None
        self._slide_upstream_code = None

        if plan is None:
            plan = getattr(self, "_active_plan", None)
        if plan is None:
            # 兼容无 plan 的旧调用（test_do_slide_generated_pipelines）：一次性 minimum_jerk
            plan = generate_archetype("minimum_jerk", float(distance or 0.0))
        self._active_plan = plan

        points = list(plan.points)
        extra = bool(plan.extra_overshoot)
        logger.info(
            f"[{self.pure_user_id}] sliding ({plan.archetype}): dist={distance:.0f}px "
            f"steps={len(points)} extra_overshoot={extra} from=({sx:.0f},{sy:.0f})"
        )

        cdp = getattr(self, "_cdp", None)
        if cdp is not None:
            try:
                from slidex._drag import apply_end_hold_scale, build_drag_events, dispatch_drag_timeline
                pts_abs = [
                    (sx + float(dx), sy + float(dy), float(delay or 0.0))
                    for (dx, dy, delay) in points
                ]
                timeline = build_drag_events(sx, sy, pts_abs, extra_overshoot=extra)
                apply_end_hold_scale(timeline, getattr(plan, "end_hold_scale", 1.0))
                await dispatch_drag_timeline(cdp, timeline)
                return
            except DragDispatchError:
                raise
            except Exception as e:
                logger.warning(f"[{self.pure_user_id}] CDP failed: {e}, falling back")
                self._cdp = None
        await self._slide_playwright(distance, attempt, btn, sx, sy, plan=plan)

    async def _slide_playwright(self, distance, attempt, btn, sx, sy, plan=None):
        try:
            if plan is None:
                plan = getattr(self, "_active_plan", None)
            if plan is None:
                plan = generate_archetype("minimum_jerk", float(distance or 0.0))
            sx2 = sx + random.uniform(-2, 2)
            sy2 = sy + random.uniform(-2, 2)
            pts = [(sx2 + float(x), sy2 + float(y), float(d)) for (x, y, d) in plan.points]
            extra = bool(plan.extra_overshoot)
            # 本方法仅在无 CDP 会话时被调用（CDP 模式的生成/回放路径在 _do_slide
            # 内直接走 _drag 流水线），保持顺序 mouse 路径（容器本地 RTT ~1ms）
            await self.page.mouse.move(sx2 + random.uniform(-8, -3), sy2 + random.uniform(2, 6))
            await asyncio.sleep(random.uniform(0.03, 0.08))
            await self.page.mouse.move(sx2, sy2)
            await asyncio.sleep(random.uniform(0.02, 0.06))
            await self.page.mouse.down()
            hold = pts[0][2] / 1000.0 if pts else 0.8
            await asyncio.sleep(hold)
            slide_pts = pts[1:] if pts else []
            for x, y, d in slide_pts:
                await self.page.mouse.move(x, y)
                await asyncio.sleep(d / 1000.0)
            if extra and slide_pts:
                end_x = slide_pts[-1][0]
                end_y = slide_pts[-1][1]
                await self.page.mouse.move(end_x - random.uniform(1.5, 2.5), end_y)
                await asyncio.sleep(random.uniform(0.02, 0.05))
                await self.page.mouse.move(end_x + random.uniform(1.0, 2.0), end_y)
                await asyncio.sleep(random.uniform(0.02, 0.05))
            end_hold_lo, end_hold_hi = slide_end_hold_range()
            scale = float(getattr(plan, "end_hold_scale", 1.0) or 1.0)
            await asyncio.sleep(random.uniform(end_hold_lo, end_hold_hi) * scale)
            await self.page.mouse.up()
        except Exception as e:
            logger.warning(f"[{self.pure_user_id}] Playwright slide error: {e}")

    # ════════════════════════════════════════════════════════════
    #  结果监听与Cookie获取
    # ════════════════════════════════════════════════════════════
    async def _on_response(self, response):
        url = response.url
        # 旁路抓票据头（0.6.10）：优先于 /slide JSON——checkCookie 不跑时这是唯一来源。
        # 0.6.11：response.headers 是同步子集，bx-* 可能只在 all_headers() 里。
        try:
            if self._bx_voucher is None and ("_____tmd_____" in url or "/slide" in url):
                hdr = response.headers.get("bx-x5sec") or response.headers.get("bx-x5sec-root")
                if not hdr:
                    try:
                        allh = await response.all_headers()
                        hdr = allh.get("bx-x5sec") or allh.get("bx-x5sec-root")
                    except Exception:
                        allh = {}
                if hdr and "x5sec=" in hdr:
                    self._bx_voucher = hdr
                    logger.info(f"[{self.pure_user_id}] bx voucher header captured from {url[:120]}")
                    self._emit_telemetry_event(
                        "bx_voucher_captured",
                        response_url=url[:200],
                        from_root="bx-x5sec-root" in (allh if not hdr else {}) or False,
                    )
        except Exception:
            pass
        # 报文回执旁听（0.6.11）：checkCookie 会向 /report 发 setCookieSuccess/
        # setCookieFail——通过后如果页面 JS 正常工作，这里能听到成败
        try:
            if "_____tmd_____/report" in url and "setCookie" in (url or ""):
                logger.info(f"[{self.pure_user_id}] checkCookie report: {url[:200]}")
                self._emit_telemetry_event("checkcookie_report", response_url=url[:200])
        except Exception:
            pass
        patterns = self.selectors["result_url_pattern"]
        if any(pat in url for pat in patterns):
            try:
                body = await response.body()
                text = body.decode("utf-8", errors="ignore")
                # 前 200 字节落日志：code=-1 时可直接判断捕获的是最终校验包
                # （阿里 100/900 语义）还是中间探测包——决定轨迹层 vs 结果层的排查方向
                logger.info(f"[{self.pure_user_id}] tmd slide body[:200]: {text[:200]!r}")
                data = json.loads(text)
                success_code = self.selectors.get("success_code", 0)
                ok = interpret_slide_json(data, success_code=success_code)
                if ok is None:
                    return
                code = data.get("code") if isinstance(data, dict) else None
                logger.info(f"[{self.pure_user_id}] SLIDE RESPONSE: ok={ok} code={code}")
                self._emit_telemetry_event(
                    "slide_result",
                    slide_ok=ok,
                    slide_code=code,
                    response_url=url[:200],
                )
                self._slide_ok = ok
                self._slide_code = -1 if code is None else code
                self._result_event.set()
            except Exception:
                pass

    def _on_console(self, msg):
        """阿里新前端（CAPTCHA V3）成功标志走 console/前端回调而非 _____tmd_____/slide
        响应（mucsbr/aliyun-captcha-fake 同款捕获面），这里做兜底成功信号。

        R7（2026-11-16 z.ai 实证）：`❌ 验证码验证失败: {success:true,
        verifyResult:false, verifyCode:F001}` 同样走 console——只认成功标记
        会漏掉拒绝回执。拒绝（验证失败 + verifyResult:false）与成功一样
        置事件并记录 upstream_code，杜绝「拖完即成功」假信号。"""
        try:
            text = msg.text or ""
        except Exception:
            return
        if ("验证通过" in text) or ("captchaVerifyParam" in text):
            logger.info(f"[{self.pure_user_id}] console success marker: {text[:200]!r}")
            self._emit_telemetry_event(
                "slide_console_success",
                marker=text[:200],
            )
            self._slide_ok = True
            self._result_event.set()
            return
        # R7：上游拒绝回执（信封 success:true + verifyResult:false / 验证失败）
        if ("验证码验证失败" in text or "验证失败" in text) or (
            "verifyResult" in text and "false" in text.lower()
        ):
            code = None
            match = re.search(r'verifyCode["\s:]+([A-Z0-9]+)', text)
            if match:
                code = match.group(1)
            self._slide_upstream_code = code
            self._slide_ok = False
            # -2 = UPSTREAM_REJECT_CODE：显式拒绝与 -1（packet miss，同录制
            # 重放）区分——GestureSession 收到 -2 必须换家族/换录制。
            self._slide_code = UPSTREAM_REJECT_CODE
            logger.warning(
                f"[{self.pure_user_id}] console FAIL receipt: code={code} text={text[:200]!r}"
            )
            self._emit_telemetry_event(
                "slide_console_fail",
                marker=text[:200],
                upstream_code=code,
            )
            self._result_event.set()

    async def _wait_result(self, timeout=5.0):
        try:
            await asyncio.wait_for(self._result_event.wait(), timeout=timeout)
            return self._slide_code if self._slide_code is not None else -1
        except asyncio.TimeoutError:
            return -1
        except Exception:
            return -1
    async def _wait_slide_outcome(self, timeout=5.0, success_code=0):
        """等滑块校验包：success 标志优先于 code。超时视为失败。

        返回 (ok, code)；R7：console 拒绝回执的 verifyCode 记到
        ``self._slide_upstream_code``（F001/F015），供调用方归因。"""
        self._slide_upstream_code = None
        try:
            await asyncio.wait_for(self._result_event.wait(), timeout=timeout)
        except (asyncio.TimeoutError, Exception):
            # 结果捕获面 miss（patchright 下 page.on("console") 死、response 只见
            # 主进程 HTTP）：读回页面内 tap 的 fetch/XHR/beacon/WS/console 记录
            await self._dump_net_tap(self.page)
            return False, -1
        if self._slide_ok is not None:
            code = self._slide_code if self._slide_code is not None else -1
            return bool(self._slide_ok), code
        code = self._slide_code if self._slide_code is not None else -1
        return code == success_code, code

    async def _save_debug_screenshot(self, tag):
        try:
            import datetime as dt_mod
            debug_dir = Path(self._config.get_debug_screenshot_dir())
            debug_dir.mkdir(parents=True, exist_ok=True)
            ts = dt_mod.datetime.now().strftime("%Y%m%d_%H%M%S")
            path = debug_dir / "{}_{}_{}.png".format(self.pure_user_id, tag, ts)
            # 死驱动连接上 page.screenshot 可能永不返回（生产挂死点之一），加预算
            shot = await await_with_budget(
                self.page.screenshot(path=str(path), full_page=False),
                self.SCREENSHOT_BUDGET_S,
            )
            if shot is None:
                logger.warning("[{}] screenshot timed out (budget {}s)".format(
                    self.pure_user_id, self.SCREENSHOT_BUDGET_S))
                return
            logger.info("[{}] screenshot saved: {}".format(self.pure_user_id, path))
        except Exception as e:
            logger.warning("[{}] screenshot failed: {}".format(self.pure_user_id, e))

    async def _get_cookies(self):
        self._emit_step("cookies", "cookie_snapshot", "started", context_available=bool(self.context), cdp_available=bool(getattr(self, "_cdp", None)))
        try:
            jar = []
            if self.context:
                jar.extend(await self.context.cookies() or [])
            cdp = getattr(self, "_cdp", None)
            if cdp:
                try:
                    response = await cdp.send("Network.getAllCookies")
                    jar.extend(response.get("cookies", []) if isinstance(response, dict) else [])
                except Exception as e:
                    logger.debug(f"[{self.pure_user_id}] CDP cookie snapshot failed: {e}")
                    self._emit_step("cookies", "cdp_cookie_snapshot", "failed", reason=str(e))
            page_url = self._verify_url or (getattr(self.page, "url", "") if self.page else "")
            cookies = select_cookies_for_url(jar, page_url)
            self._emit_step("cookies", "cookie_snapshot", "ok", cookie_names=sorted(cookies.keys()))
            return cookies
        except Exception as e:
            self._emit_step("cookies", "cookie_snapshot", "failed", reason=str(e))
            return {}

    def _requires_validation_cookie(self, verify_url: str) -> bool:
        try:
            parsed = urlparse(verify_url or "")
            text = f"{parsed.netloc}{parsed.path}".lower()
            query = parse_qs(parsed.query or "", keep_blank_values=True)
        except Exception:
            lowered = (verify_url or "").lower()
            return "punish" in lowered and any(
                token in lowered for token in ("x5secdata", "x5step", "action=captcha", "purecaptcha")
            )

        if "goofish.com" not in text and "taobao" not in text:
            return False
        if "punish" not in text:
            return False
        return any(key.lower() in {"x5secdata", "x5step", "action", "purecaptcha"} for key in query)

    @staticmethod
    def _has_validation_cookie(cookies: Optional[Dict[str, str]]) -> bool:
        return bool((cookies or {}).get("x5sec"))

    # ════════════════════════════════════════════════════════════
    #  清理
    # ════════════════════════════════════════════════════════════
    async def close(self):
        """公共清理入口 — 根据模式选择正确的清理路径"""
        # 调用 provider 清理钩子
        if self._provider:
            try:
                await self._provider.on_cleanup()
            except Exception as e:
                logger.debug(f"[{self.pure_user_id}] provider cleanup error: {e}")

        if self._is_cdp_mode:
            await self._close_cdp_only()
        else:
            await self._close()

    async def _hard_kill_browser(self):
        """OS 级兜底回收：断开驱动 + 按 profile 杀掉全部 chromium 进程。

        供 solve 看门狗超时路径使用：被取消/遗弃的求解任务其 finally 清理可能
        没跑完，协议层 close 不可信时只有进程级回收能保证 chromium 不驻留
        （1GB 内存机器上一个僵尸 chromium 就能拖死整机）。
        """
        try:
            if self._playwright:
                await await_with_budget(self._playwright.stop(), 10.0)
        except Exception:
            pass
        self._playwright = None
        self.context = None
        pids = set(find_chromium_pids_by_user_data_dir(str(self.profile_dir)))
        if self._browser_pid:
            pids.add(self._browser_pid)
        for pid in pids:
            try:
                kill_chromium_process_tree(pid)
            except Exception:
                pass
        self._browser_pid = None

    async def _close(self):
        pid = self._browser_pid or find_chromium_pid_by_user_data_dir(str(self.profile_dir))
        try:
            if self.context:
                await await_with_budget(self.context.close(), self.CLOSE_TIMEOUT_S)
        except Exception:
            pass
        self.context = None
        try:
            if self._playwright:
                await await_with_budget(self._playwright.stop(), self.CLOSE_TIMEOUT_S)
        except Exception:
            pass
        self._playwright = None
        if pid:
            try:
                kill_chromium_process_tree(pid)
            except Exception:
                pass
        try:
            await ensure_profile_chromium_closed(str(self.profile_dir))
        except Exception:
            pass
        self._browser_pid = None
        self._cleanup_profiles()

    async def _close_cdp_only(self):
        """CDP 模式清理 — 不关闭外部浏览器，只断开连接与关闭自开标签页"""
        if getattr(self, "_cdp_owned_page", False):
            self._cdp_owned_page = False
            owned = getattr(self, "page", None)
            if owned is not None:
                is_closed = getattr(owned, "is_closed", None)
                already_closed = False
                if callable(is_closed):
                    try:
                        already_closed = bool(is_closed())
                    except Exception:
                        already_closed = False
                if not already_closed:
                    try:
                        await await_with_budget(owned.close(), self.CLOSE_TIMEOUT_S)
                    except Exception:
                        pass
        if self._cdp:
            try:
                await await_with_budget(self._cdp.detach(), self.CLOSE_TIMEOUT_S)
            except Exception:
                pass
            self._cdp = None
        if self._playwright:
            try:
                await await_with_budget(self._playwright.stop(), self.CLOSE_TIMEOUT_S)
            except Exception:
                pass
            self._playwright = None

    def _cleanup_profiles(self):
        try:
            parent = self.profile_dir.parent
            if not parent.exists():
                return
            cutoff = time.time() - 86400
            for d in parent.iterdir():
                if d.is_dir() and d.name.startswith("slider_"):
                    try:
                        if os.path.getmtime(str(d)) < cutoff:
                            shutil.rmtree(str(d), ignore_errors=True)
                    except Exception:
                        pass
        except Exception:
            pass


__all__ = ["SliderSolver", "DEFAULT_SELECTORS"]
