"""微信渠道监听器实现。

通过 iLink Bot API 长轮询收发微信消息，支持 QR 码 Web 页面登录。
"""

from crescent.channels.wechat.wechat_channel import WeChatChannelListener

# 渠道插件元信息（供 ChannelLoader 读取）
__channel_name__ = "微信"
__channel_description__ = "通过 iLink Bot API 接入微信，支持 QR 码登录和长轮询消息收发"

__all__ = ["WeChatChannelListener"]
