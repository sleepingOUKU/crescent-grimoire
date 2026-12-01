"""微信 iLink Bot API 协议数据模型。

映射自 openclaw-weixin/src/api/types.ts，使用 Pydantic v2 定义。
API 使用 JSON over HTTP；bytes 字段在 JSON 中为 base64 字符串。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# 常量枚举（与 TS 版保持一致）
# ---------------------------------------------------------------------------


class MessageType:
    """消息来源类型。"""

    NONE = 0
    USER = 1
    BOT = 2


class MessageItemType:
    """消息内容项类型。"""

    NONE = 0
    TEXT = 1
    IMAGE = 2
    VOICE = 3
    FILE = 4
    VIDEO = 5


class MessageState:
    """消息状态。"""

    NEW = 0
    GENERATING = 1
    FINISH = 2


class UploadMediaType:
    """CDN 上传媒体类型。"""

    IMAGE = 1
    VIDEO = 2
    FILE = 3
    VOICE = 4


# ---------------------------------------------------------------------------
# 公共请求元数据
# ---------------------------------------------------------------------------


class BaseInfo(BaseModel):
    """每次 CGI 请求附带的公共元数据。"""

    channel_version: str = "0.1.0"
    bot_agent: str = "Crescent"


# ---------------------------------------------------------------------------
# 消息子结构
# ---------------------------------------------------------------------------


class TextItem(BaseModel):
    """文本消息体。"""

    text: str | None = None


class CDNMedia(BaseModel):
    """CDN 媒体引用；aes_key 在 JSON 中为 base64 编码的字节。"""

    encrypt_query_param: str | None = None
    aes_key: str | None = None
    encrypt_type: int | None = None
    full_url: str | None = None


class ImageItem(BaseModel):
    """图片消息体（入站图片接收已启用；语音/文件/视频仍为 Phase 2+ 预留）。"""

    media: CDNMedia | None = None
    thumb_media: CDNMedia | None = None
    aeskey: str | None = None
    url: str | None = None
    mid_size: int | None = None
    thumb_size: int | None = None
    thumb_height: int | None = None
    thumb_width: int | None = None
    hd_size: int | None = None


class VoiceItem(BaseModel):
    """语音消息体（Phase 2+ 使用）。"""

    media: CDNMedia | None = None
    encode_type: int | None = None
    bits_per_sample: int | None = None
    sample_rate: int | None = None
    playtime: int | None = None
    text: str | None = None


class FileItem(BaseModel):
    """文件消息体（Phase 2+ 使用）。"""

    media: CDNMedia | None = None
    file_name: str | None = None
    md5: str | None = None
    len: str | None = None


class VideoItem(BaseModel):
    """视频消息体（Phase 2+ 使用）。"""

    media: CDNMedia | None = None
    video_size: int | None = None
    play_length: int | None = None
    video_md5: str | None = None
    thumb_media: CDNMedia | None = None
    thumb_size: int | None = None
    thumb_height: int | None = None
    thumb_width: int | None = None


class RefMessage(BaseModel):
    """引用消息。"""

    message_item: MessageItem | None = None
    title: str | None = None


# 注意：MessageItem 需在 RefMessage 之后用 model_rebuild() 处理前向引用，
# 但因 Pydantic v2 的 from __future__ import annotations 延迟求值，此处可直接引用。


class MessageItem(BaseModel):
    """消息内容项（多态：text/image/voice/file/video）。"""

    type: int | None = None
    create_time_ms: int | None = None
    update_time_ms: int | None = None
    is_completed: bool | None = None
    msg_id: str | None = None
    ref_msg: RefMessage | None = None
    text_item: TextItem | None = None
    image_item: ImageItem | None = None
    voice_item: VoiceItem | None = None
    file_item: FileItem | None = None
    video_item: VideoItem | None = None


# ---------------------------------------------------------------------------
# 核心消息结构
# ---------------------------------------------------------------------------


class WeixinMessage(BaseModel):
    """统一消息结构（proto: WeixinMessage）。"""

    seq: int | None = None
    message_id: int | None = None
    from_user_id: str | None = None
    to_user_id: str | None = None
    client_id: str | None = None
    create_time_ms: int | None = None
    update_time_ms: int | None = None
    delete_time_ms: int | None = None
    session_id: str | None = None
    group_id: str | None = None
    message_type: int | None = None
    message_state: int | None = None
    item_list: list[MessageItem] | None = None
    context_token: str | None = None


# ---------------------------------------------------------------------------
# API 请求 / 响应
# ---------------------------------------------------------------------------


class GetUpdatesRequest(BaseModel):
    """长轮询请求（get_updates_buf 为空串表示首次请求或重置）。"""

    get_updates_buf: str = ""
    base_info: BaseInfo = Field(default_factory=BaseInfo)


class GetUpdatesResponse(BaseModel):
    """长轮询响应。"""

    ret: int | None = None
    errcode: int | None = None
    errmsg: str | None = None
    msgs: list[WeixinMessage] | None = None
    sync_buf: str | None = None  # deprecated compat only
    get_updates_buf: str | None = None
    longpolling_timeout_ms: int | None = None


class SendMessageRequest(BaseModel):
    """发送消息请求。"""

    msg: WeixinMessage | None = None


class NotifyStartResponse(BaseModel):
    """notifyStart 响应。"""

    ret: int | None = None
    errmsg: str | None = None


class NotifyStopResponse(BaseModel):
    """notifyStop 响应。"""

    ret: int | None = None
    errmsg: str | None = None


# ---------------------------------------------------------------------------
# QR 登录相关模型
# ---------------------------------------------------------------------------


class QRCodeResponse(BaseModel):
    """获取二维码接口响应。"""

    qrcode: str
    qrcode_img_content: str


class QRStatusResponse(BaseModel):
    """二维码扫描状态轮询响应。"""

    status: str  # wait | scaned | confirmed | expired | scaned_but_redirect | need_verifycode | verify_code_blocked | binded_redirect  # noqa: E501
    bot_token: str | None = None
    ilink_bot_id: str | None = None
    baseurl: str | None = None
    ilink_user_id: str | None = None
    redirect_host: str | None = None


class ActiveLoginSession(BaseModel):
    """活跃的 QR 登录会话（内存中管理）。"""

    session_key: str
    login_id: str
    qrcode: str
    qrcode_url: str
    qrcode_link: str | None = None  # 上游原始链接（qrcode_url 为其编码后的 data URI 图片）
    started_at: float  # 毫秒时间戳
    bot_token: str | None = None
    status: str | None = None
    current_api_base_url: str | None = None
    pending_verify_code: str | None = None
    refresh_count: int = 0  # QR 刷新次数（最多 MAX_QR_REFRESH_COUNT 次）
