# crescent-grimoire 知识库（RAG）实现计划

> 状态：已实现（capability/knowledge/ 全套 + storage/vector_store.py + knowledge_tools.py + web/routers/knowledge.py；正文保留为决策记录）

> **实施状态（2026-10-17 核对）**：已实施。
> 核心链路全部落地：摄入与分块 `src/crescent/capability/knowledge/loaders.py::load_file()` / `src/crescent/capability/knowledge/chunker.py::chunk_document()` / `src/crescent/capability/knowledge/embedder.py::embed_texts()`，落盘 `src/crescent/storage/vector_store.py::VectorStore.append()` + `src/crescent/storage/knowledge_store.py::KnowledgeStore.append_chunks()`，检索 `src/crescent/capability/knowledge/retriever.py::KnowledgeRetriever.search()`（BM25 + dense + RRF + rerank），门面 `src/crescent/capability/knowledge/knowledge_manager.py::KnowledgeManager`，工具 `src/crescent/capability/tool/builtins/knowledge_tools.py`，Web 侧 `src/crescent/web/routers/knowledge.py` + `src/crescent/web/templates/knowledge.html`，并已补 `docs/设计文档/知识库与RAG.md`；Provider/Engine 侧 `src/crescent/core/llm_engine.py::LLMProvider.embed()` / `rerank()`、`PURPOSE_EMBEDDING` / `PURPOSE_RERANK`、`src/crescent/core/parts/provider_router.py::ProviderRouterMixin.has_purpose()` / `_resolve_strict()` 均已实现，`numpy` 也已进主依赖。
> 与当年方案的偏差：① 配置由 `providers.*.capability` 单层改为 `providers`（连接）+ `models`（别名带 `capability`）两层，`src/crescent/core/config_manager.py::ConfigManager.get_knowledge_config()` 读 `config/global_config.yaml` 的 `knowledge` 块；② 文档元数据不再用 `documents.jsonl` 追加墓碑，改由 `src/crescent/storage/knowledge_store.py::KnowledgeStore.save_documents()` 原子重写 `documents.json`，删除是物理移除（`KnowledgeManager.delete_document()`）；③ 工具由 2 个拆成 3 个（`knowledge_search` / `knowledge_ingest` / `knowledge_collection`，注册于 `src/crescent/capability/tool/tool_manager.py::ToolManager.register_builtin_tools()`）；④ `bm25_cache.json` 未落盘，改为 `KnowledgeRetriever._get_bm25()` 的内存索引 + per-collection 版本号失效（`KnowledgeStore.version_of()`）。
> 方案未含而后补：多库路由与 collection 增删 `src/crescent/capability/knowledge/router.py::KnowledgeRouter` + `src/crescent/web/routers/knowledge.py` 的 `/collections`、`/documents/text`；仍未做的是 §4.6 的 `get_chunk(with_neighbors)` 动作与 `tags` 过滤，以及 §六 预留的 `ingest(contextualize=...)` 开关。
> 遗留项统一登记在 [遗留问题清单](../审查与方案/遗留问题清单.md)。

## 一、现状诊断

**结论：项目零向量基础，但扩展点异常干净，改造成本低。**

| 维度 | 现状 | 对 RAG 的影响 |
|---|---|---|
| 向量检索 | 规划时全局 grep `embedding/vector/faiss/cosine/bm25` **零命中** | 一切从头建 |
| 现有"相关性" | `capability/memory/ranking.py::lexical_relevance()` 是 **jieba 词级重叠**打分 + 模块级停用词表 `_LEXICAL_STOP_WORDS` | 可直接改造成 BM25 |
| 存储层 | `StateStore`/`AppendStore` 双 ABC + `FileStateStore`(原子写) / `FileAppendStore`(跨平台文件锁现为 `utils/file_lock.py::lock_file()` / `unlock_file()`：Windows `msvcrt.locking` / Unix `fcntl.flock`)；知识库自身无数据库（实体元数据已另由 `storage/meta_db.py::MetaDB` 承载） | 新增 VectorStore 有现成范式（仿 `blob_store.py`），文件锁可直接复用 |
| LLM 抽象 | `LLMProvider` 4 个抽象方法 + 扩展点 `embed()`/`rerank()`/`supports_embedding()`/`supports_rerank()`（已按本方案落地）；`BaseOpenAICompatibleProvider` 持 httpx client，`_chat_endpoint`/`_embed_endpoint`/`_rerank_endpoint` 是类属性 | 加 `_embed_endpoint`/`_rerank_endpoint` 即可 |
| 配置 | `config/global_config.yaml` 是唯一配置真源（规划时只有 1 个 provider=`default`/siliconflow）；现 `models` 另有 `embedding`/`reranker`，`llm_routing` 含 `embedding`/`rerank` | 加 provider 条目即可，`initialize()` 一行不改 |
| 依赖 | 运行时依赖（规划时 13 个）**无 faiss/chromadb/torch/tiktoken**，检索相关有 jieba；numpy 已按本方案进主依赖（`pyproject.toml`） | numpy 是唯一必要新增 |
| 工具层 | `BaseTool` + `ToolMeta`(name/description/keywords/is_core/param_schema) + ToolFilter 关键词动态匹配(≤3) | 仿 `memory_tools.py` 加工具 |
| 文档 | 规划时 `docs/` 无任何 RAG 设计 | 已补 `[知识库与RAG](../设计文档/知识库与RAG.md)` |

