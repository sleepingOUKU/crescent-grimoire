"""ToolDialect 方言层单测：注册决议 / 渲染解析往返 / 流式双方言 / 端到端解析。"""

import pytest

from crescent.core.tool_dialects import DialectRegistry
from crescent.core.tool_dialects.text import SENTINEL_TOOL_CLOSE

TOOL_OPEN = "[[TOOL"


class _TextDialectEngine:
    """引擎桩：把 agent_loop 的解析方言固定为 text。

    native 自 2026-11-03 起是全局默认，且解析侧对 native 主方言**不做 text
    兜底**（结构化调用由 provider 的 tools 通道承载）。凡是拿哨兵文本喂
    ResponseParserMixin 的用例，都必须显式声明走 text 方言。
    """

    @staticmethod
    def get_tool_dialect(purpose: str = "agent_loop"):
        return DialectRegistry.get().get_dialect("text")


@pytest.fixture(autouse=True)
def _reset_registry():
    DialectRegistry.reset()
    yield
    DialectRegistry.reset()


class TestRegistry:
    def test_unconfigured_model_gets_default_dialect(self):
        # 未命中任何 rules 的模型走 default_dialect（native）
        dialect = DialectRegistry.get().resolve("gpt-4o")
        assert dialect.name == "native"

    def test_none_model_gets_default_dialect(self):
        assert DialectRegistry.get().resolve(None).name == "native"

    def test_deepseek_v4_routes_to_native(self):
        # DeepSeek V4 家族启用原生 function calling（native 方言）
        assert DialectRegistry.get().resolve("deepseek-v4-flash-vision-exp").name == "native"
        assert DialectRegistry.get().resolve("deepseek-v4").name == "native"

    def test_unregistered_dialect_rule_falls_back_to_default(self):
        # xxx 为占位规则（未注册）：命中规则但回退 default_dialect（native）
        assert DialectRegistry.get().resolve("XXXX").name == "native"

    def test_fallback_chain_contains_text_and_xml(self):
        # 兜底链只服务解析侧（存量历史回放 / 旧格式兼容），不随默认方言改变
        names = [d.name for d in DialectRegistry.get().fallback_chain()]
        assert names[0] == "text"
        assert "xml" in names


class TestTextDialect:
    """text 方言本体（哨兵协议）的单测——显式取 text，不依赖默认方言。"""

    def _d(self):
        return DialectRegistry.get().get_dialect("text")

    def test_render_parse_roundtrip(self):
        d = self._d()
        rendered = d.render_tool_call("search_web", {"q": "天气"})
        assert TOOL_OPEN in rendered and SENTINEL_TOOL_CLOSE in rendered
        parsed = d.parse_tool_call("好的，我来查。\n" + rendered + "\n以上。")
        assert parsed == {"tool_name": "search_web", "tool_params": {"q": "天气"}}

    def test_missing_close_sentinel_tolerated(self):
        d = self._d()
        rendered = d.render_tool_call("search_web", {"q": "天气"})
        parsed = d.parse_tool_call(rendered[: -len(SENTINEL_TOOL_CLOSE)])
        assert parsed["tool_name"] == "search_web"

    def test_no_sentinel_returns_none(self):
        d = self._d()
        assert d.parse_tool_call("纯文本，没有任何标记") is None

    def test_instruction_contains_sentinel_demo(self):
        d = self._d()
        for mode in ("first", "continue"):
            instr = d.render_instruction(mode)
            assert TOOL_OPEN in instr

    def test_spawn_example_uses_dialect(self):
        d = self._d()
        assert d.render_spawn_example().startswith(TOOL_OPEN)


class TestXMLDialectFallback:
    def test_legacy_xml_tool_call_parsed(self):
        xml_d = DialectRegistry.get().get_dialect("xml")
        legacy = '<tool_call><name>get_weather</name><params>{"city": "北京"}</params></tool_call>'
        parsed = xml_d.parse_tool_call(legacy)
        assert parsed == {"tool_name": "get_weather", "tool_params": {"city": "北京"}}


