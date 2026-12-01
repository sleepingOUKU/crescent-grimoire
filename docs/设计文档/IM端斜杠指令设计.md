# IM 端斜杠指令设计

> 状态：P0/P1 已实现（2026-09-28）；P2（`/model` `/mcp` `/context` `/last`）待按需实现。
> 内置指令已由 Web 验证期的 5 个扩展为 11 个（`src/crescent/core/slash_builtin.py::register_builtin_commands()`），
> 本文记录 IM（QQ/微信）日常使用场景的指令集设计：现状处置、新增指令、与自然语言意图的分工边界、机制配套与落地顺序。
>
> 前置文档：`路由与会话管理.md` §4（斜杠指令系统架构）、`其他文档/会话级任务串行与多任务队列设计.md`（多任务模型）。

## 1. 现状与问题

### 1.1 现有指令盘点

`src/crescent/core/slash_builtin.py::register_builtin_commands()` 注册 11 个内置指令，均在斜杠拦截点（`src/crescent/routing/session_manager.py::SessionManager._prepare_and_resolve()` 第 5 步）短路返回，不进 AgentLoop：

| 指令 | 功能 | 渠道 | IM 端表现 |
|------|------|------|-----------|
| `/help` | 列出已启用指令 | 全部 | 可用；按来源渠道过滤，IM 端尾部加"示例: /tasks /stop /remind" |
| `/clear` | 清除当前会话上下文 | 全部 | 可用，语义无渠道差异（历史消息、压缩记录与 NOTE 池一并重置；**未提取的记忆尾段不补提取**，见 §3.1） |
| `/status` | 系统概况 | 全部 | 可用，返回资源 / 队列 / LLM / 版本摘要（§4.1） |
| `/tasks` | 运行中 / 排队任务一览 | 全部 | 可用（§4.1） |
| `/stop` | 停止任务 | 全部 | 可用（§4.1） |
| `/queue` | 排队任务管理 | 全部 | 可用（§4.1） |
| `/remind` | 一次性提醒 | 全部 | 可用（§4.2） |
| `/cron` | 周期任务管理 | 全部 | 可用（§4.2） |
| `/skills` | 已启用技能列表 | 全部 | 可用（§4.3） |
| `/theme` | 查看/切换 Web UI 主题 | 仅 Web | IM 端不注册展示（`channels=["web"]`） |
| `/workspace` | 查看工作区 | 仅 Web | 同上 |

`/model`、`/mcp`、`/context`、`/last` 四个 P2 指令尚未实现（§4.3）。

### 1.2 IM 端的三类问题

1. **Web 语境错位**。`/theme`、`/status`、`/workspace` 的早期输出文案以 Web UI 为前提；IM 渠道（`src/crescent/channels/qq/`、`src/crescent/channels/wechat/`）是纯文本收发，没有任何页面可指。现已解决：`/theme`、`/workspace` 由 `SlashCommand.channels` 限 Web，`/status` 改为返回系统概况摘要（§3、§4.1）。

2. **高频操作缺少确定性入口**。IM 端日常最高频的四件事——"现在在干嘛"、"停掉它"、"看看排了什么"、"到点提醒我"——自然语言路径都不够确定：

   - **任务状态**：`QUERY_STATUS` 意图仅覆盖 9 个固定短语（`src/crescent/routing/intent_resolver.py::_STATUS_QUERY_KEYWORDS`），且**必须存在运行中/排队任务才命中**（`src/crescent/routing/intent_resolver.py::IntentResolver._classify_by_rules()`）。没有任务时问"你在干嘛"会落 CHAT 进 AgentLoop——一次昂贵的 LLM 循环回答一句"我没在干活"。`/tasks` 为此提供确定性兜底（无任务时也有固定输出）。
   - **停止任务**：干预依赖关键词表匹配 + 三级目标定位，失败时 `need_confirm` 反问（`src/crescent/models/intent.py::IntentResult.need_confirm`），多任务并存时目标选择不可靠。`/stop` 提供无歧义的硬停。
   - **排队任务管理**：`MODIFY_QUEUED` / `CANCEL_QUEUED` 每次要经 LLM 判定；而排队操作本身是纯确定性动作（`src/crescent/execution/task_queue.py::TaskQueue.cancel_task()` / `TaskQueue.update_waiting_task()`）。`/queue` 直达这两个方法。
   - **提醒创建**：自然语言完全依赖 skill 匹配（`skills/builtin/reminder-creator/`，`required_tools: [schedule_manager]`）触发 Agent 循环再调工具，路径长且不可控——用户在微信上说"/remind 30m 站起来走走"应该立刻落库，而不是等一轮 AgentLoop。`/remind` 即此入口。

