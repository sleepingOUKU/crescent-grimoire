"""IM 渠道入站图片处理测试。

覆盖:
    - inbound_media: URL 规范化 / 下载大小限制 / MIME 嗅探 / 会话收件目录解析
    - QQ: normalize 提取图片附件、纯图片消息不丢弃、下载存图填充 images、失败降级
    - 微信: parse_aes_key 双编码、AES-128-ECB 解密、normalize 提取 IMAGE item、
      下载解密存图、失败降级
    - ChannelContext: image_storage 共享服务注入

参考:
    - QQ 官方文档: bot.q.qq.com C2C_MESSAGE_CREATE（MessageAttachment.content_type）
    - 微信官方实现: openclaw-weixin/src/cdn/pic-decrypt.ts、media/media-download.ts
"""

from __future__ import annotations

import base64
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from crescent.channels.context import ChannelContext
from crescent.models.constants import (
    CHANNEL_WORKSPACE_ID,
    GENERAL_SESSION_ID,
    GENERAL_WORKSPACE_ID,
    channel_session_id,
)
from crescent.models.context import ImageRef
from crescent.storage.image_storage import ImageStorage

# ---------------------------------------------------------------------------
# inbound_media 通用辅助
# ---------------------------------------------------------------------------


class TestNormalizeUrl:
    """QQ 附件 URL 可能不带 scheme（// 开头），需补 https:。"""

    def test_scheme_relative_url(self):
        from crescent.channels.inbound_media import normalize_url

        assert (
            normalize_url("//multimedia.nt.qq.com.cn/a.jpg")
            == "https://multimedia.nt.qq.com.cn/a.jpg"
        )

    def test_full_url_unchanged(self):
        from crescent.channels.inbound_media import normalize_url

        url = "https://cdn.example.com/a.png"
        assert normalize_url(url) == url

    def test_empty_url(self):
        from crescent.channels.inbound_media import normalize_url

        assert normalize_url("") == ""


class TestSniffMime:
    """按魔数嗅探图片格式（微信 CDN 不告知 MIME，QQ content_type 可能缺失）。"""

    def test_jpeg(self):
        from crescent.channels.inbound_media import sniff_mime

        assert sniff_mime(b"\xff\xd8\xff\xe0" + b"\x00" * 16) == "image/jpeg"

    def test_png(self):
        from crescent.channels.inbound_media import sniff_mime

        assert sniff_mime(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16) == "image/png"

    def test_gif(self):
        from crescent.channels.inbound_media import sniff_mime

        assert sniff_mime(b"GIF89a" + b"\x00" * 16) == "image/gif"

    def test_webp(self):
        from crescent.channels.inbound_media import sniff_mime

        assert sniff_mime(b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 8) == "image/webp"

    def test_unknown_defaults_jpeg(self):
        from crescent.channels.inbound_media import sniff_mime

        assert sniff_mime(b"\x00\x01\x02\x03") == "image/jpeg"


class TestInboundSessionId:
    """IM 渠道会话为固定 ID，渠道侧可确定性预判存图目录。"""

    def test_general_assistant_default(self):
        from crescent.channels.inbound_media import inbound_session_id

        assert inbound_session_id("qq", {}) == GENERAL_SESSION_ID

    def test_general_assistant_true(self):
        from crescent.channels.inbound_media import inbound_session_id

        assert inbound_session_id("wechat", {"is_general_assistant": True}) == GENERAL_SESSION_ID

    def test_channel_session(self):
        from crescent.channels.inbound_media import inbound_session_id

        sid = inbound_session_id("qq", {"is_general_assistant": False})
        assert sid == channel_session_id("qq")


class TestDownloadBytes:
    async def test_download_ok(self):
        from crescent.channels.inbound_media import download_bytes

        resp = MagicMock()
        resp.content = b"\xff\xd8\xff" + b"\x00" * 100
        resp.raise_for_status = MagicMock()
        client = AsyncMock()
        client.get = AsyncMock(return_value=resp)
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)

        with patch("crescent.channels.inbound_media.httpx.AsyncClient", return_value=client):
            data = await download_bytes("https://cdn.example.com/a.jpg")
        assert data == resp.content

    async def test_download_too_large(self):
        from crescent.channels.inbound_media import download_bytes

        resp = MagicMock()
        resp.content = b"\x00" * 1025
        resp.raise_for_status = MagicMock()
        client = AsyncMock()
        client.get = AsyncMock(return_value=resp)
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)

        with patch("crescent.channels.inbound_media.httpx.AsyncClient", return_value=client):
            with pytest.raises(ValueError, match="大小"):
                await download_bytes("https://cdn.example.com/big.jpg", max_bytes=1024)


# ---------------------------------------------------------------------------
# QQ 渠道
# ---------------------------------------------------------------------------


def _make_qq_listener(config: dict | None = None, image_storage=None):
    from crescent.channels.qq.qq_channel import QQChannelListener

    listener = QQChannelListener(config=config or {})
    if image_storage is not None:
        listener._context = ChannelContext(
            config_manager=MagicMock(),
            event_bus=MagicMock(),
            image_storage=image_storage,
        )
    return listener


