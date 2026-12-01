# LLM 引擎与多模型路由

## 1. 架构概述

```
调用方 (TaskAgent / IntentResolver / ContextPipeline / MemoryExtractor)
    │
    ▼
LLMEngine.chat(messages, purpose="agent_loop", stream=True, structured=False)
    │
    ├─ _provider_candidates(purpose) → 路由表为该用途显式配置的模型降级链
    ├─ _resolve_provider() → 取第一个可用且未熔断的 Provider
    ├─ 统计记录 (ProviderStats + UsageTracker)
    │
    ▼
LLMProvider.chat()  ← OpenAI 兼容协议
```

上下文压缩不再是独立调用方：折叠摘要由 `src/crescent/capability/context/strategies/task.py::TaskContextStrategy._summarize_fold()` 与 `src/crescent/capability/context/strategies/chat.py::ChatContextStrategy._summarize_fold()` 以 `purpose="compression"` 发起。

---

## 2. Provider 体系

### 2.1 抽象接口

```python
class LLMProvider(ABC):
    async def chat(messages, tools, stream, structured) -> AsyncGenerator[StreamDelta | str] | str | ChatResult
    async def classify(prompt) -> dict          # 单次 JSON 分类调用
    def is_available() -> bool                  # 健康检查
    def get_model_name() -> str
    def supports_multimodal() -> bool
    def supports_content_type(content_type) -> bool
```

其中 `structured=True` 时流式返回 `AsyncGenerator[StreamDelta, None]`、非流式返回 `ChatResult`；`structured=False` 时流式返回 `AsyncGenerator[str, None]`、非流式返回 `str`（向后兼容的 text 方言路径）。

此外还有知识库 RAG 的扩展接口（非 abstract，默认不支持）：`embed()` / `rerank()` 与 `supports_embedding()` / `supports_rerank()`，由模型条目的 `capability` 字段声明并覆写。

### 2.2 已实现 Provider

所有 Provider 基于 `BaseOpenAICompatibleProvider`（OpenAI Chat Completion 兼容协议）：

| Provider | type 标识 | 说明 |
|----------|-----------|------|
| SiliconFlowProvider | `siliconflow` | SiliconFlow 聚合平台 |
| DeepSeekProvider | `deepseek` | DeepSeek 官方 |
| DashScopeProvider | `dashscope` | 阿里通义千问 |
| VolcengineProvider | `volcengine` | 火山引擎豆包 |
| OpenAIProvider | `openai` | OpenAI 官方 |
| OllamaProvider | `ollama` | 本地 Ollama |
| OpenAICompatibleProvider | `openai_compatible` | 任意兼容端点 |

### 2.3 两层配置结构（providers + models）

配置采用两层结构：`providers` 为服务商账户层（连接信息只配一次），`models` 为模型条目层（通过 `provider` 字段引用账户）：

```yaml
providers:
  deepseek:
    type: deepseek
    api_key: sk-xxx
    base_url: null          # null = 用默认地址
    timeout_seconds: 60

models:
  default:
    provider: deepseek
    capability: chat
    model: deepseek-chat
    temperature: 0.7
    max_tokens: 4096
    context_window: 65536
    timeout_seconds: 120
    supports_multimodal: false
    content_types: [text]
```

`src/crescent/core/parts/provider_factory.py::ProviderFactoryMixin.initialize()` 遍历 `models` 段，每条按 `provider` 字段查账户并合并参数（`{**account, **model_entry}`，模型条目优先）后实例化；`provider` 引用不存在时 log error 并跳过。

**账户层字段**：`type`（必填）、`api_key`、`base_url`（按类型自动）、`timeout_seconds`（账户级默认值）。

**模型条目层字段**：

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `provider` | (必填) | 引用的 providers 账户名 |
| `capability` | chat | 能力类型：chat / embedding / rerank |
| `model` | `gpt-4o-mini` | 模型名称 |
| `temperature` | 0.7 | 采样温度（仅 chat） |
| `max_tokens` | 无（不传该字段） | 最大输出 token（仅 chat）；未配置时不写进请求 payload，由服务端按模型默认处理 |
| `context_window` | 无（0 = 未知） | 上下文窗口（用于 token 预算计算；缺失时不再静默兜底 128000，仅告警） |
| `timeout_seconds` | 账户值（账户也未配置时为 120） | 请求超时（覆盖账户级默认值） |
| `supports_multimodal` | false | 是否支持图片输入（仅 chat） |
| `content_types` | ["text"] | 支持的内容类型（仅 chat） |

