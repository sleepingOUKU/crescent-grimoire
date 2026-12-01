"""Stream parser - progressive tag state machine for streaming LLM output.

解析 content 内的协议标签（result/summary + tool call），并从 **reasoning 通道**
（provider 的 ``reasoning_content`` StreamDelta）产出 thinking 段，统一发出
segment_open / token / segment_close 事件供前端渲染。

thinking 不再是 content 内的标签：它像 native tool_call 一样由 StreamDelta 的
类别承载（见 feed(kind="reasoning")），旧版 [[THINK]] / <thinking> 标签已移除。
其余协议段仍识别两种方言语法（方言感知、互为兜底）：
- 通用文本哨兵: [[TOOL 工具名]] / [[NOTE 属性...]] / [[ANSWER 属性...]]
- 旧版 XML 标签（存量兼容）: 尖括号标签形式
event kind 枚举（thinking/summary/tool_call/result）不随方言变化，前端零改动。

`[[ANSWER finish=Y|N]]` 的 finish 标注随 segment_open 事件的 `extra` 透出
（见 `_enter_sentinel_segment`）。注意前端**当前不消费**它：气泡一律按事件顺序
线性渲染，不区分「过程」与「交付」（任务是否完成由独立的 done 事件判定）。
透出该字段的用途是让事件自描述——日志、SSE 调试、以及将来任何需要区分交付物
的消费方（例如给最终答复加一个视觉标识）都不必回头去解析原始文本。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from crescent.core.tool_dialects.base import parse_finish_flag

if TYPE_CHECKING:
    from crescent.core.parts.segment_id_allocator import SegmentIdAllocator

try:
    from enum import StrEnum
except ImportError:  # Python < 3.11
    from enum import Enum

    class StrEnum(str, Enum):
        pass


class ParserState(StrEnum):
    OUTSIDE = "outside"
    IN_REASONING = "in_reasoning"
    IN_RESULT = "in_result"
    IN_TOOL_CALL = "in_tool_call"
    IN_SUMMARY = "in_summary"
    IN_DELEGATION = "in_delegation"


class EventType(StrEnum):
    SEGMENT_OPEN = "segment_open"
    TOKEN = "token"
    SEGMENT_CLOSE = "segment_close"


@dataclass
class StreamEvent:
    type: str
    kind: str = ""
    content: str = ""
    seg_id: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        d: dict[str, Any] = {"type": self.type, "seg_id": self.seg_id}
        if self.kind:
            d["kind"] = self.kind
        if self.content:
            d["content"] = self.content
        if self.extra:
            d.update(self.extra)
        return d


# Tag constants
_TAG_OPEN_RESULT = "<result>"
_TAG_CLOSE_RESULT = "</result>"
_TAG_OPEN_TOOL_CALL = "<tool_call>"
_TAG_CLOSE_TOOL_CALL = "</tool_call>"
_TAG_CLOSE_SUMMARY = "</summary>"

# Sentinel dialect (通用文本哨兵方言，P1 默认；与 XML 工具标签互为兜底)
_SENTINEL_TOOL_OPEN = "[[TOOL"
_SENTINEL_TOOL_CLOSE = "[[/TOOL]]"
_SENTINEL_NOTE_CLOSE = "[[/NOTE]]"
_SENTINEL_ANSWER_CLOSE = "[[/ANSWER]]"
_SENTINEL_DELEGATE_CLOSE = "[[/DELEGATE]]"
# 全部固定闭哨兵（滞留判定用）
_SENTINEL_CLOSES = (
    _SENTINEL_TOOL_CLOSE,
    _SENTINEL_NOTE_CLOSE,
    _SENTINEL_ANSWER_CLOSE,
    _SENTINEL_DELEGATE_CLOSE,
)

# 开哨兵内的 finish 属性（[[ANSWER finish=Y]] / finish="N" / finish='true'）。
# 本解析器只负责「从 header 取原始值」，值语义归一交给 base.parse_finish_flag
# （finish 三态语义的唯一定义点，与完整响应解析共享同一口径）。
_FINISH_ATTR_RE = re.compile(
    r"""finish\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'\]]+))""",
    re.IGNORECASE,
)


