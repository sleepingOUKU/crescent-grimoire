# Web 层

## 1. 概述

Web 层基于 FastAPI，提供：
- **REST API**：20 个路由模块文件（workspaces 路由挂在 conversation.py，非独立文件），覆盖全部业务功能
- **SSE**：流式回复（AI 思考/生成过程实时推送）
- **WebSocket**：事件推送（任务状态、系统通知）
- **服务端渲染页面**：Jinja2 模板 + 原生 JS（无构建步骤）

---

## 2. 应用结构

```
web/
├── app.py               # WebApp 工厂（创建 FastAPI、注册路由）
├── auth.py              # 认证（密码登录 + Token）
├── middleware.py        # 中间件（请求日志、trace_id）
├── dependencies.py      # FastAPI 依赖注入
├── websocket.py         # WebSocketManager（频道订阅模型）
├── ws_event_bridge.py   # EventBus → WebSocket 桥接
├── stream_manager.py    # StreamRequestManager（SSE 流管理）
├── schemas/             # Pydantic 请求/响应模型
├── routers/             # API 路由模块
├── templates/           # Jinja2 页面模板
└── static/              # 静态资源
```

---

## 3. API 路由模块

| 模块 | 前缀 | 功能 |
|------|------|------|
| conversation | `/api/conversation` | 发送消息、会话 CRUD、工作区管理 |
| stream | `/api/conversation` | SSE 流式订阅 `/stream`、草稿 `/stream/draft`、取消 `/stream/{id}/cancel` |
| config | `/api/config` | 全局配置读写、LLM 热重载 |
| channels | `/api/channels` | 渠道管理（启停/配置/状态） |
| wechat_auth | `/api/wechat/auth` | 微信认证流程 |
| plugins | `/api/plugins` | 插件列表/启停 |
| schedules | `/api/schedules` | 定时任务 CRUD + 列表分页/筛选 + 执行记录 + 立即触发 |
| memory | `/api/memory` | 记忆查看/编辑/删除 |
| personas | `/api/personas` | 人设 CRUD + 切换 |
| skills | `/api/skills` | 技能列表/详情 |
| tools | `/api/tools` | 工具列表/测试执行 |
| slash_commands | `/api/slash-commands` | 斜杠指令列表 |
| tasks | `/api/tasks` | 任务列表/详情/取消 |
| system | `/api/system` | 系统状态/LLM 统计/日志 |
| proactive | `/api/proactive` | 主动聊天配置/状态 |
| images | `/api/images` | 图片上传/访问 |
| workspaces | `/api/workspaces` | 工作区 CRUD（列表/创建/更新/删除；路由定义在 `src/crescent/web/routers/conversation.py::workspace_router`，非独立文件）。注意：模块 docstring 提到的「项目内会话列表」`/api/workspaces/{id}/sessions` 在代码中并无对应路由 |
| knowledge | `/api/knowledge` | 知识库（RAG）文档摄入/检索测试 |
| mcp | `/api/mcp` | MCP 服务配置/状态管理 |
| update | `/api/system/update` | 版本更新与重启 |
| pages | `/` | HTML 页面渲染 |

---

## 4. SSE 流式回复

### 4.1 工作流程

```
POST /api/conversation/send   → 返回 request_id
  → 前端用 EventSource 订阅 GET /api/conversation/stream?request_id=... (text/event-stream)
  → StreamRequestManager 驱动流式生成，逐事件推送:

event: segment_open
data: {"kind":"thinking","seg_id":0,"request_id":"..."}

event: token
data: {"content":"...","seg_id":0,"session_id":"...","request_id":"..."}

event: segment_close
data: {"seg_id":0}

event: tool_start
data: {"tool":"web_search","args":{...}}

event: tool_end
data: {"tool":"web_search","success":true}
# 被规划器裁剪（未执行）的调用同样补发 tool_start/tool_end：
# success=false 且带 culled=true / error="culled_by_planner"，
# 保证实时视图与最终消息列表口径一致。

event: done
data: {"content":"完整回复","session_id":"...","request_id":"..."}

event: error
data: {"code":"...","message":"..."}

event: heartbeat
data: {"type":"heartbeat"}
```

