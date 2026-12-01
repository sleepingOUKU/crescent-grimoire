# 知识库与 RAG

## 1. 概述

知识库（RAG）让机器人能够**摄入本地文档/网页/文本，并在对话中检索引用**——混合检索（BM25 + 向量 + 重排序），全部数据本地落盘，零外部服务依赖（embedding/rerank 走已配置的 Provider）。

```
capability/knowledge/
├── loaders.py            # 文件/URL → 归一化纯文本
├── chunker.py            # 递归字符分块（heading_path + 代码块/表格原子单元）
├── embedder.py           # 批量 embed（限流 + 重试 + L2 归一化）
├── retriever.py          # BM25 + dense + RRF + rerank（支持跨库全局 RRF）
├── router.py             # 多库路由（query → 目标 collection，见 §5.2）
├── tokenize.py           # jieba 分词（retriever / router 共用）
└── knowledge_manager.py  # 门面，唯一对外入口

storage/
├── knowledge_store.py    # 文档元数据（documents.json，RMW 原子重写）+ 分块元数据（chunks.jsonl）
└── vector_store.py       # 裸 float32 向量存储

models/knowledge.py       # KnowledgeDocument / KnowledgeChunk / RetrievedChunk / CollectionMeta / RouteDecision
```

调用链路：

```
工具/API → KnowledgeManager（门面）
  摄入: loaders → chunker → embedder → VectorStore + KnowledgeStore
  检索: KnowledgeRetriever（BM25 ∥ dense）→ RRF → rerank → 工具层截断输出
```

---

## 2. 存储层

### 2.1 磁盘布局

```
data/knowledge/
  index.json                    # collections 概览（派生汇总）
  uploads/{ts}{ext}             # 上传文件持久化副本（source_uri 指向它）
  {collection}/
    meta.json                   # collection 元数据（description/keywords/created_at，见 §5.3）
    documents.json              # 文档元数据唯一真相（RMW 原子重写，无墓碑行）
    chunks.jsonl                # 分块元数据（不含向量）
    raw/{doc_id}.txt            # 解析后全文（供 rebuild / 邻块扩展）
    vectors.f32                 # 裸 float32 连续块，行序 == vector_row
    vectors.meta.json           # {dim, count, model, normalized}
```

**路径解析（统一经 `core/paths`）**：知识库根目录由 `crescent.core.paths.resolve_dir(base_dir, "knowledge")` 解析——`base_dir` 缺省时落在数据根目录下的 `knowledge/`；数据根目录默认是项目根下的 `data/`，可被环境变量 `CRESCENT_DATA_DIR` 整体覆盖。KnowledgeManager 与 KnowledgeStore 共享同一路径解析，调用方不再各自硬编码 `data/knowledge`。将 `CRESCENT_DATA_DIR` 指向临时目录即可实现测试环境数据隔离，避免测试向真实 `data/` 写入知识库/向量数据。

### 2.2 向量存储（VectorStore）

- **裸 `.f32` 连续块**而非 `.npy`/JSONL：`tobytes()` 追加 O(1)；JSONL 存 float 体积膨胀 6-8 倍；`.npy` header 追加需重写
- 读取用 `np.fromfile` **全内存懒加载**（读后关句柄，Windows 友好；不用 `np.memmap`——句柄常驻会导致 compact 时 rename 失败）
- 向量已 L2 归一化 → **点积即余弦相似度**，`argpartition` O(n) top-k
- compact：按 active mask 重写 `.f32`（先 `.bak`），返回旧→新行号映射，由门面重排 `chunk.vector_row`

### 2.3 元数据存储（KnowledgeStore）

- `documents.json` / `meta.json` RMW 原子重写（read-modify-write：唯一 `.tmp` + `replace`），删除 = 物理移除条目，无墓碑行累积
- 追加写（`chunks.jsonl`）与向量写（`vectors.f32`）经**跨平台文件锁**保护（`utils/file_lock.py`：Windows `msvcrt.locking` / Unix `fcntl.flock`）
- per-collection `_version` 缓存失效计数：检索器的 BM25 索引按 version 失效

### 2.4 写入顺序约束