3. **指令系统缺少渠道维度的机制**（已补齐）。`SlashCommand` 原本没有"适用渠道"字段，`/help` 不分渠道输出全部指令，`theme` 这类 Web-only 指令也会在 IM 端被列出。现由 `SlashCommand.channels` / `SlashCommand.supports_channel()` + `SlashCommandContext.channel_type` 解决，见 §6.1。

## 2. IM 场景特征与设计原则

### 2.1 场景特征

| 特征 | 事实依据 | 对指令设计的影响 |
|------|----------|------------------|
| 手机、单手、打字贵 | QQ/微信移动端为主 | 指令名短、参数少、子命令不超一层 |
| 回复是纯文本 | QQ 渠道回复走文本消息 API（`src/crescent/channels/qq/qq_channel.py::QQChannelListener._do_send_one_text()`），微信同样 | 输出禁用 markdown 语法（见 §6.2） |
| 异步任务模型 | `task_submitted` 不即时回复，等 `TASK_COMPLETED` 回投（`src/crescent/channels/service.py::ChannelService._on_inbound()`） | 用户最需要"看状态/叫停"的确定性入口 |
| 每渠道固定一个会话 | 二分模型：通用助手会话 `general_main` / 渠道专属会话 `channel_<type>`（`src/crescent/models/constants.py::GENERAL_SESSION_ID`、`::channel_session_id()`；解析见 `src/crescent/routing/session_manager.py::SessionManager._prepare_session()`） | **不做**会话创建/切换类指令 |
| 单用户系统 | `OWNER_USER_ID="default"`（`src/crescent/models/constants.py::OWNER_USER_ID`） | 指令不做权限分级 |
| 指令结果即时单条回复 | slash 结果经 `src/crescent/channels/service.py::ChannelService._deliver()` 直投，构造为 `response_type="chat"`（`::ChannelService._build_response()`），因此**仍受分段规则约束**（`src/crescent/channels/reply_split.py::SPLITTABLE_RESPONSE_TYPES` 含 `chat` / `task_result`） | 长输出需要自行克制（见 §6.2） |

### 2.2 设计原则

1. **确定性优先**：凡是"必须准确"的操作（停任务、删提醒、改排队），提供指令兜底；自然语言仍是主路径，指令是它的确定性快捷方式，两者互补不重复建设。
2. **handler 只做粘合**：指令 handler = 参数解析 + 调既有 service（`TaskQueue` / `TaskRegistry` / `SchedulerAgent` / `LLMEngine` / `SkillManager`），不新建业务逻辑，保证指令与 Web API 行为一致。
3. **短与少**：指令名 ≤8 字符；无参调用 = 查询（只读），带参 = 操作；子命令一层封顶（`/queue cancel 2`）。
4. **渠道适用性**：每个指令声明适用渠道集合（`SlashCommand.channels`），`/help` 按渠道过滤，Web-only 指令不再出现在 IM 端。
5. **失败要可读**：任何异常统一返回 `❌ + 原因`（沿用 `/clear` 现有模式），IM 端用户没有日志可查。
6. **配置可关**：沿用 `slash_commands.<name>.enabled` 开关机制，新指令默认启用、可逐个关闭。

## 3. 现有指令处置

| 指令 | 处置 | 说明 |
|------|------|------|
| `/help` | 保留，已改造 | 按渠道过滤（`src/crescent/core/slash_command.py::SlashCommandRegistry.list_enabled(channel=...)`）；输出改纯文本；IM 端尾部加一行"示例: /tasks /stop /remind"（`src/crescent/core/slash_builtin.py::_make_help_handler()`） |
| `/clear` | 保留 | 语义渠道无关；文案已补副作用说明（历史消息、压缩记录与 NOTE 池一并重置，`src/crescent/core/slash_builtin.py::_make_clear_handler()`）；记忆链路**刻意不做清空前冲刷**，见 §3.1 |
| `/theme` | 保留，限 Web | 渠道适用性 = `web`（注册时 `channels=["web"]`）；IM 端不再注册展示 |
| `/workspace` | 保留，限 Web | 同上；IM 端固定会话绑定 general/channel 工作区，无查询/切换意义 |
| `/status` | 保留，已替换输出 | 指令身份不变（系统状态），返回内容对齐系统页「概况」Tab 的文本摘要（见 §4.1）；原"我的任务"视图移至新增 `/tasks` |

