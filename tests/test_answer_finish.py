"""ANSWER finish 标注协议：三态语义 / 方言往返 / 流式透传 / 交付物取值。

协议统一（2026-09-24）后 `[[ANSWER finish=Y|N]]` 的 finish 是**标注**而非终止
判据：循环是否继续仍看本轮有无工具调用，finish 只回答「这条回复是不是交付物」。
本文件覆盖该语义从模型输出到任务结果的完整链路。
"""

from __future__ import annotations

import pytest

from crescent.core.tool_dialects import DialectRegistry
from crescent.core.tool_dialects.base import parse_finish_flag
from crescent.core.tool_dialects.text import TextDialect
from crescent.models.task import AgentLoop, Task, TaskStatus, agent_loop_to_dict


@pytest.fixture(autouse=True)
def _reset_registry():
    DialectRegistry.reset()
    yield
    DialectRegistry.reset()


class _TextDialectEngine:
    """引擎桩：把 agent_loop 的解析方言钉在 text（哨兵文本协议用例）。"""

    @staticmethod
    def get_tool_dialect(purpose: str = "agent_loop"):
        return TextDialect()


def _stream_events(text: str) -> list[dict]:
    """逐字符喂入流式解析器，返回全部事件 dict。"""
    from crescent.execution.xml_stream_parser import XMLStreamParser

    parser = XMLStreamParser()
    events = []
    for ch in text:
        events.extend(parser.feed(ch))
    final = parser.finish()
    if final is not None:
        events.append(final)
    return [e.to_dict() for e in events]


def _segment_opens(text: str) -> list[dict]:
    return [e for e in _stream_events(text) if e["type"] == "segment_open"]


class TestParseFinishFlag:
    """finish 值语义的唯一定义点（生成侧/完整解析/流式解析共用）。"""

    @pytest.mark.parametrize("raw", ["Y", "y", "yes", "YES", "True", "true", " true "])
    def test_true_values(self, raw):
        assert parse_finish_flag(raw) is True

    @pytest.mark.parametrize("raw", ["N", "n", "no", "NO", "False", "false", " false "])
    def test_false_values(self, raw):
        assert parse_finish_flag(raw) is False

    @pytest.mark.parametrize("raw", [None, "", "   ", "maybe", "1", "0", "是", "不确定"])
    def test_unrecognized_is_none(self, raw):
        # 识别不了就不推断：错判成 True 会让过程解说被当成最终交付
        assert parse_finish_flag(raw) is None


class TestDialectFinish:
    def test_render_three_states(self):
        d = TextDialect()
        assert d.render_result("x", finish=True) == "[[ANSWER finish=Y]]\nx\n[[/ANSWER]]"
        assert d.render_result("x", finish=False) == "[[ANSWER finish=N]]\nx\n[[/ANSWER]]"
        # None 必须渲染成「不写属性」：历史回放靠该形态区分存量消息与显式标注
        assert d.render_result("x") == "[[ANSWER]]\nx\n[[/ANSWER]]"

    def test_parse_three_states(self):
        d = TextDialect()
        assert d.parse_result("[[ANSWER finish=Y]]\nx\n[[/ANSWER]]") == {
            "text": "x",
            "finish": True,
        }
        assert d.parse_result("[[ANSWER finish=N]]\nx\n[[/ANSWER]]") == {
            "text": "x",
            "finish": False,
        }
        assert d.parse_result("[[ANSWER]]\nx\n[[/ANSWER]]") == {"text": "x", "finish": None}

    def test_quoted_and_unrecognized_value(self):
        d = TextDialect()
        assert d.parse_result('[[ANSWER finish="yes"]]\nx\n[[/ANSWER]]')["finish"] is True
        assert d.parse_result("[[ANSWER finish=maybe]]\nx\n[[/ANSWER]]")["finish"] is None

    def test_roundtrip_preserves_finish(self):
        d = TextDialect()
        for finish in (True, False, None):
            assert d.parse_result(d.render_result("正文", finish=finish)) == {
                "text": "正文",
                "finish": finish,
            }

    def test_missing_close_sentinel_still_parses_finish(self):
        d = TextDialect()
        assert d.parse_result("[[ANSWER finish=N]]\n回复到一半") == {
            "text": "回复到一半",
            "finish": False,
        }

    def test_xml_dialect_has_no_finish(self):
        # 兜底方言没有该属性概念：恒返回 None，_finalize_task 的回退路径依赖它
        from crescent.core.tool_dialects.xml import XMLDialect

        d = XMLDialect()
        assert d.parse_result("<result>旧格式</result>") == {"text": "旧格式", "finish": None}

    def test_instruction_shows_both_states(self):
        instr = TextDialect().render_instruction("first")
        assert "[[ANSWER finish=Y]]" in instr
        assert "[[ANSWER finish=N]]" in instr


