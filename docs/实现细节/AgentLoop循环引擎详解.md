# AgentLoop 循环引擎详解

> 代码位于 `src/crescent/execution/`（非 `src/execution/`）。
> 配套顶层文档：`执行层.md`（讲流程骨架，本文讲真实实现机制与缺口）。
> 用户常问的「循环」机制，核心在此。

---

## 1. 文件拆分（非单一 task_agent.py）

| 文件 | 行数 | 职责 |
|------|------|------|
| `src/crescent/execution/task_agent.py` | 1400 | 循环编排（`execute_stream` / `_run_loop_iteration` / `_loop_preflight` / `_run_loop_stream` / `_execute_loop_stream`）+ `normalize_llm_text` + 子任务原语常量 |
| `src/crescent/execution/agent_parts/loop_guard.py` | 569 | 终止判定 / 卡死检测 / 循环防护常量 |
| `src/crescent/execution/agent_parts/response_parser.py` | 839 | 方言响应解析 / 单轮多调用的规划与执行 |
| `src/crescent/execution/agent_parts/result_persister.py` | 269 | 持久化 / 终态 IO / NOTE 入池 |
| `src/crescent/execution/agent_parts/sub_task_executor.py` | 899 | `spawn_sub_tasks` 执行原语 + native delegation 提交 |
| `src/crescent/execution/delegation_watcher.py` | 639 | 子任务终态聚合 → 父任务唤醒与结果回填 |
| `src/crescent/execution/customer_input_manager.py` | 182 | `customer_input` 等待 / 超时 / 迟到作答 |

---

## 2. `execute_stream()` — 主循环

签名 `src/crescent/execution/task_agent.py::TaskAgent.execute_stream()`：

```python
async def execute_stream(self, task, cancel_event=None, resume_event=None) -> AsyncGenerator[dict, None]:
```

### 2.1 启动阶段
- 每次调用**新建** `InterventionQueue` 并挂到 `self._intervention_queue`（`src/crescent/execution/task_agent.py::TaskAgent.execute_stream()`）。
- `is_sub_task = self._is_sub_task(task)`（= `bool(task.parent_id)`，`TaskAgent._is_sub_task()`）：子任务**不**注册全局运行表、不发布顶层启动事件；携带 `delegation_id` 的 native 子 Agent 另行发布 `SUB_AGENT_START`（`TaskAgent._prepare_task_run()`）。
- `resume_event` 为 None 时用恒 set 的本地事件（`TaskAgent._resume_event_or_default()`）→ **不支持暂停**。
- 并发纪律（`TaskAgent.__init__` 注释）：`self` 上的 `TaskAgent` 实例全进程只创建一个、被所有并发任务复用，任何「本轮/本任务」状态都必须放进每次调用新建的 `holder` 字典（如 `holder["native_aggregator"]`），**不得**挂 `self`。

### 2.2 主循环
单层 `while should_continue:`，每轮委托 `TaskAgent._run_loop_iteration(task, loop_index, iq, resume, cancel_event, loop_started_at, outcome)`；结果经 `outcome` 回传（异步生成器不能 `return` 值）。`loop_index` 从 `len(task.agent_loops)` 起算，delegation 唤醒重入时从既有轮数继续（共享轮数预算）。

`_run_loop_iteration` 内严格顺序：

1. 写调用上下文（`set_call_context`，把 `crescent.log` / `llm_*.log` / `tool_call.log` 串成一条链）。
2. `TaskAgent._loop_preflight(...)`（轮次前置，经 `outcome` 回传 `stop` / `interventions`）：
   - 整任务超时软停：`_loop_timeout_seconds > 0` 且墙钟超出 → 本轮追加「超时软停」干预（`TaskAgent._collect_interventions()`）；
   - 暂停检查：`resume.is_set()` 为假 → `PAUSED` + 存盘 + yield `paused` + `await resume.wait()`；
   - 取消/强停检查：`cancel_event.is_set()` 或干预中存在 `priority=="force_stop"`（`TaskAgent._has_force_stop()`）→ `_cancel_task_run()` + yield `cancelled` + `stop=True`；
   - 干预消费：`iq.pop_all()`。
3. `TaskAgent._run_loop_stream(...)` 执行单轮流式循环：逐事件透传，每个事件后检查 `cancel_event`；工具**已开始** → 进入排空（`draining`，等本轮 `tool_end`/落盘/`_loop_result` 走完再以取消收尾），工具**未开始** → 直接取消返回。本轮 `AgentLoop` 记录写入 `holder["loop_result"]`。
4. `holder["loop_result"]` 为 None → 本轮直接结束（见 §13 第 9 条）。
5. 累积：`task.agent_loops.append()`、`loop_index += 1`、`TaskAgent._record_loop_progress()`（`TaskRegistry.update` + 发布 `TASK_PROGRESS`；单轮多调用时登记本轮全部工具）。
6. 工具完成后收到取消（`draining`）→ yield `cancelled` 并终止（已处理的 loop 已落盘，保留展示）。
7. 轮数上限：`max_iterations = task.metadata["max_loops"] or self._max_loop_iterations` → `self._should_continue(task, loop_result, max_iterations)`（P2-9）。
8. `finish_reason == "length"`（服务端在 completion 预算处截断）→ `TaskAgent._should_continue_after_truncation()` 触发**受限续写**（`_MAX_LENGTH_CONTINUATIONS = 1` 次，注入 `_build_truncation_continuation_prompt()`）。
9. 循环守卫强停后模型仍调用工具 → 推 `priority="force_stop"` 干预，下一轮按取消处理。
10. `TaskAgent._publish_loop_end_event()` 发布 `AGENT_LOOP_END`（含 `prompt_tokens` / `total_tokens` / `tool_count`）。
11. `task.status == WAITING_CHILDREN` → yield `waiting_children` 并终止（delegation 已提交，必须先判该状态再 finalize）。
12. `should_continue` 为假 → `final_result_text = self._finalize_task(task)`。