def _make_c2c_message(content: str = "", attachments: list[dict] | None = None):
    """构造 botpy C2CMessage（data 结构对齐官方 C2C_MESSAGE_CREATE 事件体）。"""
    from botpy.message import C2CMessage

    data = {
        "id": "msg-1",
        "content": content,
        "author": {"user_openid": "openid-u1"},
        "attachments": attachments or [],
    }
    return C2CMessage(MagicMock(), "event-1", data)


class TestQQNormalizeImages:
    def test_image_attachment_extracted_to_metadata(self):
        listener = _make_qq_listener()
        msg = _make_c2c_message(
            content="看这张图",
            attachments=[
                {
                    "url": "//multimedia.nt.qq.com.cn/a.jpg",
                    "content_type": "image/jpeg",
                    "filename": "a.jpg",
                    "width": 100,
                    "height": 200,
                    "size": 5000,
                }
            ],
        )
        result = listener.normalize_message(msg)
        assert result is not None
        assert result.content == "看这张图"
        assert result.message_type == "user_image"
        atts = result.metadata["qq_image_attachments"]
        assert len(atts) == 1
        assert atts[0]["url"] == "//multimedia.nt.qq.com.cn/a.jpg"
        assert atts[0]["content_type"] == "image/jpeg"

    def test_file_attachment_extracted_to_metadata(self):
        """非图片附件（content_type='file'）提取到 qq_file_attachments。"""
        listener = _make_qq_listener()
        msg = _make_c2c_message(
            content="发个文件",
            attachments=[
                {"url": "//cdn/x.zip", "content_type": "file", "filename": "x.zip"},
            ],
        )
        result = listener.normalize_message(msg)
        assert result is not None
        assert result.message_type == "user_text"
        assert result.content == "发个文件"
        assert "qq_image_attachments" not in result.metadata
        file_atts = result.metadata["qq_file_attachments"]
        assert len(file_atts) == 1
        assert file_atts[0]["filename"] == "x.zip"

    def test_pure_file_message_gets_placeholder_content(self):
        """纯文件消息（content 为空）不应被下游判空逻辑丢弃。"""
        listener = _make_qq_listener()
        msg = _make_c2c_message(
            content="",
            attachments=[
                {"url": "//cdn/test.md", "content_type": "file", "filename": "test.md"},
            ],
        )
        result = listener.normalize_message(msg)
        assert result is not None
        assert result.content  # 有占位内容，不会被 content 判空丢弃
        assert result.message_type == "user_text"
        assert result.metadata["qq_file_attachments"]

    def test_pure_image_message_gets_placeholder_content(self):
        """纯图片消息（content 为空）不应被下游判空逻辑丢弃。"""
        listener = _make_qq_listener()
        msg = _make_c2c_message(
            content="",
            attachments=[
                {"url": "//multimedia.nt.qq.com.cn/b.png", "content_type": "image/png"},
            ],
        )
        result = listener.normalize_message(msg)
        assert result is not None
        assert result.content  # 有占位内容，不会被 content 判空丢弃
        assert result.message_type == "user_image"
        assert result.metadata["qq_image_attachments"]

    def test_plain_text_unchanged(self):
        listener = _make_qq_listener()
        msg = _make_c2c_message(content="你好")
        result = listener.normalize_message(msg)
        assert result is not None
        assert result.message_type == "user_text"
        assert "qq_image_attachments" not in result.metadata