class TestStreamParserFinish:
    """流式段开启事件必须携带 finish：前端建气泡的那一刻就要知道落哪个区。"""

    def test_finish_true(self):
        opens = _segment_opens("[[ANSWER finish=Y]]成果[[/ANSWER]]")
        assert len(opens) == 1
        assert opens[0]["kind"] == "result"
        assert opens[0]["finish"] is True

    def test_finish_false(self):
        opens = _segment_opens("[[ANSWER finish=N]]进行中[[/ANSWER]]")
        assert opens[0]["finish"] is False

    def test_absent_key_when_unannotated(self):
        # 缺键（而非 False）才代表「未标注」——前端据此区分「暂定交付」与「过程说明」
        opens = _segment_opens("[[ANSWER]]无标注[[/ANSWER]]")
        assert "finish" not in opens[0]

    def test_unrecognized_value_leaves_key_absent(self):
        opens = _segment_opens("[[ANSWER finish=maybe]]怪值[[/ANSWER]]")
        assert "finish" not in opens[0]

    def test_quoted_value(self):
        opens = _segment_opens('[[ANSWER finish="true"]]x[[/ANSWER]]')
        assert opens[0]["finish"] is True

    def test_finish_not_leaked_into_token_text(self):
        events = _stream_events("[[ANSWER finish=Y]]成果[[/ANSWER]]")
        tokens = "".join(e.get("content", "") for e in events if e["type"] == "token")
        assert tokens == "成果"
        assert "finish" not in tokens

    def test_multi_loop_answers_keep_own_finish(self):
        # 协议统一后的典型形态：中途过程说明 + 末尾交付，两段标注必须各归各
        text = (
            "[[ANSWER finish=N]]我先查一下[[/ANSWER]]\n"
            "[[TOOL file_read]]\n{}\n[[/TOOL]]\n"
            "[[ANSWER finish=Y]]查完了，结论是 X[[/ANSWER]]"
        )
        opens = _segment_opens(text)
        assert [o["kind"] for o in opens] == ["result", "tool_call", "result"]
        assert opens[0]["finish"] is False
        assert opens[2]["finish"] is True

    def test_xml_result_segment_has_no_finish(self):
        opens = _segment_opens("<result>旧格式</result>")
        assert "finish" not in opens[0]


