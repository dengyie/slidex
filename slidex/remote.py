"""
刮刮乐远程控制模块
通过 WebSocket 实时传输页面截图到前端，并接收用户操作
"""

import asyncio
import base64
import random
import secrets
from typing import Optional, Dict, Any
from loguru import logger
from playwright.async_api import Page

from slidex._env import env_int
from slidex.vision import ChallengeType


class CaptchaRemoteController:
    """刮刮乐远程控制器"""

    # 未兑换一次性控制票的上限；超过后 FIFO 淘汰最旧，防止异常路径无限累积
    MAX_CONTROL_TICKETS = 1000

    def __init__(self):
        self.active_sessions: Dict[str, Dict[str, Any]] = {}
        self.websocket_connections: Dict[str, Any] = {}
        self.recording_enabled: bool = True
        self.session_recordings: Dict[str, list] = {}
        # 已达录制上限的 session（告警去重；close_session/finish_recording 清理）
        self._recording_cap_warned: set[str] = set()
        # 一次性控制页票据：ticket -> session_id。控制 URL 携带 ticket 而非长期
        # token，服务端在页面 GET 时兑换成 token 注入页面内存并立即作废 ticket，
        # 长期 token 不再进入 URL（会进访问日志/Referer/浏览器历史）。
        self.control_tickets: Dict[str, str] = {}

    def issue_control_ticket(self, session_id: str) -> str:
        """为会话签发一次性控制页 ticket（64 位随机，单次有效）"""
        ticket = secrets.token_urlsafe(32)
        if len(self.control_tickets) >= self.MAX_CONTROL_TICKETS:
            # 淘汰最旧的未兑换票据（dict 保持插入序）
            self.control_tickets.pop(next(iter(self.control_tickets)))
        self.control_tickets[ticket] = session_id
        return ticket

    def redeem_control_ticket(self, ticket: str) -> Optional[str]:
        """兑换 ticket → session_id，成功即作废（一次性）"""
        session_id = self.control_tickets.pop(ticket, None)
        if session_id is None:
            return None
        # 会话可能已结束：ticket 一并失效
        if session_id not in self.active_sessions:
            return None
        return session_id

    async def create_session(
        self,
        session_id: str,
        page: Page,
        cookie_id: str = "default",
        challenge_type: ChallengeType = ChallengeType.SLIDER_CAPTCHA,
    ) -> Dict[str, str]:
        session_info = await self._get_captcha_info(page)
        screenshot_bytes = await self._screenshot_captcha_area(page, session_info)
        screenshot_base64 = base64.b64encode(screenshot_bytes).decode('utf-8')

        try:
            viewport = page.viewport_size
            if viewport is None:
                viewport = await page.evaluate("() => ({width: window.innerWidth, height: window.innerHeight})")
        except Exception:
            viewport = {'width': 1280, 'height': 720}

        session_token = secrets.token_urlsafe(32)
        self.active_sessions[session_id] = {
            'page': page,
            'screenshot': screenshot_base64,
            'captcha_info': session_info,
            'captcha_seen': bool(session_info),
            'completed': False,
            'viewport': viewport,
            'token': session_token,
            'cookie_id': cookie_id,
            'challenge_type': challenge_type.value,
            'audit': [],
        }
        self.record_audit(session_id, "session_created", challenge_type=challenge_type.value)

        logger.info(f"创建远程控制会话: {session_id}")

        return {
            'session_id': session_id,
            'token': session_token,
            'screenshot': screenshot_base64,
            'captcha_info': session_info,
            'viewport': self.active_sessions[session_id]['viewport']
        }

    def record_audit(self, session_id: str, event: str, **metadata):
        if session_id in self.active_sessions:
            self.active_sessions[session_id].setdefault("audit", []).append(
                {"event": event, "metadata": metadata}
            )

    def get_session_token(self, session_id: str) -> Optional[str]:
        session = self.active_sessions.get(session_id)
        if not session:
            return None
        return session.get('token')

    def verify_session_token(self, session_id: str, token: Optional[str]) -> bool:
        expected = self.get_session_token(session_id)
        # compare_digest 对非 ASCII str 会抛 TypeError；先校验成 ASCII 字符串，
        # 坏输入只返回 False（上层落 403/1008），绝不让类型错误冒成 500。
        if not expected or not isinstance(token, str) or not token.isascii() or not expected.isascii():
            return False
        return bool(secrets.compare_digest(expected.encode("ascii"), token.encode("ascii")))

    async def _screenshot_captcha_area(self, page: Page, captcha_info: Dict[str, Any]) -> bytes:
        try:
            if captcha_info and 'x' in captcha_info:
                x = max(0, captcha_info['x'] - 10)
                y = max(0, captcha_info['y'] - 10)
                width = captcha_info['width'] + 20
                height = captcha_info['height'] + 20

                screenshot_bytes = await page.screenshot(
                    type='jpeg',
                    quality=80,
                    clip={'x': x, 'y': y, 'width': width, 'height': height}
                )
                logger.info(f"截取验证码容器: {width}x{height}")
                return screenshot_bytes
            else:
                logger.warning("未找到滑块位置，截取整个页面")
                return await page.screenshot(type='jpeg', quality=75, full_page=False)

        except Exception as e:
            logger.warning(f"截取滑块区域失败，使用全页面: {e}")
            return await page.screenshot(type='jpeg', quality=75, full_page=False)

    async def _get_captcha_info(self, page: Page) -> Dict[str, Any]:
        try:
            container_selectors = [
                '#nocaptcha',
                '.scratch-captcha-container',
                '[id*="captcha"]',
                '.nc-container',
                '#nc_1_n1z',
            ]

            def _box_acceptable(selector: str, box: Dict[str, Any]) -> bool:
                if not box:
                    return False
                min_w, min_h = (10, 10) if selector in {"#nc_1_n1z", ".nc-container"} else (100, 100)
                return box.get("width", 0) > min_w and box.get("height", 0) > min_h

            for selector in container_selectors:
                try:
                    element = await page.query_selector(selector)
                    if element:
                        box = await element.bounding_box()
                        if _box_acceptable(selector, box):
                            logger.info(f"在主页面找到验证码容器: {selector}, 大小: {box['width']}x{box['height']}")
                            return {
                                'selector': selector,
                                'x': box['x'],
                                'y': box['y'],
                                'width': box['width'],
                                'height': box['height'],
                                'in_iframe': False
                            }
                except Exception as e:
                    logger.debug(f"检查选择器 {selector} 失败: {e}")
                    continue

            frames = page.frames
            for frame in frames:
                if frame != page.main_frame:
                    for selector in container_selectors:
                        try:
                            element = await frame.query_selector(selector)
                            if element:
                                box = await element.bounding_box()
                                if _box_acceptable(selector, box):
                                    logger.info(f"在iframe找到验证码容器: {selector}, 大小: {box['width']}x{box['height']}")
                                    return {
                                        'selector': selector,
                                        'x': box['x'],
                                        'y': box['y'],
                                        'width': box['width'],
                                        'height': box['height'],
                                        'in_iframe': True
                                    }
                        except Exception as e:
                            logger.debug(f"iframe检查选择器 {selector} 失败: {e}")
                            continue

            logger.warning("未找到验证码容器")
            return None

        except Exception as e:
            logger.error(f"获取滑块信息失败: {e}")
            return None

    async def update_screenshot(self, session_id: str, quality: int = 75) -> Optional[str]:
        if session_id not in self.active_sessions:
            return None

        try:
            page = self.active_sessions[session_id]['page']
            captcha_info = self.active_sessions[session_id].get('captcha_info')

            if captcha_info and 'x' in captcha_info:
                x = max(0, captcha_info['x'] - 10)
                y = max(0, captcha_info['y'] - 10)
                width = captcha_info['width'] + 20
                height = captcha_info['height'] + 20

                screenshot_bytes = await page.screenshot(
                    type='jpeg',
                    quality=quality,
                    clip={'x': x, 'y': y, 'width': width, 'height': height}
                )
            else:
                screenshot_bytes = await page.screenshot(
                    type='jpeg',
                    quality=quality,
                    full_page=False
                )

            screenshot_base64 = base64.b64encode(screenshot_bytes).decode('utf-8')
            self.active_sessions[session_id]['screenshot'] = screenshot_base64
            return screenshot_base64

        except Exception as e:
            logger.error(f"更新截图失败: {e}")
            return None

    async def handle_mouse_event(self, session_id: str, event_type: str, x: int, y: int) -> bool:
        if session_id not in self.active_sessions:
            logger.warning(f"会话不存在: {session_id}")
            return False

        try:
            page = self.active_sessions[session_id]['page']
            self._record_event(session_id, event_type, x, y)
            self.record_audit(session_id, "mouse_event", event_type=event_type)

            if event_type == 'down':
                await page.mouse.move(x, y)
                await page.mouse.down()
                logger.debug(f"鼠标按下: ({x}, {y})")
            elif event_type == 'move':
                await page.mouse.move(x, y)
                logger.debug(f"鼠标移动: ({x}, {y})")
            elif event_type == 'up':
                await page.mouse.up()
                logger.debug(f"鼠标释放: ({x}, {y})")
            elif event_type == 'click':
                # 0.6.35: 文字点选需要的是「点某位置」，而 down/up 两段事件要求
                # 控制页知道人在拖——点选没有拖。合成一次 move+down+up，语义上
                # 等于一次真实点击，供控制页只发一个事件即可。
                await page.mouse.move(x, y)
                await page.mouse.down()
                await page.mouse.up()
                logger.debug(f"鼠标点击: ({x}, {y})")
            else:
                logger.warning(f"未知事件类型: {event_type}")
                return False

            return True

        except Exception as e:
            logger.error(f"处理鼠标事件失败: {e}")
            return False

    async def handle_text_input(self, session_id: str, text: str) -> bool:
        """把人工输入的字符送进当前聚焦的输入框（0.6.35 字符图形验证码）。

        与鼠标事件分开：字符验证码的动作是「填几个字」而非「点某位置」，
        硬塞进 ``handle_mouse_event`` 会让一个方法同时管两套语义。

        逐字键入（``type`` 带间隔）而非整块 ``fill``——真实用户是逐字敲的，
        整块填充在行为特征上与真人差异明显。
        """
        if session_id not in self.active_sessions:
            logger.warning(f"会话不存在: {session_id}")
            return False
        if not text:
            return False

        try:
            page = self.active_sessions[session_id]['page']
            delay_pair = self.active_sessions[session_id].get('input_delay_ms', (80, 220))
            lo, hi = (delay_pair if isinstance(delay_pair, (tuple, list)) and len(delay_pair) == 2
                      else (80, 220))
            for ch in str(text):
                await page.keyboard.type(ch, delay=random.uniform(lo, hi))
            self.record_audit(session_id, "text_input", length=len(str(text)))
            logger.debug(f"文本输入: {len(str(text))} 字符")
            return True
        except Exception as e:
            logger.error(f"处理文本输入失败: {e}")
            return False

    CAPTCHA_SELECTORS = [
        '#nocaptcha',
        '#scratch-captcha-btn',
        '.scratch-captcha-container',
        '.scratch-captcha-slider',
        '#nc_1_n1z',
        '.nc-container',
    ]

    def _captcha_search_targets(self, page: Page):
        targets = [page]
        try:
            main = getattr(page, "main_frame", None)
            for frame in getattr(page, "frames", []) or []:
                if frame is not None and frame is not page and frame is not main:
                    targets.append(frame)
        except Exception:
            pass
        return targets

    async def _visible_captcha(self, page: Page) -> bool:
        for target in self._captcha_search_targets(page):
            for selector in self.CAPTCHA_SELECTORS:
                try:
                    element = await target.query_selector(selector)
                    if element and await element.is_visible():
                        logger.debug(f"发现可见滑块: {selector}")
                        return True
                except Exception:
                    continue
        return False

    async def _page_has_x5sec(self, page: Page) -> bool:
        try:
            context = getattr(page, "context", None)
            if context is None:
                return False
            cookies = await context.cookies()
            return any(
                bool((cookie or {}).get("name") == "x5sec" and (cookie or {}).get("value"))
                for cookie in cookies or []
            )
        except Exception:
            return False

    def _session_saw_captcha(self, session: Dict[str, Any]) -> bool:
        if session.get("captcha_seen"):
            return True
        info = session.get("captcha_info")
        return bool(isinstance(info, dict) and info.get("selector"))

    async def check_completion(self, session_id: str) -> bool:
        if session_id not in self.active_sessions:
            return False

        try:
            session = self.active_sessions[session_id]
            page = session['page']

            if await self._visible_captcha(page):
                session['captcha_seen'] = True
                return False

            try:
                page_content = await page.content()
                captcha_keywords = ['scratch-captcha', 'nocaptcha', 'slider-btn']
                keyword_count = sum(1 for kw in captcha_keywords if kw in page_content)
                if keyword_count >= 2:
                    logger.debug(f"页面中仍有 {keyword_count} 个滑块关键词")
                    return False
            except Exception:
                pass

            if await self._page_has_x5sec(page):
                logger.success(f"验证完成（已拿到 x5sec）: {session_id}")
                session['completed'] = True
                self.record_audit(session_id, "session_completed")
                return True

            if not self._session_saw_captcha(session):
                logger.debug(f"验证未完成（从未观察到滑块）: {session_id}")
                return False

            logger.success(f"验证完成（所有滑块元素已消失）: {session_id}")
            session['completed'] = True
            self.record_audit(session_id, "session_completed")
            return True

        except Exception as e:
            logger.error(f"检查完成状态失败: {e}")
            return False

    def _record_event(self, session_id: str, event_type: str, x: int, y: int):
        # 单会话录制上限：异常客户端（或按住鼠标狂发 move）不能把内存吃穿。
        # 到顶后丢弃新事件只告警一次；env 可调，默认 50k 事件。
        cap = env_int("SLIDEX_REMOTE_MAX_EVENTS_PER_SESSION", 50000, minimum=1)
        events = self.session_recordings.get(session_id)
        if events is None:
            events = self.session_recordings[session_id] = []
        if len(events) >= cap:
            if session_id not in self._recording_cap_warned:
                self._recording_cap_warned.add(session_id)
                logger.warning(
                    f"recording event cap reached for {session_id} ({cap}); "
                    "dropping further events"
                )
            return
        now = asyncio.get_event_loop().time()
        events.append({
            "event_type": event_type,
            "x": x,
            "y": y,
            "timestamp": now,
        })

    def finish_recording(self, session_id: str) -> Optional[dict]:
        events = self.session_recordings.pop(session_id, [])
        self._recording_cap_warned.discard(session_id)
        if not events or len(events) < 3:
            return None

        down_events = [e for e in events if e["event_type"] == "down"]
        move_events = [e for e in events if e["event_type"] == "move"]
        up_events = [e for e in events if e["event_type"] == "up"]

        if not down_events or not up_events:
            return None

        down = down_events[0]
        up = up_events[-1]
        start_x, start_y = down["x"], down["y"]

        points = []
        prev_time = down["timestamp"]
        prev_x, prev_y = start_x, start_y

        points.append([0, 0, 120])

        for evt in move_events:
            dt_ms = max(5, (evt["timestamp"] - prev_time) * 1000)
            dx = evt["x"] - start_x
            dy = evt["y"] - start_y
            if abs(evt["x"] - prev_x) < 0.5 and abs(evt["y"] - prev_y) < 0.5 and dt_ms < 10:
                continue
            points.append([round(dx, 2), round(dy, 2), round(dt_ms, 1)])
            prev_time = evt["timestamp"]
            prev_x, prev_y = evt["x"], evt["y"]

        final_dx = up["x"] - start_x
        final_dy = up["y"] - start_y
        # 50ms 是给"松手前还有一小段位移"留的缓冲。释放点与上一个采样点同坐标时
        # （松手没再动）这段缓冲是死停顿，归一化缩放后会被算进纯位移段、拉长
        # 设计带，所以只保留真实间隔（≥5ms，与 move 采样下限一致）。
        displaced = (
            abs(final_dx - points[-1][0]) >= 0.5
            or abs(final_dy - points[-1][1]) >= 0.5
        )
        final_dt = max(50 if displaced else 5, (up["timestamp"] - prev_time) * 1000)
        points.append([round(final_dx, 2), round(final_dy, 2), round(final_dt, 1)])

        distance = abs(final_dx)
        duration_ms = (up["timestamp"] - down["timestamp"]) * 1000

        self.session_recordings.pop(session_id, None)

        # 0.10.2：远程面板里的拖动同样走 WebSocket 往返，时间戳是墙钟——面板/链路
        # 慢的时候一次拖动跨十几秒。入池前把时间轴归一化回设计带（几何不动），
        # 否则回放会把这段墙钟当成"人形节奏"（线上 16.7s 走走停停的同一根因）。
        from slidex._slide_geometry import normalize_recorded_delays, recorded_motion_ms

        timed = normalize_recorded_delays(points)
        if not timed:
            # 无真实位移（在面板里点了一下、或零点拖动）：不入池。否则这种空录制
            # 会占掉一个 max_per_cookie 名额，把真实的人工录制挤出池外。
            logger.debug("finish_recording: no displacement, recording discarded")
            return None
        points = timed
        duration_ms = recorded_motion_ms(timed)

        return {
            "points": points,
            "distance": round(distance, 1),
            "duration_ms": round(duration_ms, 1),
        }

    def is_completed(self, session_id: str) -> bool:
        if session_id not in self.active_sessions:
            return False
        return self.active_sessions[session_id].get('completed', False)

    def session_exists(self, session_id: str) -> bool:
        return session_id in self.active_sessions

    async def close_session(self, session_id: str):
        # 会话关联的临时状态一并清理：录制事件、WS 注册、一次性票据、审计（随
        # active_sessions 删除）。只关会话不清理会让内存表持续增长。
        self.session_recordings.pop(session_id, None)
        self._recording_cap_warned.discard(session_id)
        self.websocket_connections.pop(session_id, None)
        if session_id in self.active_sessions:
            del self.active_sessions[session_id]
            # 一并清理关联的一次性控制票
            stale = [t for t, s in self.control_tickets.items() if s == session_id]
            for t in stale:
                self.control_tickets.pop(t, None)
            logger.info(f"关闭远程控制会话: {session_id}")

    async def auto_refresh_screenshot(self, session_id: str, interval: float = 1.0):
        last_update_time = asyncio.get_event_loop().time()

        while session_id in self.active_sessions and not self.is_completed(session_id):
            try:
                current_time = asyncio.get_event_loop().time()

                if current_time - last_update_time >= interval:
                    screenshot = await self.update_screenshot(session_id, quality=55)

                    if screenshot and session_id in self.websocket_connections:
                        try:
                            ws = self.websocket_connections[session_id]
                            await ws.send_json({
                                'type': 'screenshot_update',
                                'screenshot': screenshot
                            })
                            last_update_time = current_time
                        except Exception:
                            break

                await asyncio.sleep(0.5)

            except Exception as e:
                logger.error(f"自动刷新截图失败: {e}")
                await asyncio.sleep(1)


# 全局单例 — solver.py 和 api.py 共享
captcha_controller = CaptchaRemoteController()
