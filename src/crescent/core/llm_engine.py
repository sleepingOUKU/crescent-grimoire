"""LLM engine — 多 Provider 路由器。

LLMProvider:                  LLM 提供商抽象接口（ABC）。
BaseOpenAICompatibleProvider: OpenAI 兼容 Provider 基类（在 providers/ 子包中）。
LLMEngine:                    多 Provider 路由器，管理 Provider 池，根据 purpose 路由。

具体 Provider 实现见 core/providers/ 子包:
  - BaseOpenAICompatibleProvider → core/providers/base_openai.py
  - OpenAICompatibleProvider     → core/providers/openai_compatible_provider.py
  - SiliconFlowProvider          → core/providers/siliconflow_provider.py
  - OpenAIProvider               → core/providers/openai_provider.py
  - DeepSeekProvider             → core/providers/deepseek_provider.py
  - DashScopeProvider            → core/providers/dashscope_provider.py
  - VolcengineProvider           → core/providers/volcengine_provider.py
  - OllamaProvider               → core/providers/ollama_provider.py
"""

from __future__ import annotations

import json
import logging
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from crescent.core import observability_log
from crescent.core.parts import (
    ProviderFactoryMixin,
    ProviderRouterMixin,
    StatsAggregatorMixin,
)
from crescent.models.context import ChatMessage
from crescent.utils.request_context import get_call_context

if TYPE_CHECKING:
    from crescent.core.config_manager import ConfigManager
    from crescent.core.usage_tracker import UsageTracker

logger = logging.getLogger(__name__)

# 摘要行整串兜底长度（单条消息已在 _format_message_for_log 内截断为 120 字符）。
# 取 1500 是为了在消息条数多时仍能由本层决定截断位置（保留头+尾），
# 而不是撞到系统日志 TruncatingFormatter 的 2000 兜底。
_SUMMARY_MAX_CHARS = 1500

# 请求摘要里消息列表的「头尾保留」条数：总条数超过 head+tail 时只打头尾，
# 中间标注略去条数。头部是固定系统提示、尾部才是"当前进行到哪一步"，
# 历史工具往返全在中间——截中间信息损失最小。
_SUMMARY_MSG_HEAD = 3
_SUMMARY_MSG_TAIL = 5

# 响应摘要里正文/工具调用参数的截断长度（沿用拆分前的既有阈值）
_SUMMARY_TEXT_CHARS = 300
_SUMMARY_TOOL_ARGS_CHARS = 200


def _format_tool_call_for_log(call: object, max_args: int = 200) -> str:
    """把一条 tool_call 渲染成 `name(args)` 单行摘要（参数截断、换行压平）。

    兼容两种形态：OpenAI dict（{"function": {"name", "arguments"}}）与
    provider 返回的对象（.function.name / .arguments）。
    """
    if isinstance(call, dict):
        func = call.get("function") or {}
        name = str(func.get("name") or call.get("name") or "?")
        raw_args = func.get("arguments") or call.get("arguments") or ""
    else:
        func = getattr(call, "function", None)
        name = str(getattr(func, "name", None) or getattr(call, "name", "?"))
        raw_args = getattr(func, "arguments", "") or getattr(call, "arguments", "")
    args = " ".join(str(raw_args).split())
    if len(args) > max_args:
        args = args[: max_args - 1] + "…"
    return f"{name}({args})"


def _format_message_for_log(index: int, msg: ChatMessage) -> str:
    """单条消息的日志摘要（用于 crescent.log 的请求摘要行）。

    native 方言的 assistant 消息 content 常常为空、工具调用在结构化
    `tool_calls` 字段里——只打印 content 会让这类消息看起来是"空消息"，
    也无法从日志看出这一轮到底调了什么。因此带 tool_calls 时一并渲染。
    预览截断为头+尾（与全局日志「打印点自定长度」原则一致），避免长消息撑爆系统日志。
    """
    content_preview = observability_log.truncate_middle(msg.text_content, 120).replace("\n", " ")
    parts = [f"msg{index}", msg.role, f"len={len(msg.text_content)}"]
    if content_preview:
        parts.append(f"'{content_preview}'")
    calls = getattr(msg, "tool_calls", None) or []
    if calls:
        parts.append(f"tool_calls=[{', '.join(_format_tool_call_for_log(c) for c in calls)}]")
    return "[" + " ".join(parts) + "]"


def _summary_tool_calls(tool_calls: list[Any] | None) -> str:
    """把结构化工具调用渲染成系统日志摘要条（名字 + 截断参数），无调用时为 ``[]``。"""
    if not tool_calls:
        return "[]"
    return "[" + ", ".join(_format_tool_call_for_log(c) for c in tool_calls) + "]"


def _format_messages_for_log(
    messages: list[ChatMessage],
    head: int = _SUMMARY_MSG_HEAD,
    tail: int = _SUMMARY_MSG_TAIL,
) -> str:
    """把消息列表渲染成单行预览；条数过多时只保留头尾各若干条。

    超过 ``head + tail`` 条时，中间以 ``[略 N 条消息]`` 标注。下标用**原始
    序号**（如 ``msg12``）而非截取后的序号，便于回到上下文里定位。
    """
    n = len(messages)
    if n <= head + tail:
        return " ".join(_format_message_for_log(i, m) for i, m in enumerate(messages))
    parts = [_format_message_for_log(i, m) for i, m in enumerate(messages[:head])]
    parts.append(f"[略 {n - head - tail} 条消息]")
    base = n - tail
    parts.extend(_format_message_for_log(base + i, m) for i, m in enumerate(messages[base:]))
    return " ".join(parts)


