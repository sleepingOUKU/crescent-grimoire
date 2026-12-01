"""MCP 元工具测试 — mcp_servers / mcp_tools / mcp_call。

覆盖：
- 披露边界：MCP 适配器（source="mcp"）不进任何 LLM 可见集合，三个元工具是 core；
  tools 段对 MCP 运行期增删完全不变（等价于「无 MCP 服务器」的列表）。
- mcp_servers：服务器清单与状态。
- mcp_tools：全部方法的「调用类型 + 调用参数」、单方法查询、停用/未连接/体积上限。
- mcp_call：路由、停用拒绝、工作区黑名单、非 MCP 目标拒绝、args 容错。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from crescent.capability.extension.mcp_client import MCPClient, MCPToolSchema
from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.capability.tool.builtins.mcp_tools import (
    MCPCallTool,
    MCPServersTool,
    MCPToolsTool,
)
from crescent.capability.tool.mcp_bridge import MCPToolAdapter
from crescent.capability.tool.tool_filter import ToolFilter
from crescent.capability.tool.tool_manager import ToolManager
from crescent.capability.tool.tool_registry import ToolRegistry
from crescent.models.tool import ToolCallResult, ToolMeta


def _discovered(
    server: str, tool: str, desc: str = "", schema: dict | None = None
) -> MCPToolSchema:
    return MCPToolSchema(
        server_name=server,
        tool_name=tool,
        description=desc,
        input_schema=schema or {"type": "object", "properties": {}},
    )


def _make_client(
    servers: dict[str, dict[str, Any]],
    discovered: list[MCPToolSchema] | None = None,
    connected: list[str] | None = None,
    *,
    enabled: bool = True,
) -> MCPClient:
    """构造不连网的 MCPClient：直接注入配置、已发现 schema 与会话集合。

    `_tools` = 当前可用（连接中才有），`_known_schemas` = 最后已知（停用后仍在），
    与真实路径（_discover_tools / _teardown_server）保持同样的分布。
    """
    client = MCPClient({"enabled": enabled, "servers": servers})
    for schema in discovered or []:
        key = f"mcp_{schema.server_name}_{schema.tool_name}"
        client._tools[key] = schema
        client._known_schemas[key] = schema
    for name in connected or []:
        client._sessions[name] = object()
    return client


class _Storage:
    """最小存储替身：只实现工作区读取（tool_bindings 黑名单）。"""

    def __init__(self, tool_bindings: list[str] | None = None) -> None:
        self._bindings = tool_bindings or []

    async def get_workspace(self, workspace_id: str) -> dict:
        return {"workspace_id": workspace_id, "tool_bindings": list(self._bindings)}


class _Manager:
    """最小 ToolManager 替身：记录 mcp_call 的路由目标。"""

    def __init__(self, registry: ToolRegistry, unsupported: set[str] | None = None) -> None:
        self._registry = registry
        self._unsupported = unsupported or set()
        self.routed: list[tuple[str, dict]] = []

    def get_registry(self) -> ToolRegistry:
        return self._registry

    def get_channel_unsupported_names(self, channel: str) -> set[str]:
        return set(self._unsupported)

    async def execute(self, tool_name, params, task_id="", task_metadata=None, session_id=""):
        self.routed.append((tool_name, params))
        return ToolCallResult(success=True, result=f"executed {tool_name}")


def _ctx(
    *,
    client: MCPClient | None = None,
    manager: _Manager | None = None,
    bindings: list[str] | None = None,
    channel: str = "web",
) -> ToolContext:
    return ToolContext(
        data_dir=Path("/tmp"),
        storage_manager=_Storage(bindings),
        extras={
            "mcp_client": client,
            "tool_manager": manager,
            "workspace_id": "ws-1",
            "task_id": "t-1",
            "task_session_id": "s-1",
            "task_metadata": {"source": channel},
        },
    )


class _PlainTool(BaseTool):
    """一个非 MCP 的普通工具，用于验证 mcp_call 不越界路由。"""

    def __init__(self, name: str, source: str = "builtin") -> None:
        self._name = name
        self._source = source

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(name=self._name, source=self._source)

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        return ToolCallResult(success=True, result="ok")


# ── 披露边界 ─────────────────────────────────────────────────────────────────


class TestMcpDisclosure:
    def _registry(self) -> ToolRegistry:
        reg = ToolRegistry()
        reg.register(_PlainTool("file_read"))
        reg.register(_PlainTool("mcp_servers"))
        reg.register(_PlainTool("mcp_tools"))
        reg.register(_PlainTool("mcp_call"))
        return reg

    def test_mcp_tools_are_never_disclosed(self):
        """MCP 适配器不进 LLM 可见集合（native 全量下发的数据来源）。"""
        reg = self._registry()
        reg.register(MCPToolAdapter(_discovered("github", "create_issue"), MCPClient({})))
        names = ToolFilter(reg).get_visible_tool_names()
        assert "mcp_github_create_issue" not in names
        assert {"file_read", "mcp_servers", "mcp_tools", "mcp_call"} <= set(names)

    def test_tools_segment_is_invariant_under_mcp_churn(self):
        """MCP 服务器增删不改动 tools 段——这正是元工具方案要保的不变量。"""
        reg = self._registry()
        baseline = ToolFilter(reg).get_visible_tool_names()

        reg.register(MCPToolAdapter(_discovered("github", "create_issue"), MCPClient({})))
        reg.register(MCPToolAdapter(_discovered("github", "list_issues"), MCPClient({})))
        with_mcp = ToolFilter(reg).get_visible_tool_names()
        assert with_mcp == baseline

        # 模拟重连：按来源整体注销并重建
        reg.unregister_by_source("mcp")
        assert ToolFilter(reg).get_visible_tool_names() == baseline

    def test_intent_matching_skips_mcp_tools(self):
        """文本方言动态层同样不披露 MCP 工具（否则会从另一条路径泄漏）。"""
        reg = self._registry()
        reg.register(MCPToolAdapter(_discovered("github", "create_issue"), MCPClient({})))
        matched = ToolFilter(reg).get_intent_tools("github create_issue mcp", set(), max_count=10)
        assert [t.name for t in matched] == []

    def test_meta_tools_are_core(self):
        for tool in (MCPServersTool(), MCPToolsTool(), MCPCallTool()):
            assert tool.is_core is True
            assert tool.meta.source == "builtin"
            assert tool.meta.category == "mcp"


# ── mcp_servers ─────────────────────────────────────────────────────────────


class TestMcpServersTool:
    async def test_lists_servers_with_state(self):
        client = _make_client(
            {"github": {"transport": "streamable-http", "enabled": True},
             "notion": {"command": "npx", "enabled": False}},
            discovered=[_discovered("github", "create_issue")],
            connected=["github"],
        )
        result = await MCPServersTool().execute({}, _ctx(client=client))
        assert result.success
        assert "github：已连接，1 个方法" in result.result
        assert "notion：已停用，不可调用" in result.result

    async def test_globally_disabled(self):
        result = await MCPServersTool().execute({}, _ctx(client=_make_client({}, enabled=False)))
        assert not result.success
        assert "未启用" in (result.error or "")

    async def test_no_client_injected(self):
        result = await MCPServersTool().execute({}, _ctx(client=None))
        assert not result.success
        assert "未初始化" in (result.error or "")


# ── mcp_tools ───────────────────────────────────────────────────────────────


class TestMcpToolsTool:
    def _client(self) -> MCPClient:
        return _make_client(
            {"github": {"transport": "streamable-http", "enabled": True}},
            discovered=[
                _discovered(
                    "github",
                    "create_issue",
                    "创建一个 issue",
                    {
                        "type": "object",
                        "properties": {
                            "repo": {"type": "string"},
                            "title": {"type": "string"},
                            "state": {"enum": ["open", "closed"]},
                        },
                        "required": ["repo", "title"],
                    },
                ),
                _discovered("github", "list_issues", "列出 issue"),
            ],
            connected=["github"],
        )

    async def test_returns_call_type_and_params(self):
        """结果按「调用类型 + 调用参数」两字段给出，供 mcp_call 直接使用。"""
        result = await MCPToolsTool().execute({"server": "github"}, _ctx(client=self._client()))
        assert result.success
        assert "调用类型: mcp_github_create_issue" in result.result
        expected_params = (
            "调用参数: repo (string, 必填), title (string, 必填), state (enum(open|closed), 可选)"
        )
        assert expected_params in result.result
        assert "调用类型: mcp_github_list_issues" in result.result
        assert "调用参数: （无参数）" in result.result

    async def test_single_method_by_name_or_call_type(self):
        client = self._client()
        by_name = await MCPToolsTool().execute(
            {"server": "github", "method": "list_issues"}, _ctx(client=client)
        )
        by_call_type = await MCPToolsTool().execute(
            {"server": "github", "method": "mcp_github_list_issues"}, _ctx(client=client)
        )
        assert by_name.success and by_call_type.success
        assert "mcp_github_list_issues" in by_name.result
        assert "mcp_github_create_issue" not in by_name.result
        assert by_name.result == by_call_type.result

    async def test_disabled_server_rejected(self):
        client = _make_client(
            {"github": {"transport": "streamable-http", "enabled": False}},
            discovered=[_discovered("github", "create_issue")],
        )
        result = await MCPToolsTool().execute({"server": "github"}, _ctx(client=client))
        assert not result.success
        assert "已被停用" in (result.error or "")

    async def test_unknown_server_lists_candidates(self):
        result = await MCPToolsTool().execute({"server": "nope"}, _ctx(client=self._client()))
        assert not result.success
        assert "github" in (result.error or "")

    async def test_not_connected(self):
        client = _make_client({"github": {"transport": "streamable-http", "enabled": True}})
        result = await MCPToolsTool().execute({"server": "github"}, _ctx(client=client))
        assert not result.success
        assert "未连接" in (result.error or "")

    async def test_workspace_blocked_method_is_flagged(self):
        """工作区黑名单不静默隐藏：标注不可调用，避免 LLM 白试一次。"""
        result = await MCPToolsTool().execute(
            {"server": "github"}, _ctx(client=self._client(), bindings=["mcp_github_create_issue"])
        )
        assert result.success
        assert "在此工作区不可用" in result.result

    async def test_oversized_listing_degrades_to_names(self):
        """超长方法表不整段丢弃：已展开的保留，其余退化为「仅名称」并可单独查。"""
        schemas = [
            _discovered(
                "big",
                f"tool_{i:03d}",
                "x" * 100,
                {
                    "type": "object",
                    "properties": {f"p{j}": {"type": "string"} for j in range(8)},
                    "required": ["p0"],
                },
            )
            for i in range(80)
        ]
        client = _make_client(
            {"big": {"transport": "streamable-http", "enabled": True}},
            discovered=schemas,
            connected=["big"],
        )
        result = await MCPToolsTool().execute({"server": "big"}, _ctx(client=client))
        assert result.success
        # 必须留在单调用渲染预算（tool_result_max_chars=8000）内，否则会被头尾截断切碎
        assert len(result.result) <= 8000
        assert "未展开参数" in result.result


# ── mcp_call ────────────────────────────────────────────────────────────────


class TestMcpCallTool:
    def _client_and_registry(self, *, enabled: bool = True):
        schema = _discovered("github", "create_issue", schema={"type": "object"})
        client = _make_client(
            {"github": {"transport": "streamable-http", "enabled": enabled}},
            discovered=[schema],
            connected=["github"] if enabled else [],
        )
        registry = ToolRegistry()
        if enabled:
            registry.register(MCPToolAdapter(schema, client))
        return client, registry

    async def test_routes_to_registry_tool(self):
        client, registry = self._client_and_registry()
        manager = _Manager(registry)
        result = await MCPCallTool().execute(
            {"call_type": "mcp_github_create_issue", "args": {"repo": "a/b"}},
            _ctx(client=client, manager=manager),
        )
        assert result.success
        assert manager.routed == [("mcp_github_create_issue", {"repo": "a/b"})]

    async def test_missing_call_type(self):
        client, registry = self._client_and_registry()
        result = await MCPCallTool().execute({}, _ctx(client=client, manager=_Manager(registry)))
        assert not result.success
        assert "call_type" in (result.error or "")

    async def test_disabled_server_rejected(self):
        """停用后适配器已从注册表移除，仍要给出「已停用」而不是笼统的未知类型。"""
        client, registry = self._client_and_registry(enabled=False)
        result = await MCPCallTool().execute(
            {"call_type": "mcp_github_create_issue", "args": {}},
            _ctx(client=client, manager=_Manager(registry)),
        )
        assert not result.success
        assert "已被停用" in (result.error or "")

    async def test_unknown_call_type(self):
        client, registry = self._client_and_registry()
        result = await MCPCallTool().execute(
            {"call_type": "mcp_nope_do"}, _ctx(client=client, manager=_Manager(registry))
        )
        assert not result.success
        assert "未知的调用类型" in (result.error or "")

    async def test_non_mcp_target_rejected(self):
        """call_type 只能指向 MCP 适配器，不能借元工具路由到任意内置工具。"""
        client, registry = self._client_and_registry()
        registry.register(_PlainTool("file_write"))
        manager = _Manager(registry)
        result = await MCPCallTool().execute(
            {"call_type": "file_write", "args": {}}, _ctx(client=client, manager=manager)
        )
        assert not result.success
        assert manager.routed == []

    async def test_workspace_blacklist_rejected(self):
        client, registry = self._client_and_registry()
        manager = _Manager(registry)
        result = await MCPCallTool().execute(
            {"call_type": "mcp_github_create_issue", "args": {}},
            _ctx(client=client, manager=manager, bindings=["mcp_github_create_issue"]),
        )
        assert not result.success
        assert "屏蔽" in (result.error or "")
        assert manager.routed == []

    async def test_channel_gate_rejected(self):
        client, registry = self._client_and_registry()
        manager = _Manager(registry, unsupported={"mcp_github_create_issue"})
        result = await MCPCallTool().execute(
            {"call_type": "mcp_github_create_issue", "args": {}},
            _ctx(client=client, manager=manager),
        )
        assert not result.success
        assert manager.routed == []

    async def test_args_accepts_json_string(self):
        """个别模型把 args 二次编码成 JSON 字符串，容错解析而不是直接失败。"""
        client, registry = self._client_and_registry()
        manager = _Manager(registry)
        result = await MCPCallTool().execute(
            {"call_type": "mcp_github_create_issue", "args": '{"repo": "a/b"}'},
            _ctx(client=client, manager=manager),
        )
        assert result.success
        assert manager.routed == [("mcp_github_create_issue", {"repo": "a/b"})]

    async def test_args_non_object_rejected(self):
        client, registry = self._client_and_registry()
        result = await MCPCallTool().execute(
            {"call_type": "mcp_github_create_issue", "args": "not json"},
            _ctx(client=client, manager=_Manager(registry)),
        )
        assert not result.success
        assert "args" in (result.error or "")

    @pytest.mark.parametrize("globally_disabled", [True])
    async def test_globally_disabled(self, globally_disabled: bool):
        client = _make_client({}, enabled=False)
        result = await MCPCallTool().execute(
            {"call_type": "mcp_x_y"}, _ctx(client=client, manager=_Manager(ToolRegistry()))
        )
        assert not result.success
        assert "未启用" in (result.error or "")


# ── 与真实 ToolManager 的接线 ────────────────────────────────────────────────


class TestWiringThroughToolManager:
    """经真实 ToolManager 走一遍：内置注册 → ctx 注入 → mcp_call 重入路由。"""

    def _manager(self, tmp_path: Path, client: MCPClient) -> Any:
        from crescent.core.event_bus import EventBus

        registry = ToolRegistry()
        manager = ToolManager(
            registry, ToolFilter(registry), EventBus(), data_dir=str(tmp_path)
        )
        manager.register_builtin_tools()
        manager.set_extra("mcp_client", client)
        return manager

    async def test_meta_tools_registered_and_reachable(self, tmp_path: Path):
        """mcp_servers 直接可执行（core + 内置注册 + extras 注入齐备）。"""
        client = _make_client(
            {"github": {"transport": "streamable-http", "enabled": True}},
            discovered=[_discovered("github", "create_issue")],
            connected=["github"],
        )
        manager = self._manager(tmp_path, client)
        assert {"mcp_servers", "mcp_tools", "mcp_call"} <= set(manager.get_registry().list_names())

        result = await manager.execute("mcp_servers", {}, "t-1", task_metadata={"source": "web"})
        assert result.success
        assert "github" in result.result

    async def test_mcp_call_routes_through_registry(self, tmp_path: Path):
        """mcp_call 重入 ToolManager.execute 后落到真实 MCP 适配器（此处替换其 execute）。

        `_run_tool` 注入的 `tool_manager` / `task_metadata` 是 mcp_call 能重入路由
        的前提，本用例覆盖该接线（含目标适配器确实被调用）。
        """
        schema = _discovered("github", "create_issue", schema={"type": "object"})
        client = _make_client(
            {"github": {"transport": "streamable-http", "enabled": True}},
            discovered=[schema],
            connected=["github"],
        )
        manager = self._manager(tmp_path, client)

        adapter = MCPToolAdapter(schema, client)
        seen: list[dict] = []

        async def _fake_execute(params, ctx):
            seen.append(params)
            return ToolCallResult(success=True, result="created")

        adapter.execute = _fake_execute  # type: ignore[method-assign]
        manager.register_tool(adapter)

        result = await manager.execute(
            "mcp_call",
            {"call_type": "mcp_github_create_issue", "args": {"repo": "a/b"}},
            "t-1",
            task_metadata={"source": "web"},
            session_id="s-1",
        )
        assert result.success, result.error
        assert result.result == "created"
        assert seen == [{"repo": "a/b"}]
