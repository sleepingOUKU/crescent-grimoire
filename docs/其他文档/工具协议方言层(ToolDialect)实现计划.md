# 工具协议方言层（ToolDialect）实现计划

> 日期：2026-08-28
> **实施状态（2026-10-17 核对）**：部分实施。
> 已落地：方言包 `src/crescent/core/tool_dialects/`（`base.py::ToolDialect`、`text.py::TextDialect.render_tool_call()`、`xml.py::XMLDialect`、`native.py::NativeDialect`、`registry.py::DialectRegistry.resolve()`）；决议入口 `src/crescent/core/parts/provider_router.py::LLMEngine.get_tool_dialect()`，并在 `src/crescent/capability/context/context_manager.py::ContextManager.prepare()` 写入 `"dialect"` 素材贯穿渲染；解析侧 `src/crescent/execution/agent_parts/response_parser.py::ResponseParserMixin._dialect_candidates()` 走「决议方言 + 注册表兜底链」。
> 未落地：`dsml_dialect.py` / `DSMLDialect` 始终未实现，deepseek-v4 家族改走原生 function calling（2026-11-03 起 `config/tool_dialects.json` 的 `default_dialect` 即为 `native`，原先的 `prefixes` 规则已随默认值一并移除）；`src/crescent/models/context.py::AssembledContext` 未新增 `dialect` 字段；`src/crescent/execution/xml_stream_parser.py` 未抽出 `StreamSegmentParser` / `TextStreamParser` 基类（方言识别内联在 `XMLStreamParser._find_earliest_open_tag()`），`src/crescent/execution/task_agent.py::TaskAgent._execute_loop_stream()` 仍直接构造 `XMLStreamParser`（无 `make_stream_parser()`）。
> 与当年方案的偏差：`ParsedResponse` 数据类与模块级 `resolve_dialect()` 未按计划实现（解析产物为 dict，决议走 `DialectRegistry.resolve()`）；thinking 半边已废弃，改由 provider 的 `reasoning_content` 承载，summary / result 由 `[[NOTE]]` / `[[ANSWER]]` 承载；`capability/context/compressor.py` 已整体删除，压缩与轮次判定现由 `capability/context/pipeline.py::ContextPipeline`、`capability/context/base.py::BaseContextStrategy`、`capability/context/strategies/{task,chat}.py`、`capability/context/rounds.py`、`capability/memory/maintainer.py::MemoryMaintainer` 承担。
> 遗留项统一登记在 [遗留问题清单](../审查与方案/遗留问题清单.md)。
> 配套文档：《工具协议标记体系设计》（全量标记的完整设计，见 docs/其他文档/）
> 范围：执行层 / 上下文组装层 / LLM 路由层
> 约束：**不考虑历史数据兼容**（直接切换，不做迁移与回切）

> **⚠️ 重要修订（2026-10）：thinking 部分已被取代。** 本计划 P2 把 thinking / summary / result 迁入方言标签体系
> （`render_thinking` / `parse_thinking` / `[[THINK]]`），其中 **thinking 半边已废弃**：thinking 不再是 content 内的标签，
> 而像原生 `tool_calls` 一样由 provider 的 **`reasoning_content`** 结构化通道承载（`StreamDelta` / 非流式 `ChatResult`
> 的一个类别）；`[[THINK]]` / `[[/THINK]]` / `<thinking>` 不再被识别，`render_thinking` / `parse_thinking` /
> `thinking_ref` / `thinking_example` 已从方言层删除。**summary / result（`[[NOTE]]` / `[[ANSWER]]`）部分仍然有效。**
> 下文涉及 thinking 的迁移条目（2.2、3.1、4、10 P2 等）为历史计划记录，均按此说明视为过时。

---

## 1. 背景与根因

### 1.1 事故现象（2026-08-28，task `2026082816422137174637`，deepseek-v4-flash-vision-exp）

| 形态 | 表现 | 后果 |
|---|---|---|
| 混合格式 | `<params>{...}</｜｜DSML｜｜parameter>` 混搭闭标签 | `<params>` 正则失配 → 工具以空参执行 → `'path' missing` 空转 5 轮 |
| 纯 DSML | 模型整体切到原生 `<｜｜DSML｜｜invoke>` 格式 | 解析器当纯文本 → 工具调用丢失、循环提前终止、DSML 碎片泄漏给用户 |