---

## 3. 用途路由（Purpose Routing）

### 3.1 用途标识

系统内所有 LLM 调用均携带 `purpose` 标识：

| purpose | 调用方 | 说明 |
|---------|--------|------|
| `agent_loop` | TaskAgent / 主动消息 | 主对话/任务执行（核心，默认用途）；主动消息 / 定时任务也走 `agent_loop` 生成 |
| `intent` | IntentResolver | 意图分类 |
| `compression` | TaskContextStrategy / ChatContextStrategy | 上下文折叠摘要（配置页跟随 `agent_loop`） |
| `memory` | MemoryExtractor / MemoryMaintainer | 记忆提取与后台维护 |
| `classify` | 通用分类 | 单次 JSON 分类（如知识库查询路由） |
| `generation` | 网页端「AI 生成」 | 单次内容生成：人设智能生成（`/api/personas/generate`）、技能生成（`/api/skills/generate`）、日程草稿（`/api/schedules/generate`） |
| `embedding` | 知识库/RAG | 向量化（指向 capability: embedding 的模型） |
| `rerank` | 知识库/RAG | 重排（指向 capability: rerank 的模型） |

> `workspace` 与 `persona_generation` 两个旧 purpose 已删除：前者从未有消费方（幽灵配置），后者并入 `generation`。也不存在 `proactive` 用途——主动消息与定时任务没有独立路由，消息文本由 `agent_loop` 用人设生成（见 `src/crescent/proactive/proactive_agent.py::ProactiveChatAgent`）。

### 3.2 路由表配置

```yaml
llm_routing:
  agent_loop: [default, deepseek_chat]
  embedding: [embedding]
  rerank: [reranker]
  intent: []
  compression: []
  memory: []
  generation: []
```

**路由规则**（严格显式路由，见 `src/crescent/core/parts/provider_router.py::ProviderRouterMixin._resolve_provider()`）：
1. 列表形式 = 降级链：按顺序尝试，第一个可用模型生效
2. 空列表 `[]` / 未配置该用途 → 调用直接 `RuntimeError`（提示在 系统设置 → 用途路由 中配置），不做隐式降级、不 fallback 到模型池其他模型
3. 降级链必须在 `llm_routing` 中显式配置，避免调用落到未配置的模型导致配置与统计混乱
4. 支持旧格式字符串（`"agent_loop": "default"`，等价单元素列表）
5. 路由 value 引用的是 **模型名**（`models` 段的键，下称「路由名」），而非服务商账户名
6. `embedding` / `rerank` 通常为单点配置（无降级链），走 `src/crescent/core/parts/provider_router.py::ProviderRouterMixin._resolve_strict()`，未配置或不可用时直接抛 `RuntimeError`（不 fallback）
7. 路由名在整个 `models` 段内**必须唯一**：同一个裸模型 ID 挂到不同渠道（如 DeepSeek 官方 +
   SiliconFlow）是合法配置，但两条条目需用不同路由名区分。系统设置「添加模型」在默认名被占用时
   自动补 `@渠道`（如 `DeepSeek-V3@siliconflow`），路由页下拉与降级链标签统一显示为
   `路由名 · 渠道`，模型卡片编辑区可直接改路由名（改名会同步迁移 `llm_routing` 引用）
8. `compression` 的调用发生在 `agent_loop` 的上下文里，两者模型不一致（尤其上下文窗口不同）时
   折叠结果可能超出 `agent_loop` 模型的窗口。底层保留独立的 `compression` 键，但配置页只出
   `agent_loop` 一个框，保存时把 `compression` 写成与 `agent_loop` 完全相同的降级链
   （映射表 `src/crescent/core/llm_engine.py::ROUTING_PURPOSE_MIRRORS`，前端经 `GET /api/config/routing-purposes`
   返回的 `mirrors` 字段获取）

### 3.3 热重载

