"""
刮刮乐远程控制 API 路由
提供 WebSocket 和 HTTP 接口用于远程操作滑块验证
"""

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, HTTPException, Header, Query
from fastapi.responses import HTMLResponse, FileResponse
from pydantic import BaseModel
from typing import Optional, List
import asyncio
import json
import os
from loguru import logger

from slidex.config import SlidexConfig
from slidex.remote import captcha_controller
from slidex._trajectory_pool import SliderTrajectoryPool
from slidex._slide_geometry import recorded_geometry_verdict

# 与 solver 同源：轨迹池目录跟随 SlidexConfig（含 SLIDEX_TRAJ_POOL_DIR 等环境变量），
# 避免人工面板提交的轨迹落到与 solver 读取不一致的目录；池上限/轮转策略同样跟随
# 配置（0.11.0，此前只取目录、其余旋钮恒为类默认值）。
_slidex_config = SlidexConfig.from_env()
trajectory_pool = SliderTrajectoryPool.from_config(
    _slidex_config, base_dir=_slidex_config.get_trajectory_dir()
)

# 创建路由器
router = APIRouter(prefix="/api/captcha", tags=["captcha"])


def _verify_session_or_404(session_id: str, token: Optional[str]) -> None:
    if session_id not in captcha_controller.active_sessions:
        raise HTTPException(status_code=404, detail="会话不存在")
    if not captcha_controller.verify_session_token(session_id, token):
        raise HTTPException(status_code=403, detail="无效会话令牌")


def _json_for_script(value: Optional[str]) -> str:
    return json.dumps(value).replace("</", "<\\/")


class MouseEvent(BaseModel):
    """鼠标事件模型"""
    session_id: str
    event_type: str  # down, move, up
    x: int
    y: int


class TrajectorySubmitRequest(BaseModel):
    """轨迹提交请求模型"""
    session_id: str
    cookie_id: str
    points: List[List[float]]  # [[x, y, delay_ms], ...]
    distance: float
    verify_url: str = ""


class SessionCheckRequest(BaseModel):
    """会话检查请求"""
    session_id: str


# =============================================================================
# WebSocket 端点 - 实时通信
# =============================================================================

# 首条消息鉴权等待上限（测试可替换）；恶意/异常客户端不持住连接
_WS_AUTH_TIMEOUT = 10.0