> 说明：示例中的 `data: {"kind":"thinking",...}` 段仍然有效，但 thinking 不再来自回复文本中的标签——它由 provider 的 `reasoning_content` 承载，经 `feed(token, kind="reasoning")` 转为 thinking 段；SSE 事件协议与前端不变。

### 4.2 中断与恢复

- 连接断开时，已生成内容保存为 stream_draft（落盘事件 + 全文）
- 前端重连后通过 `GET /api/conversation/stream?request_id=...&after_seq=<Last-Event-ID>` 续传，或回放 `GET /api/conversation/stream/draft/{request_id}` 草稿
- 跨会话切换时流不中断（后台继续执行）

### 4.3 StreamRequestManager

管理活跃的 SSE 请求：
- 创建/取消流式请求
- 转发 TaskAgent 事件到 SSE 响应
- 不做 WebSocket 广播：跨端/多客户端同步由 EventBus → `src/crescent/web/ws_event_bridge.py::setup_ws_event_bridge()` 承担（如 `CHAT_MESSAGE` → `system` + `session:{id}`）
- `has_active_requests(session_id)`：查询会话是否有未结束的流式请求，供 Web 单任务门控使用

Web 会话强制单任务串行：会话已有任务运行（TaskQueue 会话门闩或 SSE 流未结束）时，新消息返回 `session_busy` 提示（前端渲染为助手消息），不创建新任务。同类直接渲染的结果类型还包括 `task_queue_full` / `query_status` / `queued_task_modified` / `queued_task_cancelled` / `queued_task_op_failed`。

---

## 5. WebSocket

### 5.1 频道订阅模型

单端点 `ws://host/ws`，客户端通过订阅加入频道：

| 频道 | 订阅方式 | 内容 |
|------|---------|------|
| `chat` | 连接时自动订阅 | 预留频道：`src/crescent/web/websocket.py::WebSocketManager.connect()` 写死订阅，事件桥当前不向其广播（前端把带 `channel` 的消息按频道分发，无 `channel` 字段时才归入 `chat`） |
| `system` | 按需订阅 | 任务生命周期、工具执行、审批、对话消息、系统/渠道状态 |
| `session:{session_id}` | 按需订阅 | 指定会话的消息通知 |
| `task:{task_id}` | 按需订阅 | 指定任务的详细事件与进度 |
| `logs` | 按需订阅 | 日志文件实时推送（系统页订阅；`src/crescent/web/ws_event_bridge.py::start_log_watch()` / `stop_log_watch()` 按活跃订阅者启停 watcher） |

### 5.2 客户端消息类型

websocket.py 只处理以下三种客户端消息：

```json
{"type": "subscribe", "channel": "task:abc123"}
{"type": "unsubscribe", "channel": "task:abc123"}
{"type": "ping"}
```

> 不存在 `user_input_response` 客户端消息；用户作答经 REST API 提交
> （customer_input 等待/作答见 [执行层](执行层.md) §7）。

### 5.3 EventBus 桥接

`ws_event_bridge.py` 订阅 EventBus 事件，自动转发到对应 WebSocket 频道：
- 任务生命周期 / 工具执行 / 审批 / 用户输入 → `system` 频道（如 `task_started`、`tool_execute_end`、`approval_needed`、`customer_input_needed`）
- 对话消息 → `system` 频道 + `session:{id}` 频道；任务进度 → `system` 频道 + `task:{id}` 频道
- 记忆 / 定时任务 / 配置变更 → `system` 频道
- 子 Agent 生命周期与流式事件 → `system` 频道 + `task:{parent_task_id}` 频道（`src/crescent/web/ws_event_bridge.py::_register_sub_agent_events()`）
- 另有日志文件 tail 推送 → `logs` 频道（刻意不挂在 `system` 上，由 `logs` 频道的活跃订阅者数控制 watcher 启停，见 `src/crescent/web/ws_event_bridge.py::_register_log_watch_callbacks()`）

