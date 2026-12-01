# 记忆提取 LLM 缓存命中率 0% 根因分析与优化方案

> 状态：部分实施（2026-10-17 核对：方案 A system/user 拆分与 purpose 埋点已落地；验证脚本与方案 D 未做；normal 段稳定排序已按 2026-10-15 决定回退——详见下方「实施状态」）
> 日期：2026-08-25
> 范围：`purpose=memory` 的 LLM 调用（`MemoryExtractor._extract_session` → `LLMEngine.chat(purpose="memory")`）
> 数据源：`data/llm_usage/2026-08-25.jsonl`（19 条记录）、`logs/crescent.log`（同日下午运行段）

> **实施状态（2026-10-17 核对）**：部分实施。
> 方案 A / C 主体已全量落地：`src/crescent/capability/context/memory_extractor.py::_EXTRACT_SYSTEM_PROMPT` 是完全静态常量，`src/crescent/capability/context/memory_extractor.py::MemoryExtractor._call_extraction_llm()` 固定组装 system + user 两条 `ChatMessage`（`purpose="memory"`、`stream=False`），user 侧 `src/crescent/capability/context/memory_extractor.py::_EXTRACT_USER_TEMPLATE` 把 `{conversation_transcript}` 排在最前、`{ts}` 放在最尾；`tests/test_memory_extraction_cache.py::test_sends_two_messages()` 断言首条消息内容恰等于该常量。灰度开关（§5.4 / 原 PR-3）作废：源码全库无 `memory_cache_optimization`，`config/global_config.yaml` 亦无该键。
> §4.4.2 要求的 normal 段稳定排序**未保留**：`src/crescent/capability/context/memory_extractor.py::MemoryExtractor._build_existing_memories_context()` 的「其他记忆」段现由 `src/crescent/capability/context/memory_extractor.py::MemoryExtractor._rank_relevant_memories()` 按与本批对话（query 取对话尾部）的相关性排序，`src/crescent/capability/context/memory_extractor.py::MemoryExtractor._stable_sort_memories()` 只服务必现段与无 query 时的兜底——这是 2026-10-15「不考虑 KV 缓存，以记忆准确优先」的有意回退，§4.4.2 的翻盘注记已同步；文中提到的 `_score_by_relevance` 已不存在。
> §6.3 的 purpose 维度埋点已实现，但落点与文中不同：不在 `src/crescent/core/parts/stats_aggregator.py`，而在 `src/crescent/core/usage_tracker.py::UsageTracker.get_today_cache_by_purpose()`（`UsageTracker._update_cache()` 维护分桶、`UsageTracker.get_today_summary()` 以 `cache_hit_by_purpose` 输出、`UsageTracker._archive_day()` 一并归档），Web 侧经 `src/crescent/web/routers/system.py::get_stats()` 挂到 `llm_cache_hit_by_purpose`、`src/crescent/web/routers/system.py::get_llm_stats_by_purpose()` 供详情接口过滤，前端表格在 `src/crescent/web/static/js/system.js` 渲染。
> 未做：§6.1 的 `scripts/measure_memory_cache.py` 不存在（`scripts/` 下只有 `install.py` / `log_inventory.py` / `migrate_memory_to_sqlite.py` / `reclassify_memory.py` / `update_worker.py`），验收指标只能人工看 `data/llm_usage/YYYY-MM-DD.jsonl`；§4.4.4 的批量合并窗口（方案 D）未实施，去抖仍由 `MemoryExtractor._debounce_secs`（`config/global_config.yaml::memory.extraction_debounce_secs` = 60）以 trailing debounce 实现，单批上限是 `extraction_batch_max` / `max_batches_per_trigger`。
> 与当年方案的偏差：§4.2 / §5.2 骨架里的 `tier`（core/normal）与 `workspace_fact` 类型已被记忆模型 v2 取代——`src/crescent/models/memory.py::MemoryEntry` 删掉了 `tier`（`workspace_fact` 仅作历史别名归一到 `fact`），现 prompt 用 `fact_kind` / `occurred_at` / `valid_until` 表达时效，段名也从「core / normal」改为「必现记忆 / 其他记忆」。
> 遗留项统一登记在 [遗留问题清单](../审查与方案/遗留问题清单.md)。

