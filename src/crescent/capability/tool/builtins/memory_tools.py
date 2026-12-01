"""Memory tools — 查询（memory_search）与增删改（memory_manager）分离。

原单工具 ``memory_manager``（search/save/update/delete 四合一）按读写分离拆为两个：

- ``MemorySearchTool``（``memory_search``）：**只读**检索（关键词 value/tags + 按天日期范围），
  不在 ``response_parser.SIDE_EFFECT_TOOLS`` 名单内，因此不占写类硬上限、可幂等重放。
- ``MemoryManagerTool``（``memory_manager``）：写操作 save/update/delete。保留原工具名，
  继续作为 ``SIDE_EFFECT_TOOLS`` 写类成员（循环守卫的写类硬上限按名单分类，改名会静默失效）。

两者均注册为 core 工具（``is_core=True``），不依赖 Skill 上下文即可用；写路径写后失效
``memory_store`` 缓存。

**工作区可见性**（docs/设计文档/配置说明.md §4.6）：工作区可配置「用户级（全局）记忆
是否可见」。不可见时这两个工具都退化为**只碰当前工作区的记忆**——查询只查工作区级，
增删改默认落在工作区级（scope=workspace）；可见时维持原有用户级语义。
"""

from __future__ import annotations

import logging

from crescent.capability.memory.visibility import resolve_workspace_user_memory_visible
from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.core.observability_log import truncate_middle
from crescent.models.constants import OWNER_USER_ID
from crescent.models.memory import (
    MemoryEntry,
    memory_is_active,
    normalize_memory_type,
    normalize_query_date,
    ts_in_date_range,
)
from crescent.models.tool import ToolCallResult, ToolMeta

logger = logging.getLogger(__name__)


def _get_storage(ctx: ToolContext):
    """取存储管理器，不可用时返回 (None, 明确错误)。"""
    storage = ctx.storage_manager
    if storage is None:
        return None, ToolCallResult(success=False, error="StorageManager not available")
    return storage, None


def _invalidate_memory_cache(ctx: ToolContext) -> None:
    """写后失效内存缓存（MemoryStore 版本号递增，下一轮把新条目注入尾部）。"""
    memory_store = ctx.extras.get("memory_store")
    if memory_store:
        memory_store.invalidate()


def _workspace_id(ctx: ToolContext) -> str:
    """当前调用的工作区 id（ToolManager 按任务注入 per-call extras，可能为空）。"""
    return str(ctx.extras.get("workspace_id") or "")


async def _user_memory_visible(ctx: ToolContext) -> bool:
    """本工作区是否可见用户级（全局）记忆（取不到配置时按可见处理）。"""
    return await resolve_workspace_user_memory_visible(ctx.storage_manager, _workspace_id(ctx))


async def _load_pool(
    ctx: ToolContext, storage, user_id: str, visible: bool
) -> tuple[list[dict], str, ToolCallResult | None]:
    """按可见性取「目标记忆池」：可见 = 用户级，不可见 = 当前工作区级。

    Args:
        visible: 本工作区是否可见用户级记忆（调用方一次解析后传入，避免重复读配置）。

    Returns:
        (条目列表, 作用域标签, 错误结果)；错误非 None 时前两项无意义。
    """
    if visible:
        return await storage.get_user_memory(user_id), "用户级", None
    workspace_id = _workspace_id(ctx)
    if not workspace_id:
        return (
            [],
            "",
            ToolCallResult(
                success=False,
                error=(
                    "本工作区不可见用户级记忆，且工具上下文缺少 workspace_id，"
                    "无法读取工作区级记忆"
                ),
            ),
        )
    return await storage.get_workspace_memory(workspace_id), "工作区级", None


async def _resolve_write_scope(
    ctx: ToolContext, visible: bool
) -> tuple[str, str, ToolCallResult | None]:
    """解析写入归属：可见 → 用户级；不可见 → 当前工作区级。

    Args:
        visible: 本工作区是否可见用户级记忆（调用方一次解析后传入）。

    Returns:
        (scope, workspace_id, 错误结果)；错误非 None 时前两项无意义。
    """
    workspace_id = _workspace_id(ctx)
    if visible:
        return "user", workspace_id, None
    if not workspace_id:
        return (
            "",
            "",
            ToolCallResult(
                success=False,
                error=(
                    "本工作区不可见用户级记忆，且工具上下文缺少 workspace_id，"
                    "无法写入工作区级记忆"
                ),
            ),
        )
    return "workspace", workspace_id, None