---

## 6. 前端页面

| 页面 | 路径 | 功能 |
|------|------|------|
| 对话 | `/` (chat.html) | 主交互界面：会话列表 + 消息流 + 输入框；新建会话可选工作区，危险工具调用时弹出审批弹窗 |
| 登录 | `/login` | 密码认证（可配置关闭） |
| 工作区 | `/workspaces` | 工作区管理（创建/编辑/绑定技能） |
| 定时任务 | `/schedules` | 定时任务管理界面 |
| 记忆 | `/memory` | 记忆浏览与管理（用户记忆 / 项目记忆 / 会话历史三个 Tab，按工作区筛选） |
| 知识库 | `/knowledge` | 知识库（RAG）管理界面 |
| 人设 | `/personas` | 人设编辑与切换 |
| 能力 | `/capabilities` | 技能 + 工具总览 |
| 渠道 | `/channels` | IM 渠道配置与状态 |
| 插件 | `/plugins` | 插件管理 |
| 系统 | `/system` | 系统状态、LLM 统计、日志 |
| 设置 | `/settings` | 全局配置编辑 |

### 6.1 前端技术

- 原生 JavaScript（无框架、无构建步骤）
- Jinja2 服务端模板渲染骨架
- marked.js 渲染 Markdown 回复
- SSE + WebSocket 双通道实时更新
- 斜杠指令自动补全（slash-autocomplete.js）
- 列表页统一带「刷新」按钮（`window.bindRefreshButton(buttonId, loader, options)`，见 `static/js/app.js`）：
  点击期间按钮禁用 + 图标转圈，成功 toast「已刷新」。**loader 失败时必须 `return false`**
  （各页 loader 惯于把异常吞在 catch 里只渲染空列表），否则前端无法区分「空数据」与「请求失败」。
  静态资源改动记得同步模板里的 `?v=N` 版本号（浏览器的缓存键）。
- 长文本截断用 CSS 工具类（`static/css/style.css` 的「长文本截断」段）：
  `.text-clamp` 多行省略（`display:-webkit-box` + `-webkit-line-clamp: var(--clamp, 2)`，行数用
  `style="--clamp:3"` 覆盖）、`.text-truncate` 单行省略；作为 flex 子项时同时给 `style="flex:1;min-width:0"`，
  否则 `min-width:auto` 会撑破容器。截断处配 `title` 让悬停可见全文。
- HTML 转义统一走 `window.escapeHtml`（`static/js/app.js`）：除 `& < >` 外**也转义 `"` 与 `'`**，
  因此文本节点与属性值两种上下文都安全（`textContent→innerHTML` 只处理前三个，引号必须自己补）。
  属性里可以用语义别名 `window.escapeAttr`（与 `escapeHtml` 同一个函数，只是读代码时更自解释）。
  文本节点（`<span>${x}</span>`）与属性值一视同仁，都要包；但**只包叶子数据** —— 已经拼好的 HTML
  片段（`svgIcon(...)`、marked 渲染结果、`cardInner`/`nameHtml` 这类变量）绝不能再包，否则双重转义：
  片段应该在自己的**定义处**转义它的叶子。
  页面若自带局部转义实现，务必保持同一口径 —— `personas.js` / `slash-autocomplete.js` / `settings.js` /
  `knowledge.js` 各有一份（历史遗留，勿再新增）。