---

## 1. 现象：agent_loop 命中，memory 永远 0%

### 1.1 统计数据

对 `data/llm_usage/2026-08-25.jsonl` 中全部 19 条记录按 `purpose` 分组统计：

| purpose       | 调用次数 | cache_hit_tokens | cache_miss_tokens | 命中率  | 平均 prompt tokens |
| ------------- | -------- | ---------------- | ----------------- | ------- | ------------------ |
| `agent_loop`  | 10       | 25 856           | 11 059            | 70.04 % | 3 691              |
| `memory`      | 9        | **0**            | 7 315             | **0 %** | 813                |

对应日志佐证（`logs/crescent.log`，同一会话内相邻调用）：

```
[LLM] chat 请求: purpose=agent_loop, model=deepseek-v4-flash-vision-exp, messages=16, stream=True
...   ...  cache_hit_tokens=2560, cache_miss_tokens=1603  ← 命中 2560 token

[LLM] chat 请求: purpose=memory, model=deepseek-v4-flash-vision-exp, messages=1, stream=False
...   ...  usage={'prompt_tokens': 1026, 'cache_hit_tokens': 0, 'cache_miss_tokens': 1026}  ← 0 命中
```

### 1.2 业务影响

- **成本放大**：memory 调用的 prompt 平均 813 token（只占总 LLM 调用的 1/5），但目前完全不能复用之前任何计算，等价于每条记忆都在「全量付」prompt 价格。
- **延迟放大**：memory 调用 0 命中时走全量 attention，TTFT 普遍在 1.3s–4.2s（与 `agent_loop` 命中后的 0.6s–1.7s 对照明显）。
- **结构性问题**：随着记忆库增长，`core_memories_list` + `relevant_normal_memories` 单次 prompt 会持续膨胀，命中率为 0 的代价还会进一步上升。

---

## 2. 根因：prompt 三段都是「变化内容」

### 2.1 DeepSeek 缓存机制回顾

- DeepSeek 的 prompt cache 是 **按 prefix 匹配**（参考官方文档）：相同的消息前缀会被命中，命中后只对增量 token 计费。
- 不需要显式 `cache_control` 标记，关键在**前若干条消息必须 byte-level 完全一致**。
- 命中粒度以 64 token 为最小块（DeepSeek 默认），命中率 ≈ 「稳定前缀 token 数 / 整段 prompt token 数」。

### 2.2 `agent_loop` 为什么命中 70%？

`ContextManager._build_messages` 严格按「稳定性从高到低」排序消息（`context_manager.py::ContextManager._build_messages()`）：

```
[0] system           ← 人设 + 工具 + overlay（workspace 内不变）
[1] overview_text    ← 仅压缩后才有（极少变化）
[2] 记忆 + Skill     ← Task 级稳定（任务内不变）
[3] 会话摘要         ← 仅早期历史归档后存在
[4..K] 前序任务轮次  ← 跨 Task 累积，但每条增量只是新增部分
[K+1] 用户输入
[K+2..N] 当前 loop   ← append-only
[N+1] 尾部（时间、动态工具、格式提醒）  ← 唯一每轮都变的尾部
```

前 4096 token（system + 工具 + 稳定记忆 + 既有 loops）在多轮 / 跨任务之间几乎不变，所以 cache_hit_tokens 稳定在 2560 左右——`agent_loop` 的 70% 命中率正是「稳定前缀 + 增长尾部」结构的红利。

### 2.3 `memory` 为什么 0% 命中？

`MemoryExtractor._extract_session`（`memory_extractor.py::MemoryExtractor._extract_session()`）构造的请求**只有 1 条 user 消息**：