配置变更后可调用 `src/crescent/core/parts/provider_factory.py::ProviderFactoryMixin.reload_provider()`：关闭旧 httpx client → 重新加载配置 → 重建 Provider 池（`initialize()` 会先清空旧的 provider / 统计 / 熔断状态）。

---

## 4. 流式处理

- 流式调用按 `structured` 分流：`structured=False`（text 方言）返回 `AsyncGenerator[str, None]`，逐 token 产出；`structured=True`（native 方言）返回 `AsyncGenerator[StreamDelta, None]`，每个 chunk 携带文本 / 推理内容 / tool_call 分片 / finish_reason / usage
- `src/crescent/core/llm_engine.py::LLMEngine._wrap_stream()` 包装器捕获：
  - **TTFT**（Time To First Token）：首 token 延迟
  - **总耗时**：流结束时间
  - 按 index 聚合 `tool_call_delta` 分片（结构化工具调用因此不再在流式路径丢失）
  - 异常时记录失败统计
- 非流式调用：整体延迟 = 总耗时
- 流式降级链由 `src/crescent/core/llm_engine.py::LLMEngine._cascade_stream()` 完成后备切换：仅首块产出前的失败可切换候选 provider，首块之后中断无法降级

---

## 5. 用量追踪（UsageTracker）

### 5.1 记录内容

每次 LLM 调用记录：

```json
{
    "ts": "2026-08-02T14:30:00",
    "provider": "default",
    "model": "deepseek-chat",
    "purpose": "agent_loop",
    "success": true,
    "first_token_ms": 320.5,
    "total_ms": 2100.0,
    "prompt_tokens": 1500,
    "completion_tokens": 800,
    "total_tokens": 2300,
    "cache_hit_tokens": 1024,
    "cache_miss_tokens": 476
}
```

（`provider` 字段写入的是本次实际成功的**路由名**；`ts` 为唯一时间字段，早期记录不含 `cache_*` 字段，读取时按 0 处理。）

### 5.2 持久化策略

- 实时追加：`data/llm_usage/{yyyy-MM-dd}.jsonl`（数据根目录跟随 `CRESCENT_DATA_DIR`，见 `src/crescent/core/paths.py::llm_usage_dir()`）
- 内存缓存当日汇总（重启时经 `src/crescent/core/usage_tracker.py::UsageTracker.load_today_cache()` 从当天文件恢复）
- 定时归档：项目启动时立即执行一次，之后每 1 小时一次，产物 `data/llm_usage/archive/{date}.json`（含 `stats` 与 `by_purpose` 两个维度）；向前归档窗口最多 3 天，超过窗口的原始 JSONL 直接删除
- fire-and-forget 写入，不阻塞主流程（`src/crescent/core/parts/stats_aggregator.py::StatsAggregatorMixin._record_usage()` 用 `loop.create_task()` 派发）

### 5.3 统计 API

`GET /api/system/llm-stats` 按天分组返回（未指定日期时默认最近 7 天）：
- 每天一项 `{"date": "YYYY-MM-DD", "stats": [...]}`，`stats` 的每项按 Provider / 模型（路由名 + 真实模型 ID）聚合：调用次数、成功/失败数、成功率、P50/P95 首 token 延迟、P50/P95 总耗时、prompt/completion/total token、cache 命中与未命中 token、cache 命中率
- 全局汇总（总调用数、成功率、P95 首 token、总 token、cache 命中率等）由 `GET /api/system/stats`（系统概览）返回
- 按 purpose 分桶的统计另有 `GET /api/system/llm-stats/by-purpose`

---

## 6. 多模态支持

- 模型条目声明 `supports_multimodal: true` + `content_types: ["text", "image"]`
- `src/crescent/capability/context/context_manager.py::ContextManager._process_images()` 经 `LLMEngine.supports_multimodal("agent_loop")` 取当前路由模型的能力，交给 `src/crescent/capability/context/image_processor.py::ImageProcessor` 处理
- 支持多模态时，图片引用加载为 base64 data URL，组装 OpenAI Vision 的 `list[dict]` content（`image_url` 格式）
- 不支持多模态时自动降级为纯文本占位符（如 `[图片: xxx.jpg, 1024x768]`）
