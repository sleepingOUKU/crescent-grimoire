"""任务队列接口路由。

GET  /api/tasks              — 任务列表（支持筛选/分页）
GET  /api/tasks/running      — 运行中任务（TaskRegistry 实时数据）
GET  /api/tasks/history      — 历史任务（含 AgentLoop 摘要）
GET  /api/tasks/{task_id}    — 任务详情（含完整 AgentLoop）
POST /api/tasks/{task_id}/cancel — 取消任务

设计文档: docs/设计文档/Web层.md §3
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from fastapi import APIRouter, Depends, HTTPException

from crescent.models.task import Task
from crescent.web.dependencies import AppDependencies, get_deps

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/tasks", tags=["tasks"])

DEFAULT_USER_ID = "default"


# ── 辅助函数 ────────────────────────────────────────────────────────────────────


def _task_summary(t: Task, workspace_name: str | None = None) -> dict:
    """将任务转换为列表摘要格式（不含完整 agent_loops）。

    ✅ 优化：使用 execution_summary 替代 len(agent_loops)
    """
    # 优先使用 execution_summary
    iterations = 0
    if t.execution_summary:
        iterations = t.execution_summary.total_loops
    else:
        # 兼容旧数据或运行时数据
        iterations = len(t.agent_loops)

    return {
        "task_id": t.task_id,
        "description": t.description,
        "status": t.status.value if hasattr(t.status, "value") else t.status,
        "agent_type": t.agent_type,
        "iterations": iterations,
        "created_at": t.created_at,
        "completed_at": t.completed_at,
        "result": t.result[:200] if t.result else None,
        "error": t.error,
        "parent_id": t.parent_id,
        "session_id": t.session_id,
        "workspace_id": t.workspace_id,
        "workspace_name": workspace_name or "",
        "elapsed_seconds": _elapsed_seconds(t),
    }


def _elapsed_seconds(t: Task) -> float | None:
    """计算任务执行耗时（秒），无法计算时返回 None。"""
    if not t.created_at or not t.completed_at:
        return None
    from datetime import datetime

    try:
        t0 = datetime.fromisoformat(t.created_at)
        t1 = datetime.fromisoformat(t.completed_at)
        return round((t1 - t0).total_seconds(), 1)
    except (ValueError, TypeError):
        return None


def _task_detail(t: Task, workspace_name: str | None = None) -> dict:
    """将任务转换为详情格式（含完整 agent_loops，不截断内容）。"""
    from crescent.models.task import agent_loop_to_dict

    loops = [agent_loop_to_dict(loop) for loop in t.agent_loops]
    return {
        **_task_summary(t, workspace_name),
        # 详情接口返回完整结果，覆盖摘要中的 200 字截断
        "result": t.result,
        "agent_loops": loops,
        "session_id": t.session_id,
        "workspace_id": t.workspace_id,
        "total_tokens": t.total_tokens,
        "metadata": t.metadata or {},
    }


async def _resolve_workspace_names(
    deps: AppDependencies, workspace_ids: Iterable[str]
) -> dict[str, str]:
    """批量解析 workspace_id → workspace_name（按 id 直读，不做全工作区扫描）。"""
    ids = {wid for wid in workspace_ids if wid}
    if not ids:
        return {}
    ws_map: dict[str, str] = {}
    for wid in ids:
        ws = await deps.storage_manager.get_workspace(wid)
        if ws:
            ws_map[wid] = ws.get("name", wid)
    return ws_map


# ── 端点 ────────────────────────────────────────────────────────────────────────


@router.post("/{task_id}/cancel", summary="取消任务")
async def cancel_task(
    task_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """取消排队中或运行中的任务。"""
    task_queue = deps.task_queue
    cancelled = await task_queue.cancel_task(task_id)
    if cancelled:
        logger.info("任务已取消: task_id=%s", task_id)
        return {"task_id": task_id, "cancelled": True}
    raise HTTPException(status_code=404, detail="Task not found or already completed")


@router.post("/{task_id}/pause", summary="暂停任务")
async def pause_task(
    task_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """暂停运行中的任务。"""
    task_queue = deps.task_queue
    resume_event = task_queue.get_resume_event(task_id)
    if resume_event is None:
        raise HTTPException(status_code=404, detail="Task not found or not running")
    resume_event.clear()
    logger.info("任务已暂停: task_id=%s", task_id)
    return {"task_id": task_id, "paused": True}


@router.post("/{task_id}/resume", summary="恢复任务")
async def resume_task(
    task_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """恢复被暂停的任务。"""
    task_queue = deps.task_queue
    resume_event = task_queue.get_resume_event(task_id)
    if resume_event is None:
        raise HTTPException(status_code=404, detail="Task not found or not running")
    resume_event.set()
    logger.info("任务已恢复: task_id=%s", task_id)
    return {"task_id": task_id, "resumed": True}


@router.get("/running", summary="获取运行中任务（实时）")
async def running_tasks(
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """返回当前运行中的任务列表（从 TaskRegistry 实时获取）。

    含 session_id / workspace_id，供前端任务面板按当前会话过滤与展示。
    """
    registry = deps.task_registry
    running = registry.get_running_tasks()
    ws_names = await _resolve_workspace_names(deps, (info.workspace_id for info in running))
    result = []
    for info in running:
        result.append(
            {
                "task_id": info.task_id,
                "description": info.description,
                "status": "running",
                "current_loop": info.current_loop,
                "recent_actions": info.recent_actions,
                "started_at": info.started_at,
                "user_id": info.user_id,
                "session_id": info.session_id,
                "workspace_id": info.workspace_id,
                "workspace_name": ws_names.get(info.workspace_id, ""),
            }
        )
    return result


@router.get("/history", summary="获取历史任务")
async def task_history(
    status: str | None = None,
    session_id: str | None = None,
    workspace_id: str | None = None,
    limit: int = 50,
    page: int | None = None,
    page_size: int = 10,
    deps: AppDependencies = Depends(get_deps),
) -> dict | list[dict]:
    """返回已完成/失败的历史任务列表，含 AgentLoop 摘要。

    传 page 时按 page/page_size 分页返回 {"items", "total", "page", "page_size"}；
    不传 page 时保持向后兼容，返回普通数组（chat 页任务面板沿用），
    此时用 limit 截断条数。传 session_id 只返回该会话内的任务。
    """
    storage = deps.storage_manager
    # 获取所有任务
    all_tasks = await storage.list_tasks(DEFAULT_USER_ID, status=status)
    # 仅保留已结束的任务
    terminal = {"completed", "failed", "cancelled"}
    history = [
        t
        for t in all_tasks
        if (t.status.value if hasattr(t.status, "value") else t.status) in terminal
    ]
    # 按 session_id / workspace_id 筛选
    if session_id:
        history = [t for t in history if t.session_id == session_id]
    if workspace_id:
        history = [t for t in history if t.workspace_id == workspace_id]
    # 按完成时间倒序
    history.sort(key=lambda t: t.completed_at or t.created_at, reverse=True)

    if page is not None:
        # total 取过滤后的全量条数：limit 只约束「不分页」的数组返回，
        # 不能用来截断分页总数（否则第 limit/page_size + 1 页起永远看不到）
        total = len(history)
        page = max(1, page)
        page_size = max(1, min(page_size, 50))
        start = (page - 1) * page_size
        items = history[start : start + page_size]
        ws_names = await _resolve_workspace_names(deps, (t.workspace_id for t in items))
        return {
            "items": [_task_summary(t, ws_names.get(t.workspace_id)) for t in items],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    capped = history[:limit]
    ws_names = await _resolve_workspace_names(deps, (t.workspace_id for t in capped))
    return [_task_summary(t, ws_names.get(t.workspace_id)) for t in capped]


@router.get("/{task_id}/sub-tasks", summary="获取子任务列表")
async def list_sub_tasks(
    task_id: str,
    workspace_id: str = "",
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """返回指定父任务下的所有子任务。

    workspace_id 直读（子任务与父任务同工作区）；未提供时按用户的工作区
    逐个直探（无目录树扫描）。
    """
    storage = deps.storage_manager
    if workspace_id:
        sub_tasks = await storage.list_sub_tasks(task_id, workspace_id)
    else:
        sub_tasks = []
        for ws in await storage.list_workspaces(DEFAULT_USER_ID):
            ws_id = ws.get("workspace_id", "")
            if not ws_id:
                continue
            sub_tasks = await storage.list_sub_tasks(task_id, ws_id)
            if sub_tasks:
                break
    ws_names = await _resolve_workspace_names(deps, (t.workspace_id for t in sub_tasks))
    return [_task_summary(t, ws_names.get(t.workspace_id)) for t in sub_tasks]


@router.get("/{task_id}", summary="获取任务详情")
async def get_task(
    task_id: str,
    workspace_id: str = "",
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """返回单个任务的详细信息，含完整 AgentLoop 执行记录。

    workspace_id 直读任务文件（免扫描）；未提供时按用户的工作区逐个直探
    （次数 = 工作区数，均为单文件读取，无目录树扫描）。
    """
    storage = deps.storage_manager
    if workspace_id:
        task = await storage.get_task_with_loops(task_id, workspace_id)
    else:
        task = None
        for ws in await storage.list_workspaces(DEFAULT_USER_ID):
            ws_id = ws.get("workspace_id", "")
            if not ws_id:
                continue
            task = await storage.get_task_with_loops(task_id, ws_id)
            if task is not None:
                break
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    ws_names = await _resolve_workspace_names(deps, [task.workspace_id])
    return _task_detail(task, ws_names.get(task.workspace_id))


@router.get("", summary="获取任务列表")
async def list_tasks(
    status: str | None = None,
    session_id: str | None = None,
    workspace_id: str | None = None,
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """返回任务列表，支持按状态/session/workspace 筛选。"""
    storage = deps.storage_manager
    tasks = await storage.list_tasks(DEFAULT_USER_ID, status=status)
    if session_id:
        tasks = [t for t in tasks if t.session_id == session_id]
    if workspace_id:
        tasks = [t for t in tasks if t.workspace_id == workspace_id]
    ws_names = await _resolve_workspace_names(deps, (t.workspace_id for t in tasks))
    return [_task_summary(t, ws_names.get(t.workspace_id)) for t in tasks]