class TestQQResolveInboundImages:
    async def test_download_and_fill_images(self, tmp_path: Path):
        from crescent.channels.qq.qq_channel import QQChannelListener

        storage = ImageStorage(tmp_path)
        listener = _make_qq_listener(image_storage=storage)
        assert isinstance(listener, QQChannelListener)

        msg = _make_c2c_message(
            content="",
            attachments=[
                {"url": "//multimedia.nt.qq.com.cn/a.jpg", "content_type": "image/jpeg"},
            ],
        )
        channel_msg = listener.normalize_message(msg)
        jpeg_bytes = b"\xff\xd8\xff" + b"\x00" * 100

        with patch(
            "crescent.channels.qq.qq_channel.download_bytes",
            new=AsyncMock(return_value=jpeg_bytes),
        ) as mock_dl:
            await listener._resolve_inbound_attachments(channel_msg)

        # URL 补 scheme
        assert mock_dl.await_args.args[0] == "https://multimedia.nt.qq.com.cn/a.jpg"
        assert len(channel_msg.images) == 1
        ref = channel_msg.images[0]
        assert isinstance(ref, ImageRef)
        assert ref.size_bytes == len(jpeg_bytes)
        # 默认归入通用工作区的会话媒体目录（workspaces/<ws>/files/<session>/）
        assert ref.path.startswith(
            f"workspaces/{GENERAL_WORKSPACE_ID}/files/{GENERAL_SESSION_ID}/"
        )
        assert storage.get_absolute_path(ref).is_file()

    async def test_channel_session_dir_when_not_general(self, tmp_path: Path):
        storage = ImageStorage(tmp_path)
        listener = _make_qq_listener(
            config={"is_general_assistant": False}, image_storage=storage
        )
        msg = _make_c2c_message(
            content="",
            attachments=[{"url": "//cdn/a.png", "content_type": "image/png"}],
        )
        channel_msg = listener.normalize_message(msg)

        with patch(
            "crescent.channels.qq.qq_channel.download_bytes",
            new=AsyncMock(return_value=b"\x89PNG\r\n\x1a\n" + b"\x00" * 10),
        ):
            await listener._resolve_inbound_attachments(channel_msg)

        assert channel_msg.images[0].path.startswith(
            f"workspaces/{CHANNEL_WORKSPACE_ID}/files/{channel_session_id('qq')}/"
        )

    async def test_download_failure_degrades_content(self, tmp_path: Path):
        storage = ImageStorage(tmp_path)
        listener = _make_qq_listener(image_storage=storage)
        msg = _make_c2c_message(
            content="",
            attachments=[{"url": "//cdn/a.jpg", "content_type": "image/jpeg"}],
        )
        channel_msg = listener.normalize_message(msg)

        with patch(
            "crescent.channels.qq.qq_channel.download_bytes",
            new=AsyncMock(side_effect=RuntimeError("network down")),
        ):
            await listener._resolve_inbound_attachments(channel_msg)

        assert channel_msg.images == []
        assert "图片接收失败" in channel_msg.content

    async def test_no_image_storage_skips_silently(self):
        listener = _make_qq_listener()  # 无 context
        msg = _make_c2c_message(
            content="hi",
            attachments=[{"url": "//cdn/a.jpg", "content_type": "image/jpeg"}],
        )
        channel_msg = listener.normalize_message(msg)
        await listener._resolve_inbound_attachments(channel_msg)  # 不应抛异常
        assert channel_msg.images == []
        assert channel_msg.content == "hi"  # 有文字时内容不变


class TestQQResolveInboundFiles:
    def _make_file_message(self, listener, content="", filename="test.md"):
        msg = _make_c2c_message(
            content=content,
            attachments=[
                {"url": "//cdn/" + filename, "content_type": "file", "filename": filename},
            ],
        )
        return listener.normalize_message(msg)

    async def test_small_text_file_inlined(self, tmp_path: Path):
        """小文本文件直接内联正文，替换纯文件占位。"""
        storage = ImageStorage(tmp_path)
        listener = _make_qq_listener(image_storage=storage)
        channel_msg = self._make_file_message(listener)
        assert channel_msg.content == "[文件]"
        text = "hello file"

        with patch(
            "crescent.channels.qq.qq_channel.download_bytes",
            new=AsyncMock(return_value=text.encode("utf-8")),
        ):
            await listener._resolve_inbound_attachments(channel_msg)

        assert "[用户发送文件 test.md，内容如下]" in channel_msg.content
        assert text in channel_msg.content
        # 文件已落盘且保留原文件名（位于通用工作区 files 目录结构内）
        saved = list(
            (tmp_path / "workspaces" / GENERAL_WORKSPACE_ID / "files" / GENERAL_SESSION_ID)
            .iterdir()
        )
        assert len(saved) == 1
        assert saved[0].name.endswith("_test.md")

    async def test_binary_file_content_gets_path(self, tmp_path: Path):
        """二进制文件正文写入落盘路径，供 LLM 用 file_read 读取。"""
        storage = ImageStorage(tmp_path)
        listener = _make_qq_listener(image_storage=storage)
        channel_msg = self._make_file_message(listener, content="帮我看看", filename="a.bin")

        with patch(
            "crescent.channels.qq.qq_channel.download_bytes",
            new=AsyncMock(return_value=b"\x00\x01\xff\xfe"),
        ):
            await listener._resolve_inbound_attachments(channel_msg)

        assert channel_msg.content.startswith("帮我看看")
        assert "已保存至" in channel_msg.content
        assert "file_read" in channel_msg.content

    async def test_text_with_extra_content_appended(self, tmp_path: Path):
        """带文字的文件消息：内联内容追加在原文后。"""
        storage = ImageStorage(tmp_path)
        listener = _make_qq_listener(image_storage=storage)
        channel_msg = self._make_file_message(listener, content="总结一下")

        with patch(
            "crescent.channels.qq.qq_channel.download_bytes",
            new=AsyncMock(return_value=b"doc content"),
        ):
            await listener._resolve_inbound_attachments(channel_msg)

        assert channel_msg.content.startswith("总结一下")
        assert "doc content" in channel_msg.content

    async def test_file_download_failure_degrades(self, tmp_path: Path):
        storage = ImageStorage(tmp_path)
        listener = _make_qq_listener(image_storage=storage)
        channel_msg = self._make_file_message(listener)

        with patch(
            "crescent.channels.qq.qq_channel.download_bytes",
            new=AsyncMock(side_effect=RuntimeError("network down")),
        ):
            await listener._resolve_inbound_attachments(channel_msg)

        assert "接收失败" in channel_msg.content


