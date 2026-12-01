"""QQ 渠道插件实现。

通过 QQ 官方 botpy SDK 接入 QQ 机器人平台，支持频道、群聊、好友消息收发。
"""

from crescent.channels.qq.qq_channel import QQChannelListener

# 渠道插件元信息（供 ChannelLoader 读取）
__channel_name__ = "QQ"
__channel_description__ = "通过 QQ 官方 botpy SDK 接入，支持频道 @消息、群聊 @消息、好友消息收发"

__all__ = ["QQChannelListener"]