### 1.2 根因（DeepSeek 官方确认）

平台自定义 XML 协议（`<tool_call><name><params>`）与 DeepSeek V4 训练期强化的原生格式 **DSML**（`<｜DSML｜tool_calls><｜DSML｜invoke>`）**过于相似**，训练强格式吞噬提示词弱格式。无法通过提示词压制，只能通过协议设计规避。

### 1.3 已否决的替代方案

| 方案 | 否决理由 |
|---|---|
| 切换原生 function calling（`tools` 参数） | 前端需独立解释 `tool_calls` 增量块、长连接/干预/取消机制不兼容、破坏 StableContext append-only 文本布局对 KV Cache 的友好性 |
| 全平台切换 DSML | 其他模型无 DSML 训练先验，反而更差 |
| 提示词强化约束 | 本次事故已证明无效（格式提醒每轮都在，模型依然漂移） |
| 在 `LLMProvider` chat 基类加抽象方法 | 方言是模型家族语义协议，不是传输通道职责；同一家族可能走多个 Provider；解析需脱离 Provider 实例可用 |

---

## 2. 目标方案

### 2.1 核心设计

**统一内部表示 + 可插拔方言**（对齐 DSH「LLM Seam」归一化思路）：

```
内部规范表示（不变）                    方言层（新增）
tool_name / tool_params        ←→     render_instruction()  格式提醒
thinking / summary / result    ←→     render_assistant_turn() 历史 few-shot
                               ←→     parse() / sanitize()  反解归一化
```

- **默认方言 = 新设计的低碰撞文本协议**（`text`）：所有新模型零调研直接可用；
- **特化方言 = 扩展槽**：模型家族有强训练格式时实现一个方言即可，首个特化为 `dsml`（deepseek-v4 家族）；
- **方言在 `ContextManager.build()` 单点决议**，同一方言统一作用于：历史渲染、格式提醒、响应解析三处，杜绝"上下文格式 ≠ 要求格式"的分裂；
- LLM 调用层 / Provider 层保持哑管道，零格式逻辑。

### 2.2 默认文本协议（text 方言）记号设计

**设计原则**（针对"相似性吞噬"反推，业界格式调研见第 9 节附录）：

1. 不用尖括号标签（避开 XML / DSML / ChatML / Anthropic 记号）；
2. 不用 `tool_call` / `invoke` / `parameter` 等厂商高频术语；
3. 哨兵为自造罕见序列，预训练语料与用户正文中几乎不出现；
4. 参数仍为 JSON；行首锚定，便于流式增量解析。

**具体记号**（`[[` 双括号哨兵）：

```
[[TOOL file_read]]
{"path": "core/event_bus.py"}
[[/TOOL]]
```

- `<thinking>` / `<summary>` / `<result>` 三个标签**保留不变**：无碰撞史（DSML 无对应物），第一期只替换工具调用段，爆炸半径最小；**（2026-10 修订：thinking 已迁出标签体系，改由 `reasoning_content` 承载，`<thinking>` 不再识别；summary / result 仍有效）**
- summary 属性（`persist="true"` / `pin_replace="N"`）保持不变。

### 2.3 DSML 方言（deepseek-v4 家族）

序列化按 DSML 规范（与模型训练格式对齐，零摩擦）：

```
<｜DSML｜tool_calls>
<｜DSML｜invoke name="file_read">
<｜DSML｜parameter name="path" string="true">core/event_bus.py</｜DSML｜parameter>
</｜DSML｜invoke>
</｜DSML｜tool_calls>
```

- 参数类型：`str → string="true"`；`dict/list/bool/number → string="false"`，内容用 JSON；
- `thinking / summary / result` 仍用平台标签包裹（DSML 无对应物，不冲突）；**（2026-10 修订：thinking 不再用平台标签，改由 `reasoning_content` 承载；summary / result 仍用标签）**
- 解析需容忍：无外层 `<｜DSML｜tool_calls>` 包裹的裸 `<｜DSML｜invoke>`、属性顺序变化、`string` 属性缺失。

---

## 3. 模块设计

### 3.1 新增 `src/crescent/core/tool_dialects/`

