"""上下文策略抽象基类（ContextPipeline 的「父类」）。

设计文档: docs/审查与方案/上下文管线架构方案.md §3

一个 ``compression_mode``（``task`` / ``chat``）对应一个 ``BaseContextStrategy``
子类，**组装与压缩同处一个类**——因为两种模式在上下文组装上也有区别，不能只在
压缩环节分叉。

与工具调用的形态同构：

    BaseTool(abc.ABC)            → BaseContextStrategy(abc.ABC)
    ToolRegistry                 → ContextRegistry
    ToolManager（统一入口）       → ContextPipeline

职责切分（docs/审查与方案/上下文管线架构方案.md §3.2）：

  父类（模板方法 ``assemble``）：
    - 触发判定（上一轮真实 prompt_tokens > token_budget * compress_trigger_ratio）
    - 降级阶梯编排：S0 折叠（子类钩子）→ S1 工具入参/结果预览截断 →
      S2 整条淘汰最老折叠记录（子类钩子）→ 终结任务抛异常
    - 折叠后重建握手（``rebuilt_required`` → 二次 build → 再走 S1/S2）
    - 埋点

  子类（模式特有）：
    - ``build_context``：布局渲染（固定段 / 历史段 / 尾部）
    - ``fold``：S0 折叠实现（游标语义、折叠边界、素材组装、记录 prompt）
    - ``shrink_records``：S2 整条淘汰最老折叠记录
    - ``meta``：模式元信息
"""

from __future__ import annotations

import abc
import copy
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from crescent.capability.context.token_utils import estimate_tokens
from crescent.models.context import AssembledContext, CompressionConfig, FoldRecord

if TYPE_CHECKING:
    from crescent.models.context import (
        ChatMessage,
        ContextPlan,
        ContextUnit,
        FoldRecord,
        StableContext,
    )
    from crescent.models.task import Task

logger = logging.getLogger(__name__)

#: 折叠记录消息的前缀标记（``ContextManager._format_fold_record`` 产出）。
#: S2 淘汰记录时按此前缀从消息列表中摘除对应消息。
FOLD_RECORD_MARKER = "【历史折叠记录 "

#: 工具结果消息的标记（方言渲染的 user 消息，见 ``ContextManager``）。
TOOL_RESULT_MARKER = "[工具结果"

#: 预览截断的省略标记。
_PREVIEW_ELLIPSIS = "\n…（中间省略）…\n"


class ContextOverflowError(RuntimeError):
    """压缩阶梯走完（S0 折叠 → S1 预览截断 → S2 淘汰记录）仍超窗。

    这是**正常路径不应出现**的终局：单个任务自身吃掉整个窗口，或固定段
    （system / Skill / 记忆）本身就超预算。按 docs/审查与方案/上下文压缩目标形态.md §4 的出口定义，
    此时**终结当前任务并抛异常**——继续把超窗 prompt 发给 provider 只会
    换来截断或报错，不如显式失败让用户看到原因。
    """


@dataclass(frozen=True)
class StrategyMeta:
    """策略元信息（纯数据，不含逻辑），对应工具侧的 ``ToolMeta``。

    Attributes:
        mode: 模式名，与工作区 ``compression_mode`` 取值一致（``task`` / ``chat``）。
        display_name: 人类可读名称，用于日志与配置界面。
        folds: 是否含 LLM 折叠环节。``chat`` 的闲聊脉络更新也走 LLM，但语义上
            「不折叠任务过程」，故用本字段区分。
        default_params: 该模式的默认参数（工作区不覆盖参数，仅选模式）。
    """

    mode: str = ""
    display_name: str = ""
    folds: bool = True
    default_params: dict = field(default_factory=dict)