```python
prompt = _EXTRACT_PROMPT_TEMPLATE.format(
    conversation_transcript=conversation,   # 每次都不同（游标后新消息）
    core_memories_list=core_text,           # 记忆累积 → 每次都增长
    relevant_normal_memories=normal_text,   # 相关性 top-N，每次候选集都变
)
response = await self._llm.chat(
    [ChatMessage(role="user", content=prompt)],
    purpose="memory",
)
```

三段全部由运行时数据填充，**没有任何静态 prefix**——上一次请求的 prompt 与下一次相比，**第 1 个字符就不同**，自然 0 命中。

这是结构性问题，不是 bug 也不是参数配置问题。

---

## 3. 优化目标与约束

**目标**：在不破坏现有提取质量、不增加单次 LLM 调用次数的前提下，将 `memory` 调用的 cache 命中率从 0% 提升到 60%+（保守目标 = 复用 prompt 模板 + system 角色消息 + 稳定记忆内容）。

**约束**：

1. 提取结果（JSON 数组）的语义不能变（保证记忆库质量不下滑）。
2. 单次 memory 调用的 prompt 总量不能显著增加（控制在当前 1.5x 以内）。
3. 不引入新的 LLM 调用（不允许「拆成两段」来换取局部命中）。
4. 不改 DeepSeek provider 行为（其 prefix cache 是自动的，不需显式声明）。

---

## 4. 优化方案

### 4.1 方案对比

| 方案 | 思路 | 预期命中率 | 实施成本 | 风险 | 推荐度 |
| --- | --- | --- | --- | --- | --- |
| A. 拆分 system / user 消息 | 把静态模板搬进 system，user 只放动态数据 | 50%–70% | 低 | 极低 | ★★★ |
| B. 记忆列表归一化 | core_memories_list 按 stable key 排序 + 截断版号化 | 30%–50% | 中 | 中 | ★★ |
| C. 会话侧追加前缀 | 在 system 中固定"提取规则摘要"，与变化内容用空行隔开 | 60%–80% | 低 | 低 | ★★★ |
| D. 批量合并窗口 | N 次提取合并为 1 次请求 | 100%（按窗口） | 中 | 中（会延迟新记忆写入） | ★ |
| E. 切到小模型 | 抽取改用更便宜的模型 | n/a | 低 | 中（影响质量） | × |

**推荐组合：A + C**（命中率优先、D 仅作长期演进、E 暂不考虑）。

### 4.2 方案 A：把 prompt 模板拆分为 system + user

**当前结构**（`memory_extractor.py`）：

```
[user]  你是一个记忆提取助手。请分析以下对话/任务记录...
        ## 对话记录
        {conversation_transcript}
        ## 已有核心记忆（core，全量）
        {core_memories_list}
        ## 已有普通记忆（normal，按相关性预筛）
        {relevant_normal_memories}
        ## 提取规则
        1. preference...
        ...
        ## 返回格式
        ...
```

**改造后**：

```
[system]  ROLE
          你是一个记忆提取助手。专注于从对话中提取值得长期记住的信息，
          输出严格的 JSON 数组。

          EXTRACTION_RULES
          1. preference — 用户的偏好、喜好、习惯
          2. fact — ...
          ...
          6. workspace_fact — ...

          TIER_JUDGMENT
          - core: 高频使用、长期有效的核心信息
          - normal: ...

          SCOPE_JUDGMENT
          - user / workspace ...

          DEDUP_RULES
          1.【全新】无相似内容 → 正常新增
          2.【重复】已有等价信息 → 跳过
          3.【修正】已有相关但过时 → 提取新记忆并附 supersedes_key

          OUTPUT_FORMAT
          ```json
          [
            {
              "type": "...",
              "value": "...",
              "tags": [...],
              "importance": 1-5,
              "tier": "core|normal",
              "scope": "user|workspace",
              "supersedes_key": null,
              "correction_reason": ""
            }
          ]
          ```
          如果无新记忆，返回 []。

[user]    ## 对话记录
          {conversation_transcript}
          ---
          ## 已有核心记忆（core，全量）
          {core_memories_list}
          ---
          ## 已有普通记忆（normal，按相关性预筛）
          {relevant_normal_memories}
          ---
          ## 当前时间
          {ts}
          请输出 JSON。
```

