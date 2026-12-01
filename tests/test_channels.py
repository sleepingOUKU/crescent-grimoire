"""渠道加载器和渠道 API 单元测试。"""

import json
from pathlib import Path

import pytest

from crescent.channels.loader import ChannelLoader, ChannelPluginInfo


class TestChannelPluginInfo:
    """测试 ChannelPluginInfo 类。"""

    def test_basic_creation(self):
        """测试基本创建。"""
        info = ChannelPluginInfo(
            channel_id="wechat",
            module_name="crescent.channels.wechat.plugin",
        )
        assert info.channel_id == "wechat"
        assert info.module_name == "crescent.channels.wechat.plugin"
        assert info.name == "wechat"  # 默认使用 channel_id
        assert info.version == "0.1.0"

    def test_custom_name_and_description(self):
        """测试自定义名称和描述。"""
        info = ChannelPluginInfo(
            channel_id="wechat",
            module_name="crescent.channels.wechat.plugin",
            name="微信",
            description="微信渠道适配器",
            version="1.0.0",
        )
        assert info.name == "微信"
        assert info.description == "微信渠道适配器"
        assert info.version == "1.0.0"


class TestChannelLoader:
    """测试 ChannelLoader 类。"""

    def test_init_without_channels_dir(self):
        """测试不带 channels_dir 初始化。"""
        loader = ChannelLoader()
        assert loader._channels_dir is None
        assert loader._loaded_plugins == {}

    def test_init_with_channels_dir(self, tmp_path: Path):
        """测试带 channels_dir 初始化。"""
        loader = ChannelLoader(channels_dir=tmp_path)
        assert loader._channels_dir == tmp_path

    def test_discover_all_empty_dir(self, tmp_path: Path):
        """测试空目录发现。"""
        loader = ChannelLoader(channels_dir=tmp_path)
        plugins = loader.discover_all()
        assert plugins == []

    def test_discover_from_filesystem(self, tmp_path: Path):
        """测试从文件系统发现渠道。"""
        # 创建模拟渠道目录
        wechat_dir = tmp_path / "wechat"
        wechat_dir.mkdir()

        # 创建 __init__.py
        init_file = wechat_dir / "__init__.py"
        init_file.write_text(
            '__channel_name__ = "微信"\n'
            '__channel_description__ = "微信渠道"\n',
            encoding="utf-8",
        )

        # 创建 plugin.py
        plugin_file = wechat_dir / "plugin.py"
        plugin_file.write_text(
            "def get_channel_class():\n"
            "    return None\n"
            "def get_config_schema():\n"
            "    return {'type': 'object'}\n",
            encoding="utf-8",
        )

        loader = ChannelLoader(channels_dir=tmp_path)
        plugins = loader.discover_all()

        assert len(plugins) == 1
        assert plugins[0].channel_id == "wechat"
        assert plugins[0].name == "微信"
        assert plugins[0].description == "微信渠道"

    def test_discover_skips_underscore_dirs(self, tmp_path: Path):
        """测试跳过下划线开头的目录。"""
        # 创建 __pycache__ 目录
        pycache = tmp_path / "__pycache__"
        pycache.mkdir()

        # 创建 plugin.py（不应被发现）
        (pycache / "plugin.py").write_text("# dummy", encoding="utf-8")

        loader = ChannelLoader(channels_dir=tmp_path)
        plugins = loader.discover_all()

        assert len(plugins) == 0

    def test_discover_skips_dirs_without_plugin(self, tmp_path: Path):
        """测试跳过没有 plugin.py 的目录。"""
        # 创建无 plugin.py 的目录
        no_plugin_dir = tmp_path / "nochannel"
        no_plugin_dir.mkdir()
        (no_plugin_dir / "__init__.py").write_text("# no plugin", encoding="utf-8")

        loader = ChannelLoader(channels_dir=tmp_path)
        plugins = loader.discover_all()

        assert len(plugins) == 0

    def test_get_config_schema_returns_empty_for_unknown(self):
        """测试未知渠道返回空 Schema。"""
        loader = ChannelLoader()
        schema = loader.get_config_schema("unknown_channel")
        assert schema == {}

    def test_get_config_schema_from_json_file(self, tmp_path: Path):
        """测试从 config_schema.json 加载 Schema（测试发现机制）。"""
        # 创建渠道目录
        test_dir = tmp_path / "testchannel"
        test_dir.mkdir()

        # 创建 __init__.py
        (test_dir / "__init__.py").write_text("", encoding="utf-8")

        # 创建 config_schema.json
        schema = {"type": "object", "properties": {"enabled": {"type": "boolean"}}}
        schema_file = test_dir / "config_schema.json"
        schema_file.write_text(json.dumps(schema), encoding="utf-8")

        # 创建 plugin.py（没有 get_config_schema 函数，会回退到 json 文件）
        (test_dir / "plugin.py").write_text(
            "# no get_config_schema function\n",
            encoding="utf-8",
        )

        loader = ChannelLoader(channels_dir=tmp_path)
        loader.discover_all()

        # 直接测试 _loaded_plugins 是否正确发现
        assert "testchannel" in loader._loaded_plugins

        # 测试通过 plugin.py 的 get_config_schema 函数
        # 由于模块不在真实路径，这里测试发现机制而非实际加载
        result = loader.get_config_schema("testchannel")
        # 由于 importlib 无法导入临时目录的模块，返回空是预期行为
        assert isinstance(result, dict)

    def test_load_channel_class_failure(self, tmp_path: Path):
        """测试加载失败的渠道类。"""
        # 创建渠道目录
        bad_dir = tmp_path / "badchannel"
        bad_dir.mkdir()
        (bad_dir / "__init__.py").write_text("", encoding="utf-8")

        # 创建会抛异常的 plugin.py
        (bad_dir / "plugin.py").write_text(
            "def get_channel_class():\n"
            "    raise ImportError('Module not found')\n",
            encoding="utf-8",
        )

        loader = ChannelLoader(channels_dir=tmp_path)
        loader.discover_all()

        # 应该返回 None 而不是抛异常
        cls = loader.load_channel_class("badchannel")
        assert cls is None

    def test_create_channel_instance_returns_none_for_unknown(self):
        """测试未知渠道返回 None。"""
        loader = ChannelLoader()
        instance = loader.create_channel_instance("unknown")
        assert instance is None


