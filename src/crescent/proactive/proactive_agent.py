"""ProactiveChatAgent — 主动聊天核心调度器。

只有一条触发入口：周期性评估循环（收集信号 → 评估 → 构造系统指令 →
交给 agent_loop）。事件驱动触发已下线（2026-10-13）：任务完成事件分不出
任务来源，用户刚说完一句话、他自己的任务完成，也会被当成「日程到点」
再搭一句，且事件路径不经过静默门槛。

调用链路:
    评估循环 → ProactiveChatAgent._evaluate_and_send()
    → SignalProviderManager.collect_all()
    → ProactiveEvaluator.evaluate()
    → ProactiveGenerator.build_instruction()
    → SessionManager.process_input(message_type="proactive_message")
    → （system 指令 → agent_loop 生成消息 → 任务结果回投渠道）
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from crescent.models.constants import (
    GENERAL_SESSION_ID,
    GENERAL_WORKSPACE_ID,
    OWNER_USER_ID,
)
from crescent.models.message import ChannelMessage
from crescent.proactive.evaluator import ProactiveEvaluator
from crescent.proactive.generator import ProactiveGenerator
from crescent.proactive.models import (
    SIGNAL_TYPE_CONVERSATION_FOLLOW,
    ProactiveConfig,
    ProactiveSignal,
    ProactiveState,
    SignalContext,
)
from crescent.proactive.signal_provider import SignalProviderManager
from crescent.routing.push_resolver import resolve_push_target

logger = logging.getLogger(__name__)


class ProactiveChatAgent:
    """主动聊天核心调度器。

    职责:
        1. 周期性评估循环 — 定期收集信号并决定是否主动联系
        2. 指令投递 — 构造系统指令送入 SessionManager，消息由 agent_loop 生成、
           任务完成后由 ChannelService 回投渠道（本类不再自己生成/投递消息）

    构造依赖:
        - session_manager: 会话管理（投递触发指令）
        - storage_manager: 状态持久化
        - config_manager: 配置读取
        - scheduler_agent: 定时任务查询（可选）
        - memory_store: 用户记忆（可选）
    """

    def __init__(
        self,
        session_manager: Any,
        storage_manager: Any,
        config_manager: Any,
        scheduler_agent: Any | None = None,
        memory_store: Any | None = None,
        user_id: str = OWNER_USER_ID,
    ) -> None:
        self._session_manager = session_manager
        self._storage = storage_manager
        self._config_manager = config_manager
        self._scheduler_agent = scheduler_agent
        self._memory_store = memory_store
        self._user_id = user_id

        # 从配置加载
        proactive_cfg = config_manager.get("proactive", {}) if config_manager else {}
        self._config = ProactiveConfig.from_dict(proactive_cfg)

        # 子组件
        self._signal_manager = SignalProviderManager()
        self._evaluator = ProactiveEvaluator(self._config)
        self._generator = ProactiveGenerator()

        # 运行时状态
        self._state = ProactiveState()
        self._running = False
        self._loop_task: asyncio.Task | None = None
        self._eval_lock = asyncio.Lock()  # 防止同一任务并发执行

    # ── 生命周期 ──────────────────────────────────────────────────

    async def start(self) -> None:
        """启动主动聊天: 加载状态 + 开始评估循环。"""
        if self._running:
            logger.debug("ProactiveChatAgent 已在运行，忽略重复启动")
            return
        if not self._config.enabled:
            logger.info("ProactiveChatAgent 已禁用")
            return

        await self._load_state()
        self._running = True
        self._loop_task = asyncio.create_task(self._evaluation_loop())
        logger.info(
            "ProactiveChatAgent started (interval=%dmin)",
            self._config.evaluation_interval_minutes,
        )

    async def stop(self) -> None:
        """停止主动聊天。"""
        self._running = False
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None
        await self._save_state()
        logger.info("ProactiveChatAgent stopped")

    @property
    def is_running(self) -> bool:
        return self._running

    def get_state(self) -> dict[str, Any]:
        """获取当前状态（供 API 使用）。"""
        state_dict = self._state.to_dict()
        state_dict["enabled"] = self._config.enabled
        # 运行时状态：enabled 是配置意愿，running 才是评估循环是否真的在跑
        state_dict["running"] = self._running
        state_dict["config"] = {
            "evaluation_interval_minutes": self._config.evaluation_interval_minutes,
            "min_interval_minutes": self._config.min_interval_minutes,
            "quiet_hours_start": self._config.quiet_hours_start,
            "quiet_hours_end": self._config.quiet_hours_end,
            "max_daily_messages": self._config.max_daily_messages,
            "enabled_scenes": self._config.enabled_scenes,
        }
        return state_dict

    async def update_config(self, updates: dict[str, Any]) -> None:
        """更新配置（供 API 使用）。

        enabled 开关必须在这里真正启停评估循环：agent 只在进程启动时被
        start() 一次（bootstrap/parts/lifecycle.py），界面开关若只改配置，
        「开启后手动触发」会一直因 is_running=False 报「主动聊天未启用」。
        """
        for key, value in updates.items():
            if hasattr(self._config, key):
                setattr(self._config, key, value)
        # 持久化到配置文件
        if self._config_manager:
            self._config_manager.set(
                "proactive",
                {
                    "enabled": self._config.enabled,
                    "evaluation_interval_minutes": self._config.evaluation_interval_minutes,
                    "min_interval_minutes": self._config.min_interval_minutes,
                    "quiet_hours_start": self._config.quiet_hours_start,
                    "quiet_hours_end": self._config.quiet_hours_end,
                    "max_daily_messages": self._config.max_daily_messages,
                    "enabled_scenes": self._config.enabled_scenes,
                },
            )
            self._config_manager.save()
        # 重建评估器
        self._evaluator = ProactiveEvaluator(self._config)
        await self._save_state()

        # 开关切换 → 启停评估循环（仅 enabled 变化会影响运行状态）
        if self._config.enabled and not self._running:
            await self.start()
        elif not self._config.enabled and self._running:
            await self.stop()

        logger.info("ProactiveChatAgent config updated")

    # ── 周期性评估循环 ────────────────────────────────────────────

    async def _evaluation_loop(self) -> None:
        """主评估循环 — 定期收集信号并决定是否主动联系。"""
        while self._running:
            try:
                await asyncio.sleep(self._config.evaluation_interval_minutes * 60)
                if not self._running:
                    break
                await self._evaluate_and_send()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("ProactiveChatAgent evaluation loop error: %s", e)

    async def _evaluate_and_send(self) -> None:
        """执行一次完整的评估-生成-投递流程（带锁防止并发）。"""
        # asyncio.Lock 无 blocking 参数：locked() 检查 + async with 获取
        # 在单事件循环下无竞态（检查与获取之间无 await 点）
        if self._eval_lock.locked():
            logger.debug("ProactiveChatAgent: 评估已在进行中，跳过")
            return
        async with self._eval_lock:
            await self._evaluate_and_send_inner()

    async def _evaluate_and_send_inner(self) -> None:
        """执行一次完整的评估-生成-投递流程。"""
        # 1. 频率控制预检（快速跳过免打扰时段）
        if self._evaluator.is_quiet_hours():
            logger.debug("ProactiveChatAgent: 免打扰时段，跳过评估")
            return

        # 1.5 无活跃渠道时不触发（用户从未在任一渠道说过话，避免凭空搭话）
        if not await self._has_active_channel():
            logger.debug("ProactiveChatAgent: 无活跃渠道记录，跳过评估")
            return

        # 2. 构建信号采集上下文
        recent_messages = await self._get_recent_messages()
        # 2.5 刷新延续后退状态（用户已回复则重置无回复计数）
        self._refresh_follow_backoff(recent_messages)
        ctx = SignalContext(
            user_id=self._user_id,
            config=self._config,
            state=self._state,
            storage_manager=self._storage,
            config_manager=self._config_manager,
            scheduler_agent=self._scheduler_agent,
            memory_store=self._memory_store,
            recent_messages=recent_messages,
        )

        # 3. 收集所有信号
        signals = await self._signal_manager.collect_all(ctx)
        if not signals:
            logger.debug("ProactiveChatAgent: 本轮无信号")
            return

        # 4. 评估决策
        selected = self._evaluator.evaluate(signals, self._state)
        if selected is None:
            logger.debug("ProactiveChatAgent: 本轮无触发信号")
            return

        # 5. 构造系统指令（消息文本由 agent_loop 生成）
        instruction = self._generator.build_instruction(selected)
        if not instruction:
            logger.warning("ProactiveChatAgent: 触发指令为空")
            return

        # 6. 送入 SessionManager：以 system 指令触发一次完整 task
        await self._send_proactive_message(instruction, selected)

        # 7. 更新状态（消息是否真正发出由任务回投决定，此处按"已触发"计数）
        self._state.record_message(selected.signal_type)
        if selected.signal_type == SIGNAL_TYPE_CONVERSATION_FOLLOW:
            # 延续消息已发出：累计无回复次数并按最小间隔指数后退
            #（连续 3 次无回复后停止延续，直到用户回复重置）
            self._state.record_follow_sent(self._config.min_interval_minutes)
        await self._save_state()

        logger.info(
            "ProactiveChatAgent: 主动触发已提交 [%s] %s",
            selected.signal_type,
            selected.title,
        )

    # ── 消息投递 ──────────────────────────────────────────────────

    async def _send_proactive_message(
        self,
        instruction: str,
        signal: ProactiveSignal,
    ) -> None:
        """把系统指令送入 SessionManager，由 agent_loop 生成消息并投递。

        ``instruction`` 是「系统给 agent 的指令」（message_type="proactive_message"），
        上下文层以 role="system" 注入（见 ``ContextManager._build_user_input_message``）。
        消息文本由 agent_loop 用人设生成，作为任务结果经 ChannelService
        （``_on_task_completed``）回投到来源渠道；Web 端由 WebSocket 实时推送，
        因此这里不再自行调用 NotificationManager 投递（否则会多推一条"任务已提交"）。
        """
        # 经 Presence 解析推送目标（与定时任务推送同一套活跃渠道方案）
        target, _, _ = await self._resolve_push_target()

        message = ChannelMessage(
            channel_type=target,
            user_id=self._user_id,
            session_id="",  # 自动匹配活跃会话
            content=instruction,
            message_type="proactive_message",
            workspace_id=GENERAL_WORKSPACE_ID,
            metadata={
                "signal_type": signal.signal_type,
                "signal_title": signal.title,
            },
        )

        try:
            await self._session_manager.process_input(message)
        except Exception as e:
            logger.error("主动触发投递失败: %s", e)

    # ── 辅助方法 ──────────────────────────────────────────────────

    async def _has_active_channel(self) -> bool:
        """检查用户是否存在活跃渠道记录（判断是否允许触发主动聊天）。

        替代原先「扫描全部会话判断是否有历史」的实现：
        Presence 由真实用户消息更新（见 SessionManager._update_presence），
        只要用户在任一渠道（QQ/微信/web）说过话就会留下 current_channel / channel_last_seen，
        从未说过话的用户不会被凭空搭话。

        存储不可用时返回 True（不拦截，保持原有行为）。
        """
        if not self._storage:
            return True
        try:
            presence = await self._storage.get_presence(self._user_id)
        except Exception as e:
            logger.debug("检查活跃渠道失败: %s", e)
            return True
        if not presence:
            return False
        return bool(presence.get("current_channel") or presence.get("channel_last_seen"))

    async def _resolve_push_target(self) -> tuple[str, str | None, str | None]:
        """解析主动消息推送目标，返回 (渠道, 账号 ID, 平台发送者 ID)。

        与定时任务推送走同一套方案（SchedulerAgent._resolve_trigger_target 的 auto 分支）：
        消费 Presence 的活跃渠道链（当前活跃端 → 偏好渠道 → 24h 内最近活跃渠道），
        按用户最后一条消息所属渠道推送；解析不到时回退 web。
        """
        presence = await self._storage.get_presence(self._user_id) if self._storage else None
        channel, account_id, platform_sender_id = resolve_push_target(presence)
        return channel or "web", account_id, platform_sender_id

    async def _get_recent_messages(self, max_count: int = 20) -> list[dict[str, Any]]:
        """获取通用助手会话的最近消息（主动聊天的会话固定为 general）。

        直读 GENERAL_SESSION_ID，不再 list_sessions 全树扫描 + 按 last_active_at 排序。
        取 20 条生数据：落盘消息里每轮含 task_submitted 占位等非对话行，
        延续素材窗口（ConversationFollowProvider._RECENT_WINDOW）按可用行计数，
        需要多取一些原始行才够窗口用。
        """
        if not self._storage:
            return []
        try:
            messages = await self._storage.get_recent_messages(GENERAL_SESSION_ID, max_count)
            return messages or []
        except Exception as e:
            logger.debug("获取最近消息失败: %s", e)
            return []

    # ── 会话延续后退 ──────────────────────────────────────────────

    def _refresh_follow_backoff(self, recent_messages: list[dict[str, Any]]) -> None:
        """根据最近消息刷新会话延续的后退状态（每轮评估前调用）。

        判定：最后一条真实用户消息晚于最后一条主动消息 → 用户已回复，
        重置无回复计数；否则保持当前计数（继续等待指数后退或维持停止态）。
        主动消息落盘时 role=user 但 message_type="proactive_message"，
        定时触发等系统消息 message_type="scheduled_trigger"，均不算真实回复；
        旧数据无 message_type 字段时视为用户消息（向后兼容）。
        """
        if not recent_messages:
            return

        last_user_ts = ""
        last_proactive_ts = ""
        for msg in recent_messages:
            if msg.get("role") != "user":
                continue
            msg_type = msg.get("message_type")
            if msg_type == "proactive_message":
                last_proactive_ts = msg.get("ts", "") or last_proactive_ts
            elif msg_type != "scheduled_trigger":
                last_user_ts = msg.get("ts", "") or last_user_ts

        if last_user_ts and (not last_proactive_ts or last_user_ts > last_proactive_ts):
            if self._state.follow_unanswered_count or self._state.follow_next_allowed_at:
                logger.debug("ProactiveChatAgent: 用户已回复，重置延续后退状态")
            self._state.reset_follow_backoff()

    # ── 状态持久化 ────────────────────────────────────────────────

    async def _load_state(self) -> None:
        """从存储加载状态。"""
        if not self._storage:
            return
        try:
            data = await self._storage.get_state("proactive", "state")
            if data:
                self._state = ProactiveState.from_dict(data)
                logger.debug("ProactiveChatAgent state loaded")
        except Exception as e:
            logger.debug("Failed to load proactive state: %s", e)

    async def _save_state(self) -> None:
        """持久化状态到存储。"""
        if not self._storage:
            return
        try:
            await self._storage.save_state("proactive", "state", self._state.to_dict())
        except Exception as e:
            logger.debug("Failed to save proactive state: %s", e)
