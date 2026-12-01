"""配置路由的请求/响应 Pydantic 模型。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ThemeResponse(BaseModel):
    """主题响应。"""

    theme: str = Field(..., description="当前主题: light / dark")


class ThemeUpdateRequest(BaseModel):
    """主题更新请求。"""

    theme: str = Field(..., description="目标主题: light / dark")


class ConfigUpdateRequest(BaseModel):
    """部分配置更新请求（所有字段可选）。"""

    llm: dict[str, Any] | None = None
    providers: dict[str, Any] | None = None
    models: dict[str, Any] | None = None
    llm_routing: dict[str, Any] | None = None
    intent: dict[str, Any] | None = None
    compression: dict[str, Any] | None = None
    task: dict[str, Any] | None = None
    auth: dict[str, Any] | None = None
    reply_splitting: dict[str, Any] | None = None
    search: dict[str, Any] | None = None
    computer_access: dict[str, Any] | None = None


class TestLLMRequest(BaseModel):
    """LLM 连接测试请求。"""

    model: str | None = Field(
        None,
        description="要测试的模型名（models 配置的 key）；缺省时按路由表测试 agent_loop",
    )


class TestLLMResponse(BaseModel):
    """LLM 连接测试响应。"""

    success: bool
    error: str | None = None
    latency_ms: int | None = None


class TestSearchRequest(BaseModel):
    """搜索 provider 连接测试请求。"""

    provider: str = Field(..., description="provider 名（如 tavily / doubao / bocha）")


class TestSearchResponse(BaseModel):
    """搜索 provider 连接测试响应。"""

    success: bool
    error: str | None = None
    latency_ms: int | None = None
    results_count: int | None = None
