"""记忆接口路由。

用户记忆 CRUD + 工作区记忆 + 会话历史。

GET    /api/memory/memories             — 获取记忆列表（支持 scope/status/type 过滤）
POST   /api/memory/memories             — 添加记忆
PUT    /api/memory/memories/{memory_id} — 编辑记忆（memory_id = mem_xxx key）
DELETE /api/memory/memories/{memory_id} — 删除记忆（memory_id = mem_xxx key）
GET    /api/memory/sessions             — 获取会话历史（会话级分页）
（会话删除复用 DELETE /api/conversation/sessions/{session_id}，不在此重复实现）

设计文档: docs/设计文档/能力层_上下文与记忆.md §3
记忆条目字段与状态机: docs/审查与方案/记忆类型定义与生命周期改造方案.md §9
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException

from crescent.models.memory import (
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    MemoryEntry,
    normalize_memory_status,
    normalize_memory_type,
    normalize_query_date,
    ts_in_date_range,
)
from crescent.web.dependencies import AppDependencies, get_deps
from crescent.web.schemas.memory import MemoryCreateRequest, MemoryUpdateRequest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/memory", tags=["memory"])

# 默认用户 ID（单用户模式）
DEFAULT_USER_ID = "default"


# ── 记忆 ───────────────────────────────────────────────────────────────────────


@router.get("/memories", summary="获取记忆列表")
async def list_memories(
    type: str | None = None,
    scope: str | None = None,
    status: str | None = None,
    workspace_id: str | None = None,
    q: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    page: int = 1,
    page_size: int = 10,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """返回记忆条目列表，支持 scope/status/type/q 过滤 + 按天日期过滤 + 分页。

    ``status`` 默认只看生效中的记忆（active）；传 ``all`` 可连带查看已归档 /
    已删除的条目（「这条记忆去哪了」的排查入口，见 docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.5）。
    """  # noqa: E501

    try:
        if start_date:
            start_date = normalize_query_date(start_date)
        if end_date:
            end_date = normalize_query_date(end_date)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if start_date and end_date and start_date > end_date:
        raise HTTPException(
            status_code=400,
            detail=f"start_date ({start_date}) 晚于 end_date ({end_date})",
        )

    entries: list[dict] = []

    # 按 scope 决定数据源
    if scope in (None, "all", "user"):
        for e in await deps.storage_manager.get_user_memory(DEFAULT_USER_ID):
            e.setdefault("scope", "user")
            entries.append(e)

    if scope in (None, "all", "workspace"):
        # 如果指定了 workspace_id 则只查该 workspace，否则查所有
        ws_ids = [workspace_id] if workspace_id else await _list_workspace_ids(deps)
        for ws_id in ws_ids:
            for e in await deps.storage_manager.get_workspace_memory(ws_id):
                e.setdefault("scope", "workspace")
                e.setdefault("_workspace_id", ws_id)
                entries.append(e)

    # 过滤（status 默认只看生效中的条目）
    status_filter = status or STATUS_ACTIVE
    if type and type != "all":
        entries = [e for e in entries if e.get("type") == type]
    if scope and scope != "all":
        entries = [e for e in entries if e.get("scope", "user") == scope]
    if status_filter != "all":
        entries = [e for e in entries if e.get("status", STATUS_ACTIVE) == status_filter]
    if q:
        q_lower = q.lower()
        entries = [
            e
            for e in entries
            if q_lower in (e.get("value", "") + " " + " ".join(e.get("tags", []))).lower()
        ]
    if start_date or end_date:
        entries = [e for e in entries if ts_in_date_range(e.get("ts", ""), start_date, end_date)]

    # 转换（权重 / 频次由命中信号派生，见 docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.4）
    result = []
    for e in entries:
        result.append(
            {
                "id": e.get("key", ""),
                "content": e.get("value", ""),
                "type": e.get("type", "fact"),
                "tags": e.get("tags", []),
                "importance": e.get("importance", 3),
                "weight": e.get("weight", 0),
                "freq": round(float(e.get("freq") or 0.0), 3),
                "hits": e.get("hits", 0),
                # fact_kind / evidence_count 是 v2 的记忆语义字段：前端要能区分
                # 事件型与状态型事实、并看到「独立出现次数」（审查 M5）
                "fact_kind": e.get("fact_kind", ""),
                "evidence_count": e.get("evidence_count", 1),
                "pinned": bool(e.get("pinned", False)),
                "status": e.get("status", STATUS_ACTIVE),
                "scope": e.get("scope", "user"),
                "workspace_id": e.get("_workspace_id", ""),
                "source": e.get("source", "auto_extract"),
                "occurred_at": e.get("occurred_at") or "",
                "valid_until": e.get("valid_until") or "",
                "created_at": e.get("ts", ""),
                "last_hit_at": e.get("last_hit_at") or "",
                "invalidated_at": e.get("invalidated_at") or "",
                "invalidate_reason": e.get("invalidate_reason") or "",
                "supersedes_key": e.get("supersedes_key"),
                "correction_reason": e.get("correction_reason", ""),
            }
        )

    # 分页
    total = len(result)
    page = max(1, page)
    page_size = max(1, min(page_size, 50))
    start = (page - 1) * page_size
    items = result[start : start + page_size]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


async def _list_workspace_ids(deps: AppDependencies) -> list[str]:
    """获取该用户的所有 workspace ID（SQLite 权威源）。"""
    workspaces = await deps.storage_manager.list_workspaces(DEFAULT_USER_ID)
    return [str(w.get("workspace_id") or "") for w in workspaces if w.get("workspace_id")]


@router.delete("/memories/{memory_id}", summary="删除记忆")
async def delete_memory(
    memory_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """删除指定的记忆条目（memory_id = mem_xxx key）。

    软删：条目转为 ``status=deleted`` 并记录 ``invalidate_reason=user_deleted``，
    不再参与任何注入（见 docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.5）。
    """
    found = await _find_memory(deps, memory_id)
    if found is None:
        raise HTTPException(status_code=404, detail="记忆不存在")

    await deps.storage_manager.delete_memory_entry(DEFAULT_USER_ID, memory_id)
    _invalidate_memory_cache(deps)

    logger.info("删除记忆: key=%s", memory_id)
    event_bus = deps.event_bus
    from crescent.core.event_bus import EventType

    await event_bus.publish(EventType.MEMORY_CHANGED, {"action": "delete", "key": memory_id})
    return {"id": memory_id, "deleted": True}


@router.post("/memories", summary="添加记忆")
async def create_memory(
    body: MemoryCreateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """添加一条新的记忆条目（key 自动生成）。"""
    entry = MemoryEntry(
        type=normalize_memory_type(body.type),
        value=body.value,
        tags=body.tags,
        importance=body.importance,
        pinned=body.pinned,
        # 空串 = 未填（schema 允许空串表示「清空」），落库统一存 None
        occurred_at=body.occurred_at or None,
        valid_until=body.valid_until or None,
        scope=body.scope,
        source="user_explicit",
    )
    # 按 scope 写入不同归属
    if body.scope == "workspace":
        # workspace 级记忆必须显式指定目标工作区
        ws_id = body.workspace_id
        if not ws_id:
            raise HTTPException(
                status_code=400,
                detail="workspace 级记忆必须指定 workspace_id",
            )
        await deps.storage_manager.append_memory_entry(DEFAULT_USER_ID, entry, workspace_id=ws_id)
    else:
        await deps.storage_manager.append_memory_entry(DEFAULT_USER_ID, entry)
    _invalidate_memory_cache(deps)
    logger.info(
        "添加记忆: type=%s, tags=%s, pinned=%s, scope=%s",
        entry.type,
        body.tags,
        body.pinned,
        body.scope,
    )
    event_bus = deps.event_bus
    from crescent.core.event_bus import EventType

    await event_bus.publish(EventType.MEMORY_CHANGED, {"action": "create", "key": entry.key})
    return {
        "created": True,
        "key": entry.key,
        "weight": entry.weight,
        "scope": body.scope,
    }


@router.put("/memories/{memory_id}", summary="编辑记忆")
async def update_memory(
    memory_id: str,
    body: MemoryUpdateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """编辑指定的记忆条目（memory_id = mem_xxx key）。

    scope 变更直接改归属列（``scope`` / ``workspace_id``），不再是「删除 + 重建」：
    迁移不丢修正链与记账历史（25 号方案 §9.5）。
    """
    found = await _find_memory(deps, memory_id)
    if found is None:
        raise HTTPException(status_code=404, detail="记忆不存在")
    _, current_scope = found

    if body.status is not None:
        target_status = normalize_memory_status(body.status)
        if target_status not in (STATUS_ACTIVE, STATUS_ARCHIVED):
            raise HTTPException(
                status_code=400,
                detail="状态只支持 active（复活）/ archived（退役）；删除请用 DELETE 接口",
            )

    patch = _build_update_patch(body)
    target_scope = body.scope if body.scope is not None else current_scope
    if target_scope != current_scope:
        if target_scope not in ("user", "workspace"):
            raise HTTPException(status_code=400, detail=f"非法 scope: {target_scope}")
        if target_scope == "workspace" and not body.workspace_id:
            raise HTTPException(
                status_code=400,
                detail="迁移到 workspace 级记忆必须指定 workspace_id",
            )
        patch["scope"] = target_scope
        patch["workspace_id"] = body.workspace_id if target_scope == "workspace" else ""

    if not patch:
        return {"id": memory_id, "updated": False}

    await deps.storage_manager.update_memory_entry(DEFAULT_USER_ID, memory_id, patch)
    # 改了 value / tags / type → 旧向量不再对应当前文本：清空待下次结算重算（审查 M3b）
    if {"value", "tags", "type"} & set(patch):
        await deps.storage_manager.set_memory_embedding(memory_id, None, "")
    _invalidate_memory_cache(deps)

    logger.info("编辑记忆: key=%s", memory_id)
    event_bus = deps.event_bus
    from crescent.core.event_bus import EventType

    await event_bus.publish(EventType.MEMORY_CHANGED, {"action": "update", "key": memory_id})
    return {"id": memory_id, "updated": True}


async def _find_memory(deps: AppDependencies, key: str) -> tuple[dict, str] | None:
    """按 key 找到条目，返回 (条目, 当前 scope)；不存在返回 None。"""
    for e in await deps.storage_manager.get_user_memory(DEFAULT_USER_ID):
        if e.get("key") == key:
            return e, "user"
    for ws_id in await _list_workspace_ids(deps):
        for e in await deps.storage_manager.get_workspace_memory(ws_id):
            if e.get("key") == key:
                return e, "workspace"
    return None


def _invalidate_memory_cache(deps: AppDependencies) -> None:
    """让 MemoryStore 缓存失效（编辑后下一轮立刻读到新内容）。"""
    try:
        memory_store = deps.memory_store
    except AttributeError:
        return
    if memory_store is not None:
        memory_store.invalidate()


def _build_update_patch(body: MemoryUpdateRequest) -> dict:
    """把编辑请求转成局部更新补丁（未提供的字段不参与更新）。"""
    patch: dict = {}
    if body.type is not None:
        new_type = normalize_memory_type(body.type)
        patch["type"] = new_type
        if new_type != "fact":
            # `fact_kind` 只对 fact 有效：改成别的类型必须清掉，否则残留的
            # `fact_kind=event` 会让「事件型」判据继续生效（审查 M5）
            patch["fact_kind"] = ""
    if body.value is not None:
        patch["value"] = body.value
    if body.tags is not None:
        patch["tags"] = body.tags
    if body.importance is not None:
        patch["importance"] = body.importance
    if body.pinned is not None:
        patch["pinned"] = body.pinned
    # 日期字段按「字段是否被显式提供」判断：传 null = 清空（否则前端无法把
    # 已填的发生时间/有效期删掉）。空串同样按清空处理。
    provided = body.model_fields_set
    if "occurred_at" in provided:
        patch["occurred_at"] = body.occurred_at or None
    if "valid_until" in provided:
        patch["valid_until"] = body.valid_until or None
    if body.status is not None:
        status = normalize_memory_status(body.status)
        patch["status"] = status
        if status == STATUS_ACTIVE:
            # 复活：上次的失效痕迹对新状态不再成立（归档原因 / 时刻一并清空）
            patch["invalidated_at"] = ""
            patch["invalidate_reason"] = ""
    return patch


# ── 会话历史 ─────────────────────────────────────────────────────────────────────


async def _enrich_sessions(deps: AppDependencies, sessions: list[dict]) -> list[dict]:
    """为会话补充 workspace_name / title / preview（仅对传入的这一页做补充读取）。

    补充读取均为「按 id 直读」：每个会话一次消息读取 + 每个会话一次
    工作区元数据直读，成本只随 page_size 增长，不随会话总数增长。
    """
    result: list[dict] = []
    for s in sessions:
        sid = s.get("session_id", "")
        ws_id = s.get("workspace_id", "")

        ws_name = ""
        if ws_id:
            ws = await deps.storage_manager.get_workspace(ws_id)
            if ws:
                ws_name = ws.get("name", "") or ws_id

        preview = ""
        if sid:
            try:
                last_msgs = await deps.storage_manager.get_recent_messages(sid, 1)
                if last_msgs:
                    m = last_msgs[0]
                    # task_result 无 content 字段，预览取任务描述
                    text = (
                        m.get("description", "")
                        if m.get("type") == "task_result"
                        else m.get("content", "")
                    )
                    preview = (text or "")[:80]
            except Exception:
                pass

        result.append(
            {
                "session_id": sid,
                "title": s.get("title") or s.get("summary") or "",
                "preview": preview,
                "message_count": s.get("message_count", 0),
                "last_active": s.get("last_active_at", ""),
                "workspace_id": ws_id,
                "workspace_name": ws_name,
                "channel_type": s.get("channel_type", ""),
                "session_type": s.get("session_type", ""),
                "status": s.get("status", "active"),
            }
        )
    return result


@router.get("/sessions", summary="获取会话历史")
async def list_sessions(
    page: int = 1,
    page_size: int = 10,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """返回会话级历史列表（按最后活跃时间倒序，分页）。

    会话历史以「会话」为单位展示：一个会话下可以有多个任务，按会话分页
    才有稳定的 total（任务维度分页要先考虑任务归组，翻页会漏数据）。
    """
    sessions = await deps.storage_manager.list_sessions(DEFAULT_USER_ID)
    sessions.sort(key=lambda s: s.get("last_active_at", ""), reverse=True)

    total = len(sessions)
    page = max(1, page)
    page_size = max(1, min(page_size, 50))
    start = (page - 1) * page_size
    items = await _enrich_sessions(deps, sessions[start : start + page_size])

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }
