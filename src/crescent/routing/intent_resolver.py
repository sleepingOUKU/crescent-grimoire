"""IntentResolver — 意图解析与路由。

两阶段架构:
  阶段一: 意图分类（规则引擎 + LLM 回退）
  阶段二: 干预目标定位（仅 intervention 触发，三级定位）

所有用户输入的分流枢纽，回答两个问题:
  1. 这条消息要做什么？
  2. 如果是对任务的干预/操作，目标是哪个任务（运行中或排队中）？

会话级多任务队列扩展（docs/其他文档/会话级任务串行与多任务队列设计.md §4）:
  解析时同时注入运行中 + 排队中双清单；LLM 一次调用返回
  action/target_task_id/task_description/reply。

设计文档: docs/设计文档/路由与会话管理.md §2
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from crescent.models.intent import IntentResult, IntentType, RunningTaskSummary, WaitingTaskSummary

if TYPE_CHECKING:
    from crescent.core.llm_engine import LLMEngine

logger = logging.getLogger(__name__)

# 意图字符串 -> IntentType 映射（_classify_by_llm 复用）
_INTENT_MAP: dict[str, IntentType] = {
    "chat": IntentType.CHAT,
    "new_task": IntentType.NEW_TASK,
    "intervention": IntentType.INTERVENTION,
    "modify_queued": IntentType.MODIFY_QUEUED,
    "cancel_queued": IntentType.CANCEL_QUEUED,
    "query_status": IntentType.QUERY_STATUS,
}

# 状态查询类关键词（命中且存在运行中/排队中任务时直接 QUERY_STATUS，免 LLM）
_STATUS_QUERY_KEYWORDS = [
    "在做什么",
    "在干什么",
    "在忙什么",
    "做什么呢",
    "进度",
    "任务状态",
    "还有哪些任务",
    "还有几个任务",
    "排队情况",
]


class IntentResolver:
    """意图解析器。

    职责:
        1. 意图分类（chat / new_task / intervention）
        2. 干预目标定位（哪个运行中的任务）
        3. 置信度评估（是否需要用户确认）

    不负责: 创建任务、执行任务、匹配 Skill、过滤 Tool。

    调用链路:
        SessionManager.process_input(ChannelMessage)
        -> IntentResolver.resolve(user_input, running_tasks)
        -> IntentResult
    """

    def __init__(
        self,
        llm_engine: LLMEngine | None = None,
        config: dict | None = None,
    ) -> None:
        self._llm = llm_engine
        self._config = config or {}

    # -- 主入口 --

    async def resolve(
        self,
        user_input: str,
        running_tasks: list[RunningTaskSummary],
        session_context: dict | None = None,
        waiting_tasks: list[WaitingTaskSummary] | None = None,
    ) -> IntentResult:
        """解析用户输入的意图。

        两阶段:
          1. 意图分类（规则优先，LLM 回退）
          2. 若干预意图 -> 干预目标定位（三级: 规则 -> LLM -> 询问用户）

        Args:
            user_input: 用户输入文本。
            running_tasks: 当前运行中的任务列表。
            session_context: 会话上下文（session_id 等）。
            waiting_tasks: 本会话排队中的任务列表（多任务队列设计 §4.1）。

        Returns:
            IntentResult 包含意图类型、置信度、目标等。
        """
        waiting = waiting_tasks or []
        message_type = (session_context or {}).get("message_type", "user_text")
        # 渠道注入：Web 端实时推送 + 发送栏禁用，状态查询由前端状态栏承担，
        # 不再识别 query_status 意图（IM 端无流式仍保留）
        channel_type = (session_context or {}).get("channel_type", "")
        logger.debug(
            "[IntentResolver] 开始解析: input=%.60s, message_type=%s, channel=%s, "
            "running=%d, waiting=%d",
            user_input[:60],
            message_type,
            channel_type or "-",
            len(running_tasks),
            len(waiting),
        )
        # 注：scheduled_trigger 已在 SessionManager 短路，此处仅处理用户文本

        result = self._classify_by_rules(user_input, running_tasks, waiting, channel_type)
        if result is None:
            logger.debug("[IntentResolver] 规则分类未命中，回退到 LLM 分类")
            result = await self._classify_by_llm(
                user_input, running_tasks, waiting, channel_type
            )
        else:
            logger.debug(
                "[IntentResolver] 规则分类命中: intent=%s, confidence=%.2f",
                result.intent.value,
                result.confidence,
            )

        if result.intent == IntentType.INTERVENTION and not result.target_task_id:
            logger.debug("[IntentResolver] 干预意图但无目标，启动目标定位")
            result = await self._resolve_target(user_input, running_tasks)

        logger.info(
            "[IntentResolver] 意图解析完成: intent=%s, confidence=%.2f, target=%s",
            result.intent.value,
            result.confidence,
            result.target_task_id or "-",
        )
        return result

    # -- 阶段一: 意图分类 --

    def _classify_by_rules(
        self,
        user_input: str,
        running_tasks: list[RunningTaskSummary],
        waiting_tasks: list[WaitingTaskSummary] | None = None,
        channel_type: str = "",
    ) -> IntentResult | None:
        """规则引擎分类（瞬时）。

        按优先级执行规则:
        1. 状态查询关键词（且存在运行中/排队中任务，Web 渠道除外）→ QUERY_STATUS
        2. 干预关键词 → INTERVENTION（存在排队任务时交 LLM 判定目标）
        3. 存在排队任务且非干预 → None（交 LLM 判定是否为 modify/cancel_queued）
        4. 其余输入 → CHAT（chat/new_task 已统一走 TaskAgent 入口，无需区分）

        Web 渠道不识别状态查询（channel_type == "web" 跳过规则 1）:
        前端实时推送 + 任务执行中发送栏禁用，状态信息由前端状态栏承担。
        """
        waiting = waiting_tasks or []
        config = self._config
        # P2-6: 干预关键词单层读取（旧键名从未存在过，移除嵌套重复键 config.get）
        intervention_keywords = config.get(
            "intervention_keywords",
            ["停止", "停一下", "取消", "别用", "换个方式"],
        )

        # 1. 状态查询关键词（仅当存在运行中/排队中任务时才有意义；Web 渠道跳过）
        if channel_type != "web" and (running_tasks or waiting) and any(
            kw in user_input for kw in _STATUS_QUERY_KEYWORDS
        ):
            return IntentResult(intent=IntentType.QUERY_STATUS, confidence=0.9)

        if any(kw in user_input for kw in intervention_keywords):
            # 存在排队任务时，目标可能是运行中或排队中任务，交 LLM 判定
            if waiting:
                return None
            if running_tasks:
                return IntentResult(intent=IntentType.INTERVENTION, confidence=0.85)

        # 存在排队任务且未命中干预关键词：可能是对排队任务的修改/删除，交 LLM 判定
        if waiting:
            return None

        # chat/new_task 均统一走 TaskAgent 入口，规则层不再区分（原任务触发关键词已移除）
        return IntentResult(intent=IntentType.CHAT, confidence=0.9, chat_content=user_input)

    async def _classify_by_llm(
        self,
        user_input: str,
        running_tasks: list[RunningTaskSummary],
        waiting_tasks: list[WaitingTaskSummary] | None = None,
        channel_type: str = "",
    ) -> IntentResult:
        """LLM 回退分类（仅规则无法判定时触发）。

        一次调用合并“意图分类 + 目标定位 + 回复生成”，返回格式（多任务队列设计 §4.3）:
            {"action", "confidence", "target_task_id", "task_description", "reply"}

        Web 渠道（channel_type == "web"）在 action 列表中排除 query_status。
        """
        waiting = waiting_tasks or []
        if self._llm is None or not self._llm.is_available():
            return IntentResult(intent=IntentType.CHAT, confidence=0.5, chat_content=user_input)

        try:
            tasks_hint = ""
            if running_tasks:
                task_lines = [f"- {t.task_id}: {t.description}" for t in running_tasks]
                tasks_hint = "\n【运行中的任务】:\n" + "\n".join(task_lines)
            if waiting:
                wait_lines = [
                    f"- {w.task_id}（第 {w.position} 位）: {w.description}" for w in waiting
                ]
                tasks_hint += "\n【排队中的任务】:\n" + "\n".join(wait_lines)

            actions = [
                "- chat: 闲聊对话",
                "- new_task: 用户下达了新任务",
                "- intervention: 对【运行中】任务的干预（调整执行方式或取消）",
                "- modify_queued: 修改【排队中】任务的描述",
                "- cancel_queued: 删除【排队中】任务",
            ]
            if channel_type != "web":
                actions.append("- query_status: 查询当前运行/排队的任务状态")
            reply_requirement = (
                "query_status/modify_queued/cancel_queued 时 reply 必须填写自然语言回复。"
                if channel_type != "web"
                else "modify_queued/cancel_queued 时 reply 必须填写自然语言回复。"
            )
            prompt = (
                "你是任务路由器，请判断用户输入应执行的动作。\n"
                "可选 action:\n"
                + "\n".join(actions)
                + f"\n{tasks_hint}\n"
                "请只返回 JSON: {\"action\": \"...\", \"confidence\": 0.0-1.0, "
                "\"target_task_id\": \"目标任务ID或空\", "
                "\"task_description\": \"new_task 的任务描述或 modify_queued 的修改后描述\", "
                "\"reply\": \"直接回复用户的消息文本\"}\n"
                f"要求: target_task_id 只能从上述任务清单中选择；{reply_requirement}\n"
                f"用户输入: {user_input}"
            )
            result = await self._llm.classify(prompt, purpose="intent")
            # 兼容旧格式（intent 字段）
            action_str = str(result.get("action") or result.get("intent") or "chat")
            confidence = float(result.get("confidence", 0.5))
            # P2-13: 低于置信度阈值回落 CHAT（阈值读配置，默认 0.7）
            threshold = float(self._config.get("llm_confidence_threshold", 0.7))
            if confidence < threshold:
                action_str = "chat"
                logger.info(
                    "LLM 意图分类置信度 %.2f 低于阈值 %.2f，回落 CHAT",
                    confidence,
                    threshold,
                )
            intent = _INTENT_MAP.get(action_str, IntentType.CHAT)
            logger.info(
                "LLM 意图分类结果: action=%s, confidence=%.2f, target=%s",
                intent.value,
                confidence,
                result.get("target_task_id") or "-",
            )

            reply = str(result.get("reply") or "").strip()
            target_task_id = str(result.get("target_task_id") or "").strip() or None
            llm_description = str(result.get("task_description") or "").strip()

            kwargs: dict[str, Any] = {"intent": intent, "confidence": confidence}
            if intent == IntentType.CHAT:
                kwargs["chat_content"] = user_input
            elif intent == IntentType.NEW_TASK:
                kwargs["task_description"] = llm_description or user_input
            elif intent == IntentType.INTERVENTION:
                kwargs["target_task_id"] = target_task_id
            elif intent == IntentType.MODIFY_QUEUED:
                kwargs["target_task_id"] = target_task_id
                kwargs["task_description"] = llm_description or user_input
                kwargs["metadata"] = {"reply": reply}
            elif intent == IntentType.CANCEL_QUEUED:
                kwargs["target_task_id"] = target_task_id
                kwargs["metadata"] = {"reply": reply}
            elif intent == IntentType.QUERY_STATUS:
                kwargs["metadata"] = {"reply": reply}
            return IntentResult(**kwargs)
        except Exception as e:
            logger.warning("LLM 意图分类失败，使用默认值: %s", e)
            return IntentResult(intent=IntentType.CHAT, confidence=0.5, chat_content=user_input)

    # -- 阶段二: 干预目标定位 --

    async def _resolve_target(
        self,
        user_input: str,
        running_tasks: list[RunningTaskSummary],
    ) -> IntentResult:
        """干预目标三级定位。

        Level 1: 规则匹配（任务 ID / 描述关键词 / 近期操作）
        Level 2: LLM 推理（confidence >= 0.8 采用）
        Level 3: 询问用户（need_confirm = True）
        """
        target_id = self._rule_match_target(user_input, running_tasks)
        if target_id:
            logger.info("干预目标规则匹配: task_id=%s", target_id)
            return IntentResult(
                intent=IntentType.INTERVENTION, confidence=0.9, target_task_id=target_id
            )

        llm_result = await self._llm_infer_target(user_input, running_tasks)
        # P2-13: 目标置信度阈值读配置（默认 0.8）
        target_threshold = float(self._config.get("target_confidence_threshold", 0.8))
        if llm_result and llm_result.get("confidence", 0) >= target_threshold:
            logger.info(
                "干预目标 LLM 推理: task_id=%s, confidence=%.2f",
                llm_result.get("target_task_id"),
                llm_result.get("confidence", 0),
            )
            return IntentResult(
                intent=IntentType.INTERVENTION,
                confidence=llm_result["confidence"],
                target_task_id=llm_result.get("target_task_id"),
            )

        logger.debug("干预目标无法确定，询问用户")
        return IntentResult(
            intent=IntentType.INTERVENTION,
            confidence=0.3,
            need_confirm=True,
            metadata={"candidates": [asdict(t) for t in running_tasks]},
        )

    def _rule_match_target(
        self,
        user_input: str,
        tasks: list[RunningTaskSummary],
    ) -> str | None:
        """Level 1: 规则匹配干预目标。"""
        if len(tasks) == 1:
            return tasks[0].task_id

        for task in tasks:
            if task.task_id in user_input:
                return task.task_id

        for task in tasks:
            keywords = task.description.split()[:3]
            if any(kw in user_input for kw in keywords if len(kw) > 2):
                return task.task_id

        return None

    async def _llm_infer_target(
        self,
        user_input: str,
        tasks: list[RunningTaskSummary],
    ) -> dict:
        """Level 2: LLM 推理干预目标。"""
        if self._llm is None or not self._llm.is_available():
            return {"confidence": 0.0, "target_task_id": None}

        try:
            task_lines = "\n".join(
                f"{i + 1}. ID={t.task_id}, 描述: {t.description}" for i, t in enumerate(tasks)
            )
            prompt = (
                f"用户正在干预某个运行中的任务。请判断用户指的是哪个任务。"
                f'请返回 JSON 格式: {{"target_task_id": "任务ID", "confidence": 0.0-1.0}}\n'
                f"运行中的任务:\n{task_lines}\n"
                f"用户输入: {user_input}"
            )
            result = await self._llm.classify(prompt, purpose="intent")
            return {
                "target_task_id": result.get("target_task_id"),
                "confidence": float(result.get("confidence", 0.0)),
            }
        except Exception as e:
            logger.warning("LLM 推理干预目标失败: %s", e)
            return {"confidence": 0.0, "target_task_id": None}
