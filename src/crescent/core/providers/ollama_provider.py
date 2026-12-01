"""OllamaProvider — 本地 Ollama 集成。

设计文档: docs/设计文档/LLM引擎与多模型路由.md
"""

from __future__ import annotations

from crescent.core.providers.base_openai import BaseOpenAICompatibleProvider


class OllamaProvider(BaseOpenAICompatibleProvider):
    """本地 Ollama 集成。

    通过 Ollama HTTP API 调用本地模型，兼容 OpenAI Chat Completion 格式。

    调用链路:
        LLMEngine.chat() → OllamaProvider.chat(messages, tools, stream)
        → httpx.post("{base_url}/v1/chat/completions", ...)
    """

    _default_base_url = "http://localhost:11434"
    _chat_endpoint = "v1/chat/completions"
    _embed_endpoint = "v1/embeddings"  # Ollama OpenAI 兼容嵌入端点

    def _build_headers(self) -> dict[str, str]:
        """Ollama 无需 Authorization 头。"""
        return {"Content-Type": "application/json"}

    def is_available(self) -> bool:
        """Ollama 无需 api_key，视为已配置。

        不做实时 HTTP 探测：本方法会在每次请求的路由解析中调用，
        同步阻塞探测（最长 5s）会卡住事件循环。服务可达性由请求时的
        HTTP 错误自然暴露。
        """
        return True

    async def list_models(self) -> list[str]:
        """Ollama 原生 /api/tags 接口列出本地模型。

        OpenAI 兼容的 /v1/models 在 Ollama 上支持不完整，故覆写为原生接口。
        返回模型 name 列表。
        """
        try:
            resp = await self._client.get("/api/tags")
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:  # noqa: BLE001
            logger.warning("Ollama list_models 失败: %s", e)
            return []
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            return []
        return [m["name"] for m in models if isinstance(m, dict) and m.get("name")]