- **选择器模板（`querySelector`/`querySelectorAll`）里的数据插值走 `window.cssEscape`**
  （`static/js/app.js`，优先原生 `CSS.escape`，无该 API 时退化为转义 `"` 与 `\`）：``querySelector(`[data-id=
  "${值}"]`)`` 的值里带引号会直接抛 `SyntaxError`（不是 HTML 转义能解决的问题，别用 `escapeAttr` 顶替），
  即使值来自内部 id 也应包上。例外：值取自 DOM class 名（class 名不可能含空格/引号）或纯数字下标时可省。
- 列表动态元素一律用**事件委托**（`window.bindActions(root, handlers, eventName = 'click')`，见
  `static/js/app.js`）：**不要再写 `onclick="foo('${...}')"`** —— 属性值里的 `&#39;` 会先被浏览器解码回
  `'` 再交给 JS 解析，值里带单引号就会截断内联脚本（转义救不了）；改写成 `data-action="foo"`
  + `data-*`（动态值用 `escapeAttr`），在 init 阶段对稳定容器挂一次，容器之后重写 `innerHTML` 不用重挂。
  复选框等用第三个参数挂 `'change'`；`closest('[data-action]')` 会让内层按钮优先于卡片级动作。
  不含插值的常量内联事件（如 `onclick="foo(this)"`）没有风险，可以保留。

---

## 7. 认证

`auth` 段实际字段（配置于 `global_config.yaml`）：

```yaml
auth:
  enabled: true
  username: admin
  password_hash: 'enc:...'
  must_change_password: true
```

> `password_hash` 在配置文件中以 `enc:` 前缀加密落盘，内存中还原为
> `scrypt$<salt>$N$r$p$<dk>`（见 `src/crescent/core/config_manager.py::ConfigManager._decrypt_sensitive_fields()`、
> `src/crescent/web/auth.py::hash_password()`）。

- `enabled: false` 时免登录（本地使用场景）
- 启用后：密码登录 → 运行期颁发会话 Token → 前端存入 `localStorage`，请求带
  `Authorization: Bearer <token>`（SSE / `<img>` 等无法自定义请求头的端点走白名单 `?token=`）；Token 不写入配置文件
- `must_change_password: true` 时首次登录强制修改密码
- 支持修改密码 API

---

## 8. 请求追踪

- 每个请求分配 trace_id（middleware 注入）
- trace_id 贯穿日志全链路（TraceIdFilter）
- 日志格式：`时间 | 级别 | [线程] [trace_id] 模块 [行号] | 消息`

---

## 9. 问题修复落实（原「流式滚动风暴与事件投递延迟」）

本篇原记录 5 个问题，其中 1 个已在代码中落实（P0 `scrollTop` 节流），4 个仍遗留（P1 / P2 / P3 / `chat.html` 版本号硬编码）；另有原方案 §7 标注为「范围外」的心跳阈值条目不属本链路，单列于 §9.3。

| 原条目 | 现状 | 代码落点（文件 + 方法） |
|---|---|---|
| P0：逐 token 同步 `scrollTop = scrollHeight` 强 layout 读占满主线程 → SSE 队列积压、`done` 延迟 5.6s | 已修复 | `src/crescent/web/static/js/chat.js::appendTokenToBubble()`、`src/crescent/web/static/js/chat.js::_scheduleScroll()`、`src/crescent/web/static/js/chat.js::_doScrollTopAndMeasure()`、`src/crescent/web/static/js/chat.js::bindStreamHandlers()`、`src/crescent/web/static/js/chat.js::_perfLabel()` |
| P1：用户离开底部时停止自动滚动（可选） | 遗留 | 无落点：`src/crescent/web/static/js/chat.js` 无「是否贴底」状态与判断 |
| P2：同轮多工具调用由串行改并发（按 `call_index` 序回灌，写类保留串行） | 遗留 | `src/crescent/execution/agent_parts/response_parser.py::ResponseParserMixin._process_tool_calls()`、`src/crescent/execution/agent_parts/response_parser.py::ResponseParserMixin._plan_tool_calls()` |
| P3：`task_completed` 后整表重建会话消息 → 增量替换 | 遗留 | `src/crescent/web/static/js/chat.js::loadSessionMessages()`、`src/crescent/web/static/js/chat.js::renderHistoryMessages()`、`src/crescent/web/static/js/chat.js::updateInlineTaskCard()` |
| `chat.html` 硬编码静态资源版本号 `?v=N` → hash 自动 cache-busting | 遗留 | `src/crescent/web/templates/chat.html`、`src/crescent/web/app.py::WebApp._mount_static()` |

