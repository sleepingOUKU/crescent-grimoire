"""``task`` 模式策略 — 任务连续性（当前唯一在跑的实现）。

设计文档:
  - docs/审查与方案/上下文管线架构方案.md §3（类与职责）
  - docs/审查与方案/上下文压缩目标形态.md（规范真源）
  - docs/实现细节/上下文压缩与数据流图.md §10.6（实现细节视图，定稿）

职责切分：父类 ``BaseContextStrategy`` 管触发判定 / 降级阶梯 / 折叠后重建握手，
本类只提供 task 特有的两块：

  - ``build_context``：布局渲染（交给 ``ContextManager.build``）
  - ``fold``：S0 折叠（游标语义、折叠边界、素材组装、折叠记录生成）

``build_context`` 与 ``fold`` 合起来构成一次完整上下文准备：
build → check_and_compress（S0 折叠 → 必要时 S1/S3/S4）。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from crescent.capability.context.base import BaseContextStrategy, StrategyMeta
from crescent.capability.context.token_utils import truncate_text
from crescent.models.context import (
    AssembledContext,
    ChatMessage,
    ContextPlan,
    ContextUnit,
    FoldRecord,
)

if TYPE_CHECKING:
    from crescent.capability.context.context_manager import ContextManager
    from crescent.core.llm_engine import LLMEngine
    from crescent.models.context import CompressionConfig
    from crescent.models.task import Task
    from crescent.storage.storage_manager import StorageManager

logger = logging.getLogger(__name__)


class TaskContextStrategy(BaseContextStrategy):
    """``task`` 模式：以「任务」为单元组织上下文，超窗时折叠任务过程。"""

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
        # S0/S2 需要读写会话游标状态与折叠记录（无存储时自动降级为 S1）
        self._storage = storage_manager

    @property
    def meta(self) -> StrategyMeta:
        return StrategyMeta(
            mode="task",
            display_name="任务连续性",
            folds=True,
        )

    # ── 布局渲染（子类职责）───────────────────────────────────────

    async def build_context(
        self,
        task: Task,
        interventions: list[str] | None = None,
    ) -> AssembledContext:
        """按 task 布局渲染上下文（固定段 / 折叠记录 / 前序任务 / 当前任务 loops / 尾部）。"""
        return await self._context.build(task, interventions=interventions)

    # ── S0: 会话游标折叠（子类职责，取代旧 S2 的消息手术）────────────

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
        """S2 钩子：整条淘汰最老的折叠记录（共用件，见 ``drop_oldest_fold_record``）。"""
        return await self.drop_oldest_fold_record(context, task)

    async def _fold_session(
        self,
        context: AssembledContext,
        task: Task | None = None,
    ) -> AssembledContext | None:
        """S0: 把可折叠前缀一次压成一条 ``FoldRecord`` → 写记录 + 推进游标。

        与旧 S2 的根本差别：折叠发生在**数据源**（折叠记录文件 + context_state.json
        的游标），不在已渲染的 messages 上做插删。因此本方法不返回“手术后的
        messages”，只返回 rebuilt_required 标记，由父类重新 build 一次：
        新游标推导出的 [0][1..k][2..K] 天然自洽，且两次折叠之间逐字节不变。

        返回 None 表示本次不折叠（无游标存储 / 无可折叠单元 / 正文生成失败 /
        写盘失败）——**绝不推进游标**，父类降级走 S1/S2。

        原子性（docs/审查与方案/上下文压缩目标形态.md §4.2）：先写折叠记录，
        记录落盘成功才推进游标；记录写入按 ``coverage.from`` 去重，故游标写失败后
        重试不会产生重复记录。

        设计文档: docs/审查与方案/上下文压缩目标形态.md §3/§4.2
        """
        plan = context.plan
        if plan is None or self._storage is None or not task or not task.session_id:
            return None

        fold_units = self.decide_fold(plan)
        if not fold_units:
            # 压缩被触发但无可折叠单元：一次「无事发生」的判定结果，属调试细节
            logger.debug(
                "[S0] 无可折叠单元: total=%d target=%d 候选=%d",
                plan.total_tokens,
                plan.target_tokens,
                len(plan.fold_candidates),
            )
            return None

        new_cursor = self._next_cursor(plan, fold_units)
        if not new_cursor:
            logger.warning("[S0] 折叠单元无可用行号锚点，本次不推进游标")
            return None

        material = self._fold_material(plan, fold_units)
        text = await self._summarize_fold(material)
        if not text:
            logger.warning("[S0] 折叠记录正文生成失败，保持旧游标，本次降级 S1/S2")
            return None

        record = self._build_record(plan, fold_units, text)
        records = self._append_record(plan, record)

        try:
            await self._storage.write_fold_records(
                task.session_id, [r.to_dict() for r in records]
            )
        except Exception as e:
            # 记录未落盘 → 上下文维持原样，交给 S1/S2 兜底
            logger.warning("[S0] 折叠记录写入失败，本次不折叠: %s", e)
            return None

        # 记录已落盘才推进游标：游标与记录必须一致，否则历史会丢
        try:
            await self._storage.update_session_context_state(
                task.session_id,
                {
                    "cursor": new_cursor,
                    "last_estimate_tokens": context.token_estimate,
                    "updated_at": datetime.now().isoformat(),
                },
            )
        except Exception as e:
            logger.warning("[S0] 游标状态写入失败，本次不折叠: %s", e)
            return None

        folded_tokens = sum(u.tokens for u in fold_units)
        logger.info(
            "[S0] 会话折叠完成: session=%s 折叠=%d轮/%d任务 释放≈%d tokens "
            "记录=%d条(上限%d) 新游标=%s Loop %s line %s",
            task.session_id,
            len(fold_units),
            len({u.task_id for u in fold_units}),
            folded_tokens,
            len(records),
            int(self._config.fold_max_records),
            new_cursor["task_id"],
            new_cursor["loop_index"],
            new_cursor["anchor_line"],
        )
        context.rebuilt_required = True
        context.compressed = True
        context.compress_stages.append("s0_fold")
        return context

    @staticmethod
    def _build_record(
        plan: ContextPlan,
        fold_units: list[ContextUnit],
        text: str,
    ) -> FoldRecord:
        """由折叠集合构造一条新记录（共用件，见 ``build_fold_record``）。"""
        return BaseContextStrategy.build_fold_record(plan, fold_units, text)

    def _append_record(self, plan: ContextPlan, record: FoldRecord) -> list[FoldRecord]:
        """把新记录并入既有记录（共用件：按 ``coverage.from`` 去重 + FIFO 整条淘汰）。"""
        return self.merge_fold_records(plan.fold_records, [record])

    def decide_fold(self, plan: ContextPlan) -> list[ContextUnit]:
        """选出要折叠的单元 = 可折叠前缀的全部（纯函数，便于单测）。

        可折叠前缀已由 ``_build_plan`` 按「保留尾部 n = keep_min_loops 个活 loop」
        界定（跨 task 回溯）；S0 一次把前缀全部压成一条记录，游标随即推进到保留
        窗起点。不做「折到 target 为止」的滞回——保留窗本身就是滞回，且一次折叠
        只产出一条记录，频繁小幅折叠会让记录条数无谓增长
        （docs/审查与方案/上下文压缩目标形态.md §4.2）。
        """
        return list(plan.fold_candidates)

    @staticmethod
    def _next_cursor(plan: ContextPlan, fold_units: list[ContextUnit]) -> dict:
        """由折叠集合推导新游标（共用件：游标 = 第一个未被折叠的单元位置）。"""
        return BaseContextStrategy.derive_cursor(plan, fold_units)

    def _fold_material(self, plan: ContextPlan, fold_units: list[ContextUnit]) -> str:
        """被折叠单元的纯文本时间线（共用件，见 ``collect_fold_material``）。"""
        return self.collect_fold_material(plan, fold_units)

    async def _summarize_fold(self, material: str) -> str:
        """把被折叠过程压成一条记录正文；失败返回空串。

        空串代表生成失败，调用方据此**不推进游标**，避免“历史被折叠掉又没有记录”。
        沿用 purpose="compression" 路由（便宜模型），每轮最多一次。正文不做硬截断
        （长度由 ``fold_text_hint`` 软提示），超长由装载层按容差规则前后截断。
        """
        limit = max(200, self._config.overview_max_chars)
        hint = str(getattr(self._config, "fold_text_hint", "") or "").strip()
        requirement = (
            f"要求：≤{limit} 字；保留关键决策 / 结论 / 未完成事项 / 用户偏好变化；"
            "不要编造；不要复述工具原始输出；只输出记录正文。"
        )
        if hint:
            requirement += f"\n长度提示：{hint}"
        prompt = (
            "以下是本会话一段已被折叠的执行过程（用户输入 + 执行内容）。"
            "请生成一段可供后续对话直接使用的历史记录正文。\n"
            + requirement
            + f"\n\n## 执行过程\n{material}\n"
        )
        try:
            result = await self._llm.chat(
                [ChatMessage(role="user", content=prompt)],
                purpose="compression",
            )
        except Exception as e:
            logger.warning("S0 LLM 生成折叠记录失败: %s", e)
            return ""
        if isinstance(result, str):
            text = result.strip()
        else:
            text = str(getattr(result, "content", "") or "").strip()
        # 安全阀：正常输出远小于此；防止模型失控产出超长记录
        return truncate_text(text, limit * 4) if text else ""

