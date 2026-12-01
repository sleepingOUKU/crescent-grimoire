# 原生工具调用方言（Native ToolDialect）设计大纲

> **实施状态（2026-10-17 核对）**：已实施。
> P0–P3 全部落地并有测试：`core/tool_dialects/native.py::NativeDialect` 已注册进 `core/tool_dialects/registry.py::DialectRegistry`，由 `config/tool_dialects.json` 的 `prefixes: ["deepseek-v4"]` 规则决议；`core/parts/native_stream_aggregator.py::NativeStreamAggregator` 与 `core/parts/segment_id_allocator.py::SegmentIdAllocator` 承担 index 分桶与段 ID；`core/providers/base_openai.py::BaseOpenAICompatibleProvider._build_payload()` 透传 tools（`tool_choice=auto` / `parallel_tool_calls`），`core/llm_engine.py::ChatResult` 与 `StreamDelta` 为统一契约。
> 回灌、工具下发与压缩同样按方案执行：`capability/context/context_manager.py::ContextManager._build_detail_loop_messages_native()` 产出 assistant.tool_calls + `role:"tool"` 配对；压缩/截断显式识别 `role="tool"` 与 `assistant.tool_calls`（`capability/context/base.py::BaseContextStrategy._s1_truncate_tool_payloads()`，现行压缩入口是 `capability/context/pipeline.py::ContextPipeline.assemble()`，`capability/context/compressor.py` 已删除）；`capability/tool/tool_manager.py::ToolManager.get_schemas()` 配合 `capability/tool/tool_filter.py::ToolFilter._is_disclosable()` 一次性下发全量可见工具并剔除 MCP 工具。
> delegation 采用 content 内 `[[DELEGATE type=sub_agent]]` 标签（`execution/xml_stream_parser.py` 与 `core/tool_dialects/native.py::NativeDialect.parse_delegations()` 解析），提交与子任务运行在 `execution/agent_parts/sub_task_executor.py::SubTaskExecutor._handle_delegations()`，父任务置 `waiting_children` 后由 `execution/delegation_watcher.py::DelegationWatcher`（订阅 `core/event_bus.py::EventType.SUB_AGENT_END`）唤醒，无墙钟超时；`tests/test_native_tool_dialect.py`、`tests/test_delegation_resume.py` 覆盖 P0–P3 与重启恢复。
> 与当年方案的偏差：①P4（真模型灰度 + text 方言全量回归）按文中计划推迟，未做；②子任务结果不再「不回填为 tool result」，现由 `DelegationWatcher._write_child_results_to_loop()` 回填派发轮 execute 槽位并在回灌时渲染成 `role:"tool"`（见 §4.3.1 / §4.5.1 的核对修订）；③§4.3 的 chip 参数流式预览（可选增强）未做。
> 遗留项统一登记在 [遗留问题清单](../审查与方案/遗留问题清单.md)。
>
> **（2026-10 修订，现行）：thinking 已移出 content 标签体系**，改由 provider 的
> `reasoning_content`（StreamDelta 类别）承载，与原生 `tool_calls` 同体系；方言层删除
> `render_thinking` / `parse_thinking`；`xml_stream_parser` 以 `feed(token, kind="reasoning")`
> 产出 `segment_open(kind="thinking")`。本文档中一切把 thinking 写作 content 内哨兵的内容均为历史记录。

> 定位：在既有 ToolDialect 方言层上新增 `native` 方言，接入 OpenAI 兼容的原生 function calling 协议。
> **保留 agent_loop 的业务编排**——循环、Guard、取消/干预、工具执行和平台事件继续复用；但 LLM 返回契约、消息模型、native 消息回灌、压缩识别和 Provider 降级链需要增加结构化分支。
>
> **范围说明（验证阶段）**：当前仅为协议链路验证，**不考虑历史数据兼容**——不做旧任务渲染兼容、不做文本协议残片兜底、不要求 text 方言全量回归；端到端跑通即达成目标。长时间子 Agent 不作为同步工具调用验证，而采用独立的异步 delegation 语义；父任务采用唤醒机制，终止边界为 agent_loop 最高轮数限制（**无墙钟超时**，废除现实现的 300s 批量收割）。

## 1. 背景与动机