---

## 二、业界方案对比（结合本项目取舍）

### 2.1 检索架构：五种 pattern

| 方案 | 业界评价 | 本项目适配 |
|---|---|---|
| Naive RAG（embed→top-k→塞context） | 万级文档以上必崩 | ❌ 太弱，rerank 是白捡的收益 |
| **Hybrid + Rerank** | 2026 生产基线，recall@8 0.79→**0.91** | ✅ **采用**。jieba 已在依赖里，BM25 纯 Python ~60 行，边际成本≈0 |
| Agentic RAG（自校验重查） | 适合高风险领域 | ⚠️ 本项目 Agent 本就能多轮调工具，天然近似 |
| Graph RAG | 适合合同/法条等强关联实体 | ❌ 过重 |
| Multimodal RAG | 图文混合 | ❌ 暂不需要 |

**关键数据**：rerank 是全栈性价比最高的一环——top-3 精度 +20~40%，仅 +100ms。且"检索太少 rerank 无事可做"，必须 retrieve 30-100 → rerank 到 5-8。

### 2.2 向量存储：四选一

| 方案 | 优 | 劣 | 判定 |
|---|---|---|---|
| **JSONL/裸二进制 + numpy 暴力** | 零架构负担，契合项目"纯文件"哲学；1万chunk×1024维=40MB，单查~10ms | 5万 chunk 以上变慢 | ✅ **采用** |
| 纯 Python 零依赖 | 一个依赖不加 | 1万×1024维 百毫秒级 + 内存膨胀数倍 | ❌ 省错了地方 |
| sqlite-vec | 单文件、支持元数据过滤、性能好 | 打破 `docs/03_存储层设计` 明写的"无需数据库" | ⏭️ 留作演进 |
| Chroma/LanceDB | 开箱即用 | 重依赖 + 额外文件格式，单人系统过重 | ❌ |

**存储格式决策**：向量用**裸 `.f32` 连续块**而非 `.npy` / JSONL——
- JSONL 存 float 体积膨胀 6-8 倍（1024维一行 ~20KB vs 4KB），解析要数秒
- `.npy` 有 header，追加需重写 header，破坏 append-only
- 裸 f32：`tobytes()` 追加 O(1)，`np.fromfile` 全内存懒加载（弃用 memmap：Windows 下句柄常驻导致 compact 时 rename 失败），dim 存 meta

### 2.3 分块策略

2026 基准实测：**递归字符分块 512 token 胜过语义分块（69% vs 54%）**——语义分块产出平均 43 token 的碎片，上下文不足。overlap 10-20%。表格/代码块不可切。

→ 采用递归分块 1000 字符（中文≈550 token）+ 150 字符 overlap，代码块/表格设为原子单元。

**Contextual Retrieval**（Anthropic，LLM 给每块加上下文前缀，+35%）：成本是每 chunk 一次 LLM 调用，暂不做，但用 **heading_path 前缀**做零成本近似。

### 2.4 模型选型（走 SiliconFlow，已有 key）