# ---------------------------------------------------------------------------
# 微信渠道
# ---------------------------------------------------------------------------


class TestParseAesKey:
    """对齐 openclaw-weixin parseAesKey: base64(16 字节 raw) 或 base64(32 位 hex)。"""

    def test_raw_16_bytes(self):
        from crescent.channels.wechat.cdn_media import parse_aes_key

        key = bytes(range(16))
        assert parse_aes_key(base64.b64encode(key).decode()) == key

    def test_hex_encoded_32_chars(self):
        from crescent.channels.wechat.cdn_media import parse_aes_key

        key = bytes(range(16))
        hex_str = key.hex()  # 32 个 ASCII hex 字符
        assert parse_aes_key(base64.b64encode(hex_str.encode("ascii")).decode()) == key

    def test_invalid_raises(self):
        from crescent.channels.wechat.cdn_media import parse_aes_key

        with pytest.raises(ValueError, match="aes_key"):
            parse_aes_key(base64.b64encode(b"short").decode())


class TestAesEcbDecrypt:
    def test_decrypt_roundtrip(self):
        """用 cryptography 加密已知明文，验证解密还原（对齐官方 AES-128-ECB + PKCS7）。"""
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        from crescent.channels.wechat.cdn_media import aes_ecb_decrypt

        key = bytes(range(16))
        plaintext = b"\xff\xd8\xff\xe0" + b"fake-jpeg-data" * 10
        pad_len = 16 - (len(plaintext) % 16)
        padded = plaintext + bytes([pad_len]) * pad_len
        encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        ciphertext = encryptor.update(padded) + encryptor.finalize()

        assert aes_ecb_decrypt(ciphertext, key) == plaintext


def _make_wechat_listener(config: dict | None = None, image_storage=None):
    from crescent.channels.wechat.wechat_channel import WeChatChannelListener

    listener = WeChatChannelListener(config=config or {})
    # normalize 只依赖 _account_id / _context_token_store，单元测试置 None 即可
    if image_storage is not None:
        listener._context = ChannelContext(
            config_manager=MagicMock(),
            event_bus=MagicMock(),
            image_storage=image_storage,
        )
    return listener


def _make_weixin_image_message(with_text: str = ""):
    from crescent.channels.wechat.models import (
        CDNMedia,
        ImageItem,
        MessageItem,
        MessageItemType,
        MessageType,
        TextItem,
        WeixinMessage,
    )

    items = []
    if with_text:
        items.append(MessageItem(type=MessageItemType.TEXT, text_item=TextItem(text=with_text)))
    items.append(
        MessageItem(
            type=MessageItemType.IMAGE,
            image_item=ImageItem(
                media=CDNMedia(
                    encrypt_query_param="eqp-abc",
                    aes_key=base64.b64encode(bytes(range(16))).decode(),
                    full_url="https://cdn.weixin.qq.com/full/abc",
                ),
            ),
        )
    )
    return WeixinMessage(
        message_type=MessageType.USER,
        from_user_id="wx-user-1",
        message_id=1001,
        item_list=items,
    )


class TestWeChatNormalizeImages:
    def test_image_item_extracted_to_metadata(self):
        listener = _make_wechat_listener()
        msg = _make_weixin_image_message(with_text="看这个")
        result = listener.normalize_message(msg)
        assert result is not None
        assert result.content == "看这个"
        assert result.message_type == "user_image"
        items = result.metadata["wechat_image_items"]
        assert len(items) == 1
        assert items[0]["full_url"] == "https://cdn.weixin.qq.com/full/abc"
        assert items[0]["encrypt_query_param"] == "eqp-abc"
        assert items[0]["aes_key"]

    def test_pure_image_message_not_dropped(self):
        """纯图片消息（无 TEXT item）不应再 return None。"""
        listener = _make_wechat_listener()
        msg = _make_weixin_image_message(with_text="")
        result = listener.normalize_message(msg)
        assert result is not None
        assert result.content  # 占位内容
        assert result.message_type == "user_image"

    def test_voice_without_text_or_media_skipped(self):
        """无转写文本且无 CDN 引用的语音消息跳过（返回 None）；
        带转写文本或可下载引用的语音已支持（见 TestWeChatInboundVoices）。"""
        from crescent.channels.wechat.models import (
            MessageItem,
            MessageItemType,
            MessageType,
            VoiceItem,
            WeixinMessage,
        )

        listener = _make_wechat_listener()
        msg = WeixinMessage(
            message_type=MessageType.USER,
            from_user_id="wx-user-1",
            message_id=1002,
            item_list=[MessageItem(type=MessageItemType.VOICE, voice_item=VoiceItem())],
        )
        assert listener.normalize_message(msg) is None


