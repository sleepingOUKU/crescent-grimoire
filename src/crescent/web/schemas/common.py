"""通用请求/响应 Pydantic 模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ErrorResponse(BaseModel):
    """统一错误响应格式。

    所有 API 错误（HTTPException / 参数校验失败 / 未预期异常）均由全局异常处理器
    转为此格式（见 web/app.py _setup_exception_handlers），前端提示时优先展示 detail。
    """

    error: str = Field(..., description="错误摘要")
    detail: str | None = Field(None, description="面向用户的错误详情，前端优先展示")
    trace_id: str | None = Field(None, description="请求链路 ID，便于排查日志")
