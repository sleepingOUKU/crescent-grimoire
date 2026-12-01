"""用户级记忆的「工作区可见性」解析。

口径（docs/设计文档/配置说明.md §4.6）：每个工作区可配置是否可见**用户级（全局）记忆**：

- 系统工作区（``is_system``，如 ``general`` / ``channel``）：恒可见，且不允许修改；
- 其他工作区：默认不可见（旧数据同样按不可见处理），可在工作区管理页开启。

配置为不可见时，该工作区内：

1. ``memory_search`` 只检索当前工作区的记忆；
2. ``memory_manager`` 的增删改默认落在**工作区级**（scope=workspace）；
3. 上下文注入不含用户级记忆；
4. 记忆抽取不产生 user 级记忆（全部落 workspace 级）。

本模块只做「读配置 → 解析布尔值」，纯函数口径在
``crescent.models.workspace.resolve_user_memory_visible``（单一真源）。
"""

from __future__ import annotations

import logging

from crescent.models.workspace import resolve_user_memory_visible

logger = logging.getLogger(__name__)


async def resolve_workspace_user_memory_visible(storage, workspace_id: str) -> bool:
    """解析指定工作区是否可见用户级记忆。

    fail-open：**取不到工作区配置时返回 True（可见）**，即保持历史行为。
    理由与 ``SessionManager._resolve_compression_mode`` 同构——配置读不到
    （storage 不可用 / 工作区被删 / 测试替身未实现 ``get_workspace``）时，
    「按旧行为走」比「静默关掉全局记忆」代价小得多；真正被关闭的工作区
    一定有一条可读的工作区记录。
    """
    if not workspace_id or storage is None:
        return True
    getter = getattr(storage, "get_workspace", None)
    if getter is None:
        return True
    try:
        workspace = await getter(workspace_id)
    except Exception:
        logger.debug(
            "读取工作区 %s 的用户记忆可见性失败，按可见处理", workspace_id, exc_info=True
        )
        return True
    return resolve_user_memory_visible(workspace)