摄入必须先写 `vectors.f32` 再写 `chunks.jsonl`（同一批原子写入），否则 `chunk.vector_row` 会悬挂引用。由 KnowledgeManager 保证。

---

## 3. 数据模型

| 模型 | 关键字段 |
| --- | --- |
| `KnowledgeDocument` | doc_id（`doc_xxx`）、collection、content_hash（sha256 去重键）、embed_model（模型指纹）、status（pending/embedding/ready/failed）、active |
| `KnowledgeChunk` | chunk_id（`{doc_id}#{ordinal:04d}`）、heading_path、text、vector_row（vectors.f32 行号）、active |
| `RetrievedChunk` | relevance_score、retrieval_method（rerank/rrf/dense/bm25） |
| `CollectionMeta` | name、description、keywords、created_at、updated_at（落盘 `{collection}/meta.json`） |
| `RouteDecision` | collections、method（empty/single/keyword/llm/fanout）、reason、scores |

---

## 4. 摄入流水线

```
load（文件/URL/文本 → 归一化正文）
  → content_hash = sha256(正文)，hash 命中 → 直接返回 duplicate
  → 写 raw/{doc_id}.txt + doc(status=embedding)
  → chunker 递归分块
  → embedder 批量向量化（全部成功才落盘 → 原子性）
  → VectorStore.append() → KnowledgeStore.append_chunks()
  → doc(status=ready，upsert 覆盖) + retriever.invalidate()
  任一步失败 → doc 置 failed（upsert 覆盖），不产生悬挂 chunk
```

### 4.1 加载器（loaders）

- 文本类（md/txt/rst/py/json/csv/yaml/toml/log）：UTF-8（含 BOM）直读，GBK 回退
- HTML / URL：readability 提取正文 + html2text（复用 web_tools 实现）
- PDF：pypdf（optional 依赖 `[knowledge]`，缺失时明确报错不静默降级）
- 归一化：统一 `\n`、3+ 空行压成 2

### 4.2 分块器（chunker）

递归字符分块（2026 基准：胜过语义分块），流水线四步：

1. **原子单元切分**：`^#{1,6}` 标题维护 heading 栈；代码围栏 ```、Markdown 表格为原子单元；空行分段
2. **装箱 + 递归切分**：贪心累积到 `target_chars`；heading 变化强制换块；超 `max_chars` 走递归分隔符 `["\n\n","\n","。","！","？","；",". "," ",""]`
3. **碎块合并**：`< min_chars` 的碎块在同 heading 且合并后不超 `max_chars` 时并入前一块
4. **overlap**：每块开头补上一块尾部（从句边界开始，避免半句话）

每块正文前置 heading_path 一行（既进 embedding 又进 BM25）。token 估算按 `len/1.5`（中文修正，避免 len//4 低估）。

### 4.3 向量化器（embedder）

- `batch_size` 分批 + `Semaphore(max_concurrency)` 限流
- 指数退避重试（`max_retries` 次）；429 优先从错误信息提取等待秒数
- L2 归一化（点积即余弦）；embed 返回数量不匹配直接报错

---

## 5. 检索流水线（retriever）

```
query
  ├─ BM25（jieba 分词，内存索引随 per-collection version 失效） → bm25_k
  ├─ Dense（embed_query → VectorStore.search 归一化点积） → dense_k
  └─ RRF 融合 score = Σ 1/(60 + rank)                     → candidate_k
       → rerank（若配置 reranker；失败降级 RRF 分数）      → rerank_top_n
       → min_score 过滤（仅 rerank 分数生效）→ 取 top_n