- 当前工具调用走文本协议（`[[TOOL 名]]…[[/TOOL]]` 哨兵），正确性依赖提示词约定，存在格式吞噬类风险（DeepSeek V4 DSML 冲突先例）。
- 2026 年主流模型（GPT-5 系列、Claude Opus 4.7、Gemini 3、DeepSeek V4）已默认支持并行原生工具调用，协议正确性由 API 保证。
- 原生协议下单轮多调用是**结构化声明**（`tool_calls[]` 数组 + 流式 `index` 分桶），解析确定性高于文本锚点。
- 早期否决原生 FC 的三个理由经重新评估：
  - 前端解释成本 → 前端继续消费平台事件，tool_calls 增量在后端聚合；前端代码零改动作为验收目标，而非实现前提；
  - KV Cache 兼容 → loop 结构化存储和按轮重渲染有利于控制变化，但 native 的 tools 列表和 assistant/tool 消息布局仍需实测，不能预先断言缓存命中等价；
  - 流式中断复杂度 → 由 Provider 结构化事件、Aggregator 和 TaskAgent 边界处理共同承担，首字节后断流不得重试或重复执行工具。

## 2. 设计原则

1. **方言即实现**：native 是 `DialectRegistry` 中的又一方言（`name="native"`），决议逻辑复用 `config/tool_dialects.json` 的 rules/fallback_chain；未命中任何规则的模型走 `default_dialect`（2026-11-03 起为 native，见 §5），解析侧兜底链仍保留 text → xml 以兼容存量历史。
2. **业务编排复用，协议边界显式分支**：普通工具继续复用 `AgentLoop.executes`、`_plan_tool_calls` 和 `_process_tool_calls`；异步 delegation 不进入普通 tool_calls/`executes`，而作为当前 `agent_loop` 的终止性结构化结论声明，独立记录 delegation 状态。
3. **前端尽量零改动，事件时序需验证**：继续发 `segment_open(kind=tool_call)`、`tool_start`、`tool_end` 等平台事件，但 native 可在工具名首个 delta 到达时提前发 chip 事件；前端代码无需修改不是前置假设，而是 P2 端到端验收项。
4. **首期仅 OpenAI Chat Completions 兼容格式**（全部现有 provider 同源）；Anthropic content blocks 交错形态列为远期扩展。

## 3. 总体数据流

```
                        ┌─ 方言决议：DialectRegistry.resolve(model) → native
                        │
TaskAgent._execute_loop_stream
  │
  ├─ ContextManager.build()
  │    ├─ 历史回灌：native 形态（assistant.tool_calls + role:"tool" 消息）
  │    └─ 尾部指令：native 下格式提醒段缩短（协议由 API 保证）
  │
  ├─ LLMEngine.chat(messages, tools=context.tool_definitions, stream=True)
  │    └─ Provider：native 时 payload["tools"] = function schema 列表
  │
  ├─ 双事件源：XMLStreamParser（content 内语义段）× NativeStreamAggregator（结构化 tool_call 段）
  │    └─ 事件按到达顺序透传，不做跨源重排（详见 4.3 事件流汇合点）
  │
  ├─ NativeStreamAggregator（Provider 提取普通 tool_call delta 后）
  │    ├─ 新 index/id 首现 → 发 segment_open(tool_call) + chip 展示（name 即知）
  │    ├─ arguments 分片按 index 聚合
  │    └─ finish_reason=tool_calls → 产出普通工具调用列表（usage 随末尾事件携带，见 4.4）
  │
  ├─ response_parser：native 时跳过普通工具文本解析，合并语义段、普通 tool_calls 与 delegation（见 4.4）
  │
  ├─ 普通工具：_plan_tool_calls / _process_tool_calls，维护 call_id 配对与拒绝调用的 tool error
  ├─ 异步 delegation：校验结构化结论 → 创建/排队子 Agent → 立即结束当前 agent_loop，不等待子 Agent
  │
  └─ AgentLoop.executes 持久化：保留现有字段，并保存 provider 的 tool_call_id
```

## 4. 分层设计

### 4.1 ToolDialect 层：NativeDialect

文件：`src/crescent/core/tool_dialects/native.py`，注册进 `DialectRegistry`。

