"""插件管理接口路由。

插件为文件夹式（内置 src/crescent/plugins/ + 用户 data/plugins/），
支持运行时加载 / 卸载 / 热重载，无需重启进程。

GET    /api/plugins — 获取已加载插件列表
GET    /api/plugins/available — 获取已发现但未加载的插件
POST   /api/plugins/scan — 重新扫描插件目录
POST   /api/plugins/load — 运行时加载插件（按 name 或 path）
POST   /api/plugins/reload — 重新扫描并加载新插件
POST   /api/plugins/{name}/reload — 热重载单个插件
POST   /api/plugins/{name}/unload — 卸载单个插件
GET    /api/plugins/{name} — 获取插件详情
PUT    /api/plugins/{name} — 更新插件配置
PUT    /api/plugins/{name}/toggle — 切换插件启用状态
GET    /api/plugins/approvals — 获取审批队列
POST   /api/plugins/approvals/{id}/approve — 批准审批请求
POST   /api/plugins/approvals/{id}/reject — 拒绝审批请求
POST   /api/plugins/approvals/{id}/approve_always — 永久批准

设计文档: docs/设计文档/Web层.md §3 / docs/设计文档/能力层_技能工具与插件.md §3
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException

from crescent.web.dependencies import AppDependencies, get_deps
from crescent.web.schemas.plugin import PluginLoadRequest, PluginUpdateRequest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/plugins", tags=["plugins"])


# ═══════════════════════════════════════════════════════════════════════════════
# 插件列表与运行时加载（静态路径须声明在 /{name} 之前）
# ═══════════════════════════════════════════════════════════════════════════════


@router.get("", summary="获取插件列表")
async def list_plugins(
    q: str | None = None,
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """返回所有已加载的 AgentLoop 中间件插件。支持按名称/描述/钩子关键词过滤。"""
    plugin_mgr = deps.plugin_manager
    plugins = plugin_mgr.list_plugin_details()

    # 关键词过滤：匹配名称 / 描述 / 钩子名
    if q:
        q_lower = q.lower()
        plugins = [
            p
            for p in plugins
            if q_lower in (p["name"] or "").lower()
            or q_lower in (p["description"] or "").lower()
            or any(q_lower in (h or "").lower() for h in p["hooks"])
        ]
    return plugins


@router.get("/available", summary="获取可加载插件")
async def list_available_plugins(
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """重新扫描插件目录，返回已发现但尚未加载的插件（含加载失败原因）。"""
    plugin_mgr = deps.plugin_manager
    available = plugin_mgr.available_plugins()
    for item in available:
        item["title"] = item.get("name") or item.get("id")
    return available


@router.post("/scan", summary="重新扫描插件目录")
async def scan_plugins(
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """重新扫描所有插件目录，返回全部发现结果（不自动加载）。"""
    plugin_mgr = deps.plugin_manager
    infos = plugin_mgr.scan()
    return {
        "directories": [str(p) for p in plugin_mgr.loader.directories],
        "plugins": [info.to_dict() for info in infos],
    }


@router.post("/load", summary="运行时加载插件")
async def load_plugin(
    body: PluginLoadRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """运行时加载插件：按 name 在插件目录中查找，或按 path 直接加载文件夹。

    加载成功立即生效（后续 AgentLoop 钩子调用即可命中），无需重启服务。
    """
    plugin_mgr = deps.plugin_manager
    try:
        info = plugin_mgr.load_plugin(name=body.name, path=body.path, source=body.source)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except (ValueError, OSError, ImportError, AttributeError, TypeError) as e:
        logger.warning("运行时加载插件失败: %s", e)
        raise HTTPException(status_code=400, detail=f"插件加载失败: {e}") from e
    return {"loaded": True, **info}


@router.post("/reload", summary="重新扫描并加载新插件")
async def reload_plugins(
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """重新扫描所有插件目录，并加载其中尚未加载的插件（已加载的保持不变）。"""
    plugin_mgr = deps.plugin_manager
    return plugin_mgr.reload_all()


# ═══════════════════════════════════════════════════════════════════════════════
# 审批队列
# ═══════════════════════════════════════════════════════════════════════════════


@router.get("/approvals", summary="获取审批队列")
async def list_approvals(
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """返回当前等待人工审批的工具调用请求。"""
    approval_mgr = deps.approval_manager
    return [req.to_dict() for req in approval_mgr.get_pending()]


@router.post("/approvals/{approval_id}/approve", summary="批准")
async def approve(
    approval_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """批准指定的工具调用请求。"""
    approval_mgr = deps.approval_manager
    ok = approval_mgr.approve(approval_id, permanent=False)
    return {"id": approval_id, "approved": ok}


@router.post("/approvals/{approval_id}/reject", summary="拒绝")
async def reject(
    approval_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """拒绝指定的工具调用请求。"""
    approval_mgr = deps.approval_manager
    ok = approval_mgr.reject(approval_id)
    return {"id": approval_id, "rejected": ok}


@router.post("/approvals/{approval_id}/approve_always", summary="永久批准")
async def approve_always(
    approval_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """永久批准指定的工具，后续不再拦截。"""
    approval_mgr = deps.approval_manager
    ok = approval_mgr.approve(approval_id, permanent=True)
    return {"id": approval_id, "approved_always": ok}


# ═══════════════════════════════════════════════════════════════════════════════
# 单插件操作（动态路径）
# ═══════════════════════════════════════════════════════════════════════════════


@router.post("/{name}/reload", summary="热重载插件")
async def reload_plugin(
    name: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """热重载指定插件：清理旧模块并重新读取磁盘源码（改代码后无需重启）。"""
    plugin_mgr = deps.plugin_manager
    try:
        info = plugin_mgr.reload_plugin(name)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except (OSError, ImportError, AttributeError, TypeError) as e:
        logger.warning("热重载插件失败 %s: %s", name, e)
        raise HTTPException(status_code=400, detail=f"插件重载失败: {e}") from e
    return {"reloaded": True, **info}


@router.post("/{name}/unload", summary="卸载插件")
async def unload_plugin(
    name: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """运行时卸载指定插件（仅移出运行态并清理模块，不删除磁盘文件）。

    内置插件被卸载后，重新扫描/重启会再次发现。
    """
    plugin_mgr = deps.plugin_manager
    if not plugin_mgr.unload_plugin(name):
        raise HTTPException(status_code=404, detail=f"插件 {name} 未加载")
    return {"unloaded": True, "name": name}


@router.get("/{name}", summary="获取插件详情")
async def get_plugin(
    name: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """获取指定插件的详细配置信息。"""
    plugin_mgr = deps.plugin_manager
    target = plugin_mgr.get_plugin(name)
    if target is None:
        raise HTTPException(status_code=404, detail=f"插件 {name} 不存在")
    info = plugin_mgr.get_info(name)
    return {
        "name": target.name,
        "description": getattr(target, "description", ""),
        "source": getattr(target, "source", "plugin"),
        "enabled": getattr(target, "enabled", True),
        "version": getattr(target, "version", "0.1.0"),
        "path": str(info.path) if info and info.path else "",
        "config": getattr(target, "config", {}) or {},
    }


@router.put("/{name}", summary="更新插件配置")
async def update_plugin(
    name: str,
    body: PluginUpdateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """更新插件的启用状态和配置参数。"""
    plugin_mgr = deps.plugin_manager
    target = plugin_mgr.get_plugin(name)
    if target is None:
        raise HTTPException(status_code=404, detail=f"插件 {name} 不存在")

    # 更新 enabled
    if body.enabled is not None:
        target.enabled = body.enabled
        logger.info("插件 %s enabled=%s", name, body.enabled)

    # 更新 config
    if body.config is not None:
        if not hasattr(target, "config") or target.config is None:
            target.config = {}
        if isinstance(target.config, dict):
            target.config.update(body.config)
        logger.info("插件 %s 配置已更新", name)

    return {
        "name": name,
        "updated": True,
        "enabled": getattr(target, "enabled", True),
    }


@router.put("/{name}/toggle", summary="切换插件状态")
async def toggle_plugin(
    name: str,
    body: PluginUpdateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """切换插件的启用/禁用状态。"""
    plugin_mgr = deps.plugin_manager
    target = plugin_mgr.get_plugin(name)
    if target is None:
        raise HTTPException(status_code=404, detail=f"插件 {name} 不存在")

    new_enabled = body.enabled if body.enabled is not None else not getattr(target, "enabled", True)
    target.enabled = new_enabled
    logger.info("插件 %s toggled: enabled=%s", name, new_enabled)
    return {"name": name, "enabled": new_enabled}
