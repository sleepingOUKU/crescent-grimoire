# MCP 工具接入方案（稳定前缀解耦与元工具对）

> **实施状态（2026-10-17 核对）**：已实施。
> 元工具方案全量落地并逐项核实：`src/crescent/capability/tool/builtins/mcp_tools.py` 的
> `MCPServersTool` / `MCPToolsTool` / `MCPCallTool` 三个 `is_core=True` builtin 常驻 tools 段；
> MCP 适配器由 `src/crescent/capability/tool/tool_filter.py::ToolFilter._is_disclosable()`
> （`source != MCP_TOOL_SOURCE`）挡在所有 LLM 可见集合之外；热更新走
> `src/crescent/capability/tool/tool_registry.py::ToolRegistry.unregister_by_source()`，
> 不再按 `mcp_` 前缀删，元工具不会被误删。
> §12 记录的调整项同样在位：清单压成「调用类型 + 调用参数」紧凑签名
> （`mcp_tools.py::_render_method()` / `_describe_type()`，上限 `_MAX_LIST_CHARS = 6000`）；
> 黑名单在元工具内显式拒绝（`mcp_tools.py::_workspace_blocked_names()`）；
> 渠道门控补查（`mcp_tools.py::MCPCallTool.execute()` → `ToolManager.get_channel_unsupported_names()`）；
> 失败自愈三件套（`src/crescent/capability/extension/mcp_client.py::MCPClient._recover_server()`
> 与 `_refresh_server_tools()`：冷却 30s / 10s、`-32000` 重连而 `-32001` 不重连、
> 工具集变化回调接 `sync_mcp_tools`），测试见 `tests/test_mcp_meta_tools.py`、
> `tests/test_mcp_api.py`、`tests/test_mcp_recovery.py`。
> 与当年方案的偏差正是 §3 / §6 / §8 已标注「原设计记录」的部分：无 `integration_mode` 开关
> （全库无该键，配置真源只认 `config/global_config.yaml` 的 `mcp:` 段，仅 `enabled` + `servers`）、
> 未复用 `get_intent_tools` 意图匹配、未做平台侧 schema 校验、未按 P0–P3 分期一次到位；
> §4 表格「mcp_call 内查 `get_denied_tool_names`」实际由 `MCPCallTool.execute()` 重入
> `src/crescent/capability/tool/tool_manager.py::ToolManager.execute()` →
> `permission_guard.is_tool_allowed()` 完成（结论「权限门控保留」成立，机制不同）。
> 未做的是 §11 的三个增强决策点：D4 NOTE 池沉淀、D6 服务端
> `notifications/tools/list_changed` 订阅、D7 清单指纹一致性校验
> （`mcp_client.py::MCPClient._tools_signature()` 只用于自愈时比对，`mcp_tools` 结果不带指纹）；
> D5 的工作区级 server 可见性仍待决 —— 三个元工具未声明 `capability_tags`，实测 `local`
> 级别可见工具 16 个、`approve` / `full` 38 个且均不含元工具，IM 渠道（固定 `channel` 工作区）
> 当前无法使用 MCP。
> 遗留项统一登记在 [遗留问题清单](../审查与方案/遗留问题清单.md)。

> 定位：在 native 工具调用为主的前提下，解决 MCP 工具集合**运行期变化**与 API `tools` 段
> KV Cache 稳定前缀的冲突。本文是**方案设计与决策记录**。
>
> **状态（2026-09-29 更新）：方案 A（全量直接注入）已否决，采用方案 B 并已实施**（见 §12 实施记录）。
> 现状：MCP 工具一律不进入 LLM 可见集合，MCP 能力由三个常驻 core 元工具
> （`mcp_servers` / `mcp_tools` / `mcp_call`）承载；无 A/B 配置开关（全量切换，不保留回退路径）。
>
> 关联文档：《原生工具调用方言（Native ToolDialect）设计大纲》§4.6（tools 段字节稳定不变量
> 与实测数据）、`docs/设计文档/能力层_技能工具与插件.md` §2A.5.1（披露策略）、
> `docs/实现细节/工具调用拦截机制现状全景.md`（治理机制全景）、
> `docs/实现细节/工具调用裁剪机制详解.md`（裁剪与循环守卫）。

---

