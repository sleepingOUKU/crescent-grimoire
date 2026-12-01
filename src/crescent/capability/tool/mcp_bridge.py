"""MCP Tool Bridge — maps MCP server tools to internal BaseTool instances.

Each MCP tool is wrapped as an MCPToolAdapter that delegates execute()
calls to the MCP client, which forwards them to the remote MCP server.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from crescent.capability.extension.mcp_client import MCP_ERROR_MARK
from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.models.tool import ToolCallResult, ToolMeta

if TYPE_CHECKING:
    from crescent.capability.extension.mcp_client import MCPClient, MCPToolSchema

logger = logging.getLogger(__name__)

#: MCP 适配器在注册表中的来源标记。工具披露层（ToolFilter）据此把 MCP 工具
#: 从 LLM 可见集合中剔除；热更新层（sync_mcp_tools）据此精确注销。
MCP_TOOL_SOURCE = "mcp"


class MCPToolAdapter(BaseTool):
    """Adapter that wraps an MCP server tool as a BaseTool.

    The tool name is prefixed with "mcp_{server_name}_" to avoid conflicts
    with built-in tools.
    """

    def __init__(self, schema: MCPToolSchema, mcp_client: MCPClient) -> None:
        """Initialize the adapter.

        Args:
            schema: The MCP tool schema (server_name, tool_name, description, input_schema).
            mcp_client: Reference to the MCP client for making calls.
        """
        self._schema = schema
        self._mcp_client = mcp_client
        self._prefixed_name = f"mcp_{schema.server_name}_{schema.tool_name}"

    @property
    def meta(self) -> ToolMeta:
        # Convert MCP input schema to our ToolMeta format
        param_schema = self._schema.input_schema or {}

        return ToolMeta(
            name=self._prefixed_name,
            description=f"[MCP:{self._schema.server_name}] {self._schema.description}",
            category="mcp",
            keywords=["mcp", self._schema.server_name, self._schema.tool_name],
            param_schema=param_schema,
            is_core=False,  # MCP tools are not core (dynamically loaded)
            source=MCP_TOOL_SOURCE,
            enabled=True,
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        """Execute the MCP tool by forwarding to the MCP client.

        成功/失败的唯一判据是文本前缀 ``[MCP Error]``（MCPClient 的**所有**失败分支
        都带此前缀，见 mcp_client._as_mcp_error）——不再解析文本内容，避免"失败被
        当成成功、结果是一段错误文本"。
        """
        try:
            result = await self._mcp_client.call_tool(self._prefixed_name, params)

            if result.startswith(MCP_ERROR_MARK):
                return ToolCallResult(
                    success=False,
                    error=result,
                )

            return ToolCallResult(
                success=True,
                result=result,
            )

        except Exception as e:
            logger.error("MCP tool execution failed: %s: %s", self._prefixed_name, e)
            return ToolCallResult(
                success=False,
                error=f"MCP tool execution failed: {e}",
            )


def create_mcp_tool_adapters(
    schemas: list[MCPToolSchema],
    mcp_client: MCPClient,
) -> list[MCPToolAdapter]:
    """Create adapter instances for a list of MCP tool schemas.

    Args:
        schemas: List of MCP tool schemas from the client.
        mcp_client: The MCP client instance.

    Returns:
        List of MCPToolAdapter instances ready for registration.
    """
    adapters: list[MCPToolAdapter] = []
    for schema in schemas:
        adapter = MCPToolAdapter(schema, mcp_client)
        adapters.append(adapter)
        logger.debug("Created MCP tool adapter: %s", adapter.name)
    return adapters


def sync_mcp_tools(tool_manager: Any, mcp_client: MCPClient) -> int:
    """把 ToolManager 中的 MCP 工具与 mcp_client 当前工具集对齐。

    先注销全部 MCP 适配器（按 ``source="mcp"``，不是 ``mcp_`` 前缀——元工具
    ``mcp_servers`` / ``mcp_tools`` / ``mcp_call`` 是常驻 builtin，前缀匹配会把
    它们一起删掉），再依据 client 的最新 schema 重建。用于热重连：已下线 server
    的工具会被清除，重连 server 的工具名/schema 会被刷新。

    注意：MCP 工具注册后**不进入 LLM 的工具披露集合**（ToolFilter 按 source 剔除），
    LLM 只能通过 ``mcp_call`` 元工具调用；注册仍必要——它是 mcp_call 的路由目标，
    也是权限级别门控（``is_tool_allowed``）判定所依赖的载体。

    Args:
        tool_manager: 具备 ``unregister_tools_by_source`` / ``register_tool`` 的工具管理器。
        mcp_client: 已完成连接的 MCP 客户端。

    Returns:
        重建后注册的 MCP 工具数量。
    """
    removed = tool_manager.unregister_tools_by_source(MCP_TOOL_SOURCE)
    adapters = create_mcp_tool_adapters(mcp_client.list_tools(), mcp_client)
    for adapter in adapters:
        tool_manager.register_tool(adapter)
    logger.info("MCP 工具同步完成: 移除 %d 个, 注册 %d 个", removed, len(adapters))
    return len(adapters)