| 用途 | 模型 | 维度/上下文 | 价格 |
|---|---|---|---|
| Embedding | `BAAI/bge-m3` | 1024 / 8192 | **免费** |
| Embedding 备选 | `Qwen/Qwen3-Embedding-0.6B` | / 32768 | 极低 |
| Rerank | `BAAI/bge-reranker-v2-m3` | 512 token/pair | 极低 |

中文场景 BGE 系列在同义词/近义词推理上优于 OpenAI text-embedding-3-small。切本地只需改 `type: ollama` + `base_url`。

---

## 三、已确认的四个决策

1. **定位**：外部文档资料库（PDF/MD/txt/网页），与现有 memory 系统**解耦**
2. **模型**：API 为主（SiliconFlow）+ 配置可切本地（Ollama / 任意 OpenAI 兼容）
3. **存储**：JSONL + numpy 暴力检索
4. **召回**：Agent 工具显式调用，**不做** ContextManager 自动注入

---

## 四、实施方案

### 4.1 文件清单

**新增 12 个**

| 路径 | 职责 |
|---|---|
| `src/crescent/models/knowledge.py` | `KnowledgeDocument` / `KnowledgeChunk` / `RetrievedChunk` |
| `src/crescent/storage/vector_store.py` | `VectorStore.append/search/load/compact` |
| `src/crescent/storage/knowledge_store.py` | 文档/分块元数据落盘（自持 base_dir，**不塞进 1213 行的 StorageManager**） |
| `src/crescent/utils/file_lock.py` | 跨平台文件锁工具（从 `storage/file_stores.py` 提取的 `lock_file()` / `unlock_file()`，`VectorStore` 与 `FileAppendStore` 共用） |
| `src/crescent/capability/knowledge/__init__.py` | 子包导出 |
| `.../knowledge/loaders.py` | 文件/URL → 纯文本 |
| `.../knowledge/chunker.py` | 递归分块（纯函数，易测） |
| `.../knowledge/embedder.py` | 批量 embed + 限流重试 |
| `.../knowledge/retriever.py` | BM25 + dense + RRF + rerank |
| `.../knowledge/knowledge_manager.py` | 门面，唯一对外入口 |
| `src/crescent/capability/tool/builtins/knowledge_tools.py` | `KnowledgeSearchTool` / `KnowledgeManagerTool` |
| `src/crescent/web/routers/knowledge.py` | 管理 API |

外加 `web/templates/knowledge.html`、`web/static/js/knowledge.js`、`docs/设计文档/知识库与RAG.md`

**改动 10 个**：`core/llm_engine.py`、`core/providers/base_openai.py`、`core/providers/ollama_provider.py`、`config/global_config.yaml`、`capability/tool/tool_manager.py`（`ToolManager.register_builtin_tools()` 注册）、`bootstrap/parts/capability.py`（`CapabilityStepsMixin._init_knowledge_manager()` 注入 `ctx.extras["knowledge_manager"]`，原 `main.py` extras 注入已整体迁入 bootstrap）、`web/app.py`（`_ROUTE_TABLE`）、`web/templates/settings.html`（模型分组）、`web/static/js/settings.js`（分组渲染+路由过滤）、`storage/file_stores.py`（文件锁改为引用 `utils/file_lock.py`）、`pyproject.toml`

**顺带**：停用词表统一复用、避免第三份拷贝——实际落在 `capability/memory/ranking.py` 的模块级 `_LEXICAL_STOP_WORDS`，知识库检索侧改用 `capability/knowledge/tokenize.py::tokenize()`。

### 4.2 数据模型与磁盘布局

```python
@dataclass
class KnowledgeDocument:
    doc_id: str = field(default_factory=lambda: f"doc_{generate_id()}")
    collection: str = "default"
    title: str = ""
    source_type: str = "file"      # file | url | text
    source_uri: str = ""
    content_hash: str = ""         # sha256(归一化正文) — 去重键
    mime: str = ""
    size_bytes: int = 0
    chunk_count: int = 0
    embed_model: str = ""          # 模型指纹，换模型后拒绝检索
    embed_dim: int = 0
    tags: list[str] = field(default_factory=list)
    status: str = "ready"          # pending | embedding | ready | failed
    error: str = ""
    active: bool = True
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = ""

@dataclass
class KnowledgeChunk:
    chunk_id: str = ""             # f"{doc_id}#{ordinal:04d}"
    doc_id: str = ""
    collection: str = "default"
    ordinal: int = 0
    text: str = ""
    heading_path: str = ""         # "3 渠道体系 > 3.2 QQ 配置"
    char_start: int = 0
    char_end: int = 0
    token_estimate: int = 0
    title: str = ""                # 冗余，检索直出引用免二次查表
    source_uri: str = ""
    tags: list[str] = field(default_factory=list)
    vector_row: int = -1           # vectors.f32 中的行号
    active: bool = True
    ts: str = field(default_factory=lambda: datetime.now().isoformat())
```

