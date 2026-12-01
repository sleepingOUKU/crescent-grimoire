"""配置系统单元测试 — 验证 ConfigManager 新增方法"""
import sys
import os
import json
import tempfile

sys.path.insert(0, r"D:\code\python\chat\crescent-grimoire\src")

import pytest


@pytest.fixture
def config_file():
    """创建一个临时配置文件，包含测试用的各配置段。"""
    data = {
        "intent": {
            "intervention_keywords": ["停止", "取消"],
            "llm_confidence_threshold": 0.8
        },
        "compression": {
            "sync_token_threshold": 6000,
            "workspace_memory_budget": 1500
        },
    }
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False, encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=4)
        path = f.name
    yield path
    os.unlink(path)


@pytest.fixture
def config_manager(config_file):
    from crescent.core.config_manager import ConfigManager
    cm = ConfigManager(config_path=config_file)
    cm.load()
    return cm


class TestConfigManagerNewMethods:
    """测试配置读取方法。"""

    def test_get_intent_config(self, config_manager):
        """get_intent_config() 读取 intent 段。"""
        cfg = config_manager.get_intent_config()
        assert cfg["llm_confidence_threshold"] == 0.8
        assert "intervention_keywords" in cfg


class TestEnsureConfigFromExample:
    """启动时配置文件缺失，自动从 example 模板初始化。"""

    @staticmethod
    def _real_example_text() -> str:
        """读取仓库内真实 example（YAML，带 # 注释），保证测试贴近实际格式。"""
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        return (root / "config" / "global_config.example.yaml").read_text(encoding="utf-8")

    def test_missing_config_copied_from_example(self, tmp_path):
        """配置不存在 + example 存在 → 原样复制（注释保留）且可正常加载。"""
        import yaml

        from crescent.core.config_manager import ConfigManager, ensure_config_from_example

        example_text = self._real_example_text()
        (tmp_path / "global_config.example.yaml").write_text(example_text, encoding="utf-8")
        config_path = tmp_path / "global_config.yaml"

        assert ensure_config_from_example(config_path) is True
        created_text = config_path.read_text(encoding="utf-8")
        created = yaml.safe_load(created_text)
        # 落盘内容 == 模板数据（原样复制，注释保留），不写死具体字段以免模板调整后测试腐烂
        assert created == yaml.safe_load(example_text)
        assert "#" in created_text  # 注释原样保留

        cm = ConfigManager(config_path=str(config_path))
        cm.load()
        assert cm.get("web.port") == created["web"]["port"]

        # round-trip：save() 重写后注释与数据均保留
        cm.set("web.port", 9999)
        cm.save()
        saved_text = config_path.read_text(encoding="utf-8")
        assert yaml.safe_load(saved_text)["web"]["port"] == 9999
        assert "#" in saved_text

    def test_missing_config_copied_from_json_example(self, tmp_path):
        """存量 JSON 模板兼容：剥离 JSONC 注释后落盘。"""
        import json as _json

        from crescent.core.config_manager import ConfigManager, ensure_config_from_example

        example_text = '{"web": {"port": 8127}} // 注释'
        (tmp_path / "global_config.example.json").write_text(example_text, encoding="utf-8")
        config_path = tmp_path / "global_config.json"

        assert ensure_config_from_example(config_path) is True
        assert _json.loads(config_path.read_text(encoding="utf-8")) == {"web": {"port": 8127}}

        cm = ConfigManager(config_path=str(config_path))
        cm.load()
        assert cm.get("web.port") == 8127


    def test_existing_config_untouched(self, tmp_path):
        """配置已存在 → 不做任何复制。"""
        from crescent.core.config_manager import ensure_config_from_example

        config_path = tmp_path / "global_config.json"
        config_path.write_text('{"existing": true}', encoding="utf-8")
        (tmp_path / "global_config.example.json").write_text("{} ", encoding="utf-8")

        assert ensure_config_from_example(config_path) is False
        assert json.loads(config_path.read_text(encoding="utf-8")) == {"existing": True}

    def test_missing_example_falls_back_to_empty(self, tmp_path):
        """example 也不存在 → 返回 False，不创建文件（走空配置降级）。"""
        from crescent.core.config_manager import ConfigManager, ensure_config_from_example

        config_path = tmp_path / "global_config.json"
        assert ensure_config_from_example(config_path) is False
        assert not config_path.exists()

        cm = ConfigManager(config_path=str(config_path))
        cm.load()
        assert cm.get("anything") is None

    def test_load_invokes_example_init(self, tmp_path):
        """ConfigManager.load() 是初始化入口：缺失时自动从模板创建。"""
        from crescent.core.config_manager import ConfigManager

        (tmp_path / "global_config.example.yaml").write_text(
            self._real_example_text(), encoding="utf-8"
        )
        cm = ConfigManager(config_path=str(tmp_path / "global_config.yaml"))
        cm.load()
        assert (tmp_path / "global_config.yaml").exists()

    def test_get_compression_config_prefers_compression_section(self, config_manager):
        """get_compression_config() 优先读取 compression 新段。"""
        cfg = config_manager.get_compression_config()
        # compression 段的 sync_token_threshold 应该映射到 token_budget
        assert cfg.token_budget == 6000  # 来自 compression.sync_token_threshold 的映射


