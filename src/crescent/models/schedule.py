"""Scheduled task models."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ScheduledTask:
    """定时任务配置 — 支持 cron 周期触发、一次性触发。

    字段说明:
        schedule_id:     唯一标识
        name:            任务显示名称
        task_type:       任务类型: "once"(单次) | "recurring"(周期)
        instruction:     指导文本 — 触发时发送给 LLM 的指令内容
        cron_expression: cron 表达式（recurring 类型使用，如 "0 8 * * *" = 每天 8:00）
        run_at:          指定执行时间 ISO 8601（once 类型使用）
        max_runs:        最大执行次数（0=无限，recurring 类型可选）
        skill_name:      关联的 Skill 名称（可选，仅作为提示）
        enabled:         是否启用
        user_id:         目标用户
        target_channel:  目标投递渠道："auto"(自动选择，按最近活跃渠道)
                         或具体渠道（web / qq / wechat，直推）
        last_run:        上次触发时间（ISO 8601）
        next_run:        下次预计触发时间（ISO 8601）
        trigger_count:   累计触发次数
        last_error:      最近一次触发错误信息（无错误时为 None）
        metadata:        扩展参数
    """

    schedule_id: str = ""
    name: str = ""
    task_type: str = "recurring"  # "once" | "recurring"
    instruction: str = ""
    cron_expression: str = ""
    run_at: str | None = None
    max_runs: int = 0
    skill_name: str = ""
    enabled: bool = True
    user_id: str = ""
    target_channel: str = "auto"  # "auto" | "web" | "qq" | "wechat"
    last_run: str | None = None
    next_run: str | None = None
    trigger_count: int = 0
    last_error: str | None = None
    metadata: dict = field(default_factory=dict)