def _parse_answer_finish(header: str) -> bool | None:
    """从 ANSWER 开哨兵头部解析 finish 标注（未带 / 值不可识别均为 None）。

    header 形如 ``"ANSWER finish=Y"``（已剥掉 ``[[`` ``]]`` 并 strip）。
    仅 ANSWER 段携带该属性——其余哨兵的 finish 标注无意义，不解析。
    """
    m = _FINISH_ATTR_RE.search(header or "")
    if not m:
        return None
    raw = m.group(1)
    if raw is None:
        raw = m.group(2) if m.group(2) is not None else m.group(3)
    return parse_finish_flag(raw)

# State -> kind mapping
_STATE_KIND = {
    ParserState.IN_REASONING: "thinking",
    ParserState.IN_RESULT: "result",
    ParserState.IN_TOOL_CALL: "tool_call",
    ParserState.IN_SUMMARY: "summary",
    ParserState.IN_DELEGATION: "delegation",
}

# State -> expected closing tag
_STATE_CLOSE_TAG = {
    ParserState.IN_RESULT: _TAG_CLOSE_RESULT,
    ParserState.IN_TOOL_CALL: _TAG_CLOSE_TOOL_CALL,
    ParserState.IN_SUMMARY: _TAG_CLOSE_SUMMARY,
    ParserState.IN_DELEGATION: _SENTINEL_DELEGATE_CLOSE,
}

# All opening tags (checked when OUTSIDE)
# summary 标签支持带属性，如 <summary persist="true">，匹配时用泛化的前缀匹配
_ALL_OPEN_TAGS = [
    (_TAG_OPEN_RESULT, ParserState.IN_RESULT),
    (_TAG_OPEN_TOOL_CALL, ParserState.IN_TOOL_CALL),
    # <summary 由 _process_outside 单独处理（支持属性）
]


