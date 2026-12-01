"""LLM 请求 dump 的行渲染测试。

背景：native 方言的 assistant 消息 content 常为空、工具调用在结构化
`tool_calls` 字段里。dump 若只打印 content，日志里就会出现「len=0 的空
assistant」和「看不到参数」两类困惑（2026-09-18 排查 b49e4623 时踩到）。
"""

from __future__ import annotations

from crescent.core.llm_engine import _format_message_for_log, _format_tool_call_for_log
from crescent.models.context import ChatMessage


def _call(name: str, arguments: str) -> dict:
    return {
        "id": f"c-{name}",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def test_assistant_carrier_renders_tool_calls() -> None:
    """空 content 的工具调用载体：行尾渲染 tool_calls，不再是"空消息"。"""
    msg = ChatMessage(role="assistant", content="")
    msg.tool_calls = [
        _call("command_executor", '{"command": "git log --oneline -5"}'),
        _call("read_blob", '{"ref_id": "abc123"}'),
    ]

    line = _format_message_for_log(19, msg)

    assert line.startswith("[msg19 assistant len=0 tool_calls=[")
    assert 'command_executor({"command": "git log --oneline -5"})' in line
    assert 'read_blob({"ref_id": "abc123"})' in line


def test_long_arguments_truncated() -> None:
    """单条调用的参数截断到 200 字符，避免日志被大参数打爆。"""
    msg = ChatMessage(role="assistant", content="")
    msg.tool_calls = [_call("file_write", "y" * 5000)]

    line = _format_message_for_log(3, msg)

    assert "file_write(" in line
    assert "y" * 200 not in line
    assert "…" in line


def test_plain_messages_unchanged() -> None:
    """无 tool_calls 的消息不渲染 tool_calls 段，行格式为 `[msgN role len=N '预览']`。

    行格式由「优化日志打印」提交统一为方括号形态（原 `msg[N] role=..., len=...`
    形态已废弃，`docs/实现细节/工具调用裁剪机制详解.md` 的示例同步更新）。
    """
    think_msg = ChatMessage(role="assistant", content="[[THINK]]x[[/THINK]]")
    assert _format_message_for_log(21, think_msg) == (
        "[msg21 assistant len=20 '[[THINK]]x[[/THINK]]']"
    )
    assert _format_message_for_log(0, ChatMessage(role="user", content="a\nb")) == (
        "[msg0 user len=3 'a b']"
    )


def test_provider_object_shape_supported() -> None:
    """provider 返回的对象形态（.function.name/.arguments）也能渲染。"""

    class _Fn:
        name = "web_search"
        arguments = '{"query": "x"}'

    class _Call:
        function = _Fn()

    assert _format_tool_call_for_log(_Call()) == 'web_search({"query": "x"})'
    # 缺字段时不抛异常（名字未知、无参数）
    assert _format_tool_call_for_log(object()) == "?()"