class TestCompressionConfigDefaultsUnified:
    """默认值统一：get_compression_config 的 fallback 必须与 dataclass 一致。

    历史 bug：config_manager 在方法体内硬编码 fallback（如 blob_threshold=2000），
    与 CompressionConfig 的 dataclass 默认（10000）两套值并存，导致「读代码以为
    10000、实际生效 2000」。本类防回归。
    """

    def _cm(self, data: dict):
        from crescent.core.config_manager import ConfigManager

        cm = ConfigManager(config_path="/nonexistent/path.json")
        cm._data = data
        return cm

    def test_fallback_matches_dataclass_defaults(self):
        from dataclasses import fields

        from crescent.models.context import CompressionConfig

        cfg = self._cm({}).get_compression_config()
        base = CompressionConfig()
        # token_budget_from_config 是派生标记，由 sync_token_threshold 决定，跳过
        skip = {"token_budget_from_config"}
        for f in fields(CompressionConfig):
            if f.name in skip:
                continue
            assert getattr(cfg, f.name) == getattr(base, f.name), (
                f"{f.name} fallback 与 dataclass 默认不一致"
            )

    def test_blob_threshold_fallback_is_dataclass_default(self):
        cfg = self._cm({}).get_compression_config()
        assert cfg.blob_threshold == 10000
        assert cfg.blob_preview_chars == 500

    def test_explicit_blob_threshold_is_respected(self):
        cfg = self._cm({"compression": {"blob_threshold": 2000}}).get_compression_config()
        assert cfg.blob_threshold == 2000


class TestConfigUpdateFlow:
    """测试配置更新流程（模拟前端保存）。"""

    def test_save_and_reload_compression(self, config_file):
        """保存 compression 配置后重新加载，值应保留。"""
        from crescent.core.config_manager import ConfigManager
        cm = ConfigManager(config_path=config_file)
        cm.load()

        # 模拟前端保存
        cm.set("compression.sync_token_threshold", 9000)
        cm.save()

        # 重新加载
        cm2 = ConfigManager(config_path=config_file)
        cm2.load()
        assert cm2.get_compression_config().token_budget == 9000


class TestStripJsonc:
    """JSONC 注释剥离：只删注释，不误伤字符串字面量。"""

    def test_line_and_block_comments_removed(self):
        from crescent.core.config_manager import strip_jsonc

        text = '{\n  // 行注释\n  "a": 1, /* 块注释 */\n  "b": 2\n}'
        assert json.loads(strip_jsonc(text)) == {"a": 1, "b": 2}

    def test_comment_markers_inside_strings_kept(self):
        from crescent.core.config_manager import strip_jsonc

        text = '{"base_url": "http://127.0.0.1:8000/v1/", "pattern": "a/*b*/c"}'
        assert json.loads(strip_jsonc(text)) == {
            "base_url": "http://127.0.0.1:8000/v1/",
            "pattern": "a/*b*/c",
        }

    def test_escaped_quote_inside_string(self):
        from crescent.core.config_manager import strip_jsonc

        text = '{"s": "he said \\"// not a comment\\""}'
        assert json.loads(strip_jsonc(text)) == {"s": 'he said "// not a comment"'}

    def test_text_without_comments_unchanged(self):
        from crescent.core.config_manager import strip_jsonc

        text = '{"a": [1, 2], "b": {"c": "x"}}'
        assert strip_jsonc(text) == text


