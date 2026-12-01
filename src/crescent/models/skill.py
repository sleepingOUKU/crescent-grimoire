"""Skill metadata models."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# kebab-case 校验：小写字母 + 数字 + 连字符，不以 - 开头/结尾，无连续 --
_KEBAB_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")

# 合法的触发方式（一个技能可同时支持多种）
VALID_TRIGGER_TYPES = ("user_command", "scheduled", "event")


def validate_kebab(name: str) -> bool:
    """校验 name 是否符合 kebab-case 规范。"""
    if not name or len(name) > 64:
        return False
    if "--" in name:
        return False
    return bool(_KEBAB_RE.match(name))


@dataclass
class SkillMeta:
    """Skill 元数据 — 从 YAML Front Matter 解析。

    兼容 Anthropic Agent Skills 开放标准（2025-12）。
    """

    name: str = ""
    title: str = ""
    version: str = "1.0.0"
    tags: list[str] = field(default_factory=list)
    trigger_types: list[str] = field(default_factory=lambda: ["user_command"])
    schedule_cron: str | None = None
    required_tools: list[str] = field(default_factory=list)
    description: str = ""
    applicable_tasks: list[str] = field(default_factory=list)
    file_path: str = ""
    source: str = "builtin"  # "builtin" | "plugin" | "user" | "auto_generated" | "imported"
    enabled: bool = True
    # ── 开放标准扩展字段 ──
    metadata: dict = field(default_factory=dict)  # 自定义键值对（author/version/category/tags 等）
    # ── 运行时依赖状态（不持久化，加载时计算） ──
    _missing_tools: list[str] = field(default_factory=list, repr=False)  # 缺失的工具名
