"""TextDialect — 默认低碰撞文本协议方言（P1 默认）。

协议语法（行首锚定哨兵）：

    [[NOTE persist="true" pin_replace="N"]]总结[[/NOTE]]  # 进展总结（P2）
                                                      # pin_replace="3,5" = 多条合并成一条
    [[TOOL 工具名]]
    {"参数名": "参数值"}                                  # 工具调用（P1）
    [[/TOOL]]
    [[ANSWER finish=Y]]最终回复[[/ANSWER]]              # 最终回复（P2）
                                                      # finish=Y 本轮即任务最终答复
                                                      # finish=N 本轮只是过程说明
                                                      # 缺省属性 = 未标注（存量为 None）

thinking 段不再由 content 标签承载：改由 reasoning_content（StreamDelta 类别）
提供，与 native tool_call 同体系。

设计理由见《工具协议标记体系设计》：避开尖括号标签与厂商术语，
与所有已知标签式格式（XML / DSML / antml / ChatML）语法结构不同构。
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence

from crescent.core.tool_dialects.base import ToolDialect, parse_finish_flag

logger = logging.getLogger(__name__)

SENTINEL_TOOL_OPEN_PREFIX = "[[TOOL"
SENTINEL_TOOL_CLOSE = "[[/TOOL]]"
SENTINEL_NOTE_OPEN_PREFIX = "[[NOTE"
SENTINEL_NOTE_CLOSE = "[[/NOTE]]"
SENTINEL_ANSWER_OPEN = "[[ANSWER]]"
SENTINEL_ANSWER_CLOSE = "[[/ANSWER]]"

# 开哨兵：行首（容忍少量前导空白）+ 关键字 + ]]
# 工具：工具名在开哨兵内；NOTE：可选属性在开哨兵内（形如 ^\[\[KEYWORD[^\]]*\]\]）
_OPEN_RE = re.compile(r"^[ \t]*\[\[TOOL[ \t]+([^\[\]\n]+?)\]\]", re.MULTILINE)
_NOTE_OPEN_RE = re.compile(r"^[ \t]*\[\[NOTE[^\]\n]*\]\]", re.MULTILINE)
_ANSWER_OPEN_RE = re.compile(r"^[ \t]*\[\[ANSWER[^\]\n]*\]\]", re.MULTILINE)
# 任一开哨兵（行首锚定）：闭哨兵缺失时用于截断段尾，避免吞掉后续段
_ANY_OPEN_RE = re.compile(
    r"^[ \t]*\[\[(?:TOOL|NOTE|ANSWER)[^\]\n]*\]\]", re.MULTILINE
)


class TextDialect(ToolDialect):
    """默认文本哨兵方言。"""

    name = "text"

    # ── 生成侧 ──────────────────────────────────────────────

    def render_tool_call(self, tool_name: str, tool_params: dict | None) -> str:
        params_str = (
            json.dumps(tool_params, ensure_ascii=False) if tool_params else "{}"
        )
        return f"[[TOOL {tool_name}]]\n{params_str}\n[[/TOOL]]"

    # ── 解析侧 ──────────────────────────────────────────────

    def parse_tool_calls(self, text: str) -> list[dict]:
        """提取响应中的**全部**工具调用（按输出顺序）。

        扫描为块级推进：每个块从行首 `[[TOOL 名]]` 起，到该块的闭哨兵止，
        下一个块从已消费位置之后继续找，避免参数体内的哨兵字面量造成错切。
        """
        if not text:
            return []
        calls: list[dict] = []
        pos = 0
        while pos < len(text):
            m = _OPEN_RE.search(text, pos)
            if not m:
                break
            tool_name = m.group(1).strip()
            body_start = m.end()
            end_idx, next_pos = self._find_block_end(text, body_start)
            if not tool_name:
                # 空工具名（畸形输出）：跳过该块，继续向后扫
                pos = max(next_pos, body_start)
                continue
            tool_params = self._parse_params(text[body_start:end_idx])
            calls.append({"tool_name": tool_name, "tool_params": tool_params})
            pos = max(next_pos, body_start)
        if calls:
            logger.debug(
                "TextDialect 解析: %d 个工具调用 %s",
                len(calls),
                [c["tool_name"] for c in calls],
            )
        return calls

    def parse_tool_call(self, text: str) -> dict | None:
        """取首个工具调用（兼容路径）。

        与 parse_tool_calls 共用块边界判定，因此同样具备参数体含闭哨兵字面量
        时的容错（见 _find_block_end）。
        """
        if not text:
            return None
        m = _OPEN_RE.search(text)
        if not m:
            return None
        tool_name = m.group(1).strip()
        if not tool_name:
            return None
        body_start = m.end()
        end_idx, _ = self._find_block_end(text, body_start)
        tool_params = self._parse_params(text[body_start:end_idx])
        logger.debug(
            "TextDialect 解析: tool=%s, params_keys=%s",
            tool_name,
            list(tool_params.keys()),
        )
        return {"tool_name": tool_name, "tool_params": tool_params}

    def _find_block_end(self, text: str, body_start: int) -> tuple[int, int]:
        """定位工具块的结束位置，返回 (块内容结束下标, 下一扫描起点)。

        闭哨兵不能简单取 `find` 的第一个：参数体（如 file_write 的 content）
        可能包含 `[[/TOOL]]` 字面量，直接取首个会被提前截断。此处依次尝试
        每个候选闭哨兵，取**第一个能让参数 JSON 整体解析成功**的位置作为块边界。

        全部失败（闭哨兵缺失，或参数本身畸形）时截断到下一个行首开哨兵之前——
        一个工具块绝不应跨越下一个开哨兵，这是不变量；无后续开哨兵才取到文末。
        该回退同时覆盖「首块闭哨兵缺失但后续还有块」的场景，保证后续块不被吞掉。
        """
        search_from = body_start
        while True:
            idx = text.find(SENTINEL_TOOL_CLOSE, search_from)
            if idx < 0:
                break
            ok, _ = self._try_parse_params(text[body_start:idx])
            if ok:
                return idx, idx + len(SENTINEL_TOOL_CLOSE)
            # 该闭哨兵位于参数体内部（字面量），继续向后找真正的闭哨兵
            search_from = idx + len(SENTINEL_TOOL_CLOSE)

        logger.debug("[[TOOL]] 块边界未命中可解析闭哨兵，截断到下一个开哨兵/文本末尾")
        nxt = _ANY_OPEN_RE.search(text, body_start)
        end_idx = nxt.start() if nxt else len(text)
        return end_idx, end_idx

    @staticmethod
    def _try_parse_params(body: str) -> tuple[bool, dict]:
        """**严格**解析参数 JSON（整体解析，不做逐行兜底）。

        仅用于块边界判定：把「跨块的拼接文本」判定为失败，避免后续工具块被
        误吞进当前块。取值侧的宽松兜底在 _parse_params 中。

        Returns:
            (是否解析成功, 参数)。空 body 视为合法的「无参数调用」。
        """
        stripped = body.strip()
        if not stripped:
            return True, {}
        # 兼容 ```json ... ``` 包裹
        code_block = re.search(r"```(?:json)?\s*\n?(.*?)```", stripped, re.DOTALL)
        if code_block:
            stripped = code_block.group(1).strip()
        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, TypeError):
            return False, {}
        if isinstance(parsed, dict):
            return True, parsed
        return False, {}

    @staticmethod
    def _parse_params(body: str) -> dict:
        """从哨兵块内容中解析 JSON 参数，失败返回 {}（与现行行为一致）。

        严格解析优先，失败后退化为逐行尝试（模型可能多行美化或参数后追加闲谈）。
        """
        ok, params = TextDialect._try_parse_params(body)
        if ok:
            return params
        stripped = body.strip()
        if stripped:
            for line in stripped.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    break
                if isinstance(parsed, dict):
                    return parsed
        logger.debug("[[TOOL]] 参数 JSON 解析失败: %s", stripped[:200])
        return {}

    # ── 语义段（P2） ──────────────────────────────────────

    def render_summary(
        self,
        content: str,
        persist: bool = False,
        pin_replace: int | Sequence[int] | None = None,
    ) -> str:
        attrs = ""
        if persist:
            attrs += ' persist="true"'
        attrs += self.pin_replace_attr(pin_replace)
        return f"[[NOTE{attrs}]]\n{content}\n[[/NOTE]]"

    def render_result(self, content: str, finish: bool | None = None) -> str:
        return f"[[ANSWER{self._finish_attr(finish)}]]\n{content}\n[[/ANSWER]]"

    @staticmethod
    def _finish_attr(finish: bool | None) -> str:
        """finish 属性片段：True → `` finish=Y``，False → `` finish=N``，None → 空。

        None 必须渲染成「不写属性」而不是补一个默认值——历史回放要靠这个形态
        区分「存量消息」与「模型显式标注」。
        """
        if finish is True:
            return " finish=Y"
        if finish is False:
            return " finish=N"
        return ""

    @staticmethod
    def _finish_of(header: str) -> bool | None:
        """从开哨兵头部解析 finish 标注。

        只认 Y/yes/true 与 N/no/false（大小写不敏感），其余一律返回 None
        （未标注）。识别不了的取值**不做推断**——错误地把 finish 判成 True
        会让一条过程解说被当成任务最终交付（task_agent._finalize_task 依赖它）。

        取值归一委托 `base.parse_finish_flag`（该语义的唯一定义点，流式解析器
        共用同一实现）。
        """
        attrs = ToolDialect.parse_attrs(header)
        return parse_finish_flag(attrs.get("finish"))

    def parse_result(self, text: str) -> dict | None:
        """提取最终回复段内容与 finish 标注。

        `_ANSWER_OPEN_RE` 本就容忍开哨兵内的任意内容（``[[ANSWER[^\\]\\n]*]]``），
        因此新增 finish 属性不需要改动任何模式串——属性解析走
        `ToolDialect.parse_attrs` 与 NOTE 的 persist / pin_replace 同源。
        """
        if not text:
            return None
        m = _ANSWER_OPEN_RE.search(text)
        if not m:
            return None
        body = self._extract_segment(text, _ANSWER_OPEN_RE, SENTINEL_ANSWER_CLOSE)
        if body is None:
            return None
        header = m.group(0).strip()[2:-2].strip()
        return {"text": body, "finish": TextDialect._finish_of(header)}

    def parse_summary(self, text: str) -> dict | None:
        if not text:
            return None
        m = _NOTE_OPEN_RE.search(text)
        if not m:
            return None
        body = self._extract_segment(text, _NOTE_OPEN_RE, SENTINEL_NOTE_CLOSE)
        if body is None:
            return None
        # 开哨兵头部（[[ 与 ]] 之间）统一提取属性：persist / pin_replace
        header = m.group(0).strip()[2:-2].strip()
        attrs = self.parse_attrs(header)
        persist = str(attrs.get("persist", "")).lower() == "true"
        pin_replace = self.parse_pin_replace(attrs.get("pin_replace", ""))
        return {"text": body, "persist": persist, "pin_replace": pin_replace}

    @staticmethod
    def _extract_segment(text: str, open_re: re.Pattern, close_sentinel: str) -> str | None:
        """通用哨兵段提取：开哨兵行首匹配。

        闭哨兵缺失时的容错：截断到下一个行首开哨兵之前（避免吞掉后续段），
        无后续开哨兵才取到文末；并剔除畸形闭哨兵残留（如单方括号 [/NOTE]）。
        """
        if not text:
            return None
        m = open_re.search(text)
        if not m:
            return None
        body_start = m.end()
        close_idx = text.find(close_sentinel, body_start)
        if close_idx >= 0:
            body = text[body_start:close_idx]
        else:
            nxt = _ANY_OPEN_RE.search(text, body_start)
            end_idx = nxt.start() if nxt else len(text)
            logger.debug(
                "%s 闭哨兵缺失，截断到 %s",
                close_sentinel,
                "下一个开哨兵" if nxt else "文本末尾",
            )
            body = TextDialect._strip_malformed_close(
                text[body_start:end_idx], close_sentinel
            )
        return body.strip()

    @staticmethod
    def _strip_malformed_close(body: str, close_sentinel: str) -> str:
        """剔除畸形闭哨兵残留（如 [/NOTE]、[[/NOTE]、[/NOTE]] 等括号数变体）。"""
        # close_sentinel 形如 "[[/NOTE]]"，取关键字 NOTE
        keyword = close_sentinel[3:-2]
        pattern = re.compile(
            rf"(?<!\[)\[{{1,2}}\s*/\s*{keyword}\s*\]{{1,2}}(?!\])"
        )
        return pattern.sub("", body)

    # ── 指令渲染 ────────────────────────────────────────────

    def tool_call_block(self) -> str:
        return (
            "[[TOOL 工具名称]]\n"
            '{"参数名": "参数值"}\n'
            "[[/TOOL]]"
        )

    def tool_tag_desc(self) -> str:
        return "[[TOOL 工具名称]] 工具调用块"

    def params_rule(self) -> str:
        return (
            "[[TOOL ...]] 与 [[/TOOL]] 之间必须是合法的 JSON 对象（参数内容），"
            "哨兵必须各自独占一行且位于行首。"
        )

    def summary_ref(self) -> str:
        return "[[NOTE]] 总结块"

    def result_ref(self) -> str:
        return "[[ANSWER finish=Y|N]] 最终回复块"

    def summary_example(self, hint: str) -> str:
        return f"[[NOTE]]{hint}[[/NOTE]]"

    def result_example(self, hint: str, finish: bool | None = None) -> str:
        return f"[[ANSWER{self._finish_attr(finish)}]]{hint}[[/ANSWER]]"

    def summary_attr_rule(self) -> str:
        return (
            '[[NOTE ...]] 可选属性（写在开哨兵内）: '
            'pin_replace="N" 或 pin_replace="3,5"（把上下文尾部「关键结论」池里'
            "这几个编号的条目合并成一条：内容写到最小编号位，其余编号删除，0 最旧）。"
            "写 NOTE 前必须先按【主题】扫一遍池子查重："
            "同一个人、同一件物、同一个计划都算同一条，措辞不同或时间写得粗一点细一点"
            "（如「下周去蟹仙楼」与「10/23 下班去吃蟹」）也算重复；"
            "命中就把那几条用一个 pin_replace 合并成一条，只有全新主题才直接输出。"
            "系统会自动跳过与池中已有条目完全相同的 NOTE。"
        )

    def optional_note(self) -> str:
        return "[[NOTE]] 为可选哨兵，仅在需要时输出。"