### 2.3 结束路径
- **正常完成**（`TaskAgent._emit_completion()`）：`_handle_task_completion_io` + yield `done`（含 `request_id`）；`CANCELLED` / `WAITING_CHILDREN` 不在此收尾。
- **取消**（`TaskAgent._cancel_task_run()`）：三处调用点——`_loop_preflight`（取消/强停）、`_run_loop_stream`（工具未开始即取消）、`_run_loop_iteration`（工具完成后的排空）；yield `cancelled` 后终止（跳过 done）。
- **等待子 Agent**：delegation 提交后 `_run_loop_iteration` yield `waiting_children`，由 `DelegationWatcher` 唤醒汇总 loop。
- **异常**（`TaskAgent.execute_stream()` 的 `except Exception` → `TaskAgent._fail_task_run()`）：`FAILED` → yield `error`（code `task_error`）。
- **`finally`**：`TaskAgent._cleanup_task_run()`（非子任务注销运行表；带 `delegation_id` 的子 Agent 发布 `SUB_AGENT_END`；`self._intervention_queue = None`）+ `clear_call_context()`。

### 2.4 单轮内事件顺序（`TaskAgent._execute_loop_stream()`）
```
on_loop_start → ContextPipeline.assemble → on_llm_request
segment_open / token / segment_close   (XMLStreamParser 逐 token；thinking 段经 reasoning 通道产出)
→ [XMLStreamParser.finish() / NativeStreamAggregator.finish() 补发未闭段]
→ on_llm_response → 方言解析（_parse_llm_response）
→ tool_start / tool_end（每个调用一组，带 call_index / call_total；被裁调用补发配对事件）
→ _loop_result (内部事件，不外发)
```
外层再补 `done / cancelled / error / paused / waiting_children`。`token` 事件注入 `session_id/task_id`；`segment_*` 只有 `seg_id`（按 `loop_index * 1000` 偏移）与 `loop_index`（`task_agent.py::_make_event_framer()`）。

### 2.5 上下文构建与 S0 两段式重建（`ContextPipeline.assemble()`）
每轮开头（`_execute_loop_stream` 内）经唯一入口 `src/crescent/capability/context/pipeline.py::ContextPipeline.assemble(task, interventions=...)` 解析模式（`workspace` 配置 / `task.metadata["compression_mode"]` → 策略实例），再走策略模板方法 `src/crescent/capability/context/base.py::BaseContextStrategy.assemble()`：
```
build_context(task, interventions=...)     → 按游标全量渲染（各模式策略，task / chat）
check_and_compress(context, task=task)     → 触发判定：上一轮真实 prompt_tokens > token_budget * 0.85
                                             时走 S0 折叠（写折叠记录 → sessions/<sid>/fold_records/<id>.json，
                                             推进游标 → sessions/<sid>/context_state.json）
若 context.rebuilt_required:
    build_context(task, interventions=...) → 按**新游标**重装（loops / StableContext 均命中内存缓存，成本≈纯 CPU 渲染）
    compressed=True，compress_stages += "s0_fold_rebuilt"
    check_and_compress(..., allow_fold=False) → 只走 S1 工具载荷截断 / S2 整条淘汰最老折叠记录兜底
```
关键约束：**每轮最多一次折叠 + 一次重建**，避免折叠不彻底时拖成死循环；当前任务自身吃掉大部分窗口时只能由 S1/S2 接手。折叠发生在数据源而非已渲染 messages，所以必须重建才能看到新历史（阶梯真源见 `docs/审查与方案/上下文压缩目标形态.md`，架构见 `docs/审查与方案/上下文管线架构方案.md`）。S1/S2 走完仍超窗 → 抛 `ContextOverflowError` 终结任务（`BaseContextStrategy.check_and_compress()` / `_s1_truncate_tool_payloads()` / `shrink_records()`）。

---

## 3. 循环控制 —— 已配置化接线

> 本节旧版本曾记「文档配置项是死的、上限硬编码 29、AgentLoop 完全无超时保护」，现均已修复（P1-4 配置化接线），以下为现状。

| 项 | 配置键（默认值） | 代码实际 |
|----|----------------|---------|
| `max_loop_iterations` | `task.max_loop_iterations`（默认 30） | **已接线**：`src/crescent/bootstrap/parts/execution.py::ExecutionStepsMixin._init_execution_layer()` 读取配置注入 `TaskAgent`；`src/crescent/execution/agent_parts/loop_guard.py::LoopGuardMixin._should_continue()` 判定 `loop.loop_index >= max_iterations - 1` 即停 |
| `loop_timeout_seconds` | `task.loop_timeout_seconds`（默认 300） | **已实现**：整任务墙钟软停——超时后追加「软停提示」逼 LLM 输出最终结果，不硬停（`src/crescent/execution/task_agent.py::TaskAgent._loop_preflight()` / `_collect_interventions()`） |
| `loop_step_timeout_seconds` | `task.loop_step_timeout_seconds`（默认 300） | **已实现**：单轮 LLM 调用整体 / 首 token `asyncio.wait_for` 保护（`TaskAgent._invoke_llm_stream()`、`TaskAgent._consume_structured_stream()`） |