| 接口 | native 实现 |
|---|---|
| `name` | `"native"` |
| `render_tool_call` | 返回空串（few-shot 示范由 API 的 tools 声明承担，无文本示范） |
| `parse_tool_calls` | 文本路径返回 `[]`；结构化调用通过独立的 `normalize_tool_calls` 接口进入，避免把非文本对象塞入文本解析接口 |
| `render_thinking / render_summary / render_result` | ~~**继承 TextDialect 哨兵**（`[[THINK]]`/`[[NOTE]]`/`[[ANSWER]]`）~~ **（2026-10：`render_thinking` 删除，thinking 由 `reasoning_content` 承载）**；`render_summary`/`render_result`（`[[NOTE]]`/`[[ANSWER]]`）与 delegation 标签（`[[DELEGATE]]`）同体系，content 内不再产出 XML 尖括号标签 |
| `parse_thinking / parse_summary / parse_result` | ~~与 text 同源解析（content 内哨兵标签）~~ **（2026-10：`parse_thinking` 删除；thinking 只取 `reasoning_content`）**；summary/result 与 text 同源解析，旧版 XML 标签由注册表兜底链（fallback_chain 含 xml）承接 |
| 兜底防御（文本协议残片回退解析） | 验证阶段省略 |
| `render_spawn_example` | 返回 delegation 标签示范（`[[DELEGATE type=sub_agent]]` + payload JSON），与语义标签示范同源渲染；能否仅凭标签定义稳定触发 delegation 是验证阶段观察点之一 |
| `render_instruction` | 大幅缩短：去掉工具格式示范块与多调用示范段，仅保留 summary 属性规则与「写类独占一轮」约束 |
| `tool_call_block` / `multi_tool_call_block` | 返回说明性文字（"工具通过 API tools 参数提供，直接调用即可"） |

### 4.2 Provider 层：`BaseOpenAICompatibleProvider` 扩展

现状依据：`_build_payload` 已支持 `tools` 透传；`ChatMessage` 已有 `role="tool"` + `tool_call_id` 字段，但 assistant 侧 `tool_calls` 和完整序列化仍需补齐。

改造点：
1. **流式 tool_calls 提取**：`_chat_stream` 当前仅 yield `delta.content` 文本。增加结构化流事件：`delta.tool_calls` 按 `index` 分桶，聚合 `id` / `function.name` / `function.arguments` 分片。Provider 不应把结构化事件编码成特殊字符串。
2. **统一返回契约**：新增 `ChatResult(dataclass): text: str; tool_calls: list[dict]; reasoning_content: str; usage: dict; finish_reason: str | None`。普通工具调用从 `message.tool_calls` 读取；**delegations 不在 ChatResult/Provider 契约内**——它由 content 内流式标签解析产出，属解析汇合点的 `parsed` 字段（见 §4.3.1、§4.4）；流式返回 `StreamDelta` 异步生成器，由汇合点形成最终 `ChatResult`。`LLMEngine.chat()`、Provider 抽象、降级链均不得把 `ChatResult` 强制转换为字符串。
3. **请求参数**：native 普通工具轮次附 `tool_choice="auto"`、`parallel_tool_calls` 可配置（默认 true）。delegation 不通过普通 tool_choice 触发，不产生等待结果的 tool message；其提交结果由独立 delegation 状态记录。

**delegation 载体：内容内流式标签（已定，不走 tool_calls）**：delegation 不使用 TOOL/tool_calls 字段，而采用与 summary/result 同体系的**独立流式标签**，以「新标记 + `type` 属性」标注。该载体不依赖 Provider 结构化扩展（无需 structured output），在 OpenAI 兼容端点与文本方言下形式统一，且天然支持流式解析。普通 `tool_calls` 与 delegation 标签仍互斥：同一响应内同时出现时，按异常处理并拒绝创建 delegation（delegation 是终止性结论，同轮不应再有普通工具调用）。

### 4.3 流式聚合器：NativeStreamAggregator

位置：provider 流式解析之后、TaskAgent 事件流之前（建议放 `core/providers/` 或 `core/parts/`）。

职责：
- 按 `index` 分桶（**不可假设 content 与 tool_calls 的到达顺序**，协议允许交错）；
- 某桶 `function.name` 首次出现 → 回调发 `segment_open(kind="tool_call")` 事件，前端即刻亮 tool-chip（"参数生成中"）。预期早于现文本协议（现状 chip 在响应完整解析后才出现）；是否成立属 P2 验收项，不作为实现前提；
- `arguments` 分片增量拼接，可选发 chip 参数预览事件（增强项，非首期必须）；
- `finish_reason == "tool_calls"` → 输出 `[{tool_call_id, tool_name, tool_params, raw_arguments}]`（顺序 = index 顺序）。`raw_arguments`保留原始 JSON 字符串，解析后的 dict 仅作为执行输入；
- usage 随末尾事件产出（见 4.4），Aggregator 不另行统计 token。

