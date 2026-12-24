"""通用 ``createTask`` / ``getTaskResult`` 协议 Turnstile 客户端（纯 HTTP）。

兼容主流商业打码平台：
- CapSolver（``https://api.capsolver.com``，``AntiTurnstileTaskProxyLess`` /
  ``AntiTurnstileTask``，``action``/``cdata`` 置于 ``task.metadata``）
- 2Captcha v2（``https://api.2captcha.com``）、YesCaptcha
  （``https://api.yescaptcha.com`` / ``cn.yescaptcha.com``）、CapMonster Cloud
  （``https://api.capmonster.cloud``）：``TurnstileTaskProxyless`` /
  ``TurnstileTask``，``action``/``data`` 置于 ``task`` 顶层，代理拆为
  ``proxyType``/``proxyAddress``/``proxyPort``[/``proxyLogin``/``proxyPassword``]。

传输层沿用标准库 ``urllib``（与 ``slidex.external.pigeonw`` 同一轻依赖契约），
同步阻塞实现，在服务层经 ``asyncio.to_thread`` 调度。
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional

from loguru import logger

from slidex.external.pigeonw import TurnstileSolution, _BROWSER_UA

__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_POLL_INTERVAL_S",
    "DEFAULT_TIMEOUT_S",
    "CreateTaskError",
    "CreateTaskSolveError",
    "CreateTaskTimeoutError",
    "CreateTaskTurnstileClient",
    "detect_dialect",
]

DEFAULT_BASE_URL = "https://api.capsolver.com"
DEFAULT_POLL_INTERVAL_S = 1.5
DEFAULT_TIMEOUT_S = 120.0

_VALID_DIALECTS = frozenset({"capsolver", "twocaptcha"})
_TWOCAPTCHA_HOST_MARKERS = ("2captcha", "rucaptcha", "yescaptcha", "capmonster")


class CreateTaskError(RuntimeError):
    """createTask/getTaskResult 协议调用失败基类。"""

    def __init__(self, message: str, *, error_code: str = "", detail: str = "") -> None:
        super().__init__(message)
        self.error_code = error_code
        self.detail = detail


class CreateTaskSolveError(CreateTaskError):
    """平台明确返回任务失败（errorId != 0 或 status == failed）。"""


class CreateTaskTimeoutError(CreateTaskError):
    """轮询预算内未拿到 solution。"""


def detect_dialect(base_url: str, configured: str = "") -> str:
    """按显式配置或 base host 自动识别 task payload 方言。"""
    raw = str(configured or "").strip().lower()
    if raw and raw != "auto":
        if raw in ("capsolver",):
            return "capsolver"
        if raw in ("twocaptcha", "2captcha", "yescaptcha", "capmonster", "standard"):
            return "twocaptcha"
        raise ValueError(
            f"unsupported SLIDEX_TURNSTILE_BACKUP_DIALECT={configured!r}; "
            "expected auto, capsolver, or twocaptcha"
        )
    host = (urllib.parse.urlsplit(base_url or DEFAULT_BASE_URL).hostname or "").lower()
    if any(marker in host for marker in _TWOCAPTCHA_HOST_MARKERS):
        return "twocaptcha"
    return "capsolver"


def _normalize_proxy_scheme(scheme: str) -> str:
    s = (scheme or "http").lower()
    if s == "socks5h":
        return "socks5"
    if s == "socks4a":
        return "socks4"
    return s


def _proxy_fields_twocaptcha(proxy_url: str) -> Dict[str, Any]:
    parts = urllib.parse.urlsplit(proxy_url)
    host = parts.hostname
    port = parts.port
    if not host or not port:
        raise ValueError("proxy URL must include host and port")
    fields: Dict[str, Any] = {
        "proxyType": _normalize_proxy_scheme(parts.scheme),
        "proxyAddress": host,
        "proxyPort": int(port),
    }
    if parts.username is not None:
        fields["proxyLogin"] = urllib.parse.unquote(parts.username)
    if parts.password is not None:
        fields["proxyPassword"] = urllib.parse.unquote(parts.password)
    return fields


def _proxy_string_capsolver(proxy_url: str) -> str:
    parts = urllib.parse.urlsplit(proxy_url)
    if not parts.hostname or not parts.port:
        raise ValueError("proxy URL must include host and port")
    scheme = _normalize_proxy_scheme(parts.scheme)
    if scheme != parts.scheme.lower():
        return urllib.parse.urlunsplit(parts._replace(scheme=scheme))
    return proxy_url


class CreateTaskTurnstileClient:
    """通用 ``createTask`` / ``getTaskResult`` Turnstile 客户端。"""

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        *,
        dialect: str = "auto",
        task_type: str = "",
        use_proxy: bool = False,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        request_timeout_s: float = 15.0,
        user_agent: str = _BROWSER_UA,
    ) -> None:
        api_key = str(api_key or "").strip()
        if not api_key:
            raise ValueError("api_key is required (CreateTaskTurnstileClient)")
        self.api_key = api_key
        self.base_url = str(base_url or DEFAULT_BASE_URL).rstrip("/")
        self.dialect = detect_dialect(self.base_url, dialect)
        if self.dialect not in _VALID_DIALECTS:  # pragma: no cover - defensive
            raise ValueError(f"unsupported dialect: {self.dialect!r}")
        self.task_type = str(task_type or "").strip()
        self.use_proxy = bool(use_proxy)
        self.timeout_s = max(1.0, float(timeout_s))
        self.poll_interval_s = max(0.2, float(poll_interval_s))
        self.request_timeout_s = max(1.0, float(request_timeout_s))
        self.user_agent = user_agent

    # ── HTTP 层 ──

    def _post_json(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        body_bytes = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body_bytes,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": self.user_agent,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.request_timeout_s) as response:
                raw = response.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="ignore")[:500]
            except Exception:
                pass
            raise CreateTaskError(
                f"HTTP {exc.code} from {path}", error_code=f"HTTP_{exc.code}", detail=detail
            ) from exc
        except urllib.error.URLError as exc:
            raise CreateTaskError(f"network error calling {path}", detail=str(exc.reason)) from exc
        except (TimeoutError, socket.timeout) as exc:
            raise CreateTaskError(
                f"request timed out calling {path}", error_code="HTTP_TIMEOUT", detail=str(exc)
            ) from exc
        except (ConnectionError, http.client.HTTPException) as exc:
            raise CreateTaskError(
                f"connection error reading {path}", error_code="HTTP_CONNECTION", detail=str(exc)
            ) from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise CreateTaskError(f"invalid JSON from {path}", detail=raw[:200]) from exc
        if not isinstance(data, dict):
            raise CreateTaskError(f"unexpected response shape from {path}", detail=raw[:200])
        return data

    @staticmethod
    def _raise_if_error(data: Dict[str, Any]) -> None:
        if data.get("errorId"):
            raise CreateTaskSolveError(
                str(data.get("errorDescription") or data.get("errorCode") or "solver returned error"),
                error_code=str(data.get("errorCode") or ""),
                detail=json.dumps(data, ensure_ascii=False)[:500],
            )
        if str(data.get("status") or "").lower() == "failed":
            raise CreateTaskSolveError(
                str(data.get("errorDescription") or data.get("errorCode") or "task failed"),
                error_code=str(data.get("errorCode") or "ERROR_TASK_FAILED"),
                detail=json.dumps(data, ensure_ascii=False)[:500],
            )

    def _build_task(
        self,
        url: str,
        sitekey: str,
        *,
        action: str = "",
        cdata: str = "",
        proxy: str = "",
    ) -> Dict[str, Any]:
        send_proxy = bool(self.use_proxy and proxy)
        if self.dialect == "capsolver":
            task_type = self.task_type or (
                "AntiTurnstileTask" if send_proxy else "AntiTurnstileTaskProxyLess"
            )
            task: Dict[str, Any] = {
                "type": task_type,
                "websiteURL": url,
                "websiteKey": sitekey,
            }
            metadata: Dict[str, str] = {}
            if action:
                metadata["action"] = action
            if cdata:
                metadata["cdata"] = cdata
            if metadata:
                task["metadata"] = metadata
            if send_proxy:
                task["proxy"] = _proxy_string_capsolver(proxy)
            return task

        task_type = self.task_type or (
            "TurnstileTask" if send_proxy else "TurnstileTaskProxyless"
        )
        task = {
            "type": task_type,
            "websiteURL": url,
            "websiteKey": sitekey,
        }
        if action:
            task["action"] = action
        if cdata:
            task["data"] = cdata
        if send_proxy:
            task.update(_proxy_fields_twocaptcha(proxy))
        return task

    # ── 业务端点 ──

    def create_task(
        self,
        url: str,
        sitekey: str,
        *,
        action: str = "",
        cdata: str = "",
        proxy: str = "",
    ) -> str:
        if not url:
            raise ValueError("url is required")
        if not sitekey:
            raise ValueError("sitekey is required for turnstile")
        task = self._build_task(url, sitekey, action=action, cdata=cdata, proxy=proxy)
        data = self._post_json("/createTask", {"clientKey": self.api_key, "task": task})
        self._raise_if_error(data)
        task_id = data.get("taskId")
        if task_id in (None, ""):
            raise CreateTaskError(
                "createTask returned no taskId",
                detail=json.dumps(data, ensure_ascii=False)[:200],
            )
        return str(task_id)

    def get_result(self, task_id: str) -> Dict[str, Any]:
        data = self._post_json("/getTaskResult", {"clientKey": self.api_key, "taskId": task_id})
        self._raise_if_error(data)
        return data

    def get_balance(self) -> Dict[str, Any]:
        data = self._post_json("/getBalance", {"clientKey": self.api_key})
        self._raise_if_error(data)
        return data

    def solve(
        self,
        url: str,
        sitekey: str,
        *,
        kind: str = "turnstile",
        action: str = "",
        cdata: str = "",
        proxy: str = "",
        task_timeout: int = 0,
        timeout_s: Optional[float] = None,
    ) -> TurnstileSolution:
        del task_timeout  # createTask 协议本身不接收任务级 timeout 字段
        if kind != "turnstile":
            raise ValueError(f"CreateTaskTurnstileClient only supports kind='turnstile', got {kind!r}")
        budget = float(self.timeout_s if timeout_s is None else timeout_s)
        deadline = time.monotonic() + max(1.0, budget)
        started = time.monotonic()
        task_id = self.create_task(url, sitekey, action=action, cdata=cdata, proxy=proxy)
        logger.info(
            f"[createtask] task created dialect={self.dialect} "
            f"host={urllib.parse.urlsplit(self.base_url).hostname} task_id={task_id}"
        )
        last_error = ""
        while True:
            try:
                data = self.get_result(task_id)
            except CreateTaskSolveError:
                raise
            except CreateTaskError as exc:
                if exc.error_code in ("HTTP_401", "HTTP_402", "HTTP_403"):
                    raise
                last_error = f"{exc.error_code or 'NETWORK'}: {exc}"
                if time.monotonic() >= deadline:
                    raise CreateTaskTimeoutError(
                        f"not solved in {budget:.0f}s",
                        detail=f"task_id={task_id} last_error={last_error}",
                    ) from exc
                logger.warning(f"[createtask] poll error tolerated: {last_error}")
                time.sleep(self.poll_interval_s)
                continue

            status = str(data.get("status") or "").lower()
            if status in ("", "processing", "pending", "idle"):
                if time.monotonic() >= deadline:
                    raise CreateTaskTimeoutError(
                        f"not solved in {budget:.0f}s",
                        detail=f"task_id={task_id}",
                    )
                time.sleep(self.poll_interval_s)
                continue

            solution = data.get("solution") if isinstance(data.get("solution"), dict) else {}
            elapsed = time.monotonic() - started
            result = TurnstileSolution.from_solution(
                solution, task_id=task_id, elapsed_time=elapsed, billing_units=1
            )
            if not result.token:
                raise CreateTaskSolveError(
                    f"solver returned no token (status={status!r})",
                    error_code="EMPTY_SOLUTION",
                    detail=json.dumps(data, ensure_ascii=False)[:300],
                )
            if not result.method:
                result.method = self.dialect
            logger.info(f"[createtask] solved task_id={task_id} dialect={self.dialect} elapsed={elapsed:.1f}s")
            return result


def build_backup_client_from_env(*, timeout_s: float = DEFAULT_TIMEOUT_S) -> Optional[CreateTaskTurnstileClient]:
    """从服务端 env 构造备用 Turnstile 客户端；未配置 key 时返回 ``None``。"""
    key = os.environ.get("SLIDEX_TURNSTILE_BACKUP_KEY", "").strip()
    if not key:
        return None
    base = os.environ.get("SLIDEX_TURNSTILE_BACKUP_BASE", "").strip() or DEFAULT_BASE_URL
    dialect = os.environ.get("SLIDEX_TURNSTILE_BACKUP_DIALECT", "").strip() or "auto"
    task_type = os.environ.get("SLIDEX_TURNSTILE_BACKUP_TASK_TYPE", "").strip()
    raw_use_proxy = os.environ.get("SLIDEX_TURNSTILE_BACKUP_USE_PROXY", "").strip().lower()
    use_proxy = raw_use_proxy in ("1", "true", "yes", "on")
    return CreateTaskTurnstileClient(
        key,
        base_url=base,
        dialect=dialect,
        task_type=task_type,
        use_proxy=use_proxy,
        timeout_s=timeout_s,
    )