class TestResponseParserFinish:
    @staticmethod
    def _mixin():
        from crescent.execution.agent_parts.response_parser import ResponseParserMixin

        mixin = ResponseParserMixin()
        # 用例喂的是哨兵文本：显式钉在 text 方言（native 自 2026-11-03 起为
        # 全局默认，且解析侧对 native 主方言不做 text 兜底）
        mixin._llm_engine = _TextDialectEngine()
        return mixin

    def test_answer_finish_y(self):
        parsed = self._mixin()._parse_llm_response("[[ANSWER finish=Y]]交付[[/ANSWER]]")
        assert parsed["result"] == "交付"
        assert parsed["result_finish"] is True

    def test_answer_finish_n(self):
        parsed = self._mixin()._parse_llm_response("[[ANSWER finish=N]]过程[[/ANSWER]]")
        assert parsed["result"] == "过程"
        assert parsed["result_finish"] is False

    def test_answer_without_attribute(self):
        parsed = self._mixin()._parse_llm_response("[[ANSWER]]回复[[/ANSWER]]")
        assert parsed["result_finish"] is None

    def test_tool_round_keeps_result_and_finish(self):
        # 工具轮次同样保留 result/finish：否则「扫全量取最后一条 finish=Y」看不到它们
        resp = (
            "[[ANSWER finish=N]]先读文件[[/ANSWER]]\n"
            "[[TOOL file_read]]\n{\"path\": \"a.py\"}\n[[/TOOL]]"
        )
        parsed = self._mixin()._parse_llm_response(resp)
        assert parsed["tool_name"] == "file_read"
        assert parsed["result"] == "先读文件"
        assert parsed["result_finish"] is False

    def test_tool_round_without_answer_has_empty_result(self):
        parsed = self._mixin()._parse_llm_response("[[TOOL file_read]]\n{}\n[[/TOOL]]")
        assert parsed["result"] == ""
        assert parsed["result_finish"] is None

    def test_plain_text_is_answer_without_finish(self):
        # 规则 1：无标签 → 整段当 answer，但不带标注（不推断为 Y）
        parsed = self._mixin()._parse_llm_response("就是一句普通的话")
        assert parsed["result"] == "就是一句普通的话"
        assert parsed["result_finish"] is None

    def test_native_reasoning_not_folded_into_content(self):
        # 2026-09-24 裁定推翻 native 折叠防护：content 一律是 result，
        # reasoning_content 原样是 thinking，两者不混流
        parsed = self._mixin()._parse_llm_response("我来查一下", native_reasoning="需要先确认")
        assert parsed["result"] == "我来查一下"
        assert parsed["thinking"] == "需要先确认"
        assert parsed["result_finish"] is None

    def test_reasoning_content_is_thinking_not_result(self):
        # reasoning_content（StreamDelta 类别）是 thinking，不与 content（result）混流
        parsed = self._mixin()._parse_llm_response(
            "[[ANSWER]]回复[[/ANSWER]]", native_reasoning="只有思考"
        )
        assert parsed["result"] == "回复"
        assert parsed["thinking"] == "只有思考"
        assert parsed["result_finish"] is None

    def test_think_tag_no_longer_recognized(self):
        # [[THINK]] 标签已废弃：不再被识别为思考段；无 ANSWER 时整段按 result 处理
        parsed = self._mixin()._parse_llm_response("[[THINK]]只有思考[[/THINK]]")
        assert parsed["thinking"] == ""
        assert parsed["result"] == "[[THINK]]只有思考[[/THINK]]"
        assert parsed["result_finish"] is None

    def test_empty_response(self):
        parsed = self._mixin()._parse_llm_response("")
        assert parsed["result"] == ""
        assert parsed["result_finish"] is None


