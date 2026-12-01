"""ResponseParserMixin — LLM 响应解析 / 工具调用执行 / 调试日志。

共享工具函数 normalize_llm_text / SPAWN_SUB_TASKS 定义于 task_agent.py，
此处采用方法体内延迟 import 以避免循环导入。

工具调用裁剪（spawn 独占 / 数量上限）的完整机制、被裁条目的
协议配对与事件/落盘形态见 docs/实现细节/工具调用裁剪机制详解.md。
「写类独占」裁剪已于 2026-09-18 移除（doc 08 §10 / doc 09）：串行执行下
同轮调用严格按模型顺序执行，不存在读写乱序，强制裁剪是冗余成本且是
两次裁剪误判事故的放大器；写操作单独一轮降级为提示词建议。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator
from typing import Any

from crescent.capability.extension.base_plugin import HookContext
from crescent.core.observability_log import truncate_middle
from crescent.models.task import MAX_TOOLS_PER_LOOP, AgentLoop, Task

logger = logging.getLogger(__name__)

#: 单轮工具调用上限。超出部分不执行，回灌提示让 LLM 下一轮继续——
#: 防止模型一口气吐出几十个调用把上下文与 token 预算打爆。
#:
#: 定义点已迁至 `crescent/models/task.py`（core 层的提示词渲染也要读它，
#: 不能让 dialect 反向导入 execution）；此处保持同名导入，`from
#: ...response_parser import MAX_TOOLS_PER_LOOP` 的既有引用继续有效。

#: 有副作用（写 / 执行 / 发送 / 交互）的工具名单。**消费方是循环守卫的
#: 写类硬上限**（loop_guard._tool_overuse_hard_limit）——写类不可逆，保留
#: 计数刹车（阈值 _TOOL_HARD_LIMIT_WRITE=20）；读类幂等不设上限。
#:
#: 「写类独占一轮」的规划期强制裁剪已移除（2026-09-18，doc 09）：串行执行
#: 下同轮调用严格按模型顺序执行，不存在读写乱序，强制裁剪只剩误伤成本
#: （2026-09-17 日志 35d88408、2026-09-18 日志 2026091819183480340174 两起
#: 事故的放大器）。
#:
#: command_executor 按命令内容判定（见 _is_side_effect_call）——只读命令
#: （ls / cat / git log / grep 等）不计入写类；会改变系统状态的命令计入。
SIDE_EFFECT_TOOLS = frozenset(
    {
        # 文件写
        "file_write",
        "file_edit",
        "file_delete",
        "file_move",
        "file_restore",
        "archive_manager",
        # 系统执行（command_executor 见上方说明：按命令内容判定）
        "process_manager",
        "network_tools",
        "platform_manager",
        "desktop_notification",
        # 对外发送 / 网络写
        "send_file",
        "http_request",
        # 记忆 / 知识 / 数据写入（记忆的读走 memory_search，不在名单内）
        "memory_manager",
        "knowledge_ingest",
        "knowledge_collection",
        "data_processor",
        # 调度 / 媒体 / 技能执行
        "schedule_manager",
        "skill_run",
        "skill",
        # 交互类（会阻塞等待用户）
        "customer_input",
    }
)


def _format_culled_result(tool_name: str, tool_params: dict[str, Any]) -> str:
    """被裁剪调用的结果文本：与执行成功条目同格式（调用行 + 失败原因）。

    调用行交给 result_formatter 统一渲染（参数截断口径一致），使日志与落盘
    executes 都能直接看出被裁的是哪次调用。
    """
    from crescent.capability.tool.result_formatter import format_tool_call_for_llm
    from crescent.models.tool import ToolCallResult

    return format_tool_call_for_llm(
        tool_name,
        tool_params,
        ToolCallResult(success=False, error="该调用被系统裁剪（未执行），请调整后重新调用。"),
    )


def _is_side_effect_call(call: dict[str, Any]) -> bool:
    """调用/执行槽位是否属于「写类」。

    消费方：循环守卫的写类硬上限（loop_guard，惰性 import 本函数对
    executes 槽位分类——槽位结构 {tool_name, tool_params} 与 call 兼容）。
    曾经的第二个消费方「写类独占一轮」规划期裁剪已移除（doc 09）。

    command_executor 按命令内容判定：只读命令不写状态，不计入写类。
    分类器从严，任何不确定都归写操作。
    """
    name = call.get("tool_name")
    if name == "command_executor":
        from crescent.capability.tool.builtins.command_policy import is_read_only_command

        params = call.get("tool_params") or {}
        return not is_read_only_command(str(params.get("command", "")))
    return name in SIDE_EFFECT_TOOLS


class ResponseParserMixin:
    """LLM 输出解析与工具执行。"""

    async def _process_tool_calls(
        self,
        task: Task,
        loop_index: int,
        parsed: dict,
        agent_loop: AgentLoop,
        ctx: HookContext,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncGenerator[dict, None]:
        """执行本轮**全部**工具调用（串行），逐个 yield tool_start / tool_end 事件。

        单轮多工具（Multi-Tool-Call per Turn）：LLM 在一次响应里连续输出多个
        `[[TOOL]]` 块时，此处按顺序全部执行，而不是只跑第一个、静默丢弃其余的。

        执行顺序严格等于输出顺序——结果按 `#k/N` 编号回灌，LLM 依赖该顺序
        把结果与调用对应起来。

        被裁剪（未执行）的调用同样会补发 tool_start / tool_end(success=False)
        事件，保证实时视图与最终视图（agent_loops.executes）看到的是同一批调用。

        裁剪规则见 _plan_tool_calls（spawn 独占 / 数量上限；写类独占已移除，
        doc 09）。
        """
        calls = self._normalize_tool_calls(parsed)
        if not calls:
            return

        planned, notice = self._plan_tool_calls(calls)
        total = len(planned)

        for call_index, call in enumerate(planned, start=1):
            single_parsed = self._build_single_parsed(call)
            slot: dict = {"call_index": call_index, "call_total": total}
            yield self._tool_start_event(task, loop_index, single_parsed, call_index, total)
            await self._execute_planned_call(
                task,
                loop_index,
                single_parsed,
                agent_loop,
                ctx,
                slot,
                cancel_event=cancel_event,
                call_index=call_index,
                total=total,
            )
            yield self._tool_end_event(
                task,
                loop_index,
                single_parsed["tool_name"],
                slot.get("success", False),
                call_index,
                total,
            )
            self._collect_execute(agent_loop, slot)

        async for evt in self._emit_culled_calls(task, loop_index, calls, planned, agent_loop):
            yield evt

        self._sync_executes(agent_loop, notice)

    @staticmethod
    def _normalize_tool_calls(parsed: dict[str, Any]) -> list[dict[str, Any]]:
        """归一化本轮调用列表（兼容只提供单调用字段的 parsed）。"""
        calls = parsed.get("tool_calls") or []
        if not calls and parsed.get("tool_name"):
            # 兼容：调用方只提供了单调用的 parsed（无 tool_calls 键）
            calls = [
                {
                    "tool_name": parsed["tool_name"],
                    "tool_params": parsed.get("tool_params", {}),
                }
            ]
        return calls

    @staticmethod
    def _build_single_parsed(call: dict[str, Any]) -> dict[str, Any]:
        """把规划后的调用规整为 _process_tool_call 期望的 parsed 结构。"""
        single_parsed = {
            "tool_name": call["tool_name"],
            "tool_params": call.get("tool_params", {}),
        }
        if call.get("tool_call_id"):
            single_parsed["tool_call_id"] = call["tool_call_id"]
        if call.get("raw_arguments"):
            single_parsed["raw_arguments"] = call["raw_arguments"]
        return single_parsed

    @staticmethod
    def _tool_start_event(
        task: Task,
        loop_index: int,
        call: dict[str, Any],
        call_index: int,
        call_total: int,
    ) -> dict[str, Any]:
        """tool_start 事件（执行路径与裁剪补发路径共用同一形态）。"""
        return {
            "type": "tool_start",
            "tool": call["tool_name"],
            "args": call["tool_params"],
            "task_id": task.task_id,
            "session_id": task.session_id,
            "loop_index": loop_index,
            "call_index": call_index,
            "call_total": call_total,
        }

    @staticmethod
    def _tool_end_event(
        task: Task,
        loop_index: int,
        tool_name: str,
        success: bool,
        call_index: int,
        call_total: int,
        *,
        culled: bool = False,
        error: str = "",
    ) -> dict[str, Any]:
        """tool_end 事件；culled=True 时补裁剪标记。

        裁剪标记的位置与字段序保持既有形态（前端据此区分「执行后失败」与
        「被裁剪未执行」）。
        """
        if culled:
            return {
                "type": "tool_end",
                "tool": tool_name,
                "success": success,
                "culled": True,
                "error": error,
                "task_id": task.task_id,
                "session_id": task.session_id,
                "loop_index": loop_index,
                "call_index": call_index,
                "call_total": call_total,
            }
        return {
            "type": "tool_end",
            "tool": tool_name,
            "success": success,
            "task_id": task.task_id,
            "session_id": task.session_id,
            "loop_index": loop_index,
            "call_index": call_index,
            "call_total": call_total,
        }

    async def _execute_planned_call(
        self,
        task: Task,
        loop_index: int,
        single_parsed: dict[str, Any],
        agent_loop: AgentLoop,
        ctx: HookContext,
        slot: dict[str, Any],
        *,
        cancel_event: asyncio.Event | None,
        call_index: int,
        total: int,
    ) -> None:
        """执行单个调用，结果写入 slot。

        单调用：异常向上冒泡，由主循环标记任务 FAILED——没有「其余调用」
        需要保护，吞掉异常只会掩盖失败。
        多调用：错误隔离——单个调用失败不阻断本轮其余调用，否则第 1 个失败
        会让后面本可成功的调用全部不执行。
        """
        if total == 1:
            await self._process_tool_call(
                task,
                loop_index,
                single_parsed,
                agent_loop,
                ctx,
                cancel_event=cancel_event,
                execute_slot=slot,
            )
            return
        try:
            await self._process_tool_call(
                task,
                loop_index,
                single_parsed,
                agent_loop,
                ctx,
                cancel_event=cancel_event,
                execute_slot=slot,
            )
        except Exception as exc:
            logger.exception(
                "[TaskAgent] 工具执行异常（已隔离）: name=%s, call=%d/%d",
                single_parsed["tool_name"],
                call_index,
                total,
            )
            slot.update(
                {
                    "tool_name": single_parsed["tool_name"],
                    "tool_params": single_parsed["tool_params"],
                    "tool_result": f"[执行失败] {exc}",
                    "success": False,
                    "error": str(exc),
                }
            )

    async def _emit_culled_calls(
        self,
        task: Task,
        loop_index: int,
        calls: list[dict[str, Any]],
        planned: list[dict[str, Any]],
        agent_loop: AgentLoop,
    ) -> AsyncGenerator[dict, None]:
        """为被裁剪（未执行）的调用补落盘记录与配对事件。

        native 协议消息配对完整：被裁剪的调用必须生成对应 tool_call_id 的
        tool error，否则回灌时 assistant.tool_calls 与 role="tool" 消息缺号，
        OpenAI 协议校验直接 400（设计大纲 §4.4 / §10.3）。同时补发
        tool_start / tool_end 事件：裁剪条目本来只进落盘记录，实时视图收不到
        事件，会出现「流式没有、最终列表却有红条」的错觉。
        """
        from crescent.execution.task_agent import SPAWN_SUB_TASKS

        if not any(c.get("tool_call_id") for c in calls):
            return
        for c in calls:
            if c in planned or not c.get("tool_call_id"):
                continue
            err_slot = self._build_culled_slot(c, len(planned), len(calls))
            self._collect_execute(agent_loop, err_slot)

            # spawn_sub_tasks 例外：它的事件会被前端解释为「子 Agent 批次
            # 容器」（见 chat.js tool_start 分支），而裁剪掉的重复 spawn
            # 并没有真的拉起子任务——补发事件会建出幽灵容器，故只落盘不发。
            if err_slot["tool_name"] == SPAWN_SUB_TASKS:
                continue
            yield self._tool_start_event(
                task, loop_index, err_slot, err_slot["call_index"], err_slot["call_total"]
            )
            yield self._tool_end_event(
                task,
                loop_index,
                err_slot["tool_name"],
                False,
                err_slot["call_index"],
                err_slot["call_total"],
                culled=True,
                error=err_slot["error"],
            )

    @staticmethod
    def _build_culled_slot(
        call: dict[str, Any], planned_count: int, call_total: int
    ) -> dict[str, Any]:
        """被裁剪调用的落盘槽位（与执行成功条目同格式）。"""
        tool_name = call.get("tool_name", "")
        # 与执行成功条目同格式（[工具调用] name(params) 打头）：落盘记录与日志
        # 自描述，不必回头去翻 assistant.tool_calls 才知道被裁的是哪次调用；
        # 参数按 result_formatter 同口径截断
        return {
            "call_index": planned_count + 1,
            "call_total": call_total,
            "tool_name": tool_name,
            "tool_params": call.get("tool_params", {}),
            "tool_call_id": call.get("tool_call_id", ""),
            "raw_arguments": call.get("raw_arguments", ""),
            "tool_result": _format_culled_result(tool_name, call.get("tool_params") or {}),
            "success": False,
            "error": "culled_by_planner",
        }

    @staticmethod
    def _sync_executes(agent_loop: AgentLoop, notice: str) -> None:
        """统一同步：executes 为权威列表，execute 保留首条视图（存量只读方无需改动）。"""
        if not agent_loop.executes:
            return
        if notice:
            # 裁剪提示挂在本轮最后一条结果尾部——LLM 读取工具结果时会看到
            last = agent_loop.executes[-1]
            last["tool_result"] = f"{last.get('tool_result', '')}\n\n[系统提示] {notice}"
        agent_loop.execute = agent_loop.executes[0]

    @staticmethod
    def _collect_execute(agent_loop: AgentLoop, slot: dict) -> None:
        """把一个调用的执行记录收进本轮 executes 列表。"""
        if not slot:
            return
        agent_loop.executes.append(dict(slot))

    @staticmethod
    def _plan_tool_calls(calls: list[dict]) -> tuple[list[dict], str]:
        """规划本轮实际执行哪些调用（串行执行，不做并发）。

        Returns:
            (本轮执行的调用列表, 未执行部分的提示文案)。无裁剪时提示为 ""。
        """
        from crescent.execution.task_agent import SPAWN_SUB_TASKS

        if not calls:
            return [], ""

        # 1. spawn_sub_tasks 是执行原语，自身会并发拉起子任务 → 必须独占一轮
        spawn_idx = next(
            (i for i, c in enumerate(calls) if c.get("tool_name") == SPAWN_SUB_TASKS),
            None,
        )
        if spawn_idx is not None:
            rest = len(calls) - 1
            notice = (
                f"本轮共 {len(calls)} 个工具调用，spawn_sub_tasks 必须独占一轮，"
                f"仅执行了它，其余 {rest} 个请下一轮再调用。"
                if rest
                else ""
            )
            return [calls[spawn_idx]], notice

        # 2. 数量上限（写类独占已移除：串行执行下同轮按序执行无读写乱序，
        #    强制裁剪是冗余成本——doc 08 §10 / doc 09）
        if len(calls) > MAX_TOOLS_PER_LOOP:
            notice = (
                f"本轮共 {len(calls)} 个工具调用，超出单轮上限 "
                f"{MAX_TOOLS_PER_LOOP}，仅执行了前 {MAX_TOOLS_PER_LOOP} 个，"
                "其余请下一轮再调用。"
            )
            return calls[:MAX_TOOLS_PER_LOOP], notice

        return calls, ""

    async def _process_tool_call(
        self,
        task: Task,
        loop_index: int,
        parsed: dict,
        agent_loop: AgentLoop,
        ctx: HookContext,
        cancel_event: asyncio.Event | None = None,
        execute_slot: dict | None = None,
    ) -> None:
        """处理单个工具调用：插件钩子 → 执行 → 结果记录。

        spawn_sub_tasks 是执行原语而非普通工具，由此方法拦截后直接委托给
        _handle_spawn_sub_tasks（透传 cancel_event 供子任务取消传播），
        不经过 ToolManager。

        execute_slot: 单轮多调用时传入的槽位 dict，结果写入该槽而非
        agent_loop.execute（后者只保留首条视图）。
        """
        from crescent.execution.task_agent import SPAWN_SUB_TASKS

        tool_name = parsed["tool_name"]
        tool_params = parsed.get("tool_params", {})
        tool_call_id = parsed.get("tool_call_id")
        raw_arguments = parsed.get("raw_arguments")

        # ── 拦截 spawn_sub_tasks（执行原语，不走 ToolManager）──
        if tool_name == SPAWN_SUB_TASKS:
            await self._handle_spawn_sub_tasks(
                task,
                tool_params,
                agent_loop,
                loop_index,
                cancel_event=cancel_event,
            )
            # 子任务执行器直接写 agent_loop.execute，同步进槽位供上层收集
            if execute_slot is not None and agent_loop.execute:
                execute_slot.update(agent_loop.execute)
            return

        logger.info(
            "[TaskAgent] 执行工具: name=%s, params=%s",
            tool_name,
            truncate_middle(json.dumps(tool_params, ensure_ascii=False), 300),
        )

        ctx.data["tool_name"] = tool_name
        ctx.data["tool_params"] = tool_params
        tool_ctx = await self._plugin_manager.fire("on_tool_call", ctx)

        if not tool_ctx.blocked:
            _t5 = time.monotonic()
            tool_result = await self._handle_tool_call(tool_name, tool_params, task)
            _t6 = time.monotonic()
            logger.debug(
                "[TaskAgent] 工具执行完成: name=%s, success=%s, 耗时=%.1fms",
                tool_name,
                tool_result.get("success"),
                (_t6 - _t5) * 1000,
            )
            record = {
                "tool_name": tool_name,
                "tool_params": tool_params,
                # native 协议配对：保存 provider 的 tool_call_id 与原始 arguments
                "tool_call_id": tool_call_id or "",
                "raw_arguments": raw_arguments or "",
                # 持久化保全量（含完整参数与结果），供回溯/前端回放；
                # 面向 LLM 的截取在上下文组装环节按预算执行；日志仍用展示副本防爆日志
                "tool_result": tool_result.get(
                    "full_call_info_full",
                    tool_result.get("full_call_info", tool_result.get("llm_feedback", "")),
                ),
                "success": tool_result.get("success", True),
                "error": tool_result.get("error", ""),
                # 命令类工具的退出码（其他工具为 None）：非零退出仍是 success=True，
                # 由消费方结合 exit_code 判断命令成败
                "exit_code": tool_result.get("exit_code"),
                # 停止信号码（StopSignalCode / None）：循环守卫停止信号快速路径的
                # 唯一判定依据（不扫描 tool_result 文本，见 models/stop_signal.py）
                "stop_signal": tool_result.get("stop_signal"),
            }
            ctx.data["tool_result"] = tool_result
            await self._plugin_manager.fire("on_tool_result", ctx)
        else:
            record = {
                "tool_name": tool_name,
                "tool_params": tool_params,
                "tool_call_id": tool_call_id or "",
                "raw_arguments": raw_arguments or "",
                "tool_result": f"[执行失败] 工具调用被拦截: {tool_ctx.block_reason}",
                "success": False,
                "error": tool_ctx.block_reason,
            }
        if execute_slot is not None:
            execute_slot.update(record)
        else:
            agent_loop.execute = record

    async def _handle_tool_call(self, tool_name: str, params: dict, task=None) -> dict:
        """执行工具调用并返回结构化结果。

        使用统一的 result_formatter 进行格式化，确保 LLM 收到清晰的结果反馈。

        Returns:
            dict: 包含 success, result, error, llm_feedback, full_call_info 字段。
                  llm_feedback 是面向 LLM 的结果描述，始终包含成功/失败状态。
                  full_call_info 是完整的工具调用+结果信息（含参数）。
        """
        from crescent.capability.tool.result_formatter import build_llm_feedback

        result = await self._tool_manager.execute(
            tool_name,
            params,
            task.task_id if task else "",
            task_metadata=task.metadata if task else None,
            session_id=task.session_id if task else "",
        )
        return build_llm_feedback(
            tool_name=tool_name,
            params=params,
            result=result,
        )

    def _parse_llm_response(
        self,
        response: str,
        dialect=None,
        native_reasoning: str = "",
    ) -> dict:
        """解析 LLM 响应，提取 thinking / summary / tool_call / result。

        summary / result / tool_call 段落按「决议方言主解析 + 注册表兜底链」处理
        （默认方言为 native，文本哨兵由 text 方言承载；兜底链保留旧版 XML 标签识别）。
        thinking **不再从 content 标签解析**，仅由 ``native_reasoning``
        （provider 的 reasoning_content）承载。

        summary 支持可选属性:
        - persist="true": 该结论进入 Pinned 区域
        - pin_replace="N": 替换第 N 条 Pinned 条目
        - pin_replace="3,5": 把这几个编号的条目合并成一条（-N +1，内容落最小编号位）
          解析结果统一放 ``summary_pin_replace``（升序编号列表，单编号也是列表）

        result 支持可选属性:
        - finish="Y": 本轮即任务最终交付（`_finalize_task` 据此取交付物）
        - finish="N": 本轮只是过程说明，后续仍会继续

        native_reasoning: 所有方言路径下由 provider 返回的 reasoning_content 全文，
        归一后作为 thinking 返回（不进 result）。

        2026-09-24 协议统一：无协议标记时**整段文本视为 result**（规则 1）。
        此前的「native + reasoning 非空 → content 折进 thinking 并清空 result」
        防护已按裁定推翻；它的原职责（防止过程废话被当成最终交付）现由 finish
        标注承担——未标注的 result 不会被 `_finalize_task` 认作最终交付。
        """
        stripped = response.strip()
        native_reasoning = (native_reasoning or "").strip()

        candidates = self._dialect_candidates(dialect)
        # 工具调用：决议方言主解析 + 兜底链（一次可能解析出多个调用）
        parsed_tools = self._parse_tool_calls_with_fallback(stripped, dialect)
        parsed_tool = parsed_tools[0] if parsed_tools else None
        if len(parsed_tools) > 1:
            logger.debug(
                "本轮解析到 %d 个工具调用: %s",
                len(parsed_tools),
                [c["tool_name"] for c in parsed_tools],
            )
        # 语义段：各方言解析方法依次尝试，首个非 None 命中生效
        # result 段自 2026-09-24 起返回 {"text", "finish"}（finish 标注是否收尾）
        # thinking 不再从 content 标签解析：它由 reasoning_content（StreamDelta 类别）
        # 承载，经 native_reasoning 参数传入并作为唯一来源。
        summary_info = self._first_segment_parse(candidates, stripped, "parse_summary")
        result_info = self._first_segment_parse(candidates, stripped, "parse_result")

        summary_text, summary_persist, summary_pin_replace = self._summary_fields(summary_info)

        if parsed_tool:
            return self._tool_call_parse_result(
                parsed_tool,
                parsed_tools,
                native_reasoning,
                summary_text,
                summary_persist,
                summary_pin_replace,
                result_info,
            )
        # 命中任一语义段（result 或 summary）即走段解析；两者都无才是纯文本整段
        if result_info is not None or summary_info is not None:
            return self._segment_parse_result(
                result_info,
                native_reasoning,
                summary_text,
                summary_persist,
                summary_pin_replace,
            )
        return self._plain_text_parse_result(response, stripped, native_reasoning)

    @staticmethod
    def _summary_fields(summary_info: dict[str, Any] | None) -> tuple[str, bool, Any]:
        """从 summary 语义段解析结果提取 (文本, persist, pin_replace)。"""
        if not summary_info:
            return "", False, None
        return (
            summary_info.get("text", ""),
            bool(summary_info.get("persist")),
            summary_info.get("pin_replace"),
        )

    @staticmethod
    def _result_fields(
        result_info: dict[str, Any] | None,
    ) -> tuple[str, bool | None]:
        """从 result 语义段解析结果提取 (文本, finish 标注)。

        finish 为 None 表示开哨兵未带该属性（存量格式 / 模型未标注）——
        消费方一律按未标注处理，不推断为 Y。
        """
        if not result_info:
            return "", None
        finish = result_info.get("finish")
        return str(result_info.get("text", "")), (
            finish if isinstance(finish, bool) else None
        )

    @staticmethod
    def _tool_call_parse_result(
        parsed_tool: dict[str, Any],
        parsed_tools: list[dict[str, Any]],
        native_reasoning: str,
        summary_text: str,
        summary_persist: bool,
        summary_pin_replace: Any,
        result_info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """工具调用分支：thinking / summary / result 语义段随调用一并返回。

        result 必须带上：协议统一后「边说边干」是常态（同一轮里既有过程说明
        又有工具调用），finish=N 的过程说明由此进入 `loop.thinking["result"]`。
        早期实现丢弃了工具轮次的 result，会让「最后一条 finish=Y」的扫描看不
        到这些轮次，等于把标注白写。

        thinking 取自 native_reasoning（reasoning_content），不再来自 content 标签。
        """
        from crescent.execution.task_agent import normalize_llm_text

        tool_name = parsed_tool["tool_name"]
        thinking = normalize_llm_text(native_reasoning, "thinking")
        result_text, result_finish = ResponseParserMixin._result_fields(result_info)
        logger.debug(
            "方言解析: tool=%s, thinking_len=%d, summary=%s, finish=%s",
            tool_name,
            len(thinking),
            summary_text[:30] if summary_text else "-",
            result_finish,
        )
        return {
            "thinking": thinking,
            "tool_name": tool_name,
            "tool_params": parsed_tool["tool_params"],
            # 本轮全部工具调用（按输出顺序）；单调用时长度为 1
            "tool_calls": parsed_tools,
            "summary": summary_text,
            "summary_persist": summary_persist,
            "summary_pin_replace": summary_pin_replace,
            "result": result_text,
            "result_finish": result_finish,
            "thinking_source": "reasoning_content" if thinking else "",
        }

    @staticmethod
    def _segment_parse_result(
        result_info: dict[str, Any] | None,
        native_reasoning: str,
        summary_text: str,
        summary_persist: bool,
        summary_pin_replace: Any,
    ) -> dict[str, Any]:
        """语义段分支：命中 result 标签（thinking 来自 reasoning_content）。"""
        from crescent.execution.task_agent import normalize_llm_text

        result_text, result_finish = ResponseParserMixin._result_fields(result_info)
        result_text = result_text.strip()
        thinking_text = normalize_llm_text(native_reasoning, "thinking")
        result_text = normalize_llm_text(result_text, "result")
        logger.debug(
            "语义段解析: result_len=%d, thinking_len=%d, summary=%s, finish=%s",
            len(result_text),
            len(thinking_text),
            summary_text[:30] if summary_text else "-",
            result_finish,
        )
        return {
            "thinking": thinking_text,
            "result": result_text,
            "result_finish": result_finish,
            "summary": summary_text,
            "summary_persist": summary_persist,
            "summary_pin_replace": summary_pin_replace,
            "thinking_source": "reasoning_content" if thinking_text else "",
        }

    @staticmethod
    def _plain_text_parse_result(
        response: str, stripped: str, native_reasoning: str
    ) -> dict[str, Any]:
        """无协议标记分支：整段文本当作本轮 result（协议统一后的规则 1）。

        2026-09-24 裁定：**推翻**此前的 native 折叠防护——无标签即整段视为回复
        内容，native 路径不再把 content 折进 thinking、也不再清空 result。
        原防护的职责（防止「我来帮你查一下」这类过程废话被当成最终交付）改由
        finish 标注承担：未标注（finish=None）不会被 `_finalize_task` 认作最终
        交付，它只在「整个任务没有任何 finish=Y」时才作为旧行为回退的取值。

        reasoning_content 仍原样作为 thinking 返回，不与 content 混流。
        """
        from crescent.execution.task_agent import normalize_llm_text

        logger.debug(
            "LLM 响应无协议标记，整段作为 result（native_reasoning=%s）: %s",
            bool(native_reasoning),
            truncate_middle(str(response), 500),
        )
        return {
            "thinking": (
                normalize_llm_text(native_reasoning, "thinking")
                if native_reasoning
                else ""
            ),
            "result": normalize_llm_text(stripped, "result"),
            "result_finish": None,
            "summary": "",
            "summary_persist": False,
            "summary_pin_replace": None,
            "thinking_source": "reasoning_content" if native_reasoning else "",
        }

    def _dialect_candidates(self, dialect=None) -> list:
        """方言候选链：决议方言在前，随后注册表兜底链（去重）。"""
        from crescent.core.tool_dialects import DialectRegistry

        registry = DialectRegistry.get()
        if dialect is None:
            engine = getattr(self, "_llm_engine", None)
            if engine is not None and hasattr(engine, "get_tool_dialect"):
                dialect = engine.get_tool_dialect("agent_loop")
            else:
                dialect = registry.resolve(None)
        return [dialect] + [d for d in registry.fallback_chain() if d is not dialect]

    @staticmethod
    def _first_segment_parse(candidates, text: str, method: str):
        """语义段解析兜底链：候选链依次执行指定解析方法，首个非 None 生效。"""
        primary = candidates[0]
        for d in candidates:
            parsed = getattr(d, method)(d.sanitize(text))
            if parsed is not None:
                if d is not primary:
                    logger.debug("语义段 %s 由兜底方言 %s 解析", method, d.name)
                return parsed
        return None

    def _parse_tool_calls_with_fallback(self, text: str, dialect=None) -> list[dict]:
        """工具调用解析（复数）：决议方言主解析，未命中时按兜底链依次尝试。

        兜底链来自 config/tool_dialects.json（保底含 text + xml），
        用于存量会话历史回放与模型回退输出旧格式的兼容。

        **native 方言例外**：结构化 tool_calls 由 Provider/Aggregator 提供，
        文本路径恒返回 []；文本协议残片视为模型异常行为直接暴露（验证阶段
        不做兜底，见设计大纲 §4.4），禁止 text/xml 兜底误吞结构化调用。

        Returns:
            全部工具调用（按输出顺序），无调用时返回 []。
        """
        candidates = self._dialect_candidates(dialect)
        primary = candidates[0]
        if primary.name == "native":
            return []
        for d in candidates:
            parsed_list = d.parse_tool_calls(d.sanitize(text))
            if parsed_list:
                if d is not primary:
                    logger.debug(
                        "工具调用由兜底方言 %s 解析: %s",
                        d.name,
                        [c.get("tool_name") for c in parsed_list],
                    )
                return parsed_list
        return []

    def _parse_tool_call_with_fallback(self, text: str, dialect=None) -> dict | None:
        """取首个工具调用（兼容路径）。"""
        calls = self._parse_tool_calls_with_fallback(text, dialect)
        return calls[0] if calls else None

    # 注（docs/审查与方案/记忆类型定义与生命周期改造方案.md）：请求 / 响应 / 工具结果的日志职责已重新分工——
    #   - 摘要（INFO，带 req= / task= / session= / loop=，内容按 truncate_middle 截断）
    #     由 LLMEngine 与 ToolManager 直接打印进 crescent.log；
    #   - 全量内容落 llm_request.log / llm_response.log / tool_call.log。
    # 原先此处的 _log_llm_request / _log_llm_response / _log_tool_result 与上述摘要
    # 完全重复、且拿不到 request_id 无法跳转全量日志，已删除（同一事实只打一次）。
