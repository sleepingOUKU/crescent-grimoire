"""BasePlugin — AgentLoop 执行链中间件的基类。

Plugin 是被动触发的中间件，在 AgentLoop 的 7 个钩子点拦截、修改或增强执行行为。
所有钩子方法均为可选实现（默认透传），子类按需覆写。

设计文档: docs/设计文档/能力层_技能工具与插件.md §3
"""

from __future__ import annotations

import abc
from typing import Any

#: AgentLoop 全部可挂载钩子（顺序与前端钩子映射表一致）
HOOK_NAMES: tuple[str, ...] = (
    "on_loop_start",
    "on_llm_request",
    "on_llm_response",
    "on_tool_call",
    "on_tool_result",
    "on_loop_end",
    "on_task_end",
    "on_sub_agent_start",
    "on_sub_agent_end",
)


class HookContext:
    """在 Plugin 钩子间传递的上下文对象。

    Attributes:
        task_id: 当前任务 ID。
        loop_index: 当前 AgentLoop 轮次索引。
        data: 钩子相关数据（各钩子点含义不同）。
        blocked: 若设为 True，则阻断后续执行链（仅 on_tool_call 有效）。
        block_reason: 阻断原因说明。
    """

    def __init__(
        self,
        task_id: str = "",
        loop_index: int = 0,
        data: dict[str, Any] | None = None,
    ) -> None:
        self.task_id = task_id
        self.loop_index = loop_index
        self.data: dict[str, Any] = data or {}
        self.blocked: bool = False
        self.block_reason: str = ""


class BasePlugin(abc.ABC):
    """AgentLoop 中间件基类。

    子类须设置 name/description，并按需覆写 7 个钩子方法。
    所有钩子默认透传 ctx，不做任何修改。

    Attributes:
        name: 插件唯一名称（运行时注册键）。
        description: 插件说明。
        version: 插件版本（可选，供插件页展示）。
        source: 来源标签（builtin/user/plugin），由 PluginManager 在加载时写入。
        enabled: 运行时启停开关；False 时 PluginManager.fire() 跳过该插件。
    """

    name: str = ""
    description: str = ""
    version: str = "0.1.0"
    source: str = "plugin"
    enabled: bool = True

    async def on_loop_start(self, ctx: HookContext) -> HookContext:
        """循环开始前 — 初始化、干预预处理。"""
        return ctx

    async def on_llm_request(self, ctx: HookContext) -> HookContext:
        """LLM 调用前 — Prompt 审查、安全过滤。"""
        return ctx

    async def on_llm_response(self, ctx: HookContext) -> HookContext:
        """LLM 响应后 — 响应质量检查、敏感信息过滤。"""
        return ctx

    async def on_tool_call(self, ctx: HookContext) -> HookContext:
        """工具调用前 — 危险工具审批、参数校验。

        设置 ctx.blocked = True 可阻断工具执行。
        """
        return ctx

    async def on_tool_result(self, ctx: HookContext) -> HookContext:
        """工具执行后 — 结果脱敏、格式化。"""
        return ctx

    async def on_loop_end(self, ctx: HookContext) -> HookContext:
        """循环结束时 — 进度通知、压缩触发。"""
        return ctx

    async def on_task_end(self, ctx: HookContext) -> HookContext:
        """任务完成时 — 结果通知、资源清理。"""
        return ctx

    async def on_sub_agent_start(self, ctx: HookContext) -> HookContext:
        """子 Agent 启动前 — 审计、拦截。

        设置 ctx.blocked = True 可阻止子 Agent 执行。
        ctx.data 包含: sub_id, goal, depth, parent_task_id。
        """
        return ctx

    async def on_sub_agent_end(self, ctx: HookContext) -> HookContext:
        """子 Agent 完成后 — 审计、日志。

        ctx.data 包含: sub_id, goal, result (子任务执行结果 dict)。
        """
        return ctx


def implemented_hooks(plugin: BasePlugin) -> list[str]:
    """返回插件实际覆写的钩子名列表（不含基类默认实现）。"""
    hooks: list[str] = []
    for hook_name in HOOK_NAMES:
        method = getattr(type(plugin), hook_name, None)
        base_method = getattr(BasePlugin, hook_name, None)
        if method is not None and method is not base_method:
            hooks.append(hook_name)
    return hooks
