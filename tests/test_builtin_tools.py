"""Tests for builtin tool classes (BaseTool refactored architecture)."""

import logging
import os
import sys

import pytest

import crescent.capability.tool.builtins.web_tools as web_tools_mod
from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.capability.tool.builtins import (
    CommandExecutorTool,
    CustomerInputTool,
    DataQueryTool,
    FileDeleteTool,
    FileListTool,
    FileMoveTool,
    FileReadTool,
    FileRestoreTool,
    FileWriteTool,
    MemoryManagerTool,
    MemorySearchTool,
    RssReaderTool,
    SystemInfoTool,
    WebSearchTool,
)
from crescent.capability.tool.builtins.knowledge_tools import (
    KnowledgeCollectionTool,
    KnowledgeIngestTool,
)
from crescent.capability.tool.builtins.schedule_tools import ScheduleManagerTool
from crescent.capability.tool.builtins.search.base import SearchResponse, SearchResult
from crescent.capability.tool.tool_filter import ToolFilter
from crescent.capability.tool.tool_manager import ToolManager
from crescent.capability.tool.tool_registry import ToolRegistry
from crescent.core.event_bus import EventBus
from crescent.models.stop_signal import StopSignalCode
from crescent.models.tool import ToolCallResult


@pytest.fixture
def tmp_workspace(tmp_path):
    """Create a temporary workspace with data dir and allowed dir."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    return tmp_path, data_dir, work_dir


@pytest.fixture
def ctx(tmp_workspace) -> ToolContext:
    """Create ToolContext with sandboxed paths."""
    _, data_dir, work_dir = tmp_workspace
    return ToolContext(
        data_dir=data_dir,
        allowed_dirs=[work_dir],
    )


@pytest.fixture
def tool_manager(tmp_workspace) -> ToolManager:
    """Create ToolManager with builtin tools registered."""
    _, data_dir, work_dir = tmp_workspace
    registry = ToolRegistry()
    event_bus = EventBus()
    tf = ToolFilter(registry)
    tm = ToolManager(
        registry, tf, event_bus,
        data_dir=str(data_dir),
        allowed_dirs=[str(work_dir)],
    )
    tm.register_builtin_tools()
    return tm


# ── BaseTool + ToolContext ──────────────────────────────────────


class TestToolContext:
    def test_resolve_safe_path(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        result = ctx.resolve_safe_path(str(work_dir / "test.txt"))
        assert result == (work_dir / "test.txt").resolve()

    def test_resolve_outside_sandbox(self, ctx, tmp_path):
        with pytest.raises(PermissionError):
            ctx.resolve_safe_path(str(tmp_path / "outside.txt"))

    def test_format_size(self):
        assert ToolContext.format_size(512) == "512 B"
        assert "KB" in ToolContext.format_size(1500)
        assert "MB" in ToolContext.format_size(5 * 1024 * 1024)


class TestBaseToolInterface:
    def test_all_tools_are_basetool(self, tool_manager):
        """All registered tools are BaseTool instances."""
        for tool in tool_manager._registry.get_all():
            assert isinstance(tool, BaseTool)

    def test_meta_property(self):
        tool = FileReadTool()
        m = tool.meta
        assert m.name == "file_read"
        assert m.is_core is True
        assert m.category == "file"

    def test_proxy_properties(self):
        tool = FileReadTool()
        assert tool.name == "file_read"
        assert tool.is_core is True
        assert tool.category == "file"
        assert "read" in tool.keywords
        assert tool.description != ""
        assert tool.param_schema != {}


# ── File Tools ──────────────────────────────────────────────────


class TestFileReadTool:
    def test_read_file(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        (work_dir / "hello.txt").write_text("Hello World!")
        result = FileReadTool().execute({"path": str(work_dir / "hello.txt")}, ctx)
        assert result.success
        assert result.result == "Hello World!"

    def test_read_dedup_marks_unchanged(self, ctx, tmp_workspace):
        """同一文件未变更时重复全量读取 → 命中读取去重，stop_signal=UNCHANGED。"""
        _, _, work_dir = tmp_workspace
        p = work_dir / "stable.txt"
        p.write_text("stable content line")
        tool = FileReadTool()
        first = tool.execute({"path": str(p)}, ctx)
        assert first.success
        assert first.stop_signal is None
        second = tool.execute({"path": str(p)}, ctx)
        assert second.success
        assert "file_unchanged" in second.result
        assert second.stop_signal == StopSignalCode.UNCHANGED

    def test_read_with_max_lines(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        (work_dir / "lines.txt").write_text("\n".join(f"line {i}" for i in range(100)))
        result = FileReadTool().execute({"path": str(work_dir / "lines.txt"), "max_lines": 5}, ctx)
        assert result.success
        assert "truncated" in result.result

    def test_read_backward_from_known_line(self, ctx, tmp_workspace):
        """start_line=10, max_lines=2, direction=backward → 返回第 9、10 行"""
        _, _, work_dir = tmp_workspace
        lines = "\n".join(f"line {i}" for i in range(1, 21))  # line 1..line 20
        (work_dir / "back.txt").write_text(lines)
        result = FileReadTool().execute(
            {
                "path": str(work_dir / "back.txt"),
                "start_line": 10,
                "max_lines": 2,
                "direction": "backward",
            },
            ctx,
        )
        assert result.success
        assert "line 9" in result.result
        assert "line 10" in result.result
        assert "line 8" not in result.result
        assert "line 11" not in result.result

    def test_read_backward_from_end(self, ctx, tmp_workspace):
        """start_line=-1 表示末行，max_lines=3 → 最后 3 行"""
        _, _, work_dir = tmp_workspace
        lines = "\n".join(f"line {i}" for i in range(1, 11))  # 10 行
        (work_dir / "tail.txt").write_text(lines)
        result = FileReadTool().execute(
            {
                "path": str(work_dir / "tail.txt"),
                "start_line": -1,
                "max_lines": 3,
                "direction": "backward",
            },
            ctx,
        )
        assert result.success
        assert "line 8" in result.result
        assert "line 9" in result.result
        assert "line 10" in result.result
        assert "line 7" not in result.result

    def test_read_backward_exceeds_available(self, ctx, tmp_workspace):
        """max_lines 超过 start_line 时应截断到文件开头"""
        _, _, work_dir = tmp_workspace
        (work_dir / "short.txt").write_text("\n".join(f"L{i}" for i in range(1, 6)))  # 5 行
        result = FileReadTool().execute(
            {
                "path": str(work_dir / "short.txt"),
                "start_line": 3,
                "max_lines": 10,
                "direction": "backward",
            },
            ctx,
        )
        assert result.success
        assert "L1" in result.result
        assert "L2" in result.result
        assert "L3" in result.result

    def test_read_backward_rejects_end_line(self, ctx, tmp_workspace):
        """direction=backward 不允许同时传 end_line"""
        _, _, work_dir = tmp_workspace
        (work_dir / "f.txt").write_text("a\nb\nc")
        result = FileReadTool().execute(
            {
                "path": str(work_dir / "f.txt"),
                "start_line": 3,
                "max_lines": 1,
                "direction": "backward",
                "end_line": 1,
            },
            ctx,
        )
        assert not result.success
        assert "end_line" in result.error

    def test_read_invalid_direction(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        (work_dir / "x.txt").write_text("a")
        result = FileReadTool().execute(
            {"path": str(work_dir / "x.txt"), "direction": "sideways"},
            ctx,
        )
        assert not result.success
        assert "direction" in result.error

    def test_read_invalid_start_line(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        (work_dir / "x.txt").write_text("a\nb")
        result = FileReadTool().execute(
            {"path": str(work_dir / "x.txt"), "start_line": -5},
            ctx,
        )
        assert not result.success
        assert "start_line" in result.error

    def test_read_nonexistent(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        result = FileReadTool().execute({"path": str(work_dir / "nope.txt")}, ctx)
        assert not result.success

    def test_read_outside_sandbox(self, ctx, tmp_path):
        (tmp_path / "secret.txt").write_text("secret")
        result = FileReadTool().execute({"path": str(tmp_path / "secret.txt")}, ctx)
        assert not result.success
        assert "outside" in result.error.lower() or "permission" in result.error.lower()


class TestFileWriteTool:
    def test_write_new_file(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        target = work_dir / "new.txt"
        result = FileWriteTool().execute({"path": str(target), "content": "test"}, ctx)
        assert result.success
        assert target.read_text() == "test"

    def test_write_append(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        target = work_dir / "append.txt"
        target.write_text("first\n")
        FileWriteTool().execute({"path": str(target), "content": "second\n", "append": True}, ctx)
        assert target.read_text() == "first\nsecond\n"

    def test_write_creates_dirs(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        target = work_dir / "sub" / "dir" / "file.txt"
        result = FileWriteTool().execute({"path": str(target), "content": "deep"}, ctx)
        assert result.success
        assert target.read_text() == "deep"


class TestFileListTool:
    def test_list_directory(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        (work_dir / "a.txt").write_text("a")
        (work_dir / "b.py").write_text("b")
        (work_dir / "subdir").mkdir()
        result = FileListTool().execute({"path": str(work_dir)}, ctx)
        assert result.success
        assert "a.txt" in result.result
        assert "subdir/" in result.result

    def test_list_with_pattern(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        (work_dir / "a.py").write_text("a")
        (work_dir / "b.txt").write_text("b")
        result = FileListTool().execute({"path": str(work_dir), "pattern": "*.py"}, ctx)
        assert result.success
        assert "a.py" in result.result
        assert "b.txt" not in result.result

    def test_list_recursive_glob(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        sub = work_dir / "pkg"
        sub.mkdir()
        (sub / "mod.py").write_text("m")
        result = FileListTool().execute({"path": str(work_dir), "pattern": "**/*.py"}, ctx)
        assert result.success
        assert "mod.py" in result.result

    def test_list_include_mtime(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        (work_dir / "a.txt").write_text("a")
        result = FileListTool().execute({"path": str(work_dir), "include_mtime": True}, ctx)
        assert result.success
        assert "modified" in result.result


class TestFileDeleteTool:
    def test_delete_file(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        target = work_dir / "del.txt"
        target.write_text("x")
        result = FileDeleteTool().execute({"path": str(target)}, ctx)
        assert result.success
        assert not target.exists()

    def test_delete_nonexistent(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        result = FileDeleteTool().execute({"path": str(work_dir / "nope")}, ctx)
        assert not result.success


# ── System Tools ────────────────────────────────────────────────


#: Windows 的 cmd 没有 POSIX 的 sleep/cat/rm；跨平台测试用解释器自身的 python
#: 构造等价命令（sleep 阻塞、读 stdin），删除命令分平台（del / rm）。
_PY_EXE = f'"{sys.executable}"'


def _sleep_cmd(seconds: int) -> str:
    """跨平台阻塞 seconds 秒的命令（配合 timeout 验证超时行为）。"""
    return f'{_PY_EXE} -c "import time; time.sleep({seconds})"'


def _read_stdin_cmd() -> str:
    """跨平台"读尽 stdin 到 EOF 即退出"的命令（验证 stdin=DEVNULL 不挂起）。"""
    return f'{_PY_EXE} -c "import sys; sys.stdin.buffer.read()"'


def _remove_file_cmd(path) -> str:
    """跨平台删除单个文件：Windows 用 del /f /q，POSIX 用 rm -f。"""
    return f'del /f /q "{path}"' if sys.platform == "win32" else f'rm -f "{path}"'


class TestCommandExecutorTool:
    def test_simple_command(self, ctx):
        result = CommandExecutorTool().execute({"command": "echo hello"}, ctx)
        assert result.success
        assert "hello" in result.result

    def test_command_timeout(self, ctx):
        result = CommandExecutorTool().execute(
            {"command": _sleep_cmd(10), "timeout": 1}, ctx
        )
        assert "timed out" in result.error

    def test_dangerous_command_blocked(self, ctx):
        result = CommandExecutorTool().execute({"command": "rm -rf /"}, ctx)
        assert not result.success
        # danger_rules 拦截文案（配置缺失时工具内用内置默认规则兜底）
        assert "安全策略" in result.error

    def test_nonzero_exit_reports_exit_code(self, ctx):
        """非零退出仍是「执行成功」，退出码随 exit_code 返回（grep/diff 语义）。"""
        result = CommandExecutorTool().execute({"command": "exit 3"}, ctx)
        assert result.success
        assert result.exit_code == 3
        assert "exit code: 3" in result.result

    def test_result_has_no_elapsed(self, ctx):
        """elapsed 不进 LLM 可见结果：保证同命令结果可复现（循环守卫指纹依赖）。"""
        result = CommandExecutorTool().execute({"command": "echo hello"}, ctx)
        assert "elapsed" not in result.result

    def test_repeated_command_same_result(self, ctx):
        tool = CommandExecutorTool()
        r1 = tool.execute({"command": "echo hello"}, ctx)
        r2 = tool.execute({"command": "echo hello"}, ctx)
        assert r1.result == r2.result

    def test_stdin_closed_interactive_command_returns_fast(self, ctx):
        """stdin 指向 DEVNULL：读 stdin 的命令立即结束而不是挂到超时。"""
        result = CommandExecutorTool().execute(
            {"command": _read_stdin_cmd(), "timeout": 10}, ctx
        )
        assert result.success
        assert result.exit_code == 0

    def test_timeout_kills_process_tree(self, ctx):
        result = CommandExecutorTool().execute(
            {"command": _sleep_cmd(30), "timeout": 1}, ctx
        )
        assert not result.success
        assert "timed out" in (result.error or "")
        assert "进程树" in (result.error or "")


class TestCommandProtectedRoots:
    """递归删除受保护目录的拦截。

    分工：danger_rules 的 `rm -rf /...` 宽规则拦绝对路径（既有行为，不动），
    本守卫补的是**相对路径**盲区——`rm -rf .` / `rm -rf data` / `cd .. &&
    rm -rf <项目名>` 这类正则看不到目标的删除。
    """

    @pytest.fixture
    def root_ctx(self, tmp_path):
        """模拟项目布局：tmp_path 为项目根、其下 data 为数据目录，cwd 允许在项目根。"""
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        return ToolContext(data_dir=data_dir, allowed_dirs=[tmp_path])

    def test_relative_delete_of_data_dir_blocked(self, root_ctx, tmp_path):
        result = CommandExecutorTool().execute(
            {"command": "rm -rf data", "cwd": str(tmp_path)}, root_ctx
        )
        assert not result.success
        assert "受保护目录" in (result.error or "")

    def test_rm_rf_dot_at_project_root_blocked(self, root_ctx, tmp_path):
        result = CommandExecutorTool().execute(
            {"command": "rm -rf .", "cwd": str(tmp_path)}, root_ctx
        )
        assert not result.success
        assert "受保护目录" in (result.error or "")

    def test_rm_rf_home_blocked(self, root_ctx):
        result = CommandExecutorTool().execute({"command": "rm -rf ~"}, root_ctx)
        assert not result.success
        assert "受保护目录" in (result.error or "")

    def test_relative_subdirectory_not_blocked(self, root_ctx, tmp_path):
        """项目内的子目录不在保护范围：正常执行（不存在的路径 rm -rf 静默成功）。"""
        result = CommandExecutorTool().execute(
            {"command": "rm -rf nonexistent-sub", "cwd": str(tmp_path)}, root_ctx
        )
        assert result.success
        assert "受保护目录" not in (result.result or "")

    def test_absolute_recursive_delete_blocked_by_danger_rules(self, root_ctx):
        """绝对路径递归删除由 danger_rules 宽规则拦下（与守卫分工不同）。

        宽规则按平台分流，故按宿主平台选一条「灾难级」命令：拦截生效时命令
        根本不会执行；万一拦截失效，Windows 侧选用的 bcdedit（无参）也只是
        列出启动配置，不会改坏系统。
        """
        from crescent.capability.tool.builtins.system_tools import get_current_platform
        from crescent.capability.tool.platform_utils import PLATFORM_WINDOWS

        if get_current_platform() == PLATFORM_WINDOWS:
            command = "bcdedit"
        else:
            command = "rm -rf /tmp/crescent-not-exist"
        result = CommandExecutorTool().execute({"command": command}, root_ctx)
        assert not result.success
        assert "安全策略" in (result.error or "")

    def test_echoed_rm_not_blocked(self, root_ctx):
        """纯文本里的 rm 不误判（只认段首/包装命令后的 rm）。"""
        result = CommandExecutorTool().execute({"command": "echo rm -rf ./data"}, root_ctx)
        assert result.success

    def test_plain_rm_still_works(self, ctx):
        """非递归删除不受拦截，且真的删得掉文件（跨平台：Windows 用 del）。"""
        target = ctx.data_dir / "protected-root-test.json"
        target.write_text("{}", encoding="utf-8")
        result = CommandExecutorTool().execute(
            {"command": _remove_file_cmd(target)}, ctx
        )
        assert result.success
        assert not target.exists()

    def test_host_platform_recursive_delete_syntax_blocked(self, root_ctx, tmp_path):
        """宿主平台的递归删除语法同样拦得住（Windows: rmdir /s、POSIX: rm -rf）。"""
        from crescent.capability.tool.builtins.system_tools import get_current_platform
        from crescent.capability.tool.platform_utils import PLATFORM_WINDOWS

        data_dir = tmp_path / "data"
        if get_current_platform() == PLATFORM_WINDOWS:
            command = f'rmdir /s /q "{data_dir}"'
        else:
            command = f'rm -rf "{data_dir}"'
        result = CommandExecutorTool().execute(
            {"command": command, "cwd": str(tmp_path)}, root_ctx
        )
        assert not result.success
        assert "受保护目录" in (result.error or "")


class TestRecursiveDeleteParsing:
    """递归删除目标的跨平台解析（纯字符串，与宿主平台无关）。

    守卫是「路径语义」判定，得先认出各平台的删除语法：POSIX 的 `rm -rf`，
    Windows 的 `rmdir /s` / `del /s` / `Remove-Item -Recurse`，以及
    `cmd /c`、`powershell -Command` 外壳。两个平台各认各的，互不误判。
    """

    @pytest.mark.parametrize(
        "command,expected",
        [
            (r"rmdir /s /q C:\data", [r"C:\data"]),
            (r"rd /s /q .", ["."]),
            (r"del /f /s /q C:\proj\data\*", [r"C:\proj\data\*"]),
            ('del /f /s /q "C:\\Program Files\\app"', [r"C:\Program Files\app"]),
            (r'powershell -Command "Remove-Item -Recurse -Force C:\data"', [r"C:\data"]),
            (r'cmd /c "rmdir /s /q C:\data"', [r"C:\data"]),
            (r"cmd.exe /c rmdir /s /q C:\data", [r"C:\data"]),
            (r"Remove-Item -LiteralPath C:\data -Recurse", [r"C:\data"]),
            (r"rm -rf data", ["data"]),  # PowerShell 里 rm 是 Remove-Item 的别名
            # 非递归 / 非删除命令不误判
            (r"rmdir /q C:\data", []),
            (r"del C:\data\file.txt", []),
            (r"del /f C:\data\file.txt", []),
            (r"echo rmdir /s /q C:\data", []),
            (r"Get-ChildItem -Recurse C:\data", []),
            (r"Remove-Item -Force C:\data\file.txt", []),
        ],
    )
    def test_windows_syntax(self, command, expected):
        from crescent.capability.tool.builtins import system_tools as st

        assert st._recursive_delete_targets(command, "windows") == expected

    @pytest.mark.parametrize(
        "command,expected",
        [
            ("rm -rf data", ["data"]),
            ("sudo rm -r /tmp/x", ["/tmp/x"]),
            ("rm --recursive build", ["build"]),
            ("rm -rf /tmp/a b", ["/tmp/a", "b"]),
            ("rm -f a.txt", []),
            ("echo rm -rf ./data", []),
        ],
    )
    def test_posix_syntax(self, command, expected):
        from crescent.capability.tool.builtins import system_tools as st

        assert st._recursive_delete_targets(command, "linux") == expected

    def test_platforms_do_not_cross_over(self):
        """Windows 删除语法在 POSIX 上不参与判定（正则/解析不跨平台误拦）。"""
        from crescent.capability.tool.builtins import system_tools as st

        assert st._recursive_delete_targets(r"rmdir /s /q C:\data", "linux") == []
        assert st._recursive_delete_targets(r"del /f /s /q C:\data\*", "linux") == []
        # 反向：POSIX 的 rm 在 Windows 侧按 PowerShell 别名识别
        assert st._recursive_delete_targets("rm -rf data", "windows") == ["data"]


class TestCommandEnvAndLogging:
    """命令执行环境（venv PATH 注入）与结构化日志。"""

    def test_venv_bin_prepended_to_path(self, monkeypatch, tmp_path):
        from crescent.capability.tool.builtins import system_tools as st

        fake_bin = tmp_path / "venv" / "bin"
        fake_bin.mkdir(parents=True)
        monkeypatch.setattr(st.sys, "prefix", str(tmp_path / "venv"))
        monkeypatch.setattr(st.sys, "base_prefix", "/usr")
        monkeypatch.setattr(st.sys, "executable", str(fake_bin / "python"))
        monkeypatch.setenv("PATH", "/usr/bin")
        env = st._build_command_env()
        assert env["PATH"].startswith(str(fake_bin) + os.pathsep)
        assert env["VIRTUAL_ENV"] == str(tmp_path / "venv")

    def test_non_venv_env_unchanged(self, monkeypatch):
        from crescent.capability.tool.builtins import system_tools as st

        monkeypatch.setattr(st.sys, "prefix", "/usr")
        monkeypatch.setattr(st.sys, "base_prefix", "/usr")
        monkeypatch.setenv("PATH", "/usr/bin")
        assert st._build_command_env()["PATH"] == "/usr/bin"

    def test_structured_log_line(self, ctx, caplog):
        """每次执行留一行证据：读写分类 + 退出码 + 耗时 + cwd + 命令。"""
        with caplog.at_level(
            logging.INFO, logger="crescent.capability.tool.builtins.system_tools"
        ):
            CommandExecutorTool().execute({"command": "echo hi"}, ctx)
        messages = [r.getMessage() for r in caplog.records]
        assert any(m.startswith("[cmd] mode=read exit=0") for m in messages), messages


class TestSystemInfoTool:
    def test_system_info(self, ctx):
        result = SystemInfoTool().execute({}, ctx)
        assert result.success
        assert "platform" in result.result
        assert "python" in result.result


# ── Data Tools ──────────────────────────────────────────────────


class TestDataQueryTool:
    @pytest.mark.asyncio
    async def test_no_storage(self, ctx):
        result = await DataQueryTool().execute({"query_type": "stats"}, ctx)
        assert not result.success
        assert "not available" in result.error.lower() or "not available" in (result.result or "").lower()

    @pytest.mark.asyncio
    async def test_unknown_query_type(self, ctx):
        # With storage, unknown type returns error
        # Without storage, returns "not available" first
        result = await DataQueryTool().execute({"query_type": "unknown"}, ctx)
        assert not result.success
        assert "not available" in result.error.lower() or "not available" in (result.result or "").lower()


# ── Special Tools ───────────────────────────────────────────────


class TestCustomerInputTool:
    @pytest.mark.asyncio
    async def test_non_web_channel_rejected(self, ctx):
        """无渠道信息/非 Web 渠道 → 降级拒绝（引导 LLM 直接提问）。"""
        result = await CustomerInputTool().execute({"question": "Confirm?"}, ctx)
        assert not result.success
        assert result.error

    @pytest.mark.asyncio
    async def test_empty_question_rejected(self, ctx):
        result = await CustomerInputTool().execute({"question": ""}, ctx)
        assert not result.success


class TestWebSearchTool:
    @pytest.mark.asyncio
    async def test_basic(self, ctx):
        result = await WebSearchTool().execute({"query": "test"}, ctx)
        # WebSearchTool uses multi-backend search engine
        # Result depends on network availability
        assert isinstance(result, ToolCallResult)

    @pytest.mark.asyncio
    async def test_empty_query(self, ctx):
        result = await WebSearchTool().execute({"query": ""}, ctx)
        assert not result.success
        assert "为空" in result.error


class TestStopSignalStructFields:
    """停止信号走结构化字段（StopSignalCode），不再依赖结果文本关键词（2026-09-20 契约）。"""

    @pytest.mark.asyncio
    async def test_web_search_all_dup_marks_no_new_info(self, tmp_workspace, monkeypatch):
        _, data_dir, work_dir = tmp_workspace
        web_tools_mod._search_url_history.clear()
        ctx = ToolContext(
            data_dir=data_dir,
            allowed_dirs=[work_dir],
            extras={"task_id": "t-web-search-stop"},
        )

        class _FakeEngine:
            def __init__(self, config):  # noqa: ANN001 - 仅测试用
                pass

            async def search(self, query: str, max_results: int = 5) -> SearchResponse:
                return SearchResponse(
                    query=query,
                    backend="fake",
                    results=[
                        SearchResult(
                            title="A Title",
                            url="https://a.com",
                            snippet="snippet of A with enough words length",
                        ),
                        SearchResult(
                            title="B Title",
                            url="https://b.com",
                            snippet="snippet of B with enough words length",
                        ),
                    ],
                )

        monkeypatch.setattr(web_tools_mod, "SearchEngine", _FakeEngine)
        tool = WebSearchTool()
        first = await tool.execute({"query": "q"}, ctx)
        assert first.success
        assert first.stop_signal is None  # 首次有新增结果，不设信号
        second = await tool.execute({"query": "q"}, ctx)  # 同一任务第二次：URL 全部重复
        assert second.success
        assert "无新增有效信息" in second.result
        assert second.stop_signal == StopSignalCode.NO_NEW_INFO

    @pytest.mark.asyncio
    async def test_knowledge_ingest_dup_marks_already_exists(self, tmp_workspace):
        _, data_dir, work_dir = tmp_workspace
        ctx = ToolContext(data_dir=data_dir, allowed_dirs=[work_dir])

        class _FakeManager:
            async def ingest_text(self, **kwargs):
                return {
                    "duplicate": True,
                    "doc_id": "d1",
                    "title": "t",
                    "collection": "c",
                    "chunk_count": 0,
                }

        tool = KnowledgeIngestTool(manager=_FakeManager())
        result = await tool.execute({"collection": "c", "text": "hello", "title": "t"}, ctx)
        assert result.success
        assert "跳过重复摄入" in result.result
        assert result.stop_signal == StopSignalCode.ALREADY_EXISTS

    @pytest.mark.asyncio
    async def test_schedule_dup_create_marks_already_exists(self):
        class _Task:
            name = "备份"
            task_type = "recurring"
            schedule_id = "sched-1"
            cron_expression = "0 3 * * *"
            run_at = None
            next_run = None
            enabled = True

        class _Scheduler:
            def list_tasks(self):
                return [_Task()]

        result = await ScheduleManagerTool._add(
            {"name": "备份", "task_type": "recurring", "cron_expression": "0 3 * * *"},
            _Scheduler(),
        )
        assert result.success
        assert "请勿再次创建" in result.result
        assert result.stop_signal == StopSignalCode.ALREADY_EXISTS


# ── RSS Tools ───────────────────────────────────────────────────


class _FakeResponse:
    def __init__(self, text: str, status_code: int = 200):
        self.text = text
        self.status_code = status_code


class _FakeAsyncClient:
    def __init__(self, payload: str, status_code: int = 200):
        self._payload = payload
        self._status_code = status_code

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None):
        return _FakeResponse(self._payload, self._status_code)


def _patch_feed(monkeypatch, payload: str, status_code: int = 200) -> None:
    import crescent.capability.tool.builtins.rss_tools as rss_tools

    monkeypatch.setattr(
        rss_tools.httpx,
        "AsyncClient",
        lambda **kwargs: _FakeAsyncClient(payload, status_code),
    )


_RSS_SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>测试源</title>
<item>
  <title>第一篇</title>
  <link>https://example.com/1</link>
  <pubDate>Mon, 01 Sep 2026 10:00:00 GMT</pubDate>
  <description><![CDATA[<p>CDATA 正文 marker</p>]]></description>
</item>
</channel></rss>
"""