def _accumulate_tool_call_delta(acc: dict[int, dict[str, str]], delta: dict) -> None:
    """把一个 tool_call 流式分片按 index 累积到 ``acc``（仅用于响应日志）。

    分片语义遵循 OpenAI：首块给 ``id`` / ``name``，后续块只给 ``arguments`` 增量。
    按 index 分桶累加；缺失 index 时落到当前桶数对应的下一位。
    """
    idx = delta.get("index")
    idx = int(idx) if isinstance(idx, int) else len(acc)
    slot = acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
    if delta.get("id"):
        slot["id"] = str(delta["id"])
    if delta.get("name"):
        slot["name"] += str(delta["name"])
    if delta.get("arguments"):
        slot["arguments"] += str(delta["arguments"])


def _finalize_tool_calls(acc: dict[int, dict[str, str]]) -> list[dict[str, Any]] | None:
    """把累积的 tool_call 分片整理为 OpenAI 兼容列表；无调用时返回 None。"""
    if not acc:
        return None
    return [
        {
            "id": slot["id"],
            "type": "function",
            "function": {"name": slot["name"], "arguments": slot["arguments"]},
        }
        for _, slot in sorted(acc.items())
    ]


# ── 用途标识常量 ──
PURPOSE_AGENT_LOOP = "agent_loop"
PURPOSE_INTENT = "intent"
PURPOSE_COMPRESSION = "compression"
PURPOSE_MEMORY = "memory"
PURPOSE_CLASSIFY = "classify"
# 前端「AI 生成」类单次调用（人设 / 技能 / 日程草稿），三者共用一条路由
PURPOSE_GENERATION = "generation"
PURPOSE_EMBEDDING = "embedding"
PURPOSE_RERANK = "rerank"

# 配置页合并展示的用途：key 跟随主用途的降级链（底层仍是独立键）。
# compression 的调用发生在 agent_loop 的上下文里，两者模型不一致时（尤其模型窗口不同）
# 折叠后的上下文可能超出 agent_loop 模型的窗口，因此强制同模型、配置页只出一个框。
ROUTING_PURPOSE_MIRRORS = {PURPOSE_COMPRESSION: PURPOSE_AGENT_LOOP}


@dataclass
class ChatResult:
    """统一 LLM 聊天返回契约（原生工具调用方言）。

    - `text`: 助手回复文本（content 文本，含 XML 语义标签原文）。
    - `tool_calls`: 结构化工具调用（OpenAI 格式 [{id, type, function:{name,
      arguments}}]），普通工具调用从这里读取。
    - `reasoning_content`: 推理内容（若 provider 返回，如 DeepSeek reasoner）。
    - `usage`: token 用量（prompt/completion/total/cache_*）。
    - `finish_reason`: "tool_calls" / "stop" 等。

    **delegations 不在本契约内**——它由 content 内流式标签解析产出，
    属解析汇合点的 `parsed` 字段（见设计大纲 §4.2 / §4.3.1 / §4.4）。
    `LLMEngine.chat()`、Provider 抽象、降级链均不得把 ChatResult 强制转换为字符串。
    """

    text: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    reasoning_content: str = ""
    usage: dict = field(default_factory=dict)
    finish_reason: str | None = None

    @property
    def is_tool_call(self) -> bool:
        return bool(self.tool_calls)


@dataclass
class StreamDelta:
    """流式调用的事件化返回单元。

    Provider 把结构化事件（tool_call 分片 / finish_reason / usage）显式编码为
    StreamDelta 字段，不编码成特殊字符串——避免结构化数据被 Engine/插件误当作文本。

    - `text`: content 文本增量。
    - `tool_call_delta`: 本 chunk 的工具调用增量列表，每项为
      {index, id?, name?, arguments?}（按 index 分桶由 Aggregator 聚合）。
    - `reasoning_content`: 推理内容增量。
    - `finish_reason`: 通常仅在末尾 chunk 携带（"tool_calls" / "stop"）。
    - `usage`: 通常仅在末尾 usage chunk 携带（stream_options.include_usage）。
    """

    text: str = ""
    tool_call_delta: list[dict] | None = None
    reasoning_content: str = ""
    finish_reason: str | None = None
    usage: dict | None = None


class LLMProvider(ABC):
    """LLM 提供商抽象接口。

    所有提供者兼容 OpenAI Chat Completion 格式。
    具体实现见 core/providers/ 子包。
    """

    @abstractmethod
    async def chat(
        self,
        messages: list[ChatMessage],
        tools: list[dict] | None = None,
        stream: bool = False,
        structured: bool = False,
        **kwargs: Any,
    ) -> AsyncGenerator[StreamDelta | str, None] | str | ChatResult:
        """调用 LLM，支持流式和非流式。

        structured=True 时：
            - 流式返回 `AsyncGenerator[StreamDelta, None]`
            - 非流式返回 `ChatResult`
        非流式返回普通 `str`，流式返回 `AsyncGenerator[str, None]`（向后兼容）。
        """
        ...

    @abstractmethod
    async def classify(self, prompt: str) -> dict:
        """单次分类调用，返回 JSON dict。"""
        ...

    @abstractmethod
    def is_available(self) -> bool:
        """健康检查。"""
        ...

    @abstractmethod
    def get_model_name(self) -> str:
        """返回模型标识。"""
        ...

    def supports_content_type(self, content_type: str) -> bool:
        """检查 Provider 是否支持特定内容类型。默认仅 text。"""
        return content_type == "text"

    def supports_multimodal(self) -> bool:
        """检查 Provider 是否支持多模态输入。"""
        return False

    # -- 知识库 RAG 扩展接口（非 abstract，避免现有 provider 被迫实现） --

    async def embed(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        """批量文本向量化。默认不支持，子类按需覆写。"""
        raise NotImplementedError(f"{type(self).__name__} 不支持 embedding")

    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int | None = None,
        **kwargs: Any,
    ) -> list[tuple[int, float]]:
        """重排序，返回 [(原始下标, 相关性分数)]，按分数降序。默认不支持。"""
        raise NotImplementedError(f"{type(self).__name__} 不支持 rerank")

    def supports_embedding(self) -> bool:
        """是否支持向量嵌入。"""
        return False

    def supports_rerank(self) -> bool:
        """是否支持重排序。"""
        return False