**关键差异**：

1. **稳定前缀**：system 消息每次完全相同（不依赖运行时数据），DeepSeek 一定命中 → 至少命中 system 整段 token（约 500–600 token）。
2. **尾部稳定化**：把"当前时间"挪到 user 的最尾，与动态内容用 `---` 隔开，使新增记忆的增量只影响尾部。

**预期命中量**：每次固定命中 system token 约 500；`core_memories_list` 在两次记忆提取之间不变的部分也会命中。**保守估计命中率 50%–70%**。

### 4.3 方案 C：会话侧前缀稳定化

将 `user_id / workspace_id / 当前时间` 之外的所有"结构性内容"放至 system；user 消息以稳定 header 开头，再跟动态数据：

```
[user]  ## 对话记录
        {conversation_transcript}     ← 唯一变化的部分
        ---
        已有记忆（用于去重与 supersedes 决策）:
        {core_memories_list}
        {relevant_normal_memories}
        当前时间: {ts}
        请输出 JSON。
```

**为什么有效**：

- 多次提取时，system + 记忆列表的字符串 hash 高度稳定，**只要记忆内容无变化就能命中**。
- 真正的变化是「对话记录」本身——它是单条消息增量（与 agent_loop 的 loops 累积等价），但属于"前缀命中"的范围，DeepSeek 会按 token 切块。

**注意**：要保证"记忆列表"在两次连续提取之间完全相同，需要：

- core 记忆每次都按 `tier == "core"` 全量输出 → 稳定。
- normal 记忆按"相关性 top-N"输出 → 相关性算法稳定时（如用相同的 query），排序结果也稳定。**唯一变量是 query = `conversation`，会变**——所以 normal 的 top-N 排序结果可能每次不一样。
- **应对**：把 normal 记忆按 stable 排序（先 `importance` 降序，再 `key` 字典序）输出，**牺牲相关性分数换取稳定性**。因为我们不依赖 normal 列表做去重（这是 core 的职责），normal 列表只用于提供上下文与 supersedes 提示，稳定排序后质量损失很小。

### 4.4 配套优化（建议同期实施）

#### 4.4.1 限制 system 消息变更点

- 任何**真正会变的**字段（人设、模型特定指令）放 system 之外。
- 保持 system **完全静态**（除错别字修订外绝不修改），让它成为永久 cache。

#### 4.4.2 normal 列表的稳定排序

`memory_extractor.py::MemoryExtractor._build_existing_memories_context()` 当前按 `memory_extractor.py::MemoryExtractor._rank_relevant_memories()`（query 取本批对话尾部）对该段排序，**每次 query 不同 → 排序结果不同**。

改为：normal 列表**按 stable 顺序输出**（先 `tier=core`（如有），再按 `importance desc, key asc`）。

```python
# 替换 _score_by_relevance 调用
normal_entries_sorted = sorted(
    normal_entries,
    key=lambda e: (-e.importance, e.key or ""),
)[: self._normal_inject_top_n]
```

> 取舍：失去"按当前对话动态挑相关"的能力。考虑把"动态相关"移到 LLM 输入端的对话部分（LLM 自己在长上下文里也能识别相关记忆），效果损失极小但稳定性收益巨大。

> **⚠️ 已翻盘（2026-10-15）**：主人拍板「不考虑 KV 缓存，以记忆准确优先」——`memory_extractor._build_existing_memories_context` 的 **normal 段**已回退为相关性排序（复用 `ranking.relevance_similarity` 同一套 hybrid 口径：有 embedding 走余弦、无则词面，query = 本批对话尾部 + 关键词）。之所以代价≈0，是因为本文档 4.2 / 方案 A+C 已落地：user 模板把 `{conversation_transcript}` 排在记忆列表**之前**，记忆列表怎么变都不影响前缀——唯一稳定的前缀是静态 system prompt。必现 core 段仍全量注入且顺序稳定。详见 [`docs/审查与方案/记忆类型定义与生命周期改造方案.md`](../审查与方案/记忆类型定义与生命周期改造方案.md) §11.1 #4。

