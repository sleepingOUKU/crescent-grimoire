"""NativeStreamAggregator — 原生工具调用流式聚合器（设计大纲 §4.3）。

位置：provider 流式解析之后、TaskAgent 事件流之前。职责：
- 按 `index` 分桶聚合 `delta.tool_calls`（**不可假设 content 与 tool_calls 的
  到达顺序**，协议允许交错）；
- 某桶 `function.name` 首次出现 → 回调产生 `segment_open(kind="tool_call")`
  事件，前端即刻亮 tool-chip（"参数生成中"）；
- `arguments` 分片按 index 增量拼接；
- `finish_reason == "tool_calls"` → `get_calls()` 产出
  `[{tool_call_id, tool_name, tool_params, raw_arguments}]`（顺序 = index 顺序）；
- usage 由末尾 StreamDelta 携带，本聚合器不另行统计 token。

本模块**无外部依赖**（避免 core.parts → execution/llm_engine 循环导入）：
输入为纯 dict 分片，输出为纯 dict 事件，由 TaskAgent 负责映射到前端事件协议。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from crescent.core.parts.segment_id_allocator import SegmentIdAllocator

logger = logging.getLogger(__name__)


class NativeStreamAggregator:
    """按 index 分桶聚合结构化 tool_call 增量，并产出前端 tool-chip 事件。"""

    def __init__(self, allocator: SegmentIdAllocator | None = None) -> None:
        self._allocator = allocator
        # index -> {id, name, parts(argument 分片)}
        self._buckets: dict[int, dict[str, Any]] = {}
        # index 首次出现顺序（= 工具调用顺序）
        self._order: list[int] = []
        # index -> 已发出的 segment_open seg_id
        self._seg_ids: dict[int, int] = {}
        self._finish_reason: str | None = None
        self._usage: dict | None = None
        self._emitted_open: list[int] = []

    # ── 输入 ────────────────────────────────────────────────

    def feed_tool_call_delta(self, pieces: list[dict] | None) -> list[dict]:
        """消费一个 StreamDelta 的 tool_call_delta 分片列表。

        Returns:
            本次应透传给前端的事件 dict 列表（新桶首现时的 segment_open）。
        """
        events: list[dict] = []
        for piece in pieces or []:
            if not isinstance(piece, dict):
                continue
            index = int(piece.get("index", 0))
            bucket = self._buckets.get(index)
            if bucket is None:
                bucket = {"id": "", "name": "", "parts": []}
                self._buckets[index] = bucket
                self._order.append(index)
                seg_id = self._allocator.allocate() if self._allocator else index
                self._seg_ids[index] = seg_id
                events.append(
                    {
                        "type": "segment_open",
                        "kind": "tool_call",
                        "seg_id": seg_id,
                    }
                )
            if piece.get("id"):
                bucket["id"] = piece["id"]
            if piece.get("name"):
                bucket["name"] = piece["name"]
            arg = piece.get("arguments")
            if arg:
                bucket["parts"].append(arg)
        return events

    def feed_finish_reason(self, reason: str | None) -> None:
        if reason:
            self._finish_reason = reason

    def feed_usage(self, usage: dict | None) -> None:
        if usage:
            self._usage = usage

    # ── 输出 ────────────────────────────────────────────────

    def finish(self) -> list[dict]:
        """流结束：为所有已发出的 open 桶补发 segment_close，避免残留开放段。

        与 text 方言路径时序对齐：segment_open(tool_call) → token →
        segment_close(tool_call) → tool_start → ... → tool_end。
        """
        events: list[dict] = []
        for index in self._order:
            seg_id = self._seg_ids.get(index)
            if seg_id is not None and index not in self._emitted_open:
                events.append({"type": "segment_close", "kind": "tool_call", "seg_id": seg_id})
                self._emitted_open.append(index)
        return events

    def get_calls(self) -> list[dict]:
        """返回归一化的普通工具调用列表（顺序 = index 首现顺序）。

        仅当 finish_reason == "tool_calls" 时调用方按本列表执行工具；
        raw_arguments 保留原始 JSON 字符串，解析后的 dict 仅作为执行输入。
        """
        calls: list[dict] = []
        for index in self._order:
            b = self._buckets[index]
            raw = "".join(b.get("parts", []))
            tool_params: dict = {}
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        tool_params = parsed
                except (json.JSONDecodeError, TypeError):
                    logger.warning(
                        "native aggregator: arguments JSON 解析失败（回灌 tool error）: %s",
                        raw[:200],
                    )
            calls.append(
                {
                    "tool_call_id": b.get("id", ""),
                    "tool_name": b.get("name", ""),
                    "tool_params": tool_params,
                    "raw_arguments": raw,
                }
            )
        return calls

    @property
    def finish_reason(self) -> str | None:
        return self._finish_reason

    @property
    def usage(self) -> dict | None:
        return self._usage

    @property
    def has_calls(self) -> bool:
        return bool(self._order)
