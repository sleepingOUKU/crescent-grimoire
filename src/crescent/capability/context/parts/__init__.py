"""ContextManager 拆分后的领域 Mixins（docs/审查与方案/未实现项重构方案.md E3）。

- persona_resolver.py  工作区/全局人设加载
- memory_formatter.py  用户/工作区记忆加载与相关性评分
- tool_assembler.py    稳定层/动态层工具解析

共享常量 DYNAMIC_TOOL_MAX_COUNT 定义于 context_manager.py，
mixin 采用方法体内延迟 import 以避免循环导入。
"""

from crescent.capability.context.parts.memory_formatter import MemoryFormatterMixin
from crescent.capability.context.parts.persona_resolver import PersonaResolverMixin
from crescent.capability.context.parts.tool_assembler import ToolAssemblerMixin

__all__ = [
    "MemoryFormatterMixin",
    "PersonaResolverMixin",
    "ToolAssemblerMixin",
]