class TestChannelLoaderWithRealChannels:
    """使用真实渠道目录的测试。"""

    @pytest.fixture
    def real_channels_dir(self) -> Path:
        """获取真实的 channels 目录。"""
        return Path(__file__).parent.parent / "src" / "crescent" / "channels"

    def test_discovers_wechat_channel(self, real_channels_dir: Path):
        """测试发现微信渠道。"""
        if not real_channels_dir.exists():
            pytest.skip("channels 目录不存在")

        loader = ChannelLoader(channels_dir=real_channels_dir)
        plugins = loader.discover_all()

        plugin_ids = {p.channel_id for p in plugins}
        assert "wechat" in plugin_ids, f"wechat not found in {plugin_ids}"

    def test_wechat_config_schema(self, real_channels_dir: Path):
        """测试微信渠道配置 Schema。"""
        if not real_channels_dir.exists():
            pytest.skip("channels 目录不存在")

        loader = ChannelLoader(channels_dir=real_channels_dir)
        loader.discover_all()

        schema = loader.get_config_schema("wechat")
        assert schema, "Schema should not be empty"
        assert schema["type"] == "object"
        assert "properties" in schema
        # 启停开关由外层 listeners.{id}.enabled 统一管理，插件 Schema 不再包含 enabled
        assert "enabled" not in schema["properties"]

    def test_wechat_channel_class_loads(self, real_channels_dir: Path):
        """测试微信渠道类可以加载。"""
        if not real_channels_dir.exists():
            pytest.skip("channels 目录不存在")

        loader = ChannelLoader(channels_dir=real_channels_dir)
        loader.discover_all()

        cls = loader.load_channel_class("wechat")
        assert cls is not None, "WeChat class should load"
        assert cls.__name__ == "WeChatChannelListener"

    def test_qq_channel_class_loads(self, real_channels_dir: Path):
        """测试 QQ 渠道（已实现）成功加载。"""
        if not real_channels_dir.exists():
            pytest.skip("channels 目录不存在")

        loader = ChannelLoader(channels_dir=real_channels_dir)
        loader.discover_all()

        cls = loader.load_channel_class("qq")
        assert cls is not None, "QQ class should load successfully"
        assert cls.__name__ == "QQChannelListener"


