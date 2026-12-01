"""
core 层测试 — LLM Engine, ConfigManager, EventBus.

测试范围: 核心层所有已实现功能
依赖: unittest.mock (Mock 依赖)
"""

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from crescent.core.config_manager import ConfigManager
from crescent.core.event_bus import EventBus, EventType


# ── Fixtures ──


@pytest.fixture
def config_file():
    """创建临时配置文件。"""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(
            {
                "llm": {"provider": "ollama", "model": "qwen2.5:7b"},
                "web": {"host": "127.0.0.1", "port": 8127},
                "task": {"max_concurrent": 3},
            },
            f,
        )
        f.flush()
        yield f.name
    os.unlink(f.name)


@pytest.fixture
def config_manager(config_file):
    """创建 ConfigManager 实例。"""
    cfg = ConfigManager(config_file)
    cfg.load()
    return cfg


@pytest.fixture
def event_bus():
    """创建 EventBus 实例。"""
    return EventBus()


# ── ConfigManager 测试 ──


class TestConfigManager:
    """ConfigManager 测试用例。"""

    def test_load_valid_config(self, config_file):
        """测试加载有效配置。"""
        cfg = ConfigManager(config_file)
        cfg.load()
        assert cfg.get("llm.provider") == "ollama"
        assert cfg.get("web.port") == 8127

    def test_load_invalid_json(self):
        """测试加载无效 JSON。"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            f.write("{invalid json}")
            f.flush()
            cfg = ConfigManager(f.name)
            with pytest.raises(Exception):
                cfg.load()
        os.unlink(f.name)

    def test_get_existing_key(self, config_manager):
        """测试获取存在的配置键。"""
        assert config_manager.get("llm.model") == "qwen2.5:7b"
        assert config_manager.get("task.max_concurrent") == 3

    def test_get_nested_key(self, config_manager):
        """测试获取嵌套配置键。"""
        assert config_manager.get("llm.provider") == "ollama"

    def test_get_missing_key_with_default(self, config_manager):
        """测试获取不存在的键 (带默认值)。"""
        assert config_manager.get("missing.key", "default") == "default"

    def test_get_missing_key_no_default(self, config_manager):
        """测试获取不存在的键 (无默认值)。"""
        assert config_manager.get("missing.key") is None

    def test_reload_config(self, config_manager, config_file):
        """测试重载配置。"""
        # 修改配置文件
        with open(config_file, "w") as f:
            json.dump({"llm": {"provider": "siliconflow"}}, f)
            f.flush()

        config_manager.reload()
        assert config_manager.get("llm.provider") == "siliconflow"

    def test_get_llm_config(self, config_manager):
        """测试获取主对话模型合并配置（两层结构）。"""
        config_manager._data["providers"] = {
            "sf": {"type": "siliconflow", "api_key": "test", "timeout_seconds": 60}
        }
        config_manager._data["models"] = {
            "default": {
                "provider": "sf", "capability": "chat",
                "model": "Qwen/Qwen2.5-7B-Instruct", "timeout_seconds": 120,
            }
        }
        llm_cfg = config_manager.get_llm_config()
        assert llm_cfg["type"] == "siliconflow"
        assert llm_cfg["model"] == "Qwen/Qwen2.5-7B-Instruct"
        assert llm_cfg["timeout_seconds"] == 120  # 模型条目覆盖账户默认值

    def test_get_intent_config(self, config_manager):
        """测试获取意图配置（读取 intent 段）。"""
        config_manager._data["intent"] = {"intervention_keywords": ["stop"]}
        intent_cfg = config_manager.get_intent_config()
        assert intent_cfg["intervention_keywords"] == ["stop"]

    def test_supports_multimodal(self, config_manager):
        """测试检查多模态支持（两层结构）。"""
        # 默认配置（无 models）不支持多模态
        assert not config_manager.supports_multimodal()

        # 添加 provider 账户 + 模型条目并设置 supports_multimodal
        config_manager._data["providers"] = {
            "openai": {"type": "openai", "api_key": "test"}
        }
        config_manager._data["models"] = {
            "default": {
                "provider": "openai", "capability": "chat",
                "model": "gpt-4o", "supports_multimodal": True,
            }
        }
        assert config_manager.supports_multimodal()


class TestLLMEngineFallback:
    """LLMEngine 降级逻辑测试用例。"""

    def _make_engine(self, providers: dict, routing: dict):
        """创建一个已注入 mock providers 的 LLMEngine 实例。"""
        from unittest.mock import MagicMock
        from crescent.core.llm_engine import LLMEngine

        mock_config = MagicMock()
        engine = LLMEngine(config_manager=mock_config)
        engine._providers = providers
        engine._routing = routing
        return engine

    def _mock_provider(self, model_name: str):
        """创建一个 mock LLMProvider。"""
        from unittest.mock import MagicMock
        provider = MagicMock()
        provider.get_model_name.return_value = model_name
        return provider

    def test_empty_routing_raises(self):
        """严格显式路由：路由配置为空时应报错，不隐式选用 provider。"""
        import pytest

        prov_a = self._mock_provider("gpt-4o")
        prov_b = self._mock_provider("claude-3-opus")

        providers = {"provider_a": prov_a, "provider_b": prov_b}
        routing = {"agent_loop": [], "intent": []}

        engine = self._make_engine(providers, routing)

        with pytest.raises(RuntimeError, match="未配置可用模型"):
            engine._resolve_provider("agent_loop")

    def test_list_routing_tries_in_order(self):
        """列表配置应该按顺序尝试。"""
        primary = self._mock_provider("gpt-4o")
        fallback = self._mock_provider("claude-3-opus")

        providers = {"primary": primary, "fallback": fallback}
        routing = {"agent_loop": ["primary", "fallback"]}

        engine = self._make_engine(providers, routing)

        resolved = engine._resolve_provider("agent_loop")
        assert resolved is primary

    def test_list_routing_fallback_on_missing(self):
        """列表中第一个 provider 不存在时，应尝试下一个。"""
        fallback = self._mock_provider("claude-3-opus")

        providers = {"fallback": fallback}
        routing = {"agent_loop": ["nonexistent", "fallback"]}

        engine = self._make_engine(providers, routing)

        resolved = engine._resolve_provider("agent_loop")
        assert resolved is fallback

    def test_string_routing_backward_compat(self):
        """字符串格式向后兼容。"""
        default_prov = self._mock_provider("gpt-4o")

        providers = {"default": default_prov}
        routing = {"agent_loop": "default"}

        engine = self._make_engine(providers, routing)

        resolved = engine._resolve_provider("agent_loop")
        assert resolved is default_prov

    def test_no_providers_raises(self):
        """没有任何 provider 时应抛出 RuntimeError。"""
        import pytest

        engine = self._make_engine({}, {})

        with pytest.raises(RuntimeError, match="未配置可用模型"):
            engine._resolve_provider("agent_loop")

    def test_unconfigured_purpose_raises(self):
        """严格显式路由：purpose 未在路由表中定义时应报错，不回退。"""
        import pytest

        prov = self._mock_provider("gpt-4o")

        engine = self._make_engine({"only_one": prov}, {})

        with pytest.raises(RuntimeError, match="未配置可用模型"):
            engine._resolve_provider("unknown_purpose")

    def test_no_implicit_fallback_outside_routing(self):
        """严格显式路由：路由表之外的 provider 不得被隐式追加为降级候选。

        场景：agent_loop 仅配置 ["primary"]，primary 熔断时不得隐式降级到
        未配置的 "other"，而应报错。
        """
        import time

        import pytest

        primary = self._mock_provider("gpt-4o")
        other = self._mock_provider("deepseek-v4-flash")

        providers = {"primary": primary, "other": other}
        routing = {"agent_loop": ["primary"]}

        engine = self._make_engine(providers, routing)
        # 模拟 primary 熔断中
        engine._circuit_until["primary"] = time.monotonic() + 999

        assert engine._provider_candidates("agent_loop") == []
        with pytest.raises(RuntimeError, match="未配置可用模型"):
            engine._resolve_provider("agent_loop")

    def test_explicit_fallback_chain_in_routing(self):
        """路由表显式配置降级链：primary 熔断时切换到显式配置的 fallback。"""
        import time

        primary = self._mock_provider("gpt-4o")
        fallback = self._mock_provider("deepseek-v4-flash")

        providers = {"primary": primary, "fallback": fallback}
        routing = {"agent_loop": ["primary", "fallback"]}

        engine = self._make_engine(providers, routing)
        engine._circuit_until["primary"] = time.monotonic() + 999

        resolved = engine._resolve_provider("agent_loop")
        assert resolved is fallback


# ── EventBus 测试 ──


class TestEventBus:
    """EventBus 测试用例。"""

    @pytest.mark.asyncio
    async def test_publish_and_subscribe(self, event_bus):
        """测试发布和订阅事件。"""
        received_events = []

        async def handler(data):
            received_events.append(data)

        event_bus.subscribe(EventType.USER_INPUT_RECEIVED, handler)
        await event_bus.publish(EventType.USER_INPUT_RECEIVED, {"user_id": "test"})

        assert len(received_events) == 1
        assert received_events[0]["user_id"] == "test"

    @pytest.mark.asyncio
    async def test_multiple_subscribers(self, event_bus):
        """测试多个订阅者。"""
        received1 = []
        received2 = []

        async def handler1(data):
            received1.append(data)

        async def handler2(data):
            received2.append(data)

        event_bus.subscribe(EventType.TASK_STARTED, handler1)
        event_bus.subscribe(EventType.TASK_STARTED, handler2)
        await event_bus.publish(EventType.TASK_STARTED, {"task_id": "test"})

        assert len(received1) == 1
        assert len(received2) == 1

    @pytest.mark.asyncio
    async def test_async_handler(self, event_bus):
        """测试异步 handler。"""
        received = []

        async def async_handler(data):
            received.append(data)

        event_bus.subscribe(EventType.TASK_COMPLETED, async_handler)
        await event_bus.publish(EventType.TASK_COMPLETED, {"result": "ok"})

        assert len(received) == 1

    @pytest.mark.asyncio
    async def test_handler_exception(self, event_bus):
        """测试 handler 抛出异常不影响其他 handler。"""
        received = []

        async def bad_handler(data):
            raise RuntimeError("test error")

        async def good_handler(data):
            received.append(data)

        event_bus.subscribe(EventType.AGENT_TASK_END, bad_handler)
        event_bus.subscribe(EventType.AGENT_TASK_END, good_handler)
        await event_bus.publish(EventType.AGENT_TASK_END, {"task_id": "test"})

        # good_handler 仍被调用
        assert len(received) == 1

    @pytest.mark.asyncio
    async def test_unsubscribe(self, event_bus):
        """测试取消订阅。"""
        received = []

        async def handler(data):
            received.append(data)

        event_bus.subscribe(EventType.INTERVENTION_RECEIVED, handler)
        event_bus.unsubscribe(EventType.INTERVENTION_RECEIVED, handler)
        await event_bus.publish(EventType.INTERVENTION_RECEIVED, {"content": "test"})

        assert len(received) == 0

    @pytest.mark.asyncio
    async def test_publish_multiple_events(self, event_bus):
        """测试发布多个事件。"""
        received = []

        async def handler(data):
            received.append(data)

        event_bus.subscribe(EventType.USER_INPUT_RECEIVED, handler)
        event_bus.subscribe(EventType.TASK_STARTED, handler)

        await event_bus.publish(EventType.USER_INPUT_RECEIVED, {"user_id": "u1"})
        await event_bus.publish(EventType.TASK_STARTED, {"task_id": "t1"})

        assert len(received) == 2


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
