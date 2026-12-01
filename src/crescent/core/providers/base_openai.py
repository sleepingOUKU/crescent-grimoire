"""BaseOpenAICompatibleProvider — OpenAI 兼容 API 的通用基类。

所有支持 OpenAI Chat Completion 格式的 Provider 从此派生。
子类只需覆写 _default_base_url 和（可选）_chat_endpoint / _build_headers。

抽取了 SiliconFlow / OpenAI / Ollama 中 ~100 行完全相同的代码，
消除重复，使新增 Provider 只需设置类属性即可。

设计文档: docs/设计文档/LLM引擎与多模型路由.md
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import AsyncGenerator
from typing import Any

import httpx

from crescent.core.llm_engine import ChatResult, LLMProvider, StreamDelta
from crescent.core.observability_log import truncate_middle
from crescent.models.context import ChatMessage

logger = logging.getLogger(__name__)

# 可重试的状态码（瞬时/服务端错误；4xx 客户端错误不重试）
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
# 可重试的传输异常（连接/超时/池耗尽）
_RETRYABLE_EXC = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
)


class BaseOpenAICompatibleProvider(LLMProvider):
    """OpenAI 兼容 API 通用基类。

    提供 _build_messages, _build_payload, _chat_non_stream, _chat_stream,
    classify, chat 等所有通用实现。

    子类需设置:
        - _default_base_url: str  (如 "https://api.deepseek.com/v1/")
        - _chat_endpoint: str     (默认 "chat/completions"，Ollama 用 "v1/chat/completions")
    """

    # 子类覆写的类属性
    _default_base_url: str = "https://api.openai.com/v1/"
    _chat_endpoint: str = "chat/completions"
    _embed_endpoint: str = "embeddings"
    _rerank_endpoint: str = "rerank"

    def __init__(
        self,
        api_key: str = "",
        model: str = "gpt-4o-mini",
        base_url: str | None = None,
        temperature: float = 0.7,
        max_tokens: int | None = None,
        timeout: int = 120,
        supports_multimodal: bool = False,
        content_types: list[str] | None = None,
        capability: str = "chat",
        max_retries: int = 0,
        retry_base_delay: float = 0.5,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._resolved_base_url = (base_url or self._default_base_url).rstrip("/")
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._supports_multimodal = supports_multimodal
        self._content_types = content_types or ["text"]
        self._capability = capability  # chat | embedding | rerank
        self._max_retries = max_retries  # 0 表示不重试
        self._retry_base_delay = retry_base_delay
        self._last_usage: dict[str, int] = {}
        #: 最近一次调用的 finish_reason（"stop" / "length" / "tool_calls"…）。
        #: text 方言路径没有结构化聚合器，靠这里留下服务端截断（length）的观测点。
        self._last_finish_reason: str = ""
        self._client = httpx.AsyncClient(
            base_url=self._resolved_base_url,
            headers=self._build_headers(),
            timeout=httpx.Timeout(timeout),
        )

    def _build_headers(self) -> dict[str, str]:
        """构建请求头。子类可覆写（如 Ollama 无需 Authorization）。"""
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    async def list_models(self) -> list[str]:
        """列出该 provider 下可用的模型 id（OpenAI 兼容 /models 接口）。

        返回模型 id 字符串列表；接口不可用 / 超时 / 返回非预期结构时
        返回空列表（由调用方决定降级为手动输入）。子类可覆写（如 Ollama
        使用原生 /api/tags）。
        """
        try:
            resp = await self._client.get("/models")
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:  # noqa: BLE001 — 列表接口失败不应中断添加流程
            logger.warning("list_models 失败 (provider=%s): %s", self._model, e)
            return []
        models = data.get("data") if isinstance(data, dict) else None
        if not isinstance(models, list):
            return []
        return [m["id"] for m in models if isinstance(m, dict) and m.get("id")]

    # -- 重试与退避 --

    def _retry_delay(self, attempt: int, resp: httpx.Response | None = None) -> float:
        """指数退避 + 抖动；429 优先遵循 Retry-After 响应头。"""
        if resp is not None and resp.status_code == 429:
            retry_after = resp.headers.get("retry-after")
            if retry_after is not None:
                try:
                    return max(0.0, float(retry_after))
                except ValueError:
                    pass
        return self._retry_base_delay * (2**attempt) + random.uniform(0, 0.2)

    async def _request_with_retry(
        self,
        method: str,
        endpoint: str,
        **kwargs: Any,
    ) -> httpx.Response:
        """发起请求并对瞬时错误做指数退避重试（重试耗尽仍失败则抛错）。"""
        if self._max_retries <= 0:
            return await self._client.request(method, endpoint, **kwargs)

        attempt = 0
        while True:
            try:
                resp = await self._client.request(method, endpoint, **kwargs)
                if resp.status_code not in _RETRYABLE_STATUS or attempt >= self._max_retries:
                    return resp
                delay = self._retry_delay(attempt, resp)
                logger.warning(
                    "%s 请求状态码 %d 可重试（attempt %d/%d），%.2fs 后重试: %s %s",
                    type(self).__name__,
                    resp.status_code,
                    attempt + 1,
                    self._max_retries,
                    delay,
                    method,
                    endpoint,
                )
                await asyncio.sleep(delay)
                attempt += 1
            except _RETRYABLE_EXC as e:
                if attempt >= self._max_retries:
                    raise
                delay = self._retry_delay(attempt)
                logger.warning(
                    "%s 请求异常 %s（attempt %d/%d），%.2fs 后重试: %s %s",
                    type(self).__name__,
                    type(e).__name__,
                    attempt + 1,
                    self._max_retries,
                    delay,
                    method,
                    endpoint,
                )
                await asyncio.sleep(delay)
                attempt += 1

    # -- LLMProvider 接口实现（共享） --

    async def chat(
        self,
        messages: list[ChatMessage],
        tools: list[dict] | None = None,
        stream: bool = False,
        structured: bool = False,
        **kwargs: Any,
    ) -> AsyncGenerator[StreamDelta | str, None] | str | ChatResult:
        """调用 chat API，支持流式和非流式。

        structured=True（原生方言）：
            - 流式返回 StreamDelta 生成器（含 tool_call 分片 / finish_reason / usage）
            - 非流式返回 ChatResult（含 message.tool_calls）
        """
        payload = self._build_payload(messages, tools=tools, stream=stream, **kwargs)
        if not stream:
            return await self._chat_non_stream(payload, structured=structured)
        return self._chat_stream(payload, structured=structured)

    async def classify(self, prompt: str) -> dict:
        """单次分类调用，返回 JSON dict。

        使用低 temperature (0.3) 以获得更确定性的 JSON 输出。
        """
        messages = [
            ChatMessage(
                role="system", content="你是一个分类器。请仅返回合法的 JSON，不要包含任何其他文字。"
            ),
            ChatMessage(role="user", content=prompt),
        ]
        payload = self._build_payload(messages, stream=False, temperature=0.3)

        content = ""
        try:
            resp = await self._request_with_retry("POST", self._chat_endpoint, json=payload)
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            return json.loads(content)
        except httpx.HTTPError as e:
            logger.error("%s classify HTTP 错误: %s", type(self).__name__, e)
            raise
        except (json.JSONDecodeError, KeyError) as e:
            logger.warning(
                "%s classify 解析失败: %s, raw=%s",
                type(self).__name__,
                e,
                truncate_middle(str(content), 500),
            )
            return {"error": "parse_failed", "raw": content}

    def is_available(self) -> bool:
        """检查 API 连通性（检查 api_key 是否已配置）。"""
        return bool(self._api_key)

    def get_model_name(self) -> str:
        """返回模型标识。"""
        return self._model

    def supports_content_type(self, content_type: str) -> bool:
        """检查是否支持特定内容类型。"""
        return content_type in self._content_types

    def supports_multimodal(self) -> bool:
        """检查是否支持多模态输入。"""
        return self._supports_multimodal

    # -- 知识库 RAG 扩展：embed / rerank --

    def supports_embedding(self) -> bool:
        """根据配置 capability 字段声明 embedding 能力。"""
        return self._capability == "embedding"

    def supports_rerank(self) -> bool:
        return self._capability == "rerank"

    async def embed(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        """批量文本向量化（OpenAI 兼容 /v1/embeddings 格式）。

        响应中的 data 项必须按 index 排序后再取 embedding，
        避免 API 返回乱序导致文本与向量错位。
        """
        if not texts:
            return []
        payload: dict[str, Any] = {"model": self._model, "input": texts}
        payload.update(kwargs)
        logger.debug(
            "%s embed 请求: model=%s, texts=%d",
            type(self).__name__,
            self._model,
            len(texts),
        )
        resp = await self._request_with_retry("POST", self._embed_endpoint, json=payload)
        resp.raise_for_status()
        data = resp.json()
        self._last_usage = self._extract_usage(data.get("usage", {}), prompt_fallback_total=True)
        items = sorted(data.get("data", []), key=lambda x: x.get("index", 0))
        return [item["embedding"] for item in items]

    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int | None = None,
        **kwargs: Any,
    ) -> list[tuple[int, float]]:
        """重排序（OpenAI 兼容 /rerank 格式，如 bge-reranker）。

        Returns:
            [(原始下标, 相关性分数)]，按分数降序。若指定 top_n 则截断。
        """
        if not documents:
            return []
        payload: dict[str, Any] = {
            "model": self._model,
            "query": query,
            "documents": documents,
        }
        if top_n is not None:
            payload["top_n"] = top_n
        payload.update(kwargs)
        logger.debug(
            "%s rerank 请求: model=%s, docs=%d",
            type(self).__name__,
            self._model,
            len(documents),
        )
        resp = await self._request_with_retry("POST", self._rerank_endpoint, json=payload)
        resp.raise_for_status()
        data = resp.json()
        self._last_usage = self._extract_usage(data.get("usage", {}), prompt_fallback_total=True)
        results = [(int(r["index"]), float(r["relevance_score"])) for r in data.get("results", [])]
        results.sort(key=lambda x: -x[1])
        if top_n is not None:
            results = results[:top_n]
        return results

    # -- 内部方法（共享实现） --

    @staticmethod
    def _extract_usage(usage: dict, *, prompt_fallback_total: bool = False) -> dict[str, int]:
        """归一化 API 返回的 usage 字段（含各厂商缓存命中字段）。

        缓存字段解析规则:
            - DeepSeek: prompt_cache_hit_tokens / prompt_cache_miss_tokens（原生提供）
            - OpenAI 兼容: prompt_tokens_details.cached_tokens 为命中，
              未命中由 prompt_tokens 减命中数推得
            - 均无（如 Ollama）: 命中记 0，未命中视为全部 prompt
        """
        prompt = usage.get("prompt_tokens", 0) or 0
        if not prompt and prompt_fallback_total:
            prompt = usage.get("total_tokens", 0) or 0
        hit = usage.get("prompt_cache_hit_tokens")
        miss = usage.get("prompt_cache_miss_tokens")
        if hit is None:
            details = usage.get("prompt_tokens_details") or {}
            hit = details.get("cached_tokens", 0) or 0
            miss = max(prompt - int(hit), 0)
        return {
            "prompt_tokens": prompt,
            "completion_tokens": usage.get("completion_tokens", 0),
            "total_tokens": usage.get("total_tokens", 0),
            "cache_hit_tokens": int(hit or 0),
            "cache_miss_tokens": int(miss or 0),
        }

    def _build_messages(self, messages: list[ChatMessage]) -> list[dict]:
        """ChatMessage 列表转换为 OpenAI 兼容格式（支持多模态）。

        native 方言下 assistant 消息携带结构化 tool_calls（原生 function calling），
        与 role="tool" 消息按 tool_call_id 配对回灌。
        """
        result: list[dict] = []
        for msg in messages:
            # 兼容 dict 输入（如 memory_extractor 直接传入 dict）
            if isinstance(msg, dict):
                result.append(msg)
                continue
            d: dict[str, Any] = {"role": msg.role, "content": msg.content}
            if msg.name is not None:
                d["name"] = msg.name
            if msg.tool_call_id is not None:
                d["tool_call_id"] = msg.tool_call_id
            if getattr(msg, "tool_calls", None):
                d["tool_calls"] = msg.tool_calls
            result.append(d)
        return result

    def _build_payload(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[dict] | None = None,
        stream: bool = False,
        temperature: float | None = None,
        **kwargs: Any,
    ) -> dict:
        """组装完整的请求 payload。"""
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": self._build_messages(messages),
            "temperature": temperature if temperature is not None else self._temperature,
            "stream": stream,
        }
        # max_tokens 非必传：未配置时不携带，交由服务端按模型默认处理
        if self._max_tokens is not None:
            payload["max_tokens"] = self._max_tokens
        if tools is not None:
            payload["tools"] = tools
            # native 普通工具轮次：tool_choice 默认 auto，parallel_tool_calls 默认开启
            # （均可经 kwargs 覆盖，如要求单调用时传 tool_choice 指定函数）
            payload.setdefault("tool_choice", "auto")
            payload.setdefault("parallel_tool_calls", True)
        payload.update(kwargs)
        return payload

    async def _chat_non_stream(self, payload: dict, structured: bool = False) -> str | ChatResult:
        """非流式调用，返回助手回复文本；同时记录 usage 到 _last_usage。

        structured=True 时返回 ChatResult，携带 message.tool_calls /
        reasoning_content / finish_reason（原生方言普通工具调用契约）。
        """
        logger.debug(
            "%s non-stream 请求: model=%s, messages=%d, structured=%s",
            type(self).__name__,
            self._model,
            len(payload.get("messages", [])),
            structured,
        )
        resp = await self._request_with_retry("POST", self._chat_endpoint, json=payload)
        resp.raise_for_status()
        data = resp.json()
        self._last_usage = self._extract_usage(data.get("usage", {}))
        choice = data["choices"][0]
        self._last_finish_reason = choice.get("finish_reason") or ""
        message = choice.get("message", {})
        content = message.get("content") or ""
        logger.debug(
            "%s non-stream 响应: status=%d, len=%d, usage=%d",
            type(self).__name__,
            resp.status_code,
            len(content),
            self._last_usage.get("total_tokens", 0),
        )
        if not structured:
            return content
        result = ChatResult(
            text=content,
            reasoning_content=message.get("reasoning_content") or "",
            usage=self._last_usage,
            finish_reason=choice.get("finish_reason"),
        )
        raw_calls = message.get("tool_calls") or []
        # 原生方言：普通工具调用从 message.tool_calls 读取（OpenAI 格式原样保留，
        # 归一化为内部表示由 Aggregator / NativeDialect.normalize_tool_calls 负责）
        result.tool_calls = [tc for tc in raw_calls if isinstance(tc, dict)]
        return result

    async def _chat_stream(
        self, payload: dict, structured: bool = False
    ) -> AsyncGenerator[StreamDelta | str, None]:
        """流式调用，逐 chunk yield 文本（或结构化 StreamDelta）。

        structured=False：仅 yield delta.content 文本（向后兼容，text 方言路径）。
        structured=True：每 chunk yield 一条 StreamDelta，携带 content /
            reasoning_content / tool_call 分片 / finish_reason / usage——
            结构化事件不编码成特殊字符串，由 NativeStreamAggregator 聚合。

        重试仅覆盖「建立连接 + 状态码检查」阶段：一旦首字节产出，
        中途断流不再重试（避免已 yield 内容重复）。
        """
        logger.debug(
            "%s stream 请求: model=%s, structured=%s",
            type(self).__name__,
            self._model,
            structured,
        )
        # 请求 provider 在最终 chunk 返回 usage（OpenAI 兼容格式）
        payload.setdefault("stream_options", {"include_usage": True})

        # 连接阶段（可重试）
        cm, resp = await self._open_stream_with_retry(payload)

        # 产出阶段（不重试）
        chunk_count = 0
        try:
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data = line[6:]
                if data == "[DONE]":
                    break
                outs, inc = self._parse_stream_chunk(data, structured)
                chunk_count += inc
                for out in outs:
                    yield out
        finally:
            await cm.__aexit__(None, None, None)
        logger.debug(
            "%s stream 完成: chunks=%d, usage=%s",
            type(self).__name__,
            chunk_count,
            self._last_usage,
        )

    async def _open_stream_with_retry(self, payload: dict) -> tuple[Any, Any]:
        """建立流式连接（仅连接阶段可重试），返回 (context_manager, response)。

        重试仅覆盖「建立连接 + 状态码检查」阶段：一旦首字节产出，中途断流
        不再重试（避免已 yield 内容重复）。
        """
        attempt = 0
        while True:
            try:
                cm = self._client.stream("POST", self._chat_endpoint, json=payload)
                resp = await cm.__aenter__()
                resp.raise_for_status()
                return cm, resp
            except httpx.HTTPStatusError:
                await cm.__aexit__(None, None, None)
                if self._max_retries > 0 and attempt < self._max_retries:
                    await asyncio.sleep(self._retry_delay(attempt, resp))
                    attempt += 1
                    continue
                raise
            except _RETRYABLE_EXC:
                await cm.__aexit__(None, None, None)
                if self._max_retries > 0 and attempt < self._max_retries:
                    await asyncio.sleep(self._retry_delay(attempt))
                    attempt += 1
                    continue
                raise

    def _parse_stream_chunk(
        self, data: str, structured: bool
    ) -> tuple[list[StreamDelta | str], int]:
        """解析单个 SSE data 载荷，返回 (待产出事件列表, chunk 计数增量)。

        解析失败（JSON 错误 / 结构不符）返回空列表，与原实现的 continue 等价。
        """
        try:
            chunk = json.loads(data)
            # 提取 usage（通常在最后一个 chunk 中）
            usage = chunk.get("usage")
            if usage:
                self._last_usage = self._extract_usage(usage)
            choices = chunk.get("choices")
            if not choices:
                # 仅 usage 的末尾 chunk（stream_options.include_usage）
                if structured:
                    return [StreamDelta(usage=self._last_usage)], 0
                return [], 0
            choice = choices[0]
            finish_reason = choice.get("finish_reason")
            if finish_reason:
                # 记录最近一次结束原因（含 text 方言路径：那条路径没有结构化
                # 聚合器持有 finish_reason，否则 length 截断将完全不可观测）
                self._last_finish_reason = finish_reason
            delta = choice.get("delta", {})
            content = delta.get("content", "")
            if not structured:
                return ([content], 1) if content else ([], 0)
            # structured：组装 StreamDelta（每个 chunk 一条，保证到达顺序）
            sd = StreamDelta(
                text=content or "",
                reasoning_content=delta.get("reasoning_content") or "",
                finish_reason=finish_reason,
            )
            pieces = self._build_tool_call_pieces(delta.get("tool_calls"))
            if pieces:
                sd.tool_call_delta = pieces
            return [sd], 1 if content else 0
        except (json.JSONDecodeError, KeyError, IndexError):
            return [], 0

    @staticmethod
    def _build_tool_call_pieces(raw_calls: Any) -> list[dict[str, Any]]:
        """归一化 chunk 内的 tool_calls 分片（保留 OpenAI 原始字段）。"""
        pieces: list[dict[str, Any]] = []
        if not raw_calls:
            return pieces
        for tc in raw_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            piece: dict[str, Any] = {"index": tc.get("index", 0)}
            if tc.get("id"):
                piece["id"] = tc["id"]
            if fn.get("name"):
                piece["name"] = fn["name"]
            if fn.get("arguments"):
                piece["arguments"] = fn["arguments"]
            pieces.append(piece)
        return pieces