class TestStreamParserBothDialects:
    def test_sentinel_stream_events(self):
        from crescent.execution.xml_stream_parser import XMLStreamParser

        p = XMLStreamParser()
        text = (
            "前缀文字"
            + TOOL_OPEN + " search_web]]"
            + '\n{"q": "天气"}\n'
            + SENTINEL_TOOL_CLOSE
            + " 尾巴"
        )
        events = []
        for ch in text:
            events.extend(p.feed(ch))
        final = p.finish()
        if final:
            events.append(final)
        assert any(e.type == "segment_open" and e.kind == "tool_call" for e in events)
        assert any(e.type == "segment_close" and e.kind == "tool_call" for e in events)
        toks = "".join(e.content for e in events if e.type == "token")
        assert "前缀文字" in toks and "尾巴" in toks
        assert '{"q": "天气"}' in toks

    def test_xml_tool_call_stream_still_works(self):
        from crescent.execution.xml_stream_parser import XMLStreamParser

        p = XMLStreamParser()
        xtext = '<tool_call><name>x</name></tool_call>'
        events = []
        for ch in xtext:
            events.extend(p.feed(ch))
        final = p.finish()
        if final:
            events.append(final)
        assert any(e.kind == "tool_call" and e.type == "segment_open" for e in events)
        assert any(e.kind == "tool_call" and e.type == "segment_close" for e in events)

    def test_reasoning_channel_emits_thinking_segment(self):
        from crescent.execution.xml_stream_parser import XMLStreamParser

        p = XMLStreamParser()
        events = []
        for piece in ("想一", "想"):
            events.extend(p.feed(piece, kind="reasoning"))
        final = p.finish()
        if final:
            events.append(final)
        assert any(e.kind == "thinking" and e.type == "segment_open" for e in events)
        assert any(e.kind == "thinking" and e.type == "segment_close" for e in events)
        toks = "".join(e.content for e in events if e.type == "token")
        assert toks == "想一想"
        # reasoning 不进入 content 全文（full_response 必须保持纯 content）
        assert p.full_text == ""
        assert p.full_reasoning == "想一想"


class TestParseLLMResponseE2E:
    """ResponseParserMixin 端到端：哨兵主解析 + XML 兜底。"""

    def _make_parser(self):
        from crescent.execution.agent_parts.response_parser import ResponseParserMixin

        mixin = ResponseParserMixin()
        mixin._llm_engine = _TextDialectEngine()  # 哨兵文本协议 → 显式 text 方言
        return mixin

    def test_sentinel_tool_call_parsed(self):
        mixin = self._make_parser()
        resp = (
            '<summary>开始检索</summary>\n'
            + TOOL_OPEN
            + ' search_web]]\n{"q": "天气"}\n'
            + SENTINEL_TOOL_CLOSE
        )
        parsed = mixin._parse_llm_response(resp, native_reasoning="需要搜索")
        assert parsed.get("tool_name") == "search_web"
        assert parsed.get("tool_params") == {"q": "天气"}
        assert parsed.get("thinking") == "需要搜索"
        assert parsed.get("summary") == "开始检索"

    def test_legacy_xml_response_still_parsed_via_fallback(self):
        mixin = self._make_parser()
        resp = '<thinking>查天气</thinking><tool_call><name>get_weather</name><params>{"city": "北京"}</params></tool_call>'
        parsed = mixin._parse_llm_response(resp)
        assert parsed.get("tool_name") == "get_weather"
        assert parsed.get("tool_params") == {"city": "北京"}

    def test_plain_text_becomes_result(self):
        mixin = self._make_parser()
        parsed = mixin._parse_llm_response("就是普通的一句话")
        assert parsed.get("result") == "就是普通的一句话"
        assert not parsed.get("tool_name")


