"""Proactive 路由测试 — 覆盖配置读写、手动触发、开关切换。

设计文档: 项目审查问题改进方案 §8.3
"""

import json
import os
import tempfile

import pytest
from httpx import AsyncClient, ASGITransport


@pytest.fixture
def proactive_app():
    from crescent.main import CrescentApp
    config = {
        "llm": {"provider": "ollama", "model": "qwen2.5:7b"},
        "providers": {},
        "llm_routing": {},
        "web": {"host": "127.0.0.1", "port": 8127, "theme": "light"},
        "intent": {"intervention_keywords": ["干预"], "llm_confidence_threshold": 0.7},
        "compression": {"sync_token_threshold": 8000},
        "listeners": {},
    }
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=4)
        config_path = f.name
    app = CrescentApp(config_path=config_path)
    app.initialize()
    yield app
    os.unlink(config_path)


@pytest.fixture
async def proactive_client(proactive_app):
    transport = ASGITransport(app=proactive_app._app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


class TestProactiveStatus:
    @pytest.mark.asyncio
    async def test_get_status(self, proactive_client):
        """GET /api/proactive — 返回状态或 503。"""
        resp = await proactive_client.get("/api/proactive")
        assert resp.status_code in (200, 503)
        if resp.status_code == 200:
            data = resp.json()
            assert isinstance(data, dict)


class TestProactiveToggle:
    @pytest.mark.asyncio
    async def test_toggle_proactive(self, proactive_client):
        """POST /api/proactive/toggle — 切换启用状态。"""
        resp = await proactive_client.post(
            "/api/proactive/toggle", json={"enabled": False}
        )
        assert resp.status_code in (200, 503)

    @pytest.mark.asyncio
    async def test_toggle_invalid(self, proactive_client):
        """POST /api/proactive/toggle — 缺少 enabled 字段返回 422。"""
        resp = await proactive_client.post("/api/proactive/toggle", json={})
        assert resp.status_code == 422


class TestProactiveTrigger:
    @pytest.mark.asyncio
    async def test_trigger(self, proactive_client):
        """POST /api/proactive/trigger — 手动触发。"""
        resp = await proactive_client.post("/api/proactive/trigger")
        # 200 成功, 400 缺少参数, 503 模块未初始化
        assert resp.status_code in (200, 400, 503)


class TestProactiveConfigUpdate:
    @pytest.mark.asyncio
    async def test_update_config(self, proactive_client):
        """PUT /api/proactive/config — 更新配置。"""
        resp = await proactive_client.put(
            "/api/proactive/config",
            json={"max_daily_messages": 5},
        )
        assert resp.status_code in (200, 503)

    @pytest.mark.asyncio
    async def test_update_config_invalid_max_daily(self, proactive_client):
        """PUT /api/proactive/config — 超范围每日上限返回 422。"""
        resp = await proactive_client.put(
            "/api/proactive/config",
            json={"max_daily_messages": 99},
        )
        assert resp.status_code == 422


class TestProactiveEnableThenTrigger:
    @pytest.mark.asyncio
    async def test_enable_then_trigger(self, proactive_client):
        """修复回归：界面开启开关后，手动触发不再报「主动聊天未启用」。

        修复前 update_config 只改配置不启停评估循环，is_running 恒为 False，
        POST /trigger 必然 400。
        """
        resp = await proactive_client.put("/api/proactive/config", json={"enabled": True})
        if resp.status_code == 503:
            pytest.skip("主动聊天模块未初始化")
        assert resp.status_code == 200

        status = await proactive_client.get("/api/proactive")
        assert status.json()["running"] is True

        trigger = await proactive_client.post("/api/proactive/trigger")
        assert trigger.status_code == 200, trigger.text

        # 收尾：关闭评估循环，避免遗留后台任务
        await proactive_client.put("/api/proactive/config", json={"enabled": False})
