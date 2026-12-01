"""Platform self-management tools — config, skills, memory, data export.

Allows LLM to inspect and modify its own configuration, manage skills,
search/delete memories, and export user data.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from crescent.capability.memory.visibility import resolve_workspace_user_memory_visible
from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.models.constants import OWNER_USER_ID
from crescent.models.memory import memory_is_active
from crescent.models.tool import ToolCallResult, ToolMeta

logger = logging.getLogger(__name__)

# ── 敏感配置键黑名单 ──────────────────────────────────────────────
# 这些字段在 get_config/export 时必须脱敏
SENSITIVE_CONFIG_KEYS: set[str] = {
    "llm.api_key",
    "llm.secret_key",
    "wechat.app_id",
    "wechat.app_secret",
    "qq.app_id",
    "qq.app_secret",
    "weather.api_key",
}


def _mask_sensitive_keys(data: dict, sensitive_keys: set[str]) -> dict:
    """递归脱敏配置字典中的敏感字段。"""
    masked = {}
    for key, value in data.items():
        if isinstance(value, dict):
            masked[key] = _mask_sensitive_keys(value, sensitive_keys)
        elif any(key == s or key.endswith(s.split(".")[-1]) for s in sensitive_keys):
            masked[key] = "***REDACTED***"
        else:
            masked[key] = value
    return masked


# ═══════════════════════════════════════════════════════════════════
# PlatformManagerTool
# ═══════════════════════════════════════════════════════════════════


class PlatformManagerTool(BaseTool):
    """平台自管理 — 配置读写、Skill 管理、数据导出。

    记忆操作已拆分至 memory_tools.py：读 = MemorySearchTool，增删改 = MemoryManagerTool。
    """

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="platform_manager",
            capability_tags=["system"],
            description=("管理平台自身：读写配置、启用/禁用 Skill、导出用户数据、查看平台状态。"),
            category="platform",
            keywords=[
                "config",
                "skill",
                "platform",
                "配置",
                "设置",
                "技能",
                "导出",
                "管理",
                "系统",
            ],
            param_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作类型",
                        "enum": [
                            "get_config",
                            "set_config",
                            "list_skills",
                            "enable_skill",
                            "disable_skill",
                            "export_data",
                            "platform_status",
                        ],
                    },
                    "key": {
                        "type": "string",
                        "description": "配置路径，如 'companion.bot_name'（get_config/set_config）",
                    },
                    "value": {
                        "description": "新配置值（set_config 时使用）",
                    },
                    "skill_name": {
                        "type": "string",
                        "description": "Skill 名称（enable_skill/disable_skill）",
                    },
                    "user_id": {
                        "type": "string",
                        "description": "用户 ID",
                        "default": "default",
                    },
                },
                "required": ["action"],
            },
            is_core=False,
            requires_confirmation=True,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        action = params.get("action", "")
        handlers = {
            "get_config": self._get_config,
            "set_config": self._set_config,
            "list_skills": self._list_skills,
            "enable_skill": self._enable_skill,
            "disable_skill": self._disable_skill,
            "export_data": self._export_data,
            "platform_status": self._platform_status,
        }
        handler = handlers.get(action)
        if handler is None:
            return ToolCallResult(
                success=False,
                error=f"Unknown action '{action}'. Supported: {list(handlers.keys())}",
            )
        try:
            return await handler(params, ctx)
        except Exception as e:
            logger.error("PlatformManager %s failed: %s", action, e)
            return ToolCallResult(success=False, error=f"{action} failed: {e}")

    # ── 配置操作 ────────────────────────────────────────────────

    @staticmethod
    async def _get_config(params: dict, ctx: ToolContext) -> ToolCallResult:
        config = ctx.extras.get("config_manager")
        if config is None:
            logger.warning("ConfigManager not available for get_config")
            return ToolCallResult(success=False, error="ConfigManager not available")

        key = params.get("key", "")
        if key:
            value = config.get(key)
            # 敏感字段脱敏
            if any(key == s or key.startswith(s + ".") for s in ["llm", "wechat", "qq", "weather"]):
                parts = key.split(".")
                if len(parts) >= 2 and parts[-1] in ("api_key", "secret_key", "app_secret"):
                    value = "***REDACTED***"
            return ToolCallResult(
                success=True,
                result=f"配置 {key} = {json.dumps(value, ensure_ascii=False)}",
            )

        # 返回完整配置（脱敏）
        data = config.get_all()
        masked_data = _mask_sensitive_keys(data, SENSITIVE_CONFIG_KEYS)
        logger.info("Full config retrieved by platform_manager")
        return ToolCallResult(
            success=True,
            result=f"当前配置:\n{json.dumps(masked_data, ensure_ascii=False, indent=2)}",
        )

    @staticmethod
    async def _set_config(params: dict, ctx: ToolContext) -> ToolCallResult:
        config = ctx.extras.get("config_manager")
        if config is None:
            return ToolCallResult(success=False, error="ConfigManager not available")

        key = params.get("key", "")
        value = params.get("value")
        if not key or value is None:
            return ToolCallResult(success=False, error="key and value are required for set_config")

        old_value = config.get(key)
        config.set(key, value)
        config.save()
        logger.info(
            "Config updated: %s = %s",
            key,
            "***" if any(k in key for k in ["api_key", "secret_key"]) else str(value)[:50],
        )
        return ToolCallResult(
            success=True,
            result=f"配置已更新: {key}\n  旧值: {json.dumps(old_value, ensure_ascii=False)}\n  新值: {json.dumps(value, ensure_ascii=False)}",  # noqa: E501
        )

    # ── Skill 操作 ──────────────────────────────────────────────

    @staticmethod
    async def _list_skills(params: dict, ctx: ToolContext) -> ToolCallResult:
        skill_mgr = ctx.extras.get("skill_manager")
        if skill_mgr is None:
            return ToolCallResult(success=False, error="SkillManager not available")

        skills = skill_mgr.get_all_skills()
        if not skills:
            return ToolCallResult(success=True, result="当前没有已加载的 Skill")

        lines = [f"已加载 Skill ({len(skills)} 个):"]
        for s in skills:
            status = "✓" if s.enabled else "✗"
            tools = ", ".join(s.required_tools) if s.required_tools else "无"
            lines.append(
                f"  [{status}] {s.name} (v{s.version})\n"
                f"      标签: {', '.join(s.tags)}\n"
                f"      触发: {', '.join(s.trigger_types)} | 工具: {tools}"
            )
        return ToolCallResult(success=True, result="\n".join(lines))

    @staticmethod
    async def _enable_skill(params: dict, ctx: ToolContext) -> ToolCallResult:
        skill_mgr = ctx.extras.get("skill_manager")
        if skill_mgr is None:
            return ToolCallResult(success=False, error="SkillManager not available")

        name = params.get("skill_name", "")
        if not name:
            return ToolCallResult(success=False, error="skill_name is required")

        skill = skill_mgr.get_skill(name)
        if skill is None:
            return ToolCallResult(success=False, error=f"Skill not found: {name}")

        skill_mgr.enable_skill(name)
        return ToolCallResult(success=True, result=f"Skill 已启用: {name}")

    @staticmethod
    async def _disable_skill(params: dict, ctx: ToolContext) -> ToolCallResult:
        skill_mgr = ctx.extras.get("skill_manager")
        if skill_mgr is None:
            return ToolCallResult(success=False, error="SkillManager not available")

        name = params.get("skill_name", "")
        if not name:
            return ToolCallResult(success=False, error="skill_name is required")

        skill = skill_mgr.get_skill(name)
        if skill is None:
            return ToolCallResult(success=False, error=f"Skill not found: {name}")

        skill_mgr.disable_skill(name)
        return ToolCallResult(success=True, result=f"Skill 已禁用: {name}")

    # ── 数据导出 ────────────────────────────────────────────────

    @staticmethod
    async def _export_data(params: dict, ctx: ToolContext) -> ToolCallResult:
        storage = ctx.storage_manager
        if storage is None:
            return ToolCallResult(success=False, error="StorageManager not available")

        user_id = params.get("user_id", OWNER_USER_ID)
        export: dict[str, Any] = {"user_id": user_id}

        # 导出记忆（受工作区「用户级记忆可见性」约束，口径见配置说明.md §4.6）：
        # 本工作区不可见用户级记忆时只导出当前工作区级记忆，避免经由导出动作泄漏。
        workspace_id = str(ctx.extras.get("workspace_id") or "")
        user_memory_visible = await resolve_workspace_user_memory_visible(
            storage, workspace_id
        )
        export["memories_scope"] = "user" if user_memory_visible else "workspace"
        try:
            if user_memory_visible:
                entries = await storage.get_user_memory(user_id)
            else:
                entries = (
                    await storage.get_workspace_memory(workspace_id)
                    if workspace_id
                    else []
                )
            # 用统一口径判定活跃：`e.get("active", True)` 对已归档/已删除条目恒为 True（审查 P3）
            export["memories"] = [e for e in entries if memory_is_active(e)]
        except Exception:
            export["memories"] = []

        # 导出会话列表
        try:
            sessions = await storage.list_sessions(user_id)
            export["sessions"] = sessions[:20]
            export["session_count"] = len(sessions)
        except Exception:
            export["sessions"] = []
            export["session_count"] = 0

        # 导出任务列表
        try:
            tasks = await storage.list_tasks(user_id)
            export["tasks"] = [
                {"task_id": t.task_id, "status": t.status.value, "description": t.description[:50]}
                for t in tasks[:20]
            ]
            export["task_count"] = len(tasks)
        except Exception:
            export["tasks"] = []
            export["task_count"] = 0

        result = json.dumps(export, ensure_ascii=False, indent=2)
        if len(result) > 8000:
            result = result[:8000] + "\n... (truncated)"
        return ToolCallResult(success=True, result=f"用户数据导出 ({user_id}):\n{result}")

    # ── 平台状态 ────────────────────────────────────────────────

    @staticmethod
    async def _platform_status(params: dict, ctx: ToolContext) -> ToolCallResult:
        config = ctx.extras.get("config_manager")
        skill_mgr = ctx.extras.get("skill_manager")
        scheduler = ctx.extras.get("scheduler_agent")

        lines = ["Platform Status:"]
        if config:
            lines.append(
                f"  LLM: {config.get('llm.provider', '?')} / {config.get('llm.model', '?')}"
            )
            lines.append(f"  Web: {config.get('web.host', '?')}:{config.get('web.port', '?')}")

        if skill_mgr:
            skills = skill_mgr.get_all_skills()
            enabled = sum(1 for s in skills if s.enabled)
            lines.append(f"  Skills: {enabled}/{len(skills)} enabled")

        if scheduler:
            lines.append(f"  Scheduled tasks: {scheduler.task_count}")

        # 存储统计
        if ctx.storage_manager:
            try:
                stats = await ctx.storage_manager.get_storage_stats()
                for k, v in stats.items():
                    if "bytes" in k:
                        lines.append(f"  Storage {k}: {ctx.format_size(v)}")
                    else:
                        lines.append(f"  Storage {k}: {v}")
            except Exception:
                pass

        return ToolCallResult(success=True, result="\n".join(lines))
