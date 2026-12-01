"""人设域 Web 请求/响应模型（集中于此，router 仅 import）。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class PersonaListItem(BaseModel):
    """人设列表项。"""

    id: str
    name: str
    created_at: str
    updated_at: str
    is_default: bool = False
    content_preview: str = ""


class PersonaListResponse(BaseModel):
    """人设列表响应。"""

    personas: list[PersonaListItem]
    total: int


class PersonaDetailResponse(BaseModel):
    """人设详情响应。"""

    id: str
    name: str
    created_at: str
    updated_at: str
    is_default: bool = False
    content: str


class PersonaCreateRequest(BaseModel):
    """创建人设请求。

    注意：人设正文使用字段名 ``content``（Markdown 格式），
    而非 ``body``。示例：
        {"name": "温柔辅导老师", "content": "## 角色定位\\n你是一位..."}
    """

    name: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="人设名称",
        json_schema_extra={"example": "温柔辅导老师"},
    )
    content: str = Field(
        ...,
        min_length=1,
        description="人设正文内容（Markdown 格式，使用字段名 content 而非 body）",
        json_schema_extra={"example": "## 角色定位\n你是一位温柔耐心的学习辅导老师。"},
    )


class PersonaUpdateRequest(BaseModel):
    """更新人设请求。"""

    name: str = Field(..., min_length=1, max_length=100, description="人设名称")
    content: str = Field(..., min_length=1, description="人设正文内容（Markdown格式）")


class ActivatePersonaResponse(BaseModel):
    """激活人设响应。"""

    success: bool
    message: str
    persona_id: str


class PersonaGenerateRequest(BaseModel):
    """AI生成人设内容请求。"""

    description: str = Field(..., min_length=1, max_length=1000, description="角色描述")


class PersonaGenerateResponse(BaseModel):
    """AI生成人设内容响应。"""

    content: str
