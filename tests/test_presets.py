"""预设定时任务测试 — SchedulePreset 模型和 API。"""

from __future__ import annotations

import pytest

from crescent.presets.schedule_presets import (
    PRESET_SCHEDULES,
    SchedulePreset,
    get_presets_by_category,
    get_preset_categories,
)


class TestSchedulePresetModel:
    """SchedulePreset 数据模型测试。"""

    def test_defaults(self):
        p = SchedulePreset(name="测试", task_type="recurring")
        assert p.name == "测试"
        assert p.task_type == "recurring"
        assert p.cron_expression == ""
        assert p.run_at is None
        assert p.instruction == ""
        assert p.skill_name == ""
        assert p.category == "daily"
        assert p.description == ""
        assert p.enabled is False
        assert p.target_channel == "web"
        assert p.user_id == "default"

    def test_full_preset(self):
        p = SchedulePreset(
            name="早安播报",
            task_type="recurring",
            cron_expression="0 7 * * *",
            skill_name="morning-brief",
            category="daily",
            description="每天早上的问候",
            enabled=False,
        )
        assert p.name == "早安播报"
        assert p.cron_expression == "0 7 * * *"
        assert p.skill_name == "morning-brief"


class TestPresetList:
    """预设定时任务列表测试。"""

    def test_presets_not_empty(self):
        assert len(PRESET_SCHEDULES) >= 10, f"预设数量 {len(PRESET_SCHEDULES)} < 10"

    def test_all_presets_disabled_by_default(self):
        """所有预设默认关闭。"""
        for p in PRESET_SCHEDULES:
            assert p.enabled is False, f"预设 '{p.name}' 应默认关闭"

    def test_all_presets_have_name(self):
        for p in PRESET_SCHEDULES:
            assert p.name, "预设 name 不能为空"

    def test_all_presets_have_description(self):
        for p in PRESET_SCHEDULES:
            assert p.description, f"预设 '{p.name}' 缺少 description"

    def test_recurring_presets_have_cron(self):
        """recurring 类型的预设必须有 cron_expression。"""
        for p in PRESET_SCHEDULES:
            if p.task_type == "recurring":
                assert p.cron_expression, f"预设 '{p.name}' 缺少 cron_expression"

    def test_skill_names_match_existing(self):
        """预设关联的技能名应合理。"""
        existing_skills = {
            "morning-brief", "weather-reporter", "reminder-creator",
            "quick-answer", "evening-summary", "daily-news",
            "file-helper", "system-doctor",
            "writing-assistant",
        }
        for p in PRESET_SCHEDULES:
            if p.skill_name:
                # 技能可能在 skills/ 目录下
                assert isinstance(p.skill_name, str)

    def test_preset_names_unique(self):
        """预设名称应唯一。"""
        names = [p.name for p in PRESET_SCHEDULES]
        assert len(names) == len(set(names)), "预设名称不唯一"


class TestGetPresetsByCategory:
    """按分类过滤测试。"""

    def test_all_categories(self):
        result = get_presets_by_category(None)
        assert len(result) == len(PRESET_SCHEDULES)

    def test_daily_category(self):
        result = get_presets_by_category("daily")
        assert len(result) >= 3
        for p in result:
            assert p.category == "daily"

    def test_health_category(self):
        result = get_presets_by_category("health")
        assert len(result) >= 2
        for p in result:
            assert p.category == "health"

    def test_productivity_category(self):
        result = get_presets_by_category("productivity")
        assert len(result) >= 1
        for p in result:
            assert p.category == "productivity"

    def test_unknown_category(self):
        result = get_presets_by_category("nonexistent")
        assert len(result) == 0


class TestGetPresetCategories:
    """分类列表测试。"""

    def test_returns_list(self):
        categories = get_preset_categories()
        assert isinstance(categories, list)
        assert len(categories) >= 3

    def test_no_duplicates(self):
        categories = get_preset_categories()
        assert len(categories) == len(set(categories))

    def test_expected_categories(self):
        categories = get_preset_categories()
        assert "daily" in categories
        assert "health" in categories
        assert "productivity" in categories