**事件流汇合点（双事件源）**：

- native 模式下有两个并行事件源：文本通道（`XMLStreamParser` 解析 content 内 summary/result 及 **delegation 标签**）与结构化通道（Aggregator 的普通 tool_call 段 + **reasoning 通道的 thinking 段**）；
- 汇合点在 TaskAgent 侧：两路事件按**到达顺序**直接透传，不做跨源重排——协议允许 content 与 tool_calls delta 交错，前端 tool-chip 的插入位置必须忠实于协议交错顺序；
- XMLStreamParser 与 Aggregator 共享本轮单调递增的 `SegmentIdAllocator`，按事件产生顺序分配局部 `seg_id`，最后统一叠加 `seg_offset = loop_index * 1000`，避免跨源竞态和跨轮冲突。

### 4.3.1 异步 delegation：流式标签定义

**载体形式**（方言无关语义标签，与 summary/result 同体系）：

```
[[DELEGATE type=sub_agent]]
{"agents": [{"id": "beijing", "goal": "查询北京天气"}], "max_parallel": 2}
[[/DELEGATE]]
```

- `type` 属性标注 delegation 类型：**当前仅 `sub_agent`**，枚举开放，后续可扩展其他类型；未知 `type` 拒绝并记录告警；
- payload 为 JSON（agents / label / 依赖声明 / max_parallel），参数契约不再经由工具 schema 表达，由标签定义文档约定；**`delegation_id` 由平台在提交时生成**，不在模型 payload 中；
- 由 `XMLStreamParser` 新增 `delegation` 段类型解析：开标记出现即可流式发事件（同 tool-chip 提前展示思路），payload 分片聚合，闭标记到达后产出完整 delegation 声明；
- **不使用 TOOL/tool_calls 字段**：不进入普通工具通道，不产生 tool_call_id 配对，不发送 `tool_start`/`tool_end`；
- `spawn_sub_tasks` 不再作为工具暴露（从 tools schema 与文本示范中移除），delegation 语义说明保留在尾部指令中；native 下 `_process_tool_calls` 现有的 spawn 拦截分支不再命中（普通工具列表中无此工具）；
- 验证阶段仅在 native 方言启用 delegation 标签；text 方言下 `spawn_sub_tasks` 工具保持现状，避免影响 text 基线（标签定义方言无关，后续可平移）。

delegation 表示“创建异步子 Agent 执行实体”，不表示当前轮等待子 Agent 结果；当前 `agent_loop` 完成“提交并说明”后即可结束。

每项 delegation 至少包含 `delegation_id`、`goal`、可选 `label` 和依赖声明；后端校验批次上限、深度、权限和依赖关系后创建/排队子任务。

成功提交后记录 `delegation_id`、父任务 ID、子任务 ID 列表和状态 `queued`/`running`；提交失败记录结构化错误，不创建部分不可追踪的子任务。

子 Agent 通过 TaskRegistry/EventBus 独立运行并报告状态；全部完成或失败后，由父任务唤醒新的汇总 `agent_loop`（见 §4.5.2），将子任务结果作为新的上下文输入，不回填为 tool result。**（2026-10-17 核对修订：现实现改为把子任务结果回填到派发轮的 execute 槽位，并在回灌时渲染成该轮的 `role:"tool"` 结果——见 `execution/delegation_watcher.py::DelegationWatcher._write_child_results_to_loop()`；理由是结果作为独立消息挂在历史之外会每批唤醒都改动其位置，打断其后的全部前缀缓存。汇总 `agent_loop` 仍由父任务重新入队触发。）**

delegation 的展示事件与普通 tool_call 分开，不发送 `tool_start`/`tool_end`；**确定复用已有子任务事件族**（`SUB_AGENTS_BATCH_START` 及子任务状态事件），事件字段必须包含 `delegation_id`，前端保持零改动；仅当复用无法满足展示需求时再考虑新增 `delegation_start`/`delegation_end`。`delegation_end` 表示提交/调度阶段结束，不表示所有子 Agent 已完成；子 Agent 完成状态沿用独立任务事件。

