"""``chat`` 模式策略 — 陪伴连续性。

设计文档:
  - docs/审查与方案/上下文压缩定稿速查.md chat 节（定稿真源）
  - docs/实现细节/上下文压缩与数据流图.md §10.7（实现细节视图，定稿）

与 task 模式的差异**全部落在历史段**：

    [1] ① 历史记忆 → [2..k+1] ② 折叠记录 → [k+2..K] ③ 近端逐字窗

固定段（[0] system / 子 Agent 快照 / 当前输入 / 当前 loops / 相关记忆+Skill /
tail / 干预）由父类骨架渲染，两模式字节一致。

单位分层：``Task`` 仍是落盘 / 排队 / 游标锚点的单位（不改），``Round`` 是**压缩
与记忆的单位**——由 ``rounds.py`` 在 Task 流上做前向增量投影（``rounds.jsonl``
只是纯缓存，不进原子性约束）。

三处模式分叉：
  - **粒度**：折叠边界优先落在 Round 边界上（保护窗 = 开放组 ∪ 最后 N 个已封口
    Round ∪ 最后 ``keep_min_loops`` 个 loop，取**最早**起点）；单任务自身超窗时
    退化为「长任务分支」，在任务内部起止折叠（与 task 模式同一自由度）。
  - **prompt**：重任务（``total_loops >= chat_heavy_loops``）用过程型 prompt，
    闲聊用陪伴型 prompt；**form 变化的边界必须切段**，一段一条记录。
  - **记忆**：① 历史记忆（来源已滑出上下文的最新 N 条）与 ⑥ 相关记忆（按当前
    任务描述匹配，排除 ① 已占用条目）分离到轴的两端。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from crescent.capability.context.base import BaseContextStrategy, StrategyMeta
from crescent.capability.context.rounds import (
    RoundSpan,
    merge_round_records,
    pack_rounds,
    protected_task_ids,
    select_protected_rounds,
    spans_from_turns,
)
from crescent.capability.context.token_utils import truncate_text
from crescent.capability.memory.visibility import resolve_workspace_user_memory_visible
from crescent.models.context import (
    AssembledContext,
    ChatMessage,
    ContextPlan,
    ContextUnit,
    FoldRecord,
)
from crescent.models.memory import memory_is_active

if TYPE_CHECKING:
    from crescent.capability.context.context_manager import ContextManager
    from crescent.core.llm_engine import LLMEngine
    from crescent.models.context import CompressionConfig
    from crescent.models.task import Task
    from crescent.storage.storage_manager import StorageManager

logger = logging.getLogger(__name__)

#: form 取值（chat 模式内部使用，不落盘）：重任务过程 / 日常闲聊。
FORM_PROCESS = "process"
FORM_CHAT = "chat"


class ChatContextStrategy(BaseContextStrategy):
    """``chat`` 模式：以「陪伴连续性」为组织目标，按 Round 折叠历史、分流记忆。"""

    def __init__(
        self,
        context_manager: ContextManager,
        llm_engine: LLMEngine,
        config: CompressionConfig | None = None,
        storage_manager: StorageManager | None = None,
    ) -> None:
        super().__init__(config)
        self._context = context_manager
        self._llm = llm_engine
        # 折叠记录 / 游标状态 / rounds.jsonl / 记忆文件（无存储时降级为 S1）
        self._storage = storage_manager

    @property
    def meta(self) -> StrategyMeta:
        return StrategyMeta(
            mode="chat",
            display_name="陪伴连续性",
            folds=True,
        )

    # ── 布局渲染（子类职责）───────────────────────────────────────

    async def build_context(
        self,
        task: Task,
        interventions: list[str] | None = None,
    ) -> AssembledContext:
        """按 chat 布局渲染：Round 保护窗定折叠边界 → 历史段三层 → 父类骨架。"""
        # ① 历史记忆（上一次折叠冻结的那份）先取 key 集合：⑥ 相关记忆必须排除它们
        # （同一信息在轴上只出现一次）。① 在折叠之间不变，故与 prepare 内部读到的一致。
        history_memory = await self._context.load_history_memory(task)
        exclude_keys = {
            str(e.get("key") or "") for e in history_memory if str(e.get("key") or "")
        }
        prep = await self._context.prepare(
            task,
            memory_exclude_keys=exclude_keys,
            related_memory_n=self._config.chat_memory_related_n,
        )
        self._sync_shared_params()
        units, task_facts = self._context.build_units(
            prep["session_ctx"], prep["prev_task_turns"], task
        )
        protected = await self._resolve_rounds(task, prep, units)
        floor_index = self._fold_floor(units, protected)

        history_messages = self._context.build_chat_history(
            prep["session_ctx"], prep["prev_task_turns"], prep["dialect"]
        )
        messages = await self.render_messages(
            stable_ctx=prep["stable_ctx"],
            task=task,
            history_messages=history_messages,
            detail_loops=prep["detail_loops"],
            dynamic_tool_instruction=prep["dynamic_tool_instruction"],
            interventions=interventions,
            is_sub_agent=prep["is_sub_agent"],
            dialect=prep["dialect"],
        )
        return await self._context.finalize(
            task,
            messages,
            prep,
            plan_builder=lambda total_tokens: self._context.make_plan(
                session_ctx=prep["session_ctx"],
                task=task,
                units=units,
                task_facts=task_facts,
                total_tokens=total_tokens,
                floor_index=floor_index,
                target_ratio=self._config.chat_fold_target_ratio,
            ),
        )

    # ── 共享参数的运行时对齐（子类职责）───────────────────────────

    def _sync_shared_params(self) -> None:
        """把 ContextManager 侧的动态共享参数对齐到本策略的 config。

        ``ContextManager._apply_dynamic_token_budget`` 会按实际路由模型的
        context_window 改写**它自己持有的那份** ``CompressionConfig.token_budget``
        （用户显式配置时不动，见 ``token_budget_from_config``）。chat 的参数是
        另一个实例（``compression.chat.*`` 分节），若不对齐，就会出现「折叠/触发
        判定用的预算」与「:meth:`ContextManager.make_plan` 算的目标线」两套数字。
        触发线（父类 ``check_and_compress`` 读 ``self._config``）必须与预算同源。
        """
        shared = getattr(self._context, "config", None)
        if shared is None:
            return
        if not self._config.token_budget_from_config and shared.token_budget:
            self._config.token_budget = shared.token_budget

    # ── Round 分区与保护窗（子类职责）─────────────────────────────

    async def _resolve_rounds(self, task: Task, prep: dict, units: list[ContextUnit]):
        """增量分区 Round 并选出保护窗。

        ``rounds.jsonl`` 里的已封口 Round 是**纯缓存**：读不到 / 写失败都只影响
        「折叠边界的稳定性」，不影响正确性（重新分区得到的边界一致）。

        Returns:
            保护窗内的 Round（正序），供 :meth:`_fold_floor` 定边界。
        """
        cfg = self._config
        spans = spans_from_turns(
            prep["prev_task_turns"],
            current_task_id=task.task_id,
            current_start=getattr(task, "created_at", ""),
        )

        raw: list[dict] = []
        if self._storage is not None and task.session_id:
            try:
                raw = await self._storage.read_rounds(task.session_id)
            except Exception as e:  # noqa: BLE001
                logger.debug("[chat] rounds.jsonl 读取失败，按无锚点重新分区: %s", e)
                raw = []

        existing = merge_round_records(raw, [])
        anchor = existing[-1].end_task_id if existing else ""
        new_closed, open_round = pack_rounds(
            spans,
            gap_minutes=cfg.chat_round_gap_minutes,
            max_tasks=cfg.chat_round_max_tasks,
            base_index=len(existing),
            start_after=anchor,
        )

        closed = existing
        if new_closed:
            closed = merge_round_records(raw, new_closed)
            await self._persist_rounds(task, existing, new_closed)

        return select_protected_rounds(
            closed,
            open_round,
            keep_recent_rounds=cfg.chat_keep_recent_rounds,
            round_tokens=self._round_tokens(closed, open_round, units),
            keep_recent_tokens=cfg.chat_keep_recent_tokens,
        )

    async def _persist_rounds(
        self,
        task: Task,
        existing: list[RoundSpan],
        new_closed: list[RoundSpan],
    ) -> None:
        """把新封口的 Round 追加进 ``rounds.jsonl``（只追加，永不改写）。"""
        if self._storage is None or not task.session_id:
            return
        persisted = {span.end_task_id for span in existing}
        for span in new_closed:
            if span.end_task_id in persisted:
                continue
            try:
                await self._storage.append_round(task.session_id, span.to_dict())
            except Exception as e:  # noqa: BLE001
                logger.debug("[chat] rounds.jsonl 写入失败（纯缓存，忽略）: %s", e)
                return

    @staticmethod
    def _round_tokens(
        closed: list[RoundSpan],
        open_round: RoundSpan | None,
        units: list[ContextUnit],
    ) -> dict[int, int]:
        """按 Round index 汇总其覆盖任务的 unit token 和（保护窗 token 上限用）。

        游标之前的任务不在 ``units`` 里，故早期 Round 的估值偏小——保护窗只用于
        定边界，偏小即「宁可多保留」，方向安全。
        """
        by_task: dict[str, int] = {}
        for unit in units:
            by_task[unit.task_id] = by_task.get(unit.task_id, 0) + int(unit.tokens or 0)
        tokens: dict[int, int] = {}
        for span in list(closed) + ([open_round] if open_round else []):
            tokens[span.index] = sum(by_task.get(tid, 0) for tid in span.task_ids)
        return tokens

    def _fold_floor(self, units: list[ContextUnit], protected: list[RoundSpan]) -> int:
        """折叠边界 = 保护窗起点与 loop 硬下限的**更早者**（更早 = 折得更少）。

        - Round 边界优先：保护窗（开放组 ∪ 最后 N 个 Round ∪ token 上限）的任务
          全部不可折；
        - loop 硬下限：与 task 模式同一口径（复用 ``keep_min_loops``）——即使
          Round 保护窗算错或为空，也保证最近几轮原文在场；
        - 单任务自身超窗时两者都挡不住，退化为长任务分支：边界落在当前任务内部，
          记录打不出 Round 粒度（coverage 落在 task 内部，装载语义已支持）。
        """
        protected_ids = protected_task_ids(protected)
        round_floor = next(
            (i for i, u in enumerate(units) if u.task_id in protected_ids), len(units)
        )
        keep = max(1, int(self._config.keep_min_loops))
        loop_floor = len(units) - min(keep, len(units))
        return max(0, min(round_floor, loop_floor))

    # ── S0 折叠（子类职责）───────────────────────────────────────

    async def fold(
        self,
        context: AssembledContext,
        task: Task | None = None,
    ) -> AssembledContext | None:
        """S0 钩子：交给 :meth:`_fold_session`。"""
        return await self._fold_session(context, task)

    async def shrink_records(
        self,
        context: AssembledContext,
        task: Task | None = None,
    ) -> int:
        """S2 钩子：与 task 模式一字不改（整条淘汰最老折叠记录）。"""
        return await self.drop_oldest_fold_record(context, task)

    def decide_fold(self, plan: ContextPlan) -> list[ContextUnit]:
        """可折叠单元 = 可折叠前缀的全部（边界已由 Round 保护窗界定）。"""
        return list(plan.fold_candidates)

    async def _fold_session(
        self,
        context: AssembledContext,
        task: Task | None = None,
    ) -> AssembledContext | None:
        """S0：按 form 分段把可折叠前缀压成若干条 ``FoldRecord`` → 写记录 + 推游标。

        与 task 模式的差别只在**边界来源**（Round 保护窗）与**分段依据**（form）：

          1. 边界：``plan.fold_candidates`` 由 ``_fold_floor`` 按 Round 保护窗界定；
          2. 分段：相邻 unit 的 form 相同时合成一段（一条记录一个 prompt），
             form 变化处必须切开，否则两种 prompt 混进同一条记录；
          3. 素材 / 游标 / 原子性：与 task 完全共用（父类共用件）。

        返回 None 表示本次不折叠（无存储 / 无可折叠单元 / 任一段正文生成失败 /
        写盘失败）——**绝不推进游标**，父类降级走 S1/S2。
        """
        plan = context.plan
        if plan is None or self._storage is None or not task or not task.session_id:
            return None

        fold_units = self.decide_fold(plan)
        if not fold_units:
            logger.debug(
                "[chat S0] 无可折叠单元: total=%d target=%d 候选=%d",
                plan.total_tokens,
                plan.target_tokens,
                len(plan.fold_candidates),
            )
            return None

        new_cursor = self.derive_cursor(plan, fold_units)
        if not new_cursor:
            logger.warning("[chat S0] 折叠单元无可用行号锚点，本次不推进游标")
            return None

        segments = await self._segment_by_form(plan, fold_units, task)
        new_records: list[FoldRecord] = []
        for form, seg_units in segments:
            material = self.collect_fold_material(plan, seg_units)
            text = await self._summarize_fold(material, form)
            if not text:
                logger.warning(
                    "[chat S0] 折叠记录正文生成失败（form=%s），保持旧游标，本次降级 S1/S2",
                    form,
                )
                return None
            new_records.append(
                self.build_fold_record(plan, seg_units, text, existing=new_records)
            )

        records = self.merge_fold_records(plan.fold_records, new_records)
        try:
            await self._storage.write_fold_records(
                task.session_id, [r.to_dict() for r in records]
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("[chat S0] 折叠记录写入失败，本次不折叠: %s", e)
            return None

        # ① 历史记忆与游标同一次写入（记录已落盘）；算不出来就不写这个键，
        # 绝不用空列表覆盖上一次已经冻结的 ①。
        updates: dict = {
            "cursor": new_cursor,
            "last_estimate_tokens": context.token_estimate,
            "updated_at": datetime.now().isoformat(),
            "last_round": self._last_round_id(plan),
        }
        try:
            updates["history_memory"] = await self._collect_history_memory(
                task, plan, fold_units
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("[chat S0] ① 历史记忆计算失败，本次不写入该段: %s", e)

        try:
            await self._storage.update_session_context_state(task.session_id, updates)
        except Exception as e:  # noqa: BLE001
            logger.warning("[chat S0] 游标状态写入失败，本次不折叠: %s", e)
            return None

        logger.info(
            "[chat S0] 折叠完成: session=%s 折叠=%d轮/%d任务 段=%d 记录=%d条(上限%d) "
            "新游标=%s Loop %s line %s ①历史记忆=%s条",
            task.session_id,
            len(fold_units),
            len({u.task_id for u in fold_units}),
            len(segments),
            len(records),
            int(self._config.fold_max_records),
            new_cursor["task_id"],
            new_cursor["loop_index"],
            new_cursor["anchor_line"],
            len(updates.get("history_memory") or []),
        )
        context.rebuilt_required = True
        context.compressed = True
        context.compress_stages.append("s0_fold")
        # ① 与 ⑥ 的排除集都变了：丢掉本任务的 StableContext 缓存，重建时 ⑥ 才会
        # 用上新的 ① 排除集（否则本轮仍按旧 ① 召回，可能出现同一信息两处并存）。
        self._context.invalidate_cache(task.task_id)
        return context

    @staticmethod
    def _last_round_id(plan: ContextPlan) -> str:
        """被折叠区段末尾任务的 id（可观测：折叠落在第几个 Round 上）。"""
        return plan.fold_candidates[-1].task_id if plan.fold_candidates else ""

    # ── form 分流（一判两用：粒度 + prompt）───────────────────────

    async def _segment_by_form(
        self,
        plan: ContextPlan,
        fold_units: list[ContextUnit],
        task: Task,
    ) -> list[tuple[str, list[ContextUnit]]]:
        """把可折叠单元切成「form 相同的连续区段」（顺序保持）。

        form 判定（单变量、装载期派生、不落盘）：``process`` 若
        ``execution_summary.total_loops >= chat_heavy_loops``（默认 3），否则
        ``chat``。当前任务用内存中的 loops 直接判，历史任务读任务元数据里的摘要
        （``agent_loops`` 不落盘）；读不到按 ``chat``（轻量）处理。
        """
        heavy = max(1, int(self._config.chat_heavy_loops))
        forms: dict[str, str] = {}
        segments: list[tuple[str, list[ContextUnit]]] = []
        for unit in fold_units:
            if unit.task_id not in forms:
                forms[unit.task_id] = await self._task_form(unit.task_id, plan, task, heavy)
            form = forms[unit.task_id]
            if segments and segments[-1][0] == form:
                segments[-1][1].append(unit)
            else:
                segments.append((form, [unit]))
        return segments

    async def _task_form(
        self,
        task_id: str,
        plan: ContextPlan,
        task: Task,
        heavy: int,
    ) -> str:
        """单个任务的 form（process / chat）。"""
        if task_id == task.task_id:
            total = len(getattr(task, "agent_loops", None) or [])
        else:
            workspace_id = str(
                (plan.task_facts.get(task_id) or {}).get("workspace_id") or ""
            )
            total = await self._context.get_task_total_loops(task_id, workspace_id)
            if total < 0:
                return FORM_CHAT  # 摘要缺失：按轻量处理，不冒险走过程型 prompt
        return FORM_PROCESS if total >= heavy else FORM_CHAT

    async def _summarize_fold(self, material: str, form: str) -> str:
        """把一段被折叠内容压成一条记录正文；失败返回空串。

        两种 prompt 的验收差异（docs/审查与方案/上下文压缩目标形态.md §C4）：过程型看决策 / 结论 / 未完成事项；
        陪伴型看关系信息保留率（在聊什么 / 情绪 / 承诺 / 称呼 / 关系进展）。
        空串代表生成失败，调用方据此**不推进游标**。
        """
        limit = max(200, self._config.overview_max_chars)
        hint = str(getattr(self._config, "fold_text_hint", "") or "").strip()
        if form == FORM_PROCESS:
            intro = "以下是本会话一段已被折叠的重任务执行过程（用户输入 + 执行内容）。"
            requirement = f"要求：≤{limit} 字；保留关键决策 / 结论 / 未完成事项 / 用户偏好变化；"
            body_title = "## 执行过程"
        else:
            intro = "以下是本会话一段已被折叠的日常闲聊。"
            requirement = (
                f"要求：≤{limit} 字；保留在聊什么 / 当时的情绪 / 说过的承诺（含是否兑现）/ "
                "怎么称呼彼此 / 关系上的进展；"
            )
            body_title = "## 对话片段"
        requirement += "不要编造；不要复述工具原始输出；只输出记录正文。"
        if hint:
            requirement += f"\n长度提示：{hint}"
        prompt = (
            intro
            + "请生成一段可供后续对话直接使用的历史记录正文。\n"
            + requirement
            + f"\n\n{body_title}\n{material}\n"
        )
        try:
            result = await self._llm.chat(
                [ChatMessage(role="user", content=prompt)],
                purpose="compression",
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("chat S0 LLM 生成折叠记录失败（form=%s）: %s", form, e)
            return ""
        if isinstance(result, str):
            text = result.strip()
        else:
            text = str(getattr(result, "content", "") or "").strip()
        # 安全阀：正常输出远小于此；防止模型失控产出超长记录
        return truncate_text(text, limit * 4) if text else ""

    # ── ① 历史记忆（子类职责）────────────────────────────────────

    async def _collect_history_memory(
        self,
        task: Task,
        plan: ContextPlan,
        fold_units: list[ContextUnit],
    ) -> list[dict]:
        """算 ① 历史记忆：来源已滑出上下文的、生成顺序最新的 N 条。

        口径（docs/审查与方案/上下文压缩定稿速查.md chat 节）：

          - 两份记忆文件（用户记忆 + 工作区记忆）合并后按 ``ts`` **倒序**——
            记忆不分 scope，谁更新谁靠前；
          - 跳过非 ``active`` 状态的条目（``archived`` / ``deleted``）；
          - **溯源过滤**（不按内容相似度）：来源是当前 session、且来源任务仍在
            上下文里（保护窗 ∪ 当前任务）的条目跳过——它的原文还没被折掉，注进
            来就与逐字窗重复；``source_session_ids`` 里没有当前 session 的条目
            （跨会话 / 跨项目沉淀）**永不**被过滤；
          - 溯源为空（如 maintainer 造的合并条目）且来源是当前 session 时同样
            跳过——无法证明它已经滑出；
          - 向回扫至多 ``chat_memory_scan_depth`` 条，凑满 ``chat_memory_recent_n``
            条即停；**过滤后不补位**（剩多少算多少，不回头捞更旧的）；
          - 工作区不可见用户级记忆（``user_memory_visible=false``，见
            ``docs/设计文档/配置说明.md`` §4.6）时**不读用户记忆文件**，① 只由
            工作区级条目构成。
        """
        cfg = self._config
        depth = max(1, int(cfg.chat_memory_scan_depth))
        want = max(0, int(cfg.chat_memory_recent_n))
        if not want or self._storage is None:
            return []

        # 用户级记忆可见性（docs/设计文档/配置说明.md §4.6）：工作区不可见时
        # ① 历史记忆只取工作区级，用户级条目绝不进入 prompt。
        user_memory_visible = await resolve_workspace_user_memory_visible(
            self._storage, task.workspace_id
        )

        raw: list[dict] = []
        for loader, label in (
            (self._storage.get_user_memory, "用户记忆"),
            (self._storage.get_workspace_memory, "工作区记忆"),
        ):
            if label == "用户记忆" and not user_memory_visible:
                continue
            arg = task.user_id if label == "用户记忆" else task.workspace_id
            if not arg:
                continue
            try:
                raw.extend(await loader(arg) or [])
            except Exception as e:  # noqa: BLE001
                logger.debug("[chat S0] %s 读取失败: %s", label, e)

        # 两个 loader 返回的是**全部状态**（含 archived / deleted），这里必须先筛掉
        # 非 active：否则用户刚删掉的记忆会重新出现在上下文里（用 memory_is_active
        # 而非裸查 `active` 字段——迁移后状态落在 `status` 上）。
        entries = [e for e in raw if isinstance(e, dict) and memory_is_active(e)]
        entries.sort(key=lambda e: str(e.get("ts") or ""), reverse=True)

        in_context = self._in_context_task_ids(plan, fold_units, task)
        picked: list[dict] = []
        for entry in entries[:depth]:
            if self._source_still_in_context(entry, task, in_context):
                continue
            picked.append(
                {
                    "key": str(entry.get("key") or ""),
                    "type": str(entry.get("type") or "fact"),
                    "value": str(entry.get("value") or ""),
                    "ts": str(entry.get("ts") or ""),
                }
            )
            if len(picked) >= want:
                break
        return picked

    @staticmethod
    def _in_context_task_ids(
        plan: ContextPlan,
        fold_units: list[ContextUnit],
        task: Task,
    ) -> set[str]:
        """折叠后仍在上下文里的任务集合（保护窗 ∪ 当前任务）。

        只要任务还有**任一** unit 留在上下文里就算「还看得见」——被折掉前半段的
        边界任务保守地算作可见（宁可少注记忆，也不与逐字窗重复）。
        """
        folded = {(u.task_id, u.loop_index) for u in fold_units}
        visible = {
            u.task_id for u in plan.units if (u.task_id, u.loop_index) not in folded
        }
        visible.add(task.task_id)
        return visible

    @staticmethod
    def _source_still_in_context(
        entry: dict,
        task: Task,
        in_context: set[str],
    ) -> bool:
        """该记忆条目的来源是否仍在上下文里（是 → 本次不进 ①）。

        只有「来源是当前 session」时才可能成立；跨会话沉淀永不因本会话的可见性
        被过滤。**绝不按内容相似过滤**（那会误杀跨项目的用户记忆）。
        """
        session_ids = entry.get("source_session_ids") or []
        if not task.session_id or task.session_id not in session_ids:
            return False
        source_task_ids = entry.get("source_task_ids") or []
        if not source_task_ids:
            return True  # 来源是本会话但无任务溯源 → 无法证明已滑出
        return any(tid in in_context for tid in source_task_ids)