class TestResolveFinalResult:
    """`_resolve_final_result`：标注优先 + 旧行为回退。"""

    @staticmethod
    def _loop(index: int, result: str = "", finish: bool | None = None) -> AgentLoop:
        thinking: dict = {"thinking": "", "result": result}
        if finish is not None:
            thinking["result_finish"] = finish
        return AgentLoop(loop_index=index, thinking=thinking)

    @staticmethod
    def _task(*loops: AgentLoop) -> Task:
        task = Task(workspace_id="ws", task_id="t1", description="d")
        task.agent_loops = list(loops)
        return task

    def test_takes_last_finish_true(self):
        from crescent.execution.task_agent import TaskAgent

        task = self._task(
            self._loop(0, "过程A", False),
            self._loop(1, "交付B", True),
            self._loop(2, "过程C", False),
        )
        assert TaskAgent._resolve_final_result(task) == "交付B"

    def test_later_finish_true_wins(self):
        from crescent.execution.task_agent import TaskAgent

        task = self._task(self._loop(0, "旧交付", True), self._loop(1, "新交付", True))
        assert TaskAgent._resolve_final_result(task) == "新交付"

    def test_blank_finish_true_is_skipped(self):
        # 标了 finish=Y 却没写正文 = 没有交付，继续往前找
        from crescent.execution.task_agent import TaskAgent

        task = self._task(self._loop(0, "交付", True), self._loop(1, "   ", True))
        assert TaskAgent._resolve_final_result(task) == "交付"

    def test_fallback_to_last_loop_result(self):
        # 整个任务没有任何 finish=Y（存量 / 模型忘标注）→ 回退改造前口径
        from crescent.execution.task_agent import TaskAgent

        task = self._task(self._loop(0, "旧的", None), self._loop(1, "最新的", None))
        assert TaskAgent._resolve_final_result(task) == "最新的"

    def test_fallback_to_tool_result(self):
        from crescent.execution.task_agent import TaskAgent

        loop = AgentLoop(loop_index=0, thinking={}, execute={"tool_result": "工具输出"})
        assert TaskAgent._resolve_final_result(self._task(loop)) == "工具输出"

    def test_fallback_skips_explicit_finish_n(self):
        # 模型自己声明过「这不是交付」→ 不能把它当结果投递（2026-11-02 事故：
        # 九轮实验后收尾于 finish=N，用户拿到的最终结果就是「现在开始整理呀」）
        from crescent.execution.task_agent import TaskAgent

        task = self._task(
            self._loop(0, "旧的未标注", None),
            self._loop(1, "现在开始整理呀", False),
        )
        assert TaskAgent._resolve_final_result(task) == "旧的未标注"

    def test_fallback_tool_result_when_everything_is_finish_n(self):
        from crescent.execution.task_agent import TaskAgent

        loop = self._loop(1, "现在开始整理呀", False)
        loop.executes = [{"tool_name": "command_executor", "tool_result": "实测输出"}]
        assert TaskAgent._resolve_final_result(self._task(loop)) == "实测输出"

    def test_fallback_placeholder_when_only_finish_n_and_no_tool(self):
        from crescent.execution.task_agent import TaskAgent

        task = self._task(self._loop(1, "现在开始整理呀", False))
        assert TaskAgent._resolve_final_result(task) == "任务完成"

    def test_fallback_placeholder_when_nothing(self):
        from crescent.execution.task_agent import TaskAgent

        assert TaskAgent._resolve_final_result(self._task(self._loop(0, ""))) == "任务完成"
        assert TaskAgent._resolve_final_result(self._task()) == "任务完成"

    def test_finish_true_with_tool_same_round_is_not_contradiction(self):
        # 裁定：finish=Y 与同轮工具调用并存不视为矛盾（finish 不参与终止判定），
        # 该轮 ANSWER 仍可被判为交付物
        from crescent.execution.task_agent import TaskAgent

        loop = self._loop(1, "交付", True)
        loop.execute = {"tool_name": "file_read", "tool_result": "读到了"}
        assert TaskAgent._resolve_final_result(self._task(loop)) == "交付"


class TestFinalizeTask:
    def test_marks_completed_and_records_result(self):
        from crescent.execution.task_agent import TaskAgent

        agent = TaskAgent.__new__(TaskAgent)  # 只调这两个自足方法，无需完整装配
        task = Task(workspace_id="ws", task_id="t1", description="d")
        task.agent_loops = [
            AgentLoop(loop_index=0, thinking={"result": "过程", "result_finish": False}),
            AgentLoop(loop_index=1, thinking={"result": "交付", "result_finish": True}),
        ]
        out = agent._finalize_task(task)
        assert out == "交付"
        assert task.result == "交付"
        assert task.status == TaskStatus.COMPLETED
        assert task.completed_at


class TestAgentLoopToDictFinish:
    def test_exposes_finish(self):
        loop = AgentLoop(loop_index=0, thinking={"result": "x", "result_finish": False})
        assert agent_loop_to_dict(loop)["result_finish"] is False

    def test_missing_finish_is_none(self):
        loop = AgentLoop(loop_index=0, thinking={"result": "x"})
        assert agent_loop_to_dict(loop)["result_finish"] is None

    def test_non_bool_finish_is_normalized_to_none(self):
        loop = AgentLoop(loop_index=0, thinking={"result": "x", "result_finish": "Y"})
        assert agent_loop_to_dict(loop)["result_finish"] is None
