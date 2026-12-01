"""Web 中间件 — 请求级追踪与处理。

当前提供:
    - TraceMiddleware: 为每个 HTTP 请求生成/传递 trace_id，
      并通过响应头 X-Trace-Id 返回给客户端。

设计文档: docs/设计文档/Web层.md §8
"""

from __future__ import annotations

import logging

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from crescent.utils.request_context import (
    clear_trace_id,
    generate_trace_id,
    set_trace_id,
)

logger = logging.getLogger(__name__)

# 客户端可传入的 trace_id 请求头（不区分大小写由 starlette 处理）
_TRACE_ID_HEADER = "X-Trace-Id"


class TraceMiddleware(BaseHTTPMiddleware):
    """请求追踪中间件 — 为每个 HTTP 请求注入 trace_id。

    行为:
        1. 优先使用客户端传入的 `X-Trace-Id` 请求头（便于上下游链路追踪）
        2. 未传入时自动生成 8 位短 trace_id
        3. 将 trace_id 写入 contextvar，贯穿整个请求处理链路
        4. 响应时通过 `X-Trace-Id` 头返回，便于前端联调
        5. 请求结束后清理 contextvar，避免污染下一个请求

    配合 `crescent.utils.request_context.TraceIdFilter` 使用，
    所有日志记录都会自动带上 `%(trace_id)s` 字段。
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        # 1. 解析或生成 trace_id
        client_trace_id = request.headers.get(_TRACE_ID_HEADER, "").strip()
        trace_id = client_trace_id if client_trace_id else generate_trace_id()
        set_trace_id(trace_id)

        # 2. 记录请求入口（便于排查慢请求/异常请求）
        logger.info(
            "[%s] %s %s",
            trace_id,
            request.method,
            request.url.path,
        )

        try:
            response = await call_next(request)
        except Exception:
            # 异常时也记录，方便定位
            logger.exception("[%s] 请求处理异常", trace_id)
            raise
        finally:
            # 3. 清理 contextvar（asyncio task 复用场景下避免泄漏）
            clear_trace_id()

        # 4. 响应头回传 trace_id（前端/下游可记录）
        response.headers[_TRACE_ID_HEADER] = trace_id
        return response
