# 知识库多库路由 + 前端增删 collection 整合实现计划

> **实施状态（2026-10-17 核对）**：已实施。
> P1 后端生命周期已落地：`src/crescent/storage/knowledge_store.py::KnowledgeStore` 提供 `collection_exists()` / `list_collection_metas()` / `write_collection_meta()` / `remove_collection_dir()` / `version_of()`，`src/crescent/capability/knowledge/knowledge_manager.py::KnowledgeManager._resolve_collection()` 未指定库即严格报错，`CollectionExistsError` / `CollectionNotFoundError` 已定义；`CollectionMeta` / `RouteDecision` 见 `src/crescent/models/knowledge.py`。
> 配置真源为 `config/global_config.yaml`（`knowledge.default_collection: ''`、`knowledge.route` 段），内置默认与逐段合并见 `src/crescent/core/config_manager.py::ConfigManager.get_knowledge_config()`。
> P2 前端与接口已落地：`src/crescent/web/routers/knowledge.py::create_collection()` / `delete_collection()` 提供 `POST` / `DELETE /api/knowledge/collections`，`GET /collections` 的 `default_collection` 恒为 `""`；空态与增删 UI 见 `src/crescent/web/static/js/knowledge.js::loadCollections()` / `renderEmptyCollections()` / `setKbActionsEnabled()` 与 `src/crescent/web/templates/knowledge.html` 的 `#kb-create-modal`。
> P3/P4 已落地：`src/crescent/capability/knowledge/router.py::KnowledgeRouter.route()` 的 L0/L1/L2 分级、`src/crescent/capability/knowledge/retriever.py::KnowledgeRetriever.search()`（`collections=` 跨库 + query embedding 只算一次 + `_rrf()` 全局融合）、`tokenize.py::tokenize()` 复用，以及 `src/crescent/capability/tool/builtins/knowledge_tools.py` 的 `meta` property 动态库清单 + `execute()` 走 `search_routed()`、`src/crescent/capability/tool/tool_filter.py::ToolFilter.get_intent_tools()` 中文关键词子串加分，均已实现，无未落实阶段。
> 与当年方案的偏差：装配代码已从 `main.py` 迁到 `src/crescent/bootstrap/parts/capability.py::CapabilityInitializer._init_knowledge_manager()`（单 store 注入 manager / retriever / router）；配置载体由 `global_config.json` 改为 `global_config.yaml`；设计文档的补充章节落在 `docs/设计文档/知识库与RAG.md` §5.2 / §5.3；实现中另新增 `KnowledgeCollectionTool`（由 agent 建库 / 删库），超出原计划。
> 遗留项统一登记在 [遗留问题清单](../审查与方案/遗留问题清单.md)。

## 目标与硬约束

项目：crescent-grimoire（单人、多端共享会话的本地 AI 伴侣）。知识库（RAG）后端已基本可用，但 **多库路由** 与 **前端增删 collection** 均缺失。

**已与用户确认的两条硬约束 + 三个决策：**

1. **知识库不是必需功能**：默认不初始化任何知识库，完全由用户通过前端页面增删 collection。
   - 前端必须有「＋新建知识库」按钮 + 表单、`🗑 删除库` 按钮 + 二次确认。
   - 下拉框真正动态，零 collection 时渲染空态并禁用上传/检索按钮，绝不再伪造 `default`。
   - 后端拆掉 `default` 的 4 层硬编码兜底；不传 collection 时 ingest 报错、search 返回 `[]`。
2. **支持多知识库，路由放知识库模块内**：Router 两级（jieba/词典匹配为主、歧义才 LLM）+ Retriever 跨库融合，由 `knowledge_search` 工具缺省自动选库，agent_loop 保持纯净。

**已拍板决策：**
- 摄入到不存在的库 → **严格报错**（`must_exist=True`，避免幽灵目录）。
- `tool_filter` 中文修复 → **关键词子串匹配**（零新依赖、零冷启动）。
- 新建库表单 → **名称(必填) + 描述(可选) + 关键词(可选，建议填)**。