class TestWeChatResolveInboundImages:
    async def test_download_decrypt_and_fill_images(self, tmp_path: Path):
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        storage = ImageStorage(tmp_path)
        listener = _make_wechat_listener(image_storage=storage)
        # 需要 wechat_config 提供 cdn_base_url
        from crescent.channels.wechat.config import WeChatConfig

        listener._wechat_config = WeChatConfig()

        msg = _make_weixin_image_message()
        channel_msg = listener.normalize_message(msg)

        # 用消息里的 aes_key 加密一段假 JPEG
        key = bytes(range(16))
        plaintext = b"\xff\xd8\xff" + b"\x00" * 100
        pad_len = 16 - (len(plaintext) % 16)
        padded = plaintext + bytes([pad_len]) * pad_len
        encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        ciphertext = encryptor.update(padded) + encryptor.finalize()

        with patch(
            "crescent.channels.wechat.cdn_media.download_bytes",
            new=AsyncMock(return_value=ciphertext),
        ) as mock_dl:
            await listener._resolve_inbound_images(channel_msg)

        # full_url 优先于 encrypt_query_param 拼接
        assert mock_dl.await_args.args[0] == "https://cdn.weixin.qq.com/full/abc"
        assert len(channel_msg.images) == 1
        ref = channel_msg.images[0]
        assert ref.size_bytes == len(plaintext)
        saved = storage.get_absolute_path(ref).read_bytes()
        assert saved == plaintext  # 解密后落盘

    async def test_build_url_from_encrypt_query_param(self, tmp_path: Path):
        """无 full_url 时回退拼接 {cdn_base_url}/download?encrypted_query_param=..."""
        from crescent.channels.wechat.config import WeChatConfig
        from crescent.channels.wechat.models import (
            CDNMedia,
            ImageItem,
            MessageItem,
            MessageItemType,
            MessageType,
            WeixinMessage,
        )

        storage = ImageStorage(tmp_path)
        listener = _make_wechat_listener(image_storage=storage)
        listener._wechat_config = WeChatConfig(cdn_base_url="https://cdn.test/c2c")

        # 无 aes_key → 明文下载
        msg = WeixinMessage(
            message_type=MessageType.USER,
            from_user_id="wx-user-1",
            message_id=1003,
            item_list=[
                MessageItem(
                    type=MessageItemType.IMAGE,
                    image_item=ImageItem(media=CDNMedia(encrypt_query_param="eqp xyz")),
                )
            ],
        )
        channel_msg = listener.normalize_message(msg)
        plain = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20

        with patch(
            "crescent.channels.wechat.cdn_media.download_bytes",
            new=AsyncMock(return_value=plain),
        ) as mock_dl:
            await listener._resolve_inbound_images(channel_msg)

        url = mock_dl.await_args.args[0]
        assert url.startswith("https://cdn.test/c2c/download?encrypted_query_param=")
        assert "eqp%20xyz" in url  # URL 编码
        assert channel_msg.images[0].mime_type == "image/png"  # 魔数嗅探

    async def test_image_aeskey_hex_takes_priority(self, tmp_path: Path):
        """image_item.aeskey（hex）优先于 media.aes_key（对齐官方实现）。"""
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        from crescent.channels.wechat.config import WeChatConfig
        from crescent.channels.wechat.models import (
            CDNMedia,
            ImageItem,
            MessageItem,
            MessageItemType,
            MessageType,
            WeixinMessage,
        )

        storage = ImageStorage(tmp_path)
        listener = _make_wechat_listener(image_storage=storage)
        listener._wechat_config = WeChatConfig()

        hex_key = bytes(range(16, 32))  # 与 media.aes_key 不同的 key
        msg = WeixinMessage(
            message_type=MessageType.USER,
            from_user_id="wx-user-1",
            message_id=1004,
            item_list=[
                MessageItem(
                    type=MessageItemType.IMAGE,
                    image_item=ImageItem(
                        aeskey=hex_key.hex(),
                        media=CDNMedia(
                            full_url="https://cdn/x",
                            aes_key=base64.b64encode(b"\x00" * 16).decode(),
                        ),
                    ),
                )
            ],
        )
        channel_msg = listener.normalize_message(msg)

        plaintext = b"\xff\xd8\xff" + b"\x00" * 50
        pad_len = 16 - (len(plaintext) % 16)
        padded = plaintext + bytes([pad_len]) * pad_len
        encryptor = Cipher(algorithms.AES(hex_key), modes.ECB()).encryptor()
        ciphertext = encryptor.update(padded) + encryptor.finalize()

        with patch(
            "crescent.channels.wechat.cdn_media.download_bytes",
            new=AsyncMock(return_value=ciphertext),
        ):
            await listener._resolve_inbound_images(channel_msg)

        saved = storage.get_absolute_path(channel_msg.images[0]).read_bytes()
        assert saved == plaintext  # 用 image_aeskey 解密成功

    async def test_download_failure_degrades_content(self, tmp_path: Path):
        from crescent.channels.wechat.config import WeChatConfig

        storage = ImageStorage(tmp_path)
        listener = _make_wechat_listener(image_storage=storage)
        listener._wechat_config = WeChatConfig()

        msg = _make_weixin_image_message()
        channel_msg = listener.normalize_message(msg)

        with patch(
            "crescent.channels.wechat.cdn_media.download_bytes",
            new=AsyncMock(side_effect=RuntimeError("cdn down")),
        ):
            await listener._resolve_inbound_images(channel_msg)

        assert channel_msg.images == []
        assert "图片接收失败" in channel_msg.content