```

结果注入 LLM 前由 `src/crescent/capability/tool/builtins/knowledge_tools.py::_format_results()` 按 `output` 配置截断（单条 `max_chars_per_chunk` + 总量 `max_total_chars`）。

降级策略：

| 故障 | 行为 |
| --- | --- |
| reranker 未配置 / API 失败 | 用 RRF 分数，`retrieval_method=rrf` |
| embedding 未配置 / 模型指纹不匹配 | 纯 BM25（`src/crescent/capability/knowledge/retriever.py::KnowledgeRetriever._dense_available()` 返回 False，dense 静默停用） |
| dense 检索异常 | 降级纯 BM25，`logger.warning` |
| 知识库为空 / 查询为空 | 返回空列表 |

模型指纹：`vectors.meta.json.model` 与 `src/crescent/capability/knowledge/retriever.py::KnowledgeRetriever._current_embed_model()` 解析的当前 embedding 模型（配置键 `providers.embedding.model`）不一致时拒绝 dense 检索，防止新旧向量混算；调用 `src/crescent/capability/knowledge/knowledge_manager.py::KnowledgeManager.rebuild()` 全量刷新。

### 5.1 跨库检索与全局 RRF

`search(query, collection=None, collections=None)` 支持多目标库（`collections` 优先）；未指定任何库时返回空列表（不再伪造 default）。多库时：

- 各库 `gather` 并行检索（`return_exceptions=True`，单库异常跳过不影响其余库）；query embedding 跨库只算一次。
- **全局候选池 + 全局 RRF**：各库 chunks 拼接为扁平池（库内下标 offset 重映射为全局下标），所有库的 bm25/dense 排名表一起进 `_rrf()`，避免跨库分数不可比；rerank 零改动吃全局候选。
- BM25 缓存 `dict[str, tuple[version, _BM25Index]]`，按 per-collection version 判断某库索引是否过期（见 §5.3）。

### 5.2 多库路由（router）

`KnowledgeRouter.route(query)` 返回 `RouteDecision(collections, method, reason, scores)`，由 `KnowledgeManager.search_routed()` 调用；agent_loop 只调 `knowledge_search(query)`，路由透明。

三级决策：

| 层级 | 条件 | 行为 |
| --- | --- | --- |
| L0 短路 | 无库 / 仅 1 库 / `route.enabled=false` | `empty` / `single` / 全库 `fanout` |
| L1 关键词 | `best >= keyword_min_score` 且 `best >= second * margin` | `keyword`（keywords 整串命中 +2.0、name +1.5、description 分词交集 +1.0/词上限 3；次优库达标时并入，不超 `max_collections`） |
| L2 兜底 | 歧义 / 全 0 | 有 classify 模型时 LLM 选库（`llm`）；失败降级 top-k 或全量 `fanout` |

### 5.3 Collection 生命周期

- **真相来源 = 目录 + `meta.json`**（`data/knowledge/<name>/meta.json`：description/keywords/created_at）；`index.json` 仅派生汇总。零 collection 是一等合法状态。
- `KnowledgeManager.create/update/delete_collection`：删库 = 目录校验（`resolve().parent` 防越界）+ rmtree 一步；摄入不存在的库严格报错 `CollectionNotFoundError`（不建幽灵目录）。
- per-collection version：`src/crescent/storage/knowledge_store.py::KnowledgeStore.version_of(collection)` 按库记录写入计数，检索器据此判断该库索引过期；`KnowledgeManager` 写入后另会调用 `KnowledgeRetriever.invalidate()` 清空缓存。
- 名称规则：非空、不含 `/` 与 `\`、不以 `.` 开头、长度 ≤ 64 字符，由 `KnowledgeManager._validate_name()` 拦截路径注入。

---

## 6. 对外接口

### 6.1 Agent 工具（构造注入 knowledge_manager，兜底 ctx.extras）

| 工具 | 说明 |
| --- | --- |
| `knowledge_search` | 混合检索（多库自动路由，见 §5.2），返回带来源引用的片段；meta 动态渲染库清单，0 库时 `is_core=False` 不进 prompt |
| `knowledge_ingest` | 摄入 file_path / url / text（三选一），`collection` 必填且须为已存在的库，自动去重 |
| `knowledge_collection` | 集合管理：`action=list/create/delete` 列出/创建/删除知识库（delete 连同库内文档一并删除，不可恢复）；0 库时摄入的死路兜底——LLM 可先 create 再 ingest |

### 6.2 Web 管理 API（/api/knowledge）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/collections` | 集合概览（文档/分块/向量数 + meta 描述/关键词） |
| POST | `/collections` | 新建知识库（409 重名 / 400 非法名） |
| DELETE | `/collections/{name}` | 删除知识库（404 不存在），数据一并清除 |
| GET | `/stats?collection=` | 单集合统计 |
| GET | `/documents?collection=&page=&page_size=` | 文档列表（created_at 倒序；返回 `{items,total,page,page_size}`，page 缺省全量） |
| GET | `/documents/{doc_id}?collection=&with_raw=` | 文档详情（含 raw 原文预览，超长截断） |
| POST | `/documents/upload` | multipart 文件摄入 |
| POST | `/documents/url` | URL 摄入 |
| POST | `/documents/text` | 文本摄入 |
| DELETE | `/documents/{doc_id}?collection=&compact=` | 删除文档 |
| POST | `/rebuild` | 全量重建集合 |
| POST | `/search` | 检索测试 |

