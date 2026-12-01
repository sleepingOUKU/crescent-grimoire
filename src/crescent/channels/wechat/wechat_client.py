"""微信 iLink Bot HTTP API 客户端。

使用 httpx 异步客户端封装所有 API 调用，对应 openclaw-weixin/src/api/api.ts。
"""

from __future__ import annotations

import base64
import logging
import secrets
from typing import Any

import httpx

from crescent.channels.wechat.models import (
    GetUpdatesResponse,
    NotifyStartResponse,
    NotifyStopResponse,
    WeixinMessage,
)

logger = logging.getLogger(__name__)

# 默认超时配置
DEFAULT_LONG_POLL_TIMEOUT_MS = 35_000
DEFAULT_API_TIMEOUT_MS = 15_000
# CDN 上传超时（秒）：文件体较大，独立于普通 API 超时
_CDN_UPLOAD_TIMEOUT = 60.0
DEFAULT_CONFIG_TIMEOUT_MS = 10_000


def _build_client_version(version: str) -> int:
    """将语义化版本号编码为 uint32: 0x00MMNNPP。

    例: "0.1.0" -> 0x00000100 = 256
    """
    parts = version.split(".")
    major = int(parts[0]) if len(parts) > 0 else 0
    minor = int(parts[1]) if len(parts) > 1 else 0
    patch = int(parts[2]) if len(parts) > 2 else 0
    return ((major & 0xFF) << 16) | ((minor & 0xFF) << 8) | (patch & 0xFF)


def _random_wechat_uin() -> str:
    """生成 X-WECHAT-UIN 头部：随机 uint32 → 十进制字符串 → base64。"""
    uint32 = secrets.randbelow(2**32)
    return base64.b64encode(str(uint32).encode("utf-8")).decode("ascii")