## 1. 背景与问题

### 1.1 起点：方案 A——全量直接注入（已否决）

native 方言下 `_resolve_tool_defs`（`context_manager.py::_resolve_tool_defs()`）**不做渐进式披露**，一次性下发
本工作区全部可见工具（注册表全量 − `blocked_tool_names` − 渠道不支持集）。方案 A 即在此之上
让 MCP 工具经 `sync_mcp_tools`（`mcp_bridge.py`）包装为 `MCPToolAdapter`
（`mcp_{server}_{tool}` 前缀、`category="mcp"`、`is_core=False`）注册进注册表后，与 builtin
工具同池下发。**该做法已否决**，理由见 §1.3 与 §2。

作为对照，text 方言保留了渐进式披露（稳定层 core + skill `required_tools`；动态层滑窗 +
`get_intent_tools` 意图匹配，上限 `DYNAMIC_TOOL_MAX_COUNT = 3`，
`tool_assembler.py`、`context_manager.py`）——该机制**仅存在于文本方言路径**。

### 1.2 不变量：tools 段字节稳定

provider 把 API `tools` 渲染在 prompt **最前部**，tools 段位于 KV Cache 前缀链头部。
逐轮增减实测命中率 **87.6% → 16.3%**，命中量冻结在 3712~4224 token（≈ system + 稳定工具边界，
Native 设计大纲 §4.6）。因此 native 刻意选择「按名称排序、同一工作区内**跨轮/跨任务**字节一致」
——tools + system + 跨任务延续的会话历史构成一条连续可缓存前缀，断点越靠前杀伤越大。

**推论：任何让 tools 段内容按需变化的方案都不可行。** 由此否决两条中间路线：

| 已否决方案 | 否决理由 |
|---|---|
| 任务级冻结子集（native 版渐进式披露：任务开始时选一次、任务内冻结） | 违反**跨任务**字节一致：长会话跨任务边界时 tools 段变化 → 从头部断裂，携带过来的全部会话历史 cache miss；任务边界在长会话中是高频事件 |
| tool search 命中后物化进 tools 参数（Anthropic `defer_loading` 同型） | 每次物化即一次头部断裂，与动态层每轮变化同性质 |

### 1.3 否决方案 A 的理由：MCP 是唯一运行期可变的工具来源

builtin 工具集合只在发版时变化，天然满足字节稳定；**MCP 工具则随常规运维操作随时变化**：
启用/停用服务器（`PUT /api/mcp/enabled`、`POST /api/mcp/servers/{name}/enabled`）、
新增/删除服务器（`POST /api/mcp/servers`、`DELETE /api/mcp/servers/{name}`）、
重连后工具集刷新（`POST /api/mcp/reload`、`/servers/{name}/reconnect`）——**每一次都会改写
tools 段**（`sync_mcp_tools` 注销重建适配器 → `get_visible_tool_names()` 变化 → 序列化字节变化）。

由于 tools 段位于 prompt 最前部（§1.2），这不是"多付一点保底成本"，而是**结构性缺陷**：

- **断裂代价与会话长度成正比，与 MCP 规模无关**。tools 段一变，其后的 system 与全部会话历史
  一并 cache miss——代价是断裂时刻的上下文总长，长会话尤其昂贵。MCP 服务器只是配了几个，
  并不代表代价小；
- **断裂触发点是常规操作，不是异常**。启停/增删服务器是配置期的日常动作，且会让**所有**
  进行中会话的 tools 段同时失效一次；
- **tools 段体积随 MCP 规模线性增长，而其中绝大多数 schema 长期用不上**。这些 schema 常态化
  占用稳定前缀，并在每次冷启动/缓存 TTL 过期时按全价重付（实测：1 个中等规模服务器
  ≈1386 token，见 §12.1），换来的只是"模型直接看到一切"这一点便利。

> 唯一的例外是"重连后工具集完全未变"——此时新列表与旧列表字节相同，不会断裂。但只要服务器
> 的工具集合、描述或 schema 有任何一处变化，就会断裂。

**结论：不设"监测 tools 占比再决定"的过渡期**。既然任一 MCP 配置操作都会造成一次头部断裂，
方案 A 在"MCP 可运维"这个前提下就不成立，无需等待规模增长触发。MCP 必须整体退出 tools 段，
与披露层解耦（方案 B）。

