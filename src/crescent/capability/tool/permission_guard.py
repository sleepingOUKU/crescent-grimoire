"""电脑能力权限级别门控 — 共享判定逻辑。

可见性层（tool_assembler）与执行兜底层（tool_manager.execute）使用
同一判定函数，确保注册给 LLM 的工具与实际可执行的工具一致。
"""

from __future__ import annotations

import logging

from crescent.models.tool import ToolMeta

logger = logging.getLogger(__name__)

# 合法权限级别枚举
VALID_LEVELS = ("local", "approve", "full")


def is_tool_allowed(meta: ToolMeta, level_cfg: dict) -> bool:
    """判定工具在某级别配置下是否可用。

    规则: 可用 ⟺ （任一 capability_tags ∈ capabilities，或 "*" ∈ capabilities，
    或工具名 ∈ extra_allow）且工具名 ∉ extra_deny。
    无标签工具仅在 capabilities 含 "*" 时可用（默认仅 full，保守策略）。
    """
    extra_deny = set(level_cfg.get("extra_deny") or [])
    if meta.name in extra_deny:
        return False
    extra_allow = set(level_cfg.get("extra_allow") or [])
    if meta.name in extra_allow:
        return True
    caps = set(level_cfg.get("capabilities") or [])
    if "*" in caps:
        return True
    return bool(set(meta.capability_tags or []) & caps)


def get_level_config(ca_config: dict, level: str) -> dict | None:
    """返回指定级别的配置段；未知级别返回 None（调用方决定回退）。"""
    levels = ca_config.get("levels", {}) or {}
    cfg = levels.get(level)
    if cfg is None and level not in levels:
        logger.warning("未知的电脑能力权限级别: %s（合法值: %s）", level, VALID_LEVELS)
    return cfg


def get_denied_tool_names(registry, ca_config: dict, level: str) -> set[str]:
    """返回指定级别下不允许使用的工具名集合（供组装层剔除）。

    未知级别视为不限制（配置层已由枚举校验兜底，此处优先可用性）。
    """
    level_cfg = get_level_config(ca_config, level)
    if level_cfg is None:
        return set()
    return {t.name for t in registry.get_all() if not is_tool_allowed(t.meta, level_cfg)}
