"""Workspace model — 工作空间/主题空间。

每个用户可创建多个工作空间（如"编程专家"、"生活助手"、"学习空间"），
每个空间拥有独立的上下文记忆、Skill 绑定和 Tool 白名单。
工作区可绑定人设列表中的 persona，未绑定时回退到全局默认人设。
Task 和 Session 可选关联。

设计文档: docs/设计文档/存储层设计.md §3, docs/设计文档/路由与会话管理.md §3
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

# 上下文压缩模式可选值。与 ContextRegistry 注册的策略模式名一致；
# 新增模式时两处需同步（见 docs/审查与方案/上下文管线架构方案.md §4）。
VALID_COMPRESSION_MODES: frozenset[str] = frozenset({"task", "chat"})

#: 工作区配置键：本工作区是否可见/可写「用户级（全局）记忆」。
#: 落库位置 = `MetaDB` workspace 表的 payload（非列），见 `storage/meta_db.py::MetaDB`。
USER_MEMORY_VISIBLE_KEY = "user_memory_visible"


def resolve_user_memory_visible(workspace: dict | None) -> bool:
    """解析工作区是否可见用户级（全局）记忆。

    口径（docs/设计文档/配置说明.md §4.6）：

    - **系统工作区**（``is_system``）：恒 ``True`` —— 内置约定，不可通过配置修改；
    - **其他工作区**：显式配置优先，未配置（旧数据）默认 ``False``（不可见）；
    - 取不到工作区记录（``None``，如工作区被删或内部无工作区上下文）：``True``，
      保持历史行为，避免把「配置读不到」误判成「用户主动关闭」；传入非 dict 的
      测试替身同样按「读不到」处理。
    """
    if not workspace or not isinstance(workspace, dict):
        return True
    if workspace.get("is_system"):
        return True
    value = workspace.get(USER_MEMORY_VISIBLE_KEY)
    if value is None:
        return False
    return bool(value)


@dataclass
class Workspace:
    """工作空间 — 独立的上下文域。"""

    workspace_id: str
    user_id: str = ""
    name: str = ""  # "编程专家"
    description: str = ""
    is_default: bool = False  # 是否为默认空间（普通会话新建时的默认落地）
    is_system: bool = False  # 系统内置工作区（general/channel），不可编辑/删除
    allow_delete: bool = True  # 是否允许删除（默认工作区/系统工作区为 False）
    persona_id: str | None = None  # 绑定的人设 ID（人设列表中的），None=用全局默认人设
    prompt_overlay: str = ""  # 工作区系统提示词叠加（始终追加在人设之后）
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())
    metadata: dict = field(default_factory=dict)
    # --- 技能/工具绑定 ---
    skill_bindings: list[str] = field(default_factory=list)  # 绑定的 Skill 名称，空=全部
    # Tool 黑名单，None/空=不限制，列表内工具在此工作区不可用
    tool_bindings: list[str] | None = None
    # 电脑能力权限级别："local" | "approve" | "full"。
    # 任务创建时快照进 task.metadata；approve 仅非系统工作区可选。
    permission_level: str = "local"
    # 上下文压缩模式："task" | "chat"。
    # 任务创建时快照进 task.metadata["compression_mode"]，由 ContextPipeline
    # 解析到对应策略；IM 系统工作区（general/channel）默认 "chat"，其余 "task"。
    # 见 docs/审查与方案/上下文管线架构方案.md §4。
    compression_mode: str = "task"
    # 本工作区是否可见用户级（全局）记忆：None=未配置（按 resolve_user_memory_visible
    # 口径解析：系统工作区可见、其他工作区不可见）。落库为 workspace payload 键。
    # 见 docs/设计文档/配置说明.md §4.6。
    user_memory_visible: bool | None = None
