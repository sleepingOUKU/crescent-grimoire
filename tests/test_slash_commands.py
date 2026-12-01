"""斜杠指令 API 集成测试 — 覆盖 SlashCommandRegistry + Resolver + API

测试用例对应文档: openspec/changes/add-slash-commands/specs/slash-commands/spec.md
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient


# ═══════════════════════════════════════════════════════════════════════════════
# Registry & Resolver 单元测试
# ═══════════════════════════════════════════════════════════════════════════════


class TestSlashCommandRegistry:
    """SlashCommandRegistry 注册/查询/列表功能。"""

    def test_register_and_get(self, app_with_config):
        """注册指令后可通过 get() 按名称获取。"""
        from crescent.core.slash_command import SlashCommand, SlashCommandRegistry

        async def dummy_handler(args, sid):
            from crescent.models.process import ProcessResult
            return ProcessResult(type="slash_command", content="ok")

        registry = SlashCommandRegistry()
        cmd = SlashCommand(name="test-cmd", description="测试指令", handler=dummy_handler)
        registry.register(cmd)

        got = registry.get("test-cmd")
        assert got is not None
        assert got.name == "test-cmd"
        assert got.description == "测试指令"

    def test_get_disabled_returns_none(self, app_with_config):
        """已禁用的指令 get() 返回 None。"""
        from crescent.core.slash_command import SlashCommand, SlashCommandRegistry

        async def dummy(args, sid):
            from crescent.models.process import ProcessResult
            return ProcessResult(type="slash_command", content="ok")

        registry = SlashCommandRegistry()
        cmd = SlashCommand(name="disabled-cmd", description="x", handler=dummy, enabled=False)
        registry.register(cmd)

        assert registry.get("disabled-cmd") is None
        # list_all 仍能看到
        assert len(registry.list_all()) == 1

    def test_register_overwrites(self, app_with_config):
        """同名注册后者覆盖前者。"""
        from crescent.core.slash_command import SlashCommand, SlashCommandRegistry

        async def h1(args, sid):
            from crescent.models.process import ProcessResult
            return ProcessResult(type="slash_command", content="v1")

        async def h2(args, sid):
            from crescent.models.process import ProcessResult
            return ProcessResult(type="slash_command", content="v2")

        registry = SlashCommandRegistry()
        registry.register(SlashCommand(name="dup", description="first", handler=h1))
        registry.register(SlashCommand(name="dup", description="second", handler=h2))

        cmd = registry.get("dup")
        assert cmd is not None
        assert cmd.description == "second"

    def test_list_all_and_list_enabled(self, app_with_config):
        """list_all 返回全部，list_enabled 仅返回已启用的。"""
        from crescent.core.slash_command import SlashCommand, SlashCommandRegistry

        async def dummy(args, sid):
            from crescent.models.process import ProcessResult
            return ProcessResult(type="slash_command", content="ok")

        registry = SlashCommandRegistry()
        registry.register(SlashCommand(name="a", description="", handler=dummy, enabled=True))
        registry.register(SlashCommand(name="b", description="", handler=dummy, enabled=False))
        registry.register(SlashCommand(name="c", description="", handler=dummy, enabled=True))

        assert len(registry.list_all()) == 3
        assert len(registry.list_enabled()) == 2

    def test_set_enabled(self, app_with_config):
        """set_enabled 切换指令启用状态。"""
        from crescent.core.slash_command import SlashCommand, SlashCommandRegistry

        async def dummy(args, sid):
            from crescent.models.process import ProcessResult
            return ProcessResult(type="slash_command", content="ok")

        registry = SlashCommandRegistry()
        cmd = SlashCommand(name="toggle-me", description="", handler=dummy, enabled=True)
        registry.register(cmd)

        registry.set_enabled("toggle-me", False)
        assert registry.get("toggle-me") is None

        registry.set_enabled("toggle-me", True)
        assert registry.get("toggle-me") is not None


class TestSlashCommandResolver:
    """SlashCommandResolver 解析和执行测试。"""

    @staticmethod
    def _ctx(session_id: str = "sid", channel: str = "web"):
        from crescent.core.slash_command import SlashCommandContext

        return SlashCommandContext(session_id=session_id, channel_type=channel)

    @pytest.mark.asyncio
    async def test_resolve_help_command(self, app_with_config):
        """/help 返回指令列表。"""
        from crescent.core.slash_command import SlashCommand, SlashCommandRegistry, SlashCommandResolver

        async def help_handler(args, ctx):
            from crescent.models.process import ProcessResult
            return ProcessResult(type="slash_command", content="帮助信息", session_id=ctx.session_id)

        registry = SlashCommandRegistry()
        registry.register(SlashCommand(name="help", description="帮助", handler=help_handler))
        resolver = SlashCommandResolver(registry)

        result = await resolver.resolve("/help", self._ctx("session-123"))
        assert result is not None
        assert result.type == "slash_command"
        assert "帮助" in result.content

    @pytest.mark.asyncio
    async def test_resolve_with_leading_whitespace(self, app_with_config):
        """前导空白不影响指令识别。"""
        from crescent.core.slash_command import SlashCommand, SlashCommandRegistry, SlashCommandResolver

        async def status_handler(args, ctx):
            from crescent.models.process import ProcessResult
            return ProcessResult(type="slash_command", content="OK", session_id=ctx.session_id)

        registry = SlashCommandRegistry()
        registry.register(SlashCommand(name="status", description="状态", handler=status_handler))
        resolver = SlashCommandResolver(registry)

        result = await resolver.resolve("  /status", self._ctx())
        assert result is not None
        assert result.type == "slash_command"

    @pytest.mark.asyncio
    async def test_resolve_unknown_command_returns_none(self, app_with_config):
        """未知指令降级返回 None。"""
        from crescent.core.slash_command import SlashCommandRegistry, SlashCommandResolver

        registry = SlashCommandRegistry()
        resolver = SlashCommandResolver(registry)

        result = await resolver.resolve("/unknown-command", self._ctx())
        assert result is None

    @pytest.mark.asyncio
    async def test_resolve_no_slash_prefix(self, app_with_config):
        """不以 / 开头的消息不触发指令。"""
        from crescent.core.slash_command import SlashCommand, SlashCommandRegistry, SlashCommandResolver

        async def help_handler(args, ctx):
            from crescent.models.process import ProcessResult
            return ProcessResult(type="slash_command", content="help")

        registry = SlashCommandRegistry()
        registry.register(SlashCommand(name="help", description="帮助", handler=help_handler))
        resolver = SlashCommandResolver(registry)

        assert await resolver.resolve("你好", self._ctx()) is None
        assert await resolver.resolve("/不在开头 hello", self._ctx()) is None  # / 不在开头

    @pytest.mark.asyncio
    async def test_resolve_theme_with_args(self, app_with_config):
        """/theme dark 传递参数。"""
        from crescent.core.slash_command import SlashCommand, SlashCommandRegistry, SlashCommandResolver

        received_args = []

        async def theme_handler(args, ctx):
            received_args.extend(args)
            from crescent.models.process import ProcessResult
            return ProcessResult(type="slash_command", content=f"theme={args}", session_id=ctx.session_id)

        registry = SlashCommandRegistry()
        registry.register(SlashCommand(name="theme", description="主题", handler=theme_handler))
        resolver = SlashCommandResolver(registry)

        result = await resolver.resolve("/theme dark", self._ctx())
        assert result is not None
        assert "dark" in received_args

    @pytest.mark.asyncio
    async def test_resolve_channel_filtering(self, app_with_config):
        """channels 声明的指令在非适用渠道视同未注册（降级）。"""
        from crescent.core.slash_command import SlashCommand, SlashCommandRegistry, SlashCommandResolver

        async def handler(args, ctx):
            from crescent.models.process import ProcessResult
            return ProcessResult(type="slash_command", content="ok")

        registry = SlashCommandRegistry()
        registry.register(
            SlashCommand(name="theme", description="主题", handler=handler, channels=["web"])
        )
        registry.register(SlashCommand(name="tasks", description="任务", handler=handler))
        resolver = SlashCommandResolver(registry)

        # web-only 指令在 IM 渠道降级
        assert await resolver.resolve("/theme dark", self._ctx(channel="qq")) is None
        # 在 Web 渠道正常命中
        assert await resolver.resolve("/theme dark", self._ctx(channel="web")) is not None
        # 全渠道指令在 IM 渠道命中
        assert await resolver.resolve("/tasks", self._ctx(channel="qq")) is not None

    def test_list_enabled_channel_filter(self, app_with_config):
        """list_enabled 按渠道过滤；不传渠道返回全部。"""
        from crescent.core.slash_command import SlashCommand, SlashCommandRegistry

        async def handler(args, ctx):
            from crescent.models.process import ProcessResult
            return ProcessResult(type="slash_command", content="ok")

        registry = SlashCommandRegistry()
        registry.register(SlashCommand(name="a", description="a", handler=handler))
        registry.register(
            SlashCommand(name="b", description="b", handler=handler, channels=["web"])
        )

        assert [c.name for c in registry.list_enabled()] == ["a", "b"]
        assert [c.name for c in registry.list_enabled(channel="web")] == ["a", "b"]
        assert [c.name for c in registry.list_enabled(channel="qq")] == ["a"]


# ═══════════════════════════════════════════════════════════════════════════════
# API 端点测试
# ═══════════════════════════════════════════════════════════════════════════════


class TestSlashCommandsAPI:
    """GET /api/slash-commands 端点测试。"""

    @pytest.mark.asyncio
    async def test_list_slash_commands_api(self, client: AsyncClient):
        """返回指令列表，每个元素含 name 和 description。"""
        resp = await client.get("/api/slash-commands")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        # 内置指令应全部存在
        names = [c["name"] for c in data]
        for builtin in ("help", "clear", "theme", "status", "workspace", "tasks", "stop"):
            assert builtin in names, f"缺少内置指令: /{builtin}"
        # 每个指令应有 description 与 channels 字段
        for cmd in data:
            assert "name" in cmd
            assert "description" in cmd
            assert "channels" in cmd

    @pytest.mark.asyncio
    async def test_list_slash_commands_channel_filter(self, client: AsyncClient):
        """channel 参数过滤：IM 渠道不含 web-only 指令。"""
        resp = await client.get("/api/slash-commands", params={"channel": "qq"})
        assert resp.status_code == 200
        names = [c["name"] for c in resp.json()]
        assert "theme" not in names
        assert "workspace" not in names
        assert "help" in names
        assert "tasks" in names

        resp_web = await client.get("/api/slash-commands", params={"channel": "web"})
        names_web = [c["name"] for c in resp_web.json()]
        assert "theme" in names_web


# ═══════════════════════════════════════════════════════════════════════════════
# 内置指令 handler 测试（新指令集，见 docs/设计文档/IM端斜杠指令设计.md §4）
# ═══════════════════════════════════════════════════════════════════════════════


from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from crescent.core.slash_command import SlashCommandContext, SlashCommandRegistry
from crescent.models.schedule import ScheduledTask


def _ctx(session_id: str = "s1", channel: str = "qq") -> SlashCommandContext:
    return SlashCommandContext(session_id=session_id, channel_type=channel)


class FakeScheduler:
    """SchedulerAgent 测试替身（覆盖 /remind、/cron 用到的接口）。"""

    def __init__(self):
        self.tasks: dict[str, ScheduledTask] = {}
        self._seq = 0

    async def add_task(self, task: ScheduledTask) -> ScheduledTask:
        if not task.schedule_id:
            self._seq += 1
            task.schedule_id = f"rm{self._seq:03d}xyzabcdef"
        self.tasks[task.schedule_id] = task
        return task

    async def remove_task(self, task_id: str) -> bool:
        return self.tasks.pop(task_id, None) is not None

    async def toggle_task(self, task_id: str):
        task = self.tasks.get(task_id)
        if task:
            task.enabled = not task.enabled
        return task

    def list_tasks(self) -> list[ScheduledTask]:
        return list(self.tasks.values())

    def get_task(self, task_id: str):
        return self.tasks.get(task_id)


def _builtin_registry(components: dict | None = None, storage=None):
    """注册全套内置指令，返回 (registry, ctx)。components 缺省全 None。"""
    from crescent.core.slash_builtin import register_builtin_commands

    getter = (components or {}).get
    registry = SlashCommandRegistry()
    register_builtin_commands(
        registry=registry,
        config_manager=MagicMock(),
        storage_manager=storage or AsyncMock(),
        get_component=getter,
    )
    return registry


class TestClearCommand:
    """/clear 清空会话历史、压缩记录与 NOTE 池。"""

    @pytest.mark.asyncio
    async def test_clears_storage_and_note_pool(self):
        storage = AsyncMock()
        cm = AsyncMock()
        registry = _builtin_registry({"context_manager": cm}, storage=storage)

        result = await registry.get("clear").handler([], _ctx())

        storage.clear_session_messages.assert_awaited_once_with("s1")
        cm.clear_note_pool.assert_awaited_once_with("s1")
        assert "已清除" in result.content

    @pytest.mark.asyncio
    async def test_works_without_context_manager(self):
        storage = AsyncMock()
        registry = _builtin_registry(storage=storage)

        result = await registry.get("clear").handler([], _ctx())

        storage.clear_session_messages.assert_awaited_once_with("s1")
        assert "已清除" in result.content


class TestTasksCommand:
    """/tasks 任务一览。"""

    @pytest.mark.asyncio
    async def test_lists_running_waiting_and_recent(self):
        tr = MagicMock()
        tr.get_running_tasks.return_value = [
            SimpleNamespace(
                task_id="aaaa1111-0000",
                description="整理会议纪要",
                current_loop=3,
                started_at="",
            )
        ]
        tq = MagicMock()
        tq.get_waiting_for_session.return_value = [
            SimpleNamespace(task_id="bbbb2222-0000", description="抓取数据", enqueued_at="")
        ]
        storage = AsyncMock()
        storage.get_recent_messages.return_value = [
            {"role": "user", "content": "hi"},
            {
                "type": "task_result",
                "task_id": "cccc3333-0000",
                "description": "生成周报",
                "elapsed": "1m 20s",
            },
        ]
        registry = _builtin_registry(
            {"task_registry": tr, "task_queue": tq, "storage_manager": storage}
        )

        result = await registry.get("tasks").handler([], _ctx())
        # 运行中/排队连续编号
        assert "▶ 运行中" in result.content
        assert "1. [#aaaa11] 整理会议纪要" in result.content
        assert "⏳ 排队" in result.content
        assert "2. [#bbbb22] 抓取数据" in result.content
        assert "✅ 最近完成" in result.content
        assert "生成周报" in result.content
        tr.get_running_tasks.assert_called_with("default", session_id="s1")

    @pytest.mark.asyncio
    async def test_empty_has_deterministic_output(self):
        tr = MagicMock()
        tr.get_running_tasks.return_value = []
        tq = MagicMock()
        tq.get_waiting_for_session.return_value = []
        registry = _builtin_registry(
            {"task_registry": tr, "task_queue": tq, "storage_manager": AsyncMock()}
        )

        result = await registry.get("tasks").handler([], _ctx())
        assert "当前没有运行中或排队的任务" in result.content


class TestStopCommand:
    """/stop 停止任务。"""

    @pytest.mark.asyncio
    async def test_stop_single_running_without_args(self):
        tr = MagicMock()
        tr.get_running_tasks.return_value = [
            SimpleNamespace(task_id="aaaa1111-0000", description="跑长任务", current_loop=1)
        ]
        tq = MagicMock()
        tq.get_waiting_for_session.return_value = []
        tq.cancel_task = AsyncMock(return_value=True)
        registry = _builtin_registry({"task_registry": tr, "task_queue": tq})

        result = await registry.get("stop").handler([], _ctx())
        tq.cancel_task.assert_awaited_once_with("aaaa1111-0000")
        assert result.content.startswith("✅ 已停止 [#aaaa11] 跑长任务")

    @pytest.mark.asyncio
    async def test_stop_no_tasks(self):
        tr = MagicMock()
        tr.get_running_tasks.return_value = []
        tq = MagicMock()
        tq.get_waiting_for_session.return_value = []
        registry = _builtin_registry({"task_registry": tr, "task_queue": tq})

        result = await registry.get("stop").handler([], _ctx())
        assert "没有运行中的任务" in result.content

    @pytest.mark.asyncio
    async def test_stop_multiple_running_lists_choices(self):
        tr = MagicMock()
        tr.get_running_tasks.return_value = [
            SimpleNamespace(task_id="aaaa1111-0000", description="任务A", current_loop=1),
            SimpleNamespace(task_id="bbbb2222-0000", description="任务B", current_loop=1),
        ]
        tq = MagicMock()
        tq.get_waiting_for_session.return_value = []
        tq.cancel_task = AsyncMock(return_value=True)
        registry = _builtin_registry({"task_registry": tr, "task_queue": tq})

        result = await registry.get("stop").handler([], _ctx())
        tq.cancel_task.assert_not_awaited()
        assert "请选择" in result.content
        assert "/stop <序号>" in result.content

    @pytest.mark.asyncio
    async def test_stop_by_index_covers_waiting(self):
        """序号与 /tasks 一致：运行中在前、排队在后。"""
        tr = MagicMock()
        tr.get_running_tasks.return_value = [
            SimpleNamespace(task_id="aaaa1111-0000", description="任务A", current_loop=1)
        ]
        tq = MagicMock()
        tq.get_waiting_for_session.return_value = [
            SimpleNamespace(task_id="bbbb2222-0000", description="排队B", enqueued_at="")
        ]
        tq.cancel_task = AsyncMock(return_value=True)
        registry = _builtin_registry({"task_registry": tr, "task_queue": tq})

        result = await registry.get("stop").handler(["2"], _ctx())
        tq.cancel_task.assert_awaited_once_with("bbbb2222-0000")
        assert "已停止" in result.content

    @pytest.mark.asyncio
    async def test_stop_by_id_prefix(self):
        tr = MagicMock()
        tr.get_running_tasks.return_value = []
        tq = MagicMock()
        tq.get_waiting_for_session.return_value = [
            SimpleNamespace(task_id="bbbb2222-0000", description="排队B", enqueued_at="")
        ]
        tq.cancel_task = AsyncMock(return_value=True)
        registry = _builtin_registry({"task_registry": tr, "task_queue": tq})

        result = await registry.get("stop").handler(["bbbb"], _ctx())
        tq.cancel_task.assert_awaited_once_with("bbbb2222-0000")
        assert "已停止" in result.content

    @pytest.mark.asyncio
    async def test_stop_index_out_of_range(self):
        tr = MagicMock()
        tr.get_running_tasks.return_value = []
        tq = MagicMock()
        tq.get_waiting_for_session.return_value = []
        registry = _builtin_registry({"task_registry": tr, "task_queue": tq})

        result = await registry.get("stop").handler(["5"], _ctx())
        assert "序号超出范围" in result.content


class TestQueueCommand:
    """/queue 排队任务管理。"""

    @pytest.mark.asyncio
    async def test_queue_list(self):
        tq = MagicMock()
        tq.get_waiting_for_session.return_value = [
            SimpleNamespace(task_id="bbbb2222-0000", description="抓取数据", enqueued_at="")
        ]
        registry = _builtin_registry({"task_queue": tq})

        result = await registry.get("queue").handler([], _ctx())
        assert "排队任务（1）" in result.content
        assert "1. [#bbbb22] 抓取数据" in result.content

    @pytest.mark.asyncio
    async def test_queue_cancel(self):
        tq = MagicMock()
        tq.get_waiting_for_session.return_value = [
            SimpleNamespace(task_id="bbbb2222-0000", description="抓取数据", enqueued_at="")
        ]
        tq.cancel_task = AsyncMock(return_value=True)
        registry = _builtin_registry({"task_queue": tq})

        result = await registry.get("queue").handler(["cancel", "1"], _ctx())
        tq.cancel_task.assert_awaited_once_with("bbbb2222-0000")
        assert "已取消排队任务" in result.content

    @pytest.mark.asyncio
    async def test_queue_edit(self):
        tq = MagicMock()
        tq.get_waiting_for_session.return_value = [
            SimpleNamespace(task_id="bbbb2222-0000", description="旧描述", enqueued_at="")
        ]
        tq.update_waiting_task = AsyncMock(return_value=True)
        registry = _builtin_registry({"task_queue": tq})

        result = await registry.get("queue").handler(["edit", "1", "改成", "抓A公司"], _ctx())
        tq.update_waiting_task.assert_awaited_once_with("bbbb2222-0000", "改成 抓A公司")
        assert "已更新排队任务" in result.content

    @pytest.mark.asyncio
    async def test_queue_empty(self):
        tq = MagicMock()
        tq.get_waiting_for_session.return_value = []
        registry = _builtin_registry({"task_queue": tq})

        result = await registry.get("queue").handler([], _ctx())
        assert "没有排队任务" in result.content


class TestRemindCommand:
    """/remind 一次性提醒。"""

    @pytest.mark.asyncio
    async def test_remind_relative_time(self):
        from datetime import datetime, timedelta

        sched = FakeScheduler()
        registry = _builtin_registry({"scheduler_agent": sched})

        result = await registry.get("remind").handler(["30m", "站起来走走"], _ctx())
        assert "提醒已创建" in result.content
        assert "站起来走走" in result.content
        created = list(sched.tasks.values())[0]
        assert created.task_type == "once"
        assert created.target_channel == "auto"
        run_at = datetime.fromisoformat(created.run_at)
        expected = datetime.now() + timedelta(minutes=30)
        assert abs((run_at - expected).total_seconds()) < 60

    @pytest.mark.asyncio
    async def test_remind_invalid_time(self):
        registry = _builtin_registry({"scheduler_agent": FakeScheduler()})

        result = await registry.get("remind").handler(["下周三", "开会"], _ctx())
        assert "无法识别时间" in result.content

    @pytest.mark.asyncio
    async def test_remind_missing_content(self):
        registry = _builtin_registry({"scheduler_agent": FakeScheduler()})

        result = await registry.get("remind").handler(["30m"], _ctx())
        assert "请加上提醒内容" in result.content

    @pytest.mark.asyncio
    async def test_remind_list_and_del(self):
        sched = FakeScheduler()
        registry = _builtin_registry({"scheduler_agent": sched})

        await registry.get("remind").handler(["30m", "任务一"], _ctx())
        await registry.get("remind").handler(["2h", "任务二"], _ctx())

        listed = await registry.get("remind").handler(["list"], _ctx())
        assert "待触发提醒（2）" in listed.content
        assert "任务一" in listed.content

        deleted = await registry.get("remind").handler(["del", "rm001"], _ctx())
        assert "已删除提醒" in deleted.content
        assert len(sched.tasks) == 1

    @pytest.mark.asyncio
    async def test_remind_tomorrow_time(self):
        from datetime import datetime

        sched = FakeScheduler()
        registry = _builtin_registry({"scheduler_agent": sched})

        result = await registry.get("remind").handler(
            ["tomorrow", "09:00", "给房东发消息"], _ctx()
        )
        assert "提醒已创建" in result.content
        run_at = datetime.fromisoformat(list(sched.tasks.values())[0].run_at)
        assert run_at > datetime.now()
        assert run_at.hour == 9 and run_at.minute == 0


class TestCronCommand:
    """/cron 周期任务管理。"""

    @pytest.mark.asyncio
    async def test_cron_add_alias(self):
        sched = FakeScheduler()
        registry = _builtin_registry({"scheduler_agent": sched})

        result = await registry.get("cron").handler(["add", "daily@8:00", "播报天气"], _ctx())
        assert "周期任务已创建" in result.content
        created = list(sched.tasks.values())[0]
        assert created.cron_expression == "0 8 * * *"
        assert created.task_type == "recurring"

    @pytest.mark.asyncio
    async def test_cron_add_bare_expression(self):
        sched = FakeScheduler()
        registry = _builtin_registry({"scheduler_agent": sched})

        result = await registry.get("cron").handler(
            ["add", "0", "8", "*", "*", "*", "播报天气"], _ctx()
        )
        assert "周期任务已创建" in result.content
        assert list(sched.tasks.values())[0].cron_expression == "0 8 * * *"

    @pytest.mark.asyncio
    async def test_cron_add_invalid(self):
        registry = _builtin_registry({"scheduler_agent": FakeScheduler()})

        result = await registry.get("cron").handler(["add", "daily@99:99", "x"], _ctx())
        assert "无效的 cron 表达式" in result.content

    @pytest.mark.asyncio
    async def test_cron_list_toggle_del(self):
        sched = FakeScheduler()
        registry = _builtin_registry({"scheduler_agent": sched})
        await registry.get("cron").handler(["add", "daily@8:00", "播报天气"], _ctx())

        listed = await registry.get("cron").handler(["list"], _ctx())
        assert "周期任务（1）" in listed.content
        assert "✅" in listed.content

        off = await registry.get("cron").handler(["off", "rm001"], _ctx())
        assert "已暂停" in off.content
        assert list(sched.tasks.values())[0].enabled is False

        on = await registry.get("cron").handler(["on", "rm001"], _ctx())
        assert "已启用" in on.content

        deleted = await registry.get("cron").handler(["del", "rm001"], _ctx())
        assert "已删除周期任务" in deleted.content
        assert not sched.tasks


class TestSkillsCommand:
    """/skills 已启用技能。"""

    @pytest.mark.asyncio
    async def test_skills_list(self):
        sm = MagicMock()
        sm.get_all_skills.return_value = [
            SimpleNamespace(name="reminder-creator", description="帮助用户创建定时提醒"),
            SimpleNamespace(name="morning-brief", description="每日早安播报"),
        ]
        registry = _builtin_registry({"skill_manager": sm})

        result = await registry.get("skills").handler([], _ctx())
        assert "已启用技能（2）" in result.content
        assert "- morning-brief — 每日早安播报" in result.content
        assert "- reminder-creator" in result.content

    @pytest.mark.asyncio
    async def test_skills_empty(self):
        sm = MagicMock()
        sm.get_all_skills.return_value = []
        registry = _builtin_registry({"skill_manager": sm})

        result = await registry.get("skills").handler([], _ctx())
        assert "暂无已启用技能" in result.content


class TestStatusCommand:
    """/status 系统概况（对齐 Web 系统页概况 Tab）。"""

    @pytest.mark.asyncio
    async def test_status_with_components(self):
        tq = MagicMock()
        tq.get_queue_status.return_value = {"running": 1, "waiting": 2}
        tq.get_waiting_tasks.return_value = []
        engine = MagicMock()
        engine.get_stats.return_value = {
            "total_call_count": 128,
            "success_rate": 0.98,
            "p95_first_token_ms": 1200,
            "total_tokens": 45200,
            "total_fail": 2,
            "cache_hit_rate": 0.76,
        }
        registry = _builtin_registry({"task_queue": tq, "llm_engine": engine})

        result = await registry.get("status").handler([], _ctx())
        assert "系统概况" in result.content
        assert "运行 1 · 排队 2" in result.content
        assert "调用 128 · 成功率 98%" in result.content
        assert "降级 2" in result.content
        assert "45.2k" in result.content
        assert "76%" in result.content
        # 无 markdown 语法
        assert "**" not in result.content

    @pytest.mark.asyncio
    async def test_status_without_components_degrades(self):
        registry = _builtin_registry({})

        result = await registry.get("status").handler([], _ctx())
        assert "系统概况" in result.content
        assert "—" in result.content


class TestBuiltinRegistration:
    """内置指令注册完整性。"""

    def test_all_commands_registered(self):
        registry = _builtin_registry({})
        names = [c.name for c in registry.list_all()]
        for expected in (
            "help", "tasks", "stop", "queue", "remind", "cron",
            "skills", "clear", "status", "theme", "workspace",
        ):
            assert expected in names

    @pytest.mark.asyncio
    async def test_help_filters_by_channel(self):
        registry = _builtin_registry({})

        im_help = await registry.get("help").handler([], _ctx(channel="qq"))
        assert "/theme" not in im_help.content
        assert "/tasks" in im_help.content
        assert "/remind" in im_help.content

        web_help = await registry.get("help").handler([], _ctx(channel="web"))
        assert "/theme" in web_help.content
