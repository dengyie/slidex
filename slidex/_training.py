"""训练数据采集器（0.14.3）：挑战图 + 滑动曲线 + 元数据 → 本地落盘 + 异步上传。

目的（用户指令）：高级风控下自动识别失败率上升，把每次挑战的 bg/piece 图、
生成的滑动轨迹、gap/confidence/判定码等元数据存起来，供离线训练识别模型。

设计约束：
- **绝不阻塞求解**：采集走 fire-and-forget，磁盘 IO 在独立线程，上传在
  独立 daemon task；任何异常都吞掉（debug 日志），求解主链路零感知。
- **磁盘有界**：单目录超 SLIDEX_TRAINING_MAX_FILES（默认 2000）时按 mtime
  淘汰最旧样本；上传成功即删本地原件。
- **开关**：SLIDEX_TRAINING_COLLECTOR=1 启用（默认关）。

注意：OpenList 用户根（"/"）映射到 app-slidex 的 base 目录
（/GooglePool-Secure/Apps/slidex），File-Path 用**用户相对路径**（默认
/training/<attempt_id>/...），不是绝对挂载路径。

存储布局（SLIDEX_TRAINING_DIR，默认 ~/.slidex/training）：
    <dir>/<attempt_id>/meta.json       元数据（含相对路径引用）
    <dir>/<attempt_id>/bg.png          背景图（有才落）
    <dir>/<attempt_id>/piece.png       滑块图（有才落）
    <dir>/<attempt_id>/trajectory.json 滑动曲线（有才落）
SQLite 索引（training.db）：attempt 一行，便于检索与上传去重。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from slidex._env import env_bool, env_float, env_int

logger = logging.getLogger(__name__)

COLLECTOR_ENABLED = env_bool("SLIDEX_TRAINING_COLLECTOR", False)

_DIR_ENV = "SLIDEX_TRAINING_DIR"
_MAX_FILES = env_int("SLIDEX_TRAINING_MAX_FILES", 2000, minimum=100)
# 上传并发 1：mango-drive 是聚合盘，串行即可；失败指数退避，最多 3 次
_UPLOAD_RETRIES = 3
_UPLOAD_BACKOFF_S = 5.0


def training_dir() -> Path:
    raw = os.environ.get(_DIR_ENV) or os.path.expanduser("~/.slidex/training")
    return Path(raw)


class TrainingCollector:
    """进程级单例。record_* 全是同步入队（内存 queue），worker 负责磁盘与上传。"""

    def __init__(self) -> None:
        self._queue: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue(maxsize=500)
        self._worker: Optional[asyncio.Task] = None
        self._uploader: Optional[asyncio.Task] = None
        self._upload_queue: "asyncio.Queue[str]" = asyncio.Queue(maxsize=1000)
        self._db_path: Optional[Path] = None
        # 上传配置（env，惰性读）：OpenList mesh 端点 + app-slidex 凭据
        self._upload_token: Optional[str] = None
        self._token_expire = 0.0

    # ── 生命周期 ──────────────────────────────────────────────

    def _ensure_worker(self) -> None:
        if self._worker is not None and not self._worker.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # 无事件循环（纯同步调用），样本留在内存队列外丢弃
        self._db_path = training_dir() / "training.db"
        self._worker = loop.create_task(self._drain_loop(), name="training-collector")
        if env_bool("SLIDEX_TRAINING_UPLOAD", True):
            self._uploader = loop.create_task(self._upload_loop(), name="training-uploader")

    # ── 采集入口（供 mixin/provider 调，永不抛异常） ────────────

    def record_attempt(
        self,
        *,
        provider: str,
        solve_mode: str,
        page_url: str,
        bg_bytes: Optional[bytes] = None,
        piece_bytes: Optional[bytes] = None,
        gap_x: Optional[float] = None,
        confidence: Optional[float] = None,
        travel: Optional[int] = None,
        trajectory: Optional[list] = None,
        archetype: Optional[str] = None,
        slide_code: Optional[int] = None,
        upstream_code: Optional[str] = None,
        success: Optional[bool] = None,
        extra: Optional[Dict[str, Any]] = None,
        attempt_id: Optional[str] = None,
        update: bool = False,
    ) -> str:
        """登记一次挑战样本。返回 attempt_id（哪怕采集未启用也返回，调用方可关联日志）。

        update=True：向已有 attempt 补记字段（轨迹/判定结果）——文件层做字段合并，
        图片不重复落盘；attempt_id 传 update 对应的样本号。
        """
        if attempt_id is None:
            attempt_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        if not COLLECTOR_ENABLED:
            return attempt_id
        sample: Dict[str, Any] = {
            "attempt_id": attempt_id,
            "ts": time.time(),
            "provider": provider,
            "solve_mode": solve_mode,
            "page_url": page_url,
            "gap_x": gap_x,
            "confidence": confidence,
            "travel": travel,
            "trajectory": trajectory,
            "archetype": archetype,
            "slide_code": slide_code,
            "upstream_code": upstream_code,
            "success": success,
            "extra": extra or {},
            "bg": bg_bytes,
            "piece": piece_bytes,
            "update": update,
        }
        self._ensure_worker()
        try:
            self._queue.put_nowait(sample)
        except asyncio.QueueFull:
            logger.debug("training: queue full, sample dropped")
        return attempt_id

    # ── 磁盘 worker（独立线程写文件，避免阻塞事件循环） ──────────

    async def _drain_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            sample = await self._queue.get()
            try:
                await loop.run_in_executor(None, self._persist, sample)
                self._enqueue_upload(sample["attempt_id"])
            except Exception as e:  # 采集失败绝不影响求解
                logger.debug(f"training: persist failed: {e}")

    def _persist(self, sample: Dict[str, Any]) -> None:
        base = training_dir()
        attempt_dir = base / sample["attempt_id"]
        attempt_dir.mkdir(parents=True, exist_ok=True)
        if not sample.get("update"):
            self._evict_old(base)
        meta: Dict[str, Any] = {
            k: v for k, v in sample.items() if k not in ("bg", "piece", "trajectory", "update")
        }
        # 补记模式：合并进已有 meta——新值非 None 覆盖旧值，旧值保留其余字段
        meta_path = attempt_dir / "meta.json"
        if sample.get("update") and meta_path.exists():
            try:
                old = json.loads(meta_path.read_text(encoding="utf-8"))
                merged = dict(old)
                merged.update({k: v for k, v in meta.items() if v is not None})
                meta = merged
            except Exception:
                pass
        # trajectory 单独落文件（可能几百 KB）；补记模式覆盖（拖动只发生一次）
        traj = sample.get("trajectory")
        traj_path = attempt_dir / "trajectory.json"
        if traj is not None:
            traj_path.write_text(json.dumps(traj, ensure_ascii=False), encoding="utf-8")
            meta["has_trajectory"] = True
        elif sample.get("update") and traj_path.exists():
            meta["has_trajectory"] = True
        for key, name in (("bg", "bg.png"), ("piece", "piece.png")):
            raw = sample.get(key)
            fp = attempt_dir / name
            if raw:
                fp.write_bytes(raw)
                meta[f"has_{key}"] = True
            elif sample.get("update") and fp.exists():
                meta[f"has_{key}"] = True
        meta_path.write_text(
            json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        self._db_insert(sample["attempt_id"], sample.get("ts") or time.time(),
                        sample.get("success"), sample.get("provider"),
                        sample.get("confidence"))
        try:
            base.chmod(0o700)
        except Exception:
            pass

    def _evict_old(self, base: Path) -> None:
        dirs = [d for d in base.iterdir() if d.is_dir()] if base.exists() else []
        if len(dirs) < _MAX_FILES:
            return
        dirs.sort(key=lambda d: d.stat().st_mtime)
        for d in dirs[: len(dirs) - _MAX_FILES + 1]:
            import shutil
            shutil.rmtree(d, ignore_errors=True)

    def _db_insert(self, attempt_id: str, ts: float, success: Any,
                   provider: Any, confidence: Any) -> None:
        if self._db_path is None:
            return
        conn = sqlite3.connect(str(self._db_path), timeout=5)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS attempts ("
                "attempt_id TEXT PRIMARY KEY, ts REAL, success INTEGER,"
                "provider TEXT, confidence REAL, uploaded INTEGER DEFAULT 0)"
            )
            conn.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?,0) "
                "ON CONFLICT(attempt_id) DO UPDATE SET "
                "success=COALESCE(excluded.success, success), "
                "confidence=COALESCE(excluded.confidence, confidence)",
                (attempt_id, ts, None if success is None else int(bool(success)),
                 provider, confidence),
            )
            conn.commit()
        finally:
            conn.close()

    # ── mango-drive 上传（app-slidex，失败退避，成功删本地） ─────

    def _enqueue_upload(self, attempt_id: str) -> None:
        if self._uploader is None:
            return
        try:
            self._upload_queue.put_nowait(attempt_id)
        except asyncio.QueueFull:
            pass

    async def _upload_loop(self) -> None:
        base_url = os.environ.get("SLIDEX_TRAINING_UPLOAD_URL", "http://10.144.144.3:5244")
        while True:
            attempt_id = await self._upload_queue.get()
            attempt_dir = training_dir() / attempt_id
            try:
                ok = await self._upload_attempt(base_url, attempt_dir)
            except Exception as e:
                logger.debug(f"training: upload {attempt_id} error: {e}")
                ok = False
            if ok:
                import shutil
                shutil.rmtree(attempt_dir, ignore_errors=True)
                self._mark_uploaded(attempt_id)

    @staticmethod
    def _http_json(url: str, *, method: str = "POST", headers: Dict[str, str] = None,
                   payload: Optional[bytes] = None, timeout: int = 30) -> Dict[str, Any]:
        """标准库 HTTP（项目惯例：solver/pigeonw 同款 urllib），避免引入新依赖。"""
        import urllib.request
        import urllib.error
        req = urllib.request.Request(url, data=payload, method=method, headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
        return json.loads(body.decode("utf-8")) if body else {}

    @staticmethod
    def _http_put(url: str, *, headers: Dict[str, str], payload: bytes,
                  timeout: int = 30) -> int:
        import urllib.request
        req = urllib.request.Request(url, data=payload, method="PUT", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status

    async def _upload_attempt(self, base_url: str, attempt_dir: Path) -> bool:
        if not attempt_dir.exists():
            return True  # 已被淘汰/已传，视为成功
        loop = asyncio.get_running_loop()
        # 阻塞 IO 丢线程池，不占事件循环
        token = await loop.run_in_executor(None, self._fetch_token, base_url)
        if not token:
            return False
        remote_dir = f"{os.environ.get('SLIDEX_TRAINING_UPLOAD_PATH', '/training')}/{attempt_dir.name}"
        for name in ("meta.json", "trajectory.json", "bg.png", "piece.png"):
            fp = attempt_dir / name
            if not fp.exists():
                continue
            status = await loop.run_in_executor(
                None,
                lambda fp=fp: self._http_put(
                    f"{base_url}/api/fs/put",
                    headers={
                        "Authorization": token,
                        "File-Path": f"{remote_dir}/{name}",
                        "Content-Type": "application/octet-stream",
                    },
                    payload=fp.read_bytes(),
                ),
            )
            if status != 200:
                logger.debug(f"training: put {name} -> {status}")
                return False
        return True

    def _fetch_token(self, base_url: str) -> Optional[str]:
        now = time.time()
        if self._upload_token and now < self._token_expire:
            return self._upload_token
        user = os.environ.get("SLIDEX_TRAINING_UPLOAD_USER", "app-slidex")
        pwd_file = os.environ.get("SLIDEX_TRAINING_UPLOAD_PASS_FILE")
        password = ""
        if pwd_file:
            try:
                password = Path(pwd_file).read_text(encoding="utf-8").strip()
            except Exception as e:
                logger.debug(f"training: read pass file failed: {e}")
        if not password:
            password = os.environ.get("SLIDEX_TRAINING_UPLOAD_PASS", "")
        if not password:
            logger.debug("training: no upload credentials, skip upload")
            return None
        try:
            data = self._http_json(
                f"{base_url}/api/auth/login",
                headers={"Content-Type": "application/json"},
                payload=json.dumps({"username": user, "password": password}).encode("utf-8"),
            )
        except Exception as e:
            logger.debug(f"training: login error: {e}")
            return None
        token = (data.get("data") or {}).get("token")
        if not token:
            logger.debug(f"training: login failed: {data.get('message')}")
            return None
        self._upload_token = token
        self._token_expire = now + 3600 * 12
        return token

    def _mark_uploaded(self, attempt_id: str) -> None:
        if self._db_path is None or not self._db_path.exists():
            return
        try:
            conn = sqlite3.connect(str(self._db_path), timeout=5)
            try:
                conn.execute(
                    "UPDATE attempts SET uploaded=1 WHERE attempt_id=?", (attempt_id,)
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            logger.debug(f"training: mark uploaded failed: {e}")


# 进程级单例；求解链路直接 from slidex._training import collector
collector = TrainingCollector()
