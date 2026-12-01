"""providers 子包 — LLM 提供商具体实现。"""

from crescent.core.providers.base_openai import BaseOpenAICompatibleProvider
from crescent.core.providers.dashscope_provider import DashScopeProvider
from crescent.core.providers.deepseek_provider import DeepSeekProvider
from crescent.core.providers.ollama_provider import OllamaProvider
from crescent.core.providers.openai_compatible_provider import OpenAICompatibleProvider
from crescent.core.providers.openai_provider import OpenAIProvider
from crescent.core.providers.siliconflow_provider import SiliconFlowProvider
from crescent.core.providers.volcengine_provider import VolcengineProvider

# Provider type 字符串 -> Provider 类 映射表（供 LLMEngine 工厂方法使用）
PROVIDER_REGISTRY: dict[str, type[BaseOpenAICompatibleProvider]] = {
    "siliconflow": SiliconFlowProvider,
    "openai": OpenAIProvider,
    "openai_compatible": OpenAICompatibleProvider,
    "deepseek": DeepSeekProvider,
    "dashscope": DashScopeProvider,
    "volcengine": VolcengineProvider,
    "ollama": OllamaProvider,
}

__all__ = [
    "BaseOpenAICompatibleProvider",
    "DeepSeekProvider",
    "DashScopeProvider",
    "OllamaProvider",
    "OpenAICompatibleProvider",
    "OpenAIProvider",
    "SiliconFlowProvider",
    "VolcengineProvider",
    "PROVIDER_REGISTRY",
]
