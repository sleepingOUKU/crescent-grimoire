"""多流观测日志 — 系统运行 / LLM请求 / LLM响应 / 工具调用 四类独立日志。

设计目标（docs/日志拆分与多流观测方案.md、docs/25_观测日志全量落盘与调用上下文串联方案.md）：

- **系统运行日志**（``logs/crescent.log``）承担**摘要**：由 ``main._setup_logging`` 配置，
  长文本经 ``TruncatingFormatter`` 兜底截断。LLM/工具的摘要行由调用方用
  ``logger.info`` 打印，内容按 ``truncate_middle`` 截断（保留头+尾），并带
  ``req=`` / ``task=`` / ``session=`` / ``loop=`` 便于跳转到本模块的全量日志。
  前端实时日志与导出接口只监听 ``crescent.log``，本模块不改动前端。

- **LLM 请求 / LLM 响应 / 工具调用**（``llm_request.log`` / ``llm_response.log`` /
  ``tool_call.log``）承担**全量**：三个独立命名 logger，各自挂一个
  ``TimedRotatingFileHandler``（午夜轮转、``backupCount=保留天数``），受
  ``observability.<cat>.enabled`` 配置控制；关闭时不挂 Handler，emit 直接 no-op。
  全部按天轮转、仅保留 ``log_retention_days``（默认 7）天。

  **本模块不做任何截断**：这三类日志存在的唯一目的就是查看全量数据，
  "要不要这类日志"由 ``enabled`` 控制，"多详细"恒为全量，没有 full 开关。
  需要摘要请看 ``crescent.log``。

配对与串联：LLM 引擎在每次调用入口生成 per-call ``request_id``，请求日志与响应日志
都带同一 ``request_id``；``task`` / ``session`` / ``loop`` 来自
``utils.request_context.CallContext``，与 ``tool_call.log``、``crescent.log`` 共用同一组键，
可双向定位「哪一次循环的哪一个会话」。

日志目录：默认项目根 ``logs/``，可用环境变量 ``CRESCENT_LOG_DIR`` 覆盖（与 ``CRESCENT_DATA_DIR``
同思路，便于测试隔离）。
"""

from __future__ import annotations

import json
import logging
import os
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any

from crescent.utils.request_context import CallContext

# ── 三个独立 logger（不向 root propagate，各自独占 Handler） ──────────────────────
_LLM_REQ = logging.getLogger("crescent.obs.llm_request")
_LLM_RESP = logging.getLogger("crescent.obs.llm_response")
_TOOL = logging.getLogger("crescent.obs.tool_call")
for _l in (_LLM_REQ, _LLM_RESP, _TOOL):
    _l.propagate = False
    _l.setLevel(logging.INFO)

# 启用开关（setup_observability 写入；emit 前先查，避免无谓拼字符串）
_LLM_REQ_ENABLED = False
_LLM_RESP_ENABLED = False
_TOOL_ENABLED = False

_RETENTION_DAYS = 7
_LOG_DIR = Path("logs")

_TAG = {"req": "REQ", "resp": "RESP", "tool": "TOOL"}

