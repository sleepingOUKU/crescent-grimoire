"""渠道启停开关单一化测试。

设计约定：外层 ``listeners.{id}.enabled`` 是渠道唯一的启停开关。
- 插件配置 Schema 不再包含 enabled 字段（避免与外层开关重复、互相打架）
- 渠道 start() 只读取外层 enabled，忽略内层 config.enabled
- ConfigManager 加载时将遗留的内层 config.enabled 迁移到外层（外层优先）
- PUT 接口剥离内层 enabled 键；禁用运行中的渠道时应真正停止
"""

import json
from pathlib import Path

import pytest

_CHANNELS_DIR = Path(__file__).parent.parent / "src" / "crescent" / "channels"


def _load_schema(channel_id: str) -> dict:
    schema_path = _CHANNELS_DIR / channel_id / "config_schema.json"
    if not schema_path.exists():
        pytest.skip(f"{channel_id} config_schema.json 不存在")
    with open(schema_path, encoding="utf-8") as f:
        return json.load(f)


class TestSchemaExcludesEnabled:
    """插件 Schema 不应再暴露 enabled 字段（启停由平台外层开关统一管理）。"""

    def test_qq_schema_excludes_enabled(self):
        schema = _load_schema("qq")
        assert "enabled" not in schema["properties"]
        assert "enabled" not in schema.get("required", [])
        assert "enabled" not in schema.get("ui:order", [])

    def test_wechat_schema_excludes_enabled(self):
        schema = _load_schema("wechat")
        assert "enabled" not in schema["properties"]
        assert "enabled" not in schema.get("required", [])
        assert "enabled" not in schema.get("ui:order", [])


class TestConfigModelsExcludeEnabled:
    """渠道配置模型不再持有 enabled 字段，但须容忍历史遗留的内层 enabled 键。"""

    def test_qq_config_excludes_enabled(self):
        from crescent.channels.qq.config import QQConfig

        assert "enabled" not in QQConfig.model_fields
        # 历史配置的内层 enabled 键不应导致构造失败
        cfg = QQConfig(**{"enabled": True, "app_id": "a", "app_secret": "b"})
        assert cfg.app_id == "a"

    def test_wechat_config_excludes_enabled(self):
        from crescent.channels.wechat.config import WeChatConfig

        assert "enabled" not in WeChatConfig.model_fields
        cfg = WeChatConfig(**{"enabled": True})
        assert cfg.ilink_app_id == "bot"


class TestChannelStartRespectsOuterEnabled:
    """渠道 start() 只能依据外层 enabled 判断启停。"""

    @pytest.mark.asyncio
    async def test_qq_start_ignores_inner_enabled(self):
        """外层 enabled=false 时，即使内层 config.enabled=true 也不启动。"""
        from crescent.channels.qq.qq_channel import QQChannelListener

        listener = QQChannelListener(
            config={
                "enabled": False,
                "config": {"enabled": True, "app_id": "x", "app_secret": "y"},
            }
        )
        await listener.start()
        assert listener.is_running() is False

    @pytest.mark.asyncio
    async def test_wechat_start_ignores_inner_enabled(self, tmp_path: Path):
        """外层 enabled=false 时，即使内层 config.enabled=true 也不启动 Monitor。"""
        from crescent.channels.wechat.wechat_channel import WeChatChannelListener

        listener = WeChatChannelListener(
            config={
                "enabled": False,
                "config": {"enabled": True, "data_dir": str(tmp_path)},
            }
        )
        await listener.start()
        assert listener.is_running() is False


class TestConfigManagerEnabledPassThrough:
    """ConfigManager 不再改写 listeners 段：内层 config.enabled 原样保留。"""

    def _load(self, tmp_path: Path, listeners: dict):
        from crescent.core.config_manager import ConfigManager

        cfg_path = tmp_path / "global_config.json"
        cfg_path.write_text(
            json.dumps({"listeners": listeners}, ensure_ascii=False), encoding="utf-8"
        )
        mgr = ConfigManager(str(cfg_path))
        mgr.load()
        return mgr

    def test_inner_enabled_left_in_place(self, tmp_path: Path):
        """外层缺失 enabled 时保持原样，不迁移内层值。"""
        mgr = self._load(
            tmp_path, {"qq": {"config": {"enabled": True, "data_dir": "data/qq"}}}
        )
        assert mgr.get("listeners.qq.enabled") is None
        assert mgr.get("listeners.qq.config") == {"enabled": True, "data_dir": "data/qq"}

    def test_outer_and_inner_both_preserved(self, tmp_path: Path):
        """外层与内层 enabled 均原样保留，互不覆盖。"""
        mgr = self._load(
            tmp_path,
            {"qq": {"enabled": False, "config": {"enabled": True, "data_dir": "x"}}},
        )
        assert mgr.get("listeners.qq.enabled") is False
        assert mgr.get("listeners.qq.config") == {"enabled": True, "data_dir": "x"}


class TestUpdateChannelApi:
    """PUT /api/channels/{id} 的 enabled 语义。"""

    @pytest.mark.asyncio
    async def test_put_strips_legacy_inner_enabled(self, client, app_with_config):
        """请求体内层 config.enabled 被剥离，不写入存储。"""
        resp = await client.put(
            "/api/channels/qq",
            json={"config": {"enabled": True, "sandbox": False}},
        )
        assert resp.status_code == 200
        cfg_mgr = app_with_config._components["config_manager"]
        stored = cfg_mgr.get("listeners.qq")
        assert "enabled" not in stored["config"]
        assert stored["config"]["sandbox"] is False

    @pytest.mark.asyncio
    async def test_put_disable_stops_running_channel(self, client, app_with_config):
        """禁用运行中的渠道时应真正停止监听器。"""
        import asyncio

        from crescent.channels.qq.qq_channel import QQChannelListener

        # 测试应用不启动渠道监听，手动注册一个实例并模拟运行中
        listener_mgr = app_with_config._components["listener_manager"]
        listener = QQChannelListener(config={"enabled": True, "config": {}})
        listener_mgr.register(listener)
        listener._running = True  # 模拟运行中

        resp = await client.put("/api/channels/qq", json={"enabled": False})
        assert resp.status_code == 200

        await asyncio.sleep(0.2)  # 等待后台停止任务执行
        assert listener.is_running() is False
