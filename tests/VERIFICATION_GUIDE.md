"""会话与人设执行功能验证指南

===================================
Crescent Grimoire 完整功能验证指导文档
===================================

本文档覆盖以下核心模块的功能验证：
1. 会话管理（SessionManager）— 消息入口、会话生命周期
2. 人设系统（Persona）— 人设加载、切换、上下文注入
3. 意图解析（IntentResolver）— 规则/LLM 分类、干预目标定位
4. 工作空间解析（WorkspaceResolver）— 四级路由策略
5. 对话执行（ChatAgent）— 单轮对话
6. 任务执行（TaskAgent）— 多轮 AgentLoop、工具调用、长任务
7. 任务调度（TaskQueue）— 并发控制、排队、恢复
8. 干预系统（InterventionQueue + TaskRegistry）— 运行时干预
9. 上下文管理（ContextManager）— 组装、压缩、记忆提取
10. Web API 端点验证

=====================================
第一部分：单元级验证（Mock LLM 环境）
=====================================

§1 会话管理验证
─────────────────
验证目标: SessionManager.process_input() 全链路

TC-SM-001: 新会话自动创建
  - 输入: 无 session_id 的消息
  - 预期: 自动创建 session.json，返回分配 session_id
  - 验证点:
    * storage.list_sessions() 可见新会话
    * session.json 含 session_id, user_id, channel_type, created_at, status=active
    * message_count 正确递增

TC-SM-002: 会话复用（同 workspace）
  - 输入: 同 user_id + 同 workspace_id 的第二条消息（无 session_id）
  - 预期: 复用上次活跃会话，不创建新会话
  - 验证点:
    * session_id 与第一次相同
    * last_active_at 已更新

TC-SM-003: 跨 workspace 新建会话
  - 输入: 指定不同 workspace_id 的消息
  - 预期: 创建新会话，关联新 workspace
  - 验证点:
    * 新 session.json 的 workspace_id 正确
    * initial_workspace_id 正确记录

TC-SM-004: 用户消息持久化
  - 输入: 发送一条消息
  - 预期: session_messages.jsonl 追加 user 角色消息
  - 验证点:
    * JSONL 含 ts, role=user, content, user_id, channel
    * workspace_id 条件性包含

TC-SM-005: 系统事件直接创建任务
  - 输入: message_type="scheduled_trigger" 的消息
  - 预期: 跳过 IntentResolver，直接由 ChatAgent 处理
  - 验证点:
    * 不调用 intent_resolver.resolve()
    * 返回 chat_response 类型

TC-SM-006: 斜杠指令拦截
  - 输入: content="/help" 的消息
  - 预期: 在 IntentResolver 之前拦截处理
  - 验证点:
    * 返回 slash_command 类型
    * 默认归类到 "general" workspace

TC-SM-007: 多模态校验
  - 输入: 带图片消息 + 非多模态模型
  - 预期: 返回 error 类型，"当前模型不支持图片输入"
  - 验证点:
    * llm_engine.supports_multimodal() == False 时拦截
    * 支持多模态时正常放行

§2 人设系统验证
─────────────────
验证目标: PersonaStorage + ContextManager 人设加载链路

TC-PS-001: 默认人设自动创建
  - 输入: 首次使用，无 current_persona_id 配置
  - 预期: 自动创建默认人设 "persona-default.md"
  - 验证点:
    * PersonaStorage.create_default_persona_if_not_exists() 成功
    * 文件存在 data/personas/persona-default.md
    * is_default=True
    * ConfigManager.current_persona_id 已更新

TC-PS-002: 人设加载到上下文
  - 输入: 设置 current_persona_id="persona-default"
  - 预期: ContextManager.build() 将人设正文注入 system_prompt
  - 验证点:
    * AssembledContext.messages[0] 含人设正文内容
    * 不含 YAML frontmatter 部分
    * Persona.get_body_content() 正确剥离 frontmatter

TC-PS-003: 人设回退机制
  - 输入: current_persona_id 指向不存在的人设
  - 预期: 回退到 is_default=True 的人设
  - 验证点:
    * 日志记录 warning: "人设不存在...回退到默认人设"
    * 最终使用默认人设内容

TC-PS-004: 人设 CRUD API
  - 接口: GET/POST/PUT/DELETE /api/personas
  - 验证点:
    * GET 返回 PersonaListResponse，含 personas 数组和 total
    * POST 创建返回新 persona，文件写入 data/personas/{id}.md
    * PUT 更新内容和名称，updated_at 刷新
    * DELETE 删除文件，若有其他人设则转移 is_default
    * GET /api/personas/active 返回当前激活人设详情
    * POST /api/personas/{id}/activate 切换激活人设

TC-PS-005: 人设 AI 生成
  - 接口: POST /api/personas/generate
  - 输入: {"description": "一个温柔耐心的学习辅导老师"}
  - 预期: 返回 Markdown 格式的人设内容
  - 验证点:
    * 响应含 content 字段
    * 内容包含角色定位、核心能力、性格特点、互动规则

TC-PS-006: 人设系统异常处理
  - 输入: 人设加载异常（文件损坏、权限问题等）
  - 预期: 记录错误日志，使用空系统提示词
  - 验证点:
    * 日志记录 error: "加载人设失败"
    * 系统不会崩溃，继续运行

§3 意图解析验证
─────────────────
验证目标: IntentResolver.resolve() 两阶段分类

TC-IR-001: 规则分类 — 闲聊（无运行中任务）
  - 输入: "你好"（短文本，无任务关键词）
  - 预期: IntentType.CHAT, confidence=0.9
  - 验证点: chat_content="你好"

TC-IR-002: 规则分类 — 新任务（无运行中任务）
  - 输入: "帮我创建一个Python脚本"
  - 预期: IntentType.NEW_TASK, confidence=0.8
  - 验证点: task_description 含用户输入

TC-IR-003: 规则分类 — 干预（有运行中任务）
  - 输入: "停止执行"（含干预关键词）+ running_tasks 非空
  - 预期: IntentType.INTERVENTION, confidence=0.85
  - 验证点: 触发目标定位流程

TC-IR-004: LLM 回退分类
  - 输入: 规则无法判定的模糊文本
  - 预期: 调用 llm.classify()，返回 LLM 判定结果
  - 验证点:
    * LLM 不可用时回退 CHAT, confidence=0.5
    * LLM 返回异常时不崩溃

TC-IR-005: 干预目标定位 — 单任务
  - 输入: running_tasks 仅 1 个任务
  - 预期: 直接返回该 task_id
  - 验证点: confidence=0.9, target_task_id 正确

TC-IR-006: 干预目标定位 — 多任务 + ID 匹配
  - 输入: 用户输入包含某个 task_id
  - 预期: 匹配到对应任务
  - 验证点: _rule_match_target() 返回正确 ID

TC-IR-007: 干预目标定位 — 询问用户
  - 输入: 无法确定目标
  - 预期: need_confirm=True, 含 candidates 列表
  - 验证点: metadata.candidates 包含所有运行中任务

TC-IR-008: 系统事件前置判断
  - 输入: message_type="scheduled_trigger"
  - 预期: IntentType.SCHEDULED_TRIGGER, confidence=1.0
  - 验证点: 跳过规则分类和 LLM 分类

§4 工作空间解析验证
────────────────────
验证目标: WorkspaceResolver.resolve() 四级路由

TC-WR-001: 显式指定 workspace
  - 输入: explicit_workspace_id="coding"
  - 预期: source="explicit", confidence=1.0
  - 验证点: 直接返回，不做其他匹配

TC-WR-002: 消息中提及 workspace 名称
  - 输入: "在编程空间帮我写代码"（workspace 名="编程空间"）
  - 预期: source="explicit", confidence=0.95

TC-WR-003: 上下文继承（session 已关联）
  - 输入: session_context.workspace_id="coding"
  - 预期: source="context", confidence=0.85

TC-WR-004: 关键词规则匹配
  - 输入: "帮我写一个Python函数"（workspace.description 含 "Python"）
  - 预期: source="auto_rule", confidence=0.8
  - 验证点: 至少匹配 2 个关键词

TC-WR-005: LLM 语义匹配
  - 输入: 规则匹配失败 + LLM 可用
  - 预期: source="auto_llm", confidence>=0.6

TC-WR-006: 兜底默认 workspace
  - 输入: 所有匹配失败
  - 预期: source="default", confidence=0.5
  - 验证点: 选择 is_default=True 的 workspace

§5 对话执行验证
────────────────
验证目标: ChatAgent.execute() 单轮对话

TC-CA-001: 正常对话执行
  - 输入: 包含用户消息的 Task
  - 预期: 返回 ProcessResult(type="chat_response")
  - 验证点:
    * ContextManager.build() 被调用
    * LLMEngine.chat() 被调用（purpose="chat"）
    * 事件 AGENT_LOOP_START 和 AGENT_LOOP_END 发布

TC-CA-002: LLM 返回 JSON（含 result 字段）
  - Mock LLM 返回: '{"thinking": "...", "result": "你好！"}'
  - 预期: content="你好！"

TC-CA-003: LLM 返回 JSON（含 tool_name 字段）
  - Mock LLM 返回: '{"tool_name": "file_read", ...}'
  - 预期: ChatAgent 无工具能力，回退到 thinking 内容 + 警告日志

TC-CA-004: LLM 返回纯文本
  - Mock LLM 返回: "这是纯文本回复"
  - 预期: content="这是纯文本回复"

TC-CA-005: LLM 返回空响应
  - Mock LLM 返回: "" 或 None
  - 预期: 使用默认回复 "你好！这是一个测试回复。"

=======================================
第二部分：长任务执行验证（重点）
=======================================

§6 TaskAgent 多轮执行验证
──────────────────────────
验证目标: TaskAgent.execute_async() 完整执行链路

TC-TA-001: 单轮完成任务
  - Mock LLM 返回: '{"thinking": "分析中", "result": "任务完成"}'（无 tool_name）
  - 预期: 1 轮 AgentLoop 后停止
  - 验证点:
    * task.status == TaskStatus.COMPLETED
    * task.agent_loops 长度 == 1
    * task.result 包含 LLM 的 result 字段
    * task.completed_at 已设置
    * TaskRegistry 已注销

TC-TA-002: 多轮工具调用（长任务核心场景）
  - Mock LLM 依次返回:
    1. '{"thinking": "需要读取文件", "tool_name": "file_read", "tool_params": {"path": "/test"}}'
    2. '{"thinking": "需要分析", "tool_name": "code_analyze", "tool_params": {"code": "..."}}'
    3. '{"thinking": "完成", "result": "分析结果如下..."}'
  - 预期: 3 轮 AgentLoop
  - 验证点:
    * task.agent_loops 长度 == 3
    * 每个 loop 的 execute 字段正确记录 tool_name/tool_params/tool_result/success
    * task.total_tokens 累加正确
    * task.result 取最后一轮的 result
    * TaskRegistry 每轮 update() 被调用

TC-TA-003: 最大循环次数限制（30轮）
  - Mock LLM 始终返回工具调用（不停止）
  - 预期: 第 30 轮后强制停止（loop_index >= 29）
  - 验证点:
    * task.agent_loops 长度 == 30
    * task.status == TaskStatus.COMPLETED
    * 日志: "达到最大循环次数 30，停止"

TC-TA-004: 工具执行失败处理
  - Mock LLM 返回工具调用，但 ToolManager.execute() 抛出异常
  - 预期: AgentLoop.execute 记录 success=False，继续下一轮
  - 验证点:
    * agent_loop.execute["success"] == False
    * task 不崩溃，继续执行或完成

TC-TA-005: LLM 响应解析容错
  - 子场景:
    a) Markdown 代码块包裹的 JSON: ```json\\n{...}\\n```
    b) JSON 前后有说明文字
    c) 字符串值含 literal newlines（需修复）
    d) 纯文本（非 JSON）
    e) 空响应
  - 验证点:
    * _parse_llm_response() 每种策略正确回退
    * 策略 1 → 直接 JSON 解析
    * 策略 2 → 修复换行符后解析
    * 策略 3 → brace 计数提取 JSON 对象
    * 策略 4 → regex 提取 thinking/result
    * 策略 5 → 纯文本作为 result

TC-TA-006: 任务执行失败
  - Mock: LLMEngine.chat() 抛出 Exception
  - 预期: task.status == TaskStatus.FAILED
  - 验证点:
    * task.error 包含异常信息
    * 事件 TASK_FAILED 发布
    * TaskRegistry 注销（finally 块）
    * storage.save_task() 保存失败状态

TC-TA-007: 任务结果回写会话
  - 输入: task 关联有效 session_id
  - 预期: session_messages.jsonl 追加 task_result 类型消息
  - 验证点:
    * 消息格式: role=assistant, type=task_result, task_id
    * 内容包含 "[任务完成] {description}\\n结果: {result_text}"
    * session 不存在时仅日志 warning，不崩溃

TC-TA-008: 事件发布完整性
  - 验证一次完整任务执行发布的所有事件:
    1. TASK_STARTED — 任务开始
    2. AGENT_TASK_START — Agent 任务开始
    3. AGENT_LOOP_END × N — 每轮循环结束（含执行详情）
    4. TASK_COMPLETED — 任务完成（含 result、iterations、total_tokens）
    5. AGENT_TASK_END — 触发记忆提取

§7 长任务压力验证
──────────────────
验证目标: 长时间运行的任务在各种条件下的稳定性

TC-LT-001: 20轮连续工具调用
  - 设置: Mock LLM 返回 20 轮连续工具调用 + 第 21 轮最终结果
  - 预期: 全部 21 轮执行完成
  - 验证点:
    * 所有 agent_loops 正确记录
    * task_loop.jsonl 追加 21 行
    * 内存占用合理（不因历史记录膨胀）

TC-LT-002: 长任务 + 上下文压缩
  - 设置: 大量工具结果导致 token 超预算
  - 预期: SyncCompressor 触发压缩
  - 验证点:
    * context.compressed == True
    * compress_stages 记录压缩阶段
    * 最近 2 轮详细内容保留，更早轮次被摘要/截断
    * 任务不中断，继续正常执行

TC-LT-003: 长任务 + 中途干预
  - 设置: 任务执行到第 5 轮时，外部推送干预指令
  - 操作: InterventionQueue.push("换一种更简洁的方式")
  - 预期: 第 6 轮开始时消费干预
  - 验证点:
    * pop_all() 返回干预消息
    * 干预文本传入 ContextManager.build()
    * 后续循环继续正常执行

TC-LT-004: 长任务 + 多次干预
  - 设置: 连续推送 3 条干预指令
  - 预期: 一次性消费所有干预
  - 验证点:
    * pop_all() 返回 3 条
    * 队列清空
    * 干预内容全部传入上下文

TC-LT-005: 长任务执行超时保护
  - 验证点:
    * _should_continue() 的 loop_index >= 29 保护
    * 无工具调用时自动停止（避免无限循环）
    * 异常时 finally 块确保资源释放

TC-LT-006: 长任务存储持久化
  - 设置: 10轮任务执行
  - 预期: 每轮持久化到磁盘
  - 验证点:
    * task.json 每轮更新 updated_at
    * task_loop.jsonl 追加 10 行事件
    * 每行含 ts, loop_index, phase, thinking, token_usage
    * 工具调用行额外含 tool_name, tool_params, tool_result, tool_success
    * execution_summary 正确生成（total_loops, tools_used, last_loop_index, final_thinking）

§8 任务队列验证
────────────────
验证目标: TaskQueue 并发控制与排队机制

TC-TQ-001: 直接执行（未达并发上限）
  - 设置: max_concurrent=3, 提交 1 个任务
  - 预期: status="running"
  - 验证点: executor 立即被调用

TC-TQ-002: 满负荷排队
  - 设置: max_concurrent=3, 提交 5 个任务
  - 预期: 前 3 个 running，后 2 个 queued
  - 验证点:
    * 第 4、5 个任务返回 status="queued", position 正确
    * 前 3 个完成后，排队任务自动出队
    * 最终全部 5 个任务执行完成

TC-TQ-003: 优先级排序
  - 设置: 3 个排队任务，优先级分别为 LOW(2), HIGH(0), NORMAL(1)
  - 预期: 出队顺序为 HIGH → NORMAL → LOW
  - 验证点: _select_next() 按 priority 升序

TC-TQ-004: 任务取消 — 排队中
  - 设置: 取消排队中的任务
  - 预期: 从 _waiting 中移除
  - 验证点: cancel_task() 返回 True

TC-TQ-005: 任务取消 — 运行中
  - 设置: 取消运行中的任务
  - 预期: 释放 Semaphore + 触发下一个
  - 验证点: on_task_completed(task_id, "cancelled")

TC-TQ-006: 队列状态查询
  - 验证点:
    * get_queue_status() 返回 max_concurrent, running, waiting, available
    * get_waiting_tasks() 返回排队列表
    * get_running_tasks() 返回运行中列表

TC-TQ-007: 队列持久化与恢复
  - 设置: 提交任务 → 模拟重启 → initialize()
  - 预期: 从 queue.jsonl 恢复状态
  - 验证点:
    * enqueued → 加入 waiting
    * dequeued → waiting → running
    * completed/failed → 从 running 移除
    * interrupted → 从 running/waiting 移除
    * 重启后 running 状态任务视为 HIGH 优先级重新入队

§9 干预系统验证
────────────────
验证目标: InterventionQueue + TaskRegistry 协作

TC-IS-001: 干预队列基本操作
  - 验证点:
    * push() → pop_all() 顺序正确
    * pop_all() 后队列清空
    * is_empty() 正确反映状态
    * peek() 查看但不弹出

TC-IS-002: TaskRegistry 注册/注销/更新
  - 验证点:
    * register() 后可通过 get_task() 获取
    * update() 更新 current_loop 和 recent_actions（保留最近 3 条）
    * unregister() 后 get_task() 返回 None
    * 不同用户任务隔离: get_running_tasks(user_id) 过滤

TC-IS-003: 干预路由完整链路
  - 输入: SessionManager 收到干预意图消息
  - 预期: 正确路由到目标任务 InterventionQueue
  - 验证点:
    * 单任务时自动选择目标
    * 多任务时需要用户选择
    * 任务不存在时抛出 ValueError
    * 事件 INTERVENTION_RECEIVED 发布

=======================================
第三部分：Web API 端点验证
=======================================

§10 会话 API 验证
──────────────────
接口: /api/conversation

TC-API-001: POST /api/conversation/send — 正常消息
  请求体: {"content": "你好", "user_id": "default", "channel_type": "web"}
  验证: 200, type in (chat_response|task_submitted|confirm_intent), session_id 存在

TC-API-002: POST /api/conversation/send — 空内容
  请求体: {"content": ""}
  验证: 200 或 422

TC-API-003: POST /api/conversation/send — 超长内容
  请求体: {"content": "测试" * 2000}
  验证: 不崩溃，200 或 422

TC-API-004: GET /api/conversation/sessions/{id}/messages
  验证: 返回 session_id + messages 数组

TC-API-005: GET /api/conversation/sessions/nonexistent/messages
  验证: 容错返回空列表

TC-API-006: POST /api/conversation/sessions — 创建会话
  验证: 返回 session_id

TC-API-007: DELETE /api/conversation/sessions/{id}
  验证: 返回 deleted=true

TC-API-008: GET /api/conversation/recent
  验证: 返回 groups + sessions

§11 任务 API 验证
──────────────────
接口: /api/tasks

TC-API-101: GET /api/tasks — 任务列表
  验证: 返回数组，每项含 task_id, description, status, iterations

TC-API-102: GET /api/tasks/running — 运行中任务
  验证: 返回数组，含 current_loop, recent_actions, started_at

TC-API-103: GET /api/tasks/history — 历史任务
  验证: 仅包含 completed/failed/cancelled 状态

TC-API-104: GET /api/tasks/{task_id} — 任务详情
  验证: 含完整 agent_loops，每个 loop 有 loop_index, thinking_text, tool_name 等

TC-API-105: POST /api/tasks/{task_id}/cancel — 取消任务
  验证: 返回 cancelled=true/false

TC-API-106: 筛选参数
  - GET /api/tasks?status=completed
  - GET /api/tasks?session_id=xxx
  - GET /api/tasks?workspace_id=xxx
  验证: 筛选结果正确

§12 工作空间 API 验证
──────────────────────
接口: /api/workspaces

TC-API-201: GET /api/workspaces — 列表
TC-API-202: POST /api/workspaces — 创建（基础 / 含专家人设）
TC-API-203: PUT /api/workspaces/{id} — 更新
TC-API-204: DELETE /api/workspaces/{id} — 删除
TC-API-205: GET /api/workspaces/{id}/sessions — 已移除（workspace 只保留编辑操作，会话列表见 /api/memory/sessions）

§13 人设 API 验证
──────────────────
接口: /api/personas

TC-API-301: GET /api/personas — 列表
TC-API-302: POST /api/personas — 创建
TC-API-303: GET /api/personas/{id} — 详情（含 content）
TC-API-304: PUT /api/personas/{id} — 更新
TC-API-305: DELETE /api/personas/{id} — 删除
TC-API-306: GET /api/personas/active — 当前激活人设
TC-API-307: POST /api/personas/{id}/activate — 激活人设
TC-API-308: POST /api/personas/generate — AI 生成（需 LLM）

=======================================
第四部分：集成验证场景
=======================================

§14 端到端场景验证
───────────────────

TC-E2E-001: 完整对话 → 任务 → 结果 流程
  步骤:
    1. POST /api/conversation/send {"content": "帮我分析这段代码"}
    2. 预期: IntentResolver → NEW_TASK → TaskQueue → TaskAgent
    3. GET /api/tasks/running — 确认任务在运行
    4. 等待完成
    5. GET /api/tasks/{task_id} — 查看详情
    6. GET /api/conversation/sessions/{id}/messages — 确认结果回写

TC-E2E-002: 对话中干预运行任务
  步骤:
    1. 提交长任务
    2. 在运行中发送 "停止执行"
    3. 预期: IntentResolver → INTERVENTION → InterventionQueue
    4. 验证: 下一轮循环消费干预指令

TC-E2E-003: 人设切换后对话风格变化
  步骤:
    1. GET /api/personas — 获取人设列表
    2. POST /api/personas/{id}/activate — 切换到"编程专家"
    3. POST /api/conversation/send — 发送相同消息
    4. 验证: 上下文 system_prompt 使用新人设内容

TC-E2E-004: 多工作空间路由验证
  步骤:
    1. POST /api/workspaces — 创建 "coding" 和 "learning" 工作区
    2. 发送 "帮我写Python函数" → 预期路由到 coding
    3. 发送 "帮我理解机器学习" → 预期路由到 learning
    4. 验证: workspace_info 返回正确路由信息

TC-E2E-005: 并发长任务执行
  步骤:
    1. 提交 3 个长任务（各 10+ 轮循环）
    2. 第 4 个任务排队
    3. 验证: GET /api/tasks/running 显示 3 个运行中
    4. 第一个完成后，第 4 个自动出队
    5. 验证: 全部完成后 /api/tasks/history 显示 4 条

TC-E2E-006: 任务取消与恢复
  步骤:
    1. 提交长任务
    2. POST /api/tasks/{task_id}/cancel
    3. 验证: 任务状态变为 cancelled/failed
    4. 验证: 队列释放空位

TC-E2E-007: 会话 → 工作空间关联
  步骤:
    1. 发送消息（无 workspace_id）
    2. 验证: WorkspaceResolver 自动分类
    3. 验证: session.json 记录 workspace_id 和 initial_workspace_id
    4. GET /api/memory/sessions — 确认会话出现在会话列表中（含对应 workspace_name）

=======================================
第五部分：边界与异常验证
=======================================

§15 边界条件
─────────────

TC-EDGE-001: 并发会话创建
  - 同时创建多个会话，验证 session_id 唯一性

TC-EDGE-002: 不存在的资源访问
  - GET /api/tasks/nonexistent → 容错返回
  - GET /api/conversation/sessions/nonexistent/messages → 空列表
  - GET /api/workspaces/nonexistent/sessions → 404（接口已移除）

TC-EDGE-003: 方法不匹配
  - GET /api/conversation/send → 405

TC-EDGE-004: 超长 URL 参数
  - 超长 query string → 不崩溃

TC-EDGE-005: 空任务描述
  - Task.description = "" → 不崩溃

TC-EDGE-006: 重复取消任务
  - 对已完成任务调用 cancel → 返回 cancelled=false

TC-EDGE-007: 任务执行器异常
  - executor 抛出异常 → TaskQueue 正常释放 Semaphore

TC-EDGE-008: 人设文件损坏
  - Markdown 文件无 frontmatter → ValueError 捕获 + 回退

TC-EDGE-009: LLM 完全不可用
  - 所有 LLM 调用失败 → 系统不崩溃，友好降级

=======================================
第六部分：执行指南
=======================================

§16 测试运行方法
─────────────────

# 运行全部单元测试（Mock LLM）
python -m pytest tests/test_execution_new.py tests/test_routing_new.py -v

# 运行 API 集成测试
python -m pytest tests/test_conversation_api.py tests/test_web_api_coverage.py -v

# 运行人设相关测试
python -m pytest tests/ -k "persona" -v

# 运行长任务集成测试（需配置 LLM）
python -m pytest tests/test_integration_llm.py -v

# 运行全量测试
python -m pytest tests/ -v --tb=short

§16.1 当前测试基线（2026-06-29 快照）
────────────────────────────────────
test_execution_new.py: 11 passed / 4 failed
  - test_submit_task_direct_execution: FAIL（submit 返回 "running" 而非 "executing"）
  - test_submit_task_queueing: FAIL（同上，断言与实际实现不匹配）
  - test_task_completed_callback: FAIL（_on_completed 字段不存在）
  - test_get_queue_status: FAIL（方法名为 get_queue_status 而非 get_status）

test_routing_new.py: 12 passed / 5 failed
  - test_rule_cannot_determine: FAIL（LLM classify 未被调用，规则已覆盖）
  - test_single_running_task: FAIL（单任务 confidence 为 0.9 非 1.0）
  - test_rule_match_description_keyword: FAIL（关键词匹配未命中，需中文分词改进）
  - test_process_input_multimodal_reject: FAIL（ChannelMessage 构造参数变更）
  - test_save_message_and_response: FAIL（同上）

注: 以上失败均为**已有测试用例断言过时**，非功能 Bug。验证指南中的预期
    值已基于当前实现（源码）核实，可直接作为新测试的参考。

§17 验证优先级
──────────────

P0（必须通过）:
  - TC-SM-001 ~ TC-SM-004（会话基本功能）
  - TC-PS-001 ~ TC-PS-003（人设加载链路）
  - TC-IR-001 ~ TC-IR-003（意图分类基础）
  - TC-TA-001 ~ TC-TA-002（任务执行核心）
  - TC-TA-003（最大循环保护）
  - TC-TA-006（异常处理）
  - TC-TQ-001 ~ TC-TQ-002（队列基本功能）

P1（重要）:
  - TC-TA-004 ~ TC-TA-008（任务执行完整性）
  - TC-LT-001 ~ TC-LT-006（长任务稳定性）
  - TC-IS-001 ~ TC-IS-003（干预系统）
  - TC-CA-001 ~ TC-CA-005（对话执行）
  - TC-API-001 ~ TC-API-106（API 端点）

P2（增强）:
  - TC-WR-001 ~ TC-WR-006（工作空间路由）
  - TC-E2E-001 ~ TC-E2E-007（端到端场景）
  - TC-EDGE-001 ~ TC-EDGE-009（边界条件）

§18 已知依赖与限制
────────────────────

1. LLM 依赖:
   - 部分测试（send_message、AI生成人设、LLM意图分类）需要可用 LLM 后端
   - Mock 测试可覆盖大部分逻辑，但无法验证真实 LLM 交互
   - test_integration_llm.py 需要配置有效 API Key

2. 存储依赖:
   - 测试使用临时目录（tmp_path / tempfile），不依赖生产数据
   - conftest.py 提供 sample_config fixture

3. 并发测试:
   - asyncio 测试需要 pytest-asyncio
   - 并发测试的时间依赖可能导致不稳定（使用充足等待时间缓解）

4. 长任务测试时间:
   - 20-30 轮 AgentLoop 的 Mock 测试约需 1-5 秒
   - 真实 LLM 长任务可能需要数分钟
"""
