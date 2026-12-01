"""自动更新接口路由。

GET  /api/system/update/check   — 检查更新（fetch + 对比 origin/master）
POST /api/system/update/apply   — 一键更新（pull → 停机 → worker 同步依赖并重启）
GET  /api/system/update/status  — 更新进度（读 data/update_state.json，重启前后可查）

设计文档: docs/设计文档/Web层.md §3
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException

from crescent.core.updater import UpdateService
from crescent.web.dependencies import AppDependencies, get_deps

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/system/update", tags=["update"])


def _get_service(deps: AppDependencies) -> UpdateService:
    service = deps.get("update_service")
    if not isinstance(service, UpdateService):
        raise HTTPException(status_code=503, detail="更新服务未初始化")
    return service


@router.get("/check", summary="检查更新")
async def check_update(deps: AppDependencies = Depends(get_deps)) -> dict:
    """fetch 远端并对比 origin/master，返回版本、commit 与落后提交列表。"""
    service = _get_service(deps)
    try:
        # git fetch 涉及网络 IO，放线程池避免阻塞事件循环
        return await asyncio.to_thread(service.check)
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@router.post("/apply", summary="执行更新")
async def apply_update(deps: AppDependencies = Depends(get_deps)) -> dict:
    """拉取更新并触发重启。响应返回后应用退出，由 update_worker 完成后续步骤。

    前端在收到响应后应轮询 /status（服务短暂失联是预期状态）。
    """
    service = _get_service(deps)
    try:
        return await asyncio.to_thread(service.apply)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.get("/status", summary="更新进度")
async def update_status(deps: AppDependencies = Depends(get_deps)) -> dict:
    """返回更新状态机当前阶段（idle/pulling/restarting/done/failed）。

    重启窗口内主服务不可达是预期状态，前端按「失联 → 恢复 → 读状态」判定结果。
    """
    service = _get_service(deps)
    return service.get_state()