### 3.1 `/clear` 的副作用：未提取的记忆尾段随历史一起丢弃（刻意如此）

`/clear` 会调用 `src/crescent/storage/stores/session.py::SessionMixin.clear_session_messages()`：
清空 `sessions/<sid>/session_messages.jsonl`、重置上下文游标与折叠记录、清空 NOTE 池，并**删除记忆提取游标**
（`delete_session_cursor()`）。删除会话 / 删除工作区同理，整目录连消息带游标一起消失。

因此有两种取舍，这里明确选了后者：

| 方案 | 行为 | 结论 |
|---|---|---|
| 清空前冲刷 | 先把未提取的尾段补提一次进记忆，再清空 | ❌ 不采用 |
| 清空即丢弃 | 用户主动丢弃历史 → 游标删除、尾段作废，不补提取 | ✅ 采用（2026-10-20 定稿） |

理由：`/clear` 的语义就是「这段对话我不要了」。清空前偷偷把内容抽成长期记忆，与用户按下按钮时的预期相反。
记忆提取的其余触发（任务结束消费已封口段、静默封口、折叠越过游标即时提取、启动补扫）都**不受影响**——
只有「尚未提取、且同时被 /clear 或删除」的那一小段会丢，这与「历史被清空」是同一件事。

记忆侧的完整口径见 [能力层_上下文与记忆](能力层_上下文与记忆.md) §3.4「与压缩机制（S0 折叠）的配合」。


## 4. 新增指令集

优先级含义：**P0** = IM 日常刚需，首批落地；**P1** = 高价值，第二批；**P2** = 调试/低频，按需。P0/P1 均已实现，下文"落点"即现有代码位置。

### 4.1 任务与队列（P0）

#### `/status` — 系统概况（保留指令，输出已概况化）

指令身份保持"系统状态"，返回内容为 Web 系统页「概况」Tab（`src/crescent/web/templates/system.html` 的 `tab-overview`）的文本摘要：

```
/status
```

```
📊 系统概况
⏱ 运行 6h 12m · CPU 3% · 内存 412M/16384M · 磁盘 88G/466G
📦 队列: 运行 1 · 排队 0 · 最长等待 12 秒
🤖 LLM 今日: 调用 128 · 成功率 98% · 降级 2
🤖 Token 45.2k · Cache 命中 76% · P95 首字 1200ms
🏷 0.3.1 (0b67e43)
```

- 数据来源与概况页**同源**：`src/crescent/web/routers/system.py::get_stats()`（内部调 `LLMEngine.get_stats()`，实现在 `src/crescent/core/parts/stats_aggregator.py::StatsAggregatorMixin.get_stats()`）——psutil 资源占用 + `TaskQueue.get_queue_status()` / 排队最长等待 + LLM 今日统计。handler（`src/crescent/core/slash_builtin.py::_make_status_handler()`）直接调组件，不走 HTTP。
- 版本与 commit 由 `src/crescent/core/slash_builtin.py::_version_line()` 取本地 `crescent.__version__` + `src/crescent/core/updater.py::_run_git()`；**不做网络检查更新**——检查更新是网络交互动作，留在 Web 系统页。
- 概况页中的「LLM 用途分布」表格不进 IM 默认输出（手机窄屏表格不可读）；如需要可后续增加 `/status llm` 子命令输出 Top-N 用途行（可选增强，非首批）。
- 输出 6 行（含标题行），符合 §6.2 规范；资源项获取失败时降级显示 `—`。

#### `/tasks` — 我的任务

承接原"/status 任务视图"的设计，作为 `QUERY_STATUS` 的确定性兜底：

```
/tasks
```

输出示例：

```
📋 当前任务

▶ 运行中
  1. [#t83f2] 整理会议纪要（第 3 轮 · 已 12 分钟）

⏳ 排队
  2. [#t91ab] 抓取竞品价格数据（已等 4 分钟）

✅ 最近完成
  [#t77c0] 生成周报（耗时 3 分钟）

提示: /stop 停止 · /queue 管理排队 · /remind 设提醒
```