```
tool_dialects/
├── __init__.py        # 导出 ToolDialect / ParsedResponse / registry / resolve
├── base.py            # 抽象基类 + 统一解析产物
├── text_dialect.py    # 默认文本协议（[[TOOL]] 哨兵）
├── dsml_dialect.py    # DSML 特化（序列化 + 解析 + sanitize）
├── xml_dialect.py     # 遗留 XML（仅供解析兜底，不再作为任何模型的输出方言）
└── registry.py        # 注册表 + resolve_dialect(model_name)
```

#### base.py

```python
@dataclass
class ParsedResponse:
    thinking: str = ""
    summary: str = ""
    summary_persist: bool = False
    summary_pin_replace: list[int] | None = None  # 单编号=替换；多编号=批量合并（2026-10-20）
    tool_name: str | None = None
    tool_params: dict = field(default_factory=dict)
    result: str | None = None   # None=非最终回复轮，""=空回复

class ToolDialect(ABC):
    name: str

    @abstractmethod
    def render_instruction(self, mode: Literal["first", "continue"]) -> str: ...

    @abstractmethod
    def render_tool_call(self, tool_name: str, tool_params: dict) -> str: ...

    @abstractmethod
    def parse(self, text: str) -> ParsedResponse | None: ...

    @abstractmethod
    def make_stream_parser(self) -> "StreamSegmentParser": ...

    def sanitize(self, text: str) -> str:
        return text  # 默认无操作
```

说明：
- `thinking/summary/result` 三标签各方言通用，其渲染与解析由基类统一实现（模板方法），方言只负责 `tool_call` 段——三方言共享同一套 thinking/summary/result 正则；**（2026-10 修订：thinking 半边已废弃，不再由方言渲染/解析，改由 provider 的 `reasoning_content` 承载；summary/result 仍由方言提供）**
- `parse()` 返回 `None` 表示"本方言不认识该文本"，供注册表兜底链遍历。

#### registry.py

```python
_DIALECTS: dict[str, ToolDialect] = {
    "text": TextDialect(),   # 默认
    "dsml": DSMLDialect(),
    "xml": XMLDialect(),     # 仅兜底解析用
}

# 家族前缀规则（显式配置优先）
_FAMILY_RULES: list[tuple[str, str]] = [
    ("deepseek-v4", "dsml"),
    ("deepseek-chat", "dsml"),   # deepseek-chat 已指向 v4 系
]

def resolve_dialect(model_name: str, explicit: str | None = None) -> ToolDialect:
    # explicit（配置指定）> 家族前缀 > 默认 text
```

### 3.2 LLMEngine 决议入口

`src/crescent/core/parts/provider_router.py` 新增（与 `get_context_window` / `supports_multimodal` 同构）：

```python
def get_tool_dialect(self, purpose: str = "agent_loop") -> ToolDialect:
    """purpose → 路由表 → 模型名 → 显式配置/家族规则 → 方言对象。"""
```

- 模型条目可选字段 `tool_dialect`（`config/global_config.yaml` 的 `models` 段）显式指定，优先级最高；**（2026-10 核对：该显式字段未落地，决议只读 `config/tool_dialects.json` 的 models / prefixes 规则）**
- 路由失败 / 未配置 → 返回默认 `text` 方言。

### 3.3 AssembledContext 携带方言

`src/crescent/models/context.py`：`AssembledContext` 新增 `dialect: ToolDialect` 字段。
`ContextManager.build()` 开头决议一次，贯穿本次组装与本次响应解析。

---

## 4. 接线点改造清单