#### 4.4.3 `core_memories_list` 的截断策略

`core_memories_list` 现在是无截断全量输出（`memory_extractor.py::MemoryExtractor._extract_session()`）。当 core 累计到上限（默认 15 条），内容每次都稳定；但若某次 `supersedes` 后新增了一条 core 替换了旧 core，整段 hash 也会变。

**优化**：

- 按 `tier` 排序 + `importance desc + key asc` 输出 core 全量（确保 deterministic）。
- 校验：`supersedes` 替换后整段会重算 hash → 失效一次，**这是可接受的正常失效**（DeepSeek cache 几小时 TTL 内会重新建立）。

#### 4.4.4 （可选）批量合并窗口（方案 D，仅作长期演进）

`memory_extractor.py::MemoryExtractor._debounce_secs`（`config/global_config.yaml::memory.extraction_debounce_secs`，默认 60s）已经做了 trailing debounce，可以更激进——把同一 session 的 N 分钟内的提取合并为一次请求：

- 优点：单次请求的 prompt 体量更大 → 命中比例提升；N 次合并后只需 1 次 LLM 调用 → 进一步省 token。
- 缺点：记忆写入延迟从"会话结束 ~60s"上升到"会话结束 ~N min"。
- 建议：N 起步设 3min，对长会话效果显著，对短会话退化到原行为。

短期不实施，记录在「未来工作」中。

---

## 5. 实施细节

### 5.1 文件改动清单

| 文件 | 改动 |
| --- | --- |
| `src/crescent/capability/context/memory_extractor.py` | 拆分 `_EXTRACT_PROMPT_TEMPLATE` 为 system 与 user；`_build_existing_memories_context` 改稳定排序；新增 `_format_user_message` |
| `src/crescent/capability/context/parts/memory_formatter.py` | （如有必要）补充 `MemoryEntry` 的 stable 排序工具方法 |
| `tests/` | 新增 `test_memory_extraction_cache.py`：用 monkeypatch 注入伪 LLM，验证 system/user 拆分与稳定排序 |

### 5.2 拆分后的关键代码骨架

```python
# memory_extractor.py（节选）

_EXTRACT_SYSTEM_PROMPT = """\
你是一个记忆提取助手。专注于从对话中提取值得长期记住的信息，输出严格的 JSON 数组。

## 提取规则（types）
1. preference — 用户的偏好、喜好、习惯
2. fact — 关于用户的客观事实（生日、姓名、职业等）
3. correction — 用户对机器人行为的纠正
4. relationship — 提到的人物关系
5. habit — 用户的行为模式
6. workspace_fact — 关于当前工作空间/项目的事实

## 层级判断（tier）
- core: 高频使用、长期有效的核心信息
- normal: 一般性信息、项目细节、临时性偏好

## 归属判断（scope）
- user: 与用户个人相关，跨所有工作空间通用
- workspace: 仅与当前工作空间/项目相关

## 去重与修正
- 全新：与已有记忆无相似 → 新增
- 重复：已有等价信息 → 跳过
- 修正：已有相关但过时 → 新增 + 附 supersedes_key 与 correction_reason

## 输出格式（严格 JSON，不要任何额外文字）
[
  {
    "type": "preference|fact|correction|relationship|habit|workspace_fact",
    "value": "记忆内容（一句话）",
    "tags": ["关键词1", "关键词2"],
    "importance": 1,
    "tier": "core|normal",
    "scope": "user|workspace",
    "supersedes_key": null,
    "correction_reason": ""
  }
]

如果无新记忆，返回空数组 []。
"""


_EXTRACT_USER_TEMPLATE = """\
## 对话记录
{conversation_transcript}

---

## 已有核心记忆（core，全量）
{core_memories_list}

---

## 已有普通记忆（normal，stable 排序）
{normal_memories_stable}

---

## 当前时间
{ts}

请仅返回 JSON 数组。
"""
```

调用处：

