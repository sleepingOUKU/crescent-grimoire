"""
capability 层测试 — ToolManager, ToolFilter, SkillManager, SkillMatcher.

测试范围: 能力层核心功能
依赖: unittest.mock (Mock 依赖), tempfile
"""

import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.capability.skill.skill_matcher import SkillMatcher
from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.capability.tool.tool_filter import ToolFilter
from crescent.capability.tool.tool_manager import ToolManager
from crescent.models.skill import SkillMeta
from crescent.models.tool import ToolCallResult, ToolMeta


class _StubTool(BaseTool):
    def __init__(self, name, description="", category="general", keywords=None,
                 is_core=False, param_schema=None):
        self._meta = ToolMeta(
            name=name,
            description=description,
            category=category,
            keywords=keywords or [],
            param_schema=param_schema or {},
            is_core=is_core,
        )

    @property
    def meta(self) -> ToolMeta:
        return self._meta

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        return ToolCallResult(success=True, result="stub result")


# ── Fixtures ──


@pytest.fixture
def skills_dir():
    """创建临时 skills 目录。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        skills_path = Path(tmpdir) / "skills"
        skills_path.mkdir()

        file_manager_dir = skills_path / "file-manager"
        file_manager_dir.mkdir()
        skill1 = """---
name: file-manager
title: 文件管理
version: 1.0.0
tags: [file, manage, read, write]
trigger_types: [user_command]
---

# 文件管理 Skill

## 适用场景
帮助用户进行文件操作，包括读取、写入、编辑文件。

## 执行步骤
1. 理解用户的文件操作需求
2. 使用 file_read / file_write 工具
3. 返回操作结果
"""
        (file_manager_dir / "SKILL.md").write_text(skill1, encoding="utf-8")

        web_search_dir = skills_path / "web-search"
        web_search_dir.mkdir()
        skill2 = """---
name: web-search
title: 网页搜索
version: 1.0.0
tags: [web, search, internet]
trigger_types: [user_command]
---

# 网页搜索 Skill

## 适用场景
帮助用户搜索网页信息。

