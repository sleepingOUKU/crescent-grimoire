"""图片上传与文件获取 API 路由。

POST /api/images/upload — 上传图片，返回 ImageRef 元数据。
GET  /api/images/file   — 根据路径返回文件（图片/入站文件存储于 data/files/ 或
                          data/workspaces/<ws>/files/）。
"""

from __future__ import annotations

import logging
import mimetypes

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse

from crescent.storage.image_storage import ImageStorage
from crescent.web.dependencies import AppDependencies, get_deps

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/images", tags=["images"])

# 最大上传大小: 10MB
_MAX_UPLOAD_SIZE = 10 * 1024 * 1024


@router.post("/upload", summary="上传图片")
async def upload_image(
    file: UploadFile = File(...),
    session_id: str = "",
    workspace_id: str = "",
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """上传图片文件，返回 ImageRef 元数据。

    前端在发送带图消息前，先调用此接口上传图片，
    获得 path/mime_type 等引用后附加到消息的 images 字段。
    图片按归属工作区落盘（workspaces/{workspace_id}/files/...）。
    """
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="仅支持图片文件 (jpeg/png/webp/gif)")

    if not ImageStorage.is_image_file(file.filename or ""):
        raise HTTPException(status_code=400, detail=f"不支持的图片格式: {file.filename}")

    # 读取文件内容
    data = await file.read()
    if len(data) > _MAX_UPLOAD_SIZE:
        raise HTTPException(status_code=400, detail="图片大小超过 10MB 限制")

    # 若未提供 session_id，使用 "temp" 目录（后续发送消息时由 session_manager 处理）
    sid = session_id or "temp"

    # 解析归属工作区：优先取会话绑定的工作区，否则要求请求显式携带 workspace_id
    if session_id:
        session = await deps.storage_manager.get_session(session_id)
        if session and session.get("workspace_id"):
            workspace_id = str(session["workspace_id"])
    if not workspace_id:
        raise HTTPException(
            status_code=400,
            detail="上传图片必须指定 workspace_id（或提供归属会话的 session_id）",
        )

    image_storage: ImageStorage = deps.image_storage
    mime_type = ImageStorage.get_mime_type(file.filename or "")
    ref = await image_storage.save(
        data, sid, file.filename or "", mime_type, workspace_id
    )

    logger.info("图片上传成功: %s (%d bytes, session=%s)", ref.path, ref.size_bytes, sid)

    return {
        "path": ref.path,
        "mime_type": ref.mime_type,
        "width": ref.width,
        "height": ref.height,
        "size_bytes": ref.size_bytes,
        "filename": file.filename or "",
    }


@router.get("/file", summary="获取媒体/文件")
async def get_image_file(
    path: str = Query(
        ...,
        description="文件相对路径 (如 files/sid/x.jpg 或 workspaces/ws/files/sid/x.jpg)",
    ),
    deps: AppDependencies = Depends(get_deps),
) -> FileResponse:
    """根据路径返回文件。用于在消息历史中渲染图片及下载入站文件。"""
    # 安全校验：确保路径在 files/ 或 workspaces/<ws>/files/ 目录下，且不含路径穿越
    if ".." in path.split("/") or (
        not path.startswith("files/")
        and not path.startswith("workspaces/")
    ):
        raise HTTPException(status_code=400, detail="无效的文件路径")

    from crescent.models.context import ImageRef

    image_storage: ImageStorage = deps.image_storage
    ref = ImageRef(path=path)
    abs_path = image_storage.get_absolute_path(ref)

    if not abs_path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")

    media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return FileResponse(str(abs_path), media_type=media_type)
