"""SessionManager — 会话管理器。

所有用户输入的统一入口，调用 IntentResolver 分类后路由到对应处理器。
管理会话生命周期、消息持久化。

调用链路:
    ChannelListener / SchedulerAgent
    → SessionManager.process_input(ChannelMessage)
    → IntentResolver.resolve()
    → TaskQueue.submit() / InterventionQueue.push()
    → NotificationManager.notify()

设计文档: docs/设计文档/系统架构与数据流转.md §3, docs/设计文档/路由与会话管理.md
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING, Any

from crescent.core.event_bus import EventType
from crescent.core.slash_command import SlashCommandContext
from crescent.models.constants import (
    CHANNEL_WORKSPACE_ID,
    GENERAL_SESSION_ID,
    GENERAL_WORKSPACE_ID,
    OWNER_USER_ID,
    SESSION_TYPE_CHANNEL,
    SESSION_TYPE_GENERAL,
    SESSION_TYPE_REGULAR,
    channel_session_id,
)
from crescent.models.intent import IntentType, RunningTaskSummary, WaitingTaskSummary
from crescent.models.message import TRIGGER_TYPE_BY_MESSAGE_TYPE, ChannelMessage
from crescent.models.process import ProcessResult
from crescent.models.task import Task
from crescent.models.workspace import VALID_COMPRESSION_MODES
from crescent.routing.parts import MessageStoreMixin, PresenceMixin
from crescent.utils.id_generator import generate_id
from crescent.utils.request_context import get_trace_id, set_trace_id

if TYPE_CHECKING:
    from crescent.core.event_bus import EventBus
    from crescent.core.llm_engine import LLMEngine
    from crescent.execution.task_queue import TaskQueue
    from crescent.execution.task_registry import TaskRegistry
    from crescent.routing.intent_resolver import IntentResolver
    from crescent.storage.storage_manager import StorageManager
    from crescent.web.stream_manager import StreamRequestManager

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    """返回当前 UTC ISO 8601 时间戳。"""
    return datetime.now().isoformat()


# 视为"真实用户消息"的类型（用于更新 Presence，不含系统事件）。
# 核心层只按类型判断，不按具体渠道名做分支。
_USER_MSG_TYPES = ("user_text", "user_image")


class SessionManager(PresenceMixin, MessageStoreMixin):
    """会话管理器 — 所有用户输入的统一处理入口。

    职责:
        1. 接收 ChannelMessage（来自所有 Listener）
        2. 调用 IntentResolver 解析意图
        3. 按意图路由到 TaskQueue / InterventionQueue
        4. 持久化消息到 session_messages.jsonl
        5. 维护会话元数据（crescent.db）
        6. 返回 ProcessResult

    构造函数注入（解决跨层依赖）:
        - ChannelListener 通过构造函数接收 SessionManager
        - SchedulerAgent 通过构造函数接收 SessionManager

    调用链路:
        Listener._fire_event(ChannelMessage)
        → SessionManager.process_input(message)
        → IntentResolver.resolve(user_input, running_tasks)
        → 按 intent 分发
    """

    def __init__(
        self,
        intent_resolver: IntentResolver,
        task_queue: TaskQueue,
        task_registry: TaskRegistry,
        storage_manager: StorageManager,
        event_bus: EventBus,
        llm_engine: LLMEngine | None = None,
        slash_resolver=None,
        stream_manager: StreamRequestManager | None = None,
        config_manager: Any | None = None,
    ) -> None:
        self._intent_resolver = intent_resolver
        self._task_queue = task_queue
        self._task_registry = task_registry
        self._storage = storage_manager
        self._event_bus = event_bus
        self._llm_engine = llm_engine
        self._slash_resolver = slash_resolver
        self._stream_manager = stream_manager
        self._config_manager = config_manager
        # Presence 内存缓存：减少每次消息的磁盘 read-modify-write
        # key=user_id, value=cached presence dict
        self._presence_cache: dict[str, dict] = {}
        # 会话空闲检测：session_id → 最近活跃时间（monotonic）+ 所属用户
        self._session_last_active: dict[str, float] = {}
        self._session_user: dict[str, str] = {}
        self._idle_notified: set[str] = set()
        self._idle_task: asyncio.Task | None = None
        self._idle_minutes: int = 5  # 会话空闲阈值（分钟），内置默认；已无 compression 配置项

    # -- 会话空闲检测（P1-3: SESSION_IDLE 发布接线） --

    def set_idle_minutes(self, minutes: int) -> None:
        """设置会话空闲阈值（分钟）。

        2026-10-10 起不再由配置驱动（``compression.session_idle_minutes`` 已删除），
        保留该方法供程序内调整；默认 5 分钟。
        """
        self._idle_minutes = max(1, minutes)

    def _mark_session_active(self, message: ChannelMessage) -> None:
        """记录会话活跃时间并清除空闲通知标记（仅真实用户消息）。"""
        if message.message_type not in _USER_MSG_TYPES:
            return
        if message.session_id:
            self._session_last_active[message.session_id] = time.monotonic()
            self._session_user[message.session_id] = message.user_id
            self._idle_notified.discard(message.session_id)

    def start_idle_monitor(self, interval_seconds: int = 60) -> None:
        """启动会话空闲检测周期任务：超阈值未活跃的会话发布 SESSION_IDLE。"""
        if self._idle_task is not None and not self._idle_task.done():
            return
        self._idle_task = asyncio.create_task(self._idle_monitor_loop(interval_seconds))
        logger.info("SessionManager 空闲检测已启动: interval=%ds, idle_threshold=%dmin", interval_seconds, self._idle_minutes)

    async def _idle_monitor_loop(self, interval_seconds: int) -> None:
        """周期检查所有活跃会话，超过空闲阈值且未通知过的发布 SESSION_IDLE。"""
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                now = time.monotonic()
                threshold = self._idle_minutes * 60
                for session_id, last_active in list(self._session_last_active.items()):
                    if session_id in self._idle_notified:
                        continue
                    if now - last_active < threshold:
                        continue
                    self._idle_notified.add(session_id)
                    user_id = self._session_user.get(session_id, "")
                    session_info = await self._storage.get_session(session_id)
                    await self._event_bus.publish(
                        EventType.SESSION_IDLE,
                        {
                            "session_id": session_id,
                            "user_id": user_id,
                            "workspace_id": (session_info or {}).get("workspace_id"),
                        },
                    )
                    logger.info(
                        "会话 %s 空闲超过 %d 分钟，已发布 SESSION_IDLE (user=%s)",
                        session_id,
                        self._idle_minutes,
                        user_id or "-",
                    )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug("Idle monitor check failed: %s", e)

    # -- 主入口 --

    async def _prepare_and_resolve(
        self, message: ChannelMessage
    ) -> ProcessResult | tuple[Any, list[RunningTaskSummary]]:
        """process_input / process_input_stream 共享的前半段逻辑。

        包含: trace_id 初始化 → 多模态校验 → 会话准备 → 系统事件短路 →
              斜杠指令拦截 → 意图解析。

        Returns:
            - ProcessResult: 短路返回（校验失败/系统事件/斜杠指令），调用方直接返回。
            - tuple[intent_result, running_summaries]: 正常流程，调用方继续按意图路由。
        """
        # 非 HTTP 入口（渠道消息、定时任务等）初始化 trace_id
        # HTTP 请求已由 TraceMiddleware 设置，此处跳过
        if not get_trace_id():
            set_trace_id()

        # 0. 工作区不变式：所有入站消息必须携带非空 workspace_id
        if not message.workspace_id:
            raise ValueError(
                f"入站消息缺少 workspace_id: channel={message.channel_type}, "
                f"type={message.message_type}"
            )

        # 1. 多模态校验
        error = self._validate_multimodal(message)
        if error:
            return error

        # 2. 会话准备（创建/恢复 + 事件发布 + 消息持久化）
        # 先更新用户活跃渠道（Presence）— 仅真实用户消息
        if message.message_type in _USER_MSG_TYPES:
            await self._update_presence(message)
        self._mark_session_active(message)
        await self._prepare_session(message)

        # 3. 系统事件直接创建任务（短路返回）
        if message.message_type in ("scheduled_trigger", "proactive_message"):
            self._ensure_task_id(message)
            await self._save_message(message)
            return await self._handle_system_event(message)

        # 4. 收集运行中任务 + 本会话排队任务（双清单注入意图解析；运行中任务按会话级校验）
        running_summaries = self._collect_running_summaries(
            message.user_id, message.session_id
        )
        waiting_summaries = self._collect_waiting_summaries(message.session_id)

        # 5. 斜杠指令拦截（短路返回）。先落用户消息再落响应：
        # session_messages.jsonl 为追加读，写入顺序即历史展示顺序
        slash_result = await self._handle_slash_command(message)
        if slash_result is not None:
            await self._save_message(message)
            await self._save_response(message.session_id, slash_result)
            return slash_result

        # 5.5 Web 干预直达路径（发送栏禁用后，干预指令经任务条按钮的标记直达）
        # 跳过意图解析，避免被 LLM 误判为新任务/闲聊；归属校验防跨会话干预
        intervention_target = (message.metadata or {}).get("intervention_target")
        if message.channel_type == "web" and intervention_target:
            return await self._handle_web_intervention(message, str(intervention_target))

        # 6. 意图解析（注入渠道，Web 端不识别 query_status，见多任务队列设计 §6.3）
        session_context = {
            "message_type": message.message_type,
            "session_id": message.session_id,
            "channel_type": message.channel_type,
        }
        intent_result = await self._intent_resolver.resolve(
            message.content, running_summaries, session_context, waiting_tasks=waiting_summaries
        )
        logger.info(
            "意图解析结果: intent=%s, confidence=%.2f, need_confirm=%s",
            intent_result.intent.value,
            intent_result.confidence,
            intent_result.need_confirm,
        )

        # 7. 消息持久化（状态查询不入会话历史，见多任务队列设计 §6.2）
        # 在意图解析后判定，避免"先落盘后回滚"的并发竞态
        if intent_result.intent != IntentType.QUERY_STATUS:
            # CHAT / NEW_TASK 后续会创建任务：先预分配 task_id，使 User 行即 User(T) 单元
            if intent_result.intent in (IntentType.CHAT, IntentType.NEW_TASK):
                self._ensure_task_id(message)
            await self._save_message(message)

        return intent_result, running_summaries

    async def process_input(self, message: ChannelMessage) -> ProcessResult:
        """处理用户输入（非流式入口，走 TaskQueue）。

        流程（详见 docs/设计文档/路由与会话管理.md §2）:
        1. _prepare_and_resolve: 会话准备/意图解析/工作区解析
        2. _route_by_intent: 按意图路由
           - CHAT / NEW_TASK → TaskQueue.submit()（立即返回 task_submitted）
           - INTERVENTION → InterventionQueue.push()
           - need_confirm → 返回确认请求
        3. _finalize_result: 持久化消息和结果

        Args:
            message: 标准化的 ChannelMessage。

        Returns:
            ProcessResult 包含处理结果。
        """
        prep = await self._prepare_and_resolve(message)
        if isinstance(prep, ProcessResult):
            return prep

        intent_result, running_summaries = prep

        # 按意图路由 → 走 TaskQueue（非流式，立即返回 task_submitted）
        result = await self._route_by_intent(message, intent_result, running_summaries)
        # 状态查询隔离：问答不写入会话历史（处理器内已留档 status_queries.jsonl）
        if intent_result.intent == IntentType.QUERY_STATUS:
            return result
        return await self._finalize_result(message, result)

    async def process_input_stream(self, message: ChannelMessage) -> ProcessResult:
        """流式处理用户输入（Web SSE 入口，走 StreamRequestManager）。

        与 process_input 共享前半段逻辑（_prepare_and_resolve），
        但对 CHAT/NEW_TASK 意图不提交到 TaskQueue，而是通过 StreamRequestManager
        启动流式执行，返回包含 request_id 的 ProcessResult 供 SSE 订阅。

        Returns:
            ProcessResult:
                - type="streaming": 包含 request_id，供调用方启动 SSE 订阅
                - 其他 type: 与 process_input 相同（干预/斜杠指令/确认等非流式结果）
        """
        prep = await self._prepare_and_resolve(message)
        if isinstance(prep, ProcessResult):
            return prep

        intent_result, running_summaries = prep

        # CHAT/NEW_TASK → 流式执行（不提交到 TaskQueue）
        if intent_result.need_confirm:
            return await self._finalize_result(
                message,
                ProcessResult(
                    type="confirm_intent",
                    suggested_intent=intent_result.intent,
                    content="请确认您的意图",
                    metadata=intent_result.metadata,
                ),
            )

        if intent_result.intent in (IntentType.CHAT, IntentType.NEW_TASK):
            # Web 单任务门控：会话忙时直接拒绝，不排队（多任务队列设计 §5）
            if self._web_session_busy(message.session_id):
                return await self._finalize_result(
                    message,
                    ProcessResult(
                        type="session_busy",
                        content="当前会话有任务正在执行，请等待完成后再发送新消息。",
                    ),
                )
            description = (
                intent_result.chat_content or message.content
                if intent_result.intent == IntentType.CHAT
                else intent_result.task_description or message.content
            )
            task = await self._create_user_task(message, description, agent_type="task")
            request_id = None
            if self._stream_manager:
                request_id = self._stream_manager.create_request(task)
                logger.info(
                    "流式请求已创建: request_id=%s, session_id=%s, task_id=%s",
                    request_id,
                    message.session_id,
                    task.task_id,
                )
            result = ProcessResult(
                type="streaming",
                task_id=task.task_id,
                content=None,
                request_id=request_id,
                metadata={"task": task},
            )
            result.session_id = message.session_id
            return result

        # INTERVENTION / 未知意图 → 走普通路由（与 process_input 一致）
        result = await self._route_by_intent(message, intent_result, running_summaries)
        if intent_result.intent == IntentType.QUERY_STATUS:
            return result
        return await self._finalize_result(message, result)

    # -- 前置校验 --

    def _validate_multimodal(self, message: ChannelMessage) -> ProcessResult | None:
        """多模态校验：非多模态模型拒绝图片输入。返回 None 表示通过。"""
        if (
            message.images
            and self._llm_engine
            and not self._llm_engine.supports_multimodal(purpose="agent_loop")
        ):
            return ProcessResult(
                type="error",
                content="当前模型不支持图片输入，请使用纯文本消息。",
            )
        return None

    # -- 会话准备 --

    async def _prepare_session(self, message: ChannelMessage) -> None:
        """会话创建/恢复 + 事件发布 + 消息持久化。

        会话路由（二分模型）:
        - 已指定 session_id → 直接使用（Web 点击具体会话）
        - 未指定 session_id → 按 _resolve_session 规则解析
          （系统事件/Web → 通用助手会话；IM 渠道按 is_general_assistant 配置）
        """
        if not message.session_id:
            message.session_id = await self._resolve_session(message)
        else:
            await self._touch_session(message.session_id)

        await self._event_bus.publish(
            EventType.USER_INPUT_RECEIVED,
            {
                "user_id": message.user_id,
                "session_id": message.session_id,
                "content": message.content,
            },
        )

        logger.info(
            "收到用户输入: user_id=%s, session_id=%s, channel=%s, type=%s, content_len=%d",
            message.user_id,
            message.session_id,
            message.channel_type,
            message.message_type,
            len(message.content),
        )

    async def _resolve_session(self, message: ChannelMessage) -> str:
        """解析消息的目标会话（session_id 未指定时调用）。

        路由规则（会话二分模型）:
        - 系统事件（定时触发/感知/主动消息） → 通用助手会话
        - IM 渠道 → 读取 metadata["is_general_assistant"]（由 ChannelService 注入）:
          - true → 通用助手会话
          - false → 该渠道专属会话
        - Web 未指定 session_id → 通用助手会话
        - 兜底 → 通用助手会话
        """
        # 系统事件 → 通用助手会话（users/ 数据与主动推送均归属通用助手）
        if message.message_type in ("scheduled_trigger", "proactive_message"):
            return await self._resolve_general_session()

        # IM 渠道：按 is_general_assistant 配置路由
        if message.channel_type != "web":
            is_general = (message.metadata or {}).get("is_general_assistant", True)
            if is_general:
                return await self._resolve_general_session()
            return await self._resolve_channel_session(message.channel_type)

        # Web 未指定 session_id → 通用助手会话
        return await self._resolve_general_session()

    async def _resolve_general_session(self) -> str:
        """解析通用助手会话（固定 ID，跨端唯一，workspace=general，不存在则创建）。"""
        if await self._storage.get_session(GENERAL_SESSION_ID):
            return GENERAL_SESSION_ID
        logger.info("通用助手会话不存在，创建固定会话: %s", GENERAL_SESSION_ID)
        return await self.create_session(
            OWNER_USER_ID,
            channel_type="web",
            workspace_id=GENERAL_WORKSPACE_ID,
            session_type=SESSION_TYPE_GENERAL,
            session_id=GENERAL_SESSION_ID,
        )

    async def _resolve_channel_session(self, channel_type: str) -> str:
        """解析渠道专属会话（固定 ID，每渠道一个，workspace=channel，不存在则创建）。"""
        session_id = channel_session_id(channel_type)
        if await self._storage.get_session(session_id):
            return session_id
        logger.info("渠道 %s 专属会话不存在，创建固定会话: %s", channel_type, session_id)
        return await self.create_session(
            OWNER_USER_ID,
            channel_type=channel_type,
            workspace_id=CHANNEL_WORKSPACE_ID,
            session_type=SESSION_TYPE_CHANNEL,
            session_id=session_id,
        )

    # -- 系统事件处理 --

    async def _handle_system_event(self, message: ChannelMessage) -> ProcessResult:
        """处理系统事件（定时触发/感知事件/主动消息），提交到 TaskAgent 异步执行。

        定时任务最高优先级（priority=0），豁免会话队列深度限制，允许插队
        （多任务队列设计 §6.3）；感知/主动消息按普通优先级入队。
        均不抢占运行中任务（会话串行不变量）。
        """
        priority = 0 if message.message_type == "scheduled_trigger" else 1
        return await self._submit_to_task_queue(
            message, message.content, agent_type="task", priority=priority
        )

    # -- 运行中/排队中任务收集 --

    def _collect_running_summaries(
        self, user_id: str, session_id: str = ""
    ) -> list[RunningTaskSummary]:
        """收集当前会话运行中的任务摘要（会话级并行校验，跨会话任务不干扰本会话意图判定）。"""
        running_task_infos = self._task_registry.get_running_tasks(
            user_id, session_id=session_id or None
        )
        return [
            RunningTaskSummary(
                task_id=info.task_id,
                description=info.description,
                current_loop=info.current_loop,
                started_at=info.started_at,
                recent_actions=info.recent_actions,
            )
            for info in running_task_infos
        ]

    def _collect_waiting_summaries(self, session_id: str) -> list[WaitingTaskSummary]:
        """收集本会话排队中的任务清单（供意图解析与状态查询）。"""
        if not session_id:
            return []
        entries = self._task_queue.get_waiting_for_session(session_id)
        return [
            WaitingTaskSummary(task_id=e.task_id, description=e.description, position=i + 1)
            for i, e in enumerate(entries)
        ]

    # -- Web 单任务门控 --

    def _web_session_busy(self, session_id: str) -> bool:
        """会话是否有任务正在执行（TaskQueue 会话门闩或活跃流式请求）。"""
        if not session_id:
            return False
        if self._task_queue.session_busy(session_id):
            return True
        if self._stream_manager is not None and self._stream_manager.has_active_requests(
            session_id
        ):
            return True
        return False

    # -- 斜杠指令拦截 --

    async def _handle_slash_command(self, message: ChannelMessage) -> ProcessResult | None:
        """斜杠指令拦截处理。返回 None 表示非斜杠指令，继续后续流程。

        仅解析不落盘；持久化由调用方按「用户消息 → 响应」顺序完成，
        否则响应会排在用户消息之前（JSONL 追加序即展示序）。
        """
        if not self._slash_resolver:
            return None

        ctx = SlashCommandContext(
            session_id=message.session_id,
            channel_type=message.channel_type,
            user_id=message.user_id,
        )
        slash_result = await self._slash_resolver.resolve(message.content, ctx)
        if slash_result is None:
            return None

        slash_result.session_id = message.session_id
        return slash_result

    # -- 意图路由 --

    async def _route_by_intent(
        self, message: ChannelMessage, intent_result, running_summaries: list[RunningTaskSummary]
    ) -> ProcessResult:
        """根据意图解析结果路由到对应处理器。"""
        if intent_result.need_confirm:
            return ProcessResult(
                type="confirm_intent",
                suggested_intent=intent_result.intent,
                content="请确认您的意图",
                metadata=intent_result.metadata,
            )

        # chat与task均按照task处理；Web 端会话忙时直接拒绝（单任务串行）
        if intent_result.intent in (IntentType.CHAT, IntentType.NEW_TASK):
            if message.channel_type == "web" and self._web_session_busy(message.session_id):
                return ProcessResult(
                    type="session_busy",
                    content="当前会话有任务正在执行，请等待完成后再发送新消息。",
                )

        if intent_result.intent == IntentType.CHAT:
            return await self._submit_to_task_queue(
                message, intent_result.chat_content or message.content, agent_type="task"
            )

        if intent_result.intent == IntentType.NEW_TASK:
            return await self._submit_to_task_queue(
                message, intent_result.task_description or message.content, agent_type="task"
            )

        if intent_result.intent == IntentType.INTERVENTION:
            return await self._handle_intention(message, intent_result, running_summaries)

        # 会话级多任务队列新意图（设计 §4）
        if intent_result.intent == IntentType.QUERY_STATUS:
            return await self._handle_query_status(message, intent_result)

        if intent_result.intent == IntentType.MODIFY_QUEUED:
            return await self._handle_modify_queued(message, intent_result)

        if intent_result.intent == IntentType.CANCEL_QUEUED:
            return await self._handle_cancel_queued(message, intent_result)

        return ProcessResult(type="chat_response", content="抱歉，我无法理解您的意图。")

    async def _submit_to_task_queue(
        self,
        message: ChannelMessage,
        description: str,
        agent_type: str = "task",
        priority: int = 1,
    ) -> ProcessResult:
        """创建任务并提交到 TaskQueue。"""
        logger.info(
            "路由到 TaskQueue (%s): user_id=%s, priority=%d", agent_type, message.user_id, priority
        )
        task = await self._create_user_task(message, description, agent_type=agent_type)
        from crescent.execution.task_queue import QueueEntry

        entry = QueueEntry(
            task_id=task.task_id,
            user_id=task.user_id,
            session_id=task.session_id,
            description=task.description,
            priority=priority,
            task=task,
        )
        submit_result = await self._task_queue.submit(entry)
        status = submit_result.get("status", "")
        if status == "rejected":
            waiting = submit_result.get("waiting", 0)
            return ProcessResult(
                type="task_queue_full",
                task_id=task.task_id,
                content=f"任务队列已满（当前 {waiting} 个排队任务），请等待部分任务完成后再下达。",
                metadata=submit_result,
            )
        if status == "queued":
            content = f"任务已提交，排队中（第 {submit_result.get('position', '?')} 位）"
        else:
            content = "任务已提交，开始执行"
        return ProcessResult(
            type="task_submitted",
            task_id=task.task_id,
            content=content,
            metadata=submit_result,
        )

    # 取消型干预关键词 — 匹配时直接终止任务而非注入 LLM 上下文
    _CANCEL_KEYWORDS = {"取消", "停止", "终止", "停掉", "别做了", "别执行", "不需要了", "算了"}

    async def _handle_intention(
        self, message: ChannelMessage, intent_result, running_summaries: list[RunningTaskSummary]
    ) -> ProcessResult:
        """处理干预意图路由。

        区分两种干预类型:
        - 取消型: 用户明确要终止任务（如"取消任务""停止"） → 调用 TaskQueue.cancel_task()
        - 指导型: 用户要调整任务执行方式（如"换个方式""快一点"） → 推入 InterventionQueue
        """
        target_task_id = intent_result.target_task_id
        if target_task_id:
            # 归属校验（渠道分源）：IM 等渠道任务经 TaskQueue 执行，目标任务
            # 必须是本会话门闩中的运行中任务，防跨会话越权干预（Web 显式指定
            # 目标的路径在 _handle_web_intervention，门闩未命中并查活跃流请求）
            running_task_id = self._task_queue.get_session_running_task(message.session_id)
            if running_task_id != target_task_id:
                logger.warning(
                    "干预归属校验失败: target=%s, session_running=%s, session=%s, channel=%s",
                    target_task_id,
                    running_task_id or "-",
                    message.session_id,
                    message.channel_type,
                )
                # 目标已失效（完成/跨会话）：退回候选列表让用户重选
                return ProcessResult(
                    type="intervention_target_query",
                    candidates=[asdict(s) for s in running_summaries],
                    content="请选择要干预的任务",
                )
            is_cancel = self._is_cancel_intent(message.content)
            if is_cancel:
                return await self._handle_task_cancel(target_task_id, message)
            logger.info("干预路由到任务(指导型): target=%s", target_task_id)
            await self._push_intervention(target_task_id, message.content)
            return ProcessResult(
                type="intervention_applied",
                target_task_id=target_task_id,
                content=f"干预指令已发送到任务 {target_task_id}",
            )
        return ProcessResult(
            type="intervention_target_query",
            candidates=[asdict(s) for s in running_summaries],
            content="请选择要干预的任务",
        )

    def _is_cancel_intent(self, content: str) -> bool:
        """判断干预消息是否为取消型意图。"""
        return any(kw in content for kw in self._CANCEL_KEYWORDS)

    async def _handle_web_intervention(
        self, message: ChannelMessage, target_task_id: str
    ) -> ProcessResult:
        """处理 Web 任务条干预按钮提交的干预指令（多任务队列设计 §6.3）。

        发送栏在任务执行中已禁用，普通消息无法到达后端，干预指令经
        metadata.intervention_target 标记直达；仅支持文本干预（接口无图片入口）。

        归属校验按渠道分源（Web 显式指定目标；IM 等渠道目标经意图解析选出，
        走 _handle_intention 仅查门闩）：Web 任务经流式执行、不提交 TaskQueue
        不占门闩，故门闩未命中时并查本会话活跃流请求。取消型关键词直接终止
        任务（流式任务经 stream_manager 取消流），其余作为指导型干预推入目标
        任务的 InterventionQueue。
        """
        # 归属校验：会话门闩持有者或活跃流请求必须是目标任务
        running_task_id = self._task_queue.get_session_running_task(message.session_id)
        stream_request_id: str | None = None
        if running_task_id != target_task_id and self._stream_manager is not None:
            stream_request_id = self._stream_manager.get_active_request_for_task(
                message.session_id, target_task_id
            )
        if running_task_id != target_task_id and stream_request_id is None:
            logger.warning(
                "Web 干预归属校验失败: target=%s, session_running=%s, session=%s",
                target_task_id,
                running_task_id or "-",
                message.session_id,
            )
            return ProcessResult(
                type="intervention_failed",
                content=f"任务 {target_task_id} 不存在或不属于当前会话，干预未生效",
            )
        if self._task_registry.get_task(target_task_id) is None:
            return ProcessResult(
                type="intervention_failed",
                content=f"任务 {target_task_id} 不存在或不属于当前会话，干预未生效",
            )

        if self._is_cancel_intent(message.content):
            if stream_request_id is not None:
                # 流式任务不在 TaskQueue 运行表中，经 stream_manager 取消流
                cancelled = await self._stream_manager.cancel(stream_request_id)
                if cancelled:
                    return ProcessResult(
                        type="task_cancelled",
                        target_task_id=target_task_id,
                        content=f"任务 {target_task_id} 已取消",
                    )
                return ProcessResult(
                    type="task_cancel_failed",
                    target_task_id=target_task_id,
                    content=f"任务 {target_task_id} 无法取消（可能已完成或不存在）",
                )
            result = await self._handle_task_cancel(target_task_id, message)
        else:
            await self._push_intervention(target_task_id, message.content)
            result = ProcessResult(
                type="intervention_applied",
                target_task_id=target_task_id,
                content=f"干预指令已发送到任务 {target_task_id}",
            )
        # 干预指令落盘（历史可见），与意图解析路径的干预行为一致
        await self._save_message(message)
        return await self._finalize_result(message, result)

    async def _handle_task_cancel(
        self, target_task_id: str, message: ChannelMessage
    ) -> ProcessResult:
        """处理取消型干预: 通过 TaskQueue 终止运行中的任务。"""
        logger.info("取消型干预: target=%s, user=%s", target_task_id, message.user_id)
        cancelled = await self._task_queue.cancel_task(target_task_id)
        if cancelled:
            return ProcessResult(
                type="task_cancelled",
                target_task_id=target_task_id,
                content=f"任务 {target_task_id} 已取消",
            )
        return ProcessResult(
            type="task_cancel_failed",
            target_task_id=target_task_id,
            content=f"任务 {target_task_id} 无法取消（可能已完成或不存在）",
        )

    # -- 会话级多任务队列新意图处理（设计 §4/§6）--

    async def _handle_query_status(
        self, message: ChannelMessage, intent_result
    ) -> ProcessResult:
        """状态查询：回复直达用户，问答不入会话历史，仅后台留档。

        用户消息已在 _prepare_and_resolve 中按意图判定跳过落盘（意图解析后落盘），
        此处仅需留档；响应也不经 _finalize_result 保存（调用方已短路）。
        """
        running = self._collect_running_summaries(message.user_id, message.session_id)
        waiting = self._collect_waiting_summaries(message.session_id)
        reply = (intent_result.metadata or {}).get("reply") or self._build_status_reply(
            running, waiting
        )

        # 后台留档（status_queries.jsonl，前端不展示）
        try:
            await self._storage.append_status_query(
                message.session_id,
                {
                    "ts": _now_iso(),
                    "user_query": message.content,
                    "reply": reply,
                    "running": [s.task_id for s in running],
                    "waiting": [w.task_id for w in waiting],
                },
            )
        except Exception as e:
            logger.warning("状态查询留档失败（不影响回复）: %s", e)

        result = ProcessResult(type="query_status", content=reply)
        result.session_id = message.session_id
        return result

    @staticmethod
    def _build_status_reply(
        running: list[RunningTaskSummary], waiting: list[WaitingTaskSummary]
    ) -> str:
        """LLM 未提供 reply 时的状态查询兑底回复。"""
        if not running and not waiting:
            return "当前没有正在执行或排队中的任务。"
        lines: list[str] = []
        if running:
            lines.append("正在执行的任务:")
            lines.extend(f"- {s.description}" for s in running)
        if waiting:
            lines.append("排队中的任务:")
            lines.extend(f"- (第 {w.position} 位) {w.description}" for w in waiting)
        return "\n".join(lines)

    async def _handle_modify_queued(
        self, message: ChannelMessage, intent_result
    ) -> ProcessResult:
        """修改排队中任务的描述（仅限本会话排队任务）。"""
        target = intent_result.target_task_id
        new_description = (intent_result.task_description or "").strip()
        if not target or not new_description:
            return ProcessResult(
                type="queued_task_op_failed",
                content="无法确定要修改的排队任务，请再说明一下。",
            )
        if not self._waiting_task_owned_by_session(target, message.session_id):
            return ProcessResult(
                type="queued_task_op_failed",
                content=f"未找到本会话的排队任务 {target}（可能已开始执行或已被删除）",
            )
        ok = await self._task_queue.update_waiting_task(target, new_description)
        reply = (intent_result.metadata or {}).get("reply") or ""
        if ok:
            content = reply or f"已修改排队任务描述为: {new_description[:60]}"
            return ProcessResult(
                type="queued_task_modified", target_task_id=target, content=content
            )
        return ProcessResult(
            type="queued_task_op_failed",
            target_task_id=target,
            content=f"修改排队任务失败: {target}（任务可能已开始执行或已被删除）",
        )

    async def _handle_cancel_queued(
        self, message: ChannelMessage, intent_result
    ) -> ProcessResult:
        """删除排队中任务（仅限本会话排队任务）。"""
        target = intent_result.target_task_id
        if not target:
            return ProcessResult(
                type="queued_task_op_failed",
                content="无法确定要删除的排队任务，请再说明一下。",
            )
        if not self._waiting_task_owned_by_session(target, message.session_id):
            return ProcessResult(
                type="queued_task_op_failed",
                content=f"未找到本会话的排队任务 {target}（可能已开始执行或已被删除）",
            )
        ok = await self._task_queue.cancel_task(target)
        reply = (intent_result.metadata or {}).get("reply") or ""
        if ok:
            content = reply or f"已删除排队任务 {target}"
            return ProcessResult(
                type="queued_task_cancelled", target_task_id=target, content=content
            )
        return ProcessResult(
            type="queued_task_op_failed",
            target_task_id=target,
            content=f"删除排队任务失败: {target}（任务可能已开始执行或已被删除）",
        )

    def _waiting_task_owned_by_session(self, task_id: str, session_id: str) -> bool:
        """校验排队任务是否属于指定会话（归属校验，防止跨会话越权操作）。"""
        if not session_id or not task_id:
            return False
        entries = self._task_queue.get_waiting_for_session(session_id)
        return any(e.task_id == task_id for e in entries)

    # -- 结果收尾 --

    async def _finalize_result(
        self, message: ChannelMessage, result: ProcessResult
    ) -> ProcessResult:
        """保存响应并返回。"""
        await self._save_response(message.session_id, result)
        result.session_id = message.session_id
        logger.debug("会话响应已保存: session_id=%s, type=%s", message.session_id, result.type)
        return result

    # -- 任务创建 --

    async def _create_user_task(
        self,
        message: ChannelMessage,
        description: str,
        agent_type: str = "chat",
    ) -> Task:
        """从用户消息创建任务对象。

        任务创建时快照工作区的电脑能力权限级别（permission_level）与上下文
        压缩模式（compression_mode）到 metadata，运行中不切换；子任务经
        parent_task.metadata 继承。

        ``task_id`` 复用 ``message.metadata["task_id"]``（由 ``_ensure_task_id``
        在 User 行落盘前预分配），保证会话消息里的 User(T) 行与本任务一一对应。
        """
        # 保存完整的渠道 metadata（含 QQ 路由信息 qq_msg_type/qq_msg_id 等），
        # 任务完成后通过 metadata 将结果回投到来源渠道
        metadata: dict = {"source": message.channel_type}
        if message.message_type == "scheduled_trigger":
            # 标记来源，供 queue 事件带出（schedules 执行历史聚合用）
            metadata["source_type"] = "scheduler"
        # 系统触发（主动消息/定时触发）：content 是「系统给 agent 的指令」而非用户发言，
        # 上下文层据此以 role="system" 注入（见 ContextManager._build_user_input_message）
        trigger_type = TRIGGER_TYPE_BY_MESSAGE_TYPE.get(message.message_type, "")
        if trigger_type:
            metadata["trigger_type"] = trigger_type
        if message.metadata:
            metadata["channel_metadata"] = message.metadata
        if message.images:
            metadata["images"] = [img.to_dict() for img in message.images]

        # ── 电脑能力权限级别 / 压缩模式快照 ──
        ws_id = message.workspace_id
        permission_level = await self._resolve_permission_level(ws_id, message.channel_type)
        metadata["workspace_id"] = ws_id
        metadata["permission_level"] = permission_level
        metadata["compression_mode"] = await self._resolve_compression_mode(ws_id)

        return Task(
            task_id=str((message.metadata or {}).get("task_id") or generate_id()),
            user_id=message.user_id,
            session_id=message.session_id,
            description=description,
            agent_type=agent_type,
            metadata=metadata,
            workspace_id=ws_id,
        )

    async def _resolve_compression_mode(self, workspace_id: str) -> str:
        """解析任务的上下文压缩模式（工作区 compression_mode 快照）。

        优先级：工作区 compression_mode > "task"。
        非法值（不在 ``VALID_COMPRESSION_MODES``）回退 "task" 并告警——任务
        创建后该值不可变，宁可走默认模式也不要让 ContextPipeline 每轮解析失败。
        """
        mode = "task"
        try:
            ws = await self._storage.get_workspace(workspace_id)
            if ws:
                mode = ws.get("compression_mode") or mode
        except Exception as e:
            logger.warning("读取工作区 %s 压缩模式失败: %s", workspace_id, e)

        if mode not in VALID_COMPRESSION_MODES:
            logger.warning(
                "工作区 %s 的 compression_mode=%s 非法，回退 task（可选: %s）",
                workspace_id,
                mode,
                "/".join(sorted(VALID_COMPRESSION_MODES)),
            )
            mode = "task"
        return mode

    async def _resolve_permission_level(self, workspace_id: str, channel_type: str) -> str:
        """解析任务的电脑能力权限级别。

        优先级：工作区 permission_level > 配置 default_level > "local"。
        防御：IM 渠道任务遇 approve 级别降级为 local（approve 审批仅 Web 可响应）。
        """
        default_level = "local"
        if self._config_manager is not None:
            try:
                ca_cfg = self._config_manager.get_computer_access_config()
                default_level = ca_cfg.get("default_level", "local") or "local"
            except Exception as e:
                logger.warning("读取 computer_access 配置失败，回退默认级别: %s", e)

        level = default_level
        try:
            ws = await self._storage.get_workspace(workspace_id)
            if ws:
                level = ws.get("permission_level") or default_level
        except Exception as e:
            logger.warning("读取工作区 %s 权限级别失败: %s", workspace_id, e)

        if level == "approve" and channel_type != "web":
            logger.warning(
                "IM 渠道(%s)任务命中 approve 级别，降级为 local（工作区=%s）",
                channel_type,
                workspace_id,
            )
            level = "local"
        return level

    # -- 干预路由 --

    async def _push_intervention(self, target_task_id: str, content: str) -> None:
        """将干预指令推入目标任务的 InterventionQueue。"""
        try:
            info = self._task_registry.get_task(target_task_id)
            if info is None:
                raise ValueError(f"Task {target_task_id} not found or not running")
            iq = info.intervention_queue
            if iq is None:
                raise RuntimeError(
                    f"InterventionQueue not available for task {target_task_id}"
                )
            iq.push(content)
            await self._event_bus.publish(
                EventType.INTERVENTION_RECEIVED,
                {
                    "task_id": target_task_id,
                    "content": content,
                },
            )
        except (ValueError, RuntimeError) as e:
            # 任务已结束/队列不可用：降级为日志，避免调用方（如 Web API）抛 500
            logger.warning("干预指令推送失败（已降级为日志）: %s", e)

    # -- 会话管理 --

    async def _touch_session(self, session_id: str) -> None:
        """更新会话最后活跃时间。"""
        existing = await self._storage.get_session(session_id)
        if existing is not None:
            await self._storage.update_session(session_id, {"last_active_at": _now_iso()})

    async def create_session(
        self,
        user_id: str,
        workspace_id: str,
        channel_type: str = "web",
        session_type: str = SESSION_TYPE_REGULAR,
        session_id: str | None = None,
    ) -> str:
        """创建新会话，返回 session_id。

        会话二分模型:
          session_type="general": 通用助手会话（跨端唯一，workspace=general）
          session_type="channel": 渠道专属会话（workspace=channel，channel_type 记录来源渠道）
          session_type="regular": 普通会话（Web 新建，workspace 创建时绑定）

        Args:
            session_id: 可选固定 ID（系统会话用，如 general_main / channel_qq）；
                不传则生成 22 位流水号（普通会话）。
        """
        if session_id is None:
            session_id = generate_id()
        now = _now_iso()
        session_data: dict[str, Any] = {
            "session_id": session_id,
            "user_id": user_id,
            "channel_type": channel_type,
            "session_type": session_type,
            "created_at": now,
            "last_active_at": now,
            "message_count": 0,
            "status": "active",
            "workspace_id": workspace_id,
            "initial_workspace_id": workspace_id,
        }
        await self._storage.update_session(session_id, session_data)
        logger.info(
            "Created session %s for user %s (type=%s, workspace=%s)",
            session_id,
            user_id,
            session_type,
            workspace_id,
        )
        return session_id

    async def get_session_info(self, session_id: str) -> dict[str, Any]:
        """获取会话信息。"""
        result = await self._storage.get_session(session_id)
        return result or {}

    async def list_sessions(self, user_id: str) -> list[dict[str, Any]]:
        """列出用户的所有会话。"""
        return await self._storage.list_sessions(user_id)