## 2. 决策：方案 A 已否决，采用方案 B

| | 方案 A：全量直接注入（**已否决**） | 方案 B：元工具（采用并已实施） |
|---|---|---|
| tools 段组成 | builtin + 全部 MCP 工具 | builtin + `mcp_servers` + `mcp_tools` + `mcp_call` |
| 与 MCP 规模关系 | 线性增长 | O(1)，与 MCP 彻底解耦 |
| 对 MCP 启停/增删的反应 | **每次操作都断裂整个前缀**（system + 全部会话历史 cache miss） | 零影响；变更只体现在下一次查询结果里 |
| 可靠性 | 模型直接看到一切 | 模型驱动查询，多一跳 |
| token 成本 | schema 常态化占用稳定前缀，冷启动/TTL 过期按全价重付 | 三个元工具固定成本（实测 +566 token），查询结果进消息历史、随压缩回收 |

**A 的否决理由（一句话）**：MCP 的启用/停用、新增/删除、重连刷新都是常规操作，而每一次都会
改写位于 prompt 最前部的 tools 段，使该会话此前的 system 与全部历史缓存失效——断裂代价随
**会话长度**增长，与 MCP 规模无关，因此无法用"工具少时先忍着"来缓解。

由此一并否决方案 A 的两个变体：

| 变体 | 否决理由 |
|---|---|
| 混合模式：少量常用 MCP 工具直插 tools 段，其余走元工具 | 与 A 同因——被直插的那部分仍随启停/重连断裂，只是把断裂面缩小了一点，没有消除 |
| 按工作区配置 MCP 可见性、但仍在 tools 段体现差异 | 工作区差异化本身是对的，但差异**不能在 tools 段体现**：同一工作区内 MCP 集合一旦运行期变化就会断裂（工作区可见性差异应落在元工具的查询结果里，见 §11 D5） |

## 3. 方案 B 总体设计

> 以下 §3～§4 为**原始设计记录**（元工具名 `mcp_discover`/`mcp_call`、arg 校验等假设）。
> 实际实施已按 §12 调整：元工具为 `mcp_servers` / `mcp_tools` / `mcp_call` 三个，
> 未复用 `get_intent_tools`，未做平台侧 schema 校验。两处冲突时**以 §12 为准**。
> （§5 的成本对比已按"A 否决"的新结论重写。）

### 3.1 数据流

```
注册表（事实来源，不变）
  ├─ builtin 工具 ─────────────────┐
  ├─ MCPToolAdapter（仍注册、仍可执行）├─→ API tools 参数 = builtin 全量 + mcp_discover + mcp_call
  └─ mcp_discover / mcp_call ──────┘    （按名称排序，字节稳定，与 MCP 规模解耦）

MCP 工具 schema 不再进入 tools 参数，改由 mcp_discover 按需在消息历史中提供。
mcp_call 执行时解析目标 → 以 mcp_{server}_{tool} 走注册表既有执行路径。
```

关键原则：**注册表与 `MCPToolAdapter` 仍是事实来源，变化的只是「广告方式」**。MCP 工具照常注册、
照常可执行、照常被 `sync_mcp_tools` 随重连刷新；方案 B 只改「哪些工具出现在 API tools 参数里」。

### 3.2 `mcp_discover`（只读发现）

单具名只读工具，`action` 三态：

- `list_servers`：已启用服务器清单（名称/传输/连接状态/工具数）；
- `search_tools(query)`：按相关性返回工具 schema（名称/所属服务器/description/param_schema）。
  **后端复用 `get_intent_tools`（`tool_manager.py::get_intent_tools()`）的意图匹配器**——text 方言动态层机制
  整体移入元工具内部，不浪费；
- `describe_tool(server, tool)`：单个工具完整 schema。

行为约束：

- 停用服务器（`servers.{name}.enabled=false`）与未连接成功的服务器不出现在结果中（与
  `GET /api/mcp/status` 同源判定）；
- 目标工具被工作区黑名单/渠道门控屏蔽时，结果中标注「在此工作区不可用」而非静默隐藏；
- **单次结果 token 上限**（建议 2k），超出时返回截断集合并提示收窄 `query`——防止一次全量枚举
  把消息历史撑爆。