## 总体设计判断

1. collection 真相来源 = 目录 + `meta.json`；`index.json` 维持派生汇总（不改造为权威注册表）。
2. Router 归 KnowledgeManager 持有调用，Retriever 保持纯检索（只接受明确 collection 列表），无循环依赖。
3. 「零 collection」是一等合法状态，非异常：后端返回空、工具不进 prompt、前端渲染空态。

## 数据模型：`src/crescent/models/knowledge.py`

新增 `CollectionMeta`（dataclass）：
- `name: str`、`description: str = ""`、`keywords: list[str] = field(default_factory=list)`、`created_at: str`、`updated_at: str = ""`
- 派生统计（doc_count/chunk_count/embed_model）不放这里，由 `store.get_stats()` 提供。
- 新增 `RouteDecision`（dataclass）：`collections: list[str]`、`method: str`（empty/single/keyword/llm/fanout）、`reason`、`scores: dict`。

## 分阶段实施

### P1 — 后端 collection 生命周期 + 拆 default + 装配修正

**改文件：**
- `models/knowledge.py`：+ `CollectionMeta` + `RouteDecision`。
- `storage/knowledge_store.py`：+ `collection_exists()`、`list_collection_metas()`（扫目录+读 meta.json，无 meta 时合成默认，走 `_meta_cache`）、`get_collection_meta()`、`write_collection_meta()`（mkdir+原子写+清缓存+bump）、`create_collection_dir()`、`remove_collection_dir()`（安全 rmtree：`target.resolve().parent == base` 校验）。`list_collections()` 保留字符串版供内部用。
  - 建议：`_version` 拆为 per-collection `self._versions: dict[str,int]` + `version_of(c)`，跨库 fan-out 时避免单库写入使全部 BM25 缓存失效。
- `capability/knowledge/knowledge_manager.py`：
  - `__init__` 支持 `store: KnowledgeStore | None = None`（单实例注入）。
  - 新异常 `CollectionExistsError` / `CollectionNotFoundError`（继承 `IngestError`）。
  - 新校验 `_validate_name()`（路径穿越 + 长度 + `.` 开头）。
  - `create_collection(name, description, keywords)`、`update_collection(name, description, keywords)`、`delete_collection(name)`（rmtree + 刷新 index + `_invalidate_retriever()`）、`list_collections()` 返回 `list[dict]`（含元数据）。
  - 重写 `_resolve_collection(cfg, collection, *, must_exist=True)`：空 → 报错「未指定知识库…」（附可用列表）；否则 `_validate_name` + （`must_exist` 时存在性检查）。
- `core/config_manager.py`：`ConfigManager.get_knowledge_config()` 中 `default_collection` 默认值改 `""`；逐段合并元组加 `"route"` 段（见下）。
- `config/global_config.yaml`：knowledge 段 `default_collection` 改 `""`；加 `route` 段。
- `bootstrap/parts/capability.py::CapabilityInitializer._init_knowledge_manager()`：读 `enabled`，禁用则不注入 `knowledge_manager`（激活 503 死代码）；启用时 `KnowledgeStore` 单实例注入 manager + retriever + router，`attach_router()`。

**route 配置段（defaults + global_config.yaml）：**
```json
"route": {"enabled": true, "max_collections": 2, "keyword_min_score": 1.0,
          "margin": 1.5, "use_llm_fallback": true, "max_fanout": 3}
```

**验收：**
- 全新启动 `data/knowledge/` 不存在，`list_collections()==[]`，无异常。
- 单测：create→list→重名 409→delete→list 空；`delete_collection("../x")` 抛 ValueError。
- 不传 collection 的 `ingest_text` 报「未指定知识库」；`enabled=false` 时 `deps.get("knowledge_manager") is None`。
- 更新 `tests/test_knowledge_api.py` / `test_knowledge_retrieval.py`：fixture 补 `await manager.create_collection("kb")`。

### P2 — 前端增删 UI + 空态 + 去伪造 default

