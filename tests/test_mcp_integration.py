"""MCP 集成测试 — 连接「当前配置」中的真实 MCP 服务器。

与其他 MCP 测试（`test_mcp_api.py` 的纯逻辑/接口测试）不同，本文件会**真实发起
连接**，用于验证传输层与 SDK 版本兼容性（mcp 1.x / 2.x）。

配置来源（按优先级）：
1. 环境变量 ``CRESCENT_TEST_MCP_URL``（可选 ``CRESCENT_TEST_MCP_SERVER`` 指定名称）；
2. 项目 ``config/global_config.json`` 的 ``mcp.servers``，可再用
   ``CRESCENT_TEST_MCP_SERVER`` 选择其中一个。

跳过条件：
- 未安装可选依赖 ``mcp``；
- 未配置任何 MCP 服务器；
- 服务器/端点不可达（例如本地 IDE 的 MCP 未启动）——此时 ``pytest.skip`` 而非失败。

运行：
    pytest tests/test_mcp_integration.py -v
    pytest -m integration -v
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("mcp", reason="未安装可选依赖 mcp（pip install crescent[mcp]）")

from crescent.capability.extension.mcp_client import MCPClient  # noqa: E402
from crescent.capability.tool.mcp_bridge import sync_mcp_tools  # noqa: E402
from crescent.capability.tool.tool_registry import ToolRegistry  # noqa: E402

pytestmark = pytest.mark.integration

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_CONFIG_PATH = _PROJECT_ROOT / "config" / "global_config.json"


def _load_configured_servers() -> dict[str, dict]:
    """读取项目配置中已保存的 MCP 服务器（原样返回，不改写配置文件）。"""
    if not _CONFIG_PATH.exists():
        return {}
    try:
        data = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    servers = (data.get("mcp") or {}).get("servers") or {}
    return {k: v for k, v in servers.items() if isinstance(v, dict)}


def _resolve_target() -> tuple[str, dict[str, Any]]:
    """确定要验证的 (server_name, server_cfg)，无可用目标则 skip。"""
    env_url = os.environ.get("CRESCENT_TEST_MCP_URL")
    want = os.environ.get("CRESCENT_TEST_MCP_SERVER")

    if env_url:
        name = want or "env"
        return name, {"transport": "streamable-http", "timeout": 15, "url": env_url}

    servers = _load_configured_servers()
    if not servers:
        pytest.skip("config/global_config.json 未配置任何 MCP 服务器")
    if want:
        if want not in servers:
            pytest.skip(f"配置中不存在 MCP 服务器 '{want}'")
        return want, servers[want]
    name = next(iter(servers))
    return name, servers[name]


@pytest.fixture(scope="module")
def server_name_cfg() -> tuple[str, dict[str, Any]]:
    return _resolve_target()


@pytest.fixture
async def live_client(server_name_cfg):
    """连接目标 MCP 并 yield (client, server_name)；不可达时 skip。"""
    name, cfg = server_name_cfg
    client = MCPClient({"enabled": True, "servers": {name: cfg}})
    await client.initialize()
    if name not in client.get_sessions():
        await client.shutdown()
        pytest.skip(f"MCP 服务器 '{name}' 未连接（服务未运行或端点不可达）")
    try:
        yield client, name
    finally:
        await client.shutdown()


def _pick_no_arg_tool(client: MCPClient):
    """挑一个不需要必填参数的工具用于真实调用；没有则返回 None。"""
    for schema in client.list_tools():
        required = (schema.input_schema or {}).get("required") or []
        if not required:
            return schema
    return None


class TestMcpTransportCompat:
    """传输层与 SDK 字段兼容性（mcp 1.x / 2.x）。"""

    async def test_connect_and_discover(self, live_client):
        client, name = live_client
        assert name in client.get_sessions()
        tools = client.list_tools()
        assert tools, "应至少发现一个工具"
        for schema in tools:
            assert schema.tool_name
            assert isinstance(schema.input_schema, dict)
        # 至少一个工具带 properties → 证明 inputSchema/input_schema 字段映射正确
        assert any((t.input_schema or {}).get("properties") for t in tools)

    async def test_call_tool_returns_string(self, live_client):
        client, name = live_client
        schema = _pick_no_arg_tool(client)
        if schema is None:
            pytest.skip("当前 MCP 无零参数工具，跳过真实调用")
        out = await client.call_tool(f"mcp_{name}_{schema.tool_name}", {})
        assert isinstance(out, str) and out


class TestMcpHotReloadLive:
    """在真实连接上验证热重连路径。"""

    async def test_reload_keeps_connection(self, live_client):
        client, name = live_client
        before = len(client.list_tools())
        await client.reload()
        assert name in client.get_sessions()
        assert len(client.list_tools()) == before

    async def test_reconnect_refreshes_tools(self, live_client):
        client, name = live_client
        before = len(client.list_tools())
        await client.connect_server(name)
        assert name in client.get_sessions()
        assert len(client.list_tools()) == before

    async def test_disconnect_then_reconnect(self, live_client):
        client, name = live_client
        await client.disconnect_server(name)
        assert name not in client.get_sessions()
        assert client.list_tools() == []
        await client.connect_server(name)
        assert name in client.get_sessions()
        assert client.list_tools()


class TestMcpProbeAndSync:
    """路由探测与工具桥接（真实连接）。"""

    async def test_probe_reports_ok(self, live_client, server_name_cfg):
        from crescent.web.routers.mcp import _probe_server

        # live_client 保证端点可达，否则本用例随 fixture 跳过
        _, name = live_client
        _, cfg = server_name_cfg
        result = await _probe_server(name, cfg)
        assert result["ok"] is True, result.get("error")
        assert result["tool_count"] >= 1
        assert all(t["prefixed_name"].startswith(f"mcp_{name}_") for t in result["tools"])

    async def test_sync_mcp_tools_registers_prefixed(self, live_client):
        client, name = live_client
        registry = ToolRegistry()

        class _Mgr:
            def unregister_tools_by_source(self, source: str) -> int:
                return registry.unregister_by_source(source)

            def register_tool(self, tool) -> None:
                registry.register(tool)

        count = sync_mcp_tools(_Mgr(), client)
        assert count == len(client.list_tools())
        assert registry.list_names()
        assert all(n.startswith(f"mcp_{name}_") for n in registry.list_names())