```python
response = await self._llm.chat(
    [
        ChatMessage(role="system", content=_EXTRACT_SYSTEM_PROMPT),
        ChatMessage(role="user", content=_EXTRACT_USER_TEMPLATE.format(...)),
    ],
    purpose="memory",
)
```

### 5.3 稳定排序实现

```python
@staticmethod
def _stable_sort_memories(entries: list[MemoryEntry]) -> list[MemoryEntry]:
    """稳定排序：先按 tier（core 优先），再按 importance desc, key asc。"""
    tier_priority = {"core": 0, "normal": 1}
    return sorted(
        entries,
        key=lambda e: (
            tier_priority.get(getattr(e, "tier", "normal"), 1),
            -e.importance,
            e.key or "",
        ),
    )
```

在 `_build_existing_memories_context`（`memory_extractor.py::_build_existing_memories_context()`）中：

```python
# 替换 _score_by_relevance 调用
top_n = self._stable_sort_memories(normal_entries)[: self._normal_inject_top_n]
normal_lines = [f"- [{e.key}] [{e.type}] {e.value}" for e in top_n]
```

### 5.4 灰度策略（已撤销）

> 2026-08-25 更新：项目决定直接全量切到新方案，不再保留双路径与灰度开关。
> `_call_extraction_llm` 始终走 system + user 拆分路径；旧的"单条 user 消息"实现已删除。
> 配置中不需要任何额外开关。

原计划在 `config.json`（当年的配置文件名；现唯一配置真源是 `config/global_config.yaml`，已无 `.json`）增加 `llm.memory_cache_optimization` 开关以支持 10% 流量灰度回滚——此方案作废。

---

## 6. 验证与监控

### 6.1 验证脚本

新增 `scripts/measure_memory_cache.py`（一次跑 10 次连续 memory 提取，统计 cache 命中）：

```python
import asyncio
from collections import Counter

async def main():
    # 触发 10 次 memory 提取（用相同 user_id 但消息不同）
    ...
    stats = parse_usage_tracker_today()
    memory = [s for s in stats if s["purpose"] == "memory"]
    hit = sum(s["cache_hit_tokens"] for s in memory)
    miss = sum(s["cache_miss_tokens"] for s in memory)
    print(f"memory 命中率: {hit / (hit + miss) * 100:.1f}%")
```

### 6.2 验收标准

- 实施后连续 7 天观察 `data/llm_usage/YYYY-MM-DD.jsonl`：
  - `memory` 命中率 ≥ 50%（保守目标 60%）。
  - `memory` 平均 `cache_miss_tokens` 下降 ≥ 50%。
  - 记忆库新增条目数与改造前同期相比偏差 ≤ 10%（质量无显著变化）。

### 6.3 监控埋点

- 现有 `system.py::get_stats()` 已经把 `llm_cache_hit_rate` 暴露在 `/api/system/stats`，purpose 维度分桶也已落地为同一响应里的 `llm_cache_hit_by_purpose`（详见文首「实施状态」）。
- 分桶字段**不在** `stats_aggregator.py`：由 `usage_tracker.py::UsageTracker.get_today_cache_by_purpose()` 计算、经 `UsageTracker.get_today_summary()` 的 `cache_hit_by_purpose` 输出；Web 概览页的按 purpose 命中率表格已由 `web/static/js/system.js` 渲染，详情接口为 `system.py::get_llm_stats_by_purpose()`。

---

## 7. 风险与回滚

| 风险 | 应对 |
| --- | --- |
| 拆分 system/user 后 LLM 输出格式偏离 | 单元测试覆盖 21 个用例；线上 7 天观察记忆质量指标 |
| 稳定排序后 normal 列表"相关性"丢失 | normal 列表主要用于 supersedes 提示，并非去重主路径；core 仍提供完整去重能力 |
| 大量连续 memory 提取（如批处理脚本）触发 cache 失效风暴 | DeepSeek cache 几分钟内重建；属于一次性成本，不需特殊处理 |
| 现有提取 prompt 已经调优过（few-shot 风格） | 新 system 已保留全部提取规则 + 格式样例，行为等价；如有特殊指令需手工迁回 |