@router.websocket("/ws/{session_id}")
async def websocket_endpoint(websocket: WebSocket, session_id: str):
    await websocket.accept()
    logger.info(f"WebSocket 连接建立: {session_id}")

    # token 不再从 URL query 传入（会进访问日志），改由客户端建立连接后
    # 通过首条消息 {"type":"auth","token":...} 鉴权。
    # 首条消息必须是合法 JSON：receive_json 对文本解析失败抛 JSONDecodeError
    # (ValueError)、对二进制消息抛 KeyError，一并按非法输入 1008 关闭，避免
    # 未认证客户端在公开端点上制造未处理异常。
    try:
        first = await asyncio.wait_for(websocket.receive_json(), timeout=_WS_AUTH_TIMEOUT)
    except (asyncio.TimeoutError, WebSocketDisconnect, ValueError, KeyError):
        await websocket.close(code=1008)
        return

    token = None
    if isinstance(first, dict) and first.get("type") == "auth":
        token = first.get("token")

    if not captcha_controller.verify_session_token(session_id, token):
        await websocket.send_json({
            'type': 'error',
            'message': '无效会话令牌'
        })
        await websocket.close(code=1008)
        return

    captcha_controller.websocket_connections[session_id] = websocket

    try:
        if session_id in captcha_controller.active_sessions:
            session_data = captcha_controller.active_sessions[session_id]
            await websocket.send_json({
                'type': 'session_info',
                'screenshot': session_data['screenshot'],
                'captcha_info': session_data['captcha_info'],
                'viewport': session_data['viewport'],
                'challenge_type': session_data.get('challenge_type', 'slider_captcha'),
                'audit': session_data.get('audit', []),
            })
        else:
            await websocket.send_json({
                'type': 'error',
                'message': '会话不存在'
            })
            await websocket.close()
            return

        while True:
            data = await websocket.receive_json()
            msg_type = data.get('type')

            if msg_type == 'mouse_event':
                event_type = data.get('event_type')
                x = data.get('x')
                y = data.get('y')

                success = await captcha_controller.handle_mouse_event(
                    session_id, event_type, x, y
                )

                if success:
                    # up 与 click 都是"一次完整动作收尾"：滑块拖完 / 点选点完，
                    # 都该查一次是否已通过。click 单独带上，否则全靠点击解决的
                    # 挑战永远不会上报 completed。
                    if event_type in ('up', 'click'):
                        await asyncio.sleep(1.0)
                        completed = await captcha_controller.check_completion(session_id)

                        if completed:
                            await asyncio.sleep(0.5)
                            completed = await captcha_controller.check_completion(session_id)

                        if completed:
                            await websocket.send_json({
                                'type': 'completed',
                                'message': '验证成功！'
                            })
                            logger.success(f"验证完成: {session_id}")
                            break
                        else:
                            screenshot = await captcha_controller.update_screenshot(session_id)
                            if screenshot:
                                await websocket.send_json({
                                    'type': 'screenshot_update',
                                    'screenshot': screenshot
                                })
                    else:
                        # down/move 是拖动过程（低画质省带宽）；click 是一次
                        # 完整动作，落点后画面会变，点选场景必须回传新截图。
                        if event_type in ['down', 'move', 'click']:
                            screenshot = await captcha_controller.update_screenshot(session_id, quality=30)
                            if screenshot:
                                await websocket.send_json({
                                    'type': 'screenshot_update',
                                    'screenshot': screenshot
                                })

            elif msg_type == 'text_input':
                # 0.6.35 字符图形验证码：人工把看到的字符敲进去。与鼠标事件
                # 分开投递——两套语义，控制页不该共用一个消息类型。
                success = await captcha_controller.handle_text_input(
                    session_id, data.get('text', '')
                )
                if success:
                    screenshot = await captcha_controller.update_screenshot(session_id, quality=30)
                    if screenshot:
                        await websocket.send_json({
                            'type': 'screenshot_update',
                            'screenshot': screenshot
                        })

            elif msg_type == 'check_completion':
                completed = await captcha_controller.check_completion(session_id)
                await websocket.send_json({
                    'type': 'completion_status',
                    'completed': completed
                })

                if completed:
                    break

            elif msg_type == 'ping':
                await websocket.send_json({'type': 'pong'})

    except WebSocketDisconnect:
        logger.info(f"WebSocket 连接断开: {session_id}")

    except Exception as e:
        logger.error(f"WebSocket 错误: {e}")
        import traceback
        logger.error(traceback.format_exc())

    finally:
        # 只清理「仍属于本连接」的注册项：控制页可能同时开两条 WS（重连竞态），
        # 后到连接会覆盖前一对象；前一条断开时若盲删，会把新连接一起摘掉。
        if captcha_controller.websocket_connections.get(session_id) is websocket:
            del captcha_controller.websocket_connections[session_id]
        logger.info(f"WebSocket 会话结束: {session_id}")


# =============================================================================
# HTTP 端点 - REST API
# =============================================================================

@router.get("/sessions")
async def get_active_sessions():
    return {
        'count': len(captcha_controller.active_sessions),
    }


@router.get("/session/{session_id}")
async def get_session_info(session_id: str, x_captcha_token: Optional[str] = Header(default=None)):
    _verify_session_or_404(session_id, x_captcha_token)

    session_data = captcha_controller.active_sessions[session_id]

    return {
        'session_id': session_id,
        'screenshot': session_data['screenshot'],
        'captcha_info': session_data['captcha_info'],
        'viewport': session_data['viewport'],
        'challenge_type': session_data.get('challenge_type', 'slider_captcha'),
        'audit': session_data.get('audit', []),
        'completed': session_data.get('completed', False)
    }


@router.get("/screenshot/{session_id}")
async def get_screenshot(session_id: str, x_captcha_token: Optional[str] = Header(default=None)):
    _verify_session_or_404(session_id, x_captcha_token)
    screenshot = await captcha_controller.update_screenshot(session_id)

    if not screenshot:
        raise HTTPException(status_code=404, detail="无法获取截图")

    return {'screenshot': screenshot}


@router.post("/mouse_event")
async def handle_mouse_event(event: MouseEvent, x_captcha_token: Optional[str] = Header(default=None)):
    _verify_session_or_404(event.session_id, x_captcha_token)
    success = await captcha_controller.handle_mouse_event(
        event.session_id,
        event.event_type,
        event.x,
        event.y
    )

    if not success:
        raise HTTPException(status_code=400, detail="处理失败")

    completed = await captcha_controller.check_completion(event.session_id)

    return {
        'success': True,
        'completed': completed
    }


@router.post("/check_completion")
async def check_completion(request: SessionCheckRequest, x_captcha_token: Optional[str] = Header(default=None)):
    _verify_session_or_404(request.session_id, x_captcha_token)
    completed = await captcha_controller.check_completion(request.session_id)

    return {
        'session_id': request.session_id,
        'completed': completed
    }


