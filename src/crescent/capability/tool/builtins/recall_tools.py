"""Recall tool — retrieve loop details on demand.

Provides LLM with the ability to look back at specific loop details
that have been compressed/folded into a fold record.

`task_id` 省略时回溯当前任务，显式传入时回溯任意历史任务。

设计文档: docs/设计文档/执行层.md §2
"""

from __future__ import annotations

import logging
from typing import Any

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.models.tool import ToolCallResult, ToolMeta

logger = logging.getLogger(__name__)


def _tool_dialect():
    """当前工具协议方言（回放内容展示渲染用，与生成侧同源决议）。"""
    from crescent.core.tool_dialects import DialectRegistry

    return DialectRegistry.get().resolve(None)


def _parse_range(range_str: str) -> tuple[int | None, int | None]:
    """解析轮次范围字符串。支持 '3' 或 '3-7' 格式。"""
    range_str = range_str.strip()
    if "-" in range_str:
        parts = range_str.split("-", 1)
        try:
            return int(parts[0].strip()), int(parts[1].strip())
        except ValueError:
            return None, None
    try:
        val = int(range_str)
        return val, val
    except ValueError:
        return None, None


class RecallTaskDetailTool(BaseTool):
    """回溯工具 — 查询任务指定轮次的详细执行记录（思考、工具调用、结果）。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="recall_task_detail",
            capability_tags=["data"],
            description=(
                "查询任务的详细执行记录（思考、工具调用、结果）。"
                "省略 task_id 时回溯当前任务，传入 task_id 时回溯历史任务。"
            ),
            category="context",
            keywords=["recall", "task", "detail", "loop", "回溯", "历史任务", "轮次", "查看"],
            param_schema={
                "type": "object",
                "properties": {
                    "task_id": {
                        "type": "string",
                        "description": "要查询的任务 ID；省略时使用当前任务",
                    },
                    "loop_range": {
                        "type": "string",
                        "description": "要查询的轮次范围，如 '3' 或 '3-7'（可选，默认全部）",
                    },
                },
                "required": [],
            },
            is_core=True,
            requires_confirmation=False,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        target_task_id = str(params.get("task_id") or "").strip()
        if not target_task_id:
            target_task_id = str(ctx.extras.get("task_id") or "")
        if not target_task_id:
            return ToolCallResult(
                success=False, error="task_id is required (and not available in context)"
            )

        loop_range = str(params.get("loop_range") or "").strip()
        start, end = _parse_range(loop_range) if loop_range else (None, None)
        if loop_range and start is None:
            return ToolCallResult(
                success=False, error=f"Invalid loop_range: '{loop_range}'. Use '3' or '3-7'."
            )

        storage = ctx.storage_manager
        if storage is None:
            return ToolCallResult(success=False, error="StorageManager not available")

        # 工具上下文按调用注入 workspace_id（tool_manager._run_tool，取自任务元数据）
        workspace_id = str(ctx.extras.get("workspace_id") or "")
        if not workspace_id:
            return ToolCallResult(
                success=False, error="workspace_id is not available in tool context"
            )

        try:
            events = await storage.read_task_events(target_task_id, workspace_id)
        except Exception as e:
            logger.debug("recall_task_detail: failed to read events for %s: %s", target_task_id, e)
            return ToolCallResult(success=False, error=f"Failed to read task events: {e}")

        if not events:
            return ToolCallResult(
                success=True,
                result=f"任务 {target_task_id} 没有执行记录（可能已被清理或 task_id 不正确）",
            )

        if start is not None and end is not None:
            matched = [e for e in events if start <= e.get("loop_index", -1) <= end]
        else:
            matched = events

        if not matched:
            return ToolCallResult(
                success=True,
                result=(
                    f"任务 {target_task_id} 未找到 Loop {start}-{end} 的记录"
                    f"（共 {len(events)} 条事件）"
                ),
            )

        lines = [f"## 任务 {target_task_id} 执行详情"]
        for event in matched:
            lines.append(f"\n## Loop {event.get('loop_index', '?')}")
            lines.extend(self._format_event(event))

        return ToolCallResult(success=True, result="\n".join(lines))

    @staticmethod
    def _format_event(event: dict[str, Any]) -> list[str]:
        """渲染单轮事件：摘要 + 思考 + 工具调用与结果。"""
        lines: list[str] = []

        summary = event.get("summary", "")
        if summary:
            lines.append(_tool_dialect().render_summary(summary))

        tool_name = event.get("tool_name", "")
        if tool_name:
            tool_result = event.get("tool_result", "")
            lines.append(f"<tool_name>{tool_name}</tool_name>")
            lines.append(f"<tool_result>{tool_result[:800]}</tool_result>")

        return lines
