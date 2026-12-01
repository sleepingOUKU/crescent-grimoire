"""上下文策略注册表（ContextPipeline 的「注册表」）。

设计文档: docs/审查与方案/上下文管线架构方案.md §3

形态与工具侧的 ``ToolRegistry``（``src/crescent/capability/tool/tool_registry.py``）
一致，但本轮**只做模块级注册**：``strategies/__init__.py:register_strategies()``
返回全部内置策略，由 bootstrap 注册进本表。entry_points 发现留待插件系统定稿后再加。
"""

from __future__ import annotations

import logging

from crescent.capability.context.base import BaseContextStrategy

logger = logging.getLogger(__name__)


class ContextRegistry:
    """``compression_mode`` → ``BaseContextStrategy`` 的注册表。"""

    def __init__(self) -> None:
        self._strategies: dict[str, BaseContextStrategy] = {}

    # ── 注册 / 注销 ─────────────────────────────────────────────

    def register(self, strategy: BaseContextStrategy) -> None:
        """注册一个策略；同模式重复注册时后者覆盖前者（便于插件热替换）。"""
        mode = strategy.meta.mode
        if not mode:
            raise ValueError(f"策略 {type(strategy).__name__} 的 meta.mode 不能为空")
        if mode in self._strategies:
            logger.warning(
                "[ContextRegistry] 模式 '%s' 被 %s 覆盖（原实现 %s）",
                mode,
                type(strategy).__name__,
                type(self._strategies[mode]).__name__,
            )
        self._strategies[mode] = strategy

    def unregister(self, mode: str) -> bool:
        """注销一个模式，返回是否确实存在。"""
        return self._strategies.pop(mode, None) is not None

    # ── 查询 ────────────────────────────────────────────────────

    def get(self, mode: str) -> BaseContextStrategy | None:
        """按模式取策略；不存在返回 ``None``（由调用方决定回退或报错）。"""
        return self._strategies.get(mode)

    def list_modes(self) -> list[str]:
        """已注册模式名（排序，便于日志与断言稳定）。"""
        return sorted(self._strategies)

    def __contains__(self, mode: object) -> bool:
        return mode in self._strategies

    def __len__(self) -> int:
        return len(self._strategies)