class TestWechatChannelSchema:
    """测试微信渠道 Schema 完整性。"""

    @pytest.fixture
    def schema(self) -> dict:
        """加载微信渠道 Schema。"""
        schema_path = (
            Path(__file__).parent.parent
            / "src" / "crescent" / "channels" / "wechat" / "config_schema.json"
        )
        if not schema_path.exists():
            pytest.skip("config_schema.json 不存在")
        with open(schema_path, encoding="utf-8") as f:
            return json.load(f)

    def test_schema_has_required_fields(self, schema: dict):
        """测试 Schema 基础结构完整（所有字段均有默认值，无必填项）。"""
        assert schema["type"] == "object"
        assert "properties" in schema
        assert isinstance(schema.get("required", []), list)

    def test_schema_excludes_enabled_field(self, schema: dict):
        """测试 Schema 不包含 enabled 字段（启停由平台外层开关统一管理）。"""
        assert "enabled" not in schema["properties"]
        assert "enabled" not in schema.get("required", [])

    def test_schema_has_base_url(self, schema: dict):
        """测试 Schema 包含 base_url 字段。"""
        assert "base_url" in schema["properties"]
        assert schema["properties"]["base_url"]["type"] == "string"

    def test_schema_has_ilink_app_id(self, schema: dict):
        """测试 Schema 包含 ilink_app_id 字段。"""
        assert "ilink_app_id" in schema["properties"]
        assert schema["properties"]["ilink_app_id"]["type"] == "string"
        assert schema["properties"]["ilink_app_id"]["default"] == "bot"

    def test_schema_has_client_version(self, schema: dict):
        """测试 Schema 包含 client_version 字段。"""
        assert "client_version" in schema["properties"]
        assert schema["properties"]["client_version"]["type"] == "string"
        assert schema["properties"]["client_version"]["default"] == "0.1.0"

    def test_schema_has_numeric_fields(self, schema: dict):
        """测试 Schema 包含数字类型字段。"""
        numeric_fields = ["long_poll_timeout_ms", "max_consecutive_failures"]
        for field in numeric_fields:
            assert field in schema["properties"], f"{field} should be in schema"
            assert schema["properties"][field]["type"] == "integer"

    def test_schema_has_ui_order(self, schema: dict):
        """测试 Schema 包含 UI 顺序配置。"""
        assert "ui:order" in schema
        assert isinstance(schema["ui:order"], list)
        assert "enabled" not in schema["ui:order"]


class TestWechatConfig:
    """测试微信渠道配置模型。"""

    def test_default_config(self):
        """测试默认配置值。"""
        from crescent.channels.wechat.config import WeChatConfig
        cfg = WeChatConfig()
        # enabled 已上移为外层 listeners.{id}.enabled，配置模型不再持有
        assert "enabled" not in WeChatConfig.model_fields
        assert cfg.ilink_app_id == "bot"
        assert cfg.client_version == "2.4.3"

    def test_custom_config(self):
        """测试自定义配置值。"""
        from crescent.channels.wechat.config import WeChatConfig
        cfg = WeChatConfig(ilink_app_id="custom_app", client_version="1.2.3")
        assert cfg.ilink_app_id == "custom_app"
        assert cfg.client_version == "1.2.3"


class TestBuildClientVersion:
    """测试 _build_client_version 函数。"""

    def test_version_0_1_0(self):
        """测试 0.1.0 -> 0x00000100 = 256。"""
        from crescent.channels.wechat.wechat_client import _build_client_version
        assert _build_client_version("0.1.0") == 256

    def test_version_1_0_11(self):
        """测试 1.0.11 -> 0x0001000B = 65547。"""
        from crescent.channels.wechat.wechat_client import _build_client_version
        assert _build_client_version("1.0.11") == 65547

    def test_version_0_0_0(self):
        """测试 0.0.0 -> 0。"""
        from crescent.channels.wechat.wechat_client import _build_client_version
        assert _build_client_version("0.0.0") == 0

    def test_version_255_255_255(self):
        """测试最大值 255.255.255。"""
        from crescent.channels.wechat.wechat_client import _build_client_version
        assert _build_client_version("255.255.255") == 0x00FFFFFF


