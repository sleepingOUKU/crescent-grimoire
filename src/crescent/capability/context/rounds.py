"""chat 模式的 Round 分区（Task 流 → Round 流投影）。

Task 是落盘 / 排队 / 游标锚点的单位（不改）；Round 是压缩与记忆的单位。
chat 模式下一条 IM 用户消息 = 一个 Task（routing/session_manager.py 的 CHAT
分支），用户连发会产生一批碎 Task，因此在 Task 流上用「前向贪心打包」投影出
Round 流：

  - **间隔**：上一个任务的结束时间 → 下一个任务的发言时间，超过
    ``chat_round_gap_minutes`` 即封口；
  - **条数**：组内任务数达到 ``chat_round_max_tasks`` 即封口。

两条性质（docs/审查与方案/上下文压缩定稿速查.md chat 节）：

  1. **前向增量**：分区只依赖「上一个已封口 Round 的终点」之后的任务；尾部
     增长不改写已封口边界（回溯式分区既无法表达条数上限，开放尾部也无界）；
  2. **开放组有界**：尾部未封口的组最多 ``chat_round_max_tasks`` 个任务。

``rounds.jsonl`` 只是这套分区的**纯缓存**（append-only，与 ``fold_records/``
同级）：丢了大不了重新分区，写失败不影响正确性。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Mapping, Sequence

logger = logging.getLogger(__name__)


# ── 时间解析 ──────────────────────────────────────────────────


def parse_ts(value: object) -> float:
    """ISO 8601 时间串 → epoch 秒；缺失 / 非法返回 0.0。

    只用「同一份流内的相对间隔」做分区，故时区差异只要一致就不影响结论；
    naive 时间按本地时区解释（与 ``_format_speak_time`` 同口径）。
    """
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        return datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return 0.0


# ── 数据结构 ──────────────────────────────────────────────────


@dataclass(frozen=True)
class TaskSpan:
    """分区所需的单任务视图（从会话流派生，不需要 Task 对象）。

    Attributes:
        task_id: 任务 id。
        start_ts: 用户发言时间（epoch 秒；缺失 0）。
        end_ts: 任务完成时间（``task_result`` 行的 ``ts``；缺失回退区间内最后
            一条带 ``task_id`` 的行，再缺则等于 ``start_ts``）。
    """

    task_id: str
    start_ts: float = 0.0
    end_ts: float = 0.0

    @property
    def end(self) -> float:
        """用于间隔比较的结束时间：缺完成时间时退化为发言时间。"""
        return self.end_ts or self.start_ts


@dataclass(frozen=True)
class RoundSpan:
    """一个 Round 的范围（任务粒度）。

    ``closed`` 为 False 即开放组（尾部、可继续吸收新任务）。
    """

    index: int
    task_ids: tuple[str, ...] = ()
    closed: bool = False

    @property
    def start_task_id(self) -> str:
        return self.task_ids[0] if self.task_ids else ""

    @property
    def end_task_id(self) -> str:
        return self.task_ids[-1] if self.task_ids else ""

    def to_dict(self) -> dict:
        """落盘形态（``rounds.jsonl`` 一行）。"""
        return {
            "index": int(self.index),
            "task_ids": list(self.task_ids),
            "closed": bool(self.closed),
            "end_task_id": self.end_task_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping) -> RoundSpan:
        """从落盘形态还原（字段缺失 / 类型异常一律降级，绝不抛）。"""
        task_ids = tuple(str(t) for t in (data.get("task_ids") or []) if t)
        try:
            index = int(data.get("index") or 0)
        except (TypeError, ValueError):
            index = 0
        return cls(index=index, task_ids=task_ids, closed=bool(data.get("closed", True)))


# ── Task 流 → TaskSpan 流 ────────────────────────────────────


def spans_from_turns(
    turns: Sequence[Mapping],
    *,
    current_task_id: str = "",
    current_start: object = "",
) -> list[TaskSpan]:
    """把布局层的任务轮次（``prev_task_turns``）+ 当前任务还原成 TaskSpan 正序流。

    ``prev_task_turns`` 自带 ``created_at``（发言时间）与 ``finished_at``
    （完成时间，见 ``ContextManager._collect_task_turns``）；当前任务尚未终结，
    只有发言时间。

    Args:
        turns: 游标起的前序任务轮次（时序正排）。
        current_task_id: 当前执行任务 id（排在最末）。
        current_start: 当前任务发言时间。
    """
    spans: list[TaskSpan] = []
    for turn in turns:
        task_id = str(turn.get("task_id") or "")
        if not task_id:
            continue
        spans.append(
            TaskSpan(
                task_id=task_id,
                start_ts=parse_ts(turn.get("created_at")),
                end_ts=parse_ts(turn.get("finished_at")),
            )
        )
    if current_task_id:
        spans.append(TaskSpan(task_id=current_task_id, start_ts=parse_ts(current_start)))
    return spans


# ── 前向贪心打包 ──────────────────────────────────────────────


def pack_rounds(
    spans: Sequence[TaskSpan],
    *,
    gap_minutes: int,
    max_tasks: int,
    base_index: int = 0,
    start_after: str = "",
) -> tuple[list[RoundSpan], RoundSpan | None]:
    """从 ``start_after`` 之后前向贪心打包，返回 ``(新封口的 Round, 开放组)``。

    Args:
        spans: TaskSpan 正序流（含当前任务）。
        gap_minutes: 间隔上限（分钟）；``end(group[-1]) → start(下一个)`` 超过即封口。
        max_tasks: 组内任务数上限；达到即封口。
        base_index: 已封口 Round 数（新封口 Round 的 ``index`` 从这里续编）。
        start_after: 上一个已封口 Round 的终点 task_id（增量锚点）；空 / 找不到
            （更早的已被折叠出装载区）时从头分区——此时起点必然也是 Round 边界。
    """
    gap_seconds = max(1, int(gap_minutes)) * 60
    limit = max(1, int(max_tasks))

    items = list(spans)
    if start_after:
        for position, span in enumerate(items):
            if span.task_id == start_after:
                items = items[position + 1 :]
                break

    closed: list[RoundSpan] = []
    group: list[TaskSpan] = []
    for span in items:
        if group:
            too_long = span.start_ts - group[-1].end > gap_seconds
            too_many = len(group) >= limit
            if too_long or too_many:
                closed.append(_close(group, base_index + len(closed)))
                group = []
        group.append(span)

    open_round = None
    if group:
        open_round = RoundSpan(
            index=base_index + len(closed),
            task_ids=tuple(s.task_id for s in group),
            closed=False,
        )
    return closed, open_round


def _close(group: Sequence[TaskSpan], index: int) -> RoundSpan:
    return RoundSpan(index=index, task_ids=tuple(s.task_id for s in group), closed=True)


def merge_round_records(existing: Iterable[Mapping], closed: Sequence[RoundSpan]) -> list[RoundSpan]:
    """把新封口的 Round 与已落盘的合并（按 ``end_task_id`` 去重、保持正序）。

    Returns:
        合并后的完整已封口 Round 列表；调用方据此只追加真正的新增项。
    """
    merged: list[RoundSpan] = []
    seen: set[str] = set()
    for raw in existing:
        span = RoundSpan.from_dict(raw)
        if not span.task_ids or span.end_task_id in seen:
            continue
        seen.add(span.end_task_id)
        merged.append(span)
    for span in closed:
        if not span.task_ids or span.end_task_id in seen:
            continue
        seen.add(span.end_task_id)
        merged.append(RoundSpan(index=len(merged), task_ids=span.task_ids, closed=True))
    return merged


# ── 保护窗 ────────────────────────────────────────────────────


def select_protected_rounds(
    closed: Sequence[RoundSpan],
    open_round: RoundSpan | None,
    *,
    keep_recent_rounds: int,
    round_tokens: Mapping[int, int] | None = None,
    keep_recent_tokens: int = 0,
) -> list[RoundSpan]:
    """选出保护窗覆盖的 Round（正序：最旧在前）。

    窗口 = 末尾若干个 Round，同时受两个上限约束，**先到者为准**：

      - ``keep_recent_rounds``：Round 条数上限；
      - ``keep_recent_tokens``：窗口 token 上限（由调用方按 unit token 求和传入）。

    两个上限都**不**能压掉窗口里的第一个 Round：至少保留一个完整 Round（顶格
    封口时当前任务可能落在最后一个已封口 Round 里，靠它兜住）。
    """
    candidates = list(closed)
    if open_round is not None:
        candidates.append(open_round)
    if not candidates:
        return []

    limit = max(1, int(keep_recent_rounds))
    token_cap = max(0, int(keep_recent_tokens))
    tokens = round_tokens or {}
    if not token_cap:
        return candidates[-limit:]

    selected: list[RoundSpan] = [candidates[-1]]
    used = int(tokens.get(candidates[-1].index, 0) or 0)
    while len(selected) < limit and len(selected) < len(candidates):
        candidate = candidates[-len(selected) - 1]
        candidate_tokens = int(tokens.get(candidate.index, 0) or 0)
        if used + candidate_tokens > token_cap:
            break
        used += candidate_tokens
        selected.append(candidate)
    selected.reverse()
    return selected


def protected_task_ids(rounds: Sequence[RoundSpan]) -> set[str]:
    """保护窗覆盖的任务 id 集合（供放置折叠边界 / 过滤历史记忆）。"""
    return {task_id for span in rounds for task_id in span.task_ids}
