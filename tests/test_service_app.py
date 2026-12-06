"""打码站 HTTP 接口 — 路由/鉴权/错误语义/两套协议。

全部依赖注入：假 solver 同步返回，不碰浏览器、不发网络。断言重点是对外
契约——``{code,msg,data}`` 信封、四件套形状、:1000: 判据对应的成功/失败码、
captcha.run 兼容的 ``/v2/tasks`` 三段状态、以及 401/422/429 的 HTTP 语义。
"""

import asyncio
import os
import time

import pytest
from fastapi.testclient import TestClient

from slidex.px.models import PxPressResult

# service.app 在 import 时构造 ASGI app；测试收集阶段显式配置测试 key，
# 避免 fail-closed 被误当成测试环境的开放模式许可。
os.environ.setdefault("SLIDEX_CAPTCHA_KEYS", "test-import-only-key")
from slidex.service.app import create_app

_PASS_TOKENS = {
    "px3": "1:a:1000:abcdef::",
    "pxde": "{}",
    "pxvid": "vid-1",
    "pxcts": "cts-1",
}


class _FakePxSolver:
    def __init__(self, result=None, *, exc=None):
        self.result = result or PxPressResult(True, tokens=dict(_PASS_TOKENS))
        self.exc = exc
        self.requests = []

    async def solve(self, request):
        self.requests.append(request)
        if self.exc is not None:
            raise self.exc
        return self.result


class _FakeGeeTestSolver:
    def __init__(self, *, success=True, cookies=None, exc=None):
        self.success = success
        self.cookies = cookies if cookies is not None else {"x5sec": "ok"}
        self.exc = exc

    async def solve(self, url):
        if self.exc is not None:
            raise self.exc
        return self.success, self.cookies


def _client(solver=None, *, keys=("secret",), geetest_factory=None, slider_cdp_factory=None):
    app = create_app(
        keys=list(keys) if keys is not None else None,
        solver=solver or _FakePxSolver(),
        geetest_solver_factory=geetest_factory,
        slider_cdp_solver_factory=slider_cdp_factory,
    )
    return TestClient(app)


_PX_BODY = {
    "type": "px_press",
    "appId": "PXzC5j78di",
    "challengeUrl": "https://iframe.hsprotect.net/challenge",
    "websiteURL": "https://signup.live.com/",
    "country": "US",
}


# ────────────────────── 鉴权 ──────────────────────


def test_missing_key_is_401():
    client = _client()
    response = client.post("/v1/solve", json=_PX_BODY)
    assert response.status_code == 401
    body = response.json()
    assert body["code"] == 401
    assert body["data"]["kind"] == "unauthorized"


def test_wrong_key_is_401():
    client = _client()
    response = client.post(
        "/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer nope"}
    )
    assert response.status_code == 401


def test_bearer_and_api_key_both_work():
    client = _client()
    r1 = client.post(
        "/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"}
    )
    r2 = client.post("/v1/solve", json=_PX_BODY, headers={"X-Api-Key": "secret"})
    assert r1.status_code == 200 and r1.json()["code"] == 0
    assert r2.status_code == 200 and r2.json()["code"] == 0


def test_open_mode_when_no_keys(monkeypatch):
    monkeypatch.delenv("SLIDEX_CAPTCHA_KEYS", raising=False)
    monkeypatch.delenv("CAPTCHA_RUN_KEY", raising=False)
    monkeypatch.setenv("SLIDEX_ALLOW_OPEN", "1")
    client = _client(keys=None)
    response = client.post("/v1/solve", json=_PX_BODY)
    assert response.status_code == 200


# ────────────────────── /v1/solve ──────────────────────


