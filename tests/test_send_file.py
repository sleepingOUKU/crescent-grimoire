"""IM 渠道出站文件发送测试（P1：核心契约 + send_file 工具 + 微信）。

覆盖:
    - models/media: file_spec_from_path 推导、错误码定义完整性
    - ChannelListener 基类: send_file / file_capabilities 默认实现（不破坏存量渠道）
    - ChannelService: send_file 路由、未找到渠道、异常兜底、file_capabilities 透传
    - SendFileTool: 渠道上下文判定（source 缺失/web/scheduler）、沙盒校验、
      能力预检、FileTarget 构造、caption 透传
    - 微信: aes_ecb_encrypt/padded_size、get_upload_url 请求体、
      upload_to_cdn 重试策略、send_file FILE/IMAGE item 构造、caption 补发
    - QQ: 场景路由、类型/格式/大小预检、跨线程调度、分片上传协议
      （upload_prepare 六字段、1 起始 index 切片、upload_part_finish 字段名）

参考:
    - 设计文档: docs/其他文档/IM渠道文件发送设计.md
    - 微信官方实现: openclaw-weixin/src/cdn/upload.ts、cdn-upload.ts、messaging/send.ts
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

# ---------------------------------------------------------------------------
# models/media 核心契约
# ---------------------------------------------------------------------------


class TestFileSpecFromPath:
    def test_image_mime(self, tmp_path: Path):
        from crescent.models.media import OutboundMediaType, file_spec_from_path

        p = tmp_path / "a.png"
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)
        spec = file_spec_from_path(p)
        assert spec.mime == "image/png"
        assert spec.media_type == OutboundMediaType.IMAGE
        assert spec.filename == "a.png"
        assert spec.size == p.stat().st_size
        assert spec.caption == ""

    def test_audio_and_video(self, tmp_path: Path):
        from crescent.models.media import OutboundMediaType, file_spec_from_path

        audio = tmp_path / "t.mp3"
        audio.write_bytes(b"\x00" * 10)
        video = tmp_path / "v.mp4"
        video.write_bytes(b"\x00" * 10)
        assert file_spec_from_path(audio).media_type == OutboundMediaType.AUDIO
        assert file_spec_from_path(video).media_type == OutboundMediaType.VIDEO

    def test_arbitrary_and_unknown_mime_is_file(self, tmp_path: Path):
        from crescent.models.media import OutboundMediaType, file_spec_from_path

        z = tmp_path / "x.zip"
        z.write_bytes(b"PK\x03\x04")
        weird = tmp_path / "noext"
        weird.write_bytes(b"\x01\x02")
        assert file_spec_from_path(z).media_type == OutboundMediaType.FILE
        spec = file_spec_from_path(weird)
        assert spec.media_type == OutboundMediaType.FILE
        assert spec.mime == "application/octet-stream"

    def test_caption_carried(self, tmp_path: Path):
        from crescent.models.media import file_spec_from_path

        p = tmp_path / "a.txt"
        p.write_text("hi")
        assert file_spec_from_path(p, caption="给你").caption == "给你"

    def test_missing_file_raises(self, tmp_path: Path):
        from crescent.models.media import file_spec_from_path

        with pytest.raises(FileNotFoundError):
            file_spec_from_path(tmp_path / "nope.txt")


class TestSendFileErrorCodes:
    """4.3 节六个错误码完整定义，渠道复用同一语义。"""

    def test_all_codes_defined(self):
        from crescent.models.media import SendFileErrorCode

        for code in (
            "NO_CHANNEL_CONTEXT",
            "UNSUPPORTED_CHANNEL",
            "UNSUPPORTED_TYPE",
            "VALIDATION_FAILED",
            "UPLOAD_FAILED",
            "SEND_FAILED",
        ):
            assert getattr(SendFileErrorCode, code) == code


# ---------------------------------------------------------------------------
# ChannelListener 基类默认实现
# ---------------------------------------------------------------------------


class _MinimalListener:
    """构造一个只实现抽象方法的最小渠道，验证基类默认 send_file 兼容。"""

    def __new__(cls):
        from crescent.capability.extension.channel_listener import ChannelListener

        class _L(ChannelListener):
            channel_type = "fake"

            async def start(self):
                pass

            async def stop(self):
                pass

            async def send_message(self, response):
                pass

            def normalize_message(self, raw):
                return None

        return _L(config={})


class TestChannelListenerDefaults:
    async def test_default_send_file_returns_unsupported(self, tmp_path: Path):
        from crescent.models.media import FileTarget, SendFileErrorCode, file_spec_from_path

        listener = _MinimalListener()
        p = tmp_path / "a.txt"
        p.write_text("hi")
        spec = file_spec_from_path(p)
        target = FileTarget(channel_type="fake", user_id="u", account_id=None, metadata={})
        result = await listener.send_file(spec, target)
        assert result.success is False
        assert result.error_code == SendFileErrorCode.UNSUPPORTED_CHANNEL

    def test_default_capabilities_empty(self):
        listener = _MinimalListener()
        caps = listener.file_capabilities()
        assert caps.supported_media_types == set()
        assert caps.max_bytes == 0


# ---------------------------------------------------------------------------
# ChannelService 路由
# ---------------------------------------------------------------------------


def _make_service(listeners: list):
    from crescent.channels.service import ChannelService

    lm = MagicMock()
    lm.get_channel_listeners.return_value = listeners
    return ChannelService(
        session_manager=MagicMock(),
        config_manager=MagicMock(),
        event_bus=MagicMock(),
        listener_manager=lm,
    )


def _make_spec_target(tmp_path: Path, channel_type: str = "fake"):
    from crescent.models.media import FileTarget, file_spec_from_path

    p = tmp_path / "a.txt"
    p.write_text("hi")
    spec = file_spec_from_path(p)
    target = FileTarget(channel_type=channel_type, user_id="u", account_id=None, metadata={})
    return spec, target


class TestChannelServiceSendFile:
    async def test_routes_to_matching_listener(self, tmp_path: Path):
        from crescent.models.media import SendFileResult

        listener = _MinimalListener()
        listener.send_file = AsyncMock(return_value=SendFileResult(success=True))
        service = _make_service([listener])
        spec, target = _make_spec_target(tmp_path)

        result = await service.send_file(spec, target)
        assert result.success is True
        listener.send_file.assert_awaited_once_with(spec, target)

    async def test_no_matching_listener(self, tmp_path: Path):
        from crescent.models.media import SendFileErrorCode

        service = _make_service([_MinimalListener()])  # channel_type="fake"
        spec, target = _make_spec_target(tmp_path, channel_type="qq")
        result = await service.send_file(spec, target)
        assert result.success is False
        assert result.error_code == SendFileErrorCode.UNSUPPORTED_CHANNEL

    async def test_listener_exception_becomes_send_failed(self, tmp_path: Path):
        from crescent.models.media import SendFileErrorCode

        listener = _MinimalListener()
        listener.send_file = AsyncMock(side_effect=RuntimeError("boom"))
        service = _make_service([listener])
        spec, target = _make_spec_target(tmp_path)
        result = await service.send_file(spec, target)
        assert result.success is False
        assert result.error_code == SendFileErrorCode.SEND_FAILED
        assert "boom" in result.error

    def test_file_capabilities_passthrough(self):
        from crescent.models.media import FileCapabilities, OutboundMediaType

        listener = _MinimalListener()
        listener.file_capabilities = MagicMock(
            return_value=FileCapabilities({OutboundMediaType.IMAGE}, 1024)
        )
        service = _make_service([listener])
        caps = service.file_capabilities("fake")
        assert OutboundMediaType.IMAGE in caps.supported_media_types
        # 未知渠道 → 空能力
        assert service.file_capabilities("nope").supported_media_types == set()


# ---------------------------------------------------------------------------
# SendFileTool
# ---------------------------------------------------------------------------


def _make_tool_ctx(
    tmp_path: Path,
    task_metadata: dict | None,
    channel_service=None,
):
    from crescent.capability.tool.base import ToolContext

    extras: dict = {}
    if task_metadata is not None:
        extras["task_metadata"] = task_metadata
    if channel_service is not None:
        extras["channel_service"] = channel_service
    return ToolContext(data_dir=tmp_path, allowed_dirs=[tmp_path], extras=extras)


def _im_task_metadata(**overrides) -> dict:
    md = {
        "source": "wechat",
        "channel_metadata": {"platform_sender_id": "wx-u1", "account_id": "acc-1"},
    }
    md.update(overrides)
    return md


class TestSendFileTool:
    async def test_no_task_metadata(self, tmp_path: Path):
        from crescent.capability.tool.builtins.send_file_tool import SendFileTool

        ctx = _make_tool_ctx(tmp_path, None, channel_service=MagicMock())
        result = await SendFileTool().execute({"file_path": "a.txt"}, ctx)
        assert result.success is False
        assert "NO_CHANNEL_CONTEXT" in result.error

    async def test_web_source_rejected(self, tmp_path: Path):
        from crescent.capability.tool.builtins.send_file_tool import SendFileTool

        ctx = _make_tool_ctx(tmp_path, {"source": "web"}, channel_service=MagicMock())
        result = await SendFileTool().execute({"file_path": "a.txt"}, ctx)
        assert result.success is False
        assert "NO_CHANNEL_CONTEXT" in result.error

    async def test_scheduler_source_rejected(self, tmp_path: Path):
        from crescent.capability.tool.builtins.send_file_tool import SendFileTool

        ctx = _make_tool_ctx(
            tmp_path,
            {"source": "wechat", "source_type": "scheduler"},
            channel_service=MagicMock(),
        )
        result = await SendFileTool().execute({"file_path": "a.txt"}, ctx)
        assert result.success is False
        assert "NO_CHANNEL_CONTEXT" in result.error

    async def test_missing_channel_service(self, tmp_path: Path):
        from crescent.capability.tool.builtins.send_file_tool import SendFileTool

        ctx = _make_tool_ctx(tmp_path, _im_task_metadata(), channel_service=None)
        result = await SendFileTool().execute({"file_path": "a.txt"}, ctx)
        assert result.success is False
        assert "UNSUPPORTED_CHANNEL" in result.error

    async def test_path_escape_rejected(self, tmp_path: Path):
        from crescent.capability.tool.builtins.send_file_tool import SendFileTool

        ctx = _make_tool_ctx(tmp_path, _im_task_metadata(), channel_service=MagicMock())
        result = await SendFileTool().execute({"file_path": "/etc/passwd"}, ctx)
        assert result.success is False
        assert "VALIDATION_FAILED" in result.error

    async def test_missing_file_rejected(self, tmp_path: Path):
        from crescent.capability.tool.builtins.send_file_tool import SendFileTool

        ctx = _make_tool_ctx(tmp_path, _im_task_metadata(), channel_service=MagicMock())
        result = await SendFileTool().execute(
            {"file_path": str(tmp_path / "nope.txt")}, ctx
        )
        assert result.success is False
        assert "VALIDATION_FAILED" in result.error
        assert "文件不存在" in result.error  # 沙盒内但不存在（区别于越权）

    async def test_unsupported_media_type(self, tmp_path: Path):
        from crescent.capability.tool.builtins.send_file_tool import SendFileTool
        from crescent.models.media import FileCapabilities, OutboundMediaType

        cs = MagicMock()
        cs.file_capabilities.return_value = FileCapabilities({OutboundMediaType.IMAGE}, 10**7)
        (tmp_path / "x.zip").write_bytes(b"PK")
        ctx = _make_tool_ctx(tmp_path, _im_task_metadata(), channel_service=cs)
        result = await SendFileTool().execute({"file_path": str(tmp_path / "x.zip")}, ctx)
        assert result.success is False
        assert "UNSUPPORTED_TYPE" in result.error

    async def test_oversize_rejected(self, tmp_path: Path):
        from crescent.capability.tool.builtins.send_file_tool import SendFileTool
        from crescent.models.media import FileCapabilities, OutboundMediaType

        cs = MagicMock()
        cs.file_capabilities.return_value = FileCapabilities({OutboundMediaType.FILE}, 10)
        (tmp_path / "big.zip").write_bytes(b"\x00" * 100)
        ctx = _make_tool_ctx(tmp_path, _im_task_metadata(), channel_service=cs)
        result = await SendFileTool().execute({"file_path": str(tmp_path / "big.zip")}, ctx)
        assert result.success is False
        assert "VALIDATION_FAILED" in result.error
        assert "超过渠道上限" in result.error  # 确保是尺寸预检而非沙盒拦截

    async def test_success_builds_target_and_caption(self, tmp_path: Path):
        from crescent.capability.tool.builtins.send_file_tool import SendFileTool
        from crescent.models.media import (
            FileCapabilities,
            OutboundMediaType,
            SendFileResult,
        )

        cs = MagicMock()
        cs.file_capabilities.return_value = FileCapabilities(
            {OutboundMediaType.FILE}, 10**7
        )
        cs.send_file = AsyncMock(return_value=SendFileResult(success=True))
        (tmp_path / "report.zip").write_bytes(b"PK\x03\x04")
        ctx = _make_tool_ctx(tmp_path, _im_task_metadata(), channel_service=cs)

        result = await SendFileTool().execute(
            {"file_path": str(tmp_path / "report.zip"), "caption": "查收"}, ctx
        )
        assert result.success is True

        spec, target = cs.send_file.await_args.args
        assert target.channel_type == "wechat"
        assert target.user_id == "wx-u1"  # 取自 channel_metadata.platform_sender_id
        assert target.account_id == "acc-1"
        assert target.metadata["platform_sender_id"] == "wx-u1"
        assert spec.caption == "查收"
        assert spec.filename == "report.zip"

    async def test_send_failure_includes_fallback_hint(self, tmp_path: Path):
        from crescent.capability.tool.builtins.send_file_tool import SendFileTool
        from crescent.models.media import (
            FileCapabilities,
            OutboundMediaType,
            SendFileErrorCode,
            SendFileResult,
        )

        cs = MagicMock()
        cs.file_capabilities.return_value = FileCapabilities(
            {OutboundMediaType.FILE}, 10**7
        )
        cs.send_file = AsyncMock(
            return_value=SendFileResult(
                success=False,
                error="QQ 暂未开放任意文件发送",
                error_code=SendFileErrorCode.UNSUPPORTED_TYPE,
                fallback_hint="告知用户文件路径",
            )
        )
        (tmp_path / "x.zip").write_bytes(b"PK")
        ctx = _make_tool_ctx(
            tmp_path, _im_task_metadata(source="qq"), channel_service=cs
        )
        result = await SendFileTool().execute({"file_path": str(tmp_path / "x.zip")}, ctx)
        assert result.success is False
        assert "UNSUPPORTED_TYPE" in result.error
        assert "告知用户文件路径" in result.error


# ---------------------------------------------------------------------------
# 微信: AES 加密辅助
# ---------------------------------------------------------------------------


class TestAesEcbEncrypt:
    def test_roundtrip_with_decrypt(self):
        from crescent.channels.wechat.cdn_media import aes_ecb_decrypt, aes_ecb_encrypt

        key = bytes(range(16))
        plaintext = b"hello crescent" * 7  # 非 16 整数倍
        ciphertext = aes_ecb_encrypt(plaintext, key)
        assert len(ciphertext) % 16 == 0
        assert aes_ecb_decrypt(ciphertext, key) == plaintext

    def test_padded_size(self):
        from crescent.channels.wechat.cdn_media import aes_ecb_padded_size

        # ceil((n+1)/16)*16（对齐官方 aesEcbPaddedSize）
        assert aes_ecb_padded_size(0) == 16
        assert aes_ecb_padded_size(15) == 16
        assert aes_ecb_padded_size(16) == 32
        assert aes_ecb_padded_size(17) == 32


# ---------------------------------------------------------------------------
# 微信: client get_upload_url / upload_to_cdn
# ---------------------------------------------------------------------------


def _make_wechat_client():
    from crescent.channels.wechat.wechat_client import WeChatAPIClient

    client = WeChatAPIClient(base_url="https://api.test", token="tok")
    client._client = AsyncMock()  # 跳过 _ensure_client
    client._client.is_closed = False  # _ensure_client 会检查该属性（AsyncMock 默认 truthy）
    return client


class TestGetUploadUrl:
    async def test_request_body_matches_official(self, tmp_path: Path):
        client = _make_wechat_client()
        resp = MagicMock()
        resp.json.return_value = {"upload_full_url": "https://cdn/up", "upload_param": ""}
        resp.raise_for_status = MagicMock()
        client._client.post = AsyncMock(return_value=resp)

        out = await client.get_upload_url(
            filekey="fk-1",
            media_type=3,
            to_user_id="wx-u1",
            rawsize=100,
            rawfilemd5="d41d8cd98f00b204e9800998ecf8427e",
            filesize=112,
            aeskey="00" * 16,
        )
        assert out["upload_full_url"] == "https://cdn/up"

        call = client._client.post.await_args
        assert call.args[0] == "https://api.test/ilink/bot/getuploadurl"
        body = call.kwargs["json"]
        assert body["filekey"] == "fk-1"
        assert body["media_type"] == 3
        assert body["to_user_id"] == "wx-u1"
        assert body["rawsize"] == 100
        assert body["rawfilemd5"] == "d41d8cd98f00b204e9800998ecf8427e"
        assert body["filesize"] == 112  # 密文大小（PKCS7 补齐后）
        assert body["no_need_thumb"] is True
        assert body["aeskey"] == "00" * 16
        assert "base_info" in body


class TestUploadToCdn:
    @staticmethod
    def _resp(status: int, headers: dict | None = None):
        resp = MagicMock()
        resp.status_code = status
        resp.headers = headers or {}
        resp.text = "err-text"
        return resp

    async def test_full_url_preferred_and_param_header_returned(self):
        client = _make_wechat_client()
        ok = self._resp(200, {"x-encrypted-param": "dl-param-1"})
        client._client.post = AsyncMock(return_value=ok)

        param = await client.upload_to_cdn(
            b"plain-data",
            upload_full_url="https://cdn.test/full-upload",
            upload_param="up-param",
            filekey="fk",
            cdn_base_url="https://cdn.test/c2c",
            aeskey=bytes(range(16)),
        )
        assert param == "dl-param-1"
        call = client._client.post.await_args
        assert call.args[0] == "https://cdn.test/full-upload"  # full_url 优先
        assert call.kwargs["headers"]["Content-Type"] == "application/octet-stream"
        # 密文长度 = padded 后 16 的整数倍
        assert len(call.kwargs["content"]) % 16 == 0

    async def test_fallback_url_built_from_upload_param(self):
        client = _make_wechat_client()
        ok = self._resp(200, {"x-encrypted-param": "dl"})
        client._client.post = AsyncMock(return_value=ok)

        await client.upload_to_cdn(
            b"x",
            upload_full_url=None,
            upload_param="up param",
            filekey="fk/1",
            cdn_base_url="https://cdn.test/c2c",
            aeskey=bytes(16),
        )
        url = client._client.post.await_args.args[0]
        assert url.startswith("https://cdn.test/c2c/upload?encrypted_query_param=")
        assert "up%20param" in url and "filekey=fk%2F1" in url

    async def test_4xx_aborts_without_retry(self):
        client = _make_wechat_client()
        bad = self._resp(403, {"x-error-message": "bad aeskey"})
        client._client.post = AsyncMock(return_value=bad)

        with pytest.raises(RuntimeError, match="bad aeskey"):
            await client.upload_to_cdn(
                b"x",
                upload_full_url="https://cdn/up",
                upload_param=None,
                filekey="fk",
                cdn_base_url="https://cdn",
                aeskey=bytes(16),
            )
        assert client._client.post.await_count == 1  # 不重试

    async def test_5xx_retries_three_times(self):
        client = _make_wechat_client()
        server_err = self._resp(500, {"x-error-message": "busy"})
        client._client.post = AsyncMock(return_value=server_err)

        with pytest.raises(RuntimeError):
            await client.upload_to_cdn(
                b"x",
                upload_full_url="https://cdn/up",
                upload_param=None,
                filekey="fk",
                cdn_base_url="https://cdn",
                aeskey=bytes(16),
            )
        assert client._client.post.await_count == 3

    async def test_missing_encrypted_param_header_raises(self):
        client = _make_wechat_client()
        ok_no_header = self._resp(200, {})
        client._client.post = AsyncMock(return_value=ok_no_header)

        with pytest.raises(RuntimeError, match="x-encrypted-param"):
            await client.upload_to_cdn(
                b"x",
                upload_full_url="https://cdn/up",
                upload_param=None,
                filekey="fk",
                cdn_base_url="https://cdn",
                aeskey=bytes(16),
            )


# ---------------------------------------------------------------------------
# 微信: channel send_file
# ---------------------------------------------------------------------------


def _make_wechat_send_listener(tmp_path: Path):
    from crescent.channels.wechat.config import WeChatConfig
    from crescent.channels.wechat.session_guard import SessionGuard
    from crescent.channels.wechat.wechat_channel import WeChatChannelListener

    listener = WeChatChannelListener(config={})
    listener._api_client = AsyncMock()
    listener._account_id = "acc-1"
    listener._session_guard = SessionGuard()  # 真实实例（默认活跃；MagicMock 会拦截 assert_* 属性）
    listener._context_token_store = MagicMock()
    listener._context_token_store.get.return_value = "ctx-token-1"
    listener._wechat_config = WeChatConfig()
    return listener


def _make_target(**md_overrides):
    from crescent.models.media import FileTarget

    md = {"platform_sender_id": "wx-u1", "account_id": "acc-1"}
    md.update(md_overrides)
    return FileTarget(channel_type="wechat", user_id="wx-u1", account_id="acc-1", metadata=md)


class TestWeChatChannelSendFile:
    async def test_file_item_construction(self, tmp_path: Path):
        from crescent.channels.wechat.models import MessageItemType, UploadMediaType
        from crescent.models.media import file_spec_from_path

        listener = _make_wechat_send_listener(tmp_path)
        listener._api_client.get_upload_url = AsyncMock(
            return_value={"upload_full_url": "https://cdn/up", "upload_param": ""}
        )
        listener._api_client.upload_to_cdn = AsyncMock(return_value="dl-param-9")

        p = tmp_path / "报告.zip"
        p.write_bytes(b"PK\x03\x04" + b"\x00" * 20)
        spec = file_spec_from_path(p)
        result = await listener.send_file(spec, _make_target())
        assert result.success is True

        # 上传走 FILE 类型（UploadMediaType.FILE=3）
        assert listener._api_client.get_upload_url.await_args.kwargs["media_type"] == (
            UploadMediaType.FILE
        )

        msg = listener._api_client.send_message.await_args.args[0]
        assert msg.to_user_id == "wx-u1"
        assert msg.context_token == "ctx-token-1"
        item = msg.item_list[0]
        assert item.type == MessageItemType.FILE
        fi = item.file_item
        assert fi.file_name == "报告.zip"
        assert fi.len == str(p.stat().st_size)  # 明文大小
        assert fi.media.encrypt_query_param == "dl-param-9"
        assert fi.media.encrypt_type == 1
        # aes_key = base64(hex 字符串的 utf-8 字节)（官方 Buffer.from(hex).toString("base64")）
        decoded = base64.b64decode(fi.media.aes_key).decode("ascii")
        assert len(decoded) == 32
        bytes.fromhex(decoded)  # 可 hex 解码即为 16 字节密钥的 hex

    async def test_image_goes_image_item(self, tmp_path: Path):
        from crescent.channels.wechat.models import MessageItemType, UploadMediaType
        from crescent.models.media import file_spec_from_path

        listener = _make_wechat_send_listener(tmp_path)
        listener._api_client.get_upload_url = AsyncMock(
            return_value={"upload_full_url": "", "upload_param": "up-1"}
        )
        listener._api_client.upload_to_cdn = AsyncMock(return_value="dl")

        p = tmp_path / "a.png"
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)
        result = await listener.send_file(file_spec_from_path(p), _make_target())
        assert result.success is True
        assert listener._api_client.get_upload_url.await_args.kwargs["media_type"] == (
            UploadMediaType.IMAGE
        )
        item = listener._api_client.send_message.await_args.args[0].item_list[0]
        assert item.type == MessageItemType.IMAGE
        assert item.image_item.media.encrypt_query_param == "dl"
        # mid_size = 密文大小（PKCS7 补齐），对齐官方 send.ts
        from crescent.channels.wechat.cdn_media import aes_ecb_padded_size

        assert item.image_item.mid_size == aes_ecb_padded_size(p.stat().st_size)

    async def test_video_goes_video_item_with_size(self, tmp_path: Path):
        """视频走 VIDEO 类型且 video_item.video_size = 密文大小（对齐官方 send.ts）。"""
        from crescent.channels.wechat.cdn_media import aes_ecb_padded_size
        from crescent.channels.wechat.models import MessageItemType, UploadMediaType
        from crescent.models.media import file_spec_from_path

        listener = _make_wechat_send_listener(tmp_path)
        listener._api_client.get_upload_url = AsyncMock(
            return_value={"upload_full_url": "https://cdn/up"}
        )
        listener._api_client.upload_to_cdn = AsyncMock(return_value="dl")

        p = tmp_path / "a.mp4"
        p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 10)
        result = await listener.send_file(file_spec_from_path(p), _make_target())
        assert result.success is True
        assert listener._api_client.get_upload_url.await_args.kwargs["media_type"] == (
            UploadMediaType.VIDEO
        )
        item = listener._api_client.send_message.await_args.args[0].item_list[0]
        assert item.type == MessageItemType.VIDEO
        assert item.video_item.video_size == aes_ecb_padded_size(p.stat().st_size)

    async def test_audio_goes_file_item(self, tmp_path: Path):
        """音频按 FILE 发送（对齐官方 send-media.ts：音频走文件附件路由，不用 VOICE）。"""
        from crescent.channels.wechat.models import MessageItemType, UploadMediaType
        from crescent.models.media import file_spec_from_path

        listener = _make_wechat_send_listener(tmp_path)
        listener._api_client.get_upload_url = AsyncMock(
            return_value={"upload_full_url": "https://cdn/up"}
        )
        listener._api_client.upload_to_cdn = AsyncMock(return_value="dl")

        p = tmp_path / "a.mp3"
        p.write_bytes(b"ID3" + b"\x00" * 10)
        result = await listener.send_file(file_spec_from_path(p), _make_target())
        assert result.success is True
        # 上传 media_type 用 FILE（不是 VOICE=4）
        assert listener._api_client.get_upload_url.await_args.kwargs["media_type"] == (
            UploadMediaType.FILE
        )
        # 消息 item 为 FILE，带文件名与明文大小
        item = listener._api_client.send_message.await_args.args[0].item_list[0]
        assert item.type == MessageItemType.FILE
        assert item.file_item.file_name == "a.mp3"
        assert item.file_item.len == str(p.stat().st_size)

    async def test_caption_sent_as_followup_text(self, tmp_path: Path):
        from crescent.channels.wechat.models import MessageItemType
        from crescent.models.media import file_spec_from_path

        listener = _make_wechat_send_listener(tmp_path)
        listener._api_client.get_upload_url = AsyncMock(
            return_value={"upload_full_url": "https://cdn/up"}
        )
        listener._api_client.upload_to_cdn = AsyncMock(return_value="dl")

        p = tmp_path / "a.txt"
        p.write_text("hi")
        spec = file_spec_from_path(p, caption="请查收")
        result = await listener.send_file(spec, _make_target())
        assert result.success is True
        assert listener._api_client.send_message.await_count == 2
        follow = listener._api_client.send_message.await_args_list[1].args[0]
        assert follow.item_list[0].type == MessageItemType.TEXT
        assert follow.item_list[0].text_item.text == "请查收"

    async def test_no_target_user_fails(self, tmp_path: Path):
        from crescent.models.media import SendFileErrorCode, file_spec_from_path

        listener = _make_wechat_send_listener(tmp_path)
        p = tmp_path / "a.txt"
        p.write_text("hi")
        target = _make_target(platform_sender_id="")
        target.user_id = ""
        result = await listener.send_file(file_spec_from_path(p), target)
        assert result.success is False
        assert result.error_code == SendFileErrorCode.VALIDATION_FAILED

    async def test_upload_failure_mapped(self, tmp_path: Path):
        from crescent.models.media import SendFileErrorCode, file_spec_from_path

        listener = _make_wechat_send_listener(tmp_path)
        listener._api_client.get_upload_url = AsyncMock(
            side_effect=RuntimeError("getUploadUrl 500")
        )
        p = tmp_path / "a.txt"
        p.write_text("hi")
        result = await listener.send_file(file_spec_from_path(p), _make_target())
        assert result.success is False
        assert result.error_code == SendFileErrorCode.UPLOAD_FAILED

    def test_capabilities(self, tmp_path: Path):
        from crescent.models.media import OutboundMediaType

        listener = _make_wechat_send_listener(tmp_path)
        caps = listener.file_capabilities()
        assert OutboundMediaType.IMAGE in caps.supported_media_types
        assert OutboundMediaType.FILE in caps.supported_media_types
        assert caps.max_bytes > 0


# ---------------------------------------------------------------------------
# QQ: channel send_file（P2：频道/频道私信图片本地直传；C2C/群 P3 暂不做）
# ---------------------------------------------------------------------------


def _make_qq_listener():
    from crescent.channels.qq.qq_channel import QQChannelListener

    listener = QQChannelListener(config={})
    listener._client = MagicMock()
    listener._client.api = AsyncMock()
    return listener


def _make_qq_target(**md_overrides):
    from crescent.models.media import FileTarget

    md = {
        "qq_msg_type": "guild",
        "qq_channel_id": "ch-1",
        "qq_msg_id": "m-1",
        "platform_sender_id": "qq-u1",
    }
    md.update(md_overrides)
    return FileTarget(channel_type="qq", user_id="qq-u1", account_id=None, metadata=md)


def _png_spec(tmp_path: Path, caption: str = ""):
    from crescent.models.media import file_spec_from_path

    p = tmp_path / "图.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)
    return file_spec_from_path(p, caption=caption)


class TestQQChannelSendFile:
    """内层 _do_send_file 场景路由（与 _do_send_message 同构，读 metadata）。"""

    async def test_guild_image_direct_upload(self, tmp_path: Path):
        listener = _make_qq_listener()
        spec = _png_spec(tmp_path, caption="查收")
        result = await listener._do_send_file(spec, _make_qq_target())
        assert result.success is True

        kwargs = listener._client.api.post_message.await_args.kwargs
        assert kwargs["channel_id"] == "ch-1"
        assert kwargs["file_image"] == spec.path.read_bytes()  # 本地字节直传
        assert kwargs["msg_id"] == "m-1"
        assert kwargs["content"] == "查收"  # caption 经 content 顺带携带

    async def test_dm_image_direct_upload(self, tmp_path: Path):
        listener = _make_qq_listener()
        spec = _png_spec(tmp_path)
        target = _make_qq_target(qq_msg_type="dm", qq_guild_id="g-9")
        result = await listener._do_send_file(spec, target)
        assert result.success is True

        kwargs = listener._client.api.post_dms.await_args.kwargs
        assert kwargs["guild_id"] == "g-9"
        assert kwargs["file_image"] == spec.path.read_bytes()
        assert kwargs["content"] is None  # 无 caption 时 content 为 None

    async def test_guild_missing_channel_id_fails(self, tmp_path: Path):
        from crescent.models.media import SendFileErrorCode

        listener = _make_qq_listener()
        result = await listener._do_send_file(
            _png_spec(tmp_path), _make_qq_target(qq_channel_id="")
        )
        assert result.success is False
        assert result.error_code == SendFileErrorCode.VALIDATION_FAILED

    async def test_c2c_chunked_upload_routing(self, tmp_path: Path):
        """C2C png 现经分片上传：_upload_qq_media + _send_qq_media_message 被调用。"""
        listener = _make_qq_listener()
        listener._upload_qq_media = AsyncMock(return_value="file_info_abc")
        listener._send_qq_media_message = AsyncMock(return_value="sent-1")
        target = _make_qq_target(qq_msg_type="c2c")
        result = await listener._do_send_file(_png_spec(tmp_path), target)
        assert result.success is True
        assert result.message_id == "sent-1"
        # 分片上传入参：场景 c2c、openid、file_type=1(图片)
        listener._upload_qq_media.assert_awaited_once()
        args = listener._upload_qq_media.await_args.args
        assert args[0] == "c2c"
        assert args[1] == "qq-u1"  # platform_sender_id
        assert args[2] == 1  # OutboundMediaType.IMAGE -> file_type 1
        # 发消息入参：场景 c2c + file_info
        listener._send_qq_media_message.assert_awaited_once()
        assert listener._send_qq_media_message.await_args.args[0] == "c2c"
        assert listener._send_qq_media_message.await_args.args[2] == "file_info_abc"

    async def test_group_chunked_upload_routing(self, tmp_path: Path):
        """群 png 同样走分片上传，使用 group_openid。"""
        listener = _make_qq_listener()
        listener._upload_qq_media = AsyncMock(return_value="file_info_g")
        listener._send_qq_media_message = AsyncMock(return_value="sent-g")
        target = _make_qq_target(qq_msg_type="group", qq_group_openid="grp-1")
        result = await listener._do_send_file(_png_spec(tmp_path), target)
        assert result.success is True
        args = listener._upload_qq_media.await_args.args
        assert args[0] == "group"
        assert args[1] == "grp-1"
        assert args[2] == 1

    async def test_no_msg_type_falls_back_to_c2c(self, tmp_path: Path):
        """与 _do_send_message 同构：无 qq_msg_type 但有 platform_sender_id → 回退 c2c 走分片上传。"""
        listener = _make_qq_listener()
        listener._upload_qq_media = AsyncMock(return_value="file_info_x")
        listener._send_qq_media_message = AsyncMock(return_value="sent-x")
        target = _make_qq_target(qq_msg_type="")
        result = await listener._do_send_file(_png_spec(tmp_path), target)
        assert result.success is True
        assert listener._upload_qq_media.await_args.args[0] == "c2c"

    async def test_no_scene_info_fails(self, tmp_path: Path):
        from crescent.models.media import SendFileErrorCode

        listener = _make_qq_listener()
        target = _make_qq_target(qq_msg_type="", platform_sender_id="")
        result = await listener._do_send_file(_png_spec(tmp_path), target)
        assert result.success is False
        assert result.error_code == SendFileErrorCode.VALIDATION_FAILED

    async def test_api_exception_becomes_send_failed(self, tmp_path: Path):
        from crescent.models.media import SendFileErrorCode

        listener = _make_qq_listener()
        listener._client.api.post_message = AsyncMock(side_effect=RuntimeError("msg_id 过期"))
        result = await listener._do_send_file(_png_spec(tmp_path), _make_qq_target())
        assert result.success is False
        assert result.error_code == SendFileErrorCode.SEND_FAILED
        assert "msg_id 过期" in result.error


class TestQQChannelSendFileOuter:
    """外层 send_file：类型预检 + 跨线程调度（与 send_message 同模式）。"""

    async def test_non_image_rejected(self, tmp_path: Path):
        from crescent.models.media import SendFileErrorCode, file_spec_from_path

        listener = _make_qq_listener()
        p = tmp_path / "x.zip"
        p.write_bytes(b"PK")
        result = await listener.send_file(file_spec_from_path(p), _make_qq_target())
        assert result.success is False
        assert result.error_code == SendFileErrorCode.UNSUPPORTED_TYPE

    async def test_gif_rejected(self, tmp_path: Path):
        """官方仅标注 png/jpg，gif 拒绝。"""
        from crescent.models.media import SendFileErrorCode, file_spec_from_path

        listener = _make_qq_listener()
        p = tmp_path / "a.gif"
        p.write_bytes(b"GIF89a" + b"\x00" * 10)
        result = await listener.send_file(file_spec_from_path(p), _make_qq_target())
        assert result.success is False
        assert result.error_code == SendFileErrorCode.UNSUPPORTED_TYPE
        assert "png/jpg" in result.error

    async def test_client_not_ready(self, tmp_path: Path):
        from crescent.models.media import SendFileErrorCode

        listener = _make_qq_listener()
        listener._client = None
        result = await listener.send_file(_png_spec(tmp_path), _make_qq_target())
        assert result.success is False
        assert result.error_code == SendFileErrorCode.UNSUPPORTED_CHANNEL

    async def test_cross_thread_dispatch_success(self, tmp_path: Path):
        """send_file 经 run_coroutine_threadsafe 调度到 _bot_loop 执行（测试用当前运行 loop）。"""
        listener = _make_qq_listener()
        listener._bot_loop = asyncio.get_running_loop()
        result = await listener.send_file(_png_spec(tmp_path), _make_qq_target())
        assert result.success is True
        assert listener._client.api.post_message.await_count == 1

    def test_capabilities(self):
        from crescent.models.media import OutboundMediaType

        listener = _make_qq_listener()
        caps = listener.file_capabilities()
        # 分片上传：图片/视频/语音/文件均支持（对齐微信任意文件能力）
        assert caps.supported_media_types == {
            OutboundMediaType.IMAGE,
            OutboundMediaType.VIDEO,
            OutboundMediaType.AUDIO,
            OutboundMediaType.FILE,
        }
        assert caps.max_bytes > 0
        assert caps.note  # 能力说明随错误回流给 agent


# ---------------------------------------------------------------------------
# QQ 分片上传协议（_upload_qq_media 与官方字段对齐）
# ---------------------------------------------------------------------------


class _FakePutResponse:
    def __init__(self, status: int = 200):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeQQHttp:
    """记录分片上传各步请求体，模拟预签名 URL 的 PUT。"""

    def __init__(self, parts: list[dict]):
        self._parts = parts
        self.calls: list[tuple[str, dict]] = []
        self.puts: list[bytes] = []
        self._session = self

    async def request(self, route, **kwargs):
        self.calls.append((route.path, kwargs.get("json") or {}))
        if "upload_prepare" in route.path:
            return {"upload_id": "up-1", "block_size": "1000", "parts": self._parts}
        if "upload_part_finish" in route.path:
            return {}
        return {"file_info": "fi-1"}

    def put(self, url, data=None, headers=None):
        self.puts.append(data)
        return _FakePutResponse()


class TestQQMediaUploadProtocol:
    """分片上传请求体必须与官方接口一致，否则平台报参数错误。

    历史缺陷（实测复现）：
      - prepare 缺 md5/sha1/md5_10m → 40093006 请求参数错误；
      - part_finish 用 part_number/crc64 → 850012 内部错误；
      - parts[].index 实测从 1 开始，按 index*block_size 切片会把首片切成空数据。
    """

    async def _upload(
        self, data: bytes, parts: list[dict], scene: str = "c2c", target: str = "u-1"
    ):
        from crescent.channels.qq.qq_channel import QQChannelListener

        http = _FakeQQHttp(parts)
        stub = SimpleNamespace(_client=SimpleNamespace(api=SimpleNamespace(_http=http)))
        file_info = await QQChannelListener._upload_qq_media(stub, scene, target, 4, data, "a.bin")
        return http, file_info

    async def test_prepare_body_carries_all_six_required_fields(self):
        data = b"hello qq"
        parts = [{"index": 1, "presigned_url": "https://cos/1", "block_size": str(len(data))}]
        http, file_info = await self._upload(data, parts)

        body = http.calls[0][1]
        assert set(body) == {
            "file_type",
            "file_size",
            "file_name",
            "md5",
            "sha1",
            "md5_10m",
        }
        assert body["file_type"] == 4
        assert body["file_size"] == str(len(data))
        assert body["file_name"] == "a.bin"
        assert body["md5"] == hashlib.md5(data).hexdigest()
        assert body["sha1"] == hashlib.sha1(data).hexdigest()
        # 小于 10MB 时 md5_10m 即整文件 md5
        assert body["md5_10m"] == hashlib.md5(data).hexdigest()
        assert file_info == "fi-1"

    async def test_md5_10m_truncates_at_official_limit(self):
        from crescent.channels.qq.qq_channel import _QQ_MD5_10M_BYTES

        data = b"a" * (_QQ_MD5_10M_BYTES + 100)
        parts = [{"index": 1, "presigned_url": "https://cos/1", "block_size": str(len(data))}]
        http, _ = await self._upload(data, parts)

        body = http.calls[0][1]
        assert body["md5_10m"] == hashlib.md5(data[:_QQ_MD5_10M_BYTES]).hexdigest()
        assert body["md5_10m"] != body["md5"]

    async def test_chunks_reassemble_with_one_based_index(self):
        """index 从 1 开始且每片自带实际大小，累计偏移切出的分片拼接后等于原文。"""
        data = bytes(range(256)) * 8
        parts = [
            {"index": 1, "presigned_url": "https://cos/1", "block_size": "1000"},
            {"index": 2, "presigned_url": "https://cos/2", "block_size": "1000"},
            {"index": 3, "presigned_url": "https://cos/3", "block_size": "48"},
        ]
        http, _ = await self._upload(data, parts)

        assert [len(c) for c in http.puts] == [1000, 1000, 48]
        assert b"".join(http.puts) == data

    async def test_part_finish_uses_part_index_block_size_and_chunk_md5(self):
        data = b"x" * 100
        parts = [
            {"index": 1, "presigned_url": "https://cos/1", "block_size": "60"},
            {"index": 2, "presigned_url": "https://cos/2", "block_size": "40"},
        ]
        http, _ = await self._upload(data, parts)

        finishes = [body for path, body in http.calls if "upload_part_finish" in path]
        assert len(finishes) == 2
        assert [b["part_index"] for b in finishes] == [1, 2]
        for body, chunk in zip(finishes, [data[:60], data[60:]]):
            assert set(body) == {"upload_id", "part_index", "block_size", "md5"}
            assert body["block_size"] == str(len(chunk))
            assert body["md5"] == hashlib.md5(chunk).hexdigest()

    async def test_group_scene_uses_group_endpoints(self):
        data = b"g"
        parts = [{"index": 1, "presigned_url": "https://cos/1", "block_size": "1"}]
        http, _ = await self._upload(data, parts, scene="group", target="grp-1")

        paths = [path for path, _ in http.calls]
        assert all("/v2/groups/" in p for p in paths)
        assert any("upload_prepare" in p for p in paths)
        assert any(p.endswith("/files") for p in paths)