class TestRssReaderTool:
    def test_schema_has_no_action_param(self):
        """重定义后无 action 参数，feed_url 必填。"""
        schema = RssReaderTool().meta.param_schema
        assert "action" not in schema["properties"]
        assert schema["required"] == ["feed_url"]
        assert schema["properties"]["full"]["default"] is False

    @pytest.mark.asyncio
    async def test_missing_feed_url(self, ctx):
        result = await RssReaderTool().execute({}, ctx)
        assert not result.success
        assert "feed_url is required" in result.error

    @pytest.mark.asyncio
    async def test_parses_entries_with_links_and_cdata(self, ctx, monkeypatch):
        """结构化解析保留条目链接与 CDATA 正文（web_fetch 的文本提取会丢掉两者）。"""
        _patch_feed(monkeypatch, _RSS_SAMPLE)
        result = await RssReaderTool().execute({"feed_url": "https://example.com/feed.xml"}, ctx)
        assert result.success
        assert "https://example.com/1" in result.result
        assert "CDATA 正文 marker" in result.result
        assert "<p>" not in result.result

    @pytest.mark.asyncio
    async def test_full_mode_returns_body_beyond_summary_cut(self, ctx, monkeypatch):
        """full=true 返回摘要模式 120 字截断之外的内容。"""
        tail = "TAIL_MARKER_尾部标记"
        long_desc = "A" * 200 + tail
        payload = _RSS_SAMPLE.replace("CDATA 正文 marker", long_desc)
        _patch_feed(monkeypatch, payload)

        brief = await RssReaderTool().execute({"feed_url": "https://example.com/feed.xml"}, ctx)
        assert tail not in brief.result

        full = await RssReaderTool().execute(
            {"feed_url": "https://example.com/feed.xml", "full": True}, ctx
        )
        assert full.success
        assert tail in full.result

    @pytest.mark.asyncio
    async def test_html_error_status(self, ctx, monkeypatch):
        _patch_feed(monkeypatch, "nope", status_code=404)
        result = await RssReaderTool().execute({"feed_url": "https://example.com/feed.xml"}, ctx)
        assert not result.success
        assert "404" in result.error


