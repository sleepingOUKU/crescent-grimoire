"""技能路由的请求/响应 Pydantic 模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ToggleRequest(BaseModel):
    """技能启用/禁用请求。"""

    enabled: bool = True


class SkillGenerateRequest(BaseModel):
    """AI 生成技能草稿请求。"""

    description: str = Field(..., description="技能需求描述（自然语言）")


class SkillCreateRequest(BaseModel):
    """创建技能请求。"""

    name: str
    title: str = ""
    description: str = ""
    tags: list[str] = []
    trigger_types: list[str] = ["user_command"]
    applicable_tasks: list[str] = []
    required_tools: list[str] = []
    metadata: dict = {}
    content: str = ""