# ---------------------------------------------------------------------------
# ChannelContext 共享服务
# ---------------------------------------------------------------------------


class TestChannelContextImageStorage:
    def test_image_storage_field_default_none(self):
        ctx = ChannelContext(config_manager=MagicMock(), event_bus=MagicMock())
        assert ctx.image_storage is None

    def test_image_storage_injected(self, tmp_path: Path):
        storage = ImageStorage(tmp_path)
        ctx = ChannelContext(
            config_manager=MagicMock(), event_bus=MagicMock(), image_storage=storage
        )
        assert ctx.image_storage is storage


# ---------------------------------------------------------------------------
# 微信入站文件：normalize 提取 + 下载落盘（参照 QQ 文件处理策略）
# ---------------------------------------------------------------------------


def _make_weixin_file_message(with_text: str = "", filename: str = "报告.pdf"):
    from crescent.channels.wechat.models import (
        CDNMedia,
        FileItem,
        MessageItem,
        MessageItemType,
        MessageType,
        TextItem,
        WeixinMessage,
    )

    items = []
    if with_text:
        items.append(MessageItem(type=MessageItemType.TEXT, text_item=TextItem(text=with_text)))
    items.append(
        MessageItem(
            type=MessageItemType.FILE,
            file_item=FileItem(
                media=CDNMedia(
                    encrypt_query_param="eqp-file",
                    aes_key=base64.b64encode(b"0123456789abcdef").decode(),
                    full_url="https://cdn.weixin.qq.com/full/file",
                ),
                file_name=filename,
                len="1024",
            ),
        )
    )
    return WeixinMessage(
        message_type=MessageType.USER,
        from_user_id="wx-user-1",
        message_id=2001,
        item_list=items,
    )