### 3.3 `mcp_call`（通用调用）

形态：`mcp_call(server, tool, args)`。执行流程：

1. 解析目标名为 `mcp_{server}_{tool}`，校验已注册且已启用；
2. **平台侧 schema 校验**：对照注册表中该工具的 `param_schema` 校验 `args` 后回灌错误。
   与现状一致——native 验证阶段未启用 `strict:true`，参数本就由平台侧校验
   （Native 设计大纲 §8），provider 侧校验并非现有依赖；
3. 治理检查（§4）；
4. 调用注册表该工具的 `execute()`（即 `MCPToolAdapter.execute` → `mcp_client.call_tool`），
   工具结果、审批、事件流与直接调用完全一致。

未知工具/参数不合法/被门控拒绝均返回结构化错误文本，模型自纠（与现有工具错误处理同路径）。

## 4. 治理映射

治理机制分两类：**广告时**（决定进不进 tools 参数）与**执行时**（决定能不能执行）。
方案 B 只影响前者，后者原样保留。

| 机制 | 现状 | 方案 B 下 |
|---|---|---|
| 权限级别（computer_access） | 广告时剔除 + 执行时兜底 | **保留**：mcp_call 内按 `mcp_{server}_{tool}` 查 `get_denied_tool_names` |
| 审批链 / 确认门控（requires_confirmation） | 执行时 | **保留**（执行路径不变） |
| 写类硬上限 / 循环守卫 | 执行时 | **保留**（执行路径不变） |
| 裁剪 `_plan_tool_calls`（数量上限/spawn 独占） | 规划期，按调用计数 | **保留**（mcp_call 就是普通具名工具） |
| 工作区黑名单 `tool_bindings` | 广告时隐藏 + 执行时参考 | 退化为**执行时拒绝**：mcp_call 查 `blocked_tool_names`，discover 结果标注 |
| 渠道门控 `supported_channels` | 广告时剔除（`tool_manager.py::ToolManager.format_dynamic_tools_for_prompt()`） | mcp_call / discover 内补查 |
| Skill `required_tools` 引用 MCP 工具名 | 稳定层精准注入 | **失效**：技能无法再把 MCP 工具钉进稳定层 → 见决策点 D2 |
| Skill `required_tools` 引用 `mcp_call` | — | 可用：元工具可被技能声明为依赖 |

## 5. 上下文与缓存影响

- **tools 段**：builtin（仅发版时变）+ 三个元工具 → 跨轮/跨任务字节一致不变量保持，且与 MCP
  任何运行期操作（启停/重连/增删服务器）完全解耦；元工具的 schema 与 MCP 规模无关；
- **查询结果**：以工具结果消息进历史，随上下文压缩回收；同一服务器的后续调用无需重复查询，
  同一任务内重复查询属浪费，可在 NOTE 池沉淀一次（复用现有池化机制，见决策点 D4）；
- **成本对比（修正）**：原设计认为"工具少而常用时 A 更省、工具多而稀疏时 B 更省"，该对比只算了
  **稳态 token**，漏掉了真正决定性的那一项——**断裂代价**。按完整账算：
  - A 的成本 = 稳态时 schema 在稳定前缀内被摊薄的部分（很小）**+ 每次 MCP 配置操作造成的一次
    整段断裂**：代价 ≈ 断裂时刻的上下文总长 × 变更次数（与 MCP 规模无关，随会话长度增长）；
  - B 的成本 = 三个元工具的固定成本（实测 +566 token，见 §12.1）**+ 每次查询结果进历史**
    （按需发生，且随后被缓存/压缩回收）。
  只要 MCP 会被运维（这是常态），A 的断裂项就压过它的稳态优势——**不存在"工具少时用 A 更划算"
  的区间**。A 的否决依据是断裂项，不是稳态 token 大小。

## 6. 配置

> 实施调整：**未引入 `integration_mode` 开关**——方案 A 已否决，故不保留 `direct` 回退路径，
> 全量走方案 B（元工具）。以下为原设计记录，仅存档。

```jsonc
// config/global_config.yaml → mcp（原设计写在当时的 global_config.json，现唯一配置真源为 yaml）
{ "integration_mode": "direct" }   // "direct"（原设想默认，方案 A，已否决）| "meta_tools"（方案 B）
```

