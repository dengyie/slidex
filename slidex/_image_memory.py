#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""图像指纹记忆库（0.15.0）：同一张挑战图 → 复用已验证的缺口 + 成功手势。

需求（2026-11-28）：slidex 遇到的图越来越多，但每张都是现算——同图重复出现
时重新跑 OpenCV 检测、重新生成手势，之前已验证成功的缺口与手势全部丢弃。
本模块把 (bg_hash, piece_hash, gap_x) → 成功手势落 SQLite，下次命中直接复用。

设计要点：
- 指纹 = dHash 64bit（cv2 实现，抗 PNG/JPEG 重编码与轻微缩放）。背景图
  dHash 为主键（承载图内容绝大部分信息），拼图块 dHash 为次键。
- 命中分级：精确 (bg_hash, piece_hash) → 复用缺口 + 手势骨架（按 R8 个体化
  加时间缩放与 AR(1) 路径噪声后回放，绝不逐字节重放——重复样本会被风控
  记指纹，语义与 _gestures.py 的 R8 回放个体化一致）；仅 bg 命中（piece
  汉明距离超阈值）→ 只复用缺口位置，手势仍走 GestureSession。
- 降级：命中复用后连续失败 MAX_CONSEC_FAILS 次 → 该记录的手势不再返回
  （只复用缺口）；复用成功则 fail 计数清零。
- 纪律：所有查询/写入 try-except 全包，任何失败静默降级返回 None，绝不影响
  求解（与 _training.py 同纪律）。
- 线程模型：每次操作开短连接（sqlite3.connect），WAL 模式。求解链调用频度
  低（每次尝试最多 1 查 1 写），短连接开销可忽略，且免去跨线程共享连接的
  check_same_thread 约束。
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from loguru import logger

# 命中复用连续失败 N 次后，手势降级为只复用缺口（图同但缺口检测同值也可能
# 是巧合——风控侧变化导致的失败会污染手势，降级止损）。
MAX_CONSEC_FAILS = 3

_SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS image_solutions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bg_hash TEXT NOT NULL,
    piece_hash TEXT NOT NULL,
    gap_x REAL NOT NULL,
    confidence REAL,
    travel REAL NOT NULL,
    track_width_px REAL,
    gesture_points TEXT,
    gesture_archetype TEXT,
    provider TEXT,
    success_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    consec_fails INTEGER NOT NULL DEFAULT 0,
    last_used REAL,
    last_success REAL,
    created_at REAL NOT NULL,
    UNIQUE(bg_hash, piece_hash, gap_x)
)
"""

_INDEX = """
CREATE INDEX IF NOT EXISTS idx_image_solutions_bg
ON image_solutions(bg_hash)
"""

# 淘汰上限（0.15.1）：表无界增长会让 lookup 全表扫描随行数线性变慢，与
# _training._MAX_FILES / 轨迹池 max_per_cookie 同一治理纪律。超限时按
# created_at 淘汰最旧**未验证**行（success_count=0 的行还没有复用价值，
# 已验证行是记忆库的资产，最后才动）。
_MAX_ROWS = 5000


# ── 指纹 ──────────────────────────────────────────────────────

def dhash64(img_bytes: bytes) -> Optional[str]:
    """bytes → dHash 64bit hex（16 位）。解码失败返回 None。

    dHash（difference hash）：缩到 9×8 灰度，横向相邻像素亮度比较。对
    PNG→JPEG 重编码、轻微缩放鲁棒；两张不同的挑战图 64bit 全撞概率极低。
    """
    try:
        arr = np.frombuffer(img_bytes, np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None or img.size == 0:
            return None
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        resized = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
        # diff[:, 0] 是每行相邻像素差：左 > 右 → bit 1
        diff = resized[:, 1:] > resized[:, :-1]
        bits = diff.flatten()
        value = 0
        for bit in bits:
            value = (value << 1) | int(bit)
        return f"{value:016x}"
    except Exception:
        return None


def hamming_hex(a: str, b: str) -> int:
    """两个 16 位 hex 哈希的汉明距离；格式非法返回 64（视为最不相似）。"""
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except (ValueError, TypeError):
        return 64


# ── 记录结构与存取 ────────────────────────────────────────────

@dataclass
class ImageMemoryHit:
    """lookup 命中结果。reuse_gesture=False 时只复用缺口。"""

    hit_id: int
    gap_x: float
    travel: float
    confidence: Optional[float]
    track_width_px: Optional[float]
    gesture_points: Optional[List[List[float]]]
    gesture_archetype: Optional[str]
    provider: Optional[str]
    reuse_gesture: bool


def _decode_gesture_points(raw: Any) -> Optional[List[List[float]]]:
    try:
        pts = json.loads(raw)
        if not isinstance(pts, list) or not pts:
            return None
        rows = [
            [float(p[0]), float(p[1]) if len(p) > 1 else 0.0,
             float(p[2]) if len(p) > 2 else 0.0]
            for p in pts
        ]
        return rows if rows else None
    except Exception:
        return None


class ImageMemoryStore:
    """图像指纹 → 缺口 + 手势 的 SQLite 存取。所有公开方法永不抛异常。"""

    def __init__(self, db_path: Optional[str] = None,
                 hamming_threshold: int = 6) -> None:
        self.db_path = db_path or os.path.expanduser("~/.slidex/image_memory.db")
        self.hamming_threshold = max(0, int(hamming_threshold))

    # ── 连接 ──────────────────────────────────────────────
    def _connect(self) -> sqlite3.Connection:
        parent = os.path.dirname(self.db_path)
        if parent:
            # 自定义 db 路径的父目录不存在时 sqlite3.connect 会直接抛——
            # 上层静默吞掉后功能表现为"永久关闭"且无日志可查（review 0.15.1）。
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=3.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=3000")
        self._migrate(conn)
        conn.execute(_INDEX)
        conn.commit()
        return conn

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """schema 版本迁移：CREATE IF NOT EXISTS 不会给存量表加列，首次改
        schema 必须走这里（否则线上库静默缺列、所有 SQL 报错、功能全灭）。
        升级方式：_SCHEMA_VERSION +1，并在下面按旧版本号补 ALTER。"""
        version = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        if version == _SCHEMA_VERSION:
            return
        conn.execute(_SCHEMA)
        if version < 1:
            # v1 基线：无存量旧库需要补列（1.0 前的库由 CREATE 覆盖或空表）。
            pass
        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def _evict_overflow(self, conn: sqlite3.Connection) -> None:
        """行数超 _MAX_ROWS 时淘汰最旧未验证行，不够再动已验证行。"""
        try:
            total = int(conn.execute("SELECT COUNT(*) FROM image_solutions").fetchone()[0])
            if total < _MAX_ROWS:
                return
            excess = total - _MAX_ROWS + 1
            conn.execute(
                """
                DELETE FROM image_solutions WHERE id IN (
                    SELECT id FROM image_solutions
                    WHERE success_count = 0
                    ORDER BY created_at ASC LIMIT ?
                )
                """,
                (excess,),
            )
            still = int(conn.execute("SELECT COUNT(*) FROM image_solutions").fetchone()[0])
            if still >= _MAX_ROWS:
                conn.execute(
                    """
                    DELETE FROM image_solutions WHERE id IN (
                        SELECT id FROM image_solutions
                        ORDER BY created_at ASC LIMIT ?
                    )
                    """,
                    (still - _MAX_ROWS + 1,),
                )
        except Exception as e:
            logger.debug(f"[ImageMemory] evict failed: {e}")

    # ── 查询 ──────────────────────────────────────────────
    def lookup(self, bg_bytes: bytes, piece_bytes: bytes,
               track_width_px: Optional[float] = None,
               provider: Optional[str] = None) -> Optional[ImageMemoryHit]:
        """查同图已验证解。指纹都在阈值内命中；piece 精确一致才复用手势。

        指纹匹配：全表候选按汉明距离兜底（JPEG 重编码 / 轻微缩放会让 dHash
        漂 1~4 bit，生产里同图不同次抽取的字节几乎不会逐位相同）。可复用
        手势的门槛：piece 精确一致（手势与拼图缺口位置强耦合）、success_count
        > 0 且 consec_fails < MAX_CONSEC_FAILS。同图多条时按（bg 距离小 >
        piece 距离小 > 同 provider 优先 > success_count 多 > last_used 新）选。

        provider 过滤：不同厂商的挑战图可能撞哈希（裁剪素材同源），而缺口
        坐标/手势语义互不通用——给了 provider 就只在该厂商的行内匹配
        （0.15.1 review P3；存量行 provider 为 NULL 时不淘汰，保持可命中）。
        """
        try:
            bg_hash = dhash64(bg_bytes)
            if not bg_hash:
                return None
            piece_hash = dhash64(piece_bytes) or ""
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT id, bg_hash, piece_hash, gap_x, travel, confidence,
                           track_width_px, gesture_points, gesture_archetype,
                           provider, success_count, consec_fails, last_used
                    FROM image_solutions
                    WHERE success_count > 0
                    """
                ).fetchall()
            finally:
                conn.close()
            if not rows:
                return None

            def _key(row: Tuple) -> Tuple:
                (bh, ph, gap_x, prov, *_rest) = (row[1], row[2], row[3], row[9])
                return (
                    hamming_hex(bh, bg_hash),
                    hamming_hex(ph, piece_hash),
                    0 if (provider and prov == provider) else 1,
                    -int(row[10] or 0),
                    -(row[12] or 0.0),
                )

            # 只保留距离都在阈值内的候选（bg 与 piece 同阈值；bit 全错的记录
            # 不是同图，留给精确键之外的新条目）。provider 过滤同理。
            candidates = [
                r for r in rows
                if hamming_hex(r[1], bg_hash) <= self.hamming_threshold
                and hamming_hex(r[2], piece_hash) <= self.hamming_threshold
                and (not provider or not r[9] or r[9] == provider)
            ]
            if not candidates:
                return None
            candidates.sort(key=_key)
            best = candidates[0]
            (hit_id, bh, ph, gap_x, travel, confidence, tw,
             points_raw, archetype, provider, success_count, consec_fails,
             _last_used) = best

            # 缺口有效性：track_width 已知时不返回会出界的缺口（图同但渲染
            # 宽度不同的站点变体）。
            if track_width_px and float(track_width_px) > 0 and gap_x >= float(track_width_px):
                return None

            reuse_gesture = (
                hamming_hex(ph, piece_hash) == 0
                and bool(points_raw)
                and int(consec_fails or 0) < MAX_CONSEC_FAILS
            )
            hit = ImageMemoryHit(
                hit_id=int(hit_id),
                gap_x=float(gap_x),
                travel=float(travel or 0.0),
                confidence=float(confidence) if confidence is not None else None,
                track_width_px=float(tw) if tw is not None else None,
                gesture_points=_decode_gesture_points(points_raw) if reuse_gesture else None,
                gesture_archetype=str(archetype) if reuse_gesture and archetype else None,
                provider=provider,
                reuse_gesture=reuse_gesture,
            )
            logger.info(
                f"[ImageMemory] hit id={hit_id} gap_x={gap_x:.0f} "
                f"bg_dist={hamming_hex(bh, bg_hash)} "
                f"piece_dist={hamming_hex(ph, piece_hash)} "
                f"reuse_gesture={reuse_gesture} "
                f"success={success_count} consec_fails={consec_fails}"
            )
            return hit
        except Exception as e:
            logger.debug(f"[ImageMemory] lookup failed: {e}")
            return None

    # ── 写入 ──────────────────────────────────────────────
    def record_success(self, *, bg_bytes: bytes, piece_bytes: bytes,
                       gap_x: float, travel: float,
                       points: Optional[List[List[float]]] = None,
                       archetype: Optional[str] = None,
                       provider: Optional[str] = None,
                       confidence: Optional[float] = None,
                       track_width_px: Optional[float] = None) -> Optional[int]:
        """记录一次成功解（upsert：同指纹同缺口则刷新手势与计数）。返回 hit_id。

        NaN/Inf 设防（0.15.1 review P1，与 _trajectory_pool 同纪律）：gap_x
        非有限值入库后 UNIQUE(gap_x) 冲突判定退化为逐行必不等（NaN != NaN），
        同图同缺口会无限堆积行；points 坐标非有限值会在回放重标定时产生
        NaN 路径点。一律拒绝入伙。
        """
        try:
            bg_hash = dhash64(bg_bytes)
            if not bg_hash:
                return None
            piece_hash = dhash64(piece_bytes) or ""
            try:
                gap_x_f = float(gap_x)
                travel_f = float(travel)
            except (TypeError, ValueError):
                return None
            if not (math.isfinite(gap_x_f) and math.isfinite(travel_f)):
                logger.warning(f"[ImageMemory] reject non-finite gap_x/travel: {gap_x!r}/{travel!r}")
                return None
            rows = None
            if points:
                try:
                    rows = [[float(p[0]), float(p[1]) if len(p) > 1 else 0.0,
                             float(p[2]) if len(p) > 2 else 0.0] for p in points]
                    if not all(math.isfinite(v) for row in rows for v in row):
                        raise ValueError("non-finite coordinate")
                except (TypeError, ValueError, IndexError) as e:
                    logger.warning(f"[ImageMemory] reject invalid gesture points: {e}")
                    rows = None
            now = time.time()
            conn = self._connect()
            try:
                self._evict_overflow(conn)
                cur = conn.execute(
                    """
                    INSERT INTO image_solutions
                        (bg_hash, piece_hash, gap_x, confidence, travel, track_width_px,
                         gesture_points, gesture_archetype, provider,
                         success_count, fail_count, consec_fails,
                         last_used, last_success, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, 0, ?, ?, ?)
                    ON CONFLICT(bg_hash, piece_hash, gap_x) DO UPDATE SET
                        gesture_points = COALESCE(excluded.gesture_points, gesture_points),
                        gesture_archetype = COALESCE(excluded.gesture_archetype, gesture_archetype),
                        success_count = success_count + 1,
                        consec_fails = 0,
                        last_used = excluded.last_used,
                        last_success = excluded.last_success,
                        confidence = COALESCE(excluded.confidence, confidence)
                    """,
                    (bg_hash, piece_hash, gap_x_f, confidence, travel_f,
                     track_width_px,
                     json.dumps(rows) if rows else None,
                     archetype, provider, now, now, now),
                )
                conn.commit()
                hit_id = int(cur.lastrowid or 0)
                if not hit_id:
                    # upsert 走 DO UPDATE 分支时 lastrowid 是陈旧值/0（sqlite
                    # 语义），按唯一键回查真实行 id。
                    row = conn.execute(
                        "SELECT id FROM image_solutions WHERE bg_hash=? AND piece_hash=? AND gap_x=?",
                        (bg_hash, piece_hash, gap_x_f),
                    ).fetchone()
                    hit_id = int(row[0]) if row else 0
                logger.info(
                    f"[ImageMemory] recorded success id={hit_id} gap_x={gap_x_f:.0f} "
                    f"travel={travel_f:.0f} pts={len(rows or [])}"
                )
                return hit_id or None
            finally:
                conn.close()
        except Exception as e:
            logger.debug(f"[ImageMemory] record_success failed: {e}")
            return None

    def record_reuse_result(self, hit_id: int, success: bool) -> None:
        """命中复用后的成败记账：成功清零连败并 touch LRU；失败累加连败，
        达 MAX_CONSEC_FAILS 后 lookup 自然降级为只复用缺口。"""
        if not hit_id:
            return
        try:
            now = time.time()
            conn = self._connect()
            try:
                if success:
                    conn.execute(
                        """
                        UPDATE image_solutions
                        SET success_count = success_count + 1,
                            consec_fails = 0,
                            last_used = ?,
                            last_success = ?
                        WHERE id = ?
                        """,
                        (now, now, int(hit_id)),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE image_solutions
                        SET fail_count = fail_count + 1,
                            consec_fails = consec_fails + 1
                        WHERE id = ?
                        """,
                        (int(hit_id),),
                    )
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            logger.debug(f"[ImageMemory] record_reuse_result failed: {e}")

    def get_stats(self) -> Dict[str, Any]:
        """库规模统计（诊断用）。失败静默返回空 dict。"""
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT COUNT(*),
                           SUM(CASE WHEN success_count > 0 THEN 1 ELSE 0 END),
                           SUM(CASE WHEN gesture_points IS NOT NULL THEN 1 ELSE 0 END)
                    FROM image_solutions
                    """
                ).fetchone()
                return {
                    "total": int(row[0] or 0),
                    "verified": int(row[1] or 0),
                    "with_gesture": int(row[2] or 0),
                }
            finally:
                conn.close()
        except Exception:
            return {}


