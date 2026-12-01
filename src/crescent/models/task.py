"""Task and AgentLoop models."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

#: 单轮工具调用上限（Multi-Tool-Call per Turn）。
#:
#: 定义在 models 层是为了让两侧都能导入而不产生 core → execution 反向依赖：
#: - 执行侧截断：`execution/agent_parts/response_parser.py::ResponseParserMixin._plan_tool_calls()`
#:   （`calls[:MAX_TOOLS_PER_LOOP]` + 回灌 notice，让 LLM 下一轮继续）；
#: - 提示词侧告知：`core/tool_dialects/base.py::ToolDialect.max_tools_rule()`
#:   （TextDialect / XMLDialect / NativeDialect 共用同一句，模型据此规划单轮调用数）。
#:
#: 常量未配置化（doc 09 D4 后置），改上限只改这一处。
MAX_TOOLS_PER_LOOP = 10


class TaskStatus(StrEnum):
    """任务生命周期状态。"""

    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # 原生方言 delegation：父任务已提交异步子 Agent，等待全部子任务终态后由
    # DelegationWatcher 唤醒新的汇总 agent_loop（设计大纲 §4.5.2）
    WAITING_CHILDREN = "waiting_children"


@dataclass
class CompressResult:
    """上下文压缩结果 — 存储在 AgentLoop.compress 中。"""

    success: bool = False
    result: str = ""  # 摘要文本 或 "rule_trim_only"
    loop_range: str = ""  # 被压缩的循环范围，如 "Loop 1-5"


@dataclass
class AgentLoop:
    """Agent 单轮循环记录（一次 LLM 调用及其控制结果）。

    单轮可能包含多个工具调用（Multi-Tool-Call per Turn）：`executes` 是权威
    列表（按执行顺序），`execute` 保留为首条的快捷视图，供存量只读方继续使用。
    """

    loop_id: str = ""
    loop_index: int = 0
    # {"thinking": str, "result": str, "result_finish": bool | None}
    #   result      = 本轮面向用户的回复段（ANSWER）
    #   result_finish = 该回复段是否被模型标注为「最终交付」（[[ANSWER finish=Y]]）
    #                   True/False/None（None = 未标注或存量格式，一律不推断为 Y）。
    #                   它是**标注**不是终止判据——终止仍看本轮有无工具调用；
    #                   `_finalize_task` 扫全量取最后一条 True 作为交付物。
    #                   result_finish 与 result 同存一个 dict，随 thinking 一起
    #                   序列化/还原（stores/task.py 整体取 thinking），不额外建字段。
    thinking: dict = field(default_factory=dict)
    execute: dict = field(
        default_factory=dict
    )  # 首条执行的快捷视图（== executes[0]）
    # 本轮全部工具执行，按执行顺序：
    # [{"tool_name": str, "tool_params": dict, "tool_result": str,
    #   "success": bool, "error": str, "call_index": int}, ...]
    executes: list[dict] = field(default_factory=list)
    # 异步子任务分发；与普通工具执行严格分离。
    delegations: list[dict] = field(default_factory=list)
    waiting_children: bool = False
    compress: CompressResult | None = None
    summary: str = ""  # 本轮 summary（进展总结段内容）
    blob_refs: list[str] = field(default_factory=list)  # 关联的 blob 引用
    token_usage: int = 0  # total_tokens（兼容旧数据）
    prompt_tokens: int = 0  # 本轮 LLM 调用的输入 token 数（即上下文长度）
    completion_tokens: int = 0  # 本轮 LLM 调用的输出 token 数
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    force_stop: bool = False  # 是否因循环检测需要强制停止（下一轮注入提示）
    # 强停原因（context_manager 按此渲染不同话术）：
    # "repeat"（工具自报停止信号）/ "zero_gain"（连续零增益轮）/
    # "failure"（失败风暴）/ "overuse"（单工具超硬上限）
    force_stop_reason: str = ""
    # 循环守卫软警告（连续零增益轮达到警告级时填充，下一轮注入；
    # 先于强停的升级缓冲，给模型自行收敛的机会）
    stuck_warning: str = ""
    # 本轮 LLM 调用的 finish_reason（"stop" / "length" / "tool_calls"…）。
    # "length" 表示服务端在 completion 预算耗尽处结束输出（reasoning 与 content
    # 共享同一预算），是「结果被截断」与「循环保护终止」的区分依据
    # （docs/设计文档/执行层.md）。
    finish_reason: str = ""


def loop_executes(loop: AgentLoop) -> list[dict]:
    """读取本轮的**全部**工具执行，兼容旧数据。

    新数据走 `executes`；旧数据（只有 `execute`）退化为单元素列表。
    全站读写本轮执行记录都应走此函数——直接读 `loop.execute` 会漏掉
    单轮多调用场景下的第 2 个及之后的调用。
    """
    executes = getattr(loop, "executes", None)
    if executes:
        return list(executes)
    if isinstance(loop.execute, dict) and loop.execute:
        return [loop.execute]
    return []


def agent_loop_to_dict(loop: AgentLoop) -> dict:
    """AgentLoop → 前端展示用 dict（全站唯一映射，避免多份不一致实现）。

    tool_params 统一输出为 dict（不再 JSON 串化），tool_result 归一为字符串。
    单轮多调用时 `tool_name` 等字段取首条（向后兼容），完整列表见 `executes`。
    """
    thinking_text = loop.thinking.get("thinking", "") if isinstance(loop.thinking, dict) else ""
    thinking_result = loop.thinking.get("result", "") if isinstance(loop.thinking, dict) else ""
    raw_finish = loop.thinking.get("result_finish") if isinstance(loop.thinking, dict) else None
    all_execs = loop_executes(loop)
    exec_dict = all_execs[0] if all_execs else {}
    return {
        "loop_id": loop.loop_id,
        "loop_index": loop.loop_index,
        "thinking_text": thinking_text,
        "thinking_result": thinking_result,
        # 该轮回复段的交付标注（True=最终交付 / False=过程说明 / None=未标注）。
        # 后端 `_resolve_final_result` 据此取交付物（最后一条 True）。
        # 前端**当前不消费**：气泡一律按事件顺序线性渲染，不区分过程与交付
        # （任务是否完成由独立的 done 事件判定）；该字段保留让 API 自描述。
        "result_finish": raw_finish if isinstance(raw_finish, bool) else None,
        # 上下文回灌依赖的两个别名：result（本轮最终回复段）与 summary（进展总结段）。
        # 旧版在 _load_session_context 里手写一份形状时遗漏它们，导致前序任务
        # 回灌丢失进展/结论，现统一到本映射。
        "result": thinking_result,
        "summary": getattr(loop, "summary", "") or "",
        "tool_name": exec_dict.get("tool_name", ""),
        "tool_params": exec_dict.get("tool_params", {}),
        "tool_result": str(exec_dict.get("tool_result", "")),
        "tool_success": exec_dict.get("success", False),
        "has_execute": bool(all_execs),
        "executes": all_execs,  # 本轮全部执行（单调用时长度 1）
        "delegations": list(getattr(loop, "delegations", None) or []),
        "waiting_children": bool(getattr(loop, "waiting_children", False)),
        "token_usage": loop.token_usage,
        # 本轮真实输入 tokens（usage 口径）：折叠触发判定按「上一轮真实值」
        # 而非估算，前序任务回灌的 dict 形态（_shape_loop）需携带该字段
        "prompt_tokens": loop.prompt_tokens,
        "timestamp": loop.timestamp,
    }


@dataclass
class ExecutionSummary:
    """任务执行摘要 — 存储在任务元数据中，替代完整的 agent_loops。"""

    total_loops: int = 0
    tools_used: list[str] = field(default_factory=list)
    last_loop_index: int = -1
    final_thinking: str = ""  # 最后一轮的思考结果


@dataclass
class Task:
    """任务定义 — 系统核心数据结构。"""

    workspace_id: str
    task_id: str = ""
    user_id: str = ""
    session_id: str = ""
    description: str = ""
    status: TaskStatus = TaskStatus.PENDING
    agent_type: str = "task"  # "task" | "sub_task"
    sub_tasks: list[dict] = field(default_factory=list)
    agent_loops: list[AgentLoop] = field(default_factory=list)  # 运行时使用，不持久化到任务元数据
    parent_id: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())
    completed_at: str | None = None
    result: str | None = None
    error: str | None = None
    total_tokens: int = 0
    metadata: dict = field(default_factory=dict)
    execution_summary: ExecutionSummary | None = None  # 持久化到任务元数据的摘要