## 执行步骤
1. 提取搜索关键词
2. 使用 web_search 工具
3. 整理搜索结果
"""
        (web_search_dir / "SKILL.md").write_text(skill2, encoding="utf-8")

        yield skills_path


@pytest.fixture
def tool_manager():
    """创建 ToolManager 实例 (带 Mock 依赖)。"""
    registry = MagicMock()
    filter_obj = MagicMock()
    event_bus = AsyncMock()
    storage = MagicMock()
    image_storage = MagicMock()

    manager = ToolManager(
        tool_registry=registry,
        tool_filter=filter_obj,
        event_bus=event_bus,
        data_dir="/tmp/test",
        storage_manager=storage,
        image_storage=image_storage,
    )
    return manager


@pytest.fixture
def skill_matcher(skills_dir):
    """创建 SkillMatcher 实例。"""
    from crescent.capability.skill.skill_index import SkillIndex
    from crescent.capability.skill.skill_manager import SkillManager

    manager = SkillManager([str(skills_dir)], AsyncMock())
    discovered = manager.discover()
    index = SkillIndex()
    index.build(discovered)

    matcher = SkillMatcher(index)
    return matcher


# ── ToolManager 测试 ──


class TestToolManager:
    """ToolManager 测试用例。"""

    def test_register_builtin_tools(self, tool_manager):
        """测试注册内置工具。"""
        tool_manager.register_builtin_tools()
        # 验证 register 被调用 (通过 registry)
        assert tool_manager._registry.register.called

    def test_filter_tools_with_skill(self, tool_manager):
        """测试基于 Skill 过滤工具。"""
        skill = SkillMeta(
                name="file_manager",
                tags=["file"],
                required_tools=["file_read", "file_write"],
            )

        tool_manager._filter.filter.return_value = [
            _StubTool(name="file_read", description="..."),
            _StubTool(name="file_write", description="..."),
        ]

        filtered = tool_manager.filter_tools(skill, "读取文件")
        assert len(filtered) == 2
        tool_manager._filter.filter.assert_called_once()

    def test_filter_tools_without_skill(self, tool_manager):
        """测试无 Skill 时过滤工具 (返回核心工具)。"""
        tool_manager._filter.filter.return_value = [
            _StubTool(name="file_read", description="...", is_core=True),
            _StubTool(name="file_write", description="...", is_core=True),
        ]

        filtered = tool_manager.filter_tools(None, "帮我写入文件")
        # 应该返回核心工具
        assert len(filtered) >= 0
        tool_manager._filter.filter.assert_called_once()

    def test_get_schemas(self, tool_manager):
        """测试获取工具 Schema。"""
        tool_names = ["file_read", "file_write"]
        tool_manager._registry.get_by_names.return_value = [
            _StubTool(name="file_read", description="...", param_schema={"type": "object"}),
            _StubTool(name="file_write", description="...", param_schema={"type": "object"}),
        ]

        schemas = tool_manager.get_schemas(tool_names)
        assert len(schemas) == 2
        assert schemas[0]["function"]["name"] == "file_read"
        tool_manager._registry.get_by_names.assert_called_once_with(tool_names)

    def test_format_tools_for_prompt(self, tool_manager):
        """测试格式化工具说明为 Prompt 文本。"""
        tool_names = ["file_read", "command_executor"]
        tool_manager._registry.get_by_names.return_value = [
            _StubTool(
                name="file_read",
                description="读取文件内容",
                param_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "文件路径"},
                    },
                    "required": ["path"],
                },
            ),
            _StubTool(
                name="command_executor",
                description="执行命令",
                param_schema={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": "命令"},
                    },
                    "required": ["command"],
                },
            ),
        ]

        prompt_text = tool_manager.format_tools_for_prompt(tool_names)
        assert "file_read" in prompt_text
        assert "command_executor" in prompt_text
        assert "读取文件内容" in prompt_text

    @pytest.mark.asyncio
    async def test_execute_tool(self, tool_manager):
        """测试执行工具。"""
        tool = _StubTool(name="test_tool", description="...", is_core=False)
        tool_manager._registry.get.return_value = tool

        result = await tool_manager.execute("test_tool", {"param": "value"}, "")
        assert result.success is True
        assert result.result == "stub result"


# ── ToolFilter 测试 ──


class TestToolFilter:
    """ToolFilter 测试用例。"""

    def test_filter_core_tools(self):
        """测试过滤核心工具。"""
        from crescent.capability.tool.tool_registry import ToolRegistry

        registry = ToolRegistry()
        # 注册核心工具
        registry.register(
            _StubTool(name="file_read", description="...", category="file", is_core=True)
        )
        registry.register(
            _StubTool(name="command_executor", description="...", category="command", is_core=True)
        )
        registry.register(
            _StubTool(name="web_search", description="...", category="web", is_core=False)
        )

        filter_obj = ToolFilter(registry)
        filtered = filter_obj.filter(None, "帮我搜索")  # No skill

        # 核心工具应该始终包含
        core_names = [t.name for t in filtered if t.is_core]
        assert "file_read" in core_names
        assert "command_executor" in core_names

    def test_filter_by_skill_required_tools(self):
        """测试基于 Skill.required_tools 过滤。"""
        from crescent.capability.tool.tool_registry import ToolRegistry

        registry = ToolRegistry()
        registry.register(
            _StubTool(name="file_read", description="...", category="file", is_core=True)
        )
        registry.register(
            _StubTool(name="web_search", description="...", category="web", is_core=False)
        )

        skill = SkillMeta(
                name="file_skill",
                tags=[],
                required_tools=["file_read"],
            )

        filter_obj = ToolFilter(registry)
        filtered = filter_obj.filter(skill, "读取文件")

        assert len(filtered) >= 1
        assert filtered[0].name == "file_read"

    def test_filter_by_intent_category(self):
        """测试基于意图类别过滤。"""
        from crescent.capability.tool.tool_registry import ToolRegistry

        registry = ToolRegistry()
        registry.register(
            _StubTool(name="file_read", description="...", category="file", is_core=True)
        )
        registry.register(
            _StubTool(name="music_player", description="...", category="media", is_core=False)
        )

        filter_obj = ToolFilter(registry)
        # "播放音乐" 应该匹配 media 类别
        filtered = filter_obj.filter(None, "播放音乐")

        # file_read (core) should be included
        # music_player (category match) should be included
        names = [t.name for t in filtered]
        assert "file_read" in names

    def test_get_visible_tool_names_sorted_and_excluded(self):
        """全量可见工具名：含非 core 工具、按名称排序、门控剔除生效。"""
        from crescent.capability.tool.tool_registry import ToolRegistry

        registry = ToolRegistry()
        for name in ("web_search", "command_executor", "data_query", "file_read"):
            registry.register(_StubTool(name=name, description="..."))

        filter_obj = ToolFilter(registry)
        names = filter_obj.get_visible_tool_names({"data_query"})

        # 非 core 工具同样可见（native 一次性下发全量）；按名称排序
        assert names == ["command_executor", "file_read", "web_search"]
        # 不传剔除集合时不剔除
        assert filter_obj.get_visible_tool_names() == [
            "command_executor",
            "data_query",
            "file_read",
            "web_search",
        ]


# ── SkillMatcher 测试 ──


class TestSkillMatcher:
    """SkillMatcher 测试用例。"""

    def test_exact_match(self, skill_matcher):
        """精确匹配：输入包含 Skill 名（`_exact_match`，confidence=1.0）。

        注意实现的匹配口径：按 `skill.name` / `applicable_tasks` 的**英文原文**做子串
        匹配，不做中文分词，故中文「文件管理」匹配不上。旧断言用 `if skill:` 包住，
        在恒无匹配时等于什么都没测。
        """
        skill, confidence = skill_matcher.find("帮我运行 file-manager 技能")

        assert skill is not None
        assert skill.name == "file-manager"
        assert confidence == 1.0

    def test_tag_match(self, skill_matcher):
        """标签匹配：输入分词与 `skill.tags` 重叠 ≥2（confidence = 0.8 × 重叠比例）。"""
        skill, confidence = skill_matcher.find("please search web")

        assert skill is not None
        assert skill.name == "web-search"
        # tags = {web, search, internet}，命中 web / search 两个
        assert confidence == pytest.approx(0.8 * 2 / 3)

    def test_no_match(self, skill_matcher):
        """无匹配：名称与 tags 都不重叠 → (None, 0.0)。"""
        skill, confidence = skill_matcher.find("asdfghjkl 随机无意义文字")

        assert skill is None
        assert confidence == 0.0

    def test_match_with_multiple_skills(self, skills_dir):
        """测试多个 Skill 的匹配。"""
        # 添加第三个 Skill
        skill3 = """---
