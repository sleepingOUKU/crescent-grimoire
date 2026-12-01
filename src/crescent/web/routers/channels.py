"""渠道管理接口路由。

GET  /api/channels — 获取已安装渠道列表
GET  /api/channels/{channel_id} — 获取渠道详情与配置
PUT  /api/channels/{channel_id} — 更新渠道配置（启用/禁用 + 参数）
POST /api/channels/{channel_id}/restart — 重启渠道
GET  /api/channels/available — 获取可安装渠道列表
GET  /api/channels/{channel_id}/schema — 获取渠道配置 Schema

设计文档: docs/设计文档/渠道体系.md
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from crescent.core.config_manager import _SENSITIVE_KEY_PATTERNS
from crescent.web.dependencies import AppDependencies, get_deps
from crescent.web.schemas.channel import ChannelUpdateRequest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/channels", tags=["channels"])

# 与 config_manager.get_all() 一致的打码后缀
_MASK_SUFFIX = "****"


# ── 敏感字段脱敏（schema 驱动、渠道无关的通用实现） ───────────────


def _get_channel_sensitive_keys(channel_id: str) -> set[str]:
    """从渠道 config_schema 收集声明为密码控件的敏感字段。

    schema 驱动、渠道无关：任何渠道只要在 config_schema.json 中给字段声明
    "ui:widget": "password"，即自动纳入脱敏与掩码保护，核心代码不做渠道特判。
    """
    try:
        from crescent.channels.loader import ChannelLoader

        channels_dir = Path(__file__).parent.parent.parent / "channels"
        loader = ChannelLoader(channels_dir=channels_dir)
        loader.discover_all()
        schema = loader.get_config_schema(channel_id) or {}
    except Exception as e:
        logger.debug("读取渠道 schema 失败 %s: %s", channel_id, e)
        return set()
    props = schema.get("properties", {}) if isinstance(schema, dict) else {}
    return {
        key
        for key, prop in props.items()
        if isinstance(prop, dict) and prop.get("ui:widget") == "password"
    }


def _is_sensitive_key(key: str, declared: set[str]) -> bool:
    """字段级敏感判定：schema 显式声明 + 通用键名模式兜底。"""
    if key in declared:
        return True
    key_lower = key.lower()
    return any(pattern in key_lower for pattern in _SENSITIVE_KEY_PATTERNS)


def _mask_value(value: Any) -> Any:
    """打码单个值：仅保留前 4 位便于辨认。"""
    if isinstance(value, str) and value:
        return value[:4] + _MASK_SUFFIX
    return value


def _mask_config(data: Any, declared: set[str]) -> Any:
    """递归打码配置中的敏感字段（口径与 config_manager.get_all 一致）。"""
    if isinstance(data, dict):
        return {
            k: _mask_value(v) if _is_sensitive_key(k, declared) else _mask_config(v, declared)
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [_mask_config(v, declared) for v in data]
    return data


def _preserve_masked_config(incoming: dict, existing: dict, declared: set[str]) -> dict:
    """保存前保护掩码值：敏感字段收到的值含 '****' 视为「用户未修改」，恢复原值。"""
    for key, value in list(incoming.items()):
        if (
            isinstance(value, str)
            and _MASK_SUFFIX in value
            and _is_sensitive_key(key, declared)
            and key in existing
        ):
            incoming[key] = existing[key]
            logger.debug("保留渠道敏感字段 '%s'（收到的值已脱敏）", key)
    return incoming


@router.get("", summary="获取渠道列表")
async def list_channels(
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """返回所有已安装的渠道适配器信息。"""
    listener_mgr = deps.listener_manager
    channels = []
    for listener in listener_mgr.get_channel_listeners():
        # enabled: 外层 listeners.{id}.enabled 是唯一启停开关
        is_running = listener.is_running()
        enabled = getattr(listener, "enabled", None)
        if enabled is None:
            # 从 _config 外层读取
            cfg = getattr(listener, "_config", {}) or {}
            enabled = cfg.get("enabled", is_running)

        # status: 从运行状态映射
        if is_running:
            status = "connected"
        elif getattr(listener, "_error", None):
            status = "error"
        else:
            status = "stopped"

        channels.append(
            {
                "id": listener.name,
                "type": getattr(listener, "channel_type", "unknown"),
                "name": listener.name,
                "description": getattr(listener, "description", ""),
                "enabled": bool(enabled),
                "status": status,
                "uptime": 0,
            }
        )
    return channels


@router.get("/available", summary="获取可安装渠道")
async def list_available_channels(
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """返回已发现但尚未注册到 ListenerManager 的渠道插件。

    这些渠道存在于 channels/ 目录或 entry_points 中，
    可以通过 POST /api/channels/{channel_id}/install 来安装。
    """
    listener_mgr = deps.listener_manager

    # 通过 ChannelService 获取 channel_loader
    channel_service = deps.channel_service
    channel_loader = channel_service.channel_loader
    if channel_loader is None:
        from crescent.channels.loader import ChannelLoader

        channels_dir = Path(__file__).parent.parent.parent / "channels"
        channel_loader = ChannelLoader(channels_dir=channels_dir)
        channel_loader.discover_all()

    # 获取已注册的渠道 ID
    registered_ids = {listener.name for listener in listener_mgr.get_channel_listeners()}

    # 返回未注册的渠道（可安装的）
    available = []
    for plugin in channel_loader.list_plugins().values():
        if plugin.channel_id not in registered_ids:
            available.append(
                {
                    "id": plugin.channel_id,
                    "name": plugin.name,
                    "description": plugin.description,
                    "version": plugin.version,
                    "module": plugin.module_name,
                }
            )
    return available


@router.post("/{channel_id}/install", summary="安装渠道")
async def install_channel(
    channel_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """安装指定的渠道插件（创建实例并注册到 ListenerManager）。"""
    listener_mgr = deps.listener_manager
    config_mgr = deps.config_manager

    # 检查渠道是否已注册
    if listener_mgr.get_listener(channel_id):
        raise HTTPException(status_code=409, detail=f"渠道 {channel_id} 已安装")

    # 通过 ChannelService 获取 channel_loader
    channel_service = deps.channel_service
    channel_loader = channel_service.channel_loader
    if channel_loader is None:
        from crescent.channels.loader import ChannelLoader

        channels_dir = Path(__file__).parent.parent.parent / "channels"
        channel_loader = ChannelLoader(channels_dir=channels_dir)
        channel_loader.discover_all()

    # 检查渠道是否存在
    if channel_id not in channel_loader.list_plugins():
        raise HTTPException(status_code=404, detail=f"未找到渠道插件: {channel_id}")

    # 读取配置
    cfg = config_mgr.get(f"listeners.{channel_id}", {"enabled": False, "config": {}})

    # 创建实例并注册（传入 context 保证新渠道也能访问共享服务）
    instance = channel_loader.create_channel_instance(
        channel_id, config=cfg, context=channel_service.context
    )
    if instance:
        listener_mgr.register(instance)
        logger.info("渠道 %s 已安装并注册", channel_id)
        return {
            "id": channel_id,
            "installed": True,
            "name": getattr(instance, "name", channel_id),
            "description": getattr(instance, "description", ""),
        }
    raise HTTPException(status_code=500, detail=f"创建渠道 {channel_id} 实例失败")


@router.get("/{channel_id}", summary="获取渠道详情")
async def get_channel(
    channel_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """获取指定渠道的详细配置信息。"""
    listener_mgr = deps.listener_manager
    config_mgr = deps.config_manager

    # 查找对应的 listener
    listener = listener_mgr.get_listener(channel_id)
    if not listener:
        raise HTTPException(status_code=404, detail=f"渠道 {channel_id} 不存在")

    # 获取配置
    cfg = config_mgr.get(f"listeners.{channel_id}", {"enabled": False, "config": {}})

    is_running = listener.is_running()
    enabled = cfg.get("enabled", False)
    if is_running:
        status = "connected"
    elif getattr(listener, "_error", None):
        status = "error"
    else:
        status = "stopped"

    return {
        "id": channel_id,
        "type": getattr(listener, "channel_type", "unknown"),
        "name": getattr(listener, "name", channel_id),
        "description": getattr(listener, "description", ""),
        "enabled": enabled,
        "status": status,
        # 敏感字段（schema 声明 password 或键名含 api_key/secret/token/password）打码返回
        "config": _mask_config(cfg.get("config", {}), _get_channel_sensitive_keys(channel_id)),
        "is_running": is_running,
    }


@router.get("/{channel_id}/schema", summary="获取渠道配置 Schema")
async def get_channel_schema(
    channel_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict[str, Any]:
    """获取渠道的配置 Schema (JSON Schema)，用于前端动态表单渲染。"""
    from crescent.channels.loader import ChannelLoader

    channels_dir = Path(__file__).parent.parent.parent / "channels"
    loader = ChannelLoader(channels_dir=channels_dir)
    loader.discover_all()
    schema = loader.get_config_schema(channel_id)

    if not schema:
        raise HTTPException(status_code=404, detail=f"渠道 {channel_id} 没有配置 Schema")

    return schema


@router.put("/{channel_id}", summary="更新渠道配置")
async def update_channel(
    channel_id: str,
    body: ChannelUpdateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """更新渠道的启用状态和配置参数。"""
    config_mgr = deps.config_manager
    listener_mgr = deps.listener_manager
    channel_service = deps.channel_service

    # 读取当前配置
    current_cfg = config_mgr.get(f"listeners.{channel_id}", {"enabled": False, "config": {}})

    # 收集该渠道的敏感字段声明（schema 驱动，用于掩码保护与响应打码）
    declared_sensitive = _get_channel_sensitive_keys(channel_id)

    # 更新 enabled
    if body.enabled is not None:
        current_cfg["enabled"] = body.enabled

    # 更新 config
    if body.config is not None:
        if "config" not in current_cfg:
            current_cfg["config"] = {}
        # 剥离遗留的内层 enabled 键：启停开关仅由外层 listeners.{id}.enabled 控制
        incoming = {k: v for k, v in body.config.items() if k != "enabled"}
        # 掩码保护：敏感字段收到的值含 '****' 视为「用户未修改」，恢复已有原值
        incoming = _preserve_masked_config(incoming, current_cfg["config"], declared_sensitive)
        current_cfg["config"].update(incoming)

    # 保存配置
    config_mgr.set(f"listeners.{channel_id}", current_cfg)
    config_mgr.save()

    # 通过 ChannelService 统一更新渠道配置
    channel_service.update_channel_config(channel_id, current_cfg)

    # 根据 enabled 目标状态启动/停止渠道
    listener = listener_mgr.get_listener(channel_id)
    if listener and body.enabled is True and not listener.is_running():
        import asyncio

        async def restart_listener():
            try:
                if listener.is_running():
                    await listener.stop()
                await listener.start()
            except Exception as e:
                logger.error("重启渠道失败 %s: %s", channel_id, e)

        asyncio.create_task(restart_listener())
    elif listener and body.enabled is False and listener.is_running():
        import asyncio

        async def stop_listener():
            try:
                await listener.stop()
            except Exception as e:
                logger.error("停止渠道失败 %s: %s", channel_id, e)

        asyncio.create_task(stop_listener())

    logger.info("渠道配置已更新: %s, enabled=%s", channel_id, body.enabled)
    return {
        "id": channel_id,
        "updated": True,
        "config": _mask_config(current_cfg.get("config", {}), declared_sensitive),
    }


@router.post("/{channel_id}/restart", summary="重启渠道")
async def restart_channel(
    channel_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """重启指定的渠道适配器。"""
    channel_service = deps.channel_service
    listener_mgr = deps.listener_manager
    listener = listener_mgr.get_listener(channel_id)

    if not listener:
        raise HTTPException(status_code=404, detail=f"渠道 {channel_id} 不存在")

    # 通过 ChannelService 统一重启（内部会同步最新配置）
    await channel_service.restart_channel(channel_id)

    logger.info("渠道已重启: %s", channel_id)
    restart_status = "running" if listener.is_running() else "stopped"
    return {"id": channel_id, "restarted": True, "status": restart_status}