| # | 文件 | 改动 |
|---|---|---|
| 1 | `capability/context/context_manager.py` | `prepare()`/`build()` 决议方言；`_build_detail_loop_messages` 的 assistant 渲染改用 `dialect.render_tool_call`（`ContextManager._render_loop_assistant_message()`）；格式提醒改用 `dialect.render_instruction`（原 `_build_tail_message` 现为 `ContextManager._render_format_reminder()`）；`spawn_sub_tasks` few-shot（`ContextManager._build_spawn_sub_tasks_instruction()`）同步方言化 |
| 2 | `execution/agent_parts/response_parser.py` | `_parse_llm_response(response, dialect)` 改为：`dialect.parse()` 主解析 → 失败按注册表顺序兜底（text → dsml → xml）→ 全部失败才落纯文本分支；返回结构契约不变 |
| 3 | `execution/task_agent.py` | `XMLStreamParser()` 改为 `context.dialect.make_stream_parser()`（`TaskAgent._execute_loop_stream()`；未落地，仍直接构造 `XMLStreamParser`）；`_parse_llm_response` 传入 `context.dialect`（`TaskAgent._finalize_llm_response()`） |
| 4 | `execution/xml_stream_parser.py` | 抽出通用基类 `StreamSegmentParser`（feed/finish/事件模型/安全边界算法），现有标签逻辑下沉为 `TextStreamParser` 实现；DSML 流式解析器在 dsml_dialect 中实现（开哨兵 `<｜DSML｜invoke`、闭哨兵 `</｜DSML｜invoke>` / `</｜DSML｜tool_calls>`） |
| 5 | `capability/context/compressor.py`（**该模块已整体删除**，现为 `capability/context/pipeline.py::ContextPipeline`、`capability/context/base.py::BaseContextStrategy`、`capability/context/strategies/{task,chat}.py`、`capability/context/rounds.py`、`capability/memory/maintainer.py::MemoryMaintainer`） | `_is_loop_assistant_message` 判定扩展为三方言标记集合（`<tool_call>`、`[[TOOL`、`<｜DSML｜tool_calls>`；`<result>` 不变）：loop assistant 渲染现为 `ContextManager._render_loop_assistant_message()` |
| 6 | `core/parts/provider_router.py` | 新增 `get_tool_dialect(purpose)` |
| 7 | `models/context.py` | `AssembledContext.dialect` 字段 |
| 8 | `config/global_config.example.yaml` | `models` 段补充 `tool_dialect` 可选字段示例（未落地：现行方言配置真源为 `config/tool_dialects.json`） |

**不改的部分**：`task_agent` 主循环、`_process_tool_call`、工具执行、`AgentLoop` 数据结构、前端事件协议（`segment_open/token/segment_close` + kind 不变）、Provider 基类与各 Provider 实现、`llm_engine.chat` 调用签名。

### 4.1 明确不处理（按用户决策）

- 存量会话历史 / 记忆提取 / 压缩产物中已泄漏的 DSML 与 XML 文本碎片：**不清洗、不迁移**；
- 历史会话回放：loop 为结构化存储、按当轮方言重渲染，天然无迁移需求，无需额外兼容代码。

---

## 5. 实施顺序

| 阶段 | 内容 | 验收 |
|---|---|---|
| P0 | `core/tool_dialects/` 骨架：base + registry + `ParsedResponse` | 单测：注册/解析路由 |
| P1 | `TextDialect` + `TextStreamParser`（含基类抽取），`XMLDialect` 迁移现有正则 | 旧用例基线不回归（解析行为等价验证） |
| P2 | `DSMLDialect`：序列化 + 非流式解析 + 流式解析 + `sanitize` | 用事故日志 3 种真实样本（纯 DSML / 混搭 / 空参）做解析用例 |
| P3 | 接线：`provider_router.get_tool_dialect` → `build()` → 渲染/提醒/解析/流式 | 集成测：ds-v4 路由得 dsml、其他路由得 text |
| P4 | 散落点：`compressor` 判定（模块已删除，现落 `capability/context/pipeline.py::ContextPipeline` / `capability/context/rounds.py`）、`spawn_sub_tasks` few-shot（`ContextManager._build_spawn_sub_tasks_instruction()`）、example 配置（`config/global_config.example.yaml`） | 全量套件绿 |
| P5 | 实测：deepseek-v4-flash 跑文件浏览类任务，确认无 DSML 泄漏、无空参调用 | 日志无 `无 XML 标签，返回纯文本` 误判 |

---

## 6. 测试计划

1. **方言单测**（新增 `tests/test_tool_dialects.py`）：
   - 各方言 `render_tool_call` ↔ `parse` 往返一致；
   - DSML 参数类型映射（`string="true"` vs `string="false"`）；
   - 兜底链：DSML 样本被 text 方言拒绝、被 dsml 方言接住；混搭样本（`<params>…</｜DSML｜parameter>`）经 sanitize 后可解析；
   - `resolve_dialect`：显式配置 > 家族前缀 > 默认。