**到达上限是「硬停」**：`LoopGuardMixin._should_continue()` 直接 `return False` → `TaskAgent._finalize_task()` 取交付物：倒序扫全量 `agent_loops`，取最后一条 `thinking["result_finish"] is True` 的 result；一条都没有时退回旧口径「最后一轮 result → 最后一轮工具结果 → `"任务完成"`」（`TaskAgent._resolve_final_result()`）。**无**「请生成最终回复」的补救轮（与整任务超时的「软停」不同）。另支持 per-task `metadata.max_loops` 覆盖全局上限（`TaskAgent._run_loop_iteration()`；子任务写入点见 `agent_parts/sub_task_executor.py::SubTaskExecutorMixin._build_delegation_sub_task()` / `_build_streamed_sub_task()`）。

**超时保护**：「AgentLoop 完全无超时保护」不再成立——整任务软停 + 单轮 `wait_for` 均已实现（见上表），配置为 0 时关闭对应保护。

其他真实生效常量（循环防护常量已统一归口 `agent_parts/loop_guard.py`；子任务执行原语常量仍在 `task_agent.py`，未迁走）：
```python
# src/crescent/execution/task_agent.py（子任务执行原语）
SPAWN_SUB_TASKS = "spawn_sub_tasks"
_MAX_SUB_TASKS_PER_BATCH = 5
_MAX_SUB_TASK_DEPTH = 1        # depth >= 1 禁止再 spawn

# src/crescent/execution/agent_parts/response_parser.py（单轮调用数量上限）
MAX_TOOLS_PER_LOOP = 5

# src/crescent/execution/agent_parts/loop_guard.py
_TOOL_HARD_LIMIT_WRITE = 20    # 写类工具累计调用硬上限（读类不设上限）
_WRITE_REGRESSION_WARN = 1     # 写回归检测（M2c）：首个回归事件软警告
_WRITE_REGRESSION_STOP = 3     # 累计 ≥3 次强停
_ZERO_GAIN_WARN = 2            # 连续零增益轮：软警告
_ZERO_GAIN_STOP = 3            # 连续零增益轮：强停
_LOOKBACK_ROUNDS = 8           # 等价历史调用回看窗口（轮数）
_FAILURE_STREAK = 4            # 连续执行失败 → 失败风暴强停
_STOP_SIGNAL_ROUNDS = 5        # 停止信号快速路径回看轮数
_STOP_SIGNAL_COUNT = 2         # ≥2 次工具自报停止信号即停
_SIMILARITY_THRESHOLD = 0.6    # 自由文本参数相似度（overlap coefficient）
```

### 软停止（force_stop）机制
`src/crescent/execution/agent_parts/loop_guard.py::LoopGuardMixin._detect_stuck_loop()` 或 `LoopGuardMixin._tool_overuse_hard_limit()` 命中时，**不直接停**，而是 `loop.force_stop = True` + `loop.force_stop_reason` 且 `return True`（继续下一轮）。下一轮 `ContextManager` 尾部渲染读到 `task.agent_loops[-1]` 的 `stuck_warning` / `force_stop`，注入 `_render_stuck_warning_block()`「⚠️ [系统提示] 疑似重复调用」或 `_render_force_stop_block()`（按 `force_stop_reason` 分话术：`failure` 引导换方法，`overuse` 与其余话术要求「立即停止调用任何工具」输出最终回复）。
- `_detect_stuck_loop` 现为四层判定（只读结构化字段，**不扫描结果文本**）：① `LoopGuardMixin._check_stop_signal()`：工具经 `ToolCallResult.stop_signal`（`StopSignalCode` 封闭枚举）自报停止信号，最近 `_STOP_SIGNAL_ROUNDS(5)` 轮内 ≥ `_STOP_SIGNAL_COUNT(2)` 次 → 强停（`repeat`）；② `LoopGuardMixin._check_failure_storm()`：连续 `_FAILURE_STREAK(4)` 次执行失败 → 强停（`failure`，任一成功清零）；③ `LoopGuardMixin._check_write_regression()`：写回归（`file_write` 内容 hash 回退/无效写、`file_edit` 恰好撤销此前编辑）首个事件软警告、累计 `_WRITE_REGRESSION_STOP(3)` 次强停（`write_regression`）；④ `LoopGuardMixin._check_zero_gain()`：本轮每条执行在 `_LOOKBACK_ROUNDS(8)` 轮回看窗内都存在「等价调用 + 相同结果」→ 连续 `_ZERO_GAIN_WARN(2)` 轮软警告、连续 `_ZERO_GAIN_STOP(3)` 轮强停（`zero_gain`）。
- `_tool_overuse_hard_limit`：按 `LoopGuardMixin._effective_execs()` 口径（排除 `error == "culled_by_planner"` 的未执行槽位）只统计**写类**调用（`agent_parts/response_parser.py::_is_side_effect_call()`，`command_executor` 按命令内容判定），单工具 `count > _TOOL_HARD_LIMIT_WRITE(20)` 时触发（严格 `>`，第 21 次触发）；**仅写类受限，读类不限**（另见 [写独占裁剪移除与硬上限差异化修复方案](写独占裁剪移除与硬上限差异化修复方案.md)）。
- **违抗路径**：强停后模型仍发起工具调用 → `TaskAgent._run_loop_iteration()` 推 `priority="force_stop"` 干预，下一轮 `_loop_preflight()` 由 `TaskAgent._has_force_stop()` 识别，任务按 CANCELLED 处理，避免模型无视强停提示空转到 `max_iterations`。

