"""知识库管理 API 路由。

GET    /api/knowledge/collections              — 集合概览
GET    /api/knowledge/stats                    — 集合统计（?collection=）
GET    /api/knowledge/documents                — 文档列表（?collection=）
POST   /api/knowledge/documents/upload         — 上传文件摄入（multipart）
POST   /api/knowledge/documents/url            — URL 摄入
POST   /api/knowledge/documents/text           — 文本摄入
DELETE /api/knowledge/documents/{doc_id}       — 删除文档（?collection=&compact=）
POST   /api/knowledge/rebuild                  — 全量重建集合
POST   /api/knowledge/search                   — 检索测试

设计文档: docs/设计文档/知识库与RAG.md §6
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile

from crescent.capability.knowledge.knowledge_manager import (
    CollectionExistsError,
    CollectionNotFoundError,
    IngestError,
)
from crescent.web.dependencies import AppDependencies, get_deps  # noqa: E402
from crescent.web.schemas.knowledge import (
    CollectionCreateRequest,
    RebuildRequest,
    SearchRequest,
    TextIngestRequest,
    UrlIngestRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])


def _manager(deps: AppDependencies):
    manager = deps.get("knowledge_manager")
    if manager is None:
        raise HTTPException(status_code=503, detail="知识库未启用")
    return manager


async def _call(fn, *args, **kwargs):
    """await 门面方法，把异常转 HTTP 错误码（子类分支必须在 IngestError 之前）。"""
    try:
        return await fn(*args, **kwargs)
    except CollectionExistsError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except CollectionNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except IngestError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


# ── 集合 / 统计 ─────────────────────────────────────────────────────────────────


@router.get("/collections", summary="集合概览")
async def list_collections(deps: AppDependencies = Depends(get_deps)) -> dict:
    manager = _manager(deps)
    metas = {m["name"]: m for m in manager.list_collections()}
    collections = []
    for name in metas:
        try:
            stats = await manager.get_stats(name)
        except Exception:  # noqa: BLE001 — 单集合损坏不影响列表
            logger.exception("集合统计失败: %s", name)
            continue
        meta = metas[name]
        stats["description"] = meta.get("description", "")
        stats["keywords"] = meta.get("keywords", [])
        stats["created_at"] = meta.get("created_at", "")
        collections.append(stats)
    # default_collection 字段保留但恒为 ""（deprecated，前端不再读）
    return {"collections": collections, "default_collection": ""}


@router.post("/collections", summary="新建知识库")
async def create_collection(
    body: CollectionCreateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    manager = _manager(deps)
    return await _call(
        manager.create_collection,
        body.name,
        description=body.description,
        keywords=body.keywords,
    )


@router.delete("/collections/{name}", summary="删除知识库（不可恢复）")
async def delete_collection(name: str, deps: AppDependencies = Depends(get_deps)) -> dict:
    manager = _manager(deps)
    return await _call(manager.delete_collection, name)


@router.get("/stats", summary="集合统计")
async def get_stats(
    collection: str | None = None,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    manager = _manager(deps)
    return await _call(manager.get_stats, collection)


# ── 文档管理 ────────────────────────────────────────────────────────────────────


@router.get("/documents", summary="文档列表（分页）")
async def list_documents(
    collection: str | None = None,
    page: int | None = None,
    page_size: int | None = None,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """返回 {items, total, page, page_size}；page 缺省时全量返回。"""
    manager = _manager(deps)
    return await _call(
        manager.list_documents,
        collection,
        page=page,
        page_size=page_size,
    )


@router.post("/documents/upload", summary="上传文件摄入")
async def upload_document(
    file: UploadFile = File(...),
    collection: str | None = None,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    manager = _manager(deps)
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="上传文件为空")
    # 大小限制统一由 manager 校验（修复 bug 3.7：路由 50MB vs manager 20MB 不一致）
    return await _call(
        manager.ingest_upload,
        data,
        file.filename or "file",
        collection=collection,
    )


@router.post("/documents/url", summary="URL 摄入")
async def ingest_url(body: UrlIngestRequest, deps: AppDependencies = Depends(get_deps)) -> dict:
    manager = _manager(deps)
    return await _call(manager.ingest_url, body.url, collection=body.collection, tags=body.tags)


@router.post("/documents/text", summary="文本摄入")
async def ingest_text(body: TextIngestRequest, deps: AppDependencies = Depends(get_deps)) -> dict:
    manager = _manager(deps)
    return await _call(
        manager.ingest_text,
        body.title,
        body.text,
        collection=body.collection,
        tags=body.tags,
    )


@router.get("/documents/{doc_id}", summary="文档详情（含原文预览）")
async def get_document(
    doc_id: str,
    collection: str | None = None,
    with_raw: bool = True,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    manager = _manager(deps)
    return await _call(manager.get_document, doc_id, collection=collection, with_raw=with_raw)


@router.delete("/documents/{doc_id}", summary="删除文档")
async def delete_document(
    doc_id: str,
    collection: str | None = None,
    compact: bool = False,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    manager = _manager(deps)
    return await _call(manager.delete_document, doc_id, collection=collection, compact=compact)


# ── 重建 / 检索 ─────────────────────────────────────────────────────────────────


@router.post("/rebuild", summary="全量重建集合（embedding 模型变更后使用）")
async def rebuild(body: RebuildRequest, deps: AppDependencies = Depends(get_deps)) -> dict:
    manager = _manager(deps)
    return await _call(manager.rebuild, body.collection)


@router.post("/search", summary="检索测试")
async def search(body: SearchRequest, deps: AppDependencies = Depends(get_deps)) -> dict:
    manager = _manager(deps)
    from dataclasses import asdict

    results = await _call(manager.search, body.query, collection=body.collection, top_n=body.top_n)
    return {"count": len(results), "results": [asdict(r) for r in results]}
