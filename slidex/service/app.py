"""自建打码站 HTTP 服务（FastAPI）。

三个入口，覆盖两种调用方：

- ``POST /v1/solve`` —— 站内/自研调用方的同步接口。请求 ``{"type": ...,
  ...参数}``，成功返回 ``{"code":0,"msg":"ok","data":{...}}``；``px_press``
  的 ``data`` 就是 ``{"px3","pxde","pxvid","pxcts"}`` 四件套。
- ``POST /v2/tasks/`` + ``GET /v2/tasks/{taskId}`` —— captcha.run 兼容的
  异步任务协议（需求单 §3.1/§3.2），调用方把 ``CAPTCHA_RUN_BASE`` 指向
  本服务即可无缝切换。
- ``GET /health`` —— ``{ok, active_tasks, done_24h, fail_24h}``。

鉴权：``Authorization: Bearer <key>``（也接受 ``X-Api-Key``）。key 从
``SLIDEX_CAPTCHA_KEYS``（逗号分隔多把）或 ``CAPTCHA_RUN_KEY`` 读；两者
都为空时服务以开放模式启动并打印警告（仅本机/内网调试）。

不落盘：任务只活在内存里，完成即弃；日志只出 token 前缀与长度。

token 型通道（``turnstile`` / ``cf_clearance``）：handler 转调白鸽打码平台
（``slidex.external.pigeonw``），白鸽 key 只在服务端 ``SLIDEX_PIGEONW_KEY``；
未配置时服务照常启动，这两个类型的任务到达即确定性失败。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Optional, Sequence, Tuple


def _load_env_file(path: str = "/etc/slidex-captcha.env") -> None:
    """尽力加载 KEY=VALUE 环境文件（systemd EnvironmentFile 的对等物）。

    systemd 部署用 ``EnvironmentFile=`` 注入；supervisor 等无 systemd 的
    宿主（pxed）没有等价物——在模块导入时由服务自己读一次。规则从简且
    与 EnvironmentFile 兼容：``#`` 注释、``export `` 前缀、键两侧空白、
    值两侧可选引号。已存在的环境变量不覆盖（真实环境优先于文件）。
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from loguru import logger

from slidex._env import env_bool, env_float, env_int
from slidex.px import PxPressSolver

from . import codes
from .handlers import (
    GeeTestV3Handler,
    PigeonwCfClearanceHandler,
    PigeonwHandler,
    PxPressHandler,
    SliderCdpHandler,
)
from .registry import HandlerFailure, HandlerRegistry, normalize_type

# 需求单 §3.2/§6：服务内部求解预算 ≤150s；留一点序列化/收尾余量。
# 0.16.10：env 可调，且与 handlers 的 CDP 人工等待上界读同一键——两者漂移
# 会重现 2026-12-02 的预算错配（manual_wait 300s 被 170s cancel 成超时）。
_HARD_SOLVE_BUDGET_S = env_float("SLIDEX_SOLVE_BUDGET", 170.0, minimum=1.0)
_TASK_TTL_S = 30 * 60
_COUNTER_WINDOW_S = 24 * 3600


def _configured_keys() -> Tuple[str, ...]:
    raw = os.environ.get("SLIDEX_CAPTCHA_KEYS") or os.environ.get("CAPTCHA_RUN_KEY") or ""
    keys = [item.strip() for item in raw.split(",") if item.strip()]
    return tuple(keys)


def _bearer_token(request: Request) -> str:
    header = request.headers.get("authorization") or ""
    if header:
        scheme, _, token = header.partition(" ")
        if scheme.lower() == "bearer" and token.strip():
            return token.strip()
    return (request.headers.get("x-api-key") or "").strip()


