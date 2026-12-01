"""工作区/会话路由的请求/响应 Pydantic 模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# 电脑能力权限级别枚举（与 computer_access.levels 键一致）
PermissionLevel = Literal["local", "approve", "full"]

# 上下文压缩模式枚举（与 models/workspace.py 的 VALID_COMPRESSION_MODES 一致）
CompressionMode = Literal["task", "chat"]


class WorkspaceCreateRequest(BaseModel):
    """创建工作空间请求。"""

    name: str = Field(..., description="工作空间名称")
    description: str = Field("", description="描述")
    is_default: bool = Field(False, description="是否设为默认")
    persona_id: str | None = Field(None, description="绑定的人设 ID（None=用全局默认人设）")
    prompt_overlay: str = Field("", description="系统提示词叠加（叠加在人设之后）")
    skill_bindings: list[str] | None = Field(None, description="绑定的 Skill 名称")
    tool_bindings: list[str] | None = Field(
        None, description="Tool 黑名单，空/null=不限制，列表内工具不可用"
    )
    permission_level: PermissionLevel = Field("local", description="电脑能力权限级别")
    compression_mode: CompressionMode = Field(
        "task", description="上下文压缩模式（task=任务粒度 / chat=轮粒度）"
    )
    user_memory_visible: bool = Field(
        False,
        description="是否可见用户级（全局）记忆；系统工作区恒可见且不可修改",
    )


class WorkspaceUpdateRequest(BaseModel):
    """更新工作空间请求。"""

    name: str | None = None
    description: str | None = None
    is_default: bool | None = None
    persona_id: str | None = None
    prompt_overlay: str | None = None
    skill_bindings: list[str] | None = None
    tool_bindings: list[str] | None = Field(
        None, description="Tool 黑名单，空/null=不限制，列表内工具不可用"
    )
    permission_level: PermissionLevel | None = Field(
        None, description="电脑能力权限级别（approve 仅非系统工作区可选）"
    )
    compression_mode: CompressionMode | None = Field(
        None, description="上下文压缩模式（task=任务粒度 / chat=轮粒度）"
    )
    user_memory_visible: bool | None = Field(
        None,
        description="是否可见用户级（全局）记忆（仅非系统工作区可改）",
    )


class SessionCreateRequest(BaseModel):
    """手动创建会话请求。"""

    workspace_id: str = Field(..., description="关联的 workspace ID")
    channel_type: str = Field("web", description="渠道类型")
