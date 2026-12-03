"""mango-drive 上传客户端测试（0.16.8）。

不打网络：用假 urlopen 替身验证
- 登录换 token 并复用（12h 内不重复登录）
- 缺凭据 → 返回 False（调用方据此保留本地）
- PUT 路径/头/File-Path 正确
- HTTP 异常 → False，不抛
- 密码优先读 pass 文件

这是清理链路的安全阀：**上传失败必须返回 False，绝不能抛异常或返回
True**——否则本地证据会被误删。
"""

import json
from pathlib import Path

import pytest

import slidex._mangodrive as md_mod
from slidex._mangodrive import MangoDriveClient


class FakeResponse:
    def __init__(self, body: bytes = b""):
        self._body = body
        self.status = 200

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def calls(monkeypatch):
    """记录所有 urlopen 调用。"""
    log = []

    def fake_urlopen(req, timeout=None):
        log.append({
            "url": req.full_url,
            "method": req.get_method(),
            "headers": dict(req.headers),
            "data": req.data,
        })
        if req.full_url.endswith("/api/auth/login"):
            return FakeResponse(json.dumps({"code": 200, "data": {"token": "TOK"}}).encode())
        return FakeResponse(b"{}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    return log


def test_login_and_put(calls, tmp_path):
    pw = tmp_path / "pass"
    pw.write_text("s3cret\n", encoding="utf-8")
    c = MangoDriveClient("http://host:5244", user="app-slidex", pass_file=str(pw))
    ok = c.put_bytes("/archive/x/y.jsonl", b"hello")
    assert ok
    login = calls[0]
    assert login["url"] == "http://host:5244/api/auth/login"
    assert login["method"] == "POST"
    body = json.loads(login["data"].decode())
    assert body["username"] == "app-slidex"
    assert body["password"] == "s3cret"   # 尾部换行已剥
    put = calls[1]
    assert put["method"] == "PUT"
    assert put["url"] == "http://host:5244/api/fs/put"
    # OpenList 用 File-Path 头 + Authorization 裸 token（无 Bearer 前缀）
    assert put["headers"]["File-path"] == "/archive/x/y.jsonl"
    assert put["headers"]["Authorization"] == "TOK"
    assert put["data"] == b"hello"


def test_token_reused_across_puts(calls, tmp_path):
    pw = tmp_path / "pass"
    pw.write_text("x", encoding="utf-8")
    c = MangoDriveClient("http://host:5244", pass_file=str(pw))
    assert c.put_bytes("/a", b"1")
    assert c.put_bytes("/b", b"2")
    # 只登录一次
    assert sum(1 for x in calls if x["url"].endswith("/api/auth/login")) == 1


def test_no_credentials_returns_false(calls, monkeypatch):
    monkeypatch.delenv("SLIDEX_TRAINING_UPLOAD_PASS", raising=False)
    c = MangoDriveClient("http://host:5244", pass_file="/nonexistent/pass")
    assert c.put_bytes("/a", b"1") is False
    assert not calls   # 都没登录


def test_http_exception_returns_false(monkeypatch):
    def boom(req, timeout=None):
        raise OSError("network down")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    c = MangoDriveClient("http://host:5244", password="x")
    assert c.put_bytes("/a", b"1") is False


def test_login_rejected_returns_false(monkeypatch):
    class R:
        status = 200

        def read(self):
            return json.dumps({"code": 401, "message": "bad creds"}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: R())
    c = MangoDriveClient("http://host:5244", password="x")
    assert c.put_bytes("/a", b"1") is False


def test_put_file_missing_local(calls, tmp_path):
    c = MangoDriveClient("http://host:5244", password="x")
    assert c.put_file("/a", tmp_path / "nope.bin") is False


def test_database_sync_remote_operations(monkeypatch):
    calls = []

    class RawResponse:
        status = 200

        def read(self):
            return b"remote-bytes"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake(req, timeout=None):
        calls.append({
            "url": req.full_url,
            "method": req.get_method(),
            "headers": dict(req.headers),
            "data": req.data,
        })
        if req.full_url.endswith("/api/auth/login"):
            return FakeResponse(json.dumps({"data": {"token": "TOK"}}).encode())
        if req.full_url.endswith("/api/fs/get"):
            return FakeResponse(json.dumps({"data": {"raw_url": "http://host/raw"}}).encode())
        if req.full_url == "http://host/raw":
            return RawResponse()
        return FakeResponse(json.dumps({"code": 200}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake)
    c = MangoDriveClient("http://host:5244", password="x")
    assert c.ensure_dir("/backups/slidex/20261203")
    assert c.get_bytes("/backups/slidex/20261203/training.db") == b"remote-bytes"
    assert c.remove("/backups/slidex/20261203")
    mkdir = [x for x in calls if x["url"].endswith("/api/fs/mkdir")]
    assert [json.loads(x["data"])["path"] for x in mkdir] == [
        "/backups", "/backups/slidex", "/backups/slidex/20261203"
    ]
    remove = [x for x in calls if x["url"].endswith("/api/fs/remove")][-1]
    assert json.loads(remove["data"]) == {
        "names": ["20261203"], "dir": "/backups/slidex"
    }


def test_list_dir_rejects_malformed_json(monkeypatch):
    class R:
        status = 200

        def read(self):
            return b"[]"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: R())
    c = MangoDriveClient("http://host:5244", password="x")
    assert c.list_dir("/backups") is None


def test_list_dir_accepts_direct_list_response(monkeypatch):
    class R:
        status = 200

        def read(self):
            return json.dumps({"code": 200, "data": [{"name": "dbsync-x", "is_dir": True}]}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake(req, timeout=None):
        if req.full_url.endswith("/api/auth/login"):
            return FakeResponse(json.dumps({"data": {"token": "TOK"}}).encode())
        return R()

    monkeypatch.setattr("urllib.request.urlopen", fake)
    c = MangoDriveClient("http://host:5244", password="x")
    assert c.list_dir("/backups")[0]["name"] == "dbsync-x"


def test_remove_rejects_malformed_json(monkeypatch):
    class R:
        status = 200

        def read(self):
            return b"[]"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: R())
    c = MangoDriveClient("http://host:5244", password="x")
    assert c.remove("/backups/dbsync-x") is False


def test_remove_requires_explicit_success_code(monkeypatch):
    class R:
        status = 200

        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: R())
    c = MangoDriveClient("http://host:5244", password="x")
    assert c.remove("/backups/dbsync-x") is False


def test_list_dir(monkeypatch):
    class R:
        status = 200

        def read(self):
            return json.dumps({
                "code": 200,
                "data": {"content": [{"name": "training", "is_dir": True}]},
            }).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout=None):
        if req.full_url.endswith("/api/auth/login"):
            return FakeResponse(json.dumps({"code": 200, "data": {"token": "TOK"}}).encode())
        return R()

    monkeypatch.setattr("urllib.request.urlopen", fake)
    c = MangoDriveClient("http://host:5244", password="x")
    out = c.list_dir("/training")
    assert out and out[0]["name"] == "training"
