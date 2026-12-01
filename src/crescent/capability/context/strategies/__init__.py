"""内置上下文策略集合与模块级注册入口。

设计文档: docs/审查与方案/上下文管线架构方案.md §3

与工具侧 ``ToolRegistry`` 的模块级 ``register_tools()`` 对应：bootstrap 调
``register_strategies()`` 一次性装好所有内置模式。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from crescent.capability.context.strategies.chat import ChatContextStrategy
from crescent.capability.context.strategies.task import TaskContextStrategy

if TYPE_CHECKING:
    from crescent.capability.context.context_manager import ContextManager
    from crescent.capability.context.registry import ContextRegistry
    from crescent.core.llm_engine import LLMEngine
    from crescent.models.context import CompressionConfig
    from crescent.storage.storage_manager import StorageManager

__all__ = ["ChatContextStrategy", "TaskContextStrategy", "register_strategies"]


def register_strategies(
    registry: ContextRegistry,
    *,
    context_manager: ContextManager,
    llm_engine: LLMEngine,
    config: CompressionConfig | None = None,
    chat_config: CompressionConfig | None = None,
    storage_manager: StorageManager | None = None,
) -> list[str]:
    """把内置策略注册进注册表，返回已注册模式名列表。

    Args:
        config: task 模式参数（``compression.task.*`` 叠加 ``compression.*``），
            同时也是 ``ContextManager`` 用的那份（token 预算 / 触发线两模式共享）。
        chat_config: chat 模式参数（``compression.chat.*``，含 chat 专属九项）；
            缺省回退 ``config``。
    """
    strategies = [
        TaskContextStrategy(
            context_manager,
            llm_engine,
            config=config,
            storage_manager=storage_manager,
        ),
        ChatContextStrategy(
            context_manager,
            llm_engine,
            config=chat_config or config,
            storage_manager=storage_manager,
        ),
    ]
    for strategy in strategies:
        registry.register(strategy)
    return [strategy.meta.mode for strategy in strategies]
