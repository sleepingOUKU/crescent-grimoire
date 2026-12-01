"""ToolDialect — 工具协议方言抽象基类。

内部统一表示（tool_name / tool_params + thinking / summary / result）不变，
方言负责协议标记的序列化与反解：P1 迁移工具调用，P2 迁移 summary / result 语义段
（→ 各方言的 render_*/parse_* 方法，见《工具协议标记体系设计》分期表）。
**thinking 不在方言标签体系内**：它由 provider 的 reasoning_content（StreamDelta
类别）承载，方言层不渲染/解析。

设计约束（与标记体系设计 1.1 一致）：
- 默认方言避开尖括号标签与 tool_call/invoke 等厂商高频术语
- 行首锚定，参数仍为 JSON
- 缺失容忍：闭标记缺失时取到文本末尾
"""

from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Sequence

from crescent.models.task import MAX_TOOLS_PER_LOOP

logger = logging.getLogger(__name__)

#: finish 属性值的可识别集合（大小写不敏感）。生成侧写 Y/N，但模型可能写
#: yes/true/false，宽容接受；其余取值一律视为「未标注」。
_FINISH_TRUE = frozenset({"y", "yes", "true"})
_FINISH_FALSE = frozenset({"n", "no", "false"})


def parse_finish_flag(raw: str | None) -> bool | None:
    """把 finish 属性的原始值归一为三态标注。

    ``True`` = ``finish=Y``（本轮即任务的最终交付）；``False`` = ``finish=N``
    （本轮只是过程说明）；``None`` = 未标注 / 取值无法识别。

    **无法识别的取值返回 None，不做任何推断**：错判成 True 会让一条过程解说
    被当成任务的最终交付（task_agent._finalize_task 据此取值）。

    本函数是 finish 值语义的唯一定义点：生成侧（TextDialect._finish_attr）、
    完整响应解析（TextDialect._finish_of）与流式解析（xml_stream_parser 的
    ANSWER 开哨兵）共用它，避免「写进去的」与「读出来的」口径漂移。
    """
    value = str(raw or "").strip().lower()
    if value in _FINISH_TRUE:
        return True
    if value in _FINISH_FALSE:
        return False
    return None