@dataclass
class TaskRecord:
    task_id: str
    captcha_type: str
    status: str = "processing"
    response: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    # 求解失败业务码（1002=solve_timeout / 1004=busy / 500=internal ...）；
    # v2 成功信封不变，fail 信封只在有值时多带一个 code 键（增量）。
    error_code: Optional[int] = None
    diagnostics: Optional[Dict[str, Any]] = None
    created_at: float = field(default_factory=time.monotonic)
    finished_at: Optional[float] = None
    # 创建者的 key 指纹（sha256 前 16 hex）：多 key 部署点（不同业务方不同
    # key）上，A 不该用 GET /v2/tasks/{id} 轮询到 B 的任务结果。存指纹不存
    # key 本体——内存表也不多留一份可逆的凭据。None = 开放模式（无 key）。
    owner_fingerprint: Optional[str] = None

    def public(self) -> Dict[str, Any]:
        if self.status == "success":
            # response 里可能已带 diagnostics（handler 透传），不再重复
            return {"status": "success", "response": dict(self.response or {})}
        if self.status in {"fail", "failed", "error"}:
            body: Dict[str, Any] = {"status": "fail", "error": self.error or "solve failed"}
            if self.error_code is not None:
                body["code"] = self.error_code
            if self.diagnostics:
                # 需求单 v2 §3.3：fail 响应附脱敏诊断，老客户端忽略未知键
                body["diagnostics"] = dict(self.diagnostics)
            return body
        return {"status": "processing"}


class TaskStore:
    """内存任务表 + 24h 成败计数；不持久化、不落盘（需求单 §6）。"""

    def __init__(self, *, ttl_s: int = _TASK_TTL_S) -> None:
        self._tasks: Dict[str, TaskRecord] = {}
        self._running: Dict[str, asyncio.Task] = {}
        self._lock = asyncio.Lock()
        self._ttl_s = ttl_s
        self._done: Deque[float] = deque()
        self._fail: Deque[float] = deque()
        # 调用方错误（401 鉴权失败 / 4xx 参数错误）单列：这些不是求解失败，
        # 混进 fail_24h 会污染运维看板（2026-11-16 线上：重启冒烟把 7 个
        # 401/422 计成求解失败，6 done 对 6 fail 看起来像全挂）。
        self._caller_error: Deque[float] = deque()

    async def create(
        self,
        task_id: str,
        captcha_type: str,
        runner: Any,
        payload: Dict[str, Any],
        *,
        owner_fingerprint: Optional[str] = None,
        admit: Optional[Any] = None,
    ) -> Tuple[TaskRecord, bool]:
        async with self._lock:
            self._purge()
            existing = self._tasks.get(task_id)
            if existing is not None:
                # taskId 是幂等键：同属主重复创建返回原任务，绝不重复消耗求解
                # 资源；不同属主复用同一个 id 是冲突（409），不能把 A 的任务
                # 当成 B 的幂等结果交出去。冲突/幂等判定必须在并发闸之前——
                # 已满时不能先用 503 把「重复提交」和「跨属主冲突」盖掉。
                if (
                    owner_fingerprint is not None
                    and existing.owner_fingerprint is not None
                    and existing.owner_fingerprint != owner_fingerprint
                ):
                    raise HandlerFailure(
                        kind="task_id_conflict",
                        message="taskId already exists for a different owner",
                        status_code=409,
                        code=codes.INVALID_REQUEST,
                    )
                return existing, False
            # admit() 在确认「确实要新建任务」之后才调用：若并发闸已满就抛
            # solver_busy（503），不产生任务、不占许可。
            releaser = None
            if admit is not None:
                releaser = await admit()
            record = TaskRecord(
                task_id=task_id, captcha_type=captcha_type,
                owner_fingerprint=owner_fingerprint,
            )
            self._tasks[task_id] = record
            try:
                task = asyncio.create_task(self._run(record, runner, payload))
            except Exception:
                # 建任务失败时归还刚拿到的许可，避免泄漏名额。
                if releaser is not None:
                    releaser()
                raise
            self._running[task_id] = task
            if releaser is not None:
                # done 回调覆盖「取消发生在协程首步之前」的路径：此时 _run 的
                # finally 不会执行，并发闸的许可必须由回调释放。
                task.add_done_callback(lambda _fut: releaser())
            return record, True

    async def get_owned(
        self, task_id: str, owner_fingerprint: Optional[str]
    ) -> Optional[TaskRecord]:
        """按任务 id + 属主指纹取任务：指纹不匹配按不存在处理（不泄露存在性）。

        开放模式（fingerprint 为 None）或任务创建于开放模式时放行——同实例
        从鉴权关闭切到开启的过渡期不误伤。
        """
        async with self._lock:
            self._purge()
            record = self._tasks.get(task_id)
            if record is None:
                return None
            if (
                owner_fingerprint is not None
                and record.owner_fingerprint is not None
                and record.owner_fingerprint != owner_fingerprint
            ):
                return None
            return record

    async def _run(
        self, record: TaskRecord, runner: Any, payload: Dict[str, Any]
    ) -> None:
        started = time.monotonic()
        ok = False
        try:
            data = await asyncio.wait_for(runner(payload), timeout=_HARD_SOLVE_BUDGET_S)
            record.response = data
            record.status = "success"
            ok = True
        except asyncio.TimeoutError:
            record.status = "fail"
            record.error = "solve_timeout: exceeded service budget"
            record.error_code = codes.SOLVE_TIMEOUT
        except HandlerFailure as exc:
            record.status = "fail"
            record.error = f"{exc.kind}: {exc.message}"
            record.error_code = exc.code
            record.diagnostics = (exc.data or {}).get("diagnostics") or None
        except Exception as exc:  # pragma: no cover - 兜底
            logger.warning(f"service: task {record.task_id} crashed: {exc}")
            record.status = "fail"
            record.error = f"solver_internal_error: {exc}"
            record.error_code = codes.INTERNAL
        finally:
            record.finished_at = time.monotonic()
            self._running.pop(record.task_id, None)
            self._record_outcome(ok)
            logger.info(
                "service: task {} type={} status={} in {:.2f}s",
                record.task_id,
                record.captcha_type,
                record.status,
                record.finished_at - started,
            )

    def _record_outcome(self, ok: bool) -> None:
        # 无锁（单事件循环内 deque append/popleft 原子；名字不带 _locked
        # 后缀——本类只有 create/get/cancel_all 走 self._lock）。
        now = time.monotonic()
        (self._done if ok else self._fail).append(now)
        self._trim(now)

    def record_caller_error(self) -> None:
        """调用方错误（401/4xx）单独计数，不计入 fail_24h。"""
        now = time.monotonic()
        self._caller_error.append(now)
        self._trim(now)

    def record_outcome(self, ok: bool) -> None:
        """同步接口（/v1/solve）的成败同样计入 24h 看板。"""
        self._record_outcome(ok)

    def _trim(self, now: float) -> None:
        cutoff = now - _COUNTER_WINDOW_S
        for bucket in (self._done, self._fail, self._caller_error):
            while bucket and bucket[0] < cutoff:
                bucket.popleft()

    def _purge(self) -> None:
        now = time.monotonic()
        expired = [
            task_id
            for task_id, record in self._tasks.items()
            if record.finished_at is not None
            and now - record.finished_at > self._ttl_s
        ]
        for task_id in expired:
            self._tasks.pop(task_id, None)

    def counters(self) -> Dict[str, int]:
        now = time.monotonic()
        self._trim(now)
        return {
            "done_24h": len(self._done),
            "fail_24h": len(self._fail),
            "caller_error_24h": len(self._caller_error),
        }

    async def cancel_all(self) -> None:
        # 取消与清表必须原子：若先 list 再 clear，窗口内 create() 插入的新
        # 任务会被 clear() 从表里抹掉——任务还在跑，但 GET 已经 404，变成
        # 无人管理的孤儿（shutdown 时还会骗过「没有在跑任务」的判定）。
        async with self._lock:
            running = list(self._running.values())
            for fut in running:
                fut.cancel()
            self._running.clear()
        for fut in running:
            try:
                await fut
            except (asyncio.CancelledError, Exception):
                pass


