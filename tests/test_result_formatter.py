"""result_formatter / token_utils 截取策略测试。

覆盖：持久化与展示分离、头尾保留式截断、写类工具参数摘要化。
"""

from __future__ import annotations

import pytest

from crescent.capability.context.token_utils import truncate_text
from crescent.capability.tool.result_formatter import (
    MAX_RESULT_CHARS,
    build_llm_feedback,
    format_params_smart,
    summarize_call_line,
)
from crescent.models.tool import ToolCallResult

# ── 1. 持久化与展示分离 ──────────────────────────────────────


class TestBuildLlmFeedback:
    def test_result_field_keeps_full_content(self):
        """result/error 字段为全量（持久化用），不受 MAX_RESULT_CHARS 限制。"""
        big = "x" * (MAX_RESULT_CHARS + 5000)
        feedback = build_llm_feedback(
            "command_executor", {"command": "ls"}, ToolCallResult(success=True, result=big)
        )
        assert feedback["result"] == big
        assert len(feedback["llm_feedback"]) <= MAX_RESULT_CHARS + 200

    def test_stop_signal_field_passed_through(self):
        """stop_signal（StopSignalCode）随 formatter 透传进执行槽位，供循环守卫消费。"""
        from crescent.models.stop_signal import StopSignalCode

        feedback = build_llm_feedback(
            "web_search",
            {"query": "q"},
            ToolCallResult(
                success=True,
                result="全部 N 条结果与之前重复，无新增有效信息。",
                stop_signal=StopSignalCode.NO_NEW_INFO,
            ),
        )
        assert feedback["stop_signal"] == StopSignalCode.NO_NEW_INFO
        assert feedback["stop_signal"] == "no_new_info"

        feedback_without = build_llm_feedback(
            "file_read", {"path": "/x"}, ToolCallResult(success=True, result="普通结果")
        )
        assert feedback_without["stop_signal"] is None

    def test_full_call_info_full_keeps_full_params_and_result(self):
        """full_call_info_full 保留完整参数与结果（持久化版）。"""
        content = "w" * 15000
        feedback = build_llm_feedback(
            "file_write",
            {"path": "/tmp/a.txt", "content": content},
            ToolCallResult(success=True, result="写入成功"),
        )
        assert content in feedback["full_call_info_full"]
        assert "/tmp/a.txt" in feedback["full_call_info_full"]

    def test_full_call_info_display_copy_truncated(self):
        """full_call_info（展示副本）仍按参数预算截断。"""
        content = "y" * 5000
        feedback = build_llm_feedback(
            "file_write",
            {"path": "/tmp/a.txt", "content": content},
            ToolCallResult(success=True, result="ok"),
        )
        assert content not in feedback["full_call_info"]

    def test_error_field_keeps_full_content(self):
        big_error = "e" * 3000
        feedback = build_llm_feedback(
            "file_read", {"path": "/x"}, ToolCallResult(success=False, error=big_error)
        )
        assert feedback["error"] == big_error


# ── 2. 头尾保留式截断 ────────────────────────────────────────


class TestTruncateTextHeadTail:
    def test_short_text_untouched(self):
        assert truncate_text("hello", 100) == "hello"

    def test_head_and_tail_preserved(self):
        """截断保留头部与尾部，中间标注省略量与总量。"""
        text = "H" * 100 + "M" * 5000 + "TAIL_HINT_续读指引"
        out = truncate_text(text, 2000)
        assert out.startswith("H" * 100)
        assert out.endswith("TAIL_HINT_续读指引")
        assert "中间已省略" in out
        assert f"原文共 {len(text)} 字符" in out

    def test_small_budget_degrades_to_head_only(self):
        """预算容不下尾部时退化为头部截断，但标注总量。"""
        text = "z" * 3000
        out = truncate_text(text, 500)
        assert out.startswith("z" * 500)
        assert "共 3000 字符" in out


# ── 3. 写类工具参数摘要化 ────────────────────────────────────


class TestPayloadParamSummary:
    def test_file_write_content_summarized(self):
        content = "a" * 5000
        out = format_params_smart("file_write", {"path": "/w/a.md", "content": content})
        assert "/w/a.md" in out
        assert "5000 字符" in out
        assert content[:200] not in out

    def test_file_edit_old_new_summarized(self):
        out = format_params_smart(
            "file_edit",
            {"path": "/w/a.md", "old_str": "o" * 300, "new_str": "n" * 400},
        )
        assert "300 字符" in out
        assert "400 字符" in out
        assert "/w/a.md" in out

    def test_short_payload_kept_verbatim(self):
        """短负载直接展示，不摘要。"""
        out = format_params_smart("file_write", {"path": "/w/a.md", "content": "hi"})
        assert '"content":"hi"' in out

    def test_non_write_tool_unchanged(self):
        """非写类工具走普通参数截断，不做摘要。"""
        out = format_params_smart("command_executor", {"command": "echo " + "a" * 5000})
        assert "已写入文件" not in out

    def test_summarize_call_line_replaces_only_first_line(self):
        call_info = (
            '[工具调用] file_write({"path":"/w/a.md","content":"' + "x" * 5000 + '"})\n'
            "[执行成功] 已写入 5000 字符"
        )
        out = summarize_call_line(
            "file_write", {"path": "/w/a.md", "content": "x" * 5000}, call_info
        )
        assert out.endswith("[执行成功] 已写入 5000 字符")
        assert "5000 字符，已写入文件" in out.split("\n")[0]

    def test_summarize_call_line_passthrough_without_call_header(self):
        assert summarize_call_line("file_write", {}, "[执行成功] ok") == "[执行成功] ok"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
