"""MCP 调用失败自愈测试 — 自动重连（e）与清单自愈（c）。

覆盖两类失败的分类与恢复动作：
- 传输层断开（连接关闭 / 流异常）→ 重连（含重新发现）+ 重试一次，带冷却；
- 服务端业务错误（连接完好）→ 原地刷新方法清单；清单变了就让模型重查，没变则原样回灌。

关键点：**不能用异常类型区分**——SDK 的 MCPError 同时表示 error response / read timeout /
connection closed，必须按 code 判定（-32000 连接关闭 / -32001 读超时 / 其余为业务错误）。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("mcp.shared.exceptions")

from mcp.shared.exceptions import MCPError  # noqa: E402

from crescent.capability.extension.mcp_client import (  # noqa: E402
    _RECONNECT_COOLDOWN_SECONDS,
    _REFRESH_COOLDOWN_SECONDS,
    MCPClient,
)

SERVER = "srv"


def _tool(name: str, description: str = "d", schema: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        description=description,
        inputSchema=schema or {"type": "object", "properties": {}},
    )


def _ok(name: str, args: dict) -> SimpleNamespace:
    return SimpleNamespace(content=[SimpleNamespace(text="done", data=None)], is_error=False)


def _business_error(code: int = -32602, message: str = "Unknown tool: gone"):
    def _raise(name: str, args: dict):
        raise MCPError(code=code, message=message)

    return _raise


def _transport_break(name: str, args: dict):
    raise RuntimeError("stream closed")


def _connection_closed(name: str, args: dict):
    raise MCPError(code=-32000, message="Connection closed")


def _timeout(name: str, args: dict):
    raise TimeoutError("too slow")


class _FakeSession:
    """MCP ClientSession 替身：只实现 call_tool / list_tools 与上下文协议。"""

    def __init__(self, tools_provider: Any, behavior: Any) -> None:
        # 用 provider 而非快照：原地刷新（不重连）必须能读到服务端**当前**的方法表
        self._tools_provider = tools_provider
        self._behavior = behavior
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name: str, arguments: dict | None = None):
        self.calls.append((name, arguments or {}))
        return self._behavior(name, arguments or {})

    async def list_tools(self):
        return SimpleNamespace(tools=list(self._tools_provider()))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False


class _Rig:
    """一个"已连接"的 MCPClient：假连接器在每次重连时换一个新会话。"""

    def __init__(self, tools: list[SimpleNamespace], behavior: Any) -> None:
        self.server_tools = tools
        self.behavior = behavior
        self.sessions: list[_FakeSession] = []
        self.connect_calls = 0
        self.connect_fails = False
        self.changed_events: list[int] = []

        self.client = MCPClient(
            {
                "enabled": True,
                "servers": {
                    SERVER: {
                        "transport": "streamable-http",
                        "url": "http://127.0.0.1:1/mcp",
                        "timeout": 5,
                        "enabled": True,
                    }
                },
            }
        )
        self.fake_connect = self._make_connect()
        self.client._connect_server = self.fake_connect  # type: ignore[method-assign]
        self.client.set_tools_changed_callback(lambda: self.changed_events.append(1))

    def _make_connect(self):
        async def _fake_connect(name: str, config: Any):
            self.connect_calls += 1
            if self.connect_fails:
                self.client._sessions.pop(name, None)
                return []
            session = _FakeSession(lambda: self.server_tools, self.behavior)
            self.sessions.append(session)
            self.client._sessions[name] = session
            return await self.client._discover_tools(name, session)

        return _fake_connect

    async def start(self) -> None:
        await self.client.connect_server(SERVER)

    def break_connector(self) -> None:
        """让后续（自动/手动）重连一律失败。"""
        self.connect_fails = True

    @property
    def live_session(self) -> _FakeSession:
        return self.client._sessions[SERVER]


def _fail_first(n: int) -> Any:
    """前 n 次调用走传输层失败，之后成功——模拟"重连时服务器已恢复"。"""
    remaining = {"n": n}

    def behavior(name: str, args: dict):
        if remaining["n"] > 0:
            remaining["n"] -= 1
            return _transport_break(name, args)
        return _ok(name, args)

    return behavior


# ── (e) 自动重连 ─────────────────────────────────────────────────────────────


class TestAutoReconnect:
    async def test_reconnects_and_retries_once(self):
        """传输层断开 → 重连（换新会话）→ 重试一次成功，调用方拿到正常结果。"""
        rig = _Rig([_tool("ping")], _fail_first(1))
        await rig.start()
        assert rig.connect_calls == 1

        result = await rig.client.call_tool(f"mcp_{SERVER}_ping", {})
        assert result == "done"
        assert rig.connect_calls == 2, "应重连一次"
        assert len(rig.sessions) == 2, "重连应换上新会话"
        assert len(rig.sessions[0].calls) == 1 and len(rig.sessions[1].calls) == 1, (
            "应各调用一次（失败一次 + 重试一次）"
        )

    async def test_reconnect_failure_reports_clearly(self):
        """重连后仍不可用 → 明确报「不可用」并给出下一步，且不抛异常。"""
        rig = _Rig([_tool("ping")], _transport_break)
        await rig.start()
        rig.break_connector()

        result = await rig.client.call_tool(f"mcp_{SERVER}_ping", {})
        # 失败必须带 `[MCP Error]` 前缀：适配器只据此判定 success=False
        assert result.startswith("[MCP Error]"), result
        assert "不可用" in result
        assert "自动重连失败" in result
        assert "mcp_servers" in result

    async def test_reconnect_cooldown_limits_flaky_server(self):
        """能连上但每次调用都断的服务器：重连限频，避免每次调用都重起一次进程。

        限频依据必须是「最近一次传输层失败的时刻」——若只看"上次重连是否成功"，
        重连成功后就清掉冷却，下一次失败又会重连，形成进程风暴。
        """
        rig = _Rig([_tool("ping")], _transport_break)
        await rig.start()

        first = await rig.client.call_tool(f"mcp_{SERVER}_ping", {})
        after_first = rig.connect_calls
        second = await rig.client.call_tool(f"mcp_{SERVER}_ping", {})

        assert "自动重连后仍失败" in first  # 重连成功但调用又断
        assert "秒内不再自动重试" in second
        assert rig.connect_calls == after_first == 2, "初始连接 1 次 + 首次自愈重连 1 次"

    async def test_explicit_connect_clears_cooldown(self):
        """手动重连不受自愈冷却限制（用户操作不应被自动退避挡住）。"""
        rig = _Rig([_tool("ping")], _transport_break)
        await rig.start()
        await rig.client.call_tool(f"mcp_{SERVER}_ping", {})
        assert SERVER in rig.client._reconnect_blocked_until

        await rig.client.connect_server(SERVER)  # 显式重连
        assert SERVER not in rig.client._reconnect_blocked_until

    async def test_skips_reconnect_when_session_already_replaced(self):
        """并发调用下：期间已被他人重连，就直接用新会话重试，不重复重连。"""
        rig = _Rig([_tool("ping")], _transport_break)
        await rig.start()

        # 模拟"另一个调用已完成重连"：会话被换掉，且新会话工作正常
        rig.behavior = _ok
        rig.client._sessions[SERVER] = _FakeSession(lambda: rig.server_tools, _ok)

        result = await rig.client.call_tool(f"mcp_{SERVER}_ping", {})
        assert result == "done"
        assert rig.connect_calls == 1, "不应再发起重连"

    async def test_timeout_does_not_trigger_reconnect(self):
        """工具自身超时 ≠ 连接坏：不重连，避免慢工具导致重连风暴。"""
        rig = _Rig([_tool("slow")], _timeout)
        await rig.start()
        result = await rig.client.call_tool(f"mcp_{SERVER}_slow", {})
        assert "超时" in result
        assert rig.connect_calls == 1

    async def test_failures_are_reported_as_failure_not_success(self):
        """失败文本必须带 `[MCP Error]` 前缀，经适配器后应成为 success=False。

        历史上超时/未连接等分支用 `Error:` 前缀，适配器不认，于是"调用失败"被上报
        成"成功且结果是一段错误文本"——前端显示绿色、循环守卫的失败风暴也数不到。
        """
        from pathlib import Path

        from crescent.capability.tool.base import ToolContext
        from crescent.capability.tool.mcp_bridge import MCPToolAdapter

        rig = _Rig([_tool("slow")], _timeout)
        await rig.start()
        adapter = MCPToolAdapter(rig.client.list_tools()[0], rig.client)
        ctx = ToolContext(data_dir=Path("/tmp"))
        result = await adapter.execute({}, ctx)
        assert result.success is False
        assert "超时" in (result.error or "")

    async def test_connection_closed_code_is_transport(self):
        """-32000（连接关闭）必须走重连，而不是被当成业务错误去刷新清单。"""
        remaining = {"n": 1}

        def behavior(name, args):
            if remaining["n"]:
                remaining["n"] -= 1
                return _connection_closed(name, args)
            return _ok(name, args)

        rig = _Rig([_tool("ping")], behavior)
        await rig.start()
        assert await rig.client.call_tool(f"mcp_{SERVER}_ping", {}) == "done"
        assert rig.connect_calls == 2

    async def test_reconnect_resyncs_registry(self):
        """重连可能带出新工具集 → 必须回调工具层重同步注册表。"""
        rig = _Rig([_tool("ping")], _fail_first(1))
        await rig.start()
        assert rig.changed_events == []

        rig.server_tools = [_tool("ping"), _tool("pong")]  # 重启后服务器多了一个方法
        await rig.client.call_tool(f"mcp_{SERVER}_ping", {})
        assert rig.changed_events, "重连后应触发工具集变化回调"
        assert {t.tool_name for t in rig.client.list_tools()} == {"ping", "pong"}


class TestReconnectWhenDisconnected:
    """连接已丢失（会话不在）时的主动自愈——工具层会先 try_reconnect 再拒绝。"""

    async def test_try_reconnect_restores_server(self):
        rig = _Rig([_tool("ping")], _ok)
        await rig.start()
        rig.client._sessions.pop(SERVER)  # 模拟会话已丢失

        assert await rig.client.try_reconnect(SERVER) is True
        assert rig.connect_calls == 2
        assert await rig.client.call_tool(f"mcp_{SERVER}_ping", {}) == "done"

    async def test_try_reconnect_skips_disabled_server(self):
        """停用的服务器不该被自动重连（配置明确不允许）。"""
        rig = _Rig([_tool("ping")], _ok)
        await rig.start()
        rig.client._sessions.pop(SERVER)
        rig.client._config["servers"][SERVER]["enabled"] = False

        assert await rig.client.try_reconnect(SERVER) is False
        assert rig.connect_calls == 1, "停用的服务器不应触发连接"

    async def test_try_reconnect_respects_cooldown(self):
        rig = _Rig([_tool("ping")], _ok)
        await rig.start()
        rig.break_connector()
        rig.client._sessions.pop(SERVER)

        assert await rig.client.try_reconnect(SERVER) is False
        attempts = rig.connect_calls
        assert await rig.client.try_reconnect(SERVER) is False
        assert rig.connect_calls == attempts, "冷却期内不应重复尝试"

    async def test_mcp_call_recovers_disconnected_server(self, tmp_path):
        """端到端：会话丢失后 mcp_call 不应直接拒绝，而应先自愈再路由。"""
        from crescent.capability.tool.mcp_bridge import MCPToolAdapter
        from crescent.capability.tool.tool_filter import ToolFilter
        from crescent.capability.tool.tool_manager import ToolManager
        from crescent.capability.tool.tool_registry import ToolRegistry
        from crescent.core.event_bus import EventBus

        rig = _Rig([_tool("ping")], _ok)
        await rig.start()
        schema = rig.client.list_tools()[0]
        rig.client._sessions.pop(SERVER)

        registry = ToolRegistry()
        manager = ToolManager(
            registry, ToolFilter(registry), EventBus(), data_dir=str(tmp_path)
        )
        manager.register_builtin_tools()
        manager.set_extra("mcp_client", rig.client)

        adapter = MCPToolAdapter(schema, rig.client)
        seen: list[dict] = []

        async def _capture(params, ctx):
            seen.append(params)
            return await MCPToolAdapter.execute(adapter, params, ctx)

        adapter.execute = _capture  # type: ignore[method-assign]
        manager.register_tool(adapter)

        result = await manager.execute(
            "mcp_call", {"call_type": f"mcp_{SERVER}_ping"}, "t-1", task_metadata={"source": "web"}
        )
        assert result.success, result.error
        assert seen == [{}]
        assert rig.connect_calls == 2, "应先自愈重连再路由"


# ── (c) 业务错误 → 清单自愈 ──────────────────────────────────────────────────


class TestMethodListSelfHeal:
    async def test_changed_list_tells_model_to_requery(self):
        """服务端报错 + 本地清单确实变了 → 提示模型重查，并同步注册表。"""
        rig = _Rig([_tool("old_method")], _business_error())
        await rig.start()

        rig.server_tools = [_tool("new_method")]  # 服务端方法已改名
        result = await rig.client.call_tool(f"mcp_{SERVER}_old_method", {})

        assert result.startswith("[MCP Error]")
        assert "方法清单已变化" in result
        assert "mcp_tools" in result  # 明确告诉模型下一步怎么做
        assert rig.changed_events, "清单变化应触发注册表重同步"
        assert [t.tool_name for t in rig.client.list_tools()] == ["new_method"], (
            "已删除的方法必须从本地清单中清掉"
        )
        assert rig.connect_calls == 1, "业务错误不该触发重连"

    async def test_unchanged_list_passes_server_error_through(self):
        """清单没变 → 属参数问题，原样回灌服务端错误，不误导模型去重查。"""
        rig = _Rig([_tool("ping")], _business_error(-32602, "Invalid params: 'repo' is required"))
        await rig.start()
        result = await rig.client.call_tool(f"mcp_{SERVER}_ping", {})
        assert result == "[MCP Error] Invalid params: 'repo' is required"
        assert rig.changed_events == []

    async def test_refresh_cooldown_limits_repeated_refresh(self):
        """参数错误反复发生时，清单刷新受冷却限制（不每次调用都多一次 tools/list）。"""
        rig = _Rig([_tool("ping")], _business_error())
        await rig.start()

        list_calls = {"n": 0}
        session = rig.live_session
        original = session.list_tools

        async def _counting_list_tools():
            list_calls["n"] += 1
            return await original()

        session.list_tools = _counting_list_tools  # type: ignore[method-assign]

        await rig.client.call_tool(f"mcp_{SERVER}_ping", {})
        await rig.client.call_tool(f"mcp_{SERVER}_ping", {})
        assert list_calls["n"] == 1, "冷却期内第二次调用不应再刷新"

    async def test_removed_method_disappears_from_list(self):
        """原地刷新必须清掉服务端已删除的方法（否则模型照旧清单调用必失败）。"""
        rig = _Rig([_tool("a"), _tool("b")], _business_error())
        await rig.start()
        assert {t.tool_name for t in rig.client.list_tools()} == {"a", "b"}

        rig.server_tools = [_tool("a")]
        await rig.client.call_tool(f"mcp_{SERVER}_a", {})
        assert {t.tool_name for t in rig.client.list_tools()} == {"a"}

    async def test_is_error_result_is_method_level(self):
        """工具返回 is_error=True（非异常）同样属业务层：走清单刷新判定，不重连。"""

        def behavior(name, args):
            return SimpleNamespace(
                content=[SimpleNamespace(text="boom", data=None)], is_error=True
            )

        rig = _Rig([_tool("ping")], behavior)
        await rig.start()
        result = await rig.client.call_tool(f"mcp_{SERVER}_ping", {})
        assert result == "[MCP Error] boom"
        assert rig.connect_calls == 1

    def test_cooldown_constants_are_positive(self):
        assert _RECONNECT_COOLDOWN_SECONDS > 0
        assert _REFRESH_COOLDOWN_SECONDS > 0
        assert _RECONNECT_COOLDOWN_SECONDS > _REFRESH_COOLDOWN_SECONDS


# ── 错误码/文本解析（兼容两代 SDK）────────────────────────────────────────────


class TestErrorIntrospection:
    def test_reads_2x_attributes(self):
        from crescent.capability.extension.mcp_client import _mcp_error_code, _mcp_error_message

        exc = MCPError(code=-32602, message="bad args")
        assert _mcp_error_code(exc) == -32602
        assert _mcp_error_message(exc) == "bad args"

    def test_reads_1x_nested_error(self):
        from crescent.capability.extension.mcp_client import _mcp_error_code, _mcp_error_message

        class _Legacy(Exception):
            def __init__(self) -> None:
                self.error = SimpleNamespace(code=-32601, message="Method not found")

        assert _mcp_error_code(_Legacy()) == -32601
        assert _mcp_error_message(_Legacy()) == "Method not found"

    def test_unknown_shape_degrades(self):
        from crescent.capability.extension.mcp_client import _mcp_error_code, _mcp_error_message

        exc = RuntimeError("plain")
        assert _mcp_error_code(exc) is None
        assert _mcp_error_message(exc) == "plain"