- 无任务时输出 `📋 当前没有运行中或排队的任务。` + 最近完成一条——**无任务时也有确定输出**，解决 QUERY_STATUS 空转落 CHAT 的问题。
- 后端落点（`src/crescent/core/slash_builtin.py::_make_tasks_handler()`）：`src/crescent/execution/task_registry.py::TaskRegistry.get_running_tasks()` + `src/crescent/execution/task_queue.py::TaskQueue.get_waiting_for_session()` + `src/crescent/storage/stores/session.py::SessionMixin.get_recent_messages()` 过滤最近一条 `task_result`（`src/crescent/core/slash_builtin.py::_last_task_result()`）。
- 与 `QUERY_STATUS` 的关系：意图解析保留（自然语言问任务状态仍走原路径），`/tasks` 是确定性入口；两者输出目前各自渲染，尚未共用渲染函数。

#### `/stop [ID|序号]` — 停止任务

```
/stop          # 仅一个运行中任务时直接终止；多个则列出序号让用户回复选择
/stop 2        # 按 /tasks 或 /stop 列表中的序号
/stop t83f2    # 按任务 ID 前缀（唯一匹配即可）
```

- 序号与 `/tasks` 一致：运行中在前、排队在后连续编号（`src/crescent/core/slash_builtin.py::_make_stop_handler()`）。ID 精确匹配时不区分运行中/排队（`TaskQueue.cancel_task` 本就两者都支持）；无参时只面向运行中任务，排队任务的取消归 `/queue cancel`，语义不混淆。
- 多任务时的选择反问是**确定性**的（列出序号，用户回复 `/stop 2`），区别于干预路径的 LLM `need_confirm` 反问。
- 后端落点：`src/crescent/execution/task_queue.py::TaskQueue.cancel_task(task_id)`。
- 与 NL 干预的关系：自然语言"停止/取消"保留原路径（关键词直接终止 + 指导型走 InterventionQueue）；`/stop` 是无歧义的硬停。

#### `/queue` — 排队任务管理

```
/queue                   # 列出排队任务（序号、描述、入队时间）
/queue cancel 2          # 取消第 2 个排队任务
/queue edit 2 改成抓取A公司价格   # 修改排队任务描述
```

- 后端落点（`src/crescent/core/slash_builtin.py::_make_queue_handler()`）：`src/crescent/execution/task_queue.py::TaskQueue.get_waiting_for_session()` / `TaskQueue.cancel_task()` / `TaskQueue.update_waiting_task()`。`update_waiting_task` 仅支持改描述，`/queue edit` 的语义与之对齐，不承诺改时间/优先级。
- 序号 = `get_waiting_for_session` 的返回顺序，与会话内一致；每次操作后回显剩余队列。
- 说明：现有架构**没有**排队顺序调整 API（排序固定按 `(priority, enqueued_at)`，`src/crescent/execution/task_queue.py::TaskQueue.get_waiting_for_session()`），`/queue top` 之类不做，若未来需要属 TaskQueue 功能扩展，不在指令层解决。

### 4.2 定时任务与提醒（P0 / P1）

#### `/remind` — 一次性提醒（P0）

```
/remind 30m 站起来走走
/remind 18:00 接孩子
/remind tomorrow 09:00 给房东发消息
/remind list
/remind del r12ab
```

- 只支持**确定性时间语法**：相对（`30m` / `2h` / `90s`）、今日/明日时刻（`18:00` / `tomorrow 09:00`，解析见 `src/crescent/core/slash_builtin.py::_parse_remind_args()`）。复杂自然语言时间（"下周一早上"、"发工资那天"）**明确不做**，继续走自然语言 + reminder-creator 技能路径——指令的价值在确定性，把 NL 解析塞回指令会重新引入不确定性。
- 落库参数：`src/crescent/models/schedule.py::ScheduledTask(task_type="once", run_at=<ISO 8601>, instruction=<内容>, name=<内容前 20 字>, target_channel="auto", user_id=ctx.user_id)`；`target_channel="auto"` 表示触发结果经 Presence 路由回用户当前活跃渠道（人在微信就收到微信提醒），解析见 `src/crescent/io/scheduler_agent.py::SchedulerAgent._resolve_trigger_target()` → `src/crescent/routing/push_resolver.py::resolve_push_target()`。
- `/remind list` 只列未触发、已启用的 once 任务（`run_at >= now`）；`/remind del` 调 `SchedulerAgent.remove_task()`。
- 后端落点（`src/crescent/core/slash_builtin.py::_make_remind_handler()`）：`src/crescent/io/scheduler_agent.py::SchedulerAgent.add_task()` / `SchedulerAgent.list_tasks()` / `SchedulerAgent.remove_task()`。**时序**：SchedulerAgent 的初始化时点晚于斜杠注册（bootstrap 顺序），handler 经 `get_component` 懒取组件（注册点 `src/crescent/bootstrap/parts/routing.py::RoutingStepsMixin._init_routing_layer()` 注入 `self._components.get`），不在注册期硬绑定。

