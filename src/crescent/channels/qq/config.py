"""QQ 渠道配置模型。

从 global_config.json 的 listeners.qq.config 节点读取。
"""

from __future__ import annotations

from pydantic import BaseModel


class QQConfig(BaseModel):
    """QQ 渠道配置。

    对应 global_config.json 中的:
    {
        "listeners": {
            "qq": {
                "enabled": true,   // 外层启停开关（唯一生效，由平台管理）
                "config": { ... }  // 本模型字段
            }
        }
    }
    """

    # 鉴权（必填，从 QQ 开放平台获取）
    app_id: str = ""
    app_secret: str = ""

    # 沙箱模式：True 使用沙箱 API，False 使用正式 API
    sandbox: bool = True

    # 事件订阅（Intents）
    listen_guild: bool = True  # 频道消息（@机器人）
    listen_group: bool = True  # 群聊消息（@机器人）
    listen_c2c: bool = True  # 好友（C2C）消息
    listen_dm: bool = True  # 频道私信

    # 行为参数
    data_dir: str = "data/qq"
