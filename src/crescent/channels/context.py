"""ChannelContext — 渠道共享服务上下文。

所有渠道实例均可通过 context 访问平台级共享服务，
无需 main.py 对特定渠道做单独注入。

设计文档: 渠道统一架构重构 §1
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from crescent.core.config_manager import ConfigManager
    from crescent.core.event_bus import EventBus
    from crescent.storage.image_storage import ImageStorage


@dataclass
class ChannelContext:
    """渠道共享服务上下文 — 所有渠道实例均可访问。

    职责:
        - 提供 config_manager: 渠道可读写全局配置（如微信登录成功后写 enabled=true）
        - 提供 event_bus: 渠道可发布/订阅平台事件
        - 提供 data_dir: 统一的数据存储根目录
        - 提供 image_storage: 入站图片统一下载落盘（QQ/微信等渠道复用）

    使用方式:
        class MyChannelListener(ChannelListener):
            async def _on_login_success(self):
                if self.context:
                    self.context.config_manager.set("listeners.my_channel.enabled", True)
                    self.context.config_manager.save()
    """

    config_manager: ConfigManager
    event_bus: EventBus
    data_dir: str = "data"
    image_storage: ImageStorage | None = None
