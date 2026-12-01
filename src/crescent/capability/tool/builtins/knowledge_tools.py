"""知识库工具 — knowledge_search / knowledge_ingest / knowledge_collection。

优先使用构造时注入的 KnowledgeManager，其次 ctx.extras["knowledge_manager"]。
均未注入时返回明确错误（知识库禁用或未初始化）。

多库路由: knowledge_search 缺省 collection 时由 search_routed 自动选库，
agent_loop 保持纯净；meta 动态渲染当前库清单（0 库时 is_core=False 不进 prompt）。
knowledge_collection 负责库本身的生命周期（list/create/delete），
弥补「无库时 ingest 必败、Agent 无法自建库」的死路（盘点文档 §5.1）。

设计文档: docs/设计文档/知识库与RAG.md §6.1
"""

from __future__ import annotations

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.models.stop_signal import StopSignalCode
from crescent.models.tool import ToolCallResult, ToolMeta


def _get_manager(tool: _KnowledgeToolBase, ctx: ToolContext):
    manager = tool._manager or ctx.extras.get("knowledge_manager")
    if manager is None:
        return None, ToolCallResult(
            success=False,
            error="知识库未启用或未初始化（knowledge_manager 未注入）",
        )
    return manager, None


class _KnowledgeToolBase(BaseTool):
    """共享：构造注入 manager + 动态读取库清单。"""

    def __init__(self, manager=None) -> None:
        self._manager = manager

    def _collections(self, manager=None) -> list[dict]:
        """同步读库清单（走 store._meta_cache，无 IO 压力）；异常时返回空。

        manager 优先用传入值（execute 已从 ctx 兜底解析），其次构造注入。
        """
        manager = manager or self._manager
        if manager is None:
            return []
        try:
            return manager.list_collections()
        except Exception:  # noqa: BLE001 — 禁用/未初始化时退化空清单
            return []


def _format_results(results: list, output_cfg: dict) -> str:
    """把 RetrievedChunk 列表格式化为 LLM 可读文本（带截断保护）。"""
    max_per_chunk = output_cfg.get("max_chars_per_chunk", 600)
    max_total = output_cfg.get("max_total_chars", 3000)

    lines: list[str] = []
    total = 0
    for i, r in enumerate(results, start=1):
        text = r.text.strip()
        if len(text) > max_per_chunk:
            text = text[:max_per_chunk] + "…（已截断）"
        loc = r.heading_path or r.title or r.source_uri or "未知位置"
        src = f"来源: {r.source_uri}" if r.source_uri else f"文档: {r.title}"
        block = (
            f"[{i}] 《{r.title}》 {loc} (相关度 {r.relevance_score:.3f}, {r.retrieval_method})"
            f"\n{text}\n{src}"
        )
        if total + len(block) > max_total:
            lines.append("…（总长度超限，后续结果省略）")
            break
        lines.append(block)
        total += len(block)
    return "\n\n".join(lines)


