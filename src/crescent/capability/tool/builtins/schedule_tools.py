"""Schedule tool — schedule manager.

ScheduleManagerTool: CRUD operations on SchedulerAgent's scheduled tasks.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.models.constants import OWNER_USER_ID
from crescent.models.stop_signal import StopSignalCode
from crescent.models.tool import ToolCallResult, ToolMeta

if TYPE_CHECKING:
    from crescent.io.scheduler_agent import SchedulerAgent

logger = logging.getLogger(__name__)


def _format_time(iso_str: str | None) -> str:
    """将 ISO 8601 时间字符串转为可读格式，如 '2026-07-05 22:00 +08:00'。"""
    if not iso_str:
        return "N/A"
    try:
        dt = datetime.fromisoformat(iso_str)
        base = dt.strftime("%Y-%m-%d %H:%M")
        if dt.tzinfo is not None:
            offset = dt.strftime("%z")  # e.g. "+0800"
            if offset:
                # 插入冒号: "+0800" -> "+08:00"
                offset = offset[:3] + ":" + offset[3:]
                return f"{base} {offset}"
        return base
    except (ValueError, TypeError):
        return iso_str


# ═══════════════════════════════════════════════════════════════════
# ScheduleManagerTool
# ═══════════════════════════════════════════════════════════════════


class ScheduleManagerTool(BaseTool):
    """管理定时提醒任务（增删改查、启停、立即触发）。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="schedule_manager",
            capability_tags=["schedule"],
            description="管理定时提醒任务：创建、删除、更新、列表、启用/禁用、立即触发。",
            category="schedule",
            keywords=[
                "schedule",
                "timer",
                "remind",
                "cron",
                "定时",
                "提醒",
                "闹钟",
                "任务",
                "计划",
                "周期",
                "定时任务",
            ],
            param_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作类型",
                        "enum": ["add", "remove", "update", "list", "toggle", "trigger_now", "get"],
                    },
                    "name": {"type": "string", "description": "任务名称（add 时必填）"},
                    "task_type": {
                        "type": "string",
                        "description": "任务类型: once(单次) | recurring(周期)",
                        "enum": ["once", "recurring"],
                        "default": "recurring",
                    },
                    "instruction": {
                        "type": "string",
                        "description": "指导文本 — 触发时发送给 LLM 的指令内容（add 时建议填写）",
                    },
                    "cron_expression": {
                        "type": "string",
                        "description": "cron 表达式（recurring 类型必填，如 '0 8 * * *' = 每天 8:00）",  # noqa: E501
                    },
                    "run_at": {
                        "type": "string",
                        "description": "指定执行时间 ISO 8601（once 类型必填）",
                    },
                    "max_runs": {
                        "type": "integer",
                        "description": "最大执行次数 (0=无限)",
                        "default": 0,
                    },
                    "skill_name": {"type": "string", "description": "建议技能名称 (可选)"},
                    "schedule_id": {
                        "type": "string",
                        "description": "任务 ID（remove/update/toggle/get 时使用）",
                    },
                    "user_id": {
                        "type": "string",
                        "description": "目标用户 ID",
                        "default": "default",
                    },
                    "target_channel": {
                        "type": "string",
                        "description": "投递渠道: auto 自动选择（按最近活跃渠道），或指定渠道直推",
                        "enum": ["auto", "web", "qq", "wechat"],
                        "default": "auto",
                    },
                    "updates": {
                        "type": "object",
                        "description": "更新字段（update 时使用）",
                    },
                },
                "required": ["action"],
            },
            is_core=False,
            requires_confirmation=True,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        scheduler: SchedulerAgent | None = ctx.extras.get("scheduler_agent")
        if scheduler is None:
            return ToolCallResult(
                success=False,
                error="SchedulerAgent not available (not injected into ToolContext)",
            )

        action = params.get("action", "")
        handlers = {
            "add": self._add,
            "remove": self._remove,
            "update": self._update,
            "list": self._list,
            "toggle": self._toggle,
            "trigger_now": self._trigger_now,
            "get": self._get,
        }
        handler = handlers.get(action)
        if handler is None:
            return ToolCallResult(
                success=False,
                error=f"Unknown action '{action}'. Supported: {list(handlers.keys())}",
            )
        try:
            return await handler(params, scheduler)
        except Exception as e:
            logger.error("ScheduleManager %s failed: %s", action, e)
            return ToolCallResult(success=False, error=f"{action} failed: {e}")

    @staticmethod
    async def _add(params: dict, scheduler: Any) -> ToolCallResult:
        from crescent.models.schedule import ScheduledTask

        name = params.get("name", "")
        if not name:
            return ToolCallResult(success=False, error="name is required for add")

        task_type = params.get("task_type", "recurring")
        cron = params.get("cron_expression", "")
        run_at = params.get("run_at")

        # 根据类型验证必填字段
        if task_type == "recurring" and not cron:
            return ToolCallResult(
                success=False, error="cron_expression is required for recurring tasks"
            )
        if task_type == "once" and not run_at:
            return ToolCallResult(success=False, error="run_at is required for once tasks")

        # ── 去重检查：避免创建同名/同类型的定时任务 ──
        existing_tasks = scheduler.list_tasks()
        for t in existing_tasks:
            if t.name == name and t.task_type == task_type:
                type_label = {"once": "一次性", "recurring": "周期"}.get(task_type, task_type)
                dup_lines = [
                    f"⚠️ 同名{type_label}任务已存在，跳过创建（无需重复操作）:",
                    f"  ID: {t.schedule_id}",
                    f"  名称: {t.name}",
                    f"  类型: {type_label}",
                ]
                if t.cron_expression:
                    dup_lines.append(f"  Cron: {t.cron_expression}")
                if t.run_at:
                    dup_lines.append(f"  执行时间: {_format_time(t.run_at)}")
                dup_lines.append(f"  下次触发: {_format_time(t.next_run) or '计算中'}")
                dup_lines.append(f"  状态: {'✓ 启用' if t.enabled else '✗ 禁用'}")
                dup_lines.append("")
                dup_lines.append(
                    "该任务已存在且已保存，请勿再次创建。如需查看或修改，请使用 list/get/update 操作。"  # noqa: E501
                )
                return ToolCallResult(
                    success=True,
                    result="\n".join(dup_lines),
                    stop_signal=StopSignalCode.ALREADY_EXISTS,
                )

        task = ScheduledTask(
            name=name,
            task_type=task_type,
            instruction=params.get("instruction", ""),
            cron_expression=cron,
            run_at=run_at,
            max_runs=params.get("max_runs", 0),
            skill_name=params.get("skill_name", ""),
            user_id=params.get("user_id", OWNER_USER_ID),
            target_channel=params.get("target_channel", "auto"),
        )
        result = await scheduler.add_task(task)
        type_label = {"once": "一次性", "recurring": "周期"}.get(task_type, task_type)
        lines = [
            "定时任务创建成功:",
            f"  ID: {result.schedule_id}",
            f"  名称: {result.name}",
            f"  类型: {type_label}",
        ]
        if cron:
            lines.append(f"  Cron: {cron}")
        if run_at:
            lines.append(f"  执行时间: {_format_time(run_at)}")
        lines.append(f"  下次触发: {_format_time(result.next_run)}")
        lines.append("")
        lines.append(
            "提示: 任务已成功创建并保存，无需重复调用。如需查看或管理该任务，请使用 list 或 get 操作。"  # noqa: E501
        )
        return ToolCallResult(success=True, result="\n".join(lines))

    @staticmethod
    async def _remove(params: dict, scheduler: Any) -> ToolCallResult:
        task_id = params.get("schedule_id", "")
        if not task_id:
            return ToolCallResult(success=False, error="schedule_id is required for remove")
        ok = await scheduler.remove_task(task_id)
        if ok:
            return ToolCallResult(success=True, result=f"定时任务已删除: {task_id}")
        return ToolCallResult(success=False, error=f"定时任务不存在: {task_id}")

    @staticmethod
    async def _update(params: dict, scheduler: Any) -> ToolCallResult:
        task_id = params.get("schedule_id", "")
        updates = params.get("updates", {})
        if not task_id or not updates:
            return ToolCallResult(
                success=False, error="schedule_id and updates are required for update"
            )
        result = await scheduler.update_task(task_id, updates)
        if result:
            return ToolCallResult(success=True, result=f"定时任务已更新: {task_id}")
        return ToolCallResult(success=False, error=f"定时任务不存在: {task_id}")

    @staticmethod
    async def _list(params: dict, scheduler: Any) -> ToolCallResult:
        tasks = scheduler.list_tasks()
        if not tasks:
            return ToolCallResult(success=True, result="当前没有定时任务")

        lines = [f"定时任务列表 ({len(tasks)} 个):"]
        for t in tasks:
            status = "✓ 启用" if t.enabled else "✗ 禁用"
            lines.append(
                f"  [{status}] {t.name} | ID: {t.schedule_id}\n"
                f"         Cron: {t.cron_expression} | 下次: {_format_time(t.next_run)}\n"
                f"         触发次数: {t.trigger_count} | 错误: {t.last_error or '无'}"
            )
        return ToolCallResult(success=True, result="\n".join(lines))

    @staticmethod
    async def _toggle(params: dict, scheduler: Any) -> ToolCallResult:
        task_id = params.get("schedule_id", "")
        if not task_id:
            return ToolCallResult(success=False, error="schedule_id is required for toggle")
        result = await scheduler.toggle_task(task_id)
        if result:
            status = "启用" if result.enabled else "禁用"
            return ToolCallResult(success=True, result=f"定时任务已{status}: {result.name}")
        return ToolCallResult(success=False, error=f"定时任务不存在: {task_id}")

    @staticmethod
    async def _trigger_now(params: dict, scheduler: Any) -> ToolCallResult:
        task_id = params.get("schedule_id", "")
        if not task_id:
            return ToolCallResult(success=False, error="schedule_id is required for trigger_now")
        ok = await scheduler.trigger_now(task_id)
        if ok:
            return ToolCallResult(success=True, result=f"已立即触发定时任务: {task_id}")
        return ToolCallResult(success=False, error=f"定时任务不存在: {task_id}")

    @staticmethod
    async def _get(params: dict, scheduler: Any) -> ToolCallResult:
        task_id = params.get("schedule_id", "")
        if not task_id:
            return ToolCallResult(success=False, error="schedule_id is required for get")
        task = scheduler.get_task(task_id)
        if task is None:
            return ToolCallResult(success=False, error=f"定时任务不存在: {task_id}")

        lines = [
            "定时任务详情:",
            f"  ID: {task.schedule_id}",
            f"  名称: {task.name}",
            f"  Cron: {task.cron_expression}",
            f"  Skill: {task.skill_name or '无'}",
            f"  状态: {'启用' if task.enabled else '禁用'}",
            f"  用户: {task.user_id}",
            f"  渠道: {task.target_channel}",
            f"  上次触发: {_format_time(task.last_run) if task.last_run else '从未'}",
            f"  下次触发: {_format_time(task.next_run)}",
            f"  触发次数: {task.trigger_count}",
            f"  最后错误: {task.last_error or '无'}",
        ]
        return ToolCallResult(success=True, result="\n".join(lines))


