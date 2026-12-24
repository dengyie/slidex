"""Turnstile 主备上游切换与故障回落离线单测（零网络、零真 key）。"""

from __future__ import annotations

import os

from fastapi.testclient import TestClient

os.environ.setdefault("SLIDEX_CAPTCHA_KEYS", "test-import-only-key")

from slidex.external.createtask import (
    CreateTaskError,
    CreateTaskSolveError,
    CreateTaskTimeoutError,
)
from slidex.external.pigeonw import (
    CfClearanceSolution,
    PigeonwSolveError,
    PigeonwTimeoutError,
    TurnstileSolution,
)
from slidex.service import codes
from slidex.service.app import create_app

_AUTH = {"Authorization": "Bearer secret"}
_BODY = {
    "type": "turnstile",
    "url": "https://loxo.cc/check-in",
    "sitekey": "0x4AAAAAAGBs_gYwNTwR4ivs",
}


class _UnusedPxSolver:
    active_tasks = 0

    async def solve(self, request):  # pragma: no cover
        raise AssertionError("px solver must not be called")


class _FakeClient:
    def __init__(self, result=None, *, exc=None):
        self.result = result
        self.exc = exc
        self.calls = []

    def solve(self, url, sitekey, **kwargs):
        self.calls.append({"url": url, "sitekey": sitekey, **kwargs})
        if self.exc is not None:
            raise self.exc
        return self.result


def _app_client(*, pigeonw=None, backup=None):
    app = create_app(
        keys=["secret"],
        solver=_UnusedPxSolver(),
        pigeonw_client_factory=(lambda: pigeonw) if pigeonw is not None else None,
        backup_turnstile_client_factory=(lambda: backup) if backup is not None else None,
    )
    return TestClient(app)


def test_default_order_prefers_backup_when_configured(monkeypatch):
    monkeypatch.delenv("SLIDEX_TURNSTILE_PROVIDERS", raising=False)
    monkeypatch.delenv("SLIDEX_PIGEONW_KEY", raising=False)
    monkeypatch.delenv("SLIDEX_TURNSTILE_BACKUP_KEY", raising=False)
    pigeonw = _FakeClient(TurnstileSolution(token="tok-pg"))
    backup = _FakeClient(TurnstileSolution(token="tok-bk", user_agent="UA-bk"))
    client = _app_client(pigeonw=pigeonw, backup=backup)

    health = client.get("/health").json()
    assert health["pigeonw_configured"] is True
    assert health["turnstile_backup_configured"] is True
    assert health["turnstile_providers"] == ["backup", "pigeonw"]

    res = client.post("/v1/solve", json=_BODY, headers=_AUTH).json()
    assert res["code"] == codes.OK
    assert res["data"]["token"] == "tok-bk"
    assert res["data"]["userAgent"] == "UA-bk"
    assert len(backup.calls) == 1
    assert len(pigeonw.calls) == 0


def test_backup_falls_back_to_pigeonw_on_error(monkeypatch):
    monkeypatch.setenv("SLIDEX_TURNSTILE_PROVIDERS", "backup,pigeonw")
    monkeypatch.setenv("SLIDEX_TURNSTILE_PRIMARY_TIMEOUT", "35")
    backup = _FakeClient(exc=CreateTaskTimeoutError("not solved in 35s"))
    pigeonw = _FakeClient(TurnstileSolution(token="tok-pg-fallback"))
    client = _app_client(pigeonw=pigeonw, backup=backup)

    res = client.post("/v1/solve", json={**_BODY, "timeout": 90}, headers=_AUTH).json()
    assert res["code"] == codes.OK
    assert res["data"]["token"] == "tok-pg-fallback"
    assert backup.calls[0]["timeout_s"] == 35.0
    assert 50.0 < pigeonw.calls[0]["timeout_s"] <= 90.0


def test_pigeonw_first_falls_back_to_backup_on_unsolvable(monkeypatch):
    monkeypatch.setenv("SLIDEX_TURNSTILE_PROVIDERS", "pigeonw,backup")
    pigeonw = _FakeClient(
        exc=PigeonwSolveError("Workers could not solve", error_code="ERROR_CAPTCHA_UNSOLVABLE")
    )
    backup = _FakeClient(TurnstileSolution(token="tok-bk-rescue"))
    client = _app_client(pigeonw=pigeonw, backup=backup)

    res = client.post("/v1/solve", json={**_BODY, "timeout": 100}, headers=_AUTH).json()
    assert res["code"] == codes.OK
    assert res["data"]["token"] == "tok-bk-rescue"
    assert len(pigeonw.calls) == 1 and len(backup.calls) == 1
    # 多上游时主上游不拿全部预算，留出至少 40% 给备上游
    assert pigeonw.calls[0]["timeout_s"] == 60.0