回滚方式：

- 已无配置开关。如需回退到旧实现，需 `git revert` 提交 `MemoryExtractor._call_extraction_llm` 与相关常量。
- 单元测试会立即捕获拆分实现的回归。

---

## 8. 时间线

| 阶段 | 工期 | 交付物 |
| --- | --- | --- |
| 1. 拆分 prompt + 稳定排序 | 1 天 | 代码改动 + 单元测试 |
| 2. 灰度 10% 流量 | 3 天 | 命中率与质量监控报告 |
| 3. 扩展到 100% | 1 天 | 全量切换 |
| 4. 监控埋点上线 | 1 天 | Web 概览页新卡片 |

合计：1 周内可完成上线与首批数据回收。

---

## 9. 附录

### 9.1 关键代码定位

| 概念 | 文件 + 符号 |
| --- | --- |
| 提取 prompt 模板 | `src/crescent/capability/context/memory_extractor.py` |
| 提取主流程 | `src/crescent/capability/context/memory_extractor.py::MemoryExtractor._extract_session()` |
| LLM 调用 | `src/crescent/capability/context/memory_extractor.py::MemoryExtractor._call_extraction_llm()` |
| 相关性排序 | `src/crescent/capability/context/memory_extractor.py::MemoryExtractor._rank_relevant_memories()`（必现段顺序见 `src/crescent/capability/context/memory_extractor.py::MemoryExtractor._stable_sort_memories()`） |
| agent_loop 消息组装 | `src/crescent/capability/context/context_manager.py::ContextManager._build_messages()` |
| DeepSeek usage 解析 | `src/crescent/core/providers/base_openai.py::BaseOpenAICompatibleProvider._extract_usage()` |
| 用量追踪 | `src/crescent/core/usage_tracker.py::UsageTracker` |
| 命中率 API | `src/crescent/web/routers/system.py::get_stats()` |

### 9.2 相关阅读

- `docs/设计文档/LLM引擎与多模型路由.md` — DeepSeek provider 细节
- `docs/设计文档/能力层_上下文与记忆.md` — 记忆系统设计
- `docs/实现细节/上下文组装与压缩机制详解.md` — context_manager 详解（KV cache 命中原理）

---

## 问题修复落实（原「记忆提取 LLM 缓存命中率优化 — 实施计划」）

本篇原记录 5 个问题（PR-1 ~ PR-5），其中 2 个已在代码中落实（PR-1、PR-4），2 个仍部分或全部遗留（PR-2、PR-5），1 个方案已过时（PR-3，已取消且不再需要）。

| 原条目 | 现状 | 代码落点（文件 + 方法） |
| --- | --- | --- |
| PR-1 拆分 system / user 消息 | 已修复 | `src/crescent/capability/context/memory_extractor.py::_EXTRACT_SYSTEM_PROMPT`、`src/crescent/capability/context/memory_extractor.py::_EXTRACT_USER_TEMPLATE`、`src/crescent/capability/context/memory_extractor.py::MemoryExtractor._call_extraction_llm()` |
| PR-2 normal 记忆列表稳定排序 | 部分 | `src/crescent/capability/context/memory_extractor.py::MemoryExtractor._stable_sort_memories()`（必现段与无对话兜底）、`src/crescent/capability/context/memory_extractor.py::MemoryExtractor._build_existing_memories_context()`、`src/crescent/capability/context/memory_extractor.py::MemoryExtractor._rank_relevant_memories()`（normal 段） |
| PR-3 配置开关与灰度 | 方案已过时 | 无代码落点——源码全库不存在 `memory_cache_optimization` 配置键，拆分路径为唯一路径 |
| PR-4 按 purpose 拆分 cache 命中率埋点 | 已修复 | `src/crescent/core/usage_tracker.py::UsageTracker._update_cache()`、`src/crescent/core/usage_tracker.py::UsageTracker.get_today_cache_by_purpose()`、`src/crescent/core/usage_tracker.py::UsageTracker.get_today_summary()`、`src/crescent/core/usage_tracker.py::UsageTracker._archive_day()`、`src/crescent/web/routers/system.py::get_stats()`、`src/crescent/web/routers/system.py::get_llm_stats_by_purpose()` |
| PR-5 验证脚本 | 遗留 | 无代码落点——`scripts/measure_memory_cache.py` 不存在 |

