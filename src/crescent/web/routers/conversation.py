"""对话接口路由。

POST /api/conversation/send — 发送消息（经 IntentResolver 分流）
GET  /api/workspaces — 获取工作空间列表
GET  /api/workspaces/{workspace_id}/sessions — 获取项目内会话列表
项目/会话 CRUD + 消息历史 + 任务干预/取消。

设计文档: docs/设计文档/Web层.md §3
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException

from crescent.core.llm_engine import PURPOSE_AGENT_LOOP
from crescent.core.observability_log import truncate_middle
from crescent.models.constants import OWNER_USER_ID
from crescent.models.context import ImageRef
from crescent.models.message import ChannelMessage
from crescent.models.workspace import resolve_user_memory_visible
from crescent.web.dependencies import AppDependencies, get_deps
from crescent.web.schemas.conversation import SendMessageRequest, SendMessageResponse
from crescent.web.schemas.workspace import (
    SessionCreateRequest,
    WorkspaceCreateRequest,
    WorkspaceUpdateRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/conversation", tags=["conversation"])
workspace_router = APIRouter(tags=["workspaces"])


@router.post(
    "/send",
    response_model=SendMessageResponse,
    summary="发送消息",
    description="向 AI 助手发送消息，返回聊天回复、任务提交确认或干预结果。",
)
async def send_message(
    body: SendMessageRequest,
    deps: AppDependencies = Depends(get_deps),
) -> SendMessageResponse:
    """发送消息并获取处理结果。"""
    # 输入校验
    if not body.content or not body.content.strip():
        raise HTTPException(status_code=400, detail="消息内容不能为空")
    max_length = 10000  # 可配置
    if len(body.content) > max_length:
        raise HTTPException(status_code=400, detail=f"消息长度超过限制（最大 {max_length} 字符）")
    # 前置校验：主对话链路未配置模型时 fail-fast（允许删光模型，但使用时必须报错）
    if deps.llm_engine.get_active_provider(PURPOSE_AGENT_LOOP) is None:
        raise HTTPException(
            status_code=400,
            detail="智能体循环（agent_loop）未配置可用模型，请先在 系统设置 → 用途路由 中为该用途添加模型",
        )
    logger.debug(
        "收到消息请求: workspace_id=%s, channel=%s, type=%s, content=%s",
        body.workspace_id,
        body.channel_type,
        body.message_type,
        truncate_middle(str(body.content), 200),
    )
    message = ChannelMessage(
        channel_type=body.channel_type,
        user_id=body.user_id,
        session_id=body.session_id,
        content=body.content,
        message_type=body.message_type,
        metadata=body.metadata,
        images=[ImageRef.from_dict(img) for img in body.images] if body.images else [],
        workspace_id=body.workspace_id,
    )
    # 流式模式走 process_input_stream，非流式走 process_input
    if body.stream:
        result = await deps.session_manager.process_input_stream(message)
    else:
        result = await deps.session_manager.process_input(message)

    logger.info(
        "消息投递完成: type=%s, session_id=%s, task_id=%s",
        result.type,
        result.session_id,
        result.task_id,
    )
    return SendMessageResponse(
        type=result.type,
        content=result.content,
        session_id=result.session_id,
        task_id=result.task_id,
        request_id=result.request_id,
        target_task_id=result.target_task_id,
        candidates=result.candidates,
        suggested_intent=result.suggested_intent,
        metadata=result.metadata,
    )


@router.get("/sessions/{session_id}/messages", summary="获取会话消息历史")
async def get_session_messages(
    session_id: str,
    limit: int = 100,
    offset: int = 0,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """获取指定会话的最近消息列表（尾部窗口分页）。

    limit=每页条数，offset=从尾部往前跳过的条数（0=最新一页），
    返回按时间正序的窗口 + ``has_more``（前方是否还有更早消息）。

    对于 task_result 类型的消息，自动从 task_loop.jsonl 补充 agent_loops 供前端展示。
    """
    session = await deps.storage_manager.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    offset = max(0, offset)
    limit = max(1, limit)
    try:
        msgs = await deps.storage_manager.get_recent_messages(session_id, limit, offset)
        # 是否还有更早消息：已返回的窗口起点之前仍有历史
        total = await deps.storage_manager.get_session_message_count(session_id)
        has_more = offset + len(msgs) < total
        # 补充 agent_loops：对无 agent_loops 的 task_result 消息，按消息自带的
        # workspace_id 直读任务明细（task_result 落盘必带该字段），免全工作区扫描
        for msg in msgs:
            if (
                msg.get("type") == "task_result"
                and msg.get("task_id")
                and not msg.get("agent_loops")
            ):
                workspace_id = msg.get("workspace_id")
                if not workspace_id:
                    continue
                task_with_loops = await deps.storage_manager.get_task_with_loops(
                    msg["task_id"], workspace_id
                )
                if task_with_loops and task_with_loops.agent_loops:
                    from crescent.models.task import agent_loop_to_dict

                    msg["agent_loops"] = [
                        agent_loop_to_dict(loop) for loop in task_with_loops.agent_loops
                    ]
        return {
            "session_id": session_id,
            "messages": msgs,
            "has_more": has_more,
        }
    except Exception as e:
        logger.error("获取会话消息失败: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/sessions/{session_id}/context-info", summary="获取会话上下文长度信息")
async def get_session_context_info(
    session_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """获取会话当前的上下文 token 占用。

    取该会话最近一次任务最后一轮 AgentLoop 的 prompt_tokens（真实值，
    包含完整上下文：system + task_context + env + loops），
    供前端展示上下文长度指示器。

    ``context_window`` 与 ``compress_trigger`` 共用同一份「有效预算」，
    口径与 ContextManager._apply_dynamic_token_budget 一致：显式配置
    （compression.sync_token_threshold）> 模型 context_window > 压缩配置默认值。
    两者若各取一份预算，会出现「96K / 200K tokens（已超折叠阈值）」这类
    自相矛盾的展示（分子分母用模型窗口，标记却用静态默认值算出的阈值）。
    """
    session = await deps.storage_manager.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")

    try:
        # 从会话消息中找最近一个 task_id（倒序扫描）
        msgs = await deps.storage_manager.get_recent_messages(session_id, 50)
        last_task_id = None
        last_workspace_id = None
        for m in reversed(msgs):
            if m.get("task_id"):
                last_task_id = m["task_id"]
                last_workspace_id = m.get("workspace_id")
                break

        # 取该任务最后一轮 loop 的 prompt_tokens 作为上下文长度
        token_estimate = 0
        if last_task_id and last_workspace_id:
            tokens = await deps.storage_manager.get_task_last_loop_tokens(
                last_task_id, last_workspace_id
            )
            token_estimate = tokens.get("prompt_tokens", 0)

        # 获取模型上下文窗口（0 = 模型未配，回退到压缩配置的生效预算）
        context_window = 0
        llm = deps.get("llm_engine")
        if llm:
            try:
                context_window = llm.get_context_window("agent_loop")
            except Exception:
                pass

        compress_trigger = 0
        try:
            ccfg = deps.config_manager.get_compression_config()
            # 有效预算：显式配置时 token_budget 即用户指定值（不被模型窗口覆盖），
            # 否则跟随模型窗口；窗口未知则保留配置默认值
            budget = ccfg.token_budget
            if not ccfg.token_budget_from_config:
                budget = context_window or budget
            context_window = budget
            compress_trigger = int(budget * ccfg.compress_trigger_ratio)
        except Exception:
            pass

        return {
            "session_id": session_id,
            "token_estimate": token_estimate,
            "context_window": context_window,
            "compress_trigger": compress_trigger,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("获取会话上下文信息失败: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/recent", summary="获取最近活跃会话列表")
async def get_recent_sessions(
    limit: int = 10,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """返回跨 workspace 合并的最近活跃会话列表（按时间倒序）。

    用于对话页初始化时自动恢复上次会话。
    每条包含 session 信息 + workspace 名称/专家 + 消息预览。
    """
    sessions = await deps.storage_manager.list_recent_sessions(
        user_id=OWNER_USER_ID,
        limit=limit,
    )
    # 按 workspace 分组（用于前端侧边栏分组展示）
    groups: dict[str, list[dict]] = {}
    for s in sessions:
        ws_id = s.get("workspace_id", "")
        if ws_id not in groups:
            groups[ws_id] = []
        groups[ws_id].append(s)

    group_list = [
        {
            "workspace_id": ws_id,
            "workspace_name": sessions_in_group[0].get("workspace_name", "") or ws_id,
            "sessions": [
                {
                    "session_id": s.get("session_id", ""),
                    "title": s.get("title") or s.get("summary") or s.get("preview") or "新会话",
                    "preview": s.get("preview", ""),
                    "message_count": s.get("message_count", 0),
                    "last_active": s.get("last_active_at", ""),
                    "status": s.get("status", "active"),
                    "workspace_name": s.get("workspace_name", ""),
                }
                for s in sessions_in_group
            ],
        }
        for ws_id, sessions_in_group in groups.items()
    ]

    return {
        "sessions": sessions,
        "groups": group_list,
    }


# ── Workspaces ────────────────────────────────────────────────────────────────


@workspace_router.get("/api/workspaces", summary="获取工作空间列表")
async def list_workspaces(
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """返回所有可用的工作空间列表（元数据取自 crescent.db，不再统计会话数）。"""
    workspaces = await deps.storage_manager.list_workspaces(OWNER_USER_ID)

    return [
        {
            "workspace_id": ws.get("workspace_id", ""),
            "name": ws.get("name", ws.get("workspace_id", "")),
            "description": ws.get("description", ""),
            "is_default": ws.get("is_default", False),
            "is_system": ws.get("is_system", False),
            "allow_delete": ws.get(
                "allow_delete", not ws.get("is_system", False) and not ws.get("is_default", False)
            ),
            "persona_id": ws.get("persona_id"),
            "prompt_overlay": ws.get("prompt_overlay", ""),
            "skill_bindings": ws.get("skill_bindings", []),
            "tool_bindings": ws.get("tool_bindings"),
            "permission_level": ws.get("permission_level", "local"),
            "compression_mode": ws.get("compression_mode", "task"),
            # 用户级（全局）记忆是否在本工作区可见：系统工作区恒 True（且前端不展示开关）
            "user_memory_visible": resolve_user_memory_visible(ws),
            "created_at": ws.get("created_at", ""),
            "updated_at": ws.get("updated_at", ""),
        }
        for ws in workspaces
    ]


@workspace_router.post("/api/workspaces", summary="创建工作空间")
async def create_workspace(
    body: WorkspaceCreateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """创建新的工作空间。"""
    from crescent.utils.id_generator import generate_id

    workspace_id = generate_id()[:8]
    # 如果设为默认，先取消其他默认
    if body.is_default:
        await _unset_default_workspace(deps)

    ws = await deps.storage_manager.create_workspace(
        workspace_id=workspace_id,
        user_id=OWNER_USER_ID,
        name=body.name,
        description=body.description,
        is_default=body.is_default,
        persona_id=body.persona_id,
        prompt_overlay=body.prompt_overlay,
        skill_bindings=body.skill_bindings,
        tool_bindings=body.tool_bindings,
        permission_level=body.permission_level,
        compression_mode=body.compression_mode,
        user_memory_visible=body.user_memory_visible,
    )
    return ws


@workspace_router.put("/api/workspaces/{workspace_id}", summary="更新工作空间")
async def update_workspace(
    workspace_id: str,
    body: WorkspaceUpdateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """更新工作空间配置。

    系统工作区（通用助手/渠道助手）仅允许编辑: 描述、人设、系统提示词叠加；
    不可修改名称、不可设置默认。用户级记忆可见性（``user_memory_visible``）
    同样被白名单挡在系统工作区之外 —— 系统工作区恒可见，前端也不展示该开关。
    """
    existing_ws = await deps.storage_manager.get_workspace(workspace_id)
    is_system = bool(existing_ws and existing_ws.get("is_system"))

    updates = body.model_dump(exclude_none=True)
    if not updates:
        return existing_ws or {"workspace_id": workspace_id}

    # 系统工作区: 仅保留允许的字段（权限级别可选但限 local/full，approve 仅非系统工作区）
    # user_memory_visible 不在白名单内 → 系统工作区恒可见且不可通过 API 修改
    if is_system:
        if updates.get("permission_level") == "approve":
            raise HTTPException(
                status_code=400, detail="系统工作区不支持 approve 级别（仅非系统工作区可选）"
            )
        updates = {
            k: v
            for k, v in updates.items()
            if k in ("description", "persona_id", "prompt_overlay", "permission_level")
        }
        if not updates:
            return existing_ws or {"workspace_id": workspace_id}
    else:
        # 如果设为默认，先取消其他默认，并同步 allow_delete 字段
        if updates.get("is_default"):
            await _unset_default_workspace(deps, exclude_id=workspace_id)
            updates["allow_delete"] = False  # 默认工作区不可删除
        elif "is_default" in updates and not updates["is_default"]:
            updates["allow_delete"] = not is_system  # 取消默认后恢复可删除

    result = await deps.storage_manager.update_workspace(workspace_id, updates)
    return result or {"workspace_id": workspace_id}


@workspace_router.delete("/api/workspaces/{workspace_id}", summary="删除工作空间")
async def delete_workspace(
    workspace_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """删除工作空间及其下所有会话（级联删除）。系统工作区和默认工作区不可删除。"""
    existing_ws = await deps.storage_manager.get_workspace(workspace_id)
    if existing_ws and existing_ws.get("is_system"):
        raise HTTPException(status_code=403, detail="系统工作区不可删除")
    # allow_delete 字段控制（兼容旧数据回退计算）
    allow_delete = (
        existing_ws.get("allow_delete", not existing_ws.get("is_default", False))
        if existing_ws
        else True
    )
    if not allow_delete:
        raise HTTPException(
            status_code=403,
            detail="默认工作区不可删除（新建会话需要一个默认工作区作为落地）",
        )

    deleted = await deps.storage_manager.delete_workspace(workspace_id)
    return {"workspace_id": workspace_id, "deleted": deleted}


async def _unset_default_workspace(
    deps: AppDependencies,
    exclude_id: str = "",
) -> None:
    """取消所有 workspace 的默认状态（排除指定 ID），并恢复其 allow_delete。"""
    workspaces = await deps.storage_manager.list_workspaces(OWNER_USER_ID)
    for ws in workspaces:
        ws_id = ws.get("workspace_id", "")
        if ws_id != exclude_id and ws.get("is_default"):
            await deps.storage_manager.update_workspace(
                ws_id, {"is_default": False, "allow_delete": not ws.get("is_system", False)}
            )


# ── Session CRUD ────────────────────────────────────────────────────────────────


@router.post("/sessions", summary="手动创建新会话")
async def create_session(
    body: SessionCreateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """手动创建新会话（普通会话）。

    工作区选择规则:
    - 请求必须显式指定非系统内置工作区（general/channel 不可选，指定时报错）
    """
    from crescent.models.constants import CHANNEL_WORKSPACE_ID, GENERAL_WORKSPACE_ID

    session_manager = deps.session_manager
    workspace_id = body.workspace_id

    # 系统内置工作区不可作为新建会话的选择
    if workspace_id in (GENERAL_WORKSPACE_ID, CHANNEL_WORKSPACE_ID):
        raise HTTPException(
            status_code=400,
            detail="系统内置工作区（通用助手/渠道助手）不可用于新建会话",
        )

    session_id = await session_manager.create_session(
        user_id=OWNER_USER_ID,
        channel_type=body.channel_type,
        workspace_id=workspace_id,
    )
    return {"session_id": session_id, "workspace_id": workspace_id}


@router.delete("/sessions/{session_id}", summary="删除会话")
async def delete_session(
    session_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """删除会话及其消息文件。

    通用助手会话（session_type=general）与渠道助手会话（session_type=channel）
    为系统会话，不允许删除。
    """
    from crescent.models.constants import SESSION_TYPE_CHANNEL, SESSION_TYPE_GENERAL

    session = await deps.storage_manager.get_session(session_id)
    if session and session.get("session_type") in (SESSION_TYPE_GENERAL, SESSION_TYPE_CHANNEL):
        raise HTTPException(status_code=400, detail="系统会话（通用助手/渠道助手）不可删除")

    if not session:
        raise HTTPException(status_code=404, detail=f"会话不存在: {session_id}")

    deleted = await deps.storage_manager.delete_session(session_id)
    if not deleted:
        raise HTTPException(
            status_code=500, detail=f"删除会话失败，请检查存储目录权限: {session_id}"
        )
    return {"session_id": session_id, "deleted": True}