# ── File Move/Restore Tools ──────────────────────────────────────


class TestFileMoveTool:
    """file_move：跨平台移动/复制/建目录，拒绝覆盖与环形移动。"""

    def test_schema(self):
        meta = FileMoveTool().meta
        assert meta.name == "file_move"
        assert meta.category == "file"
        assert meta.requires_confirmation is True
        assert set(meta.param_schema["properties"]["action"]["enum"]) == {"move", "copy", "mkdir"}

    def test_move_file(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        src = work_dir / "a.txt"
        src.write_text("hello", encoding="utf-8")
        result = FileMoveTool().execute(
            {"action": "move", "source": str(src), "destination": str(work_dir / "b.txt")}, ctx
        )
        assert result.success, result.error
        assert not src.exists()
        assert (work_dir / "b.txt").read_text(encoding="utf-8") == "hello"

    def test_move_into_existing_dir_keeps_name(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        sub = work_dir / "sub"
        sub.mkdir()
        src = work_dir / "a.txt"
        src.write_text("x", encoding="utf-8")
        result = FileMoveTool().execute(
            {"action": "move", "source": str(src), "destination": str(sub)}, ctx
        )
        assert result.success, result.error
        assert (sub / "a.txt").exists()

    def test_move_refuses_overwrite(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        src = work_dir / "a.txt"
        src.write_text("a", encoding="utf-8")
        dst = work_dir / "b.txt"
        dst.write_text("b", encoding="utf-8")
        result = FileMoveTool().execute(
            {"action": "move", "source": str(src), "destination": str(dst)}, ctx
        )
        assert not result.success
        assert "拒绝覆盖" in result.error
        assert dst.read_text(encoding="utf-8") == "b"

    def test_move_refuses_circular(self, ctx, tmp_workspace):
        """目录移入自身内部必须被环形防护拒绝。"""
        _, _, work_dir = tmp_workspace
        box = work_dir / "box"
        (box / "inner").mkdir(parents=True)
        result = FileMoveTool().execute(
            {"action": "move", "source": str(box), "destination": str(box / "inner")}, ctx
        )
        assert not result.success
        assert "环形" in result.error
        assert box.is_dir()

    def test_copy_file_and_directory(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        src = work_dir / "a.txt"
        src.write_text("data", encoding="utf-8")
        result = FileMoveTool().execute(
            {"action": "copy", "source": str(src), "destination": str(work_dir / "copy.txt")}, ctx
        )
        assert result.success, result.error
        assert src.read_text(encoding="utf-8") == "data"
        assert (work_dir / "copy.txt").read_text(encoding="utf-8") == "data"

        d = work_dir / "d"
        d.mkdir()
        (d / "x.txt").write_text("x", encoding="utf-8")
        result = FileMoveTool().execute(
            {"action": "copy", "source": str(d), "destination": str(work_dir / "d2")}, ctx
        )
        assert result.success, result.error
        assert (work_dir / "d2" / "x.txt").exists()

    def test_mkdir_creates_and_refuses_existing(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        result = FileMoveTool().execute(
            {"action": "mkdir", "destination": str(work_dir / "x" / "y")}, ctx
        )
        assert result.success, result.error
        assert (work_dir / "x" / "y").is_dir()
        result = FileMoveTool().execute(
            {"action": "mkdir", "destination": str(work_dir / "x" / "y")}, ctx
        )
        assert not result.success

    def test_param_and_action_validation(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        # move 缺 source
        result = FileMoveTool().execute({"action": "move", "destination": str(work_dir / "z")}, ctx)
        assert not result.success
        # 未知 action
        result = FileMoveTool().execute(
            {"action": "bogus",
             "source": str(work_dir / "a"),
             "destination": str(work_dir / "b")},
            ctx,
        )
        assert not result.success
        # 源不存在
        result = FileMoveTool().execute(
            {"action": "move",
             "source": str(work_dir / "nope"),
             "destination": str(work_dir / "z")},
            ctx,
        )
        assert not result.success


class TestFileRestoreTool:
    """file_restore：快照查询与回滚（file_history 的唯一消费入口）。"""

    def test_schema(self):
        meta = FileRestoreTool().meta
        assert meta.name == "file_restore"
        assert meta.category == "file"
        assert meta.requires_confirmation is True
        assert set(meta.param_schema["properties"]["action"]["enum"]) == {"list", "restore"}

    def test_no_snapshot_reports_clearly(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        result = FileRestoreTool().execute(
            {"action": "restore", "path": str(work_dir / "no-snap.txt")}, ctx
        )
        assert not result.success
        assert "没有可用快照" in result.error

    def test_list_and_restore(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        target = work_dir / "restore-me.txt"
        tool = FileRestoreTool()
        # 三次覆盖写入 → 两份快照（v1、v2；v3 为当前内容）
        FileWriteTool().execute({"path": str(target), "content": "v1"}, ctx)
        FileWriteTool().execute({"path": str(target), "content": "v2"}, ctx)
        FileWriteTool().execute({"path": str(target), "content": "v3"}, ctx)

        listing = tool.execute({"action": "list", "path": str(target)}, ctx)
        assert listing.success, listing.error
        assert "[0]" in listing.result and "[1]" in listing.result

        # 省略 version → 回滚到最新快照（v2）
        result = tool.execute({"action": "restore", "path": str(target)}, ctx)
        assert result.success, result.error
        assert target.read_text(encoding="utf-8") == "v2"

        # 回滚前已将当前内容（v3）另存快照 → 此刻快照 [v3, v2, v1]，version=2 → v1
        result = tool.execute({"action": "restore", "path": str(target), "version": 2}, ctx)
        assert result.success, result.error
        assert target.read_text(encoding="utf-8") == "v1"

    def test_invalid_version_rejected(self, ctx, tmp_workspace):
        _, _, work_dir = tmp_workspace
        target = work_dir / "restore-me-2.txt"
        tool = FileRestoreTool()
        FileWriteTool().execute({"path": str(target), "content": "v1"}, ctx)
        FileWriteTool().execute({"path": str(target), "content": "v2"}, ctx)
        for bad in (99, -1):
            result = tool.execute({"action": "restore", "path": str(target), "version": bad}, ctx)
            assert not result.success
            assert "无效的快照编号" in result.error


# ── Knowledge Collection Tool ────────────────────────────────────


class _FakeCollectionManager:
    """KnowledgeCollectionTool 测试用桩：最小实现 list/create/delete。"""

    def __init__(self):
        self.collections: list[dict] = []

    def list_collections(self):
        return list(self.collections)

    async def create_collection(self, name, description=""):
        from crescent.capability.knowledge.knowledge_manager import CollectionExistsError

        if any(c["name"] == name for c in self.collections):
            raise CollectionExistsError(f"知识库已存在: {name}")
        meta = {"name": name, "description": description}
        self.collections.append(meta)
        return meta

    async def delete_collection(self, name):
        self.collections = [c for c in self.collections if c["name"] != name]
        return {"name": name, "deleted": True}


class TestKnowledgeCollectionTool:
    """knowledge_collection：库生命周期（list/create/delete），盘点 §5.1 缺口。"""

    def test_schema(self):
        meta = KnowledgeCollectionTool().meta
        assert meta.name == "knowledge_collection"
        assert meta.category == "knowledge"
        assert meta.requires_confirmation is True
        assert set(meta.param_schema["properties"]["action"]["enum"]) == {
            "list",
            "create",
            "delete",
        }
        # 构造未注入 manager 时 meta 动态降级（不抛异常）
        assert "当前无知识库" in meta.description

    @pytest.mark.asyncio
    async def test_no_manager(self, tmp_workspace):
        _, data_dir, work_dir = tmp_workspace
        ctx = ToolContext(data_dir=data_dir, allowed_dirs=[work_dir])
        result = await KnowledgeCollectionTool().execute({"action": "list"}, ctx)
        assert not result.success
        assert "knowledge_manager" in result.error

    @pytest.mark.asyncio
    async def test_list_empty_and_nonempty(self, tmp_workspace):
        _, data_dir, work_dir = tmp_workspace
        ctx = ToolContext(data_dir=data_dir, allowed_dirs=[work_dir])
        mgr = _FakeCollectionManager()
        tool = KnowledgeCollectionTool(manager=mgr)

        result = await tool.execute({"action": "list"}, ctx)
        assert result.success
        assert "没有任何知识库" in result.result

        mgr.collections.append({"name": "docs", "description": "项目文档"})
        result = await tool.execute({"action": "list"}, ctx)
        assert result.success
        assert "docs" in result.result and "项目文档" in result.result

    @pytest.mark.asyncio
    async def test_create_and_duplicate(self, tmp_workspace):
        _, data_dir, work_dir = tmp_workspace
        ctx = ToolContext(data_dir=data_dir, allowed_dirs=[work_dir])
        mgr = _FakeCollectionManager()
        tool = KnowledgeCollectionTool(manager=mgr)

        result = await tool.execute({"action": "create", "name": "docs"}, ctx)
        assert result.success, result.error
        assert "已创建" in result.result
        assert any(c["name"] == "docs" for c in mgr.collections)

        result = await tool.execute({"action": "create", "name": "docs"}, ctx)
        assert not result.success
        assert "已存在" in result.error

        result = await tool.execute({"action": "create"}, ctx)
        assert not result.success
        assert "name" in result.error

    @pytest.mark.asyncio
    async def test_delete_missing_and_existing(self, tmp_workspace):
        _, data_dir, work_dir = tmp_workspace
        ctx = ToolContext(data_dir=data_dir, allowed_dirs=[work_dir])
        mgr = _FakeCollectionManager()
        mgr.collections.append({"name": "docs", "description": ""})
        tool = KnowledgeCollectionTool(manager=mgr)

        result = await tool.execute({"action": "delete", "name": "nope"}, ctx)
        assert not result.success
        assert "不存在" in result.error

        result = await tool.execute({"action": "delete", "name": "docs"}, ctx)
        assert result.success, result.error
        assert mgr.collections == []

        result = await tool.execute({"action": "bogus"}, ctx)
        assert not result.success


class _FakeMemoryStorage:
    """内存版记忆存储：实现读取与写接口，写调用留痕供断言。"""

    def __init__(self, entries=None, workspace_entries=None, workspace=None):
        self.entries = list(entries or [])
        self.workspace_entries = list(workspace_entries or [])
        self.workspace = workspace  # 工作区记录（可见性配置；None=读不到）
        self.appended = []
        self.append_ws = []  # 每次 append 的 workspace_id（可见性分流断言用）
        self.updated = []
        self.deleted = []

    # ── 读（memory_search 依赖） ──
    async def get_user_memory(self, user_id):
        return self.entries

    async def get_workspace_memory(self, workspace_id):
        return self.workspace_entries

    # ── 工作区配置（用户记忆可见性解析依赖） ──
    async def get_workspace(self, workspace_id):
        return self.workspace

    # ── 写（memory_manager 依赖） ──
    async def append_memory_entry(self, user_id, entry, workspace_id=None):
        self.appended.append((user_id, entry))
        self.append_ws.append(workspace_id)
        self.entries.append(
            {
                "key": entry.key,
                "value": entry.value,
                "tags": list(entry.tags),
                "type": entry.type,
                "ts": "2026-10-18T10:00:00",
                "active": True,
            }
        )

    async def update_memory_entry(self, user_id, key, updates, workspace_id=None):
        self.updated.append((user_id, key, updates))
        return True

    async def delete_memory_entry(self, user_id, key, workspace_id=None):
        self.deleted.append((user_id, key))
        return True


class _FakeMemoryStore:
    """MemoryStore 桩：只记录 invalidate 次数。"""

    def __init__(self):
        self.invalidated = 0

    def invalidate(self):
        self.invalidated += 1


def _mem_entry(value, ts, tags=None):
    return {
        "key": f"mem_{value}",
        "value": value,
        "tags": tags or [],
        "type": "fact",
        "weight": 3,
        "ts": ts,
        "active": True,
    }


class TestMemorySearchTool:
    """MemorySearchTool（只读检索）按天日期过滤与关键词匹配测试。"""

    def _entries(self):
        return [
            _mem_entry("喜欢喝咖啡", "2026-09-30T10:00:00"),  # ISO 格式 ts
            _mem_entry("项目周会安排", "2026-09-29 08:00:00"),  # 空格分隔格式 ts
            _mem_entry("十月假期计划", "2026-10-01T00:00:00"),
            _mem_entry("无时间戳记忆", ""),
        ]

    def _ctx(self, tmp_workspace):
        _, data_dir, work_dir = tmp_workspace
        ctx = ToolContext(data_dir=data_dir, allowed_dirs=[work_dir])
        ctx.storage_manager = _FakeMemoryStorage(self._entries())
        return ctx

    @pytest.mark.asyncio
    async def test_search_single_day(self, tmp_workspace):
        ctx = self._ctx(tmp_workspace)
        result = await MemorySearchTool().execute(
            {"start_date": "2026-09-30", "end_date": "2026-09-30"},
            ctx,
        )
        assert result.success, result.error
        assert "喜欢喝咖啡" in result.result
        assert "项目周会安排" not in result.result
        assert "十月假期计划" not in result.result
        assert "无时间戳记忆" not in result.result  # ts 缺失时不匹配日期过滤

    @pytest.mark.asyncio
    async def test_search_range_inclusive(self, tmp_workspace):
        ctx = self._ctx(tmp_workspace)
        result = await MemorySearchTool().execute(
            {"start_date": "2026-09-29", "end_date": "2026-09-30"},
            ctx,
        )
        assert result.success, result.error
        assert "喜欢喝咖啡" in result.result
        assert "项目周会安排" in result.result
        assert "十月假期计划" not in result.result

    @pytest.mark.asyncio
    async def test_search_one_sided_bounds(self, tmp_workspace):
        ctx = self._ctx(tmp_workspace)
        tool = MemorySearchTool()

        result = await tool.execute({"start_date": "2026-09-30"}, ctx)
        assert result.success, result.error
        assert "喜欢喝咖啡" in result.result
        assert "十月假期计划" in result.result
        assert "项目周会安排" not in result.result

        result = await tool.execute({"end_date": "2026-09-29"}, ctx)
        assert result.success, result.error
        assert "项目周会安排" in result.result
        assert "喜欢喝咖啡" not in result.result

    @pytest.mark.asyncio
    async def test_search_keyword_with_date(self, tmp_workspace):
        ctx = self._ctx(tmp_workspace)
        tool = MemorySearchTool()

        result = await tool.execute(
            {
                "query": "咖啡",
                "start_date": "2026-09-30",
                "end_date": "2026-09-30",
            },
            ctx,
        )
        assert result.success, result.error
        assert "喜欢喝咖啡" in result.result

        # 关键词命中但日期不命中 → 未找到
        result = await tool.execute(
            {
                "query": "咖啡",
                "start_date": "2026-10-01",
                "end_date": "2026-10-01",
            },
            ctx,
        )
        assert result.success, result.error
        assert "未找到匹配" in result.result

    @pytest.mark.asyncio
    async def test_search_keyword_only_still_works(self, tmp_workspace):
        ctx = self._ctx(tmp_workspace)
        result = await MemorySearchTool().execute({"query": "周会"}, ctx)
        assert result.success, result.error
        assert "项目周会安排" in result.result

    @pytest.mark.asyncio
    async def test_search_date_only_empty_range_message(self, tmp_workspace):
        ctx = self._ctx(tmp_workspace)
        result = await MemorySearchTool().execute(
            {"start_date": "2020-01-01", "end_date": "2020-01-02"},
            ctx,
        )
        assert result.success, result.error
        assert "没有记忆" in result.result

    @pytest.mark.asyncio
    async def test_search_invalid_date_format(self, tmp_workspace):
        ctx = self._ctx(tmp_workspace)
        result = await MemorySearchTool().execute({"start_date": "2026/09/30"}, ctx)
        assert not result.success
        assert "YYYY-MM-DD" in result.error

    @pytest.mark.asyncio
    async def test_search_start_after_end(self, tmp_workspace):
        ctx = self._ctx(tmp_workspace)
        result = await MemorySearchTool().execute(
            {"start_date": "2026-09-30", "end_date": "2026-09-01"},
            ctx,
        )
        assert not result.success
        assert "晚于" in result.error

    @pytest.mark.asyncio
    async def test_search_requires_query_or_date(self, tmp_workspace):
        ctx = self._ctx(tmp_workspace)
        result = await MemorySearchTool().execute({}, ctx)
        assert not result.success
        assert "query is required" in result.error


class TestMemoryManagerTool:
    """MemoryManagerTool（写：save/update/delete）参数校验、落库调用与缓存失效。"""

    def _ctx(self, tmp_workspace, entries=None):
        _, data_dir, work_dir = tmp_workspace
        ctx = ToolContext(data_dir=data_dir, allowed_dirs=[work_dir])
        storage = _FakeMemoryStorage(entries)
        store = _FakeMemoryStore()
        ctx.storage_manager = storage
        ctx.extras["memory_store"] = store
        return ctx, storage, store

    @pytest.mark.asyncio
    async def test_save_requires_value(self, tmp_workspace):
        ctx, storage, store = self._ctx(tmp_workspace)
        result = await MemoryManagerTool().execute({"action": "save"}, ctx)
        assert not result.success
        assert "value is required" in result.error
        assert storage.appended == []
        assert store.invalidated == 0

    @pytest.mark.asyncio
    async def test_save_writes_entry_and_invalidates_cache(self, tmp_workspace):
        ctx, storage, store = self._ctx(tmp_workspace)
        result = await MemoryManagerTool().execute(
            {
                "action": "save",
                "value": "喜欢喝咖啡",
                "memory_type": "preference",
                "tags": "饮食, 咖啡",
                "pinned": True,
            },
            ctx,
        )
        assert result.success, result.error
        user_id, entry = storage.appended[0]
        assert user_id == "default"
        assert entry.value == "喜欢喝咖啡"
        assert entry.type == "preference"
        assert entry.tags == ["饮食", "咖啡"]
        assert entry.pinned is True
        assert entry.source == "user_explicit"
        assert store.invalidated == 1

    @pytest.mark.asyncio
    async def test_update_requires_key_and_value(self, tmp_workspace):
        ctx, storage, store = self._ctx(tmp_workspace)
        tool = MemoryManagerTool()

        result = await tool.execute({"action": "update", "value": "喜欢咖啡"}, ctx)
        assert not result.success
        assert "key is required" in result.error

        result = await tool.execute({"action": "update", "key": "mem_1"}, ctx)
        assert not result.success
        assert "value is required" in result.error

        assert storage.updated == []
        assert store.invalidated == 0

    @pytest.mark.asyncio
    async def test_update_passes_user_id_and_key(self, tmp_workspace):
        """回归：update_memory_entry 签名是 (user_id, key, updates)，漏传 user_id 会静默不命中。"""
        ctx, storage, store = self._ctx(
            tmp_workspace, entries=[_mem_entry("喜欢喝茶", "2026-10-01T00:00:00")]
        )
        key = storage.entries[0]["key"]
        result = await MemoryManagerTool().execute(
            {"action": "update", "key": key, "value": "喜欢咖啡", "tags": "饮食"},
            ctx,
        )
        assert result.success, result.error
        user_id, called_key, updates = storage.updated[0]
        assert (user_id, called_key) == ("default", key)
        assert updates["value"] == "喜欢咖啡"
        assert updates["tags"] == ["饮食"]
        assert store.invalidated == 1

    @pytest.mark.asyncio
    async def test_update_missing_key_fails(self, tmp_workspace):
        ctx, storage, store = self._ctx(tmp_workspace)
        result = await MemoryManagerTool().execute(
            {"action": "update", "key": "mem_x", "value": "喜欢咖啡"}, ctx
        )
        assert not result.success
        assert "not found" in result.error
        assert storage.updated == []
        assert store.invalidated == 0

    @pytest.mark.asyncio
    async def test_delete_requires_key(self, tmp_workspace):
        ctx, storage, store = self._ctx(tmp_workspace)
        result = await MemoryManagerTool().execute({"action": "delete"}, ctx)
        assert not result.success
        assert "key is required" in result.error
        assert storage.deleted == []

    @pytest.mark.asyncio
    async def test_delete_soft_deletes_and_invalidates_cache(self, tmp_workspace):
        ctx, storage, store = self._ctx(
            tmp_workspace, entries=[_mem_entry("旧偏好", "2026-10-01T00:00:00")]
        )
        key = storage.entries[0]["key"]
        result = await MemoryManagerTool().execute({"action": "delete", "key": key}, ctx)
        assert result.success, result.error
        assert storage.deleted == [("default", key)]
        assert store.invalidated == 1

    @pytest.mark.asyncio
    async def test_delete_missing_key_fails(self, tmp_workspace):
        ctx, storage, store = self._ctx(tmp_workspace)
        result = await MemoryManagerTool().execute({"action": "delete", "key": "mem_x"}, ctx)
        assert not result.success
        assert "not found" in result.error
        assert storage.deleted == []

    @pytest.mark.asyncio
    async def test_legacy_action_alias(self, tmp_workspace):
        """旧会话历史里的 memory_save 动作名归一到 save。"""
        ctx, storage, store = self._ctx(tmp_workspace)
        result = await MemoryManagerTool().execute({"action": "memory_save", "value": "v"}, ctx)
        assert result.success, result.error
        assert len(storage.appended) == 1

    @pytest.mark.asyncio
    async def test_legacy_search_action_redirects_to_memory_search(self, tmp_workspace):
        """旧会话历史里的 memory_manager(action=memory_search) 应指路到 memory_search。"""
        ctx, storage, store = self._ctx(tmp_workspace)
        result = await MemoryManagerTool().execute({"action": "memory_search", "query": "x"}, ctx)
        assert not result.success
        assert "memory_search" in result.error

    @pytest.mark.asyncio
    async def test_unknown_action(self, tmp_workspace):
        ctx, _, _ = self._ctx(tmp_workspace)
        result = await MemoryManagerTool().execute({"action": "bogus"}, ctx)
        assert not result.success
        assert "Unknown action" in result.error


# ── ToolManager Integration ─────────────────────────────────────


class TestToolManagerRefactored:
    def test_all_tools_registered(self, tool_manager):
        registry = tool_manager._registry
        expected = [
            "file_read", "file_write", "file_edit", "file_list", "file_delete",
            "file_grep", "file_move", "file_restore", "archive_manager",
            "command_executor", "system_info", "process_manager", "network_tools",
            "desktop_notification",
            "data_query", "data_processor", "text_analyzer",
            "http_request", "web_fetch", "web_search", "weather_query", "rss_reader",
            "schedule_manager",
            "platform_manager", "memory_search", "memory_manager",
            "knowledge_search", "knowledge_ingest", "knowledge_collection",
            "recall_task_detail", "read_blob",
            "customer_input",
            "skill", "skill_read", "skill_run",
            # MCP 元工具（MCP 能力对 LLM 的唯一出口）
            "mcp_servers", "mcp_tools", "mcp_call",
        ]
        for name in expected:
            tool = registry.get(name)
            assert tool is not None, f"Tool '{name}' not registered"
            assert isinstance(tool, BaseTool)

    def test_tool_count(self, tool_manager):
        # 36 个常规 builtin + 3 个 MCP 元工具
        assert len(tool_manager._registry.get_all()) == 39

    def test_core_tools(self, tool_manager):
        core = tool_manager.get_core_tools()
        core_names = {t.name for t in core}
        assert "file_read" in core_names
        assert "file_write" in core_names
        assert "command_executor" in core_names
        assert "web_search" in core_names
        assert "http_request" in core_names
        # data_query / schedule_manager / weather_query 已降为非 core
        assert "data_query" not in core_names
        assert "schedule_manager" not in core_names
        assert "weather_query" not in core_names

    def test_get_schemas(self, tool_manager):
        registry = tool_manager._registry
        all_names = [t.name for t in registry.get_all()]
        schemas = tool_manager.get_schemas(all_names)
        assert len(schemas) == 39
        for s in schemas:
            assert s["type"] == "function"
            assert "name" in s["function"]
            assert "parameters" in s["function"]

    def test_filter_tools(self, tool_manager):
        filtered = tool_manager.filter_tools(None, "read file")
        assert len(filtered) > 0
        assert all(isinstance(t, BaseTool) for t in filtered)

    @pytest.mark.asyncio
    async def test_execute_file_read(self, tool_manager, tmp_workspace):
        _, _, work_dir = tmp_workspace
        (work_dir / "exec.txt").write_text("exec result")
        result = await tool_manager.execute("file_read", {"path": str(work_dir / "exec.txt")}, "t1")
        assert result.success
        assert "exec result" in result.result
        assert result.execution_time_ms >= 0

    @pytest.mark.asyncio
    async def test_execute_system_info(self, tool_manager):
        result = await tool_manager.execute("system_info", {}, "t1")
        assert result.success
        assert "platform" in result.result

    @pytest.mark.asyncio
    async def test_execute_unknown_tool(self, tool_manager):
        result = await tool_manager.execute("nonexistent", {}, "t1")
        assert not result.success

    @pytest.mark.asyncio
    async def test_execute_data_query(self, tool_manager):
        result = await tool_manager.execute("data_query", {"query_type": "stats"}, "t1")
        # No storage manager → error
        assert not result.success
        assert "not available" in result.error.lower() or "not available" in (result.result or "").lower()


class TestUserMemoryVisibilityInTools:
    """用户级记忆可见性在记忆工具上的分流（docs/设计文档/配置说明.md §4.6）。

    不可见：查询只查工作区级池、增删改落工作区级、缺 workspace_id 明确报错；
    可见 / 系统工作区 / 配置读不到（fail-open）：维持原用户级语义。
    """

    _GLOBAL = "全局记忆喜欢喝咖啡"
    _LOCAL = "工作区记忆喜欢喝拿铁"

    def _ctx(self, tmp_workspace, storage, workspace_id="ws1"):
        _, data_dir, work_dir = tmp_workspace
        ctx = ToolContext(data_dir=data_dir, allowed_dirs=[work_dir])
        ctx.storage_manager = storage
        ctx.extras["memory_store"] = _FakeMemoryStore()
        if workspace_id is not None:
            ctx.extras["workspace_id"] = workspace_id
        return ctx

    def _storage(self, workspace=None):
        return _FakeMemoryStorage(
            entries=[_mem_entry(self._GLOBAL, "2026-10-01T00:00:00")],
            workspace_entries=[_mem_entry(self._LOCAL, "2026-10-01T00:00:00")],
            workspace=workspace,
        )

    def _key_of(self, value):
        return _mem_entry(value, "2026-10-01T00:00:00")["key"]

    # ── 查询：按可见性选池 ───────────────────────────────────

    @pytest.mark.asyncio
    async def test_system_workspace_reads_global_pool(self, tmp_workspace):
        storage = self._storage({"is_system": True, "user_memory_visible": False})
        ctx = self._ctx(tmp_workspace, storage)
        result = await MemorySearchTool().execute({"query": "记忆"}, ctx)
        assert result.success, result.error
        assert self._GLOBAL in result.result
        assert self._LOCAL not in result.result

    @pytest.mark.asyncio
    async def test_invisible_workspace_reads_workspace_pool(self, tmp_workspace):
        storage = self._storage({"user_memory_visible": False})
        ctx = self._ctx(tmp_workspace, storage)
        result = await MemorySearchTool().execute({"query": "记忆"}, ctx)
        assert result.success, result.error
        assert self._LOCAL in result.result
        assert self._GLOBAL not in result.result

    @pytest.mark.asyncio
    async def test_visible_workspace_reads_global_pool(self, tmp_workspace):
        storage = self._storage({"user_memory_visible": True})
        ctx = self._ctx(tmp_workspace, storage)
        result = await MemorySearchTool().execute({"query": "记忆"}, ctx)
        assert result.success, result.error
        assert self._GLOBAL in result.result
        assert self._LOCAL not in result.result

    @pytest.mark.asyncio
    async def test_missing_flag_defaults_to_workspace_pool(self, tmp_workspace):
        """旧工作区记录没有该键 → 不可见（新口径默认值）。"""
        storage = self._storage({"name": "旧工作区"})
        ctx = self._ctx(tmp_workspace, storage)
        result = await MemorySearchTool().execute({"query": "记忆"}, ctx)
        assert result.success, result.error
        assert self._LOCAL in result.result
        assert self._GLOBAL not in result.result

    @pytest.mark.asyncio
    async def test_unreadable_workspace_config_keeps_global_pool(self, tmp_workspace):
        """读不到工作区记录 → fail-open 查用户级池。"""
        storage = self._storage(None)
        ctx = self._ctx(tmp_workspace, storage)
        result = await MemorySearchTool().execute({"query": "记忆"}, ctx)
        assert result.success, result.error
        assert self._GLOBAL in result.result

    # ── 写入：scope 归属 ─────────────────────────────────────

    @pytest.mark.asyncio
    async def test_save_scope_follows_visibility(self, tmp_workspace):
        # 不可见 → 工作区级，且带 workspace_id
        storage = self._storage({"user_memory_visible": False})
        ctx = self._ctx(tmp_workspace, storage)
        result = await MemoryManagerTool().execute(
            {"action": "save", "value": "偏好中文回答", "memory_type": "preference"}, ctx
        )
        assert result.success, result.error
        assert storage.appended[0][1].scope == "workspace"
        assert storage.append_ws == ["ws1"]
        assert "工作区级" in result.result

        # 可见 → 用户级，不传 workspace_id
        storage2 = self._storage({"user_memory_visible": True})
        ctx2 = self._ctx(tmp_workspace, storage2)
        result2 = await MemoryManagerTool().execute(
            {"action": "save", "value": "偏好中文回答", "memory_type": "preference"}, ctx2
        )
        assert result2.success, result2.error
        assert storage2.appended[0][1].scope == "user"
        assert storage2.append_ws == [None]
        assert "用户级" in result2.result

    @pytest.mark.asyncio
    async def test_update_targets_only_visible_pool(self, tmp_workspace):
        storage = self._storage({"user_memory_visible": False})
        ctx = self._ctx(tmp_workspace, storage)
        local_key = self._key_of(self._LOCAL)

        result = await MemoryManagerTool().execute(
            {"action": "update", "key": local_key, "value": "改成美式"}, ctx
        )
        assert result.success, result.error
        assert [k for _, k, _ in storage.updated] == [local_key]
        assert storage.updated[0][2] == {"value": "改成美式"}

        # 用户级池里的 key 在本工作区不可见 → 找不到
        result2 = await MemoryManagerTool().execute(
            {"action": "update", "key": self._key_of(self._GLOBAL), "value": "改成美式"}, ctx
        )
        assert not result2.success
        assert "工作区级记忆" in result2.error

    @pytest.mark.asyncio
    async def test_delete_targets_only_visible_pool(self, tmp_workspace):
        storage = self._storage({"user_memory_visible": False})
        ctx = self._ctx(tmp_workspace, storage)
        local_key = self._key_of(self._LOCAL)

        result = await MemoryManagerTool().execute({"action": "delete", "key": local_key}, ctx)
        assert result.success, result.error
        assert [k for _, k in storage.deleted] == [local_key]

        result2 = await MemoryManagerTool().execute(
            {"action": "delete", "key": self._key_of(self._GLOBAL)}, ctx
        )
        assert not result2.success
        assert "工作区级记忆" in result2.error

    # ── 边界：无 workspace_id（内部/无工作区流程）按可见处理 ────

    @pytest.mark.asyncio
    async def test_empty_workspace_id_fail_opens_to_global_pool(self, tmp_workspace):
        """拿不到 workspace_id 时无法判定可见性 → fail-open 走用户级池。"""
        storage = self._storage({"user_memory_visible": False})
        ctx = self._ctx(tmp_workspace, storage, workspace_id=None)
        result = await MemorySearchTool().execute({"query": "记忆"}, ctx)
        assert result.success, result.error
        assert self._GLOBAL in result.result
        assert self._LOCAL not in result.result

    @pytest.mark.asyncio
    async def test_empty_pool_message_names_scope(self, tmp_workspace):
        """空池文案要说明检索范围（用户级 / 工作区级）。"""
        storage = _FakeMemoryStorage(entries=[], workspace_entries=[],
                                     workspace={"user_memory_visible": False})
        ctx = self._ctx(tmp_workspace, storage)
        result = await MemorySearchTool().execute({"query": "记忆"}, ctx)
        assert result.success, result.error
        assert "工作区级" in result.result

        storage2 = _FakeMemoryStorage(entries=[], workspace_entries=[],
                                      workspace={"user_memory_visible": True})
        ctx2 = self._ctx(tmp_workspace, storage2)
        result2 = await MemorySearchTool().execute({"query": "记忆"}, ctx2)
        assert result2.success, result2.error
        assert "用户级" in result2.result
