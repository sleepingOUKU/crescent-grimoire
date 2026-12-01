"""MCP 服务管理路由。

MCP (Model Context Protocol) 服务器的配置、状态查看与管理。

GET    /api/mcp/status                    — 获取 MCP 整体状态与服务器列表
PUT    /api/mcp/enabled                   — MCP 全局启停（写 config.mcp.enabled 并热应用）
POST   /api/mcp/servers                   — 添加 MCP 服务器
GET    /api/mcp/servers/{name}            — 获取指定服务器的完整配置（编辑用）
PUT    /api/mcp/servers/{name}            — 更新 MCP 服务器（支持改名）
DELETE /api/mcp/servers/{name}            — 删除 MCP 服务器
POST   /api/mcp/servers/{name}/enabled    — 启用/停用单个 MCP 服务器（热应用）
POST   /api/mcp/servers/test              — 测试一份服务器配置（不落盘）
POST   /api/mcp/servers/{name}/test       — 测试已保存的 MCP 服务器
POST   /api/mcp/servers/{name}/reconnect  — 热重连单个 MCP 服务器并同步工具
POST   /api/mcp/reload                    — 重读配置并热重载全部 MCP 服务器
GET    /api/mcp/servers/{name}/tools      — 获取指定服务器的工具列表

设计文档: docs/设计文档/能力层_技能工具与插件.md §2A
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException

from crescent.web.dependencies import AppDependencies, get_deps
from crescent.web.schemas.mcp import (
    MCPEnabledRequest,
    MCPServerCreateRequest,
    MCPServerEnabledRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/mcp", tags=["mcp"])


# ── 内部辅助 ───────────────────────────────────────────────────────────────────


def _validate_transport(body: MCPServerCreateRequest) -> None:
    """校验传输方式与必填参数是否匹配。"""
    if body.transport == "stdio" and not body.command:
        raise HTTPException(status_code=400, detail="stdio 传输方式需要提供 command 字段")
    if body.transport == "streamable-http" and not body.url:
        raise HTTPException(status_code=400, detail="streamable-http 传输方式需要提供 url 字段")


def _build_server_cfg(body: MCPServerCreateRequest) -> dict:
    """由请求体构造持久化的服务器配置字典（只保留有效字段）。"""
    server_cfg: dict = {
        "transport": body.transport,
        "timeout": body.timeout,
        "enabled": body.enabled,
    }
    if body.url:
        server_cfg["url"] = body.url
    if body.headers:
        server_cfg["headers"] = body.headers
    if body.command:
        server_cfg["command"] = body.command
    if body.args:
        server_cfg["args"] = body.args
    if body.env:
        server_cfg["env"] = body.env
    return server_cfg


def _describe_tools(server_name: str, schemas) -> list[dict]:
    """把 MCPToolSchema 列表转成前端需要的字典。"""
    return [
        {
            "name": t.tool_name,
            "prefixed_name": f"mcp_{server_name}_{t.tool_name}",
            "description": t.description,
            "input_schema": t.input_schema,
        }
        for t in schemas
    ]


async def _probe_server(name: str, cfg: dict) -> dict:
    """临时连接一个 MCP 服务器并发现工具，不落盘。

    复用 MCPClient 的完整传输逻辑（含 ${ENV_VAR} 解析）；无论成功失败，
    都会在 finally 中 shutdown，避免 stdio 子进程 / HTTP 连接泄漏。
    """
    from crescent.capability.extension.mcp_client import MCPClient

    client = MCPClient({"enabled": True, "servers": {name: cfg}})
    try:
        tools = await client.initialize()
        connected = name in client.get_sessions()
        return {
            "ok": connected,
            "connected": connected,
            "tool_count": len(tools),
            "tools": _describe_tools(name, tools),
            "error": None if connected else "连接失败或未发现工具（详见服务端日志）",
        }
    except Exception as e:  # noqa: BLE001 — 对外统一返回错误文本
        logger.warning("MCP 服务器测试失败: %s: %s", name, e)
        return {
            "ok": False,
            "connected": False,
            "tool_count": 0,
            "tools": [],
            "error": str(e),
        }
    finally:
        try:
            await client.shutdown()
        except Exception as e:  # noqa: BLE001
            logger.debug("测试后关闭 MCP client 失败: %s", e)


def _get_servers(config_mgr) -> dict:
    """读取 config 中的 servers 字典（始终返回可变引用来源）。"""
    mcp_config = config_mgr.get("mcp", {}) or {}
    return mcp_config, mcp_config.get("servers", {}) or {}


async def _apply_mcp_config(deps: AppDependencies, *, reconnect: str | None = None,
                            disconnect: str | None = None) -> dict:
    """把最新配置热应用到运行中的 MCP client，并同步 ToolManager 中的工具。

    Args:
        reconnect: 指定则只重连该 server；否则整体 reload。
        disconnect: 指定则只断开该 server（启停切换用），优先于 reconnect。

    Returns:
        热应用结果摘要（applied / connected_servers / tool_count / ...）。
    """
    from crescent.capability.tool.mcp_bridge import sync_mcp_tools

    mcp_client = deps.get("mcp_client")
    if mcp_client is None:
        return {"applied": False, "reason": "MCP client 未初始化"}

    mcp_client.update_config(deps.config_manager.get("mcp", {}) or {})
    if disconnect:
        await mcp_client.disconnect_server(disconnect)
    elif reconnect:
        await mcp_client.connect_server(reconnect)
    else:
        await mcp_client.reload()

    tool_manager = deps.get("tool_manager")
    if tool_manager is not None:
        sync_mcp_tools(tool_manager, mcp_client)

    connected = list(mcp_client.get_sessions())
    return {
        "applied": True,
        "initialized": mcp_client.is_initialized,
        "connected_servers": connected,
        "tool_count": len(mcp_client.list_tools()),
    }


# ── 路由 ───────────────────────────────────────────────────────────────────────


@router.get("/status", summary="获取 MCP 整体状态")
async def get_mcp_status(
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """返回 MCP 启用状态、所有已配置服务器及其连接状态与工具列表。"""
    config_mgr = deps.config_manager
    mcp_config = config_mgr.get("mcp", {}) or {}
    enabled = mcp_config.get("enabled", False)
    servers_config = mcp_config.get("servers", {})

    mcp_client = deps.get("mcp_client")

    servers = []
    for name, cfg in servers_config.items():
        if not isinstance(cfg, dict):
            continue
        transport = cfg.get("transport", "stdio" if cfg.get("command") else "streamable-http")
        server_info: dict = {
            "name": name,
            "transport": transport,
            "url": cfg.get("url"),
            "command": cfg.get("command"),
            "args": cfg.get("args", []),
            "timeout": cfg.get("timeout", 30),
            "enabled": cfg.get("enabled", True),
            "connected": False,
            "tools": [],
        }
        # 从 mcp_client 获取实际连接状态和工具
        if mcp_client and mcp_client.is_initialized:
            server_info["connected"] = name in mcp_client.get_sessions()
            server_info["tools"] = _describe_tools(
                name,
                [t for t in mcp_client.list_tools() if t.server_name == name],
            )
        servers.append(server_info)

    total_tools = sum(len(s["tools"]) for s in servers)

    return {
        "enabled": enabled,
        "initialized": mcp_client.is_initialized if mcp_client else False,
        "server_count": len(servers),
        "total_tools": total_tools,
        "servers": servers,
    }


@router.get("/servers/{name}", summary="获取 MCP 服务器完整配置")
async def get_mcp_server(
    name: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """返回单个服务器的完整配置（含 headers/env），供编辑表单回填。"""
    _, servers = _get_servers(deps.config_manager)

    cfg = servers.get(name)
    if not isinstance(cfg, dict):
        raise HTTPException(status_code=404, detail=f"MCP 服务器 '{name}' 不存在")

    transport = cfg.get("transport", "stdio" if cfg.get("command") else "streamable-http")
    return {
        "name": name,
        "transport": transport,
        "url": cfg.get("url"),
        "headers": cfg.get("headers", {}),
        "command": cfg.get("command"),
        "args": cfg.get("args", []),
        "env": cfg.get("env", {}),
        "timeout": cfg.get("timeout", 30),
        "enabled": cfg.get("enabled", True),
    }


@router.post("/servers", summary="添加 MCP 服务器")
async def add_mcp_server(
    body: MCPServerCreateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """添加一个新的 MCP 服务器配置并持久化。"""
    config_mgr = deps.config_manager
    mcp_config, servers = _get_servers(config_mgr)

    if body.name in servers:
        raise HTTPException(status_code=409, detail=f"MCP 服务器 '{body.name}' 已存在")

    _validate_transport(body)

    servers[body.name] = _build_server_cfg(body)
    mcp_config["servers"] = servers
    # 添加服务器即视为要启用；否则 reload 会把它当作未启用而不连接
    mcp_config["enabled"] = True
    config_mgr.set("mcp", mcp_config)
    config_mgr.save()

    logger.info("添加 MCP 服务器: %s (transport=%s)", body.name, body.transport)
    return {"name": body.name, "message": "MCP 服务器已添加（调用 /reload 或 /reconnect 生效）"}


@router.put("/servers/{name}", summary="更新 MCP 服务器")
async def update_mcp_server(
    name: str,
    body: MCPServerCreateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """更新指定 MCP 服务器的配置，支持通过 body.name 改名。"""
    config_mgr = deps.config_manager
    mcp_config, servers = _get_servers(config_mgr)

    if not isinstance(servers.get(name), dict):
        raise HTTPException(status_code=404, detail=f"MCP 服务器 '{name}' 不存在")

    new_name = (body.name or "").strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="服务器名称不能为空")

    _validate_transport(body)

    if new_name != name and new_name in servers:
        raise HTTPException(status_code=409, detail=f"MCP 服务器 '{new_name}' 已存在")

    if new_name != name:
        del servers[name]
    servers[new_name] = _build_server_cfg(body)

    mcp_config["servers"] = servers
    config_mgr.set("mcp", mcp_config)
    config_mgr.save()

    logger.info("更新 MCP 服务器: %s -> %s (transport=%s)", name, new_name, body.transport)
    return {"name": new_name, "message": "MCP 服务器已更新（调用 /reload 或 /reconnect 生效）"}


@router.delete("/servers/{name}", summary="删除 MCP 服务器")
async def remove_mcp_server(
    name: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """删除指定的 MCP 服务器配置。"""
    config_mgr = deps.config_manager
    mcp_config, servers = _get_servers(config_mgr)

    if name not in servers:
        raise HTTPException(status_code=404, detail=f"MCP 服务器 '{name}' 不存在")

    del servers[name]
    mcp_config["servers"] = servers
    config_mgr.set("mcp", mcp_config)
    config_mgr.save()

    logger.info("删除 MCP 服务器: %s", name)
    return {"name": name, "message": "MCP 服务器已删除（调用 /reload 注销其工具）"}


@router.post("/servers/test", summary="测试 MCP 服务器配置")
async def test_mcp_server_config(
    body: MCPServerCreateRequest,
) -> dict:
    """用提交的配置临时连接一次（不落盘），返回连通性与发现的工具。"""
    _validate_transport(body)
    name = (body.name or "").strip() or "test"
    result = await _probe_server(name, _build_server_cfg(body))
    logger.info("测试 MCP 服务器配置: %s ok=%s", name, result["ok"])
    return result


@router.post("/servers/{name}/test", summary="测试已保存的 MCP 服务器")
async def test_saved_mcp_server(
    name: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """用已保存的配置临时连接一次，返回连通性与发现的工具（不改变运行中的连接）。"""
    _, servers = _get_servers(deps.config_manager)

    cfg = servers.get(name)
    if not isinstance(cfg, dict):
        raise HTTPException(status_code=404, detail=f"MCP 服务器 '{name}' 不存在")

    result = await _probe_server(name, cfg)
    logger.info("测试 MCP 服务器: %s ok=%s", name, result["ok"])
    return result


@router.post("/servers/{name}/reconnect", summary="热重连单个 MCP 服务器")
async def reconnect_mcp_server(
    name: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """用最新配置重连单个 server 并同步其工具，无需重启进程。"""
    _, servers = _get_servers(deps.config_manager)
    if not isinstance(servers.get(name), dict):
        raise HTTPException(status_code=404, detail=f"MCP 服务器 '{name}' 不存在")

    result = await _apply_mcp_config(deps, reconnect=name)
    connected = name in result.get("connected_servers", [])
    logger.info("重连 MCP 服务器: %s connected=%s", name, connected)
    return {
        **result,
        "server": name,
        "connected": connected,
        "message": "MCP 服务器已重连" if connected else "重连未成功，请检查配置或查看服务端日志",
    }


@router.put("/enabled", summary="MCP 全局启停")
async def set_mcp_enabled(
    body: MCPEnabledRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """设置 MCP 总开关（config.mcp.enabled）并热应用：停用断开全部连接，启用按配置重连。"""
    config_mgr = deps.config_manager
    mcp_config = config_mgr.get("mcp", {}) or {}
    mcp_config["enabled"] = body.enabled
    config_mgr.set("mcp", mcp_config)
    config_mgr.save()

    result = await _apply_mcp_config(deps)
    logger.info("MCP 全局启停: enabled=%s applied=%s", body.enabled, result.get("applied"))
    if result.get("applied"):
        message = "MCP 已启用，已按配置重连" if body.enabled else "MCP 已停用，全部连接已断开"
    else:
        message = result.get("reason") or ("已保存配置" if body.enabled else "已保存配置")
    return {**result, "enabled": body.enabled, "message": message}


@router.post("/servers/{name}/enabled", summary="启用/停用单个 MCP 服务器")
async def set_mcp_server_enabled(
    name: str,
    body: MCPServerEnabledRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """切换单个服务器启停并热应用：停用立即断开其连接，启用立即重连（不改动其它服务器）。"""
    config_mgr = deps.config_manager
    mcp_config, servers = _get_servers(config_mgr)
    cfg = servers.get(name)
    if not isinstance(cfg, dict):
        raise HTTPException(status_code=404, detail=f"MCP 服务器 '{name}' 不存在")

    cfg["enabled"] = body.enabled
    mcp_config["servers"] = servers
    config_mgr.set("mcp", mcp_config)
    config_mgr.save()

    if body.enabled:
        result = await _apply_mcp_config(deps, reconnect=name)
        connected = name in result.get("connected_servers", [])
        message = "已启用并重连" if connected else "已启用，但连接未成功，请用「测试」排查"
    else:
        result = await _apply_mcp_config(deps, disconnect=name)
        connected = False
        message = "已停用并断开连接"
    logger.info("切换 MCP 服务器启停: %s enabled=%s connected=%s", name, body.enabled, connected)
    return {
        **result,
        "server": name,
        "enabled": body.enabled,
        "connected": connected,
        "message": message,
    }


@router.post("/reload", summary="热重载全部 MCP 服务器")
async def reload_mcp_servers(
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """重读配置并重建全部连接、同步工具，无需重启进程。"""
    result = await _apply_mcp_config(deps)
    logger.info(
        "热重载 MCP: applied=%s connected=%d tools=%d",
        result.get("applied"),
        len(result.get("connected_servers", [])),
        result.get("tool_count", 0),
    )
    message = "MCP 配置已热加载" if result.get("applied") else result.get("reason")
    return {**result, "message": message}


@router.get("/servers/{name}/tools", summary="获取指定 MCP 服务器的工具列表")
async def get_mcp_server_tools(
    name: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """获取指定 MCP 服务器暴露的所有工具。"""
    mcp_client = deps.get("mcp_client")
    if not mcp_client or not mcp_client.is_initialized:
        raise HTTPException(status_code=503, detail="MCP 服务未初始化")

    if name not in mcp_client.get_servers():
        raise HTTPException(status_code=404, detail=f"MCP 服务器 '{name}' 不存在")

    tools = _describe_tools(
        name,
        [t for t in mcp_client.list_tools() if t.server_name == name],
    )

    return {
        "server": name,
        "connected": name in mcp_client.get_sessions(),
        "tools": tools,
    }
