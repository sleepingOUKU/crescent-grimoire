"""全局常量定义。"""

# 单人助手系统：全局唯一用户标识。
# 所有渠道（Web / QQ / 微信等）的消息统一归属此用户，
# 平台侧的发送者 ID 存于消息 metadata["platform_sender_id"]，仅用于回复路由。
OWNER_USER_ID: str = "default"

# 系统内置 workspace ID
GENERAL_WORKSPACE_ID: str = "general"  # 通用助手（跨端唯一会话）
CHANNEL_WORKSPACE_ID: str = "channel"  # 渠道助手（非通用 IM 渠道专属会话）

# 会话类型
SESSION_TYPE_GENERAL: str = "general"  # 通用助手会话（全局唯一）
SESSION_TYPE_REGULAR: str = "regular"  # 普通会话（Web 新建）
SESSION_TYPE_CHANNEL: str = "channel"  # 渠道专属会话

# 系统内置会话固定 ID（跨重启不变，区别于 22 位流水号的普通会话）
GENERAL_SESSION_ID: str = "general_main"  # 通用助手唯一会话


def channel_session_id(channel_type: str) -> str:
    """渠道专属会话固定 ID（按渠道名派生，跨重启不变）。

    例: channel_qq / channel_wechat。每个渠道唯一一个固定会话。
    """
    return f"channel_{channel_type}"