---

## 4. XMLStreamParser — 逐 token 状态机

文件 `src/crescent/execution/xml_stream_parser.py`（695 行）。状态 `OUTSIDE | IN_REASONING | IN_RESULT | IN_TOOL_CALL | IN_SUMMARY | IN_DELEGATION`（`xml_stream_parser.py::ParserState`）。**（2026-10 修订）** `IN_THINKING` 已更名 `IN_REASONING`：thinking 不再由 content 内的 `[[THINK]]`/`<thinking>` 标签触发（该类标签已移除），而是由 provider 的 **reasoning 通道**（`reasoning_content`）承载，经 `XMLStreamParser.feed(token, kind="reasoning")` 产出 `segment_open(kind="thinking")` + `token` + `segment_close`。

- **核心数据**：`_state` / `_seg_id` / `_buffer`（半截标签累积）/ `_full_text`（累积原始 content 文本，供最终正则解析）/ `_full_reasoning`（累积 reasoning 通道全文，`XMLStreamParser.full_reasoning` 属性）。
- **`feed(token, kind="content")`**：`kind="content"`（默认）同时追加到 `_full_text` 与 `_buffer`，`_process_buffer` 循环直到无进展；`kind="reasoning"` 走 `_feed_reasoning`，追加到 `_full_reasoning` 并开/续 thinking 段，**不进入** `_buffer`/`_full_text`（`full_text` 始终只含 content）。
- **OUTSIDE 处理**（`XMLStreamParser._process_outside()` / `_find_earliest_open_tag()`）取**最靠前**的候选开标签：固定标签 `<result>`/`<tool_call>`、`<summary ...>`、通用哨兵 `[[TOOL …]]`/`[[NOTE …]]`/`[[ANSWER …]]`/`[[DELEGATE …]]` 统一比较位置，避免靠后标签吞掉靠前内容。
- **跨 chunk 半截标签**（`XMLStreamParser._find_safe_boundary()`，段内是 `_find_safe_close_boundary()`）：以 `<` 与哨兵 `[` 为锚点定位安全边界，之前文本安全发出，之后留 buffer 等下一个 token。处理两种情况：suffix 是 tag 真前缀；或已含完整前缀但 `>` 未到。闭标记缺失且后续新开标记已出现时，`_find_implicit_close()` 触发隐式闭段。
- **`finish()`**（`XMLStreamParser.finish()`）：流结束若 `_state != OUTSIDE`，补发 `segment_close`。

⚠️ **已知边界**：
1. `_buffer` 残留丢弃 —— `finish()` 不 flush 剩余文本（但仍在 `_full_text`，最终解析不受影响）。
2. 不支持嵌套 —— `IN_TOOL_CALL` 内 `<name>/<params>` 不解析（结构化调用不走本解析器，由 `NativeStreamAggregator` 聚合）。
3. `_ALL_OPEN_TAGS` 仅 2 项（`<result>` / `<tool_call>`），`<summary>` 走独立分支；`<thinking>` 已随 content 标签机制一并移除。
4. 单测已覆盖：`tests/test_tool_dialects.py`、`tests/test_answer_finish.py`、`tests/test_delegation_resume.py` 均直接构造 `XMLStreamParser`（旧记的「`tests/` 零引用」与根目录临时脚本 `_test_parser.py` / `_test_parser2.py` 均已不存在）。

---

## 5. 工具调用执行

流程 `src/crescent/execution/agent_parts/response_parser.py::ResponseParserMixin._process_tool_calls()`（单轮多调用，串行按模型输出顺序）：

1. `ResponseParserMixin._normalize_tool_calls()` 归一化本轮调用（兼容只给单调用字段的 `parsed`）；`ResponseParserMixin._plan_tool_calls()` 规划本轮实际执行哪些：`spawn_sub_tasks` 必须**独占一轮**（其余调用本轮不执行、下轮重发），数量超 `MAX_TOOLS_PER_LOOP(5)` 只执行前 5 个（「写类独占一轮」的规划期裁剪已于 2026-09-18 移除，只剩这两条规则，见 [工具调用裁剪机制详解](工具调用裁剪机制详解.md)）。
2. 逐调用执行（`ResponseParserMixin._execute_planned_call()`）：单调用（`total==1`）异常向上冒泡，由主循环标记任务 `FAILED`；多调用按调用隔离异常（失败写 `[执行失败] {exc}` 槽位，不阻断本轮其余调用）。
3. 单调用内部（`ResponseParserMixin._process_tool_call()`）：
   - `spawn_sub_tasks` 是执行原语，**仍在此同步拦截**并委托 `SubTaskExecutorMixin._handle_spawn_sub_tasks()`（当轮并发拉起 + `asyncio.wait` 收割），**不**经 `ToolManager`；
   - native delegation 不进入本流程，由 `TaskAgent._dispatch_loop_calls()` 分流到 `SubTaskExecutorMixin._handle_delegations()`（见 §6）；
   - 普通工具：`on_tool_call` 钩子 → 若 `tool_ctx.blocked`：写 `[执行失败] 工具调用被拦截: {block_reason}`，`success=False`，**不 fire `on_tool_result`**；
   - 正常路径：`ResponseParserMixin._handle_tool_call()` → `tool_manager.execute()`，随后 fire `on_tool_result`，结果写入本轮槽位（`AgentLoop.executes` 为权威列表，`execute` 保留首条视图，`ResponseParserMixin._collect_execute()` / `_sync_executes()`）。
   （原第 4 步里的 `_log_tool_result` 已按 `[记忆类型定义与生命周期改造方案](../审查与方案/记忆类型定义与生命周期改造方案.md)` 删除：工具日志摘要+全量改由 `tool_manager._run_tool` 统一打印，`_handle_tool_call` 内部就是 `tool_manager.execute`，在此重复打印属同一事实两次。）
