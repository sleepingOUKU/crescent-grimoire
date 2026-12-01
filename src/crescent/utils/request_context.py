"""请求上下文 — 基于 contextvars 的 trace_id / call_context 追踪机制。

提供类似 Java SLF4J MDC 的能力，为每次请求生成唯一 trace_id，
自动注入到日志中，便于跨模块追踪同一请求的完整链路。

核心组件:
    1. `trace_id_var`: ContextVar，保存当前 asyncio task 的 trace_id
    2. `TraceIdFilter`: logging.Filter，将 trace_id 注入到每条 LogRecord
    3. `set_trace_id` / `get_trace_id` / `clear_trace_id`: 上下文管理工具
    4. `trace_context`: 上下文管理器，自动设置和清理 trace_id
    5. `CallContext` + `set_call_context` / `get_call_context` / `clear_call_context`:
       AgentLoop 迭代归属（task/session/loop/parent），供 LLM/工具日志串联用

设计要点:
    - 使用 contextvars 而非 threading.local，兼容 asyncio（每个 task 独立）
    - trace_id 为 8 位短串（uuid4 前 8 位），便于日志阅读
    - 非请求场景（如定时任务、渠道消息）可手动调用 set_trace_id 初始化
    - trace_id（per-HTTP 请求）与 CallContext（per-AgentLoop 迭代）是两个正交维度：
      前者追踪「一次外部请求的完整链路」，后者回答「这次 LLM/工具调用属于哪个任务、
      哪个会话、哪一轮循环」。CallContext **不做** logging.Filter 全局注入——只由
      LLM/工具打印点显式取值，避免污染大量无关日志行。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

# 当前请求的 trace_id（asyncio task 级别隔离）
trace_id_var: ContextVar[str | None] = ContextVar("trace_id", default=None)


def generate_trace_id() -> str:
    """生成 8 位短 trace_id（uuid4 前 8 位十六进制）。"""
    return uuid.uuid4().hex[:8]


def get_trace_id() -> str | None:
    """获取当前上下文的 trace_id，未设置时返回 None。"""
    return trace_id_var.get()


def set_trace_id(trace_id: str | None = None) -> str:
    """设置当前上下文的 trace_id。

    Args:
        trace_id: 指定 trace_id，不传则自动生成。

    Returns:
        实际设置的 trace_id。
    """
    if trace_id is None:
        trace_id = generate_trace_id()
    trace_id_var.set(trace_id)
    return trace_id


def clear_trace_id() -> None:
    """清空当前上下文的 trace_id。"""
    trace_id_var.set(None)


class TraceIdFilter(logging.Filter):
    """日志过滤器 — 将 trace_id 注入到每条 LogRecord。

    作为 logging.Filter 使用，注册到 handler 或 logger 后，
    所有日志记录都会自动带上 `record.trace_id` 属性，
    可在日志格式中使用 `%(trace_id)s` 占位符输出。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        trace_id = trace_id_var.get()
        # 未设置 trace_id 时显示 "-"，保持日志列对齐
        record.trace_id = trace_id if trace_id else "-"
        return True


@contextmanager
def trace_context(trace_id: str | None = None) -> Iterator[str]:
    """trace_id 上下文管理器 — 自动设置和清理。

    适用场景:
        - 非 HTTP 请求的入口（定时任务、渠道消息、WebSocket 等）
        - 测试代码中需要模拟 trace_id

    示例:
        with trace_context() as tid:
            logger.info("处理定时任务")  # 日志自动带上 trace_id

    Args:
        trace_id: 指定 trace_id，不传则自动生成。

    Yields:
        实际设置的 trace_id。
    """
    token = trace_id_var.set(trace_id or generate_trace_id())
    try:
        yield trace_id_var.get()
    finally:
        trace_id_var.reset(token)


# ── CallContext：AgentLoop 迭代归属（task/session/loop/parent） ──────────────────
@dataclass(frozen=True, slots=True)
class CallContext:
    """一次 AgentLoop 迭代的归属信息。

    LLM 引擎拿不到 task/session/loop（调用方只传 messages/tools），因此通过
    ContextVar 隐式传递，让 ``llm_request.log`` / ``llm_response.log`` 能与
    ``crescent.log``、``tool_call.log`` 用同一组键串联。

    缺失字段统一在格式化时显示为 ``-``（与 trace_id 占位习惯一致）。
    """

    task_id: str = ""
    session_id: str = ""
    loop_index: int = -1
    parent_task_id: str = ""

    @property
    def task(self) -> str:
        """任务 id 的日志字段值（缺失为 ``-``）。"""
        return self.task_id or "-"

    @property
    def session(self) -> str:
        """会话 id 的日志字段值（缺失为 ``-``）。"""
        return self.session_id or "-"

    @property
    def loop(self) -> str:
        """循环轮次的日志字段值（未设置时为 ``-``）。"""
        return str(self.loop_index) if self.loop_index >= 0 else "-"

    @property
    def parent(self) -> str:
        """父任务 id 的日志字段值（无父任务时为 ``-``）。"""
        return self.parent_task_id or "-"


# 当前 AgentLoop 迭代的归属信息（asyncio task 级别隔离）
call_context_var: ContextVar[CallContext | None] = ContextVar("call_context", default=None)


def set_call_context(
    *,
    task_id: str = "",
    session_id: str = "",
    loop_index: int = -1,
    parent_task_id: str = "",
) -> None:
    """覆盖式写入当前上下文的归属信息（每轮 AgentLoop 入口调用）。

    覆盖而非追加：同一 asyncio task 内串行跑多轮/多任务时，后一次写入即最新归属，
    不会残留上一轮的值。子 Agent 在自己的 loop 入口调用本函数即可覆盖从父任务
    继承来的值（``asyncio.create_task`` 会复制上下文）。
    """
    call_context_var.set(
        CallContext(
            task_id=task_id,
            session_id=session_id,
            loop_index=loop_index,
            parent_task_id=parent_task_id,
        )
    )


def get_call_context() -> CallContext:
    """读取当前上下文的归属信息；未设置时返回全空的 ``CallContext``。"""
    return call_context_var.get() or CallContext()


def clear_call_context() -> None:
    """清空当前上下文的归属信息（任务结束时调用，避免泄漏到后续复用同一 asyncio task 的流程）。"""
    call_context_var.set(None)