### 4.4 解析侧接线：response_parser

- `_execute_loop_stream` 中按方言类型分流：dialect 为 native 时，TaskAgent 将 `context.tool_definitions` 传入 `LLMEngine.chat(..., tools=...)`，并合并 XMLStreamParser 的语义段、delegation 标签段与 Aggregator 的普通 tool_calls 得到 `parsed`；文本通道（`full_response` + `parse_tool_calls`）跳过。
- `context.tool_definitions` 为 `ContextManager.build()` 返回结构**新增字段**（native 下为一次性下发的全量可见工具，见 §4.6），与 §4.6 的可见工具过滤共用 `ToolManager.get_schemas` 同一入口，避免两处过滤逻辑分岔。
- **usage/token 统计路径**：`AgentLoop.prompt_tokens / completion_tokens / token_usage` 从 ChatResult 提取（StreamDelta 末尾事件携带 usage，`stream_options.include_usage` 已开启），落 `_loop_result` 时写入，不依赖 `_last_usage` 旁路。
- ~~兜底防御~~：验证阶段省略——native 模式下以结构化返回为唯一依据，文本残片视为模型异常行为直接暴露，便于观察真实风险。
- `AgentLoop.thinking` 提取：**reasoning_content（provider 返回时）是 thinking 的唯一来源**（2026-10 起不再从 content 标签解析）；无则 thinking 为空（前端已有无思考段容错）。arguments 非法、工具不存在或 schema 校验失败时，不进入文本 fallback，而是为对应 call 生成 tool error 结果供模型自纠。
- native 响应若包含 delegation 标签，则当前 loop 必须先完成 delegation 幂等校验和子任务入队，再以结构化 summary/result 结束；不得等待子 Agent，也不得把 delegation 当作普通工具结果处理。delegation 是当前 agent_loop 的终止性结论声明，不能在提交 delegation 后继续执行普通工具或开启新的模型决策轮次。

**delegation 与普通 tool_calls 的边界**：普通 tool_call 是“调用并等待 tool result”的短操作；delegation 是“提交长期执行并立即返回”的异步控制声明。二者不得在同一结构中混用，也不得要求 `assistant.tool_calls` 与 delegation 之间建立 tool_call_id 配对。

### 4.5 回灌与重渲染：ContextManager

- `_build_detail_loop_messages` 新增 native 形态：一轮 → 1 条 `assistant`（`content`=summary/result 标签文本，**不含 thinking**；`tool_calls`=结构化调用）+ N 条 `role:"tool"`（`tool_call_id` 对应，content 为结果文本）。native 模式不得继续把 N 个结果合并成一条 user 消息。（2026-10：thinking 不回灌历史区。）
- `ChatMessage` 增加 `tool_calls` 字段，并在 dict 归一化、Provider 序列化、历史加载中完整保留；`AgentLoop.executes` 每条记录增加 `tool_call_id` 和可选 `raw_arguments`。
- **append-only 保留，消息交替规则按协议分支**：text/xml 继续使用现有 user/assistant 结构，native 使用合法的 assistant/tool 配对；不能以“严格 user/assistant 交替”作为 native 的约束。
- 压缩和 token 估算必须识别 `role="tool"` 及 assistant 的 `tool_calls`，不能依赖 `[工具结果]`、XML 或文本哨兵判断消息类型。
- 历史数据兼容：**验证阶段不做**——不考虑旧任务/旧会话在新形态下的渲染，全部会话按当前模型决议的方言现场重渲染。

### 4.5.1 delegation 状态与回灌

- delegation 记录独立于 `AgentLoop.executes`，至少保存 `delegation_id`、`parent_task_id`、`child_task_ids`、状态、创建时间、完成时间和错误信息。
- 当前 loop 的回灌只保留“已提交/未完成”的 delegation 摘要，不能伪造 `role:"tool"` 结果；完成后的子任务结果由新的汇总 loop 注入。**（2026-10-17 核对修订：现实现由 `execution/delegation_watcher.py::DelegationWatcher._write_child_results_to_loop()` 把已完成子任务结果补写进派发轮 loop 的 execute，回灌时按 `call_{loop_idx}_{k}` 合成 `role:"tool"` 配对，不再走独立注入通道；“未完成不写结果”仍成立。）**
- `delegation_id` 必须幂等：父 Agent 重试、流断开或进程重启后，不得重复创建同一批子任务。
- 父任务取消策略必须显式配置：取消父任务是否级联取消仍在运行的子任务，不能由普通 tool cancel 语义推断。