```
data/knowledge/
  index.json                  # {collections:[{name,doc_count,chunk_count,embed_model,dim,updated_at}]}
  {collection}/
    documents.jsonl           # append-only，删除=追加 active:false 新行
    documents.json            # 物化索引（仿 memory_index.json）
    chunks.jsonl              # 不含向量
    vectors.f32               # 裸 float32 连续块，行序 == vector_row
    vectors.meta.json         # {dim, count, model, normalized: true}
    bm25_cache.json           # 懒构建缓存
    raw/{doc_id}.txt          # 解析后全文（仿 blob_store），供 reindex / 邻块扩展
```

> **写入顺序强制：先 vectors 后 chunks**，否则 `vector_row` 会悬挂引用。

### 4.3 Provider 扩展

**`LLMProvider` 新增（非 abstractmethod，避免 7 个现有 provider 被迫实现）**

```python
async def embed(self, texts: list[str], **kwargs) -> list[list[float]]:
    raise NotImplementedError(f"{type(self).__name__} 不支持 embedding")

async def rerank(self, query: str, documents: list[str],
                 top_n: int | None = None, **kwargs) -> list[tuple[int, float]]:
    """返回 [(原始下标, 相关性分数)]，按分数降序。"""
    raise NotImplementedError(f"{type(self).__name__} 不支持 rerank")

def supports_embedding(self) -> bool: return False
def supports_rerank(self) -> bool: return False
```

**`BaseOpenAICompatibleProvider`**：加类属性 `_embed_endpoint = "embeddings"` / `_rerank_endpoint = "rerank"`（Ollama 覆写为 `"v1/embeddings"`）。embed 响应**必须按 `index` 排序**再取 embedding。复用 `_last_usage` 记账。

**独立 provider 实例**（同一实例不可能既 chat 又 embed，`model` 是实例级字段）。现有 `initialize()` **一行不改**。通过 `capability` 字段区分 provider 能力类型（前端分组展示依据，后端透传存储）：

```jsonc
"providers": {
  "default":   { /* 现有 Kimi-K2.6 */ },  // 无 capability → 默认 "chat"
  "embedding": {"type":"siliconflow","model":"BAAI/bge-m3","capability":"embedding","api_key":"...","timeout_seconds":60},
  "reranker":  {"type":"siliconflow","model":"BAAI/bge-reranker-v2-m3","capability":"rerank","api_key":"...","timeout_seconds":60}
},
"llm_routing": { /* 现有 6 项 */, "embedding":["embedding"], "rerank":["reranker"] }
```

> **`capability` 字段约定**：`chat`（默认，不写即 chat）| `embedding` | `rerank`。后端 `initialize()` 遍历创建实例时不感知此字段（`dict.get()` 默认值兜底），仅前端据此分组渲染、动态控制表单字段、路由下拉过滤。

**`LLMEngine` 有个真实的坑必须堵**：`core/parts/provider_router.py::ProviderRouterMixin._resolve_provider()` 在 purpose 未配置时 fallback 到第一个 provider —— embed 打到 chat 模型必然 4xx。新增：

```python
PURPOSE_EMBEDDING = "embedding"
PURPOSE_RERANK = "rerank"

def has_purpose(self, purpose: str) -> bool: ...        # 是否显式路由（不走 fallback）
def _resolve_strict(self, purpose: str) -> LLMProvider | None: ...  # 未配置返回 None
async def embed(self, texts, purpose=PURPOSE_EMBEDDING) -> list[list[float]]
async def rerank(self, query, documents, top_n=8, purpose=PURPOSE_RERANK) -> list[tuple[int,float]]
```

复用现有 `ProviderStats` + `UsageTracker` 分账。`has_purpose("embedding")` 为 False → `KnowledgeManager.enabled=False`，工具明确报"知识库未配置 embedding provider"。

