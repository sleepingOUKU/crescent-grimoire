"""ChannelService — 渠道统一编排层。

核心原则：屏蔽渠道间差异。main.py 仅调用 ChannelService.initialize()，
所有渠道发现、实例化、回调注册、消息路由、任务结果回投均在此完成。

职责:
    - initialize(): 发现插件 → 创建 ChannelContext → 实例化渠道 → 注册回调 → 订阅 task_completed
    - shutdown(): 停止所有渠道
    - _on_inbound(): 统一入站处理（发布 CHAT_MESSAGE 推送 Web + 条件回复）
    - _on_task_completed(): 任务结果路由到来源渠道
    - update_channel_config(): 配置热更新
    - restart_channel(): 重启渠道
    - get_channel_status(): 查询状态

设计文档: 渠道统一架构重构 §3
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from crescent.channels.context import ChannelContext
from crescent.channels.inbound_media import inbound_workspace_id
from crescent.core.event_bus import EventType
from crescent.core.paths import get_data_dir
from crescent.models.constants import OWNER_USER_ID, SESSION_TYPE_GENERAL
from crescent.models.media import (
    FileCapabilities,
    FileSpec,
    FileTarget,
    SendFileErrorCode,
    SendFileResult,
)
from crescent.models.message import ChannelMessage, ChannelResponse
from crescent.models.process import ProcessResult
from crescent.routing.push_resolver import resolve_push_target

if TYPE_CHECKING:
    from crescent.capability.extension.channel_listener import ChannelListener
    from crescent.capability.extension.listener_manager import ListenerManager
    from crescent.core.config_manager import ConfigManager
    from crescent.core.event_bus import EventBus
    from crescent.routing.session_manager import SessionManager
    from crescent.storage.image_storage import ImageStorage
    from crescent.storage.storage_manager import StorageManager

logger = logging.getLogger(__name__)


class ChannelService:
    """渠道统一编排层 — main.py 与渠道之间的唯一桥梁。

    调用链路:
        main.py → ChannelService.initialize()
            → ChannelLoader.discover_all()
            → 创建 ChannelContext（共享服务）
            → 为每个渠道: create_channel_instance(config, context)
            → listener_manager.register(instance)
            → instance.on_event(self._on_inbound)
            → event_bus.subscribe(TASK_COMPLETED, self._on_task_completed)

    消息流转:
        Inbound:  Channel → _fire_event → _on_inbound → SessionManager.process_input
                  → 非 task_submitted → _deliver → channel.send_message
        Outbound: TaskAgent → TASK_COMPLETED 事件 → _on_task_completed
                  → _deliver → channel.send_message
    """

    def __init__(
        self,
        session_manager: SessionManager,
        config_manager: ConfigManager,
        event_bus: EventBus,
        listener_manager: ListenerManager,
        storage_manager: StorageManager | None = None,
        image_storage: ImageStorage | None = None,
    ) -> None:
        self._session_manager = session_manager
        self._config_manager = config_manager
        self._event_bus = event_bus
        self._listener_manager = listener_manager
        self._storage_manager = storage_manager
        self._image_storage = image_storage
        self._context: ChannelContext | None = None
        self._channel_loader: Any = None

    # -----------------------------------------------------------------------
    # 生命周期
    # -----------------------------------------------------------------------

    async def initialize(self) -> None:
        """初始化所有渠道：发现 → 实例化 → 注册回调 → 订阅事件。"""
        from crescent.channels.loader import ChannelLoader

        # 创建共享服务上下文
        self._context = ChannelContext(
            config_manager=self._config_manager,
            event_bus=self._event_bus,
            data_dir=str(get_data_dir()),
            image_storage=self._image_storage,
        )

        # 发现渠道插件
        channels_dir = Path(__file__).parent
        self._channel_loader = ChannelLoader(channels_dir=channels_dir)
        plugins = self._channel_loader.discover_all()

        # 实例化并注册
        for plugin in plugins:
            channel_id = plugin.channel_id
            cfg = self._config_manager.get(f"listeners.{channel_id}", None)
            if cfg is None:
                cfg = {"enabled": False, "config": {}}

            instance = self._channel_loader.create_channel_instance(
                channel_id, config=cfg, context=self._context
            )
            if instance:
                self._listener_manager.register(instance)
                instance.on_event(self._on_inbound)
                logger.info("渠道 %s (%s) 已注册", channel_id, plugin.name)
            else:
                logger.warning("渠道 %s 加载失败，跳过", channel_id)

        # 订阅 task_completed 事件：将异步任务结果回投到来源 IM 渠道
        self._event_bus.subscribe(EventType.TASK_COMPLETED, self._on_task_completed)

        channel_count = len(self._listener_manager.get_channel_listeners())
        logger.info(
            "ChannelService 初始化完成: %d 个渠道已注册, task_completed 订阅已就绪",
            channel_count,
        )

    async def shutdown(self) -> None:
        """停止所有渠道。"""
        await self._listener_manager.stop_all()
        logger.info("ChannelService 已关闭所有渠道")

    # -----------------------------------------------------------------------
    # 入站消息处理
    # -----------------------------------------------------------------------

    async def _on_inbound(self, message: ChannelMessage) -> None:
        """统一入站回调：SessionManager 处理 + 条件回复。

        所有 IM 渠道行为一致：
        - task_submitted → 跳过（异步任务，等 task_completed 回投最终结果）
        - 其他结果（确认意图、干预应答等）→ 立即回复

        注入 is_general_assistant 配置（驱动 SessionManager 会话路由）：
        - true → 消息归入通用助手会话
        - false → 消息归入该渠道专属会话
        """
        try:
            # 读取渠道配置并注入 metadata（默认 true，即归入通用助手）
            cfg = self._config_manager.get(f"listeners.{message.channel_type}", None) or {}
            message.metadata["is_general_assistant"] = cfg.get("is_general_assistant", True)
            # 注入归属工作区（general/channel），与 SessionManager 会话路由规则一致
            message.workspace_id = inbound_workspace_id(message.channel_type, cfg)

            result = await self._session_manager.process_input(message)

            # 入站消息实时推送 Web：session_id 已由 SessionManager 解析并落盘，
            # 此时发布才能带上正确的会话归属（修复「IM 发消息后 Web 需刷新才可见」）
            await self._publish_inbound_chat_message(message)

            if result.type == "task_submitted":
                logger.debug(
                    "渠道消息已提交任务，跳过中间通知: channel=%s, task_id=%s",
                    message.channel_type,
                    result.task_id,
                )
                return

            # 非任务类结果直接回复
            await self._deliver(
                channel_type=message.channel_type,
                result=result,
                user_id=message.user_id,
                session_id=message.session_id,
                metadata=message.metadata,
            )
        except Exception as e:
            logger.error(
                "渠道消息处理失败: channel=%s, user=%s, error=%s",
                message.channel_type,
                message.user_id,
                e,
            )

    async def _publish_inbound_chat_message(self, message: ChannelMessage) -> None:
        """把 IM 入站消息广播给 Web 端（CHAT_MESSAGE → ws_event_bridge → system 频道）。

        字段与 Web 会话消息保持一致（session_id/role/content），前端据此判断
        该消息是否属于当前会话并即时刷新消息列表，无需用户手动刷新页面。
        """
        await self._event_bus.publish(
            EventType.CHAT_MESSAGE,
            {
                "session_id": message.session_id,
                "user_id": message.user_id,
                "workspace_id": message.workspace_id,
                "channel_type": message.channel_type,
                "role": "user",
                "content": message.content,
                "message_type": message.message_type,
                "timestamp": message.timestamp,
            },
        )

    # -----------------------------------------------------------------------
    # 出站结果投递
    # -----------------------------------------------------------------------

    async def _on_task_completed(self, data: dict | None) -> None:
        """任务完成后，将结果回投到目标 IM 渠道。

        投递目标按会话类型分流:
        - 渠道专属会话任务 → 固定回投来源渠道（metadata 已有路由信息）
        - 通用助手会话任务 → 经 Presence 路由到当前活跃端

        Web 渠道通过 WebSocket 已实时推送，无需重复投递。
        """
        if not data:
            return

        task_metadata = data.get("metadata") or {}
        # P1-6: 任务回投应优先「任务来源渠道」（data 顶层无 channel_type 时回落 metadata.source）
        source_channel = data.get("channel_type") or task_metadata.get("source", "web")

        # Web 渠道通过 WebSocket 已实时推送
        if source_channel == "web":
            return

        channel_metadata = dict(task_metadata.get("channel_metadata") or {})
        result_text = data.get("result", "")
        if not result_text:
            return

        # 解析投递目标：通用助手会话任务经 Presence 路由到当前活跃端；
        # P1-6: 传入 configured_target=来源渠道，Presence 不新鲜时优先回投任务来源渠道
        # pinned_channel：定时任务「指定渠道直推」语义，回投时也不被活跃渠道覆盖
        target_channel = source_channel
        account_id: str | None = None
        pinned = bool(channel_metadata.get("pinned_channel"))
        session_type = await self._get_session_type(data.get("session_id", ""))
        if session_type == SESSION_TYPE_GENERAL and self._storage_manager:
            presence = await self._storage_manager.get_presence(
                data.get("user_id") or OWNER_USER_ID
            )
            p_channel, p_account, p_sender = resolve_push_target(
                presence,
                configured_target=source_channel if source_channel != "web" else None,
                force_configured=pinned and source_channel != "web",
            )
            if p_channel and p_channel != "web":
                target_channel = p_channel
                account_id = p_account
                if p_sender:
                    channel_metadata["platform_sender_id"] = p_sender

        try:
            result = ProcessResult(
                type="task_result",
                content=result_text,
                task_id=data.get("task_id", ""),
            )
            await self._deliver(
                channel_type=target_channel,
                result=result,
                user_id=data.get("user_id", ""),
                session_id=data.get("session_id", ""),
                metadata=channel_metadata,
                account_id=account_id,
            )
            logger.info(
                "任务结果已回投渠道: channel=%s, task_id=%s",
                target_channel,
                data.get("task_id", "")[:16],
            )
        except Exception as e:
            logger.error("任务结果回投失败: channel=%s, error=%s", target_channel, e)

    async def _get_session_type(self, session_id: str) -> str:
        """查询会话类型（general/regular/channel）。会话不存在时返回空串。"""
        if not session_id:
            return ""
        try:
            info = await self._session_manager.get_session_info(session_id)
            return (info or {}).get("session_type", "")
        except Exception:
            return ""

    async def _deliver(
        self,
        channel_type: str,
        result: ProcessResult,
        user_id: str = "",
        session_id: str = "",
        metadata: dict[str, Any] | None = None,
        account_id: str | None = None,
    ) -> None:
        """统一投递：找到渠道 → 构造 ChannelResponse → send_message。

        Args:
            channel_type: 目标渠道类型（"qq" / "wechat" 等）。
            result: 处理结果。
            user_id: 目标用户 ID。
            session_id: 会话 ID。
            metadata: 渠道路由元数据（如 QQ 的 qq_msg_type/qq_msg_id）。
            account_id: 目标账号（如微信多机器人场景）。
        """
        response = self._build_response(
            result, channel_type, user_id, session_id, metadata, account_id
        )
        logger.debug(
            "渠道投递: channel=%s, type=%s, user_id=%s",
            channel_type,
            result.type,
            user_id,
        )

        listeners = self._listener_manager.get_channel_listeners()
        for listener in listeners:
            if hasattr(listener, "channel_type") and listener.channel_type == channel_type:
                try:
                    await listener.send_message(response)
                    return
                except Exception as e:
                    logger.error("渠道投递失败 %s: %s", channel_type, e)
                    return

        logger.warning("未找到渠道 %s 的监听器，无法投递", channel_type)

    def _build_response(
        self,
        result: ProcessResult,
        channel_type: str,
        user_id: str,
        session_id: str,
        metadata: dict[str, Any] | None = None,
        account_id: str | None = None,
    ) -> ChannelResponse:
        """从 ProcessResult 构造 ChannelResponse。"""
        content = result.content or ""
        response_type = "chat"
        if result.type == "task_submitted":
            response_type = "notification"
            content = f"任务已提交: {result.task_id}"
        elif result.type == "intervention_applied":
            response_type = "intervention_ack"
        elif result.type == "task_result":
            response_type = "task_result"

        return ChannelResponse(
            channel_type=channel_type,
            user_id=user_id,
            session_id=session_id,
            content=content,
            response_type=response_type,
            account_id=account_id,
            metadata=metadata or {},
        )

    # -----------------------------------------------------------------------
    # 文件发送（send_file 工具路由入口）
    # -----------------------------------------------------------------------

    async def send_file(self, spec: FileSpec, target: FileTarget) -> SendFileResult:
        """按 target.channel_type 找到渠道监听器并调用其 send_file。

        未找到渠道返回 UNSUPPORTED_CHANNEL；监听器异常捕获为 SEND_FAILED，
        不抛穿工具层（降级语义由 SendFileResult 统一承载）。
        """
        for listener in self._listener_manager.get_channel_listeners():
            if getattr(listener, "channel_type", "") == target.channel_type:
                try:
                    return await listener.send_file(spec, target)
                except Exception as e:
                    logger.error("渠道文件发送异常 %s: %s", target.channel_type, e)
                    return SendFileResult(
                        success=False,
                        error=f"渠道 {target.channel_type} 发送异常: {e}",
                        error_code=SendFileErrorCode.SEND_FAILED,
                        fallback_hint="稍后重试，或降级为文本说明",
                    )
        return SendFileResult(
            success=False,
            error=f"未找到渠道 {target.channel_type} 的监听器",
            error_code=SendFileErrorCode.UNSUPPORTED_CHANNEL,
            fallback_hint="可告知用户到 Web 端获取文件",
        )

    def file_capabilities(self, channel_type: str) -> FileCapabilities:
        """查询渠道文件发送能力（供 send_file 工具预检）；未知渠道返回空能力。"""
        for listener in self._listener_manager.get_channel_listeners():
            if getattr(listener, "channel_type", "") == channel_type:
                return listener.file_capabilities()
        return FileCapabilities()

    # -----------------------------------------------------------------------
    # 渠道管理（供 Web API 调用）
    # -----------------------------------------------------------------------

    def update_channel_config(self, channel_id: str, config: dict[str, Any]) -> None:
        """更新渠道配置并通知渠道实例。

        Args:
            channel_id: 渠道 ID。
            config: 新的完整配置字典。
        """
        listener = self._listener_manager.get_listener(channel_id)
        if listener and hasattr(listener, "update_config"):
            listener.update_config(config)
        elif listener:
            # 兼容未实现 update_config 的旧渠道
            listener._config = config

    async def restart_channel(self, channel_id: str) -> bool:
        """重启指定渠道（同步最新配置后重启）。

        Returns:
            是否成功重启。
        """
        listener = self._listener_manager.get_listener(channel_id)
        if not listener:
            return False

        # 同步最新配置
        latest_cfg = self._config_manager.get(f"listeners.{channel_id}", None)
        if latest_cfg is not None:
            self.update_channel_config(channel_id, latest_cfg)

        await self._listener_manager.restart(channel_id)
        return True

    def get_channel_listeners(self) -> list[ChannelListener]:
        """获取所有渠道监听器实例。"""
        return self._listener_manager.get_channel_listeners()

    def get_channel_status(self) -> list[dict[str, Any]]:
        """查询所有渠道状态。"""
        result = []
        for listener in self._listener_manager.get_channel_listeners():
            result.append(
                {
                    "name": listener.name,
                    "channel_type": getattr(listener, "channel_type", "unknown"),
                    "running": listener.is_running(),
                }
            )
        return result

    @property
    def channel_loader(self) -> Any:
        """暴露 ChannelLoader 供 API 查询插件信息。"""
        return self._channel_loader

    @property
    def context(self) -> ChannelContext | None:
        """暴露 ChannelContext 供安装新渠道时传入。"""
        return self._context
