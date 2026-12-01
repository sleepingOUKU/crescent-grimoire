"""Skill manager — discovers, loads, and manages Skills."""

from __future__ import annotations

import logging
import re
from pathlib import Path

import yaml

from crescent.core.event_bus import EventBus
from crescent.models.skill import VALID_TRIGGER_TYPES, SkillMeta, validate_kebab

logger = logging.getLogger(__name__)


class SkillManager:
    """Skill 管理器 — 扫描目录、解析 YAML Front Matter、管理启停。

    Skill 来源: builtin / custom / auto_generated / plugin bundled

    目录职责（两类别混用会污染仓库，勿合并）：

    - **只读扫描目录**（``skill_dirs``）：随仓库分发的技能资产，如
      ``<project_root>/skills``（其下 ``builtin/`` 内置、``custom/`` 手工编写后提交）。
    - **可写用户目录**（``user_skills_dir``）：运行时通过 Web API 创建 / 导入的技能，
      属于用户数据，默认落在数据根目录下的 ``skills/``（跟随 ``CRESCENT_DATA_DIR``）。
      测试因此写入临时目录，不会往项目文件夹添加测试数据。
    """

    def __init__(
        self,
        skill_dirs: list[str],
        event_bus: EventBus,
        user_skills_dir: str | Path | None = None,
    ) -> None:
        from crescent.core.paths import resolve_path, skills_dir

        self._dirs = [str(d) for d in skill_dirs]
        # 可写用户技能目录：缺省 = <数据根>/skills（测试隔离靠 CRESCENT_DATA_DIR）
        self._user_dir = (
            skills_dir() if user_skills_dir is None else resolve_path(user_skills_dir)
        )
        if str(self._user_dir) not in self._dirs:
            # 排在最后：同名技能以用户目录为准（与插件「用户覆盖内置」一致）
            self._dirs.append(str(self._user_dir))
        self._event_bus = event_bus
        self._skills: dict[str, SkillMeta] = {}
        self._skill_contents: dict[str, str] = {}  # name -> markdown body

    @property
    def user_skills_dir(self) -> Path:
        """运行时创建 / 导入技能的落盘目录（可注入，默认数据根下 skills/）。"""
        return self._user_dir

    @property
    def scan_dirs(self) -> list[str]:
        """全部扫描 / 定位目录（只读资产目录 + 用户目录）。

        工具层据此定位技能自带的 scripts/ 等资源，须与实际扫描范围一致。
        """
        return list(self._dirs)

    def discover(self) -> list[SkillMeta]:
        """扫描所有来源目录，解析 YAML Front Matter，构建索引。"""
        discovered: list[SkillMeta] = []
        for d in self._dirs:
            dir_path = Path(d)
            if not dir_path.is_dir():
                continue
            for skill_file in dir_path.rglob("SKILL.md"):
                try:
                    meta = self.load_skill(str(skill_file))
                    discovered.append(meta)
                except Exception as e:
                    logger.warning("Failed to load skill from %s: %s", skill_file, e)
        logger.info("Discovered %d skills from %d directories", len(discovered), len(self._dirs))
        return discovered

    def load_skill(self, path: str) -> SkillMeta:
        """解析单个 SKILL.md 的 Front Matter + 正文。"""
        content = Path(path).read_text(encoding="utf-8")
        meta_dict: dict = {}
        body = content

        # Parse YAML Front Matter
        match = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)", content, re.DOTALL)
        if match:
            try:
                meta_dict = yaml.safe_load(match.group(1)) or {}
            except yaml.YAMLError as e:
                logger.warning("YAML parse error in %s: %s", path, e)
                meta_dict = {}
            body = match.group(2)

        # 解析 metadata 自定义键值对
        skill_metadata = meta_dict.get("metadata", {}) or {}

        # 解析 trigger_types（列表声明，一个技能可同时支持多种触发方式）
        raw_triggers = meta_dict.get("trigger_types", [])
        if isinstance(raw_triggers, str):
            raw_triggers = [t.strip() for t in raw_triggers.split(",")]
        trigger_types = [str(t).strip() for t in raw_triggers if str(t).strip()]
        trigger_types = [t for t in trigger_types if t in VALID_TRIGGER_TYPES]
        if not trigger_types:
            trigger_types = ["user_command"]

        skill_name = meta_dict.get("name", Path(path).parent.name)
        # 强制 kebab-case 校验
        if not validate_kebab(skill_name):
            logger.warning(
                "Skill name '%s' is not kebab-case in %s, attempting auto-convert",
                skill_name,
                path,
            )
            skill_name = skill_name.replace("_", "-").lower()
            if not validate_kebab(skill_name):
                logger.error(
                    "Skill name '%s' cannot be converted to kebab-case, skipping", skill_name
                )

        skill = SkillMeta(
            name=skill_name,
            title=meta_dict.get("title", ""),
            version=str(meta_dict.get("version", "1.0.0")),
            tags=meta_dict.get("tags", []),
            trigger_types=trigger_types,
            schedule_cron=meta_dict.get("schedule_cron"),
            required_tools=meta_dict.get("required_tools", []),
            description=meta_dict.get("description", ""),
            applicable_tasks=meta_dict.get("applicable_tasks", []),
            file_path=path,
            source=meta_dict.get("source", "builtin"),
            enabled=meta_dict.get("enabled", True),
            metadata=skill_metadata,
        )
        self._skills[skill.name] = skill
        self._skill_contents[skill.name] = body.strip()
        return skill

    def unload_skill(self, name: str) -> None:
        self._skills.pop(name, None)
        self._skill_contents.pop(name, None)

    def get_skill(self, name: str) -> SkillMeta | None:
        return self._skills.get(name)

    def get_all_skills(self) -> list[SkillMeta]:
        return [s for s in self._skills.values() if s.enabled]

    def get_skill_content(self, name: str) -> str:
        """读取完整 Markdown 正文（不含 Front Matter）。"""
        if name in self._skill_contents:
            return self._skill_contents[name]
        skill = self._skills.get(name)
        if skill and skill.file_path:
            content = Path(skill.file_path).read_text(encoding="utf-8")
            match = re.match(r"^---\s*\n.*?\n---\s*\n(.*)", content, re.DOTALL)
            body = match.group(1).strip() if match else content.strip()
            self._skill_contents[name] = body
            return body
        return ""

    def enable_skill(self, name: str) -> None:
        skill = self._skills.get(name)
        if skill:
            skill.enabled = True

    def disable_skill(self, name: str) -> None:
        skill = self._skills.get(name)
        if skill:
            skill.enabled = False

    def register_skill(self, skill: SkillMeta) -> None:
        """运行时注册新 Skill。"""
        self._skills[skill.name] = skill

    def create_skill(
        self,
        name: str,
        title: str = "",
        description: str = "",
        tags: list[str] | None = None,
        trigger_types: list[str] | None = None,
        applicable_tasks: list[str] | None = None,
        required_tools: list[str] | None = None,
        metadata: dict | None = None,
        content: str = "",
        source: str = "custom",
    ) -> SkillMeta:
        """创建新 Skill：写入 SKILL.md 文件并注册到内存索引。"""
        import yaml

        # 写入可写用户目录（非仓库资产目录）
        base_dir = self._user_dir
        base_dir.mkdir(parents=True, exist_ok=True)
        skill_dir = base_dir / name
        skill_dir.mkdir(parents=True, exist_ok=True)

        # 构建 YAML Front Matter（对齐 Anthropic 开放标准）
        front_matter = {
            "name": name,
            "title": title or name,
            "version": "1.0.0",
            "description": description,
            "tags": tags or [],
            "trigger_types": trigger_types or ["user_command"],
            "applicable_tasks": applicable_tasks or [],
            "required_tools": required_tools or [],
            "source": source,
            "enabled": True,
        }
        # 可选字段：仅在有值时写入
        if metadata:
            front_matter["metadata"] = metadata
        yaml_str = yaml.dump(
            front_matter, allow_unicode=True, default_flow_style=False, sort_keys=False
        )
        full_content = f"---\n{yaml_str}---\n\n{content}"

        skill_path = skill_dir / "SKILL.md"
        skill_path.write_text(full_content, encoding="utf-8")
        logger.info("Created skill '%s' at %s", name, skill_path)

        # 解析并注册
        meta = self.load_skill(str(skill_path))
        # 重建 SkillIndex
        self._rebuild_index()
        return meta

    def update_skill(
        self,
        name: str,
        title: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        trigger_types: list[str] | None = None,
        applicable_tasks: list[str] | None = None,
        required_tools: list[str] | None = None,
        metadata: dict | None = None,
        content: str | None = None,
    ) -> SkillMeta | None:
        """更新已有 Skill：重写 SKILL.md 文件并刷新内存索引。"""
        import yaml

        skill = self._skills.get(name)
        if not skill:
            return None

        # 读取现有内容，仅更新提供的字段
        skill_path = Path(skill.file_path) if skill.file_path else None
        if not skill_path or not skill_path.exists():
            return None

        # 重新构建 Front Matter
        front_matter = {
            "name": name,
            "title": title if title is not None else skill.title,
            "version": skill.version,
            "description": description if description is not None else skill.description,
            "tags": tags if tags is not None else skill.tags,
            "trigger_types": trigger_types
            if trigger_types is not None
            else skill.trigger_types,
            "applicable_tasks": applicable_tasks
            if applicable_tasks is not None
            else skill.applicable_tasks,
            "required_tools": required_tools
            if required_tools is not None
            else skill.required_tools,
            "source": skill.source,
            "enabled": skill.enabled,
        }
        # 可选字段
        final_metadata = metadata if metadata is not None else skill.metadata
        if final_metadata:
            front_matter["metadata"] = final_metadata

        # 保留原有内容（如果未提供新内容）
        final_content = content if content is not None else self._skill_contents.get(name, "")

        yaml_str = yaml.dump(
            front_matter, allow_unicode=True, default_flow_style=False, sort_keys=False
        )
        full_content = f"---\n{yaml_str}---\n\n{final_content}"

        skill_path.write_text(full_content, encoding="utf-8")
        logger.info("Updated skill '%s' at %s", name, skill_path)

        # 重新加载并注册
        meta = self.load_skill(str(skill_path))
        self._rebuild_index()
        return meta

    def import_skill(self, content: str, source: str = "imported", tool_registry=None) -> SkillMeta:
        """从 SKILL.md 内容导入 Skill：写入文件并注册到内存索引。

        Args:
            content: SKILL.md 文件内容。
            source: 来源标识（imported）。
            tool_registry: 可选，用于验证 required_tools 是否存在。
                          如果提供且有缺失工具，自动设置 enabled=false。
        """
        import re

        import yaml as _yaml

        # 解析 Front Matter 获取 name
        match = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)", content, re.DOTALL)
        if not match:
            raise ValueError("无效的 SKILL.md 格式：缺少 YAML Front Matter")

        meta_dict = _yaml.safe_load(match.group(1)) or {}
        name = meta_dict.get("name", "")
        if not name:
            raise ValueError("SKILL.md 的 YAML Front Matter 中缺少 name 字段")

        # 强制设置 source
        meta_dict["source"] = source

        # 验证 required_tools，如果有缺失则设置 enabled=false
        required_tools = meta_dict.get("required_tools", [])
        if tool_registry and required_tools:
            all_tool_names = {t.name for t in tool_registry.get_all()}
            missing = [t for t in required_tools if t not in all_tool_names]
            if missing:
                meta_dict["enabled"] = False
                logger.warning(
                    "Imported skill '%s' has missing tools %s, disabled",
                    name,
                    missing,
                )

        yaml_str = _yaml.dump(
            meta_dict, allow_unicode=True, default_flow_style=False, sort_keys=False
        )
        body = match.group(2)
        full_content = f"---\n{yaml_str}---\n\n{body}"

        # 写入文件（可写用户目录，非仓库资产目录）
        base_dir = self._user_dir
        base_dir.mkdir(parents=True, exist_ok=True)
        skill_dir = base_dir / name
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_path = skill_dir / "SKILL.md"
        skill_path.write_text(full_content, encoding="utf-8")
        logger.info("Imported skill '%s' at %s", name, skill_path)

        meta = self.load_skill(str(skill_path))
        self._rebuild_index()
        return meta

    def delete_skill(self, name: str) -> bool:
        """删除 Skill：从磁盘和内存中移除。

        仅允许删除技能自己的目录；若 SKILL.md 直接位于技能根目录下，
        则只删除文件本身，避免误删整个技能根目录。
        """
        import shutil

        skill = self._skills.get(name)
        if not skill:
            return False

        # 删除磁盘文件
        if skill.file_path:
            skill_file = Path(skill.file_path)
            skill_dir = skill_file.parent
            root_dirs = {Path(d).resolve() for d in self._dirs}
            if skill_dir.resolve() in root_dirs:
                # SKILL.md 直接放在根目录下，仅删除文件本身
                if skill_file.exists():
                    skill_file.unlink()
                    logger.info("Deleted skill file: %s", skill_file)
            elif skill_dir.exists():
                shutil.rmtree(skill_dir)
                logger.info("Deleted skill directory: %s", skill_dir)

        # 从内存移除
        self.unload_skill(name)
        self._rebuild_index()
        return True

    def _rebuild_index(self) -> None:
        """重建 SkillIndex 和 SkillMatcher。"""
        if not hasattr(self, "_matcher"):
            return
        from crescent.capability.skill.skill_index import SkillIndex
        from crescent.capability.skill.skill_matcher import SkillMatcher

        all_skills = list(self._skills.values())
        index = SkillIndex()
        index.build(all_skills)
        self._matcher = SkillMatcher(index)
        logger.info("Skill index rebuilt: %d skills", len(all_skills))

    def attach_matcher(self, matcher) -> None:
        """公开：装配 SkillMatcher（替代外部直改 _matcher 私有属性）。"""
        self._matcher = matcher

    def validate_dependencies(self, tool_registry) -> dict[str, dict]:
        """验证所有 Skill 的 required_tools 依赖状态。

        Args:
            tool_registry: ToolRegistry 实例，用于检查工具是否存在。

        Returns:
            {skill_name: {"available": [...], "missing": [...]}}
        """
        results: dict[str, dict] = {}
        all_tool_names = {t.name for t in tool_registry.get_all()}

        for skill in self._skills.values():
            available: list[str] = []
            missing: list[str] = []

            for tool_name in skill.required_tools:
                if tool_name in all_tool_names:
                    available.append(tool_name)
                else:
                    missing.append(tool_name)

            # 更新 Skill 的运行时状态
            skill._missing_tools = missing

            if missing:
                logger.warning(
                    "Skill '%s' has %d missing tools: %s",
                    skill.name,
                    len(missing),
                    missing,
                )

            results[skill.name] = {
                "available": available,
                "missing": missing,
            }

        return results

    def get_skill_dependency_status(self, name: str) -> dict | None:
        """获取单个 Skill 的依赖状态。"""
        skill = self._skills.get(name)
        if not skill:
            return None
        return {
            "required_tools": skill.required_tools,
            "available": [t for t in skill.required_tools if t not in skill._missing_tools],
            "missing": skill._missing_tools,
        }