class ToolDialect(ABC):
    """工具协议方言：序列化（生成侧）+ 反解（解析侧）+ 指令渲染。"""

    #: 方言名（与 config/tool_dialects.json 中 dialect 字段对应）
    name: str = "base"

    # ── 生成侧 ──────────────────────────────────────────────

    @abstractmethod
    def render_tool_call(self, tool_name: str, tool_params: dict | None) -> str:
        """将工具调用渲染为本方言的文本块（few-shot 与示范共用）。"""
        ...

    # ── 解析侧 ──────────────────────────────────────────────

    @abstractmethod
    def parse_tool_call(self, text: str) -> dict | None:
        """从 LLM 完整响应中提取工具调用。

        Returns:
            {"tool_name": str, "tool_params": dict}；未识别到本方言的
            工具调用时返回 None（交由兜底链的下一个方言处理）。
        """
        ...

    def parse_tool_calls(self, text: str) -> list[dict]:
        """从 LLM 完整响应中提取**全部**工具调用（按输出顺序）。

        单轮多工具调用（Multi-Tool-Call per Turn）的解析入口。默认实现退化为
        「取首个」，未覆写的方言自动保持旧行为；支持多调用的方言（text / xml）
        必须覆写本方法。

        Returns:
            [{"tool_name": str, "tool_params": dict}, ...]；无调用时返回 []。
            顺序必须与 LLM 输出顺序一致——调用方按此顺序执行并回灌结果，
            LLM 依赖顺序把结果与调用对应起来。
        """
        one = self.parse_tool_call(text)
        return [one] if one else []

    def sanitize(self, text: str) -> str:
        """解析前清理异方言残片。默认不处理，特化方言按需覆写。"""
        return text

    # ── 语义段（summary / result，P2 统一迁移；thinking 由 reasoning_content 承载） ─────

    @abstractmethod
    def render_summary(
        self,
        content: str,
        persist: bool = False,
        pin_replace: int | Sequence[int] | None = None,
    ) -> str:
        """渲染进展总结段（可带 persist / pin_replace 可选属性）。

        pin_replace 给一个编号 = 原位替换；给多个编号（如 ``"3,5"``）= 批量合并，
        由消费方（ContextManager.append_note）删除多余条目、内容落到最小编号位。
        """
        ...

    @abstractmethod
    def render_result(self, content: str, finish: bool | None = None) -> str:
        """渲染最终回复段。

        Args:
            content: 回复正文。
            finish: 最终交付标注。True → 带 ``finish=Y``（本轮即任务最终答复）；
                False → 带 ``finish=N``（本轮是过程解说，后续仍会继续）；
                None → 不写该属性（存量历史回放与模型未标注时的形态，
                消费方一律按「未标注」处理，不推断）。
        """
        ...

    @abstractmethod
    def parse_result(self, text: str) -> dict | None:
        """提取最终回复段（容忍闭标记缺失，取到文本末尾）。

        Returns:
            ``{"text": str, "finish": bool | None}``；未识别到本方言标记返回 None。
            ``finish=None`` 表示开标记未带该属性——可能是存量格式、也可能是模型
            忘记标注，两种都不做推断（不假定为 Y）。
        """
        ...

    @abstractmethod
    def parse_summary(self, text: str) -> dict | None:
        """提取进展总结段。

        Returns:
            {"text": str, "persist": bool, "pin_replace": list[int] | None}；
            未识别到本方言标记返回 None。pin_replace 为升序编号列表（单编号也
            包成列表），供「一个编号 = 替换、多个编号 = 合并」两种语义共用。
        """
        ...

    # 开标记/标签内属性的统一提取：key="value" / key='value' / key=value
    _ATTR_RE = re.compile(
        r"""([\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'\]>]+))"""
    )

    @classmethod
    def parse_attrs(cls, header: str) -> dict:
        """从开标记头部文本中统一提取属性（persist / pin_replace / loop / task）。"""
        attrs: dict[str, str] = {}
        for m in cls._ATTR_RE.finditer(header or ""):
            value = m.group(2)
            if value is None:
                value = m.group(3) if m.group(3) is not None else m.group(4)
            attrs[m.group(1)] = value
        return attrs

    # pin_replace 的解析/渲染：单编号 = 原位替换；多编号 = 批量合并（-N +1）
    @classmethod
    def parse_pin_replace(cls, raw: str) -> list[int] | None:
        """把 ``pin_replace`` 属性值解析为升序去重的编号列表。

        接受单编号（``"3"``）与批量合并（``"3,5"`` / ``"3 5"`` / 中文逗号、顿号），
        非数字片段直接忽略；全部无效时返回 None（调用方按「未指定」处理）。
        """
        if not raw:
            return None
        idxs = sorted(
            {
                int(tok)
                for tok in re.split(r"[,，、\s]+", str(raw).strip())
                if tok.isdigit()
            }
        )
        return idxs or None

    @staticmethod
    def pin_replace_attr(pin_replace: int | Sequence[int] | None) -> str:
        """渲染 ``pin_replace`` 属性片段（多编号逗号连接，如 ``pin_replace="3,5"``）。"""
        if pin_replace is None:
            return ""
        if isinstance(pin_replace, int):
            vals = [pin_replace]
        else:
            vals = sorted({int(v) for v in pin_replace})
        if not vals:
            return ""
        return f' pin_replace="{",".join(str(v) for v in vals)}"'

    # ── 指令渲染 ────────────────────────────────────────────

    @abstractmethod
    def tool_call_block(self) -> str:
        """格式提醒中「工具调用」段落的格式示范块。"""
        ...

    def multi_tool_call_block(self) -> str:
        """单轮多个（互不依赖的）工具调用的格式示范块。

        引擎支持一轮内执行多个调用，但模型不会自发这么做——必须在提示词里
        显式示范，否则该能力等于没有。
        """
        return "\n".join(
            [
                self.render_tool_call("工具A", {"参数名": "参数值"}),
                self.render_tool_call("工具B", {"参数名": "参数值"}),
            ]
        )

    @abstractmethod
    def tool_tag_desc(self) -> str:
        """规则文本中对「必须输出的工具调用标记」的称呼。"""
        ...

    @abstractmethod
    def params_rule(self) -> str:
        """规则文本中关于参数格式的要求描述。"""
        ...

    @abstractmethod
    def summary_ref(self) -> str:
        """规则文本中对「进展总结标记」的称呼。"""
        ...

    @abstractmethod
    def result_ref(self) -> str:
        """规则文本中对「最终回复标记」的称呼。"""
        ...

    @abstractmethod
    def summary_example(self, hint: str) -> str:
        """格式示范中的进展总结示例。"""
        ...

    @abstractmethod
    def result_example(self, hint: str, finish: bool | None = None) -> str:
        """格式示范中的最终回复示例（finish 语义同 render_result）。"""
        ...

    @abstractmethod
    def summary_attr_rule(self) -> str:
        """规则文本中关于 summary 可选属性的要求描述。"""
        ...

    @abstractmethod
    def optional_note(self) -> str:
        """「总结为可选」提示句（方言化措辞）。"""
        ...

    def finish_rule(self) -> str:
        """规则文本中 finish 标注的语义说明。

        finish 是**标注**而非终止判据——循环是否继续仍由「本轮有无工具调用」
        决定（见 execution/agent_parts/loop_guard.py::_should_continue）。
        它的用途是让「哪条最终回复才是交付物」从推断变成显式声明：任务收尾后
        由 task_agent._finalize_task 扫全量轮次取最后一条 finish=Y 的回复。
        """
        return (
            f"{self.result_ref()} 的 finish 属性：finish=Y 表示这是交付给用户的"
            "最终答复、本次任务到此收尾；finish=N 表示这只是本轮的过程说明，"
            "后续仍会继续。任务真正完成、不再需要任何工具时，必须标注 finish=Y。"
        )

    def max_tools_rule(self) -> str:
        """规则文本中「单轮工具调用数量上限」的说明。

        上限由执行侧强制（`execution/agent_parts/response_parser.py::ResponseParserMixin._plan_tool_calls()`
        只执行前 `MAX_TOOLS_PER_LOOP` 个），此句只负责让模型**事先知道**：
        不知道上限的模型倾向一口气列出十几个调用，超出部分被静默裁掉，
        白白浪费一次往返。各方言共用同一句，避免上限数字在提示词里漂移。
        """
        return (
            f"同一轮最多输出 {MAX_TOOLS_PER_LOOP} 个工具调用，"
            "超出部分不会执行（需下一轮再发出）。"
        )

    def render_result_hint(self) -> str:
        """强制停止提示（#9）中内嵌的最终回复示范块（与当轮方言一致）。"""
        return (
            "请输出：\n"
            f"{self.result_example('面向用户的最终回复', finish=True)}\n"
            f"（{self.optional_note()}）"
        )

    def render_instruction(self, mode: str) -> str:
        """生成尾部格式提醒（全部段落按当轮方言渲染，示例与要求格式同源）。

        单份格式表：不再区分「简单直答」与「需要工具」两套示范——同一份示范
        同时列出最终回复与工具调用两种形态，由模型按本轮是否给出工具调用自行
        选择。提示词单份化让尾部文本更稳定（KV cache 视角见 docs/审查与方案/上下文压缩目标形态.md）。

        Args:
            mode: "first"（首轮/简单任务）或 "continue"（多轮继续）——只改变开头
                一句措辞与结尾是否附「收到工具结果后继续」一条，格式表与规则同源。
        """
        tool_block = self.tool_call_block()
        multi_block = self.multi_tool_call_block()
        note_line = self.summary_example("需长期保留的关键结论（可选）")
        final_line = self.result_example("面向用户的回复", finish=True)
        interim_line = self.result_example("本轮的过程说明（可选）", finish=False)
        common_rules = (
            "规则：\n"
            f"1. 每次回复必须包含 {self.tool_tag_desc()} 或 {self.result_ref()}，至少其一，"
            "这是唯一的必须项（本轮给出工具调用时，最终回复块可省略；若同时给出"
            "过程说明，必须标 finish=N）。\n"
            f"2. {self.summary_ref()} 为可选，仅在需要时输出。\n"
            f"3. {self.finish_rule()}\n"
            f"4. {self.summary_ref()} 定义：需要跨多轮长期保留的关键结论（≤50字），"
            "写入上下文尾部的「关键结论」池（最多 10 条），\n"
            "   供后续轮次查阅；仅在有值得长期保留的结论时输出，不要记录流水账式进展。\n"
            "   一条只记一件事（不要把人/事/计划混在一条里）；"
            "已在「用户记忆」「工作区记忆」里的事实不必再写进池子。\n"
            f"5. {self.summary_attr_rule()}\n"
            f"6. {self.params_rule()}\n"
            "7. 多个调用之间【互不依赖】时（后一个不需要前一个的结果），"
            "必须在同一轮内连续输出多个 "
            f"{self.tool_tag_desc()}，系统会按输出顺序全部执行，"
            "结果以 #1/N、#2/N 编号一并返回；\n"
            f"   {self.max_tools_rule()}\n"
            "   存在依赖时必须分轮输出。写操作（file_write / 会改变系统状态的命令 / "
            "发送消息类等）建议单独一轮发出，待结果返回后再决定后续动作；"
            "只读命令（ls / cat / git log / grep 等）可与其它只读调用同轮。"
        )
        header = (
            "请继续处理上述任务。回复使用以下格式：\n\n"
            if mode == "continue"
            else "你的回复必须使用以下格式：\n\n"
        )
        closing = (
            "\n8. 收到工具 [执行成功] 后，继续处理或输出最终回复。"
            if mode == "continue"
            else ""
        )
        return (
            f"{header}"
            "最终回复（本次交付给用户的答复）：\n"
            f"{final_line}\n{note_line}\n\n"
            "工具调用（单个）：\n"
            f"{interim_line}\n{tool_block}\n{note_line}\n\n"
            "工具调用（多个互不依赖时，一次全部输出）：\n"
            f"{interim_line}\n{multi_block}\n{note_line}\n\n"
            f"{common_rules}"
            f"{closing}"
        )

    def render_spawn_example(self) -> str:
        """spawn_sub_tasks 执行原语的示范块（默认走本方言渲染）。"""
        return self.render_tool_call(
            "spawn_sub_tasks",
            {
                "agents": [
                    {"goal": "查询北京天气", "id": "beijing"},
                    {"goal": "查询上海天气", "id": "shanghai"},
                ],
                "max_parallel": 2,
            },
        )
