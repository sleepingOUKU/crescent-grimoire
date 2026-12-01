"""QQ 渠道插件入口。

提供渠道类加载和配置 Schema。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def get_channel_class():
    """返回 QQ 渠道监听器类。

    Returns:
        QQChannelListener 类
    """
    from crescent.channels.qq.qq_channel import QQChannelListener

    return QQChannelListener


def get_config_schema() -> dict[str, Any]:
    """返回 QQ 渠道的配置 Schema (JSON Schema)。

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
        "title": "QQ 渠道配置",
        "description": "通过 QQ 官方 botpy SDK 接入 QQ",
        "properties": {
            "app_id": {
                "type": "string",
                "title": "App ID",
                "description": "QQ 机器人 App ID",
                "default": "",
            },
            "app_secret": {
                "type": "string",
                "title": "App Secret",
                "description": "QQ 机器人 App Secret",
                "default": "",
            },
        },
        "required": ["app_id", "app_secret"],
    }
