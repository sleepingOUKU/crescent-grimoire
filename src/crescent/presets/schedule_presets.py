"""预设定时任务模板。

提供预设的定时任务定义，用户可一键启用。所有预设默认关闭（enabled=False），
由用户自行选择开启。

每个预设包含：
    - name: 任务显示名称
    - task_type: recurring / once
    - cron_expression / run_at: 触发时间
    - instruction: 触发时发送给 LLM 的指导文本
    - skill_name: 推荐关联的技能名称
    - category: 分类标签
    - description: 用户可见的描述

设计文档: 三层架构 — 定时任务（WHEN）是触发器，用户控制开关
"""

from __future__ import annotations

from dataclasses import dataclass

from crescent.models.constants import OWNER_USER_ID


@dataclass
class SchedulePreset:
    """预设定时任务 — 纯数据定义，不含 schedule_id（创建时自动生成）。"""

    name: str
    task_type: str  # "once" | "recurring"
    cron_expression: str = ""
    run_at: str | None = None
    instruction: str = ""
    skill_name: str = ""
    category: str = "daily"  # "daily" | "health" | "productivity" | "notification"
    description: str = ""
    enabled: bool = False
    target_channel: str = "web"
    user_id: str = OWNER_USER_ID


# ═══════════════════════════════════════════════════════════════════
# 预设列表
# ═══════════════════════════════════════════════════════════════════

PRESET_SCHEDULES: list[SchedulePreset] = [
    # ── 日常播报类 ─────────────────────────────────────────────
    SchedulePreset(
        name="早安播报",
        task_type="recurring",
        cron_expression="0 7 * * *",
        instruction=("执行早安播报：汇报今日天气、待办日程和头条新闻摘要。"),
        skill_name="morning-brief",
        category="daily",
        description="每天早上 7:00 自动推送天气、日程和新闻简报",
    ),
    SchedulePreset(
        name="晚安总结",
        task_type="recurring",
        cron_expression="0 22 * * *",
        instruction=("执行晚安总结：回顾今日完成事项，列出明日待办日程。"),
        skill_name="evening-summary",
        category="daily",
        description="每天晚上 22:00 回顾今日并提醒明日待办",
    ),
    SchedulePreset(
        name="晨间天气推送",
        task_type="recurring",
        cron_expression="0 7 * * *",
        instruction=("推送今日天气详情及穿衣、出行建议。"),
        skill_name="weather-reporter",
        category="daily",
        description="每天早上 7:00 推送天气及生活建议",
    ),
    # ── 新闻资讯类 ─────────────────────────────────────────────
    SchedulePreset(
        name="晨间新闻简报",
        task_type="recurring",
        cron_expression="0 8 * * *",
        instruction=("生成晨间新闻简报，包含国内要闻、国际动态、科技财经、娱乐文体等分类。"),
        skill_name="daily-news",
        category="daily",
        description="每天早上 8:00 推送分类新闻简报",
    ),
    SchedulePreset(
        name="晚间新闻简报",
        task_type="recurring",
        cron_expression="0 18 * * *",
        instruction=("生成晚间新闻简报，汇总当日重要新闻。"),
        skill_name="daily-news",
        category="daily",
        description="每天晚上 18:00 推送晚间新闻汇总",
    ),
    # ── 健康提醒类 ─────────────────────────────────────────────
    SchedulePreset(
        name="喝水提醒",
        task_type="recurring",
        cron_expression="0 9-18 * * *",
        instruction=("温馨提醒用户喝水，保持充足水分摄入。可以给一些有趣的喝水小知识。"),
        skill_name="",
        category="health",
        description="工作日每小时（9:00-18:00）提醒喝水",
    ),
    SchedulePreset(
        name="久坐提醒",
        task_type="recurring",
        cron_expression="*/45 9-18 * * *",
        instruction=("提醒用户站起来活动一下，做做伸展运动，保护颈椎和腰椎。"),
        skill_name="",
        category="health",
        description="每 45 分钟提醒起身活动",
    ),
    SchedulePreset(
        name="就寝提醒",
        task_type="recurring",
        cron_expression="0 23 * * *",
        instruction=("温柔提醒用户该休息了，播报明日天气和日程。如果用户还没睡，送上晚安祝福。"),
        skill_name="weather-reporter",
        category="health",
        description="每晚 23:00 提醒就寝并播报明日天气",
    ),
    # ── 系统维护类 ─────────────────────────────────────────────
    SchedulePreset(
        name="系统健康检查",
        task_type="recurring",
        cron_expression="0 */4 * * *",
        instruction=("检查系统运行状态（CPU、内存、磁盘、进程），如发现异常及时通知用户。"),
        skill_name="system-doctor",
        category="productivity",
        description="每 4 小时检查一次系统健康状态",
    ),
    # ── 周期总结类 ─────────────────────────────────────────────
    SchedulePreset(
        name="每周报告",
        task_type="recurring",
        cron_expression="0 9 * * 1",
        instruction=("生成本周工作生活总结报告，回顾本周日程和完成事项，展望下周计划。"),
        skill_name="evening-summary",
        category="productivity",
        description="每周一早上 9:00 生成本周报告",
    ),
]


def get_presets_by_category(category: str | None = None) -> list[SchedulePreset]:
    """按分类获取预设定时任务列表。

    Args:
        category: 分类名称，为 None 时返回全部。

    Returns:
        过滤后的预设定时任务列表。
    """
    if category is None:
        return list(PRESET_SCHEDULES)
    return [p for p in PRESET_SCHEDULES if p.category == category]


def get_preset_categories() -> list[str]:
    """获取所有预设分类名称。"""
    seen = set()
    categories = []
    for p in PRESET_SCHEDULES:
        if p.category not in seen:
            seen.add(p.category)
            categories.append(p.category)
    return categories
