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

import pytest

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
        return FakeResponse(json.dumps({"code": 200}).encode())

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


def _client_with_put_body(monkeypatch, body: bytes):
    """客户端：登录正常，PUT 返回给定响应体（HTTP 200）。"""
    def fake(req, timeout=None):
        if req.full_url.endswith("/api/auth/login"):
            return FakeResponse(json.dumps({"code": 200, "data": {"token": "TOK"}}).encode())
        return FakeResponse(body)
    monkeypatch.setattr("urllib.request.urlopen", fake)
    return MangoDriveClient("http://host:5244", password="x")


def test_put_rejects_http_200_with_business_error(monkeypatch):
    """HTTP 200 但业务 code 非成功 → 必须返回 False（不能光看 HTTP 状态）。"""
    c = _client_with_put_body(monkeypatch, json.dumps({"code": 500, "message": "storage full"}).encode())
    assert c.put_bytes("/archive/x", b"data") is False


def test_put_requires_explicit_success_code(monkeypatch):
    """空/无 code 的响应体不能当成功（与 ensure_dir/remove 口径一致）。"""
    c = _client_with_put_body(monkeypatch, b"{}")
    assert c.put_bytes("/archive/x", b"data") is False
    c2 = _client_with_put_body(monkeypatch, b"")
    assert c2.put_bytes("/archive/x", b"data") is False


def test_put_accepts_code_200_and_0(monkeypatch):
    c = _client_with_put_body(monkeypatch, json.dumps({"code": 200}).encode())
    assert c.put_bytes("/archive/x", b"data") is True
    c2 = _client_with_put_body(monkeypatch, json.dumps({"code": 0}).encode())
    assert c2.put_bytes("/archive/x", b"data") is True


def _verified_client(monkeypatch, *, remote_size, put_body=None, remote_sha=None):
    put_body = put_body if put_body is not None else json.dumps({"code": 200}).encode()

    def fake(req, timeout=None):
        if req.full_url.endswith("/api/auth/login"):
            return FakeResponse(json.dumps({"code": 200, "data": {"token": "TOK"}}).encode())
        if req.full_url.endswith("/api/fs/put"):
            return FakeResponse(put_body)
        if req.full_url.endswith("/api/fs/list"):
            entry = {"name": "x.bin", "is_dir": False, "size": remote_size}
            if remote_sha is not None:
                entry["sha256"] = remote_sha
            return FakeResponse(json.dumps({"code": 200, "data": {"content": [entry]}}).encode())
        return FakeResponse(b"{}")

    monkeypatch.setattr("urllib.request.urlopen", fake)
    return MangoDriveClient("http://host:5244", password="x")


def test_put_file_verified_readback_size_matches(monkeypatch, tmp_path):
    local = tmp_path / "x.bin"
    local.write_bytes(b"hello-data")
    c = _verified_client(monkeypatch, remote_size=len(b"hello-data"))
    assert c.put_file_verified("/archive/x.bin", local) is True


def test_put_file_verified_readback_size_mismatch(monkeypatch, tmp_path):
    local = tmp_path / "x.bin"
    local.write_bytes(b"hello-data")
    c = _verified_client(monkeypatch, remote_size=3)
    assert c.put_file_verified("/archive/x.bin", local, verify_retries=1) is False


def test_put_file_verified_business_error_not_verified(monkeypatch, tmp_path):
    """PUT 业务码错误 → 不进入 readback，直接 False。"""
    local = tmp_path / "x.bin"
    local.write_bytes(b"hello-data")
    c = _verified_client(
        monkeypatch,
        remote_size=len(b"hello-data"),
        put_body=json.dumps({"code": 500}).encode(),
    )
    assert c.put_file_verified("/archive/x.bin", local) is False


def test_put_file_verified_sha_mismatch(monkeypatch, tmp_path):
    local = tmp_path / "x.bin"
    local.write_bytes(b"hello-data")
    c = _verified_client(
        monkeypatch,
        remote_size=len(b"hello-data"),
        remote_sha="0" * 64,
    )
    assert c.put_file_verified("/archive/x.bin", local, verify_retries=1) is False


def test_put_file_verified_retries_until_size_appears(monkeypatch, tmp_path):
    """OpenList 异步提交：前两次读到旧大小，第三次一致 → 成功。"""
    local = tmp_path / "x.bin"
    local.write_bytes(b"hello-data")
    calls = {"n": 0}

    def fake(req, timeout=None):
        if req.full_url.endswith("/api/auth/login"):
            return FakeResponse(json.dumps({"code": 200, "data": {"token": "TOK"}}).encode())
        if req.full_url.endswith("/api/fs/put"):
            return FakeResponse(json.dumps({"code": 200}).encode())
        if req.full_url.endswith("/api/fs/list"):
            calls["n"] += 1
            size = 3 if calls["n"] < 3 else len(b"hello-data")
            return FakeResponse(json.dumps(
                {"code": 200, "data": {"content": [{"name": "x.bin", "is_dir": False, "size": size}]}}
            ).encode())
        return FakeResponse(b"{}")

    monkeypatch.setattr("urllib.request.urlopen", fake)
    c = MangoDriveClient("http://host:5244", password="x")
    assert c.put_file_verified(
        "/archive/x.bin", local, verify_retries=3, verify_poll_s=0.0
    ) is True
    assert calls["n"] == 3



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
