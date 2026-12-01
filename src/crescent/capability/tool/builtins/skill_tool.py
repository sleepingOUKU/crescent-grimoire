"""Skill tool — LLM-driven skill activation (progressive disclosure).

This tool allows the LLM to discover and activate skills on demand,
rather than having the system auto-match and inject skill content.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.models.tool import ToolCallResult, ToolMeta

logger = logging.getLogger(__name__)


def _build_available_skills_xml(skill_manager) -> str:
    """Build XML listing of available skills for tool docstring injection."""
    if not skill_manager:
        return "<available_skills />"

    skills = skill_manager.get_all_skills()
    # Only include skills supporting user_command (scheduled/event skills are system-managed)
    user_skills = [s for s in skills if "user_command" in s.trigger_types and s.enabled]

    root = ET.Element("available_skills")
    for s in user_skills:
        skill_el = ET.SubElement(root, "skill")
        ET.SubElement(skill_el, "name").text = s.name
        ET.SubElement(skill_el, "description").text = s.description or s.title or s.name
    ET.indent(root)
    return ET.tostring(root, encoding="unicode")


class SkillTool(BaseTool):
    """Execute a skill within the main conversation.

    When users ask you to perform tasks, check if any of the available skills below
    can help complete the task more effectively.
    - Invoke using this tool with the skill name only.
    - Only use skills listed in <available_skills> below.
    - Do not invoke a skill that is already running.
    """

    def __init__(self, skill_manager=None) -> None:
        self._skill_manager = skill_manager

    def _build_description(self) -> str:
        """Build description with embedded available skills XML."""
        skills_xml = _build_available_skills_xml(self._skill_manager)
        return (
            "Execute a skill within the main conversation. "
            "When users ask you to perform tasks, check if any of the available skills below "
            "can help complete the task more effectively. "
            "Invoke using this tool with the skill name only. "
            "Only use skills listed in <available_skills> below. "
            "Do not invoke a skill that is already running.\n\n"
            f"{skills_xml}"
        )

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="skill",
            capability_tags=["interaction"],
            description=self._build_description(),
            category="general",
            keywords=["skill", "技能", "activate", "激活"],
            param_schema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "The skill name to activate (from available_skills list)",
                    },
                },
                "required": ["name"],
            },
            is_core=True,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        name = params.get("name", "").strip()
        if not name:
            return ToolCallResult(success=False, error="Skill name is required")

        # Get skill_manager from extras (injected at runtime)
        skill_manager = ctx.extras.get("skill_manager") or self._skill_manager
        if not skill_manager:
            return ToolCallResult(
                success=False,
                error="Skill system not available (skill_manager not configured)",
            )

        skill = skill_manager.get_skill(name)
        if skill is None:
            available = [s.name for s in skill_manager.get_all_skills()]
            return ToolCallResult(
                success=False,
                error=f"Skill '{name}' not found. Available skills: {', '.join(available) or 'none'}",  # noqa: E501
            )

        if not skill.enabled:
            return ToolCallResult(
                success=False,
                error=f"Skill '{name}' is disabled",
            )

        # Return the full skill instructions (progressive disclosure: loaded on demand)
        content = skill_manager.get_skill_content(name)
        if not content:
            return ToolCallResult(
                success=True,
                result=f"Skill '{name}' activated (no instructions content available).",
            )

        # Prepend skill metadata for context
        header_lines = [
            f"[Skill Activated: {skill.name}]",
            f"Description: {skill.description or skill.title}",
        ]
        header_lines.append("---")
        header_lines.append("")

        return ToolCallResult(
            success=True,
            result="\n".join(header_lines) + content,
        )
