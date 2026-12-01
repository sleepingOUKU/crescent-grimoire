"""QR 码登录流程管理器。

管理多个并发的登录会话，通过 REST API 与 Web 前端交互。
TS 版在终端展示 QR + stdin 输入配对码；Python 版全部通过 REST API 交互。

对应 openclaw-weixin/src/auth/login-qr.ts。
"""

from __future__ import annotations

import base64
import io
import logging
import time
import urllib.parse
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx
import qrcode
import qrcode.image.svg

from crescent.channels.wechat.account_store import AccountStore
from crescent.channels.wechat.models import (
    ActiveLoginSession,
    QRCodeResponse,
    QRStatusResponse,
)
from crescent.utils.id_generator import generate_id

if TYPE_CHECKING:
    from crescent.channels.wechat.session_guard import SessionGuard

# 登录成功回调签名：async def callback(account_id: str) -> None
LoginSuccessCallback = Callable[[str], Awaitable[None]]

logger = logging.getLogger(__name__)

# 常量
FIXED_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_ILINK_BOT_TYPE = "3"
ACTIVE_LOGIN_TTL_MS = 5 * 60_000  # 5 分钟
QR_LONG_POLL_TIMEOUT_MS = 35_000  # 长轮询超时
MAX_QR_REFRESH_COUNT = 3