**PR-1 实现要点**：`MemoryExtractor._call_extraction_llm()` 组装两条 `ChatMessage`——第一条 `role="system"` 用完全静态的常量 `_EXTRACT_SYSTEM_PROMPT`（跨调用 byte-level 一致，构成 provider prefix cache 的稳定前缀），第二条 `role="user"` 用 `_EXTRACT_USER_TEMPLATE.format(conversation_transcript=…, core_memories_list=…, normal_memories_stable=…, ts=…)` 承载全部运行时数据，`purpose="memory"` 与 `stream=False` 保持不变。user 模板把 `{conversation_transcript}` 排在记忆列表之前、「当前时间」放在最尾，因此整条 user 消息本就不参与前缀命中，唯一稳定前缀就是 system。`tests/test_memory_extraction_cache.py` 断言首条消息内容恰等于 `_EXTRACT_SYSTEM_PROMPT`，锁定该结构。

**PR-4 实现要点**：`UsageTracker._update_cache()` 在原有 `(provider, model)` 聚合之外维护 `self._by_purpose` 分桶（purpose → `call_count` / `prompt_tokens` / `cache_hit_tokens` / `cache_miss_tokens`），并下沉一层 `_providers` 细分；`UsageTracker.get_today_cache_by_purpose()` 由该分桶换算 `cache_hit_rate`，`UsageTracker.get_today_summary()` 以 `cache_hit_by_purpose` 字段输出。Web 侧 `system.py::get_stats()` 将其挂到 `stats["llm_cache_hit_by_purpose"]`，`system.py::get_llm_stats_by_purpose()` 复用同一字段供详情接口过滤。原方案的遗留注记「归档仍按 `(provider, model)` 聚合、未持久化 purpose 分桶」也已补齐：`UsageTracker._archive_day()` 经 `_by_purpose_with_providers()` 把 `by_purpose` 一并写入 `data/llm_usage/archive/YYYY-MM-DD.json`。

**PR-2（部分）缺什么**：`_stable_sort_memories()` 仍然存在，但作用域收窄为必现段（`_build_existing_memories_context()` 中 `must_entries` 的格式化顺序）与「query 为空 / 未开向量」时 `_rank_relevant_memories()` 的兜底；normal 段（`other_entries`）已按 2026-10-15「不考虑 KV 缓存，以记忆准确优先」的决定改回相关性排序——`_rank_relevant_memories()` 以对话尾部为 query，复用注入侧 `ranking.relevance_similarity` 的 hybrid 口径排序，`effective_weight` 只做同分次序。故 PR-2 原验收「normal 段连续两次输出完全一致」不再成立；这是有意回退而非遗漏：user 模板已把对话记录排在记忆列表之前，记忆列表顺序怎么变都不影响稳定前缀，回退的前缀代价≈0。

**PR-5（遗留）缺什么**：`scripts/` 下只有 `migrate_memory_to_sqlite.py` 与 `reclassify_memory.py`，方案要求的 `scripts/measure_memory_cache.py` 未实现；「优化前 0% / 优化后 ≥50%」这条验收因此没有可重复执行的脚本支撑，只能人工查 `data/llm_usage/YYYY-MM-DD.jsonl` 的 `purpose=memory` 记录。

**PR-3（方案已过时）**：项目已决定全量切到 system + user 拆分路径、不保留双路径与灰度开关；`_call_extraction_llm()` 内不存在任何新旧路径分支，源码全库也搜不到 `memory_cache_optimization` 键，原「配置开关 + 10% 流量灰度」计划整体作废。

> 本节由原「问题修复分析」目录的同名文档并入（2026-10-17）。
