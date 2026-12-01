"""Tests for platform-aware tool filtering."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from crescent.capability.tool.platform_utils import (
    PLATFORM_ALL,
    PLATFORM_LINUX,
    PLATFORM_MACOS,
    PLATFORM_WINDOWS,
    get_current_platform,
    get_system_info_summary,
    is_platform_supported,
)
from crescent.capability.tool.tool_filter import ToolFilter
from crescent.capability.tool.tool_registry import ToolRegistry
from crescent.models.tool import ToolMeta


# ── get_current_platform ──────────────────────────────────────────


class TestGetCurrentPlatform:
    """get_current_platform 返回正确的平台标识。"""

    @patch("platform.system", return_value="Windows")
    def test_windows(self, _):
        assert get_current_platform() == PLATFORM_WINDOWS

    @patch("platform.system", return_value="Darwin")
    def test_macos(self, _):
        assert get_current_platform() == PLATFORM_MACOS

    @patch("platform.system", return_value="Linux")
    def test_linux(self, _):
        assert get_current_platform() == PLATFORM_LINUX

    @patch("platform.system", return_value="FreeBSD")
    def test_freebsd_defaults_to_linux(self, _):
        """FreeBSD 归为 linux 类别。"""
        assert get_current_platform() == PLATFORM_LINUX


# ── is_platform_supported ─────────────────────────────────────────


class TestIsPlatformSupported:
    """is_platform_supported 正确判断平台兼容性。"""

    def test_empty_list_is_supported(self):
        assert is_platform_supported([]) is True

    def test_all_means_all_platforms(self):
        assert is_platform_supported([PLATFORM_ALL]) is True

    @patch("crescent.capability.tool.platform_utils.get_current_platform", return_value=PLATFORM_WINDOWS)
    def test_windows_in_list(self, _):
        assert is_platform_supported([PLATFORM_WINDOWS, PLATFORM_LINUX]) is True

    @patch("crescent.capability.tool.platform_utils.get_current_platform", return_value=PLATFORM_WINDOWS)
    def test_windows_not_in_list(self, _):
        assert is_platform_supported([PLATFORM_LINUX, PLATFORM_MACOS]) is False

    @patch("crescent.capability.tool.platform_utils.get_current_platform", return_value=PLATFORM_MACOS)
    def test_macos_in_list(self, _):
        assert is_platform_supported([PLATFORM_MACOS]) is True

    @patch("crescent.capability.tool.platform_utils.get_current_platform", return_value=PLATFORM_LINUX)
    def test_linux_only(self, _):
        assert is_platform_supported([PLATFORM_LINUX]) is True
        assert is_platform_supported([PLATFORM_WINDOWS]) is False


# ── get_system_info_summary ───────────────────────────────────────


class TestGetSystemInfoSummary:
    """get_system_info_summary 返回非空系统信息。"""

    def test_returns_nonempty_string(self):
        info = get_system_info_summary()
        assert isinstance(info, str)
        assert len(info) > 0

    def test_contains_os_info(self):
        info = get_system_info_summary()
        assert "操作系统" in info

    def test_contains_python_info(self):
        info = get_system_info_summary()
        assert "Python" in info

    def test_contains_shell_info(self):
        info = get_system_info_summary()
        assert "Shell" in info


# ── ToolFilter 平台过滤 ──────────────────────────────────────────


def _make_tool(name: str, is_core: bool = False, supported_platforms: list[str] | None = None) -> MagicMock:
    """创建 mock BaseTool 对象。"""
    tool = MagicMock()
    tool.name = name
    tool.enabled = True
    tool.is_core = is_core
    tool.category = "general"
    tool.keywords = []
    tool.meta = ToolMeta(
        name=name,
        is_core=is_core,
        supported_platforms=supported_platforms or [PLATFORM_ALL],
    )
    return tool


class TestToolFilterPlatform:
    """ToolFilter 正确应用平台过滤。"""

    def _make_filter(self, tools: list) -> ToolFilter:
        registry = ToolRegistry()
        for tool in tools:
            registry.register(tool)
        return ToolFilter(registry)

    @patch("crescent.capability.tool.platform_utils.get_current_platform", return_value=PLATFORM_WINDOWS)
    def test_core_tool_filtered_by_platform(self, _):
        """Windows-only core tool 在 Linux 上被过滤。"""
        win_tool = _make_tool("win_tool", is_core=True, supported_platforms=[PLATFORM_WINDOWS])
        linux_tool = _make_tool("linux_tool", is_core=True, supported_platforms=[PLATFORM_LINUX])
        
        filter_ = self._make_filter([win_tool, linux_tool])
        
        # 在 Windows 上
        with patch("crescent.capability.tool.platform_utils.get_current_platform", return_value=PLATFORM_WINDOWS):
            result = filter_.filter(None, "")
            names = [t.name for t in result]
            assert "win_tool" in names
            assert "linux_tool" not in names

    @patch("crescent.capability.tool.platform_utils.get_current_platform", return_value=PLATFORM_LINUX)
    def test_core_tool_filtered_on_linux(self, _):
        """在 Linux 上，Windows-only 工具被过滤。"""
        win_tool = _make_tool("win_tool", is_core=True, supported_platforms=[PLATFORM_WINDOWS])
        linux_tool = _make_tool("linux_tool", is_core=True, supported_platforms=[PLATFORM_LINUX])
        
        filter_ = self._make_filter([win_tool, linux_tool])
        
        with patch("crescent.capability.tool.platform_utils.get_current_platform", return_value=PLATFORM_LINUX):
            result = filter_.filter(None, "")
            names = [t.name for t in result]
            assert "win_tool" not in names
            assert "linux_tool" in names

    def test_all_platform_tool_included(self):
        """all 平台工具始终包含。"""
        all_tool = _make_tool("all_tool", is_core=True, supported_platforms=[PLATFORM_ALL])
        filter_ = self._make_filter([all_tool])
        result = filter_.filter(None, "")
        assert len(result) == 1
        assert result[0].name == "all_tool"

    def test_default_platform_is_all(self):
        """默认 supported_platforms 是 ['all']。"""
        default_tool = _make_tool("default_tool", is_core=True)
        filter_ = self._make_filter([default_tool])
        result = filter_.filter(None, "")
        assert len(result) == 1

    @patch("crescent.capability.tool.platform_utils.get_current_platform", return_value=PLATFORM_WINDOWS)
    def test_intent_matching_filters_by_platform(self, _):
        """意图匹配也受平台过滤影响。"""
        win_keyword_tool = _make_tool("win_kw", supported_platforms=[PLATFORM_WINDOWS])
        win_keyword_tool.keywords = ["windows", "powershell"]
        win_keyword_tool.is_core = False

        linux_keyword_tool = _make_tool("linux_kw", supported_platforms=[PLATFORM_LINUX])
        linux_keyword_tool.keywords = ["linux", "bash"]
        linux_keyword_tool.is_core = False

        filter_ = self._make_filter([win_keyword_tool, linux_keyword_tool])
        
        with patch("crescent.capability.tool.platform_utils.get_current_platform", return_value=PLATFORM_WINDOWS):
            result = filter_.filter(None, "windows powershell command")
            names = [t.name for t in result]
            assert "win_kw" in names
            assert "linux_kw" not in names

    @patch("crescent.capability.tool.platform_utils.get_current_platform", return_value=PLATFORM_WINDOWS)
    def test_get_unsupported_tools_info(self, _):
        """get_unsupported_tools_info 返回被过滤工具信息。"""
        win_tool = _make_tool("win_tool", supported_platforms=[PLATFORM_WINDOWS])
        linux_tool = _make_tool("linux_tool", supported_platforms=[PLATFORM_LINUX])
        
        filter_ = self._make_filter([win_tool, linux_tool])
        
        with patch("crescent.capability.tool.platform_utils.get_current_platform", return_value=PLATFORM_WINDOWS):
            unsupported = filter_.get_unsupported_tools_info()
            unsupported_names = [t["name"] for t in unsupported]
            assert "linux_tool" in unsupported_names
            assert "win_tool" not in unsupported_names


# ── ToolMeta supported_platforms 字段 ─────────────────────────────


class TestToolMetaSupportedPlatforms:
    """ToolMeta.supported_platforms 字段正确工作。"""

    def test_default_is_all(self):
        meta = ToolMeta()
        assert meta.supported_platforms == [PLATFORM_ALL]

    def test_custom_platforms(self):
        meta = ToolMeta(supported_platforms=[PLATFORM_WINDOWS, PLATFORM_LINUX])
        assert meta.supported_platforms == [PLATFORM_WINDOWS, PLATFORM_LINUX]

    def test_single_platform(self):
        meta = ToolMeta(supported_platforms=[PLATFORM_MACOS])
        assert meta.supported_platforms == [PLATFORM_MACOS]