def _make_qr_data_uri(content: str) -> str:
    """把链接字符串编码为二维码 SVG data URI。

    官方 TS 版用 qrcode-terminal 在终端绘制；Web 版生成 data URI
    供前端 <img> 直接展示（SVG 无需 pillow 依赖）。
    """
    img = qrcode.make(content, image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"


class QRLoginManager:
    """QR 码登录流程管理器。

    管理多个并发登录会话（active_logins），每个会话有独立的 session_key。

    Web API 调用入口:
        POST /api/wechat/auth/qr/start   → start_login()
        GET  /api/wechat/auth/qr/status  → poll_status()
        POST /api/wechat/auth/qr/verify  → submit_verify_code()
    """

    def __init__(
        self,
        account_store: AccountStore,
        session_guard: SessionGuard | None = None,
    ) -> None:
        self._account_store = account_store
        self._session_guard = session_guard
        self._active_logins: dict[str, ActiveLoginSession] = {}
        self._on_login_success: LoginSuccessCallback | None = None

    def set_on_login_success(self, callback: LoginSuccessCallback) -> None:
        """注册登录成功回调（由 WeChatChannelListener 设置，用于触发热重载）。"""
        self._on_login_success = callback

    def _purge_expired(self) -> None:
        """清除所有过期的登录会话。"""
        now = time.time() * 1000
        expired = [
            k for k, v in self._active_logins.items() if now - v.started_at >= ACTIVE_LOGIN_TTL_MS
        ]
        for k in expired:
            del self._active_logins[k]

    async def start_login(
        self,
        session_key: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """发起 QR 码登录，返回可展示的二维码图片和 session_key。

        qrcode_url 为 data URI 图片（前端 <img src="..."> 直接展示），
        qrcode_link 为上游返回的原始链接（扫码不可用时的备用入口）。
        对齐官方 startWeixinLoginWithQr：同 session_key 的新鲜会话直接复用，
        force=True 时强制重新获取。
        """
        self._purge_expired()
        session_key = session_key or generate_id()

        # 复用已有的新鲜会话
        existing = self._active_logins.get(session_key)
        if (
            not force
            and existing
            and (time.time() * 1000 - existing.started_at < ACTIVE_LOGIN_TTL_MS)
        ):
            return {
                "qrcode_url": existing.qrcode_url,
                "qrcode_link": existing.qrcode_link,
                "session_key": session_key,
                "message": "二维码已生成，请用手机微信扫描。",
            }

        # 从 iLink API 获取 QR 码
        local_token_list = self._account_store.list_bot_tokens()
        logger.info("Fetching QR code, local_token_count=%d", len(local_token_list))

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    f"{FIXED_BASE_URL}/ilink/bot/get_bot_qrcode?bot_type={DEFAULT_ILINK_BOT_TYPE}",
                    json={"local_token_list": local_token_list},
                    headers={"Content-Type": "application/json"},
                    timeout=15.0,
                )
                resp.raise_for_status()
                data = QRCodeResponse.model_validate(resp.json())
        except Exception as e:
            logger.error("Failed to fetch QR code: %s", e)
            return {
                "qrcode_url": None,
                "session_key": session_key,
                "message": f"获取二维码失败: {e}",
            }

        logger.info(
            "QR code received, link_len=%d",
            len(data.qrcode_img_content),
        )

        qr_data_uri = _make_qr_data_uri(data.qrcode_img_content)
        session = ActiveLoginSession(
            session_key=session_key,
            login_id=generate_id(),
            qrcode=data.qrcode,
            qrcode_url=qr_data_uri,
            qrcode_link=data.qrcode_img_content,
            started_at=time.time() * 1000,
            current_api_base_url=FIXED_BASE_URL,
        )
        self._active_logins[session_key] = session

        return {
            "qrcode_url": qr_data_uri,
            "qrcode_link": data.qrcode_img_content,
            "session_key": session_key,
            "message": "用手机微信扫描以下二维码，以继续连接：",
        }

    async def poll_status(self, session_key: str) -> dict[str, Any]:
        """轮询 QR 码扫描状态（由前端定时调用）。"""
        session = self._active_logins.get(session_key)
        if not session:
            return {"status": "expired", "connected": False, "message": "登录会话不存在或已过期。"}
        if time.time() * 1000 - session.started_at >= ACTIVE_LOGIN_TTL_MS:
            del self._active_logins[session_key]
            return {
                "status": "expired",
                "connected": False,
                "message": "二维码已过期，请重新发起登录。",
            }

        status_resp = await self._fetch_qr_status(session)
        if isinstance(status_resp, dict):
            return status_resp  # 超时/错误提前返回
        session.status = status_resp.status
        logger.debug("pollQRStatus: status=%s", status_resp.status)
        return await self._dispatch_status(session, session_key, status_resp)

    async def _fetch_qr_status(self, session: ActiveLoginSession) -> QRStatusResponse | dict:
        """调用 iLink API 获取 QR 状态。"""
        base_url = session.current_api_base_url or FIXED_BASE_URL
        # qrcode 是服务端 token 类字符串，必须 URL 编码（对齐官方 encodeURIComponent），
        # 否则含 +/= 等字符时查询串被错误解码，轮询永远无法 confirmed
        endpoint = (
            f"{base_url}/ilink/bot/get_qrcode_status"
            f"?qrcode={urllib.parse.quote(session.qrcode, safe='')}"
        )
        if session.pending_verify_code:
            endpoint += f"&verify_code={urllib.parse.quote(session.pending_verify_code, safe='')}"
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(endpoint, timeout=QR_LONG_POLL_TIMEOUT_MS / 1000.0)
                resp.raise_for_status()
                return QRStatusResponse.model_validate(resp.json())
        except httpx.TimeoutException:
            logger.debug("pollQRStatus: timeout, returning wait")
            return {"status": "wait", "connected": False, "message": "等待扫描..."}
        except Exception as e:
            logger.warning("pollQRStatus error, will retry: %s", e)
            return {"status": "wait", "connected": False, "message": "等待扫描..."}

    async def _dispatch_status(
        self,
        session: ActiveLoginSession,
        session_key: str,
        status_resp: QRStatusResponse,
    ) -> dict[str, Any]:
        """根据 API 状态分发处理逻辑。"""
        status = status_resp.status
        if status == "wait":
            return {"status": "wait", "connected": False, "message": "等待扫描..."}
        if status == "scaned":
            return self._handle_scaned(session)
        if status == "need_verifycode":
            return {
                "status": "need_verifycode",
                "connected": False,
                "message": "请输入手机微信显示的数字。",
            }
        if status == "expired":
            return await self._handle_expired(session, session_key)
        if status == "verify_code_blocked":
            return self._handle_verify_code_blocked(session, session_key)
        if status == "scaned_but_redirect":
            return self._handle_scaned_redirect(session, status_resp)
        if status == "binded_redirect":
            return self._handle_binded_redirect(session_key)
        if status == "confirmed":
            return await self._handle_confirmed(session, session_key, status_resp)
        return {"status": status, "connected": False, "message": "未知状态。"}

    @staticmethod
    def _handle_scaned(session: ActiveLoginSession) -> dict[str, Any]:
        """处理已扫描状态。"""
        if session.pending_verify_code:
            logger.info("verify code accepted, clearing pending code")
            session.pending_verify_code = None
        return {"status": "scaned", "connected": False, "message": "已扫描，正在验证..."}

    async def _handle_expired(
        self,
        session: ActiveLoginSession,
        session_key: str,
    ) -> dict[str, Any]:
        """处理二维码过期，尝试自动刷新。"""
        if await self._refresh_qr_code(session):
            return {
                "status": "refreshed",
                "connected": False,
                "qrcode_url": session.qrcode_url,
                "qrcode_link": session.qrcode_link,
                "message": "二维码已刷新，请重新扫描。",
            }
        del self._active_logins[session_key]
        return {
            "status": "expired",
            "connected": False,
            "message": "二维码已过期，请重新发起登录。",
        }

    @staticmethod
    def _handle_verify_code_blocked(
        session: ActiveLoginSession,
        session_key: str,
    ) -> dict[str, Any]:
        """处理配对码被阻止。"""
        logger.warning("verify_code_blocked for session=%s", session_key)
        session.pending_verify_code = None
        return {
            "status": "verify_code_blocked",
            "connected": False,
            "message": "多次输入错误，请稍后再试。",
        }

    @staticmethod
    def _handle_scaned_redirect(
        session: ActiveLoginSession,
        status_resp: QRStatusResponse,
    ) -> dict[str, Any]:
        """处理扫描后 IDC 重定向。"""
        if status_resp.redirect_host:
            session.current_api_base_url = f"https://{status_resp.redirect_host}"
            logger.info("IDC redirect, switching to %s", status_resp.redirect_host)
        return {"status": "scaned", "connected": False, "message": "已扫描，IDC 重定向中..."}

    def _handle_binded_redirect(self, session_key: str) -> dict[str, Any]:
        """处理已连接重定向。"""
        del self._active_logins[session_key]
        return {
            "status": "binded_redirect",
            "connected": False,
            "already_connected": True,
            "message": "已连接过此实例，无需重复连接。",
        }

    async def _handle_confirmed(
        self,
        session: ActiveLoginSession,
        session_key: str,
        status_resp: QRStatusResponse,
    ) -> dict[str, Any]:
        """处理登录确认。"""
        if not status_resp.ilink_bot_id:
            del self._active_logins[session_key]
            logger.error("Login confirmed but ilink_bot_id missing")
            return {
                "status": "error",
                "connected": False,
                "message": "登录失败：服务器未返回 ilink_bot_id。",
            }
        self._account_store.save_account(
            account_id=status_resp.ilink_bot_id,
            token=status_resp.bot_token,
            base_url=status_resp.baseurl,
            user_id=status_resp.ilink_user_id,
        )
        self._account_store.register_account_id(status_resp.ilink_bot_id)
        if self._session_guard:
            self._session_guard.resume(status_resp.ilink_bot_id)
        del self._active_logins[session_key]
        logger.info(
            "Login confirmed! account_id=%s user_id=%s",
            status_resp.ilink_bot_id,
            status_resp.ilink_user_id,
        )

        # 触发热重载回调：自动 enabled=true + 启动 Monitor
        if self._on_login_success:
            try:
                await self._on_login_success(status_resp.ilink_bot_id)
            except Exception as e:
                logger.error("on_login_success callback failed: %s", e, exc_info=True)

        return {
            "status": "confirmed",
            "connected": True,
            "bot_token": status_resp.bot_token,
            "account_id": status_resp.ilink_bot_id,
            "base_url": status_resp.baseurl,
            "user_id": status_resp.ilink_user_id,
            "message": "已成功连接到微信。",
        }

    async def submit_verify_code(self, session_key: str, code: str) -> dict[str, Any]:
        """提交配对码（用户输入手机微信显示的数字）。"""
        session = self._active_logins.get(session_key)
        if not session:
            return {"success": False, "message": "登录会话不存在或已过期。"}
        session.pending_verify_code = code
        logger.info("Verify code submitted for session=%s", session_key)
        return {"success": True, "message": "配对码已提交，等待验证。"}

    async def _refresh_qr_code(self, session: ActiveLoginSession) -> bool:
        """刷新二维码，成功返回 True。

        最多刷新 MAX_QR_REFRESH_COUNT 次，超过后返回 False 让会话过期。
        """
        if session.refresh_count >= MAX_QR_REFRESH_COUNT:
            logger.warning(
                "QR refresh limit reached (%d) for session=%s",
                MAX_QR_REFRESH_COUNT,
                session.session_key,
            )
            return False

        try:
            local_token_list = self._account_store.list_bot_tokens()
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    f"{FIXED_BASE_URL}/ilink/bot/get_bot_qrcode?bot_type={DEFAULT_ILINK_BOT_TYPE}",
                    json={"local_token_list": local_token_list},
                    headers={"Content-Type": "application/json"},
                    timeout=15.0,
                )
                resp.raise_for_status()
                data = QRCodeResponse.model_validate(resp.json())

            session.qrcode = data.qrcode
            session.qrcode_url = _make_qr_data_uri(data.qrcode_img_content)
            session.qrcode_link = data.qrcode_img_content
            session.started_at = time.time() * 1000
            session.pending_verify_code = None
            session.refresh_count += 1
            logger.info(
                "QR code refreshed for session=%s (%d/%d)",
                session.session_key,
                session.refresh_count,
                MAX_QR_REFRESH_COUNT,
            )
            return True
        except Exception as e:
            logger.error("Failed to refresh QR code: %s", e)
            return False