- ~~默认 `direct`；`meta_tools` 由 §2 判据触发后切换~~（原设计的过渡方案，已随 A 否决作废）；
- 生效路径：~~mode 决定 `_resolve_tool_defs` 的可见集过滤~~ → 现由 `ToolFilter._is_disclosable`
  统一按 `source != "mcp"` 剔除，无需 mode；热应用仍复用 `POST /api/mcp/reload`（刷新适配器）；
- ~~能力页 MCP 面板展示当前模式~~（无模式可展示）。

## 7. 前端与事件协议

- `mcp_call` 是普通具名工具：`tool_start` / `tool_end` / chip 事件照常，**前端零改动**；
- 实测行为：一次 MCP 调用会产生**两次**事件对——外层 `mcp_call`（统一入口）+ 内层真实目标工具
  （`mcp_{server}_{tool}`，因为执行重入 `ToolManager.execute` 以复用治理链）。若视觉上想只保留
  一个，可改为只发内层或给外层加副标题（事件 payload 已含 args，无需新事件）；
- 工具测试页仍读注册表，MCP 工具可直接测试，不受披露策略影响。

## 8. 分期实施

> 实际实施方式见 §12——**未按下面的分期做**（无开关、无灰度、一次到位），因为 A 已否决、
> 不存在"先 A 后 B"的过渡期。以下为原设计记录。

| 阶段 | 内容 | 交付判据 |
|---|---|---|
| P0 | `integration_mode` 配置 + `_resolve_tool_defs` 可见集过滤 + 元工具注册（仅 meta_tools 模式） | 单测：模式下 tools 参数不含 `mcp_*`；含元工具；字节稳定 |
| P1 | mcp_call 执行路径 + 平台侧 schema 校验 + 治理补齐（§4 三项补查） | 端到端：mock MCP 服务器上 query→call 成功；黑名单/权限拒绝生效 |
| P2 | mcp_tools 查询后端 + 结果体积上限 | 方法枚举完整；超限退化并给出单查入口 |
| P3 | 前端模式展示 + 真模型灰度 | 真实任务通过率可接受 |

## 9. 风险与对策

| 风险 | 对策 |
|---|---|
| 模型不知道该先查服务器/方法（冷启动） | 三个元工具的 `description` 内固定描述用法（现不查即用最坏结果是报错自纠） |
| 多一跳浪费循环 | 查询结果驻留上下文，同服务器后续调用无需再查；工具错误回灌自纠 |
| mcp_call 被用于绕过黑名单 | 执行时强制查工作区黑名单（现已实施）与停用状态，拒绝并回灌原因（不可降级为警告） |
| 查询结果体积失控 | 单次结果字符上限 + 超长退化「仅名称」+ `method` 单方法路径兜底 |
| 存量技能 `required_tools` 引用 MCP 工具名 | 见 §12 的 D2 处理：新技能不再选中 MCP 工具名；存量依赖变为不生效，需人工改 `mcp_call` |
| ~~A/B 切换瞬间会话工具段变化~~ | 已随 A 否决作废（无 A/B 切换） |
| 命名冲突 | `mcp_` 前缀命名空间与元工具**同前缀共存**；注销按 `source="mcp"` 而非前缀（见 §12「注销判据」行） |

## 10. 测试计划

> 实际测试落点见 §12 末（`tests/test_mcp_meta_tools.py` 等）。以下为原设计记录。

- 单测：tools 参数内容/排序/字节一致（含"注册 MCP 工具后字节不变"）；mcp_call 解析、校验、
  拒绝矩阵（未知/停用/黑名单/渠道不支持/权限级别）；mcp_tools 枚举与体积上限；
- 端到端：mock MCP 服务器，覆盖 query→call 成功链路、工具结果事件配对、
  启停切换后查询结果同步变化、治理链对 mcp_call 内部目标工具的拦截；
- 缓存验证：同会话跨任务 tools 段字节一致断言（复用 Native 大纲 P3 的断言思路，已实现）；
- 回归：现有测试套件全绿（A 否决后无 `direct` 模式需要单独回归）。

## 11. 待确认决策点