class TestSemanticSentinels:
    """P2：THINK / NOTE / ANSWER 哨兵的渲染与解析往返。"""

    def _d(self):
        return DialectRegistry.get().resolve(None)

    def test_result_roundtrip(self):
        d = self._d()
        assert d.parse_result(d.render_result("这是最终回复")) == {
            "text": "这是最终回复",
            "finish": None,
        }

    def test_summary_attrs_roundtrip(self):
        d = self._d()
        text = d.render_summary("关键结论", persist=True, pin_replace=2)
        assert text.startswith('[[NOTE persist="true" pin_replace="2"]]')
        assert d.parse_summary(text) == {
            "text": "关键结论",
            "persist": True,
            "pin_replace": [2],
        }

    def test_summary_batch_merge_roundtrip(self):
        """多编号 pin_replace = 批量合并（-N +1）：渲染成 "3,5" 并解析回编号列表。"""
        d = self._d()
        text = d.render_summary("合并后的结论", pin_replace=[5, 3])
        assert 'pin_replace="3,5"' in text
        assert d.parse_summary(text)["pin_replace"] == [3, 5]

    def test_summary_without_attrs(self):
        d = self._d()
        assert d.parse_summary(d.render_summary("进展更新")) == {
            "text": "进展更新",
            "persist": False,
            "pin_replace": None,
        }

    def test_missing_close_sentinel_tolerated(self):
        d = self._d()
        assert d.parse_result("[[ANSWER]]\n回复到一半") == {"text": "回复到一半", "finish": None}

    def test_missing_close_truncates_at_next_open_sentinel(self):
        """闭哨兵缺失时截断到下一个开哨兵，避免吞掉后续段。"""
        d = self._d()
        text = "[[NOTE]]\n总结内容\n[[ANSWER]]\n最终回复\n[[/ANSWER]]"
        assert d.parse_summary(text)["text"] == "总结内容"
        assert d.parse_result(text) == {"text": "最终回复", "finish": None}

    def test_malformed_close_sentinel_stripped(self):
        """真实案例：模型把闭哨兵写成单方括号 [/NOTE]，残留应被剔除。"""
        d = self._d()
        text = "[[NOTE]]已完成分析，定位准确。[/NOTE]\n[[ANSWER]]\n正文\n[[/ANSWER]]"
        info = d.parse_summary(text)
        assert info["text"] == "已完成分析，定位准确。"
        assert "[/NOTE]" not in info["text"]
        assert d.parse_result(text) == {"text": "正文", "finish": None}


class TestInstructionDialectized:
    def test_instruction_uses_sentinels_only(self):
        d = DialectRegistry.get().resolve(None)
        lt, gt = chr(60), chr(62)
        for mode in ("first", "continue"):
            instr = d.render_instruction(mode)
            assert "[[THINK]]" not in instr
            assert "[[NOTE]]" in instr
            assert "[[ANSWER finish=Y]]" in instr and "[[ANSWER finish=N]]" in instr
            assert lt + "thinking" + gt not in instr
            assert lt + "result" + gt not in instr

    def test_result_hint_uses_sentinel(self):
        d = DialectRegistry.get().resolve(None)
        hint = d.render_result_hint()
        assert "[[ANSWER finish=Y]]" in hint


class TestStreamParserSemanticSentinels:
    def test_reasoning_note_answer_events(self):
        from crescent.execution.xml_stream_parser import XMLStreamParser

        p = XMLStreamParser()
        events = list(p.feed("思考内容", kind="reasoning"))
        text = (
            '[[NOTE persist="true"]]\n进展总结\n[[/NOTE]]\n'
            "[[ANSWER]]\n最终回复\n[[/ANSWER]]"
        )
        for ch in text:
            events.extend(p.feed(ch))
        final = p.finish()
        if final:
            events.append(final)
        for kind in ("thinking", "summary", "result"):
            assert any(e.type == "segment_open" and e.kind == kind for e in events), kind
            assert any(e.type == "segment_close" and e.kind == kind for e in events), kind
        toks = "".join(e.content for e in events if e.type == "token")
        assert "思考内容" in toks and "进展总结" in toks and "最终回复" in toks
        assert "[[NOTE" not in toks  # 哨兵本体不作为内容发出
        assert p.full_text == text  # reasoning 不入 content 全文
        assert p.full_reasoning == "思考内容"

    def test_missing_close_implicit_segment_close(self):
        """段内闭哨兵缺失/畸形且后续新段开哨兵到达时，隐式闭段。"""
        from crescent.execution.xml_stream_parser import XMLStreamParser

        p = XMLStreamParser()
        # NOTE 闭哨兵写成畸形 [/NOTE]，随后 ANSWER 开哨兵到达应触发隐式闭段
        text = "[[NOTE]]\n总结文字[/NOTE]\n[[ANSWER]]\n回复文字\n[[/ANSWER]]"
        events = []
        for ch in text:
            events.extend(p.feed(ch))
        final = p.finish()
        if final:
            events.append(final)
        summary_close_idx = next(
            i
            for i, e in enumerate(events)
            if e.type == "segment_close" and e.kind == "summary"
        )
        answer_open_idx = next(
            i for i, e in enumerate(events) if e.type == "segment_open" and e.kind == "result"
        )
        assert summary_close_idx < answer_open_idx  # summary 先闭，result 后开
        # 回复内容不得被吞进 summary 段
        summary_toks = "".join(
            e.content
            for e in events[:summary_close_idx]
            if e.type == "token"
        )
        assert "回复文字" not in summary_toks
        assert "总结文字" in summary_toks