class XMLStreamParser:
    """Progressive XML stream parser.

    Feed tokens one by one via feed(). Each call returns a list of StreamEvent.
    Call finish() after the stream ends to flush any unclosed segments.
    """

    def __init__(self, allocator: SegmentIdAllocator | None = None) -> None:
        self._state: ParserState = ParserState.OUTSIDE
        self._seg_id: int = 0
        # 共享段 ID 分配器（native 双事件源：与 NativeStreamAggregator 共享，
        # 按事件产生顺序分配局部 seg_id，避免跨源竞态）
        self._allocator: SegmentIdAllocator | None = allocator
        self._buffer: str = ""  # partial tag accumulator
        self._full_text: str = ""  # accumulated raw content text (for final parsing)
        # reasoning 通道全文（provider 的 reasoning_content），与 content 分开累积：
        # 不入 _buffer / _full_text（full_response 必须保持纯 content 供文本工具解析）
        self._full_reasoning: str = ""
        # 当前打开的 reasoning 段 id（进入 IN_REASONING 时分配）
        self._reasoning_seg_id: int = 0
        # 各段的闭标记（哨兵/ XML 随进入时的方言而定）
        self._tool_close: str = _TAG_CLOSE_TOOL_CALL
        self._result_close: str = _TAG_CLOSE_RESULT
        self._summary_close: str = _TAG_CLOSE_SUMMARY
        self._delegate_close: str = _SENTINEL_DELEGATE_CLOSE

    def _alloc_seg(self) -> int:
        """分配新的段 ID（有共享分配器时走分配器，否则本地自增）。

        `_seg_id` 始终记录「已分配的段数量」：allocator 模式下同样递增，
        使外部文本 token / 段内 token 的 seg_id 推算与无 allocator 时一致。
        """
        if self._allocator is not None:
            seg = self._allocator.allocate()
        else:
            seg = self._seg_id
        self._seg_id += 1
        return seg

    @property
    def state(self) -> ParserState:
        return self._state

    @property
    def full_text(self) -> str:
        return self._full_text

    @property
    def full_reasoning(self) -> str:
        """reasoning 通道全文（provider 的 reasoning_content 累积）。"""
        return self._full_reasoning

    def feed(self, token: str, kind: str = "content") -> list[StreamEvent]:
        """Process one token, returning emitted events.

        kind="content"（默认）走 content 解析（标签状态机）；
        kind="reasoning" 走 reasoning 通道，产出 thinking 段事件——它不进入
        ``_buffer``/``_full_text``，因此 ``full_text`` 始终只含 content。
        """
        if not token:
            return []
        if kind == "reasoning":
            return self._feed_reasoning(token)
        events: list[StreamEvent] = []
        # content 到达：先把开着的 reasoning 段显式关掉（协议允许两者交错）
        if self._state == ParserState.IN_REASONING:
            events.append(self._close_reasoning_event())
        self._full_text += token
        self._buffer += token
        self._process_buffer(events)
        return events

    def _feed_reasoning(self, token: str) -> list[StreamEvent]:
        """喂入 reasoning_content 增量：开 thinking 段并追加 token。"""
        self._full_reasoning += token
        events: list[StreamEvent] = []
        if self._state != ParserState.IN_REASONING:
            # 若仍有未闭合的标签段（罕见：reasoning 与 content 交错），先收尾
            self._flush_open_segment(events)
            self._state = ParserState.IN_REASONING
            self._reasoning_seg_id = self._alloc_seg()
            events.append(
                StreamEvent(
                    type=EventType.SEGMENT_OPEN.value,
                    kind="thinking",
                    seg_id=self._reasoning_seg_id,
                )
            )
        events.append(
            StreamEvent(
                type=EventType.TOKEN.value,
                content=token,
                seg_id=self._reasoning_seg_id,
            )
        )
        return events

    def _close_reasoning_event(self) -> StreamEvent:
        """关闭当前 reasoning 段并复位状态。"""
        seg = self._reasoning_seg_id
        self._state = ParserState.OUTSIDE
        return StreamEvent(
            type=EventType.SEGMENT_CLOSE.value,
            kind="thinking",
            seg_id=seg,
        )

    def _flush_open_segment(self, events: list[StreamEvent]) -> None:
        """强制收尾当前打开的段（reasoning 段或标签段），用于 reasoning 插入前。"""
        if self._state == ParserState.OUTSIDE:
            return
        if self._state == ParserState.IN_REASONING:
            events.append(self._close_reasoning_event())
            return
        # 标签段：把缓冲剩余文本作为 token 发出并关段
        if self._buffer:
            events.append(
                StreamEvent(
                    type=EventType.TOKEN.value,
                    content=self._buffer,
                    seg_id=self._seg_id - 1,
                )
            )
            self._buffer = ""
        events.append(
            StreamEvent(
                type=EventType.SEGMENT_CLOSE.value,
                kind=_STATE_KIND[self._state],
                seg_id=self._seg_id - 1,
            )
        )
        self._state = ParserState.OUTSIDE

    def finish(self) -> StreamEvent | None:
        """Flush any unclosed segment at end of stream."""
        if self._state == ParserState.IN_REASONING:
            return self._close_reasoning_event()
        if self._state != ParserState.OUTSIDE:
            kind = _STATE_KIND[self._state]
            # 关闭当前打开段（其段 ID = 已分配数量 - 1；不得再用未分配的新 ID）
            old_seg = self._seg_id - 1
            self._state = ParserState.OUTSIDE
            return StreamEvent(
                type=EventType.SEGMENT_CLOSE.value,
                kind=kind,
                seg_id=old_seg,
            )
        return None

    def _process_buffer(self, events: list[StreamEvent]) -> None:
        """Process buffer, extracting tags and emitting events."""
        while self._buffer:
            if self._state == ParserState.OUTSIDE:
                consumed = self._process_outside(events)
            else:
                consumed = self._process_inside(events)
            if not consumed:
                break

    def _process_outside(self, events: list[StreamEvent]) -> bool:
        """Process buffer when in OUTSIDE state. Returns True if progress was made."""
        found = self._find_earliest_open_tag()
        if found is not None:
            idx, tag_key, payload = found
            # Emit text before the tag
            if idx > 0:
                self._emit_token(events, self._buffer[:idx])
            if tag_key == "[[":
                # 通用哨兵开标记（payload = (state, skip_len, close_marker)）
                self._enter_sentinel_segment(events, idx, payload)
            elif isinstance(payload, tuple):
                # summary opening tag（payload = (state, close_gt_offset_after_prefix)）
                self._enter_summary_segment(events, idx, payload)
            else:
                # fixed prefix tag (result/tool_call), payload = new_state
                self._enter_fixed_segment(events, idx, tag_key, payload)
            return True
        return self._emit_safe_text(events)

    def _find_earliest_open_tag(self) -> tuple[int, str, Any] | None:
        """扫描 buffer，返回最早出现的开标签。

        统一比较所有候选（固定标签 / <summary ...> / 通用哨兵）的位置后取最靠前者，
        避免先匹配到靠后标签（如 tool_call）导致靠前标签（如 summary）被误当作
        OUTSIDE 纯文本发出。

        Returns:
            (出现位置, 标签键, 载荷) 或 None（无完整开标签）。
            载荷形态随标签键而定：哨兵为 (state, skip_len, close_marker, extra)
            （extra 为该段的附加事件字段，目前仅 ANSWER 的 finish 标注可能非空），
            summary 为 (state, close_gt)，固定前缀标签为 new_state。
        """
        candidates: list[tuple[int, str, Any]] = []
        for tag, new_state in _ALL_OPEN_TAGS:
            idx = self._buffer.find(tag)
            if idx >= 0:
                candidates.append((idx, tag, new_state))
        # <summary ...> 开标签（支持属性，用前缀匹配）
        sum_open = self._buffer.find("<summary")
        if sum_open >= 0:
            # 检查是否有闭合 '>'（即完整的 opening tag）
            rest_after_sum = self._buffer[sum_open + len("<summary"):]
            close_gt = rest_after_sum.find(">")
            if close_gt >= 0:
                # 用一个 sentinel state 标记是 summary（额外携带 open-tag 的总长度）
                candidates.append((sum_open, "<summary ...>", (ParserState.IN_SUMMARY, close_gt)))

        # 通用文本哨兵：逐个扫描 "[[" 起点，支持 [[TOOL 工具名]] /
        # [[NOTE 属性...]] / [[ANSWER]] / [[DELEGATE ...]]；需等 ']]' 到齐才算完整。
        # 非哨兵关键字的 "[[...]]" 跳过，按普通文本放行。
        sen_pos = self._buffer.find("[[")
        while sen_pos >= 0:
            rest_after_sen = self._buffer[sen_pos:]
            close_br = rest_after_sen.find("]]")
            if close_br < 0:
                break  # 哨兵不完整，留给滞留判定
            header = rest_after_sen[2:close_br].strip()
            kw = header.split()[0] if header else ""
            skip_len = close_br + 2  # "[[" + header + "]]" 总长
            if kw == "TOOL":
                tool_name = header[len("TOOL"):].strip()
                if tool_name:
                    candidates.append(
                        (
                            sen_pos,
                            "[[",
                            (
                                ParserState.IN_TOOL_CALL,
                                skip_len,
                                _SENTINEL_TOOL_CLOSE,
                                {},
                            ),
                        )
                    )
            elif kw == "NOTE":
                candidates.append(
                    (
                        sen_pos,
                        "[[",
                        (ParserState.IN_SUMMARY, skip_len, _SENTINEL_NOTE_CLOSE, {}),
                    )
                )
            elif kw == "ANSWER":
                # finish 标注随段开启事件透出（仅在有标注时带键：缺键 = 未标注，
                # 与「标注为 N」是两回事）。载荷多带一个 extra 元素，
                # 其余哨兵传空 dict 保持形态统一。
                finish = _parse_answer_finish(header)
                extra: dict[str, Any] = {} if finish is None else {"finish": finish}
                candidates.append(
                    (
                        sen_pos,
                        "[[",
                        (ParserState.IN_RESULT, skip_len, _SENTINEL_ANSWER_CLOSE, extra),
                    )
                )
            elif kw == "DELEGATE":
                candidates.append(
                    (
                        sen_pos,
                        "[[",
                        (
                            ParserState.IN_DELEGATION,
                            skip_len,
                            _SENTINEL_DELEGATE_CLOSE,
                            {},
                        ),
                    )
                )
            sen_pos = self._buffer.find("[[", sen_pos + 2)

        if not candidates:
            return None
        # 按出现位置排序，取最早的
        candidates.sort(key=lambda x: x[0])
        return candidates[0]

    def _enter_sentinel_segment(self, events: list[StreamEvent], idx: int, payload: Any) -> None:
        """通用哨兵开标记：设置闭标记并跳过 "[[" + header + "]]"。

        payload 的第四项 extra 直接并入段开启事件（如 ANSWER 的 ``finish``）：
        开哨兵携带的属性是段级元数据，在开段的那一刻下发才完整（消费方可能想在
        建气泡时就知道，事后从原始文本里重解析成本更高）。
        """
        new_state, skip_len, close_marker, extra = payload
        self._state = new_state
        if new_state == ParserState.IN_TOOL_CALL:
            self._tool_close = close_marker
        elif new_state == ParserState.IN_SUMMARY:
            self._summary_close = close_marker
        elif new_state == ParserState.IN_RESULT:
            self._result_close = close_marker
        elif new_state == ParserState.IN_DELEGATION:
            self._delegate_close = close_marker
        self._buffer = self._buffer[idx + skip_len:]
        self._emit_segment_open(events, new_state, extra)

    def _enter_summary_segment(self, events: list[StreamEvent], idx: int, payload: Any) -> None:
        """<summary ...> 开标签：跳过整个 opening tag。"""
        _, close_gt = payload
        self._state = ParserState.IN_SUMMARY
        self._summary_close = _TAG_CLOSE_SUMMARY
        # Skip past entire <summary ...> opening tag
        skip = idx + len("<summary") + close_gt + 1
        self._buffer = self._buffer[skip:]
        self._emit_segment_open(events, ParserState.IN_SUMMARY)

    def _enter_fixed_segment(
        self, events: list[StreamEvent], idx: int, tag_key: str, payload: Any
    ) -> None:
        """固定前缀标签（result / tool_call）：按标签字面量长度跳过。"""
        new_state = payload
        self._state = new_state
        if new_state == ParserState.IN_TOOL_CALL:
            self._tool_close = _TAG_CLOSE_TOOL_CALL
        elif new_state == ParserState.IN_RESULT:
            self._result_close = _TAG_CLOSE_RESULT
        self._buffer = self._buffer[idx + len(tag_key):]
        self._emit_segment_open(events, new_state)

    def _emit_safe_text(self, events: list[StreamEvent]) -> bool:
        """无完整标签：保留可能的半截标签前缀，发出安全文本。

        Returns:
            True 表示有进展（buffer 已消费）；False 表示 buffer 太短无法判定，
            需等更多输入。
        """
        safe_end = self._find_safe_boundary(self._buffer)
        if safe_end > 0:
            self._emit_token(events, self._buffer[:safe_end])
            self._buffer = self._buffer[safe_end:]
            return True
        # Buffer is too short to determine (partial tag prefix), wait for more
        return False

    def _emit_token(self, events: list[StreamEvent], text: str) -> None:
        """追加一段 OUTSIDE 纯文本 token。"""
        events.append(
            StreamEvent(
                type=EventType.TOKEN.value,
                content=text,
                seg_id=self._seg_id,
            )
        )

    def _emit_segment_open(
        self, events: list[StreamEvent], state: ParserState, extra: dict[str, Any] | None = None
    ) -> None:
        """追加段开启事件（seg_id 由分配器给出）。

        extra 为段级附加字段（如 ANSWER 的 ``finish`` 标注），随事件一并下发
        （StreamEvent.to_dict 会把 extra 平铺进事件 dict）。
        """
        events.append(
            StreamEvent(
                type=EventType.SEGMENT_OPEN.value,
                kind=_STATE_KIND[state],
                seg_id=self._alloc_seg(),
                extra=dict(extra) if extra else {},
            )
        )

    def _process_inside(self, events: list[StreamEvent]) -> bool:
        """Process buffer when inside a segment. Returns True if progress was made."""
        # 闭标记随进入时的方言而定（哨兵或 XML 闭标签）
        close_tag = {
            ParserState.IN_TOOL_CALL: self._tool_close,
            ParserState.IN_RESULT: self._result_close,
            ParserState.IN_SUMMARY: self._summary_close,
            ParserState.IN_DELEGATION: self._delegate_close,
        }[self._state]
        idx = self._buffer.find(close_tag)

        # 容错：闭标记缺失/畸形（如模型写成 [/NOTE]）且后续新段开标记已出现时，
        # 隐式关闭当前段，避免后续段内容被吞进当前段渲染。
        if idx < 0:
            implicit = self._find_implicit_close(self._buffer)
            if implicit > 0:
                events.append(
                    StreamEvent(
                        type=EventType.TOKEN.value,
                        content=self._buffer[:implicit],
                        seg_id=self._seg_id - 1,
                    )
                )
                self._buffer = self._buffer[implicit:]
            if implicit >= 0:
                kind = _STATE_KIND[self._state]
                events.append(
                    StreamEvent(
                        type=EventType.SEGMENT_CLOSE.value,
                        kind=kind,
                        seg_id=self._seg_id - 1,
                    )
                )
                self._state = ParserState.OUTSIDE
                return True

        if idx >= 0:
            # Found closing tag
            if idx > 0:
                text_before = self._buffer[:idx]
                events.append(
                    StreamEvent(
                        type=EventType.TOKEN.value,
                        content=text_before,
                        seg_id=self._seg_id - 1,  # current segment
                    )
                )
            kind = _STATE_KIND[self._state]
            events.append(
                StreamEvent(
                    type=EventType.SEGMENT_CLOSE.value,
                    kind=kind,
                    seg_id=self._seg_id - 1,
                )
            )
            self._state = ParserState.OUTSIDE
            self._buffer = self._buffer[idx + len(close_tag) :]
            return True

        # No closing tag found - check for partial close tag at end
        safe_end = self._find_safe_close_boundary(self._buffer, close_tag)
        if safe_end > 0:
            safe_text = self._buffer[:safe_end]
            events.append(
                StreamEvent(
                    type=EventType.TOKEN.value,
                    content=safe_text,
                    seg_id=self._seg_id - 1,
                )
            )
            self._buffer = self._buffer[safe_end:]
            return True

        return False

    @staticmethod
    def _find_safe_boundary(buf: str) -> int:
        """Find the boundary up to which text is safe to emit (no partial open tag prefix).

        Returns the number of characters safe to emit.
        """
        # Check if the buffer ends with / contains a potential opening tag prefix
        # e.g., buffer ends with "<res" which could be start of "<result>"
        all_tags = [_TAG_OPEN_RESULT, _TAG_OPEN_TOOL_CALL, "<summary"]
        # 哨兵方言部分前缀：末尾 "["/"[["/"[[TOO…" 可能是任一开哨兵起点；
        # "[[/…" 可能是任一闭哨兵起点（行首锚定放宽为任意位置，与 XML 兜底策略一致）
        sentinel_boundary = len(buf)
        # 部分匹配判定：逐个检查可能是哨兵起点的 '[' 位置：
        # - 闭哨兵（[[/TOOL]] / [[/NOTE]] / [[/ANSWER]] 固定串）：真前缀判定；
        # - 开哨兵（[[KEYWORD 属性]] 是模式而非固定串）：处于 "[[" 前缀碎片阶段，
        #   或已过前缀但 ']]' 尚未到齐（关键字/属性未终结）时均需滞留。
        pos = buf.find("[")
        while pos >= 0:
            suffix_br = buf[pos:]
            if any(
                len(suffix_br) <= len(c) and c.startswith(suffix_br)
                for c in _SENTINEL_CLOSES
            ):
                sentinel_boundary = pos
                break
            if "[[".startswith(suffix_br):
                sentinel_boundary = pos
                break
            if suffix_br.startswith("[[") and "]]" not in suffix_br:
                sentinel_boundary = pos
                break
            pos = buf.find("[", pos + 1)
        # Find the last '<' in the buffer
        last_lt = buf.rfind("<")
        if last_lt < 0:
            return sentinel_boundary

        suffix = buf[last_lt:]
        for tag in all_tags:
            # Case 1: suffix is a true prefix of tag (e.g. "<sum" of "<summary")
            if len(suffix) <= len(tag) and tag.startswith(suffix):
                return min(sentinel_boundary, last_lt)
            # Case 2: suffix already contains the full tag as prefix (e.g.
            # "<summary pers..." for "<summary"), meaning we are inside the
            # opening tag's attributes/content but '>' has not appeared yet.
            # Still treat last_lt as unsafe boundary.
            if len(suffix) > len(tag) and suffix.startswith(tag):
                return min(sentinel_boundary, last_lt)
        return sentinel_boundary

    @staticmethod
    def _find_implicit_close(buf: str) -> int:
        """段内闭标记缺失时，定位后续新开标记（隐式闭段点）。

        返回新段开标记的位置；0 表示开标记位于 buffer 开头（立即隐式闭段）；
        -1 表示未发现，维持等待。
        """
        open_positions: list[int] = []
        for tag, _ in _ALL_OPEN_TAGS:
            pos = buf.find(tag)
            if pos >= 0:
                open_positions.append(pos)
        sum_pos = buf.find("<summary")
        if sum_pos >= 0 and buf.find(">", sum_pos) >= 0:
            open_positions.append(sum_pos)
        # 哨兵开标记：需 ']]' 到齐且关键字属于协议关键字（与 _process_outside 一致）
        sen_pos = buf.find("[[")
        while sen_pos >= 0:
            rest = buf[sen_pos:]
            close_br = rest.find("]]")
            if close_br < 0:
                break
            kw = rest[2:close_br].strip().split()[0] if rest[2:close_br].strip() else ""
            if kw in ("TOOL", "NOTE", "ANSWER", "DELEGATE"):
                open_positions.append(sen_pos)
            sen_pos = buf.find("[[", sen_pos + 2)
        return min(open_positions) if open_positions else -1

    @staticmethod
    def _is_open_sentinel_candidate(suffix: str) -> bool:
        """判定尾部碎片是否可能是开哨兵（任一协议关键字），与 OUTSIDE 滞留标准一致。

        覆盖三种阶段：闭哨兵真前缀、"[[" 前缀碎片、已过 "[[" 但 ']]' 未到齐。
        """
        if any(
            len(suffix) <= len(c) and c.startswith(suffix) for c in _SENTINEL_CLOSES
        ):
            return True
        if "[[".startswith(suffix):
            return True
        return suffix.startswith("[[") and "]]" not in suffix

    @staticmethod
    def _find_safe_close_boundary(buf: str, close_tag: str) -> int:
        """Find boundary safe to emit inside a segment (no partial close tag prefix)."""
        # 哨兵闭标记（[[/TOOL]]）以 '[' 开头，XML 闭标记以 '<' 开头；
        # 逐个检查尾部窗口内可能是闭标记起点的锚点位置，真前缀时暂不发出。
        # 另：尾部碎片可能是新开哨兵（隐式闭段点），同样需滞留待 ']]' 到齐后判定。
        anchor = "[" if close_tag.startswith("[") else "<"
        boundary = len(buf)
        # 尾部窗口：哨兵闭标记最长 11 字符（[[/ANSWER]]），XML 按闭标记长度；
        # 另预留 2 字符容纳 "[[" 起点碎片（后续字符到达后再滞留）。
        win = len("[[/ANSWER]]") + 2 if anchor == "[" else len(close_tag)
        pos = buf.find(anchor, max(0, len(buf) - win))
        while pos >= 0:
            suffix = buf[pos:]
            if len(suffix) <= len(close_tag) and close_tag.startswith(suffix):
                boundary = pos
                break
            # 仅 "[[" 起点才可能是开哨兵碎片，单个 '[' 直接放行避免误滞留
            if anchor == "[" and XMLStreamParser._is_open_sentinel_candidate(suffix):
                boundary = pos
                break
            pos = buf.find(anchor, pos + 1)
        return boundary