### 4.5.2 父任务唤醒与终止边界（采用唤醒机制，无墙钟超时）

- **不设墙钟超时**：废除现实现 spawn 的 300s 批量收割语义，delegation 不引入任何 delegation 级别的总超时。终止保证来自 agent_loop 轮数预算，而非时间——避免长任务被墙钟误杀，也让长/短子任务在同为轮数限制下行为一致。
- 子任务终止边界：每个子任务作为独立 Task 由 TaskQueue 调度，受自身 agent_loop 最高轮数限制（复用现有 max_loops 机制，上限不变），必然到达终态（completed/failed/cancelled）。
- 父任务状态：提交 delegation 后当前 loop 结束，父任务进入 `waiting_children` 状态并持久化到 SQLite 元数据（`storage/meta_db.py::MetaDB.upsert_task()`；旧 `task.json` 文件形态已由 MetaDB 的同形字典读出兼容）；TaskRegistry 保留登记，不从运行表注销。
- 唤醒链路：子任务终态事件（TaskQueue/EventBus 任务完成事件）→ DelegationWatcher 按 `child_task_ids` 聚合，全部终态后父任务重新入队 → 新的汇总 agent_loop，子任务结果作为上下文注入。
- **轮数预算统一**：父任务的全部 loop（含每次唤醒产生的汇总 loop）共享同一 max_loops 预算——每次唤醒消耗一轮，预算耗尽后不再允许新的 delegation/汇总，按现有轮数上限逻辑正常收尾。这同时封顶了「唤醒 → 汇总 → 再委托」的递归循环，**不需要额外的 delegation 轮数上限**。
- 进程重启恢复：启动时扫描 `waiting_children` 状态的父任务并重建子任务终态监听（或惰性方案：子任务完成事件触发时校验父任务状态后入队）；delegation_id 幂等保证恢复过程不重复创建子任务。

### 4.6 工具 Schema 生成：ToolRegistry → function schema

- 复用现有 `ToolManager.get_schemas(tool_names)`（底层数据来自 `ToolMeta.param_schema`）产出 `{"type": "function", "function": {name, description, parameters(JSON Schema)}}`；如后续下沉到 `ToolRegistry`，必须保持同一权限过滤入口，不能直接导出全量注册表。
- **native 不做渐进式披露，一次性下发全量可见工具**（2026-09 修订，取代早期「稳定层 + 动态层每轮合并」方案）。可见集 = 本工作区全部已启用且平台支持的工具，减去 `blocked_tool_names`（工作区黑名单 ∪ 权限级别禁止集）与渠道不支持集合；复用 permission、workspace、channel、capability 等既有门控，**不新增工具控制逻辑**。
  - 理由：provider 把 API `tools` 渲染在 prompt **最前部**（先于全部消息），tools 段因此位于 KV Cache 前缀链头部。逐轮增减（滑窗 + 关键词匹配）会让前缀从工具段整体断裂，其后全部消息历史一并 cache miss。实测 12 轮中命中量冻结在 3712~4224 token（≈ system + 稳定工具边界），命中率由 87.6% 跌至 16.3%。
  - 列表按名称排序、同一工作区内跨轮/跨任务字节一致；文本方言不受此约束（工具文档走 system prompt + 尾部易变块，不传 API `tools`）。
  - **MCP 工具不在可见集内**（2026-09-29 增补）：MCP 工具集合随服务器启停/增删/重连运行期变化，是唯一不满足上述字节一致性的工具来源；改由三个常驻 core 元工具（`mcp_servers` / `mcp_tools` / `mcp_call`）承载，MCP 的 schema 以工具结果形式进入消息历史。判据落在 `ToolFilter._is_disclosable`（`source != "mcp"`），native 与文本方言共用同一处剔除。详见《MCP 工具接入方案（稳定前缀解耦与元工具对）》。
- `spawn_sub_tasks` 从普通工具 schema 中移除；delegation 结构化结论契约单独描述子任务目标、标签、依赖和并行约束，并明确“提交成功不代表子任务完成”。schema/structured output 只负责结构约束，适用条件由 delegation 语义说明表达。
- 工具描述来自现有 `ToolMeta`；参数 schema 首期继续由各 builtin/plugin 工具提供 `param_schema`，不引入自动推断。