# ── ProviderStats: 单 Provider 调用统计 ──


@dataclass
class ProviderStats:
    """单个 Provider 的调用统计。"""

    call_count: int = 0
    success_count: int = 0
    fail_count: int = 0
    latencies: list[float] = field(default_factory=list)  # 首字延迟样本 (TTFT)
    total_latencies: list[float] = field(default_factory=list)  # 总耗时样本
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    _MAX_SAMPLES: int = field(default=1000, repr=False)

    def record_success(
        self,
        first_token_ms: float,
        total_ms: float | None = None,
        token_estimate: int = 0,
    ) -> None:
        """记录一次成功调用。total_ms 缺省时等于 first_token_ms。"""
        self.call_count += 1
        self.success_count += 1
        self.latencies.append(first_token_ms)
        self.total_latencies.append(total_ms if total_ms is not None else first_token_ms)
        if len(self.latencies) > self._MAX_SAMPLES:
            self.latencies = self.latencies[-self._MAX_SAMPLES :]
            self.total_latencies = self.total_latencies[-self._MAX_SAMPLES :]
        self.total_tokens += token_estimate

    def record_usage_tokens(
        self,
        prompt: int = 0,
        completion: int = 0,
        total: int = 0,
        cache_hit: int = 0,
        cache_miss: int = 0,
    ) -> None:
        """累加 token 用量（供 to_dict 输出与 UsageTracker schema 对齐）。"""
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        if total:
            self.total_tokens = total if total > self.total_tokens else self.total_tokens
        else:
            self.total_tokens += prompt + completion
        self.cache_hit_tokens += cache_hit
        self.cache_miss_tokens += cache_miss

    def record_fail(self) -> None:
        """记录一次失败调用。"""
        self.call_count += 1
        self.fail_count += 1

    @staticmethod
    def _percentiles(samples: list[float]) -> tuple[float, float]:
        if not samples:
            return 0.0, 0.0
        s = sorted(samples)
        p50 = s[len(s) // 2]
        p95 = s[min(int(len(s) * 0.95), len(s) - 1)]
        return round(p50, 1), round(p95, 1)

    def to_dict(self, provider_name: str, model_name: str) -> dict[str, Any]:
        """导出为字典（供 API 返回）。

        字段与 UsageTracker._aggregate_to_dict 对齐，消除 get_stats 双 schema。
        """
        success_rate = self.success_count / self.call_count if self.call_count > 0 else 1.0
        ft_p50, ft_p95 = self._percentiles(self.latencies)
        tt_p50, tt_p95 = self._percentiles(self.total_latencies)
        return {
            "provider": provider_name,
            "model": model_name,
            "call_count": self.call_count,
            "success_count": self.success_count,
            "fail_count": self.fail_count,
            "success_rate": round(success_rate, 4),
            "p50_first_token_ms": ft_p50,
            "p95_first_token_ms": ft_p95,
            "p50_total_ms": tt_p50,
            "p95_total_ms": tt_p95,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "cache_hit_tokens": self.cache_hit_tokens,
            "cache_miss_tokens": self.cache_miss_tokens,
        }


# ── LLMEngine: 多 Provider 路由器 ──


class LLMEngine(ProviderFactoryMixin, ProviderRouterMixin, StatsAggregatorMixin):
    """LLM 引擎 — 多 Provider 路由器。

    管理 Provider 池 (name -> LLMProvider)，根据 purpose 路由到对应 Provider。

    拆分（docs/审查与方案/未实现项重构方案.md E5）：Provider 实例化 / 路由与熔断 / 统计聚合分属
    core/parts/ 各 Mixin，本类保留 __init__ 与 chat/classify/embed/rerank 门面。

    调用链路:
        TaskAgent / IntentResolver / ContextPipeline / MemoryExtractor
        -> LLMEngine.chat(messages, purpose="agent_loop", ...)
        -> routing_table[purpose] -> provider.chat(...)
    """

    def __init__(
        self,
        config_manager: ConfigManager,
        usage_tracker: UsageTracker | None = None,
    ) -> None:
        self._config = config_manager
        self._providers: dict[str, LLMProvider] = {}
        self._routing: dict[str, str] = {}  # purpose -> provider_name
        self._stats: dict[str, ProviderStats] = {}  # provider_name -> stats
        self._providers_cfg: dict[str, dict] = {}  # provider_name -> raw config
        self._usage_tracker = usage_tracker
        # 运行时降级（熔断）：provider_name -> 连续失败计数
        self._circuit_failures: dict[str, int] = {}
        # provider_name -> 熔断解除时间戳（time.monotonic()）
        self._circuit_until: dict[str, float] = {}
        # 熔断参数（可通过 llm.circuit_* 配置覆盖）
        self._circuit_threshold = int(
            config_manager.get("llm.circuit_failures", 3) if config_manager else 3
        )
        self._circuit_cooldown = float(
            config_manager.get("llm.circuit_cooldown_seconds", 60) if config_manager else 60
        )
        # P2-4: 最近一次实际成功调用的 provider 名（降级后归因正确）
        self._last_provider_name: str | None = None

    async def embed(
        self,
        texts: list[str],
        purpose: str = PURPOSE_EMBEDDING,
    ) -> list[list[float]]:
        """批量文本向量化（严格路由，不 fallback）。

        Raises:
            RuntimeError: 未配置 embedding provider 时抛出。
        """
        provider = self._resolve_strict(purpose)
        if provider is None:
            raise RuntimeError(
                f"用途「{purpose}」未配置可用模型，"
                "请在 系统设置 → 用途路由 中为该用途添加模型"
            )
        provider_name = self._get_provider_name(purpose)
        stats = self._stats.get(provider_name) or ProviderStats()
        model_name = provider.get_model_name()
        request_id = uuid.uuid4().hex[:12]
        observability_log.log_llm_request(
            request_id=request_id, purpose=purpose, provider=provider_name, model=model_name,
            n_messages=len(texts), tool_count=0,
            body=json.dumps({"texts": texts}, ensure_ascii=False),
            stream=False, structured=False, ctx=get_call_context(),
        )
        logger.debug(
            "[LLM] embed 请求: purpose=%s, provider=%s, texts=%d",
            purpose,
            provider_name,
            len(texts),
        )
        import time as _time

        start = _time.monotonic()
        try:
            result = await provider.embed(texts)
            elapsed_ms = (_time.monotonic() - start) * 1000
            usage = getattr(provider, "_last_usage", {})
            stats.record_success(elapsed_ms, elapsed_ms, usage.get("total_tokens", 0))
            stats.record_usage_tokens(
                usage.get("prompt_tokens", 0),
                usage.get("completion_tokens", 0),
                usage.get("total_tokens", 0),
                usage.get("cache_hit_tokens", 0),
                usage.get("cache_miss_tokens", 0),
            )
            self._record_usage(
                provider_name,
                model_name,
                purpose,
                True,
                elapsed_ms,
                elapsed_ms,
                usage,
            )
            self._record_call_success(provider_name)
            logger.debug("[LLM] embed 响应: %d 向量, 耗时=%.1fms", len(result), elapsed_ms)
            observability_log.log_llm_response(
                request_id=request_id, purpose=purpose, provider=provider_name, model=model_name,
                finish_reason="stop", usage=usage, ttft_ms=elapsed_ms, total_ms=elapsed_ms,
                text=f"(embed) vectors={len(result)}", tool_calls=None, success=True,
                ctx=get_call_context(),
            )
            return result
        except Exception:
            elapsed_ms = (_time.monotonic() - start) * 1000
            stats.record_fail()
            self._record_usage(
                provider_name,
                model_name,
                purpose,
                False,
                elapsed_ms,
                elapsed_ms,
                {},
            )
            self._record_call_failure(provider_name)
            logger.exception("LLM embed failed: purpose=%s, provider=%s", purpose, provider_name)
            observability_log.log_llm_response(
                request_id=request_id, purpose=purpose, provider=provider_name, model=model_name,
                finish_reason="error", usage={}, ttft_ms=elapsed_ms, total_ms=elapsed_ms,
                text="", tool_calls=None, success=False, ctx=get_call_context(),
            )
            raise

    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int = 8,
        purpose: str = PURPOSE_RERANK,
    ) -> list[tuple[int, float]]:
        """重排序（严格路由，不 fallback）。

        Returns:
            [(原始下标, 相关性分数)]，按分数降序。

        Raises:
            RuntimeError: 未配置 rerank provider 时抛出。
        """
        provider = self._resolve_strict(purpose)
        if provider is None:
            raise RuntimeError(
                f"用途「{purpose}」未配置可用模型，"
                "请在 系统设置 → 用途路由 中为该用途添加模型"
            )
        provider_name = self._get_provider_name(purpose)
        stats = self._stats.get(provider_name) or ProviderStats()
        model_name = provider.get_model_name()
        request_id = uuid.uuid4().hex[:12]
        observability_log.log_llm_request(
            request_id=request_id, purpose=purpose, provider=provider_name, model=model_name,
            n_messages=len(documents), tool_count=0,
            body=json.dumps(
                {"query": query, "documents": documents, "top_n": top_n}, ensure_ascii=False
            ),
            stream=False, structured=False, ctx=get_call_context(),
        )
        logger.debug(
            "[LLM] rerank 请求: purpose=%s, provider=%s, docs=%d, top_n=%d",
            purpose,
            provider_name,
            len(documents),
            top_n,
        )
        import time as _time

        start = _time.monotonic()
        try:
            result = await provider.rerank(query, documents, top_n=top_n)
            elapsed_ms = (_time.monotonic() - start) * 1000
            usage = getattr(provider, "_last_usage", {})
            stats.record_success(elapsed_ms, elapsed_ms, usage.get("total_tokens", 0))
            stats.record_usage_tokens(
                usage.get("prompt_tokens", 0),
                usage.get("completion_tokens", 0),
                usage.get("total_tokens", 0),
                usage.get("cache_hit_tokens", 0),
                usage.get("cache_miss_tokens", 0),
            )
            self._record_usage(
                provider_name,
                model_name,
                purpose,
                True,
                elapsed_ms,
                elapsed_ms,
                usage,
            )
            self._record_call_success(provider_name)
            logger.debug("[LLM] rerank 响应: %d 结果, 耗时=%.1fms", len(result), elapsed_ms)
            observability_log.log_llm_response(
                request_id=request_id, purpose=purpose, provider=provider_name, model=model_name,
                finish_reason="stop", usage=usage, ttft_ms=elapsed_ms, total_ms=elapsed_ms,
                text=f"(rerank) results={len(result)}", tool_calls=None, success=True,
                ctx=get_call_context(),
            )
            return result
        except Exception:
            elapsed_ms = (_time.monotonic() - start) * 1000
            stats.record_fail()
            self._record_usage(
                provider_name,
                model_name,
                purpose,
                False,
                elapsed_ms,
                elapsed_ms,
                {},
            )
            self._record_call_failure(provider_name)
            logger.exception("LLM rerank failed: purpose=%s, provider=%s", purpose, provider_name)
            observability_log.log_llm_response(
                request_id=request_id, purpose=purpose, provider=provider_name, model=model_name,
                finish_reason="error", usage={}, ttft_ms=elapsed_ms, total_ms=elapsed_ms,
                text="", tool_calls=None, success=False, ctx=get_call_context(),
            )
            raise

    async def chat(
        self,
        messages: list[ChatMessage],
        tools: list[dict] | None = None,
        stream: bool = False,
        purpose: str = PURPOSE_AGENT_LOOP,
        structured: bool = False,
    ) -> AsyncGenerator[StreamDelta | str, None] | str | ChatResult:
        """委托给路由后的 Provider 的 chat()。

        Args:
            messages: 消息列表
            tools: 工具定义（可选）
            stream: 是否流式
            purpose: 用途标识（agent_loop/compression/memory 等，见 PURPOSE_* 常量）
            structured: 是否返回结构化契约（native 方言路径）。
                True 时流式返回 StreamDelta 生成器、非流式返回 ChatResult；
                不允许把结构化结果强制转换为字符串。
        """
        # 防御性处理：将 dict 消息自动转换为 ChatMessage
        messages = self._normalize_messages(messages)

        provider = self._resolve_provider(purpose)
        provider_name = self._get_provider_name(purpose)
        # 校验路由 provider 已登记统计（未登记时 KeyError，与既有行为一致）
        self._stats[provider_name]
        model_name = provider.get_model_name()
        # per-call request_id：请求日志与响应日志通过它配对（trace_id 是 per-loop 的，
        # 一次 loop 内多次 LLM 调用会共享，不足以一一配对）
        request_id = uuid.uuid4().hex[:12]
        self._log_chat_request(
            request_id, purpose, provider_name, model_name, messages, tools, stream, structured
        )
        self._emit_request_log(
            request_id, purpose, provider_name, model_name, messages, tools, stream, structured
        )
        import time as _time

        start = _time.monotonic()

        if not stream:
            # 非流式：失败后自动降级到下一个候选 provider（即时降级链）
            return await self._chat_non_stream(
                messages, tools, purpose, structured, start, request_id
            )
        # 流式：级联降级（首块前失败自动切换候选 provider）
        return self._cascade_stream(messages, tools, purpose, start, structured, request_id)

    @staticmethod
    def _normalize_messages(messages: list[ChatMessage]) -> list[ChatMessage]:
        """防御性处理：将 dict 消息自动转换为 ChatMessage。"""
        normalized: list[ChatMessage] = []
        for msg in messages:
            if isinstance(msg, dict):
                normalized.append(
                    ChatMessage(
                        role=msg.get("role", "user"),
                        content=msg.get("content", ""),
                    )
                )
            else:
                normalized.append(msg)
        return normalized

    def _log_chat_request(
        self,
        request_id: str,
        purpose: str,
        provider_name: str,
        model_name: str,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None,
        stream: bool,
        structured: bool,
    ) -> None:
        """请求侧摘要进系统日志（INFO；全量请求体落 ``llm_request.log``）。

        摘要内容按 ``truncate_middle`` 截断：单条消息 120 字符；消息条数过多时
        只留头 ``_SUMMARY_MSG_HEAD`` + 尾 ``_SUMMARY_MSG_TAIL`` 条（中间标注略去），
        整串再兜底 ``_SUMMARY_MAX_CHARS``（系统日志的 2000 字符只作最后兜底）。
        行内带 ``req=`` 可跳转到 ``llm_request.log`` 的同一次调用。

        Args:
            messages: 本轮发给 LLM 的完整消息列表（本函数只做摘要，不改动它）。
        """
        ctx = get_call_context()
        preview = _format_messages_for_log(messages)
        logger.info(
            "[LLM] → req=%s task=%s session=%s loop=%s purpose=%s provider=%s model=%s "
            "messages=%d tools=%d stream=%s structured=%s msg=%s",
            request_id,
            ctx.task,
            ctx.session,
            ctx.loop,
            purpose,
            provider_name,
            model_name,
            len(messages),
            len(tools) if tools else 0,
            stream,
            structured,
            observability_log.truncate_middle(preview, _SUMMARY_MAX_CHARS),
        )
        # 传递给 LLM 的工具名称（有序列表，用于核对 native tools 稳定排序
        # 与动态层逐轮变化；仅带 tools 的调用打印，如 native agent_loop）
        if tools:
            tool_names = [self._tool_name(t) for t in tools]
            logger.debug(
                "[LLM] tools(%d): %s",
                len(tool_names),
                observability_log.truncate_middle(", ".join(tool_names), 300),
            )

    # ── 观测日志（请求/响应配对，受 observability.llm_request/llm_response 开关） ──
    @staticmethod
    def _tool_name(t: dict | Any) -> str:
        """从 tools 定义里取工具名（兼容 dict 与对象两种形态）。"""
        if isinstance(t, dict):
            return str((t.get("function") or {}).get("name") or t.get("name") or "?")
        return str(getattr(t, "name", "?"))

    def _emit_request_log(
        self,
        request_id: str,
        purpose: str,
        provider_name: str,
        model_name: str,
        messages: list[ChatMessage],
        tools: list[dict] | None,
        stream: bool,
        structured: bool,
    ) -> None:
        """请求**全量**落 ``llm_request.log``：一次调用一行，内容不截断。

        摘要（含 ``req=``）已由 ``_log_chat_request`` 打进系统日志，这里只负责
        全量落盘；受 ``llm_request.enabled`` 控制，但**没有**"是否全量"的开关。
        """
        if not observability_log.llm_request_enabled():
            return
        observability_log.log_llm_request(
            request_id=request_id,
            purpose=purpose,
            provider=provider_name,
            model=model_name,
            n_messages=len(messages),
            tool_count=len(tools) if tools else 0,
            stream=stream,
            structured=structured,
            body=observability_log.build_request_body(messages, tools),
            ctx=get_call_context(),
        )

    def _emit_response_log(
        self,
        request_id: str,
        purpose: str,
        provider_name: str,
        model_name: str,
        finish_reason: str | None,
        usage: dict[str, Any] | None,
        ttft_ms: float,
        total_ms: float,
        text: str,
        tool_calls: list[Any] | None,
        success: bool,
    ) -> None:
        """响应摘要进系统日志（INFO）+ **全量**落 ``llm_response.log``。

        摘要**始终打印**（不受 ``llm_response.enabled`` 影响）：否则关掉详情日志后
        完全看不到 LLM 往返，也无法凭 ``req=`` 跳转。全量落盘才受开关控制。
        """
        ctx = get_call_context()
        u = usage or {}
        logger.info(
            "[LLM] ← req=%s task=%s session=%s loop=%s purpose=%s finish=%s ok=%s "
            "tokens=%s/%s/%s cache=%s ttft=%.0fms total=%.0fms text=%s tool_calls=%s",
            request_id,
            ctx.task,
            ctx.session,
            ctx.loop,
            purpose,
            finish_reason,
            success,
            u.get("prompt_tokens", 0),
            u.get("completion_tokens", 0),
            u.get("total_tokens", 0),
            u.get("cache_hit_tokens", 0),
            ttft_ms,
            total_ms,
            observability_log.truncate_middle(text, _SUMMARY_TEXT_CHARS).replace("\n", " "),
            _summary_tool_calls(tool_calls),
        )
        if not observability_log.llm_response_enabled():
            return
        observability_log.log_llm_response(
            request_id=request_id,
            purpose=purpose,
            provider=provider_name,
            model=model_name,
            finish_reason=finish_reason,
            usage=usage,
            ttft_ms=ttft_ms,
            total_ms=total_ms,
            text=text,
            tool_calls=tool_calls,
            success=success,
            ctx=ctx,
        )

    async def _chat_non_stream(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None,
        purpose: str,
        structured: bool,
        start: float,
        request_id: str,
    ) -> ChatResult | str:
        """非流式调用：失败后自动降级到下一个候选 provider（即时降级链）。"""
        import time as _time

        last_exc: Exception | None = None
        for cand_name, cand in self._provider_candidates(purpose):
            try:
                result = await cand.chat(
                    messages, tools=tools, stream=False, structured=structured
                )
                if structured:
                    if not isinstance(result, ChatResult):
                        raise TypeError(
                            "structured 调用必须返回 ChatResult，"
                            f"provider {cand_name} 返回 {type(result).__name__}"
                        )
                    # P2-4: 记录实际成功 provider（降级场景归因正确）
                    self._last_provider_name = cand_name
                    elapsed_ms = (_time.monotonic() - start) * 1000
                    usage = getattr(cand, "_last_usage", {})
                    self._record_chat_success(cand, cand_name, purpose, usage, elapsed_ms)
                    logger.debug(
                        "[LLM] chat 响应(structured): len=%d, tools=%d, 耗时=%.1fms",
                        len(result.text),
                        len(result.tool_calls),
                        elapsed_ms,
                    )
                    self._emit_response_log(
                        request_id, purpose, cand_name, cand.get_model_name(),
                        result.finish_reason, usage, elapsed_ms, elapsed_ms,
                        result.text, result.tool_calls, success=True,
                    )
                    return result
                if not isinstance(result, str):
                    result = str(result)
                # P2-4: 记录实际成功 provider（降级场景归因正确）
                self._last_provider_name = cand_name
                elapsed_ms = (_time.monotonic() - start) * 1000
                usage = getattr(cand, "_last_usage", {})
                self._record_chat_success(cand, cand_name, purpose, usage, elapsed_ms)
                logger.debug(
                    "[LLM] chat 响应: len=%d, 耗时=%.1fms, 内容=%s",
                    len(result),
                    elapsed_ms,
                    observability_log.truncate_middle(result, 200).replace("\n", " "),
                )
                self._emit_response_log(
                    request_id, purpose, cand_name, cand.get_model_name(), "stop",
                    usage, elapsed_ms, elapsed_ms,
                    result, None, success=True,
                )
                return result
            except Exception as exc:
                last_exc = exc
                self._record_provider_failure(cand_name, cand, purpose, start, exc, stage="chat")
        if last_exc is not None:
            elapsed_ms = (_time.monotonic() - start) * 1000
            logger.error(
                "[LLM] chat failed: purpose=%s, 所有候选 provider 均失败", purpose
            )
            self._emit_response_log(
                request_id, purpose, "", "", "error", {}, 0, elapsed_ms,
                "", None, success=False,
            )
            raise last_exc
        self._emit_response_log(
            request_id, purpose, "", "", "error", {}, 0, 0.0, "", None, success=False,
        )
        raise RuntimeError(
            f"用途「{purpose}」未配置可用模型，请在 系统设置 → 用途路由 中为该用途添加模型"
        )

    def _record_chat_success(
        self,
        provider: LLMProvider,
        provider_name: str,
        purpose: str,
        usage: dict[str, Any],
        elapsed_ms: float,
    ) -> None:
        """记录一次 provider 调用成功（统计 + 用量 + 熔断计数）。"""
        stats = self._stats.get(provider_name)
        if stats:
            stats.record_success(elapsed_ms, elapsed_ms, usage.get("total_tokens", 0))
            stats.record_usage_tokens(
                usage.get("prompt_tokens", 0),
                usage.get("completion_tokens", 0),
                usage.get("total_tokens", 0),
                usage.get("cache_hit_tokens", 0),
                usage.get("cache_miss_tokens", 0),
            )
        self._record_usage(
            provider_name,
            provider.get_model_name(),
            purpose,
            True,
            elapsed_ms,
            elapsed_ms,
            usage,
        )
        self._record_call_success(provider_name)

    def _record_provider_failure(
        self,
        provider_name: str,
        provider: LLMProvider,
        purpose: str,
        start: float,
        err: Exception,
        stage: str = "chat",
    ) -> None:
        """记录一次 provider 调用失败（统计 + 用量 + 熔断计数），并提示降级。"""
        import time as _time

        elapsed_ms = (_time.monotonic() - start) * 1000
        stats = self._stats.get(provider_name)
        if stats:
            stats.record_fail()
        self._record_usage(
            provider_name,
            provider.get_model_name(),
            purpose,
            False,
            elapsed_ms,
            elapsed_ms,
            {},
        )
        self._record_call_failure(provider_name)
        remaining = [
            n for n, _ in self._provider_candidates(purpose) if n != provider_name
        ]
        logger.warning(
            "[LLM] provider '%s' %s 调用失败 (%s)%s",
            provider_name,
            stage,
            type(err).__name__,
            str(err)[:200],
        )
        if remaining:
            logger.warning(
                "[LLM] 按路由表降级到下一个候选 provider: %s", remaining[0]
            )
        else:
            logger.warning("[LLM] 路由表未配置降级候选，该用途调用将失败")

    def _cascade_stream(
        self,
        messages: list[ChatMessage],
        tools: list[dict] | None,
        purpose: str,
        start: float,
        structured: bool = False,
        request_id: str = "",
    ) -> AsyncGenerator[StreamDelta | str, None]:
        """流式降级链：依次发起候选 provider 的流，首块前失败自动切换。

        注意：HTTP 请求在迭代第一个 chunk 时才真实发起，因此只能在
        首块产出之前捕获失败并切换到下一个候选；首块之后流中断无法降级。
        """

        async def _cascaded() -> AsyncGenerator[StreamDelta | str, None]:
            last_exc: Exception | None = None
            for cand_name, cand in self._provider_candidates(purpose):
                try:
                    gen = await cand.chat(
                        messages, tools=tools, stream=True, structured=structured
                    )
                    # 触发真实请求并消费首块（此步前失败可降级）
                    first = await gen.__anext__()
                    # P2-4: 首块成功即记录实际 provider（降级场景归因正确）
                    self._last_provider_name = cand_name
                except Exception as exc:
                    last_exc = exc
                    self._record_provider_failure(cand_name, cand, purpose, start, exc, stage="流式")
                    continue

                async def _rest() -> AsyncGenerator[StreamDelta | str, None]:
                    yield first
                    async for tok in gen:
                        yield tok

                # 首块成功：后续统计交给 _wrap_stream
                wrapped = self._wrap_stream(
                    _rest(),
                    cand,
                    cand_name,
                    cand.get_model_name(),
                    purpose,
                    start,
                    request_id,
                )
                async for tok in wrapped:
                    yield tok
                return
            # 全部候选在首块前失败：补一条响应日志，避免请求已落盘而响应缺失
            if last_exc is not None:
                import time as _time

                self._emit_response_log(
                    request_id, purpose, "", "", "error", {},
                    0, (_time.monotonic() - start) * 1000, "", None, success=False,
                )
                raise last_exc
            self._emit_response_log(
                request_id, purpose, "", "", "error", {}, 0, 0.0, "", None, success=False,
            )
            raise RuntimeError(
                f"用途「{purpose}」未配置可用模型，请在 系统设置 → 用途路由 中为该用途添加模型"
            )

        return _cascaded()

    def _wrap_stream(
        self,
        stream_gen: AsyncGenerator[StreamDelta | str, None],
        provider: LLMProvider,
        provider_name: str,
        model_name: str,
        purpose: str,
        start_time: float,
        request_id: str = "",
    ) -> AsyncGenerator[StreamDelta | str, None]:
        """包装流式 generator，捕获首字延迟 (TTFT) 并在流结束后记录统计与响应日志。

        同时按 index 聚合 ``tool_call_delta`` 分片——结构化工具调用信息原本在
        流式路径上完全丢失（响应日志 ``tool_calls=`` 恒为空），聚合后随全量响应
        落 ``llm_response.log``。
        """
        import time as _time

        async def _wrapped() -> AsyncGenerator[StreamDelta | str, None]:
            first_token_time: float | None = None
            collected_text: list[str] = []
            finish_reason: str | None = None
            tool_calls_acc: dict[int, dict[str, str]] = {}
            try:
                async for token in stream_gen:
                    if first_token_time is None:
                        first_token_time = _time.monotonic()
                    if isinstance(token, str):
                        collected_text.append(token)
                    else:
                        if token.text:
                            collected_text.append(token.text)
                        if token.finish_reason:
                            finish_reason = token.finish_reason
                        for delta in token.tool_call_delta or ():
                            _accumulate_tool_call_delta(tool_calls_acc, delta)
                    yield token
                # 流正常结束：记录成功
                total_ms = (_time.monotonic() - start_time) * 1000
                ttft_ms = (first_token_time - start_time) * 1000 if first_token_time else total_ms
                usage = getattr(provider, "_last_usage", {})
                stats = self._stats.get(provider_name)
                if stats:
                    stats.record_success(ttft_ms, total_ms, usage.get("total_tokens", 0))
                    stats.record_usage_tokens(
                        usage.get("prompt_tokens", 0),
                        usage.get("completion_tokens", 0),
                        usage.get("total_tokens", 0),
                        usage.get("cache_hit_tokens", 0),
                        usage.get("cache_miss_tokens", 0),
                    )
                self._record_usage(
                    provider_name,
                    model_name,
                    purpose,
                    True,
                    ttft_ms,
                    total_ms,
                    usage,
                )
                self._record_call_success(provider_name)
                self._emit_response_log(
                    request_id, purpose, provider_name, model_name, finish_reason, usage,
                    ttft_ms, total_ms,
                    "".join(collected_text),
                    _finalize_tool_calls(tool_calls_acc), success=True,
                )
            except Exception:
                total_ms = (_time.monotonic() - start_time) * 1000
                ttft_ms = (first_token_time - start_time) * 1000 if first_token_time else total_ms
                stats = self._stats.get(provider_name)
                if stats:
                    stats.record_fail()
                self._record_usage(
                    provider_name,
                    model_name,
                    purpose,
                    False,
                    ttft_ms,
                    total_ms,
                    {},
                )
                self._record_call_failure(provider_name)
                self._emit_response_log(
                    request_id, purpose, provider_name, model_name, "error", {}, 0, total_ms,
                    "".join(collected_text), _finalize_tool_calls(tool_calls_acc), success=False,
                )
                raise

        return _wrapped()

    async def classify(self, prompt: str, purpose: str = PURPOSE_CLASSIFY) -> dict:
        """委托给路由后的 Provider 的 classify()。

        Args:
            prompt: 分类提示词
            purpose: 用途标识（intent/workspace/classify）
        """
        logger.debug(
            "[LLM] classify 请求: purpose=%s, prompt_len=%d",
            purpose,
            len(prompt),
        )
        logger.debug(
            "[LLM]   prompt 预览: %s",
            observability_log.truncate_middle(prompt, 200).replace("\n", " "),
        )
        request_id = uuid.uuid4().hex[:12]
        observability_log.log_llm_request(
            request_id=request_id, purpose=purpose, provider="(routed)", model="",
            n_messages=1, tool_count=0,
            body=json.dumps({"prompt": prompt}, ensure_ascii=False),
            stream=False, structured=False, ctx=get_call_context(),
        )
        import time as _time

        start = _time.monotonic()
        # 即时降级链：失败后自动尝试下一个候选 provider
        last_exc: Exception | None = None
        for cand_name, cand in self._provider_candidates(purpose):
            try:
                result = await cand.classify(prompt)
                elapsed_ms = (_time.monotonic() - start) * 1000
                usage = getattr(cand, "_last_usage", {})
                stats = self._stats.get(cand_name)
                if stats:
                    stats.record_success(elapsed_ms, elapsed_ms, usage.get("total_tokens", 0))
                    stats.record_usage_tokens(
                        usage.get("prompt_tokens", 0),
                        usage.get("completion_tokens", 0),
                        usage.get("total_tokens", 0),
                        usage.get("cache_hit_tokens", 0),
                        usage.get("cache_miss_tokens", 0),
                    )
                self._record_usage(
                    cand_name,
                    cand.get_model_name(),
                    purpose,
                    True,
                    elapsed_ms,
                    elapsed_ms,
                    usage,
                )
                self._record_call_success(cand_name)
                logger.debug("[LLM] classify 响应: %s, 耗时=%.1fms", result, elapsed_ms)
                observability_log.log_llm_response(
                    request_id=request_id, purpose=purpose, provider=cand_name,
                    model=cand.get_model_name(), finish_reason="stop", usage=usage,
                    ttft_ms=elapsed_ms, total_ms=elapsed_ms,
                    text=str(result), tool_calls=None, success=True, ctx=get_call_context(),
                )
                return result
            except Exception as exc:
                last_exc = exc
                self._record_provider_failure(cand_name, cand, purpose, start, exc, stage="classify")
        if last_exc is not None:
            elapsed_ms = (_time.monotonic() - start) * 1000
            logger.error(
                "[LLM] classify failed: purpose=%s, 所有候选 provider 均失败", purpose
            )
            observability_log.log_llm_response(
                request_id=request_id, purpose=purpose, provider="", model="",
                finish_reason="error", usage={}, ttft_ms=elapsed_ms, total_ms=elapsed_ms,
                text="", tool_calls=None, success=False, ctx=get_call_context(),
            )
            raise last_exc
        raise RuntimeError(
            f"用途「{purpose}」未配置可用模型，请在 系统设置 → 用途路由 中为该用途添加模型"
        )
