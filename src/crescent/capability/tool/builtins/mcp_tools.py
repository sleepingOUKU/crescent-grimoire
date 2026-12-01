"""MCP 元工具 — 把运行期可变的 MCP 工具集合从「披露」转为「查询 + 调用」。

三个常驻 core 工具（`mcp_servers` / `mcp_tools` / `mcp_call`）是 MCP 能力对 LLM
的唯一出口。MCP 适配器照常注册、照常可执行，但被 ``ToolFilter`` 挡在一切 LLM
可见集合之外（见 tool_filter._is_disclosable）：

- provider 把 API ``tools`` 渲染在 prompt 最前部，MCP 工具集合随服务器启停/重连
  运行期变化，留在 tools 段会让 system 与全部会话历史随之 cache miss；
- 元工具是 builtin 常驻工具，tools 段与 MCP 规模、MCP 任何运行期操作彻底解耦；
- MCP 的 schema 改由 ``mcp_tools`` 按需在**消息历史**中提供，一旦查过就在上下文
  里（后续调用无需再查），随上下文压缩自然回收。

三个工具的分工：
- ``mcp_servers``：有哪些服务器、是否启用/已连接；
- ``mcp_tools``：某服务器的全部方法 → 每个方法给出「调用类型 + 调用参数」；
- ``mcp_call``：按「调用类型 + 调用参数」路由到注册表中的 MCP 适配器执行。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.capability.tool.mcp_bridge import MCP_TOOL_SOURCE
from crescent.models.tool import ToolCallResult, ToolMeta

logger = logging.getLogger(__name__)

#: mcp_tools 单次输出上限（字符）。取值约束来自工具结果下游两道闸门：
#: 单轮单调用渲染预算 ``tool_result_max_chars``（默认 8000，多调用按条均摊）
#: 与 blob 化阈值（默认 10000 字符）。留出余量避免被头尾截断切碎结构化列表；
#: 超出部分退化为「仅名称」清单，并提示用 method 参数单独查询。
_MAX_LIST_CHARS = 6000

#: 留给「其余 N 个方法未展开」尾注的字符预留（按最大条目数反推，避免尾注把总量顶超上限）
_TRAILER_RESERVE = 600

#: 类型描述递归深度上限（防嵌套 object schema 展开失控）
_MAX_TYPE_DEPTH = 2


def _describe_type(schema: Any, depth: int = 0) -> str:
    """把 JSON Schema 片段压成一行紧凑类型描述。

    LLM 只需要知道「参数名 / 类型 / 是否必填 / 形如哪些取值」，原始 JSON Schema
    里的 title/$schema/$defs/anyOf 等篇幅对它没有增量信息，反而撑大上下文。
    """
    if not isinstance(schema, dict):
        return "any"

    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return "enum(" + "|".join(str(v) for v in enum[:12]) + ")"

    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        types = [t for t in raw_type if t != "null"]
        raw_type = types[0] if types else "any"

    if raw_type == "array":
        return f"array[{_describe_type(schema.get('items'), depth + 1)}]"

    if raw_type == "object" or (raw_type is None and isinstance(schema.get("properties"), dict)):
        props = schema.get("properties")
        if not isinstance(props, dict) or not props:
            return "object"
        if depth >= _MAX_TYPE_DEPTH:
            return f"object({len(props)} 个字段)"
        inner = ", ".join(
            f"{name}: {_describe_type(sub, depth + 1)}" for name, sub in list(props.items())[:12]
        )
        return f"object{{{inner}}}"

    return str(raw_type) if raw_type else "any"


def _render_params(param_schema: Any) -> str:
    """渲染「调用参数」一行：``repo (string, 必填), state (enum(open|closed), 可选)``。"""
    if not isinstance(param_schema, dict):
        return "（无参数）"
    props = param_schema.get("properties")
    if not isinstance(props, dict) or not props:
        return "（无参数）"
    required = set(param_schema.get("required") or [])
    parts: list[str] = []
    for name, sub in props.items():
        mark = "必填" if name in required else "可选"
        parts.append(f"{name} ({_describe_type(sub)}, {mark})")
    return ", ".join(parts)


def _render_method(server: str, tool_name: str, description: str, param_schema: Any) -> str:
    """渲染单个方法的「调用类型 / 调用参数 / 说明」三行块。"""
    lines = [
        f"调用类型: mcp_{server}_{tool_name}",
        f"调用参数: {_render_params(param_schema)}",
    ]
    if description:
        lines.append(f"说明: {description}")
    return "\n".join(lines)


def _as_dict(value: Any) -> dict | None:
    """宽松解析 args：容忍模型把对象二次编码成 JSON 字符串。"""
    if value is None or value == "":
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


async def _workspace_blocked_names(ctx: ToolContext) -> set[str]:
    """当前工作区的工具黑名单（tool_bindings）。

    执行层（ToolManager）对工作区黑名单没有兜底，只有披露层剔除；MCP 工具退出
    披露层后仅剩 mcp_call 这一条入口，故必须在这里显式拒绝，否则黑名单会被绕过。
    """
    workspace_id = str(ctx.extras.get("workspace_id") or "")
    storage = ctx.storage_manager
    if not workspace_id or storage is None:
        return set()
    try:
        ws_config = await storage.get_workspace(workspace_id)
    except Exception as e:
        logger.debug("[MCP] 读取工作区配置失败，跳过黑名单检查: %s", e)
        return set()
    if not isinstance(ws_config, dict):
        return set()
    return set(ws_config.get("tool_bindings") or [])


def _mcp_client_of(ctx: ToolContext) -> Any:
    return ctx.extras.get("mcp_client")


class MCPServersTool(BaseTool):
    """列出已配置的 MCP 服务器及其启用/连接状态。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="mcp_servers",
            description=(
                "列出本机已配置的 MCP 服务器及其状态（是否启用、是否已连接、方法数量）。"
                "这是使用 MCP 能力的第一步：先用本工具确定服务器名称，"
                "再用 mcp_tools(server=...) 查看该服务器的全部方法，最后用 mcp_call 调用。"
                "已停用的服务器会标注「已停用」，其方法不可调用。"
            ),
            category="mcp",
            keywords=["mcp", "服务器", "server", "工具", "tool"],
            param_schema={"type": "object", "properties": {}},
            is_core=True,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        client = _mcp_client_of(ctx)
        if client is None:
            return ToolCallResult(success=False, error="MCP 客户端未初始化，无法列出服务器")
        if not client.enabled:
            return ToolCallResult(
                success=False, error="MCP 功能未启用（config.mcp.enabled=false），无可用服务器"
            )

        states = client.list_servers_state()
        if not states:
            return ToolCallResult(
                success=False, error="尚未配置任何 MCP 服务器（config.mcp.servers 为空）"
            )

        lines = [f"MCP 服务器（共 {len(states)} 个）："]
        for st in states:
            if not st["enabled"]:
                status = "已停用，不可调用"
            elif st["connected"]:
                status = "已连接"
            else:
                status = "已启用但未连接（连接失败或尚未初始化）"
            lines.append(
                f"- {st['name']}：{status}，{st['tool_count']} 个方法（{st['transport']}）"
            )
        lines.append("")
        lines.append("下一步：用 mcp_tools(server=<服务器名>) 查看该服务器的全部方法。")
        return ToolCallResult(success=True, result="\n".join(lines))