2. **流式解析器**（新增/扩展）：逐 token 喂入，断言 `segment_open/token/segment_close` 事件序列；哨兵跨 token 分割（半个 `[[TOOL` / 半个 `<｜DSML｜invoke`）不提前发射。
3. **回归**：`test_execution*` / `test_reply_split` / `test_context_pipeline*` / `test_context_rounds*` / `test_sub_agent` 全绿（原 `test_async_compressor*` 随 `compressor.py` 一并删除；默认方言变更后这些用例的期望文本需同步更新为新文本协议）。
4. **端到端**：配置 `agent_loop` 路由到 deepseek-v4-flash，重放"分析当前项目"任务，校验：每轮工具调用成功解析、无空参执行、最终回复无格式碎片。

---

## 7. 风险与对策

| 风险 | 对策 |
|---|---|
| 新文本协议对现有模型的服从性未经规模验证 | 记号简单且行首锚定；格式提醒保留完整示例；P5 实测覆盖主力模型 |
| 流式解析器抽象重构引入事件时序回归 | P1 先做行为等价迁移（旧用例全绿）再叠加新方言 |
| 中途熔断降级切换方言 | 每轮 `build()` 重新决议，整段上下文随方言自洽重建；代价为一次 KV Cache 未命中（异常路径，可接受） |
| 模型偶发输出异方言格式 | 解析兜底链（text → dsml → xml）+ `sanitize`，生成侧严格、解析侧宽容 |
| `[[TOOL]]` 记号与用户正文撞车 | 双括号+全大写+紧邻工具名的组合在自然文本中概率极低；如实测撞车可在 registry 调整记号（单点收敛，无散落） |

---

## 8. 验收标准

1. `agent_loop` 路由到 `deepseek-v4-*`：工具调用 100% 经 DSML 方言解析，无空参执行、无"无工具调用，停止循环"误停；
2. 路由到其他模型：默认文本协议端到端可用，流式前端展示（thinking/工具执行/结果分区）无变化；
3. 新增模型接入零方言成本：只要 `resolve_dialect` 落到默认 `text` 即可运行；
4. 全量测试套件通过，前端无需任何改动。

---

## 9. 附录：业界工具标记格式调研

> 调研时间：2026-08-28。覆盖模型厂商训练格式与主流 Agent 框架的自定义协议，
> 用于校准本计划默认文本协议的哨兵设计（见 2.2 节）。

### 9.1 模型厂商训练期强化格式

| 厂商/模型 | 标记格式 | 参数表达 | 关键特征 |
|---|---|---|---|
| Anthropic Claude | antml 命名空间：function_calls / invoke name / parameter name 三层标签 | 参数子标签 | 前缀 antml: 与冒号命名空间；官方定性为"模型训练时学到的约定格式，非真正 XML 解析"；另有 antml:thinking |
| DeepSeek V4（DSML） | DSML 命名空间：tool_calls / invoke name / parameter name（string 属性） | 属性 + 子内容混排 | 命名空间 DSML + 全角竖线刻意区别于 ASCII XML；string="true/false" 区分字符串与结构化参数，专为解决 JSON 转义/类型解析问题 |
| MiniMax-M2.5 | minimax 命名空间：minimax:tool_call / invoke name / parameter name | 参数子标签内放 JSON 字面量 | 命名空间前缀 minimax:；think 标签承载思考过程 |
| Qwen3 系（chat template 文本模式） | tools 定义区 + tool_call 标签包裹 JSON（name + arguments） | JSON | 通用 XML + JSON 混排；tool_call 术语高频，正是与本平台旧格式撞车最典型的例子 |
| Hermes（Nous） | XML 标签包裹 JSON | JSON | 依赖模型训练格式，框架侧只做包裹约定 |

### 9.2 主流 Agent 框架自定义协议