class KnowledgeSearchTool(_KnowledgeToolBase):
    """知识库混合检索工具（BM25 + 向量 + rerank，多库自动路由）。"""

    @property
    def meta(self) -> ToolMeta:
        collections = self._collections()
        if collections:
            lines = "; ".join(
                f"{c['name']}" + (f"（{c['description']}）" if c.get("description") else "")
                for c in collections
            )
            description = (
                "在本地知识库中检索与查询相关的文档片段（混合检索：关键词 + 语义 + 重排序）。"
                f"可用知识库: {lines}。"
                "不指定 collection 时自动路由到最相关的库；返回带来源引用的片段。"
                "适合回答项目文档、已入库资料相关的问题。"
            )
            is_core = True
        else:
            description = (
                "在本地知识库中检索文档片段。当前无任何知识库（请先在知识库页面创建并入库）。"
            )
            is_core = False
        return ToolMeta(
            name="knowledge_search",
            capability_tags=["knowledge"],
            description=description,
            category="knowledge",
            keywords=["知识库", "检索", "RAG", "文档", "knowledge", "search", "资料"],
            param_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索问题或关键词"},
                    "collection": {
                        "type": "string",
                        "description": "可选，指定知识库名（缺省时自动路由选库）",
                    },
                    "top_n": {
                        "type": "integer",
                        "description": "可选，返回条数（默认取配置 rerank_top_n）",
                    },
                },
                "required": ["query"],
            },
            is_core=is_core,
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        manager, err = _get_manager(self, ctx)
        if err is not None:
            return err

        query = (params.get("query") or "").strip()
        if not query:
            return ToolCallResult(success=False, error="query 不能为空")

        try:
            results, decision = await manager.search_routed(
                query,
                collection=params.get("collection") or None,
                top_n=params.get("top_n") or None,
            )
        except Exception as e:  # noqa: BLE001
            return ToolCallResult(success=False, error=f"知识库检索失败: {e}")

        available = [c["name"] for c in self._collections(manager)]
        if not available:
            return ToolCallResult(
                success=True,
                result="当前没有任何知识库。请先在知识库页面创建知识库并摄入文档。",
            )
        if not results:
            return ToolCallResult(
                success=True,
                result=(
                    f"已在知识库 [{', '.join(decision.collections) or '-'}] 检索，未找到相关内容"
                    f"（路由方式: {decision.method}）。"
                    f"可用知识库: {', '.join(available)}。可尝试换关键词或指定其他库重试。"
                ),
            )

        output_cfg = (
            ctx.extras.get("config_manager").get_knowledge_config().get("output", {})
            if ctx.extras.get("config_manager")
            else {}
        )
        formatted = _format_results(results, output_cfg)
        return ToolCallResult(
            success=True,
            result=(
                f"已在知识库 [{', '.join(decision.collections)}] 检索到 {len(results)} 条相关内容"
                f"（路由方式: {decision.method}）：\n\n" + formatted
            ),
        )


class KnowledgeIngestTool(_KnowledgeToolBase):
    """知识库摄入工具 — 把文件 / URL / 文本加入知识库。"""

    @property
    def meta(self) -> ToolMeta:
        collections = self._collections()
        names = ", ".join(c["name"] for c in collections) if collections else "(当前无知识库)"
        return ToolMeta(
            name="knowledge_ingest",
            capability_tags=["knowledge"],
            description=(
                "把本地文件、网页 URL 或直接文本摄入知识库（自动分块并向量化）。"
                "source 三选一：file_path / url / text（text 需附 title）。重复内容自动去重。"
                f"可用知识库: {names}。collection 必须指定已存在的知识库名。"
            ),
            category="knowledge",
            keywords=["知识库", "入库", "摄入", "导入", "ingest", "学习"],
            param_schema={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "本地文件路径（md/txt/pdf/html 等）",
                    },
                    "url": {"type": "string", "description": "网页 URL（http/https）"},
                    "text": {"type": "string", "description": "直接摄入的文本内容"},
                    "title": {"type": "string", "description": "text 模式的文档标题"},
                    "collection": {
                        "type": "string",
                        "description": "目标知识库名（必填，须为已存在的库）",
                    },
                },
                "required": ["collection"],
            },
            is_core=False,
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        manager, err = _get_manager(self, ctx)
        if err is not None:
            return err

        collection = (params.get("collection") or "").strip() or None
        if collection is None:
            available = [c["name"] for c in self._collections(manager)]
            hint = (
                f"可用知识库: {', '.join(available)}"
                if available
                else "当前没有任何知识库，请先创建"
            )
            return ToolCallResult(
                success=False,
                error=f"未指定知识库（collection）。{hint}",
            )
        try:
            if params.get("file_path"):
                r = await manager.ingest_file(params["file_path"], collection=collection)
            elif params.get("url"):
                r = await manager.ingest_url(params["url"], collection=collection)
            elif params.get("text"):
                r = await manager.ingest_text(
                    title=params.get("title") or "",
                    text=params["text"],
                    collection=collection,
                )
            else:
                return ToolCallResult(
                    success=False,
                    error="必须提供 file_path / url / text 之一",
                )
        except Exception as e:  # noqa: BLE001
            return ToolCallResult(success=False, error=f"知识库摄入失败: {e}")

        if r.get("duplicate"):
            return ToolCallResult(
                success=True,
                result=f"内容已存在（doc_id={r['doc_id']}），跳过重复摄入。",
                stop_signal=StopSignalCode.ALREADY_EXISTS,
            )
        return ToolCallResult(
            success=True,
            result=(
                f"摄入完成：《{r.get('title', '')}》 → doc_id={r['doc_id']}，"
                f"集合={r['collection']}，分块数={r['chunk_count']}"
            ),
        )


