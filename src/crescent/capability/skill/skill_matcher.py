"""Skill matcher — finds the best skill for a given input."""

from __future__ import annotations

import re

from crescent.capability.skill.skill_index import SkillIndex
from crescent.models.skill import SkillMeta


class SkillMatcher:
    """Skill 匹配器 — 两级匹配策略：精确 → 标签。

    语义匹配（embedding）未实现，第三级恒返回无匹配。
    """

    def __init__(self, skill_index: SkillIndex) -> None:
        self._index = skill_index

    def find(self, user_input: str) -> tuple[SkillMeta | None, float]:
        """匹配最佳 Skill，返回 (skill, confidence)。

        confidence: 1.0 = 精确匹配, 0.8 = 标签匹配, 0.0 = 无匹配
        """
        # Priority 1: exact match
        skill = self._exact_match(user_input)
        if skill is not None:
            return skill, 1.0

        # Priority 2: tag match
        skill, confidence = self._tag_match(user_input)
        if skill is not None and confidence > 0:
            return skill, confidence

        # 无语义匹配（P2+ 未实现）
        return None, 0.0

    def _exact_match(self, user_input: str) -> SkillMeta | None:
        """优先级 1: Skill.name 或 applicable_tasks 字符串匹配。"""
        input_lower = user_input.lower()
        for skill in self._index.get_all():
            if not skill.enabled:
                continue
            if skill.name.lower() in input_lower:
                return skill
            for task in skill.applicable_tasks:
                if task.lower() in input_lower:
                    return skill
        return None

    def _tag_match(self, user_input: str) -> tuple[SkillMeta | None, float]:
        """优先级 2: 输入分词 vs Skill.tags 重叠计算。"""
        tokens = set(re.split(r"[\s,;.!?，；。！？]+", user_input.lower()))
        tokens = {t for t in tokens if len(t) > 1}

        best_skill: SkillMeta | None = None
        best_score: float = 0.0

        for skill in self._index.get_all():
            if not skill.enabled:
                continue
            skill_tags = {t.lower() for t in skill.tags}
            overlap = tokens & skill_tags
            if len(overlap) >= 2 or (len(overlap) >= 1 and len(skill_tags) <= 2):
                score = 0.8 * min(1.0, len(overlap) / max(len(skill_tags), 1))
                if score > best_score:
                    best_score = score
                    best_skill = skill

        return best_skill, best_score