class TestWeChatInboundFiles:
    def test_file_item_extracted_to_metadata(self):
        """文件 item 提取到 metadata，纯文件消息不丢且 content 为 [文件] 占位。"""
        listener = _make_wechat_listener()
        msg = _make_weixin_file_message()
        result = listener.normalize_message(msg)
        assert result is not None
        assert result.content == "[文件]"
        assert result.message_type == "user_text"  # 与 QQ 一致：文件不标记 user_image
        atts = result.metadata["wechat_file_attachments"]
        assert len(atts) == 1
        assert atts[0]["filename"] == "报告.pdf"
        assert atts[0]["encrypt_query_param"] == "eqp-file"
        assert atts[0]["full_url"] == "https://cdn.weixin.qq.com/full/file"
        assert atts[0]["aes_key"]

    def test_text_plus_file_message_keeps_text(self):
        """文本+文件混合：正文保留文本，文件引用入 metadata。"""
        listener = _make_wechat_listener()
        msg = _make_weixin_file_message(with_text="看看这份报告")
        result = listener.normalize_message(msg)
        assert result is not None
        assert result.content == "看看这份报告"
        assert "wechat_file_attachments" in result.metadata

    def test_file_without_download_url_skipped(self):
        """无 CDN 引用的文件 item 不入 metadata（与其他可发送 item 共存时仍不丢消息）。"""
        from crescent.channels.wechat.models import (
            CDNMedia,
            FileItem,
            MessageItem,
            MessageItemType,
        )

        listener = _make_wechat_listener()
        msg = _make_weixin_file_message()
        msg.item_list[0].file_item = FileItem(media=CDNMedia(encrypt_query_param=None))
        result = listener.normalize_message(msg)
        assert result is None  # 纯无引用文件消息 → 无可处理内容

    async def test_small_text_file_inlined(self, tmp_path):
        """小文本文件：下载解密后直接内联正文。"""
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        storage = ImageStorage(tmp_path)
        listener = _make_wechat_listener(image_storage=storage)
        from crescent.channels.wechat.config import WeChatConfig

        listener._wechat_config = WeChatConfig()

        msg = _make_weixin_file_message(filename="notes.txt")
        channel_msg = listener.normalize_message(msg)

        key = b"0123456789abcdef"
        plaintext = "你好，这是文件内容".encode("utf-8")
        pad_len = 16 - (len(plaintext) % 16)
        padded = plaintext + bytes([pad_len]) * pad_len
        encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        ciphertext = encryptor.update(padded) + encryptor.finalize()

        async def fake_download(url, **kwargs):
            return ciphertext

        with patch(
            "crescent.channels.wechat.cdn_media.download_bytes", side_effect=fake_download
        ):
            await listener._resolve_inbound_files(channel_msg)

        assert "用户发送文件 notes.txt，内容如下" in channel_msg.content
        assert "你好，这是文件内容" in channel_msg.content
        assert channel_msg.content.endswith("[文件 notes.txt 结束]")

    async def test_binary_file_saved_with_path(self, tmp_path):
        """二进制文件：落盘后正文给出绝对路径供 file_read 读取。"""
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        storage = ImageStorage(tmp_path)
        listener = _make_wechat_listener(image_storage=storage)
        from crescent.channels.wechat.config import WeChatConfig

        listener._wechat_config = WeChatConfig()

        msg = _make_weixin_file_message(filename="data.bin")
        channel_msg = listener.normalize_message(msg)

        key = b"0123456789abcdef"
        plaintext = b"\x00\x01\x02" + b"\xff" * 200  # 二进制，不可内联
        pad_len = 16 - (len(plaintext) % 16)
        padded = plaintext + bytes([pad_len]) * pad_len
        encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        ciphertext = encryptor.update(padded) + encryptor.finalize()

        async def fake_download(url, **kwargs):
            return ciphertext

        with patch(
            "crescent.channels.wechat.cdn_media.download_bytes", side_effect=fake_download
        ):
            await listener._resolve_inbound_files(channel_msg)

        assert "已保存至" in channel_msg.content
        assert "file_read" in channel_msg.content
        # 落盘文件可读且内容为解密后的明文
        saved = Path(channel_msg.content.split("已保存至 ")[1].split("，")[0])
        assert saved.read_bytes() == plaintext

    async def test_download_failure_degrades(self, tmp_path):
        """下载失败：单个文件降级为接收失败提示，不抛异常。"""
        storage = ImageStorage(tmp_path)
        listener = _make_wechat_listener(image_storage=storage)
        from crescent.channels.wechat.config import WeChatConfig

        listener._wechat_config = WeChatConfig()

        msg = _make_weixin_file_message()
        channel_msg = listener.normalize_message(msg)

        with patch(
            "crescent.channels.wechat.cdn_media.download_bytes",
            new=AsyncMock(side_effect=RuntimeError("cdn down")),
        ):
            await listener._resolve_inbound_files(channel_msg)

        assert channel_msg.content == "[文件 报告.pdf 接收失败]"

    async def test_missing_aes_key_degrades(self, tmp_path):
        """缺 aes_key（官方跳过语义）：降级为接收失败提示。"""
        storage = ImageStorage(tmp_path)
        listener = _make_wechat_listener(image_storage=storage)
        from crescent.channels.wechat.config import WeChatConfig

        listener._wechat_config = WeChatConfig()

        msg = _make_weixin_file_message()
        msg.item_list[0].file_item.media.aes_key = None
        channel_msg = listener.normalize_message(msg)

        await listener._resolve_inbound_files(channel_msg)
        assert channel_msg.content == "[文件 报告.pdf 接收失败]"

    async def test_text_and_file_content_merged(self, tmp_path):
        """文本+文件：文件片段追加在正文之后。"""
        storage = ImageStorage(tmp_path)
        listener = _make_wechat_listener(image_storage=storage)
        from crescent.channels.wechat.config import WeChatConfig

        listener._wechat_config = WeChatConfig()

        msg = _make_weixin_file_message(with_text="看看这份报告")
        channel_msg = listener.normalize_message(msg)

        with patch(
            "crescent.channels.wechat.cdn_media.download_bytes",
            new=AsyncMock(side_effect=RuntimeError("cdn down")),
        ):
            await listener._resolve_inbound_files(channel_msg)

        assert channel_msg.content.startswith("看看这份报告\n")
        assert "[文件 报告.pdf 接收失败]" in channel_msg.content


# ---------------------------------------------------------------------------
# 微信入站语音：转写文本直读 + SILK 下载落盘（对齐官方 bodyFromItemList/silkToWav）
# ---------------------------------------------------------------------------


def _make_weixin_voice_message(with_text: str = "", voice_text: str | None = None):
    from crescent.channels.wechat.models import (
        CDNMedia,
        MessageItem,
        MessageItemType,
        MessageType,
        TextItem,
        VoiceItem,
        WeixinMessage,
    )

    items = []
    if with_text:
        items.append(MessageItem(type=MessageItemType.TEXT, text_item=TextItem(text=with_text)))
    voice = VoiceItem(
        media=CDNMedia(
            encrypt_query_param="eqp-voice",
            aes_key=base64.b64encode(b"0123456789abcdef").decode(),
            full_url="https://cdn.weixin.qq.com/full/voice",
        ),
        playtime=3200,
    )
    if voice_text is not None:
        voice.text = voice_text
    items.append(MessageItem(type=MessageItemType.VOICE, voice_item=voice))
    return WeixinMessage(
        message_type=MessageType.USER,
        from_user_id="wx-user-1",
        message_id=3001,
        item_list=items,
    )


