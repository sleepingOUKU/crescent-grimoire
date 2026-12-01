"""系统与扩展接口路由。

插件管理 + 系统健康/状态/日志/存储。

GET  /api/system/stats       — 系统概览
GET  /api/system/task-queue  — 任务队列
GET  /api/system/llm-stats   — LLM 调用统计
GET  /api/system/env         — 部署环境自检
GET  /api/system/logs        — 日志（最近 N 行）
GET  /api/system/logs/export — 导出日志文件
POST /api/system/logs/watch/start — 启动日志 WebSocket 推送
POST /api/system/logs/watch/stop  — 停止日志 WebSocket 推送

设计文档: docs/设计文档/Web层.md §3
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from crescent.web.dependencies import AppDependencies, get_deps

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/system", tags=["system"])

# 启动时间戳（用于计算 uptime）
_START_TIME = time.time()


# ── 系统概览 ─────────────────────────────────────────────────────────────────────


@router.get("/stats", summary="系统概览")
async def get_stats(
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """返回系统运行状态、资源占用、队列概况。"""
    stats: dict[str, Any] = {
        "uptime": int(time.time() - _START_TIME),
        "cpu": 0.0,
        "memory": {"used": 0, "total": 0},
        "disk": {"used": 0, "total": 0},
        "queue_depth": 0,
        "queue_max_wait": 0,
        "llm_calls": 0,
        "llm_success_rate": 0.0,
        "llm_p95_latency": 0,
        "llm_total_tokens": 0,
        "llm_fallback_count": 0,
    }

    # psutil 资源统计
    try:
        import psutil

        proc = psutil.Process()
        stats["cpu"] = proc.cpu_percent(interval=0.1)
        mem = proc.memory_info()
        stats["memory"] = {
            "used": mem.rss // (1024 * 1024),
            "total": psutil.virtual_memory().total // (1024 * 1024),
        }
        disk = psutil.disk_usage("/")
        stats["disk"] = {"used": disk.used // (1024**3), "total": disk.total // (1024**3)}
    except Exception as e:
        logger.debug("psutil 统计失败: %s", e)

    # 队列状态
    try:
        task_queue = deps.task_queue
        queue_status = task_queue.get_queue_status()
        stats["queue_depth"] = queue_status.get("waiting", 0)
        # 统计排队最长等待（修复 bug 5.7：此前恒为 0）
        max_wait = 0
        for entry in task_queue.get_waiting_tasks():
            if not entry.enqueued_at:
                continue
            try:
                from datetime import datetime

                enqueued = datetime.fromisoformat(entry.enqueued_at)
                wait = int((datetime.now() - enqueued).total_seconds())
                max_wait = max(max_wait, wait)
            except Exception:
                pass
        stats["queue_max_wait"] = max_wait
    except Exception as e:
        logger.debug("获取队列状态失败: %s", e)

    # LLM 统计
    try:
        engine = deps.llm_engine
        llm_stats = engine.get_stats()
        stats["llm_calls"] = llm_stats["total_call_count"]
        # 无调用时 success_rate 后端返回 1.0，前端展示 100% 误导 → 置 0（修复 bug 5.7）
        stats["llm_success_rate"] = (
            llm_stats["success_rate"] if llm_stats["total_call_count"] > 0 else 0.0
        )
        stats["llm_p95_latency"] = int(llm_stats.get("p95_first_token_ms", 0))
        stats["llm_total_tokens"] = llm_stats["total_tokens"]
        stats["llm_fallback_count"] = llm_stats["total_fail"]
        stats["llm_cache_hit_rate"] = llm_stats.get("cache_hit_rate", 0)
        stats["llm_cache_hit_by_purpose"] = llm_stats.get("cache_hit_by_purpose", {})
    except Exception as e:
        logger.debug("获取 LLM 统计失败: %s", e)

    return stats


# ── 任务队列 ─────────────────────────────────────────────────────────────────────


@router.get("/task-queue", summary="任务队列")
async def get_task_queue(
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """返回运行中和排队中的任务列表。"""
    result: dict[str, list] = {"running": [], "queued": []}

    try:
        task_queue = deps.task_queue

        # 运行中任务
        for entry in task_queue.get_running_tasks():
            result["running"].append(
                {
                    "task_id": entry.task_id,
                    "description": entry.description,
                    "priority": entry.priority,
                    "status": "running",
                    "current_iteration": 0,
                }
            )

        # 排队中任务
        for entry in task_queue.get_waiting_tasks():
            wait_seconds = 0
            if entry.enqueued_at:
                try:
                    from datetime import datetime

                    enqueued = datetime.fromisoformat(entry.enqueued_at)
                    wait_seconds = int((datetime.now() - enqueued).total_seconds())
                except Exception:
                    pass
            result["queued"].append(
                {
                    "task_id": entry.task_id,
                    "description": entry.description,
                    "priority": entry.priority,
                    "wait_seconds": wait_seconds,
                }
            )
    except Exception as e:
        logger.warning("获取任务队列失败: %s", e)

    return result


# ── LLM 统计 ─────────────────────────────────────────────────────────────────────


@router.get("/llm-stats", summary="LLM 调用统计（按天分组）")
async def get_llm_stats(
    date: str | None = Query(None, description="指定日期 (YYYY-MM-DD)，默认今天"),
    date_from: str | None = Query(None, alias="from", description="起始日期 (YYYY-MM-DD)"),
    date_to: str | None = Query(None, alias="to", description="结束日期 (YYYY-MM-DD)"),
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """返回按天分组的 LLM 调用统计。

    响应格式: [{"date": "YYYY-MM-DD", "stats": [{provider, model, ...}]}]
    按日期降序排列（最新在前）。
    未指定日期参数时，默认返回最近 7 天（避免仅查今天导致历史归档数据不展示）。
    """
    usage_tracker = deps.get("usage_tracker")
    if usage_tracker:
        if date:
            return await usage_tracker.query_by_day(date_from=date, date_to=date)
        # 未指定范围时默认查询最近 7 天
        if not date_from and not date_to:
            from datetime import date as _date
            from datetime import timedelta

            today = _date.today()
            date_from = (today - timedelta(days=6)).isoformat()
            date_to = today.isoformat()
        return await usage_tracker.query_by_day(date_from=date_from, date_to=date_to)

    # 回退：从 LLMEngine 内存统计获取（仅今日）
    from datetime import date as _date

    engine = deps.llm_engine
    stats = engine.get_stats()
    return [{"date": _date.today().isoformat(), "stats": stats.get("providers", [])}]


@router.get("/llm-stats/by-purpose", summary="LLM 调用统计（按 purpose 分桶，按天分组）")
async def get_llm_stats_by_purpose(
    date: str | None = Query(None, description="指定日期 (YYYY-MM-DD)，默认今天"),
    date_from: str | None = Query(None, alias="from", description="起始日期 (YYYY-MM-DD)"),
    date_to: str | None = Query(None, alias="to", description="结束日期 (YYYY-MM-DD)"),
    provider: str | None = Query(None, description="指定 provider，仅返回该 provider 的用途分桶"),
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """返回按天分组、按 purpose 分桶的 LLM 调用统计。

    响应格式: [{"date": "YYYY-MM-DD", "by_purpose": {purpose: {...}}}]
    按日期降序排列（最新在前）。可通过 provider 参数过滤指定服务商。
    """
    usage_tracker = deps.get("usage_tracker")
    if usage_tracker:
        if date:
            return await usage_tracker.query_by_purpose(
                date_from=date, date_to=date, provider=provider
            )
        if not date_from or not date_to:
            from datetime import date as _date
            from datetime import timedelta

            today = _date.today()
            d_from: str = (today - timedelta(days=6)).isoformat()
            d_to: str = today.isoformat()
        else:
            d_from = date_from
            d_to = date_to
        return await usage_tracker.query_by_purpose(
            date_from=d_from, date_to=d_to, provider=provider
        )

    # 回退：仅今日，从 UsageTracker 或内存取
    from datetime import date as _date

    engine = deps.llm_engine
    stats = engine.get_stats()
    today_str = _date.today().isoformat()
    by_purpose: dict[str, Any] = stats.get("cache_hit_by_purpose", {})
    return [{"date": today_str, "by_purpose": by_purpose}]


# ── 监听器 ───────────────────────────────────────────────────────────────────────


@router.get("/env", summary="部署环境自检")
async def get_env_checks(
    deps: AppDependencies = Depends(get_deps),
) -> dict[str, Any]:
    """返回部署环境自检结论（解释器/uv/git/托管方式/更新目标/认证）。

    只读检查，供系统页「版本与更新」卡片展示潜在部署问题（如运行环境不是项目
    .venv、uv 不在 PATH、detached HEAD 导致更新不可用等）。
    """
    from crescent.core.deploy_env import check_environment, summarize

    checks = check_environment(
        config_manager=deps.get("config_manager"), update_service=deps.get("update_service")
    )
    return {"checks": checks, "summary": summarize(checks)}


# ── 日志 ─────────────────────────────────────────────────────────────────────────


@router.get("/logs", summary="获取日志")
async def get_logs(
    limit: int = 200,
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """读取最近的日志条目。"""
    logs: list[dict] = []
    # 使用项目根目录的绝对路径（从 src/crescent/web/routers 向上4级）
    import os

    project_root = Path(os.path.dirname(__file__)).resolve().parent.parent.parent.parent
    log_path = project_root / "logs" / "crescent.log"

    if not log_path.exists():
        return logs

    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()

        # 取最后 limit 行
        recent = lines[-limit:] if len(lines) > limit else lines

        for line in recent:
            line = line.strip()
            if not line:
                continue

            # 解析日志格式: "2026-06-02 10:30:00,123 INFO [module] message"
            level = "INFO"
            timestamp = ""
            message = line

            # 尝试解析级别
            for lvl in ("ERROR", "WARNING", "DEBUG", "INFO"):
                if lvl in line:
                    level = lvl
                    # 尝试提取时间戳
                    parts = line.split(lvl, 1)
                    if parts:
                        timestamp = parts[0].strip().rstrip(",")
                        message = parts[1].strip() if len(parts) > 1 else line
                    break

            logs.append(
                {
                    "timestamp": timestamp,
                    "level": level,
                    "message": message,
                }
            )
    except Exception as e:
        logger.warning("读取日志文件失败: %s", e)

    return logs


@router.get("/logs/export", summary="导出日志")
async def export_logs(
    days: int = 7,
    deps: AppDependencies = Depends(get_deps),
):
    """导出指定天数的日志文件。

    Args:
        days: 导出的天数，最多 7 天（默认）

    Returns:
        FileResponse: 日志文件下载
    """
    from fastapi.responses import FileResponse

    # 限制最大天数
    days = min(max(1, days), 7)

    # 使用项目根目录的绝对路径（从 src/crescent/web/routers 向上4级）
    import os

    project_root = Path(os.path.dirname(__file__)).resolve().parent.parent.parent.parent
    log_dir = project_root / "logs"
    log_files = []

    # 收集当前日志文件和历史轮转文件
    current_log = log_dir / "crescent.log"
    if current_log.exists():
        log_files.append(current_log)

    # 收集历史轮转文件（格式：crescent.log.YYYY-MM-DD）
    import re

    date_pattern = re.compile(r"^crescent\.log\.(\d{4}-\d{2}-\d{2})$")

    if log_dir.exists():
        for file_path in log_dir.iterdir():
            match = date_pattern.match(file_path.name)
            if match:
                log_files.append(file_path)

    # 按日期排序，取最近 N 天的文件
    log_files.sort(key=lambda p: p.name, reverse=True)
    selected_files = log_files[:days]

    if not selected_files:
        raise HTTPException(status_code=404, detail="没有找到日志文件")

    # 合并选中的日志文件内容到临时文件
    import tempfile
    from datetime import datetime

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".txt", delete=False, encoding="utf-8"
    ) as tmp:
        tmp_path = tmp.name
        for log_file in selected_files:
            try:
                with open(log_file, encoding="utf-8", errors="replace") as f:
                    tmp.write(f"\n{'=' * 80}\n")
                    tmp.write(f"# 文件: {log_file.name}\n")
                    tmp.write(f"{'=' * 80}\n\n")
                    tmp.write(f.read())
            except Exception as e:
                tmp.write(f"\n# 读取 {log_file.name} 失败: {e}\n")

    # 生成文件名
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"crescent_logs_{days}days_{timestamp}.txt"

    return FileResponse(
        path=tmp_path,
        filename=filename,
        media_type="text/plain",
        background=None,  # 不删除临时文件，让操作系统清理
    )


# ── 日志 WebSocket 推送控制 ─────────────────────────────────────────────────────


@router.post("/logs/watch/start", summary="启动日志 WebSocket 推送")
async def start_log_watch(
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """启动日志文件监听并通过 WebSocket 推送。

    注意：此接口需要在 WebSocket 连接建立后调用，session_id 从请求头获取。
    """

    # 从 FastAPI request 中获取 session_id（通过 WebSocket 管理器）
    ws_manager = deps.ws_manager
    if not ws_manager:
        raise HTTPException(status_code=500, detail="WebSocket manager not available")

    # 这里需要从当前请求上下文获取 session_id，暂时返回提示
    # 实际实现需要前端在建立 WebSocket 连接后自动启动监听
    return {"status": "ok", "message": "日志监听已启动（由 WebSocket 连接时自动触发）"}


@router.post("/logs/watch/stop", summary="停止日志 WebSocket 推送")
async def stop_log_watch_endpoint(
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """停止日志文件监听。"""
    from crescent.web.ws_event_bridge import stop_all_log_watches

    stop_all_log_watches()
    return {"status": "ok", "message": "日志监听已停止"}