### 9.1 P0 已修复项的实现要点

- **逐 token 路径不再做强 layout 读**：`appendTokenToBubble()` 写完 `target.innerHTML` 后只调 `_scheduleScroll(rec)`，原先每 token 一次的 `area.scrollTop = area.scrollHeight` 已从该函数移除。
- **per-stream 30fps 合并**：`_scheduleScroll()` 用 `rec._scrollTimer` 做窗口去重 —— 同一 33ms 窗口内到达的多个 token 只排一次 `setTimeout(..., 33)`；回调 `_doScrollTopAndMeasure()` 才真正读 `scrollHeight` 并写 `scrollTop`，同时累加 `scrollMs / scrollMax / scrollCalls` 探针。节流句柄挂在 `rec`（单个 SSE 请求）上而非模块级，多请求并发互不干扰；`rec._scrollTimer` 随 `rec` 在 `bindStreamHandlers()` 中初始化为 `null`。
- **与显示器刷新率解耦**：节流用 `setTimeout(33)`（≈30fps 上限）而非 `requestAnimationFrame`，避免 60/120/144Hz 屏幕上的帧数漂移；`_perfLabel()` 的 `scrollAvg` 分母已改为 `scrollCalls`，日志额外输出 `(scrollCalls=N)`。
- 仅记录、不代表本条未做完：`createSegmentBubble()` 在段创建时仍有一次同步 `scrollTop = scrollHeight`，但它只随 `segment_open` 触发（每段一次），不在逐 token 路径上。

### 9.2 遗留 / 部分项缺什么

- **P1（离底不滚）**：缺少「用户是否贴在底部」的状态与滚动监听，`_doScrollTopAndMeasure()` 无条件滚到底。原方案即标注为可选、待 P0 后按用户行为调研决定，代码层面未动手。
- **P2（工具并发）**：`_process_tool_calls()` 仍是 `for call_index, call in enumerate(planned, start=1): await self._execute_planned_call(...)` 的严格串行，逐个 `yield tool_start / tool_end`；`_plan_tool_calls()` 的 docstring 明写「串行执行，不做并发」，`_process_tool_calls()` 的 docstring 仍要求「执行顺序严格等于输出顺序——结果按 `#k/N` 编号回灌」。缺的是「并发执行 + 按 `call_index` 序回灌结果（写类保留串行）」的调度改造；原文档将其定位为独立议题（与 06 文档 Phase 2 同源），本轮未做。
- **P3（整表重建）**：`task_completed` 分支先用 `updateInlineTaskCard()` 原地重建该任务单卡，随后对当前会话仍调 `loadSessionMessages()` —— 该函数先把消息区置为「加载中」占位、再 `innerHTML = ''` 整体重渲全部历史消息（`renderHistoryMessages()`）。缺的是「只替换本任务对应卡片、其余不重渲」的增量路径。
- **`chat.html` 版本号硬编码**：模板仍写死 `/static/js/chat.js?v=41`（其余页面同规则），静态文件由 `WebApp._mount_static()` 以普通 `StaticFiles` 挂载，没有基于文件 hash 的自动 cache-busting；每次改静态资源仍需手工 bump `?v=N`。

### 9.3 原方案 §7 另列的范围外条目

- **心跳阈值 15s → 1.5s**：原文档标注属 05 文档范畴、与本卡顿主链无关。本层现状：SSE 保活仍是 `asyncio.wait_for(queue.get(), timeout=15.0)`（`src/crescent/web/stream_manager.py::StreamRequestManager.consume()`），未见 1.5s 阈值。
- **子 Agent 流式事件走 delegation 路径**：属 06 文档 §13.5 的范围外条目，本篇不重复评估。

> 本节由原「问题修复分析」目录的同名文档并入（2026-10-17）。