# 三类详情日志的统一行格式：时间戳 + 级别 + 业务字段（业务字段由 emit 函数拼装）
_DETAIL_FMT = logging.Formatter(
    "%(asctime)s.%(msecs)03d | %(levelname)-5s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)


def _resolve_log_dir() -> Path:
    """日志目录：``CRESCENT_LOG_DIR`` 优先，否则项目根 ``logs/``。

    本模块位于 ``src/crescent/core/``，项目根需向上 4 级。
    """
    env = os.environ.get("CRESCENT_LOG_DIR", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parent.parent.parent.parent / "logs"


def truncate_middle(text: str, max_chars: int, head_ratio: float = 0.6) -> str:
    """把超长文本截断为「头部 head_ratio + 尾部」并标注略去字符数。

    ``max_chars<=0`` 或文本不超长时原样返回。用于系统日志/详情日志里的大段内容预览。
    """
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head = max(1, int(max_chars * head_ratio))
    tail = max(1, max_chars - head)
    omitted = len(text) - max_chars
    return text[:head] + f" …[略 {omitted} 字符]… " + text[-tail:]


class TruncatingFormatter(logging.Formatter):
    """系统日志 Formatter：单条消息超过 ``max_chars`` 时截断为头+尾。

    仅作用于系统日志 FileHandler；控制台是否截断由调用方决定。
    """

    def __init__(self, fmt: str, datefmt: str | None = None, max_chars: int = 2000) -> None:
        super().__init__(fmt, datefmt)
        self.max_chars = max_chars

    def format(self, record: logging.LogRecord) -> str:
        s = super().format(record)
        if self.max_chars and len(s) > self.max_chars:
            omitted = len(s) - self.max_chars
            head = max(1, int(self.max_chars * 0.6))
            tail = max(1, self.max_chars - head)
            s = s[:head] + f" …[略 {omitted} 字符]… " + s[-tail:]
        return s


def setup_observability(config: dict[str, Any] | None, log_dir: str | Path | None = None) -> None:
    """按 ``observability`` 配置段为三类详情日志挂/卸 TimedRotatingFileHandler。

    幂等：重复调用会先清掉本模块挂的旧 Handler 再重挂，便于热重载/测试。
    关闭的类别不挂 Handler，对应 emit 直接 no-op。

    注意：只读 ``enabled``，**不读**任何"全量/摘要"开关——三类详情日志恒全量。

    Args:
        config: 完整配置 dict（取 ``observability`` 子段）；缺失时用默认。
        log_dir: 日志目录；为 None 时按 ``CRESCENT_LOG_DIR``/项目根解析。
    """
    global _RETENTION_DAYS, _LOG_DIR, _LLM_REQ_ENABLED, _LLM_RESP_ENABLED, _TOOL_ENABLED

    obs = (config or {}).get("observability", {}) or {}
    _LOG_DIR = Path(log_dir) if log_dir is not None else _resolve_log_dir()
    _RETENTION_DAYS = int(obs.get("log_retention_days", 7))

    req_cfg = obs.get("llm_request", {}) or {}
    resp_cfg = obs.get("llm_response", {}) or {}
    tool_cfg = obs.get("tool_call", {}) or {}

    _LLM_REQ_ENABLED = bool(req_cfg.get("enabled", False))
    _LLM_RESP_ENABLED = bool(resp_cfg.get("enabled", False))
    _TOOL_ENABLED = bool(tool_cfg.get("enabled", False))

    _attach(_LLM_REQ, _LLM_REQ_ENABLED, "llm_request.log")
    _attach(_LLM_RESP, _LLM_RESP_ENABLED, "llm_response.log")
    _attach(_TOOL, _TOOL_ENABLED, "tool_call.log")


def _attach(logger: logging.Logger, enabled: bool, filename: str) -> None:
    """为 logger 挂/卸按天轮转 Handler（幂等）。"""
    for h in list(logger.handlers):
        if isinstance(h, TimedRotatingFileHandler):
            logger.removeHandler(h)
    if not enabled:
        return
    path = _LOG_DIR / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    # delay=True：首条写入才真正建文件，避免关闭状态下产生空文件
    handler = TimedRotatingFileHandler(
        str(path),
        when="midnight",
        backupCount=_RETENTION_DAYS,
        encoding="utf-8",
        delay=True,
    )
    handler.setFormatter(_DETAIL_FMT)
    logger.addHandler(handler)


# ── 启用开关访问器（供 LLM 引擎/工具管理器在拼装前早退，省去无谓开销） ──────────
def llm_request_enabled() -> bool:
    return _LLM_REQ_ENABLED


def llm_response_enabled() -> bool:
    return _LLM_RESP_ENABLED


def tool_call_enabled() -> bool:
    return _TOOL_ENABLED


# ── emit 函数（恒全量：不截断、无 full 开关） ────────────────────────────────────
def _ctx_fields(ctx: CallContext | None) -> tuple[str, str, str, str]:
    """取上下文四字段的日志值（task / session / loop / parent），缺失为 ``-``。"""
    c = ctx or CallContext()
    return c.task, c.session, c.loop, c.parent


def _json(value: Any) -> str:
    """统一 JSON 序列化（单行、不转义非 ASCII），保证「一条日志 = 一行」。"""
    return json.dumps(value, ensure_ascii=False, default=str)


def log_llm_request(
    *,
    request_id: str,
    purpose: str,
    provider: str,
    model: str,
    n_messages: int,
    tool_count: int,
    stream: bool,
    structured: bool,
    body: str,
    ctx: CallContext | None = None,
) -> None:
    """记录一次 LLM 请求的**全量**内容（与响应通过 ``request_id`` 配对）。

    Args:
        body: ``build_request_body`` 产出的完整 messages+tools JSON，**原样落盘不截断**。
        ctx: 调用上下文（task/session/loop/parent），缺失时各字段显示 ``-``。

    摘要请看 ``crescent.log`` 的 ``[LLM] →`` 行（由 LLMEngine 打印）。
    """
    if not _LLM_REQ_ENABLED:
        return
    task, session, loop, parent = _ctx_fields(ctx)
    line = (
        f"{_TAG['req']} | req={request_id} | task={task} | session={session} | "
        f"loop={loop} | parent={parent} | purpose={purpose} | provider={provider} | "
        f"model={model} | n={n_messages} | tools={tool_count} | stream={stream} | "
        f"structured={structured} | body={body}"
    )
    _LLM_REQ.info(line)


def log_llm_response(
    *,
    request_id: str,
    purpose: str,
    provider: str,
    model: str,
    finish_reason: str | None,
    usage: dict[str, Any] | None,
    ttft_ms: float,
    total_ms: float,
    text: str,
    tool_calls: list[Any] | None,
    success: bool,
    ctx: CallContext | None = None,
) -> None:
    """记录一次 LLM 响应的**全量**内容（``request_id`` 与请求日志对应）。

    Args:
        text: 完整响应正文，**不截断**。
        tool_calls: 完整结构化工具调用列表（native 方言路径），JSON 落盘。
        ctx: 调用上下文（task/session/loop），缺失时显示 ``-``。
    """
    if not _LLM_RESP_ENABLED:
        return
    u = usage or {}
    usage_str = (
        f"p={u.get('prompt_tokens', 0)}/c={u.get('completion_tokens', 0)}/"
        f"t={u.get('total_tokens', 0)}/cache={u.get('cache_hit_tokens', 0)}"
    )
    task, session, loop, _parent = _ctx_fields(ctx)
    line = (
        f"{_TAG['resp']} | req={request_id} | task={task} | session={session} | "
        f"loop={loop} | purpose={purpose} | provider={provider} | "
        f"model={model} | finish={finish_reason} | ok={success} | {usage_str} | "
        f"ttft={ttft_ms:.0f}ms total={total_ms:.0f}ms | text={_json(text)} | "
        f"tool_calls={_json(tool_calls or [])}"
    )
    _LLM_RESP.info(line)


def log_tool_call(
    *,
    trace_id: str,
    tool_name: str,
    task_id: str,
    session_id: str,
    params: Any,
    result: str,
    success: bool,
    execution_time_ms: int,
    loop_index: int = -1,
    error: str | None = None,
) -> None:
    """记录一次工具调用的**全量**入参与结果（受 ``tool_call.enabled`` 控制）。

    Args:
        task_id / session_id: 由调用方**显式传入**（比从上下文读取可靠）。
        loop_index: 所属 AgentLoop 轮次；取不到时为 -1，日志显示 ``-``。
        params / result: 完整入参与完整结果，JSON 落盘不截断。
    """
    if not _TOOL_ENABLED:
        return
    loop = str(loop_index) if loop_index >= 0 else "-"
    line = (
        f"{_TAG['tool']} | trace={trace_id} | task={task_id or '-'} | "
        f"session={session_id or '-'} | loop={loop} | tool={tool_name} | "
        f"ok={success} | {execution_time_ms}ms | "
        f"params={_json(params)} | result={_json(result)}"
    )
    if error:
        line += f" | error={error}"
    _TOOL.info(line)


def _message_to_dict(msg: Any) -> dict[str, Any]:
    """ChatMessage → OpenAI 兼容 dict（与 Provider 构建的消息同形，供请求体落盘使用）。"""
    d: dict[str, Any] = {"role": msg.role, "content": msg.content}
    name = getattr(msg, "name", None)
    if name is not None:
        d["name"] = name
    tc_id = getattr(msg, "tool_call_id", None)
    if tc_id is not None:
        d["tool_call_id"] = tc_id
    tcs = getattr(msg, "tool_calls", None)
    if tcs:
        d["tool_calls"] = tcs
    return d


def build_request_body(messages: list[Any], tools: list[dict] | None) -> str:
    """构造完整请求体 JSON（``llm_request.log`` 的 ``body=`` 字段，恒全量）。

    记录字节级 messages+tools，用于核对 native tools 稳定排序、动态层逐轮变化
    以及 KV-cache 字节级 diff。
    """
    payload: dict[str, Any] = {"messages": [_message_to_dict(m) for m in messages]}
    if tools:
        payload["tools"] = tools
    return _json(payload)
