"""渠道 & 插件 API 集成测试 — 覆盖 /api/channels 和 /api/plugins

- TC-CH-001 ~ TC-CH-007
- TC-PLUG-001 ~ TC-PLUG-008
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient


# ═══════════════════════════════════════════════════════════════════════════════
# 渠道接口 — /api/channels
# ═══════════════════════════════════════════════════════════════════════════════


class TestChannels:
    """渠道管理测试。"""

    @pytest.mark.asyncio
    async def test_list_channels(self, client: AsyncClient):
        """TC-CH-001: GET /api/channels — 返回数组，每个元素含必要字段。"""
        resp = await client.get("/api/channels")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        for ch in data:
            assert "id" in ch
            assert "type" in ch
            assert "name" in ch
            assert "enabled" in ch
            assert "status" in ch

    @pytest.mark.asyncio
    async def test_list_available_channels(self, client: AsyncClient):
        """TC-CH-002: GET /api/channels/available — 返回数组。"""
        resp = await client.get("/api/channels/available")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)

    @pytest.mark.asyncio
    async def test_get_channel_detail(self, client: AsyncClient):
        """TC-CH-003: GET /api/channels/{id} — 不存在时返回 404。"""
        resp = await client.get("/api/channels/nonexistent-chan")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_update_channel(self, client: AsyncClient):
        """TC-CH-004: PUT /api/channels/{id} — 更新渠道配置（不存在渠道配置仍可写入）。"""
        resp = await client.put(
            "/api/channels/nonexistent-chan",
            json={"enabled": True, "config": {"token": "test-token"}},
        )
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_restart_channel(self, client: AsyncClient):
        """TC-CH-005: POST /api/channels/{id}/restart — 不存在渠道返回 404。"""
        resp = await client.post("/api/channels/nonexistent-chan/restart")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_install_channel(self, client: AsyncClient):
        """TC-CH-007: POST /api/channels/{id}/install — 不存在渠道插件返回 404。"""
        resp = await client.post("/api/channels/nonexistent-chan/install")
        assert resp.status_code == 404


# ═══════════════════════════════════════════════════════════════════════════════
# 插件接口 — /api/plugins
# ═══════════════════════════════════════════════════════════════════════════════


class TestPlugins:
    """插件管理测试。"""

    @pytest.mark.asyncio
    async def test_list_plugins(self, client: AsyncClient):
        """TC-PLUG-001: GET /api/plugins — 返回数组，每个元素含必要字段。"""
        resp = await client.get("/api/plugins")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        for p in data:
            assert "name" in p
            assert "description" in p
            assert "enabled" in p
            assert "hooks" in p

    @pytest.mark.asyncio
    async def test_list_available_plugins(self, client: AsyncClient):
        """TC-PLUG-002: GET /api/plugins/available — 返回数组。"""
        resp = await client.get("/api/plugins/available")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)

    @pytest.mark.asyncio
    async def test_list_approvals(self, client: AsyncClient):
        """TC-PLUG-003: GET /api/plugins/approvals — 返回审批数组。"""
        resp = await client.get("/api/plugins/approvals")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)

    @pytest.mark.asyncio
    async def test_get_plugin_detail(self, client: AsyncClient):
        """TC-PLUG-004: GET /api/plugins/{name} — 返回详情。"""
        resp = await client.get("/api/plugins/debug_logger")
        assert resp.status_code == 200
        data = resp.json()
        assert "name" in data

    @pytest.mark.asyncio
    async def test_update_plugin(self, client: AsyncClient):
        """TC-PLUG-005: PUT /api/plugins/{name} — 更新配置。"""
        resp = await client.put(
            "/api/plugins/debug_logger",
            json={"enabled": True},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "name" in data

    @pytest.mark.asyncio
    async def test_toggle_plugin(self, client: AsyncClient):
        """TC-PLUG-006: PUT /api/plugins/{name}/toggle — 切换状态。"""
        resp = await client.put(
            "/api/plugins/debug_logger/toggle",
            json={"enabled": False},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "name" in data

    @pytest.mark.asyncio
    async def test_approve_request(self, client: AsyncClient):
        """TC-PLUG-007: POST /api/plugins/approvals/{id}/approve — 不存在的请求返回 approved=false。"""
        resp = await client.post("/api/plugins/approvals/test/approve")
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("approved") is False

    @pytest.mark.asyncio
    async def test_reject_request(self, client: AsyncClient):
        """TC-PLUG-008: POST /api/plugins/approvals/{id}/reject — 不存在的请求返回 rejected=false。"""
        resp = await client.post("/api/plugins/approvals/test/reject")
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("rejected") is False
