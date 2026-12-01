"""微信 QR 码登录 REST API 端点。

为前端提供 QR 码登录的接口，通过 ListenerManager 获取 WeChatChannelListener 实例。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException

from crescent.web.dependencies import AppDependencies, get_deps
from crescent.web.schemas.wechat_auth import (
    QRStartRequest,
    QRStartResponse,
    QRStatusResponse,
    VerifyCodeRequest,
    VerifyCodeResponse,
)

if TYPE_CHECKING:
    from crescent.channels.wechat.qr_login import QRLoginManager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/wechat/auth", tags=["wechat-auth"])


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------


def _get_qr_manager(deps: AppDependencies) -> QRLoginManager:
    """从 ListenerManager 获取 WeChatChannelListener 的 QRLoginManager。"""
    listener_mgr = deps.listener_manager
    listener = listener_mgr.get_listener("wechat")
    if not listener or not hasattr(listener, "qr_login_manager"):
        raise HTTPException(status_code=404, detail="WeChat channel not available")
    qr_mgr = listener.qr_login_manager
    if not qr_mgr:
        raise HTTPException(status_code=503, detail="WeChat QR login not ready")
    return qr_mgr


# ---------------------------------------------------------------------------
# API 端点
# 路径遵循 /api/{channel_id}/auth/{action} 的通用模式
# ---------------------------------------------------------------------------


@router.post("/start", summary="发起 QR 码登录", response_model=QRStartResponse)
async def start_qr_login(
    body: QRStartRequest | None = None,
    deps: AppDependencies = Depends(get_deps),
) -> QRStartResponse:
    """获取二维码图片（data URI），前端内嵌展示完成登录。

    传回 session_key 可复用未过期会话；force=True 强制获取新二维码。
    """
    mgr = _get_qr_manager(deps)
    body = body or QRStartRequest()
    result = await mgr.start_login(session_key=body.session_key, force=body.force)
    return QRStartResponse(**result)


@router.get("/status", summary="轮询 QR 码扫描状态", response_model=QRStatusResponse)
async def poll_qr_status(
    session_key: str,
    deps: AppDependencies = Depends(get_deps),
) -> QRStatusResponse:
    """前端每 2-3 秒调用一次，检查扫描/确认状态。

    注意：底层是长轮询（35s 超时），前端请求超时应 >= 40s。
    """
    mgr = _get_qr_manager(deps)
    result = await mgr.poll_status(session_key)
    return QRStatusResponse(**result)


@router.post("/verify", summary="提交配对码", response_model=VerifyCodeResponse)
async def submit_verify_code(
    body: VerifyCodeRequest,
    deps: AppDependencies = Depends(get_deps),
) -> VerifyCodeResponse:
    """用户输入手机微信显示的数字后提交。"""
    mgr = _get_qr_manager(deps)
    result = await mgr.submit_verify_code(body.session_key, body.code)
    return VerifyCodeResponse(**result)