Web 管理页：`/knowledge`（集合概览、新建/删除库、文档管理、检索测试）；零 collection 时渲染空态并禁用上传/检索，绝不伪造 `default`。

---

## 7. 配置说明（knowledge 块）

真源：`config/global_config.yaml` 的 `knowledge:` 段（实际为 YAML，下列字段以 JSON 形式列出；缺省时的内置默认值见 `src/crescent/core/config_manager.py::ConfigManager.get_knowledge_config()`）。

```jsonc
"knowledge": {
  "enabled": true,
  "default_collection": "",
  "chunk":    { "target_chars": 1000, "overlap_chars": 150, "min_chars": 120, "max_chars": 2000 },
  "embed":    { "batch_size": 16, "max_concurrency": 2, "max_retries": 3, "dim": 1024, "normalize": true },
  "retrieve": { "dense_k": 40, "bm25_k": 40, "candidate_k": 30, "rerank_top_n": 6,
                "min_score": 0.2, "rerank_char_limit": 1200, "hybrid": true },
  "output":   { "max_chars_per_chunk": 600, "max_total_chars": 3000 },
  "ingest":   { "max_file_mb": 20, "allowed_ext": [".md", ".txt", ".rst", ".pdf", ".html", ".htm", ".json", ".csv", ".py"] },
  "route":    { "enabled": true, "max_collections": 2, "keyword_min_score": 1.0,
                "margin": 1.5, "use_llm_fallback": true, "max_fanout": 3 }
}
```

`default_collection` 恒为 `""`：不再有任何默认库兜底，摄入必须显式指定 collection（见 §5.3）。`route` 段控制多库路由（见 §5.2）；`use_llm_fallback` 依赖 classify 用途模型，未配置时自动降级 fanout。

模型条目（`config/global_config.yaml` 的 `models.<别名>`）带 `capability` 字段（`chat` / `embedding` / `rerank`），设置页按能力分组展示；路由表对应 `llm_routing.embedding` 与 `llm_routing.rerank`。**严格路由**：embed/rerank 未显式配置时直接报错（`src/crescent/core/parts/provider_router.py::ProviderRouterMixin._resolve_strict()` 返回 None，`LLMEngine.embed()/rerank()` 抛 `RuntimeError`），绝不 fallback 到 chat 模型。

推荐模型（SiliconFlow）：embedding `BAAI/bge-m3`（1024 维），rerank `BAAI/bge-reranker-v2-m3`。

---

## 8. 开发备忘

- PDF 解析需安装可选依赖：`pip install 'crescent-grimoire[knowledge]'`（pypdf；extra 里还声明了 python-docx，但 `loaders.py` 无 `.docx` 分支、`ingest.allowed_ext` 也不含 `.docx`，docx 暂不可摄入）
- 更换 embedding 模型后必须 `POST /api/knowledge/rebuild`，避免新旧向量混算（模型指纹校验见 §5）
- 删除文档默认惰性清理向量（`compact=true` 或 rebuild 时物理回收）
- 测试：`test_knowledge_storage.py`（P1 存储）、`test_knowledge_pipeline.py`（P2 分块/向量化）、`test_knowledge_retrieval.py`（P3 检索）、`test_knowledge_api.py`（P4 API + collection 生命周期）、`test_knowledge_router.py`（多库路由 + 跨库融合）、`test_knowledge_ingest.py`（真实 API 全量入库，需网络）