def _scope_desc(ctx: ToolContext, visible: bool, user_id: str) -> str:
    """检索范围描述（结果文案用）。"""
    if visible:
        return f"用户 '{user_id}'"
    return f"当前工作区 '{_workspace_id(ctx)}'"


class MemorySearchTool(BaseTool):
    """记忆检索 — 只读，按关键词（value/tags）与按天日期范围过滤。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="memory_search",
            capability_tags=["data"],
            description=(
                "搜索已保存的记忆（只读）：按关键词（匹配内容与标签）和/或日期范围"
                "（按天，含边界）检索偏好、习惯、事实等。需要回忆用户以前说过或保存过的信息时使用；"
                "检索范围由工作区配置决定（本工作区不可见用户级记忆时只查当前工作区的记忆）。"
                "写入/修改记忆请用 memory_manager。"
            ),
            category="platform",
            keywords=["memory", "记忆", "回忆", "查记忆", "偏好", "习惯"],
            param_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "搜索关键词（与日期过滤至少提供一个，留空则仅按日期过滤）",
                    },
                    "start_date": {
                        "type": "string",
                        "description": "起始日期 YYYY-MM-DD（可选，按天过滤记忆创建时间，含当天）",
                    },
                    "end_date": {
                        "type": "string",
                        "description": (
                            "结束日期 YYYY-MM-DD（可选，按天过滤记忆创建时间，含当天）；"
                            "查询单天时与 start_date 相同"
                        ),
                    },
                    "user_id": {
                        "type": "string",
                        "description": "用户 ID",
                        "default": "default",
                    },
                },
                "required": [],
            },
            is_core=True,
            requires_confirmation=False,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        storage, err = _get_storage(ctx)
        if err is not None:
            return err

        query = params.get("query", "")
        user_id = params.get("user_id", OWNER_USER_ID)
        start_date = params.get("start_date") or None
        end_date = params.get("end_date") or None
        if not query and not start_date and not end_date:
            return ToolCallResult(
                success=False,
                error="query is required for memory_search (or provide start_date/end_date)",
            )

        try:
            if start_date:
                start_date = normalize_query_date(start_date)
            if end_date:
                end_date = normalize_query_date(end_date)
        except ValueError as e:
            return ToolCallResult(success=False, error=str(e))
        if start_date and end_date and start_date > end_date:
            return ToolCallResult(
                success=False,
                error=f"start_date ({start_date}) 晚于 end_date ({end_date})",
            )

        visible = await _user_memory_visible(ctx)
        entries, scope_label, err = await _load_pool(ctx, storage, user_id, visible)
        if err is not None:
            return err
        scope_desc = _scope_desc(ctx, visible, user_id)

        active_entries = [e for e in entries if memory_is_active(e)]
        if not active_entries:
            return ToolCallResult(success=True, result=f"没有记忆数据（{scope_label}：{scope_desc}）")

        range_desc = ""
        if start_date or end_date:
            scoped = [
                e
                for e in active_entries
                if ts_in_date_range(e.get("ts", ""), start_date, end_date)
            ]
            range_desc = f"（日期 {start_date or '…'} ~ {end_date or '…'}）"
        else:
            scoped = active_entries
        if not scoped:
            return ToolCallResult(
                success=True,
                result=(
                    f"日期范围内没有记忆{range_desc}"
                    f"（{scope_desc} 共 {len(active_entries)} 条）"
                ),
            )

        # 关键词匹配（value + tags）；无关键词时仅按日期范围返回
        if query:
            query_lower = query.lower()
            matches = [
                e
                for e in scoped
                if query_lower in e.get("value", "").lower()
                or any(query_lower in t.lower() for t in e.get("tags", []))
            ]
        else:
            matches = scoped

        if not matches:
            return ToolCallResult(
                success=True,
                result=f"未找到匹配 '{query}' 的记忆{range_desc}（范围内共 {len(scoped)} 条）",
            )

        if query:
            header = f"找到 {len(matches)} 条匹配 '{query}' 的记忆"
        else:
            header = f"找到 {len(matches)} 条记忆"
        lines = [header + (range_desc if range_desc else ":")]
        for e in matches[:20]:
            tags_str = ", ".join(e.get("tags", [])) if e.get("tags") else ""
            day = (e.get("ts") or "")[:10] or "?"
            mark = "★" if e.get("pinned") else ""
            lines.append(
                f"  [{e.get('type', '?')}|w{e.get('weight', 0)}{mark}|{day}] "
                f"{e.get('key', '?')}: {e.get('value', '?')[:80]}"
                f"{'  #' + tags_str if tags_str else ''}"
            )
        return ToolCallResult(success=True, result="\n".join(lines))


class MemoryManagerTool(BaseTool):
    """记忆管理（写入） — 保存、更新、删除用户记忆。"""

    #: 动作别名：旧四合一工具的动作名（旧会话历史里可能出现），归一到新动作
    _ACTION_ALIASES = {
        "memory_save": "save",
        "memory_update": "update",
        "memory_delete": "delete",
    }

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="memory_manager",
            capability_tags=["data"],
            description=(
                "写入记忆：保存、更新、删除。当用户要求记住、修正或忘掉某些偏好、"
                "习惯或重要信息时使用（检索记忆请用 memory_search）。"
                "记忆归属由工作区配置决定：本工作区可见用户级记忆时为用户级（全局共享），"
                "不可见时默认写入当前工作区级记忆。"
            ),
            category="platform",
            keywords=["memory", "记忆", "记住", "保存记忆", "更新记忆", "删除记忆", "忘掉"],
            param_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作类型",
                        "enum": ["save", "update", "delete"],
                    },
                    "key": {
                        "type": "string",
                        "description": (
                            "记忆 key 标识（update/delete 时必填，save 时自动生成无需填写）"
                        ),
                    },
                    "value": {
                        "type": "string",
                        "description": "记忆内容（save/update 时必填）",
                    },
                    "memory_type": {
                        "type": "string",
                        "description": (
                            "记忆类型: preference/fact/habit/correction/relationship"
                            "（save 时可选，默认 fact）"
                        ),
                    },
                    "pinned": {
                        "type": "boolean",
                        "description": (
                            "是否必现（长期置顶）：仅当用户明确要求「永远记住/别再忘」时填 true"
                            "（save 时可选）"
                        ),
                    },
                    "tags": {
                        "type": "string",
                        "description": "检索标签，逗号分隔（save 时可选，便于后续搜索）",
                    },
                    "user_id": {
                        "type": "string",
                        "description": "用户 ID",
                        "default": "default",
                    },
                },
                "required": ["action"],
            },
            is_core=True,
            requires_confirmation=False,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        raw_action = str(params.get("action", "") or "")
        action = self._ACTION_ALIASES.get(raw_action, raw_action)
        if action in ("search", "memory_search"):
            # 旧四合一工具带的检索动作：明确指路，避免模型在写工具里反复试
            return ToolCallResult(
                success=False,
                error=(
                    "memory_manager 只负责 save/update/delete；检索记忆请调用工具 memory_search"
                ),
            )
        handlers = {
            "save": self._save,
            "update": self._update,
            "delete": self._delete,
        }
        handler = handlers.get(action)
        if handler is None:
            return ToolCallResult(
                success=False,
                error=f"Unknown action '{raw_action}'. Supported: {list(handlers.keys())}",
            )
        try:
            return await handler(params, ctx)
        except Exception as e:
            logger.error("MemoryManager %s failed: %s", action, e)
            return ToolCallResult(success=False, error=f"{action} failed: {e}")

    # ── 保存 ────────────────────────────────────────────────────

    @staticmethod
    async def _save(params: dict, ctx: ToolContext) -> ToolCallResult:
        storage, err = _get_storage(ctx)
        if err is not None:
            return err

        user_id = params.get("user_id", OWNER_USER_ID)
        value = params.get("value", "")
        memory_type = normalize_memory_type(params.get("memory_type", "fact"))

        if not value:
            return ToolCallResult(success=False, error="value is required for action 'save'")

        # 构建 tags：从 params 获取或留空
        tags = params.get("tags", [])
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]

        # 归属：可见用户级记忆 → 用户级；否则落到当前工作区级（docs/设计文档/配置说明.md §4.6）
        visible = await _user_memory_visible(ctx)
        scope, workspace_id, err = await _resolve_write_scope(ctx, visible)
        if err is not None:
            return err

        entry = MemoryEntry(
            type=memory_type,
            value=value,
            tags=tags,
            importance=params.get("importance", 3),
            pinned=bool(params.get("pinned", False)),
            scope=scope,
            source="user_explicit",
        )

        await storage.append_memory_entry(
            user_id, entry, workspace_id if scope == "workspace" else None
        )
        _invalidate_memory_cache(ctx)

        scope_label = "用户级" if scope == "user" else "工作区级"
        logger.info(
            "Memory saved: key=%s, type=%s, scope=%s, ws=%s, value=%s",
            entry.key,
            memory_type,
            scope,
            workspace_id,
            truncate_middle(str(value), 200),
        )
        return ToolCallResult(
            success=True,
            result=(
                f"记忆已保存: [{memory_type}][{scope_label}] {entry.key} — {value[:60]}"
            ),
        )

    # ── 更新 ────────────────────────────────────────────────────

    @staticmethod
    async def _update(params: dict, ctx: ToolContext) -> ToolCallResult:
        storage, err = _get_storage(ctx)
        if err is not None:
            return err

        user_id = params.get("user_id", OWNER_USER_ID)
        key = params.get("key", "")
        value = params.get("value", "")

        if not key:
            return ToolCallResult(success=False, error="key is required for action 'update'")
        if not value:
            return ToolCallResult(success=False, error="value is required for action 'update'")

        visible = await _user_memory_visible(ctx)
        entries, scope_label, err = await _load_pool(ctx, storage, user_id, visible)
        if err is not None:
            return err
        target = next((e for e in entries if e.get("key") == key and memory_is_active(e)), None)

        if target is None:
            return ToolCallResult(
                success=False, error=f"Memory key not found in {scope_label}记忆: {key}"
            )

        updates: dict = {"value": value}
        if params.get("memory_type"):
            updates["type"] = normalize_memory_type(params["memory_type"])
        if params.get("tags"):
            tags = params["tags"]
            updates["tags"] = (
                [t.strip() for t in tags.split(",")] if isinstance(tags, str) else tags
            )
        if "pinned" in params:
            updates["pinned"] = bool(params["pinned"])

        # 签名是 (user_id, key, updates)：漏 user_id 会把 updates 当 key 传下去（静默不命中）
        await storage.update_memory_entry(user_id, key, updates)
        _invalidate_memory_cache(ctx)

        logger.info("Memory updated: key=%s", key)
        return ToolCallResult(success=True, result=f"记忆已更新: {key} — {value[:60]}")

    # ── 删除 ────────────────────────────────────────────────────

    @staticmethod
    async def _delete(params: dict, ctx: ToolContext) -> ToolCallResult:
        storage, err = _get_storage(ctx)
        if err is not None:
            return err

        user_id = params.get("user_id", OWNER_USER_ID)
        memory_key = params.get("key", "")
        if not memory_key:
            return ToolCallResult(success=False, error="key is required for action 'delete'")

        visible = await _user_memory_visible(ctx)
        entries, scope_label, err = await _load_pool(ctx, storage, user_id, visible)
        if err is not None:
            return err
        target = next(
            (e for e in entries if e.get("key") == memory_key and memory_is_active(e)), None
        )

        if target is None:
            return ToolCallResult(
                success=False, error=f"Memory key not found in {scope_label}记忆: {memory_key}"
            )

        await storage.delete_memory_entry(user_id, memory_key)
        _invalidate_memory_cache(ctx)

        logger.info("Memory deleted: key=%s, scope=%s", memory_key, scope_label)
        return ToolCallResult(success=True, result=f"记忆已删除: {memory_key}")