class KnowledgeCollectionTool(_KnowledgeToolBase):
    """知识库 collection 生命周期工具 — list / create / delete。

    填补缺口（盘点文档 §5.1）：此前 create/delete 仅存在于 KnowledgeManager
    与 Web 路由，工具层无入口——无库时 knowledge_ingest 必然失败，Agent
    却无法自建库，只能引导用户去 Web 页面手工创建（死路）。
    """

    @property
    def meta(self) -> ToolMeta:
        collections = self._collections()
        names = ", ".join(c["name"] for c in collections) if collections else "(当前无知识库)"
        return ToolMeta(
            name="knowledge_collection",
            capability_tags=["knowledge"],
            description=(
                "管理知识库本身（注意与 knowledge_ingest 的入库动作区分）："
                "列出全部知识库、创建新知识库或删除知识库。"
                f"当前知识库: {names}。"
                "摄入文档前若没有任何知识库，先用 action=create 创建；"
                "delete 会连同库内全部文档一起删除，不可恢复。"
            ),
            category="knowledge",
            keywords=["知识库", "collection", "建库", "创建知识库", "删除知识库", "库管理"],
            param_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "create", "delete"],
                        "description": "list=列出全部知识库；create=创建；delete=删除（不可恢复）",
                    },
                    "name": {
                        "type": "string",
                        "description": (
                            "知识库名（create/delete 必填）。不得含 / 或 \\、"
                            "不得以 . 开头、不超过 64 字符"
                        ),
                    },
                    "description": {
                        "type": "string",
                        "description": "知识库描述（create 可选，供检索路由与展示参考）",
                    },
                },
                "required": ["action"],
            },
            is_core=False,
            requires_confirmation=True,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        from crescent.capability.knowledge.knowledge_manager import (
            CollectionExistsError,
            CollectionNotFoundError,
            IngestError,
        )

        manager, err = _get_manager(self, ctx)
        if err is not None:
            return err

        action = (params.get("action") or "").strip()
        name = (params.get("name") or "").strip()

        if action == "list":
            collections = self._collections(manager)
            if not collections:
                return ToolCallResult(
                    success=True,
                    result=(
                        "当前没有任何知识库。"
                        "可用 action=create 创建后再用 knowledge_ingest 摄入文档。"
                    ),
                )
            lines = [f"共 {len(collections)} 个知识库："]
            for c in collections:
                desc = f"：{c['description']}" if c.get("description") else ""
                lines.append(f"- {c['name']}{desc}")
            return ToolCallResult(success=True, result="\n".join(lines))

        if action == "create":
            if not name:
                return ToolCallResult(success=False, error="create 需要 name 参数")
            try:
                meta = await manager.create_collection(
                    name, params.get("description") or ""
                )
            except CollectionExistsError as e:
                return ToolCallResult(success=False, error=str(e))
            except IngestError as e:
                return ToolCallResult(success=False, error=f"创建失败: {e}")
            desc = f"（{meta['description']}）" if meta.get("description") else ""
            return ToolCallResult(
                success=True,
                result=f"知识库已创建: {meta['name']}{desc}。现在可用 knowledge_ingest 摄入文档。",
            )

        if action == "delete":
            if not name:
                return ToolCallResult(success=False, error="delete 需要 name 参数")
            if name not in {c["name"] for c in self._collections(manager)}:
                return ToolCallResult(success=False, error=f"知识库不存在: {name}")
            try:
                r = await manager.delete_collection(name)
            except (CollectionNotFoundError, IngestError) as e:
                return ToolCallResult(success=False, error=str(e))
            return ToolCallResult(
                success=True,
                result=f"知识库已删除: {r['name']}（库内文档一并删除，不可恢复）",
            )

        return ToolCallResult(
            success=False, error=f"未知 action: {action}（可选 list/create/delete）"
        )