#### `/cron` — 周期任务（P1）

```
/cron list
/cron add "0 8 * * *" 播报今天的天气和日程
/cron add daily@8:00 播报今天的天气和日程
/cron off c77aa      # 暂停（SchedulerAgent.toggle_task）
/cron on c77aa       # 恢复
/cron del c77aa
```

- `add` 的时间参数支持 5 段 cron 表达式或固定别名（`daily@HH:mm` / `weekly@<周一..周日>@HH:mm` / `hourly@MM`）；别名映射是纯查表（`src/crescent/core/slash_builtin.py::_alias_to_cron()`），不引入 NL 解析；cron 合法性由 `src/crescent/io/scheduler_agent.py::SchedulerAgent._compute_next_run()` 校验。
- 落点（`src/crescent/core/slash_builtin.py::_make_cron_handler()`）：`SchedulerAgent.add_task(task_type="recurring")` / `SchedulerAgent.list_tasks()` / `SchedulerAgent.toggle_task()` / `SchedulerAgent.remove_task()`。
- `/cron list` 输出含 `next_run` 与 `last_error`（有错误时标出），这是 IM 端排查"定时任务为什么不跑"的最短路径。

### 4.3 能力发现与诊断（P1 / P2）

#### `/skills` — 已启用技能（P1）

```
/skills
```

输出启用技能清单（name + 一句话 description）。落点（`src/crescent/core/slash_builtin.py::_make_skills_handler()`）：`src/crescent/capability/skill/skill_manager.py::SkillManager.get_all_skills()`。价值：用户无需翻 Web 就知道"它能帮我做什么"，也为提醒/播报类技能的发现提供入口。

#### `/model` — 模型路由查看（P2，未实现）

```
/model
```

输出各用途（agent_loop / classify 等）当前激活的 provider+model；未配置的用途明确标出。落点：`src/crescent/core/parts/provider_router.py::ProviderRouterMixin.get_active_provider()`。价值：IM 端任务跑不动时，第一条排查信息。

#### `/mcp` — MCP 服务状态（P2，未实现）

```
/mcp
```

输出各 MCP 服务连接状态与工具数。落点：MCP 客户端管理（`src/crescent/capability/extension/mcp_client.py`）。

#### `/context` — 上下文占用（P2，未实现）

```
/context
```

输出当前会话 token 估计 / 模型窗口 / 压缩触发阈值。落点：复用 `src/crescent/web/routers/conversation.py::get_session_context_info()`（`GET /api/conversation/sessions/{id}/context-info`）的既有逻辑——最近任务末轮 `prompt_tokens` + `src/crescent/models/context.py::CompressionConfig`。配合 `/clear` 使用（"满了就清"）。

#### `/last` — 最近任务结果（P2，未实现）

```
/last
```

重发最近一条 `task_result` 的结果正文。场景：IM 回投结果被后续聊天刷掉、或用户当时没看清。落点：`src/crescent/storage/stores/session.py::SessionMixin.get_recent_messages()` 过滤最近一条 `task_result`（`src/crescent/core/slash_builtin.py::_last_task_result()` 已有同款实现可复用）。

## 5. 指令与自然语言的分工边界