class TestEnsureConfigFromExampleWithComments:
    """回归：模板带 // 注释时仍能初始化（此前实现只校验不剥离，模板加注释即静默失败）。"""

    def test_commented_template_is_stripped(self, tmp_path):
        from crescent.core.config_manager import ConfigManager, ensure_config_from_example

        (tmp_path / "global_config.example.json").write_text(
            '{\n  // 说明：Web 服务\n  "web": {"port": 8127, "host": "0.0.0.0"},\n'
            '  "providers": {}, // 结尾注释\n  "models": {}\n}\n',
            encoding="utf-8",
        )
        config_path = tmp_path / "global_config.json"

        assert ensure_config_from_example(config_path) is True
        created = json.loads(config_path.read_text(encoding="utf-8"))  # 落盘的是纯 JSON
        assert created["web"]["port"] == 8127

        cm = ConfigManager(config_path=str(config_path))
        cm.load()
        assert cm.get("web.host") == "0.0.0.0"


class TestMergeMissingFromTemplate:
    """启动时以模板补齐缺失配置项（只补不改，不落盘）。"""

    @staticmethod
    def _write_pair(tmp_path, template: str, current: dict) -> str:
        (tmp_path / "global_config.example.json").write_text(template, encoding="utf-8")
        config_path = tmp_path / "global_config.json"
        config_path.write_text(json.dumps(current, ensure_ascii=False), encoding="utf-8")
        return str(config_path)

    def test_missing_keys_added_and_existing_kept(self, tmp_path):
        from crescent.core.config_manager import ConfigManager

        config_path = self._write_pair(
            tmp_path,
            '{"web": {"port": 8127, "host": "0.0.0.0"}, '
            '"update": {"branch": "", "remote": "origin"}}',
            {"web": {"port": 9000}},
        )
        cm = ConfigManager(config_path=config_path)
        cm.load()

        added = cm.merge_missing_from_template()

        # 整段缺失只记顶层路径；段内缺失记叶子路径
        assert sorted(added) == ["update", "web.host"]
        assert cm.get("web.port") == 9000  # 已有值不被覆盖
        assert cm.get("web.host") == "0.0.0.0"
        assert cm.get("update.branch") == ""

    def test_explicit_null_value_kept(self, tmp_path):
        from crescent.core.config_manager import ConfigManager

        config_path = self._write_pair(
            tmp_path,
            '{"persona": {"current_persona_id": "p1"}}',
            {"persona": {"current_persona_id": None}},
        )
        cm = ConfigManager(config_path=config_path)
        cm.load()

        assert cm.merge_missing_from_template() == []
        assert cm.get("persona.current_persona_id") is None

    def test_does_not_write_to_disk(self, tmp_path):
        from crescent.core.config_manager import ConfigManager

        config_path = self._write_pair(tmp_path, '{"update": {"branch": ""}}', {"web": {}})
        before = (tmp_path / "global_config.json").read_text(encoding="utf-8")
        cm = ConfigManager(config_path=config_path)
        cm.load()

        assert cm.merge_missing_from_template() == ["update"]
        assert (tmp_path / "global_config.json").read_text(encoding="utf-8") == before

    def test_missing_or_invalid_template_is_noop(self, tmp_path):
        from crescent.core.config_manager import ConfigManager

        # 模板不存在
        config_path = tmp_path / "global_config.json"
        config_path.write_text('{"web": {}}', encoding="utf-8")
        cm = ConfigManager(config_path=str(config_path))
        cm.load()
        assert cm.merge_missing_from_template() == []

        # 模板损坏（非法 JSON）
        (tmp_path / "global_config.example.json").write_text('{"web": ', encoding="utf-8")
        assert cm.merge_missing_from_template() == []


class TestUpdateConfig:
    """update 段读取：缺失字段用内置默认值补齐（三级合并 getter）。"""

    def test_defaults_when_section_missing(self, tmp_path):
        from crescent.core.config_manager import ConfigManager

        p = tmp_path / "global_config.json"
        p.write_text("{}", encoding="utf-8")
        cm = ConfigManager(config_path=str(p))
        cm.load()

        cfg = cm.get_update_config()
        assert cfg["remote"] == "origin"
        assert cfg["branch"] == ""
        assert cfg["uv_path"] == ""
        assert cfg["snapshot_data"] is True
        assert cfg["keep_snapshots"] == 3
        assert cfg["snapshot_max_mb"] == 2048

    def test_user_values_win_over_defaults(self, tmp_path):
        from crescent.core.config_manager import ConfigManager

        p = tmp_path / "global_config.json"
        p.write_text(
            json.dumps({"update": {"branch": "release", "snapshot_data": False}}),
            encoding="utf-8",
        )
        cm = ConfigManager(config_path=str(p))
        cm.load()

        cfg = cm.get_update_config()
        assert cfg["branch"] == "release"
        assert cfg["snapshot_data"] is False
        assert cfg["remote"] == "origin"  # 未覆盖的字段仍取默认值


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
