"""WeChatChannelListener — 微信渠道监听器核心入口。

继承 ChannelListener，整合所有子模块（API 客户端、长轮询、QR 登录、状态持久化）。
入站支持文本/图片/文件/语音（视频跳过）；出站支持文本与图片/视频/任意文件（CDN 加密上传）。

对应 openclaw-weixin/src/channel.ts + src/messaging/send.ts。
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from typing import Any

from crescent.capability.extension.channel_listener import ChannelListener
from crescent.channels.inbound_media import (
    MAX_INBOUND_FILE_BYTES,
    decode_text_if_small,
    inbound_session_id,
    inbound_workspace_id,
    sniff_mime,
)
from crescent.channels.reply_split import ReplySplitConfig, send_reply_segmented
from crescent.channels.wechat.account_store import AccountStore
from crescent.channels.wechat.cdn_media import (
    aes_ecb_padded_size,
    download_file,
    download_image,
)
from crescent.channels.wechat.config import WeChatConfig
from crescent.channels.wechat.context_token_store import ContextTokenStore
from crescent.channels.wechat.models import (
    CDNMedia,
    FileItem,
    ImageItem,
    MessageItem,
    MessageItemType,
    MessageState,
    MessageType,
    TextItem,
    UploadMediaType,
    VideoItem,
    VoiceItem,
    WeixinMessage,
)
from crescent.channels.wechat.monitor import WeChatMonitor
from crescent.channels.wechat.qr_login import QRLoginManager
from crescent.channels.wechat.session_guard import SessionGuard
from crescent.channels.wechat.state_persistence import StatePersistence
from crescent.channels.wechat.wechat_client import WeChatAPIClient
from crescent.core.paths import resolve_path
from crescent.models.constants import OWNER_USER_ID
from crescent.models.media import (
    FileCapabilities,
    FileSpec,
    FileTarget,
    OutboundMediaType,
    SendFileErrorCode,
    SendFileResult,
)
from crescent.models.message import ChannelMessage, ChannelResponse

logger = logging.getLogger(__name__)

# 渠道无关媒体归类 → iLink 上传类型
# 对齐官方 send-media.ts：仅图片/视频走原生类型，其余（含音频）一律按 FILE 发送
_UPLOAD_MEDIA_TYPE_MAP = {
    OutboundMediaType.IMAGE: UploadMediaType.IMAGE,
    OutboundMediaType.VIDEO: UploadMediaType.VIDEO,
}

# 纯文件消息的正文占位（resolve 阶段替换为内联内容或文件路径，避免空 content 被丢弃）
_FILE_PLACEHOLDER = "[文件]"

# 纯语音消息的正文占位（无服务端转写文本时；有转写文本直接作为正文）
_VOICE_PLACEHOLDER = "[语音]"


def _pcm_to_wav(pcm: bytes, sample_rate: int) -> bytes:
    """把 raw pcm_s16le 字节流包装为 WAV 容器（单声道 16bit，对齐官方 pcmBytesToWav）。"""
    import struct

    data_size = len(pcm)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,  # fmt chunk size
        1,  # PCM format
        1,  # mono
        sample_rate,
        sample_rate * 2,  # byte rate (mono 16-bit)
        2,  # block align
        16,  # bits per sample
        b"data",
        data_size,
    )
    return header + pcm


def _silk_to_wav(silk: bytes, sample_rate: int = 24_000) -> bytes | None:
    """SILK → WAV 转码（对齐官方 silkToWav：转码器不可用或解码失败返回 None）。

    可选依赖 pilk（pip install pilk）；未安装时返回 None，调用方保存原始 SILK。
    """
    import os
    import tempfile

    try:
        import pilk
    except ImportError:
        logger.debug("pilk 未安装，SILK 语音保存原始格式")
        return None
    try:
        with tempfile.TemporaryDirectory() as td:
            silk_path = os.path.join(td, "in.silk")
            pcm_path = os.path.join(td, "out.pcm")
            with open(silk_path, "wb") as f:
                f.write(silk)
            pilk.decode(silk_path, pcm_path, sample_rate=sample_rate)
            with open(pcm_path, "rb") as f:
                pcm = f.read()
        if not pcm:
            return None
        return _pcm_to_wav(pcm, sample_rate)
    except Exception as e:
        logger.debug("SILK→WAV 转码失败，回退原始 SILK: %s", e)
        return None


class WeChatChannelListener(ChannelListener):
    """微信渠道监听器。

    通过 iLink Bot API 长轮询接收微信消息，并通过 API 发送回复。
    入站：文本 + 图片/文件/语音（语音优先消费服务端转写文本）；视频暂跳过。
    出站：文本 + 图片/视频/任意文件（经 CDN AES 加密上传）。

    生命周期:
        __init__() → 保存配置
        start()    → 初始化组件 → 加载账号 → 创建 API 客户端 → 启动 Monitor
        stop()     → 停止 Monitor → notify_stop → 关闭 httpx
    """

    name: str = "wechat"
    channel_type: str = "wechat"
    description: str = "微信渠道 — 通过 iLink Bot API 长轮询收发微信消息"

    def __init__(self, config: dict[str, Any] | None = None, **kwargs: Any) -> None:
        super().__init__(config, **kwargs)
        self._wechat_config: WeChatConfig | None = None
        self._api_client: WeChatAPIClient | None = None
        self._monitor: WeChatMonitor | None = None
        self._account_store: AccountStore | None = None
        self._state_persistence: StatePersistence | None = None
        self._context_token_store: ContextTokenStore | None = None
        self._session_guard: SessionGuard | None = None
        self._qr_login_manager: QRLoginManager | None = None
        self._account_id: str | None = None
        self._token: str | None = None
        self._data_dir: str = ""

    @property
    def qr_login_manager(self) -> QRLoginManager | None:
        """暴露给 Web API 路由使用（wechat_auth.py 通过此属性访问 QRLoginManager）。"""
        return self._qr_login_manager

    # -----------------------------------------------------------------------
    # 生命周期
    # -----------------------------------------------------------------------

    def _init_components(self) -> None:
        """根据配置初始化所有子组件。"""
        cfg = self._config or {}
        self._wechat_config = WeChatConfig(**cfg.get("config", {}))
        wc = self._wechat_config

        # 解析 data_dir（绝对路径原样；data/ 前缀挂到数据根目录，跟随 CRESCENT_DATA_DIR）
        self._data_dir = str(resolve_path(wc.data_dir))

        self._account_store = AccountStore(self._data_dir)
        self._state_persistence = StatePersistence(self._data_dir)
        self._context_token_store = ContextTokenStore(self._data_dir)
        self._session_guard = SessionGuard()
        self._qr_login_manager = QRLoginManager(self._account_store, self._session_guard)

        # 注册登录成功回调：自动 enabled=true + 热重载启动 Monitor
        self._qr_login_manager.set_on_login_success(self._on_login_success)

        # 加载账号并尝试创建客户端/监听器
        self._load_account_and_create_monitor()

    def _load_account_and_create_monitor(self) -> None:
        """从 AccountStore 加载账号，创建 API 客户端和 Monitor（不启动）。"""
        wc = self._wechat_config
        if not wc or not self._account_store:
            return

        account_ids = self._account_store.list_account_ids()
        if account_ids:
            self._account_id = account_ids[0]
            account_data = self._account_store.load_account(self._account_id)
            if account_data:
                self._token = account_data.get("token", "").strip() or None
                base_url = account_data.get("baseUrl", "").strip() or wc.base_url
            else:
                base_url = wc.base_url

            # 恢复 context_token 缓存
            self._context_token_store.restore(self._account_id)
            logger.info(
                "Loaded account: id=%s has_token=%s base_url=%s",
                self._account_id,
                bool(self._token),
                base_url,
            )
        else:
            base_url = wc.base_url
            logger.info("No accounts configured, QR login available via web API")

        if self._token:
            self._api_client = WeChatAPIClient(
                base_url=base_url,
                token=self._token,
                route_tag=wc.route_tag,
                bot_agent=wc.bot_agent,
                ilink_app_id=wc.ilink_app_id,
                client_version=wc.client_version,
            )
            self._monitor = WeChatMonitor(
                api_client=self._api_client,
                state_persistence=self._state_persistence,
                session_guard=self._session_guard,
                account_id=self._account_id or "default",
                long_poll_timeout_ms=wc.long_poll_timeout_ms,
                max_consecutive_failures=wc.max_consecutive_failures,
                backoff_delay_ms=wc.backoff_delay_ms,
                retry_delay_ms=wc.retry_delay_ms,
            )
            self._monitor.on_message(self._handle_inbound_message)

    async def start(self) -> None:
        """启动微信渠道监听。"""
        self._init_components()

        # 启停开关统一读取外层 listeners.wechat.enabled（插件内层 config.enabled 已废弃）
        # 未启用时仅初始化组件（供 QR 登录使用）但不启动 Monitor
        if not (self._config or {}).get("enabled", False):
            logger.info(
                "WeChat channel: disabled in config, monitor not started (QR login still available)"
            )
            self._running = False
            return

        if not self._monitor:
            logger.warning(
                "WeChat channel: no account configured, monitor not started. "
                "Use QR login via web API to configure."
            )
            self._running = True
            return

        self._running = True

        # 通知服务端启动
        try:
            await self._api_client.notify_start()
        except Exception as e:
            logger.warning("notify_start failed (non-fatal): %s", e)

        await self._monitor.start()
        logger.info("WeChat channel started: account=%s", self._account_id)

    async def reload(self) -> None:
        """热重载：QR 登录成功后重新加载账号并启动 Monitor。

        对应 TS 版的 triggerWeixinChannelReload() + gateway.startAccount()。
        不需要重启服务，直接重新初始化账号/客户端/监听器并启动。
        """
        logger.info("WeChat channel: hot-reload triggered after login success")

        # 停止旧 Monitor
        if self._monitor and not self._monitor._stop_event.is_set():
            await self._monitor.stop()
        if self._api_client:
            try:
                await self._api_client.notify_stop()
            except Exception:
                pass
            await self._api_client.close()

        # 重置状态
        self._api_client = None
        self._monitor = None
        self._token = None
        self._account_id = None

        # 重新加载账号并创建 Monitor
        self._load_account_and_create_monitor()

        if not self._monitor:
            logger.warning("WeChat channel reload: no token available, monitor not started")
            return

        self._running = True

        # 通知服务端启动
        try:
            await self._api_client.notify_start()
        except Exception as e:
            logger.warning("notify_start failed during reload (non-fatal): %s", e)

        await self._monitor.start()
        logger.info("WeChat channel reloaded and started: account=%s", self._account_id)

    async def _on_login_success(self, account_id: str) -> None:
        """登录成功回调：自动设置 enabled=true 并触发热重载。"""
        # 1. 自动将 enabled 置为 true（持久化到 global_config.json）
        if self.context and self.context.config_manager:
            self.context.config_manager.set("listeners.wechat.enabled", True)
            self.context.config_manager.save()
            logger.info("Auto-enabled wechat channel in config after login success")

        # 2. 热重载：加载新账号并启动 Monitor
        await self.reload()

    async def stop(self) -> None:
        """停止微信渠道监听。"""
        if self._monitor:
            await self._monitor.stop()

        if self._api_client:
            try:
                await self._api_client.notify_stop()
            except Exception as e:
                logger.warning("notify_stop failed (non-fatal): %s", e)
            await self._api_client.close()

        self._running = False
        logger.info("WeChat channel stopped")

    # -----------------------------------------------------------------------
    # 消息处理
    # -----------------------------------------------------------------------

    def normalize_message(self, raw: Any) -> ChannelMessage | None:
        """将 WeixinMessage 转换为 ChannelMessage。

        支持 TEXT / IMAGE / FILE / VOICE 消息项；视频暂不处理（记日志跳过）。
        语音优先消费服务端转写文本（voice_item.text 直接作为正文，对齐官方
        bodyFromItemList，不再下载音频）；无转写的语音引用存
        metadata["wechat_voice_attachments"]，由 _resolve_inbound_voices 下载落盘。
        纯图片/文件/语音消息分别以 "[图片]" / "[文件]" / "[语音]" 占位，
        附件引用存 metadata，由 _resolve_inbound_* 异步下载解密（normalize 为同步方法）。
        """
        if not isinstance(raw, WeixinMessage):
            return None

        # 仅处理用户发送的消息
        if raw.message_type != MessageType.USER:
            return None

        # 提取文本内容 + 图片/文件/语音引用（同一消息的多个 item 可混合存在）
        text = ""
        image_items: list[dict] = []
        file_items: list[dict] = []
        voice_items: list[dict] = []
        if raw.item_list:
            for item in raw.item_list:
                if item.type == MessageItemType.TEXT and item.text_item and not text:
                    text = item.text_item.text or ""
                elif item.type == MessageItemType.IMAGE and item.image_item:
                    meta = self._image_item_meta(item.image_item)
                    if meta:
                        image_items.append(meta)
                elif item.type == MessageItemType.FILE and item.file_item:
                    meta = self._file_item_meta(item.file_item)
                    if meta:
                        file_items.append(meta)
                elif item.type == MessageItemType.VOICE and item.voice_item:
                    voice = item.voice_item
                    if voice.text:
                        if not text:  # 首个文本来源生效（与官方 bodyFromItemList 一致）
                            text = voice.text
                    else:
                        meta = self._voice_item_meta(voice)
                        if meta:
                            voice_items.append(meta)

        if not text and not image_items and not file_items and not voice_items:
            logger.debug(
                "Skipping non-text message: from=%s message_id=%s", raw.from_user_id, raw.message_id
            )
            return None

        # 存储 context_token（出站消息必须携带）
        if raw.context_token and raw.from_user_id and self._account_id:
            self._context_token_store.set(self._account_id, raw.from_user_id, raw.context_token)

        metadata = {
            "platform_sender_id": raw.from_user_id or "",
            "wechat_message_id": raw.message_id,
            "wechat_seq": raw.seq,
            "context_token": raw.context_token,
            "group_id": raw.group_id,
            # 当前账号（供 Presence 通用读取，多账号推送时回带）
            "account_id": self._account_id,
        }
        if image_items:
            metadata["wechat_image_items"] = image_items
        if file_items:
            metadata["wechat_file_attachments"] = file_items
        if voice_items:
            metadata["wechat_voice_attachments"] = voice_items

        return ChannelMessage(
            channel_type="wechat",
            # 单人助手：user_id 统一为全局唯一用户，平台发送者 ID 存于 metadata 供回复路由
            user_id=OWNER_USER_ID,
            # 不预置 session_id：交给 SessionManager 按渠道路由规则解析
            session_id="",
            content=text
            or (_VOICE_PLACEHOLDER if voice_items else (_FILE_PLACEHOLDER if file_items else "[图片]")),
            # 与 QQ 一致：文件/语音不改变 message_type，图片才标记 user_image
            message_type="user_image" if image_items else "user_text",
            workspace_id=inbound_workspace_id(self.channel_type, self._config),
            metadata=metadata,
        )

    @staticmethod
    def _image_item_meta(img: ImageItem) -> dict | None:
        """提取图片消息项的 CDN 下载引用；无下载地址时返回 None。"""
        media = img.media
        eqp = media.encrypt_query_param if media else None
        full_url = media.full_url if media else None
        if not eqp and not full_url:
            return None
        return {
            "encrypt_query_param": eqp,
            "full_url": full_url,
            "aes_key": media.aes_key if media else None,
            "image_aeskey": img.aeskey,
        }

    @staticmethod
    def _file_item_meta(file_item: FileItem) -> dict | None:
        """提取文件消息项的 CDN 下载引用；无下载地址时返回 None。

        官方 media-download.ts FILE 分支要求 media.aes_key 才解密下载，
        key 缺失时仍保留引用（原文件名可见），由 resolve 阶段降级为失败提示。
        """
        media = file_item.media
        eqp = media.encrypt_query_param if media else None
        full_url = media.full_url if media else None
        if not eqp and not full_url:
            return None
        return {
            "filename": file_item.file_name or "",
            "encrypt_query_param": eqp,
            "full_url": full_url,
            "aes_key": media.aes_key if media else None,
        }

    @staticmethod
    def _voice_item_meta(voice: VoiceItem) -> dict | None:
        """提取语音消息项的 CDN 下载引用（无转写文本时才调用）；无下载地址时返回 None。

        下载/解密要求与文件相同（官方要求 media.aes_key），复用 download_file。
        """
        media = voice.media
        eqp = media.encrypt_query_param if media else None
        full_url = media.full_url if media else None
        if not eqp and not full_url:
            return None
        return {
            "encrypt_query_param": eqp,
            "full_url": full_url,
            "aes_key": media.aes_key if media else None,
            "playtime": voice.playtime,
        }

    async def _resolve_inbound_images(self, message: ChannelMessage) -> None:
        """下载解密 metadata 中的图片 → ImageStorage → message.images。

        单张失败仅跳过；全部失败且无成功图片时 content 追加失败提示。
        """
        items = (message.metadata or {}).get("wechat_image_items")
        if not items:
            return
        image_storage = self.context.image_storage if self.context else None
        if image_storage is None:
            logger.warning("WeChat: image_storage 不可用，跳过入站图片下载")
            return
        cdn_base_url = (
            self._wechat_config.cdn_base_url if self._wechat_config else WeChatConfig().cdn_base_url
        )
        session_id = inbound_session_id(self.channel_type, self._config)
        workspace_id = inbound_workspace_id(self.channel_type, self._config)
        failed = 0
        for it in items:
            try:
                data = await download_image(it, cdn_base_url)
                ref = await image_storage.save(
                    data, session_id, "", sniff_mime(data), workspace_id
                )
                message.images.append(ref)
            except Exception as e:
                failed += 1
                logger.warning("WeChat: 入站图片下载/解密失败: %s", e)
        if failed and not message.images:
            message.content = (message.content or "[图片]") + "（图片接收失败）"
        elif message.images:
            logger.info(
                "WeChat: 入站图片已保存 %d/%d: session=%s",
                len(message.images),
                len(items),
                session_id,
            )

    async def _resolve_inbound_files(self, message: ChannelMessage) -> None:
        """下载解密 metadata 中的文件 → ImageStorage.save_file → 正文给内联内容或落盘路径。

        参照 QQ 渠道文件处理：小文本文件直接内联正文（LLM 零工具轮次可见），
        大文件/二进制写入 data/ 沙箱内绝对路径供 LLM 用 file_read 读取。
        单个失败仅降级为提示，不阻断其余文件。
        """
        items = (message.metadata or {}).get("wechat_file_attachments")
        if not items:
            return
        image_storage = self.context.image_storage if self.context else None
        if image_storage is None:
            logger.warning("WeChat: image_storage 不可用，跳过入站文件下载")
            return
        cdn_base_url = (
            self._wechat_config.cdn_base_url if self._wechat_config else WeChatConfig().cdn_base_url
        )
        session_id = inbound_session_id(self.channel_type, self._config)
        workspace_id = inbound_workspace_id(self.channel_type, self._config)

        parts = [
            await self._resolve_one_file(it, image_storage, cdn_base_url, session_id, workspace_id)
            for it in items
        ]
        merged = "\n".join(parts)
        if message.content == _FILE_PLACEHOLDER:
            message.content = merged
        else:
            message.content = f"{message.content}\n{merged}".strip()
        logger.info("WeChat: 入站文件已处理 %d 个: session=%s", len(items), session_id)

    async def _resolve_one_file(
        self,
        att: dict,
        storage: Any,
        cdn_base_url: str,
        session_id: str,
        workspace_id: str,
    ) -> str:
        """下载单个文件附件并生成正文片段（内联/路径混合策略，与 QQ 渠道一致）。"""
        filename = att.get("filename") or "未命名文件"
        try:
            data = await download_file(att, cdn_base_url, max_bytes=MAX_INBOUND_FILE_BYTES)
            saved_path = await storage.save_file(data, session_id, filename, workspace_id)
        except Exception as e:
            logger.warning("WeChat: 入站文件下载失败 filename=%s: %s", filename, e)
            return f"[文件 {filename} 接收失败]"
        text = decode_text_if_small(data)
        if text is not None:
            return f"[用户发送文件 {filename}，内容如下]\n{text}\n[文件 {filename} 结束]"
        return (
            f"[用户发送文件 {filename}（{len(data)} 字节），已保存至 {saved_path}，"
            f"需要时可用 file_read 工具读取]"
        )

    async def _resolve_inbound_voices(self, message: ChannelMessage) -> None:
        """下载解密 metadata 中的语音 → SILK 解码（可选）→ 落盘 → 正文给落盘路径。

        带服务端转写文本的语音在 normalize 阶段已并入正文，不会进入本方法；
        无转写的语音下载 SILK 音频：装有 pilk 时转码为 WAV，否则保存原始 SILK。
        参照文件处理给出落盘路径（data/ 沙箱内）；单个失败仅降级为提示。
        """
        items = (message.metadata or {}).get("wechat_voice_attachments")
        if not items:
            return
        image_storage = self.context.image_storage if self.context else None
        if image_storage is None:
            logger.warning("WeChat: image_storage 不可用，跳过入站语音下载")
            return
        cdn_base_url = (
            self._wechat_config.cdn_base_url if self._wechat_config else WeChatConfig().cdn_base_url
        )
        session_id = inbound_session_id(self.channel_type, self._config)
        workspace_id = inbound_workspace_id(self.channel_type, self._config)

        parts = [
            await self._resolve_one_voice(
                it, idx, image_storage, cdn_base_url, session_id, workspace_id
            )
            for idx, it in enumerate(items)
        ]
        merged = "\n".join(parts)
        if message.content == _VOICE_PLACEHOLDER:
            message.content = merged
        else:
            message.content = f"{message.content}\n{merged}".strip()
        logger.info("WeChat: 入站语音已处理 %d 条: session=%s", len(items), session_id)

    async def _resolve_one_voice(
        self,
        att: dict,
        index: int,
        storage: Any,
        cdn_base_url: str,
        session_id: str,
        workspace_id: str,
    ) -> str:
        """下载单个语音附件并生成正文片段（SILK 解码可选，落盘路径与文件处理一致）。"""
        playtime_ms = att.get("playtime") or 0
        duration = f"约 {playtime_ms / 1000:.0f} 秒" if playtime_ms else ""
        try:
            silk = await download_file(att, cdn_base_url, max_bytes=MAX_INBOUND_FILE_BYTES)
            wav = _silk_to_wav(silk)
            if wav is not None:
                filename = f"voice_{index + 1}.wav"
                data = wav
            else:
                filename = f"voice_{index + 1}.silk"
                data = silk
            saved_path = await storage.save_file(data, session_id, filename, workspace_id)
        except Exception as e:
            logger.warning("WeChat: 入站语音下载失败 index=%d: %s", index + 1, e)
            return "[语音 接收失败]"
        return f"[用户发送语音{duration}，音频已保存至 {saved_path}]"

    async def send_message(self, response: ChannelResponse) -> None:
        """向微信发送回复消息。

        通用消费 response.account_id：若主动/定时消息携带了目标账号，
        则按该账号投递；否则回落到本监听器绑定的默认账号。
        核心层不感知微信多账号细节。
        """
        if not self._api_client:
            logger.error("Cannot send: API client not initialized (no account configured)")
            return

        # 目标账号：优先使用消息指定的账号（多账号推送），否则默认账号
        account_id = response.account_id or self._account_id
        if not account_id:
            logger.error("Cannot send: no account configured")
            return

        # 检查会话是否被暂停
        try:
            self._session_guard.assert_active(account_id)
        except RuntimeError as e:
            logger.error("Cannot send: %s", e)
            return

        # 解析目标用户：优先从 metadata 取平台发送者 ID（单人助手统一 user_id 后必须如此）
        target_user_id = (response.metadata or {}).get("platform_sender_id") or response.user_id

        # 查找 context_token（必须携带，否则服务端可能拒绝）
        context_token = self._context_token_store.get(account_id, target_user_id)
        if not context_token:
            logger.warning(
                "context_token missing for user=%s account=%s, message may be rejected by server",
                target_user_id,
                account_id,
            )

        # 分段投递：按句末标点切分为多条消息依次发出（模拟 IM 聊天节奏）；
        # 各段复用同一 context_token（与 send_file caption 补发同例）。
        await send_reply_segmented(
            content=response.content,
            response_type=response.response_type,
            cfg=self._reply_split_config(),
            send_one=lambda seg: self._send_one_text(seg, target_user_id, context_token),
        )

    def _reply_split_config(self) -> ReplySplitConfig:
        """读取分段投递配置（三级合并：渠道覆盖 > 全局段 > 内置默认）。"""
        cm = self.context.config_manager if self.context else None
        raw = cm.get_reply_splitting_config(self.channel_type) if cm else None
        return ReplySplitConfig.from_dict(raw)

    async def _send_one_text(
        self, content: str, target_user_id: str, context_token: str | None
    ) -> None:
        """发送单条文本消息（每条独立 client_id）。

        异常向上抛出，由 send_reply_segmented 统一做合并补发兜底。
        """
        client_id = f"crescent-{secrets.token_hex(8)}"
        msg = WeixinMessage(
            from_user_id="",
            to_user_id=target_user_id,
            client_id=client_id,
            message_type=MessageType.BOT,
            message_state=MessageState.FINISH,
            item_list=[
                MessageItem(
                    type=MessageItemType.TEXT,
                    text_item=TextItem(text=content),
                ),
            ],
            context_token=context_token,
        )
        await self._api_client.send_message(msg)
        logger.debug("Sent message to user=%s client_id=%s", target_user_id, client_id)

    # -----------------------------------------------------------------------
    # 文件发送（send_file 工具路由目标）
    # -----------------------------------------------------------------------

    def file_capabilities(self) -> FileCapabilities:
        """微信经 iLink CDN 可发任意文件（对齐官方 upload.ts/send-media.ts）。"""
        return FileCapabilities(
            supported_media_types={
                OutboundMediaType.IMAGE,
                OutboundMediaType.VIDEO,
                OutboundMediaType.AUDIO,
                OutboundMediaType.FILE,
            },
            max_bytes=100 * 1024 * 1024,
            note="图片/视频走原生类型，其余文件（含音频）均按 FILE 加密上传发送",
        )

    async def send_file(self, spec: FileSpec, target: FileTarget) -> SendFileResult:
        """上传文件到 iLink CDN 并发送媒体消息（四步：预处理→取上传地址→CDN 上传→发消息）。"""
        if not self._api_client:
            return SendFileResult(
                success=False,
                error="微信 API 客户端未初始化（未登录账号）",
                error_code=SendFileErrorCode.UNSUPPORTED_CHANNEL,
                fallback_hint="微信渠道未就绪，可告知用户稍后再试",
            )
        account_id = target.account_id or self._account_id
        if not account_id:
            return SendFileResult(
                success=False,
                error="无可用微信账号",
                error_code=SendFileErrorCode.UNSUPPORTED_CHANNEL,
                fallback_hint="微信渠道未登录",
            )
        target_user_id = (target.metadata or {}).get("platform_sender_id") or target.user_id
        if not target_user_id:
            return SendFileResult(
                success=False,
                error="缺少目标微信用户 ID",
                error_code=SendFileErrorCode.VALIDATION_FAILED,
                fallback_hint="无法确定接收人",
            )
        try:
            self._session_guard.assert_active(account_id)
        except RuntimeError as e:
            return SendFileResult(
                success=False,
                error=str(e),
                error_code=SendFileErrorCode.UNSUPPORTED_CHANNEL,
                fallback_hint="微信会话已暂停",
            )

        cdn_base_url = (
            self._wechat_config.cdn_base_url if self._wechat_config else WeChatConfig().cdn_base_url
        )
        data = spec.path.read_bytes()
        filekey = secrets.token_hex(8)
        aeskey = secrets.token_bytes(16)
        aeskey_hex = aeskey.hex()
        upload_media_type = _UPLOAD_MEDIA_TYPE_MAP.get(spec.media_type, UploadMediaType.FILE)

        ciphertext_size = aes_ecb_padded_size(len(data))
        download_param, upload_error = await self._upload_to_cdn(
            self._api_client,
            data=data,
            filekey=filekey,
            aeskey=aeskey,
            aeskey_hex=aeskey_hex,
            upload_media_type=upload_media_type,
            target_user_id=target_user_id,
            cdn_base_url=cdn_base_url,
            filesize=ciphertext_size,
        )
        if upload_error is not None:
            return upload_error

        item = self._build_media_item(spec, download_param, aeskey_hex, ciphertext_size)
        return await self._send_file_messages(
            self._api_client, spec, item, account_id, target_user_id
        )

    async def _upload_to_cdn(
        self,
        api_client: WeChatAPIClient,
        *,
        data: bytes,
        filekey: str,
        aeskey: bytes,
        aeskey_hex: str,
        upload_media_type: int,
        target_user_id: str,
        cdn_base_url: str,
        filesize: int,
    ) -> tuple[str | None, SendFileResult | None]:
        """取上传地址并上传到 CDN，返回 (download_param, 失败结果)。"""
        try:
            upload_resp = await api_client.get_upload_url(
                filekey=filekey,
                media_type=upload_media_type,
                to_user_id=target_user_id,
                rawsize=len(data),
                rawfilemd5=hashlib.md5(data, usedforsecurity=False).hexdigest(),
                filesize=filesize,
                aeskey=aeskey_hex,
            )
            download_param = await api_client.upload_to_cdn(
                data,
                upload_full_url=upload_resp.get("upload_full_url") or None,
                upload_param=upload_resp.get("upload_param") or None,
                filekey=filekey,
                cdn_base_url=cdn_base_url,
                aeskey=aeskey,
            )
        except Exception as e:
            logger.error("微信文件上传失败: %s", e)
            return None, SendFileResult(
                success=False,
                error=str(e),
                error_code=SendFileErrorCode.UPLOAD_FAILED,
                fallback_hint="文件上传到微信 CDN 失败，可稍后再试或改用文字描述",
            )
        return download_param, None

    @staticmethod
    def _build_media_item(
        spec: FileSpec, download_param: str | None, aeskey_hex: str, ciphertext_size: int
    ) -> MessageItem:
        """按媒体类型构造消息条目。

        aes_key 编码对齐官方：base64(hex 字符串的 utf-8 字节)。
        图片带 mid_size、视频带 video_size（均为密文大小，对齐官方 send.ts）。
        音频与其余类型一律按 FILE 消息发送（对齐官方 send-media.ts 路由）。
        """
        media = CDNMedia(
            encrypt_query_param=download_param,
            aes_key=base64.b64encode(aeskey_hex.encode("utf-8")).decode("ascii"),
            encrypt_type=1,
        )
        if spec.media_type == OutboundMediaType.IMAGE:
            return MessageItem(
                type=MessageItemType.IMAGE,
                image_item=ImageItem(media=media, mid_size=ciphertext_size),
            )
        if spec.media_type == OutboundMediaType.VIDEO:
            return MessageItem(
                type=MessageItemType.VIDEO,
                video_item=VideoItem(media=media, video_size=ciphertext_size),
            )
        return MessageItem(
            type=MessageItemType.FILE,
            file_item=FileItem(media=media, file_name=spec.filename, len=str(spec.size)),
        )

    async def _send_file_messages(
        self,
        api_client: WeChatAPIClient,
        spec: FileSpec,
        item: MessageItem,
        account_id: str,
        target_user_id: str,
    ) -> SendFileResult:
        """发送媒体消息（有 caption 时追加一条文本消息），返回发送结果。"""
        context_token = self._context_token_store.get(account_id, target_user_id)
        if not context_token:
            logger.warning(
                "context_token missing for user=%s, file message may be rejected", target_user_id
            )
        client_id = f"crescent-{secrets.token_hex(8)}"
        try:
            await api_client.send_message(
                self._build_outbound_message(target_user_id, client_id, item, context_token)
            )
            if spec.caption:
                caption_item = MessageItem(
                    type=MessageItemType.TEXT, text_item=TextItem(text=spec.caption)
                )
                await api_client.send_message(
                    self._build_outbound_message(
                        target_user_id,
                        f"crescent-{secrets.token_hex(8)}",
                        caption_item,
                        context_token,
                    )
                )
        except Exception as e:
            logger.error("微信文件消息发送失败: %s", e)
            return SendFileResult(
                success=False,
                error=str(e),
                error_code=SendFileErrorCode.SEND_FAILED,
                fallback_hint="文件已上传但消息发送失败，可稍后再试",
            )
        logger.info("微信文件已发送: user=%s file=%s", target_user_id, spec.filename)
        return SendFileResult(success=True, message_id=client_id)

    @staticmethod
    def _build_outbound_message(
        to_user_id: str, client_id: str, item: MessageItem, context_token: str | None
    ) -> WeixinMessage:
        return WeixinMessage(
            from_user_id="",
            to_user_id=to_user_id,
            client_id=client_id,
            message_type=MessageType.BOT,
            message_state=MessageState.FINISH,
            item_list=[item],
            context_token=context_token,
        )

    # -----------------------------------------------------------------------
    # 内部回调
    # -----------------------------------------------------------------------

    async def _handle_inbound_message(self, raw_msg: WeixinMessage) -> None:
        """长轮询回调：标准化消息并触发事件。"""
        channel_msg = self.normalize_message(raw_msg)
        if channel_msg:
            logger.info(
                "Inbound: user=%s content=%s...",
                channel_msg.user_id,
                channel_msg.content[:50],
            )
            await self._resolve_inbound_images(channel_msg)
            await self._resolve_inbound_files(channel_msg)
            await self._resolve_inbound_voices(channel_msg)
            await self._fire_event(channel_msg)