**新增 `knowledge` 配置块**（`core/config_manager.py::ConfigManager.get_knowledge_config()`，仿 `ConfigManager.get_intent_config()`）：

```jsonc
"knowledge": {
  "enabled": true,
  "default_collection": "default",
  "chunk":    {"target_chars":1000,"overlap_chars":150,"min_chars":120,"max_chars":2000},
  "embed":    {"batch_size":16,"max_concurrency":2,"max_retries":3,"dim":1024,"normalize":true},
  "retrieve": {"dense_k":40,"bm25_k":40,"candidate_k":30,"rerank_top_n":6,
               "min_score":0.2,"rerank_char_limit":1200,"hybrid":true},
  "output":   {"max_chars_per_chunk":600,"max_total_chars":3000},
  "ingest":   {"max_file_mb":20,
               "allowed_ext":[".md",".txt",".rst",".pdf",".html",".htm",".json",".csv",".py"]}
}
```

### 4.4 摄入流水线

**loaders.py**
- `.md/.txt/.rst/.py/.json/.csv` → 直读 UTF-8（沿用 `capability/tool/builtins/file_utils.py::BINARY_EXTENSIONS` 二进制黑名单）
- `.html` / URL → **直接复用** `capability/tool/builtins/web_tools.py::_extract_with_readability()` + `_html_to_markdown()`，零新依赖、与 web_fetch 行为一致
- `.pdf` → `try: import pypdf`，缺失时明确报错 `PDF 解析需要 pip install 'crescent-grimoire[knowledge]'`，**不静默降级**（避免垃圾文本入库）
- 归一化：统一 `\n`、3+ 空行压成 2、保留标题行

**chunker.py**（递归字符分块，不用 jieba）
1. 按 `^#{1,6} ` 切 section，维护 heading 栈生成 `heading_path`
2. section 内递归分隔符 `["\n\n","\n","。","！","？","；",". "," ",""]`，目标 1000 字符
3. ` ```代码块` 与 Markdown 表格为**原子单元**，仅超 `max_chars` 才硬切
4. overlap 150 字符，从上块尾部按句边界回退
5. 每块正文前置 `heading_path` 一行（既进 embedding 又进 BM25）
6. `< min_chars=120` 的碎块并入前一块

**embedder.py**：按 batch_size 分批、`Semaphore(max_concurrency)` 限流、指数退避重试、429 特判 `sleep(retry_after)`、`normalize=True` 做 L2 归一化（点积即余弦）。

**ingest 流程**（`ingest_file/ingest_url/ingest_text` 共用）
1. load → normalize → `content_hash = sha256(text)`
2. hash 命中 active 文档 → 直接返回 `已存在: doc_xxx`
3. 写 `raw/{doc_id}.txt`，追加 doc(status=`embedding`)
4. chunk → 同 collection 内 chunk 文本 hash 去重
5. embed 全部成功 → **先** `vector_store.append()` 拿 rows，**再** `append_chunks()`；任一步失败 → doc 置 `failed`，**不写任何 chunk**（原子性）
6. doc 置 `ready` → `rebuild_document_index()` → `retriever.invalidate()`（仿 `MemoryStore._version`）

**删除/重建**
- `delete_document`：documents.jsonl 追加 `active:false` + 重建 index；chunk 走内存 mask，向量不动（O(1)）
- `compact`：重写 chunks.jsonl + vectors.f32 仅留 active、重排 vector_row（仿 `compact_memory_entries` 的 `.bak` 归档）
- `reindex`：换模型时从 `raw/` 全量重跑

### 4.5 检索流水线

```
query
 ├─ dense: q_vec = embed([query])[0]; scores = mat @ q_vec (已归一化) → top 40
 └─ bm25:  jieba.cut_for_search(query) - CHINESE_STOPWORDS, k1=1.5 b=0.75 → top 40
      ↓ RRF 融合  score = Σ 1/(60 + rank_i)  → candidate_k = 30
      ↓ 各 chunk 截断到 1200 字符（reranker 512 token 硬限制）
      ↓ llm_engine.rerank(query, docs, top_n=6)
      ↓ 过滤 relevance_score < 0.2
    list[RetrievedChunk]