4. `ResponseParserMixin._handle_tool_call()`：`result = await self._tool_manager.execute(tool_name, params, task.task_id, task_metadata=task.metadata, session_id=task.session_id)`（**注意方法名是 `execute`，不是 `execute_tool`**），再用 `capability/tool/result_formatter.py::build_llm_feedback()` 统一格式化。
5. 被裁调用补账：`ResponseParserMixin._emit_culled_calls()` 为未执行槽位补落盘记录与配对事件（native 协议需要 `tool_call_id` 配对）；`spawn_sub_tasks` 例外——只落盘不发事件（补发会建出幽灵子 Agent 容器）。

**响应解析**（`ResponseParserMixin._parse_llm_response()`）已改为**方言解析**，不再手写正则：`_dialect_candidates()` 取「决议方言（`LLMEngine.get_tool_dialect("agent_loop")`，路由真源 `config/tool_dialects.json`）+ 注册表兜底链」；`summary`/`result` 段经 `_first_segment_parse()` 兜底链，工具调用经 `_parse_tool_calls_with_fallback()`（**native 方言文本路径恒返回 `[]`**，结构化调用由 `core/parts/native_stream_aggregator.py::NativeStreamAggregator` 聚合后由 `TaskAgent._merge_structured_parsed()` 合并）。文本方言的参数解析在 `src/crescent/core/tool_dialects/text.py::TextDialect._parse_params()`：先严格 `json.loads`（兼容 ```` ```json ```` 包裹），失败退化为逐行尝试，**仍失败静默降级为 `tool_params={}`**，仅 `logger.debug`，工具带空参数执行。

**结果进入下一轮上下文**：不在 TaskAgent 拼，而是每轮 `ContextPipeline.assemble()` → 策略 `build_context` → `src/crescent/capability/context/context_manager.py::ContextManager._load_session_context()` 按游标装载 → `ContextManager._build_messages()` 重遍历「游标之后各任务 loops + 当前任务 loops」生成消息对（text/xml 方言）：
```
assistant: 方言渲染的工具调用（render_tool_call，如 [[TOOL 名]]{params}[[/TOOL]]）
user:      "[工具结果 [Loop N] #k/N]\n{按条均摊预算截断后的结果}"
```
native 方言改为 1 条 assistant（结构化 `tool_calls`）+ 每条调用 1 条 `role="tool"` 消息（`ContextManager._build_detail_loop_messages_native()`，不得合并成一条 user 消息）。单轮结果总预算 = `CompressionConfig.tool_result_max_chars`（默认 8000），多调用按条均摊（`ContextManager._per_call_result_budget()`）。

**三层截断 + 错误兜底**：`src/crescent/capability/tool/result_formatter.py` 的 `MAX_PARAM_CHARS=1000` / `MAX_RESULT_CHARS=35000` / `MAX_ERROR_CHARS=1000`（展示副本；`build_llm_feedback()` 另出 `full_call_info_full`，按 200K 硬上限保全量供持久化）；上下文侧还有 `tool_result_max_chars=8000`（均摊）与 S1 的 `tool_preview_chars=800`。工具自身抛异常在 `ToolManager._run_tool()` 内被吞（转 `ToolCallResult(success=False, error=str(e))`，**不冒泡到 AgentLoop**），LLM 收到 `[执行失败] {str(e)}`；单调用路径的其它异常（如钩子抛错）仍会冒泡，由主循环标记任务 `FAILED`。工具不存在返回 `Tool '{name}' not found`。

---

## 6. 异步子任务 delegation

文件 `src/crescent/execution/agent_parts/sub_task_executor.py`，同一 Mixin 承载两条路径：`spawn_sub_tasks` 执行原语（同步并发 + `asyncio.wait` 收割，父 loop 内等待）与 native delegation 提交（校验、幂等创建并排队，**不等待**）。

- delegation 由当前 `agent_loop` 的结构化结论触发（content 内 `[[DELEGATE …]]` 标签，仅 native 方言解析），不使用普通 `tool_call_id`，也不写入 `AgentLoop.executes`。
- 提交成功（`SubTaskExecutorMixin._record_delegation_submission()`）即把父任务置 `WAITING_CHILDREN` 并落盘，当前父 loop 结束；不得在当前 loop 内 `gather`、`wait` 或等待子 Agent 完成。
- 子任务全部终态后由 `DelegationWatcher` 唤醒父任务执行新的汇总 loop；**结果作为派发轮的工具结果回填**（`loop.executes` 追加一条 `spawn_sub_tasks` 条目），与普通工具同路进上下文、同路压缩，而不是挂在历史之外的独立消息（`src/crescent/execution/delegation_watcher.py::DelegationWatcher._write_child_results_to_loop()`）。
- delegation_id 持久化在父任务 `metadata["delegations"]`，重试、断流、重启时幂等去重（`SubTaskExecutorMixin._has_pending_delegation()` 拦截同 `loop_index` 的未完成提交；`DelegationWatcher._waking` 去重并发唤醒；delegation 状态只在父任务入队成功后才写 `completed`）。

- **深度**：`depth = task_id.count("__sub_")`（`SubTaskExecutorMixin._get_task_depth()`）；`depth >= _MAX_SUB_TASK_DEPTH(1)` 时拒绝 delegation（spawn 路径则写失败结论）。代码没有单独的子 Agent「禁用 delegation」开关——深度校验即提交期拦截。
- **批量与依赖**：每批最多 `_MAX_SUB_TASKS_PER_BATCH(5)` 个子任务，超限**整条声明拒绝**（记入 errors，不静默截断）；delegation payload 中**没有依赖声明字段**，代码也**不做**循环依赖校验（原「提交前校验依赖」是方案设想，未实现）。
- **调度**：`max_parallel = min(payload.max_parallel or 3, 5)` 写入 `QueueEntry.concurrency_group="delegation:{delegation_id}"` / `max_concurrent_in_group`，使同批子 Agent 跳过会话门闩、受组上限约束（`src/crescent/execution/task_queue.py::TaskQueue._try_execute()`）；当前 loop 不等待子任务，也不执行 `asyncio.wait`/`gather` 收割结果。
- **超时**：delegation 子 Agent **无墙钟超时**，终止保证来自自身 `metadata.max_loops`（`min(agent_def.max_loops, 15)`）+ 父任务轮数预算；`timeout_seconds` 只在旧 `spawn_sub_tasks` 路径存在（`min(params.timeout_seconds, 300)`，超时由 `SubTaskExecutorMixin._harvest_pending_sub_tasks()` 取消未完成者并标「批量超时」）。
- **task_id 格式**：沿用 `f"{parent_task.task_id}__sub_{loop_index}_{sub_id}"`，并额外通过 `delegation_id` 关联同一批提交。
- **状态聚合**：子任务终态事件 `SUB_AGENT_END`（携 `delegation_id`）→ `DelegationWatcher._on_sub_agent_end()` 按 `child_task_ids` 聚合；全部终态后 `DelegationWatcher._hydrate_full_results()` 回存储取**完整** result（事件里的 `summary` 是 500 字符的展示摘要），`DelegationWatcher._format_child_results()` **按 `sub_id` 排序**稳定输出，父任务重新入队触发汇总 loop。前端批次徽标由 `SUB_AGENTS_BATCH_START` / `SUB_AGENTS_BATCH_END` 收尾（delegation 路径的 `BATCH_END` 由 `DelegationWatcher._publish_batch_end()` 补发）。
- **进程重启**：`DelegationWatcher.recover()` 扫描 `WAITING_CHILDREN` 父任务重建监听；父任务入队被拒时保持等待态，有限次退避重试后留给下次恢复（不产生孤儿任务）。

---

## 7. 干预队列（InterventionQueue）

文件 `src/crescent/execution/intervention_queue.py`（59 行，纯内存 list，无锁）。

```python
@dataclass
class InterventionMessage:
    content: str
    source: str = "user"      # "user" | "system"
    priority: str = "info"    # "info"（仅注入上下文）| "force_stop"（系统级中断）
    timestamp: str = ""       # ISO 时间戳（自动填充）
