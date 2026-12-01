"""微信渠道配置模型。

从 global_config.json 的 listeners.wechat.config 节点读取。
"""

from __future__ import annotations

from pydantic import BaseModel


class WeChatConfig(BaseModel):
    """微信渠道配置。

    对应 global_config.json 中的:
    {
        "listeners": {
            "wechat": {
                "enabled": true,   // 外层启停开关（唯一生效，由平台管理）
                "config": { ... }  // 本模型字段
            }
        }
    }
    """

    base_url: str = "https://ilinkai.weixin.qq.com"
    cdn_base_url: str = "https://novac2c.cdn.weixin.qq.com/c2c"
    route_tag: str | None = None
    bot_agent: str = "Crescent"
    ilink_app_id: str = "bot"
    client_version: str = "2.4.3"
    long_poll_timeout_ms: int = 35_000
    max_consecutive_failures: int = 3
    backoff_delay_ms: int = 30_000
    retry_delay_ms: int = 2_000
    data_dir: str = "data/wechat"