**改文件：**
- `web/routers/knowledge.py`：
  - 新增 `POST /api/knowledge/collections`（body: `CollectionCreateRequest{name, description, keywords}`）。
  - 新增 `DELETE /api/knowledge/collections/{name}`。
  - `_call` 错误码：子类 `CollectionExistsError`→409、`CollectionNotFoundError`→404（写在 `IngestError` 之前），`IngestError`→400。
  - `GET /collections`：返回的每个元素合并 `description/keywords/created_at`；`default_collection` 字段**保留但恒为 `""`**（deprecated，前端不再读）。
- `web/templates/knowledge.html`：toolbar 加「＋ 知识库」「🗑 删除库」按钮；页底加 `#kb-create-modal`（name 必填、description textarea 可选、keywords input 可选，标注“建议填，否则自动选库退化为全库检索”）；`knowledge.js?v=1`→`?v=2`。
- `web/static/js/knowledge.js`：
  - `loadCollections()` 重写：删掉伪造 `default` 的 `def` / `unshift` 兜底与 `currentCollection=def`；空数组→`renderEmptyCollections()` return；非空→`currentCollection` 不在列表时取 `names[0]`，解禁按钮。
  - 新增 `renderEmptyCollections(msg)`（select 置「暂无知识库」disabled、文档/检索区空态、按钮 `setKbActionsEnabled(false)`）与 `setKbActionsEnabled(v)`。
  - `initEvents` 加：打开/提交新建模态框（`API.post('/api/knowledge/collections', {...})` → `currentCollection=name; refreshAll()`）、删除按钮（`confirm` 二次确认 → `API.delete(...)` → 回空态）。
  - keywords 解析：`split(/[,，]/).map(trim).filter(Boolean)`。

**验收：** 全新环境开 `/knowledge` → 「暂无知识库」+ 按钮全灰 → 建库 → 下拉出现/按钮解禁 → 上传 → 统计正确 → 删除库回空态且目录消失。

### P3 — 多库路由 + Retriever 跨库融合

**改文件：**
- 新增 `capability/knowledge/tokenize.py`：`tokenize(text)` 从 `retriever.py::_BM25Index.__init__()` 抽出，`retriever` 复用。
- 新增 `capability/knowledge/router.py`：`KnowledgeRouter.route(query, max_collections)`：
  - L0 短路：无库→`empty`；单库→`single`；`route.enabled=False`→`fanout` 全库。
  - L1 `_keyword_scores`：keywords 整串命中 +2.0、name 命中 +1.5、description 分词交集 +1.0/词（上限3）。`best>=keyword_min_score 且 best>=second*margin` → `keyword`。
  - L2 歧义/全0 → `use_llm_fallback` 且 `has_purpose(PURPOSE_CLASSIFY)` 时 `_llm_classify`（过滤非法名，失败降级 top-k/全量 fanout）。
- `retriever.py`：`search(query, collection=None, top_n=None, *, collections=None)`：
  - `targets` 解析（空→返回 `[]`）。
  - **query embedding 只算一次**（先 `gather(_dense_available)` 再 embed）。
  - 抽 `_search_one(query, collection, qvec, rcfg, kcfg)` 返回 `(chunks, bm25_hits, dense_hits)`；`_dense_search` 增 `qvec` 参数。
  - `gather` 并行 N 库，`return_exceptions=True`，单库异常跳过。
  - **全局候选池 + 全局 RRF**：`_rrf(rank_lists: list[list[tuple[int,float]]], candidate_k)` 接收每库的 bm25/dense 列表；`_maybe_rerank` 零改动（吃 chunks+candidates）。
  - BM25 缓存 `dict[str, tuple[version,_BM25Index]]` 完全复用。
- `knowledge_manager.py`：`attach_router()` + `search_routed(query, collection=None, top_n=None)` 返回 `(results, RouteDecision)`；Web 层沿用 `search()`（保持 list 返回，零破坏）。
- `config_manager`/`global_config.yaml`：route 段（P1 已加）。

