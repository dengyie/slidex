import pytest
from fastapi import HTTPException
from pathlib import Path

from slidex.remote import captcha_controller
from slidex import api
from slidex.api import TrajectorySubmitRequest, _verify_session_or_404


def test_verify_session_requires_token():
    captcha_controller.active_sessions.clear()
    captcha_controller.active_sessions["s1"] = {"token": "secret"}

    with pytest.raises(HTTPException) as exc_info:
        _verify_session_or_404("s1", None)

    assert exc_info.value.status_code == 403


def test_verify_session_rejects_wrong_token():
    captcha_controller.active_sessions.clear()
    captcha_controller.active_sessions["s1"] = {"token": "secret"}

    with pytest.raises(HTTPException) as exc_info:
        _verify_session_or_404("s1", "wrong")

    assert exc_info.value.status_code == 403


def test_verify_session_accepts_correct_token():
    captcha_controller.active_sessions.clear()
    captcha_controller.active_sessions["s1"] = {"token": "secret"}

    _verify_session_or_404("s1", "secret")


@pytest.mark.asyncio
async def test_session_info_exposes_visual_challenge_audit_metadata():
    captcha_controller.active_sessions.clear()
    captcha_controller.active_sessions["s1"] = {
        "token": "secret",
        "screenshot": "image",
        "captcha_info": {"selector": "#captcha"},
        "viewport": {"width": 100, "height": 100},
        "challenge_type": "ocr_text",
        "audit": [{"event": "session_created", "metadata": {"challenge_type": "ocr_text"}}],
        "completed": False,
    }

    payload = await api.get_session_info("s1", x_captcha_token="secret")

    assert payload["challenge_type"] == "ocr_text"
    assert payload["audit"][0]["event"] == "session_created"
    assert "token" not in payload


def test_control_page_does_not_log_raw_token():
    html = Path("slidex/_html/captcha_control.html").read_text(encoding="utf-8")

    assert "token=<redacted>" not in html
    assert "?token=" not in html
    assert "log(`WebSocket URL: ${wsUrl}`" not in html


@pytest.mark.asyncio
async def test_control_page_escapes_initial_session_script_values():
    session_id = "s1</script><script>alert(1)</script>"
    token = "tok</script>"
    captcha_controller.active_sessions.clear()
    captcha_controller.control_tickets.clear()
    captcha_controller.active_sessions[session_id] = {"token": token}
    ticket = captcha_controller.issue_control_ticket(session_id)

    response = await api.captcha_control_page_with_session(session_id, ticket=ticket)
    body = response.body.decode("utf-8")

    assert session_id not in body
    assert token not in body
    assert "s1<\\/script><script>alert(1)<\\/script>" in body
    assert "tok<\\/script>" in body


@pytest.mark.asyncio
async def test_control_page_rejects_invalid_or_reused_ticket():
    captcha_controller.active_sessions.clear()
    captcha_controller.control_tickets.clear()
    captcha_controller.active_sessions["s1"] = {"token": "secret"}

    # 无 ticket
    with pytest.raises(HTTPException) as exc:
        await api.captcha_control_page_with_session("s1")
    assert exc.value.status_code == 403

    # 一次性：兑换后复用应失败
    ticket = captcha_controller.issue_control_ticket("s1")
    await api.captcha_control_page_with_session("s1", ticket=ticket)
    with pytest.raises(HTTPException) as exc:
        await api.captcha_control_page_with_session("s1", ticket=ticket)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_control_page_ticket_bound_to_session():
    captcha_controller.active_sessions.clear()
    captcha_controller.control_tickets.clear()
    captcha_controller.active_sessions["s1"] = {"token": "secret"}

    # ticket 属于 s1，却用于请求 s2 → 拒绝
    ticket = captcha_controller.issue_control_ticket("s1")
    captcha_controller.active_sessions["s2"] = {"token": "other"}
    with pytest.raises(HTTPException) as exc:
        await api.captcha_control_page_with_session("s2", ticket=ticket)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_trajectory_uses_session_cookie_id_not_request_cookie(monkeypatch, tmp_path):
    pool = api.trajectory_pool
    monkeypatch.setattr(pool, "base_dir", tmp_path)

    captcha_controller.active_sessions.clear()
    captcha_controller.active_sessions["s1"] = {
        "token": "secret",
        "cookie_id": "owner-user",
    }

    request = TrajectorySubmitRequest(
        session_id="s1",
        cookie_id="../../evil",
        # 健康录制（0.11.1）：末点 = distance，步长远低于几何校验跳变线
        points=[
            [0.0, 0, 100], [2.0, 0, 20], [4.0, 0, 20], [6.0, 0, 20],
            [8.0, 0, 20], [10.0, 0, 20], [12.0, 0, 20], [14.0, 0, 20],
            [16.0, 0, 20], [18.0, 0, 20], [20.0, 0, 40],
        ],
        distance=20,
    )

    result = await api.submit_trajectory(request, x_captcha_token="secret")

    assert result["success"] is True
    assert result["cookie_id"] == "owner-user"
    assert (tmp_path / "owner-user").is_dir()
    assert not (tmp_path.parent / "evil").exists()