| 场景 | 自然语言路径 | 指令路径 | 为什么需要指令 |
|------|--------------|----------|----------------|
| 问任务状态 | QUERY_STATUS（9 短语，需有任务，`src/crescent/routing/intent_resolver.py::IntentResolver._classify_by_rules()`） | `/tasks` | 无任务时 NL 落 CHAT 空转 AgentLoop；指令永远确定 |
| 看系统状态 | 无 NL 入口（"系统怎么样"会进 AgentLoop） | `/status` | 概况是事实查询，无需 LLM |
| 停任务 | 干预关键词 + 三级目标定位 | `/stop` | 多任务时 NL 目标定位不可靠；指令精确无反问 |
| 管排队 | MODIFY_QUEUED / CANCEL_QUEUED（走 LLM） | `/queue` | 确定性动作不值得一次 LLM 调用 |
| 设提醒 | reminder-creator 技能 + AgentLoop | `/remind` | 技能匹配不确定、路径长；指令即时落库 |
| 周期任务 | 无稳定入口 | `/cron` | NL 无入口 |
| 发现能力 | "你能做什么"（进 AgentLoop） | `/skills` | 列表是静态事实，无需 LLM |
| 清上下文 | 无 NL 入口（合理：破坏性） | `/clear` | 已有 |

边界规则：

1. 斜杠拦截保持在意图解析**之前**（现状不变：`src/crescent/routing/session_manager.py::SessionManager._prepare_and_resolve()` 第 5 步），指令命中即短路，未命中降级为普通消息进 NL——两者天然分层。
2. 指令不接管 NL 已稳定覆盖的场景（新任务、闲聊、指导型干预），避免双轨维护。
3. 指令输出与对应的 QUERY_STATUS / 回投格式尽量共用渲染函数，防止两套文案漂移（现状尚未共用：`/tasks` 与 QUERY_STATUS 各自渲染）。

## 6. 机制配套

### 6.1 渠道适用性与 handler 签名

`src/crescent/core/slash_command.py::SlashCommand` 已带渠道字段，handler 统一接收上下文：

1. `SlashCommand.channels: list[str] | None = None`（None = 全渠道），配套 `SlashCommand.supports_channel()`；`/theme`、`/workspace` 在 `src/crescent/core/slash_builtin.py::register_builtin_commands()` 中注册为 `channels=["web"]`。
2. `src/crescent/core/slash_command.py::SlashCommandResolver.resolve()` 按 `ctx.channel_type` 过滤：不适用视同未注册（降级为普通消息，而非"指令已禁用"提示）。
3. handler 签名统一为 `(args, ctx)`，`ctx` 为 `src/crescent/core/slash_command.py::SlashCommandContext`（含 `session_id / channel_type / user_id`），构造点在 `src/crescent/routing/session_manager.py::SessionManager._handle_slash_command()`。11 个内置指令已全部迁移到该签名，无兼容包袱。
4. `src/crescent/web/routers/slash_commands.py::list_slash_commands()` 已支持 `channel` 查询参数；Web 前端补全（`src/crescent/web/static/js/slash-autocomplete.js`）目前不带参数——Web 端看到的列表即各渠道并集，无需过滤。

### 6.2 纯文本输出规范

QQ/微信回复不渲染 markdown：`**粗体**`、`` `代码` `` 会原样输出成星号和反引号。规范：

- 输出用 emoji 前缀 + 序号 + 换行组织结构，不用 markdown 语法；
- 单条输出 ≤15 行；超长列表截断并提示（列表类输出单条上限 `_MAX_LIST_LINES = 10`，`/help` 截断到 14 行，均在 `src/crescent/core/slash_builtin.py`；提示形如 `… 共 12 条`）；
- 首版统一输出纯文本（Web 聊天气泡显示纯文本可接受）；若后续 Web 端需要 markdown 精细排版，再利用 §6.1 的 `ctx.channel_type` 按渠道切换渲染，不作为首批目标。

### 6.3 未匹配降级策略

保持现状：`/` 开头但未命中已注册指令 → 返回 None，按普通消息进意图解析（`src/crescent/core/slash_command.py::SlashCommandResolver.resolve()`）。理由：IM 上 `/` 开头的普通文本与误触不应换来一条打扰性提示；未命中提示也容易被用户当作"系统坏了"。该行为目前不在 `/help` 文案中说明（`src/crescent/core/slash_builtin.py::_make_help_handler()` 只输出指令列表与示例行）。

### 6.4 配置开关与插件注册

- 每个新指令沿用 `slash_commands.<name>.enabled` 配置开关：默认项已在 `config/global_config.yaml` 的 `slash_commands` 段逐个列出（11 个指令），读取点 `src/crescent/core/config_manager.py::ConfigManager.get_slash_command_config()`，应用点 `src/crescent/core/slash_builtin.py::register_builtin_commands()`。
- `src/crescent/core/slash_command.py::SlashCommandRegistry.register()` 是公开 API，插件可注册自定义指令；该类 docstring 已按实际改写为"插件（目录自动发现）可在启动期调用 register 扩展"。插件注册的指令同样受 §6.1 渠道过滤约束。