**验收：** 建 2~3 个描述互斥的库 → 关键词问题只查1库（日志 `method=keyword`）→ 模糊问题触发 `llm`/`fanout` 且结果 `collection` 跨库混合 → 断 rerank 降级 RRF 仍跨库返回 → 单库损坏其余库正常。

### P4 — 工具层 + tool_filter + 端到端

**改文件：**
- `builtins/knowledge_tools.py`：
  - `KnowledgeSearchTool.__init__(manager=None)`、`KnowledgeIngestTool.__init__(manager=None)`；构造处（`tool_manager.py::ToolManager.register_builtin_tools()`）注入 `extras["knowledge_manager"]`。
  - `meta` 为 property，动态渲染：`_collections()` 读 `manager.list_collections()`（同步、走 `_meta_cache`）；有库时 description 列出库清单、`is_core = True`；0 库时 description 提示无库、`is_core = False`（动态 core + 修好 tool_filter 双保险）。
  - `execute` 调 `search_routed`，结果头加「已在知识库 [a,b] 检索到 N 条」；0 结果列可用库名。
- `tool_filter.py::ToolFilter.get_intent_tools()`：保留英文 split；新增「关键词整串子串命中」`score += sum(1 for kw in kws if kw and kw in text)`；category 判断修单字中文误命中。
- `docs/设计文档/知识库与RAG.md`：补多库路由 / Collection 生命周期（现落在 §5.2 / §5.3）。

**验收：**
- `format_tools_for_prompt(["knowledge_search"])` 输出含真实库清单；0 库时 `is_core is False`，有库变 True。
- `ToolFilter.get_intent_tools("帮我查一下知识库里关于部署的资料", set())` 能返回 `knowledge_search`（当前必返回空，作为回归基线）。
- 端到端：中文直接问库内问题 → `knowledge_search` 进 prompt 被调用 → 回答带来源引用。

## 风险与取舍

1. **index.json 不作权威注册表**：代价是列库读 N 个 meta.json，用 `_meta_cache` 化解；收益是删库=rmtree 一步、单目录自洽、老目录向后兼容。
2. **BM25 全量内存索引规模**：单库约 1 万 chunk≈30~50MB 常驻 + 秒级建索引；跨库 fan-out 线性放大。故 P1 拆 per-collection version。总 chunk 超 2 万再考虑倒排/FTS5，本次不做。
3. **路由误判兜底**：描述/关键词为空的库 L1 拿 0 分会进 L2/fanout，不被漏；LLM 失败降级全量 fanout（宁可多查）；工具输出明示检索了哪些库，0 结果列全部可用库供 LLM 重试。
4. **双 store 实例遗留**：P1 用 `store=` 注入修掉，否则新 `_meta_cache` 与 retriever 缓存会错配。
5. **删除不可逆**：已加 `.resolve().parent==base` 校验；先直删，简单优先。

## 关键文件速查

- `src/crescent/models/knowledge.py`
- `src/crescent/storage/knowledge_store.py`
- `src/crescent/capability/knowledge/knowledge_manager.py`
- `src/crescent/capability/knowledge/retriever.py`
- `src/crescent/capability/knowledge/router.py`（新）
- `src/crescent/capability/knowledge/tokenize.py`（新）
- `src/crescent/capability/tool/builtins/knowledge_tools.py`
- `src/crescent/capability/tool/tool_manager.py::ToolManager.register_builtin_tools()`
- `src/crescent/capability/tool/tool_filter.py::ToolFilter.get_intent_tools()`
- `src/crescent/web/routers/knowledge.py`
- `src/crescent/web/templates/knowledge.html`
- `src/crescent/web/static/js/knowledge.js`
- `src/crescent/core/config_manager.py::ConfigManager.get_knowledge_config()`
- `src/crescent/bootstrap/parts/capability.py::CapabilityInitializer._init_knowledge_manager()`
- `config/global_config.yaml`（knowledge 段）
- `docs/设计文档/知识库与RAG.md`
