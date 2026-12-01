"""Tool filter — filters tools based on skill + intent + platform."""

from __future__ import annotations

from crescent.capability.tool.base import BaseTool
from crescent.capability.tool.mcp_bridge import MCP_TOOL_SOURCE
from crescent.capability.tool.platform_utils import get_current_platform, is_platform_supported
from crescent.capability.tool.tool_registry import ToolRegistry
from crescent.models.skill import SkillMeta


class ToolFilter:
    """工具过滤器 — 按 Skill.required_tools + 意图 category + 平台兼容性过滤。

    过滤优先级:
      1. 平台兼容性过滤（不支持当前平台的工具直接排除）
      2. core=true 的工具（始终包含，前提是平台支持）
      3. Skill.required_tools 列表
      4. category 与意图匹配
      5. keywords 与输入重叠

    披露与执行分离：MCP 工具（``source="mcp"``）照常注册、照常可执行，但**不进入
    任何 LLM 可见集合**（native 全量下发 / 文本方言稳定层与动态层）。MCP 的
    schema 体量与运行期可变性不进 KV Cache 稳定前缀，LLM 通过三个常驻元工具
    （``mcp_servers`` / ``mcp_tools`` / ``mcp_call``）按需查询与调用。
    """

    def __init__(self, tool_registry: ToolRegistry) -> None:
        self._registry = tool_registry

    def filter(self, skill: SkillMeta | None, intent: str) -> list[BaseTool]:
        """返回过滤后的 5-10 个相关工具（已排除当前平台不支持的工具）。"""
        seen: set[str] = set()
        result: list[BaseTool] = []

        # 1. core tools (always included, if platform supported)
        for tool in self._get_core_tools():
            if tool.name not in seen:
                seen.add(tool.name)
                result.append(tool)

        # 2. Skill required tools
        if skill and skill.required_tools:
            for tool in self._get_skill_tools(skill):
                if tool.name not in seen:
                    seen.add(tool.name)
                    result.append(tool)

        # 3. Intent matching
        for tool in self._get_intent_tools(intent):
            if tool.name not in seen and len(result) < 10:
                seen.add(tool.name)
                result.append(tool)

        return result

    def _get_core_tools(self) -> list[BaseTool]:
        """始终包含的核心工具（仅返回当前平台支持的）。"""
        return [
            t
            for t in self._registry.get_all()
            if t.is_core and t.enabled and self._is_disclosable(t) and self._is_tool_supported(t)
        ]

    def _get_skill_tools(self, skill: SkillMeta) -> list[BaseTool]:
        """Skill 声明的 required_tools（仅返回当前平台支持的）。"""
        if not skill.required_tools:
            return []
        return [
            t
            for t in self._registry.get_by_names(skill.required_tools)
            if self._is_disclosable(t) and self._is_tool_supported(t)
        ]

    def _get_intent_tools(self, intent: str) -> list[BaseTool]:
        """意图 category 匹配的工具（仅返回当前平台支持的）。"""
        return self.get_intent_tools(intent, exclude_names=set(), max_count=5)

    def get_intent_tools(
        self,
        intent: str,
        exclude_names: set[str],
        max_count: int = 5,
    ) -> list[BaseTool]:
        """基于意图关键词匹配工具，排除已在稳定层/滑动窗口中的工具。

        Args:
            intent: 意图文本（用户消息或最近工具结果）。
            exclude_names: 需排除的工具名称集合。
            max_count: 最多返回的工具数量。
        """
        text = intent.lower()
        tokens = set(text.split())
        all_tools = self._registry.get_all()
        scored: list[tuple[int, BaseTool]] = []
        for tool in all_tools:
            if tool.is_core or tool.name in exclude_names:
                continue
            # 平台过滤：不支持当前平台的工具直接跳过
            if not self._is_tool_supported(tool):
                continue
            # 披露过滤：MCP 工具不进 LLM 可见集合（只能经 mcp_call 调用）
            if not self._is_disclosable(tool):
                continue
            score = 0
            tool_keywords_lower = {kw.lower() for kw in tool.keywords}
            overlap = tokens & tool_keywords_lower
            score += len(overlap)
            # 关键词整串子串命中（中文 split 切不出 token，退化为子串匹配）
            score += sum(1 for kw in tool_keywords_lower if kw and kw in text and kw not in overlap)
            # category 匹配（排除单字 token，防中文单字/单字母误命中）
            if tool.category and any(
                tok in tool.category.lower() for tok in tokens if len(tok) > 1
            ):
                score += 1
            if score > 0:
                scored.append((score, tool))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [t for _, t in scored[:max_count]]

    def get_visible_tool_names(self, exclude_names: set[str] | None = None) -> list[str]:
        """全量可见工具名（已启用 + 当前平台支持 + 可披露），按名称排序。

        供 native 方言一次性下发全部工具使用。排序保证同一工作区内列表跨轮/
        跨任务字节一致，使 API `tools` 段成为稳定的 KV Cache 前缀。

        MCP 工具不在此列：其集合随服务器启停/重连运行期变化，进 tools 段会让
        整个前缀（system + 会话历史）随之断裂；改由常驻元工具按需查询。

        Args:
            exclude_names: 门控剔除集合（工作区黑名单 ∪ 权限级别禁止集 ∪ 渠道不支持）。
        """
        excluded = exclude_names or set()
        return sorted(
            t.name
            for t in self._registry.get_all()
            if t.name not in excluded and self._is_disclosable(t) and self._is_tool_supported(t)
        )

    @staticmethod
    def _is_disclosable(tool: BaseTool) -> bool:
        """该工具是否可以出现在 LLM 可见的工具集合中。

        MCP 适配器（``source="mcp"``）为 False——模块化的 MCP 工具集合与
        KV Cache 稳定前缀不可兼得，故整体退出披露层，由元工具代其对外。
        """
        return tool.meta.source != MCP_TOOL_SOURCE

    @staticmethod
    def _is_tool_supported(tool: BaseTool) -> bool:
        """检查工具是否在当前平台上受支持。

        使用 ToolMeta.supported_platforms 字段判断。
        ["all"] 表示全平台支持，["windows", "macos", "linux"] 表示支持指定平台。
        """
        supported = tool.meta.supported_platforms
        return is_platform_supported(supported)

    def get_unsupported_tools_info(self) -> list[dict]:
        """获取因平台不兼容而被过滤的工具列表（用于调试/日志）。"""
        current = get_current_platform()
        unsupported = []
        for tool in self._registry.get_all():
            if not self._is_tool_supported(tool):
                unsupported.append(
                    {
                        "name": tool.name,
                        "supported_platforms": tool.meta.supported_platforms,
                        "current_platform": current,
                    }
                )
        return unsupported