| 框架 | 标记格式 | 参数表达 | 关键特征 |
|---|---|---|---|
| Cline / RooCode / Kilo | 工具名直接作 XML 标签名，参数为子标签（read_file / path） | XML 子标签纯文本 | 无命名空间；一条消息一个工具；配 thinking 标签；一次一工具、等结果再继续 |
| Aider | 非工具协议而是"编辑格式"：whole / diff（SEARCH-REPLACE 块，<<<<<<< 与 >>>>>>> 分隔）/ udiff / patch | 按模型选择编辑格式 | 核心哲学："不是让一种格式适配所有模型，而是为每种模型选择最佳格式"，可 --edit-format 强制覆盖——本方案方言注册表的直接先例 |
| OpenCode | 无自定义文本标记，经 AI SDK 标准化原生 tool_calls | JSON Schema | 证明 harness 存在"原生通道"与"文本协议"两条路线；本平台因前端流式解释、长连接干预、KV Cache 布局选择文本协议路线 |
| GPT-4.1 官方提示指南 | 推荐清晰分隔符标记（SEARCH/REPLACE 风格或伪 XML），不用行号 | 分隔符块 | 官方背书"低碰撞清晰分隔符"优于复杂嵌套结构 |

### 9.3 调研结论对本计划的印证

1. **厂商训练格式普遍采用"命名空间前缀 + XML 骨架"**（antml: / DSML / minimax:）——
   厂商自己也在刻意与通用 XML 制造差异。这正面印证了"相似导致吞噬"的根因，
   也说明平台旧 XML 协议（无命名空间的通用标签）恰好处于最容易被吞噬的位置。
2. **Cline 式"工具名作标签 + 无命名空间"的朴素 XML** 与本次事故中的平台格式同类，
   其可用性依赖所接模型的指令跟随能力；对强训练格式模型（deepseek-v4）不可行。
   本计划默认方言放弃 XML 骨架，改用双括号行首哨兵，与上表所有格式在语法层面均不同构。
3. **tool_call / invoke / parameter / function 等术语在多家训练格式中高频出现**，
   词汇级碰撞无法完全避免（自然语言也常用），关键是**语法结构级差异**：
   双括号哨兵 + 行首锚定 + JSON 参数独立成行，与任何已知标签式格式都不共享产生式。
4. **Aider 的"每模型最优格式 + 强制覆盖开关"** 是本方案
   "注册表默认方言 + 家族规则 + 配置显式指定"三层决议机制的直接先例，
   该模式已在大规模工程实践中验证可行。
5. **容错解析是生态刚需**：各家公开实现普遍处理闭标签缺失、尾部逗号、
   参数缺失等畸形输出（如 openai2fal 项目的栈式容错解析）。
   本计划的"主方言解析 + 注册表兜底链 + sanitize"属于必备能力而非增强项。
6. **OpenCode 路线对照**：原生 tool_calls 通道在 SDK 层屏蔽了格式差异，
   但代价是流式分块解释、会话状态管理与传输层耦合——与本平台
   "文本流 + 稳定前缀 + 干预/取消"的既有架构冲突，已在 1.3 节记录否决理由。

---

## 9. P1 实施记录（2026-08-28 已完成）

定位澄清（用户确认）：**`text` 哨兵方言即「通用格式」**，是工具协议抽象的
默认实现；特化方言是模型族定制。**配置命中走定制，未命中走通用**，
`DialectRegistry.resolve` 为唯一决议入口。

已落地：
1. `src/crescent/core/tool_dialects/`：base（抽象 + 公共指令骨架）/ text（通用哨兵）/
   xml（仅解析兜底）/ registry（注册 + 家族路由 + 兜底链）
2. `config/tool_dialects.json`：家族路由配置（models 精确 / prefixes 前缀，首中即止）；
   deepseek-v4 → dsml 规则已预埋，dsml 未实现时告警一次并回退通用方言，
   实现 DsmlDialect 并注册后自动生效（预留入口已就位）
   （**2026-10 核对：该预埋规则最终未启用——现行 `config/tool_dialects.json` 把
   `prefixes: ["deepseek-v4"]` 指向 `native`，`DsmlDialect` 始终未实现**）
3. `provider_router.get_tool_dialect(purpose)`：仿 get_context_window 模式，
   按 purpose 路由到的真实模型名决议（统一入口）
4. ContextManager：build() 单点决议并下传；尾部格式提醒、历史 few-shot、
   spawn 示范均按方言渲染（thinking/summary/result 保持 XML 标签，P2 再迁移）