def test_skips_unconfigured_provider_when_other_exists(monkeypatch):
    monkeypatch.setenv("SLIDEX_TURNSTILE_PROVIDERS", "backup,pigeonw")
    monkeypatch.delenv("SLIDEX_TURNSTILE_BACKUP_KEY", raising=False)
    monkeypatch.delenv("SLIDEX_PIGEONW_KEY", raising=False)
    pigeonw = _FakeClient(TurnstileSolution(token="tok-only-pg"))
    client = _app_client(pigeonw=pigeonw, backup=None)

    res = client.post("/v1/solve", json=_BODY, headers=_AUTH).json()
    assert res["code"] == codes.OK
    assert res["data"]["token"] == "tok-only-pg"


def test_both_providers_fail_surfaces_combined_detail(monkeypatch):
    monkeypatch.setenv("SLIDEX_TURNSTILE_PROVIDERS", "pigeonw,backup")
    pigeonw = _FakeClient(exc=PigeonwTimeoutError("not solved in 60s"))
    backup = _FakeClient(exc=CreateTaskTimeoutError("not solved in 40s"))
    client = _app_client(pigeonw=pigeonw, backup=backup)

    body = client.post("/v1/solve", json={**_BODY, "timeout": 100}, headers=_AUTH).json()
    assert body["code"] == codes.SOLVE_TIMEOUT
    assert body["data"]["kind"] == "turnstile_backup_timeout"
    assert body["data"]["retryable"] is True
    assert "after pigeonw=pigeonw_timeout" in body["msg"]


def test_backup_error_mappings(monkeypatch):
    monkeypatch.setenv("SLIDEX_TURNSTILE_PROVIDERS", "backup")
    cases = [
        (CreateTaskError("bad key", error_code="HTTP_401"), codes.SOLVE_FAILED, "turnstile_backup_not_configured", False),
        (CreateTaskError("no credit", error_code="HTTP_402"), codes.SOLVE_FAILED, "turnstile_backup_http_error", False),
        (CreateTaskSolveError("unsolvable", error_code="ERROR_CAPTCHA_UNSOLVABLE"), codes.SOLVE_FAILED, "turnstile_backup_unsolvable", True),
    ]
    for exc, exp_code, exp_kind, exp_retry in cases:
        client = _app_client(backup=_FakeClient(exc=exc))
        body = client.post("/v1/solve", json=_BODY, headers=_AUTH).json()
        assert body["code"] == exp_code
        assert body["data"]["kind"] == exp_kind
        assert body["data"]["retryable"] is exp_retry


def test_cf_clearance_stays_on_pigeonw_only(monkeypatch):
    monkeypatch.setenv("SLIDEX_TURNSTILE_PROVIDERS", "backup")
    pigeonw = _FakeClient(CfClearanceSolution(cookie_value="clr-ok", user_agent="UA"))
    backup = _FakeClient(TurnstileSolution(token="should-not-be-called"))
    client = _app_client(pigeonw=pigeonw, backup=backup)

    body = client.post(
        "/v1/solve",
        json={"type": "cf_clearance", "url": "https://loxo.cc/check-in"},
        headers=_AUTH,
    ).json()
    assert body["code"] == codes.OK
    assert body["data"]["cf_clearance"] == "clr-ok"
    assert len(pigeonw.calls) == 1
    assert len(backup.calls) == 0


def test_health_reports_backup_false_when_unset(monkeypatch):
    monkeypatch.delenv("SLIDEX_TURNSTILE_BACKUP_KEY", raising=False)
    monkeypatch.delenv("SLIDEX_TURNSTILE_PROVIDERS", raising=False)
    monkeypatch.delenv("SLIDEX_PIGEONW_KEY", raising=False)
    health = _app_client().get("/health").json()
    assert health["pigeonw_configured"] is False
    assert health["turnstile_backup_configured"] is False
    assert health["turnstile_providers"] == ["pigeonw"]
