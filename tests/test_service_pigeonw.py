"""打码站白鸽 token 型通道（turnstile / cf_clearance）— 路由/参数/错误语义。

全部依赖注入：假 PigeonwClient 同步返回，不碰浏览器、不发网络、不用真 key。
断言重点是对外契约——token / cf_clearance 信封形状、同出口 proxy 的解析与
透出、参数错误创建即 422 且计入 caller_error（不污染 fail_24h）、白鸽异常到
kind / retryable / 业务码的映射、以及同步 client 不卡事件循环。
"""

import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

# service.app 在 import 时构造 ASGI app；测试收集阶段显式配置测试 key，
# 避免 fail-closed 被误当成测试环境的开放模式许可。
os.environ.setdefault("SLIDEX_CAPTCHA_KEYS", "test-import-only-key")
from slidex.external.pigeonw import (
    DEFAULT_BASE_URL,
    CfClearanceSolution,
    PigeonwError,
    PigeonwSolveError,
    PigeonwTimeoutError,
    TurnstileSolution,
)
from slidex.service import codes
from slidex.service import handlers as service_handlers
from slidex.service.app import create_app

_AUTH = {"Authorization": "Bearer secret"}
_TURNSTILE_BODY = {
    "type": "turnstile",
    "url": "https://example.com/profile",
    "sitekey": "0x4AAAAAAAexample",
}


class _UnusedPxSolver:
    """本文件不碰 px_press；任何对它的调用都是接线错误。"""

    active_tasks = 0

    async def solve(self, request):  # pragma: no cover - 不应被调用
        raise AssertionError("px solver must not be touched by token-type tasks")


class _FakePigeonw:
    """与 ``PigeonwClient.solve`` 同签名的假客户端，记录每次调用参数。"""

    def __init__(self, result=None, *, exc=None, delay=0.0):
        self.result = result
        self.exc = exc
        self.delay = delay
        self.calls = []

    def solve(self, url, sitekey, **kwargs):
        self.calls.append({"url": url, "sitekey": sitekey, **kwargs})
        if self.delay:
            time.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.result


def _client(fake=None, *, keys=("secret",), **kwargs):
    factory = (lambda: fake) if fake is not None else None
    app = create_app(keys=list(keys), solver=_UnusedPxSolver(),
                     pigeonw_client_factory=factory, **kwargs)
    return TestClient(app)


