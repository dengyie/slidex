"""Provider-aware SliderSolver integration layer"""

import inspect
from typing import Any, Optional, Tuple, Dict
import random

from loguru import logger
from playwright.async_api import Page

from slidex.providers import ProviderRegistry, CaptchaProvider
from slidex.providers.builtin import *  # auto-register built-in providers
from slidex._drag import DragDispatchError
from slidex._gestures import GestureSession
from slidex._slide_geometry import clamp_travel
from slidex._cookies import select_cookies_for_url
from slidex._slide_result import is_punish_slide_code


def _image_memory(config: Any = None):
    """惰性取图像记忆库单例；未启用/导入失败返回 None，求解主链路零感知。

    config 传 SlidexConfig 时字段优先于 env（0.15.1 接线）；None 则 env 直读。
    """
    try:
        from slidex._image_memory import get_image_memory_store
        return get_image_memory_store(config)
    except Exception:
        return None


def _training_collector():
    """惰性取采集器单例；未启用/导入失败返回 None，求解主链路零感知。"""
    try:
        from slidex._training import collector, COLLECTOR_ENABLED
        return collector if COLLECTOR_ENABLED else None
    except Exception:
        return None


class ProviderSolverMixin:
    # 300（other-punish）后的重拖次数上限：等价 scratch.js verifyRefresh 循环
    PROVIDER_SLIDE_RETRIES = 3

    """
    Provider 集成 Mixin，为 SliderSolver 添加 provider 支持。

    使用方式：
      solver = SliderSolver(provider="auto")  # 自动检测
      solver = SliderSolver(provider="geetest")  # 手动指定
      solver = SliderSolver(selectors={...})  # 向后兼容：使用 legacy 模式
    """

    def __init__(self, provider: Optional[str] = None, **kwargs):
        self._provider_name = provider
        self._provider: Optional[CaptchaProvider] = None
        self._use_provider_mode = provider is not None
        # R7 回执语义：最近一次 provider 结果的上游码/放行确认
        self.last_upstream_code: Optional[str] = None
        self.last_verified: Optional[bool] = None
        super().__init__(**kwargs)

    async def _detect_and_init_provider(self, page: Page) -> bool:
        """检测并初始化 provider"""
        if not self._use_provider_mode:
            return False

        if self._provider_name == "auto":
            # 自动检测
            self._provider = await ProviderRegistry.auto_detect(page)
            if not self._provider:
                logger.warning(f"[{self.pure_user_id}] auto-detect failed, falling back to legacy mode")
                self._emit_telemetry_event("provider_detect_failed", provider_name="auto")
                return False
            logger.info(f"[{self.pure_user_id}] detected provider: {self._provider.name}")
            self._emit_telemetry_event("provider_selected", provider_name=self._provider.name, selected_by="auto")
        else:
            # 手动指定
            try:
                self._provider = ProviderRegistry.get(self._provider_name)
                logger.info(f"[{self.pure_user_id}] using provider: {self._provider.name}")
                self._emit_telemetry_event("provider_selected", provider_name=self._provider.name, selected_by="manual")
            except ValueError as e:
                logger.error(f"[{self.pure_user_id}] {e}")
                self._emit_telemetry_event("provider_init_failed", provider_name=self._provider_name, reason=str(e))
                return False

        # 调用 provider 初始化钩子
        try:
            await self._provider.on_init(page)
        except Exception as e:
            logger.warning(f"[{self.pure_user_id}] provider on_init failed: {e}, falling back to legacy")
            self._emit_telemetry_event("provider_init_failed", provider_name=self._provider.name, reason=str(e))
            self._provider = None  # 清空 provider，回退到 legacy
            return False  # 初始化失败，回退到 legacy 模式
        return True

    async def _solve_with_provider(self, page: Page) -> Tuple[bool, Optional[Dict]]:
        """使用 provider 求解"""
        if not self._provider:
            raise RuntimeError("Provider not initialized")

        audit = self._install_url_audit(page)
        try:
            session = GestureSession(
                getattr(self, "_trajectory_pool", None),
                getattr(self, "pure_user_id", "default"),
                getattr(self, "trajectory_mode", "auto"),
            )
            last_code = None
            result = None
            # 一次 solve 只建一个 GestureSession；环内每次 attempt 先 next 再只播 plan。
            for attempt in range(1, self.PROVIDER_SLIDE_RETRIES + 1):
                # 0. 过期挑战前置检查（0.16.9）
                #
                # 2026-11-30 z.ai 17 连败取证：挑战会话 10s 过期（z.ai 配置
                # timeout=1e4），调用方给人工 30s 窗口 → slidex 接手时挑战已死。
                # 过期态 detect() 仍命中 popup → provider 被选中 → locate 抛
                # "knob not found" → 落 legacy 路径（选择器永远匹配不到 aliyun
                # knob）→ slider_not_found → 300s manual_wait 烧满预算。
                #
                # 这里在**定位之前**识别过期并恢复（关弹窗 → 重武装新挑战），
                # 杜绝徒劳拖拽与 legacy 空转。
                #
                # attempt 1 也要查：过期挑战是**接手即过期**（人工 30s 窗口 >
                # 挑战 10s 寿命），等 locate 抛错再判会白等一轮定位超时
                # （locate_elements 内部等 knob 可见要 10s）。代价只是一次
                # evaluate（读一次快照），换来的是过期态立即进恢复。
                #
                # 判据必须是**严格 True**：provider 若没有实现 is_expired（或
                # 用 Mock 替身），返回值可能是 Mock/AsyncMock 这类 truthy
                # 对象——把它当"已过期"会误关弹窗、误停求解。
                expired = False
                is_expired = getattr(self._provider, "is_expired", None)
                if callable(is_expired):
                    try:
                        expired = (await is_expired(page)) is True
                    except Exception as e:
                        logger.debug(f"[{self.pure_user_id}] expired check failed: {e}")
                if expired:
                    self._emit_telemetry_event(
                        "provider_challenge_expired",
                        provider_name=self._provider.name,
                        attempt=attempt,
                    )
                    recover_expired = getattr(self._provider, "recover_expired", None)
                    if attempt < self.PROVIDER_SLIDE_RETRIES and callable(recover_expired):
                        logger.warning(
                            f"[{self.pure_user_id}] challenge expired "
                            f"(attempt {attempt}) -> closing popup and re-arming"
                        )
                        if await recover_expired(page):
                            continue  # 新挑战就位，进下一轮 attempt
                        logger.debug(
                            f"[{self.pure_user_id}] expired challenge recovery failed, stopping"
                        )
                    break

                # 1. 定位元素
                try:
                    elements = await self._provider.locate_elements(page)
                except Exception as e:
                    # "Slider button/track not found"（挑战 iframe 被拆除后 scope
                    # 失效，或新 iframe 未渲染）：这是"该停了"的信号，不是可重试
                    # 错误——降级为定位失败走被动路径，不重试定位、不打 error 堆栈
                    logger.warning(
                        f"[{self.pure_user_id}] elements not locatable (attempt {attempt}): {e}"
                    )
                    self._emit_telemetry_event(
                        "provider_locate_failed", provider_name=self._provider.name, reason=str(e)
                    )
                    # 0.16.9：locate 失败可能是**过期**导致的（knob 被 SDK 移除）。
                    # 过期态下 legacy 路径必然失败（选择器不匹配 aliyun knob），
                    # 必须就地恢复而不是落 legacy 烧预算。
                    # 同样要求严格 True（Mock 替身返回 truthy 对象不得误判）。
                    is_expired = getattr(self._provider, "is_expired", None)
                    expired = False
                    if callable(is_expired):
                        try:
                            expired = (await is_expired(page)) is True
                        except Exception:
                            expired = False
                    if expired:
                        self._emit_telemetry_event(
                            "provider_challenge_expired",
                            provider_name=self._provider.name,
                            attempt=attempt,
                            detected_at="locate_failed",
                        )
                        logger.warning(
                            f"[{self.pure_user_id}] locate failed because challenge "
                            f"expired (attempt {attempt}) -> recovering"
                        )
                        recover_expired = getattr(self._provider, "recover_expired", None)
                        if attempt < self.PROVIDER_SLIDE_RETRIES and callable(recover_expired):
                            if await recover_expired(page):
                                continue  # 新挑战就位，进下一轮 attempt
                        break
                    return False, None
                if not elements:
                    logger.warning(f"[{self.pure_user_id}] elements not found (attempt {attempt})")
                    return False, None
                metadata_str = f", metadata={elements.metadata}" if elements.metadata else ""
                logger.debug(f"[{self.pure_user_id}] elements located, track_width={elements.track_width_px}px{metadata_str}")

                # scale 型（nc.js"拖到最右边"）没有缺口：travel=轨道满行程，
                # 图像匹配出的"缺口"是背景纹理伪匹配（生产实测恒 87px/conf 0.31）
                slider_type = (elements.metadata or {}).get("slider_type")
                # 图像记忆库状态按 attempt 重置（0.15.1 review P1）：scale 型
                # 不经过 _jigsaw_travel_and_points，若上一 attempt 是拼图且留下
                # 命中，这里不清掉会把错图手势套到 scale 滑块上、成功时错记。
                self._image_memory_hit = None
                self._last_memory_gap_x = None
                self._last_challenge_images = (None, None)
                # gap 归因 debug 按 attempt 重置（0.16.6 review P3-7）：provider
                # 实例长驻（station 服务进程），素材抓取等早退路径不经过 find_gap
                # 时，残留的上一轮 debug 会把旧挑战的 arbitrated/smooth_conf
                # 张冠李戴到本轮归因日志上。
                if hasattr(self._provider, "_last_gap_debug"):
                    self._provider._last_gap_debug = {}
                if slider_type == "scale":
                    btn_box = await elements.slider_btn.bounding_box()
                    track_box = await elements.slider_track.bounding_box()
                    if not btn_box or not track_box:
                        logger.warning(f"[{self.pure_user_id}] scale slider: cannot get boxes")
                        self._emit_telemetry_event("provider_gap_not_found", provider_name=self._provider.name)
                        return False, None
                    travel = int(max(0.0, track_box["width"] - btn_box["width"]))
                    logger.info(
                        f"[{self.pure_user_id}] scale slider detected: travel=full {travel}px "
                        f"(track={track_box['width']:.0f}, btn={btn_box['width']:.0f})"
                    )
                    self._emit_telemetry_event(
                        "distance_detected",
                        distance=travel,
                        source="provider",
                        provider_name=self._provider.name,
                        slider_type="scale",
                    )
                    points = None  # 走手势库
                else:
                    travel, points = await self._jigsaw_travel_and_points(page, elements)

                if travel is None or travel <= 0:
                    # 0.16.7：检测类失败（gap=0 等）≠ 风控拒绝——弹窗还开着，
                    # 同素材重检测只会复刻同一结果。点 SDK 刷新按钮重掷素材
                    # （弹窗内，比关弹窗重武装快）；此前直接 return 落 legacy
                    # 烧预算（实弹 21:46 取证）。
                    logger.warning(
                        f"[{self.pure_user_id}] cannot determine travel "
                        f"(travel={travel}) -> refreshing challenge"
                    )
                    if attempt < self.PROVIDER_SLIDE_RETRIES and hasattr(
                        self._provider, "refresh_challenge"
                    ):
                        try:
                            if await self._provider.refresh_challenge(page):
                                continue  # 新素材就位，进下一轮 attempt
                        except Exception as e:
                            logger.debug(f"[{self.pure_user_id}] refresh_challenge error: {e}")
                    return False, None

                plan = self._memory_gesture_plan(session, float(travel), last_code)
                if plan is None:
                    plan = session.next(float(travel), last_code)
                if plan is None:
                    logger.warning(f"[{self.pure_user_id}] gesture session exhausted (attempt {attempt})")
                    break
                points = list(plan.points)
                logger.debug(
                    f"[{self.pure_user_id}] gesture {plan.archetype} "
                    f"({len(points)} points, extra_overshoot={plan.extra_overshoot})"
                )

                try:
                    await self._install_net_tap(page)
                    await self._call_perform_slide(
                        page, elements, travel, points, plan,
                    )
                    self._record_training_trajectory(points, plan.archetype, travel)
                    logger.debug(f"[{self.pure_user_id}] slide performed")

                    result = await self._provider.get_result(page, timeout_ms=5000)
                except DragDispatchError as e:
                    logger.warning(
                        f"[{self.pure_user_id}] CDP drag dispatch failed: {e}; "
                        "aborting rather than locking the same gesture family"
                    )
                    break
                finally:
                    await self._provider.cleanup_after_result(page)
                last_code = result.code if getattr(result, "code", None) is not None else -1
                self.last_slide_code = last_code
                # R7：透传上游拒绝码与回执语义（F001 类 → 换新会话；F015 类 → 重取图）
                self.last_upstream_code = getattr(result, "upstream_code", None)
                self.last_verified = getattr(result, "verified", None)
                self._record_training_result(result, attempt)
                # 图像记忆库记账（0.15.0）：命中复用的成败走降级控制；首次成功
                # 落 (指纹, 缺口, 手势)。失败清暂存，避免下次 attempt 误记旧图。
                if getattr(self, "_image_memory_hit", None) is not None:
                    self._record_memory_reuse_result(result)
                elif result.success:
                    self._record_memory_success(points, plan.archetype, travel)
                if not result.success:
                    self._last_memory_gap_x = None
                if result.success:
                    logger.success(f"[{self.pure_user_id}] provider solve success! (attempt={attempt})")
                    break
                logger.warning(f"[{self.pure_user_id}] provider solve failed (attempt={attempt}): {result.error}")
                self._emit_telemetry_event(
                    "provider_result",
                    provider_name=self._provider.name,
                    success=result.success,
                    error=result.error,
                    cookie_count=len(result.cookies or {}),
                    attempt=attempt,
                )
                if is_punish_slide_code(last_code):
                    # 300 = other-punish：设备/会话被判罚，与轨迹无关。等
                    # verifyRefresh 重建滑块再拖只会追加风控确认样本——立即停止
                    # 自动拖动，上层会走被动恢复（票据收割 / 手动等待）。
                    logger.warning(
                        f"[{self.pure_user_id}] slide code={last_code} (other-punish) — "
                        "device/session penalized, stopping auto drags; entering passive recovery"
                    )
                    self._emit_telemetry_event(
                        "slide_punish_stop", slide_code=last_code, attempt=attempt, mode="provider"
                    )
                    break
                if attempt < self.PROVIDER_SLIDE_RETRIES:
                    # 0.16.7：F015（位置类）后 SDK 立即关弹窗——按 docstring 红线
                    # 「失败换 cert 并重置弹窗，重试前必须重新武装」立即重触发全新
                    # 挑战。rearm 内部已等 knob 可见，**不再走 legacy _wait_slider**
                    # （其选择器 #nc_1_n1z/.btn_slide 永远匹配不到 aliyun knob，
                    # 0.16.7 实弹实证：rearm ok 后被它判 False → 误停）。也不等
                    # verifyRefresh 3s——弹窗已关，无 refresh 可等。F001 风控类
                    # 不重武装（重拖只会追加风控样本）。
                    up_code = getattr(result, "upstream_code", None) or ""
                    if up_code in ("F015", "F014") and hasattr(self._provider, "rearm"):
                        # 0.16.11：F014（控制会话失效）与 F015（位置错）同族——都是
                        # 「当前 certifyId 已不可用」，唯一出路是重武装拿全新挑战。
                        # 0.16.10 实弹实证：遗留 tab 的挑战早已超 SDK 20min 寿命，
                        # 拖拽回 F014 后旧逻辑落 legacy _wait_slider（选择器永远匹配
                        # 不到 aliyun knob）→ 只 1 次尝试就 break → 白等 manual_wait。
                        # F001 风控类仍不重武装（重拖只是追加样本）。
                        logger.info(
                            f"[{self.pure_user_id}] slider gone after {up_code} "
                            "-> re-arming fresh challenge"
                        )
                        self._emit_telemetry_event(
                            "provider_rearm", provider_name=self._provider.name,
                            upstream_code=up_code, attempt=attempt,
                        )
                        if await self._provider.rearm(page):
                            continue  # 新挑战就绪，进下一轮 attempt
                        logger.debug(f"[{self.pure_user_id}] rearm failed, stopping")
                        break
                    # 非 F015 原路径：等前端 verifyRefresh/reset 完成（3s 附近），
                    # 再等 legacy 滑块回位
                    await page.wait_for_timeout(random.uniform(2800, 3600))
                    try:
                        if not await self._wait_slider(10.0):
                            logger.debug(f"[{self.pure_user_id}] slider gone after retry wait, stopping")
                            break
                    except Exception as e:
                        logger.debug(f"[{self.pure_user_id}] retry wait failed: {e}")
                        break

            if result is None:
                return False, None
            if result.success:
                # 7. x5sec settle：票据旁路（bx-x5sec 头）优先，cookie jar 轮询兜底
                result_cookies = await self._settle_x5sec(page, result.cookies)
                return True, result_cookies
            return False, result.cookies

        except Exception as e:
            logger.error(f"[{self.pure_user_id}] provider solve error: {e}", exc_info=True)
            self._emit_telemetry_event("provider_solve_error", provider_name=self._provider.name, reason=str(e))
            return False, None
        finally:
            audit.uninstall()
            await self._dump_net_tap(page)

    async def _call_perform_slide(self, page, elements, travel, points, plan) -> None:
        """Forward extra_overshoot/end_hold_scale/cdp_session only when the provider accepts them."""
        kwargs = {}
        try:
            sig = inspect.signature(self._provider.perform_slide)
            params = sig.parameters
        except (TypeError, ValueError):
            params = {}
        if "cdp_session" in params:
            kwargs["cdp_session"] = getattr(self, "_cdp", None)
        elif getattr(self, "_cdp", None) is not None:
            # 静默降级：签名门不注入 cdp_session 时 provider 只能逐点 await（每点
            # 吃一次 RTT），CDP 真机模式下就是走走停停。变成显性告警，新增
            # provider 漏形参能立刻暴露。
            logger.warning(
                f"[{self.pure_user_id}] provider {self._provider.name} lacks cdp_session "
                "param — dragging point-by-point over the wire instead of the CDP pipeline"
            )
            self._emit_telemetry_event(
                "provider_no_cdp_pipeline", provider_name=self._provider.name, reason="signature"
            )
        if "extra_overshoot" in params:
            kwargs["extra_overshoot"] = bool(plan.extra_overshoot)
        if "end_hold_scale" in params:
            kwargs["end_hold_scale"] = float(getattr(plan, "end_hold_scale", 1.0) or 1.0)
        if "source_distance" in params:
            kwargs["source_distance"] = getattr(plan, "source_distance", None)
        await self._provider.perform_slide(page, elements, travel, points, **kwargs)

    async def _settle_x5sec(self, page: Page, cookies: Optional[Dict]) -> Optional[Dict]:
        """滑动通过后获取 x5sec（0.6.10 旁路优先）。

        真实下发通道：校验 XHR 的 bx-x5sec / bx-x5sec-root 响应头（形如
        "x5sec=xxx; Path=/; ..."），页面 punishpage 的 checkCookie 回调再
        document.cookie 写进 jar。不是 Set-Cookie——所以 /slide 响应与
        context.cookies() 都看不到，除非回调真的跑了。0.6.9 的 reload 也
        无济于事：通过后重访 punish URL 落在 "Captcha Interception" 中间页
        （x5step=2 语义已耗尽），页面 JS 跳 _____tmd_____/undefined。
        因此：优先用 _on_response 抓到的票据头解析 x5sec，注入 context 并合入
        返回 cookies；退路才是轮询 cookie jar。只对 punish 类 URL 启用。
        """
        merged = dict(cookies or {})
        if merged.get("x5sec") or not self._requires_validation_cookie(self._verify_url or ""):
            return merged

        voucher = getattr(self, "_bx_voucher", None)
        if voucher:
            import re as _re
            m = _re.search(r"x5sec=([^;]+)", voucher)
            if m:
                x5 = m.group(1)
                logger.info(f"[{self.pure_user_id}] x5sec taken from bx voucher header")
                self._emit_telemetry_event("x5sec_settled", source="bx_header")
                merged["x5sec"] = x5
                try:
                    await page.context.add_cookies([{
                        "name": "x5sec",
                        "value": x5,
                        "domain": ".goofish.com",
                        "path": "/",
                    }])
                except Exception as e:
                    logger.debug(f"[{self.pure_user_id}] voucher cookie inject skipped: {e}")
                return merged
            logger.warning(f"[{self.pure_user_id}] bx voucher present but no x5sec pair: {voucher[:80]!r}")

        async def _poll_x5sec(deadline_s: float) -> Optional[Dict]:
            import asyncio as _asyncio
            loop = _asyncio.get_event_loop()
            end = loop.time() + deadline_s
            while loop.time() < end:
                try:
                    jar = await page.context.cookies() or []
                except Exception:
                    return None  # 页面/context 已关
                fresh = select_cookies_for_url([c for c in jar if isinstance(c, dict)], self._verify_url or "")
                if fresh.get("x5sec"):
                    return fresh
                await _asyncio.sleep(0.5)
            return None

        logger.debug(f"[{self.pure_user_id}] waiting for x5sec settle...")
        fresh = await _poll_x5sec(8.0)
        if fresh:
            logger.info(f"[{self.pure_user_id}] x5sec settled after slide pass")
            self._emit_telemetry_event("x5sec_settled", source="poll")
            merged.update(fresh)
            return merged

        # 回跳重试意义有限（见上：中间页 + /undefined），缩为一次短轮询兜底
        fresh = await _poll_x5sec(3.0)
        if fresh:
            logger.info(f"[{self.pure_user_id}] x5sec settled in late window")
            self._emit_telemetry_event("x5sec_settled", source="poll_late")
            merged.update(fresh)
        else:
            logger.warning(f"[{self.pure_user_id}] x5sec still absent after settle window")
            self._emit_telemetry_event("x5sec_settle_missed")
        return merged

    async def _jigsaw_travel_and_points(self, page: Page, elements):
        """拼图缺口型：图像匹配缺口位置（clip 到轨道行程）。返回 (travel, None)，
        points 统一在调用点由轨迹池/合成轨迹生成。"""
        # 2. 提取图像
        bg_bytes, piece_bytes = await self._provider.extract_images(page, elements)
        logger.debug(f"[{self.pure_user_id}] images extracted, bg={len(bg_bytes)} bytes, piece={len(piece_bytes)} bytes")

        # 2.5 图像记忆库查询（0.15.0）：同图已验证过 → 跳过检测直接用缺口。
        # 命中信息暂存 self._image_memory_hit，手势复用在 session.next 处消费。
        self._image_memory_hit = None
        self._last_challenge_images = (bg_bytes or None, piece_bytes or None)
        mem = _image_memory(getattr(self, "_config", None))
        if mem is not None and bg_bytes:
            hit = mem.lookup(bg_bytes, piece_bytes,
                             track_width_px=getattr(elements, "track_width_px", None),
                             provider=self._provider.name)
            if hit is not None:
                self._image_memory_hit = hit
                gap_x = int(round(hit.gap_x))
                confidence = hit.confidence or 1.0
                travel = int(clamp_travel(gap_x, elements.track_width_px))
                self._last_memory_gap_x = gap_x
                logger.info(
                    f"[{self.pure_user_id}] image memory hit: gap_x={gap_x}px "
                    f"travel={travel}px reuse_gesture={hit.reuse_gesture} "
                    f"(skip gap detection)"
                )
                self._emit_telemetry_event(
                    "image_memory_hit",
                    hit_id=hit.hit_id,
                    gap_x=gap_x,
                    travel=travel,
                    reuse_gesture=hit.reuse_gesture,
                )
                return travel, None

        # 3. 图像匹配
        try:
            gap_x, confidence = await self._provider.find_gap(bg_bytes, piece_bytes)
        except Exception as e:
            logger.error(f"[{self.pure_user_id}] find_gap error: {e}")
            self._emit_telemetry_event("provider_find_gap_failed", provider_name=self._provider.name, reason=str(e))
            return None, None

        if gap_x is None:
            logger.warning(f"[{self.pure_user_id}] gap not found")
            self._emit_telemetry_event("provider_gap_not_found", provider_name=self._provider.name)
            return None, None

        travel = int(clamp_travel(gap_x, elements.track_width_px))
        self._last_memory_gap_x = gap_x
        # 0.16.2：仲裁状态随行日志（station 实弹归因依赖 peak_spread/arbitrated）
        # 0.16.6 review P2-2：补 smooth_conf——1.3 门仅 5 样本标定（最近真样本
        # necklace 1.75），无此字段则阈值边界案与「素材无 inpaint」无法区分。
        dbg = getattr(self._provider, "_last_gap_debug", None) or {}
        logger.info(
            f"[{self.pure_user_id}] gap detected at x={gap_x}px, "
            f"travel={travel}px, confidence={confidence:.2f}, "
            f"spread={dbg.get('peak_spread')}, arbitrated={dbg.get('arbitrated')}, "
            f"smooth_conf={dbg.get('smooth_conf')}"
        )
        # 训练数据采集（0.14.3）：挑战图 + gap/confidence，轨迹在拖动后由
        # _record_training_trajectory 单独补记（fire-and-forget，不阻塞求解）
        col = _training_collector()
        if col is not None:
            try:
                self._training_attempt_id = col.record_attempt(
                    provider=self._provider.name,
                    solve_mode=getattr(self, "_solve_mode", ""),
                    page_url=getattr(self, "_verify_url", "") or "",
                    bg_bytes=bg_bytes or None,
                    piece_bytes=piece_bytes or None,
                    gap_x=gap_x,
                    confidence=confidence,
                    travel=travel,
                )
            except Exception as e:
                logger.debug(f"[{self.pure_user_id}] training record failed: {e}")
        self._emit_telemetry_event(
            "distance_detected",
            distance=travel,
            source="provider",
            provider_name=self._provider.name,
            confidence=round(confidence, 4),
        )
        return travel, None

    def _memory_gesture_plan(self, session: GestureSession, travel: float,
                             last_code: Optional[int]):
        """图像记忆命中且有手势 → 构造 image_memory GesturePlan（0.15.0）。

        复用语义（与真人录制回放同构）：库里的成功点列经 scale_recorded_points
        重标定到本次 travel + apply_replay_noise 个体化（时间缩放 + AR(1) 路径
        噪声），绝不逐字节重放。命中手势已用完（-2/-300 显式拒绝）或本次
        travel 与记录 travel 偏差超 10% 时，回落 GestureSession 正常选家族。
        """
        hit = getattr(self, "_image_memory_hit", None)
        if hit is None or not hit.reuse_gesture or not hit.gesture_points:
            return None
        # 上游显式拒绝（-2）或判罚（300）：不再信任命中手势，降回家族轮换
        if last_code is not None and last_code != -1:
            logger.info(
                f"[{self.pure_user_id}] image memory gesture retired this solve "
                f"(last_code={last_code})"
            )
            hit.reuse_gesture = False
            return None
        rec_travel = float(hit.travel or 0.0)
        # 容差分母用 target（与 scale_recorded_points/_trajectory_pool 的
        # ratio 语义一致：ratio = |rec-target|/target）。
        if rec_travel <= 0 or abs(float(travel) - rec_travel) / max(float(travel), 1.0) > 0.10:
            logger.debug(
                f"[{self.pure_user_id}] image memory travel drift "
                f"({travel:.0f} vs {rec_travel:.0f}), gesture fallback to session"
            )
            return None
        try:
            from slidex._slide_geometry import scale_recorded_points
            from slidex._humanize import apply_replay_noise
            scaled = scale_recorded_points(
                hit.gesture_points, rec_travel, float(travel), tolerance=0.10
            )
            if not scaled:
                return None
            scaled = apply_replay_noise(
                [[float(p[0]), float(p[1]), float(p[2])] for p in scaled],
                float(travel),
            )
            from slidex._gestures import GesturePlan
            plan = GesturePlan(
                archetype="image_memory",
                points=scaled,
                extra_overshoot=False,
                end_hold_scale=1.0,
                source_file=f"image_memory:{hit.hit_id}",
                source_distance=float(scaled[-1][0]) if scaled else float(travel),
            )
            logger.info(
                f"[{self.pure_user_id}] image memory gesture replay "
                f"(hit={hit.hit_id}, {len(scaled)} pts)"
            )
            return plan
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] image memory gesture failed: {e}")
            return None

    def _record_memory_reuse_result(self, result) -> None:
        """命中复用的成败记账（降级控制的输入，fire-and-forget）。"""
        hit = getattr(self, "_image_memory_hit", None)
        if hit is None:
            return
        mem = _image_memory(getattr(self, "_config", None))
        if mem is None:
            return
        try:
            mem.record_reuse_result(hit.hit_id, bool(getattr(result, "success", False)))
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] memory reuse result failed: {e}")

    def _record_memory_success(self, points, archetype: str, travel: int) -> None:
        """求解成功且非命中复用 → 把 (图指纹, 缺口, 手势) 落记忆库。"""
        bg_bytes, piece_bytes = getattr(self, "_last_challenge_images", (None, None))
        if not bg_bytes or not piece_bytes:
            return
        mem = _image_memory(getattr(self, "_config", None))
        if mem is None:
            return
        try:
            gap_x = getattr(self, "_last_memory_gap_x", None)
            if gap_x is None:
                return
            pts = [[float(p[0]), float(p[1]) if len(p) > 1 else 0.0,
                    float(p[2]) if len(p) > 2 else 0.0] for p in points]
            mem.record_success(
                bg_bytes=bg_bytes,
                piece_bytes=piece_bytes,
                gap_x=float(gap_x),
                travel=float(travel),
                points=pts,
                archetype=archetype,
                provider=getattr(self._provider, "name", None),
            )
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] memory success record failed: {e}")

    def _record_training_trajectory(self, points, archetype: str, travel: int) -> None:
        """把本次实际拖动曲线补记进当前采集样本（失败静默，不阻塞求解）。"""
        col = _training_collector()
        if col is None or not getattr(self, "_training_attempt_id", None):
            return
        try:
            pts = [[float(p[0]), float(p[1]) if len(p) > 1 else 0.0,
                    float(p[2]) if len(p) > 2 else 0.0] for p in points]
            col.record_attempt(
                provider=self._provider.name,
                solve_mode=getattr(self, "_solve_mode", ""),
                page_url=getattr(self, "_verify_url", "") or "",
                attempt_id=self._training_attempt_id,
                trajectory=pts,
                archetype=archetype,
                travel=travel,
                update=True,
            )
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] training trajectory failed: {e}")

    def _record_training_result(self, result, attempt: int) -> None:
        """把判定结果补记进当前采集样本（success/slide_code/upstream_code）。"""
        col = _training_collector()
        if col is None or not getattr(self, "_training_attempt_id", None):
            return
        try:
            col.record_attempt(
                provider=self._provider.name,
                solve_mode=getattr(self, "_solve_mode", ""),
                page_url=getattr(self, "_verify_url", "") or "",
                attempt_id=self._training_attempt_id,
                slide_code=getattr(result, "code", None),
                upstream_code=getattr(result, "upstream_code", None),
                success=bool(getattr(result, "success", False)),
                extra={"attempt": attempt, "error": getattr(result, "error", None)},
                update=True,
            )
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] training result failed: {e}")

    # JS 网络打点：patchright 下 page.on("console") 依赖 Runtime.enable，被刻意
    # 屏蔽（容器实测 console.log 零事件），而 page.on("response") 只能看见主进程
    # 的 HTTP 往返——sendBeacon/WS/worker 内请求全部不可见。滑动前在页面里装
    # tap 记录 fetch/XHR/beacon/WS/console，失败后 evaluate 读回，即可分辨
    # “校验请求根本没发出” vs “走了 page.on 看不见的通道”。
    _NET_TAP_JS = """
    () => {
      if (window.__slidexNet) { window.__slidexNet.length = 0; return; }
      const log = (window.__slidexNet = []);
      const rec = (kind, detail) => {
        try { if (log.length < 400) log.push(kind + ' ' + String(detail).slice(0, 250)); } catch (e) {}
      };
      const origFetch = window.fetch;
      if (origFetch) {
        window.fetch = function (input, init) {
          try {
            const url = typeof input === 'string' ? input : (input && input.url) || '';
            const m = (init && init.method) || (input && input.method) || 'GET';
            rec('fetch', m + ' ' + url);
          } catch (e) {}
          return origFetch.apply(this, arguments);
        };
      }
      const OrigOpen = XMLHttpRequest.prototype.open;
      XMLHttpRequest.prototype.open = function (method, url) {
        try { rec('xhr', method + ' ' + url); } catch (e) {}
        return OrigOpen.apply(this, arguments);
      };
      try {
        const origBeacon = navigator.sendBeacon;
        if (origBeacon) {
          navigator.sendBeacon = function (url, data) {
            try { rec('beacon', url); } catch (e) {}
            return origBeacon.apply(this, arguments);
          };
        }
      } catch (e) {}
      try {
        const OrigWS = window.WebSocket;
        if (OrigWS) {
          window.WebSocket = function (url, protocols) {
            try { rec('ws', url); } catch (e) {}
            return new OrigWS(url, protocols);
          };
          window.WebSocket.prototype = OrigWS.prototype;
        }
      } catch (e) {}
      const origLog = {};
      ['log', 'info', 'warn', 'error'].forEach((level) => {
        origLog[level] = console[level];
        console[level] = function () {
          try { rec('console.' + level, Array.prototype.slice.call(arguments).join(' ')); } catch (e) {}
          return origLog[level].apply(console, arguments);
        };
      });
    }
    """

    _NET_TAP_READ_JS = "() => (window.__slidexNet || []).slice()"

    # Resource Timing 清点：worker / service worker 内的请求不经过页面 window 的
    # fetch/XHR，tap 记不到，但主 frame 的 resource entries 里会有
    _RESOURCE_TIMING_JS = """
    () => {
      try {
        return performance.getEntriesByType('resource').slice(-30).map((e) =>
          (e.initiatorType || '?') + ' ' + (e.name || '').slice(0, 200));
      } catch (err) { return []; }
    }
    """

    async def _install_net_tap(self, page: Page) -> None:
        try:
            await page.evaluate(self._NET_TAP_JS)
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] net tap install failed: {e}")

    async def _dump_net_tap(self, page: Page) -> None:
        try:
            entries = await page.evaluate(self._NET_TAP_READ_JS)
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] net tap read failed: {e}")
            return
        if not entries:
            logger.warning(
                f"[{self.pure_user_id}] net tap: 0 events — 页面在滑动窗口内没有任何 "
                "fetch/XHR/beacon/WS/console 活动（校验请求很可能根本没发出）"
            )
            self._emit_telemetry_event("provider_net_tap", count=0)
        else:
            logger.info(f"[{self.pure_user_id}] net tap: {len(entries)} events during slide window")
            for line in entries[:60]:
                logger.info(f"[{self.pure_user_id}] net tap | {line}")
            # console 兜底成功信号：page.on("console") 在 patchright 下失效，页面内
            # wrapper 是唯一能捕获「验证通过」标志的通道
            for line in entries:
                text = str(line)
                if "验证通过" in text or "captchaVerifyParam" in text:
                    logger.success(f"[{self.pure_user_id}] net tap console SUCCESS marker: {text[:200]}")
                    self._emit_telemetry_event("slide_console_success", source="net_tap", detail=text[:200])
                    break
            self._emit_telemetry_event(
                "provider_net_tap", count=len(entries), sample=[str(x)[:200] for x in entries[-20:]]
            )
        # 重置缓冲：下次尝试从零计数，不重复上报
        await self._install_net_tap(page)
        # Resource Timing 兜底清点（page 主 frame 视角，含 worker 发起的请求）
        try:
            resources = await page.evaluate(self._RESOURCE_TIMING_JS)
            if resources:
                logger.info(f"[{self.pure_user_id}] resource timing tail: {len(resources)} entries")
                for line in resources[-15:]:
                    logger.info(f"[{self.pure_user_id}] resource | {line}")
        except Exception as e:
            logger.debug(f"[{self.pure_user_id}] resource timing read failed: {e}")

    def _install_url_audit(self, page: Page):
        """滑动窗口全量响应审计：结果捕获面 miss（code=-1 且无 tmd slide 包）
        时，这里落出滑动期间真实经过的 verify 端点，供下一步钉 pattern。"""
        state = {"responses": []}

        def _on_response(response):
            try:
                state["responses"].append(
                    {
                        "url": response.url[:300],
                        "status": response.status,
                        "method": response.request.method,
                    }
                )
            except Exception:
                pass

        try:
            page.on("response", _on_response)
        except Exception:
            pass

        class _Audit:
            def uninstall(self_inner):
                try:
                    page.remove_listener("response", _on_response)
                except Exception:
                    pass
                hits = state["responses"]
                if hits:
                    summary = [f"{r['method']} {r['status']} {r['url']}" for r in hits[-40:]]
                    logger.info(
                        f"[{self.pure_user_id}] url audit: {len(hits)} responses during provider slide"
                    )
                    for line in summary:
                        logger.info(f"[{self.pure_user_id}] url audit | {line}")
                    self._emit_telemetry_event(
                        "provider_url_audit",
                        count=len(hits),
                        sample=[r["url"] for r in hits[-20:]],
                    )

        return _Audit()

    @classmethod
    def register_provider(cls, name: str, provider_class, detection_priority: int = 100):
        """注册自定义 provider"""
        ProviderRegistry.register(name, provider_class, detection_priority)

    @classmethod
    def list_providers(cls):
        """列出所有已注册 provider"""
        return ProviderRegistry.list_providers()


__all__ = ["ProviderSolverMixin"]