5. response_parser：主解析走决议方言 + 注册表兜底链（text → xml）
6. xml_stream_parser：`[[TOOL 名]]…[[/TOOL]]` 与旧 XML 标签双向识别、互为兜底；
   kind 枚举不变，前端零改动；修复了多锚点滞留判定（开哨兵是模式非固定串，
   需滞留到 `]]` 到齐）
7. 压缩/上下文流水线（原 `capability/context/compressor.py`，该模块已删除；现为 `capability/context/pipeline.py::ContextPipeline` + `capability/context/rounds.py`）：loop 消息识别兼容哨兵格式；task_agent 解析侧同源决议方言（`TaskAgent._resolve_tool_dialect()`）
8. 测试：tests/test_tool_dialects.py（15 用例：决议/往返/流式/端到端）全通过；
   存量回归无新增失败（基线预存在的 12 个失败与本次无关）

---

## 10. P2 实施记录（2026-08-28 已完成）

> **⚠️ 2026-10 修订：本节 thinking 部分已废弃。** thinking 不再由方言标签承载，改由 provider 的
> `reasoning_content` 结构化通道提供，`[[THINK]]` / `<thinking>` 已从方言层移除
> （`render_thinking` / `parse_thinking` 等一并删除）；summary / result（`[[NOTE]]` / `[[ANSWER]]`）仍有效。
> 以下条目中的 thinking 相关内容仅作历史记录。

语义标签迁移：thinking / summary / result 三标签由方言层统一接管，
旧 XML 标签不再作为任何路径的生成目标格式，仅保留解析兜底。

已落地：
1. 方言层扩展（base / text / xml）：
   - 新增 render_thinking / render_summary（persist / pin_replace 属性）/ render_result（**2026-10 修订：`render_thinking` / `parse_thinking` 已删除，thinking 改由 `reasoning_content` 承载**）
   - 新增 parse_thinking / parse_result（容忍闭标记缺失）/ parse_summary（统一属性正则）
   - 指令渲染全方言化：thinking/summary/result 示范行、规则称呼、
     summary 属性规则、可选提示句均由方言方法提供；新增 render_result_hint（#9）
   - text 方言新哨兵：[[THINK]]…[[/THINK]]、[[NOTE 属性]]…[[/NOTE]]、[[ANSWER]]…[[/ANSWER]]（**2026-10 修订：`[[THINK]]` / `[[/THINK]]` 已移除、模型不再输出；`[[NOTE]]` / `[[ANSWER]]` 仍有效**）
2. response_parser：thinking / summary / result 改走「决议方言主解析 + 兜底链」，
   与工具调用共用 _dialect_candidates 候选链；存量 XML 响应经 xml 兜底方言照常解析
3. xml_stream_parser：新增 [[THINK]] / [[NOTE 属性…]] / [[ANSWER]] 开哨兵识别，
   各段闭标记随进入时方言而定；滞留判定泛化为全部闭哨兵真前缀 + 开哨兵模式滞留；
   kind 枚举（thinking/summary/tool_call/result）不变，前端零改动
   （**2026-10 修订：`[[THINK]]` 开哨兵识别已移除；thinking 改经 `feed(token, kind="reasoning")`
   通道产出 thinking 段，kind 枚举与前端仍不变**）
4. ContextManager：few-shot、前序任务收尾结论按方言渲染；
   force_stop 提示内嵌示例改用 render_result_hint（#9 落地）
5. 残留点处置：压缩/上下文流水线（原 `capability/context/compressor.py`，现 `capability/context/pipeline.py::ContextPipeline` / `capability/context/rounds.py`）截断/识别判定兼容 [[THINK]] / [[ANSWER]]（`[[THINK]]` 后已移除）；
   recall_tools 回放展示按方言渲染；task_agent 超时干预提示按方言称呼最终回复标记；
   相关注释/docstring 同步
6. 测试：test_tool_dialects.py 扩充至 27 用例（语义哨兵往返/属性/指令方言化/
   流式事件/端到端兜底）；test_capability 旧格式断言更新为哨兵格式；
   全量回归相对基线零新增失败（test_long_task_execution 的存量 XML mock 响应
   经 xml 兜底链照常解析，验证了兜底设计）
7. 不在本期范围：#5/#6（工具结果回传 [[RESULT]] 哨兵化）、dsml 方言实现（入口已预埋）
