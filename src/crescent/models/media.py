"""IM 渠道出站文件发送契约。

设计文档: docs/其他文档/IM渠道文件发送设计.md

三层分工:
    send_file 工具（核心层，渠道无关）
    → ChannelService.send_file（统一路由）
    → ChannelListener.send_file（各渠道多态实现）

新渠道扩展只需重写 send_file / file_capabilities 两个方法，
核心层零改动；未实现的渠道继承基类默认（UNSUPPORTED_CHANNEL）。
"""

from __future__ import annotations

import mimetypes
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path


class OutboundMediaType(StrEnum):
    """出站媒体归类（渠道无关），各渠道内部再映射为平台私有类型。"""

    IMAGE = "image"
    VIDEO = "video"
    AUDIO = "audio"
    FILE = "file"


class SendFileErrorCode:
    """send_file 错误码（4.3 节），全渠道复用同一语义，agent 降级逻辑同构。"""

    NO_CHANNEL_CONTEXT = "NO_CHANNEL_CONTEXT"  # 任务无 IM 渠道来源（Web/定时）
    UNSUPPORTED_CHANNEL = "UNSUPPORTED_CHANNEL"  # 渠道不支持发文件/前置未满足
    UNSUPPORTED_TYPE = "UNSUPPORTED_TYPE"  # 渠道不支持该媒体类型
    VALIDATION_FAILED = "VALIDATION_FAILED"  # 路径越权/不存在/超尺寸
    UPLOAD_FAILED = "UPLOAD_FAILED"  # CDN/URL 上传失败
    SEND_FAILED = "SEND_FAILED"  # 上传成功但消息发送失败


@dataclass
class FileSpec:
    """待发送文件描述。media_type 由 mime 推导（见 file_spec_from_path）。"""

    path: Path
    filename: str
    mime: str
    media_type: OutboundMediaType
    size: int
    caption: str = ""  # 随附文本，渠道自行决定携带方式


@dataclass
class FileTarget:
    """发送目标。metadata 原样透传渠道 channel_metadata，渠道自取所需键。"""

    channel_type: str
    user_id: str
    account_id: str | None
    metadata: dict = field(default_factory=dict)


@dataclass
class SendFileResult:
    """渠道发送结果（结构化），失败时 fallback_hint 供 agent 降级表达。"""

    success: bool
    message_id: str = ""
    error: str = ""
    error_code: str = ""
    fallback_hint: str = ""


@dataclass
class FileCapabilities:
    """渠道文件发送能力声明，供工具预检（避免无谓上传）。"""

    supported_media_types: set[OutboundMediaType] = field(default_factory=set)
    max_bytes: int = 0
    note: str = ""  # 能力说明（如 "仅 png/jpg"），随错误回流给 agent


def file_spec_from_path(path: Path | str, caption: str = "") -> FileSpec:
    """从本地路径构造 FileSpec：mime 推导 + 媒体归类 + 大小读取。

    集中一处实现，工具入参校验与新渠道预检复用（不在工具内私有化）。

    Raises:
        FileNotFoundError: 路径不存在或不是文件
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"文件不存在: {path}")
    mime = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
    if mime.startswith("image/"):
        media_type = OutboundMediaType.IMAGE
    elif mime.startswith("video/"):
        media_type = OutboundMediaType.VIDEO
    elif mime.startswith("audio/"):
        media_type = OutboundMediaType.AUDIO
    else:
        media_type = OutboundMediaType.FILE
    return FileSpec(
        path=p,
        filename=p.name,
        mime=mime,
        media_type=media_type,
        size=p.stat().st_size,
        caption=caption,
    )