def test_px_press_success_returns_quadruple():
    client = _client()
    response = client.post(
        "/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0 and body["msg"] == "ok"
    assert body["data"] == _PASS_TOKENS


def test_request_fields_reach_solver():
    solver = _FakePxSolver()
    client = _client(solver)
    client.post(
        "/v1/solve",
        json={
            **_PX_BODY,
            "uaid": "u1",
            "uuid": "uu1",
            "vid": "v1",
            "proxy": {"host": "1.2.3.4", "port": 8000, "login": "a", "password": "b"},
        },
        headers={"Authorization": "Bearer secret"},
    )
    request = solver.requests[0]
    assert request.app_id == "PXzC5j78di"
    assert request.mode == "press"
    assert (request.uaid, request.uuid, request.vid) == ("u1", "uu1", "v1")
    assert request.proxy == {"host": "1.2.3.4", "port": 8000, "login": "a", "password": "b"}


def test_type_aliases_resolve_to_same_handler():
    solver = _FakePxSolver()
    client = _client(solver)
    for type_name in ("PxCaptcha2", "px-press", "press"):
        response = client.post(
            "/v1/solve",
            json={"type": type_name, "appId": "a", "challengeUrl": "https://iframe.hsprotect.net/c"},
            headers={"Authorization": "Bearer secret"},
        )
        assert response.status_code == 200, (type_name, response.text)


def test_pxcaptcha2_with_only_website_url_infers_silent():
    """调用方 silent 回退的形状：captchaType=PxCaptcha2 + 只有 websiteURL。

    线上实测过这个 422：按类型名硬判 press 会把 silent 回退直接打死。
    """
    solver = _FakePxSolver()
    client = _client(solver)
    response = client.post(
        "/v1/solve",
        json={"type": "PxCaptcha2", "appId": "a", "websiteURL": "https://signup.live.com/"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 200, response.text
    assert solver.requests[0].mode == "silent"


def test_pxcaptcha2_with_both_urls_stays_press():
    solver = _FakePxSolver()
    client = _client(solver)
    client.post(
        "/v1/solve",
        json={
            "type": "PxCaptcha2",
            "appId": "a",
            "websiteURL": "https://signup.live.com/",
            "challengeUrl": "https://iframe.hsprotect.net/c",
        },
        headers={"Authorization": "Bearer secret"},
    )
    assert solver.requests[0].mode == "press"


def test_pxcaptcha2_without_any_url_is_422():
    client = _client()
    response = client.post(
        "/v1/solve",
        json={"type": "PxCaptcha2", "appId": "a"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 422
    assert response.json()["data"]["kind"] == "invalid_request"


def test_v2_silent_variant_accepts_website_url_only():
    """v2 协议同样要容忍 PxCaptcha2 + 仅 websiteURL（press 失败后的回退）。"""
    solver = _FakePxSolver()
    client = _client(solver)
    response = client.post(
        "/v2/tasks/",
        json={"captchaType": "PxCaptcha2", "appId": "a", "websiteURL": "https://signup.live.com/"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["taskId"]
    assert solver.requests[0].mode == "silent"


def test_missing_type_is_422():
    client = _client()
    response = client.post(
        "/v1/solve", json={"appId": "a"}, headers={"Authorization": "Bearer secret"}
    )
    assert response.status_code == 422
    assert response.json()["code"] == 422


def test_missing_app_id_is_422():
    client = _client()
    response = client.post(
        "/v1/solve",
        json={"type": "px_press", "challengeUrl": "https://iframe.hsprotect.net/c"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 422
    assert response.json()["data"]["kind"] == "invalid_request"


def test_failure_envelope_carries_error_key():
    """需求单 §3.1：创建失败是 4xx/5xx + {"error": "..."}。"""
    client = _client()
    response = client.post(
        "/v2/tasks/",
        json={"captchaType": "PxCaptcha2", "websiteURL": "https://signup.live.com/"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "appId is required"
    assert body["msg"] == body["error"]
    assert body["code"] == 422


def test_unsupported_type_is_400():
    client = _client()
    response = client.post(
        "/v1/solve",
        json={"type": "recaptcha_v9"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 400
    assert response.json()["code"] == 400
    assert response.json()["data"]["kind"] == "unsupported_type"


def test_non_json_body_is_422():
    client = _client()
    response = client.post(
        "/v1/solve",
        content=b"not json",
        headers={"Authorization": "Bearer secret", "Content-Type": "application/json"},
    )
    assert response.status_code == 422


def test_solve_failure_is_http_200_with_business_code():
    blocked = PxPressResult(
        False,
        error_kind="px_token_blocked",
        error="px3 lacks :1000:",
        retryable=False,
    )
    client = _client(_FakePxSolver(blocked))
    response = client.post(
        "/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 1003
    assert body["data"]["kind"] == "px_token_blocked"
    assert body["data"]["retryable"] is False


def test_solve_timeout_maps_to_1002():
    timed_out = PxPressResult(
        False, error_kind="px_token_timeout", error="no pass token", retryable=True
    )
    client = _client(_FakePxSolver(timed_out))
    body = client.post(
        "/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["code"] == 1002
    assert body["data"]["retryable"] is True


def test_load_failure_maps_to_1005_not_1002():
    """连不上挑战页 → 1005，与「页面加载了但没出 token」的 1002 分开。

    1002 告诉调用方换 IP / 降风控；1005 告诉它先查代理链路，两者处置不同。
    """
    for kind in ("challenge_load_failed", "challenge_load_timeout"):
        failed = PxPressResult(
            False, error_kind=kind, error="challenge page unreachable", retryable=True
        )
        client = _client(_FakePxSolver(failed))
        body = client.post(
            "/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"}
        ).json()
        assert body["code"] == 1005, kind
        assert body["data"]["kind"] == kind
        assert body["data"]["retryable"] is True


def test_proxy_auth_407_maps_to_1006_not_1001():
    """代理要认证（407）→ 1006，与页面层 403/5xx 的 1001 分开。

    407 是代理配置坏了（改代理密码），403/404 是被拦或配置错，5xx 可重试——
    处置方向不同，数字码层面就要能区分。
    """
    failed = PxPressResult(
        False, error_kind="challenge_proxy_auth",
        error="proxy requires authentication (407)", retryable=False,
    )
    client = _client(_FakePxSolver(failed))
    body = client.post(
        "/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["code"] == 1006
    assert body["data"]["kind"] == "challenge_proxy_auth"
    assert body["data"]["retryable"] is False


def test_solver_busy_is_http_429():
    busy = PxPressResult(
        False, error_kind="solver_busy", error="slots exhausted", retryable=True
    )
    client = _client(_FakePxSolver(busy))
    response = client.post(
        "/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"}
    )
    assert response.status_code == 429
    assert response.json()["code"] == 1004


def test_solver_exception_is_internal_envelope():
    client = _client(_FakePxSolver(exc=RuntimeError("kaboom")))
    response = client.post(
        "/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"}
    )
    assert response.status_code == 500
    body = response.json()
    assert body["code"] == 500
    assert body["data"]["kind"] == "solver_internal_error"
    assert body["data"]["retryable"] is True


# ────────────────────── /health ──────────────────────


def test_health_shape_and_types():
    client = _client()
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["active_tasks"] == 0
    assert body["done_24h"] == 0
    assert body["fail_24h"] == 0
    assert "px_press" in body["types"]
    assert "geetest_v3" in body["types"]
    assert "slider_cdp" in body["types"]


# ────────────────────── slider_cdp（CDP 附着求解） ──────────────────────


class _FakeCdpSolver:
    def __init__(self, *, success=True, cookies=None, exc=None):
        self.success = success
        self.cookies = cookies if cookies is not None else {"x5sec": "ok"}
        self.exc = exc
        self.calls = []

    async def solve_on_existing_page(self, cdp_endpoint, page_url="", attach_url_match=""):
        self.calls.append((cdp_endpoint, page_url, attach_url_match))
        if self.exc is not None:
            raise self.exc
        return self.success, self.cookies


# ────────────────────── /v2/tasks（captcha.run 兼容） ──────────────────────


_CDP_BODY = {
    "type": "slider_cdp",
    "cdpEndpoint": "ws://10.144.144.100:19222",
    "attachUrlMatch": "chat.z.ai",
}


def _cdp_client(fake, *, allowlist: str = "10.144.144.100:19222"):
    # 测试默认给一把合法白名单（stub handler 不连真浏览器）；allowlist 参数覆盖
    # 时为该用例单独配置。共享 3 个 CDP 测试都默认可用同一把。
    os.environ["SLIDEX_CDP_ALLOWED_ENDPOINTS"] = allowlist
    return _client(slider_cdp_factory=lambda: fake)


def test_slider_cdp_success_envelope():
    fake = _FakeCdpSolver()
    body = _cdp_client(fake).post(
        "/v1/solve", json=_CDP_BODY, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["code"] == 0
    assert body["data"]["result"] == "success"
    # 透传：endpoint + attach 串到 solver，导航 URL 留空
    assert fake.calls == [(_CDP_BODY["cdpEndpoint"], "", "chat.z.ai")]


def test_slider_cdp_navigation_mode_passes_page_url():
    fake = _FakeCdpSolver()
    payload = {"type": "slider_cdp", "cdpEndpoint": "ws://10.144.144.100:19222", "pageUrl": "https://chat.z.ai/"}
    body = _cdp_client(fake).post(
        "/v1/solve", json=payload, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["code"] == 0
    assert fake.calls == [("ws://10.144.144.100:19222", "https://chat.z.ai/", "")]


def test_slider_cdp_missing_endpoint_is_422():
    response = _cdp_client(_FakeCdpSolver()).post(
        "/v1/solve", json={"type": "slider_cdp", "pageUrl": "https://x/"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 422
    assert response.json()["data"]["kind"] == "invalid_request"


def test_slider_cdp_without_target_is_422():
    response = _cdp_client(_FakeCdpSolver()).post(
        "/v1/solve", json={"type": "slider_cdp", "cdpEndpoint": "ws://10.144.144.100:19222"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 422


def test_slider_cdp_failure_is_business_code():
    fake = _FakeCdpSolver(success=False, cookies=None)
    body = _cdp_client(fake).post(
        "/v1/solve", json=_CDP_BODY, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["code"] == 1001
    assert body["data"]["kind"] == "slider_cdp_failed"
    assert body["data"]["retryable"] is True


def test_slider_cdp_exception_maps_to_retryable():
    fake = _FakeCdpSolver(exc=RuntimeError("connect refused"))
    body = _cdp_client(fake).post(
        "/v1/solve", json=_CDP_BODY, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["code"] == 1001


def test_slider_cdp_cookies_str_rejected_with_attach_match():
    """0.14.3 review：附着模式不注 cookie，cookiesStr+attachUrlMatch 必须显式拒绝，
    不能收下后静默忽略误导调用方。"""
    body = dict(_CDP_BODY, cookiesStr="unb=123")
    response = _cdp_client(_FakeCdpSolver()).post(
        "/v1/solve", json=body, headers={"Authorization": "Bearer secret"}
    )
    assert response.status_code == 422
    assert "cookiesStr" in response.json()["msg"]


def test_slider_cdp_cookies_str_ok_with_page_url():
    """导航模式（新开标签）注入 cookie 是合法路径。"""
    fake = _FakeCdpSolver()
    payload = {"type": "slider_cdp", "cdpEndpoint": "ws://10.144.144.100:19222",
               "pageUrl": "https://chat.z.ai/", "cookiesStr": "unb=123"}
    body = _cdp_client(fake).post(
        "/v1/solve", json=payload, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["code"] == 0


def test_slider_cdp_caller_id_passed_to_factory():
    """0.14.3 review：callerId 透传到 solver 工厂，日志/遥测可归因调用方。"""
    made = {}

    def _factory():
        made["called"] = True
        return _FakeCdpSolver()

    body = dict(_CDP_BODY, callerId="zai-register")
    result = _client(slider_cdp_factory=_factory).post(
        "/v1/solve", json=body, headers={"Authorization": "Bearer secret"}
    )
    assert result.status_code == 200
    assert made["called"]



def _wait_status(client, task_id, headers, *, want=("success", "fail"), timeout=3.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.get(f"/v2/tasks/{task_id}", headers=headers).json()
        if last.get("status") in want:
            return last
        time.sleep(0.02)
    return last


def test_v2_create_then_success():
    client = _client()
    headers = {"Authorization": "Bearer secret"}
    created = client.post(
        "/v2/tasks/",
        json={
            "captchaType": "press",
            "appId": "PXzC5j78di",
            "challengeUrl": "https://iframe.hsprotect.net/challenge",
            "websiteURL": "https://signup.live.com/",
        },
        headers=headers,
    )
    assert created.status_code == 200
    task_id = created.json()["taskId"]
    assert task_id

    final = _wait_status(client, task_id, headers)
    assert final["status"] == "success"
    assert final["response"] == _PASS_TOKENS


def test_v2_failure_reports_error():
    blocked = PxPressResult(
        False, error_kind="px_token_blocked", error="no :1000:", retryable=False
    )
    client = _client(_FakePxSolver(blocked))
    headers = {"Authorization": "Bearer secret"}
    task_id = client.post(
        "/v2/tasks/",
        json={
            "captchaType": "press",
            "appId": "a",
            "challengeUrl": "https://iframe.hsprotect.net/c",
        },
        headers=headers,
    ).json()["taskId"]

    final = _wait_status(client, task_id, headers)
    assert final["status"] == "fail"
    assert "px_token_blocked" in final["error"]


def test_v2_task_id_is_idempotent():
    solver = _FakePxSolver()
    client = _client(solver)
    headers = {"Authorization": "Bearer secret"}
    payload = {
        "captchaType": "press",
        "taskId": "my-task-1",
        "appId": "a",
        "challengeUrl": "https://iframe.hsprotect.net/c",
    }
    first = client.post("/v2/tasks/", json=payload, headers=headers)
    second = client.post("/v2/tasks/", json=payload, headers=headers)
    assert first.json()["taskId"] == "my-task-1"
    assert second.json()["taskId"] == "my-task-1"
    assert len(solver.requests) == 1


def test_v2_invalid_params_rejected_at_creation():
    client = _client()
    response = client.post(
        "/v2/tasks/",
        json={"captchaType": "press"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 422


def test_v2_caller_errors_counted_symmetric_with_v1():
    """v2 create_task 的调用方错误与 /v1/solve 同规则单列（review F4）：
    401 / 缺 captchaType / 未知 type / validate 422 都进 caller_error_24h，
    不进 fail_24h。"""
    client = _client()
    good = {"Authorization": "Bearer secret"}
    client.post("/v2/tasks/", json={"captchaType": "px_press"}, headers=good)  # validate 422
    client.post("/v2/tasks/", json={}, headers=good)                          # 缺 captchaType
    client.post("/v2/tasks/", json={"captchaType": "nope"}, headers=good)     # 未知 type
    client.post("/v2/tasks/", json={"captchaType": "px_press"},
                headers={"Authorization": "Bearer wrong"})                   # 401
    body = client.get("/health").json()
    assert body["fail_24h"] == 0
    assert body["caller_error_24h"] == 4


def test_v2_unsupported_type_is_400():
    client = _client()
    response = client.post(
        "/v2/tasks/",
        json={"captchaType": "unknown_v1"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 400


def test_v2_poll_requires_auth():
    client = _client()
    response = client.get("/v2/tasks/whatever")
    assert response.status_code == 401
    assert response.json()["status"] == "fail"


def test_v2_unknown_task_is_404():
    client = _client()
    response = client.get(
        "/v2/tasks/nope", headers={"Authorization": "Bearer secret"}
    )
    assert response.status_code == 404
    assert response.json()["status"] == "fail"


def test_v2_missing_captcha_type_is_422():
    client = _client()
    response = client.post(
        "/v2/tasks/", json={}, headers={"Authorization": "Bearer secret"}
    )
    assert response.status_code == 422


def test_health_counts_finished_tasks():
    client = _client()
    headers = {"Authorization": "Bearer secret"}
    task_id = client.post(
        "/v2/tasks/",
        json={
            "captchaType": "press",
            "appId": "a",
            "challengeUrl": "https://iframe.hsprotect.net/c",
        },
        headers=headers,
    ).json()["taskId"]
    _wait_status(client, task_id, headers)
    body = client.get("/health").json()
    assert body["done_24h"] == 1
    assert body["fail_24h"] == 0


def test_health_counts_v1_solve_outcomes():
    """线上发现的洞：/v1/solve 成败不进计数 → fail_24h 恒 0，看板骗人。"""
    client = _client()
    headers = {"Authorization": "Bearer secret"}
    client.post("/v1/solve", json=_PX_BODY, headers=headers)
    ok = client.get("/health").json()
    assert ok["done_24h"] == 1

    solver = _FakePxSolver(result=PxPressResult(False, error_kind="px_token_timeout"))
    failing = _client(solver)
    failing.post("/v1/solve", json=_PX_BODY, headers=headers)
    bad = failing.get("/health").json()
    assert bad["fail_24h"] == 1


def test_caller_errors_not_counted_as_solve_failures():
    """2026-11-16 线上教训：重启冒烟把 7 个 401/422 计成 fail_24h，
    done=6 fail=6 看起来像全挂——调用方错误必须单列，不污染求解看板。"""
    client = _client()
    # 401：错误 key
    client.post("/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer wrong"})
    # 422：body 不是合法 JSON 对象
    client.post(
        "/v1/solve",
        content=b"not-json",
        headers={**{"Authorization": "Bearer secret",
                    "Content-Type": "application/json"}},
    )
    body = client.get("/health").json()
    assert body["fail_24h"] == 0
    assert body["caller_error_24h"] == 2
    assert body["done_24h"] == 0


def test_bad_request_type_is_caller_error_not_solve_failure():
    """type 缺失 / unsupported_type 也是调用方错误（4xx 类）。"""
    client = _client()
    headers = {"Authorization": "Bearer secret"}
    client.post("/v1/solve", json={"type": ""}, headers=headers)
    client.post(
        "/v1/solve", json={"type": "no_such_type"}, headers=headers,
    )
    body = client.get("/health").json()
    assert body["fail_24h"] == 0
    assert body["caller_error_24h"] == 2


def test_solver_failure_still_counts_after_caller_error_split():
    """分流不吞真失败：求解器失败仍进 fail_24h。"""
    solver = _FakePxSolver(result=PxPressResult(False, error_kind="px_token_timeout"))
    client = _client(solver)
    client.post("/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"})
    body = client.get("/health").json()
    assert body["fail_24h"] == 1
    assert body["caller_error_24h"] == 0


def test_handler_validation_422_is_caller_error():
    """handler.solve 内抛的参数类 422（bad_request→kind=invalid_request）
    也必须计入 caller_error_24h——review F1：白名单曾写成 "bad_request"
    （不存在的 kind），导致缺 appId / 缺 websiteURL 落进 fail_24h。"""
    client = _client()
    headers = {"Authorization": "Bearer secret"}
    # px_press 缺 appId：PxPressRequest.from_payload 抛 PxRequestError
    # → HandlerFailure.bad_request(422, kind=invalid_request)
    client.post(
        "/v1/solve",
        json={"type": "px_press", "challengeUrl": "https://x.example/",
              "websiteURL": "https://y.example/"},
        headers=headers,
    )
    # geetest_v3 缺 websiteURL
    client.post("/v1/solve", json={"type": "geetest_v3"}, headers=headers)
    body = client.get("/health").json()
    assert body["fail_24h"] == 0
    assert body["caller_error_24h"] == 2


# ────────────────────── geetest_v3 兼容 ──────────────────────


def test_geetest_v3_returns_cookies():
    factory = lambda proxy_url: _FakeGeeTestSolver(cookies={"x5sec": "token"})
    client = _client(geetest_factory=factory)
    response = client.post(
        "/v1/solve",
        json={"type": "geetest_v3", "websiteURL": "https://example.com/login"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 200
    assert response.json()["data"] == {"result": "success", "cookies": {"x5sec": "token"}}


def test_geetest_v3_proxy_url_built_and_forwarded():
    seen = {}

    def factory(proxy_url):
        seen["proxy"] = proxy_url
        return _FakeGeeTestSolver()

    client = _client(geetest_factory=factory)
    client.post(
        "/v1/solve",
        json={
            "type": "geetest_v3",
            "websiteURL": "https://example.com/login",
            "proxy": {"host": "1.2.3.4", "port": 8000, "login": "a", "password": "b"},
        },
        headers={"Authorization": "Bearer secret"},
    )
    assert seen["proxy"] == "http://a:b@1.2.3.4:8000"


def test_geetest_v3_requires_website_url():
    client = _client(geetest_factory=lambda proxy: _FakeGeeTestSolver())
    response = client.post(
        "/v1/solve", json={"type": "geetest_v3"}, headers={"Authorization": "Bearer secret"}
    )
    assert response.status_code == 422


def test_geetest_v3_failure_is_retryable_failure():
    client = _client(geetest_factory=lambda proxy: _FakeGeeTestSolver(success=False))
    body = client.post(
        "/v1/solve",
        json={"type": "geetest_v3", "websiteURL": "https://example.com/login"},
        headers={"Authorization": "Bearer secret"},
    ).json()
    assert body["code"] == 1001
    assert body["data"]["retryable"] is True


def test_geetest_v3_solver_error_is_retryable_failure():
    client = _client(
        geetest_factory=lambda proxy: _FakeGeeTestSolver(exc=RuntimeError("boom"))
    )
    body = client.post(
        "/v1/solve",
        json={"type": "geetest_v3", "websiteURL": "https://example.com/login"},
        headers={"Authorization": "Bearer secret"},
    ).json()
    assert body["code"] == 1001
    assert body["data"]["kind"] == "geetest_solver_error"


# ────────────────────── 线上 review：确定性输入必须 4xx，不能变可重试 ──────────────────────


def test_bare_hostname_website_url_is_422():
    """裸域名在 Chromium 里必失败；必须创建时 422，别让调用方重试到超时。"""
    client = _client()
    response = client.post(
        "/v1/solve",
        json={"type": "px_press", "appId": "PXzC5j78di", "websiteURL": "signup.live.com"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["data"]["retryable"] is False
    assert "websiteURL" in body["error"]


def test_non_http_challenge_url_is_422():
    client = _client()
    response = client.post(
        "/v1/solve",
        json={"type": "px_press", "appId": "PXzC5j78di", "challengeUrl": "ftp://x/y"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 422
    assert "challengeUrl" in response.json()["error"]


def test_invalid_timezone_is_422():
    client = _client()
    response = client.post(
        "/v1/solve",
        json={**_PX_BODY, "timezone": "Not/AZone"},
        headers={"Authorization": "Bearer secret"},
    )
    assert response.status_code == 422
    assert "timezone" in response.json()["error"]


def test_geetest_v3_solver_is_closed_after_task():
    closed = []

    class _Closable(_FakeGeeTestSolver):
        async def close(self):
            closed.append(True)

    client = _client(geetest_factory=lambda proxy: _Closable())
    client.post(
        "/v1/solve",
        json={"type": "geetest_v3", "websiteURL": "https://example.com/login"},
        headers={"Authorization": "Bearer secret"},
    )
    assert closed == [True]


def test_geetest_v3_solver_closed_even_on_failure():
    closed = []

    class _Closable(_FakeGeeTestSolver):
        async def close(self):
            closed.append(True)

    client = _client(geetest_factory=lambda proxy: _Closable(exc=RuntimeError("boom")))
    client.post(
        "/v1/solve",
        json={"type": "geetest_v3", "websiteURL": "https://example.com/login"},
        headers={"Authorization": "Bearer secret"},
    )
    assert closed == [True]


def test_lifespan_shutdown_closes_solver_and_cancels_tasks():
    events = []

    class _Solver(_FakePxSolver):
        async def close(self):
            events.append("solver_closed")

    app = create_app(keys=["secret"], solver=_Solver())
    with TestClient(app) as client:
        assert client.get("/health", headers={"Authorization": "Bearer secret"}).status_code == 200
    assert events == ["solver_closed"]


def test_diagnostics_passthrough_v1_and_v2():
    """需求单 v2 §4.2：成败响应都要带 diagnostics——/v1/solve 与 v2 双路验证。"""
    diag = {"iframe_loaded": True, "captcha_js_loaded": False}

    # v1 失败路径
    failed = PxPressResult(
        False, error_kind="px_token_timeout", error="no pass token",
        retryable=True, diagnostics=diag,
    )
    client = _client(_FakePxSolver(failed))
    body = client.post(
        "/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["data"]["diagnostics"] == diag

    # v1 成功路径
    ok = PxPressResult(True, tokens=dict(_PASS_TOKENS), diagnostics=diag)
    client = _client(_FakePxSolver(ok))
    body = client.post(
        "/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["code"] == 0
    assert body["data"]["diagnostics"] == diag


def test_v2_fail_response_carries_diagnostics():
    """v2 轮询 fail 信封附 diagnostics（老客户端忽略未知键）。"""
    diag = {"iframe_loaded": False, "captcha_js_loaded": False, "collector_seen": False}
    failed = PxPressResult(
        False, error_kind="px_token_timeout", error="no pass token",
        retryable=True, diagnostics=diag,
    )
    with _client(_FakePxSolver(failed)) as client:
        resp = client.post(
            "/v2/tasks/",
            json=dict(_PX_BODY, taskId="diag-task-1"),
            headers={"Authorization": "Bearer secret"},
        )
        assert resp.status_code == 200
        deadline = time.time() + 10
        body = {}
        while time.time() < deadline:
            poll = client.get(
                "/v2/tasks/diag-task-1",
                headers={"Authorization": "Bearer secret"},
            ).json()
            if poll.get("status") != "processing":
                body = poll
                break
            time.sleep(0.05)
    assert body.get("status") == "fail"
    assert body.get("diagnostics") == diag


def test_load_env_file_parses_and_never_overrides(tmp_path, monkeypatch):
    """supervisor 宿主（无 systemd EnvironmentFile=）的服务端 env 文件加载。

    规则：注释跳过、export 前缀、引号剥离、真实环境变量优先（不覆盖）。
    """
    from slidex.service import app as app_mod

    env_file = tmp_path / "svc.env"
    env_file.write_text(
        "# comment line\n"
        "SLIDEX_TEST_A=plain-value\n"
        "export SLIDEX_TEST_B=\"quoted value\"\n"
        "SLIDEX_TEST_C='single'\n"
        "SLIDEX_TEST_D=  spaced  \n"
        "NOT_A_PAIR_NO_EQUALS\n"
        "\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("SLIDEX_TEST_A", raising=False)
    monkeypatch.delenv("SLIDEX_TEST_B", raising=False)
    monkeypatch.delenv("SLIDEX_TEST_C", raising=False)
    monkeypatch.delenv("SLIDEX_TEST_D", raising=False)
    monkeypatch.setenv("SLIDEX_TEST_E", "from-real-env")
    env_file.write_text(
        env_file.read_text(encoding="utf-8") + "SLIDEX_TEST_E=from-file\n",
        encoding="utf-8",
    )

    app_mod._load_env_file(str(env_file))

    assert os.environ["SLIDEX_TEST_A"] == "plain-value"
    assert os.environ["SLIDEX_TEST_B"] == "quoted value"
    assert os.environ["SLIDEX_TEST_C"] == "single"
    assert os.environ["SLIDEX_TEST_D"] == "spaced"
    assert os.environ["SLIDEX_TEST_E"] == "from-real-env"  # 不覆盖


def test_load_env_file_missing_is_silent(tmp_path):
    from slidex.service import app as app_mod

    # 不存在 → 静默返回，不抛错（尽力而为）
    app_mod._load_env_file(str(tmp_path / "nope.env"))


async def test_cancel_all_is_atomic_against_concurrent_create():
    """cancel 与清表必须原子（0.9.5 F3）：窗口内 create 的新任务不能被抹掉。

    变异验证：把 cancel_all 里的「list→cancel→clear」改回无锁三步后本测试
    不稳定失败——新任务仍在跑但 GET 变 404（孤儿任务）。
    """
    import asyncio

    from slidex.service.app import TaskStore

    store = TaskStore()
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_runner(payload):
        started.set()
        await release.wait()
        return {"ok": True}

    # 第一个任务进 _running
    await store.create("t1", "px_press", slow_runner, {})
    await asyncio.wait_for(started.wait(), timeout=5)

    # cancel_all 进行中，并发塞入第二个任务：cancel+clear 原子化后，
    # 它只可能 (a) 在 cancel 前入表→被正常取消，或 (b) 在 clear 后入表→
    # 完整跑完且 GET 仍可见。绝不允许「在跑却 404」。
    cancel_task = asyncio.ensure_future(store.cancel_all())

    # 让出事件循环，使 cancel_all 先拿到锁并进入等待区
    await asyncio.sleep(0)
    second = asyncio.ensure_future(
        store.create("t2", "px_press", slow_runner, {})
    )
    await asyncio.wait_for(second, timeout=5)

    release.set()
    await asyncio.wait_for(cancel_task, timeout=5)

    # t2 无论处于哪个时序分支，都不该「表里查无但任务还在跑」
    record = await store.get_owned("t2", None)
    running_now = store._running.get("t2")
    assert not (record is None and running_now is not None), (
        "orphan task: running but invisible via GET"
    )
    if record is not None:
        assert store._running.get("t2") is None or record.status in {
            "processing", "success",
        }


def test_v2_task_owner_isolation_between_keys():
    """多 key 部署点：A 创建的任务，B 的 key 轮询必须 404（0.9.5 F7）。

    变异验证：把 get_task 里的 get_owned 换回无条件 get 后本测试失败
    （B 拿到 A 的任务结果）。开放模式（无 key 配置）不受影响。
    """

    class _BlockingSolver:
        def __init__(self):
            self.release = None

        async def solve(self, request):
            import asyncio
            await asyncio.Event().wait()  # 一直挂着，任务停 processing

    solver = _BlockingSolver()
    client = _client(solver, keys=("key-a", "key-b"))

    created = client.post(
        "/v2/tasks/",
        headers={"Authorization": "Bearer key-a"},
        json={"type": "px_press", "appId": "PXzC5j78di", "websiteURL": "https://x.example/"},
    )
    assert created.status_code == 200
    task_id = created.json()["taskId"]

    # 创建者自己能查到
    mine = client.get(
        f"/v2/tasks/{task_id}", headers={"Authorization": "Bearer key-a"}
    )
    assert mine.status_code == 200
    assert mine.json()["status"] == "processing"

    # 别的 key 查同一个 id → 404，形状保持 v2 fail
    theirs = client.get(
        f"/v2/tasks/{task_id}", headers={"Authorization": "Bearer key-b"}
    )
    assert theirs.status_code == 404
    assert theirs.json() == {"status": "fail", "error": "task not found"}

    # 无 key → 401（不是 404，鉴权语义不混淆）
    noauth = client.get(f"/v2/tasks/{task_id}")
    assert noauth.status_code == 401


def test_v2_task_open_mode_has_no_owner(monkeypatch):
    """开放模式（无 key + 显式 ALLOW_OPEN）下任务任何请求都可查——过渡期不误伤。"""
    from fastapi.testclient import TestClient as _TC

    monkeypatch.setenv("SLIDEX_ALLOW_OPEN", "1")

    class _FastSolver:
        async def solve(self, request):
            return {"px3": "1:a:1000:x::"}

    app = create_app(solver=_FastSolver(), keys=[])
    client = _TC(app)
    created = client.post(
        "/v2/tasks/", json={"type": "px_press", "appId": "PX", "websiteURL": "https://x.example/"}
    )
    task_id = created.json()["taskId"]
    got = client.get(f"/v2/tasks/{task_id}")  # 无 header
    assert got.status_code == 200


# ══════════════ 安全硬化回归（0.16.16） ══════════════


def test_no_keys_without_allow_open_fails_closed(monkeypatch):
    monkeypatch.delenv("SLIDEX_CAPTCHA_KEYS", raising=False)
    monkeypatch.delenv("CAPTCHA_RUN_KEY", raising=False)
    monkeypatch.delenv("SLIDEX_ALLOW_OPEN", raising=False)
    with pytest.raises(RuntimeError, match="SLIDEX_ALLOW_OPEN"):
        create_app(keys=None, solver=_FakePxSolver())


def test_non_ascii_only_key_fails_closed(monkeypatch):
    """非 ASCII key 不做 compare_digest（会 TypeError）；全部无效 = 无 key。"""
    monkeypatch.delenv("SLIDEX_ALLOW_OPEN", raising=False)
    with pytest.raises(RuntimeError):
        create_app(keys=["bäd-key"], solver=_FakePxSolver())


def test_non_ascii_key_ignored_but_ascii_key_still_works():
    client = _client(keys=("bäd-key", "secret"))
    ok = client.post("/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"})
    assert ok.status_code == 200
    # 非 ASCII token 走 401，不把 TypeError 变成 500。httpx2 不允许 str 头含非
    # ASCII（客户端侧就 UnicodeEncodeError），所以用等价的 Request 对象直接打
    # 鉴权层——服务端必须把坏凭据判为 401 而非 500。
    from starlette.requests import Request
    from slidex.service.app import _Auth

    auth = _Auth(("bäd-key", "secret"))
    bad = Request({"type": "http", "method": "GET", "path": "/", "headers": [
        (b"authorization", "Bearer bäd".encode("latin-1")),
    ]})
    with pytest.raises(Exception) as exc:
        auth.check(bad)
    assert getattr(exc.value, "status_code", None) == 401


def test_numeric_ascii_token_is_401_not_500():
    client = _client()
    response = client.post("/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer 123"})
    assert response.status_code == 401


def test_geetest_default_factory_builds_real_slider_solver():
    """真实构造 SliderSolver，断言 proxy 结构（构造不启动浏览器）。"""
    from slidex.service.handlers import _default_geetest_solver_factory

    solver = _default_geetest_solver_factory("socks5://u:p@1.2.3.4:8000")
    assert solver.proxy == {
        "proxy_type": "socks5",
        "proxy_host": "1.2.3.4",
        "proxy_port": 8000,
        "proxy_user": "u",
        "proxy_pass": "p",
    }
    assert _default_geetest_solver_factory(None).proxy == {}


def test_slider_cdp_denied_when_allowlist_unset(monkeypatch):
    """未配置白名单 = fail-closed：slider_cdp 直接 422，不连任意 endpoint。"""
    monkeypatch.delenv("SLIDEX_CDP_ALLOWED_ENDPOINTS", raising=False)
    response = _client(slider_cdp_factory=lambda: _FakeCdpSolver()).post(
        "/v1/solve", json=_CDP_BODY, headers={"Authorization": "Bearer secret"}
    )
    assert response.status_code == 422
    assert "SLIDEX_CDP_ALLOWED_ENDPOINTS" in response.json()["msg"]


def test_slider_cdp_allowlist_allows_exact_host_port(monkeypatch):
    monkeypatch.setenv("SLIDEX_CDP_ALLOWED_ENDPOINTS", "10.144.144.100:19222")
    body = _cdp_client(_FakeCdpSolver()).post(
        "/v1/solve", json=_CDP_BODY, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["code"] == 0
    assert body["data"]["result"] == "success"


def test_slider_cdp_allowlist_denies_other_port(monkeypatch):
    monkeypatch.setenv("SLIDEX_CDP_ALLOWED_ENDPOINTS", "10.144.144.100:19222")
    payload = dict(_CDP_BODY, cdpEndpoint="ws://10.144.144.100:19223")
    response = _client(slider_cdp_factory=lambda: _FakeCdpSolver()).post(
        "/v1/solve", json=payload, headers={"Authorization": "Bearer secret"}
    )
    assert response.status_code == 422


def test_slider_cdp_allowlist_rejects_userinfo_and_query(monkeypatch):
    monkeypatch.setenv("SLIDEX_CDP_ALLOWED_ENDPOINTS", "10.0.0.1:9222")
    for endpoint in (
        "ws://user:pass@10.0.0.1:9222",
        "ws://10.0.0.1:9222?x=1",
        "ws://10.0.0.1:9222#frag",
        "ws://10.0.0.1",
    ):
        response = _client(slider_cdp_factory=lambda: _FakeCdpSolver()).post(
            "/v1/solve",
            json={"type": "slider_cdp", "cdpEndpoint": endpoint,
                  "attachUrlMatch": "chat.z.ai"},
            headers={"Authorization": "Bearer secret"},
        )
        assert response.status_code == 422, endpoint


def test_slider_cdp_allowlist_path_prefix(monkeypatch):
    monkeypatch.setenv(
        "SLIDEX_CDP_ALLOWED_ENDPOINTS", "ws://10.0.0.1:9222/devtools/browser/"
    )
    ok = dict(_CDP_BODY, cdpEndpoint="ws://10.0.0.1:9222/devtools/browser/x")
    assert _client(slider_cdp_factory=lambda: _FakeCdpSolver()).post(
        "/v1/solve", json=ok, headers={"Authorization": "Bearer secret"}
    ).json()["code"] == 0
    evil = dict(ok, cdpEndpoint="ws://10.0.0.1:9222/devtools/browser-evil")
    assert _client(slider_cdp_factory=lambda: _FakeCdpSolver()).post(
        "/v1/solve", json=evil, headers={"Authorization": "Bearer secret"}
    ).status_code == 422


def test_slider_cdp_cookie_scope_default_keeps_full_jar(monkeypatch):
    monkeypatch.delenv("SLIDEX_CDP_COOKIE_HOST_SCOPE", raising=False)
    payload = {"type": "slider_cdp", "cdpEndpoint": "ws://10.144.144.100:19222",
               "pageUrl": "https://chat.z.ai/"}
    body = _cdp_client(_FakeCdpSolver(cookies={"x5sec": "ok"})).post(
        "/v1/solve", json=payload, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["data"]["cookies"] == {"x5sec": "ok"}


def test_slider_cdp_cookie_scope_drops_undomained_flat_cookies(monkeypatch):
    """开启域裁剪后，无 domain 的扁平字典无法证明属主 → 返回空（fail-closed）。"""
    monkeypatch.setenv("SLIDEX_CDP_COOKIE_HOST_SCOPE", "1")
    payload = {"type": "slider_cdp", "cdpEndpoint": "ws://10.144.144.100:19222",
               "pageUrl": "https://chat.z.ai/"}
    body = _cdp_client(_FakeCdpSolver(cookies={"x5sec": "ok"})).post(
        "/v1/solve", json=payload, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["data"]["cookies"] == {}


def test_slider_cdp_cookie_scope_filters_by_domain(monkeypatch):
    monkeypatch.setenv("SLIDEX_CDP_COOKIE_HOST_SCOPE", "1")
    cookies = {
        "keep": {"value": "1", "domain": ".chat.z.ai"},
        "drop": {"value": "2", "domain": ".evil.example"},
        "nodomain": {"value": "3"},
    }
    payload = {"type": "slider_cdp", "cdpEndpoint": "ws://10.144.144.100:19222",
               "pageUrl": "https://chat.z.ai/"}
    body = _cdp_client(_FakeCdpSolver(cookies=cookies)).post(
        "/v1/solve", json=payload, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["data"]["cookies"] == {"keep": {"value": "1", "domain": ".chat.z.ai"}}


def test_body_over_limit_is_413(monkeypatch):
    monkeypatch.setenv("SLIDEX_MAX_BODY_BYTES", "120")
    big = dict(_PX_BODY, pad="x" * 400)
    response = _client().post(
        "/v1/solve", json=big, headers={"Authorization": "Bearer secret"}
    )
    assert response.status_code == 413
    assert response.json()["data"]["kind"] == "payload_too_large"
    assert "SLIDEX_MAX_BODY_BYTES" in response.json()["msg"]


def test_body_small_ok_with_limit(monkeypatch):
    # _PX_BODY 序列化约 160 字节；上限设为 1024 才是「小请求」用例（120 会
    # 触发真实的 413，属于 test_body_over_limit_is_413 的语义）。
    monkeypatch.setenv("SLIDEX_MAX_BODY_BYTES", "1024")
    response = _client().post(
        "/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"}
    )
    assert response.status_code == 200


async def test_read_json_aborts_when_streamed_body_exceeds_limit(monkeypatch):
    from slidex.service.app import _read_json

    monkeypatch.setenv("SLIDEX_MAX_BODY_BYTES", "10")

    class _Req:
        headers = {}  # 无 Content-Length，走流式累计

        async def stream(self):
            for _ in range(100):
                yield b"0123456789"

    with pytest.raises(Exception) as exc:
        await _read_json(_Req())
    assert getattr(exc.value, "status_code", None) == 413


def test_v2_per_key_concurrency_rejects_second_busy(monkeypatch):
    monkeypatch.setenv("SLIDEX_CDP_ALLOWED_ENDPOINTS", "10.144.144.100:19222")
    monkeypatch.setenv("SLIDEX_MAX_CONCURRENT_PER_KEY", "1")

    class _BlockingCdp:
        async def solve_on_existing_page(self, *args, **kwargs):
            await asyncio.Event().wait()

    app = create_app(
        keys=["secret"], solver=_FakePxSolver(),
        slider_cdp_solver_factory=lambda: _BlockingCdp(),
    )
    base = {"captchaType": "slider_cdp",
            "cdpEndpoint": "ws://10.144.144.100:19222",
            "pageUrl": "https://chat.z.ai/"}
    with TestClient(app) as client:
        first = client.post("/v2/tasks/", json=dict(base, taskId="a1"),
                            headers={"Authorization": "Bearer secret"})
        assert first.status_code == 200
        second = client.post("/v2/tasks/", json=dict(base, taskId="a2"),
                             headers={"Authorization": "Bearer secret"})
        assert second.status_code == 503
        assert second.json()["data"]["kind"] == "solver_busy"
        # 幂等重复在闸满时仍返回既有任务（不被 503 遮蔽）
        same = client.post("/v2/tasks/", json=dict(base, taskId="a1"),
                           headers={"Authorization": "Bearer secret"})
        assert same.status_code == 200 and same.json()["taskId"] == "a1"


def test_v2_cross_owner_conflict_not_masked_by_busy(monkeypatch):
    monkeypatch.setenv("SLIDEX_CDP_ALLOWED_ENDPOINTS", "10.144.144.100:19222")
    monkeypatch.setenv("SLIDEX_MAX_CONCURRENT_PER_KEY", "1")

    class _BlockingCdp:
        async def solve_on_existing_page(self, *args, **kwargs):
            await asyncio.Event().wait()

    app = create_app(
        keys=["key-a", "key-b"], solver=_FakePxSolver(),
        slider_cdp_solver_factory=lambda: _BlockingCdp(),
    )
    base = {"captchaType": "slider_cdp",
            "cdpEndpoint": "ws://10.144.144.100:19222",
            "pageUrl": "https://chat.z.ai/"}
    with TestClient(app) as client:
        assert client.post("/v2/tasks/", json=dict(base, taskId="a1"),
                           headers={"Authorization": "Bearer key-a"}).status_code == 200
        # key-b 先占满自己的闸
        assert client.post("/v2/tasks/", json=dict(base, taskId="b1"),
                           headers={"Authorization": "Bearer key-b"}).status_code == 200
        # 再复用 a1：409 属主冲突必须先于 503 busy
        conflict = client.post("/v2/tasks/", json=dict(base, taskId="a1"),
                               headers={"Authorization": "Bearer key-b"})
        assert conflict.status_code == 409
        assert conflict.json()["data"]["kind"] == "task_id_conflict"


def test_v2_same_owner_idempotent_is_200():
    client = _client()
    body = dict(_PX_BODY, captchaType="px_press", taskId="same-1")
    first = client.post("/v2/tasks/", json=body, headers={"Authorization": "Bearer secret"})
    second = client.post("/v2/tasks/", json=body, headers={"Authorization": "Bearer secret"})
    assert first.status_code == 200 and second.status_code == 200


def test_v1_timeout_maps_to_1002(monkeypatch):
    from slidex.service import app as app_mod

    class _SlowPx:
        async def solve(self, request):
            await asyncio.sleep(1)
            return PxPressResult(True, tokens=dict(_PASS_TOKENS))

    monkeypatch.setattr(app_mod, "_HARD_SOLVE_BUDGET_S", 0.05)
    body = _client(_SlowPx()).post(
        "/v1/solve", json=_PX_BODY, headers={"Authorization": "Bearer secret"}
    ).json()
    assert body["code"] == 1002
    assert body["data"]["kind"] == "solve_timeout"


def test_v2_timeout_maps_to_1002(monkeypatch):
    from slidex.service import app as app_mod

    class _SlowGeo:
        async def solve(self, url):
            await asyncio.sleep(1)
            return False, {}

    monkeypatch.setattr(app_mod, "_HARD_SOLVE_BUDGET_S", 0.05)
    # 后台任务（v2 三段状态）必须跑在**持续存活**的事件循环上：TestClient 只有
    # 作为上下文管理器时才维持 portal；裸 client 每次请求新建循环，create_task
    # 建出来的协程在请求返回后立即被取消（状态永远停在 processing）。
    with _client(geetest_factory=lambda _proxy: _SlowGeo()) as client:
        created = client.post(
            "/v2/tasks/",
            json={"captchaType": "geetest_v3", "websiteURL": "https://x.example/",
                  "taskId": "t-timeout"},
            headers={"Authorization": "Bearer secret"},
        )
        assert created.status_code == 200
        deadline = time.time() + 5
        while time.time() < deadline:
            poll = client.get("/v2/tasks/t-timeout",
                              headers={"Authorization": "Bearer secret"}).json()
            if poll.get("status") != "processing":
                break
            time.sleep(0.02)
    assert poll["status"] == "fail"
    assert poll["code"] == 1002