## 5. 配置

`config/tool_dialects.json`：
```json
{ "dialect": "native" }          // rules 中按 models/prefixes 命中，首中即止
```
- `default_dialect` 为 `"native"`（2026-11-03 定案，此前为 text）：未命中任何规则、或模型名为空的场景一律走 native——工具经 provider 的 `tools` 通道下发，文本里不再出现哨兵协议。**解析侧不做 text 兜底**（`_parse_tool_calls_with_fallback` 对 native 主方言直接返回空），避免把结构化调用误吞成文本调用。
- `fallback_chain`（text → xml）只服务**解析侧**：存量会话历史回放、旧版 XML/哨兵输出的兼容识别。
- 若某个模型族仍需要文本哨兵（不支持 function calling），在 `rules` 里按 `models`/`prefixes` 显式覆写成 `"text"`——配置即文档，不做全局开关。
- 模型支持性标注：沿用 `model_catalog.json` 思路，不新增全局开关；某模型是否 native 由 rules + default 决定。

## 6. 前端与事件协议（零代码改动验收项）

- `segment_open(kind=tool_call)`：隐藏段，字段不变；native 允许工具名首次出现时提前发出，但必须验证断流/取消时不会留下错误的开放段；
- `tool_start` / `tool_end`：字段不变（含 `call_index` / `call_total` 多调用编号）；
- summary / result 段：content 内以哨兵标签流式输出（与 delegation 标签同体系；XMLStreamParser 方言感知，兼容旧版 XML），stream-card 结构不变；**thinking 段由 reasoning_content（reasoning 通道）流式产出**（事件形态同为 `segment_open(kind=thinking)`/`token`/`segment_close`，前端不变）；
- `seg_offset = loop_index * 1000`：不变；
- 子代理（sub_task_executor）转发的事件白名单：不变。

## 7. 分期实施

验证阶段目标：**P0–P3 端到端跑通即验收**，P4 灰度与全量回归推迟；但 P3 必须验证 native 消息序列和异常配对约束。

| 阶段 | 内容 | 交付判据 |
|---|---|---|
| P0 | NativeDialect 类 + 注册 + tool_dialects.json 规则；`render_instruction` 短版 | 单测：决议/指令渲染 |
| P1 | Provider/Engine 结构化契约：tools 透传、非流式 tool_calls、`ChatResult`、`ChatMessage.tool_calls`、`tool_call_id` | 非流式端到端：mock provider 返回 tool_calls → executes 与 call id 正确落盘 |
| P2 | 结构化流式提取 + NativeStreamAggregator + delegation 标签解析（XMLStreamParser 新段类型）+ 解析侧分流 + Engine 流式降级适配 | 流式端到端：普通多调用按 index 聚合、content/tool_calls 交错、delegation 标签单独汇合、断流隔离、chip 时序正确 |
| P3 | ContextManager native 回灌、全量工具下发、压缩/截断适配、delegation 状态与父任务唤醒 | 普通工具多轮在合法 assistant/tool 消息序列下连续执行；delegation 提交后当前 loop 结束，子 Agent 完成后触发新的汇总 loop |
| P4（推迟） | 真模型灰度 + text 方言全量回归 + 文档 | 真实任务通过率不低于 text 方言基线 |

## 8. 风险与对策

验证阶段聚焦协议链路本身的风险（兼容性类风险推迟到 P4）。

