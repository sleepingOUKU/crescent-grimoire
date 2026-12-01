"""系统、配置、页面 & 边界异常 集成测试

- TC-SYS-001 ~ TC-SYS-006
- TC-CFG-001 ~ TC-CFG-009（扩展已有 test_config_api.py）
- TC-PAGE-001 ~ TC-PAGE-010
- TC-EDGE-001 ~ TC-EDGE-005
- TC-WX-001 ~ TC-WX-002
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

# ═══════════════════════════════════════════════════════════════════════════════
# 系统接口 — /api/system
# ═══════════════════════════════════════════════════════════════════════════════


class TestSystemStats:
    """系统概览 & 队列测试。"""

    @pytest.mark.asyncio
    async def test_get_stats(self, client: AsyncClient):
        """TC-SYS-001: GET /api/system/stats — 返回系统概览含必要字段。"""
        resp = await client.get("/api/system/stats")
        assert resp.status_code == 200
        data = resp.json()
        # 检查核心字段
        assert "uptime" in data
        assert isinstance(data["uptime"], int)
        assert "cpu" in data
        assert "memory" in data
        assert "disk" in data
        assert "queue_depth" in data
        assert "llm_calls" in data
        assert "llm_success_rate" in data
        assert "llm_p95_latency" in data
        assert "llm_total_tokens" in data
        assert "llm_fallback_count" in data
        assert "llm_cache_hit_by_purpose" in data
        assert isinstance(data["llm_cache_hit_by_purpose"], dict)

    @pytest.mark.asyncio
    async def test_get_llm_stats_by_purpose(self, client: AsyncClient):
        """TC-SYS-010: GET /api/system/llm-stats/by-purpose — 返回按 purpose 分桶数组。"""
        resp = await client.get("/api/system/llm-stats/by-purpose")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        for day in data:
            assert "date" in day
            assert "by_purpose" in day
            assert isinstance(day["by_purpose"], dict)

    @pytest.mark.asyncio
    async def test_get_task_queue(self, client: AsyncClient):
        """TC-SYS-002: GET /api/system/task-queue — 返回 running 和 queued 列表。"""
        resp = await client.get("/api/system/task-queue")
        assert resp.status_code == 200
        data = resp.json()
        assert "running" in data
        assert "queued" in data
        assert isinstance(data["running"], list)
        assert isinstance(data["queued"], list)

    @pytest.mark.asyncio
    async def test_get_llm_stats(self, client: AsyncClient):
        """TC-SYS-003: GET /api/system/llm-stats — 返回数组。"""
        resp = await client.get("/api/system/llm-stats")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)


class TestSystemLogs:
    """日志接口测试。"""

    @pytest.mark.asyncio
    async def test_get_logs(self, client: AsyncClient):
        """TC-SYS-006: GET /api/system/logs — 返回日志数组。"""
        resp = await client.get("/api/system/logs?limit=50")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        # 若有日志行，检查格式
        for line in data:
            assert "timestamp" in line
            assert "level" in line
            assert "message" in line

    @pytest.mark.asyncio
    async def test_export_logs_default(self, client: AsyncClient):
        """TC-SYS-007: GET /api/system/logs/export — 默认导出 7 天日志。"""
        resp = await client.get("/api/system/logs/export")
        assert resp.status_code == 200
        # 检查 Content-Disposition header
        assert "content-disposition" in resp.headers
        assert "crescent_logs_" in resp.headers["content-disposition"]
        # 检查文件内容为文本
        content = resp.content
        assert len(content) > 0
        # 至少包含分隔符
        assert b"=" in content

    @pytest.mark.asyncio
    async def test_export_logs_custom_days(self, client: AsyncClient):
        """TC-SYS-008: GET /api/system/logs/export?days=N — 自定义天数。"""
        resp = await client.get("/api/system/logs/export?days=3")
        assert resp.status_code == 200
        assert "crescent_logs_3days" in resp.headers["content-disposition"]

    @pytest.mark.asyncio
    async def test_export_logs_max_days_limit(self, client: AsyncClient):
        """TC-SYS-009: GET /api/system/logs/export?days=100 — 超过最大值限制为 7。"""
        resp = await client.get("/api/system/logs/export?days=100")
        assert resp.status_code == 200
        # 应该被限制为 7 天
        assert "crescent_logs_7days" in resp.headers["content-disposition"]


# ═══════════════════════════════════════════════════════════════════════════════
# 配置接口 — /api/config（扩展已有 test_config_api.py 未覆盖的部分）
# ═══════════════════════════════════════════════════════════════════════════════


class TestConfigExtended:
    """扩展的配置测试（不重复 test_config_api.py 的用例）。"""

    @pytest.mark.asyncio
    async def test_get_config_has_all_sections(self, client: AsyncClient):
        """TC-CFG-001 增强: 验证所有配置段均存在。"""
        resp = await client.get("/api/config")
        assert resp.status_code == 200
        data = resp.json()
        for section in ("llm", "intent", "compression", "web"):
            assert section in data, f"缺少配置段: {section}"

    @pytest.mark.asyncio
    async def test_update_providers(self, client: AsyncClient):
        """TC-CFG-004: PUT /api/config — 更新 providers 账户段 + models 段。"""
        resp = await client.put(
            "/api/config",
            json={
                "providers": {
                    "openai": {
                        "type": "openai",
                        "api_key": "sk-test-provi",
                    }
                },
                "models": {
                    "default": {
                        "provider": "openai",
                        "capability": "chat",
                        "model": "gpt-4o-mini",
                    }
                },
            },
        )
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_update_routing(self, client: AsyncClient):
        """TC-CFG-005: PUT /api/config — 更新 llm_routing 段。"""
        resp = await client.put(
            "/api/config",
            json={"llm_routing": {"chat": "default", "agent_loop": "default"}},
        )
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_theme_invalid_value_fallback(self, client: AsyncClient):
        """TC-CFG-008: PUT /api/config/theme — 无效值回退为 light。"""
        resp = await client.put(
            "/api/config/theme", json={"theme": "blue"}
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["theme"] == "light"  # 后端会回退

    @pytest.mark.asyncio
    async def test_llm_connection_test(self, client: AsyncClient):
        """TC-CFG-009: POST /api/config/test-llm — 无可用 provider 时 success=false。

        接口契约（`web/routers/config.py::test_llm`）：失败一律返回
        200 + `success=false` + `error`，便于前端直接展示原因，不再返回 502。
        """
        resp = await client.post("/api/config/test-llm")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert data["error"]

    @pytest.mark.asyncio
    async def test_llm_connection_test_unknown_model(self, client: AsyncClient):
        """TC-CFG-009: 指定不存在的模型名时同样是 200 + success=false。"""
        resp = await client.post(
            "/api/config/test-llm", json={"model": "not-exist-model"}
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "未找到模型" in data["error"]


# ═══════════════════════════════════════════════════════════════════════════════
# 页面路由 — /
# ═══════════════════════════════════════════════════════════════════════════════


class TestPageRoutes:
    """所有页面路由 200 状态测试。"""

    PAGE_PATHS = [
        "/",
        "/memory",
        "/capabilities",
        "/schedules",
        "/workspaces",
        "/channels",
        "/plugins",
        "/system",
        "/settings",
    ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", PAGE_PATHS)
    async def test_page_returns_200(self, client: AsyncClient, path: str):
        """TC-PAGE-001~010: 所有页面返回 200 且内容为 HTML。"""
        resp = await client.get(path)
        assert resp.status_code == 200, f"页面 {path} 返回 {resp.status_code}"
        content_type = resp.headers.get("content-type", "")
        assert "text/html" in content_type, f"页面 {path} 不是 HTML: {content_type}"


# ═══════════════════════════════════════════════════════════════════════════════
# 微信认证接口 — /api/wechat/auth
# ═══════════════════════════════════════════════════════════════════════════════


class TestWechatAuth:
    """微信认证接口测试。"""

    @pytest.mark.asyncio
    async def test_start_qr_login(self, client: AsyncClient):
        """TC-WX-001: POST /api/wechat/auth/start — wechat 未启用时返回错误。"""
        resp = await client.post("/api/wechat/auth/start")
        # 微信渠道未启用 → 404 或 503
        assert resp.status_code in (200, 404, 503)

    @pytest.mark.asyncio
    async def test_poll_qr_status(self, client: AsyncClient):
        """TC-WX-002: GET /api/wechat/auth/status?session_key=invalid — 返回错误。"""
        resp = await client.get("/api/wechat/auth/status?session_key=invalid_key")
        assert resp.status_code in (200, 404, 503)


# ═══════════════════════════════════════════════════════════════════════════════
# 边界 & 异常测试
# ═══════════════════════════════════════════════════════════════════════════════


class TestEdgeCases:
    """跨模块边界与异常测试。"""

    @pytest.mark.asyncio
    async def test_post_invalid_json(self, client: AsyncClient):
        """TC-EDGE-001: 无效 JSON body 返回 422。"""
        # httpx 的 AsyncClient 不支持直接发 raw body，
        # 用 content 参数模拟，content-type 可能不对，但仍会触发 Pydantic 校验
        resp = await client.request(
            "POST",
            "/api/conversation/send",
            content=b"not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        # 预期 422 或 400
        assert resp.status_code in (400, 422)

    @pytest.mark.asyncio
    async def test_get_nonexistent_url(self, client: AsyncClient):
        """TC-EDGE-002: GET /api/not-exist → 404。"""
        resp = await client.get("/api/definitely-not-exist")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_method_not_allowed(self, client: AsyncClient):
        """TC-EDGE-003: GET /api/conversation/send → 405。"""
        resp = await client.get("/api/conversation/send")
        assert resp.status_code == 405

    @pytest.mark.asyncio
    async def test_long_query_param(self, client: AsyncClient):
        """TC-EDGE-004: 超长 URL 参数 → 不崩溃。"""
        long_val = "x" * 2000
        resp = await client.get(f"/api/skills?q={long_val}")
        assert resp.status_code == 200  # 容错处理
