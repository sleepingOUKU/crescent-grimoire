"""旧记忆重分类脚本的确定性规则（``scripts/reclassify_memory.py``）。

脚本是一次性维护工具，但它的判定口径（habit / correction 复核、fact_kind 兜底）
会真的改写库里数据，所以用测试把这几条规则钉住。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_spec = importlib.util.spec_from_file_location(
    "reclassify_memory", ROOT / "scripts" / "reclassify_memory.py"
)
assert _spec is not None and _spec.loader is not None
reclassify = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reclassify)


class TestPlanEntry:
    """`_plan_entry` 是纯函数：给定旧条目字典，返回 (patch, notes)。"""

    def test_one_off_event_downgraded_from_habit(self):
        """一次性日程被写成 habit → 降级 fact（docs §2 第一类脏数据）。"""
        entry = {
            "type": "habit",
            "value": "用户有喝咖啡的习惯，曾设定下午 15:24 提醒去拿咖啡。",
        }
        patch, notes = reclassify._plan_entry(entry)
        assert patch["type"] == "fact"
        assert any("habit" in note for note in notes)

    def test_self_described_habit_kept(self):
        """用户自述 / 频率词是有效证据，不该被误伤。"""
        entry = {
            "type": "habit",
            "value": "用户每天早上都会喝一杯咖啡。",
            "status": "active",
        }
        patch, _ = reclassify._plan_entry(entry)
        assert patch == {}

    def test_opinion_correction_downgraded(self):
        """改不成「以后要 / 不要…」的 correction → 降级 fact。"""
        entry = {"type": "correction", "value": "用户觉得这样不太好。"}
        patch, _ = reclassify._plan_entry(entry)
        assert patch["type"] == "fact"

    def test_past_time_word_backfills_event_date_from_ts(self):
        """有明确过去时间词但没日期：按写入时间推定（不猜「今天」）。"""
        entry = {
            "type": "fact",
            "value": "用户那天去了杭州。",
            "ts": "2026-10-13T15:24:47",
        }
        patch, notes = reclassify._plan_entry(entry)
        assert patch["fact_kind"] == "event"
        assert patch["occurred_at"] == "2026-10-13"
        assert any("推定" in note for note in notes)

    def test_state_fact_never_invented_date(self):
        """状态型 fact（无日期、无时间词）不许硬塞发生时间。"""
        entry = {
            "type": "fact",
            "value": "用户的下班时间是下午 5 点半（17:30）。",
            "status": "active",
        }
        patch, _ = reclassify._plan_entry(entry)
        assert patch == {}

    def test_legacy_active_flag_fills_status(self):
        """旧数据只有 active 布尔：补 status + 迁移归档原因。"""
        entry = {"type": "preference", "value": "用户喜欢简洁的回答。", "active": False}
        patch, _ = reclassify._plan_entry(entry)
        assert patch["status"] == "archived"
        assert patch["invalidate_reason"] == "migrated"