| 风险 | 对策 |
|---|---|
| strict schema 校验失败直接 400 | 验证阶段不启用 `strict: true`；参数由平台侧校验后回灌错误结果，模型自纠 |
| 模型在 native 模式输出文本协议残片 | 验证阶段不兜底，直接暴露并记录告警日志——这正是要观察的行为 |
| 语义段（summary）在 native 下被弱化 | 尾部指令保留 summary 段要求；summary 原文写入 NOTE 池（tail 展示）并在折叠时作为「关键结论时间线」原文（见 04 文档 §3.2） |
| 流式中断后部分聚合桶不完整 | 复用现有「首字节后不重试」策略；不完整调用视为本轮失败，错误隔离规则与多调用现状一致 |
| OpenAI 兼容 Provider 对 tools 参数支持不一致 | native 仅对明确配置的模型启用；mock 覆盖兼容差异，P4 再做真模型能力矩阵 |
| Engine 降级后实际 Provider 与预决议方言不一致 | native 请求的候选链必须只包含支持 native 的 Provider，或在首块前按实际候选重新决议并重建 payload；禁止把 native 消息降级发送给 text-only Provider |
| 工具可见性不全（模型看到不存在的工具 / 看不到该调的工具） | native 一次性下发全量可见工具（§4.6），可见集与工作区权限、黑名单、渠道门控完全同源；不再依赖「动态层碰巧匹配到」 |
| assistant tool_calls 与 tool 结果不配对 | 普通 tool_call 的每个返回、拒绝、裁剪或解析失败调用都保留 `tool_call_id` 并生成对应 tool 消息；delegation 不进入该配对关系 |
| 长时间 spawn 阻塞当前 agent_loop | `spawn_sub_tasks` 改为独立 delegation；当前 loop 只提交并结束，子 Agent 完成后由事件触发新的汇总 loop |
| 子任务卡死导致父任务无限等待 | 无墙钟超时设计下由子任务自身 max_loops 保证必然终态；父任务共享轮数预算封顶等待轮次 |
| 父任务 waiting 期间进程重启 | `waiting_children` 状态持久化 + 启动扫描重建监听（或惰性入队）；delegation_id 幂等防重复创建 |
| native 消息被压缩器当作普通文本 | 压缩、截断和 token 估算显式识别 `role="tool"` 与 `assistant.tool_calls` |
| delegation 标签残缺、未知 type 或与普通 tool_calls 同时出现 | 开标记滞留判定复用现有哨兵解析经验；未知 `type` 拒绝并告警；与普通 tool_calls 互斥，同时出现禁止部分执行 |

## 9. 测试计划

- 单测：NativeDialect 决议/渲染、ChatResult/StreamDelta/delegation 契约、Aggregator index 分桶（含交错 delta）、解析分流、native 回灌消息构造、全量工具下发（门控剔除生效 + 跨轮/跨任务字节一致）、压缩识别、delegation 幂等和状态迁移。
- 端到端：mock provider 脚本化 SSE 流（单调用 / 多调用 / content 与 tool_calls 交错 / 中途断流），覆盖 ≥2 轮连续执行，并断言 assistant tool_calls 与 tool 消息逐一配对。
- 异常用例：arguments 非法 JSON、schema 缺必填项、未知/无权限工具、重复或缺失 call id、被平台裁剪的并行调用、空 content + tool_calls、delegation 标签闭标记缺失/未知 type/payload 非法 JSON、delegation 重复提交、部分子任务创建失败、父任务取消时的级联策略。
- delegation 用例：单次提交立即结束当前 loop；普通 tool_calls 与 delegation 同时出现时拒绝并不创建任务；子任务异步完成/失败后只触发新的汇总 loop；进程重启或父任务重试不得重复创建；子任务达到 max_loops 终态后父任务被正常唤醒；父任务共享轮数预算耗尽后不再 delegation/汇总并正常收尾；重启后 `waiting_children` 恢复不重复创建子任务。
- 降级用例：首块前失败时只在 native-capable 候选间降级；首块后断流不得重试或重复执行工具。
- 回归：验证阶段仅要求现有测试套件不因改动而崩（text 方言路径未触碰语义），全量基线对比推迟到 P4。
- 真模型灰度：推迟到 P4。

## 10. 待确认决策点

1. `chat()` 流式返回契约：采用显式 `StreamDelta` 结构化事件（包含 text、tool_call_delta、finish_reason、usage），由 Aggregator 形成最终 `ChatResult`；不使用 `_tool_calls` 哨兵字符串，避免结构化数据被 Engine/插件误当作文本。
2. Anthropic content blocks 交错形态：首期不做（现有 provider 全部 OpenAI 兼容），记入远期。
3. `parallel_tool_calls` 默认值：建议 true；写类独占继续由 `_plan_tool_calls` 约束，但被裁剪调用必须生成对应 call id 的 tool error，确保协议消息配对完整。
4. delegation 载体：**已定**——content 内独立流式标签（`[[DELEGATE type=sub_agent]]`），不使用 TOOL/tool_calls 字段；type 枚举开放（当前仅 sub_agent）；验证阶段仅 native 启用，text 方言保持 spawn 工具现状。
5. chip 参数流式预览：列为可选增强，不阻塞主线。
