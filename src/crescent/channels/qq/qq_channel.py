"""QQChannelListener — QQ 渠道监听器核心入口。

继承 ChannelListener，通过 qq-botpy SDK 接入 QQ 官方机器人平台。
支持四种消息场景：频道 @消息、频道私信、群聊 @消息、C2C 好友消息。

对应 botpy SDK: https://github.com/tencent-connect/botpy

线程模型:
    主事件循环 (FastAPI/asyncio)
    ├── QQChannelListener.start()  → 启动 bot 线程
    ├── QQChannelListener.send_message() → run_coroutine_threadsafe → bot loop
    └── QQChannelListener.stop()   → run_coroutine_threadsafe → bot loop

    Bot 线程 (独立事件循环)
    └── CrescentQQClient.run()     → 阻塞运行 WebSocket Gateway
        ├── on_at_message_create      → _handle_message → _fire_event (跨线程调度回主循环)
        ├── on_direct_message_create   → 同上
        ├── on_group_at_message_create → 同上
        └── on_c2c_message_create      → 同上
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from typing import Any

from crescent.capability.extension.channel_listener import ChannelListener
from crescent.channels.inbound_media import (
    MAX_INBOUND_FILE_BYTES,
    decode_text_if_small,
    download_bytes,
    inbound_session_id,
    inbound_workspace_id,
    normalize_url,
    sniff_mime,
)
from crescent.channels.qq.config import QQConfig
from crescent.channels.reply_split import ReplySplitConfig, send_reply_segmented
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

# 重连参数
_MAX_RECONNECT_ATTEMPTS = 10
_RECONNECT_BASE_DELAY = 2.0  # 秒，指数退避基数
_RECONNECT_MAX_DELAY = 60.0  # 最大退避时间

# 频道系 file_image 本地直传支持的图片 mime（官方仅标注 png/jpg）
_QQ_DIRECT_IMAGE_MIMES = {"image/png", "image/jpeg"}
# 频道图片大小上限（保守取 10MB）
_QQ_IMAGE_MAX_BYTES = 10 * 1024 * 1024
# 分片上传统一大小上限（取官方各类型软限制最大值 200MB；实际按类型由平台校验）
_QQ_FILE_MAX_BYTES = 200 * 1024 * 1024

# upload_prepare 必填的 md5_10m 字段：文件前 10002432 字节的 MD5（官方定义值）
_QQ_MD5_10M_BYTES = 10002432

# 渠道无关媒体类型 → QQ file_type 映射（1 图片 2 视频 3 语音 4 文件）
_QQ_FILE_TYPE_MAP = {
    OutboundMediaType.IMAGE: 1,
    OutboundMediaType.VIDEO: 2,
    OutboundMediaType.AUDIO: 3,
    OutboundMediaType.FILE: 4,
}

# 纯文件消息的正文占位（resolve 阶段替换为内联内容或文件路径，避免空 content 被丢弃）
_FILE_PLACEHOLDER = "[文件]"


def _qq_format_ok(media_type: OutboundMediaType, mime: str, filename: str) -> tuple[bool, str]:
    """QQ 富媒体格式硬约束：图片 png/jpg、视频 mp4、语音 silk；文件类型不限。"""
    name = (filename or "").lower()
    if media_type == OutboundMediaType.IMAGE:
        return (mime in _QQ_DIRECT_IMAGE_MIMES), "QQ 图片仅支持 png/jpg"
    if media_type == OutboundMediaType.VIDEO:
        return (mime == "video/mp4" or name.endswith(".mp4")), "QQ 视频仅支持 mp4"
    if media_type == OutboundMediaType.AUDIO:
        return (name.endswith(".silk") or "silk" in mime.lower()), "QQ 语音仅支持 silk 格式"
    return True, ""


class _ReplyBudgetTracker:
    """按 msg_id 跟踪被动回复配额并分配 msg_seq（文本分段与媒体消息共用）。

    官方约束（docs/qq-bot-proactive-analysis.md §7.2/§7.5）：
      - 单个 msg_id 最多被动回复 4 次（60 分钟有效，错误码 40034028）；
      - 相同 msg_id + msg_seq 重复发送会被拒绝，多次回复必须递增 msg_seq。

    仅适用于 v2 接口场景（c2c/group）；频道系不使用本跟踪器。
    访问线程：仅 bot 线程事件循环（_do_send_response / _do_send_file），无需加锁。
    """

    MAX_REPLIES = 4
    WINDOW_SECONDS = 60 * 60  # 官方被动消息有效窗口 60 分钟

    def __init__(self) -> None:
        # msg_id -> [已用次数, 首次使用时间戳(monotonic)]
        self._entries: dict[str, list] = {}

    def _purge(self, now: float) -> None:
        """惰性清理超出 60 分钟窗口的条目。"""
        expired = [k for k, v in self._entries.items() if now - v[1] >= self.WINDOW_SECONDS]
        for k in expired:
            del self._entries[k]

    def remaining(self, msg_id: str) -> int:
        """该 msg_id 剩余被动回复配额（供分段段数预算）。"""
        if not msg_id:
            return 0
        self._purge(time.monotonic())
        entry = self._entries.get(msg_id)
        used = entry[0] if entry else 0
        return max(0, self.MAX_REPLIES - used)

    def next_seq(self, msg_id: str) -> int | None:
        """预留一次回复并返回 msg_seq；无 msg_id 或配额耗尽返回 None。"""
        if not msg_id:
            return None
        now = time.monotonic()
        self._purge(now)
        entry = self._entries.get(msg_id)
        if entry is None:
            entry = [0, now]
            self._entries[msg_id] = entry
        if entry[0] >= self.MAX_REPLIES:
            return None
        entry[0] += 1
        return entry[0]


class QQChannelListener(ChannelListener):
    """QQ 渠道监听器。

    通过 qq-botpy SDK 的 WebSocket Gateway 接收 QQ 消息，并通过 API 发送回复。

    架构:
        QQChannelListener (本类) — 运行在主事件循环
        ├── QQConfig — 配置模型
        └── CrescentQQClient (botpy.Client 子类) — 运行在独立线程的独立事件循环中
            ├── on_at_message_create      → 频道 @消息
            ├── on_direct_message_create   → 频道私信
            ├── on_group_at_message_create → 群聊 @消息
            └── on_c2c_message_create      → C2C 好友消息

    生命周期:
        __init__() → 保存配置
        start()    → 启动独立线程 → 线程内创建 Client 并运行 WebSocket
        stop()     → 通过 run_coroutine_threadsafe 关闭 Client → 等待线程退出
    """

    name: str = "qq"
    channel_type: str = "qq"
    description: str = "QQ 渠道 — 通过 QQ 官方 botpy SDK 接入，支持频道、群聊、好友消息收发"

    def __init__(self, config: dict[str, Any] | None = None, **kwargs: Any) -> None:
        super().__init__(config, **kwargs)
        self._qq_config: QQConfig | None = None
        self._client: Any | None = None  # CrescentQQClient (在 bot 线程中创建)
        self._bot_thread: threading.Thread | None = None
        self._bot_loop: asyncio.AbstractEventLoop | None = None  # bot 线程的事件循环
        self._main_loop: asyncio.AbstractEventLoop | None = None  # 主事件循环（用于跨线程回调）
        self._stop_event: threading.Event = threading.Event()
        self._data_dir: str = ""
        # 被动回复配额/序号跟踪（文本分段与媒体消息共用，仅 bot 线程访问）
        self._reply_budget = _ReplyBudgetTracker()

    # -----------------------------------------------------------------------
    # 生命周期
    # -----------------------------------------------------------------------

    async def start(self) -> None:
        """启动 QQ 渠道监听。"""
        cfg = self._config or {}
        inner_cfg = cfg.get("config", {})
        logger.debug(
            "QQ channel start: outer_cfg keys=%s, inner_cfg keys=%s, app_id=%r",
            list(cfg.keys()),
            list(inner_cfg.keys()),
            inner_cfg.get("app_id", "<missing>"),
        )

        # 启停开关统一读取外层 listeners.qq.enabled（插件内层 config.enabled 已废弃）
        if not cfg.get("enabled", False):
            logger.info("QQ channel: disabled in config, not started")
            self._running = False
            return

        self._qq_config = QQConfig(**inner_cfg)
        qc = self._qq_config

        # 检查必要参数
        if not qc.app_id or not qc.app_secret:
            logger.warning(
                "QQ channel: app_id or app_secret not configured, channel not started. "
                "Please set listeners.qq.config.app_id and app_secret in global_config.json. "
                "(app_id=%r, app_secret_len=%d)",
                qc.app_id,
                len(qc.app_secret) if qc.app_secret else 0,
            )
            self._running = False
            return

        # 解析 data_dir（绝对路径原样；data/ 前缀挂到数据根目录，跟随 CRESCENT_DATA_DIR）
        data_path = resolve_path(qc.data_dir)
        self._data_dir = str(data_path)
        data_path.mkdir(parents=True, exist_ok=True)

        # 延迟导入 botpy（仅在 start 时，避免未安装时影响其他模块）
        try:
            import botpy  # noqa: F401
        except ImportError:
            logger.error(
                "QQ channel: qq-botpy not installed. "
                "Run: pip install qq-botpy  or  pip install crescent-grimoire[qq]"
            )
            self._running = False
            return

        # 记录主事件循环（用于 bot 线程跨线程调度回调）
        self._main_loop = asyncio.get_running_loop()
        self._stop_event.clear()

        # 在独立线程中运行 botpy 的事件循环
        # 注意：Client 必须在线程内部创建，确保绑定到线程自己的事件循环
        self._bot_thread = threading.Thread(
            target=self._run_bot_thread,
            name="QQBotThread",
            daemon=True,
        )
        self._bot_thread.start()
        self._running = True
        logger.info("QQ channel started: app_id=%s", qc.app_id)

    def _run_bot_thread(self) -> None:
        """在独立线程中创建并运行 botpy Client（含断线重连）。

        关键：Client 必须在此线程内创建，使其内部 event loop 绑定到本线程，
        避免与主事件循环冲突。
        """
        # 为当前线程创建独立的事件循环
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._bot_loop = loop

        attempt = 0
        while not self._stop_event.is_set():
            try:
                # 每次（重）连接都创建新的 Client 实例
                client = self._create_client()
                self._client = client
                logger.info("QQ bot thread: starting client (attempt=%d)...", attempt + 1)
                # client.run() 是阻塞调用，内部使用当前线程的事件循环
                client.run(
                    appid=self._qq_config.app_id,
                    secret=self._qq_config.app_secret,
                )
                # run() 正常返回（通常不会，除非被 close）
                if self._stop_event.is_set():
                    break
                logger.warning("QQ bot client.run() returned unexpectedly")
            except Exception as e:
                logger.error("QQ bot thread error (attempt=%d): %s", attempt + 1, e)

            if self._stop_event.is_set():
                break

            # 指数退避重连
            attempt += 1
            if attempt >= _MAX_RECONNECT_ATTEMPTS:
                logger.error(
                    "QQ bot: max reconnect attempts (%d) reached, giving up.",
                    _MAX_RECONNECT_ATTEMPTS,
                )
                break
            delay = min(_RECONNECT_BASE_DELAY * (2 ** (attempt - 1)), _RECONNECT_MAX_DELAY)
            logger.info(
                "QQ bot: reconnecting in %.1fs (attempt %d/%d)...",
                delay,
                attempt,
                _MAX_RECONNECT_ATTEMPTS,
            )
            # 等待时检查 stop 信号
            if self._stop_event.wait(timeout=delay):
                break

        self._running = False
        self._client = None
        # 关闭线程事件循环
        try:
            loop.close()
        except Exception:
            pass
        logger.info("QQ bot thread exited.")

    def _create_client(self) -> Any:
        """创建 CrescentQQClient 实例（在 bot 线程中调用）。"""
        import botpy

        qc = self._qq_config
        intents = botpy.Intents(
            public_guild_messages=qc.listen_guild,
            direct_message=qc.listen_dm,
            public_messages=(qc.listen_group or qc.listen_c2c),
        )
        return CrescentQQClient(
            intents=intents,
            listener=self,
            is_sandbox=qc.sandbox,
        )

    async def stop(self) -> None:
        """停止 QQ 渠道监听。"""
        # 通知线程退出重连循环
        self._stop_event.set()

        # 通过 bot 线程的事件循环安全关闭 Client
        if self._client and self._bot_loop and not self._bot_loop.is_closed():
            try:
                future = asyncio.run_coroutine_threadsafe(self._close_client(), self._bot_loop)
                future.result(timeout=5)  # 同步等待（stop 本身是 async 但需等线程响应）
            except Exception as e:
                logger.warning("Error closing QQ bot client: %s", e)

        if self._bot_thread and self._bot_thread.is_alive():
            self._bot_thread.join(timeout=10)
            if self._bot_thread.is_alive():
                logger.warning("QQ bot thread did not exit within timeout")

        self._running = False
        self._client = None
        self._bot_loop = None
        logger.info("QQ channel stopped")

    async def _close_client(self) -> None:
        """在 bot 线程事件循环中关闭 Client 连接。"""
        if self._client and hasattr(self._client, "close"):
            await self._client.close()

    # -----------------------------------------------------------------------
    # 消息标准化
    # -----------------------------------------------------------------------

    def normalize_message(self, raw: Any) -> ChannelMessage | None:
        """将 botpy 消息对象转换为 ChannelMessage。

        支持 Message / DirectMessage / GroupMessage / C2CMessage 四种类型。
        注意：isinstance 检查顺序有要求，GroupMessage/C2CMessage 是 Message 的子类。
        """
        try:
            import botpy.message as botpy_msg
        except ImportError:
            return None

        # 先检查子类，再检查父类（GroupMessage/C2CMessage 可能继承自 Message）
        if hasattr(botpy_msg, "GroupMessage") and isinstance(raw, botpy_msg.GroupMessage):
            return self._normalize_group_message(raw)
        elif hasattr(botpy_msg, "C2CMessage") and isinstance(raw, botpy_msg.C2CMessage):
            return self._normalize_c2c_message(raw)
        elif hasattr(botpy_msg, "DirectMessage") and isinstance(raw, botpy_msg.DirectMessage):
            return self._normalize_dm_message(raw)
        elif isinstance(raw, botpy_msg.Message):
            return self._normalize_guild_message(raw)
        return None

    def _normalize_guild_message(self, msg: Any) -> ChannelMessage:
        """频道 @消息。"""
        user_id = msg.author.id if msg.author else "unknown"
        content = (msg.content or "").strip()
        content, message_type, metadata = self._build_inbound(
            msg,
            content,
            {
                "platform_sender_id": user_id,
                "qq_msg_type": "guild",
                "qq_msg_id": msg.id,
                "qq_channel_id": msg.channel_id,
                "qq_guild_id": msg.guild_id,
            },
        )
        return ChannelMessage(
            channel_type="qq",
            # 单人助手：user_id 统一为全局唯一用户，平台发送者 ID 存于 metadata
            user_id=OWNER_USER_ID,
            # 不预置 session_id：交给 SessionManager 按渠道路由规则解析
            session_id="",
            content=content,
            message_type=message_type,
            workspace_id=inbound_workspace_id(self.channel_type, self._config),
            metadata=metadata,
        )

    def _normalize_dm_message(self, msg: Any) -> ChannelMessage:
        """频道私信。"""
        user_id = msg.author.id if msg.author else "unknown"
        content = (msg.content or "").strip()
        content, message_type, metadata = self._build_inbound(
            msg,
            content,
            {
                "platform_sender_id": user_id,
                "qq_msg_type": "dm",
                "qq_msg_id": msg.id,
                "qq_channel_id": msg.channel_id,
                "qq_guild_id": msg.guild_id,
            },
        )
        return ChannelMessage(
            channel_type="qq",
            user_id=OWNER_USER_ID,
            session_id="",
            content=content,
            message_type=message_type,
            workspace_id=inbound_workspace_id(self.channel_type, self._config),
            metadata=metadata,
        )

    def _normalize_group_message(self, msg: Any) -> ChannelMessage:
        """群聊 @消息。"""
        member_openid = msg.author.member_openid if msg.author else "unknown"
        content = (msg.content or "").strip()
        content, message_type, metadata = self._build_inbound(
            msg,
            content,
            {
                "platform_sender_id": member_openid,
                "qq_msg_type": "group",
                "qq_msg_id": msg.id,
                "qq_group_openid": msg.group_openid,
            },
        )
        return ChannelMessage(
            channel_type="qq",
            user_id=OWNER_USER_ID,
            session_id="",
            content=content,
            message_type=message_type,
            workspace_id=inbound_workspace_id(self.channel_type, self._config),
            metadata=metadata,
        )

    def _normalize_c2c_message(self, msg: Any) -> ChannelMessage:
        """C2C 好友消息。"""
        user_openid = msg.author.user_openid if msg.author else "unknown"
        content = (msg.content or "").strip()
        content, message_type, metadata = self._build_inbound(
            msg,
            content,
            {
                "platform_sender_id": user_openid,
                "qq_msg_type": "c2c",
                "qq_msg_id": msg.id,
            },
        )
        return ChannelMessage(
            channel_type="qq",
            user_id=OWNER_USER_ID,
            session_id="",
            content=content,
            message_type=message_type,
            workspace_id=inbound_workspace_id(self.channel_type, self._config),
            metadata=metadata,
        )

    @staticmethod
    def _attachment_meta(msg: Any) -> tuple[list[dict], list[dict]]:
        """从 botpy 消息 attachments 提取 (图片, 文件) 两类附件引用。

        图片判定（官方文档）: content_type 为 image/jpeg|image/png|image/gif，
        或 content_type 缺失但带 width（非图片无此字段，作为兜底判定）；
        其余带 URL 的附件（如 content_type='file'）归为文件。
        """
        images: list[dict] = []
        files: list[dict] = []
        for att in getattr(msg, "attachments", None) or []:
            url = getattr(att, "url", None) or ""
            if not url:
                continue
            meta = {
                "url": url,
                "content_type": (getattr(att, "content_type", None) or "").lower(),
                "filename": getattr(att, "filename", None) or "",
            }
            if meta["content_type"].startswith("image/") or (
                not meta["content_type"] and getattr(att, "width", None)
            ):
                images.append(meta)
            else:
                files.append(meta)
        return images, files

    def _build_inbound(
        self, msg: Any, content: str, metadata: dict
    ) -> tuple[str, str, dict]:
        """提取图片/文件附件引用，返回 (content, message_type, metadata) 终值。

        纯图片消息以 "[图片]"、纯文件消息以 "[文件]" 占位，避免下游按空 content 丢弃；
        附件 URL 存 metadata，由 _resolve_inbound_attachments 在主事件循环中异步下载
        （normalize 为同步方法，不能执行 IO）。
        """
        image_atts, file_atts = self._attachment_meta(msg)
        if image_atts:
            metadata["qq_image_attachments"] = image_atts
        if file_atts:
            metadata["qq_file_attachments"] = file_atts
        message_type = "user_image" if image_atts else "user_text"
        if not content:
            if file_atts:
                content = _FILE_PLACEHOLDER
            elif image_atts:
                content = "[图片]"
        return content, message_type, metadata

    async def _resolve_inbound_attachments(self, message: ChannelMessage) -> None:
        """下载 metadata 中的图片/文件附件并落盘。

        图片 → ImageStorage → message.images（走既有多模态管线）；
        文件 → ImageStorage.save_file 保留原文件名，小文本文件内联正文，
        大文件/二进制正文写入绝对路径供 LLM 用 file_read 读取。
        单个失败仅降级为提示，不阻断其余附件。
        """
        metadata = message.metadata or {}
        image_atts = metadata.get("qq_image_attachments")
        file_atts = metadata.get("qq_file_attachments")
        if not image_atts and not file_atts:
            return
        storage = self.context.image_storage if self.context else None
        if storage is None:
            logger.warning("QQ: image_storage 不可用，跳过入站附件下载")
            return
        session_id = inbound_session_id(self.channel_type, self._config)
        workspace_id = inbound_workspace_id(self.channel_type, self._config)

        # 图片：既有逻辑不变
        if image_atts:
            failed = 0
            for att in image_atts:
                try:
                    data = await download_bytes(normalize_url(att["url"]))
                    mime = att.get("content_type") or sniff_mime(data)
                    ref = await storage.save(
                        data, session_id, att.get("filename", ""), mime, workspace_id
                    )
                    message.images.append(ref)
                except Exception as e:
                    failed += 1
                    logger.warning(
                        "QQ: 入站图片下载失败 url=%s: %s", (att.get("url") or "")[:80], e
                    )
            if failed and not message.images:
                message.content = (message.content or "[图片]") + "（图片接收失败）"
            elif message.images:
                logger.info(
                    "QQ: 入站图片已保存 %d/%d: session=%s",
                    len(message.images),
                    len(image_atts),
                    session_id,
                )

        # 文件：下载落盘 + 内联/路径混合策略
        if file_atts:
            parts = [
                await self._resolve_one_file(att, storage, session_id, workspace_id)
                for att in file_atts
            ]
            merged = "\n".join(parts)
            if message.content == _FILE_PLACEHOLDER:
                message.content = merged
            else:
                message.content = f"{message.content}\n{merged}".strip()

    async def _resolve_one_file(
        self, att: dict, storage: Any, session_id: str, workspace_id: str
    ) -> str:
        """下载单个文件附件并生成正文片段。

        小文本文件直接内联内容（LLM 零工具轮次可见）；大文件/二进制给出落盘路径，
        由 LLM 自行调用 file_read 读取（存储目录在 data/ 沙箱内）。
        """
        filename = att.get("filename") or "未命名文件"
        try:
            data = await download_bytes(
                normalize_url(att["url"]), max_bytes=MAX_INBOUND_FILE_BYTES
            )
            saved_path = await storage.save_file(data, session_id, filename, workspace_id)
        except Exception as e:
            logger.warning("QQ: 入站文件下载失败 filename=%s: %s", filename, e)
            return f"[文件 {filename} 接收失败]"
        text = decode_text_if_small(data)
        if text is not None:
            return f"[用户发送文件 {filename}，内容如下]\n{text}\n[文件 {filename} 结束]"
        return (
            f"[用户发送文件 {filename}（{len(data)} 字节），已保存至 {saved_path}，"
            f"需要时可用 file_read 工具读取]"
        )

    # -----------------------------------------------------------------------
    # 消息发送
    # -----------------------------------------------------------------------

    async def send_message(self, response: ChannelResponse) -> None:
        """向 QQ 发送回复消息。

        由于 botpy Client 的 aiohttp Session 绑定在 bot 线程的事件循环上，
        必须通过 run_coroutine_threadsafe 将 API 调用调度到 bot 线程执行。
        分段循环（含段间停顿）整体调度到 bot 线程，配额跟踪保持单线程访问。
        """
        if not self._client or not self._bot_loop or self._bot_loop.is_closed():
            logger.error("Cannot send: QQ bot client not initialized or bot loop closed")
            return

        try:
            # 将实际的 API 调用调度到 bot 线程的事件循环中执行
            future = asyncio.run_coroutine_threadsafe(
                self._do_send_response(response), self._bot_loop
            )
            # 在主事件循环中异步等待结果（不阻塞主循环）
            await asyncio.wrap_future(future)
        except Exception as e:
            logger.error("Failed to send QQ message: %s", e)

    def _reply_split_config(self) -> ReplySplitConfig:
        """读取分段投递配置（三级合并：渠道覆盖 > 全局段 > 内置默认）。"""
        cm = self.context.config_manager if self.context else None
        raw = cm.get_reply_splitting_config(self.channel_type) if cm else None
        return ReplySplitConfig.from_dict(raw)

    @staticmethod
    def _resolve_scene(metadata: dict) -> str:
        """解析发送场景；主动/定时消息仅携带 platform_sender_id 时回退 c2c。"""
        qq_msg_type = metadata.get("qq_msg_type", "")
        if not qq_msg_type and metadata.get("platform_sender_id"):
            qq_msg_type = "c2c"
        return qq_msg_type

    async def _do_send_response(self, response: ChannelResponse) -> None:
        """分段投递入口（在 bot 线程事件循环中执行）。

        预算感知：v2 场景（c2c/group）的文本分段与媒体消息共享同一
        msg_id 被动配额（4 次/60 分钟），段数受剩余配额约束；配额不足只合并、
        不降级为主动（主动频控链路尚未落地）。
        """
        md = response.metadata or {}
        msg_id = md.get("qq_msg_id", "")
        qq_msg_type = self._resolve_scene(md)

        cfg = self._reply_split_config()
        uses_v2_quota = qq_msg_type in ("c2c", "group") and bool(msg_id)
        # 主动/定时推送（无 msg_id）：默认不分段，避免成倍消耗主动消息配额
        split_allowed = bool(msg_id) or cfg.split_active_messages
        budget = self._reply_budget.remaining(msg_id) if uses_v2_quota else None

        async def _send_one(segment: str) -> None:
            seq = self._reply_budget.next_seq(msg_id) if uses_v2_quota else None
            await self._do_send_one_text(response, segment, msg_id or None, seq)

        await send_reply_segmented(
            content=response.content,
            response_type=response.response_type,
            cfg=cfg,
            send_one=_send_one,
            budget=budget,
            split_allowed=split_allowed,
        )

    async def _do_send_one_text(
        self,
        response: ChannelResponse,
        content: str,
        msg_id: str | None,
        msg_seq: int | None,
    ) -> None:
        """在 bot 线程事件循环中执行单条文本发送。

        被动回复携带 msg_id（v2 场景另带递增 msg_seq）；主动推送 msg_id=None
        （官方以 msg_id 有无区分被动/主动，空串行为不确定）。
        异常向上抛出，由 send_reply_segmented 统一做合并补发兜底。
        """
        qq_msg_type = self._resolve_scene(response.metadata or {})

        # msg_seq 仅 v2 接口（c2c/group）有意义；频道系 API 无此参数
        seq_kwargs: dict = {}
        if msg_seq is not None and qq_msg_type in ("c2c", "group"):
            seq_kwargs["msg_seq"] = msg_seq

        if qq_msg_type == "guild":
            channel_id = response.metadata.get("qq_channel_id", "")
            await self._client.api.post_message(
                channel_id=channel_id,
                content=content,
                msg_id=msg_id,
            )
        elif qq_msg_type == "dm":
            guild_id = response.metadata.get("qq_guild_id", "")
            await self._client.api.post_dms(
                guild_id=guild_id,
                content=content,
                msg_id=msg_id,
            )
        elif qq_msg_type == "group":
            group_openid = response.metadata.get("qq_group_openid", "")
            await self._client.api.post_group_message(
                group_openid=group_openid,
                msg_type=0,
                msg_id=msg_id,
                content=content,
                **seq_kwargs,
            )
        elif qq_msg_type == "c2c":
            # 单人助手统一 user_id 后，从 metadata 取平台发送者 openid
            openid = response.metadata.get("platform_sender_id") or response.user_id
            await self._client.api.post_c2c_message(
                openid=openid,
                msg_type=0,
                msg_id=msg_id,
                content=content,
                **seq_kwargs,
            )
        else:
            logger.warning("Unknown qq_msg_type: %s, cannot route reply", qq_msg_type)
            return

        logger.debug(
            "Sent QQ reply: type=%s user=%s seq=%s", qq_msg_type, response.user_id, msg_seq
        )

    # -----------------------------------------------------------------------
    # 文件发送（send_file 工具路由目标；P2：频道系图片直传，C2C/群 P3 未启用）
    # -----------------------------------------------------------------------

    def file_capabilities(self) -> FileCapabilities:
        """QQ 经官方 v2 分片上传支持图片/视频/语音/文件（对齐微信任意文件能力）。

        频道/频道私信走 file_image 直传（仅 png/jpg）；C2C/群走分片上传（4 类型）。
        """
        return FileCapabilities(
            supported_media_types={
                OutboundMediaType.IMAGE,
                OutboundMediaType.VIDEO,
                OutboundMediaType.AUDIO,
                OutboundMediaType.FILE,
            },
            max_bytes=_QQ_FILE_MAX_BYTES,
            note=(
                "C2C/群经官方分片上传支持图片(png/jpg)/视频(mp4)/语音(silk)/任意文件；"
                "频道系仅 png/jpg"
            ),
        )

    async def send_file(self, spec: FileSpec, target: FileTarget) -> SendFileResult:
        """类型/格式/大小预检后，调度到 bot 线程执行（同 send_message）。

        频道/频道私信仅支持 png/jpg 图片（file_image 直传）；
        C2C/群支持图片/视频/语音/文件（官方 v2 分片上传）。
        不改动上层抽象签名，仅增强内部预检与路由。
        """
        md = target.metadata or {}
        scene = md.get("qq_msg_type", "")
        # 主动/定时消息只携带 platform_sender_id：回退 c2c（同 _do_send_message）
        if not scene and md.get("platform_sender_id"):
            scene = "c2c"

        if not scene:
            return SendFileResult(
                success=False,
                error="无法确定 QQ 发送场景（缺少 qq_msg_type）",
                error_code=SendFileErrorCode.VALIDATION_FAILED,
                fallback_hint="确认消息来源场景后再发送",
            )

        # 频道系：仅 png/jpg 图片
        if scene in ("guild", "dm"):
            if spec.media_type != OutboundMediaType.IMAGE:
                return SendFileResult(
                    success=False,
                    error="QQ 频道/频道私信仅支持 png/jpg 图片",
                    error_code=SendFileErrorCode.UNSUPPORTED_TYPE,
                    fallback_hint="转换为 png/jpg 后重试",
                )
            if spec.mime not in _QQ_DIRECT_IMAGE_MIMES:
                return SendFileResult(
                    success=False,
                    error=f"QQ 仅支持 png/jpg 图片，当前为 {spec.mime}",
                    error_code=SendFileErrorCode.UNSUPPORTED_TYPE,
                    fallback_hint="转换为 png/jpg 后重试",
                )
        else:
            # C2C/群：4 类型 + 格式约束
            if spec.media_type not in _QQ_FILE_TYPE_MAP:
                return SendFileResult(
                    success=False,
                    error=f"QQ 暂不支持 {spec.media_type.value} 类型",
                    error_code=SendFileErrorCode.UNSUPPORTED_TYPE,
                    fallback_hint="QQ 支持 image/video/audio/file",
                )
            ok, why = _qq_format_ok(spec.media_type, spec.mime, spec.filename)
            if not ok:
                return SendFileResult(
                    success=False,
                    error=why,
                    error_code=SendFileErrorCode.UNSUPPORTED_TYPE,
                    fallback_hint=(
                        "转换为 QQ 支持的格式（图片 png/jpg、视频 mp4、语音 silk），"
                        "或改发 file 类型"
                    ),
                )

        # 大小预检
        if spec.size > _QQ_FILE_MAX_BYTES:
            return SendFileResult(
                success=False,
                error=f"文件大小 {spec.size} 超过 QQ 上限 {_QQ_FILE_MAX_BYTES} 字节",
                error_code=SendFileErrorCode.VALIDATION_FAILED,
                fallback_hint="请压缩或分卷后重试",
            )

        if not self._client or not self._bot_loop or self._bot_loop.is_closed():
            return SendFileResult(
                success=False,
                error="QQ bot 客户端未初始化或事件循环已关闭",
                error_code=SendFileErrorCode.UNSUPPORTED_CHANNEL,
                fallback_hint="QQ 渠道未就绪，可告知用户稍后再试",
            )
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._do_send_file(spec, target), self._bot_loop
            )
            return await asyncio.wrap_future(future)
        except Exception as e:
            logger.error("QQ 文件发送调度失败: %s", e)
            return SendFileResult(
                success=False,
                error=str(e),
                error_code=SendFileErrorCode.SEND_FAILED,
                fallback_hint="发送调度异常，可稍后再试",
            )

    async def _do_send_file(self, spec: FileSpec, target: FileTarget) -> SendFileResult:
        """在 bot 线程事件循环中执行场景路由与 API 调用（与 _do_send_message 同构）。

        guild/DM 继续走 botpy 的 file_image 本地直传（仅 png/jpg）；
        C2C/群走官方 v2 分片上传（_upload_qq_media）+ msg_type=7 引用发送，
        以支持任意文件（图片/视频/语音/文件）。
        """
        md = target.metadata or {}
        qq_msg_type = md.get("qq_msg_type", "")
        msg_id = md.get("qq_msg_id", "")
        # 主动/定时消息只携带 platform_sender_id：回退 c2c（同 _do_send_message）
        if not qq_msg_type and md.get("platform_sender_id"):
            qq_msg_type = "c2c"

        data = spec.path.read_bytes()
        content = spec.caption or None  # caption 经 content 顺带携带
        try:
            if qq_msg_type == "guild":
                channel_id = md.get("qq_channel_id", "")
                if not channel_id:
                    return SendFileResult(
                        success=False,
                        error="缺少 qq_channel_id（频道场景目标）",
                        error_code=SendFileErrorCode.VALIDATION_FAILED,
                    )
                await self._client.api.post_message(
                    channel_id=channel_id, content=content, file_image=data, msg_id=msg_id
                )
                sent_id = msg_id
            elif qq_msg_type == "dm":
                guild_id = md.get("qq_guild_id", "")
                if not guild_id:
                    return SendFileResult(
                        success=False,
                        error="缺少 qq_guild_id（频道私信场景目标）",
                        error_code=SendFileErrorCode.VALIDATION_FAILED,
                    )
                await self._client.api.post_dms(
                    guild_id=guild_id, content=content, file_image=data, msg_id=msg_id
                )
                sent_id = msg_id
            elif qq_msg_type == "c2c":
                openid = md.get("platform_sender_id") or target.user_id
                file_type = _QQ_FILE_TYPE_MAP.get(spec.media_type, 4)
                try:
                    file_info = await self._upload_qq_media(
                        "c2c", openid, file_type, data, spec.filename
                    )
                except Exception as e:
                    logger.error("QQ C2C 媒体上传失败: err=%s", e)
                    return SendFileResult(
                        success=False, error=str(e),
                        error_code=SendFileErrorCode.UPLOAD_FAILED,
                        fallback_hint="文件上传失败，可稍后再试或改用文字描述",
                    )
                sent_id = await self._send_qq_media_message(
                    "c2c", openid, file_info, msg_id or None,
                    msg_seq=self._next_media_seq(msg_id),
                )
            elif qq_msg_type == "group":
                group_openid = md.get("qq_group_openid", "")
                if not group_openid:
                    return SendFileResult(
                        success=False,
                        error="缺少 qq_group_openid（群场景目标）",
                        error_code=SendFileErrorCode.VALIDATION_FAILED,
                    )
                file_type = _QQ_FILE_TYPE_MAP.get(spec.media_type, 4)
                try:
                    file_info = await self._upload_qq_media(
                        "group", group_openid, file_type, data, spec.filename
                    )
                except Exception as e:
                    logger.error("QQ 群媒体上传失败: err=%s", e)
                    return SendFileResult(
                        success=False, error=str(e),
                        error_code=SendFileErrorCode.UPLOAD_FAILED,
                        fallback_hint="文件上传失败，可稍后再试或改用文字描述",
                    )
                sent_id = await self._send_qq_media_message(
                    "group", group_openid, file_info, msg_id or None,
                    msg_seq=self._next_media_seq(msg_id),
                )
            else:
                return SendFileResult(
                    success=False,
                    error=f"无法识别 QQ 发送场景（qq_msg_type={qq_msg_type!r}）",
                    error_code=SendFileErrorCode.VALIDATION_FAILED,
                )
        except Exception as e:
            logger.error("QQ 文件发送失败: type=%s err=%s", qq_msg_type, e)
            return SendFileResult(
                success=False,
                error=str(e),
                error_code=SendFileErrorCode.SEND_FAILED,
                fallback_hint="被动消息可能已超 60 分钟有效期，可让用户重新发起后再试",
            )
        logger.info("QQ 文件已发送: type=%s file=%s", qq_msg_type, spec.filename)
        return SendFileResult(success=True, message_id=sent_id or msg_id)

    def _next_media_seq(self, msg_id: str) -> int:
        """为媒体消息分配 msg_seq（与文本分段共用同一 msg_id 配额）。

        修复存量问题：此前硬编码 msg_seq=1，同一用户消息回复第二次时
        会因 msg_id+msg_seq 重复被平台拒绝。配额耗尽/主动消息时回退 1。
        """
        return self._reply_budget.next_seq(msg_id) or 1

    # -----------------------------------------------------------------------
    # 富媒体分片上传（C2C/群）— 对标微信 CDN 上传，不依赖 botpy 的 URL 封装
    # -----------------------------------------------------------------------

    async def _upload_qq_media(
        self, scene: str, target_id: str, file_type: int, data: bytes, filename: str
    ) -> str:
        """分片上传本地字节到 QQ 平台，返回 file_info。

        流程（官方 v2 富媒体分片上传）：
          upload_prepare → 各分片 PUT 到预签名 URL → upload_part_finish → files 合并。
        复用 botpy 的 HTTP 会话（含鉴权头）走 QQ API；分片 PUT 直连 COS 预签名 URL。
        """
        from botpy.http import Route  # 延迟导入，避免未装 botpy 时影响模块加载

        http = self._client.api._http
        if scene == "c2c":
            prepare_route = Route("POST", "/v2/users/{openid}/upload_prepare", openid=target_id)
            finish_route = Route("POST", "/v2/users/{openid}/upload_part_finish", openid=target_id)
            finalize_route = Route("POST", "/v2/users/{openid}/files", openid=target_id)
        else:
            prepare_route = Route(
                "POST", "/v2/groups/{group_openid}/upload_prepare", group_openid=target_id
            )
            finish_route = Route(
                "POST", "/v2/groups/{group_openid}/upload_part_finish", group_openid=target_id
            )
            finalize_route = Route(
                "POST", "/v2/groups/{group_openid}/files", group_openid=target_id
            )

        # ① 预上传：获取 upload_id / block_size / 各分片预签名 URL
        # 官方该接口 6 个字段全部必填，缺 md5/sha1/md5_10m 任一即返回 40093006 请求参数错误。
        prepare = await http.request(
            prepare_route,
            json={
                "file_type": file_type,
                "file_size": str(len(data)),
                "file_name": filename,
                "md5": hashlib.md5(data).hexdigest(),
                "sha1": hashlib.sha1(data).hexdigest(),
                "md5_10m": hashlib.md5(data[:_QQ_MD5_10M_BYTES]).hexdigest(),
            },
        )
        upload_id = prepare["upload_id"]
        default_block = int(prepare.get("block_size") or 0) or len(data)
        parts = prepare.get("parts") or []
        if not parts:
            raise RuntimeError("upload_prepare 未返回分片列表 parts，请核对接口响应结构")

        # ② + ③ 逐片 PUT 到 COS 预签名 URL，并通知分片完成
        # parts[].index 实测从 1 开始（官方文档写 0 开始，与线上实现不符），
        # 且每片自带实际 block_size，故按 index 排序后逐个累计偏移取片；
        # 若按 index * block_size 计算起点，首片会被切成空数据。
        offset = 0
        for part in sorted(parts, key=lambda p: p.get("index", 0)):
            index = part.get("index", 0)
            size = int(part.get("block_size") or default_block)
            chunk = data[offset : offset + size]
            offset += len(chunk)
            presigned_url = part["presigned_url"]
            async with http._session.put(
                presigned_url, data=chunk, headers={"Content-Type": "application/octet-stream"}
            ) as resp:
                if resp.status not in (200, 201, 204):
                    raise RuntimeError(f"QQ 分片上传失败: part={index} status={resp.status}")
            # 上报分片：字段为 part_index/block_size/md5，且校验值是分片 MD5
            # （非 COS 响应头的 crc64；用 part_number/crc64 会被平台判为 850012 内部错误）
            await http.request(
                finish_route,
                json={
                    "upload_id": upload_id,
                    "part_index": index,
                    "block_size": str(len(chunk)),
                    "md5": hashlib.md5(chunk).hexdigest(),
                },
            )

        # ④ 携带 upload_id 调 files 接口完成合并，返回 file_info
        finalize = await http.request(
            finalize_route,
            json={
                "file_type": file_type,
                "upload_id": upload_id,
                "file_name": filename,
                "srv_send_msg": False,  # 不直接发送，走消息接口以携带 msg_id（被动回复）
            },
        )
        return finalize["file_info"]

    async def _send_qq_media_message(
        self, scene: str, target_id: str, file_info: str, msg_id: str | None, msg_seq: int = 1
    ) -> str | None:
        """以 msg_type=7 引用 file_info 发送富媒体消息（被动回复可带 msg_id）。"""
        media = {"file_info": file_info}
        if scene == "c2c":
            resp = await self._client.api.post_c2c_message(
                openid=target_id, msg_type=7, media=media,
                msg_id=msg_id or None, msg_seq=msg_seq,
            )
        else:
            resp = await self._client.api.post_group_message(
                group_openid=target_id, msg_type=7, media=media,
                msg_id=msg_id or None, msg_seq=msg_seq,
            )
        if isinstance(resp, dict):
            return resp.get("id")
        return getattr(resp, "id", None)

    # -----------------------------------------------------------------------
    # 内部消息处理（由 CrescentQQClient 回调，运行在 bot 线程事件循环中）
    # -----------------------------------------------------------------------

    async def _dispatch(self, channel_msg: ChannelMessage) -> None:
        """主事件循环上的分发入口：先解析入站附件，再触发事件回调。"""
        await self._resolve_inbound_attachments(channel_msg)
        await self._fire_event(channel_msg)

    async def _handle_message(self, raw_msg: Any) -> None:
        """botpy Client 回调入口：标准化消息并触发事件。

        注意：此方法在 bot 线程的事件循环中被调用，
        但 _fire_event 中的回调（SessionManager）运行在主事件循环，
        因此需要通过 run_coroutine_threadsafe 跨线程调度。
        """
        channel_msg = self.normalize_message(raw_msg)
        if channel_msg and channel_msg.content:
            logger.info(
                "QQ Inbound: type=%s user=%s content=%s...",
                channel_msg.metadata.get("qq_msg_type"),
                channel_msg.user_id,
                channel_msg.content[:50],
            )
            # 跨线程调度：将消息回调提交到主事件循环执行
            if self._main_loop and not self._main_loop.is_closed():
                asyncio.run_coroutine_threadsafe(self._dispatch(channel_msg), self._main_loop)
            else:
                logger.warning("QQ: main loop unavailable, cannot dispatch message")
        elif channel_msg:
            logger.debug("QQ: skipping empty message from user=%s", channel_msg.user_id)


# ---------------------------------------------------------------------------
# botpy.Client 子类（延迟导入 botpy，避免未安装时 import 报错）
# ---------------------------------------------------------------------------


def _make_qq_client_class():
    """延迟构建 CrescentQQClient 类，确保 botpy 仅在运行时导入。"""
    try:
        import botpy
    except ImportError:
        return None

    class CrescentQQClient(botpy.Client):
        """QQ 机器人 Client — 将 botpy 事件转发给 QQChannelListener。

        运行在独立线程的事件循环中，所有事件回调均在 bot 线程执行。
        """

        def __init__(self, intents, listener: QQChannelListener, is_sandbox: bool = False):
            # ext_handlers=False: 禁用 botpy 自带的 botpy.log 文件输出，
            # 日志统一由项目 root logger 管理（logs/crescent.log + 控制台）
            super().__init__(intents=intents, is_sandbox=is_sandbox, ext_handlers=False)
            self._listener = listener

        async def on_ready(self):
            bot_name = getattr(self, "robot", None)
            name = bot_name.name if bot_name else "Unknown"
            logger.info("QQ Bot 「%s」 connected and ready!", name)

        async def on_at_message_create(self, message):
            """频道 @机器人 消息。"""
            await self._listener._handle_message(message)

        async def on_direct_message_create(self, message):
            """频道私信。"""
            await self._listener._handle_message(message)

        async def on_group_at_message_create(self, message):
            """群聊 @机器人 消息。"""
            await self._listener._handle_message(message)

        async def on_c2c_message_create(self, message):
            """C2C 好友消息。"""
            await self._listener._handle_message(message)

        async def on_error(self, event_method: str, *args: Any, **kwargs: Any):
            """WebSocket / 事件处理错误。"""
            logger.warning("QQ Bot error in %s: args=%s", event_method, args)

    return CrescentQQClient


# 模块加载时尝试构建类（若 botpy 未安装则为 None）
CrescentQQClient = _make_qq_client_class()