```

- **上 hybrid 的理由**：jieba 已是主依赖，BM25 ~60 行、1万 chunk 全内存 <20ms；中文场景纯向量对专名/型号/代码标识符召回明显偏弱
- BM25 索引懒加载 + `bm25_cache.json`，按 chunk count + 版本号失效
- 向量矩阵 `np.fromfile` 全内存懒加载（读后关句柄，Windows 友好；目标规模 1万×1024=40MB 可接受）
- rerank 不可用 → 降级取 RRF 名次 top 6，`logger.warning` 一次

### 4.6 工具层（两个工具，不合并）

不合并的理由：ToolFilter 靠 keywords 动态匹配（≤3 个），检索是高频低风险、管理是低频含删除，混在一个 description 会稀释匹配质量。

**`KnowledgeSearchTool`**
```python
ToolMeta(
    name="knowledge_search",
    description="检索个人知识库（已导入的文档/PDF/网页收藏），返回带来源引用的相关片段。"
                "当用户问题涉及已收藏的资料、手册、笔记、论文时使用。",
    category="data",
    keywords=["知识库","资料","文档","查资料","手册","笔记","收藏","knowledge","kb","检索","论文","参考"],
    param_schema={"type":"object","properties":{
        "query":{"type":"string","description":"检索问题（自然语言，越具体越好）"},
        "collection":{"type":"string","description":"知识集合名，默认 default"},
        "top_k":{"type":"integer","description":"返回条数，默认 5，上限 10"},
        "tags":{"type":"string","description":"标签过滤，逗号分隔（可选）"}},
        "required":["query"]},
    is_core=False,   # 靠关键词动态触发，不占恒定预算
    source="builtin",
)
```

返回格式（每条正文截 600 字符，总量压到 2000 以下以避开 blobify 阈值）：
```
知识库检索 "如何配置 QQ 渠道" — 命中 3/128 chunk

[1] 渠道体系.md › 3.2 QQ 渠道配置   (0.87)
    在 config/global_config.yaml 的 listeners.qq 下填写 appid 与 secret……
    ref: doc_a1b2#0007

需要完整原文: knowledge_manager(action="get_chunk", chunk_id="doc_a1b2#0007")
```

**`KnowledgeManagerTool`**：keywords `["导入文档","知识库管理","建索引","收藏文章"]`，action ∈ `list_collections | list_docs | ingest_file | ingest_url | ingest_text | get_chunk(with_neighbors) | delete_doc | stats | rebuild`。`ingest_file` 走 `ctx.resolve_safe_path()` 沙盒校验。

两者经 `ctx.extras["knowledge_manager"]` 取门面。注册进 `capability/tool/tool_manager.py::ToolManager.register_builtin_tools()`，加分类注释「知识库 (2)」。

### 4.7 Web 管理界面

`web/routers/knowledge.py`（仿 `routers/memory.py` 的 Pydantic + `Depends(get_deps)`）：

```
GET    /api/knowledge/collections
GET    /api/knowledge/documents?collection=&q=&status=
POST   /api/knowledge/documents/upload      # UploadFile，python-multipart 已在依赖
POST   /api/knowledge/documents/url
DELETE /api/knowledge/documents/{doc_id}
POST   /api/knowledge/search                # 调试召回质量，价值很高
POST   /api/knowledge/rebuild?collection=
GET    /api/knowledge/stats
```

上传耗时长 → `asyncio.create_task` 后台跑，前端轮询 `status`（不引入队列）。页面仿 `memory.html`；`_ROUTE_TABLE` 中插在 `pages` **之前**；`base.html` 加导航项。

### 4.8 前端设置页适配（Provider 分组 + 路由过滤）

**设计原则**：后端保持统一 `providers` 池不变，前端按 `capability` 字段分组渲染 + 路由下拉按用途过滤。

#### 4.8.1 布局拆分

原「LLM 配置」tab 内的 Provider 池 + 路由表拆为 **3 个分组区域** + 路由表：

```
┌─ 对话模型 (Chat) ──────────────────────────────────────┐
│  用于对话生成、意图解析、上下文压缩等核心功能             │
│  [Provider 卡片...]                                  │
│                                      [+ 新增对话模型]   │
└──────────────────────────────────────────────────────┘
┌─ 知识库模型 (Knowledge) ────────────────────────────────┐
│  用于知识库 RAG 的向量嵌入与重排序                       │
│  ── Embedding 向量模型 ──                               │
│  [Provider 卡片...]                                   │
│                                      [+ 新增 Embedding] │
│  ── Rerank 重排模型 ──                                  │
│  [Provider 卡片...]                                   │
│                                         [+ 新增 Rerank] │
│  ⚠ 未配置 Embedding/Rerank 时，知识库功能将自动禁用     │
└──────────────────────────────────────────────────────┘
┌─ 用途路由表 ──────────────────────────────────────────┐
│  智能体循环    → [default ▼]  [+ 降级]                  │
│  意图解析      → [default ▼]                            │
│  ...                                                  │
│  ───────────────────────────────────────────            │
│  向量嵌入      → [embedding ▼]  (仅允许 Embedding) │
│  重排序        → [reranker  ▼]  (仅允许 Rerank)    │
└──────────────────────────────────────────────────────┘
```

#### 4.8.2 字段动态控制

| 分组 | 可见字段 | 隐藏字段 |
|---|---|---|
| **对话模型** (capability=chat) | type, model, api_key, base_url, temperature, max_tokens, timeout, 多模态开关 | — |
| **Embedding** (capability=embedding) | type, model, api_key, base_url, timeout | temperature, max_tokens, 多模态开关 |
| **Rerank** (capability=rerank) | type, model, api_key, base_url, timeout | temperature, max_tokens, 多模态开关 |

#### 4.8.3 路由下拉按 capability 过滤

路由表的 provider 下拉**不是列出所有 provider**，而是按 purpose 类型过滤：

```javascript
function getAvailableProviders(purposeKey) {
    const allProviders = Object.entries(_providersData);
    if (purposeKey === 'embedding') {
        return allProviders.filter(([_, cfg]) => cfg.capability === 'embedding');
    }
    if (purposeKey === 'rerank') {
        return allProviders.filter(([_, cfg]) => cfg.capability === 'rerank');
    }
    // 其他 purpose：只显示 chat 类型（默认）
    return allProviders.filter(([_, cfg]) => !cfg.capability || cfg.capability === 'chat');
}
```

从 UI 层面防止把 chat 模型路由到 embedding/rerank purpose。

#### 4.8.4 前端 JS 核心改动

```javascript
// 用途选项常量
const CAPABILITIES = [
    { value: 'chat',      label: '对话模型 (Chat)' },
    { value: 'embedding', label: '向量模型 (Embedding)' },
    { value: 'rerank',    label: '重排模型 (Rerank)' },
];