```
API：`push(content, source, priority)` / `pop_all()`（拷贝后 clear）/ `is_empty()` / `peek()`（返回列表副本）。

推送链路：
- IM/意图路径 `SessionManager._handle_intention()`：先做归属校验（目标任务必须是本会话门闩持有者），取消型（`SessionManager._is_cancel_intent()` + `_CANCEL_KEYWORDS`）→ `_handle_task_cancel()` → `TaskQueue.cancel_task()`，**不入队**；指导型 → `SessionManager._push_intervention()` → `iq.push(content)`，**不传 priority**（恒 `"info"`）。
- Web 干预按钮路径 `SessionManager._handle_web_intervention()`：Web 任务经流式执行、不占会话门闩，取消型经 `StreamRequestManager.cancel()`，指导型同样走 `_push_intervention()`。
- 系统级 `force_stop`：由 `src/crescent/execution/task_agent.py::TaskAgent._run_loop_iteration()`（强停后仍调用工具）推送，是当前唯一的 `priority="force_stop"` 生产调用点。

✅ **干预已入上下文**（旧文档记的“pop 后即丢弃”已不成立）：`_loop_preflight` pop 后将 `[m.content for m in interventions]` 逐层传给 `_run_loop_stream` → `_execute_loop_stream(interventions=...)` → `ContextPipeline.assemble(task, interventions=...)`，最终在 `ContextManager.build_skeleton_tail()` 由 `ContextManager._build_interventions_message()` 作为**最尾部**一条 user 消息注入（文案为「用户实时指导（优先级高于你当前的计划…）」）。S0 折叠后的二次 build 也会原样重传 `interventions`，不会丢。

---

## 8. 审批（ApprovalManager）

文件 `src/crescent/execution/approval_manager.py`（244 行）。**超时确认 120s**：`_DEFAULT_TIMEOUT = 120`，实例化读配置 `approval.timeout_seconds`（默认 120，`bootstrap/parts/execution.py::ExecutionStepsMixin._init_execution_layer()`）。

状态机 `status`：`pending | approved | approved_always | rejected | timeout`，每个请求自带 `asyncio.Event`。

`ToolManager.execute` 完整门控链（`src/crescent/capability/tool/tool_manager.py::ToolManager.execute()`）：
```python
tool = self._registry.get(tool_name)                       # 不存在 → Tool '{name}' not found
ca_cfg, rejection = self._gate_permission_level(...)       # 权限级别兜底（防幻觉绕过）
if rejection is not None: return rejection
danger_confirm, rejection = self._check_danger_rules(...)  # block=拒绝 / confirm=强制审批
if rejection is not None: return rejection
rejection = await self._await_approval(...)                # requires_confirmation / danger / approve 级别
if rejection is not None: return rejection
return await self._run_tool(...)                           # 执行 + 异常吞并 + blob 化
```
`ToolManager._await_approval()` 内部：`approval.auto_approve_all` 为真则跳过（但 `permission_level == "approve"` 强制审批）；只读命令按 `computer_access.readonly_skip_approval` 跳过逐次审批（danger confirm 与 approve 级别不豁免，见 `ToolManager._should_skip_readonly_approval()`）；`approval_mgr is None` 时**直接放行**（无审批器=不拦截）；确实需要审批时 `create_request()` → 发布 `APPROVAL_NEEDED`（带 `request_id`）→ `wait()` → 按结果发布 `APPROVAL_RESOLVED`，未通过返回 `工具 {tool_name} 需要用户审批，但{message}`。

**超时行为**（`ApprovalManager.wait()`）：`await asyncio.wait_for(req.event.wait(), timeout=self._timeout)`，超时 = 拒绝语义（返回 False），工具 `success=False`，任务不中断继续下一轮。
~~⚠️ 超时后**故意不清理 `_pending`** → 僵尸请求永久驻留内存，`get_pending()` 会返回它们~~ **已修复（2026-10 复核）**：超时仅标记 `timeout` 并保留「迟到可操作」语义，超过 `_TIMEOUT_GRACE_SECONDS`（10 分钟）宽限期后由 `_cleanup_expired()` 清理（`approval_manager.py::ApprovalManager._cleanup_expired()`），`get_pending()` 前也会先清理僵尸条目；迟到的 approve/reject 仍可命中 `timeout` 状态。

---

## 9. WaitForInput / customer_input —— 已实现（CustomerInputManager）

> 本节旧版本曾记「`customer_input` 是同步 stub、无暂停/恢复」，现已实现，以下为现状。

- **`customer_input_manager.py` 已实现完整机制**（`src/crescent/execution/customer_input_manager.py`）：`CustomerInputManager` 管理 `CustomerInputRequest`，请求状态为 `pending / answered / timeout`，支持作答唤醒（`asyncio.Event`）、超时兜底与迟到作答（超时读配置 `customer_input.timeout_seconds`，构造默认 300s；超时不立即清理 `_pending`，超过 10 分钟宽限期后由 `CustomerInputManager._cleanup_expired()` 清理）。
- **`wait_for_input.py` 文件不存在**，且**全库已无残留**（含 `src/crescent_grimoire.egg-info/SOURCES.txt`）——该文件已被 `customer_input_manager.py` 取代。
- `resume_event`（由 `TaskQueue._resume_events` 提供，Web 端点 `tasks.py::pause_task()` / `resume_task()` 手动 `clear()/set()` 驱动）仍是独立的暂停机制。

---

## 10. 取消机制

- **Event 生命周期**（`src/crescent/execution/task_queue.py`）：`TaskQueue._try_execute()` 为每个出队任务建 `cancel_event` + `resume_event`（resume 初始即 set）；`bootstrap/parts/execution.py::ExecutionStepsMixin._build_task_executor()` 的 `_executor()` 取出传给 `execute_stream`；`TaskQueue.on_task_completed()` pop 两个 event。
- **`cancel_task()`**：运行中 → `entry.status="cancelled"` 并移入 `_finishing`（双表设计确保槽位恰好释放一次）→ `cancel_event.set()`；排队中 → 直接移出等待队列。两条路径都写 `cancelled` 事件。
- **中断粒度**：`cancel_event` 是协作式轮询，检查点在 `TaskAgent._loop_preflight()`（每轮开始）与 `TaskAgent._run_loop_stream()`（每个事件 yield 后）；工具**未开始**即取消 → 立刻以取消终止，工具**已开始**则进入排空（`draining`），等本轮 `tool_end`/落盘/`_loop_result` 走完再以取消收尾。**不能真正中断流内部**；工具执行期间（`await` 中）无法取消。
- **另一条路径**：`StreamRequestManager`（`src/crescent/web/stream_manager.py::StreamRequestManager`）的常规取消是置 `cancel_event`（协作式，`StreamRequestManager.cancel()`）；`StreamRequestManager.cleanup()` 对未结束的 runner 协程调 `asyncio.Task.cancel()` 硬取消，`StreamRequestManager._run_stream()` 的 `CancelledError` 分支把 draft 标记 `cancelled`（真取消）。delegation 等待态（`waiting_children`）的 request 不会被误收尾，等待态取消会自行补收尾并置 `cancelled`。

---

## 11. 错误处理与降级（见 [降级与容错机制详解](降级与容错机制详解.md)）

AgentLoop 内的兜底：
- 非流式返回值兜底（`TaskAgent._consume_llm_result()`）：即使请求 `stream=True` 拿到纯 str 也能模拟 token 推送；拿到非流式 `ChatResult` 走 `TaskAgent._consume_chat_result_structured()`。
- 工具异常兜底：`ToolManager._run_tool()` 把异常吞成失败结果；单轮多调用由 `ResponseParserMixin._execute_planned_call()` 按调用隔离。
- 最终兜底 `except Exception`（`TaskAgent.execute_stream()` → `TaskAgent._fail_task_run()`）：所有 provider 失败 → 任务 `FAILED`，yield `error`，**不重试整轮**。
- 服务端截断兜底：`finish_reason == "length"` 触发一次受限续写，续写用尽仍截断则在 `task.metadata.incomplete_reason="finish_length"` 记明（`TaskAgent._record_integrity_metadata()`）。

---

## 12. normalize_llm_text()

`src/crescent/execution/task_agent.py::normalize_llm_text()`：
```python
_CJK_RANGE = r"[\u3400-\u4dbf\u4e00-\u9fff]"
_CJK_MERGE_RE = re.compile(rf"({_CJK_RANGE})[ \t\u00a0]+({_CJK_RANGE})")
_WS_RE = re.compile(r"[ \t\u00a0]+")
_THINK_SEP_RE = re.compile(r"\s*\|\|\s*")

