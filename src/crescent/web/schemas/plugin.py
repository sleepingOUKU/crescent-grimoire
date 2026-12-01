"""插件路由的请求/响应 Pydantic 模型。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class PluginUpdateRequest(BaseModel):
    """更新插件配置请求。"""

    enabled: bool | None = None
    config: dict[str, Any] | None = None


class PluginLoadRequest(BaseModel):
    """运行时加载插件请求。

    - name: 插件 ID/名称（在插件搜索目录中查找，如 "debug_logger"）
    - path: 插件文件夹路径（如 "data/plugins/my_plugin"，可不预先位于搜索目录）
    - source: 来源标签覆盖（builtin/user/plugin），默认按 path 加载记为 user
    """

    name: str | None = None
    path: str | None = None
    source: str | None = None
