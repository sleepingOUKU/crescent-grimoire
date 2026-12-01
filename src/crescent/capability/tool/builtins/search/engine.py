"""统一搜索引擎 — 链编排 + 自动降级 + 熔断。

引擎只依赖 SEARCH_PROVIDER_REGISTRY 与配置，不 import 任何具体 provider；
每个 provider 独立实现、互不影响，配置字段由各 provider 的 meta 声明。
"""

from __future__ import annotations

import logging
import time
from typing import Any

from .base import SearchProvider, SearchResponse
from .registry import SEARCH_PROVIDER_REGISTRY

logger = logging.getLogger(__name__)

def _default_chain() -> list[str]:
    """默认降级链：由注册表动态推导 —— 所有内置（无需配置）的 provider 兜底。

    新增内置搜索源时无需改动此处。
    """
    return [name for name, cls in SEARCH_PROVIDER_REGISTRY.items() if cls.meta.builtin]

# ── 熔断状态（模块级共享）──
# SearchEngine 每次工具调用都新建实例，实例级状态会丢失，
# 因此熔断计数/冷却截止时间放在模块级，按 provider 名共享。
_CIRCUIT_UNTIL: dict[str, float] = {}
_CIRCUIT_FAILURES: dict[str, int] = {}

_DEFAULT_FAILURE_THRESHOLD = 3
_DEFAULT_COOLDOWN_SECONDS = 300.0


def reset_circuit_state() -> None:
    """清空熔断状态（测试用）。"""
    _CIRCUIT_UNTIL.clear()
    _CIRCUIT_FAILURES.clear()


class SearchEngine:
    """统一搜索引擎：按 chain 顺序尝试，失败自动降级，连续失败触发熔断。"""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        """使用 search 段配置初始化引擎。

        配置格式:
            {
                "chain": ["tavily", "doubao", "bing_cn", "baidu"],
                "timeout": 10,
                "circuit": {"failure_threshold": 3, "cooldown_seconds": 300},
                "providers": {
                    "tavily": {"enabled": true, "api_key": "..."}
                }
            }
        """
        self._config = config or {}
        chain, providers_cfg = self._resolve_chain_and_providers(self._config)
        self._chain = chain
        self._providers_cfg = providers_cfg
        self._candidates: list[SearchProvider] = self._build_candidates()

        circuit_cfg = self._config.get("circuit") or {}
        self._circuit_threshold = int(
            circuit_cfg.get("failure_threshold", _DEFAULT_FAILURE_THRESHOLD)
        )
        self._circuit_cooldown = float(
            circuit_cfg.get("cooldown_seconds", _DEFAULT_COOLDOWN_SECONDS)
        )

    # ── 配置解析 ──

    @staticmethod
    def _resolve_chain_and_providers(
        config: dict[str, Any],
    ) -> tuple[list[str], dict[str, dict]]:
        """解析 chain 与 providers 配置。"""
        chain = list(config.get("chain") or [])
        providers = {
            name: (cfg if isinstance(cfg, dict) else {})
            for name, cfg in (config.get("providers") or {}).items()
        }
        if not chain:
            chain = _default_chain()
        return chain, providers

    def _build_candidates(self) -> list[SearchProvider]:
        """按 chain 顺序实例化可用 provider（跳过禁用 / 未配置的）。"""
        candidates: list[SearchProvider] = []
        seen: set[str] = set()

        for name in self._chain:
            if name in seen:
                continue
            seen.add(name)

            cls = SEARCH_PROVIDER_REGISTRY.get(name)
            if cls is None:
                logger.warning("未知的搜索 provider: %s（可用: %s）",
                               name, list(SEARCH_PROVIDER_REGISTRY.keys()))
                continue

            cfg = dict(self._providers_cfg.get(name) or {})
            # 全局超时注入各 provider（provider 自身可覆盖）
            cfg.setdefault("timeout", self._config.get("timeout", 10))

            provider = cls(cfg)
            # 启用状态：内置兜底默认启用，API 类 provider 需显式启用
            enabled = cfg.get("enabled", cls.meta.builtin)
            if not enabled:
                logger.debug("搜索 provider %s 未启用，跳过", name)
                continue
            if not provider.is_configured():
                logger.debug("搜索 provider %s 配置不完整，跳过", name)
                continue
            candidates.append(provider)

        return candidates

    # ── 熔断 ──

    def _circuit_open(self, name: str) -> bool:
        """是否处于熔断冷却期；冷却结束自动半开（清标记允许探测）。"""
        until = _CIRCUIT_UNTIL.get(name, 0.0)
        if until == 0.0:
            return False
        if time.monotonic() < until:
            return True
        _CIRCUIT_UNTIL.pop(name, None)
        _CIRCUIT_FAILURES.pop(name, None)
        return False

    def _record_success(self, name: str) -> None:
        _CIRCUIT_FAILURES.pop(name, None)
        _CIRCUIT_UNTIL.pop(name, None)

    def _record_failure(self, name: str) -> None:
        fails = _CIRCUIT_FAILURES.get(name, 0) + 1
        _CIRCUIT_FAILURES[name] = fails
        if fails >= self._circuit_threshold and name not in _CIRCUIT_UNTIL:
            logger.warning(
                "[Search] provider '%s' 连续失败 %d 次，熔断 %.0fs（期间降级到后续 provider）",
                name, fails, self._circuit_cooldown,
            )
            _CIRCUIT_UNTIL[name] = time.monotonic() + self._circuit_cooldown

    # ── 搜索 ──

    async def search(self, query: str, max_results: int = 5) -> SearchResponse:
        """按链顺序搜索，失败/无结果自动降级到下一个 provider。

        Raises:
            RuntimeError: 所有 provider 均失败。
        """
        errors: list[str] = []

        for provider in self._candidates:
            if self._circuit_open(provider.name):
                logger.debug("搜索 provider %s 处于熔断冷却期，跳过", provider.name)
                errors.append(f"{provider.name}: circuit open")
                continue

            try:
                logger.debug("Trying search provider: %s", provider.name)
                response = await provider.search(query, max_results)

                if response.results:
                    self._record_success(provider.name)
                    logger.info(
                        "Search successful via %s: %d results for '%s'",
                        provider.name,
                        len(response.results),
                        query[:50],
                    )
                    return response
                else:
                    # 无结果不算故障（不计入熔断），仅降级尝试下一个
                    logger.debug("Provider %s returned no results", provider.name)

            except Exception as e:
                self._record_failure(provider.name)
                error_msg = f"{provider.name}: {e}"
                logger.warning("Search provider %s failed: %s", provider.name, e)
                errors.append(error_msg)
                continue

        # 全部失败
        error_details = "; ".join(errors)
        raise RuntimeError(
            f"All search backends failed for query '{query}'. Errors: {error_details}"
        )

    @property
    def available_backends(self) -> list[str]:
        """当前参与降级链的 provider 名（按顺序）。"""
        return [p.name for p in self._candidates]
