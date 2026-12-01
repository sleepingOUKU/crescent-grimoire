"""微信渠道插件入口。

提供渠道类加载和配置 Schema。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def get_channel_class():
    """返回微信渠道监听器类。

    Returns:
        WeChatChannelListener 类
    """
    from crescent.channels.wechat.wechat_channel import WeChatChannelListener

    return WeChatChannelListener


def get_config_schema() -> dict[str, Any]:
    """返回微信渠道的配置 Schema (JSON Schema)。

    Returns:
        JSON Schema 字典，用于前端动态表单渲染
    """
    schema_file = Path(__file__).parent / "config_schema.json"
    if schema_file.exists():
        with open(schema_file, encoding="utf-8") as f:
            return json.load(f)

    # 回退：内联 Schema
    # 注意：启停开关由外层 listeners.{id}.enabled 统一管理，Schema 不包含 enabled
    return {
        "type": "object",
        "properties": {
            "bot_agent": {
                "type": "string",
                "title": "Bot 代理标识",
                "description": "Bot 的代理标识，用于区分多个 Bot 实例",
                "default": "Crescent",
            },
            "long_poll_timeout_ms": {
                "type": "integer",
                "title": "长轮询超时 (ms)",
                "description": "获取消息的长轮询超时时间",
                "default": 35000,
                "minimum": 10000,
                "maximum": 60000,
            },
            "max_consecutive_failures": {
                "type": "integer",
                "title": "最大连续失败次数",
                "description": "超过此次数后进入退避模式",
                "default": 3,
                "minimum": 1,
                "maximum": 10,
            },
            "backoff_delay_ms": {
                "type": "integer",
                "title": "退避延迟 (ms)",
                "description": "失败后的重试延迟",
                "default": 30000,
                "minimum": 5000,
            },
            "data_dir": {
                "type": "string",
                "title": "数据存储目录",
                "description": "账号凭据和状态文件的存储路径",
                "default": "data/wechat",
            },
        },
    }
