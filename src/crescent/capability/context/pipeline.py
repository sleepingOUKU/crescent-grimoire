"""上下文管线 — 统一入口（ContextPipeline）。

设计文档: docs/审查与方案/上下文管线架构方案.md §3.1

与工具调用同构：

    ToolManager.execute()  ← 唯一入口，内部做权限/审批/blob 等共性处理
    ContextPipeline.assemble() ← 唯一入口，内部按模式解析策略

调用方（``TaskAgent`` / AgentLoop）**只持有 ContextPipeline**，不感知当前走的是
``task`` 还是 ``chat`` 方案——组装与压缩的差异全部由策略子类承载。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Callable

from crescent.capability.context.registry import ContextRegistry

if TYPE_CHECKING:
    from crescent.capability.context.base import BaseContextStrategy
    from crescent.models.context import AssembledContext
    from crescent.models.task import Task

logger = logging.getLogger(__name__)


class ContextPipeline:
    """模式解析 + 组装/压缩统一入口。"""

    def __init__(
        self,
        registry: ContextRegistry,
        *,
        default_mode: str = "task",
        mode_resolver: Callable[[Task], str | None] | None = None,
    ) -> None:
        """Args:
        registry: 已注册各模式策略的注册表。
        default_mode: 解析不到模式时的兜底模式。
        mode_resolver: 可选的外部解析器（如读工作区配置/会话快照）；返回
            ``None`` 表示「本次无法判定」，管线继续看任务元数据与默认模式。
            实现方自行吞掉存储异常，本管线也会兜底捕获。
        """
        self._registry = registry
        self._default_mode = default_mode
        self._mode_resolver = mode_resolver
        # 未注册模式只告警一次：chat 策略尚未落地时，IM 工作区每个任务都会命中
        # 回退路径，逐轮告警会淹没日志。
        self._warned_missing_modes: set[str] = set()

    # ── 只读属性 ────────────────────────────────────────────────

    @property
    def registry(self) -> ContextRegistry:
        return self._registry

    @property
    def default_mode(self) -> str:
        return self._default_mode

    # ── 解析 ────────────────────────────────────────────────────

    def resolve(self, task: Task) -> BaseContextStrategy:
        """取本轮应使用的策略（``compression_mode`` → 策略实例）。"""
        mode = self.mode_of(task)
        strategy = self._registry.get(mode)
        if strategy is not None:
            return strategy
        # 配了模式但策略没注册（拼写错误 / 插件未加载）→ 退回默认模式并告警
        fallback = self._registry.get(self._default_mode)
        if fallback is not None:
            if mode not in self._warned_missing_modes:
                self._warned_missing_modes.add(mode)
                logger.warning(
                    "[ContextPipeline] 模式 '%s' 未注册（task_id=%s），回退默认模式 '%s'",
                    mode,
                    getattr(task, "task_id", "?"),
                    self._default_mode,
                )
            return fallback
        raise KeyError(
            f"无可用上下文策略：请求 '{mode}'、默认 '{self._default_mode}' "
            f"均未注册（已注册：{self._registry.list_modes()}）"
        )

    def mode_of(self, task: Task) -> str:
        """判定当前任务所属模式（分辨率：外部解析器 → 任务元数据 → 默认）。

        只读不缓存：策略实例本身在注册表里复用，模式判定是廉价查表。
        """
        if self._mode_resolver is not None:
            try:
                resolved = self._mode_resolver(task)
            except Exception:
                logger.exception("[ContextPipeline] mode_resolver 失败，回退默认模式")
            else:
                if resolved:
                    return resolved
        metadata: Any = getattr(task, "metadata", None) or {}
        if isinstance(metadata, dict):
            meta_mode = metadata.get("compression_mode")
            if meta_mode:
                return str(meta_mode)
        return self._default_mode

    # ── 统一入口 ────────────────────────────────────────────────

    async def assemble(
        self,
        task: Task,
        interventions: list[str] | None = None,
    ) -> AssembledContext:
        """组装本轮上下文（含压缩检查与折叠后重建）。"""
        strategy = self.resolve(task)
        return await strategy.assemble(task, interventions=interventions)
