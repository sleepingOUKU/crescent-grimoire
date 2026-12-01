"""Tool metadata models."""

from __future__ import annotations

from dataclasses import dataclass, field

from crescent.models.stop_signal import StopSignalCode


@dataclass
class ToolMeta:
    """已注册工具的元数据（纯数据模型）。"""

    name: str = ""
    description: str = ""
    category: str = "general"  # "file" | "command" | "system" | "platform" | "web" | "data" | "knowledge" | "schedule" | "context" | "general" | "media"  # noqa: E501
    keywords: list[str] = field(default_factory=list)
    param_schema: dict = field(default_factory=dict)
    is_core: bool = False
    requires_confirmation: bool = False
    source: str = "builtin"  # "builtin" | "plugin" | "user"
    enabled: bool = True
    produces_images: bool = False  # 工具是否可能产出图片
    supported_platforms: list[str] = field(
        default_factory=lambda: ["all"]
    )  # 支持的平台：["all"] | ["windows", "linux", "macos"]
    supported_channels: list[str] = field(
        default_factory=lambda: ["all"]
    )  # 支持的渠道：["all"] | ["web"] | ["qq", "wechat"] 等，非当前渠道对 LLM 不可见
    # 电脑能力权限标签（封闭枚举）：file/network/execution/browser/system/data/
    # knowledge/interaction/schedule/media。用于权限级别（local/approve/full）门控：
    # 工具可用 ⟺ 任一标签 ∈ 该级别 capabilities（或 "*" 或 ∈ extra_allow）且 ∉ extra_deny。
    # 空标签的工具默认仅 full 级别可用（保守策略）。
    capability_tags: list[str] = field(default_factory=list)


@dataclass
class ToolCallResult:
    """工具执行结果。"""

    success: bool = True
    result: str = ""
    error: str | None = None
    raw_output: str | None = None
    execution_time_ms: int = 0
    # 命令类工具的退出码（仅 command_executor 等填充）。非零退出仍是
    # success=True——grep 无匹配、diff 有差异都返回非零，成败语义由调用方
    # 结合 exit_code 与输出自行判断。
    exit_code: int | None = None
    #: 明确的"停止重复"信号码（StopSignalCode 封闭枚举）。非 None 表示本工具
    #: 明确告知"信息已齐/对象已存在/无需再次调用本工具"，循环守卫据此走停止
    #: 信号快速路径。禁止用结果文本中的中文关键词代替本字段（曾因此误触发，
    #: 见 models/stop_signal.py 的 2026-09-20 事件说明）。
    stop_signal: StopSignalCode | None = None