- **D1 `mcp_call` 的 args 载体**：`args: {type: "object"}`（自由 object，无双重编码失败模式，
  provider 侧本就不校验内层）vs JSON 字符串（个别模型对自由 object 生成质量差时兜底）。
  **已决**（见 §12）：自由 object `{"type":"object","additionalProperties":true}`，并容忍模型
  二次编码成 JSON 字符串（解析失败才报错）；不做平台侧 schema 校验。
- **D2 存量技能 `required_tools` 引用 MCP 工具名的迁移**：自动改写为依赖 `mcp_call`，还是
  保留为 direct 模式专属语义（meta_tools 模式下降级为提示文案）？
  **已决**（见 §12）：不自动改写；新技能草稿的候选工具改为披露集合，存量依赖变为不生效。
- **D3 混合模式**（用户手动指定少量常用 MCP 工具直插 tools 参数、其余走元工具）：**已随 A 一并
  否决**（见 §2）——被直插的部分仍随启停/重连断裂，只是缩小断裂面而非消除；"discover 一跳过重"
  应通过元工具内部优化（结果驻留上下文、按 server 枚举）解决，不能靠退回 tools 段。
- **D4 discover 结果是否接入 NOTE 池沉淀**，避免同任务内重复发现（复用池化机制）。
- **D5 MCP 是否按工作区限制（server 级）**：现状 MCP **已**受工作区间接限制——MCP 工具与三个
  元工具都没有 `capability_tags`，按"空标签工具仅在 capabilities 含 `*` 时可用"的规则，
  `local` 级别下完全不可达（实测 `local` 可见工具 16 个、不含元工具；`approve`/`full` 为 38 个）。
  由此产生两个不符合直觉的结果：
  - IM 渠道会话固定落在 `channel` 系统工作区（`permission_level` 默认 `local`，且系统工作区
    不可编辑），**当前没有任何配置能在 IM 渠道打开 MCP**；IM 渠道遇 `approve` 还会降级为 `local`；
  - `general` 工作区写死 `full`，**MCP 必然全开**，无法只放行其中几个服务器（`tool_bindings`
    逐个列 `mcp_{server}_{tool}` 的办法不成立：工具名随重连变化）。
  待决：是否把 server 级可见性做成一等工作区配置（建议 `mcp_bindings: list[str] | None`，
  三态：`null` 不限制 / `[]` 全禁 / 列表白名单），判定统一收口在三个元工具内（不进 tools 段，
  故零缓存代价）；以及 `channel` 工作区是否解除"永久无 MCP"的焊死状态。
  **注意两条轴取交集**：只加白名单而不动 `permission_level`，在 `local` 工作区（含 IM 渠道）
  上仍然一个 MCP 都用不了。
- **D6 订阅服务端工具变更通知**：`notifications/tools/list_changed`（`ClientSession` 的
  `notification_bindings`，或新协议 SEP-2575 的 `subscriptions/listen` 流）→ 重新发现 +
  `sync_mcp_tools`。价值：方法新增/删除能实时反映到 `mcp_tools`（不必等下一次调用失败才自愈）。
  局限：`tools.listChanged` 是服务端可选能力，不发则无效；**修不了会话历史里的旧清单**。
  已实施的 D6 替代方案是"失败自愈"（§12.2），覆盖不依赖服务端配合的场景。
- **D7 清单指纹/发现时间**：`mcp_tools` 结果带发现时间或工具集指纹，`mcp_call` 携带同一指纹
  做一致性校验——这是唯一能把"上下文里的旧清单"变成**可检测错误**的办法（本地即可拒绝并提示重查，
  而不必等远端报错）。代价：参数多一个字段、每次发现要生成指纹（指纹函数已存在：
  `MCPClient._tools_signature`）。

---

## 12. 实施记录（2026-09-29）

**已实施：方案 A 否决，全量切换方案 B**（无 `integration_mode` 开关，`direct` 路径已移除，
不保留回退路径——理由是任一 MCP 配置操作都会造成头部断裂，见 §1.3）。实施中对本文
原设计做了以下调整，**以本节为准**：

