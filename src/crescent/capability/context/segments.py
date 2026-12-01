"""记忆提取的会话分段（会话消息流 → Segment 流）。

Segment 是记忆提取的**消费单元**：一段 ≈ 一次提取要读的对话范围。
它与 ``rounds.py`` 的 Round 共用「间隔超时 / 顶格封口」两条分区规则，但两者
刻意不共享落盘：

  - Round 服务**上下文折叠**：仅 chat 模式、只在装载窗口内派生、写
    ``rounds.jsonl``，且该文件是可丢的纯缓存；
  - Segment 服务**记忆提取**：两种模式通用、覆盖全量消息流、完全由
    ``session_messages.jsonl`` + 游标确定性派生，**不新增任何持久化状态**。

因此这里不复用 ``TaskSpan``（它只有时间，没有行号），而是从消息行直接派生
``TaskRun``：提取必须有「这段在第几行到第几行」才能把区间还给游标。

段的三条封口规则与需求对齐（2026-10-20 定稿）：

  1. **间隔**：相邻任务「上一个的结束 → 下一个的开始」超过
     ``gap_minutes`` 即切段（回溯判定，需要后一个任务到来才知道）；
  2. **顶格**：段内任务数达到 ``max_tasks`` 或消息数达到 ``max_messages``
     即封口（不等下一个任务）；
  3. **静默**：最后一段由调用方的空闲钟（``idle_seal_minutes``）强制封口，
     但**绝不劈开运行中的任务**——见 :func:`sealable_tail`。

两种模式用同一套规则，不按模式分叉（主人定稿：不做特殊处理）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from crescent.capability.context.rounds import parse_ts


#: 段内任务的落盘行区间（``start_line`` / ``end_line`` 均含端点，物理行号 0-based）。
#: ``complete`` = 该任务已写出 ``task_result`` 行（有终态），运行中的任务为 False。
@dataclass(frozen=True)
class TaskRun:
    task_id: str
    start_line: int
    end_line: int
    start_ts: float = 0.0
    end_ts: float = 0.0
    complete: bool = False

    @property
    def message_count(self) -> int:
        return max(0, self.end_line - self.start_line + 1)


@dataclass(frozen=True)
class Segment:
    """一个已（或可）封口的提取单元。"""

    task_ids: tuple[str, ...]
    start_line: int
    end_line: int
    start_ts: float = 0.0
    end_ts: float = 0.0
    closed: bool = True

    @property
    def key(self) -> str:
        """稳定 id（日志 / 游标观测用）：首任务 id，缺失时退化为行号。"""
        return self.task_ids[0] if self.task_ids else f"line-{self.start_line}"

    @property
    def message_count(self) -> int:
        return max(0, self.end_line - self.start_line + 1)


@dataclass(frozen=True)
class SegmentPolicy:
    """分段阈值。默认值与 ``compression.chat.chat_round_*`` 同口径（30 分钟 / 10 个任务）。"""

    gap_minutes: int = 30
    max_tasks: int = 10
    max_messages: int = 200

    @classmethod
    def from_config(cls, cfg: Mapping[str, object] | None) -> SegmentPolicy:
        """从 ``memory`` 配置段构造；非法值一律回落默认，绝不让配置错误打断提取。"""
        cfg = cfg or {}

        def _int(key: str, default: int, minimum: int) -> int:
            raw = cfg.get(key, default)
            if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
                return default
            try:
                value = int(raw)
            except (TypeError, ValueError):
                return default
            return max(minimum, value)

        return cls(
            gap_minutes=_int("segment_gap_minutes", 30, 0),
            max_tasks=_int("segment_max_tasks", 10, 1),
            max_messages=_int("segment_max_messages", 200, 1),
        )


# ── 消息流 → 任务区间 ──────────────────────────────────────────


def derive_task_runs(records: Sequence[tuple[int, dict[str, object]]]) -> list[TaskRun]:
    """把「游标之后的会话消息行」还原成任务区间（正序）。

    分组口径是**连续同 ``task_id``**：会话级任务串行执行，同一任务的行在
    追加流里必然连续。没有 ``task_id`` 的行（系统/干预行、历史遗留行）并入
    当前任务，避免一个无关行把段切开；出现在任何任务之前时并入下一个任务。

    时间口径：``start_ts`` 取该任务首行的 ``ts``（用户发言时间），``end_ts``
    取最后一个带 ``ts`` 的行的值（正常就是 ``task_result`` 行的完成时间）。
    缺时间戳时为 0，分段逻辑据此退化为「不按间隔切」。
    """
    runs: list[TaskRun] = []
    pending_start: int | None = None

    for line, row in records:
        task_id = str(row.get("task_id") or "")
        if not task_id:
            if runs:
                runs[-1] = _extend(runs[-1], line, ts=parse_ts(row.get("ts")))
            else:
                # 还没有任何任务：这一行归属下一个任务
                pending_start = line if pending_start is None else pending_start
            continue

        ts = parse_ts(row.get("ts"))
        is_result = row.get("type") == "task_result"
        if runs and runs[-1].task_id == task_id:
            runs[-1] = _extend(runs[-1], line, ts=ts, is_result=is_result)
            continue

        start_line = pending_start if pending_start is not None else line
        pending_start = None
        runs.append(
            TaskRun(
                task_id=task_id,
                start_line=start_line,
                end_line=line,
                start_ts=ts,
                end_ts=ts,
                complete=is_result,
            )
        )

    # 历史会话可能整段没有 task_id：退化为「一个不限长的任务」，否则提取永远拿不到东西
    if not runs and records:
        first_line = records[0][0]
        last_line = records[-1][0]
        runs.append(
            TaskRun(
                task_id="",
                start_line=first_line,
                end_line=last_line,
                start_ts=parse_ts(records[0][1].get("ts")),
                end_ts=parse_ts(records[-1][1].get("ts")),
                complete=False,
            )
        )
    return runs


def _extend(run: TaskRun, line: int, *, ts: float = 0.0, is_result: bool = False) -> TaskRun:
    """把一行并入既有任务区间（结束行、时间、终态标记）。"""
    return replace(
        run,
        end_line=max(run.end_line, line),
        start_ts=run.start_ts or ts,
        end_ts=ts or run.end_ts,
        complete=run.complete or is_result,
    )


# ── 任务区间 → 段 ─────────────────────────────────────────────


def pack_segments(
    runs: Sequence[TaskRun],
    policy: SegmentPolicy,
) -> tuple[list[Segment], list[TaskRun]]:
    """前向贪心打包，返回 ``(已封口的段, 开放尾的任务区间)``。

    封口条件（任一）：段内任务数达上限 / 段内消息数达上限 / 与下一个任务的
    间隔超时。与 ``rounds.pack_rounds`` 的区别有两处，都是有意的：

      - 顶格**立即**封口，不等下一个任务（否则 task 模式下永远差一个任务才封）；
      - 多一条消息数上限（一个长任务可能几百行，按条数切才不至于单次调用爆掉）。
    """
    gap_seconds = max(0, int(policy.gap_minutes)) * 60
    limit_tasks = max(1, int(policy.max_tasks))
    limit_messages = max(1, int(policy.max_messages))

    closed: list[Segment] = []
    group: list[TaskRun] = []

    def flush() -> None:
        nonlocal group
        if group:
            closed.append(_build(group))
            group = []

    for run in runs:
        if group:
            gap_exceeded = (
                run.start_ts > 0
                and group[-1].end_ts > 0
                and run.start_ts - group[-1].end_ts > gap_seconds
            )
            too_long = _messages(group) + run.message_count > limit_messages
            if gap_exceeded or too_long:
                flush()
        group.append(run)
        if len(group) >= limit_tasks or _messages(group) >= limit_messages:
            flush()

    return closed, list(group)


def sealable_tail(
    runs: Sequence[TaskRun],
    *,
    now_ts: float,
    grace_minutes: int,
) -> Segment | None:
    """把开放尾按「最后一个可安全封口的任务」截断后封口。

    **绝不劈开运行中的任务**：运行中的任务还没有 ``task_result`` 行，若把它
    切进段里，提取会拿到半截对话、游标也会停在任务中间。因此只封到最后一个
    「已终结，或已超过宽限期（失败任务不会写终态行）」的任务为止。
    """
    grace_seconds = max(0, int(grace_minutes)) * 60
    usable = list(runs)
    while usable:
        last = usable[-1]
        settled = last.complete or last.start_ts <= 0 or now_ts - last.start_ts >= grace_seconds
        if settled:
            break
        usable.pop()
    if not usable:
        return None
    return _build(usable)


def _messages(runs: Sequence[TaskRun]) -> int:
    return sum(run.message_count for run in runs)


def _build(runs: Sequence[TaskRun]) -> Segment:
    return Segment(
        task_ids=tuple(run.task_id for run in runs if run.task_id),
        start_line=runs[0].start_line,
        end_line=runs[-1].end_line,
        start_ts=runs[0].start_ts,
        end_ts=runs[-1].end_ts,
        closed=True,
    )
