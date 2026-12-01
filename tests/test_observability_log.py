"""tests/test_observability_log.py — 验证三类观测日志的开关/落盘/全量/配对。

不依赖真实 LLM/工具，仅校验 `crescent.core.observability_log` 的行为：
- 关闭状态下 emit 为 no-op，不产生日志文件；
- 开启状态下请求/响应/工具调用分别落对应文件；
- request_id 配对请求与响应；task/session/loop 来自 CallContext；
- 三类日志**恒全量**：一次调用一行、内容不截断、无 full 开关（docs/审查与方案/记忆类型定义与生命周期改造方案.md）；
- 调用上下文缺失时各字段显示 `-`；
- 四类日志均为午夜轮转 + 保留 backupCount 天。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from crescent.core import observability_log as obs
from crescent.utils.request_context import clear_call_context, get_call_context, set_call_context


@pytest.fixture
def log_dir(tmp_path: Path) -> Path:
    """每个用例独立的日志目录；结束后全部关闭以卸载 Handler，避免跨用例串扰。"""
    d = tmp_path / "logs"
    d.mkdir(parents=True, exist_ok=True)
    yield d
    # 全部关闭 → 卸载所有 Handler（setup_observability 幂等 detach）
    obs.setup_observability({"observability": {}}, log_dir=d)
    clear_call_context()


def _config(**enabled) -> dict:
    return {
        "observability": {
            "log_retention_days": 7,
            "llm_request": {"enabled": enabled.get("req", False)},
            "llm_response": {"enabled": enabled.get("resp", False)},
            "tool_call": {"enabled": enabled.get("tool", False)},
        }
    }


def _req_lines(path: Path) -> list[str]:
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if "REQ |" in ln]


def _resp_lines(path: Path) -> list[str]:
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if "RESP |" in ln]


def _tool_lines(path: Path) -> list[str]:
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if "TOOL |" in ln]


# ── 截断工具（仍被 llm_engine / tool_manager 的摘要复用） ────────────────────────
def test_truncate_middle_short_unchanged():
    assert obs.truncate_middle("hello", 100) == "hello"


def test_truncate_middle_zero_max_unchanged():
    s = "x" * 50
    assert obs.truncate_middle(s, 0) == s


def test_truncate_middle_long():
    s = "A" * 1000
    out = obs.truncate_middle(s, 100, head_ratio=0.6)
    # max_chars 约束头+尾正文(60+40)，中间「略 N 字符」标注不计入
    assert "略 900 字符" in out
    assert out.startswith("A" * 60)
    assert out.endswith("A" * 40)


# ── 关闭状态 no-op ──────────────────────────────────────────────────────────────
def test_disabled_no_files(log_dir: Path):
    obs.setup_observability(_config(), log_dir=log_dir)
    obs.log_llm_request(
        request_id="r1", purpose="chat", provider="p", model="m",
        n_messages=1, tool_count=0, body="{}", stream=False, structured=False,
    )
    obs.log_tool_call(
        trace_id="t", tool_name="x", task_id="k", session_id="s",
        params={}, result="r", success=True, execution_time_ms=1,
    )
    assert not (log_dir / "llm_request.log").exists()
    assert not (log_dir / "tool_call.log").exists()


# ── 开启状态落盘 + 配对 ─────────────────────────────────────────────────────────
def test_llm_request_response_pairing(log_dir: Path):
    obs.setup_observability(_config(req=True, resp=True), log_dir=log_dir)
    set_call_context(task_id="t1", session_id="s1", loop_index=2, parent_task_id="p0")
    try:
        rid = "abc123"
        obs.log_llm_request(
            request_id=rid, purpose="agent_loop", provider="p", model="m",
            n_messages=2, tool_count=1, body='{"messages":[]}',
            stream=True, structured=True, ctx=get_call_context(),
        )
        obs.log_llm_response(
            request_id=rid, purpose="agent_loop", provider="p", model="m",
            finish_reason="stop",
            usage={
                "prompt_tokens": 1, "completion_tokens": 2,
                "total_tokens": 3, "cache_hit_tokens": 0,
            },
            ttft_ms=10, total_ms=100, text="ok", tool_calls=None, success=True,
            ctx=get_call_context(),
        )
    finally:
        clear_call_context()

    req = (log_dir / "llm_request.log").read_text(encoding="utf-8")
    resp = (log_dir / "llm_response.log").read_text(encoding="utf-8")
    assert rid in req and rid in resp
    # 请求行带 task/session/loop/parent 四键，响应行带 task/session/loop
    assert "task=t1" in req and "session=s1" in req and "loop=2" in req and "parent=p0" in req
    assert "task=t1" in resp and "session=s1" in resp and "loop=2" in resp


def test_context_missing_shows_dash(log_dir: Path):
    """未设置 CallContext（脱离 AgentLoop 的调用）时四键显示 `-`，不报错。"""
    obs.setup_observability(_config(req=True), log_dir=log_dir)
    clear_call_context()
    obs.log_llm_request(
        request_id="r-noc", purpose="embed", provider="p", model="m",
        n_messages=1, tool_count=0, body="{}", stream=False, structured=False,
    )
    line = _req_lines(log_dir / "llm_request.log")[0]
    assert "task=- | session=- | loop=- | parent=-" in line


# ── 恒全量（无 full 开关、不截断） ──────────────────────────────────────────────
def test_request_body_always_full(log_dir: Path):
    """body 原样落盘：一次调用一行，长内容不截断（无 full 开关）。"""
    obs.setup_observability(_config(req=True), log_dir=log_dir)
    body = json.dumps(
        {"messages": [{"role": "user", "content": "长" * 5000}]}, ensure_ascii=False
    )
    obs.log_llm_request(
        request_id="r-full", purpose="agent_loop", provider="p", model="m",
        n_messages=1, tool_count=0, body=body, stream=True, structured=True,
    )
    content = (log_dir / "llm_request.log").read_text(encoding="utf-8")
    lines = _req_lines(log_dir / "llm_request.log")
    assert len(lines) == 1, "一次调用只应写一行（不再有额外的 FULL 行）"
    assert body in content, "完整请求体应原样落盘"
    assert "略 " not in content, "全量日志不应出现截断标注"


def test_response_full_text_and_tool_calls(log_dir: Path):
    """响应正文与结构化工具调用全量落盘；换行被 JSON 转义，不破单行约定。"""
    obs.setup_observability(_config(resp=True), log_dir=log_dir)
    text = "第一行\n第二行" * 200
    tool_calls = [
        {"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}
    ]
    obs.log_llm_response(
        request_id="r-resp", purpose="agent_loop", provider="p", model="m",
        finish_reason="tool_calls", usage={"total_tokens": 9},
        ttft_ms=5, total_ms=50, text=text, tool_calls=tool_calls, success=True,
    )
    lines = _resp_lines(log_dir / "llm_response.log")
    assert len(lines) == 1
    assert '"第一行\\n第二行' in lines[0], "换行应转义为 \\n 字面量，保持一条日志一行"
    assert '"name": "web_search"' in lines[0], "结构化工具调用应完整落盘"


def test_tool_call_full_params_and_result(log_dir: Path):
    """工具入参/结果全量落盘，长结果不截断，并带 loop。"""
    obs.setup_observability(_config(tool=True), log_dir=log_dir)
    big = "x" * 3000
    obs.log_tool_call(
        trace_id="t1", tool_name="file_read", task_id="task1", session_id="s1",
        params={"path": "/tmp/a", "start_line": 0}, result=big,
        success=True, execution_time_ms=5, loop_index=3,
    )
    content = (log_dir / "tool_call.log").read_text(encoding="utf-8")
    assert big in content, "结果应全量落盘（不再截断 500 字符）"
    assert '"path": "/tmp/a"' in content
    assert "loop=3" in content


def test_tool_call_error_log(log_dir: Path):
    obs.setup_observability(_config(tool=True), log_dir=log_dir)
    obs.log_tool_call(
        trace_id="t2", tool_name="boom", task_id="task2", session_id="s2",
        params={"k": "v"}, result="", success=False,
        execution_time_ms=3, error="kaboom",
    )
    line = _tool_lines(log_dir / "tool_call.log")[0]
    assert "boom" in line and "ok=False" in line and "kaboom" in line
    # 未设置上下文时 loop 显示 `-`
    assert "loop=-" in line


# ── 轮转配置 ──────────────────────────────────────────────────────────────────
def test_rotating_handler_config(log_dir: Path):
    obs.setup_observability(_config(req=True), log_dir=log_dir)
    from logging.handlers import TimedRotatingFileHandler

    handlers = [h for h in obs._LLM_REQ.handlers if isinstance(h, TimedRotatingFileHandler)]
    assert handlers, "应挂 TimedRotatingFileHandler"
    assert handlers[0].backupCount == 7
    assert handlers[0].when == "MIDNIGHT"


def test_retention_days_from_config(log_dir: Path):
    cfg = _config(req=True)
    cfg["observability"]["log_retention_days"] = 3
    obs.setup_observability(cfg, log_dir=log_dir)
    from logging.handlers import TimedRotatingFileHandler

    handlers = [h for h in obs._LLM_REQ.handlers if isinstance(h, TimedRotatingFileHandler)]
    assert handlers[0].backupCount == 3


def test_idempotent_reconfigure_detaches(log_dir: Path):
    """重复 setup 不应叠加 Handler（幂等 detach）。"""
    obs.setup_observability(_config(req=True), log_dir=log_dir)
    obs.setup_observability(_config(req=True), log_dir=log_dir)
    from logging.handlers import TimedRotatingFileHandler

    handlers = [h for h in obs._LLM_REQ.handlers if isinstance(h, TimedRotatingFileHandler)]
    assert len(handlers) == 1
