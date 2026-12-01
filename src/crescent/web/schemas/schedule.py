"""定时任务域 Web 请求/响应模型（集中于此，router 仅 import）。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from crescent.models.constants import OWNER_USER_ID


class ScheduleCreateRequest(BaseModel):
    """创建定时任务请求。"""

    name: str = Field(..., description="任务名称", examples=["早安问候"])
    task_type: str = Field("recurring", description="任务类型: once | recurring")
    instruction: str = Field("", description="指导文本 — 发送给 LLM 的指令内容")
    cron_expression: str = Field("", description="cron 表达式 (recurring 类型)")
    run_at: str | None = Field(None, description="指定执行时间 ISO 8601 (once 类型)")
    max_runs: int = Field(0, description="最大执行次数 (0=无限)")
    skill_name: str = Field("", description="关联 Skill 名称 (可选提示)")
    user_id: str = Field(OWNER_USER_ID, description="目标用户 ID（单人助手固定为唯一用户）")
    target_channel: str = Field(
        "auto",
        description="目标投递渠道: auto(自动选择，按最近活跃渠道) / web / qq / wechat(直推)",
    )
    enabled: bool = Field(True, description="是否启用")
    metadata: dict[str, Any] = Field(default_factory=dict, description="扩展参数")


class ScheduleUpdateRequest(BaseModel):
    """更新定时任务请求（所有字段可选）。"""

    name: str | None = None
    task_type: str | None = None
    instruction: str | None = None
    cron_expression: str | None = None
    run_at: str | None = None
    max_runs: int | None = None
    skill_name: str | None = None
    target_channel: str | None = None
    enabled: bool | None = None
    metadata: dict[str, Any] | None = None


class ScheduleResponse(BaseModel):
    """定时任务响应。"""

    schedule_id: str
    name: str
    task_type: str = "recurring"
    instruction: str = ""
    cron_expression: str = ""
    run_at: str | None = None
    max_runs: int = 0
    skill_name: str = ""
    enabled: bool
    user_id: str
    target_channel: str
    last_run: str | None = None
    next_run: str | None = None
    trigger_count: int = 0
    last_error: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ScheduleGenerateRequest(BaseModel):
    """AI 生成定时任务草稿请求。"""

    description: str = Field(..., description="定时任务需求描述（自然语言）")


class PresetResponse(BaseModel):
    """预设定时任务响应。"""

    name: str
    task_type: str
    cron_expression: str = ""
    run_at: str | None = None
    instruction: str = ""
    skill_name: str = ""
    category: str = "daily"
    description: str = ""
    enabled: bool = False
    target_channel: str = "web"