// 统一分组渲染函数
function renderProviderGroup(capability, title, desc, fieldOptions) {
    const providers = Object.entries(_providersData)
        .filter(([_, cfg]) => (cfg.capability || 'chat') === capability);
    // ... 渲染卡片，根据 fieldOptions 控制字段显隐
}

// 路由表追加两项
const ROUTING_PURPOSES = [
    // ... 现有 6 项 ...
    { key: 'embedding',   label: '向量嵌入 (Embedding)' },
    { key: 'rerank',      label: '重排序 (Rerank)' },
];

// collectProviders() 按 capability 收集
function collectProviders() {
    // chat 模型收集 temperature/max_tokens/multimodal
    // embedding/rerank 只收集 type/model/api_key/base_url/timeout + capability
}

// 知识库状态提示
function renderKnowledgeStatus() {
    const hasEmbedding = Object.values(_providersData).some(c => c.capability === 'embedding');
    const hasRerank = Object.values(_providersData).some(c => c.capability === 'rerank');
    // 未配置时显示警告提示
}
```

#### 4.8.5 改动量评估

| 改动 | 文件 | 工作量 |
|---|---|---|
| HTML 拆成 3 个分组区域 | `settings.html` | ~40 行 |
| `renderProviderGroup()` 统一渲染 | `settings.js` | ~60 行 |
| 路由下拉按 capability 过滤 | `settings.js` | ~15 行 |
| 路由表追加 embedding/rerank | `settings.js` | 2 行 |
| 知识库状态提示 | `settings.js` | ~15 行 |
| 后端 capability 字段透传 | 无需改动 | 0 行（`config.py` 已支持任意字段） |

**总计约 130 行前端改动，后端零改动。**

### 4.9 依赖变更

```toml
dependencies = [ ..., "numpy>=1.26" ]

