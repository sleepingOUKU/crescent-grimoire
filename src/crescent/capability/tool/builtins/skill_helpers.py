"""Skill helper tools — read and run for progressive disclosure.

These tools support the Skill system's progressive disclosure pattern:
- `skill_read`: Read reference documents from skill directories
- `skill_run`: Execute scripts from skill directories

Security: Both tools enforce path whitelist validation to prevent
accessing files outside skill directories.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.models.tool import ToolCallResult, ToolMeta

logger = logging.getLogger(__name__)

# Maximum file size for read tool (32 KB)
_MAX_READ_SIZE = 32 * 1024


def _get_skill_roots(ctx: ToolContext) -> list[Path]:
    """Get allowed skill directory roots from context.

    来源优先级：

    1. ``extras["skill_dirs"]`` —— main.py 注入的 ``SkillManager.scan_dirs``
       （只读仓库资产目录 + 可写用户目录）；
    2. 回退到 ``extras["skill_manager"].scan_dirs`` —— 允许只传 manager 的调用方
       （如单测）仍然可用。

    两个来源都基于 ``SkillManager`` 的实际扫描范围，因此白名单不会与扫描目录脱节；
    用户技能目录跟随数据根（``CRESCENT_DATA_DIR``），测试下自动指向临时目录。
    """
    skill_dirs = ctx.extras.get("skill_dirs")
    if not skill_dirs:
        manager = ctx.extras.get("skill_manager")
        skill_dirs = getattr(manager, "scan_dirs", None) or []
    return [Path(d) for d in skill_dirs if Path(d).is_dir()]


def _is_valid_skill_path(path: str, ctx: ToolContext) -> tuple[bool, str]:
    """Validate that path is absolute and within a skill directory.

    Returns:
        (is_valid, error_message)
    """
    p = Path(path)
    if not p.is_absolute():
        return False, f"Path must be absolute: {path}"

    # Resolve symlinks for security check
    try:
        resolved = p.resolve()
    except (OSError, ValueError) as e:
        return False, f"Invalid path: {e}"

    skill_roots = _get_skill_roots(ctx)
    for root in skill_roots:
        try:
            resolved.relative_to(root.resolve())
            return True, ""
        except ValueError:
            continue

    return False, f"Path not within any skill directory: {path}"


class SkillReadTool(BaseTool):
    """Read reference documents from skill directories.

    Used for progressive disclosure: read files from references/ subdirectory
    of a skill after activating it via the skill tool.
    """

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="skill_read",
            capability_tags=["interaction"],
            description=(
                "Read a file from a skill's directory (e.g., references/ or scripts/). "
                "Use after activating a skill to load additional documentation or data. "
                "Path must be absolute and within a skill directory."
            ),
            category="general",
            keywords=["read", "skill", "reference", "document", "file"],
            param_schema={
                "type": "object",
                "properties": {
                    "absolute_path": {
                        "type": "string",
                        "description": "Absolute path to the file within a skill directory",
                    },
                },
                "required": ["absolute_path"],
            },
            is_core=True,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        path_str = params.get("absolute_path", "").strip()
        if not path_str:
            return ToolCallResult(success=False, error="absolute_path is required")

        is_valid, error = _is_valid_skill_path(path_str, ctx)
        if not is_valid:
            return ToolCallResult(success=False, error=f"Path not authorized: {error}")

        p = Path(path_str)
        if not p.exists():
            return ToolCallResult(success=False, error=f"File not found: {path_str}")
        if not p.is_file():
            return ToolCallResult(success=False, error=f"Not a file: {path_str}")

        try:
            content = p.read_text(encoding="utf-8")
            if len(content) > _MAX_READ_SIZE:
                content = (
                    content[:_MAX_READ_SIZE]
                    + f"\n\n[TRUNCATED: file too large, {len(content)} chars total]"
                )
            return ToolCallResult(
                success=True,
                result=f"[File: {path_str}]\n\n{content}",
            )
        except UnicodeDecodeError:
            return ToolCallResult(success=False, error=f"File is not valid UTF-8 text: {path_str}")
        except Exception as e:
            return ToolCallResult(success=False, error=f"Failed to read file: {e}")


@dataclass
class RunResult:
    """Result of running a script."""

    stdout: str
    stderr: str
    return_code: int


class SkillRunTool(BaseTool):
    """Execute scripts from skill directories.

    Used for progressive disclosure: run scripts from scripts/ subdirectory
    of a skill after activating it via the skill tool.
    """

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="skill_run",
            capability_tags=["execution"],
            description=(
                "Execute a Python script from a skill's directory (e.g., scripts/). "
                "Use after activating a skill to run its bundled scripts. "
                "Path must be absolute and within a skill directory. "
                "Script runs with the skill directory as working directory."
            ),
            category="general",
            keywords=["run", "skill", "script", "execute", "python"],
            param_schema={
                "type": "object",
                "properties": {
                    "absolute_path": {
                        "type": "string",
                        "description": "Absolute path to the Python script within a skill directory",  # noqa: E501
                    },
                    "arguments": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional arguments to pass to the script",
                    },
                },
                "required": ["absolute_path"],
            },
            is_core=True,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        path_str = params.get("absolute_path", "").strip()
        if not path_str:
            return ToolCallResult(success=False, error="absolute_path is required")

        is_valid, error = _is_valid_skill_path(path_str, ctx)
        if not is_valid:
            return ToolCallResult(success=False, error=f"Path not authorized: {error}")

        p = Path(path_str)
        if not p.exists():
            return ToolCallResult(success=False, error=f"Script not found: {path_str}")
        if not p.is_file():
            return ToolCallResult(success=False, error=f"Not a file: {path_str}")
        if not p.suffix == ".py":
            return ToolCallResult(
                success=False,
                error=f"Only Python scripts (.py) are supported, got: {p.suffix}",
            )

        arguments = params.get("arguments", [])
        if not isinstance(arguments, list):
            return ToolCallResult(success=False, error="arguments must be a list")

        try:
            # Run script with skill directory as working directory
            skill_dir = p.parent
            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, str(p), *arguments],
                capture_output=True,
                text=True,
                cwd=str(skill_dir),
                timeout=60,  # 60 second timeout
                env={**__import__("os").environ, "PYTHONPATH": str(skill_dir)},
            )

            output_parts = []
            if result.stdout:
                output_parts.append(f"[stdout]\n{result.stdout}")
            if result.stderr:
                output_parts.append(f"[stderr]\n{result.stderr}")
            output_parts.append(f"[return_code: {result.returncode}]")

            output = "\n".join(output_parts)
            success = result.returncode == 0

            return ToolCallResult(
                success=success,
                result=output if success else None,
                error=output if not success else None,
            )

        except subprocess.TimeoutExpired:
            return ToolCallResult(success=False, error=f"Script timed out (60s): {path_str}")
        except Exception as e:
            return ToolCallResult(success=False, error=f"Failed to run script: {e}")


# Need asyncio for to_thread
import asyncio  # noqa: E402
