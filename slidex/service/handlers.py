"""内置打码类型 handler。

``px_press`` 是本次主线（需求单 §3.1/§3.3）；``geetest_v3`` 只为兼容
打码站既有调用方保留——它转调 slidex 自己的 ``SliderSolver``（GeeTest
provider），返回 cookies。两者都不在这里做 HTTP，纯 handler。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Mapping, Optional, Sequence

from loguru import logger

from slidex._env import env_float
from slidex.px.models import PxPressResult, PxRequestError
from slidex.px.solver import PxPressSolver

from . import codes
from .registry import HandlerFailure

# 需求单 §3.2：press/silent 的 type 别名（大小写不敏感，见 normalize_type）
_PX_TYPE_ALIASES = ("px_press", "press", "pxcaptcha2", "px_captcha2", "px", "silent", "px_silent")
_GEETEST_TYPE_ALIASES = ("geetest_v3", "geetest", "geetestv3", "gt3")
_SLIDER_CDP_TYPE_ALIASES = ("slider_cdp",)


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
    """服务端收到的 proxy 是对象；SliderSolver 要 URL 串。"""
    if not proxy:
        return None
    if not isinstance(proxy, Mapping):
        return str(proxy)
    host = str(proxy.get("host") or "").strip()
    port = proxy.get("port")
    if not host:
        return None
    try:
        port_text = str(int(port))
    except (TypeError, ValueError):
        return None
    login = str(proxy.get("login") or proxy.get("username") or "").strip()
    password = str(proxy.get("password") or proxy.get("pass") or "").strip()
    auth = f"{login}:{password}@" if login else ""
    return f"http://{auth}{host}:{port_text}"


def _default_geetest_solver_factory(proxy_url: Optional[str]) -> Any:
    from slidex.solver import SliderSolver

    return SliderSolver(provider="geetest", proxy=proxy_url, headless=True)


async def _close_quietly(solver: Any) -> None:
    """尽力回收 solver 的浏览器；关闭失败不该改变任务结果。"""
    close = getattr(solver, "close", None) if solver is not None else None
    if not callable(close):
        return
    try:
        await close()
    except Exception as exc:  # pragma: no cover - 关闭竞态
        logger.debug(f"service: solver close skipped: {exc}")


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
        try:
            solver = self._make_solver(caller_id or "zai-cdp", cookies_str)
            success, cookies = await solver.solve_on_existing_page(
                cdp_endpoint, page_url, attach_url_match=attach_match
            )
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
        return {"result": "success", "cookies": cookies or {}}