class BaseContextStrategy(abc.ABC):
    """一个模式的「上下文组装 + 压缩」实现。

    子类负责：
      - ``meta``：模式元信息
      - ``build_context``：加载会话/工作区数据并完成布局渲染
      - ``fold``：S0 折叠（可选，默认不折叠）

    调用方（``TaskAgent`` / AgentLoop）只持有 ``ContextPipeline``，不感知具体模式。
    """

    def __init__(self, config: CompressionConfig | None = None) -> None:
        self._config = config or CompressionConfig()

    @property
    def config(self) -> CompressionConfig:
        """本策略生效的压缩参数（只读）。"""
        return self._config

    @property
    def context_manager(self):
        """布局渲染器（``ContextManager``）。

        约定：子类 ``__init__`` 必须把 ``ContextManager`` 实例赋给 ``self._context``
        （固定段渲染与计划装配都由它提供，两种模式共用同一份实现）。
        """
        cm = getattr(self, "_context", None)
        if cm is None:
            raise RuntimeError(
                f"{type(self).__name__} 未提供 self._context（布局渲染器）"
            )
        return cm

    @property
    @abc.abstractmethod
    def meta(self) -> StrategyMeta:
        """策略元信息（纯数据）。"""

    async def assemble(
        self,
        task: Task,
        interventions: list[str] | None = None,
    ) -> AssembledContext:
        """模板方法：组装 → 压缩检查 → 折叠后重建（若发生折叠）。

        Args:
            task: 当前任务（含 ``metadata["compression_mode"]`` / ``workspace_id``）。
            interventions: 本轮用户干预文本列表。

        Returns:
            最终可交给 LLM 的 ``AssembledContext``。压缩产物（若发生）已在返回体上
            标注（``compressed`` / ``compress_stages``），折叠后的重建在本方法内部
            完成，调用方无需二次 build。
        """
        import time

        _t0 = time.monotonic()
        context = await self.build_context(task, interventions)
        _t1 = time.monotonic()
        logger.debug(
            "[%s] 上下文构建耗时: %.1fms, tokens=%d, messages=%d",
            type(self).__name__,
            (_t1 - _t0) * 1000,
            context.token_estimate,
            len(context.messages),
        )
        context = await self.check_and_compress(context, task=task)
        _t2 = time.monotonic()
        logger.debug(
            "[%s] 压缩检查耗时: %.1fms, compressed=%s",
            type(self).__name__,
            (_t2 - _t1) * 1000,
            context.compressed,
        )
        # S0 折叠只在**数据源**上动刀（写折叠记录 + 推进游标），不对已渲染的
        # messages 做插删，因此折叠后必须重新 build 一次，让轮次区按新游标重装。
        # 二次 build 的 loops / StableContext 均命中内存缓存，成本≈纯 CPU 渲染；
        # 每轮最多一次重建，防止折叠不彻底时抖动（仍超窗则交 S1/S3/S4）。
        if getattr(context, "rebuilt_required", False):
            # 二次 build 会把记忆加载 / 记账再跑一遍；同一次 task 的曝光只该记一次，
            # 否则记满两次 R（提前归档 + freq 被压低）—— 审查 P2。
            self._context.suppress_memory_round(True)
            try:
                context = await self.build_context(task, interventions)
            finally:
                self._context.suppress_memory_round(False)
            context.rebuilt_required = False
            context.compressed = True
            context.compress_stages.append("s0_fold_rebuilt")
            # 重建后的上下文尚未经过 LLM 调用，没有新真实值可比（沿用重建前的
            # 上一轮真实值只会误判），清零回落估算口径，对重建后的实际内容做
            # 超限兜底检查（S0 折叠已按估算把总量压到 target 附近）
            context.last_real_prompt_tokens = 0
            # 折叠后仍超阈值（极端：单个任务自身吃掉大部分窗口）→ 只走 S1/S3/S4，
            # 不再折叠（每轮最多一次折叠 + 一次重建）
            context = await self.check_and_compress(context, task=task, allow_fold=False)
            logger.info(
                "[%s] S0 折叠后重建上下文: task_id=%s tokens=%d messages=%d",
                type(self).__name__,
                task.task_id,
                context.token_estimate,
                len(context.messages),
            )
        return context

    @abc.abstractmethod
    async def build_context(
        self,
        task: Task,
        interventions: list[str] | None = None,
    ) -> AssembledContext:
        """布局渲染：产出本轮未压缩的上下文。"""

    async def render_messages(
        self,
        *,
        stable_ctx: StableContext,
        task: Task,
        history_messages: list[ChatMessage],
        detail_loops: list,
        dynamic_tool_instruction: str = "",
        interventions: list[str] | None = None,
        is_sub_agent: bool = False,
        dialect=None,
    ) -> list[ChatMessage]:
        """固定段骨架（父类唯一实现）+ 子类注入的历史段。

        序列（docs/审查与方案/上下文管线架构方案.md §9 第 3 条「抽到父类，只让历史段按模式分叉」）：:

            [0] system → [0.5] 子 Agent 快照 → <history_messages：子类>
            → [K+1] 当前输入 → 当前 loops → 记忆+Skill → tail → 干预

        task / chat 的差异**全部**落在 ``history_messages``（task = 折叠记录 +
        任务索引 + 前序轮次；chat = 历史记忆 + 折叠记录 + 近端逐字窗），固定段
        一字不改。

        Args:
            history_messages: 子类渲染好的历史段消息（位置在固定段中间）。
            detail_loops: 当前任务仍注入的 loops（游标可能在任务内部）。
        """
        cm = self.context_manager
        messages = cm.build_skeleton_head(stable_ctx, task)
        messages.extend(history_messages)
        messages.extend(
            await cm.build_skeleton_tail(
                stable_ctx,
                task,
                detail_loops,
                dynamic_tool_instruction=dynamic_tool_instruction,
                interventions=interventions,
                is_sub_agent=is_sub_agent,
                dialect=dialect,
            )
        )
        return messages

    # ── 折叠机制共用件（两种模式字节级一致，故放父类）─────────────────
    #
    # docs/审查与方案/上下文压缩目标形态.md 把「折叠边界选择 / 折叠 prompt / 记录格式」划给子类，把「游标语义、
    # 阶梯编排、原子性」划给父类。但游标的**推导规则**（游标 = 第一个未被折叠的
    # 单元位置，锚在该任务 User 行的行号上）与折叠素材口径两模式完全相同，只在
    # 这里实现一份，避免 chat 复制 task 的 20 行后与 task 悄悄漂移。

    def collect_fold_material(self, plan: ContextPlan, fold_units: list[ContextUnit]) -> str:
        """被折叠单元的纯文本时间线（记录正文 LLM 的输入，来自原始 loop 数据）。

        素材只含「用户输入 + 执行内容」：Skill 指导文档属于固定段、不是 unit，
        天然不在此处（docs/审查与方案/上下文压缩目标形态.md §4.2）；每个被
        覆盖任务的用户输入取其 ``description`` 原文，避免记录里只剩工具流水。
        超预算时头尾各留一半——最近的轮次对「接下来做什么」最有价值。
        """
        budget = max(1000, self._config.fold_input_max_chars)
        parts: list[str] = []
        seen_tasks: set[str] = set()
        for u in fold_units:
            if u.task_id and u.task_id not in seen_tasks:
                seen_tasks.add(u.task_id)
                desc = str((plan.task_facts.get(u.task_id) or {}).get("description") or "")
                desc = desc.replace("\n", " ").strip()
                if desc:
                    parts.append(f"【任务 {u.task_id}】{desc}")
            if u.text:
                parts.append(u.text)
        text = "\n".join(parts)
        if len(text) <= budget:
            return text
        head = budget // 2
        tail = budget - head
        return text[:head] + "\n…（中间轮次省略）…\n" + text[-tail:]

    @staticmethod
    def derive_cursor(plan: ContextPlan, fold_units: list[ContextUnit]) -> dict:
        """由折叠集合推导新游标 = 第一个未被折叠的单元位置。

        游标语义：折叠记录覆盖到游标之前（不含游标），游标指向的单元及其之后
        的所有单元都完整注入。锚点 = 该任务 User 行的 ``anchor_line``（任务创建
        前该行已落盘，故当前任务也有锚点，可在任务内部起止）；会话中查不到
        User 行的历史任务（``anchor_line < 0``）无法锚定，返回 ``{}`` 表示本次
        不折叠。全部已知单元都被折叠时，游标停在最后一个被折叠单元之后
        （``loop_index + 1``），装载时该任务只剩 ``User`` 原文在场。
        """
        if not fold_units:
            return {}
        folded = {(u.task_id, u.loop_index) for u in fold_units}
        first_kept = next(
            (u for u in plan.units if (u.task_id, u.loop_index) not in folded), None
        )
        if first_kept is not None and first_kept.anchor_line >= 0:
            return {
                "task_id": first_kept.task_id,
                "loop_index": first_kept.loop_index,
                "anchor_line": first_kept.anchor_line,
            }
        last = fold_units[-1]
        if last.anchor_line < 0:
            return {}
        return {
            "task_id": last.task_id,
            "loop_index": last.loop_index + 1,
            "anchor_line": last.anchor_line,
        }

    def merge_fold_records(
        self,
        existing: list[FoldRecord],
        new_records: list[FoldRecord],
    ) -> list[FoldRecord]:
        """把新记录并入既有记录：按 ``coverage.from`` 去重 + FIFO 整条淘汰。

        - 去重：游标写失败后重试会重新折同一前缀，此时覆盖同一起点的旧记录被替换，
          避免重复记录（记录与游标的一致性由此保证）。
        - FIFO：超过 ``fold_max_records`` 时从最旧整条删起，但不少于
          ``fold_min_records`` 条（docs/审查与方案/上下文压缩目标形态.md §3/§4.2）。
        """
        def _start(record: FoldRecord) -> tuple[str, object]:
            src = record.coverage.get("from") or {}
            return (str(src.get("task_id", "")), src.get("loop_index", -1))

        starts = {_start(r) for r in new_records}
        records = [r for r in existing if _start(r) not in starts]
        records.extend(new_records)
        limit = max(1, int(self._config.fold_max_records))
        floor = max(1, int(self._config.fold_min_records))
        if len(records) > limit:
            records = records[-max(limit, floor) :]
        return records

    @staticmethod
    def build_fold_record(
        plan: ContextPlan,
        fold_units: list[ContextUnit],
        text: str,
        *,
        existing: list[FoldRecord] | None = None,
    ) -> FoldRecord:
        """由折叠集合构造一条新记录：coverage = 首末单元区间（可在 task 内部起止）。

        Args:
            existing: 本次折叠已构造的其它记录（一条记录一个 form 段），
                用于让多条新记录的 id 依次递增。
        """
        first, last = fold_units[0], fold_units[-1]
        known = list(plan.fold_records) + list(existing or [])
        next_id = max((r.id for r in known), default=0) + 1
        return FoldRecord(
            id=next_id,
            coverage={
                "from": {"task_id": first.task_id, "loop_index": first.loop_index},
                "to": {"task_id": last.task_id, "loop_index": last.loop_index},
            },
            text=text,
            created_at=datetime.now().isoformat(),
        )

    async def drop_oldest_fold_record(
        self,
        context: AssembledContext,
        task: Task | None = None,
    ) -> int:
        """S2 标准实现：整条淘汰最老的折叠记录（docs/审查与方案/上下文压缩目标形态.md §3/§4）。

        淘汰单位是**整条记录**（不裁剪 coverage），最少保留
        ``fold_min_records`` 条；被淘汰任务的原文仍在 ``task_loop.jsonl``。

        Returns:
            实际淘汰的条数（0 = 无存储 / 读取失败 / 已到下限）。
        """
        session_id = getattr(task, "session_id", "") if task is not None else ""
        storage = getattr(self, "_storage", None)
        if not session_id or storage is None:
            return 0

        try:
            records = await storage.read_fold_records(session_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("[S2] 折叠记录读取失败，无法淘汰: %s", e)
            return 0

        floor = max(1, int(self._config.fold_min_records))
        if len(records) <= floor:
            logger.warning(
                "[S2] 折叠记录已到下限（%d 条 ≤ %d），无法继续淘汰",
                len(records),
                floor,
            )
            return 0

        kept = records[1:]
        try:
            await storage.write_fold_records(session_id, kept)
        except Exception as e:  # noqa: BLE001
            logger.warning("[S2] 折叠记录淘汰写盘失败，本次不淘汰: %s", e)
            return 0

        logger.info(
            "[S2] 淘汰最老折叠记录: session=%s id=%s 剩余=%d 条（下限 %d）",
            session_id,
            records[0].get("id"),
            len(kept),
            floor,
        )
        return 1

    async def fold(
        self,
        context: AssembledContext,
        task: Task | None = None,
    ) -> AssembledContext | None:
        """S0 折叠钩子（模式特有）。

        返回 ``None`` 表示本次不折叠（不支持折叠 / 无可折叠单元 / 生成或写盘失败），
        父类据此降级走 S1/S2。默认实现不折叠。
        """
        return None

    async def shrink_records(
        self,
        context: AssembledContext,
        task: Task | None = None,
    ) -> int:
        """S2 淘汰钩子（模式特有）：整条删除最老的折叠记录。

        Returns:
            实际删除的记录条数（0 = 没有可删的记录，或已到 ``fold_min_records``
            下限）。默认实现不淘汰。
        """
        return 0

    async def check_and_compress(
        self,
        context: AssembledContext,
        task: Task | None = None,
        allow_fold: bool = True,
    ) -> AssembledContext:
        """检查 token 并在超阈值时执行压缩（async: S0/S2 需要读写存储）。

        触发条件：**上一轮真实 prompt_tokens**（usage 口径）>
        token_budget * compress_trigger_ratio。0.85 的比例已为本轮新增内容
        预留余量，判定本身不再做估算（估算与真实分词在代码/JSON 密集负载下
        偏差可达 ~20%，按估算判定会漏触发直至撑爆窗口）。
        上一轮真实值为 0（会话首轮，无 usage 可参考）时回退 token_estimate。

        阶梯（docs/审查与方案/上下文压缩目标形态.md §4）：

          S0 折叠 → S1 工具入参/结果按 ``tool_preview_chars`` 前后截断 →
          S2 从最老折叠记录整条删起（最少留 ``fold_min_records`` 条）→
          仍超窗则抛 ``ContextOverflowError`` 终结任务。

        Args:
            context: 组装完成的上下文
            task: 当前任务对象（S0 记录折叠位置、S2 定位会话记录文件）
            allow_fold: False = 禁止再走 S0（折叠后重建仍超阈时的兜底通道，
                也防“每轮都折叠”抖动）。S1/S2 不受此限制。

        Returns:
            压缩后的 AssembledContext（若未超阈值则原样返回）。
            若走了 S0，返回体带 rebuilt_required=True，上层需重新 build 一次。

        Raises:
            ContextOverflowError: 阶梯走完仍超窗。
        """
        cfg = self._config
        trigger_threshold = int(cfg.token_budget * cfg.compress_trigger_ratio)
        # 触发判定：真实值优先，无真实值回退估算（见 docstring）
        reference = context.last_real_prompt_tokens or context.token_estimate
        if reference <= trigger_threshold:
            return context

        logger.info(
            "触发压缩: %s=%d > threshold=%d (budget=%d * ratio=%.2f, estimate=%d)",
            "last_real_prompt_tokens" if context.last_real_prompt_tokens else "token_estimate",
            reference,
            trigger_threshold,
            cfg.token_budget,
            cfg.compress_trigger_ratio,
            context.token_estimate,
        )

        # S0: 折叠（首选）——成功则不手术 messages，而是要求重建
        if allow_fold:
            folded = await self.fold(context, task)
            if folded is not None:
                return folded

        # S1: 工具入参/结果按预览长度前后截断（保留头尾，丢中段）
        context = self._s1_truncate_tool_payloads(context)
        context.compress_stages.append("s1_tool_preview")
        context.compressed = True
        if context.token_estimate <= trigger_threshold:
            logger.info(
                "压缩完成: stages=%s, tokens=%d",
                context.compress_stages,
                context.token_estimate,
            )
            return context

        # S2: 从最老折叠记录整条删起，最少保留 fold_min_records 条
        while context.token_estimate > trigger_threshold:
            removed = await self.shrink_records(context, task)
            if removed <= 0:
                break
            context = self._drop_fold_record_messages(context, removed)
            context.compress_stages.append("s2_drop_records")

        if context.token_estimate > trigger_threshold:
            raise ContextOverflowError(
                f"压缩阶梯已走完仍超窗：tokens={context.token_estimate} > "
                f"threshold={trigger_threshold}（budget={cfg.token_budget}，"
                f"stages={context.compress_stages}，"
                f"构成={context.token_breakdown}）。"
                "单个任务自身或固定段（system / Skill / 记忆）超出窗口预算；"
                "用户消息已落盘可重试，可用 /clear 或新会话继续。"
            )

        logger.info(
            "压缩完成: stages=%s, tokens=%d", context.compress_stages, context.token_estimate
        )
        return context

    # ── 保命阶梯（父类共用，所有模式一致）───────────────────────────

    def _s1_truncate_tool_payloads(self, context: AssembledContext) -> AssembledContext:
        """S1: 按 ``tool_preview_chars``（t）前后截断工具入参与结果。

        规则（docs/审查与方案/上下文压缩目标形态.md §4）：截 ``t`` 个字符 = 前 ``t/2`` + 后 ``t/2``，中段丢弃。
        覆盖三种承载形态：

        - native ``role="tool"`` 结果消息
        - 方言渲染的 ``role="user"`` 工具结果消息（``[工具结果 …]`` 前缀）
        - native assistant 消息的结构化 ``tool_calls[*].function.arguments``
        """
        limit = max(100, int(self._config.tool_preview_chars))
        half = limit // 2

        def _clip(text: str) -> str:
            if len(text) <= limit:
                return text
            return text[:half] + _PREVIEW_ELLIPSIS + text[-half:]

        messages = copy.deepcopy(context.messages)
        for msg in messages:
            if msg.role == "tool":
                if isinstance(msg.content, str) and len(msg.content) > limit:
                    msg.content = _clip(msg.content)
            elif msg.role == "user" and TOOL_RESULT_MARKER in str(getattr(msg, "content", "")):
                if isinstance(msg.content, str) and len(msg.content) > limit:
                    msg.content = _clip(msg.content)
            elif msg.role == "assistant" and getattr(msg, "tool_calls", None):
                for call in msg.tool_calls:
                    func = call.get("function") if isinstance(call, dict) else None
                    if not isinstance(func, dict):
                        continue
                    args = func.get("arguments")
                    if isinstance(args, str) and len(args) > limit:
                        func["arguments"] = _clip(args)

        new_estimate = sum(estimate_tokens(m.text_content) for m in messages)
        return AssembledContext(
            prompt=context.prompt,
            messages=messages,
            tool_definitions=context.tool_definitions,
            token_estimate=new_estimate,
            token_breakdown=context.token_breakdown,
            compressed=False,
            compress_stages=context.compress_stages,
        )

    @staticmethod
    def _drop_fold_record_messages(
        context: AssembledContext, count: int
    ) -> AssembledContext:
        """S2: 从消息列表摘除最老的 ``count`` 条折叠记录消息。

        记录消息是 ``[1..k]`` 段内以 ``FOLD_RECORD_MARKER`` 开头的 user 消息，
        最旧的在前——与 ``read_fold_records`` 的正序（按记录 id）一致，故直接
        从头摘除。
        """
        messages: list[ChatMessage] = []
        remaining = max(0, count)
        for msg in context.messages:
            if remaining and msg.role == "user" and str(getattr(msg, "content", "")).startswith(
                FOLD_RECORD_MARKER
            ):
                remaining -= 1
                continue
            messages.append(msg)

        new_estimate = sum(estimate_tokens(m.text_content) for m in messages)
        return AssembledContext(
            prompt=context.prompt,
            messages=messages,
            tool_definitions=context.tool_definitions,
            token_estimate=new_estimate,
            token_breakdown=context.token_breakdown,
            compressed=True,
            compress_stages=context.compress_stages,
        )

