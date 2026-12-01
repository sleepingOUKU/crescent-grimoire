"""技能发现测试 — 验证内置与自定义技能可被 SkillManager 发现。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from crescent.capability.skill.skill_manager import SkillManager

# 项目根目录
_PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestSkillsDiscovery:
    """验证技能目录中的技能可被正确发现和解析。"""

    @pytest.fixture
    def skill_manager(self):
        """创建 SkillManager，扫描内置和自定义技能目录。"""
        builtin_dir = _PROJECT_ROOT / "skills" / "builtin"
        custom_dir = _PROJECT_ROOT / "skills" / "custom"
        mgr = SkillManager(
            [str(builtin_dir), str(custom_dir)],
            AsyncMock(),
        )
        return mgr

    def test_discover_all_skills(self, skill_manager):
        """验证所有技能可被发现。"""
        discovered = skill_manager.discover()
        names = {s.name for s in discovered}

        expected_skills = [
            "code-analyzer",
            "example-skill",
            "file-helper",
            "reminder-creator",
            "system-doctor",
            "writing-assistant",
        ]

        for name in expected_skills:
            assert name in names, f"技能 '{name}' 未被发现"

    def test_reminder_creator_meta(self, skill_manager):
        """测试 reminder-creator 元数据。"""
        skill_manager.discover()
        skill = skill_manager.get_skill("reminder-creator")
        assert skill is not None
        assert "schedule_manager" in skill.required_tools
        assert skill.source == "builtin"

    def test_system_doctor_meta(self, skill_manager):
        """测试 system-doctor 元数据。"""
        skill_manager.discover()
        skill = skill_manager.get_skill("system-doctor")
        assert skill is not None
        assert "system_info" in skill.required_tools
        assert "process_manager" in skill.required_tools

    def test_code_analyzer_meta(self, skill_manager):
        """测试 code-analyzer 元数据。"""
        skill_manager.discover()
        skill = skill_manager.get_skill("code-analyzer")
        assert skill is not None
        assert len(skill.tags) >= 3
        assert "file_read" in skill.required_tools

    def test_file_helper_meta(self, skill_manager):
        """测试 file-helper 元数据。"""
        skill_manager.discover()
        skill = skill_manager.get_skill("file-helper")
        assert skill is not None
        assert "file_list" in skill.required_tools
        assert "file_move" in skill.required_tools
        assert "file_read" in skill.required_tools

    def test_writing_assistant_meta(self, skill_manager):
        """测试 writing-assistant 元数据。"""
        skill_manager.discover()
        skill = skill_manager.get_skill("writing-assistant")
        assert skill is not None
        assert skill.source == "custom"
        assert len(skill.tags) >= 3
        assert "text_analyzer" in skill.required_tools

    def test_skill_contents_not_empty(self, skill_manager):
        """验证技能正文内容非空。"""
        skill_manager.discover()
        new_skills = [
            "code-analyzer", "file-helper",
            "reminder-creator", "system-doctor", "writing-assistant",
        ]
        for name in new_skills:
            content = skill_manager.get_skill_content(name)
            assert content, f"技能 '{name}' 正文为空"
            assert len(content) > 100, f"技能 '{name}' 正文过短 ({len(content)} chars)"

    def test_all_skills_enabled(self, skill_manager):
        """所有技能默认启用。"""
        discovered = skill_manager.discover()
        for skill in discovered:
            assert skill.enabled is True, f"技能 '{skill.name}' 应该默认启用"

    def test_skill_count(self, skill_manager):
        """技能总数应 >= 6（5 个内置 + writing-assistant；calendar-helper 已随 calendar_manager 删除）。"""
        discovered = skill_manager.discover()
        assert len(discovered) >= 6, f"技能总数 {len(discovered)} < 6"


class TestSkillDirectorySeparation:
    """运行时技能落点必须与仓库 `skills/` 分离（防回归）。

    背景：`create_skill()` / `import_skill()` 曾写死 `skill_dirs[0]/custom`，
    即仓库 `skills/custom/`。导致（a）用户数据混入版本库；（b）跑测试时往项目
    文件夹落测试数据（`tests/test_skills_api.py` 创建的技能残留会撞 409）。

    约定：可写落点 = `SkillManager.user_skills_dir`，缺省为数据根下 `skills/`，
    跟随 `CRESCENT_DATA_DIR`（conftest 指向临时目录）。
    """

    def test_user_dir_follows_data_root(self):
        """用户技能目录应等于数据根下 skills/，且在扫描范围内。"""
        from crescent.core.paths import get_data_dir

        mgr = SkillManager([str(_PROJECT_ROOT / "skills")], AsyncMock())

        assert mgr.user_skills_dir == get_data_dir() / "skills"
        # 用户目录必须在扫描范围内，否则刚创建的技能当场找不到
        assert str(mgr.user_skills_dir) in mgr.scan_dirs
        assert str(_PROJECT_ROOT / "skills") in mgr.scan_dirs

    def test_user_dir_injectable(self, tmp_path):
        """显式传入的目录优先（依赖注入 / 测试用 tmp_path）。"""
        mgr = SkillManager(
            [str(_PROJECT_ROOT / "skills")], AsyncMock(), user_skills_dir=tmp_path / "my-skills"
        )
        assert mgr.user_skills_dir == tmp_path / "my-skills"
        assert str(tmp_path / "my-skills") in mgr.scan_dirs

    def test_create_and_import_land_outside_repo(self):
        """创建 / 导入的技能文件不得落在仓库 skills/ 下。"""
        mgr = SkillManager([str(_PROJECT_ROOT / "skills")], AsyncMock())
        repo_skills = (_PROJECT_ROOT / "skills").resolve()

        created = mgr.create_skill(name="dir-sep-created", title="分离校验", content="# created")
        imported = mgr.import_skill("---\nname: dir-sep-imported\ntitle: 导入校验\n---\n\n# imported")

        for meta in (created, imported):
            path = Path(meta.file_path).resolve()
            assert not path.is_relative_to(repo_skills), (
                f"运行时技能写进了仓库 skills/：{path}；"
                "应落在 SkillManager.user_skills_dir（数据根下 skills/）"
            )
            assert path.is_relative_to(mgr.user_skills_dir.resolve())
            assert path.exists()