class _KeyConcurrencyGate:
    """按 owner（key 指纹）的非阻塞并发闸。

    超过上限立即返回 ``solver_busy``（HTTP 503 / code=1004），调用方退避重试；
    不做排队等待——打码链路宁可快失败换实例，也不把请求堆在服务端。信号量按
    key 懒创建；释放会清空归零的 key，避免字典随 key 数量无限增长。
    """

    def __init__(self, limit: int) -> None:
        self._limit = max(1, int(limit))
        self._active: Dict[str, int] = {}
        self._semaphores: Dict[str, asyncio.Semaphore] = {}

    async def try_acquire(self, key: str) -> bool:
        active = self._active.get(key, 0)
        if active >= self._limit:
            return False
        sem = self._semaphores.get(key)
        if sem is None:
            sem = asyncio.Semaphore(self._limit)
            self._semaphores[key] = sem
        # active < limit 时信号量必有许可，await 不会让出事件循环；检查与
        # 扣减在同一轮内完成，无 TOCTOU 窗口。
        await sem.acquire()
        self._active[key] = active + 1
        return True

    def release(self, key: str) -> None:
        sem = self._semaphores.get(key)
        if sem is None:
            return
        sem.release()
        remaining = self._active.get(key, 0) - 1
        if remaining <= 0:
            self._active.pop(key, None)
            self._semaphores.pop(key, None)
        else:
            self._active[key] = remaining

    def releaser(self, key: str) -> Any:
        """返回幂等 release 回调：任务被取消（协程未启动）时 done 回调也会调用。"""
        released = False

        def _release() -> None:
            nonlocal released
            if released:
                return
            released = True
            self.release(key)

        return _release


