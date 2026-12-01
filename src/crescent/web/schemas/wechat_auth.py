"""微信 QR 登录路由的请求/响应 Pydantic 模型。"""

from __future__ import annotations

from pydantic import BaseModel


class QRStartRequest(BaseModel):
    """QR 码登录启动请求（可选：传回 session_key 复用会话，force 强制刷新）。"""

    session_key: str | None = None
    force: bool = False


class QRStartResponse(BaseModel):
    """QR 码登录启动响应。"""

    qrcode_url: str | None = None
    qrcode_link: str | None = None
    session_key: str
    message: str


class QRStatusResponse(BaseModel):
    """QR 码登录状态响应。"""

    status: str
    connected: bool
    bot_token: str | None = None
    account_id: str | None = None
    base_url: str | None = None
    user_id: str | None = None
    qrcode_url: str | None = None
    qrcode_link: str | None = None
    already_connected: bool = False
    message: str


class VerifyCodeRequest(BaseModel):
    """校验码确认请求。"""

    session_key: str
    code: str


class VerifyCodeResponse(BaseModel):
    """校验码确认响应。"""

    success: bool
    message: str
