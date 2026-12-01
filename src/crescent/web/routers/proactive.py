"""主动聊天接口路由。

状态查询 + 配置修改 + 手动触发。

GET  /api/proactive            — 获取主动聊天状态与配置
PUT  /api/proactive/config     — 更新主动聊天配置
POST /api/proactive/trigger    — 手动触发一次评估
POST /api/proactive/toggle     — 启用/禁用主动聊天
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from crescent.web.dependencies import AppDependencies, get_deps
from crescent.web.schemas.proactive import ProactiveConfigUpdate, ToggleRequest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/proactive", tags=["proactive"])


# ── 路由 ──────────────────────────────────────────────────────────


@router.get("")
async def get_proactive_status(
    deps: AppDependencies = Depends(get_deps),
) -> dict[str, Any]:
    """获取主动聊天状态与配置。"""
    proactive = deps.get("proactive_agent")
    if proactive is None:
        raise HTTPException(status_code=503, detail="主动聊天模块未初始化")
    return proactive.get_state()


@router.put("/config")
async def update_proactive_config(
    request: ProactiveConfigUpdate,
    deps: AppDependencies = Depends(get_deps),
) -> dict[str, Any]:
    """更新主动聊天配置。"""
    proactive = deps.get("proactive_agent")
    if proactive is None:
        raise HTTPException(status_code=503, detail="主动聊天模块未初始化")

    updates = {k: v for k, v in request.model_dump().items() if v is not None}
    if not updates:
        raise HTTPException(status_code=400, detail="无更新字段")

    await proactive.update_config(updates)
    return {"success": True, "config": proactive.get_state()}


@router.post("/trigger")
async def trigger_proactive_evaluation(
    deps: AppDependencies = Depends(get_deps),
) -> dict[str, Any]:
    """手动触发一次评估。"""
    proactive = deps.get("proactive_agent")
    if proactive is None:
        raise HTTPException(status_code=503, detail="主动聊天模块未初始化")

    if not proactive.is_running:
        raise HTTPException(status_code=400, detail="主动聊天未启用")

    asyncio.create_task(proactive._evaluate_and_send())
    return {"success": True, "message": "评估已触发"}


@router.post("/toggle")
async def toggle_proactive(
    request: ToggleRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict[str, Any]:
    """启用/禁用主动聊天。"""
    proactive = deps.get("proactive_agent")
    if proactive is None:
        raise HTTPException(status_code=503, detail="主动聊天模块未初始化")

    await proactive.update_config({"enabled": request.enabled})
    return {"success": True, "enabled": request.enabled}