| 项 | 原设计 | 实施 |
|---|---|---|
| 元工具数量 | 2 个：`mcp_discover`（action 三态）+ `mcp_call` | **3 个 core 工具**：`mcp_servers`（服务器清单）、`mcp_tools(server, method=)`（方法清单）、`mcp_call(call_type, args)` |
| 命名 | `mcp_discover` / `mcp_call` | `mcp_servers` / `mcp_tools` / `mcp_call`（三者同为 `is_core=True` 的 builtin） |
| 注销判据 | 未涉及 | **必须从 `mcp_` 前缀改为按 `source="mcp"`**：§9 所谓「`mcp_` 前缀已隔离命名空间」是错的，`sync_mcp_tools` 按前缀删会把同前缀的元工具一起删掉（每次 reload/启停均触发）。见 `ToolRegistry.unregister_by_source` |
| 查询结果形态 | `search_tools` 返回工具 schema | 返回「**调用类型 + 调用参数**」两字段条目；调用类型为适配器全名，`mcp_call` 精确查表路由（不做前缀解析，规避下划线歧义） |
| 检索后端 | 复用 `get_intent_tools` 意图匹配器 | **未复用**：该匹配器对 MCP 工具无效（MCP 的 keywords 仅 `["mcp", server, tool]`，靠 keyword 子串命中，自然语言 query 得分恒为 0）。改为「按 server 枚举全部方法」为主路径，`method` 参数查单方法 |
| 结果粒度 | 建议单次 ≤2k token | 压成**紧凑签名**（参数名/类型/必填/enum），单次 ≤6000 字符；超长退化为「仅名称」清单 |
| args 校验 | 「与现状一致——参数本就由平台侧校验」 | **该前提不成立**：仓库内无任何 JSON Schema 校验。首期不做平台侧校验，由远端 MCP server 校验并经 `[MCP Error]` 回灌（与实施前行为一致） |
| 工作区黑名单 | 「广告时隐藏 + 执行时参考」 | 执行层其实**没有**黑名单兜底，MCP 退出披露层后仅剩 `mcp_call` 一条入口，故在元工具内显式拒绝（不可降级为警告） |
| 渠道门控 | 执行时补查 | 已补查（MCP 适配器默认为 `["all"]`，属前向兼容） |
| 停用检测 | 未细化 | `MCPClient` 保留「最后已知 schema」（停用/断开不清理，仅从配置移除时清理），用于把「服务器已停用」与「未知调用类型」区分开 |
| D4 NOTE 池 | 待定 | 未实施——查询结果本身留在消息历史，同一服务器后续调用无需重查，随上下文压缩自然回收 |
| D2 技能 `required_tools` 引用 MCP 工具名 | 自动改写 / 降级为提示 | 不做自动改写：技能草稿生成的候选工具改为**披露集合**（`get_visible_tool_names()`），新技能不会再选中 MCP 工具名，此类需求应声明 `mcp_call`；启用校验仍按注册表全量，存量技能不会被拒绝启用（其 MCP 依赖变为不生效，需人工改为 `mcp_call`） |
| 前端 | 可选副标题增强 | 零改动；`mcp_call` 与真实目标工具各产生一次 `tool_start`/`tool_end`（外层为统一入口，内层为实际调用） |

**遗留与待观察**：
- 双层 chip 事件（`mcp_call` + 目标工具）是否符合预期，可按需改为只发内层或给外层加副标题；
- 冷启动引导目前只靠三个元工具的 `description`（未改 system prompt 组装），真实模型下按需追加文案；
- 大服务器（方法数 > 约 40）需靠 `method` 参数逐个查，未做分页。

**测试**：`tests/test_mcp_meta_tools.py`（元工具行为、披露边界、tools 段对 MCP 增删不变、
经真实 ToolManager 的重入路由）；`tests/test_mcp_api.py`（按来源注销不误删元工具、启动注入）。

### 12.1 实测：tools 段前后对比

测量方式：真实 `ToolManager` + 内置注册表，`estimate_tokens(str(get_schemas(...)))`
（与 `token_breakdown.tools` 同口径）。MCP 侧用合成服务器（12 个工具、每工具 3 个参数、
约 100 字符英文描述、无 `title`）——即一个中等规模服务器的量级。

| 组成 | token |
|---|---|
| 常规 builtin 35 个 | 6837 |
| **+ 3 个 MCP 元工具（方案 B 的固定成本）** | **7403（+566，+8.3%）** |
| 1 个 MCP 服务器 / 12 个工具 | 1386（约 115/工具） |

