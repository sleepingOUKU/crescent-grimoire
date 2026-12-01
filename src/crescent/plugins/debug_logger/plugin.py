"""DebugLoggerPlugin — 调试日志插件。

用于验证插件系统的钩子映射是否正常工作。
在每个关键节点打印详细的日志信息，便于调试和追踪执行流程。

设计文档: docs/设计文档/能力层_技能工具与插件.md §3
"""

from __future__ import annotations

import logging
from datetime import datetime

from crescent.capability.extension.base_plugin import BasePlugin, HookContext

logger = logging.getLogger(__name__)


class DebugLoggerPlugin(BasePlugin):
    """调试日志插件 — 在每个钩子点打印详细日志。

    用途:
        - 验证插件系统是否正确加载和执行
        - 追踪 AgentLoop 的执行流程
        - 确认所有 7 个钩子点都被正确触发
        - 检查 HookContext 中的数据传递是否正常
    """

    name = "debug_logger"
    description = "在每个钩子点打印详细日志，用于验证插件系统和钩子映射"

    def __init__(self) -> None:
        self._hook_counts: dict[str, int] = {}
        self._start_time = datetime.now()
        logger.info("[%s] 插件实例已创建", self.name)

    def _log_hook(self, hook_name: str, ctx: HookContext) -> None:
        """统一的日志记录方法。"""
        # 统计调用次数
        self._hook_counts[hook_name] = self._hook_counts.get(hook_name, 0) + 1

        # 计算运行时间
        elapsed = (datetime.now() - self._start_time).total_seconds()

        # 构建日志信息
        log_parts = [
            f"[{self.name}.{hook_name}]",
            f"第 {self._hook_counts[hook_name]} 次调用",
            f"(运行 {elapsed:.2f}s)",
        ]

        if ctx.task_id:
            log_parts.append(f"task_id={ctx.task_id}")
        if ctx.loop_index is not None:
            log_parts.append(f"loop_index={ctx.loop_index}")
        if ctx.blocked:
            log_parts.append(f"BLOCKED: {ctx.block_reason}")
        if ctx.data:
            data_keys = list(ctx.data.keys())
            log_parts.append(f"data_keys={data_keys}")

        logger.info(" ".join(log_parts))

    async def on_loop_start(self, ctx: HookContext) -> HookContext:
        """循环开始前 — 初始化、干预预处理。"""
        self._log_hook("on_loop_start", ctx)
        return ctx

    async def on_llm_request(self, ctx: HookContext) -> HookContext:
        """LLM 调用前 — Prompt 审查、安全过滤。"""
        self._log_hook("on_llm_request", ctx)
        return ctx

    async def on_llm_response(self, ctx: HookContext) -> HookContext:
        """LLM 响应后 — 响应质量检查、敏感信息过滤。"""
        self._log_hook("on_llm_response", ctx)
        return ctx

    async def on_tool_call(self, ctx: HookContext) -> HookContext:
        """工具调用前 — 危险工具审批、参数校验。"""
        self._log_hook("on_tool_call", ctx)
        return ctx

    async def on_tool_result(self, ctx: HookContext) -> HookContext:
        """工具执行后 — 结果脱敏、格式化。"""
        self._log_hook("on_tool_result", ctx)
        return ctx

    async def on_loop_end(self, ctx: HookContext) -> HookContext:
        """循环结束时 — 进度通知、压缩触发。"""
        self._log_hook("on_loop_end", ctx)
        return ctx

    async def on_task_end(self, ctx: HookContext) -> HookContext:
        """任务完成时 — 结果通知、资源清理。"""
        self._log_hook("on_task_end", ctx)

        # 打印汇总统计
        total_calls = sum(self._hook_counts.values())
        elapsed = (datetime.now() - self._start_time).total_seconds()
        logger.info(
            f"[{self.name}.summary] "
            f"总调用次数: {total_calls}, "
            f"运行时间: {elapsed:.2f}s, "
            f"各钩子调用情况: {self._hook_counts}"
        )

        return ctx


def get_plugin_class() -> type[DebugLoggerPlugin]:
    """插件文件夹入口：返回调试日志插件类。

    PluginLoader 约定：插件目录下的 plugin.py 需导出 get_plugin_class()。
    """
    return DebugLoggerPlugin