def _response(
    status_code: int,
    *,
    code: int,
    msg: str,
    data: Any,
    error: Optional[str] = None,
) -> JSONResponse:
    content: Dict[str, Any] = {"code": code, "msg": msg, "data": data}
    if error is not None:
        content["error"] = error
    return JSONResponse(status_code=status_code, content=content)


def _failure_response(failure: HandlerFailure) -> JSONResponse:
    data: Dict[str, Any] = {
        "kind": failure.kind,
        "retryable": bool(failure.retryable),
        **(failure.data or {}),
    }
    return _response(
        failure.status_code,
        code=failure.code,
        msg=failure.message,
        data=data,
        # 需求单 §3.主体：创建失败是 4xx/5xx + {"error": "..."}。额外带上
        # error 键对 v1 调用方是纯增量，v2 侧则和 captcha.run 形状对齐。
        error=failure.message,
    )


class _Auth:
    def __init__(self, keys: Sequence[str], *, allow_open: Optional[bool] = None) -> None:
        candidates = [key for key in keys if isinstance(key, str) and key]
        # compare_digest 对非 ASCII str 会抛 TypeError；配置侧先做 ASCII 校验，
        # 坏 key 直接丢弃（全被丢弃即等同无 key，走 fail-closed），不把类型错误
        # 变成 500。
        self._keys = tuple(key for key in candidates if key.isascii())
        dropped = len(candidates) - len(self._keys)
        if dropped:
            logger.warning(
                f"service: ignored {dropped} non-ASCII API key(s) "
                "(API keys must be ASCII strings)"
            )
        if not self._keys:
            # fail-closed：没有配置任何 key 时，只有显式 SLIDEX_ALLOW_OPEN=1
            # 才允许开放模式；否则构造即失败，避免「漏配 key 就裸奔上线」。
            if allow_open is None:
                allow_open = env_bool("SLIDEX_ALLOW_OPEN", False)
            if not allow_open:
                raise RuntimeError(
                    "service: no API key configured (SLIDEX_CAPTCHA_KEYS/CAPTCHA_RUN_KEY "
                    "empty) and SLIDEX_ALLOW_OPEN is not enabled; configure at least one "
                    "key, or explicitly set SLIDEX_ALLOW_OPEN=1 for local/intranet debugging"
                )
            logger.warning(
                "service: no API key configured (SLIDEX_CAPTCHA_KEYS/CAPTCHA_RUN_KEY empty); "
                "running in open mode (SLIDEX_ALLOW_OPEN=1)"
            )

    def check(self, request: Request) -> None:
        if not self._keys:
            return
        token = _bearer_token(request)
        if not _valid_token(token) or not any(
            hmac.compare_digest(token, key) for key in self._keys
        ):
            raise HandlerFailure(
                kind="unauthorized",
                message="invalid or missing API key",
                status_code=401,
                code=codes.UNAUTHORIZED,
            )

    def owner_fingerprint(self, request: Request) -> Optional[str]:
        """调用方 key 的不可逆指纹（sha256 前 16 hex）；开放模式返回 None。

        v2 任务属主绑定用：指纹进 TaskRecord，GET 时比对——多 key 部署点
        上业务方之间互不可见对方任务。不存 key 本体，泄露面为零。
        """
        if not self._keys:
            return None
        token = _bearer_token(request)
        if not _valid_token(token):
            return None
        return hashlib.sha256(token.encode("ascii")).hexdigest()[:16]


