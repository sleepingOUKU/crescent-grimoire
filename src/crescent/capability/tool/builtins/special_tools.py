"""Special tools — customer_input.

customer_input: Web 渠道专属的真实交互工具 — 通过 CustomerInputManager
挂起等待用户作答（仅 source=web 的任务可用，IM 渠道降级为提示直接提问）。

Note: WebSearchTool has been moved to web_tools.py with full implementation.
"""

from __future__ import annotations

import logging

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.core.observability_log import truncate_middle
from crescent.models.tool import ToolCallResult, ToolMeta

logger = logging.getLogger(__name__)

# 渠道门控降级提示（非 Web 渠道 / 组件缺失时返回，引导 LLM 改为直接提问）
_CUSTOMER_INPUT_UNSUPPORTED = (
    "当前渠道不支持交互式询问（customer_input 仅 Web 渠道可用）。"
    "请直接在最终回复中向用户提出你的问题并结束任务，等待用户下次消息回答。"
)


class CustomerInputTool(BaseTool):
    """向用户请求输入或确认信息（仅 Web 渠道）。

    执行时通过 CustomerInputManager 挂起等待，前端收到
    CUSTOMER_INPUT_NEEDED 事件后渲染交互卡片，用户作答后经
    REST API 回传唤醒本工具，将答案作为工具结果返回给 LLM。
    """

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="customer_input",
            capability_tags=["interaction"],
            description=(
                "向用户请求输入或确认信息，暂停执行等待用户回复（阻塞式，带超时兜底）。"
                "仅 Web 渠道支持；IM 等其他渠道不提供交互等待，"
                "请直接在最终回复中向用户提问并结束任务，等用户下一条消息再继续。"
            ),
            category="general",
            keywords=["input", "confirm", "用户", "确认", "询问", "question"],
            param_schema={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "向用户提出的问题"},
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选的选项列表",
                    },
                },
                "required": ["question"],
            },
            is_core=False,
            source="builtin",
            supported_channels=["web"],
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        question = params.get("question", "")

        # 参数校验
        if not question or not str(question).strip():
            logger.warning("CustomerInput called with empty question")
            return ToolCallResult(success=False, error="question is required and cannot be empty")

        question = str(question)
        options = [str(o) for o in (params.get("options") or [])]

        # ── 渠道门控：仅 meta.supported_channels 声明的渠道支持交互式等待 ──
        task_metadata = ctx.extras.get("task_metadata") or {}
        channels = self.meta.supported_channels
        source = task_metadata.get("source") or ""
        if "all" not in channels and source not in channels:
            logger.info(
                "CustomerInput rejected: source=%s (supported channels: %s)",
                source or "unknown",
                channels,
            )
            return ToolCallResult(success=False, error=_CUSTOMER_INPUT_UNSUPPORTED)

        input_mgr = ctx.extras.get("customer_input_manager")
        if input_mgr is None:
            logger.error("CustomerInput unavailable: customer_input_manager not injected")
            return ToolCallResult(success=False, error=_CUSTOMER_INPUT_UNSUPPORTED)

        event_bus = ctx.extras.get("event_bus")
        task_id = ctx.extras.get("task_id", "")
        session_id = ctx.extras.get("task_session_id", "")

        logger.info("CustomerInput called: %s | options: %d", question, len(options))

        # 先创建请求拿到 request_id，再发布事件（前端卡片需要 request_id 才能回传）
        request_id = input_mgr.create_request(question, options, task_id, session_id)

        if event_bus is not None:
            from crescent.core.event_bus import EventType

            await event_bus.publish(
                EventType.CUSTOMER_INPUT_NEEDED,
                {
                    "request_id": request_id,
                    "question": question,
                    "options": options,
                    "task_id": task_id,
                    "session_id": session_id,
                },
            )

        # 挂起等待用户作答（带超时）
        answered, answer = await input_mgr.wait(request_id)

        if event_bus is not None:
            from crescent.core.event_bus import EventType

            await event_bus.publish(
                EventType.CUSTOMER_INPUT_RESOLVED,
                {
                    "request_id": request_id,
                    "task_id": task_id,
                    "session_id": session_id,
                    "answered": answered,
                    "answer": answer if answered else "",
                },
            )

        if answered:
            return ToolCallResult(success=True, result=f"用户回答：{answer}")

        logger.warning(
            "CustomerInput timeout or unresolved: id=%s (%s)",
            request_id,
            truncate_middle(str(answer), 100),
        )
        return ToolCallResult(
            success=False,
            error=f"{answer}。请基于合理假设继续完成任务，或直接在回复中向用户提问并结束任务。",
        )