- **方案 A**：tools 段 = 6837 + 1386 = 8223，且每增加一个同级服务器再加约 1386；
- **方案 B**：tools 段恒为 7403；实测在注册表中已有上述 12 个 MCP 工具的情况下，
  `get_visible_tool_names()` → `get_schemas()` 的序列化字节与无 MCP 时**完全相同**
  （sha256 一致），即 tools 段对 MCP 增删/启停/重连零变化。
- 元工具的固定成本（566 token）与 MCP 数量无关；单服务器 schema 体量约为其中的 2.4 倍，
  服务器越多差距越大。
- 附注：pydantic 风格 schema 带 `title` 字段时同一组 12 个工具为 1639 token（+18%），
  这是后续可选的**schema 瘦身**收益（剥 `title`/`$schema`/`$defs` 冗余键），A/B 两种模式下都适用。

### 12.2 MCP 端方法变更的感知与自愈

元工具方案把工具清单缓存到两处：客户端 `_tools`（供 `mcp_tools` 渲染）与会话历史里的
查询结果。前者只在**连接建立**与**显式 reload/reconnect** 时刷新；后者按设计不再重查。
因此 MCP 端方法更新在实施前是**完全不可感知**的，三种情形危害递增：

1. 方法新增 → 静默缺失（`mcp_tools` 读本地清单，模型永远看不到新方法）；
2. 方法删除/改名 → 清单仍列出旧方法，模型照调，远端报错（原因文案是"调用失败"而非"清单过期"）；
3. 参数 schema 变化（名字不变） → 最隐蔽，可能"兼容地"按旧语义静默执行。

已实施两项不依赖服务端配合的自愈（`tests/test_mcp_recovery.py`）：

- **自动重连**（传输层）：`call_tool` 按**错误码**分类失败——`-32000`（连接关闭，dispatcher
  唤醒挂起请求用的码）与其它非 `MCPError` 异常属传输层 → 重连（含重新发现）后重试一次；
  重连后仍失败则给出明确原因与下一步。`MCPError` 的文档语义包含 "error response / read timeout /
  connection closed"，**不能按异常类型分类**（`-32001` 读超时与本地 wait_for 超时同策略：不重连，
  避免慢工具触发重连风暴）。工具层（`mcp_tools`/`mcp_call`）在"未连接"分支也会先
  `try_reconnect` 再拒绝，否则一次连接失败会让该服务器直到人工重连前都不可用。
- **清单自愈**（业务层）：服务端返回业务错误时**原地重新 `tools/list`**（不重连），
  比对工具集指纹：清单确实变了 → 同步注册表并让模型重查最新「调用类型/调用参数」；
  没变 → 原样回灌（属参数问题，不误导模型重查）。
- **限频**：重连与清单刷新各自带冷却（30s / 10s）。重连冷却的记账依据是**最近一次传输层失败
  的时刻**、而非"上次重连是否成功"——对"能连上但每次调用都断"的 flaky 服务器（尤其 stdio
  子进程），只看重连结果会退化成**每次调用都重起一次进程**。显式 `connect_server`/`reload`
  会清空冷却（用户操作不被自动退避挡住）。
- **注册表同步**：自愈路径由 `MCPClient` 通过"工具集变化回调"（bootstrap 接到
  `sync_mcp_tools`）完成——否则会出现「`mcp_tools` 列出了新方法，`mcp_call` 却说未注册」的死结。
- **顺带修复**：`call_tool` 的**所有**失败分支统一带 `[MCP Error]` 前缀。此前超时/未连接/未知方法
  走 `Error:` 前缀，而 `MCPToolAdapter` 只认 `[MCP Error]` → 这些失败被上报成 `success=True`
  （前端显示成功、循环守卫的失败风暴也数不到）。

**仍未做**：服务端 `notifications/tools/list_changed` 订阅（`ClientSession` 的
`notification_bindings` 或新协议的 `subscriptions/listen` 可接；属可选能力，服务端不发则无效，
且**修不了已留在会话历史里的旧清单**）；`mcp_tools` 结果携带发现时间/指纹做调用一致性校验；
`mcp_tools` 的按需 TTL 刷新。这三项见 §11 D6/D7。
