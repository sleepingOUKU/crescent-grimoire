"""WebSocket 事件桥接器 — 将 EventBus 事件转发到 WebSocket 频道。

将后端任务执行事件（TASK_STARTED / TASK_COMPLETED / AGENT_LOOP_END 等）
自动桥接到 WebSocket 的 system 频道和 task:{task_id} 频道，
使前端能实时感知任务生命周期与执行细节。

调用链路:
    EventBus.publish(event_type, data)
    → bridge callback(data)
    → WebSocketManager.broadcast(channel, event_type, data)
    → 前端 ws-client.js 接收
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from crescent.core.event_bus import EventType

if TYPE_CHECKING:
    from crescent.core.event_bus import EventBus
    from crescent.web.websocket import WebSocketManager

logger = logging.getLogger(__name__)


def setup_ws_event_bridge(event_bus: EventBus, ws_manager: WebSocketManager) -> None:
    """注册 EventBus → WebSocket 桥接回调。

    订阅任务生命周期 + AgentLoop 事件，转发到 WebSocket system 频道。
    """
    _register_task_lifecycle_events(event_bus, ws_manager)
    _register_realtime_events(event_bus, ws_manager)
    _register_sub_agent_events(event_bus, ws_manager)
    _register_log_watch_callbacks(ws_manager)

    logger.info("WebSocket 事件桥接器已注册: 26 个事件类型 + 日志监听回调")


def _register_task_lifecycle_events(event_bus: EventBus, ws_manager: WebSocketManager) -> None:
    """任务生命周期 / 工具执行 / 审批 / 用户输入事件 → system 频道。"""

    async def on_task_started(data: dict | None) -> None:
        await ws_manager.broadcast("system", "task_started", data or {})

    async def on_task_completed(data: dict | None) -> None:
        await ws_manager.broadcast("system", "task_completed", data or {})

    async def on_task_failed(data: dict | None) -> None:
        await ws_manager.broadcast("system", "task_failed", data or {})

    async def on_task_cancelled(data: dict | None) -> None:
        await ws_manager.broadcast("system", "task_cancelled", data or {})

    async def on_agent_loop_end(data: dict | None) -> None:
        """每轮 AgentLoop 结束时推送到 system 频道（含 loop 摘要）。"""
        if not data:
            return
        task_id = data.get("task_id", "")
        loop_summary = {
            "task_id": task_id,
            "loop_index": data.get("loop_index", 0),
            "tool_name": data.get("tool_name", ""),
            "tool_success": data.get("tool_success", False),
            "thinking_result": (data.get("thinking_result", "") or "")[:200],
            "token_usage": data.get("token_usage", 0),
            # 本轮输入 token（上下文占用）+ 任务累计 token，
            # 供前端在 agent 循环中实时刷新 token 展示
            "prompt_tokens": data.get("prompt_tokens", 0),
            "total_tokens": data.get("total_tokens", 0),
            # 子任务标记：非空表示这是子 Agent 的循环事件，
            # 其上下文占用与父任务无关，前端不应据此刷新父会话指示器
            "parent_id": data.get("parent_id", ""),
        }
        await ws_manager.broadcast("system", "task_loop_progress", loop_summary)
        # 同时推送到 task:{task_id} 频道（供详情页订阅）
        if task_id:
            await ws_manager.broadcast(f"task:{task_id}", "loop_progress", loop_summary)

    async def on_agent_task_start(data: dict | None) -> None:
        await ws_manager.broadcast("system", "agent_task_start", data or {})

    async def on_agent_task_end(data: dict | None) -> None:
        await ws_manager.broadcast("system", "agent_task_end", data or {})

    async def on_tool_execute_start(data: dict | None) -> None:
        if data and data.get("task_id"):
            await ws_manager.broadcast("system", "tool_execute_start", data)

    async def on_tool_execute_end(data: dict | None) -> None:
        if data and data.get("task_id"):
            await ws_manager.broadcast("system", "tool_execute_end", data)

    async def on_queue_status_update(data: dict | None) -> None:
        await ws_manager.broadcast("system", "queue_status", data or {})

    async def on_approval_needed(data: dict | None) -> None:
        """工具审批请求推送（前端显示审批弹窗）。"""
        await ws_manager.broadcast("system", "approval_needed", data or {})

    async def on_approval_resolved(data: dict | None) -> None:
        """工具审批结果推送。"""
        await ws_manager.broadcast("system", "approval_resolved", data or {})

    async def on_customer_input_needed(data: dict | None) -> None:
        """customer_input 用户输入请求推送（前端渲染交互卡片）。"""
        await ws_manager.broadcast("system", "customer_input_needed", data or {})

    async def on_customer_input_resolved(data: dict | None) -> None:
        """customer_input 作答/超时结果推送。"""
        await ws_manager.broadcast("system", "customer_input_resolved", data or {})

    # 注册回调
    event_bus.subscribe(EventType.TASK_STARTED, on_task_started)
    event_bus.subscribe(EventType.TASK_COMPLETED, on_task_completed)
    event_bus.subscribe(EventType.TASK_FAILED, on_task_failed)
    event_bus.subscribe(EventType.TASK_CANCELLED, on_task_cancelled)
    event_bus.subscribe(EventType.AGENT_LOOP_END, on_agent_loop_end)
    event_bus.subscribe(EventType.AGENT_TASK_START, on_agent_task_start)
    event_bus.subscribe(EventType.AGENT_TASK_END, on_agent_task_end)
    event_bus.subscribe(EventType.TOOL_EXECUTE_START, on_tool_execute_start)
    event_bus.subscribe(EventType.TOOL_EXECUTE_END, on_tool_execute_end)
    event_bus.subscribe(EventType.QUEUE_STATUS_UPDATE, on_queue_status_update)
    event_bus.subscribe(EventType.APPROVAL_NEEDED, on_approval_needed)
    event_bus.subscribe(EventType.APPROVAL_RESOLVED, on_approval_resolved)
    event_bus.subscribe(EventType.CUSTOMER_INPUT_NEEDED, on_customer_input_needed)
    event_bus.subscribe(EventType.CUSTOMER_INPUT_RESOLVED, on_customer_input_resolved)


def _register_realtime_events(event_bus: EventBus, ws_manager: WebSocketManager) -> None:
    """实时通信事件 → system 频道（部分附带 session/task 子频道）。"""

    async def on_chat_message(data: dict | None) -> None:
        """对话消息推送（前端实时更新对话列表）。"""
        await ws_manager.broadcast("system", "chat_message", data or {})
        session_id = (data or {}).get("session_id", "")
        if session_id:
            await ws_manager.broadcast(f"session:{session_id}", "chat_message", data or {})

    async def on_task_progress(data: dict | None) -> None:
        """任务进度推送（前端实时更新任务状态）。"""
        await ws_manager.broadcast("system", "task_progress", data or {})
        task_id = (data or {}).get("task_id", "")
        if task_id:
            await ws_manager.broadcast(f"task:{task_id}", "task_progress", data or {})

    async def on_memory_changed(data: dict | None) -> None:
        """记忆变更推送（前端刷新记忆列表）。"""
        await ws_manager.broadcast("system", "memory_changed", data or {})

    async def on_schedule_changed(data: dict | None) -> None:
        """定时任务变更推送（前端刷新日程列表）。"""
        await ws_manager.broadcast("system", "schedule_changed", data or {})

    async def on_config_changed(data: dict | None) -> None:
        """配置变更推送（前端刷新设置页）。"""
        await ws_manager.broadcast("system", "config_changed", data or {})

    event_bus.subscribe(EventType.CHAT_MESSAGE, on_chat_message)
    event_bus.subscribe(EventType.TASK_PROGRESS, on_task_progress)
    event_bus.subscribe(EventType.MEMORY_CHANGED, on_memory_changed)
    event_bus.subscribe(EventType.SCHEDULE_CHANGED, on_schedule_changed)
    event_bus.subscribe(EventType.CONFIG_CHANGED, on_config_changed)


def _register_sub_agent_events(event_bus: EventBus, ws_manager: WebSocketManager) -> None:
    """子 Agent 事件 → system 频道 + task:{parent_task_id} 子频道。"""

    async def on_sub_agent_start(data: dict | None) -> None:
        """子 Agent 启动事件推送。"""
        await ws_manager.broadcast("system", "sub_agent_start", data or {})
        task_id = (data or {}).get("parent_task_id", "")
        if task_id:
            await ws_manager.broadcast(f"task:{task_id}", "sub_agent_start", data or {})

    async def on_sub_agent_progress(data: dict | None) -> None:
        """子 Agent 进度推送。"""
        await ws_manager.broadcast("system", "sub_agent_progress", data or {})
        task_id = (data or {}).get("parent_task_id", "")
        if task_id:
            await ws_manager.broadcast(f"task:{task_id}", "sub_agent_progress", data or {})

    async def on_sub_agent_end(data: dict | None) -> None:
        """子 Agent 完成事件推送。"""
        await ws_manager.broadcast("system", "sub_agent_end", data or {})
        task_id = (data or {}).get("parent_task_id", "")
        if task_id:
            await ws_manager.broadcast(f"task:{task_id}", "sub_agent_end", data or {})

    async def on_sub_agents_batch_start(data: dict | None) -> None:
        """批量子 Agent 启动事件推送。"""
        await ws_manager.broadcast("system", "sub_agents_batch_start", data or {})
        task_id = (data or {}).get("parent_task_id", "")
        if task_id:
            await ws_manager.broadcast(f"task:{task_id}", "sub_agents_batch_start", data or {})

    async def on_sub_agents_batch_end(data: dict | None) -> None:
        """批量子 Agent 完成事件推送。"""
        await ws_manager.broadcast("system", "sub_agents_batch_end", data or {})
        task_id = (data or {}).get("parent_task_id", "")
        if task_id:
            await ws_manager.broadcast(f"task:{task_id}", "sub_agents_batch_end", data or {})

    async def on_sub_agent_stream(data: dict | None) -> None:
        """子 Agent 流式事件转发（token 级，前端实时渲染子 Agent 执行过程）。"""
        await ws_manager.broadcast("system", "sub_agent_stream", data or {})
        task_id = (data or {}).get("parent_task_id", "")
        if task_id:
            await ws_manager.broadcast(f"task:{task_id}", "sub_agent_stream", data or {})

    event_bus.subscribe(EventType.SUB_AGENT_START, on_sub_agent_start)
    event_bus.subscribe(EventType.SUB_AGENT_PROGRESS, on_sub_agent_progress)
    event_bus.subscribe(EventType.SUB_AGENT_END, on_sub_agent_end)
    event_bus.subscribe(EventType.SUB_AGENTS_BATCH_START, on_sub_agents_batch_start)
    event_bus.subscribe(EventType.SUB_AGENTS_BATCH_END, on_sub_agents_batch_end)
    event_bus.subscribe(EventType.SUB_AGENT_STREAM, on_sub_agent_stream)


def _register_log_watch_callbacks(ws_manager: WebSocketManager) -> None:
    """注册频道订阅/退订/断开回调，联动日志文件监听。

    重要：日志监听**不能挂在 system 频道上**。聊天页为了接收
    task_started/task_completed 等事件必然订阅 system，若日志监听随
    system 订阅启动，会把每轮 LLM 请求/响应、工具结果的调试日志（即便已
    截断为预览、降级到 DEBUG，单任务仍可达数千行）灌进聊天页 WebSocket，
    占满浏览器主线程，导致流式气泡多秒不更新（表现为「result 渲染卡死，
    任务完成整表刷新才恢复」）。
    注：这些调试 dump 现已改为截断预览 + 降级 DEBUG（完整内容由 observability
    观测日志承担），但常开后仍较冗长，故日志监听依旧不能绑 system 频道。

    监听生命周期绑定「`logs` 频道的活跃订阅者集合」，而非单个连接：
    - 首个订阅者 → 启动（复用）唯一 watcher；
    - 最后一个订阅者离开（退订 / 断开）→ 取消 watcher。
    """

    def _on_logs_subscribe(connection_id: str, ws_mgr: WebSocketManager) -> None:
        start_log_watch(connection_id, ws_mgr)

    def _on_logs_unsubscribe(connection_id: str, ws_mgr: WebSocketManager) -> None:
        stop_log_watch(connection_id)

    def _on_disconnect(connection_id: str) -> None:
        """连接断开等价于该连接所有订阅失效（含 logs）。"""
        stop_log_watch(connection_id)

    ws_manager.register_channel_callback("logs", _on_logs_subscribe)
    ws_manager.register_unsubscribe_callback("logs", _on_logs_unsubscribe)
    ws_manager.register_disconnect_callback(_on_disconnect)


# ── 日志文件监听器 ───────────────────────────────────────────────────────────────

import asyncio  # noqa: E402
import logging.handlers  # noqa: E402
import os  # noqa: E402
from pathlib import Path  # noqa: E402

logger = logging.getLogger(__name__)

# 全局状态：
# - `logs` 频道活跃订阅者集合（connection_id）；集合为空时 watcher 应终止；
# - 唯一的共享 watcher 任务（所有订阅者共用，避免多连接各起一个 tail）。
_log_subscribers: set[str] = set()
_log_watch_task: asyncio.Task[None] | None = None

# 日志实时推送单条上限（字符数）：防止全量 LLM dump 单条上百 KB 阻塞前端
_MAX_LOG_MESSAGE_CHARS = 4000


def get_log_file_path() -> Path:
    """获取日志文件的绝对路径。"""
    project_root = Path(os.path.dirname(__file__)).resolve().parent.parent.parent
    return project_root / "logs" / "crescent.log"


def _parse_log_line(line: str) -> dict[str, str] | None:
    """解析单行日志为 {timestamp, level, message}；空行返回 None。"""
    line = line.strip()
    if not line:
        return None
    level = "INFO"
    timestamp = ""
    message = line
    for lvl in ("ERROR", "WARNING", "DEBUG", "INFO"):
        if lvl in line:
            level = lvl
            parts = line.split(lvl, 1)
            if parts:
                timestamp = parts[0].strip().rstrip(",")
                message = parts[1].strip() if len(parts) > 1 else line
            break
    # 单行长度上限：日志含全量 LLM dump 时单条可达上百 KB，
    # 实时查看器无需整段，截断可避免单条 WS 消息过大阻塞主线程。
    if len(message) > _MAX_LOG_MESSAGE_CHARS:
        message = message[:_MAX_LOG_MESSAGE_CHARS] + " …[truncated]"
    return {"timestamp": timestamp, "level": level, "message": message}


def _is_rotated(log_path: Path, handle: Any) -> bool:
    """判定日志是否发生轮转（inode 变化）。

    `TimedRotatingFileHandler` 午夜会把 crescent.log rename 为
    crescent.log.YYYY-MM-DD 并新建同名文件；此时旧句柄指向的 inode 不再
    是路径当前指向的 inode，需重开并从新文件开头读，否则会静默漏推送。
    """
    try:
        st = os.stat(log_path)
        cur = os.fstat(handle.fileno())
    except (FileNotFoundError, OSError):
        return False
    if st.st_ino and cur.st_ino and st.st_ino != cur.st_ino:
        return True
    return st.st_dev != cur.st_dev


async def watch_log_file(ws_manager: WebSocketManager) -> None:
    """监听日志文件变化并推送到 WebSocket（单 watcher，多订阅者共享）。

    生命周期由 `start_log_watch` / `stop_log_watch` 通过订阅者计数控制，
    取消（task.cancel）即终止。文件轮转后重开新文件；文件被删除时保持
    待命，等文件重新出现后从头推送。
    """
    log_path = get_log_file_path()
    handle: Any = None
    first_open = True
    try:
        while True:
            # 1. 确保句柄可用（不存在/被删则待命，等文件回来）
            if handle is None:
                try:
                    handle = open(log_path, encoding="utf-8", errors="replace")
                except (FileNotFoundError, OSError):
                    await asyncio.sleep(1.0)
                    continue
                # 首次打开跳到末尾（不重放历史）；轮转/重建后从头读（不漏行）
                if first_open:
                    handle.seek(0, 2)
                    first_open = False
                else:
                    handle.seek(0)
                logger.info("日志文件监听已连接: %s", log_path)

            # 2. 轮转 / 截断 / 删除检测
            try:
                os.stat(log_path)
            except FileNotFoundError:
                # 文件被删除/移走：关闭句柄，待命等文件重新出现（不终止监听）
                handle.close()
                handle = None
                await asyncio.sleep(1.0)
                continue
            except OSError:
                pass

            if _is_rotated(log_path, handle):
                handle.close()
                handle = None
                continue
            try:
                if os.fstat(handle.fileno()).st_size < handle.tell():
                    handle.seek(0)  # 文件被截断，回到开头
            except OSError:
                pass

            # 3. 读取新行并推送
            line = handle.readline()
            if not line:
                await asyncio.sleep(0.5)  # 无新内容时等待
                continue

            payload = _parse_log_line(line)
            if payload is not None:
                await ws_manager.broadcast("logs", "log", payload)

    except asyncio.CancelledError:
        # 取消/停机：向上抛出以结束任务（finally 负责关闭句柄）
        raise
    except Exception as e:
        logger.error("日志文件监听失败: %s", e)
    finally:
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass


def _cancel_log_watch_task() -> None:
    """取消共享 watcher 任务（若有）。"""
    global _log_watch_task
    task = _log_watch_task
    _log_watch_task = None
    if task is not None and not task.done():
        task.cancel()


def start_log_watch(connection_id: str, ws_manager: WebSocketManager) -> bool:
    """登记一个 `logs` 订阅者；首个订阅者触发 watcher 启动。"""
    global _log_watch_task
    _log_subscribers.add(connection_id)
    if _log_watch_task is None or _log_watch_task.done():
        _log_watch_task = asyncio.create_task(
            watch_log_file(ws_manager), name="log-watch"
        )
        logger.info("日志监听已启动 (订阅者=%d)", len(_log_subscribers))
    return True


def stop_log_watch(connection_id: str) -> bool:
    """注销一个 `logs` 订阅者；订阅者归零时终止 watcher。"""
    existed = connection_id in _log_subscribers
    _log_subscribers.discard(connection_id)
    if not _log_subscribers:
        _cancel_log_watch_task()
        logger.info("日志监听已停止（无订阅者）")
    return existed


def stop_all_log_watches() -> None:
    """强制停止所有日志监听（管理接口 / 优雅停机）。"""
    _log_subscribers.clear()
    _cancel_log_watch_task()
