"""内置打码类型 handler。

``px_press`` 是本次主线（需求单 §3.1/§3.3）；``geetest_v3`` 只为兼容
打码站既有调用方保留——它转调 slidex 自己的 ``SliderSolver``（GeeTest
provider），返回 cookies。``slider_cdp`` 附着调用方持有的外部浏览器解滑块。
``turnstile`` / ``cf_clearance`` 是 token 型通道（0.16.19）：转调白鸽打码
平台（``slidex.external.pigeonw``），纯 HTTP 透传、不开浏览器——白鸽 key 只
存在于打码站服务端，调用方无需持有。
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote, unquote, urlsplit

from loguru import logger

from slidex._env import env_bool, env_float
from slidex.external.createtask import (
    CreateTaskError,
    CreateTaskSolveError,
    CreateTaskTimeoutError,
    build_backup_client_from_env,
)
from slidex.external.pigeonw import (
    DEFAULT_BASE_URL,
    PigeonwClient,
    PigeonwError,
    PigeonwSolveError,
    PigeonwTimeoutError,
)
from slidex.px.models import PxPressResult, PxRequestError
from slidex.px.solver import PxPressSolver

from . import codes
from .registry import HandlerFailure

# 需求单 §3.2：press/silent 的 type 别名（大小写不敏感，见 normalize_type）
_PX_TYPE_ALIASES = ("px_press", "press", "pxcaptcha2", "px_captcha2", "px", "silent", "px_silent")
_GEETEST_TYPE_ALIASES = ("geetest_v3", "geetest", "geetestv3", "gt3")
_SLIDER_CDP_TYPE_ALIASES = ("slider_cdp",)
_PIGEONW_TURNSTILE_TYPE_ALIASES = ("turnstile", "turnstile_token")
_PIGEONW_CF_CLEARANCE_TYPE_ALIASES = ("cf_clearance", "cfclearance", "cloudflare_clearance")


class PxPressHandler:
    """把 payload 翻成 ``PxPressRequest`` 并交给 ``PxPressSolver``。"""

    type_names: Sequence[str] = _PX_TYPE_ALIASES

    def __init__(self, solver: Optional[Any] = None) -> None:
        self._solver = solver

    @property
    def solver(self) -> Any:
        if self._solver is None:
            self._solver = PxPressSolver()
        return self._solver

    async def solve(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        request = self.validate(payload)
        result = await self.solver.solve(request)
        return self._to_data(result)

    def validate(self, payload: Mapping[str, Any]) -> Any:
        """创建任务时就校验参数，别让错误拖到轮询才暴露。"""
        from slidex.px.models import PxPressRequest

        from .registry import normalize_type

        body = dict(payload)
        if "mode" not in body:
            type_name = normalize_type(body.get("type") or body.get("captchaType"))
            if type_name in {"silent", "px_silent"}:
                body["mode"] = "silent"
            # 其余（含 captchaType=PxCaptcha2）交给 from_payload 按 URL 推断：
            # 有 challengeUrl → press，否则有 websiteURL → silent。不能按类型名
            # 硬判 press —— 调用方 silent 回退就是 PxCaptcha2 + 仅 websiteURL。
        try:
            return PxPressRequest.from_payload(body)
        except PxRequestError as exc:
            raise HandlerFailure.bad_request(str(exc)) from None

    @staticmethod
    def _to_data(result: PxPressResult) -> Dict[str, Any]:
        if result.success:
            data = dict(result.tokens)
            # 诊断随成功响应一起给（需求单 v2 §4.2：无论成败都要可见）；
            # 老客户端多拿一个键，无副作用
            if result.diagnostics:
                data["diagnostics"] = dict(result.diagnostics)
            return data
        kind = result.error_kind or "px_solve_failed"
        raise HandlerFailure(
            kind=kind,
            message=result.error or "px solve failed",
            retryable=result.retryable_error,
            status_code=429 if kind == "solver_busy" else 200,
            code=codes.for_kind(kind),
            data={"diagnostics": dict(result.diagnostics)} if result.diagnostics else {},
        )


def _proxy_url(proxy: Any) -> Optional[str]:
    """服务端收到的 proxy 是对象；统一成 URL 串交给 geetest 工厂再解析。"""
    if not proxy:
        return None
    if not isinstance(proxy, Mapping):
        text = str(proxy).strip()
        return text or None
    host = str(proxy.get("host") or "").strip()
    port = proxy.get("port")
    if not host:
        return None
    try:
        port_text = str(int(port))
    except (TypeError, ValueError):
        return None
    scheme = str(proxy.get("type") or proxy.get("scheme") or "http").strip().lower() or "http"
    login = str(proxy.get("login") or proxy.get("username") or "").strip()
    password = str(proxy.get("password") or proxy.get("pass") or "").strip()
    auth = ""
    if login:
        auth = f"{quote(login, safe='')}:{quote(password, safe='')}@"
    return f"{scheme}://{auth}{host}:{port_text}"


def _proxy_settings(proxy_url: Optional[str]) -> Optional[Dict[str, Any]]:
    """把代理 URL 解析成 ``SliderSolver`` 实际读取的 proxy 字典。

    ``SliderSolver.__init__`` 对传入值直接 ``dict(proxy or {})``，并在
    ``_init_browser`` 读取 ``proxy_host`` / ``proxy_port`` / ``proxy_type``。
    传 URL 字符串会在 ``dict("http://...")`` 上抛 ValueError；认证字段沿用
    stealth 侧的 ``proxy_user`` / ``proxy_pass`` 命名。
    """
    if not proxy_url:
        return None
    text = str(proxy_url).strip()
    if not text:
        return None
    try:
        parsed = urlsplit(text)
    except ValueError:
        return None
    host = parsed.hostname
    try:
        port = parsed.port
    except ValueError:
        return None
    if not host or port is None:
        return None
    scheme = (parsed.scheme or "http").strip().lower() or "http"
    settings: Dict[str, Any] = {
        "proxy_type": scheme,
        "proxy_host": host,
        "proxy_port": int(port),
    }
    if parsed.username:
        settings["proxy_user"] = unquote(parsed.username)
        settings["proxy_pass"] = unquote(parsed.password or "")
    return settings


def _default_geetest_solver_factory(proxy_url: Optional[str]) -> Any:
    from slidex.solver import SliderSolver

    return SliderSolver(
        provider="geetest", proxy=_proxy_settings(proxy_url), headless=True
    )


async def _close_quietly(solver: Any) -> None:
    """尽力回收 solver 的浏览器；关闭失败不该改变任务结果。"""
    close = getattr(solver, "close", None) if solver is not None else None
    if not callable(close):
        return
    try:
        await close()
    except Exception as exc:  # pragma: no cover - 关闭竞态
        logger.debug(f"service: solver close skipped: {exc}")


# CDP 端点白名单未配置时该 handler 直接拒绝（fail-closed），见 solve()。


def _parse_endpoint(value: Any) -> Optional[Tuple[str, str, int, str]]:
    """解析显式 host:port；不推断默认端口，不接受凭据或 query/fragment。"""
    text = str(value or "").strip()
    if not text or any(ch.isspace() for ch in text) or "\\" in text:
        return None
    try:
        parsed = urlsplit(text if "://" in text else "//" + text)
        host, port = parsed.hostname, parsed.port
        if (not host or port is None or not 1 <= port <= 65535
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or "?" in text or "#" in text):
            return None
        scheme = parsed.scheme.lower()
        if scheme and scheme not in {"http", "https", "ws", "wss"}:
            return None
        return scheme, host.lower(), port, parsed.path
    except ValueError:
        return None


def _cdp_endpoint_allowed(endpoint: Any, allowlist_raw: str) -> bool:
    target = _parse_endpoint(endpoint)
    if target is None or not target[0]:
        return False
    scheme, host, port, path = target
    for entry in str(allowlist_raw or "").split(","):
        rule = _parse_endpoint(entry)
        if rule is None:
            continue
        rule_scheme, rule_host, rule_port, prefix = rule
        if (host, port) != (rule_host, rule_port):
            continue
        if rule_scheme and scheme != rule_scheme:
            continue
        if prefix not in {"", "/"}:
            # 路径大小写敏感；只匹配完整路径段，/browser 不放行 /browser-evil。
            if path != prefix and not path.startswith(prefix.rstrip("/") + "/"):
                continue
        elif path not in {"", "/"}:
            # 完整 ws DevTools 路径应显式登记为带 scheme 的前缀规则。
            continue
        return True
    return False


def _host_from_url(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    if not text:
        return None
    raw = text if "://" in text else "//" + text
    try:
        host = urlsplit(raw).hostname
    except ValueError:
        return None
    return host.lower() if host else None


def _filter_cookies_by_host(cookies: Any, hosts: Sequence[str]) -> Any:
    """成功响应按 pageUrl/attachUrlMatch 主机裁剪 Cookie（fail-closed）。

    solver 常规返回 ``{name: value}`` 扁平字典——条目没有 domain 字段，无法证明
    域的属主关系，因此开启域裁剪时一律丢弃（宁可少给，不可把别的域的 Cookie
    当成目标站发给调用方）；只有结构里显式带 ``domain`` 且命中目标域才保留。
    """
    if not isinstance(cookies, (Mapping, list, tuple)):
        return cookies
    if not hosts:
        return cookies.__class__()

    def _keep(domain: Any) -> bool:
        domain = str(domain or "").strip().lower().lstrip(".")
        if not domain:
            return False
        return any(host == domain or host.endswith("." + domain) for host in hosts)

    if isinstance(cookies, Mapping):
        return {
            name: value for name, value in cookies.items()
            if _keep(value.get("domain") if isinstance(value, Mapping) else None)
        }
    return type(cookies)(item for item in cookies if _keep(
        item.get("domain") if isinstance(item, Mapping) else None
    ))


class GeeTestV3Handler:
    """兼容既有 ``geetest_v3`` 调用方：在 websiteURL 上跑 slidex 滑块链。"""

    type_names: Sequence[str] = _GEETEST_TYPE_ALIASES

    def __init__(
        self,
        solver_factory: Optional[Callable[[Optional[str]], Any]] = None,
    ) -> None:
        self._factory = solver_factory or _default_geetest_solver_factory

    async def solve(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        website = str(
            payload.get("websiteURL") or payload.get("website_url") or payload.get("url") or ""
        ).strip()
        if not website:
            raise HandlerFailure.bad_request("websiteURL is required for geetest_v3")

        proxy_url = _proxy_url(payload.get("proxy"))
        solver: Any = None
        try:
            solver = self._factory(proxy_url)
            success, cookies = await solver.solve(website)
        except Exception as exc:
            logger.warning(f"service: geetest_v3 solve error: {exc}")
            raise HandlerFailure(
                kind="geetest_solver_error",
                message=str(exc),
                retryable=True,
                code=codes.SOLVE_FAILED,
            ) from None
        finally:
            # SliderSolver.close() 负责回收自己的 Chromium + playwright driver。
            # 不调用的话每个 geetest_v3 任务泄漏一个浏览器（1.9G 小机器上很快 OOM）。
            await _close_quietly(solver)

        if not success:
            raise HandlerFailure(
                kind="geetest_failed",
                message="geetest_v3 slider not solved",
                retryable=True,
                code=codes.SOLVE_FAILED,
            )
        return {"result": "success", "cookies": cookies or {}}


class SliderCdpHandler:
    """CDP 附着求解：连接调用方持有的外部浏览器（remote-debugging），

    优先附着到 URL 含 ``attachUrlMatch`` 的既有标签页（滑块与调用方表单状态
    绑定在同一页，不能新开标签导航）；否则在 ``pageUrl`` 上新开标签导航求解。
    浏览器不属于服务端——solve 结束只断开连接/关自开页，绝不杀浏览器。
    """

    type_names: Sequence[str] = _SLIDER_CDP_TYPE_ALIASES

    def __init__(self, solver_factory: Optional[Callable[[str], Any]] = None) -> None:
        self._factory = solver_factory

    def _make_solver(self, cookie_id: str, cookies_str: str) -> Any:
        if self._factory is not None:
            return self._factory()
        from slidex.solver import SliderSolver

        # 0.16.10：把 service 层硬预算交给 solver，CDP 人工等待以它为上界。
        # 与 app._HARD_SOLVE_BUDGET_S 同键同默认值——两者相等才不会有
        # 「solver 以为还有时间、service 已经 wait_for 超时」的错配。
        return SliderSolver(
            cookie_id=cookie_id or "slider-cdp", provider="auto", cookies_str=cookies_str,
            service_budget_s=env_float("SLIDEX_SOLVE_BUDGET", 170.0, minimum=1.0),
        )

    async def solve(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        cdp_endpoint = str(
            payload.get("cdpEndpoint") or payload.get("cdp_endpoint") or ""
        ).strip()
        if not cdp_endpoint:
            raise HandlerFailure.bad_request("cdpEndpoint is required for slider_cdp")
        attach_match = str(
            payload.get("attachUrlMatch") or payload.get("attach_url_match") or ""
        ).strip()
        page_url = str(
            payload.get("pageUrl") or payload.get("page_url") or payload.get("websiteURL") or ""
        ).strip()
        cookies_str = str(payload.get("cookiesStr") or payload.get("cookies_str") or "")
        caller_id = str(payload.get("callerId") or payload.get("caller_id") or "").strip()
        # CDP 端点授权：始终 default deny。只有显式配置 SLIDEX_CDP_ALLOWED_ENDPOINTS
        # 且命中 scheme/host/port 精确规则的 endpoint 才能被服务端连接；
        # 未配置白名单时直接拒绝，避免任意 API key 持有者把服务端当代理
        # 连内网 host:port（SSRF 敞口）。
        allowlist_raw = os.environ.get("SLIDEX_CDP_ALLOWED_ENDPOINTS", "").strip()
        if not allowlist_raw or not _cdp_endpoint_allowed(cdp_endpoint, allowlist_raw):
            raise HandlerFailure.bad_request(
                "cdpEndpoint not allowed: configure SLIDEX_CDP_ALLOWED_ENDPOINTS "
                "as a comma-separated host:port (or scheme://host:port[/path]) allowlist"
            )
        if not attach_match and not page_url:
            raise HandlerFailure.bad_request(
                "slider_cdp needs attachUrlMatch (attach to existing tab) or pageUrl (navigate a new tab)"
            )
        if attach_match and cookies_str.strip():
            # 附着模式不注 cookie（保留调用方会话）；收下却静默忽略会误导调用方。
            raise HandlerFailure.bad_request(
                "cookiesStr is ignored with attachUrlMatch (attach keeps the caller's session); "
                "drop cookiesStr or use pageUrl navigation mode"
            )

        solver: Any = None
        outcome: Optional[str] = None
        try:
            solver = self._make_solver(caller_id or "zai-cdp", cookies_str)
            success, cookies = await solver.solve_on_existing_page(
                cdp_endpoint, page_url, attach_url_match=attach_match
            )
            # 0.16.15：成功出口的归因（provider_pass / legacy_pass /
            # voucher_harvest / manual_pass_wait / jar_landed）。在 finally
            # 关 solver **之前**取，别等对象被清理后再去问它。
            outcome = getattr(solver, "_success_outcome", None)
        except Exception as exc:
            logger.warning(f"service: slider_cdp solve error: {exc}")
            raise HandlerFailure(
                kind="slider_cdp_error",
                message=str(exc),
                retryable=True,
                code=codes.SOLVE_FAILED,
            ) from None
        finally:
            # SliderSolver.close() 在 CDP 模式走 _close_cdp_only：只断开连接、
            # 关自开标签；附着模式连标签都不关。不调用则泄漏 playwright driver。
            await _close_quietly(solver)

        if not success:
            raise HandlerFailure(
                kind="slider_cdp_failed",
                message="slider_cdp not solved",
                retryable=True,
                code=codes.SOLVE_FAILED,
            )
        # 可选收紧：只回传与 pageUrl/attachUrlMatch 主机相关的 Cookie（默认关闭，
        # 保持既有调用方拿到全量 cookie jar 的语义）。
        if env_bool("SLIDEX_CDP_COOKIE_HOST_SCOPE", False):
            hosts = tuple(
                host for host in (
                    _host_from_url(page_url), _host_from_url(attach_match)
                )
                if host
            )
            cookies = _filter_cookies_by_host(cookies, hosts)
        # 只增不改：原有 result/cookies 两个字段的语义一字未动，新增 outcome
        # 让调用方能区分「凭什么判过」（哪个成功出口），排障时不必再翻服务端日志。
        return {"result": "success", "cookies": cookies or {},
                "outcome": outcome or "unknown"}


# ── 白鸽 token 型通道（turnstile / cf_clearance）─────────────────────────────
#
# 白鸽（cloudflare.pigeonw.com）是纯 HTTP 的 token 服务：提交 url+sitekey 建
# 任务、轮询拿 token，全程没有活页面可附着，故不进 SliderSolver/provider
# 体系。同出口铁律由调用方负责：token / cf_clearance 绑定解题出口 IP 与
# User-Agent，payload 的 proxy 必须是调用方浏览器同出口的上游代理；打码站
# 只做转调，并把实际解题 proxy 透出供调用方自检。

# 白鸽轮询预算：平台单任务 timeout 上限 180s、服务硬预算 170s。client.solve
# 跑在 to_thread 的工作线程里，wait_for 超时只是放弃等待、取消不了线程——
# 预算必须先于硬预算到期（再留出单次请求的读超时），否则每次超时都会遗留
# 一个仍在轮询的工作线程。
_PIGEONW_DEFAULT_TIMEOUT_S = 150.0
_PIGEONW_BUDGET_MARGIN_S = 20.0

# 平台任务级 timeout 的合法带（官方接口文档：10–180 秒）。越界提交会被平台
# 按业务错误（ERROR_WRONG_PAGEURL 类）拒掉，站端若照原样透传，会被归为
# pigeonw_unsolvable（retryable）——调用方同参重试永远同样失败。先钳进合法
# 带再透传：钳低只比调用方预算多留几秒（站内 wait_for 仍按调用方预算先放弃，
# 不改变调用方等待语义），钳高在当前预算推导下不可达，纯防御。
_PIGEONW_TASK_TIMEOUT_MIN_S = 10
_PIGEONW_TASK_TIMEOUT_MAX_S = 180


def _pigeonw_budget_s() -> float:
    """白鸽轮询预算：``min(SLIDEX_PIGEONW_TIMEOUT, 服务硬预算 - 余量)``。"""
    configured = env_float("SLIDEX_PIGEONW_TIMEOUT", _PIGEONW_DEFAULT_TIMEOUT_S, minimum=1.0)
    # 与 app._HARD_SOLVE_BUDGET_S 同键同默认值（不 import，避免循环依赖）。
    hard = env_float("SLIDEX_SOLVE_BUDGET", 170.0, minimum=1.0)
    return max(1.0, min(configured, hard - _PIGEONW_BUDGET_MARGIN_S))


def _pigeonw_task_timeout_s(budget: float) -> int:
    """平台任务级 timeout：钳进 10–180 秒合法带，避免越界被平台业务拒绝。"""
    return min(_PIGEONW_TASK_TIMEOUT_MAX_S, max(_PIGEONW_TASK_TIMEOUT_MIN_S, int(budget)))


def _is_http_url(value: str) -> bool:
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.hostname)


def _pigeonw_failure(exc: Exception) -> HandlerFailure:
    """白鸽异常 → 统一失败信封（kind / retryable 语义见运维手册白鸽通道错误表）。

    ``message`` 以平台的 ``errorCode`` 开头：v2 的 fail 信封只透出
    ``"<kind>: <message>"`` 字符串，调用方据此分流（如 ``ERROR_PROXY_REQUIRED``
    = 目标有整页 Cloudflare 验证，需带稳定 proxy 重提）。
    """
    if isinstance(exc, PigeonwTimeoutError):
        return HandlerFailure(
            kind="pigeonw_timeout",
            message=f"no solution within budget: {exc}",
            retryable=True,
            code=codes.for_kind("pigeonw_timeout"),
        )
    if isinstance(exc, PigeonwSolveError):
        error_code = exc.error_code or "ERROR_CAPTCHA_UNSOLVABLE"
        return HandlerFailure(
            kind="pigeonw_unsolvable",
            message=f"{error_code}: {exc}",
            retryable=True,  # 平台对明确失败不计费，换出口重试不亏
            data={"pigeonw_error_code": error_code},
        )
    error_code = str(getattr(exc, "error_code", "") or "")
    if error_code == "HTTP_401":
        return HandlerFailure(
            kind="pigeonw_not_configured",
            message="pigeonw rejected the station key (HTTP 401): check SLIDEX_PIGEONW_KEY",
            retryable=False,
        )
    if error_code in {"HTTP_402", "HTTP_403"}:
        return HandlerFailure(
            kind="pigeonw_http_error",
            message=f"{error_code}: pigeonw quota/billing or key disabled (not retryable)",
            retryable=False,
        )
    return HandlerFailure(
        kind="pigeonw_http_error",
        message=f"{error_code or 'NETWORK'}: pigeonw call failed ({exc})",
        retryable=True,
    )


def _create_task_failure(exc: Exception) -> HandlerFailure:
    """通用 createTask/getTaskResult 备用上游异常 → 统一失败信封。"""
    if isinstance(exc, CreateTaskTimeoutError):
        return HandlerFailure(
            kind="turnstile_backup_timeout",
            message=f"no solution within budget: {exc}",
            retryable=True,
            code=codes.for_kind("turnstile_backup_timeout"),
        )
    if isinstance(exc, CreateTaskSolveError):
        error_code = exc.error_code or "ERROR_CAPTCHA_UNSOLVABLE"
        return HandlerFailure(
            kind="turnstile_backup_unsolvable",
            message=f"{error_code}: {exc}",
            retryable=True,
            data={"backup_error_code": error_code},
        )
    error_code = str(getattr(exc, "error_code", "") or "")
    if error_code == "HTTP_401":
        return HandlerFailure(
            kind="turnstile_backup_not_configured",
            message="backup solver rejected API key (HTTP 401): check SLIDEX_TURNSTILE_BACKUP_KEY",
            retryable=False,
        )
    if error_code in {"HTTP_402", "HTTP_403"}:
        return HandlerFailure(
            kind="turnstile_backup_http_error",
            message=f"{error_code}: backup solver quota/billing or key disabled (not retryable)",
            retryable=False,
        )
    return HandlerFailure(
        kind="turnstile_backup_http_error",
        message=f"{error_code or 'NETWORK'}: backup solver call failed ({exc})",
        retryable=True,
    )


_TURNSTILE_PROVIDER_ALIASES = {
    "pigeonw": "pigeonw",
    "backup": "backup",
    "createtask": "backup",
}


def _resolve_turnstile_providers(*, has_pigeonw: bool, has_backup: bool) -> Tuple[str, ...]:
    """解析 Turnstile 主备调用顺序（可经 ``SLIDEX_TURNSTILE_PROVIDERS`` 覆盖）。"""
    raw = os.environ.get("SLIDEX_TURNSTILE_PROVIDERS", "").strip()
    if raw:
        order: List[str] = []
        for item in raw.split(","):
            token = item.strip().lower()
            if not token:
                continue
            canonical = _TURNSTILE_PROVIDER_ALIASES.get(token)
            if canonical is None:
                logger.warning(f"service: ignoring unknown SLIDEX_TURNSTILE_PROVIDERS entry {token!r}")
                continue
            if canonical not in order:
                order.append(canonical)
        if order:
            return tuple(order)
    if has_backup:
        return ("backup", "pigeonw") if has_pigeonw else ("backup",)
    return ("pigeonw",)


def _turnstile_attempt_budget_s(remaining: float, *, is_last: bool) -> float:
    """多上游时的单次预算切片：最后一家拿全部剩余预算，避免主上游挂死饿死备上游。"""
    rem = max(1.0, float(remaining))
    if is_last or rem <= 10.0:
        return rem
    raw_primary = os.environ.get("SLIDEX_TURNSTILE_PRIMARY_TIMEOUT", "").strip()
    if raw_primary:
        try:
            primary_cap = float(raw_primary)
        except ValueError:
            primary_cap = 0.0
        if primary_cap > 0:
            return max(1.0, min(rem, primary_cap))
    return min(rem, max(10.0, rem * 0.6))


class PigeonwHandler:
    """``turnstile``：支持白鸽与通用 ``createTask`` 备用上游的可配主备通道。"""

    type_names: Sequence[str] = _PIGEONW_TURNSTILE_TYPE_ALIASES
    kind = "turnstile"
    needs_sitekey = True

    def __init__(
        self,
        client_factory: Optional[Callable[[], Any]] = None,
        *,
        backup_client_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._factory = client_factory
        self._backup_factory = backup_client_factory

    def _has_pigeonw(self) -> bool:
        return self._factory is not None or bool(os.environ.get("SLIDEX_PIGEONW_KEY", "").strip())

    def _has_backup(self) -> bool:
        return self._backup_factory is not None or bool(
            os.environ.get("SLIDEX_TURNSTILE_BACKUP_KEY", "").strip()
        )

    def configured_providers(self) -> Tuple[str, ...]:
        if self.kind != "turnstile":
            return ("pigeonw",)
        return _resolve_turnstile_providers(
            has_pigeonw=self._has_pigeonw(),
            has_backup=self._has_backup(),
        )

    def _make_client(self) -> Any:
        if self._factory is not None:
            return self._factory()
        # key 惰性读取：env 缺失不阻塞服务启动，任务到达时确定性失败。
        key = os.environ.get("SLIDEX_PIGEONW_KEY", "").strip()
        if not key:
            raise HandlerFailure(
                kind="pigeonw_not_configured",
                message="SLIDEX_PIGEONW_KEY is not set on this station",
                retryable=False,
            )
        base = os.environ.get("SLIDEX_PIGEONW_BASE", "").strip() or DEFAULT_BASE_URL
        return PigeonwClient(key, base_url=base, timeout_s=_pigeonw_budget_s())

    def _make_backup_client(self) -> Any:
        if self._backup_factory is not None:
            return self._backup_factory()
        client = build_backup_client_from_env(timeout_s=_pigeonw_budget_s())
        if client is None:
            raise HandlerFailure(
                kind="turnstile_backup_not_configured",
                message="SLIDEX_TURNSTILE_BACKUP_KEY is not set on this station",
                retryable=False,
            )
        return client

    def _request_args(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        url = str(
            payload.get("url") or payload.get("websiteURL") or payload.get("website_url") or ""
        ).strip()
        if not _is_http_url(url):
            raise HandlerFailure.bad_request(f"url (http/https) is required for {self.kind}")
        sitekey = str(
            payload.get("sitekey") or payload.get("siteKey") or payload.get("websiteKey") or ""
        ).strip()
        if self.needs_sitekey and not sitekey:
            raise HandlerFailure.bad_request("sitekey is required for turnstile")
        raw_proxy = payload.get("proxy")
        proxy = _proxy_url(raw_proxy)
        if raw_proxy and not proxy:
            # 静默丢弃 proxy 会让任务落到节点默认出口，cf_clearance 必然不可用
            # 且难以归因——创建时即 422。
            raise HandlerFailure.bad_request(
                "proxy must be a URL string or {host, port[, type, login, password]}"
            )
        if self.kind == "cf_clearance" and proxy:
            # 官方接口文档明确：clearance 目前建议 HTTP 代理、不支持 socks5——
            # 放行必然 ERROR_CF_CLEARANCE_FAILED（不扣费但重试同果难归因），
            # 参数错误在创建时就挡掉。
            scheme = (urlsplit(proxy).scheme or "http").lower()
            if scheme.startswith("socks"):
                raise HandlerFailure.bad_request(
                    "cf_clearance proxy must be http/https (pigeonw does not support socks5)"
                )
        timeout = payload.get("timeout")
        try:
            # 调用方预算（秒）：调用方等多久，站里就只等多久——否则调用方已经放弃，
            # 站里还在轮询，白鸽事后解出照样计费。0 / 缺省 = 用站内预算。
            timeout_s = float(timeout) if timeout not in (None, "", 0, "0") else 0.0
        except (TypeError, ValueError):
            raise HandlerFailure.bad_request("timeout must be a number of seconds") from None
        if timeout_s < 0:
            raise HandlerFailure.bad_request("timeout must be a number of seconds")
        return {
            "url": url,
            "sitekey": sitekey,
            "proxy": proxy or "",
            "timeout_s": timeout_s,
            "action": str(payload.get("action") or "").strip(),
            "cdata": str(payload.get("cdata") or "").strip(),
        }

    def validate(self, payload: Mapping[str, Any]) -> None:
        """创建任务时就校验参数，别让错误拖到轮询才暴露。"""
        self._request_args(payload)

    def _build_active_clients(self) -> List[Tuple[str, Any]]:
        order = self.configured_providers()
        active: List[Tuple[str, Any]] = []
        first_missing: Optional[HandlerFailure] = None
        for name in order:
            try:
                client = self._make_client() if name == "pigeonw" else self._make_backup_client()
            except HandlerFailure as exc:
                if first_missing is None:
                    first_missing = exc
                continue
            active.append((name, client))
        if not active:
            if first_missing is not None:
                raise first_missing
            raise HandlerFailure(
                kind="pigeonw_not_configured",
                message="no turnstile upstream configured",
                retryable=False,
            )
        return active

    async def solve(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        args = self._request_args(payload)
        active = self._build_active_clients()
        budget = _pigeonw_budget_s()
        if args["timeout_s"] > 0:
            budget = max(1.0, min(budget, args["timeout_s"]))
        deadline = time.monotonic() + budget
        failures: List[Tuple[str, HandlerFailure]] = []

        for idx, (provider, client) in enumerate(active):
            remaining = budget if idx == 0 else deadline - time.monotonic()
            if idx > 0 and remaining < 1.0:
                break
            attempt_budget = _turnstile_attempt_budget_s(
                remaining, is_last=(idx == len(active) - 1)
            )
            try:
                # 上游 client.solve 均为同步阻塞（stdlib urllib 轮询），放线程池，
                # 不卡事件循环。
                solution = await asyncio.to_thread(
                    client.solve, args["url"], args["sitekey"],
                    kind=self.kind, action=args["action"], cdata=args["cdata"],
                    proxy=args["proxy"], task_timeout=_pigeonw_task_timeout_s(attempt_budget),
                    timeout_s=attempt_budget,
                )
            except HandlerFailure as exc:
                failures.append((provider, exc))
                logger.warning(f"service: {provider} {self.kind} failed: {exc}")
                continue
            except Exception as exc:
                failure = _pigeonw_failure(exc) if provider == "pigeonw" else _create_task_failure(exc)
                failures.append((provider, failure))
                logger.warning(f"service: {provider} {self.kind} failed: {failure}")
                continue

            data = self._to_data(solution, args["proxy"])
            logger.info(
                f"service: {provider} {self.kind} solved host={urlsplit(args['url']).hostname} "
                f"elapsed={data.get('elapsed_time', 0):.1f}s "
                f"units={getattr(solution, 'billing_units', 1)} "
                f"proxy={'yes' if args['proxy'] else 'node-default'}"
            )
            return data

        assert failures
        last_provider, last_failure = failures[-1]
        if len(failures) == 1:
            raise last_failure
        prior = "; ".join(f"{name}={err.kind}" for name, err in failures[:-1])
        raise HandlerFailure(
            kind=last_failure.kind,
            message=f"{last_failure.message} (after {prior}; last={last_provider})",
            retryable=last_failure.retryable,
            status_code=last_failure.status_code,
            code=last_failure.code,
            data=last_failure.data,
        )

    def _to_data(self, solution: Any, proxy: str) -> Dict[str, Any]:
        token = str(getattr(solution, "token", "") or "")
        if not token:
            raise HandlerFailure(
                kind="pigeonw_http_error",
                message="EMPTY_SOLUTION: pigeonw returned no token",
                retryable=True,
            )
        data: Dict[str, Any] = {
            "result": "success",
            "token": token,
            "userAgent": str(getattr(solution, "user_agent", "") or ""),
            "method": str(getattr(solution, "method", "") or self.kind),
            "elapsed_time": float(getattr(solution, "elapsed_time", 0.0) or 0.0),
        }
        clearance = str(getattr(solution, "cf_clearance", "") or "")
        if clearance:
            # 组合计费响应（整页 CF 前置 clearance）随附的 cookie：只增不改，
            # 老调用方忽略未知键。cookie 绑定解题出口 IP + userAgent，调用方
            # 须同出口同 UA 使用。
            data["cf_clearance"] = clearance
        if proxy:
            data["proxy"] = proxy
        return data


class PigeonwCfClearanceHandler(PigeonwHandler):
    """``cf_clearance``：换 Cloudflare 质询页的 clearance Cookie（绑定出口 IP + UA）。

    与 turnstile 必须是两个实例——``HandlerRegistry.canonical_types()`` 每个
    handler 只出一个名字，``/health`` 的 types 才会同时列出两种类型。
    """

    type_names: Sequence[str] = _PIGEONW_CF_CLEARANCE_TYPE_ALIASES
    kind = "cf_clearance"
    needs_sitekey = False

    def _to_data(self, solution: Any, proxy: str) -> Dict[str, Any]:
        value = str(getattr(solution, "cookie_value", "") or "")
        if not value:
            raise HandlerFailure(
                kind="pigeonw_http_error",
                message="EMPTY_SOLUTION: pigeonw returned no cf_clearance cookie",
                retryable=True,
            )
        name = str(getattr(solution, "cookie_name", "") or "cf_clearance")
        return {
            "result": "success",
            "cookies": {name: value},
            "cf_clearance": value,
            "userAgent": str(getattr(solution, "user_agent", "") or ""),
            "proxy": str(getattr(solution, "proxy", "") or "") or proxy,
            "elapsed_time": float(getattr(solution, "elapsed_time", 0.0) or 0.0),
        }