name: code-review
title: 代码审查
version: 1.0.0
tags: [code, review, programming]
trigger_types: [user_command]
---

# 代码审查 Skill
"""
        code_review_dir = skills_dir / "code-review"
        code_review_dir.mkdir()
        (code_review_dir / "SKILL.md").write_text(skill3, encoding="utf-8")

        from crescent.capability.skill.skill_index import SkillIndex
        from crescent.capability.skill.skill_manager import SkillManager

        manager = SkillManager([str(skills_dir)], AsyncMock())
        discovered = manager.discover()
        index = SkillIndex()
        index.build(discovered)

        matcher = SkillMatcher(index)

        assert len(index.get_all()) == 3
        # tags = {code, review, programming}，命中 review / code 两个
        skill, confidence = matcher.find("please review code")
        assert skill is not None
        assert skill.name == "code-review"
        assert confidence == pytest.approx(0.8 * 2 / 3)


# ── SkillManager 测试 ──


class TestSkillManager:
    """SkillManager 测试用例。"""

    @pytest.mark.asyncio
    async def test_discover_skills(self, skills_dir):
        """测试发现 Skill 文件。"""
        from crescent.capability.skill.skill_manager import SkillManager

        manager = SkillManager([str(skills_dir)], AsyncMock())
        discovered = manager.discover()

        assert len(discovered) == 2  # file-manager, web-search

    def test_get_skill_content(self, skills_dir):
        """测试加载 Skill 内容。"""
        from crescent.capability.skill.skill_manager import SkillManager

        manager = SkillManager([str(skills_dir)], AsyncMock())
        manager.discover()

        content = manager.get_skill_content("file-manager")
        assert content is not None
        assert "文件管理" in content

    def test_get_nonexistent_skill(self, skills_dir):
        """测试加载不存在的 Skill。"""
        from crescent.capability.skill.skill_manager import SkillManager

        manager = SkillManager([str(skills_dir)], AsyncMock())
        manager.discover()

        content = manager.get_skill_content("nonexistent")
        assert content == ""


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