class TestWeChatInboundVoices:
    def test_voice_transcription_used_as_body(self):
        """带转写文本的语音：文本直接作为正文，不下载音频（官方 bodyFromItemList 语义）。"""
        listener = _make_wechat_listener()
        msg = _make_weixin_voice_message(voice_text="帮我查一下天气")
        result = listener.normalize_message(msg)
        assert result is not None
        assert result.content == "帮我查一下天气"
        assert "wechat_voice_attachments" not in result.metadata

    def test_text_item_wins_over_voice_text(self):
        """TEXT item 与语音转写并存：item 顺序在前的文本来源生效。"""
        listener = _make_wechat_listener()
        msg = _make_weixin_voice_message(with_text="看这条", voice_text="语音转写")
        result = listener.normalize_message(msg)
        assert result is not None
        assert result.content == "看这条"

    def test_voice_without_text_extracts_media_ref(self):
        """无转写语音：[语音] 占位 + 下载引用入 metadata。"""
        listener = _make_wechat_listener()
        msg = _make_weixin_voice_message()
        result = listener.normalize_message(msg)
        assert result is not None
        assert result.content == "[语音]"
        atts = result.metadata["wechat_voice_attachments"]
        assert len(atts) == 1
        assert atts[0]["encrypt_query_param"] == "eqp-voice"
        assert atts[0]["playtime"] == 3200

    async def test_voice_saved_as_wav(self, tmp_path):
        """转码可用：SILK 解码为 WAV 落盘，正文给出路径与时长。"""
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        storage = ImageStorage(tmp_path)
        listener = _make_wechat_listener(image_storage=storage)
        from crescent.channels.wechat.config import WeChatConfig

        listener._wechat_config = WeChatConfig()

        msg = _make_weixin_voice_message()
        channel_msg = listener.normalize_message(msg)

        key = b"0123456789abcdef"
        silk = b"\x02#!SILK_V3" + b"\x00" * 32
        pad_len = 16 - (len(silk) % 16)
        encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        ciphertext = encryptor.update(silk + bytes([pad_len]) * pad_len) + encryptor.finalize()

        with (
            patch(
                "crescent.channels.wechat.cdn_media.download_bytes",
                new=AsyncMock(return_value=ciphertext),
            ),
            patch(
                "crescent.channels.wechat.wechat_channel._silk_to_wav",
                return_value=b"RIFF" + b"\x00" * 40,
            ),
        ):
            await listener._resolve_inbound_voices(channel_msg)

        assert "用户发送语音约 3 秒" in channel_msg.content
        assert "voice_1.wav" in channel_msg.content
        assert "已保存至" in channel_msg.content

    async def test_voice_fallback_to_raw_silk(self, tmp_path):
        """转码不可用（pilk 未装/解码失败）：保存原始 SILK。"""
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        storage = ImageStorage(tmp_path)
        listener = _make_wechat_listener(image_storage=storage)
        from crescent.channels.wechat.config import WeChatConfig

        listener._wechat_config = WeChatConfig()

        msg = _make_weixin_voice_message()
        channel_msg = listener.normalize_message(msg)

        key = b"0123456789abcdef"
        silk = b"\x02#!SILK_V3" + b"\x00" * 32
        pad_len = 16 - (len(silk) % 16)
        encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        ciphertext = encryptor.update(silk + bytes([pad_len]) * pad_len) + encryptor.finalize()

        with (
            patch(
                "crescent.channels.wechat.cdn_media.download_bytes",
                new=AsyncMock(return_value=ciphertext),
            ),
            patch(
                "crescent.channels.wechat.wechat_channel._silk_to_wav",
                return_value=None,
            ),
        ):
            await listener._resolve_inbound_voices(channel_msg)

        assert "voice_1.silk" in channel_msg.content

    async def test_voice_download_failure_degrades(self, tmp_path):
        """下载失败：降级为接收失败提示，不抛异常。"""
        storage = ImageStorage(tmp_path)
        listener = _make_wechat_listener(image_storage=storage)
        from crescent.channels.wechat.config import WeChatConfig

        listener._wechat_config = WeChatConfig()

        msg = _make_weixin_voice_message()
        channel_msg = listener.normalize_message(msg)

        with patch(
            "crescent.channels.wechat.cdn_media.download_bytes",
            new=AsyncMock(side_effect=RuntimeError("cdn down")),
        ):
            await listener._resolve_inbound_voices(channel_msg)

        assert channel_msg.content == "[语音 接收失败]"

    def test_pcm_to_wav_header(self):
        """_pcm_to_wav 生成的 WAV 头符合 44 字节标准布局（单声道 16bit）。"""
        import struct

        from crescent.channels.wechat.wechat_channel import _pcm_to_wav

        pcm = b"\x00\x00" * 100
        wav = _pcm_to_wav(pcm, 24000)
        assert len(wav) == 44 + len(pcm)
        riff, size, wave, fmt, fmt_size, fmt_code, ch, rate, byte_rate, align, bits, data, dsize = (
            struct.unpack("<4sI4s4sIHHIIHH4sI", wav[:44])
        )
        assert (riff, wave, fmt) == (b"RIFF", b"WAVE", b"fmt ")
        assert (ch, rate, byte_rate, align, bits) == (1, 24000, 48000, 2, 16)
        assert dsize == len(pcm)
