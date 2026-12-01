"""系统工具新增测试 — DesktopNotificationTool。"""

from __future__ import annotations

import platform
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from crescent.capability.tool.base import ToolContext
from crescent.capability.tool.builtins.system_tools import DesktopNotificationTool

# 标记：在 Windows 上需要 mock _notify_windows 才能触发回退路径
_IS_WINDOWS = __import__("platform").system() == "Windows"


class TestDesktopNotificationToolMeta:
    """DesktopNotificationTool 元数据测试。"""

    def test_meta_name(self):
        tool = DesktopNotificationTool()
        assert tool.meta.name == "desktop_notification"

    def test_meta_category(self):
        tool = DesktopNotificationTool()
        assert tool.meta.category == "system"

    def test_meta_keywords(self):
        tool = DesktopNotificationTool()
        keywords = tool.meta.keywords
        assert any("通知" in k for k in keywords)
        assert any("notify" in k for k in keywords)

    def test_meta_required_params(self):
        tool = DesktopNotificationTool()
        required = tool.meta.param_schema.get("required", [])
        assert "title" in required
        assert "message" in required

    def test_meta_not_core(self):
        tool = DesktopNotificationTool()
        assert tool.meta.is_core is False


class TestDesktopNotificationToolExecute:
    """DesktopNotificationTool 执行测试。"""

    @pytest.fixture
    def ctx(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            yield ToolContext(
                data_dir=Path(tmpdir),
                allowed_dirs=[Path(tmpdir)],
            )

    @contextmanager
    def _force_fallback(self, tool):
        system = platform.system()
        method = (
            "_notify_windows"
            if system == "Windows"
            else "_notify_macos"
            if system == "Darwin"
            else "_notify_linux"
        )
        with patch.object(tool, method, side_effect=Exception("skip")):
            yield

    def test_empty_params_returns_error(self, ctx):
        """空参数应返回错误。"""
        tool = DesktopNotificationTool()
        result = tool.execute({"title": "", "message": ""}, ctx)
        assert result.success is False
        assert "不能为空" in result.error

    def test_fallback_to_log_file(self, ctx):
        """无通知引擎时回退到日志文件。"""
        tool = DesktopNotificationTool()
        # Mock 平台通知方法使其抛出异常，强制触发回退
        if _IS_WINDOWS:
            with patch.object(tool, "_notify_windows", side_effect=Exception("skip")):
                result = tool.execute(
                    {"title": "测试标题", "message": "测试内容"}, ctx
                )
        else:
            result = tool.execute(
                {"title": "测试标题", "message": "测试内容"}, ctx
            )
        # 应成功回退到日志文件
        assert result.success is True
        assert "通知已记录" in result.result or "已发送" in result.result

    def test_log_file_created(self, ctx):
        """日志文件应被创建（强制回退路径）。"""
        tool = DesktopNotificationTool()
        with self._force_fallback(tool):
            tool.execute({"title": "T", "message": "M"}, ctx)
        log_path = ctx.data_dir / "notifications.log"
        # 在 mock 回退路径中，日志文件应被创建
        assert log_path.exists()
        content = log_path.read_text(encoding="utf-8")
        assert "T" in content
        assert "M" in content

    def test_log_file_appends(self, ctx):
        """日志应追加而非覆盖（强制回退路径）。"""
        tool = DesktopNotificationTool()
        with self._force_fallback(tool):
            tool.execute({"title": "标题A", "message": "内容A"}, ctx)
            tool.execute({"title": "标题B", "message": "内容B"}, ctx)
        log_path = ctx.data_dir / "notifications.log"
        content = log_path.read_text(encoding="utf-8")
        assert "标题A" in content
        assert "标题B" in content

    @patch("platform.system", return_value="Darwin")
    @patch("subprocess.run")
    def test_macos_notification(self, mock_run, mock_system, ctx):
        """macOS 通知测试。"""
        tool = DesktopNotificationTool()
        result = tool.execute(
            {"title": "Hello", "message": "World"}, ctx
        )
        assert result.success is True
        assert "macOS" in result.result

    @patch("platform.system", return_value="Linux")
    @patch("subprocess.run")
    def test_linux_notification(self, mock_run, mock_system, ctx):
        """Linux 通知测试。"""
        tool = DesktopNotificationTool()
        result = tool.execute(
            {"title": "Hello", "message": "World"}, ctx
        )
        assert result.success is True
        assert "Linux" in result.result

    def test_duration_default(self, ctx):
        """默认持续时长。"""
        tool = DesktopNotificationTool()
        result = tool.execute(
            {"title": "T", "message": "M"}, ctx
        )
        assert result.success is True