# ── 进程级单例 ────────────────────────────────────────────────

_STORE: Optional[ImageMemoryStore] = None
_STORE_INITED = False


def get_image_memory_store(config: Any = None) -> Optional[ImageMemoryStore]:
    """按 config/env 惰性构造单例；关闭时返回 None（进程级只决定一次）。

    配置来源优先级（0.15.1 接线，消除 config.py 字段死路径——0.11.0 轨迹池
    教训：旋钮暴露了但构造方从不消费，线上设了 env 也不生效）：
    1. 显式传入的 SlidexConfig（solver/api 已有 from_env 的实例）
    2. env 直读（独立运行 / 测试 monkeypatch 场景，行为与 0.15.0 一致）
    config 存在时其字段优先；字段为默认值即视为"未设置"再落 env，因此
    SLIDEX_IMAGE_MEMORY_* env 在两种形态下都有效。
    """
    global _STORE, _STORE_INITED
    if _STORE_INITED:
        return _STORE
    _STORE_INITED = True
    from slidex._env import env_bool, parse_int
    enabled = env_bool("SLIDEX_IMAGE_MEMORY_ENABLED", True)
    db_path = os.environ.get("SLIDEX_IMAGE_MEMORY_DB") or None
    threshold = parse_int(os.environ.get("SLIDEX_IMAGE_MEMORY_HAMMING", ""), 6)
    if config is not None:
        cfg_enabled = getattr(config, "image_memory_enabled", None)
        if cfg_enabled is not None:
            enabled = bool(cfg_enabled)
        cfg_db = getattr(config, "image_memory_db", None)
        if cfg_db:
            db_path = cfg_db
        cfg_threshold = getattr(config, "image_memory_hamming", None)
        try:
            if cfg_threshold is not None and int(cfg_threshold) >= 0:
                threshold = int(cfg_threshold)
        except (TypeError, ValueError):
            pass
    if not enabled:
        logger.info("[ImageMemory] disabled (config/env knob)")
        return None
    _STORE = ImageMemoryStore(db_path=db_path, hamming_threshold=threshold)
    logger.debug(f"[ImageMemory] store ready at {_STORE.db_path}")
    return _STORE


def reset_image_memory_store() -> None:
    """测试钩子：清空单例缓存（env 改动后需重读）。"""
    global _STORE, _STORE_INITED
    _STORE = None
    _STORE_INITED = False


__all__ = [
    "ImageMemoryHit",
    "ImageMemoryStore",
    "MAX_CONSEC_FAILS",
    "dhash64",
    "get_image_memory_store",
    "hamming_hex",
    "reset_image_memory_store",
]