@pytest.mark.asyncio
async def test_trajectory_with_broken_geometry_is_refused(monkeypatch, tmp_path):
    # 0.11.1：绝对坐标/回弹录制必须在 HTTP 边界被挡下并回 400，
    # 不能落盘、也不能回 200 让上报方误以为池里已有一条好数据。
    pool = api.trajectory_pool
    monkeypatch.setattr(pool, "base_dir", tmp_path)

    captcha_controller.active_sessions.clear()
    captcha_controller.active_sessions["s2"] = {
        "token": "secret",
        "cookie_id": "owner-user",
    }

    request = TrajectorySubmitRequest(
        session_id="s2",
        cookie_id="owner-user",
        points=[[0.0, 0, 100], [150.0, 0, 20], [20.0, 0, 50]],
        distance=20,
    )

    with pytest.raises(HTTPException) as exc:
        await api.submit_trajectory(request, x_captcha_token="secret")

    assert exc.value.status_code == 400
    assert not any((tmp_path / "owner-user").glob("trajectory_*.json"))


# ══════════════ token 类型校验 / 会话资源清理 ══════════════


def test_verify_session_rejects_non_string_token():
    captcha_controller.active_sessions.clear()
    captcha_controller.active_sessions["s1"] = {"token": "secret"}
    for bad in (123, {"token": "secret"}, ["secret"], b"secret"):
        with pytest.raises(HTTPException) as exc:
            _verify_session_or_404("s1", bad)
        assert exc.value.status_code == 403
    captcha_controller.active_sessions.clear()


def test_verify_session_rejects_non_ascii_token():
    captcha_controller.active_sessions.clear()
    captcha_controller.active_sessions["s1"] = {"token": "secret"}
    with pytest.raises(HTTPException) as exc:
        _verify_session_or_404("s1", "tökén")
    assert exc.value.status_code == 403
    captcha_controller.active_sessions.clear()


@pytest.mark.asyncio
async def test_close_session_clears_recordings_audit_and_ws():
    from slidex.remote import CaptchaRemoteController

    ctrl = CaptchaRemoteController()
    ctrl.active_sessions["s1"] = {"token": "secret", "audit": [{"event": "x"}]}
    ctrl.session_recordings["s1"] = [{"event_type": "move"}]
    ctrl.websocket_connections["s1"] = object()
    ctrl._recording_cap_warned.add("s1")
    ctrl.control_tickets["t1"] = "s1"

    await ctrl.close_session("s1")

    assert "s1" not in ctrl.active_sessions
    assert "s1" not in ctrl.session_recordings
    assert "s1" not in ctrl.websocket_connections
    assert "s1" not in ctrl._recording_cap_warned
    assert "t1" not in ctrl.control_tickets


@pytest.mark.asyncio
async def test_recording_event_cap_drops_and_warns_once(monkeypatch):
    from loguru import logger

    from slidex.remote import CaptchaRemoteController

    monkeypatch.setenv("SLIDEX_REMOTE_MAX_EVENTS_PER_SESSION", "2")
    ctrl = CaptchaRemoteController()
    # 生产日志走 loguru（stderr sink），Python 的 caplog 抓不到——用临时 sink 收。
    messages = []
    sink_id = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        for i in range(20):
            ctrl._record_event("s1", "move", i, i)
    finally:
        logger.remove(sink_id)
    assert len(ctrl.session_recordings["s1"]) == 2
    assert sum("recording event cap reached" in m for m in messages) == 1
