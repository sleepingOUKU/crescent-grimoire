"""MCP 服务管理 API 测试 — /api/mcp/* 端点。

覆盖：状态查询、添加、编辑（含改名）、删除、配置测试（不落盘）、全局与单服务器启停。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from httpx import AsyncClient


def _http_server(name: str, url: str = "https://mcp.example.com/mcp", **extra) -> dict:
    body = {"name": name, "transport": "streamable-http", "timeout": 30, "url": url}
    body.update(extra)
    return body


class TestMcpStatus:
    async def test_status_shape(self, client: AsyncClient):
        resp = await client.get("/api/mcp/status")
        assert resp.status_code == 200
        data = resp.json()
        assert set(data) >= {"enabled", "initialized", "server_count", "total_tools", "servers"}

    async def test_mcp_client_injected_into_tool_runtime(self, app_with_config):
        """MCP 客户端必须进入工具运行时 extras：元工具（mcp_servers 等）靠它取客户端。

        注入点在 _init_mcp_client（早于任务执行、且 MCP 未启用时也要注入，元工具才能
        给出「MCP 功能未启用」而非「未初始化」）。
        """
        components = app_with_config._components
        tool_manager = components.get("tool_manager")
        assert tool_manager is not None
        assert tool_manager._ctx.extras.get("mcp_client") is components.get("mcp_client")
        assert {"mcp_servers", "mcp_tools", "mcp_call"} <= set(
            tool_manager.get_registry().list_names()
        )


class TestMcpServerCrud:
    async def test_add_requires_transport_params(self, client: AsyncClient):
        """stdio 缺 command / http 缺 url 均返回 400。"""
        r1 = await client.post("/api/mcp/servers", json={"name": "bad-stdio", "transport": "stdio"})
        assert r1.status_code == 400
        r2 = await client.post(
            "/api/mcp/servers", json={"name": "bad-http", "transport": "streamable-http"}
        )
        assert r2.status_code == 400

    async def test_add_get_update_rename_delete(self, client: AsyncClient):
        name = "test-mcp-crud"
        # 添加
        resp = await client.post("/api/mcp/servers", json=_http_server(name))
        assert resp.status_code == 200
        assert resp.json()["name"] == name

        # 重复添加冲突
        dup = await client.post("/api/mcp/servers", json=_http_server(name))
        assert dup.status_code == 409

        # 读取完整配置
        got = await client.get(f"/api/mcp/servers/{name}")
        assert got.status_code == 200
        cfg = got.json()
        assert cfg["transport"] == "streamable-http"
        assert cfg["url"] == "https://mcp.example.com/mcp"

        # 更新（同名校验 + 改名）
        upd = await client.put(
            f"/api/mcp/servers/{name}",
            json=_http_server("test-mcp-renamed", url="https://mcp.example.com/v2", timeout=45),
        )
        assert upd.status_code == 200
        assert upd.json()["name"] == "test-mcp-renamed"

        # 旧名消失、新名存在且字段已更新
        assert (await client.get(f"/api/mcp/servers/{name}")).status_code == 404
        renamed = await client.get("/api/mcp/servers/test-mcp-renamed")
        assert renamed.status_code == 200
        assert renamed.json()["url"] == "https://mcp.example.com/v2"
        assert renamed.json()["timeout"] == 45

        # 删除
        assert (await client.delete("/api/mcp/servers/test-mcp-renamed")).status_code == 200
        assert (await client.get("/api/mcp/servers/test-mcp-renamed")).status_code == 404

    async def test_update_missing_returns_404(self, client: AsyncClient):
        resp = await client.put("/api/mcp/servers/does-not-exist", json=_http_server("x"))
        assert resp.status_code == 404

    async def test_rename_conflict_returns_409(self, client: AsyncClient):
        await client.post("/api/mcp/servers", json=_http_server("conflict-a"))
        await client.post("/api/mcp/servers", json=_http_server("conflict-b"))
        resp = await client.put("/api/mcp/servers/conflict-a", json=_http_server("conflict-b"))
        assert resp.status_code == 409
        # 清理
        await client.delete("/api/mcp/servers/conflict-a")
        await client.delete("/api/mcp/servers/conflict-b")


class TestMcpServerTest:
    async def test_test_config_validation(self, client: AsyncClient):
        """测试端点同样校验传输参数。"""
        resp = await client.post("/api/mcp/servers/test", json={"name": "x", "transport": "stdio"})
        assert resp.status_code == 400

    async def test_test_config_reports_failure(self, client: AsyncClient):
        """不可连接的 stdio 命令应返回 ok=False 且带 error，而不是抛异常。"""
        resp = await client.post(
            "/api/mcp/servers/test",
            json={
                "name": "unreachable",
                "transport": "stdio",
                "command": "crescent-nonexistent-command-xyz",
                "args": [],
                "timeout": 5,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is False
        assert data["tools"] == []

    async def test_test_saved_server_missing_returns_404(self, client: AsyncClient):
        resp = await client.post("/api/mcp/servers/nope/test")
        assert resp.status_code == 404


class TestMcpHotReload:
    async def test_reload_when_disabled(self, client: AsyncClient):
        """未配置任何 server 时 reload 应成功返回且不连接任何东西。"""
        resp = await client.post("/api/mcp/reload")
        assert resp.status_code == 200
        data = resp.json()
        assert data["applied"] is True
        assert data["connected_servers"] == []
        assert data["tool_count"] == 0

    async def test_reconnect_missing_returns_404(self, client: AsyncClient):
        resp = await client.post("/api/mcp/servers/nope/reconnect")
        assert resp.status_code == 404


class TestMcpClientUnit:
    async def test_reload_disabled_clears_state(self):
        from crescent.capability.extension.mcp_client import MCPClient

        c = MCPClient({"enabled": False, "servers": {"x": {"url": "http://x"}}})
        tools = await c.reload()
        assert tools == []
        assert c.is_initialized is True
        assert c.get_sessions() == {}
        assert c.list_tools() == []

    async def test_connect_unknown_server_returns_empty(self):
        from crescent.capability.extension.mcp_client import MCPClient

        c = MCPClient({"enabled": True, "servers": {}})
        tools = await c.connect_server("missing")
        assert tools == []

    async def test_concurrent_reload_no_deadlock(self):
        """并发 reload 应被拓扑锁串行化，不得死锁。"""
        import asyncio

        from crescent.capability.extension.mcp_client import MCPClient

        c = MCPClient({"enabled": False})
        results = await asyncio.wait_for(
            asyncio.gather(*(c.reload() for _ in range(5))), timeout=5
        )
        assert all(r == [] for r in results)


class TestMcpToolSync:
    def test_unregister_by_prefix(self):
        from crescent.capability.tool.tool_registry import ToolRegistry

        reg = ToolRegistry()
        reg.register(_StubTool("mcp_a_one"))
        reg.register(_StubTool("mcp_b_two"))
        reg.register(_StubTool("file_read"))
        assert reg.unregister_by_prefix("mcp_") == 2
        assert reg.list_names() == ["file_read"]

    def test_unregister_by_source_keeps_meta_tools(self):
        """按来源注销只清 MCP 适配器，同前缀的常驻元工具必须留下。

        ``sync_mcp_tools`` 曾按 ``mcp_`` 前缀整体注销，会把元工具
        ``mcp_tools`` / ``mcp_call`` 一起删掉（每次 reload/启停都删一次）。
        """
        from crescent.capability.tool.tool_registry import ToolRegistry

        reg = ToolRegistry()
        reg.register(_StubTool("mcp_srv_t1", source="mcp"))
        reg.register(_StubTool("mcp_srv_t2", source="mcp"))
        reg.register(_StubTool("mcp_servers"))
        reg.register(_StubTool("mcp_tools"))
        reg.register(_StubTool("mcp_call"))
        reg.register(_StubTool("file_read"))

        assert reg.unregister_by_source("mcp") == 2
        assert reg.list_names() == ["mcp_servers", "mcp_tools", "mcp_call", "file_read"]

    def test_sync_mcp_tools_rebuilds(self):
        from crescent.capability.extension.mcp_client import MCPToolSchema
        from crescent.capability.tool.mcp_bridge import sync_mcp_tools

        class _StubClient:
            def list_tools(self):
                return [
                    MCPToolSchema("srv", "t1", "d1", {}),
                    MCPToolSchema("srv", "t2", "d2", {}),
                ]

        class _StubManager:
            def __init__(self):
                self.registered: list[str] = []
                self.removed_source: str | None = None

            def unregister_tools_by_source(self, source: str) -> int:
                self.removed_source = source
                self.registered.clear()
                return 3

            def register_tool(self, tool) -> None:
                self.registered.append(tool.name)

        mgr = _StubManager()
        count = sync_mcp_tools(mgr, _StubClient())
        assert count == 2
        assert mgr.removed_source == "mcp"
        assert sorted(mgr.registered) == ["mcp_srv_t1", "mcp_srv_t2"]


class TestMcpEnabled:
    """全局与单服务器启停（config.mcp.enabled / servers.{name}.enabled）。"""

    async def test_global_enabled_toggle(self, client: AsyncClient):
        resp = await client.put("/api/mcp/enabled", json={"enabled": False})
        assert resp.status_code == 200
        data = resp.json()
        assert data["applied"] is True
        assert data["enabled"] is False
        # 状态接口反映全局开关
        status = (await client.get("/api/mcp/status")).json()
        assert status["enabled"] is False

        resp = await client.put("/api/mcp/enabled", json={"enabled": True})
        assert resp.status_code == 200
        assert resp.json()["enabled"] is True

    async def test_server_enable_disable_roundtrip(self, client: AsyncClient):
        """停用持久化且状态可见；重新启用恢复启用标记（连接本身允许失败）。"""
        name = "toggle-srv"
        # 用本地不可达端口，避免测试触达外网
        resp = await client.post(
            "/api/mcp/servers",
            json=_http_server(name, url="http://127.0.0.1:9/mcp", timeout=5),
        )
        assert resp.status_code == 200

        # 默认启用
        assert (await client.get(f"/api/mcp/servers/{name}")).json()["enabled"] is True

        # 停用
        resp = await client.post(f"/api/mcp/servers/{name}/enabled", json={"enabled": False})
        assert resp.status_code == 200
        assert resp.json()["enabled"] is False
        assert resp.json()["connected"] is False
        assert (await client.get(f"/api/mcp/servers/{name}")).json()["enabled"] is False
        srv = next(
            s for s in (await client.get("/api/mcp/status")).json()["servers"]
            if s["name"] == name
        )
        assert srv["enabled"] is False

        # 重新启用（连接不可达，但启用标记必须持久化）
        resp = await client.post(f"/api/mcp/servers/{name}/enabled", json={"enabled": True})
        assert resp.status_code == 200
        assert resp.json()["enabled"] is True
        assert (await client.get(f"/api/mcp/servers/{name}")).json()["enabled"] is True

        await client.delete(f"/api/mcp/servers/{name}")

    async def test_server_enable_missing_returns_404(self, client: AsyncClient):
        resp = await client.post("/api/mcp/servers/nope/enabled", json={"enabled": True})
        assert resp.status_code == 404

    async def test_disabled_server_stays_disconnected_after_reload(self, client: AsyncClient):
        """停用的 server 在整体 reload 后保持断开，且停用标记不丢。"""
        name = "disabled-srv"
        await client.post(
            "/api/mcp/servers",
            json=_http_server(name, url="http://127.0.0.1:9/mcp", timeout=5),
        )
        assert (
            await client.post(f"/api/mcp/servers/{name}/enabled", json={"enabled": False})
        ).status_code == 200

        resp = await client.post("/api/mcp/reload")
        assert resp.status_code == 200
        assert name not in resp.json().get("connected_servers", [])

        srv = next(
            s for s in (await client.get("/api/mcp/status")).json()["servers"]
            if s["name"] == name
        )
        assert srv["enabled"] is False
        assert srv["connected"] is False

        await client.delete(f"/api/mcp/servers/{name}")

    async def test_create_with_disabled_flag(self, client: AsyncClient):
        name = "created-disabled"
        resp = await client.post("/api/mcp/servers", json=_http_server(name, enabled=False))
        assert resp.status_code == 200
        assert (await client.get(f"/api/mcp/servers/{name}")).json()["enabled"] is False
        await client.delete(f"/api/mcp/servers/{name}")


class _StubTool:
    """最小 BaseTool 替身，仅用于注册表前缀/来源测试。"""

    def __init__(self, name: str, source: str = "builtin") -> None:
        self.name = name
        self.enabled = True
        self.meta = SimpleNamespace(source=source)


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