def _poll(client, task_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/v2/tasks/{task_id}", headers=_AUTH).json()
        if body.get("status") != "processing":
            return body
        time.sleep(0.02)
    raise AssertionError(f"task {task_id} still processing after {timeout}s")


def _health(client):
    return client.get("/health").json()


# ────────────────────── 注册与 /health ──────────────────────


def test_health_lists_both_token_types_as_separate_handlers():
    health = _health(_client(_FakePigeonw()))
    types = health["types"]
    assert "turnstile" in types and "cf_clearance" in types
    assert health["ok"] is True and health["pigeonw_configured"] is True


def test_health_reports_pigeonw_unconfigured_without_key(monkeypatch):
    monkeypatch.delenv("SLIDEX_PIGEONW_KEY", raising=False)
    health = _health(_client())
    # 未配 key 不影响注册：类型在列，但 pigeonw_configured 如实报 false
    assert "turnstile" in health["types"] and "cf_clearance" in health["types"]
    assert health["pigeonw_configured"] is False


def test_default_client_is_built_from_env(monkeypatch):
    captured = {}

    class _Client:
        def __init__(self, api_key, base_url=DEFAULT_BASE_URL, **kwargs):
            captured.update(api_key=api_key, base_url=base_url, **kwargs)

        def solve(self, url, sitekey, **kwargs):
            return TurnstileSolution(token="tok", user_agent="UA")

    monkeypatch.setattr(service_handlers, "PigeonwClient", _Client)
    monkeypatch.setenv("SLIDEX_PIGEONW_KEY", "sk-test")
    monkeypatch.setenv("SLIDEX_PIGEONW_BASE", "https://solver.example")
    client = _client()
    response = client.post("/v1/solve", json=_TURNSTILE_BODY, headers=_AUTH)
    assert response.json()["code"] == codes.OK
    assert captured["api_key"] == "sk-test"
    assert captured["base_url"] == "https://solver.example"
    assert 0 < captured["timeout_s"] <= service_handlers._PIGEONW_DEFAULT_TIMEOUT_S
    assert _health(client)["pigeonw_configured"] is True


# ────────────────────── turnstile 成功信封 ──────────────────────


def test_turnstile_v1_success_passes_args_to_client():
    fake = _FakePigeonw(TurnstileSolution(
        token="0.tok", user_agent="Mozilla/5.0 solver", method="turnstile",
        elapsed_time=4.9,
    ))
    response = _client(fake).post("/v1/solve", json={
        **_TURNSTILE_BODY, "action": "checkin", "cdata": "cd-1",
        "proxy": {"host": "p.example", "port": 8080, "login": "u@x", "password": "p:/s"},
    }, headers=_AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["code"] == codes.OK and body["msg"] == "ok"
    assert body["data"] == {
        "result": "success",
        "token": "0.tok",
        "userAgent": "Mozilla/5.0 solver",
        "method": "turnstile",
        "elapsed_time": 4.9,
        # 同出口自检：实际用于解题的 proxy 原样透出（凭据按 URL 规则转义）
        "proxy": "http://u%40x:p%3A%2Fs@p.example:8080",
    }
    (call,) = fake.calls
    assert call["url"] == "https://example.com/profile"
    assert call["sitekey"] == "0x4AAAAAAAexample"
    assert call["kind"] == "turnstile"
    assert (call["action"], call["cdata"]) == ("checkin", "cd-1")
    assert call["proxy"] == "http://u%40x:p%3A%2Fs@p.example:8080"
    # 平台 timeout 与本地轮询预算同值，且都受服务硬预算约束
    assert call["task_timeout"] == int(call["timeout_s"])
    assert call["timeout_s"] <= service_handlers._pigeonw_budget_s()


def test_turnstile_v2_create_and_poll():
    fake = _FakePigeonw(TurnstileSolution(token="v2-token", user_agent="UA"))
    client = _client(fake)
    created = client.post("/v2/tasks/", json={
        "captchaType": "turnstile", "taskId": "task-1",
        "url": "https://example.com/profile", "sitekey": "0x4AAAAAAAexample",
    }, headers=_AUTH)
    assert created.status_code == 200 and created.json() == {"taskId": "task-1"}
    body = _poll(client, "task-1")
    assert body["status"] == "success"
    assert body["response"]["token"] == "v2-token"
    assert body["response"]["userAgent"] == "UA"
    assert _health(client)["done_24h"] == 1


def test_caller_timeout_caps_the_station_budget():
    fake = _FakePigeonw(TurnstileSolution(token="tok"))
    response = _client(fake).post("/v1/solve", json={
        **_TURNSTILE_BODY, "timeout": 30,
    }, headers=_AUTH)
    assert response.json()["code"] == codes.OK
    (call,) = fake.calls
    assert call["timeout_s"] == 30.0 and call["task_timeout"] == 30


def test_caller_timeout_never_exceeds_the_station_budget(monkeypatch):
    monkeypatch.setenv("SLIDEX_SOLVE_BUDGET", "60")  # 站内预算 = 60 - 20
    fake = _FakePigeonw(TurnstileSolution(token="tok"))
    _client(fake).post("/v1/solve", json={**_TURNSTILE_BODY, "timeout": 180}, headers=_AUTH)
    assert fake.calls[0]["timeout_s"] == service_handlers._pigeonw_budget_s()


@pytest.mark.parametrize("timeout", ["soon", -5, [30]])
def test_invalid_timeout_is_422(timeout):
    fake = _FakePigeonw(TurnstileSolution(token="tok"))
    response = _client(fake).post(
        "/v1/solve", json={**_TURNSTILE_BODY, "timeout": timeout}, headers=_AUTH
    )
    assert response.status_code == 422
    assert "timeout" in response.json()["error"]
    assert fake.calls == []


def test_turnstile_without_proxy_leaves_node_default_exit():
    fake = _FakePigeonw(TurnstileSolution(token="tok"))
    data = _client(fake).post(
        "/v1/solve", json=_TURNSTILE_BODY, headers=_AUTH
    ).json()["data"]
    assert "proxy" not in data  # 没传就不凭空造一个，调用方据此知道是节点默认出口
    assert fake.calls[0]["proxy"] == ""


def test_type_aliases_and_captcha_run_field_names():
    fake = _FakePigeonw(TurnstileSolution(token="tok"))
    client = _client(fake)
    response = client.post("/v1/solve", json={
        "type": "Turnstile-Token",
        "websiteURL": "https://example.com/login",
        "websiteKey": "0x4AAAAAAAother",
    }, headers=_AUTH)
    assert response.json()["code"] == codes.OK
    assert fake.calls[0]["url"] == "https://example.com/login"
    assert fake.calls[0]["sitekey"] == "0x4AAAAAAAother"
    created = client.post("/v2/tasks/", json={
        "captchaType": "CFClearance", "url": "https://example.com/",
    }, headers=_AUTH)
    assert created.status_code == 200


# ────────────────────── cf_clearance 成功信封 ──────────────────────


def test_cf_clearance_returns_cookie_user_agent_and_proxy():
    fake = _FakePigeonw(CfClearanceSolution(
        cookie_value="clr-1", user_agent="Mozilla/5.0 solver", elapsed_time=12.5,
    ))
    response = _client(fake).post("/v1/solve", json={
        "type": "cf_clearance", "url": "https://example.com/profile",
        "proxy": "http://user:pass@proxy.example:8080",
    }, headers=_AUTH)
    body = response.json()
    assert body["code"] == codes.OK
    assert body["data"] == {
        "result": "success",
        "cookies": {"cf_clearance": "clr-1"},
        "cf_clearance": "clr-1",
        "userAgent": "Mozilla/5.0 solver",
        "proxy": "http://user:pass@proxy.example:8080",
        "elapsed_time": 12.5,
    }
    (call,) = fake.calls
    assert call["kind"] == "cf_clearance" and call["sitekey"] == ""
    assert call["proxy"] == "http://user:pass@proxy.example:8080"


def test_cf_clearance_prefers_platform_reported_proxy():
    # 平台回传的 proxy（解题实际走的出口）优先于调用方入参
    fake = _FakePigeonw(CfClearanceSolution(
        cookie_value="clr-2", proxy="http://10.0.0.1:3128",
    ))
    data = _client(fake).post("/v1/solve", json={
        "type": "cf_clearance", "url": "https://example.com/",
        "proxy": {"host": "proxy.example", "port": 8080},
    }, headers=_AUTH).json()["data"]
    assert data["proxy"] == "http://10.0.0.1:3128"


def test_cf_clearance_needs_no_sitekey_but_needs_url():
    fake = _FakePigeonw(CfClearanceSolution(cookie_value="clr-3"))
    client = _client(fake)
    assert client.post("/v1/solve", json={
        "type": "cf_clearance", "url": "https://example.com/",
    }, headers=_AUTH).json()["code"] == codes.OK
    assert client.post("/v1/solve", json={"type": "cf_clearance"}, headers=_AUTH).status_code == 422


# ────────────────────── 参数错误：创建即 422 ──────────────────────


@pytest.mark.parametrize("patch", [
    {"sitekey": ""},
    {"sitekey": None},
    {"url": ""},
    {"url": "example.com/profile"},       # 裸域名不是 http(s) URL
    {"url": "ftp://example.com/profile"},
    {"proxy": {"host": "p.example", "port": "not-a-port"}},
    {"proxy": {"host": "", "port": 8080}},
])
def test_invalid_turnstile_args_are_422_at_create(patch):
    fake = _FakePigeonw(TurnstileSolution(token="tok"))
    client = _client(fake)
    body = {**_TURNSTILE_BODY, **patch}  # None 即 JSON null，服务端按缺省处理
    v1 = client.post("/v1/solve", json=body, headers=_AUTH)
    assert v1.status_code == 422 and v1.json()["code"] == codes.INVALID_REQUEST
    v2 = client.post("/v2/tasks/", json={**body, "captchaType": "turnstile"}, headers=_AUTH)
    assert v2.status_code == 422
    assert fake.calls == []  # 参数错误不建任务，白鸽额度一次都不碰
    health = _health(client)
    assert health["caller_error_24h"] == 2 and health["fail_24h"] == 0


# ────────────────────── 白鸽异常 → 失败信封 ──────────────────────


@pytest.mark.parametrize("exc,kind,retryable,code", [
    (PigeonwTimeoutError("not solved in 150s"), "pigeonw_timeout", True, codes.SOLVE_TIMEOUT),
    (PigeonwSolveError("Workers could not solve the Captcha",
                       error_code="ERROR_CAPTCHA_UNSOLVABLE"),
     "pigeonw_unsolvable", True, codes.SOLVE_FAILED),
    (PigeonwError("HTTP 401 from /turnstile", error_code="HTTP_401"),
     "pigeonw_not_configured", False, codes.SOLVE_FAILED),
    (PigeonwError("HTTP 402 from /turnstile", error_code="HTTP_402"),
     "pigeonw_http_error", False, codes.SOLVE_FAILED),
    (PigeonwError("HTTP 403 from /turnstile", error_code="HTTP_403"),
     "pigeonw_http_error", False, codes.SOLVE_FAILED),
    (PigeonwError("HTTP 429 from /turnstile", error_code="HTTP_429"),
     "pigeonw_http_error", True, codes.SOLVE_FAILED),
    (PigeonwError("HTTP 503 from /turnstile", error_code="HTTP_503"),
     "pigeonw_http_error", True, codes.SOLVE_FAILED),
    (PigeonwError("network error calling /turnstile"),
     "pigeonw_http_error", True, codes.SOLVE_FAILED),
    (PigeonwError("solver returned no token", error_code="EMPTY_SOLUTION"),
     "pigeonw_http_error", True, codes.SOLVE_FAILED),
])
def test_pigeonw_error_taxonomy(exc, kind, retryable, code):
    response = _client(_FakePigeonw(exc=exc)).post(
        "/v1/solve", json=_TURNSTILE_BODY, headers=_AUTH
    )
    # 求解失败仍是 HTTP 200——客户端读 body 里的业务码
    assert response.status_code == 200
    data = response.json()["data"]
    assert response.json()["code"] == code
    assert (data["kind"], data["retryable"]) == (kind, retryable)


def test_solve_failures_count_as_fail_not_caller_error():
    client = _client(_FakePigeonw(exc=PigeonwTimeoutError("not solved in 150s")))
    for _ in range(2):
        client.post("/v1/solve", json=_TURNSTILE_BODY, headers=_AUTH)
    health = _health(client)
    assert (health["fail_24h"], health["caller_error_24h"]) == (2, 0)


def test_v2_fail_envelope_carries_platform_error_code():
    client = _client(_FakePigeonw(exc=PigeonwSolveError(
        "target has a Cloudflare pre-challenge", error_code="ERROR_PROXY_REQUIRED",
    )))
    task_id = client.post("/v2/tasks/", json={
        "captchaType": "turnstile", **{k: v for k, v in _TURNSTILE_BODY.items() if k != "type"},
    }, headers=_AUTH).json()["taskId"]
    body = _poll(client, task_id)
    assert body["status"] == "fail"
    assert body["error"].startswith("pigeonw_unsolvable: ERROR_PROXY_REQUIRED:")
    assert body["code"] == codes.SOLVE_FAILED


def test_empty_solution_objects_are_rejected():
    fake = _FakePigeonw(TurnstileSolution(token=""))
    body = _client(fake).post("/v1/solve", json=_TURNSTILE_BODY, headers=_AUTH).json()
    data = body["data"]
    assert data["kind"] == "pigeonw_http_error" and data["retryable"] is True
    assert body["msg"].startswith("EMPTY_SOLUTION")


def test_missing_station_key_is_deterministic_failure(monkeypatch):
    monkeypatch.delenv("SLIDEX_PIGEONW_KEY", raising=False)
    client = _client()
    v1 = client.post("/v1/solve", json=_TURNSTILE_BODY, headers=_AUTH).json()
    assert v1["code"] == codes.SOLVE_FAILED
    assert v1["data"]["kind"] == "pigeonw_not_configured"
    assert v1["data"]["retryable"] is False
    task_id = client.post("/v2/tasks/", json={
        "captchaType": "turnstile", **{k: v for k, v in _TURNSTILE_BODY.items() if k != "type"},
    }, headers=_AUTH).json()["taskId"]
    assert _poll(client, task_id)["error"].startswith("pigeonw_not_configured:")


# ────────────────────── 并发模型与预算 ──────────────────────


def test_blocking_client_does_not_stall_the_event_loop():
    fake = _FakePigeonw(TurnstileSolution(token="slow"), delay=1.0)
    client = _client(fake)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, "/v1/solve", json=_TURNSTILE_BODY, headers=_AUTH)
        for _ in range(50):  # 等 solve 真正进入阻塞的工作线程
            if fake.calls:
                break
            time.sleep(0.02)
        assert fake.calls, "solve never reached the client"
        started = time.perf_counter()
        assert client.get("/health").status_code == 200
        health_latency = time.perf_counter() - started
        assert pending.result().json()["code"] == codes.OK
    # 若 client.solve 跑在事件循环线程上，/health 会被阻塞 ≥1s
    assert health_latency < 0.7, f"event loop stalled for {health_latency:.2f}s"


def test_budget_is_capped_by_service_hard_budget(monkeypatch):
    monkeypatch.setenv("SLIDEX_SOLVE_BUDGET", "60")
    monkeypatch.setenv("SLIDEX_PIGEONW_TIMEOUT", "150")
    budget = service_handlers._pigeonw_budget_s()
    assert budget == 60 - service_handlers._PIGEONW_BUDGET_MARGIN_S
    monkeypatch.setenv("SLIDEX_PIGEONW_TIMEOUT", "30")
    assert service_handlers._pigeonw_budget_s() == 30.0
    monkeypatch.delenv("SLIDEX_PIGEONW_TIMEOUT")
    monkeypatch.delenv("SLIDEX_SOLVE_BUDGET")
    assert service_handlers._pigeonw_budget_s() == service_handlers._PIGEONW_DEFAULT_TIMEOUT_S


# ────────────────────── 组合计费 / 平台 timeout 钳制 / socks 拒绝 ──────────────────────


def test_turnstile_combined_response_surfaces_clearance_and_user_agent():
    """组合计费（整页 CF 前置 clearance）：snake UA + clearance cookie 进信封。

    官方文档：组合成功「同时返回 token、cf_clearance 和 user_agent」——此前
    UA 恒空、cookie 被丢，调用方无法满足同出口铁律。
    """
    fake = _FakePigeonw(TurnstileSolution(
        token="0.combo", user_agent="Mozilla/5.0 combo", cf_clearance="clr-7",
        billing_units=2,
    ))
    data = _client(fake).post("/v1/solve", json=_TURNSTILE_BODY, headers=_AUTH).json()["data"]
    assert data["token"] == "0.combo"
    assert data["userAgent"] == "Mozilla/5.0 combo"
    assert data["cf_clearance"] == "clr-7"


def test_turnstile_plain_response_has_no_clearance_key():
    """普通响应信封不含 cf_clearance 键（只增不改：无值不占位）。"""
    fake = _FakePigeonw(TurnstileSolution(token="0.plain", user_agent="UA"))
    data = _client(fake).post("/v1/solve", json=_TURNSTILE_BODY, headers=_AUTH).json()["data"]
    assert "cf_clearance" not in data


def test_task_timeout_clamped_to_platform_range(monkeypatch):
    """平台任务级 timeout 合法带 10–180s：越界预算先钳制再透传。"""
    monkeypatch.setenv("SLIDEX_SOLVE_BUDGET", "300")
    monkeypatch.setenv("SLIDEX_PIGEONW_TIMEOUT", "300")
    assert service_handlers._pigeonw_task_timeout_s(
        service_handlers._pigeonw_budget_s()
    ) == service_handlers._PIGEONW_TASK_TIMEOUT_MAX_S
    monkeypatch.setenv("SLIDEX_PIGEONW_TIMEOUT", "5")
    assert service_handlers._pigeonw_task_timeout_s(
        service_handlers._pigeonw_budget_s()
    ) == service_handlers._PIGEONW_TASK_TIMEOUT_MIN_S
    monkeypatch.delenv("SLIDEX_SOLVE_BUDGET")
    monkeypatch.delenv("SLIDEX_PIGEONW_TIMEOUT")
    # 默认预算（150）在合法带内，钳制恒等——本地预算与平台 timeout 同值语义不变
    assert service_handlers._pigeonw_task_timeout_s(
        service_handlers._pigeonw_budget_s()
    ) == int(service_handlers._PIGEONW_DEFAULT_TIMEOUT_S)


def test_client_receives_clamped_task_timeout(monkeypatch):
    """caller timeout=5 → 站内预算 5s（wait_for 先放弃），平台任务 timeout 钳到 10s。"""
    fake = _FakePigeonw(TurnstileSolution(token="tok", user_agent="UA"))
    response = _client(fake).post("/v1/solve", json={
        **_TURNSTILE_BODY, "timeout": 5,
    }, headers=_AUTH)
    assert response.json()["code"] == codes.OK
    (call,) = fake.calls
    assert call["timeout_s"] == 5.0
    assert call["task_timeout"] == service_handlers._PIGEONW_TASK_TIMEOUT_MIN_S


@pytest.mark.parametrize("proxy", [
    "socks5://u:p@10.0.0.1:1080",
    {"host": "10.0.0.1", "port": 1080, "type": "socks5"},
    {"host": "10.0.0.1", "port": 1080, "type": "socks5h"},
])
def test_cf_clearance_rejects_socks_proxy_at_create(proxy):
    """平台不支持 socks5 clearance（官方文档）：创建即 422，不建任务不扣额度。"""
    fake = _FakePigeonw(CfClearanceSolution(cookie_value="clr"))
    client = _client(fake)
    body = {"type": "cf_clearance", "url": "https://example.com/", "proxy": proxy}
    v1 = client.post("/v1/solve", json=body, headers=_AUTH)
    assert v1.status_code == 422 and v1.json()["code"] == codes.INVALID_REQUEST
    assert "socks5" in v1.json()["msg"]
    v2 = client.post("/v2/tasks/", json={**body, "captchaType": "cf_clearance"}, headers=_AUTH)
    assert v2.status_code == 422
    assert fake.calls == []
    health = _health(client)
    assert health["caller_error_24h"] == 2 and health["fail_24h"] == 0


def test_cf_clearance_accepts_http_proxy():
    """http(s) 代理不受 socks 拒绝影响（回归防线）。"""
    fake = _FakePigeonw(CfClearanceSolution(cookie_value="clr-http", proxy="http://10.0.0.1:3128"))
    response = _client(fake).post("/v1/solve", json={
        "type": "cf_clearance", "url": "https://example.com/",
        "proxy": "http://u:p@10.0.0.1:3128",
    }, headers=_AUTH)
    assert response.status_code == 200 and response.json()["code"] == codes.OK
    (call,) = fake.calls
    assert call["proxy"] == "http://u:p@10.0.0.1:3128"
