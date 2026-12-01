"""TaskAgent — 任务代理（组合门面）。

处理复杂多步骤任务，通过多轮 AgentLoop 迭代完成。
每轮循环: 检查干预 → 组装上下文 → Plugin 钩子 → LLM 调用 → 工具执行 → 保存结果。

拆分（docs/审查与方案/未实现项重构方案.md E2）：领域实现按组件分布于 execution/agent_parts/ 各 Mixin：
- LoopGuardMixin         循环终止 / 卡死 / 工具过度使用启发式
- ResponseParserMixin    LLM 响应解析 / 工具调用执行 / 调试日志
- ResultPersisterMixin   循环结果 / pinned / 会话写回 / 终态 IO
- SubTaskExecutorMixin   子任务派发 / 批量执行 / 反馈格式化
本类保留循环编排（execute_stream / _execute_loop_stream）与依赖装配。

调用链路:
    TaskQueue → TaskAgent.execute_stream(task)
    → TaskRegistry.register(task_id)
    → loop AgentLoop:
        → InterventionQueue.pop_all()
        → PluginManager.fire(on_loop_start)
        → ContextPipeline.assemble(task)   # 组装 + 压缩，模式由工作区配置决定
        → PluginManager.fire(on_llm_request / on_llm_response)
        → ToolManager.execute_tool(name, params)
        → PluginManager.fire(on_tool_call / on_tool_result)
        → save_loop_results()
        → PluginManager.fire(on_loop_end)
    → PluginManager.fire(on_task_end)
    → TaskQueue.on_task_completed(task_id)

设计文档: docs/设计文档/执行层.md §2
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncGenerator, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from crescent.capability.extension.base_plugin import HookContext
from crescent.core.event_bus import EventType
from crescent.core.observability_log import truncate_middle
from crescent.core.parts import NativeStreamAggregator, SegmentIdAllocator
from crescent.execution.agent_parts import (
    LoopGuardMixin,
    ResponseParserMixin,
    ResultPersisterMixin,
    SubTaskExecutorMixin,
)
from crescent.execution.intervention_queue import InterventionMessage, InterventionQueue
from crescent.execution.xml_stream_parser import XMLStreamParser
from crescent.models.task import AgentLoop, Task, TaskStatus, loop_executes
from crescent.utils.id_generator import generate_id
from crescent.utils.request_context import clear_call_context, set_call_context

if TYPE_CHECKING:
    from crescent.capability.context.context_manager import ContextManager
    from crescent.capability.context.pipeline import ContextPipeline
    from crescent.capability.extension.plugin_manager import PluginManager
    from crescent.capability.tool.tool_manager import ToolManager
    from crescent.core.event_bus import EventBus
    from crescent.core.llm_engine import LLMEngine
    from crescent.core.tool_dialects.base import ToolDialect
    from crescent.execution.task_registry import TaskRegistry
    from crescent.storage.storage_manager import StorageManager

logger = logging.getLogger(__name__)

# CJK 统一表意文字（含扩展 A）+ 基本汉字
_CJK_RANGE = r"[\u3400-\u4dbf\u4e00-\u9fff]"
_CJK_MERGE_RE = re.compile(rf"({_CJK_RANGE})[ \t\u00a0]+({_CJK_RANGE})")
_WS_RE = re.compile(r"[ \t\u00a0]+")
_THINK_SEP_RE = re.compile(r"\s*\|\|\s*")

# ── 子任务（Sub-Task）执行原语常量 ──
SPAWN_SUB_TASKS = "spawn_sub_tasks"
_MAX_SUB_TASKS_PER_BATCH = 5
_MAX_SUB_TASK_DEPTH = 1  # depth >= 1 时禁止再 spawn

# 循环防护常量（_TOOL_HARD_LIMIT / _SIMILARITY_THRESHOLD / 分词器等）已随
# LoopGuardMixin 归口到 agent_parts/loop_guard.py，本文件不再持有。



def _make_event_framer(
    task: Task, loop_index: int, seg_offset: int
) -> Callable[[Any], dict[str, Any]]:
    """构造统一事件装帧闭包：叠加 seg_offset / loop_index / session·task id。"""

    def _prepare(evt: Any) -> dict[str, Any]:
        d = evt.to_dict() if hasattr(evt, "to_dict") else dict(evt)
        d["seg_id"] = d.get("seg_id", 0) + seg_offset
        d["loop_index"] = loop_index  # 带上当前循环轮次
        if d.get("type") == "token":
            d["session_id"] = task.session_id
            d["task_id"] = task.task_id
        return d

    return _prepare


def normalize_llm_text(text: str, kind: str = "result") -> str:
    """清理 LLM 输出中的 token 级格式噪声，提升可读性（前后端规则需保持一致）。

    - 合并连续空白（空格/制表符/不换行空格）为单个空格，不破坏既有换行
    - 去除相邻 CJK 字符之间的空格（中文 token 级分词间距，如「用 户 明 确」→「用户明确」）
    - thinking 段额外将「||」思维分隔符转为换行，使多步推理分段展示

    注意：
    - 绝不处理 <params> 内的 JSON（仅作用于 thinking / result 文本字段）
    - 归一化后的 thinking 会回灌给后续循环的上下文，反而减少噪声，对模型更友好
    """
    if not text:
        return ""
    s = _WS_RE.sub(" ", text)  # 合并空白（保留换行）
    # 迭代收敛地去除相邻 CJK 字符间的空格（避免一次正则的非重叠匹配遗漏）
    prev = None
    while prev != s:
        prev = s
        s = _CJK_MERGE_RE.sub(r"\1\2", s)
    if kind == "thinking":
        s = _THINK_SEP_RE.sub("\n", s)  # 思维分隔符 -> 换行
    return s


class TaskAgent(
    LoopGuardMixin,
    ResponseParserMixin,
    ResultPersisterMixin,
    SubTaskExecutorMixin,
):
    """任务代理 — 通过多轮 AgentLoop 完成复杂任务。

    每个 TaskAgent 实例对应一个任务，拥有独立的 InterventionQueue。

    依赖注入:
        - llm_engine: LLM 调用
        - context_manager: 上下文组装（NOTE 池等旁路能力）
        - context_pipeline: 上下文组装 + 压缩统一入口（模式由工作区配置决定）
        - tool_manager: 工具执行
        - plugin_manager: 插件钩子
        - task_registry: 运行中任务注册
        - storage_manager: 持久化
        - event_bus: 事件发布
    """

    def __init__(
        self,
        llm_engine: LLMEngine,
        context_manager: ContextManager,
        context_pipeline: ContextPipeline,
        tool_manager: ToolManager,
        plugin_manager: PluginManager,
        task_registry: TaskRegistry,
        storage_manager: StorageManager,
        event_bus: EventBus,
        max_loop_iterations: int = 30,
        loop_timeout_seconds: int = 300,
        loop_step_timeout_seconds: int = 300,
        task_queue=None,
        delegation_watcher=None,
    ) -> None:
        self._llm = llm_engine
        self._context = context_manager
        self._pipeline = context_pipeline
        self._tool_manager = tool_manager
        self._plugin_manager = plugin_manager
        self._task_registry = task_registry
        self._storage = storage_manager
        self._event_bus = event_bus
        self._intervention_queue: InterventionQueue | None = None
        # 原生 delegation：异步子 Agent 经 TaskQueue 调度、由 DelegationWatcher 唤醒
        self._task_queue = task_queue
        self._delegation_watcher = delegation_watcher
        # P1-4: 循环上限 / 超时配置化（原硬编码 29 + 死配置）
        self._max_loop_iterations = max(1, max_loop_iterations)
        self._loop_timeout_seconds = max(0, loop_timeout_seconds)
        self._loop_step_timeout_seconds = max(0, loop_step_timeout_seconds)
        # 并发纪律：本实例全进程只创建一个（bootstrap/parts/execution.py），被所有
        # 并发任务复用（delegation 同批子 Agent 亦然）。因此任何"本轮/本任务"状态
        # 都不允许挂到 self 上，必须放进每次调用新建的 per-call ``holder`` 字典
        # （见 _execute_loop_stream 的 holder["native_aggregator"] /
        # holder["native_reasoning"]）。曾把 native 聚合器挂 self，导致并发时后启动
        # 任务覆盖先启动任务的聚合器 → finish_reason 判定失配 → parsed["tool_calls"]
        # 为空 → 工具一个都不执行（docs/审查与方案/代码审查报告.md §并发）。

    async def execute_stream(
        self,
        task: Task,
        cancel_event: asyncio.Event | None = None,
        resume_event: asyncio.Event | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """流式执行任务（统一执行入口）。

        1. TaskRegistry.register(task_id)
        2. 创建 InterventionQueue
        3. 进入 AgentLoop 循环（每轮检查 cancel_event / resume_event）
        4. 完成后: TaskRegistry.unregister + TaskQueue.on_task_completed

        LLM 调用使用 stream=True，并通过 XMLStreamParser 渐进式解析标签。

        Args:
            task: 任务对象。
            cancel_event: 取消信号事件，由 TaskQueue 创建，外部 set 时终止循环。
            resume_event: 暂停/恢复信号事件，由 TaskQueue 创建，外部 clear 时
                挂起循环、set 时恢复。None 表示不支持暂停。

        Yields:
            SSE 事件字典: segment_open / token / segment_close /
            tool_start / tool_end / done / error
        """
        iq = InterventionQueue()
        self._intervention_queue = iq
        is_sub_task = self._is_sub_task(task)
        await self._prepare_task_run(task, iq, is_sub_task)

        # 未传入 resume_event 时使用恒为 set 的本地事件（不支持暂停）
        resume = self._resume_event_or_default(resume_event)

        try:
            # delegation 唤醒恢复：父任务重入队后从既有 loop 数继续（共享轮数预算，
            # 见设计大纲 §4.5.2）；首次执行时 agent_loops 为空 → 从 0 开始
            loop_index = len(task.agent_loops)
            should_continue = True
            final_result_text = ""
            loop_started_at = time.monotonic()

            while should_continue:
                outcome: dict[str, Any] = {}
                async for evt in self._run_loop_iteration(
                    task, loop_index, iq, resume, cancel_event, loop_started_at, outcome
                ):
                    yield evt
                if outcome.get("stop"):
                    break
                loop_result = outcome.get("loop_result")
                if loop_result is None:
                    # LLM 调用失败或空响应
                    break
                loop_index = outcome["loop_index"]
                should_continue = outcome["should_continue"]
                if outcome.get("finalized"):
                    final_result_text = outcome["final_result_text"]

            async for evt in self._emit_completion(task, final_result_text):
                yield evt

        except Exception as e:
            yield await self._fail_task_run(task, e)
        finally:
            await self._cleanup_task_run(task, is_sub_task)
            # 任务结束清空调用上下文，避免泄漏到后续复用同一 asyncio task 的流程
            clear_call_context()

    @staticmethod
    def _resume_event_or_default(resume_event: asyncio.Event | None) -> asyncio.Event:
        """未传入 resume_event 时返回恒为 set 的本地事件（不支持暂停）。"""
        if resume_event is not None:
            return resume_event
        resume = asyncio.Event()
        resume.set()
        return resume

    # ── 受限续写（finish=length / finish=N）（docs/设计文档/执行层.md）──────────

    #: 单任务允许的服务端截断续写次数上限（独立计数，续写轮本身按普通轮次
    #: 推进 loop_index 从而计入 max_loops）
    _MAX_LENGTH_CONTINUATIONS = 1

    #: 单任务允许的「finish=N 却零工具调用」续写次数上限（独立计数，续写轮
    #: 同样计入 max_loops）。该组合自相矛盾：模型声明「这不是交付」，却没给出
    #: 继续的路径（native/结构化模式下要继续只能发工具调用），循环会就此停住、
    #: 交付物退化成一句过程说明。只给一次机会——误标是偶发行为，反复重试只烧轮次。
    _MAX_FINISH_N_CONTINUATIONS = 1

    def _resolve_loop_finish_reason(self, holder: dict[str, Any]) -> str:
        """取本轮 LLM 调用的 finish_reason。

        优先取结构化聚合器——它消费的就是 provider 写入 finish_reason 的同一条
        流。聚合器必须从 per-call ``holder`` 取：self 上不放本轮状态，否则并发任务
        互相覆盖（见 ``__init__`` 并发纪律注释）。聚合器缺失时才回落 provider 侧记录
        （``base_openai`` 在解析非流式响应/流末 chunk 时写入）。
        """
        agg = holder.get("native_aggregator")
        if agg is not None:
            return str(getattr(agg, "finish_reason", "") or "")
        try:
            return str(self._llm.get_last_finish_reason("agent_loop") or "")
        except Exception:  # noqa: BLE001
            return ""

    def _length_continuations_used(self, task: Task) -> int:
        """本任务已使用的截断续写次数。"""
        return int(task.metadata.get("length_continuations", 0) or 0)

    def _should_continue_after_truncation(
        self,
        task: Task,
        loop_result: AgentLoop,
        should_continue: bool,
        next_loop_index: int,
        max_iterations: int,
    ) -> bool:
        """本轮是否因服务端截断需要一次受限续写（并在需要时记一次用量）。

        ``next_loop_index`` 取调用方自增后的轮次号，即**续写轮**将要使用的
        loop_index；被截断的是上一轮（``next_loop_index - 1``），日志按此口径
        打印，否则续写轮会被误读成截断轮。
        """
        if getattr(loop_result, "finish_reason", "") != "length":
            return False
        if should_continue:
            # 本轮已发起工具调用：模型可能截断在工具协议中途，盲目续写会重复/续
            # 半条未闭合调用。交给既有无效调用解析路径收尾，下一轮只要求最终结果。
            return False
        if next_loop_index >= max_iterations - 1:
            return False
        used = self._length_continuations_used(task)
        if used >= self._MAX_LENGTH_CONTINUATIONS:
            return False
        task.metadata["length_continuations"] = used + 1
        logger.warning(
            "Task %s loop %d 输出 finish=length（服务端在 completion 预算处截断），"
            "下一轮（loop %d）触发受限续写（第 %d/%d 次）",
            task.task_id,
            next_loop_index - 1,
            next_loop_index,
            used + 1,
            self._MAX_LENGTH_CONTINUATIONS,
        )
        return True

    def _build_truncation_continuation_prompt(self) -> str:
        """续写轮指令。

        约束思考段长度是在无法单独压缩 reasoning 预算时的兜底手段：截断成因是
        reasoning 与 content 共享同一 completion 预算，上一轮思考段吃满预算
        （§10.5）。只要求「不要再调用工具」而不管思考段，续写轮会以同样方式
        再次截断，因此两条约束必须同时给出。
        """
        ref = self._resolve_tool_dialect().result_ref()
        return (
            "上一轮输出被服务端在长度上限处截断，内容不完整。"
            "本轮不要再调用任何工具，也不要重复已有的分析过程："
            "思考段控制在 200 字以内，直接基于已有信息补齐并输出完整的最终结果 "
            f"{ref}。若确实无法补齐，请明确说明缺少哪一部分。"
        )

    # ── finish=N 且零工具调用的受限续写 ──────────────────────────

    def _finish_n_continuations_used(self, task: Task) -> int:
        """本任务已使用的 finish=N 续写次数。"""
        return int(task.metadata.get("finish_n_continuations", 0) or 0)

    @staticmethod
    def _is_explicit_finish_n(loop_result: AgentLoop) -> bool:
        """本轮是否**显式**标注了 ``finish=N``。

        ``None``（存量格式 / 模型忘标注）一律不算——续写只针对「模型自己说了这
        不是交付」的情形，未标注仍走改造前的行为，避免把旧会话拖进额外轮次。
        """
        thinking = getattr(loop_result, "thinking", None) or {}
        return thinking.get("result_finish") is False

    def _should_continue_after_finish_n(
        self,
        task: Task,
        loop_result: AgentLoop,
        should_continue: bool,
        next_loop_index: int,
        max_iterations: int,
    ) -> bool:
        """本轮是否因「finish=N 却零工具调用」需要一次受限续写（需要时记一次用量）。

        判据四条，缺一不可：

        1. 本轮**没有任何工具调用**（``should_continue`` 为假）。有工具调用时
           ``finish=N`` 是正常形态——过程说明 + 继续干活，下一轮本来就会来；
        2. 本轮显式标注 ``finish=N``（见 :meth:`_is_explicit_finish_n`）；
        3. 循环预算未触顶（``max_iterations`` 与截断续写同口径）；
        4. 本任务续写次数未用尽（``_MAX_FINISH_N_CONTINUATIONS``）。

        **不把 finish 做成终止判据**的原因：模型忘标 ``finish=Y`` 时任务将永不
        终止，只能靠 ``max_loops``（默认 30 轮）兜底，代价远大于偶发一次续写。
        ``next_loop_index`` 取调用方自增后的轮次号（续写轮将要使用的 loop_index），
        日志按此口径打印，被测轮是 ``next_loop_index - 1``。
        """
        if should_continue:
            return False
        if not self._is_explicit_finish_n(loop_result):
            return False
        if next_loop_index >= max_iterations - 1:
            return False
        used = self._finish_n_continuations_used(task)
        if used >= self._MAX_FINISH_N_CONTINUATIONS:
            return False
        task.metadata["finish_n_continuations"] = used + 1
        logger.warning(
            "Task %s loop %d 标注 finish=N（非最终交付）却未调用任何工具，"
            "下一轮（loop %d）触发受限续写（第 %d/%d 次）",
            task.task_id,
            next_loop_index - 1,
            next_loop_index,
            used + 1,
            self._MAX_FINISH_N_CONTINUATIONS,
        )
        return True

    def _build_finish_n_continuation_prompt(self) -> str:
        """finish=N 续写的系统干预文案。

        注入形态是消息序列末尾的一条 **user 消息**：``_build_interventions_message``
        会给它挂上「用户实时指导」标题（``source`` 在
        ``TaskAgent._run_loop_stream()`` 取 content 时已丢失），因此文案不自称
        「系统」；标记形态随当轮方言渲染（``result_example``），不硬编码
        ``[[ANSWER]]``——text / xml / native 各方言共用这一份文案。

        必须给出三条出路：只要求「补齐最终结果」会让模型在「其实还想调工具」时
        被迫编一个答案，而漏掉「向用户提问」这一合法收尾会让每次提问都白跑一轮。
        """
        dialect = self._resolve_tool_dialect()
        return (
            "上一轮的回复标注了 finish=N（表示那只是过程说明、不是最终交付），"
            "但那一轮没有调用任何工具。过程说明不会被当作交付物，任务也不会自动继续。"
            "请在以下三条里选一条，不要只输出一句「马上开始」之类的话就结束：\n"
            "1) 信息已经足够 → 直接输出完整的最终交付内容并标注 finish=Y；\n"
            "2) 还需要执行 → 在本轮调用工具；\n"
            "3) 你在征询用户意见（例如「要不要我补进文档」）→ 把问题写成最终回复并标注 "
            "finish=Y，本轮即结束。\n"
            f"完成时请输出：\n{dialect.result_example('面向用户的最终回复', finish=True)}"
        )

    async def _run_loop_iteration(
        self,
        task: Task,
        loop_index: int,
        iq: InterventionQueue,
        resume: asyncio.Event,
        cancel_event: asyncio.Event | None,
        loop_started_at: float,
        outcome: dict[str, Any],
    ) -> AsyncGenerator[dict[str, Any], None]:
        """执行一轮迭代（含暂停/取消/干预检查与轮末裁决）。

        结果通过 outcome 回传（异步生成器无法 return 值）：
        - stop=True：本轮为终止路径（取消 / waiting_children），主循环直接退出
        - loop_result：本轮 AgentLoop，None 表示 LLM 调用失败或空响应
        - loop_index / should_continue / finalized / final_result_text
        """
        # 写入调用上下文：本轮内所有 LLM/工具日志都带上 task/session/loop，
        # 用于把 crescent.log、llm_*.log、tool_call.log 串成一条链（docs/审查与方案/记忆类型定义与生命周期改造方案.md）
        set_call_context(
            task_id=task.task_id,
            session_id=task.session_id or "",
            loop_index=loop_index,
            parent_task_id=task.parent_id or "",
        )
        async for evt in self._loop_preflight(
            task, loop_index, iq, resume, cancel_event, loop_started_at, outcome
        ):
            yield evt
        if outcome.get("stop"):
            return

        # 执行单轮流式循环
        holder: dict[str, Any] = {}
        async for evt in self._run_loop_stream(
            task, loop_index, outcome["interventions"], cancel_event, holder
        ):
            yield evt
        loop_result = holder.get("loop_result")
        outcome["loop_result"] = loop_result

        if loop_result is None:
            # LLM 调用失败或空响应
            return

        task.agent_loops.append(loop_result)
        loop_index += 1
        await self._record_loop_progress(task, loop_result, loop_index)
        # 工具完成后收到取消：本轮记录已落盘，以取消作为最终结果终止，
        # 已处理的执行流程保留在 agent_loops 中供前端展示
        if holder.get("draining") and cancel_event is not None and cancel_event.is_set():
            yield await self._cancel_task_run(task)
            outcome["stop"] = True
            return
        # P2-9: 子任务 max_loops 写入 metadata 后在此生效（优先于全局默认上限）
        max_iterations = (
            int(task.metadata.get("max_loops", 0) or 0) or self._max_loop_iterations
        )
        should_continue = self._should_continue(task, loop_result, max_iterations)
        # 服务端截断（finish=length）的受限续写：模型是在 completion 预算耗尽处被
        # 结束的，本轮"最终结果"很可能是半句，不能当作任务结论直接收尾。若还有
        # 循环预算且本任务续写次数未用尽，则强制再来一轮，只要求补齐最终结果。
        # 续写轮按普通轮次推进 loop_index，天然计入 max_loops（§5.4）。此处
        # loop_index 已自增，传下去的是续写轮序号（截断轮 = loop_index - 1）。
        if self._should_continue_after_truncation(
            task, loop_result, should_continue, loop_index, max_iterations
        ):
            iq.push(
                self._build_truncation_continuation_prompt(),
                source="system",
            )
            should_continue = True
        # 「finish=N 却零工具调用」的受限续写：模型声明本轮不是交付、又没给出继续
        # 的路径（native 模式下要继续只能发工具调用），循环会停在这里，交付物退化
        # 成一句「现在开始整理呀」。若还有预算且本任务续写未用尽，强制再来一轮。
        # 与截断续写天然互斥：截断分支已把 should_continue 置 True，此处不会触发。
        if self._should_continue_after_finish_n(
            task, loop_result, should_continue, loop_index, max_iterations
        ):
            iq.push(
                self._build_finish_n_continuation_prompt(),
                source="system",
            )
            should_continue = True
        # 循环守卫强停后模型仍调用工具 → 推送 force_stop 干预，
        # 复用本循环头部的硬取消通道（下一轮任务转 CANCELLED），
        # 避免模型无视强停提示空转到 max_iterations
        if (
            should_continue
            and len(task.agent_loops) >= 2
            and task.agent_loops[-2].force_stop
            and loop_executes(loop_result)
        ):
            iq.push(
                "循环守卫：强制停止后仍发起了工具调用，任务按取消处理。",
                source="system",
                priority="force_stop",
            )
        await self._publish_loop_end_event(task, loop_result)

        # delegation 已在本轮提交并将父任务置为 WAITING_CHILDREN。
        # 必须先判断该状态，再调用 _finalize_task；否则 finalize 会把
        # 父任务改成 completed，watcher 无法通过 waiting_children 恢复它。
        if task.status == TaskStatus.WAITING_CHILDREN:
            # 父任务进入等待态后，原始 SSE 流需要给前端一个明确边界；
            # 后续由 DelegationWatcher 重新入队并通过新的任务事件/流汇总。
            yield {
                "type": "waiting_children",
                "task_id": task.task_id,
                "session_id": task.session_id,
                "loop_index": loop_index,
            }
            outcome["stop"] = True
            return

        outcome["loop_index"] = loop_index
        outcome["should_continue"] = should_continue
        if not should_continue:
            # 提取最终结果
            outcome["finalized"] = True
            outcome["final_result_text"] = self._finalize_task(task)

    async def _loop_preflight(
        self,
        task: Task,
        loop_index: int,
        iq: InterventionQueue,
        resume: asyncio.Event,
        cancel_event: asyncio.Event | None,
        loop_started_at: float,
        outcome: dict[str, Any],
    ) -> AsyncGenerator[dict[str, Any], None]:
        """轮次前置：超时软停提示 → 暂停等待 → 取消/强停检查 → 收集干预。

        通过 outcome 回传：stop=True 表示本轮应终止；interventions 供本轮执行使用。
        """
        # P1-4: 整任务超时检查（软停：注入提示让 LLM 输出最终结果，不硬停）
        task_timed_out = (
            self._loop_timeout_seconds > 0
            and time.monotonic() - loop_started_at > self._loop_timeout_seconds
        )
        if task_timed_out:
            logger.warning(
                "Task %s 整任务超时（%ds），注入软停提示",
                task.task_id,
                self._loop_timeout_seconds,
            )

        # 检查暂停信号
        if not resume.is_set():
            logger.info("Task %s 流式执行已暂停，等待恢复", task.task_id)
            task.status = TaskStatus.PAUSED
            await self._storage.save_task(task)
            yield {"type": "paused", "session_id": task.session_id, "task_id": task.task_id}
            await resume.wait()
            logger.info("Task %s 流式执行已恢复", task.task_id)
            task.status = TaskStatus.RUNNING

        # 检查取消信号
        if cancel_event is not None and cancel_event.is_set():
            logger.info("Task %s 流式执行收到取消信号 (loop=%d)", task.task_id, loop_index)
            yield await self._cancel_task_run(task)
            outcome["stop"] = True
            return

        interventions = self._collect_interventions(task, iq, task_timed_out)
        if self._has_force_stop(interventions):
            yield await self._cancel_task_run(task)
            outcome["stop"] = True
            return
        outcome["interventions"] = interventions

    async def _emit_completion(
        self, task: Task, final_result_text: str
    ) -> AsyncGenerator[dict[str, Any], None]:
        """任务正常收尾：写回会话并推送 done 事件。

        waiting_children（delegation 已提交但子 Agent 未完成）与 CANCELLED 不在此收尾。
        """
        if task.status == TaskStatus.CANCELLED or task.status == TaskStatus.WAITING_CHILDREN:
            return
        await self._handle_task_completion_io(task, final_result_text)
        yield {
            "type": "done",
            "content": final_result_text,
            "session_id": task.session_id,
            "task_id": task.task_id,
            "request_id": getattr(task, "_request_id", ""),
        }

    async def _cleanup_task_run(self, task: Task, is_sub_task: bool) -> None:
        """任务收尾：注销运行表、发布 delegation 子 Agent 终态事件。"""
        # 清理运行表注册
        if not is_sub_task:
            self._task_registry.unregister(task.task_id)
        # 原生 delegation 子 Agent 完成：发布子任务终态事件（唤醒父任务的依据，
        # 事件携带 delegation_id 与 parent_task_id）
        if task.metadata.get("delegation_id"):
            await self._event_bus.publish(
                EventType.SUB_AGENT_END,
                {
                    "task_id": task.task_id,
                    "sub_id": task.metadata.get("sub_id", task.task_id),
                    "goal": task.description,
                    "success": task.status == TaskStatus.COMPLETED,
                    # 仅作展示用的受控摘要：本事件同时驱动 WebSocket 子 Agent 卡片
                    # （前端只取前 50 字符 + title 悬浮全文），payload 不能无界。
                    # 父任务汇总 loop 的输入**不**读这里——DelegationWatcher 会按
                    # task_id 回存储取完整 result（docs/设计文档/执行层.md）。
                    "summary": (task.result or "任务完成")[:500],
                    "result_chars": len(task.result or ""),
                    "loops_count": len(task.agent_loops),
                    "token_usage": task.total_tokens,
                    "elapsed_ms": 0,
                    "error": task.error or "",
                    "parent_task_id": task.parent_id or "",
                    # 子任务与父任务同工作区，供 DelegationWatcher 惰性登记直读父任务
                    "workspace_id": task.workspace_id,
                    "session_id": task.session_id,
                    "loop_index": task.metadata.get("parent_loop_index", 0),
                    "delegation_id": task.metadata.get("delegation_id", ""),
                },
            )
        self._intervention_queue = None

    async def _fail_task_run(self, task: Task, exc: Exception) -> dict[str, Any]:
        """置任务失败并收尾，返回给调用方 yield 的 error 事件。"""
        task.status = TaskStatus.FAILED
        task.error = str(exc)
        await self._handle_task_failure_io(task, exc)
        return {
            "type": "error",
            "code": "task_error",
            "message": str(exc),
            "session_id": task.session_id,
            "task_id": task.task_id,
        }

    def _collect_interventions(
        self, task: Task, iq: InterventionQueue, task_timed_out: bool
    ) -> list[InterventionMessage]:
        """取出本轮全部干预；整任务超时时追加软停提示。"""
        interventions = iq.pop_all()
        if task_timed_out:
            _timeout_ref = self._resolve_tool_dialect().result_ref()
            interventions.append(
                InterventionMessage(
                    content=(
                        "任务总执行时间已超时，请立即停止调用任何工具，"
                        f"直接基于已有信息输出最终回复 {_timeout_ref}。"
                    ),
                    source="system",
                )
            )
        return interventions

    @staticmethod
    def _has_force_stop(interventions: list[InterventionMessage]) -> bool:
        """本轮干预中是否存在强制停止指令。"""
        return any(getattr(m, "priority", "info") == "force_stop" for m in interventions)

    async def _run_loop_stream(
        self,
        task: Task,
        loop_index: int,
        interventions: list[InterventionMessage],
        cancel_event: asyncio.Event | None,
        holder: dict[str, Any],
    ) -> AsyncGenerator[dict[str, Any], None]:
        """执行单轮并透传事件；取消时排空已开始工具的剩余事件。

        工具调用已完成（tool_started）时收到取消：排空当前轮剩余事件
        （tool_end / 落盘 / _loop_result），保住已处理循环记录，取消仅作为最终结果。
        工具尚未开始即取消：直接以取消终止。

        本轮 AgentLoop 记录写入 holder["loop_result"]，"工具已开始后才取消"的排空
        标记写入 holder["draining"]（生成器无法返回值）。
        """
        loop_result = None
        tool_started = False
        draining = False
        async for evt in self._execute_loop_stream(
            task, loop_index, [m.content for m in interventions], cancel_event
        ):
            evt_type = evt.get("type")
            if evt_type == "tool_start":
                tool_started = True
            # 在 token 循环中也检查取消
            if not draining and cancel_event is not None and cancel_event.is_set():
                if tool_started:
                    draining = True
                else:
                    yield await self._cancel_task_run(task)
                    return
            yield evt
            if evt_type == "_loop_result":
                loop_result = evt["_loop"]
        holder["loop_result"] = loop_result
        holder["draining"] = draining

    async def _prepare_task_run(
        self, task: Task, iq: InterventionQueue, is_sub_task: bool
    ) -> None:
        """任务启动前置：登记运行表、置运行态、发布启动事件族。

        子任务不注册到全局运行表、不发布顶层任务启动事件：子 Agent 内嵌在父任务
        的 sub-agent-batch 容器中展示，不作为独立顶层任务出现。
        """
        from crescent.execution.task_registry import RunningTaskInfo

        info = RunningTaskInfo(
            task_id=task.task_id,
            description=task.description,
            user_id=task.user_id,
            session_id=task.session_id,
            workspace_id=task.workspace_id,
            current_loop=0,
            started_at=datetime.now().isoformat(),
            intervention_queue=iq,
        )
        if not is_sub_task:
            self._task_registry.register(task.task_id, info)
        task.status = TaskStatus.RUNNING
        if not is_sub_task:
            await self._publish_start_events(task)
        elif task.metadata.get("delegation_id"):
            # 原生 delegation 子 Agent：独立任务运行，发布子任务状态事件族
            # （事件必须携带 delegation_id，前端零改动，见设计大纲 §4.3.1）
            await self._event_bus.publish(
                EventType.SUB_AGENT_START,
                {
                    "sub_id": task.metadata.get("sub_id", task.task_id),
                    "goal": task.description,
                    "depth": task.metadata.get("depth", 1),
                    "parent_task_id": task.parent_id or "",
                    "session_id": task.session_id,
                    "loop_index": task.metadata.get("parent_loop_index", 0),
                    "delegation_id": task.metadata.get("delegation_id", ""),
                },
            )
        logger.info(
            "TaskAgent 流式执行开始: task_id=%s, description=%.80s", task.task_id, task.description
        )

    async def _cancel_task_run(self, task: Task) -> dict[str, Any]:
        """置任务为已取消并收尾，返回给调用方 yield 的 cancelled 事件。

        调用方 yield 后必须立即 return——取消是最终结果，不再继续循环。
        """
        task.status = TaskStatus.CANCELLED
        await self._handle_task_cancellation(task)
        return {
            "type": "cancelled",
            "session_id": task.session_id,
            "task_id": task.task_id,
        }

    async def _record_loop_progress(
        self, task: Task, loop_result: AgentLoop, loop_index: int
    ) -> None:
        """登记本轮循环结果：累加 token、更新运行表工具、发布进度事件。"""
        task.total_tokens += loop_result.token_usage
        # 运行表登记本轮**全部**工具（单轮多调用时不止一条）
        self._task_registry.update(
            task.task_id,
            loop_index,
            [
                {
                    "tool": ex.get("tool_name", ""),
                    "ts": loop_result.timestamp,
                }
                for ex in loop_executes(loop_result)
            ]
            or [{"tool": "", "ts": loop_result.timestamp}],
        )
        await self._event_bus.publish(
            EventType.TASK_PROGRESS,
            {
                "task_id": task.task_id,
                "progress": loop_index,
                "status": task.status.value,
                "tool_name": loop_result.execute.get("tool_name", "")
                if loop_result.execute
                else "",
                "delegation_id": (
                    (loop_result.delegations[0] or {}).get("delegation_id", "")
                    if loop_result.delegations
                    else ""
                ),
            },
        )

    def _resolve_tool_dialect(self) -> ToolDialect:
        """决议工具协议方言（解析侧）。

        与 ContextManager._resolve_tool_dialect 同源：优先走 LLMEngine 按
        agent_loop 路由模型的家族路由（config/tool_dialects.json），
        未配置即 default_dialect（native）；无引擎时回退注册表默认方言。
        """
        from crescent.core.tool_dialects import DialectRegistry

        engine = self._llm
        if engine is not None and hasattr(engine, "get_tool_dialect"):
            return engine.get_tool_dialect("agent_loop")
        return DialectRegistry.get().resolve(None)

    async def _execute_loop_stream(
        self,
        task: Task,
        loop_index: int,
        interventions: list[str],
        cancel_event: asyncio.Event | None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """执行单轮流式 AgentLoop。

        复用上下文构建、压缩、插件钩子，LLM 调用改为 stream=True + XMLStreamParser。

        native 方言分支（设计大纲 §4.3 / §4.4）：
        - 双事件源：XMLStreamParser（content 内语义段 + delegation 标签）与
          NativeStreamAggregator（结构化 tool_call 段）共享同一 SegmentIdAllocator，
          事件按到达顺序透传，不做跨源重排；
        - 结构化 tool_calls 由 Aggregator 聚合成 parsed["tool_calls"]（含 tool_call_id），
          文本通道（parse_tool_calls）跳过；usage 从末尾 StreamDelta 提取；
        - delegation 标签单独汇合，互斥校验后提交异步子 Agent 并结束当前 loop。

        Yields:
            SSE 事件字典 + 内部 _loop_result 事件（包含 AgentLoop 记录）。
        """
        ctx = HookContext(
            task_id=task.task_id, loop_index=loop_index, data={"interventions": interventions}
        )
        await self._plugin_manager.fire("on_loop_start", ctx)

        # 上下文组装 + 压缩：统一走 ContextPipeline（模式由工作区配置决定，
        # AgentLoop 不感知具体方案）
        context = await self._pipeline.assemble(task, interventions=interventions)
        ctx.data["messages"] = context.messages
        await self._plugin_manager.fire("on_llm_request", ctx)

        # 方言决议（生成侧/解析侧同源）：所有方言统一走结构化返回契约
        # （StreamDelta / ChatResult；thinking 来自 reasoning_content），
        # 只有 native 通过 API tools 承载工具调用，其余方言仍走 content 文本协议。
        dialect = self._resolve_tool_dialect()
        use_api_tools = dialect is not None and dialect.name == "native"

        # native 双事件源共享本轮单调递增段 ID 分配器（避免跨源 seg_id 竞态；
        # 最终由调用方统一叠加 seg_offset = loop_index * 1000）
        allocator = SegmentIdAllocator()
        parser = XMLStreamParser(allocator=allocator)

        # 每轮循环新建 parser 导致 seg_id 从 0 重置，会与上一轮已关闭段在前端
        # rec.segments 中的键冲突（下一轮无 thinking 时其 token 被追加到上一轮
        # 思考块，流式光标残留不消失）。按 loop_index 偏移 seg_id 保证全局唯一。
        _prepare = _make_event_framer(task, loop_index, loop_index * 1000)

        # P1-4: 单轮 LLM 超时（loop_step_timeout_seconds）——对调用本身/首 token 施加超时
        step_timeout = self._loop_step_timeout_seconds or None
        result = await self._invoke_llm_stream(context, use_api_tools, step_timeout)

        holder: dict[str, Any] = {}
        async for evt in self._consume_llm_result(
            task, result, parser, allocator, _prepare, step_timeout, loop_index, holder
        ):
            yield evt

        # 刷新未闭合段 + 响应日志/钩子 + 结构解析
        async for evt in self._finalize_llm_response(
            task, loop_index, parser, ctx, _prepare, dialect, holder
        ):
            yield evt
        parsed: dict[str, Any] = holder["parsed"]
        full_response: str = holder["full_response"]
        usage = self._merge_structured_parsed(
            task, loop_index, parsed, full_response, dialect, holder, use_api_tools
        )

        agent_loop = AgentLoop(
            loop_id=generate_id(),
            loop_index=loop_index,
            thinking={
                "thinking": parsed.get("thinking", ""),
                "result": parsed.get("result", ""),
                # 模型对本轮回复段的交付标注（True/False/None）。None = 未标注
                # （存量格式 / 模型忘标），`_finalize_task` 不把它认作最终交付。
                "result_finish": parsed.get("result_finish"),
            },
            summary=parsed.get("summary", ""),
            token_usage=usage.get("total_tokens", 0),
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            # 本轮结束原因：结构化聚合器优先，无聚合器（字符串兜底）才用 provider 记录。
            # length = 服务端在 completion 预算处截断，需触发受限续写（§5.4）
            finish_reason=self._resolve_loop_finish_reason(holder),
        )

        # summary 追加到任务时间线 + 处理 persist/pin_replace
        await self._process_loop_summary(task, agent_loop, parsed)

        # delegation 是终止性结论：与普通工具调用互斥，提交后当前 loop 结束。
        async for tool_event in self._dispatch_loop_calls(
            task, loop_index, parsed, agent_loop, ctx, cancel_event
        ):
            yield tool_event

        await self._save_loop_result(task, agent_loop)
        ctx.data["agent_loop"] = agent_loop
        await self._plugin_manager.fire("on_loop_end", ctx)

        # 内部事件：传递 AgentLoop 记录给外层
        yield {"type": "_loop_result", "_loop": agent_loop}

    async def _finalize_llm_response(
        self,
        task: Task,
        loop_index: int,
        parser: XMLStreamParser,
        ctx: HookContext,
        prepare: Callable[[Any], dict[str, Any]],
        dialect: Any,
        holder: dict[str, Any],
    ) -> AsyncGenerator[dict[str, Any], None]:
        """收束单轮响应：刷新未闭合段 → 日志与插件钩子 → 结构解析。

        解析结果写入 holder["parsed"]（异步生成器无法 return 值）。
        解析最终结构：content 内的语义段（summary/result）走方言文本解析；
        thinking 由 reasoning_content（native_reasoning 参数）提供；
        native 的文本工具通道跳过（native.parse_tool_calls 恒返回 [],
        且 _parse_tool_calls_with_fallback 对 native 不做兜底），结构化调用与
        delegation 由调用方单独合并。
        """
        final_evt = parser.finish()
        if final_evt:
            yield prepare(final_evt)

        full_response: str = holder["full_response"]
        ctx.data["response"] = full_response
        await self._plugin_manager.fire("on_llm_response", ctx)

        holder["parsed"] = self._parse_llm_response(
            full_response,
            dialect,
            native_reasoning=holder.get("native_reasoning", ""),
        )

    async def _invoke_llm_stream(
        self, context: Any, use_api_tools: bool, step_timeout: float | None
    ) -> Any:
        """发起单轮 LLM 调用：所有方言统一 structured=True；native 额外传工具 schema。

        structured=True 让 provider 返回 StreamDelta / ChatResult（含 reasoning_content
        通道），thinking 由此承载；text/xml 方言不传 ``tools``，工具调用仍走 content
        文本协议。
        """
        chat_kwargs: dict[str, Any] = {
            "stream": True,
            "purpose": "agent_loop",
            "structured": True,
        }
        if use_api_tools:
            chat_kwargs["tools"] = context.tool_definitions
        if step_timeout:
            try:
                return await asyncio.wait_for(
                    self._llm.chat(context.messages, **chat_kwargs),
                    timeout=step_timeout,
                )
            except TimeoutError as e:
                raise RuntimeError(f"LLM 单轮调用超时（>{step_timeout}s）") from e
        return await self._llm.chat(context.messages, **chat_kwargs)

    async def _consume_llm_result(
        self,
        task: Task,
        result: Any,
        parser: XMLStreamParser,
        allocator: SegmentIdAllocator,
        prepare: Callable[[Any], dict[str, Any]],
        step_timeout: float | None,
        loop_index: int,
        holder: dict[str, Any],
    ) -> AsyncGenerator[dict[str, Any], None]:
        """按结果形态分派消费：结构化流 / 非流式 ChatResult / 纯字符串兜底。

        structured=True 下正常形态是 StreamDelta 生成器或 ChatResult；纯字符串分支
        仅作为 provider/插件忽略 structured 时的防御性兜底。
        """
        if isinstance(result, str):
            # 非流式字符串降级（provider 忽略 structured）：模拟单 token 推送
            for evt in parser.feed(result):
                yield prepare(evt)
            holder["full_response"] = result
            return
        if not hasattr(result, "__anext__"):
            # 非流式 ChatResult（structured 契约）
            async for evt in self._consume_chat_result_structured(
                task, result, parser, prepare, holder
            ):
                yield evt
        else:
            async for evt in self._consume_structured_stream(
                task, result, parser, allocator, prepare, step_timeout, loop_index, holder
            ):
                yield evt
        holder["full_response"] = parser.full_text

    def _merge_structured_parsed(
        self,
        task: Task,
        loop_index: int,
        parsed: dict[str, Any],
        full_response: str,
        dialect: Any,
        holder: dict[str, Any],
        use_api_tools: bool,
    ) -> dict[str, Any]:
        """结构化分支：提取 usage，合并 reasoning thinking、结构化 tool_calls 与 delegation。

        - thinking 统一来自 reasoning_content（StreamDelta 类别，content 标签已废弃）；
          content 内的旧版 [[THINK]]/<thinking> 标签不再识别，模型也不再被要求输出。
        - 结构化普通工具调用（仅 native 走 API tools 时存在）当 finish_reason ==
          "tool_calls" 时才执行：流式中断/不完整聚合桶视为本轮失败，不执行半截调用
          （设计大纲 §8 风险表）。
        - 聚合器取自 per-call ``holder``（见 __init__ 并发纪律）。取错聚合器会让
          finish_reason 与工具桶错配 → parsed["tool_calls"] 恒空 → 工具静默不执行。
        """
        # usage/token 统计：从 ChatResult（StreamDelta 末尾 usage）提取，不依赖 _last_usage 旁路
        native_agg = holder.get("native_aggregator")
        usage: dict[str, Any] = {}
        if native_agg is not None and native_agg.usage:
            usage = native_agg.usage
        if not usage:
            usage = self._llm.get_last_usage("agent_loop")

        # thinking：以 reasoning_content 为唯一来源（覆盖 response_parser 的结果）
        reasoning = holder.get("native_reasoning") or ""
        if reasoning:
            parsed["thinking"] = normalize_llm_text(reasoning, "thinking")
            parsed["thinking_source"] = "reasoning_content"

        # 结构化普通工具调用（顺序 = index 首现顺序）
        if (
            use_api_tools
            and native_agg is not None
            and native_agg.has_calls
            and native_agg.finish_reason == "tool_calls"
        ):
            parsed["tool_calls"] = native_agg.get_calls()
            if parsed["tool_calls"]:
                parsed["tool_name"] = parsed["tool_calls"][0]["tool_name"]
                parsed["tool_params"] = parsed["tool_calls"][0]["tool_params"]
        # delegation 标签段（content 内流式标签，仅 native 方言启用）
        parsed["delegations"] = (
            dialect.parse_delegations(full_response) if use_api_tools else []
        )
        logger.info(
            "结构化解析: task=%s, loop=%d, content_chars=%d, thinking_source=%s, "
            "thinking_chars=%d, summary_chars=%d, tool_calls=%d, delegations=%d",
            task.task_id,
            loop_index,
            len(full_response),
            parsed.get("thinking_source") or "",
            len(parsed.get("thinking", "") or ""),
            len(parsed.get("summary", "") or ""),
            len(parsed.get("tool_calls") or []),
            len(parsed.get("delegations") or []),
        )
        return usage

    async def _dispatch_loop_calls(
        self,
        task: Task,
        loop_index: int,
        parsed: dict[str, Any],
        agent_loop: AgentLoop,
        ctx: HookContext,
        cancel_event: asyncio.Event | None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """分派本轮结论：delegation（终止性）或普通工具调用（可多个）。

        必须先完成 delegation 幂等校验和子任务入队，再以 summary/result 收尾，
        不得等待子 Agent 或继续执行普通工具（设计大纲 §4.3.1 / §4.4）。
        """
        delegations = parsed.get("delegations") or []
        if delegations:
            if parsed.get("tool_calls"):
                logger.error(
                    "Task %s Loop %d: delegation 与普通 tool_calls 同时出现，拒绝创建 delegation",
                    task.task_id,
                    loop_index,
                )
            else:
                await self._handle_delegations(task, loop_index, delegations, agent_loop, ctx)
        elif parsed.get("tool_name"):
            # 普通工具调用处理：本轮可能包含多个调用（单轮多工具），逐个推送 start/end 事件
            async for tool_event in self._process_tool_calls(
                task,
                loop_index,
                parsed,
                agent_loop,
                ctx,
                cancel_event=cancel_event,
            ):
                yield tool_event

    async def _consume_structured_stream(
        self,
        task: Task,
        result,
        parser: XMLStreamParser,
        allocator: SegmentIdAllocator,
        prepare,
        step_timeout: float | None,
        loop_index: int,
        holder: dict[str, Any],
    ) -> AsyncGenerator[dict[str, Any], None]:
        """消费结构化流（StreamDelta 生成器），事件就地透传给调用方。

        - ``delta.text`` 喂给 XMLStreamParser（content 标签状态机）；
        - ``delta.reasoning_content`` 喂给 parser 的 reasoning 通道，产出
          segment_open(kind=thinking) 流式思考段（与 native tool_call 同理，由
          StreamDelta 类别承载，不再依赖 content 内的 [[THINK]] 标签）；
        - ``delta.tool_call_delta`` 喂给 NativeStreamAggregator。

        本轮聚合器与 reasoning 全文写入 per-call ``holder``（调用方负责传入并在本轮
        结束后读取）——绝不挂 self，否则并发任务互相覆盖。
        """
        aggregator = NativeStreamAggregator(allocator=allocator)
        text_chars = 0
        reasoning_chars = 0
        tool_delta_pieces = 0
        holder["native_aggregator"] = aggregator
        holder["native_reasoning"] = ""

        def _dispatch(delta):
            nonlocal text_chars, reasoning_chars, tool_delta_pieces
            events: list[Any] = []
            # 防御：provider/插件忽略 structured 时可能 yield 纯字符串
            if isinstance(delta, str):
                if delta:
                    text_chars += len(delta)
                    events.extend(parser.feed(delta))
                return events
            if getattr(delta, "text", None):
                text_chars += len(delta.text)
                events.extend(parser.feed(delta.text))
            if getattr(delta, "reasoning_content", None):
                reasoning_chars += len(delta.reasoning_content)
                events.extend(parser.feed(delta.reasoning_content, kind="reasoning"))
            if getattr(delta, "tool_call_delta", None):
                tool_delta_pieces += len(delta.tool_call_delta)
                events.extend(aggregator.feed_tool_call_delta(delta.tool_call_delta))
            aggregator.feed_finish_reason(getattr(delta, "finish_reason", None))
            aggregator.feed_usage(getattr(delta, "usage", None))
            return events

        # 流式: 逐 StreamDelta 消费（首块施加超时，后续放宽）
        try:
            if step_timeout:
                first = await asyncio.wait_for(result.__anext__(), timeout=step_timeout)
            else:
                first = await result.__anext__()
        except StopAsyncIteration:
            first = None
        except TimeoutError as e:
            raise RuntimeError(f"LLM 首 token 超时（>{step_timeout}s）") from e
        if first is not None:
            for evt in _dispatch(first):
                yield prepare(evt)
        async for delta in result:
            if delta is None:
                continue
            for evt in _dispatch(delta):
                yield prepare(evt)

        # 结束 flush：parser 未闭合段 + aggregator 已开桶的段关闭事件
        final_evt = parser.finish()
        if final_evt:
            yield prepare(final_evt)
        for evt in aggregator.finish():
            yield prepare(evt)

        # reasoning 全文（provider 的 reasoning_content 累积）供 AgentLoop.thinking
        holder["native_reasoning"] = parser.full_reasoning.strip()

        calls = aggregator.get_calls() if aggregator.has_calls else []
        self._log_structured_stream_summary(
            task,
            loop_index,
            aggregator,
            text_chars,
            reasoning_chars,
            tool_delta_pieces,
            calls,
            holder.get("native_reasoning", ""),
        )

    def _log_structured_stream_summary(
        self,
        task: Task,
        loop_index: int,
        aggregator: NativeStreamAggregator,
        text_chars: int,
        reasoning_chars: int,
        tool_delta_pieces: int,
        calls: list[dict[str, Any]],
        native_reasoning: str = "",
    ) -> None:
        """结构化流完成后的统计日志（含 content 为空但存在结构化内容的观察点）。

        ``native_reasoning`` 由调用方从 per-call holder 传入（不读 self，见 __init__ 并发纪律）。
        """
        logger.info(
            "结构化流完成: task=%s, loop=%d, content_chars=%d, reasoning_chars=%d, "
            "tool_delta_pieces=%d, tool_calls=%d, finish_reason=%s, usage=%s",
            task.task_id,
            loop_index,
            text_chars,
            reasoning_chars,
            tool_delta_pieces,
            len(calls),
            aggregator.finish_reason,
            aggregator.usage,
        )
        if text_chars == 0 and (reasoning_chars > 0 or calls):
            # 推理模型典型形态：content 为空，推理在 reasoning_content、
            # 工具调用在 tool_calls。这是**每轮都会出现**的形态诊断，属调试细节
            # 而非运行里程碑 → DEBUG。
            logger.debug(
                "content 为空但存在结构化内容: task=%s, reasoning_chars=%d, "
                "tool_calls=%s, finish_reason=%s",
                task.task_id,
                reasoning_chars,
                [c.get("tool_name") for c in calls],
                aggregator.finish_reason,
            )
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "reasoning 预览: %s",
                (native_reasoning or "")[:300].replace("\n", " "),
            )
            for c in calls:
                logger.debug(
                    "工具调用: %s params=%s raw=%s",
                    c.get("tool_name"),
                    truncate_middle(str(c.get("tool_params")), 300),
                    c.get("raw_arguments", "")[:200],
                )

    async def _consume_chat_result_structured(
        self,
        task: Task,
        result,
        parser: XMLStreamParser,
        prepare,
        holder: dict[str, Any],
    ) -> AsyncGenerator[dict[str, Any], None]:
        """消费非流式 ChatResult（structured 契约）。

        reasoning_content 先喂 parser 的 reasoning 通道（thinking 段），整段 content
        再喂 content 解析；结构化 tool_calls 落入 NativeStreamAggregator 供 parsed 构建。
        """
        from crescent.core.llm_engine import ChatResult

        if not isinstance(result, ChatResult):
            raise TypeError(
                f"非流式 structured 契约必须是 ChatResult，实际为 {type(result).__name__}"
            )
        if result.reasoning_content:
            for evt in parser.feed(result.reasoning_content, kind="reasoning"):
                yield prepare(evt)
        for evt in parser.feed(result.text or ""):
            yield prepare(evt)
        aggregator = NativeStreamAggregator(allocator=None)
        pieces: list[dict[str, Any]] = []
        for i, tc in enumerate(result.tool_calls or []):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            piece: dict[str, Any] = {"index": i}
            if tc.get("id"):
                piece["id"] = tc["id"]
            if fn.get("name"):
                piece["name"] = fn["name"]
            if fn.get("arguments"):
                piece["arguments"] = fn["arguments"]
            pieces.append(piece)
        aggregator.feed_tool_call_delta(pieces)
        if result.finish_reason == "tool_calls":
            aggregator.feed_finish_reason("tool_calls")
        aggregator.feed_usage(result.usage or {})
        holder["native_aggregator"] = aggregator
        holder["native_reasoning"] = result.reasoning_content or ""

    @staticmethod
    def _is_sub_task(task: Task) -> bool:
        """判断是否为子任务（子 Agent）。

        子任务由 spawn_sub_tasks 创建，parent_id 指向父任务。子 Agent 的执行
        结果内嵌在父任务中展示（sub-agent-batch 容器），不应作为独立顶层任务
        出现：不注册运行表、不写回会话、不发布顶层启动/完成事件。
        """
        return bool(task.parent_id)

    async def _publish_start_events(self, task: Task) -> None:
        """发布任务启动事件。"""
        await self._event_bus.publish(
            EventType.TASK_STARTED,
            {
                "task_id": task.task_id,
                "description": task.description,
                "session_id": task.session_id,
                "workspace_id": task.workspace_id,
                "agent_type": task.agent_type,
                "created_at": task.created_at,
            },
        )
        await self._event_bus.publish(
            EventType.AGENT_TASK_START,
            {
                "task_id": task.task_id,
                "description": task.description,
                "session_id": task.session_id,
            },
        )

    async def _publish_loop_end_event(self, task: Task, agent_loop: AgentLoop) -> None:
        """发布 AgentLoop 完成事件。"""
        await self._event_bus.publish(
            EventType.AGENT_LOOP_END,
            {
                "task_id": task.task_id,
                "loop_index": agent_loop.loop_index,
                "tool_name": agent_loop.execute.get("tool_name", "") if agent_loop.execute else "",
                "tool_success": agent_loop.execute.get("success", False)
                if agent_loop.execute
                else False,
                # 本轮工具调用总数（单轮多调用时 >1）
                "tool_count": len(loop_executes(agent_loop)),
                "thinking_result": (
                    agent_loop.thinking.get("result", "") if agent_loop.thinking else ""
                )
                or "",
                "token_usage": agent_loop.token_usage,
                # 本轮 LLM 调用的输入 token 数（即当前上下文占用），
                # 供前端在 agent 循环中实时刷新上下文长度指示器
                "prompt_tokens": agent_loop.prompt_tokens,
                # 本任务累计 token（含本轮），供前端实时展示消耗
                "total_tokens": task.total_tokens,
                # 子任务（parent_id 非空）的上下文与父任务无关，
                # 前端据此过滤，不用于刷新父会话的 token 指示器
                "parent_id": task.parent_id or "",
                "session_id": task.session_id,
                "workspace_id": task.workspace_id,
            },
        )

    def _finalize_task(self, task: Task) -> str:
        """标记任务完成并提取结果，并落盘结果完整性诊断元数据。"""
        task.status = TaskStatus.COMPLETED
        task.completed_at = datetime.now().isoformat()
        result_text = self._resolve_final_result(task)
        task.result = result_text
        # 结果完整性诊断：让父 Agent（以及排查者）能区分「模型给出的任务结论」
        # 与「执行被服务端截断 / 循环保护终止」（docs/设计文档/执行层.md）
        self._record_integrity_metadata(task)
        logger.info(
            "Task %s 执行完成: loops=%d, total_tokens=%d",
            task.task_id,
            len(task.agent_loops),
            task.total_tokens,
        )
        return result_text

    @staticmethod
    def _resolve_final_result(task: Task) -> str:
        """取任务的最终交付文本。

        协议统一后 `[[ANSWER finish=Y]]` 标注「本条即最终交付」，因此取值分两路：

        1. **标注优先**：倒序扫全量 `agent_loops`，取最后一条 `result_finish is True`
           的 result 原文（空内容跳过——标了 finish=Y 却没写正文等于没有交付）。
           终止判定不看 finish（仍看本轮有无工具调用），所以「finish=Y 且同轮还调
           了工具」并不矛盾：该轮 ANSWER 可能正是过程说明，而更早/更晚的某轮才是
           真正的交付；倒序扫描天然取到时间上最后一条声明。
        2. **旧行为回退**：整个任务都没有 `finish=Y`（存量会话、模型忘标注、或纯工具
           收尾）时，退回改造前的口径——最后一轮的 result → 最后一轮的工具结果 →
           "任务完成"。回退是必须的：finish 是**可选标注**，缺失不能让任务没结果。
           但回退会**跳过显式 `finish=N` 的正文**：模型自己声明过「这不是交付」，把
           它当结果投递等于交付一句「我马上开始整理」（2026-11-02 实测事故：九轮
           实验后收尾于 `finish=N`，用户拿到的最终结果就是这句空话）。未标注
           （`finish=None`）仍算候选，存量会话取值不变。
        """
        loops = task.agent_loops or []
        for loop in reversed(loops):
            thinking = loop.thinking or {}
            if thinking.get("result_finish") is True:
                text = str(thinking.get("result", "") or "").strip()
                if text:
                    logger.debug(
                        "Task %s 交付物取自 loop#%d 的 finish=Y 标注",
                        task.task_id,
                        loop.loop_index,
                    )
                    return text
        if not loops:
            return "任务完成"
        # 回退路径跳过显式 finish=N 的正文（理由见 docstring 第 2 条）；未标注的
        # 正文仍是候选，保证存量会话与「模型忘标注」场景取值不变。
        for loop in reversed(loops):
            thinking = loop.thinking or {}
            if thinking.get("result_finish") is False:
                continue
            text = str(thinking.get("result", "") or "").strip()
            if text:
                return text
        # 全任务只有过程说明（或干脆没有正文）→ 退到最后一轮的工具结果，最后才占位
        for ex in reversed(loop_executes(loops[-1])):
            tool_result = str(ex.get("tool_result", "") or "").strip()
            if tool_result:
                return tool_result
        return "任务完成"

    def _record_integrity_metadata(self, task: Task) -> None:
        """把结果完整性与循环保护诊断结构化写入 ``task.metadata``。

        - ``incomplete_reason``：结果为何不完整——``finish_length``（服务端在
          completion 预算处截断，续写已用尽仍截断时写入）或 ``finish_n_only``
          （全任务没有 ``finish=Y``、收尾轮却显式标了 ``finish=N``，交付物只能
          取自回退路径）；未标记即视为模型正常收尾。
        - ``loop_guard``：循环保护是否介入、触发规则、重复调用的工具名与次数、
          以及是否发生在服务端截断之后。
        """
        loops = task.agent_loops or []
        last_loop = loops[-1] if loops else None
        last_finish = getattr(last_loop, "finish_reason", "") if last_loop else ""
        truncated = last_finish == "length"

        # 续写轮用尽后仍以 length 收尾 → 结果确实被服务端截断
        if truncated:
            task.metadata["incomplete_reason"] = "finish_length"
            task.metadata["last_finish_reason"] = last_finish
        else:
            task.metadata.pop("incomplete_reason", None)

        # 「模型自己声明不是交付、却已无路可走」：全任务没有一条 finish=Y，且收尾轮
        # 显式标了 finish=N（续写次数已用尽或预算不足，见
        # _should_continue_after_finish_n）。此时交付物只能取自回退路径（跳过了 N
        # 正文），值得给排查方留个标记。
        finish_n_only = bool(
            not truncated
            and last_loop is not None
            and self._is_explicit_finish_n(last_loop)
            and not any(
                (loop.thinking or {}).get("result_finish") is True for loop in loops
            )
        )
        if finish_n_only:
            task.metadata["incomplete_reason"] = "finish_n_only"

        # 重复工具调用统计（跨轮累计，只统计 ≥2 次的，避免噪声）
        tool_counts: dict[str, int] = {}
        for loop in loops:
            for ex in loop_executes(loop):
                name = str(ex.get("tool_name", "") or "")
                if name:
                    tool_counts[name] = tool_counts.get(name, 0) + 1
        repeated = {n: c for n, c in tool_counts.items() if c >= 2}
        force_stopped = any(getattr(loop, "force_stop", False) for loop in loops)
        guard_reason = ""
        for loop in reversed(loops):
            if getattr(loop, "force_stop_reason", ""):
                guard_reason = loop.force_stop_reason
                break
        task.metadata["loop_guard"] = {
            "triggered": bool(force_stopped or guard_reason),
            "reason": guard_reason,
            "repeated_tools": dict(
                sorted(repeated.items(), key=lambda kv: kv[1], reverse=True)[:5]
            ),
            "repeated_total": sum(repeated.values()),
            "after_truncation": bool(force_stopped and truncated),
        }
        if force_stopped or guard_reason:
            logger.info(
                "Task %s 循环保护介入: reason=%s, after_truncation=%s, repeated=%s",
                task.task_id,
                guard_reason or "force_stop",
                bool(force_stopped and truncated),
                repeated,
            )
        if truncated:
            logger.warning(
                "Task %s 结果以 finish=length 收尾，标记 incomplete_reason=finish_length "
                "（续写轮已用尽或预算不足）: loops=%d",
                task.task_id,
                len(loops),
            )
        if finish_n_only:
            logger.warning(
                "Task %s 以 finish=N（非最终交付）收尾且全任务无 finish=Y，"
                "标记 incomplete_reason=finish_n_only（续写已用尽或预算不足）: loops=%d",
                task.task_id,
                len(loops),
            )

    @property
    def intervention_queue(self) -> InterventionQueue | None:
        """获取干预队列（供外部注入干预指令）。"""
        return self._intervention_queue
