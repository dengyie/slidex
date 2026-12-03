"""mango-drive（OpenList）上传客户端（0.16.8）。

**为什么抽出来**：训练数据上传（`_training.py`）与产物保留归档
（`_retention.py`）是两条独立链路，但打的是同一个后端——OpenList
（`http://10.144.144.3:5244`）+ 同一套凭据（app-slidex 账号，密码在
`/root/.slidex/mango-drive-app.pass`）。两端各写一份登录/PUT 逻辑迟早
漂移（路径前缀、鉴权头、错误语义一旦不一致，归档就会静默丢文件），
所以收敛到本模块，两边共用。

**契约**：
- OpenList 用户根（"/"）映射到 app-slidex 的 base 目录
  （/GooglePool-Secure/Apps/slidex）；``File-Path`` 用**用户相对路径**
  （如 ``/training/<attempt_id>/meta.json``），不是绝对挂载路径。
- 鉴权：``POST /api/auth/login`` 换 token → ``Authorization: <token>``
  （无 "Bearer " 前缀，与 OpenList 实测一致）。
- 上传：``PUT /api/fs/put`` + ``File-Path`` 头 + 原始字节体。
- **任何失败都静默返回 False，绝不抛异常**——本模块被清理链路调用，
  抛异常等于让清理中断、磁盘继续涨；调用方的契约是「上传不成功就
  保留本地原文件，绝不删证据」。

环境变量（与 `_training.py` 同名，沿用同一套配置）：
- ``SLIDEX_TRAINING_UPLOAD_URL``   —— OpenList 端点
- ``SLIDEX_TRAINING_UPLOAD_USER``  —— 账号（默认 app-slidex）
- ``SLIDEX_TRAINING_UPLOAD_PASS_FILE`` —— 密码文件路径（优先）
- ``SLIDEX_TRAINING_UPLOAD_PASS`` —— 密码明文（兜底）
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger(__name__)

DEFAULT_URL = "http://10.144.144.3:5244"
DEFAULT_USER = "app-slidex"
# token 有效期保守取 12h（OpenList 实际更长），避免边界过期
_TOKEN_TTL_S = 3600 * 12


class MangoDriveClient:
    """OpenList 文件客户端。线程安全——token 缓存在实例上。

    同步接口（urllib）而非异步：清理脚本是同步 CLI，训练上传侧已有
    自己的 executor 包装。
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        *,
        user: Optional[str] = None,
        password: Optional[str] = None,
        pass_file: Optional[str] = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("SLIDEX_TRAINING_UPLOAD_URL")
                         or DEFAULT_URL).rstrip("/")
        self.user = user or os.environ.get("SLIDEX_TRAINING_UPLOAD_USER") or DEFAULT_USER
        self._password = password or ""
        self._pass_file = pass_file or os.environ.get("SLIDEX_TRAINING_UPLOAD_PASS_FILE")
        self._token: Optional[str] = None
        self._token_expire = 0.0

    # ── 底层 HTTP（标准库，项目惯例：不引入新依赖） ──────────────

    @staticmethod
    def _http_json(url: str, *, method: str = "POST",
                   headers: Optional[Dict[str, str]] = None,
                   payload: Optional[bytes] = None,
                   timeout: float = 30) -> Dict[str, object]:
        import urllib.request
        req = urllib.request.Request(url, data=payload, method=method,
                                     headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
        return json.loads(body.decode("utf-8")) if body else {}

    @staticmethod
    def _http_put(url: str, *, headers: Dict[str, str], payload: bytes,
                  timeout: float = 30) -> int:
        import urllib.request
        req = urllib.request.Request(url, data=payload, method="PUT", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status

    # ── 鉴权 ──────────────────────────────────────────────────

    def _read_password(self) -> str:
        if self._password:
            return self._password
        if self._pass_file:
            try:
                self._password = Path(self._pass_file).read_text(encoding="utf-8").strip()
            except Exception as exc:
                logger.debug(f"mangodrive: read pass file failed: {exc}")
        return self._password or os.environ.get("SLIDEX_TRAINING_UPLOAD_PASS", "")

    def _fetch_token(self, *, timeout_s: float = 30.0) -> Optional[str]:
        now = time.time()
        if self._token and now < self._token_expire:
            return self._token
        password = self._read_password()
        if not password:
            logger.debug("mangodrive: no upload credentials, skip upload")
            return None
        try:
            data = self._http_json(
                f"{self.base_url}/api/auth/login",
                headers={"Content-Type": "application/json"},
                payload=json.dumps({"username": self.user,
                                     "password": password}).encode("utf-8"),
                timeout=max(1.0, float(timeout_s)),
            )
        except Exception as exc:
            logger.debug(f"mangodrive: login error: {exc}")
            return None
        if not isinstance(data, dict):
            logger.debug("mangodrive: login returned invalid JSON shape")
            return None
        token_data = data.get("data")
        if not isinstance(token_data, dict):
            return None
        token = token_data.get("token")
        if not token:
            logger.debug(f"mangodrive: login failed: {data.get('message')}")
            return None
        self._token = token
        self._token_expire = now + _TOKEN_TTL_S
        return token

    # ── 上传 ──────────────────────────────────────────────────

    def put_bytes(self, remote_path: str, data: bytes, *, timeout_s: float = 30.0) -> bool:
        """上传字节到 ``remote_path``（用户相对路径，如 /training/x/meta.json）。

        返回 True=已确认上传（可安全删本地），False=失败（本地必须保留）。
        """
        token = self._fetch_token(timeout_s=timeout_s)
        if not token:
            return False
        try:
            status = self._http_put(
                f"{self.base_url}/api/fs/put",
                headers={
                    "Authorization": token,
                    "File-Path": remote_path,
                    "Content-Type": "application/octet-stream",
                },
                payload=data,
                timeout=max(1.0, float(timeout_s)),
            )
        except Exception as exc:
            logger.debug(f"mangodrive: put {remote_path} failed: {exc}")
            return False
        if status != 200:
            logger.debug(f"mangodrive: put {remote_path} -> {status}")
            return False
        return True

    def put_file(self, remote_path: str, local_path: Path) -> bool:
        """上传本地文件到 ``remote_path``。读文件失败同样返回 False。"""
        try:
            data = Path(local_path).read_bytes()
        except Exception as exc:
            logger.debug(f"mangodrive: read {local_path} failed: {exc}")
            return False
        return self.put_bytes(remote_path, data)

    def list_dir(self, remote_path: str, *, timeout_s: float = 30.0) -> Optional[list]:
        """列远端目录，规范化 OpenList 两种常见响应形态。"""
        token = self._fetch_token(timeout_s=timeout_s)
        if not token:
            return None
        try:
            data = self._http_json(
                f"{self.base_url}/api/fs/list",
                method="POST",
                headers={"Authorization": token, "Content-Type": "application/json"},
                payload=json.dumps({"path": remote_path, "password": "",
                                    "page": 1, "per_page": 1000}).encode("utf-8"),
                timeout=max(1.0, float(timeout_s)),
            )
        except Exception as exc:
            logger.debug(f"mangodrive: list {remote_path} failed: {exc}")
            return None
        if not isinstance(data, dict):
            return None
        body = data.get("data")
        if isinstance(body, list):
            return body
        content = body.get("content") if isinstance(body, dict) else None
        return content if isinstance(content, list) else None

    def ensure_dir(self, remote_path: str, *, timeout_s: float = 30.0) -> bool:
        """Create a user-relative directory recursively; existing dirs are OK."""
        token = self._fetch_token(timeout_s=timeout_s)
        if not token:
            return False
        parts = [part for part in remote_path.strip("/").split("/") if part]
        current = ""
        for part in parts:
            current += "/" + part
            try:
                data = self._http_json(
                    f"{self.base_url}/api/fs/mkdir",
                    headers={"Authorization": token, "Content-Type": "application/json"},
                    payload=json.dumps({"path": current}).encode("utf-8"),
                    timeout=max(1.0, float(timeout_s)),
                )
            except Exception as exc:
                logger.debug(f"mangodrive: mkdir {current} failed: {exc}")
                # Existing-directory responses differ between OpenList versions;
                # confirm it exists before treating the operation as successful.
                parent, _, name = current.rpartition("/")
                entries = self.list_dir(parent or "/")
                if not entries or not any(
                    isinstance(item, dict) and item.get("name") == name
                    and item.get("is_dir") for item in entries
                ):
                    return False
                continue
            if not isinstance(data, dict):
                return False
            code = data.get("code")
            if code not in (200, 0):
                parent, _, name = current.rpartition("/")
                entries = self.list_dir(parent or "/")
                if not entries or not any(
                    isinstance(item, dict) and item.get("name") == name
                    and item.get("is_dir") for item in entries
                ):
                    return False
        return True

    def get_bytes(self, remote_path: str, *, timeout_s: float = 120.0) -> Optional[bytes]:
        """Read remote file bytes through OpenList fs/get raw_url."""
        token = self._fetch_token(timeout_s=timeout_s)
        if not token:
            return None
        try:
            data = self._http_json(
                f"{self.base_url}/api/fs/get",
                headers={"Authorization": token, "Content-Type": "application/json"},
                payload=json.dumps({"path": remote_path, "password": ""}).encode("utf-8"),
                timeout=max(1.0, float(timeout_s)),
            )
            raw_url = (data.get("data") or {}).get("raw_url")
            if not raw_url:
                return None
            import urllib.request
            req = urllib.request.Request(str(raw_url), method="GET")
            with urllib.request.urlopen(req, timeout=max(1.0, float(timeout_s))) as resp:
                return resp.read()
        except Exception as exc:
            logger.debug(f"mangodrive: get {remote_path} failed: {exc}")
            return None

    def remove(self, remote_path: str, *, timeout_s: float = 30.0) -> bool:
        """Remove one user-relative file or directory."""
        token = self._fetch_token(timeout_s=timeout_s)
        if not token:
            return False
        try:
            parent, _, name = remote_path.rstrip("/").rpartition("/")
            data = self._http_json(
                f"{self.base_url}/api/fs/remove",
                headers={"Authorization": token, "Content-Type": "application/json"},
                payload=json.dumps({"names": [name], "dir": parent or "/"}).encode("utf-8"),
                timeout=max(1.0, float(timeout_s)),
            )
        except Exception as exc:
            logger.debug(f"mangodrive: remove {remote_path} failed: {exc}")
            return False
        return isinstance(data, dict) and data.get("code") in (200, 0)


def make_client() -> MangoDriveClient:
    """按环境变量造客户端（生产/脚本统一入口）。"""
    return MangoDriveClient()


__all__ = ["MangoDriveClient", "make_client", "DEFAULT_URL", "DEFAULT_USER"]