class WeChatAPIClient:
    """微信 iLink Bot HTTP API 异步客户端。

    复用单个 httpx.AsyncClient 实例，所有请求自动附带鉴权和公共头部。
    """

    CHANNEL_VERSION = "2.4.3"

    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        route_tag: str | None = None,
        bot_agent: str = "Crescent",
        ilink_app_id: str = "bot",
        client_version: str = "0.1.0",
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._route_tag = route_tag
        self._bot_agent = bot_agent
        self._ilink_app_id = ilink_app_id
        self._client_version = _build_client_version(client_version)
        self._client: httpx.AsyncClient | None = None

    async def _ensure_client(self) -> httpx.AsyncClient:
        """获取或创建 httpx 客户端（复用单实例）。"""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                follow_redirects=True,
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._client

    def _build_base_info(self) -> dict[str, str]:
        """构造公共元数据。"""
        return {
            "channel_version": self.CHANNEL_VERSION,
            "bot_agent": self._bot_agent,
        }

    def _build_headers(self) -> dict[str, str]:
        """构造所有请求共享的头部。"""
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "X-WECHAT-UIN": _random_wechat_uin(),
            "iLink-App-Id": self._ilink_app_id,
            "iLink-App-ClientVersion": str(self._client_version),
        }
        if self._route_tag:
            headers["SKRouteTag"] = self._route_tag
        if self._token and self._token.strip():
            headers["Authorization"] = f"Bearer {self._token.strip()}"
        return headers

    # -----------------------------------------------------------------------
    # 核心 API 方法
    # -----------------------------------------------------------------------

    async def get_updates(
        self,
        get_updates_buf: str = "",
        timeout_ms: int | None = None,
    ) -> GetUpdatesResponse:
        """长轮询获取新消息。

        服务端可能 hold 请求长达 timeout_ms 毫秒。
        客户端超时时返回空响应（ret=0），调用方直接重试。
        """
        client = await self._ensure_client()
        url = f"{self._base_url}/ilink/bot/getupdates"
        body = {
            "get_updates_buf": get_updates_buf or "",
            "base_info": self._build_base_info(),
        }
        timeout_sec = (
            timeout_ms or DEFAULT_LONG_POLL_TIMEOUT_MS
        ) / 1000.0 + 5.0  # +5s 余量防止竞态
        try:
            resp = await client.post(
                url, json=body, headers=self._build_headers(), timeout=timeout_sec
            )
            resp.raise_for_status()
            logger.debug("getUpdates: status=%d body_len=%d", resp.status_code, len(resp.content))
            return GetUpdatesResponse.model_validate(resp.json())
        except httpx.TimeoutException:
            logger.debug(
                "getUpdates: client-side timeout after %dms, returning empty response", timeout_ms
            )
            return GetUpdatesResponse(ret=0, msgs=[], get_updates_buf=get_updates_buf)
        except httpx.HTTPStatusError as e:
            raise RuntimeError(
                f"getUpdates HTTP {e.response.status_code}: {e.response.text[:200]}"
            ) from e

    async def send_message(self, msg: WeixinMessage) -> None:
        """发送单条消息。"""
        client = await self._ensure_client()
        url = f"{self._base_url}/ilink/bot/sendmessage"
        body: dict[str, Any] = {
            "msg": msg.model_dump(exclude_none=True),
            "base_info": self._build_base_info(),
        }
        try:
            resp = await client.post(
                url,
                json=body,
                headers=self._build_headers(),
                timeout=DEFAULT_API_TIMEOUT_MS / 1000.0,
            )
            resp.raise_for_status()
            logger.debug("sendMessage: status=%d", resp.status_code)
        except httpx.HTTPStatusError as e:
            raise RuntimeError(
                f"sendMessage HTTP {e.response.status_code}: {e.response.text[:200]}"
            ) from e

    async def get_upload_url(
        self,
        *,
        filekey: str,
        media_type: int,
        to_user_id: str,
        rawsize: int,
        rawfilemd5: str,
        filesize: int,
        aeskey: str,
        no_need_thumb: bool = True,
    ) -> dict[str, Any]:
        """申请 CDN 上传地址（对齐官方 api.ts getUploadUrl）。

        filesize 为密文大小（PKCS7 补齐后），rawsize/rawfilemd5 为明文值，
        aeskey 为 16 字节密钥的 hex 字符串。
        返回响应 dict，含 upload_full_url（优先）或 upload_param（兜底拼接）。
        """
        client = await self._ensure_client()
        url = f"{self._base_url}/ilink/bot/getuploadurl"
        body: dict[str, Any] = {
            "filekey": filekey,
            "media_type": media_type,
            "to_user_id": to_user_id,
            "rawsize": rawsize,
            "rawfilemd5": rawfilemd5,
            "filesize": filesize,
            "no_need_thumb": no_need_thumb,
            "aeskey": aeskey,
            "base_info": self._build_base_info(),
        }
        try:
            resp = await client.post(
                url,
                json=body,
                headers=self._build_headers(),
                timeout=DEFAULT_API_TIMEOUT_MS / 1000.0,
            )
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPStatusError as e:
            raise RuntimeError(
                f"getUploadUrl HTTP {e.response.status_code}: {e.response.text[:200]}"
            ) from e

    async def upload_to_cdn(
        self,
        data: bytes,
        *,
        upload_full_url: str | None,
        upload_param: str | None,
        filekey: str,
        cdn_base_url: str,
        aeskey: bytes,
        max_retries: int = 3,
    ) -> str:
        """AES-128-ECB 加密后 POST 到 CDN（对齐官方 cdn-upload.ts uploadBufferToCdn）。

        重试策略：最多 max_retries 次；4xx 客户端错误立即失败不重试。
        返回响应头 x-encrypted-param（下行下载凭证）。
        """
        from crescent.channels.wechat.cdn_media import aes_ecb_encrypt, build_upload_url

        ciphertext = aes_ecb_encrypt(data, aeskey)
        full = (upload_full_url or "").strip()
        if full:
            url = full
        elif upload_param:
            url = build_upload_url(upload_param, filekey, cdn_base_url)
        else:
            raise RuntimeError("CDN 上传 URL 缺失（需 upload_full_url 或 upload_param）")

        client = await self._ensure_client()
        headers = {"Content-Type": "application/octet-stream"}
        last_error: Exception | None = None
        for attempt in range(1, max_retries + 1):
            resp = await client.post(
                url, content=ciphertext, headers=headers, timeout=_CDN_UPLOAD_TIMEOUT
            )
            if 400 <= resp.status_code < 500:
                err_msg = resp.headers.get("x-error-message") or resp.text
                raise RuntimeError(f"CDN 上传客户端错误 {resp.status_code}: {err_msg}")
            if resp.status_code != 200:
                err_msg = resp.headers.get("x-error-message") or str(resp.status_code)
                last_error = RuntimeError(f"CDN 上传服务端错误: {err_msg}")
                logger.warning("CDN 上传失败（第 %d 次）: %s", attempt, err_msg)
                continue
            download_param = resp.headers.get("x-encrypted-param")
            if not download_param:
                raise RuntimeError("CDN 上传响应缺少 x-encrypted-param 头")
            return download_param
        raise last_error or RuntimeError("CDN 上传失败")

    async def notify_start(self) -> NotifyStartResponse:
        """通知服务端 channel 启动。"""
        client = await self._ensure_client()
        url = f"{self._base_url}/ilink/bot/msg/notifystart"
        body = {"base_info": self._build_base_info()}
        try:
            resp = await client.post(
                url,
                json=body,
                headers=self._build_headers(),
                timeout=DEFAULT_CONFIG_TIMEOUT_MS / 1000.0,
            )
            resp.raise_for_status()
            return NotifyStartResponse.model_validate(resp.json())
        except Exception as e:
            logger.warning("notifyStart failed: %s", e)
            return NotifyStartResponse(ret=-1, errmsg=str(e))

    async def notify_stop(self) -> NotifyStopResponse:
        """通知服务端 channel 停止。"""
        client = await self._ensure_client()
        url = f"{self._base_url}/ilink/bot/msg/notifystop"
        body = {"base_info": self._build_base_info()}
        try:
            resp = await client.post(
                url,
                json=body,
                headers=self._build_headers(),
                timeout=DEFAULT_CONFIG_TIMEOUT_MS / 1000.0,
            )
            resp.raise_for_status()
            return NotifyStopResponse.model_validate(resp.json())
        except Exception as e:
            logger.warning("notifyStop failed: %s", e)
            return NotifyStopResponse(ret=-1, errmsg=str(e))

    async def close(self) -> None:
        """关闭 httpx 客户端连接池。"""
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
            logger.debug("WeChatAPIClient closed")

    def update_token(self, token: str) -> None:
        """更新鉴权 token（QR 登录成功后调用）。"""
        self._token = token