class MCPToolsTool(BaseTool):
    """查询某个 MCP 服务器的全部方法（调用类型 + 调用参数）。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="mcp_tools",
            description=(
                "查看指定 MCP 服务器的全部方法，每个方法给出「调用类型」（传给 mcp_call 的"
                "call_type）与「调用参数」（该方法的参数名/类型/是否必填）。"
                "返回结果会留在上下文中，后续调用同一服务器的 MCP 方法无需重复查询。"
                "方法很多时可传 method 只看单个方法的详细参数。"
            ),
            category="mcp",
            keywords=["mcp", "方法", "列表", "method", "tool", "查询"],
            param_schema={
                "type": "object",
                "properties": {
                    "server": {
                        "type": "string",
                        "description": "MCP 服务器名称（mcp_servers 返回的名称）",
                    },
                    "method": {
                        "type": "string",
                        "description": (
                            "可选：只看该方法的详细参数（方法名，或方法名前的调用类型全称）"
                        ),
                    },
                },
                "required": ["server"],
            },
            is_core=True,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        client = _mcp_client_of(ctx)
        if client is None:
            return ToolCallResult(success=False, error="MCP 客户端未初始化，无法查询方法")
        if not client.enabled:
            return ToolCallResult(
                success=False, error="MCP 功能未启用（config.mcp.enabled=false），无可用方法"
            )

        server = str(params.get("server") or "").strip()
        method = str(params.get("method") or "").strip()

        if not server:
            names = [st["name"] for st in client.list_servers_state()]
            return ToolCallResult(
                success=False,
                error=f"缺少 server 参数。可用服务器：{', '.join(names) or '（无）'}",
            )

        enabled = client.get_server_enabled(server)
        if enabled is None:
            names = [st["name"] for st in client.list_servers_state()]
            return ToolCallResult(
                success=False,
                error=f"MCP 服务器 '{server}' 不存在。可用服务器：{', '.join(names) or '（无）'}",
            )
        if not enabled:
            return ToolCallResult(
                success=False,
                error=(
                    f"MCP 服务器 '{server}' 已被停用，其方法当前不可用；"
                    "如需使用请先在能力页启用该服务器。"
                ),
            )
        if not client.is_connected(server) and not await client.try_reconnect(server):
            return ToolCallResult(
                success=False,
                error=f"MCP 服务器 '{server}' 未连接（连接失败或尚未初始化），无法查询方法。",
            )

        schemas = [s for s in client.list_tools() if s.server_name == server]
        if not schemas:
            return ToolCallResult(
                success=False, error=f"MCP 服务器 '{server}' 当前没有可用方法。"
            )

        if method:
            target = method if method.startswith("mcp_") else f"mcp_{server}_{method}"
            schemas = [s for s in schemas if f"mcp_{server}_{s.tool_name}" == target]
            if not schemas:
                names = ", ".join(
                    s.tool_name for s in client.list_tools() if s.server_name == server
                )
                return ToolCallResult(
                    success=False,
                    error=f"服务器 '{server}' 上没有方法 '{method}'。可用方法：{names}",
                )

        blocked = await _workspace_blocked_names(ctx)
        header = (
            f"MCP 服务器 {server}：共 {len(schemas)} 个方法。"
            "用 mcp_call(call_type=<调用类型>, args=<调用参数>) 调用。"
        )
        blocks: list[str] = []
        omitted: list[Any] = []
        used = 0
        block_budget = _MAX_LIST_CHARS - len(header) - _TRAILER_RESERVE
        for idx, schema in enumerate(schemas):
            block = _render_method(
                server, schema.tool_name, schema.description, schema.input_schema
            )
            call_type = f"mcp_{server}_{schema.tool_name}"
            if call_type in blocked:
                block += "\n状态: 在此工作区不可用（已被工作区工具绑定屏蔽）"
            if used + len(block) + 2 > block_budget:
                omitted = schemas[idx:]
                break
            blocks.append(block)
            used += len(block) + 2

        parts = [header, ""]
        parts.extend(blocks)
        if omitted:
            # 未展开的方法退化为「仅名称」：名称足以调用，参数可再用 method 单独查
            lead = (
                f"（其余 {len(omitted)} 个方法因长度限制未展开参数，"
                f"可用 mcp_tools(server={server}, method=<方法名>) 单独查看）："
            )
            room = _MAX_LIST_CHARS - len(header) - used - len(lead) - 4
            names: list[str] = []
            names_len = 0
            for schema in omitted:
                name = f"mcp_{server}_{schema.tool_name}"
                if names_len + len(name) + 2 > room:
                    break
                names.append(name)
                names_len += len(name) + 2
            rest = len(omitted) - len(names)
            lead += ", ".join(names) + (f" …（另 {rest} 个略）" if rest else "")
            parts.extend(["", lead])
        return ToolCallResult(success=True, result="\n".join(parts))


class MCPCallTool(BaseTool):
    """按「调用类型 + 调用参数」执行 MCP 方法。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="mcp_call",
            description=(
                "调用某个 MCP 方法。call_type 取 mcp_tools 返回的「调用类型」原文"
                "（形如 mcp_github_create_issue），args 对应该方法的「调用参数」；"
                "该方法无需参数时省略 args。"
                "若不确定调用类型或参数名，先用 mcp_tools 查询。"
            ),
            category="mcp",
            keywords=["mcp", "调用", "call", "执行"],
            param_schema={
                "type": "object",
                "properties": {
                    "call_type": {
                        "type": "string",
                        "description": (
                            "调用类型：mcp_tools 返回的方法全名，"
                            "例如 mcp_github_create_issue"
                        ),
                    },
                    "args": {
                        "type": "object",
                        "additionalProperties": True,
                        "description": "调用参数：键为 mcp_tools 返回的参数名，无参时省略",
                    },
                },
                "required": ["call_type"],
            },
            is_core=True,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        call_type = str(params.get("call_type") or "").strip()
        if not call_type:
            return ToolCallResult(
                success=False,
                error="缺少 call_type 参数，请用 mcp_tools 查询后传入「调用类型」全名。",
            )

        args = _as_dict(params.get("args"))
        if args is None:
            return ToolCallResult(
                success=False,
                error="args 必须是对象（键为参数名）；若方法无参数请省略 args。",
            )

        client = _mcp_client_of(ctx)
        if client is None:
            return ToolCallResult(success=False, error="MCP 客户端未初始化，无法调用")
        if not client.enabled:
            return ToolCallResult(
                success=False, error="MCP 功能未启用（config.mcp.enabled=false），无法调用"
            )

        # 调用类型 → server：可用性判定与报错定位都依赖它
        server = client.resolve_server(call_type)
        if server is None:
            if ctx.extras.get("tool_manager") is not None:
                existing = ctx.extras["tool_manager"].get_registry().get(call_type)
                if existing is not None and existing.meta.source != MCP_TOOL_SOURCE:
                    return ToolCallResult(
                        success=False,
                        error=f"call_type 必须是 MCP 方法（来自 mcp_tools），'{call_type}' 不是。",
                    )
            return ToolCallResult(
                success=False,
                error=(
                    f"未知的调用类型 '{call_type}'。"
                    "请先用 mcp_servers 找到服务器，再用 mcp_tools 取得准确的调用类型。"
                ),
            )

        # server 启停/连接状态（停用后适配器已从注册表移除，必须在此给出明确原因）
        enabled = client.get_server_enabled(server)
        if enabled is None:
            return ToolCallResult(
                success=False,
                error=f"MCP 服务器 '{server}' 已从配置中移除，调用类型 '{call_type}' 不再可用。",
            )
        if not enabled:
            return ToolCallResult(
                success=False,
                error=(
                    f"MCP 服务器 '{server}' 已被停用，无法调用 '{call_type}'；"
                    "如需使用请先在能力页启用该服务器。"
                ),
            )
        if not client.is_connected(server) and not await client.try_reconnect(server):
            return ToolCallResult(
                success=False,
                error=f"MCP 服务器 '{server}' 未连接（连接失败或尚未初始化），无法调用。",
            )

        blocked = await _workspace_blocked_names(ctx)
        if call_type in blocked:
            return ToolCallResult(
                success=False,
                error=f"MCP 方法 '{call_type}' 在当前工作区被屏蔽（工作区工具绑定），禁止调用。",
            )

        tool_manager = ctx.extras.get("tool_manager")
        if tool_manager is None:
            return ToolCallResult(success=False, error="工具管理器不可用，无法路由 MCP 调用")
        tool = tool_manager.get_registry().get(call_type)
        if tool is None or tool.meta.source != MCP_TOOL_SOURCE:
            return ToolCallResult(
                success=False,
                error=(
                    f"MCP 方法 '{call_type}' 当前未注册（服务器重连中或工具集已变化）；"
                    "请用 mcp_tools 重新查询后再调用。"
                ),
            )

        # 渠道门控：MCP 适配器默认全渠道，此处为前向兼容（若将来给适配器加渠道标签）
        task_metadata = ctx.extras.get("task_metadata") or {}
        channel = str(task_metadata.get("source") or "")
        if call_type in tool_manager.get_channel_unsupported_names(channel):
            return ToolCallResult(
                success=False,
                error=f"MCP 方法 '{call_type}' 不支持当前渠道（{channel or '未知'}），无法调用。",
            )

        # 复用既有执行链（权限级别门控 → 危险规则 → 审批 → 执行 → Blob 化 → 事件流），
        # 与 MCP 工具此前被直接调用时的行为完全一致；目标必须是 MCP 适配器（上面已校验），
        # 故不存在经本工具路由到任意内置工具的通路。
        return await tool_manager.execute(
            call_type,
            args,
            str(ctx.extras.get("task_id") or ""),
            task_metadata=task_metadata,
            session_id=str(ctx.extras.get("task_session_id") or ""),
        )
