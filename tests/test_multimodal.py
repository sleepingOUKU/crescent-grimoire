"""Tests for multimodal image support (Tasks 1-13)."""

import base64
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.capability.context.image_processor import ImageProcessor
from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.core.config_manager import ConfigManager
from crescent.core.llm_engine import LLMEngine
from crescent.models.context import ChatMessage, ImageRef, make_image_content
from crescent.models.message import ChannelMessage
from crescent.models.tool import ToolCallResult, ToolMeta
from crescent.storage.image_storage import ImageStorage

# ── TestImageRef (sync) ──


class TestImageRef:
    def test_defaults(self):
        ref = ImageRef()
        assert ref.path == ""
        assert ref.mime_type == "image/jpeg"
        assert ref.width == 0
        assert ref.height == 0
        assert ref.size_bytes == 0

    def test_to_dict_round_trip(self):
        ref = ImageRef(path="images/s1/abc.jpg", mime_type="image/png", width=1024, height=768, size_bytes=2048)
        d = ref.to_dict()
        assert d["path"] == "images/s1/abc.jpg"
        assert d["mime_type"] == "image/png"
        assert d["width"] == 1024
        ref2 = ImageRef.from_dict(d)
        assert ref2.path == ref.path
        assert ref2.mime_type == ref.mime_type
        assert ref2.width == ref.width
        assert ref2.height == ref.height
        assert ref2.size_bytes == ref.size_bytes

    def test_from_dict_missing_keys(self):
        ref = ImageRef.from_dict({})
        assert ref.path == ""
        assert ref.mime_type == "image/jpeg"


# ── TestImageStorage (async) ──


