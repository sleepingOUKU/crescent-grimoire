"""工具测试 API 测试 — POST /api/tools/{name}/test 端点。"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.capability.tool.tool_filter import ToolFilter
from crescent.capability.tool.tool_manager import ToolManager
from crescent.capability.tool.tool_registry import ToolRegistry
from crescent.core.event_bus import EventBus
from crescent.models.tool import ToolCallResult, ToolMeta

# ── 测试用简单工具 ─────────────────────────────────────────────


class _SimpleEchoTool(BaseTool):
    """简单回显工具 — 返回传入的参数。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="test_echo",
            description="Echo test tool",
            category="general",
            param_schema={
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "Message to echo",
                        "default": "hello",
                    },
                    "count": {
                        "type": "integer",
                        "description": "Repeat count",
                        "default": 1,
                    },
                },
            },
            is_core=False,
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        msg = params.get("message", "hello")
        count = int(params.get("count", 1))
        return ToolCallResult(success=True, result=msg * count)


class _FailingTool(BaseTool):
    """总是失败的工具。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="test_fail",
            description="Always fails",
            category="general",
            param_schema={"type": "object", "properties": {}},
            is_core=False,
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        return ToolCallResult(success=False, error="Intentional failure")


# ── Client Fixture ────────────────────────────────────────────


def _make_client(auth_enabled: bool = True):
    """创建带注册工具的 FastAPI TestClient。

    Args:
        auth_enabled: 是否开启登录鉴权（工具测试接口强制要求开启）。
    """
    from crescent.web.app import WebApp
    from crescent.web.dependencies import AppDependencies, get_deps

    # 创建 ConfigManager — 用 side_effect 模拟 config.get 返回值
    config = MagicMock()
    config.supports_multimodal = MagicMock(return_value=False)

    def config_get(key, default=None):
        """模拟 config.get 返回值。"""
        defaults = {
            "web.cors_origins": ["*"],
            "web.host": "127.0.0.1",
            "web.port": 8127,
            "web.theme": "light",
            "compression.sync_token_threshold": 8000,
            "compression.sync_keep_recent": 10,
            "intent.use_llm": True,
            "intent.intervention_keywords": [],
            "intent.confidence_threshold": 0.7,
            "providers": {},
            "llm_routing": {},
            "llm.provider": "ollama",
            "llm.model": "qwen2.5:7b",
            "safety.approval_timeout": 300,
            "auth.enabled": auth_enabled,
        }
        return defaults.get(key, default)

    config.get = MagicMock(side_effect=config_get)

    # 创建 EventBus
    event_bus = EventBus()

    # 创建 ToolRegistry + ToolFilter + ToolManager
    registry = ToolRegistry()
    filt = ToolFilter(registry)
    mgr = ToolManager(registry, filt, event_bus, data_dir="/tmp/test_tools")

    # 注册测试工具
    mgr._registry.register(_SimpleEchoTool())
    mgr._registry.register(_FailingTool())

    # 创建 AppDependencies
    deps = AppDependencies()
    deps._components = {
        "config_manager": config,
        "event_bus": event_bus,
        "tool_manager": mgr,
        "storage_manager": MagicMock(),
        "task_queue": MagicMock(),
        "task_registry": MagicMock(),
        "listener_manager": MagicMock(),
        "plugin_manager": MagicMock(),
        "scheduler_agent": MagicMock(),
        "skill_manager": MagicMock(),
        "session_manager": MagicMock(),
        "llm_engine": MagicMock(),
    }

    # 创建 WebApp
    web_app = WebApp()
    app = web_app.create(
        config=config,
        event_bus=event_bus,
        **{k: v for k, v in deps._components.items()
           if k not in ("config_manager", "event_bus")},
    )

    # 覆盖 get_deps 依赖
    app.dependency_overrides[get_deps] = lambda: deps

    tc = TestClient(app)
    if auth_enabled:
        # 鉴权开启时创建合法 session，避免 AuthMiddleware 拦截返回 401
        from crescent.web.auth import get_session_store

        token = get_session_store().create_session("test_user")
        tc.headers["Authorization"] = f"Bearer {token}"
    return tc


@pytest.fixture
def client():
    """鉴权开启的 TestClient（工具测试接口要求必须开启鉴权）。"""
    with _make_client(auth_enabled=True) as c:
        yield c


@pytest.fixture
def client_no_auth():
    """鉴权关闭的 TestClient，用于验证测试接口拒绝执行。"""
    with _make_client(auth_enabled=False) as c:
        yield c


# ── Tests ─────────────────────────────────────────────────────


class TestToolTestEndpoint:
    """POST /api/tools/{name}/test 端点测试。"""

    def test_successful_test(self, client):
        """成功执行工具测试。"""
        resp = client.post("/api/tools/test_echo/test", json={"message": "hi", "count": 2})
        data = resp.json()
        assert resp.status_code == 200
        assert data["success"] is True
        assert data["result"] == "hihi"
        assert "execution_time_ms" in data

    def test_tool_not_found(self, client):
        """工具不存在 — 返回 404 统一错误格式。"""
        resp = client.post("/api/tools/nonexistent/test", json={})
        data = resp.json()
        assert resp.status_code == 404
        assert "not found" in data.get("detail", "").lower()

    def test_missing_required_params_uses_defaults(self, client):
        """缺失参数使用默认值。"""
        resp = client.post("/api/tools/test_echo/test", json={})
        data = resp.json()
        assert resp.status_code == 200
        assert data["success"] is True
        # 默认 message="hello", count=1 → "hello"
        assert data["result"] == "hello"

    def test_execution_error(self, client):
        """工具执行失败。"""
        resp = client.post("/api/tools/test_fail/test", json={})
        data = resp.json()
        assert resp.status_code == 200
        assert data["success"] is False
        assert "Intentional failure" in data.get("error", "")

    def test_empty_body(self, client):
        """空请求体 — FastAPI 拒绝缺少必填 body 的请求。"""
        resp = client.post("/api/tools/test_echo/test")
        # FastAPI 对缺少 body 的 POST 返回 422
        assert resp.status_code == 422

    def test_auth_disabled_rejects(self, client_no_auth):
        """登录鉴权未开启时，测试接口应拒绝执行。"""
        resp = client_no_auth.post("/api/tools/test_echo/test", json={"message": "hi"})
        data = resp.json()
        assert resp.status_code == 403
        assert "鉴权" in data.get("detail", "")


class TestToolListSchema:
    """GET /api/tools 列表包含 param_schema。"""

    def test_list_includes_param_schema(self, client):
        """工具列表返回应包含 param_schema。"""
        resp = client.get("/api/tools")
        data = resp.json()
        assert resp.status_code == 200
        # API 返回 dict 格式，包含 tools, supported, unsupported, current_platform
        if isinstance(data, dict):
            tools = data.get("tools", [])
            assert "current_platform" in data
            assert "supported" in data
            assert "unsupported" in data
        else:
            tools = data
        assert len(tools) >= 2

        # 查找 test_echo
        echo = next((t for t in tools if t["name"] == "test_echo"), None)
        assert echo is not None, "test_echo should be in tool list"
        assert "param_schema" in echo, "test_echo should have param_schema"
        assert echo["param_schema"]["properties"]["message"]["type"] == "string"
