"""SegmentIdAllocator — 本轮单调递增的段 ID 分配器。

XMLStreamParser（content 内语义段/delegation 标签）与 NativeStreamAggregator
（结构化 tool_call 段）是 native 模式下的**双事件源**。二者共享本分配器，
按事件产生顺序分配局部 seg_id，最后由 TaskAgent 统一叠加
`seg_offset = loop_index * 1000`，避免跨源竞态和跨轮冲突（设计大纲 §4.3）。
"""

from __future__ import annotations


class SegmentIdAllocator:
    """单调递增分配器（每次 allocate 返回当前值并自增）。"""

    def __init__(self) -> None:
        self._counter: int = 0

    def allocate(self) -> int:
        seg = self._counter
        self._counter += 1
        return seg

    @property
    def next_id(self) -> int:
        """下一个将被分配的值（未消耗）。"""
        return self._counter
