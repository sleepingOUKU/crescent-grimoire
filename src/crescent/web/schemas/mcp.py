"""MCP 路由的请求/响应 Pydantic 模型。"""

from __future__ import annotations

from pydantic import BaseModel


class MCPServerCreateRequest(BaseModel):
    """添加 MCP 服务器请求。"""

    name: str
    # HTTP transport
    url: str | None = None
    headers: dict[str, str] = {}
    # stdio transport
    command: str | None = None
    args: list[str] = []
    transport: str = "streamable-http"  # "streamable-http" | "stdio"
    timeout: int = 30
    env: dict[str, str] = {}
    # 单服务器启停；默认添加即启用
    enabled: bool = True


class MCPServerEnabledRequest(BaseModel):
    """单个 MCP 服务器启停请求。"""

    enabled: bool


class MCPEnabledRequest(BaseModel):
    """MCP 全局启停请求。"""

    enabled: bool