class TestParseLLMResponseSemantic:
    """P2：语义段主解析（哨兵）+ XML 兜底链。"""

    def _make_parser(self):
        from crescent.execution.agent_parts.response_parser import ResponseParserMixin

        mixin = ResponseParserMixin()
        mixin._llm_engine = _TextDialectEngine()  # 哨兵文本协议 → 显式 text 方言
        return mixin

    def test_sentinel_semantic_response(self):
        mixin = self._make_parser()
        resp = (
            '[[NOTE persist="true" pin_replace="1"]]\n核实完成\n[[/NOTE]]\n'
            "[[ANSWER]]\n已核实\n[[/ANSWER]]"
        )
        parsed = mixin._parse_llm_response(resp, native_reasoning="需要核实")
        assert parsed.get("result") == "已核实"
        assert parsed.get("thinking") == "需要核实"
        assert parsed.get("summary") == "核实完成"
        assert parsed.get("summary_persist") is True
        assert parsed.get("summary_pin_replace") == [1]

    def test_sentinel_batch_merge_parsed(self):
        """pin_replace="3,5" 解析为编号列表，供写入侧批量合并（-N +1）。"""
        mixin = self._make_parser()
        resp = (
            '[[NOTE pin_replace="3,5"]]\n两条合并成一条\n[[/NOTE]]\n'
            "[[ANSWER finish=Y]]\n已合并\n[[/ANSWER]]"
        )
        parsed = mixin._parse_llm_response(resp, native_reasoning="")
        assert parsed.get("summary") == "两条合并成一条"
        assert parsed.get("summary_pin_replace") == [3, 5]

    def test_sentinel_tool_with_semantic_sentinels(self):
        mixin = self._make_parser()
        resp = (
            "[[NOTE]]\n开始读取\n[[/NOTE]]\n"
            + TOOL_OPEN
            + ' file_read]]\n{"path": "a.py"}\n'
            + SENTINEL_TOOL_CLOSE
        )
        parsed = mixin._parse_llm_response(resp, native_reasoning="先读文件")
        assert parsed.get("tool_name") == "file_read"
        assert parsed.get("thinking") == "先读文件"
        assert parsed.get("summary") == "开始读取"
        # 本轮无 ANSWER 段：result 键存在但为空——工具轮次同样保留该键，
        # 否则 _finalize_task「扫全量取最后一条 finish=Y」会漏掉这些轮次
        assert parsed.get("result") == ""
        assert parsed.get("result_finish") is None

    def test_legacy_xml_semantic_fallback(self):
        mixin = self._make_parser()
        lt, gt = chr(60), chr(62)
        resp = (
            lt + "thinking" + gt + "旧格式思考" + lt + "/thinking" + gt
            + lt + "summary" + gt + "旧格式总结" + lt + "/summary" + gt
            + lt + "result" + gt + "旧格式回复" + lt + "/result" + gt
        )
        parsed = mixin._parse_llm_response(resp)
        assert parsed.get("result") == "旧格式回复"
        # thinking 不再从 content 标签（含旧 XML）解析
        assert parsed.get("thinking") == ""
        assert parsed.get("summary") == "旧格式总结"