class TestImageStorage:
    @pytest.fixture
    def tmp_data(self, tmp_path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        return data_dir

    @pytest.fixture
    def image_storage(self, tmp_data):
        return ImageStorage(tmp_data)

    @pytest.fixture
    def sample_bytes(self):
        return b"\xff\xd8\xff\xe0fake_jpeg_data\xff\xd9"

    @pytest.fixture
    def sample_file(self, tmp_path, sample_bytes):
        p = tmp_path / "test_image.jpg"
        p.write_bytes(sample_bytes)
        return p

    def test_is_image_file(self):
        assert ImageStorage.is_image_file("photo.jpg") is True
        assert ImageStorage.is_image_file("photo.PNG") is True
        assert ImageStorage.is_image_file("photo.webp") is True
        assert ImageStorage.is_image_file("photo.gif") is True
        assert ImageStorage.is_image_file("doc.txt") is False
        assert ImageStorage.is_image_file("script.py") is False

    def test_get_mime_type(self):
        assert ImageStorage.get_mime_type("a.jpg") == "image/jpeg"
        assert ImageStorage.get_mime_type("a.jpeg") == "image/jpeg"
        assert ImageStorage.get_mime_type("a.png") == "image/png"
        assert ImageStorage.get_mime_type("a.webp") == "image/webp"
        assert ImageStorage.get_mime_type("a.gif") == "image/gif"
        assert ImageStorage.get_mime_type("a.xyz") == "image/jpeg"

    async def test_save(self, image_storage, sample_bytes):
        ref = await image_storage.save(
            sample_bytes, "sess1", "photo.jpg", "image/jpeg", workspace_id="general"
        )
        assert isinstance(ref, ImageRef)
        assert ref.path.startswith("workspaces/general/files/sess1/")
        assert ref.path.endswith(".jpg")
        assert ref.mime_type == "image/jpeg"
        assert ref.size_bytes == len(sample_bytes)
        assert image_storage.get_absolute_path(ref).is_file()

    async def test_save_from_path(self, image_storage, sample_file):
        ref = await image_storage.save_from_path(sample_file, "sess2", workspace_id="general")
        assert isinstance(ref, ImageRef)
        assert "workspaces/general/files/sess2/" in ref.path
        assert ref.mime_type == "image/jpeg"
        assert image_storage.get_absolute_path(ref).is_file()

    async def test_save_from_path_not_found(self, image_storage, tmp_path):
        fake = tmp_path / "nonexistent.jpg"
        with pytest.raises(FileNotFoundError):
            await image_storage.save_from_path(fake, "sess3", workspace_id="general")

    async def test_load_base64(self, image_storage, sample_bytes):
        ref = await image_storage.save(sample_bytes, "sess4", workspace_id="general")
        data_url = await image_storage.load_base64(ref)
        assert data_url.startswith("data:image/jpeg;base64,")
        b64_part = data_url.split(",", 1)[1]
        decoded = base64.b64decode(b64_part)
        assert decoded == sample_bytes

    async def test_load_base64_not_found(self, image_storage):
        ref = ImageRef(path="images/fake/missing.jpg")
        with pytest.raises(FileNotFoundError):
            await image_storage.load_base64(ref)

    async def test_delete(self, image_storage, sample_bytes):
        ref = await image_storage.save(sample_bytes, "sess5", workspace_id="general")
        assert image_storage.get_absolute_path(ref).is_file()
        result = await image_storage.delete(ref)
        assert result is True
        assert not image_storage.get_absolute_path(ref).is_file()

    async def test_delete_nonexistent(self, image_storage):
        ref = ImageRef(path="images/fake/gone.jpg")
        result = await image_storage.delete(ref)
        assert result is False


# ── TestImageProcessor (async) ──


class TestImageProcessor:
    def _make_storage_mock(self, data_url="data:image/jpeg;base64,AAAA"):
        mock = MagicMock(spec=ImageStorage)
        mock.load_base64 = AsyncMock(return_value=data_url)
        return mock

    async def test_multimodal_converts_to_list(self):
        storage = self._make_storage_mock()
        processor = ImageProcessor(storage, supports_multimodal=True)
        ref = ImageRef(path="images/s/1.jpg", mime_type="image/jpeg", width=100, height=200)
        msg = ChatMessage(role="user", content="look", image_refs=[ref])
        result = await processor.process_messages([msg])
        assert len(result) == 1
        out = result[0]
        assert isinstance(out.content, list)
        assert out.content[0]["type"] == "text"
        assert out.content[0]["text"] == "look"
        assert out.content[1]["type"] == "image_url"
        assert "base64" in out.content[1]["image_url"]["url"]

    async def test_non_multimodal_converts_to_placeholder(self):
        storage = self._make_storage_mock()
        processor = ImageProcessor(storage, supports_multimodal=False)
        ref = ImageRef(path="images/s/1.jpg", width=1024, height=768, size_bytes=2048)
        msg = ChatMessage(role="user", content="describe", image_refs=[ref])
        result = await processor.process_messages([msg])
        assert len(result) == 1
        out = result[0]
        assert isinstance(out.content, str)
        assert "图片" in out.content

    async def test_empty_image_refs_pass_through(self):
        storage = self._make_storage_mock()
        processor = ImageProcessor(storage, supports_multimodal=True)
        msg = ChatMessage(role="user", content="plain text")
        result = await processor.process_messages([msg])
        assert len(result) == 1
        assert result[0].content == "plain text"

    async def test_multiple_messages(self):
        storage = self._make_storage_mock()
        processor = ImageProcessor(storage, supports_multimodal=True)
        ref = ImageRef(path="images/s/1.jpg")
        messages = [
            ChatMessage(role="system", content="you are assistant"),
            ChatMessage(role="user", content="look", image_refs=[ref]),
            ChatMessage(role="assistant", content="ok"),
        ]
        result = await processor.process_messages(messages)
        assert len(result) == 3
        assert result[0].content == "you are assistant"
        assert isinstance(result[1].content, list)
        assert result[2].content == "ok"

    def test_image_to_placeholder(self):
        ref = ImageRef(path="images/s/photo.jpg", width=800, height=600, size_bytes=1024)
        text = ImageProcessor.image_to_placeholder(ref)
        assert "photo.jpg" in text
        assert "800x600" in text

    def test_image_to_placeholder_no_dimensions(self):
        ref = ImageRef(path="images/s/icon.png")
        text = ImageProcessor.image_to_placeholder(ref)
        assert "icon.png" in text

    async def test_process_image_refs_multimodal(self):
        storage = self._make_storage_mock()
        processor = ImageProcessor(storage, supports_multimodal=True)
        refs = [ImageRef(path="images/s/1.jpg")]
        result = await processor.process_image_refs(refs)
        assert isinstance(result, list)
        assert len(result) == 1

    async def test_process_image_refs_non_multimodal(self):
        storage = self._make_storage_mock()
        processor = ImageProcessor(storage, supports_multimodal=False)
        refs = [ImageRef(path="images/s/1.jpg", width=100, height=100)]
        result = await processor.process_image_refs(refs)
        assert isinstance(result, str)

    async def test_process_image_refs_empty(self):
        storage = self._make_storage_mock()
        processor = ImageProcessor(storage, supports_multimodal=True)
        result = await processor.process_image_refs([])
        assert result == ""


# ── TestChatMessageMultimodal (sync) ──


class TestChatMessageMultimodal:
    def test_text_content_str(self):
        msg = ChatMessage(role="user", content="hello")
        assert msg.text_content == "hello"
        assert msg.has_images is False

    def test_text_content_list(self):
        msg = ChatMessage(role="user", content=[
            {"type": "text", "text": "describe"},
            {"type": "image_url", "image_url": {"url": "data:..."}},
        ])
        assert msg.text_content == "describe"
        assert msg.has_images is True

    def test_has_images_from_refs(self):
        msg = ChatMessage(role="user", content="look", image_refs=[ImageRef(path="x")])
        assert msg.has_images is True

    def test_empty_content(self):
        msg = ChatMessage(role="user")
        assert msg.content == ""
        assert msg.text_content == ""
        assert msg.has_images is False


# ── TestMakeImageContent (sync) ──


class TestMakeImageContent:
    def test_no_images_returns_str(self):
        result = make_image_content("hello")
        assert result == "hello"
        assert isinstance(result, str)

    def test_empty_images_returns_str(self):
        result = make_image_content("hello", [])
        assert result == "hello"

    def test_with_images_returns_list(self):
        images = [{"url": "data:image/jpeg;base64,AAA"}, {"url": "https://example.com/img.png"}]
        result = make_image_content("look", images)
        assert isinstance(result, list)
        assert len(result) == 3
        assert result[0] == {"type": "text", "text": "look"}
        assert result[1]["type"] == "image_url"
        assert result[2]["type"] == "image_url"


# ── TestLLMConfigMultimodal (sync) ──


class TestLLMConfigMultimodal:
    def test_supports_multimodal_false(self, tmp_path):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(
            '{"models": {"test-model": {"supports_multimodal": false, "content_types": ["text"]}}}'
        )
        cm = ConfigManager(str(cfg_file))
        cm.load()
        assert cm.supports_multimodal() is False

    def test_supports_multimodal_true(self, tmp_path):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(
            '{"models": {"test-model": {"supports_multimodal": true, '
            '"content_types": ["text", "image"]}}}'
        )
        cm = ConfigManager(str(cfg_file))
        cm.load()
        assert cm.supports_multimodal() is True

    def test_get_llm_content_types(self, tmp_path):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(
            '{"models": {"test-model": {"content_types": ["text", "image"]}}}'
        )
        cm = ConfigManager(str(cfg_file))
        cm.load()
        assert cm.get_llm_content_types() == ["text", "image"]

    def test_get_llm_content_types_default(self, tmp_path):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text('{"models": {"test-model": {}}}')
        cm = ConfigManager(str(cfg_file))
        cm.load()
        assert cm.get_llm_content_types() == ["text"]

    def test_supports_multimodal_missing_key(self, tmp_path):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text('{"models": {"test-model": {}}}')
        cm = ConfigManager(str(cfg_file))
        cm.load()
        assert cm.supports_multimodal() is False


# ── TestLLMEngineMultimodal (sync) ──


class TestLLMEngineMultimodal:
    def test_supports_multimodal_no_provider(self, tmp_path):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text('{"llm": {}}')
        cm = ConfigManager(str(cfg_file))
        cm.load()
        engine = LLMEngine(cm)
        assert engine.supports_multimodal() is False
        assert engine.supports_content_type("text") is True
        assert engine.supports_content_type("image") is False


# ── TestSessionManagerImageValidation (async) ──


class TestSessionManagerImageValidation:
    def _make_sm(self, supports_multimodal):
        from crescent.routing.session_manager import SessionManager
        llm_engine = MagicMock(spec=LLMEngine)
        llm_engine.supports_multimodal.return_value = supports_multimodal
        return SessionManager(
            intent_resolver=MagicMock(),
            task_queue=MagicMock(),
            task_registry=MagicMock(),
            storage_manager=MagicMock(),
            event_bus=MagicMock(),
            llm_engine=llm_engine,
        )

    async def test_reject_image_for_non_multimodal(self):
        sm = self._make_sm(supports_multimodal=False)
        msg = ChannelMessage(
            channel_type="web", user_id="u1", session_id="s1",
            content="look at this",
            workspace_id="general",
            images=[ImageRef(path="images/s1/1.jpg")],
        )
        result = await sm.process_input(msg)
        assert result.type == "error"
        assert "不支持图片" in (result.content or "")

    async def test_allow_text_for_non_multimodal(self):
        from crescent.models.intent import IntentResult, IntentType
        sm = self._make_sm(supports_multimodal=False)
        sm._intent_resolver.resolve = AsyncMock(
            return_value=IntentResult(intent=IntentType.CHAT, chat_content="hi")
        )
        sm._storage.list_sessions = AsyncMock(return_value=[])
        sm._storage.update_session = AsyncMock()
        sm._storage.get_session = AsyncMock(return_value=None)
        sm._storage.append_session_message = AsyncMock()
        sm._storage.increment_message_count = AsyncMock()
        sm._storage.get_presence = AsyncMock(return_value={})
        sm._storage.update_presence = AsyncMock()
        sm._storage.get_workspace = AsyncMock(return_value=None)
        sm._event_bus.publish = AsyncMock()
        sm._task_registry.get_running_tasks = MagicMock(return_value=[])
        sm._task_queue.get_waiting_for_session = MagicMock(return_value=[])
        sm._task_queue.session_busy = MagicMock(return_value=False)
        sm._task_queue.submit = AsyncMock(return_value={"status": "accepted"})
        msg = ChannelMessage(
            channel_type="web", user_id="u1", session_id="",
            content="hello", images=[], workspace_id="general",
        )
        result = await sm.process_input(msg)
        assert result.type != "error"


# ── TestBaseToolMultimodal (sync) ──


class _DummyTool(BaseTool):
    @property
    def meta(self):
        return ToolMeta(name="dummy", description="test", category="test", keywords=[], param_schema={})

    def execute(self, params, ctx):
        return ToolCallResult(result="ok")


class _ImageTool(BaseTool):
    @property
    def meta(self):
        return ToolMeta(
            name="image_tool", description="images", category="test",
            keywords=[], param_schema={}, produces_images=True,
        )

    def execute(self, params, ctx):
        return ToolCallResult(result="image")


class TestBaseToolMultimodal:
    def test_default_content_types(self):
        tool = _DummyTool()
        assert tool.supported_content_types == ["text"]
        assert tool.produces_images is False

    def test_image_producing_tool(self):
        tool = _ImageTool()
        assert tool.supported_content_types == ["text", "image"]
        assert tool.produces_images is True


# ── TestToolContextImageStorage (sync) ──


class TestToolContextImageStorage:
    def test_image_storage_default_none(self, tmp_path):
        ctx = ToolContext(data_dir=tmp_path)
        assert ctx.image_storage is None

    def test_image_storage_injected(self, tmp_path):
        mock_storage = MagicMock()
        ctx = ToolContext(data_dir=tmp_path, image_storage=mock_storage)
        assert ctx.image_storage is mock_storage