## 7. 不做与未来项

| 项 | 不做的理由 |
|----|------------|
| 会话创建/切换（`/new` / `/session`） | IM 固定会话二分模型是架构不变量（`src/crescent/routing/session_manager.py::SessionManager._prepare_session()`、`::SessionManager._resolve_session()`）；若未来支持 IM 多会话，属会话路由改造，需先有架构方案 |
| 工作区/专家切换 | workspace 绑定在会话创建时，IM 消息固定落 general/channel 工作区（`src/crescent/channels/service.py::ChannelService._on_inbound()`、`src/crescent/channels/inbound_media.py::inbound_workspace_id()`）；切换需改造会话路由，且手机上"专家"心智弱 |
| 人设切换 | 全局单激活人设，低频配置动作，Web 管理足够 |
| 排队任务排序 | TaskQueue 无 reorder API，排序键固定为 `(priority, enqueued_at)`；需要时先扩 TaskQueue 再谈指令 |
| 富文本/卡片回复 | 渠道层当前仅声明文本 + 文件能力（`src/crescent/capability/extension/channel_listener.py::ChannelListener.file_capabilities()`、`::ChannelListener.send_file()`）；卡片属渠道能力扩展，与指令系统解耦 |
| 审批类指令 | permission `approve` 在 IM 命中即降级 local（`src/crescent/routing/session_manager.py::SessionManager._resolve_permission_level()`，审批 UI 仅 Web）；在渠道能力补齐前不暴露 |

## 8. 优先级汇总与落地顺序

| 优先级 | 内容 | 依赖 / 状态 |
|--------|------|-------------|
| P0-机制 | `channels` 适用性字段 + handler 签名 `(args, ctx)` + `/help` 渠道过滤 + 纯文本输出改造 | 无；已实现（§6.1） |
| P0-指令 | `/status` 概况化（对齐系统页概况）、`/tasks`、`/stop`、`/queue` | P0-机制；已实现 |
| P0-指令 | `/remind`（once + list + del） | P0-机制；已实现（SchedulerAgent 初始化时序由 `get_component` 懒取解决，§4.2） |
| P1 | `/cron`、`/skills` | P0；已实现 |
| P2 | `/model`、`/mcp`、`/context`、`/last` | P0-机制即可实现；待按需实现 |

已落地的回归测试：`tests/test_slash_commands.py`（各 handler 单测、`/help` 渠道过滤、`GET /api/slash-commands` channel 过滤）、`tests/test_routing_new.py::test_slash_command_persist_order`（斜杠落盘顺序）。后续实现 P2 指令时同步补 handler 单测与 `/help` 输出快照断言。

## 附录 A：指令速查表（目标态）

| 指令 | 渠道 | 一句话 |
|------|------|--------|
| `/help` | 全部 | 列出本渠道可用指令 |
| `/clear` | 全部 | 清除当前会话上下文（破坏性） |
| `/status` | 全部 | 系统概况：资源 / 队列 / LLM 今日 / 版本（对齐系统页概况） |
| `/tasks` | 全部 | 运行中 / 排队 / 最近完成一览 |
| `/stop [ID\|序号]` | 全部 | 终止任务（默认运行中的那个） |
| `/queue [cancel\|edit]` | 全部 | 排队任务查看 / 取消 / 改描述 |
| `/remind <时间> <内容>` | 全部 | 一次性提醒（30m / 18:00 / tomorrow 09:00） |
| `/remind list\|del` | 全部 | 提醒管理 |
| `/cron <add\|list\|on\|off\|del>` | 全部 | 周期任务管理（cron / 别名表达式） |
| `/skills` | 全部 | 已启用技能列表 |
| `/model` | 全部 | 用途 → 模型路由（待实现） |
| `/mcp` | 全部 | MCP 服务连接状态（待实现） |
| `/context` | 全部 | 会话上下文占用与压缩阈值（待实现） |
| `/last` | 全部 | 重发最近一次任务结果（待实现） |
| `/theme` | 仅 Web | UI 主题查看/切换 |
| `/workspace` | 仅 Web | 工作区信息 |
