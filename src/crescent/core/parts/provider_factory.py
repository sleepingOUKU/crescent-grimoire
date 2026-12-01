"""ProviderFactoryMixin — Provider 实例化 / 路由表加载 / 热重载。"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class ProviderFactoryMixin:
    """根据配置创建 Provider 池并维护路由表。"""

    async def initialize(self) -> None:
        """根据配置创建所有 Provider 实例并加载路由表。

        两层配置：providers（账户：type/api_key/base_url）+ models（模型条目：
        provider 引用 + 模型参数），合并后实例化。
        """
        await self._close_existing_providers()

        providers_cfg = self._config.get_providers_config()
        models_cfg = self._config.get_models_config()
        self._routing = self._config.get_llm_routing_config()

        if not models_cfg:
            # 允许「零模型」配置（删除全部模型是合法操作）：
            # 引擎空转，实际调用时由路由层报「未配置模型」错误
            logger.warning(
                "models 配置为空：LLM 引擎无可用模型，"
                "请在 系统设置 → 模型配置 中添加模型"
            )
            return

        for name, mcfg in models_cfg.items():
            self._init_model(name, mcfg, providers_cfg)

        if not self._providers:
            logger.warning(
                "没有任何模型初始化成功（models 配置为空或全部引用了无效 provider）："
                "LLM 引擎无可用模型，请在 系统设置 → 模型配置 中检查配置"
            )
            return

        logger.info(
            "LLMEngine initialized: %d providers, routing=%s",
            len(self._providers),
            self._routing,
        )

    async def _close_existing_providers(self) -> None:
        """P2-5: 热重载时关闭旧 client 并清空注册表，避免删除配置后残留幽灵模型。"""
        for p in self._providers.values():
            client = getattr(p, "_client", None)
            if client is not None:
                try:
                    await client.aclose()
                except Exception:
                    pass
        self._providers.clear()
        self._providers_cfg.clear()
        self._stats.clear()
        self._circuit_failures.clear()
        self._circuit_until.clear()

    def _init_model(
        self, name: str, mcfg: dict[str, Any], providers_cfg: dict[str, Any]
    ) -> None:
        """按单个模型条目创建 Provider 实例（校验 provider 引用 / type / 注册表）。"""
        from crescent.core.llm_engine import ProviderStats
        from crescent.core.providers import PROVIDER_REGISTRY

        provider_ref = mcfg.get("provider", "")
        account = providers_cfg.get(provider_ref)
        if not isinstance(account, dict) or not account:
            logger.error(
                "Model '%s' references missing provider '%s', skipping",
                name,
                provider_ref,
            )
            return

        provider_type = account.get("type", "").lower()
        if not provider_type:
            logger.error(
                "Provider account '%s' missing 'type' field (model '%s'), skipping",
                provider_ref,
                name,
            )
            return

        provider_cls = PROVIDER_REGISTRY.get(provider_type)
        if provider_cls is None:
            logger.error(
                "Unknown provider type '%s' for model '%s'. Available: %s",
                provider_type,
                name,
                list(PROVIDER_REGISTRY.keys()),
            )
            return

        # 合并：账户连接信息为底，模型条目覆盖
        cfg = {**account, **mcfg}
        try:
            provider = provider_cls(
                api_key=cfg.get("api_key", ""),
                model=cfg.get("model", "gpt-4o-mini"),
                base_url=cfg.get("base_url"),
                temperature=cfg.get("temperature", 0.7),
                max_tokens=cfg.get("max_tokens"),
                timeout=cfg.get("timeout_seconds", 120),
                supports_multimodal=cfg.get("supports_multimodal", False),
                content_types=cfg.get("content_types", ["text"]),
                capability=cfg.get("capability", "chat"),
                max_retries=cfg.get("max_retries", self._config.get("llm.max_retries", 0)),
                retry_base_delay=cfg.get(
                    "retry_base_delay",
                    self._config.get("llm.retry_base_delay", 0.5),
                ),
            )
            self._providers[name] = provider
            self._providers_cfg[name] = cfg  # 保存合并配置供 context_window 查询
            self._stats[name] = ProviderStats()
            logger.info(
                "Model '%s' initialized: provider=%s, type=%s, model=%s",
                name,
                provider_ref,
                provider_type,
                provider.get_model_name(),
            )
        except Exception as e:
            logger.error("Failed to initialize model '%s': %s", name, e)

    async def reload_provider(self) -> None:
        """配置变更后重新初始化所有 Provider。"""
        # 关闭旧 provider 的 httpx client
        for provider in self._providers.values():
            if hasattr(provider, "_client"):
                try:
                    await provider._client.aclose()  # noqa: SLF001
                except Exception as e:
                    logger.debug("Error closing provider client: %s", e)
        self._config.reload()
        await self.initialize()
        logger.info("LLMEngine reloaded: %d providers", len(self._providers))
