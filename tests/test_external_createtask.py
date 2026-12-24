"""通用 createTask / getTaskResult Turnstile 客户端离线单测（零网络、零真 key）。"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from slidex.external.createtask import (
    CreateTaskError,
    CreateTaskSolveError,
    CreateTaskTimeoutError,
    CreateTaskTurnstileClient,
    build_backup_client_from_env,
    detect_dialect,
)


class _FakeHTTPResp:
    def __init__(self, body: dict) -> None:
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeHTTPResp":
        return self

    def __exit__(self, *_a) -> bool:
        return False


def _stub_urlopen(monkeypatch, responses):
    calls = []
    queue = list(responses)

    def _fake(req, timeout=0):
        payload = json.loads(req.data.decode("utf-8")) if req.data else None
        calls.append({"url": req.full_url, "payload": payload, "timeout": timeout})
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return _FakeHTTPResp(item)

    monkeypatch.setattr("urllib.request.urlopen", _fake)
    return calls


def test_detect_dialect_auto_and_override():
    assert detect_dialect("https://api.capsolver.com") == "capsolver"
    assert detect_dialect("https://api.2captcha.com") == "twocaptcha"
    assert detect_dialect("https://cn.yescaptcha.com") == "twocaptcha"
    assert detect_dialect("https://api.capmonster.cloud") == "twocaptcha"
    assert detect_dialect("https://custom.example", "twocaptcha") == "twocaptcha"
    assert detect_dialect("https://custom.example", "capsolver") == "capsolver"
    with pytest.raises(ValueError):
        detect_dialect("https://custom.example", "bogus")


def test_capsolver_proxyless_payload_and_ready_solution(monkeypatch):
    calls = _stub_urlopen(
        monkeypatch,
        [
            {"errorId": 0, "taskId": "cs-123"},
            {"errorId": 0, "status": "processing"},
            {
                "errorId": 0,
                "status": "ready",
                "solution": {"token": "0.tok-cs", "userAgent": "Mozilla/5.0 cs"},
            },
        ],
    )
    client = CreateTaskTurnstileClient(
        "cap-key", base_url="https://api.capsolver.com", poll_interval_s=0.2
    )
    monkeypatch.setattr("slidex.external.createtask.time.sleep", lambda _s: None)
    sol = client.solve(
        "https://loxo.cc/check-in",
        "0x4AAAAAAGBs_gYwNTwR4ivs",
        action="checkin",
        cdata="cd-1",
        proxy="socks5h://u:p@1.2.3.4:1080",  # use_proxy=False -> ignored
    )
    assert sol.token == "0.tok-cs"
    assert sol.user_agent == "Mozilla/5.0 cs"
    assert sol.method == "capsolver"
    assert calls[0]["url"] == "https://api.capsolver.com/createTask"
    assert calls[0]["payload"]["task"] == {
        "type": "AntiTurnstileTaskProxyLess",
        "websiteURL": "https://loxo.cc/check-in",
        "websiteKey": "0x4AAAAAAGBs_gYwNTwR4ivs",
        "metadata": {"action": "checkin", "cdata": "cd-1"},
    }
    assert calls[1]["url"] == "https://api.capsolver.com/getTaskResult"
    assert calls[1]["payload"] == {"clientKey": "cap-key", "taskId": "cs-123"}


def test_capsolver_with_proxy_normalizes_socks5h(monkeypatch):
    calls = _stub_urlopen(
        monkeypatch,
        [
            {"errorId": 0, "taskId": "cs-p"},
            {"errorId": 0, "status": "ready", "solution": {"token": "tok-p"}},
        ],
    )
    client = CreateTaskTurnstileClient(
        "cap-key",
        base_url="https://api.capsolver.com",
        use_proxy=True,
        poll_interval_s=0.2,
    )
    sol = client.solve(
        "https://loxo.cc/check-in",
        "0x4AAA",
        proxy="socks5h://user:pw@111.91.24.234:20840",
    )
    assert sol.token == "tok-p"
    task = calls[0]["payload"]["task"]
    assert task["type"] == "AntiTurnstileTask"
    assert task["proxy"] == "socks5://user:pw@111.91.24.234:20840"


def test_twocaptcha_dialect_payload_and_structured_proxy(monkeypatch):
    calls = _stub_urlopen(
        monkeypatch,
        [
            {"errorId": 0, "taskId": 987654},
            {"errorId": 0, "status": "ready", "solution": {"token": "tok-2c", "userAgent": "UA-2c"}},
        ],
    )
    client = CreateTaskTurnstileClient(
        "2c-key",
        base_url="https://api.2captcha.com",
        use_proxy=True,
        poll_interval_s=0.2,
    )
    sol = client.solve(
        "https://loxo.cc/check-in",
        "0x4AAA",
        action="login",
        cdata="cd-2",
        proxy="socks5h://my%20user:my%40pw@111.91.24.234:20840",
    )
    assert sol.token == "tok-2c"
    assert sol.user_agent == "UA-2c"
    assert calls[0]["payload"]["task"] == {
        "type": "TurnstileTask",
        "websiteURL": "https://loxo.cc/check-in",
        "websiteKey": "0x4AAA",
        "action": "login",
        "data": "cd-2",
        "proxyType": "socks5",
        "proxyAddress": "111.91.24.234",
        "proxyPort": 20840,
        "proxyLogin": "my user",
        "proxyPassword": "my@pw",
    }
    assert calls[1]["payload"]["taskId"] == "987654"


def test_error_id_and_failed_status_raise_solve_error(monkeypatch):
    _stub_urlopen(
        monkeypatch,
        [{"errorId": 1, "errorCode": "ERROR_ZERO_BALANCE", "errorDescription": "no credit"}],
    )
    client = CreateTaskTurnstileClient("k", poll_interval_s=0.2)
    with pytest.raises(CreateTaskSolveError) as exc:
        client.solve("https://a.example", "0x4AAA")
    assert exc.value.error_code == "ERROR_ZERO_BALANCE"

    _stub_urlopen(
        monkeypatch,
        [
            {"errorId": 0, "taskId": "t1"},
            {"errorId": 0, "status": "failed", "errorCode": "ERROR_CAPTCHA_UNSOLVABLE"},
        ],
    )
    with pytest.raises(CreateTaskSolveError) as exc2:
        client.solve("https://a.example", "0x4AAA")
    assert exc2.value.error_code == "ERROR_CAPTCHA_UNSOLVABLE"


def test_tolerates_transient_poll_error_and_fails_fast_on_401(monkeypatch):
    _stub_urlopen(
        monkeypatch,
        [
            {"errorId": 0, "taskId": "t-retry"},
            ConnectionResetError("reset by peer"),
            {"errorId": 0, "status": "ready", "solution": {"token": "tok-after-reset"}},
        ],
    )
    monkeypatch.setattr("slidex.external.createtask.time.sleep", lambda _s: None)
    client = CreateTaskTurnstileClient("k", poll_interval_s=0.2, timeout_s=10.0)
    assert client.solve("https://a.example", "0x4AAA").token == "tok-after-reset"

    http_401 = urllib.error.HTTPError(
        "https://api.capsolver.com/getTaskResult", 401, "Unauthorized", {}, io.BytesIO(b"bad key")
    )
    _stub_urlopen(monkeypatch, [{"errorId": 0, "taskId": "t-401"}, http_401])
    with pytest.raises(CreateTaskError) as exc:
        client.solve("https://a.example", "0x4AAA")
    assert exc.value.error_code == "HTTP_401"


def test_timeout_and_empty_solution(monkeypatch):
    _stub_urlopen(monkeypatch, [{"errorId": 0, "taskId": "t-slow"}, {"errorId": 0, "status": "processing"}])
    clock = iter([0.0, 0.0, 20.0])
    monkeypatch.setattr("slidex.external.createtask.time.monotonic", lambda: next(clock, 25.0))
    client = CreateTaskTurnstileClient("k", poll_interval_s=0.2, timeout_s=5.0)
    with pytest.raises(CreateTaskTimeoutError):
        client.solve("https://a.example", "0x4AAA")

    _stub_urlopen(monkeypatch, [{"errorId": 0, "taskId": "t-empty"}, {"errorId": 0, "status": "ready", "solution": {}}])
    with pytest.raises(CreateTaskSolveError) as exc:
        client.solve("https://a.example", "0x4AAA")
    assert exc.value.error_code == "EMPTY_SOLUTION"


def test_build_backup_client_from_env(monkeypatch):
    monkeypatch.delenv("SLIDEX_TURNSTILE_BACKUP_KEY", raising=False)
    assert build_backup_client_from_env() is None
    monkeypatch.setenv("SLIDEX_TURNSTILE_BACKUP_KEY", "sk-backup")
    monkeypatch.setenv("SLIDEX_TURNSTILE_BACKUP_BASE", "https://api.yescaptcha.com")
    monkeypatch.setenv("SLIDEX_TURNSTILE_BACKUP_USE_PROXY", "1")
    monkeypatch.setenv("SLIDEX_TURNSTILE_BACKUP_TASK_TYPE", "TurnstileTaskCustom")
    client = build_backup_client_from_env(timeout_s=45.0)
    assert client is not None
    assert client.dialect == "twocaptcha"
    assert client.use_proxy is True
    assert client.task_type == "TurnstileTaskCustom"
    assert client.timeout_s == 45.0