@router.post("/trajectory")
async def submit_trajectory(request: TrajectorySubmitRequest, x_captcha_token: Optional[str] = Header(default=None)):
    _verify_session_or_404(request.session_id, x_captcha_token)
    session_data = captcha_controller.active_sessions[request.session_id]
    cookie_id = session_data.get('cookie_id') or request.session_id
    try:
        if not request.points or len(request.points) < 2:
            raise HTTPException(status_code=400, detail="too few points")
        saved = trajectory_pool.save_trajectory(
            request.points, cookie_id, request.distance, True, request.verify_url or ""
        )
        if not saved:
            # 0.11.1：坐标轴坏掉的录制在落盘前被几何校验拒收（见
            # _slide_geometry.recorded_geometry_verdict）。抛 400 而不是假报
            # saved —— 上报方据此重录，而不是以为池里已经有一条好数据。
            # detail 里带原因码：前端/上报方只读 message 时也能看到为什么。
            reason = recorded_geometry_verdict(request.points, request.distance) or "unknown"
            logger.warning(f"trajectory rejected by geometry check: cookie={cookie_id} reason={reason}")
            raise HTTPException(status_code=400, detail=f"rejected by geometry check: {reason}")
        logger.success(f"trajectory saved: cookie={cookie_id} ({saved})")
        return {"success": True, "message": "saved", "cookie_id": cookie_id, "file": saved}
    except HTTPException:
        raise
    except Exception as e:
        # 不把内部异常文本回给调用方（可能含路径/句柄），只记日志。
        logger.error(f"trajectory save failed: {e}")
        raise HTTPException(status_code=500, detail="trajectory save failed")


@router.delete("/session/{session_id}")
async def close_session(session_id: str, x_captcha_token: Optional[str] = Header(default=None)):
    _verify_session_or_404(session_id, x_captcha_token)
    await captcha_controller.close_session(session_id)
    return {'success': True}


# =============================================================================
# 前端页面
# =============================================================================

_HTML_FILE = os.path.join(os.path.dirname(__file__), "_html", "captcha_control.html")


@router.get("/status/{session_id}")
async def get_captcha_status(session_id: str, x_captcha_token: Optional[str] = Header(default=None)):
    _verify_session_or_404(session_id, x_captcha_token)
    try:
        is_completed = captcha_controller.is_completed(session_id)
        session_exists = captcha_controller.session_exists(session_id)

        return {
            "success": True,
            "completed": is_completed,
            "session_exists": session_exists,
            "session_id": session_id
        }
    except Exception as e:
        logger.error(f"获取验证状态失败: {e}")
        return {
            "success": False,
            "completed": False,
            "session_exists": False,
            "session_id": session_id,
            "error": str(e)
        }


@router.get("/control", response_class=HTMLResponse)
async def captcha_control_page():
    if os.path.exists(_HTML_FILE):
        return FileResponse(
            _HTML_FILE,
            media_type="text/html",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
        )
    else:
        return HTMLResponse(content="""
        <!DOCTYPE html>
        <html>
        <head>
            <title>验证码控制面板</title>
        </head>
        <body>
            <h1>验证码控制面板</h1>
            <p>前端页面文件 captcha_control.html 不存在</p>
            <p>请查看文档了解如何创建前端页面</p>
        </body>
        </html>
        """)


@router.get("/control/{session_id}", response_class=HTMLResponse)
async def captcha_control_page_with_session(session_id: str, ticket: Optional[str] = Query(default=None)):
    # 一次性 ticket 兑换：长期 token 不进 URL（URL 会进访问日志/Referer/浏览器历史），
    # ticket 换取成功后即失效，token 由服务端会话存储取出注入页面内存。
    if not ticket or captcha_controller.redeem_control_ticket(ticket) != session_id:
        raise HTTPException(status_code=403, detail="无效或已失效的控制票")
    token = captcha_controller.get_session_token(session_id)
    if os.path.exists(_HTML_FILE):
        with open(_HTML_FILE, 'r', encoding='utf-8') as f:
            html_content = f.read()
            initial_session_id = _json_for_script(session_id)
            initial_session_token = _json_for_script(token)
            initial_session_script = (
                f"<script>window.INITIAL_SESSION_ID = {initial_session_id}; "
                f"window.INITIAL_SESSION_TOKEN = {initial_session_token};</script>"
            )
            html_content = html_content.replace(
                '</body>',
                f'{initial_session_script}</body>'
            )
            return HTMLResponse(
                content=html_content,
                headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
            )
    else:
        raise HTTPException(status_code=404, detail="前端页面不存在")
