"""记忆路由的请求/响应 Pydantic 模型。"""

from __future__ import annotations

import re
from datetime import date

from pydantic import BaseModel, Field, field_validator

_DAY_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _validate_day(value: str | None) -> str | None:
    """校验 `YYYY-MM-DD` 日期字段（`None` / 空串按「未填」处理）。

    时效判定用的是 `is_expired` / `filter_expired` 的**字符串比较**
    （见 docs/审查与方案/25 §11.2 #3）：入口不拦非法格式，比较会静默失效
    （例如 `"2026/10/14"` 永远不等于任何 `YYYY-MM-DD`），所以宁可在入口报 422。
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return ""
    if not _DAY_PATTERN.match(text):
        raise ValueError("日期格式必须为 YYYY-MM-DD")
    try:
        date.fromisoformat(text)
    except ValueError as exc:  # 例如 2026-02-30
        raise ValueError("不是合法日期") from exc
    return text


class MemoryCreateRequest(BaseModel):
    """添加记忆请求。"""

    type: str = Field(
        default="fact",
        description="记忆类型(语义类别): preference/fact/habit/correction/relationship；"
        "项目/用户归属由 scope 表达而非类型",
    )
    value: str = Field(default="", description="记忆内容")
    tags: list[str] = Field(default_factory=list, description="检索标签")
    importance: int = Field(default=3, ge=1, le=5, description="重要度 1-5（静态，写入时判定）")
    pinned: bool = Field(
        default=False,
        description="是否必现（长期置顶）：用户显式「记住」的条目，不参与竞争、独立预算注入",
    )
    occurred_at: str | None = Field(
        default=None,
        description="事实发生时间 YYYY-MM-DD（事件型 fact 填写；状态型/偏好/习惯留空）",
    )
    valid_until: str | None = Field(
        default=None,
        description="有效期至 YYYY-MM-DD（只在用户明确说了期限时填）；到期后不再注入，结算时归档",
    )
    scope: str = Field(default="user", description="归属: user/workspace")
    workspace_id: str | None = Field(
        default=None,
        description="workspace 归属时必填，指定目标工作区；user 归属时忽略",
    )

    @field_validator("occurred_at", "valid_until", mode="before")
    @classmethod
    def _check_day(cls, value: str | None) -> str | None:
        return _validate_day(value)


class MemoryUpdateRequest(BaseModel):
    """编辑记忆请求（所有字段可选）。

    `weight` 不在编辑范围内：权重由命中信号派生（见 docs/审查与方案/25 §9.4）。
    `status` 只允许在 `active` / `archived` 之间流转（`active` = 复活归档条目，
    `archived` = 手动退役）；`deleted` 走删除接口，不在此处。
    """

    type: str | None = None
    value: str | None = None
    tags: list[str] | None = None
    importance: int | None = Field(default=None, ge=1, le=5)
    pinned: bool | None = None
    occurred_at: str | None = None
    valid_until: str | None = None
    status: str | None = Field(
        default=None,
        description="状态流转：active（复活归档条目）/ archived（手动退役）",
    )
    scope: str | None = None
    workspace_id: str | None = Field(
        default=None,
        description="scope 变更为 workspace 时必填，指定目标工作区",
    )

    @field_validator("occurred_at", "valid_until", mode="before")
    @classmethod
    def _check_day(cls, value: str | None) -> str | None:
        return _validate_day(value)

