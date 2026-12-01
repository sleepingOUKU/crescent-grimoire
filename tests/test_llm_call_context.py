"""tests/test_llm_call_context.py — 验证调用上下文串联与 crescent.log 摘要（docs/审查与方案/记忆类型定义与生命周期改造方案.md）。

覆盖三件事：
1. `utils.request_context.CallContext` 的 set/get/clear 与 asyncio 隔离；
2. LLMEngine 的**摘要行**（进 crescent.log，INFO、内容截断、带 req/task/session/loop），
   且摘要**不受** `observability.*.enabled` 影响；
3. 流式路径按 index 聚合 `tool_call_delta` 并全量落 `llm_response.log`。
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest

from crescent.core import observability_log as obs
from crescent.core.llm_engine import LLMEngine, StreamDelta
from crescent.models.context import ChatMessage
from crescent.utils.request_context import (
    clear_call_context,
    get_call_context,
    set_call_context,
)

_ENGINE_LOGGER = "crescent.core.llm_engine"


class _FakeConfig:
    """替身配置：只实现 LLMEngine.__init__ 需要的 get。"""

    def get(self, _key: str, default=None):
        return default


class _FakeProvider:
    """替身 provider：只提供 _wrap_stream 需要的两个接口。"""

    _last_usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}

    def get_model_name(self) -> str:
        return "fake-model"


@pytest.fixture
def log_dir(tmp_path: Path) -> Path:
    d = tmp_path / "logs"
    d.mkdir(parents=True, exist_ok=True)
    yield d
    obs.setup_observability({"observability": {}}, log_dir=d)
    clear_call_context()


def _summary_lines(caplog, marker: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if marker in r.getMessage()]


# ── 1. CallContext ────────────────────────────────────────────────────────────
def test_call_context_default_placeholders():
    clear_call_context()
    ctx = get_call_context()
    assert (ctx.task, ctx.session, ctx.loop, ctx.parent) == ("-", "-", "-", "-")


def test_call_context_set_get_clear():
    set_call_context(task_id="t1", session_id="s1", loop_index=3, parent_task_id="p1")
    ctx = get_call_context()
    assert (ctx.task, ctx.session, ctx.loop, ctx.parent) == ("t1", "s1", "3", "p1")
    clear_call_context()
    assert get_call_context().task == "-"


def test_call_context_overwrite_not_append():
    """覆盖式写入：同 task 内串行多轮不会残留上一轮的值。"""
    set_call_context(task_id="t1", session_id="s1", loop_index=0)
    set_call_context(task_id="t2", session_id="s1", loop_index=1)
    ctx = get_call_context()
    assert ctx.task == "t2" and ctx.loop == "1"
    clear_call_context()


@pytest.mark.asyncio
async def test_call_context_isolated_between_tasks():
    """子 asyncio task 覆盖上下文不影响已分开执行的父/兄弟 task。"""
    set_call_context(task_id="parent", session_id="s", loop_index=0)

    async def child(name: str) -> str:
        set_call_context(task_id=name, session_id="s", loop_index=1)
        await asyncio.sleep(0)
        return get_call_context().task

    got = await asyncio.gather(child("a"), child("b"))
    assert got == ["a", "b"]
    assert get_call_context().task == "parent", "子任务写入不应回灌父上下文"
    clear_call_context()


# ── 2. crescent.log 摘要行 ─────────────────────────────────────────────────────
def test_chat_request_summary_has_req_and_ctx(caplog):
    engine = LLMEngine(_FakeConfig())
    set_call_context(task_id="t1", session_id="s1", loop_index=2)
    try:
        messages = [ChatMessage(role="user", content="你好" * 300)]
        with caplog.at_level(logging.INFO, logger=_ENGINE_LOGGER):
            engine._log_chat_request(
                "abc123", "agent_loop", "prov", "mdl", messages, None, True, False
            )
    finally:
        clear_call_context()

    line = _summary_lines(caplog, "[LLM] →")[0]
    assert "req=abc123" in line
    assert "task=t1" in line and "session=s1" in line and "loop=2" in line
    assert "messages=1" in line and "stream=True" in line
    assert "msg=[msg0 user len=600" in line
    assert "略 " in line, "长消息内容应按 truncate_middle 截断并留省略标注"
    assert len(line) <= 1600, "摘要行应控制在整串兜底长度内"


def test_chat_request_summary_keeps_only_head_and_tail_messages(caplog):
    """消息条数过多时只打头 3 + 尾 5，中间标注略去条数，且下标用原始序号。"""
    engine = LLMEngine(_FakeConfig())
    messages = [ChatMessage(role="user", content=f"m{i}") for i in range(20)]
    with caplog.at_level(logging.INFO, logger=_ENGINE_LOGGER):
        engine._log_chat_request(
            "rid20", "agent_loop", "prov", "mdl", messages, None, True, False
        )
    line = _summary_lines(caplog, "[LLM] →")[0]
    assert "messages=20" in line
    assert "[略 12 条消息]" in line, "20 条应略去中间 12 条（3 头 + 5 尾）"
    assert "msg0 user" in line and "msg2 user" in line, "头部 3 条应保留"
    assert "msg3 user" not in line, "中间消息应被略去"
    assert "msg15 user" in line and "msg19 user" in line, "尾部 5 条应保留且用原始序号"


def test_format_messages_for_log_boundary():
    """恰好等于 head+tail 时不略；多一条才略，略去数为 1。"""
    from crescent.core.llm_engine import (
        _SUMMARY_MSG_HEAD,
        _SUMMARY_MSG_TAIL,
        _format_messages_for_log,
    )

    exact = [
        ChatMessage(role="user", content="x") for _ in range(_SUMMARY_MSG_HEAD + _SUMMARY_MSG_TAIL)
    ]
    assert "略" not in _format_messages_for_log(exact)

    exact.append(ChatMessage(role="user", content="x"))
    out = _format_messages_for_log(exact)
    assert "略 1 条消息" in out
    assert f"msg{_SUMMARY_MSG_HEAD + _SUMMARY_MSG_TAIL} user" in out


def test_chat_response_summary_truncates_and_lists_tools(caplog):
    engine = LLMEngine(_FakeConfig())
    set_call_context(task_id="t1", session_id="s1", loop_index=2)
    try:
        with caplog.at_level(logging.INFO, logger=_ENGINE_LOGGER):
            engine._emit_response_log(
                "abc123", "agent_loop", "prov", "mdl", "tool_calls",
                {"prompt_tokens": 7, "completion_tokens": 8, "total_tokens": 15,
                 "cache_hit_tokens": 3},
                12.0, 345.0,
                "长" * 5000,
                [{"id": "c1", "type": "function",
                  "function": {"name": "web_search", "arguments": '{"q": "x"}'}}],
                True,
            )
    finally:
        clear_call_context()

    line = _summary_lines(caplog, "[LLM] ←")[0]
    assert "req=abc123" in line and "loop=2" in line
    assert "tokens=7/8/15 cache=3" in line
    assert "ttft=12ms total=345ms" in line
    assert "略 " in line, "响应正文应截断"
    assert "web_search" in line, "工具调用应给出名字摘要而非空"


def test_response_summary_printed_even_when_detail_log_disabled(caplog, log_dir: Path):
    """关键验收点：关掉 llm_response 详情日志后，crescent.log 摘要仍照打。"""
    obs.setup_observability({"observability": {"llm_response": {"enabled": False}}}, log_dir=log_dir)
    engine = LLMEngine(_FakeConfig())
    with caplog.at_level(logging.INFO, logger=_ENGINE_LOGGER):
        engine._emit_response_log(
            "rid-off", "agent_loop", "prov", "mdl", "stop",
            {"total_tokens": 1}, 1.0, 2.0, "hi", None, True,
        )
    assert _summary_lines(caplog, "[LLM] ←"), "详情日志关闭时摘要仍应打印"
    assert not (log_dir / "llm_response.log").exists(), "关闭时不应产生全量日志文件"


# ── 3. 流式 tool_call 聚合 ─────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_wrap_stream_accumulates_tool_calls(log_dir: Path):
    """分片 name/arguments 按 index 聚合后全量落 llm_response.log（原先恒为空）。"""
    obs.setup_observability(
        {"observability": {"llm_response": {"enabled": True}}}, log_dir=log_dir
    )
    engine = LLMEngine(_FakeConfig())

    async def _gen():
        yield StreamDelta(text="你好")
        yield StreamDelta(tool_call_delta=[{"index": 0, "id": "c1", "name": "web_"}])
        yield StreamDelta(tool_call_delta=[{"index": 0, "name": "search", "arguments": '{"q":'}])
        yield StreamDelta(tool_call_delta=[{"index": 0, "arguments": '"x"}'}])
        yield StreamDelta(finish_reason="tool_calls")

    import time as _time

    got = []
    async for tok in engine._wrap_stream(
        _gen(), _FakeProvider(), "prov", "mdl", "agent_loop", _time.monotonic(), "rid-stream"
    ):
        got.append(tok)
    assert len(got) == 5, "包装应原样透传所有 chunk"

    text = (log_dir / "llm_response.log").read_text(encoding="utf-8")
    line = [ln for ln in text.splitlines() if "RESP |" in ln][0]
    assert "rid-stream" in line
    calls = json.loads(line.split(" | tool_calls=", 1)[1])
    assert calls[0]["id"] == "c1"
    assert calls[0]["function"]["name"] == "web_search"
    assert calls[0]["function"]["arguments"] == '{"q":"x"}', "分片应按顺序无缝拼接"
    full_text = json.loads(line.split(" | text=", 1)[1].rsplit(" | tool_calls=", 1)[0])
    assert full_text == "你好"
