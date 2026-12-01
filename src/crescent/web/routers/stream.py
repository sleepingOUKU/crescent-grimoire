"""SSE 流式输出端点 — 与 StreamRequestManager 配合实现流式回复。

GET  /api/conversation/stream         — SSE 订阅流式事件（Runner 解耦）
GET  /api/conversation/stream/draft   — 列出会话的活跃草稿
GET  /api/conversation/stream/draft/{request_id} — 获取草稿 + 事件回放
POST /api/conversation/stream/{request_id}/cancel — 取消流式请求

前端 EventSource 消费 SSE，按 segment_open/token/segment_close 渲染。

设计文档: docs/设计文档/Web层.md §4
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from crescent.web.dependencies import AppDependencies, get_deps

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/conversation", tags=["conversation"])


@router.get("/stream", summary="SSE 流式订阅")
async def stream_events(
    request: Request,
    request_id: str = Query(..., description="send 接口返回的请求 ID"),
    token: str = Query("", description="认证 token（EventSource 不支持自定义请求头）"),
    after_seq: int = Query(-1, description="从该 seq 之后回放事件（断线恢复用）"),
    deps: AppDependencies = Depends(get_deps),
) -> StreamingResponse:
    """SSE 端点：订阅 Runner 的流式事件。

    事件格式（SSE named events）:
        event: segment_open
        data: {"kind":"thinking","seg_id":0,"request_id":"..."}

        event: token
        data: {"content":"...","seg_id":0,"session_id":"...","request_id":"..."}

        event: segment_close
        data: {"seg_id":0}

        event: tool_start
        data: {"tool":"file_read","args":{...}}

        event: tool_end
        data: {"tool":"file_read","success":true}
        # 被规划器裁剪（未执行）的调用同样补发 tool_start/tool_end：
        # success=false 且带 culled=true / error="culled_by_planner"，
        # 保证实时视图与最终消息列表（agent_loops.executes）口径一致。

        event: done
        data: {"content":"完整回复","session_id":"...","request_id":"..."}

        event: error
        data: {"code":"...","message":"..."}

        event: heartbeat
        data: {}
    """
    stream_mgr = deps.stream_manager
    info = stream_mgr.get_request_info(request_id)
    if info is None:
        raise HTTPException(status_code=404, detail="请求不存在或已过期")

    # 支持 Last-Event-ID 断点续传；也支持显式 after_seq 查询参数（rehydrate 恢复用）
    last_event_id = request.headers.get("Last-Event-ID", "")
    if last_event_id:
        try:
            after_seq = int(last_event_id)
        except ValueError:
            pass

    async def event_generator() -> AsyncGenerator[str, None]:
        """生成 SSE 事件流。"""
        try:
            async for evt in stream_mgr.consume(request_id, after_seq=after_seq):
                evt_type = evt.get("type", "token")
                seq = evt.get("seq", "")

                # 过滤内部事件
                if evt_type.startswith("_"):
                    continue

                # SSE 格式: event: type\nid: seq\ndata: json\n\n
                lines = [f"event: {evt_type}"]
                if seq:
                    lines.append(f"id: {seq}")
                lines.append(f"data: {json.dumps(evt, ensure_ascii=False)}")
                lines.append("")  # trailing newline
                lines.append("")  # blank line separator
                yield "\n".join(lines)

        except Exception as e:
            logger.exception("SSE stream error: request_id=%s", request_id)
            error_evt = {"type": "error", "code": "stream_error", "message": str(e)}
            yield f"event: error\ndata: {json.dumps(error_evt, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/stream/draft", summary="列出会话活跃草稿")
async def list_drafts(
    session_id: str = Query(..., description="会话 ID"),
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """列出指定会话中所有未终结的流式草稿（status=streaming/paused）。"""
    drafts = await deps.storage_manager.list_stream_drafts(session_id)
    # 不返回 full_text 全文（太大），只返回摘要
    for d in drafts:
        full = d.get("full_text", "")
        d["preview"] = full[-100:] if len(full) > 100 else full
        d.pop("full_text", None)
        d.pop("segments", None)
    return drafts


@router.get("/stream/draft/{request_id}", summary="获取草稿详情 + 事件回放")
async def get_draft(
    request_id: str,
    session_id: str = Query(..., description="会话 ID"),
    after_seq: int = Query(-1, description="从该 seq 之后回放事件"),
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """获取单个草稿的元数据 + 已落盘事件回放。"""
    draft = await deps.storage_manager.get_stream_draft(session_id, request_id)
    if draft is None:
        raise HTTPException(status_code=404, detail="草稿不存在")

    events = await deps.storage_manager.get_stream_draft_events(
        session_id, request_id, after_seq=after_seq
    )
    return {
        **draft,
        "events": events,
    }


@router.post("/stream/{request_id}/cancel", summary="取消流式请求")
async def cancel_stream(
    request_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """取消正在进行的流式生成。"""
    success = await deps.stream_manager.cancel(request_id)
    if not success:
        raise HTTPException(status_code=404, detail="请求不存在或已结束")
    return {"success": True, "request_id": request_id}