def _valid_token(token: Any) -> bool:
    """鉴权 token 必须是 ASCII 字符串；非 str/非 ASCII 一律按非法凭据处理。

    ``hmac.compare_digest`` 对非 ASCII str 会抛 TypeError（而不是返回 False）；
    这里先做类型/字符集校验，保证坏输入只落 401，不把路由打崩。
    """
    return isinstance(token, str) and bool(token) and token.isascii()


def _max_body_bytes() -> int:
    return env_int("SLIDEX_MAX_BODY_BYTES", 1048576, minimum=1)


def _payload_too_large(limit: int) -> HandlerFailure:
    # codes.py 没有 413 业务码；HTTP 状态用 413，业务 code 落既有 400 语义，
    # message 明确写出上限与环境变量名，调用方一眼能改。
    return HandlerFailure(
        kind="payload_too_large",
        message=f"request body exceeds SLIDEX_MAX_BODY_BYTES ({limit} bytes)",
        status_code=413,
        code=codes.BAD_REQUEST,
    )


async def _read_json(request: Request) -> Dict[str, Any]:
    limit = _max_body_bytes()
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_len = int(declared)
        except ValueError:
            declared_len = None
        if declared_len is not None and declared_len > limit:
            raise _payload_too_large(limit)
    # Content-Length 缺失或不可信时流式累计；哪怕声明值合规，也按实际字节
    # 兜底（分块传输/伪造头都能在这里被截断）。
    chunks = []
    total = 0
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > limit:
                raise _payload_too_large(limit)
            chunks.append(chunk)
    except HandlerFailure:
        raise
    except Exception:
        raise HandlerFailure.bad_request("request body could not be read") from None
    raw = b"".join(chunks)
    try:
        body = json.loads(raw) if raw else None
    except Exception:
        raise HandlerFailure.bad_request("request body must be valid JSON") from None
    if not isinstance(body, dict):
        raise HandlerFailure.bad_request("request body must be a JSON object")
    return body


def create_app(
    *,
    keys: Optional[Sequence[str]] = None,
    registry: Optional[HandlerRegistry] = None,
    solver: Optional[Any] = None,
    geetest_solver_factory: Optional[Any] = None,
    slider_cdp_solver_factory: Optional[Any] = None,
    pigeonw_client_factory: Optional[Callable[[], Any]] = None,
    backup_turnstile_client_factory: Optional[Callable[[], Any]] = None,
    task_ttl_s: int = _TASK_TTL_S,
) -> FastAPI:
    """构造服务。所有依赖可注入，测试零网络/零浏览器。"""
    px_solver = solver or PxPressSolver(
        headless=env_bool("SLIDEX_PX_HEADLESS", True),
        concurrency=env_int("SLIDEX_PX_CONCURRENCY", 5),
    )
    turnstile_handler = PigeonwHandler(
        pigeonw_client_factory,
        backup_client_factory=backup_turnstile_client_factory,
    )
    handlers = [
        PxPressHandler(px_solver),
        GeeTestV3Handler(geetest_solver_factory),
        SliderCdpHandler(slider_cdp_solver_factory),
        # 必须是两个实例而非一个 handler 挂多个 type_names：
        # HandlerRegistry.canonical_types() 每个 handler 只出一个名字，拆开
        # /health 的 types 才会同时列出 turnstile 与 cf_clearance。
        turnstile_handler,
        PigeonwCfClearanceHandler(pigeonw_client_factory),
    ]
    handler_registry = registry or HandlerRegistry(handlers)
    auth = _Auth(tuple(keys) if keys is not None else _configured_keys())
    store = TaskStore(ttl_s=task_ttl_s)
    # 白鸽/备用上游是否可用只在 /health 里如实报告，不影响启动（见模块 docstring）。
    pigeonw_configured = pigeonw_client_factory is not None or bool(
        os.environ.get("SLIDEX_PIGEONW_KEY", "").strip()
    )
    turnstile_backup_configured = backup_turnstile_client_factory is not None or bool(
        os.environ.get("SLIDEX_TURNSTILE_BACKUP_KEY", "").strip()
    )
    # 按 key 的并发闸只作用于浏览器型/非 PX 求解：PX 已有 solver 内部
    # semaphore（SLIDEX_PX_CONCURRENCY），再叠一层会和它互相漂移。
    per_key_limit = env_int("SLIDEX_MAX_CONCURRENT_PER_KEY", 4, minimum=1)
    key_gate = _KeyConcurrencyGate(per_key_limit)
    px_type_keys = {normalize_type(name) for name in PxPressHandler.type_names}

    def _gate_key_for(owner: Optional[str]) -> str:
        return owner or "__open__"

    def _key_gate_needed(captcha_type: str) -> bool:
        return normalize_type(captcha_type) not in px_type_keys

    def _busy_failure() -> HandlerFailure:
        return HandlerFailure(
            kind="solver_busy",
            message=f"too many concurrent solves for this key (limit {per_key_limit})",
            retryable=True,
            status_code=503,
            code=codes.SOLVE_BUSY,
        )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # 关停时先取消在跑任务，再回收共享 Chromium：否则 systemd restart 后
        # 旧进程的浏览器/pw driver 会苟着，和下一个实例抢内存（1.9G 小机器）。
        yield
        await store.cancel_all()
        close = getattr(px_solver, "close", None)
        if callable(close):
            try:
                await close()
            except Exception as exc:  # pragma: no cover - 关停竞态
                logger.warning(f"service: solver close failed: {exc}")

    app = FastAPI(
        title="slidex captcha service",
        version="1.0.0",
        description=(
            "Self-hosted CAPTCHA solving service: PX press-token (px_press) + GeeTest v3 "
            "+ slider CDP attach (slider_cdp) + token channel via pigeonw "
            "(turnstile / cf_clearance)."
        ),
        lifespan=lifespan,
    )
    app.state.registry = handler_registry
    app.state.solver = px_solver
    app.state.store = store
    app.state.auth = auth

    @app.exception_handler(HandlerFailure)
    async def _on_handler_failure(_: Request, exc: HandlerFailure) -> JSONResponse:
        return _failure_response(exc)

    @app.get("/health")
    async def health() -> Dict[str, Any]:
        counters = store.counters()
        return {
            "ok": True,
            "active_tasks": int(getattr(px_solver, "active_tasks", 0) or 0),
            "done_24h": counters["done_24h"],
            "fail_24h": counters["fail_24h"],
            # 调用方错误（401/4xx）单列：不计入 fail_24h（2026-11-16 线上
            # 冒烟把 7 个 401/422 计成求解失败的教训）
            "caller_error_24h": counters["caller_error_24h"],
            "types": list(handler_registry.canonical_types()),
            # token 型通道（turnstile / cf_clearance）是否已配白鸽 key：false 时
            # 这两个类型仍在 types 里，但任务会以 pigeonw_not_configured 失败。
            "pigeonw_configured": pigeonw_configured,
            # 备用 Turnstile 上游（0.16.22 createTask/getTaskResult 协议）配置状态
            # 与当前解析后的主备顺序（实时读取 env，支持变更后重启如实反映）。
            "turnstile_backup_configured": turnstile_backup_configured,
            "turnstile_providers": list(turnstile_handler.configured_providers()),
        }

    @app.post("/v1/solve")
    async def solve(request: Request) -> JSONResponse:
        try:
            auth.check(request)
        except HandlerFailure:
            # 401 是调用方配置错误，不是求解失败——单列不计入 fail_24h
            store.record_caller_error()
            raise
        try:
            payload = await _read_json(request)
        except HandlerFailure:
            store.record_caller_error()
            raise
        type_name = normalize_type(payload.get("type") or payload.get("captchaType"))
        if not type_name:
            store.record_caller_error()
            raise HandlerFailure.bad_request("type is required")
        try:
            handler = handler_registry.get(type_name)
        except HandlerFailure:
            # 未知 type 是调用方错误（4xx 类）：单列，不混进求解失败看板
            store.record_caller_error()
            raise
        body = dict(payload)
        body["type"] = type_name
        gate_key = _gate_key_for(auth.owner_fingerprint(request))
        acquired = False
        if _key_gate_needed(type_name):
            acquired = await key_gate.try_acquire(gate_key)
            if not acquired:
                store.record_outcome(False)
                raise _busy_failure()
        try:
            data = await asyncio.wait_for(
                handler.solve(body), timeout=_HARD_SOLVE_BUDGET_S
            )
        except asyncio.TimeoutError:
            store.record_outcome(False)
            raise HandlerFailure(
                kind="solve_timeout",
                message="solve exceeded service budget",
                retryable=True,
                code=codes.SOLVE_TIMEOUT,
            ) from None
        except HandlerFailure as exc:
            if exc.status_code >= 400 and exc.status_code < 500 and exc.kind in (
                # HandlerFailure.bad_request() 的 kind 是 invalid_request，
                # 不是 "bad_request"（曾写错导致 handler 内 422 全落 fail_24h）
                "invalid_request", "unsupported_type",
            ):
                # 调用方参数错误（4xx 类）：单列，不混进求解失败看板
                store.record_caller_error()
            else:
                # 同步接口的成败也要进 24h 计数，否则 /health 的 fail_24h 永远
                # 只算 v2 任务，运维看板会把同步链路的失败全吞掉。
                store.record_outcome(False)
            raise
        except Exception as exc:
            # handler 把 HanderFailure 之外的异常吞成 500 信封，而不是让
            # traceback 泄漏到响应里；solver 内部异常一律按可重试处理
            logger.warning(f"service: /v1/solve internal error: {exc}")
            store.record_outcome(False)
            raise HandlerFailure(
                kind="solver_internal_error",
                message="unexpected solver error",
                retryable=True,
                code=codes.INTERNAL,
                status_code=500,
            ) from None
        finally:
            # 成功/超时/异常/取消都要归还许可；否则一次失败会永久吃掉一个名额。
            if acquired:
                key_gate.release(gate_key)
        store.record_outcome(True)
        return _response(200, code=codes.OK, msg="ok", data=data)

    @app.post("/v2/tasks/")
    async def create_task(request: Request) -> JSONResponse:
        # 与 /v1/solve 同规则：401 / 坏 JSON / 参数类 4xx 是调用方错误，
        # 单列不进 fail_24h（v1 分流后的路径对称，review F4）
        try:
            auth.check(request)
        except HandlerFailure:
            store.record_caller_error()
            raise
        try:
            payload = await _read_json(request)
        except HandlerFailure:
            store.record_caller_error()
            raise
        captcha_type = str(payload.get("captchaType") or payload.get("type") or "").strip()
        if not captcha_type:
            store.record_caller_error()
            raise HandlerFailure.bad_request("captchaType is required")
        try:
            handler = handler_registry.get(captcha_type)
        except HandlerFailure:
            store.record_caller_error()
            raise
        task_id = str(payload.get("taskId") or "").strip()
        if not task_id:
            task_id = f"t_{int(time.time() * 1000):x}_{os.urandom(4).hex()}"

        body = dict(payload)
        body["type"] = normalize_type(captcha_type)
        validate = getattr(handler, "validate", None)
        if callable(validate):
            # 参数错误在创建时就暴露为 4xx，而不是让调用方轮询到 fail
            try:
                validate(body)
            except HandlerFailure:
                store.record_caller_error()
                raise

        owner = auth.owner_fingerprint(request)
        gate_key = _gate_key_for(owner)

        async def _admit() -> Optional[Any]:
            if not _key_gate_needed(captcha_type):
                return None
            if not await key_gate.try_acquire(gate_key):
                store.record_outcome(False)
                raise _busy_failure()
            return key_gate.releaser(gate_key)

        # 幂等重复/跨属主冲突在 TaskStore.create 内、admit 之前判定：
        # 已满的并发闸不会用 503 把 idempotent 200 / conflict 409 盖掉。
        await store.create(
            task_id, captcha_type, handler.solve, body,
            owner_fingerprint=owner, admit=_admit,
        )
        return JSONResponse(status_code=200, content={"taskId": task_id})

    @app.get("/v2/tasks/{task_id}")
    async def get_task(task_id: str, request: Request) -> JSONResponse:
        # captcha.run 的轮询同样带 Bearer key；失败时保持 v2 的 status/error 形状
        try:
            auth.check(request)
        except HandlerFailure as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"status": "fail", "error": exc.message},
            )
        # 属主绑定：别人的 key 查这个 taskId 一律 404（不泄露任务存在性）
        record = await store.get_owned(task_id, auth.owner_fingerprint(request))
        if record is None:
            return JSONResponse(
                status_code=404,
                content={"status": "fail", "error": "task not found"},
            )
        return JSONResponse(status_code=200, content=record.public())

    return app


_load_env_file()
app = create_app()
