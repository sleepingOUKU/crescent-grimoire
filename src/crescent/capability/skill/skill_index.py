"""Skill index — in-memory inverted index for fast matching."""

from __future__ import annotations

from crescent.models.skill import SkillMeta


class SkillIndex:
    """Skill 内存索引 — 启动时构建，运行时只读。

    仅存储 SkillMeta（name + tags + applicable_tasks），约 50 bytes/skill。
    """

    def __init__(self) -> None:
        self._skills: dict[str, SkillMeta] = {}
        self._tag_index: dict[str, list[str]] = {}  # tag -> [skill_name]
        self._keyword_index: dict[str, list[str]] = {}

    def build(self, skills: list[SkillMeta]) -> None:
        """从 Skill 列表构建索引。"""
        self._skills.clear()
        self._tag_index.clear()
        self._keyword_index.clear()
        for skill in skills:
            self.add(skill)

    def add(self, skill: SkillMeta) -> None:
        """添加单个 Skill 到索引。"""
        self._skills[skill.name] = skill
        # Tag index
        for tag in skill.tags:
            if tag not in self._tag_index:
                self._tag_index[tag] = []
            if skill.name not in self._tag_index[tag]:
                self._tag_index[tag].append(skill.name)
        # Keyword index from applicable_tasks and description
        keywords: list[str] = list(skill.applicable_tasks)
        if skill.description:
            keywords.extend(skill.description.lower().split())
        for kw in keywords:
            kw_lower = kw.lower().strip()
            if kw_lower and len(kw_lower) > 1:
                if kw_lower not in self._keyword_index:
                    self._keyword_index[kw_lower] = []
                if skill.name not in self._keyword_index[kw_lower]:
                    self._keyword_index[kw_lower].append(skill.name)

    def remove(self, name: str) -> None:
        """从索引移除 Skill。"""
        skill = self._skills.pop(name, None)
        if skill:
            for tag_list in self._tag_index.values():
                if name in tag_list:
                    tag_list.remove(name)
            for kw_list in self._keyword_index.values():
                if name in kw_list:
                    kw_list.remove(name)

    def search_by_tag(self, tags: list[str]) -> list[SkillMeta]:
        """按标签搜索。"""
        name_scores: dict[str, int] = {}
        for tag in tags:
            for skill_name in self._tag_index.get(tag, []):
                name_scores[skill_name] = name_scores.get(skill_name, 0) + 1
        if not name_scores:
            return []
        sorted_names = sorted(name_scores.keys(), key=lambda n: name_scores[n], reverse=True)
        return [self._skills[n] for n in sorted_names if n in self._skills]

    def search_by_keyword(self, keyword: str) -> list[SkillMeta]:
        """按关键词搜索。"""
        tokens = keyword.lower().split()
        name_scores: dict[str, int] = {}
        for token in tokens:
            for kw, skill_names in self._keyword_index.items():
                if token in kw or kw in token:
                    for skill_name in skill_names:
                        name_scores[skill_name] = name_scores.get(skill_name, 0) + 1
        if not name_scores:
            return []
        sorted_names = sorted(name_scores.keys(), key=lambda n: name_scores[n], reverse=True)
        return [self._skills[n] for n in sorted_names if n in self._skills]

    def get(self, name: str) -> SkillMeta | None:
        return self._skills.get(name)

    def get_all(self) -> list[SkillMeta]:
        return list(self._skills.values())