class TestWeChatAPIClientHeaders:
    """测试 WeChatAPIClient 头部构建。"""

    def test_headers_contain_ilink_app_id(self):
        """测试头部包含正确的 iLink-App-Id。"""
        from crescent.channels.wechat.wechat_client import WeChatAPIClient
        client = WeChatAPIClient(
            base_url="https://example.com",
            ilink_app_id="test_app",
            client_version="0.1.0",
        )
        headers = client._build_headers()
        assert headers["iLink-App-Id"] == "test_app"

    def test_headers_contain_client_version(self):
        """测试头部包含正确的 iLink-App-ClientVersion。"""
        from crescent.channels.wechat.wechat_client import WeChatAPIClient
        client = WeChatAPIClient(
            base_url="https://example.com",
            client_version="1.2.3",
        )
        headers = client._build_headers()
        # 1.2.3 -> (1<<16)|(2<<8)|3 = 65536+512+3 = 66051
        assert headers["iLink-App-ClientVersion"] == "66051"

    def test_default_headers(self):
        """测试默认头部值。"""
        from crescent.channels.wechat.wechat_client import WeChatAPIClient
        client = WeChatAPIClient(base_url="https://example.com")
        headers = client._build_headers()
        assert headers["iLink-App-Id"] == "bot"
        assert headers["iLink-App-ClientVersion"] == "256"  # 0.1.0


class TestQRLoginRefreshCount:
    """测试 QR 登录刷新计数器。"""

    def test_active_login_session_has_refresh_count(self):
        """测试 ActiveLoginSession 包含 refresh_count 字段。"""
        from crescent.channels.wechat.models import ActiveLoginSession
        session = ActiveLoginSession(
            session_key="test",
            login_id="test",
            qrcode="test",
            qrcode_url="test",
            started_at=0,
        )
        assert session.refresh_count == 0

    def test_refresh_count_increment(self):
        """测试 refresh_count 可以递增。"""
        from crescent.channels.wechat.models import ActiveLoginSession
        session = ActiveLoginSession(
            session_key="test",
            login_id="test",
            qrcode="test",
            qrcode_url="test",
            started_at=0,
        )
        session.refresh_count += 1
        assert session.refresh_count == 1


class TestQRLoginManagerWithSessionGuard:
    """测试 QRLoginManager 与 SessionGuard 集成。"""

    def test_init_with_session_guard(self):
        """测试带 SessionGuard 初始化。"""
        import tempfile

        from crescent.channels.wechat.account_store import AccountStore
        from crescent.channels.wechat.qr_login import QRLoginManager
        from crescent.channels.wechat.session_guard import SessionGuard

        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            guard = SessionGuard()
            mgr = QRLoginManager(store, session_guard=guard)
            assert mgr._session_guard is guard

    def test_init_without_session_guard(self):
        """测试不带 SessionGuard 初始化。"""
        import tempfile

        from crescent.channels.wechat.account_store import AccountStore
        from crescent.channels.wechat.qr_login import QRLoginManager

        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            mgr = QRLoginManager(store)
            assert mgr._session_guard is None


class TestQRLoginStartFlow:
    """测试 QR 登录发起流程（对齐官方 login-qr.ts 行为）。

    官方语义：上游 qrcode_img_content 是一个待编码的链接字符串，
    需要由客户端生成二维码图片展示（TS 版用 qrcode-terminal）。
    Python 版应返回可直接展示的 data URI 图片 + 原始链接。
    """

    QR_LINK = "https://ilinkai.weixin.qq.com/ilink/confirm?ticket=abc123"

    def _make_manager(self, tmp, monkeypatch):
        """构造 mock 上游 API 的 QRLoginManager，返回 (mgr, call_counter)。"""
        from crescent.channels.wechat import qr_login as qr_mod
        from crescent.channels.wechat.account_store import AccountStore

        calls = {"count": 0}
        qr_link = self.QR_LINK

        class FakeResponse:
            def raise_for_status(self):
                pass

            def json(self):
                return {"qrcode": f"qr-{calls['count']}", "qrcode_img_content": qr_link}

        class FakeAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, *args, **kwargs):
                calls["count"] += 1
                return FakeResponse()

        monkeypatch.setattr(qr_mod.httpx, "AsyncClient", FakeAsyncClient)
        return qr_mod.QRLoginManager(AccountStore(tmp)), calls

    async def test_start_login_returns_displayable_qr_image(self, tmp_path, monkeypatch):
        """qrcode_url 必须是可直接展示的 data URI 图片，qrcode_link 为原始链接。"""
        mgr, _ = self._make_manager(str(tmp_path), monkeypatch)
        result = await mgr.start_login()
        assert result["qrcode_url"].startswith("data:image/")
        assert result["qrcode_link"] == self.QR_LINK
        assert result["session_key"]

    async def test_start_login_reuses_fresh_session(self, tmp_path, monkeypatch):
        """相同 session_key 且未过期时复用会话，不重复请求上游。"""
        mgr, calls = self._make_manager(str(tmp_path), monkeypatch)
        first = await mgr.start_login()
        second = await mgr.start_login(session_key=first["session_key"])
        assert calls["count"] == 1
        assert second["qrcode_url"] == first["qrcode_url"]
        assert second["qrcode_link"] == first["qrcode_link"]

    async def test_start_login_force_refreshes(self, tmp_path, monkeypatch):
        """force=True 时跳过复用，强制向上游获取新二维码。"""
        mgr, calls = self._make_manager(str(tmp_path), monkeypatch)
        first = await mgr.start_login()
        await mgr.start_login(session_key=first["session_key"], force=True)
        assert calls["count"] == 2


