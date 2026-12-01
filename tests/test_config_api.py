"""配置 API 集成测试 — 验证 /api/config 端点的读写逻辑"""
import sys
import os
import json
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import pytest
from httpx import AsyncClient, ASGITransport
from crescent.main import CrescentApp


@pytest.fixture
def app_with_config():
    """创建一个带临时配置文件的 CrescentApp。"""
    config_data = {
        "llm": {"provider": "openai", "model": "gpt-4o"},
        "intent": {"llm_confidence_threshold": 0.7},
        "compression": {"sync_token_threshold": 8000},
    }
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False, encoding='utf-8') as f:
        json.dump(config_data, f, ensure_ascii=False, indent=4)
        config_path = f.name
    
    app = CrescentApp(config_path=config_path)
    app.initialize()
    yield app
    os.unlink(config_path)


@pytest.fixture
async def client(app_with_config):
    """创建 AsyncClient 用于测试。"""
    transport = ASGITransport(app=app_with_config._app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


class TestConfigAPI:
    """测试配置 API 端点。"""

    async def test_get_config(self, client):
        """GET /api/config 返回完整配置（脱敏）。"""
        resp = await client.get("/api/config")
        assert resp.status_code == 200
        data = resp.json()
        assert "llm" in data
        assert "intent" in data
        assert "compression" in data
        # API Key 应被脱敏
        if "api_key" in data.get("llm", {}):
            assert "****" in data["llm"]["api_key"]

    async def test_update_config_llm(self, client):
        """PUT /api/config 更新 LLM 配置。"""
        resp = await client.put("/api/config", json={
            "llm": {"provider": "anthropic", "model": "claude-3"}
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["llm"]["provider"] == "anthropic"
        assert data["llm"]["model"] == "claude-3"

    async def test_update_config_intent(self, client):
        """PUT /api/config 更新意图解析配置。"""
        resp = await client.put("/api/config", json={
            "intent": {"llm_confidence_threshold": 0.8}
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["intent"]["llm_confidence_threshold"] == 0.8

    async def test_update_config_compression(self, client):
        """PUT /api/config 更新压缩配置。"""
        resp = await client.put("/api/config", json={
            "compression": {"sync_token_threshold": 6000, "async_enabled": False}
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["compression"]["sync_token_threshold"] == 6000

    async def test_update_config_auth(self, client):
        """PUT /api/config 更新认证配置（auth.enabled 开关）。"""
        resp = await client.put("/api/config", json={
            "auth": {"enabled": False}
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["auth"]["enabled"] is False

    async def test_update_config_reply_splitting(self, client):
        """PUT /api/config 更新回复分段全局默认（设置页「回复分段」Tab）。"""
        resp = await client.put("/api/config", json={
            "reply_splitting": {
                "enabled": False,
                "max_segments": 2,
                "min_split_chars": 15,
                "max_split_chars": 300,
                "interval_per_char_ms": 60,
                "interval_max_ms": 1500,
            }
        })
        assert resp.status_code == 200
        data = resp.json()
        rs = data["reply_splitting"]
        assert rs["enabled"] is False
        assert rs["max_segments"] == 2
        assert rs["min_split_chars"] == 15
        assert rs["max_split_chars"] == 300
        assert rs["interval_per_char_ms"] == 60
        assert rs["interval_max_ms"] == 1500

    async def test_get_theme(self, client):
        """GET /api/config/theme 返回当前主题。"""
        resp = await client.get("/api/config/theme")
        assert resp.status_code == 200
        data = resp.json()
        assert "theme" in data

    async def test_update_theme(self, client):
        """PUT /api/config/theme 更新主题。"""
        resp = await client.put("/api/config/theme", json={"theme": "dark"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["theme"] == "dark"

    async def test_config_persistence(self, app_with_config, client):
        """配置更新后应持久化到文件。"""
        # 更新配置
        await client.put("/api/config", json={
            "intent": {"use_llm": False}
        })

        # 重新加载配置
        config_manager = app_with_config._components["config_manager"]
        config_manager.reload()
        cfg = config_manager.get_intent_config()
        assert cfg["use_llm"] is False


class TestSearchConfigAPI:
    """测试搜索 provider 配置相关端点（meta 驱动）。"""

    async def test_get_search_providers(self, client):
        """GET /api/config/search-providers 返回全部 provider 的 meta。"""
        resp = await client.get("/api/config/search-providers")
        assert resp.status_code == 200
        providers = {p["name"]: p for p in resp.json()["providers"]}
        assert set(providers) == {"bing_cn", "baidu", "bocha", "tavily", "doubao"}

        # 内置源：无配置字段；API 源：敏感 api_key 字段声明完整
        assert providers["bing_cn"]["builtin"] is True
        assert providers["bing_cn"]["config_fields"] == []
        tavily_fields = {f["key"]: f for f in providers["tavily"]["config_fields"]}
        assert tavily_fields["api_key"]["type"] == "password"
        assert tavily_fields["api_key"]["required"] is True
        assert tavily_fields["api_key"]["sensitive"] is True

    async def test_update_config_search(self, client):
        """PUT /api/config 支持 search 整段替换，响应中 api_key 脱敏。"""
        resp = await client.put("/api/config", json={
            "search": {
                "chain": ["tavily", "bing_cn", "baidu"],
                "timeout": 10,
                "providers": {
                    "tavily": {"enabled": True, "api_key": "tvly-real-key-123"},
                    "bing_cn": {"enabled": True},
                    "baidu": {"enabled": True},
                },
            }
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["search"]["chain"] == ["tavily", "bing_cn", "baidu"]
        # 对外响应必须脱敏，不得回传明文 key
        masked = data["search"]["providers"]["tavily"]["api_key"]
        assert "****" in masked
        assert masked != "tvly-real-key-123"

    async def test_search_masked_key_preserved(self, app_with_config, client):
        """前端回传脱敏值（含 ****）时不得覆盖已存明文。"""
        # 首次保存明文
        await client.put("/api/config", json={
            "search": {
                "chain": ["tavily"],
                "providers": {"tavily": {"enabled": True, "api_key": "tvly-real-key-123"}},
            }
        })
        resp = await client.get("/api/config")
        masked = resp.json()["search"]["providers"]["tavily"]["api_key"]
        assert "****" in masked

        # 前端原样回传脱敏值保存，明文不应被冲掉
        await client.put("/api/config", json={
            "search": {
                "chain": ["tavily"],
                "providers": {"tavily": {"enabled": True, "api_key": masked}},
            }
        })
        cm = app_with_config._components["config_manager"]
        assert cm.get("search.providers.tavily.api_key") == "tvly-real-key-123"

    async def test_test_search_unknown_provider(self, client):
        """POST /api/config/test-search 未知 provider 返回 404。"""
        resp = await client.post("/api/config/test-search", json={"provider": "no_such"})
        assert resp.status_code == 404

    async def test_test_search_not_configured(self, client):
        """必填字段缺失时返回配置不完整提示（不发真实请求）。"""
        resp = await client.post("/api/config/test-search", json={"provider": "tavily"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "配置不完整" in data["error"]

    async def test_test_search_success(self, client):
        """内置 provider 实测搜索成功，返回延迟与结果数。"""
        from unittest.mock import AsyncMock, patch

        from crescent.capability.tool.builtins.search import SearchResponse, SearchResult
        from crescent.capability.tool.builtins.search.providers.bing_cn import BingCNProvider

        fake = SearchResponse(
            query="天气",
            results=[
                SearchResult(title="T1", url="https://a.com", source="bing_cn"),
                SearchResult(title="T2", url="https://b.com", source="bing_cn"),
            ],
            total_count=2,
            backend="bing_cn",
        )
        with patch.object(BingCNProvider, "search", AsyncMock(return_value=fake)):
            resp = await client.post("/api/config/test-search", json={"provider": "bing_cn"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["results_count"] == 2
        assert data["latency_ms"] >= 0


class TestConfigDictAPI:
    """测试业务字典端点 — 解耦前端硬编码选项（记忆类型/层级/技能触发/MCP传输/日程渠道）。"""

    async def test_memory_types(self, client):
        """GET /api/config/memory-types 仅含语义类别（项目/用户维度由 scope 表达）。"""
        resp = await client.get("/api/config/memory-types")
        assert resp.status_code == 200
        values = [t["value"] for t in resp.json()["memory_types"]]
        assert set(values) == {"fact", "preference", "habit", "correction", "relationship"}
        assert all(t["label"] for t in resp.json()["memory_types"])

    async def test_memory_statuses(self, client):
        """GET /api/config/memory-statuses 返回 active/archived/deleted。

        （原 memory-tiers 已随 tier 取消改为状态字典 —— 见 docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.5）
        """
        resp = await client.get("/api/config/memory-statuses")
        assert resp.status_code == 200
        values = {t["value"] for t in resp.json()["memory_statuses"]}
        assert values == {"active", "archived", "deleted"}

    async def test_skill_triggers(self, client):
        """GET /api/config/skill-triggers 来自后端 VALID_TRIGGER_TYPES。"""
        resp = await client.get("/api/config/skill-triggers")
        assert resp.status_code == 200
        from crescent.models.skill import VALID_TRIGGER_TYPES
        values = {t["value"] for t in resp.json()["trigger_types"]}
        assert values == set(VALID_TRIGGER_TYPES)

    async def test_mcp_transports(self, client):
        """GET /api/config/mcp-transports 返回 streamable-http / stdio。"""
        resp = await client.get("/api/config/mcp-transports")
        assert resp.status_code == 200
        values = {t["value"] for t in resp.json()["transports"]}
        assert values == {"streamable-http", "stdio"}

    async def test_schedule_channels(self, client):
        """GET /api/config/schedule-channels 恒含 auto 与 web 虚拟入口。"""
        resp = await client.get("/api/config/schedule-channels")
        assert resp.status_code == 200
        values = {c["value"] for c in resp.json()["channels"]}
        assert {"auto", "web"} <= values


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