def normalize_llm_text(text, kind="result"):
    s = _WS_RE.sub(" ", text)              # 1. 合并空格/Tab/NBSP→单空格（换行保留）
    prev = None
    while prev != s:                       # 2. 迭代到收敛，消除相邻 CJK 间空格
        prev = s
        s = _CJK_MERGE_RE.sub(r"\1\2", s)
    if kind == "thinking":
        s = _THINK_SEP_RE.sub("\n", s)     # 3. thinking: || → 换行
    return s
```
三条规则：① `[ \t\u00a0]+`→单空格（换行不受影响）；② 相邻 CJK 间空格删除（需循环，避免非重叠匹配遗漏）；③ `kind=="thinking"` 时 `||`→换行（thinking 文本自身的归一化仍适用）。约束：绝不处理 `<params>` 内 JSON；**（2026-10 修订）** thinking 由 provider 的 `reasoning_content` 承载，**不再回灌后续上下文**（`ContextManager._render_loop_assistant_message()` 明确不回灌历史区，仅持久化供展示/审计），此前「归一化后 thinking 回灌上下文」的说明已不成立。

---

## 13. 已核实缺口汇总

| # | 项 | 证据 |
|---|----|------|
| 1 | ~~`max_loop_iterations: 30` / `loop_timeout_seconds: 300` 死配置~~ | 已修：配置化接线（`src/crescent/bootstrap/parts/execution.py::ExecutionStepsMixin._init_execution_layer()`，见 §3） |
| 2 | ~~真实上限硬编码 29（`loop_guard.py`）~~ | 已修：`max_iterations` 配置化，默认 30（`agent_parts/loop_guard.py::LoopGuardMixin._should_continue()`） |
| 3 | ~~超时完全未实现~~ | 已修：整任务软停 + 单轮 `wait_for`（`task_agent.py::TaskAgent._loop_preflight()`、`_invoke_llm_stream()`、`_consume_structured_stream()`） |
| 4 | ~~`customer_input` 同步 stub，无暂停/恢复~~ | 已修：`CustomerInputManager`（pending/answered/timeout，见 §9） |
| 5 | `wait_for_input.py` 已删除 | 全库无残留（含 `egg-info/SOURCES.txt`）；功能由 `customer_input_manager.py` 承接 |
| 6 | ~~干预（info）被 pop 后丢弃，不入上下文~~ | 已修：`ContextPipeline.assemble(task, interventions=...)` 已打通并由 `ContextManager._build_interventions_message()` 注入尾部消息（见 §7） |
| 7 | ~~全库无 push `force_stop` 的调用点~~ | 已过时：`task_agent.py::TaskAgent._run_loop_iteration()` 在「强停后仍调用工具」时推 `priority="force_stop"`（`session_manager._push_intervention` 仍恒 `"info"`） |
| 8 | ~~子任务 `max_loops` 死参数~~ | 已修：`task.metadata["max_loops"]` 在 `task_agent.py::TaskAgent._run_loop_iteration()` 生效；写入点 `agent_parts/sub_task_executor.py::SubTaskExecutorMixin._build_delegation_sub_task()` |
| 9 | ~~`loop_result is None → break` 死代码~~ | 已过时：`task_agent.py::TaskAgent._run_loop_stream()` 在「工具未开始即取消」时提前返回、不写 `holder["loop_result"]`，主循环据此 break（取消事件已另行 yield）；LLM 调用异常走 `except` 分支 |
| 10 | ~~审批超时 `_pending` 泄漏~~ | 已修：宽限期 `_cleanup_expired()`（`execution/approval_manager.py::ApprovalManager._cleanup_expired()`，见 §8） |
| 11 | ~~`XMLStreamParser` 无单测~~ | 已过时：`tests/test_tool_dialects.py`、`tests/test_answer_finish.py`、`tests/test_delegation_resume.py` 直接构造 `XMLStreamParser`；根目录 `_test_parser*.py` 不存在 |