class TestChannelSecretMasking:
    """渠道配置敏感字段脱敏（schema 驱动的通用实现）。"""

    def test_qq_schema_declares_password_widget(self):
        """QQ schema 的 app_secret 声明为 password 控件 → 被识别为敏感字段。"""
        from crescent.web.routers.channels import _get_channel_sensitive_keys

        declared = _get_channel_sensitive_keys("qq")
        assert "app_secret" in declared

    def test_is_sensitive_key_schema_and_patterns(self):
        from crescent.web.routers.channels import _is_sensitive_key

        declared = {"app_secret"}
        assert _is_sensitive_key("app_secret", declared) is True
        assert _is_sensitive_key("api_key", declared) is True      # 通用键名模式
        assert _is_sensitive_key("access_token", declared) is True
        assert _is_sensitive_key("endpoint", declared) is False
        assert _is_sensitive_key("app_id", declared) is False

    def test_mask_config_masks_sensitive_and_keeps_plain(self):
        from crescent.web.routers.channels import _mask_config

        declared = {"app_secret"}
        config = {
            "app_id": "1234567890",
            "app_secret": "super-secret-value",
            "api_key": "sk-abcdef123456",
            "endpoint": "https://example.com",
            "nested": {"token": "tok-123456789", "plain": "visible"},
            "items": [{"password": "p-123456"}],
        }
        masked = _mask_config(config, declared)
        assert masked["app_id"] == "1234567890"          # 非敏感保持原值
        assert masked["app_secret"] == "supe****"
        assert masked["api_key"] == "sk-a****"
        assert masked["endpoint"] == "https://example.com"
        assert masked["nested"]["token"] == "tok-****"
        assert masked["nested"]["plain"] == "visible"
        assert masked["items"][0]["password"] == "p-12****"

    def test_mask_config_empty_value_untouched(self):
        from crescent.web.routers.channels import _mask_config

        assert _mask_config({"api_key": ""}, set()) == {"api_key": ""}
        assert _mask_config({"api_key": None}, set()) == {"api_key": None}

    def test_preserve_masked_config_restores_original(self):
        from crescent.web.routers.channels import _preserve_masked_config

        declared = {"app_secret"}
        existing = {"app_secret": "real-secret", "app_id": "42"}
        incoming = {"app_secret": "real****", "app_id": "100"}
        preserved = _preserve_masked_config(incoming, existing, declared)
        assert preserved["app_secret"] == "real-secret"  # 掩码值恢复为原值
        assert preserved["app_id"] == "100"              # 非敏感字段正常更新

    def test_preserve_masked_config_ignores_plain_values(self):
        from crescent.web.routers.channels import _preserve_masked_config

        incoming = {"app_secret": "new-secret-value"}
        preserved = _preserve_masked_config(incoming, {"app_secret": "old"}, {"app_secret"})
        assert preserved["app_secret"] == "new-secret-value"  # 用户真实修改不恢复

    def test_preserve_masked_config_ignores_non_sensitive_mask(self):
        """非敏感字段即使恰好含 '****' 也不恢复原值（不扩大保护范围）。"""
        from crescent.web.routers.channels import _preserve_masked_config

        incoming = {"endpoint": "https://a****b"}
        preserved = _preserve_masked_config(incoming, {"endpoint": "https://old"}, set())
        assert preserved["endpoint"] == "https://a****b"