[project.optional-dependencies]
knowledge = ["pypdf>=4.0", "python-docx>=1.1"]
```

`numpy` 进**主依赖**：它是检索链路地基，放 optional 会让 vector_store/retriever 遍布 try-import 降级分支；且 numpy 纯 wheel、无传递依赖。`pypdf/python-docx` 只在特定格式需要、降级路径清晰，放 optional。

---

## 五、分阶段实施

| Phase | 交付物 | 验收方式 |
|---|---|---|
| **P1 地基** | `utils/file_lock.py`（从 `file_stores.py` 提取跨平台文件锁）、`storage/file_stores.py` 重构引用、`models/knowledge.py`、`storage/vector_store.py`、`storage/knowledge_store.py`、Provider `embed/rerank`、`LLMEngine.embed/rerank/has_purpose/_resolve_strict`、配置块、numpy | 单测：写 100 条随机向量→读回 bit-perfect→余弦 top-k 与手算一致；`file_lock.py` 在 Windows 下加锁/解锁不抛异常；真实调 SiliconFlow embed 返回 1024 维；rerank 返回降序 index |
| **P2 摄入** | `loaders/chunker/embedder`、`KnowledgeManager.ingest_*/delete/rebuild` | 把 `docs/` 15 篇 md 全量入库，chunk 数 300-600；`vectors.f32` 字节数 == count×1024×4；重复导入被 hash 拦截；删除后 stats 正确 |
| **P3 检索+工具** | `retriever.py`、`knowledge_tools.py`、tool_manager/main.py 接线 | 单测：问「上下文压缩什么时候触发」top-1 命中 05 或 07 文档；关闭 rerank 降级不报错；真实对话中 ToolFilter 命中并调用 |
| **P4 Web+文档** | router + 知识库页面 + 设置页 Provider 分组 + `docs/设计文档/知识库与RAG.md` + compact | 浏览器完成 上传 PDF→列表→检索→删除 闭环；设置页「对话模型/知识库模型/路由表」分组正确、字段显隐正确、路由下拉过滤正确；重启后结果一致 |

---

## 六、风险与取舍

1. **规模天花板**：1024维 float32 全量驻留，1万 chunk=40MB/~10ms，5万=200MB/~60ms。**超 5 万应换 hnswlib 或 sqlite-vec** —— 届时只替换 `VectorStore` 一个类，接口不变（刻意留的演进点）。
2. **BM25 冷启动**：1万 chunk 全量 jieba 分词需 3-8s。缓解=懒加载 + `bm25_cache.json`；仍慢则退化为只索引 heading_path + 前 200 字。
3. **跨进程写并发**：`vectors.f32` 追加必须加文件锁。**直接复用 `storage/file_stores.py` 已有的跨平台实现（已提取为 `utils/file_lock.py::lock_file()` / `unlock_file()`）**（Windows: `msvcrt.locking`，Unix: `fcntl.flock`），将其提取到 `utils/file_lock.py` 作为公共工具，`FileAppendStore` 与 `VectorStore` 共同引用，避免重复代码。`VectorStore` 的二进制追加场景与 `FileAppendStore` 完全一致，锁粒度相同（per-file）。关键约束：`vectors.f32` 与 `chunks.jsonl` 的写顺序严格绑定（先向量后元数据），二者必须在**同一把锁**内完成，不可分开加锁。这是自实现二进制存储最易出事处。
4. **embedding 模型漂移**：换模型后旧向量语义空间不兼容。`vectors.meta.json` 记模型指纹，不匹配则**拒绝检索并提示 reindex**，绝不静默混用。
5. **token 估算不准**：无 tiktoken，`len//4` 对中文严重低估（中文约 1.5 字符/token）。rerank 截断按字符数保守取 1200。
6. **不做自动注入的代价**：完全依赖 LLM 主动调工具，关键词没触发=知识库不存在。缓解=keywords 列宽 + persona 里加一句「涉及个人资料库先 knowledge_search」。（用户已拍板，不推翻）
7. **不做 parent-child**：用 heading_path 前缀 + `get_chunk(with_neighbors=1)` 近似，覆盖 80% 场景。
8. **Contextual Retrieval 暂不做**：几千 chunk × 一次 LLM 调用成本不低。预留 `ingest(contextualize=False)` 开关。
9. **失败半成品**：ingest 中途失败会留 `raw/` 文件 + `failed` 记录——有意为之便于重试；Web 需提供「重试」「清理 failed」入口。
