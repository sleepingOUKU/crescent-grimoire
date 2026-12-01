"""ProviderRouterMixin — 按 purpose 路由 / 熔断降级 / 能力探测。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from crescent.core.llm_engine import LLMProvider

logger = logging.getLogger(__name__)


class ProviderRouterMixin:
    """purpose → provider 路由，含运行时熔断降级。"""

    # -- 运行时降级（熔断） --

    def _circuit_open(self, provider_name: str) -> bool:
        """判断 provider 是否处于熔断中（熔断期自动跳过，实现运行时降级）。

        冷却期结束后自动恢复（半开探测）：清除熔断标记与失败计数，
        允许下次调用重新探测 provider 可用性，避免恢复后一次失败立即再熔断。
        """
        import time as _time

        until = self._circuit_until.get(provider_name, 0.0)
        if until == 0.0:
            return False
        if _time.monotonic() < until:
            return True
        # 冷却期结束：半开探测，重置失败计数
        self._circuit_until.pop(provider_name, None)
        self._circuit_failures.pop(provider_name, None)
        return False

    def _record_call_success(self, provider_name: str) -> None:
        """调用成功：清除连续失败计数与熔断标记。"""
        self._circuit_failures.pop(provider_name, None)
        self._circuit_until.pop(provider_name, None)

    def _record_call_failure(self, provider_name: str) -> None:
        """调用失败：累计连续失败，达到阈值则熔断该 provider（触发降级）。"""
        import time as _time

        fails = self._circuit_failures.get(provider_name, 0) + 1
        self._circuit_failures[provider_name] = fails
        if fails >= self._circuit_threshold:
            if provider_name not in self._circuit_until:
                logger.warning(
                    "[LLM] provider '%s' 连续失败 %d 次，熔断 %.0fs（期间降级到备用 provider）",
                    provider_name,
                    fails,
                    self._circuit_cooldown,
                )
            self._circuit_until[provider_name] = _time.monotonic() + self._circuit_cooldown

    # -- 路由 --

    def _provider_candidates(self, purpose: str) -> list[tuple[str, LLMProvider]]:
        """返回该 purpose 的候选 provider 列表（按路由表配置序），跳过熔断/不可用者。

        严格显式路由：候选仅来自路由表中为该 purpose 显式配置的 provider 列表，
        不追加路由表之外的同 capability provider（不做隐式降级）。
        降级链必须在 llm_routing 中显式配置，否则失败即报错，
        避免调用落到未配置的模型导致配置与统计混乱。
        """
        routing_config = self._routing.get(purpose)
        if isinstance(routing_config, str):
            names = [routing_config]
        elif isinstance(routing_config, list) and routing_config:
            names = routing_config
        else:
            names = []

        ordered: list[str] = []
        seen: set[str] = set()
        for name in names:
            if name in self._providers and name not in seen:
                ordered.append(name)
                seen.add(name)

        return [(n, self._providers[n]) for n in ordered if self._provider_usable(n)]

    def _resolve_provider(self, purpose: str) -> LLMProvider:
        """根据 purpose 路由到对应 Provider，支持降级列表。

        Args:
            purpose: 用途标识（如 agent_loop、intent 等）

        Returns:
            可用的第一个 Provider，按配置顺序尝试。

        Raises:
            RuntimeError: 路由表未配置该 purpose 或配置的 Provider 均不可用。
        """
        candidates = self._provider_candidates(purpose)
        if candidates:
            return candidates[0][1]

        logger.error(
            "No available LLM providers for purpose '%s' (routing=%s, providers=%s). "
            "请在 llm_routing 中为该用途显式配置 provider（含降级列表）。",
            purpose,
            self._routing.get(purpose),
            list(self._providers),
        )
        raise RuntimeError(
            f"用途「{purpose}」未配置可用模型，"
            "请在 系统设置 → 用途路由 中为该用途添加模型"
        )

    def _get_provider_name(self, purpose: str) -> str:
        """获取 purpose 对应的 provider 名称。

        与 _resolve_provider 保持一致的路由解析逻辑。
        """
        candidates = self._provider_candidates(purpose)
        return candidates[0][0] if candidates else "unknown"

    def _provider_usable(self, provider_name: str) -> bool:
        """provider 是否可用：已初始化 + is_available() + 未处于熔断降级期。"""
        provider = self._providers.get(provider_name)
        return (
            provider is not None
            and provider.is_available()
            and not self._circuit_open(provider_name)
        )

    def _resolve_strict(self, purpose: str) -> LLMProvider | None:
        """严格路由：未配置或不可用时返回 None（不 fallback 到第一个 provider）。

        防止 embed/rerank 请求意外打到 chat 模型导致 4xx。
        """
        routing_config = self._routing.get(purpose)
        if isinstance(routing_config, str):
            provider_names = [routing_config]
        elif isinstance(routing_config, list) and routing_config:
            provider_names = routing_config
        else:
            return None
        for provider_name in provider_names:
            if self._provider_usable(provider_name):
                return self._providers[provider_name]
        return None

    def has_purpose(self, purpose: str) -> bool:
        """检查 purpose 是否显式配置了路由（不走 fallback）。

        用于知识库等可选功能的能力探测：未配置 embedding provider 时
        has_purpose("embedding") 返回 False，KnowledgeManager 自动禁用。
        """
        routing_config = self._routing.get(purpose)
        if isinstance(routing_config, str):
            provider_names = [routing_config]
        elif isinstance(routing_config, list) and routing_config:
            provider_names = routing_config
        else:
            return False
        return any(name in self._providers for name in provider_names)

    # -- 能力探测 --

    def get_active_provider(self, purpose: str = "agent_loop") -> LLMProvider | None:
        """返回指定用途的 Provider 实例。"""
        try:
            return self._resolve_provider(purpose)
        except RuntimeError:
            return None

    def supports_content_type(self, content_type: str, purpose: str = "agent_loop") -> bool:
        """检查指定用途的 Provider 是否支持该内容类型。"""
        try:
            provider = self._resolve_provider(purpose)
        except RuntimeError:
            return content_type == "text"
        return provider.supports_content_type(content_type)

    def supports_multimodal(self, purpose: str = "agent_loop") -> bool:
        """检查指定用途的 Provider 是否支持多模态输入。"""
        if not self._providers:
            return False
        try:
            provider = self._resolve_provider(purpose)
        except RuntimeError:
            return False
        return provider.supports_multimodal()

    def get_context_window(self, purpose: str = "agent_loop") -> int:
        """获取指定用途对应模型的上下文窗口大小。

        从模型/provider 配置的 context_window 字段读取，用于动态计算 token 预算。
        未配置时返回 0（= 未知），由调用方决定兜底策略并打日志——
        不再静默回退 128000（该兜底会把 200K 窗口的预算无声压低）。
        """
        provider_name = self._get_provider_name(purpose)
        cfg = self._providers_cfg.get(provider_name, {})
        window = int(cfg.get("context_window", 0) or 0)
        if not window:
            # get_context_window 每次构建上下文都会被调用，未配置时按 provider
            # 只警告一次（信号保留、不刷屏）。
            warned = getattr(self, "_ctx_window_warned", None)
            if warned is None:
                warned = set()
                self._ctx_window_warned = warned
            if provider_name not in warned:
                warned.add(provider_name)
                logger.warning(
                    "[LLM] 模型 %s 未配置 context_window，上下文窗口未知"
                    "（请在 models/providers 条目补充）",
                    provider_name,
                )
        return window

    def get_tool_dialect(self, purpose: str = "agent_loop"):
        """决议指定用途的工具协议方言（生成侧）。

        按该 purpose 当前路由到的模型名，经 DialectRegistry 完成
        「精确模型名 > 模型族前缀 > 默认方言」三级决议；
        路由配置见 config/tool_dialects.json。
        """
        from crescent.core.tool_dialects import DialectRegistry

        model_name = None
        try:
            provider = self._resolve_provider(purpose)
            model_name = provider.get_model_name()
        except RuntimeError:
            pass
        return DialectRegistry.get().resolve(model_name)

    def get_last_usage(self, purpose: str = "agent_loop") -> dict[str, int]:
        """获取最近一次 LLM 调用的 token 用量。

        P2-4: 优先读取 LLMEngine 记录的「实际成功 provider」(`_last_provider_name`)，
        降级发生时不再返回未执行候选的陈旧数据；无记录时回落按路由解析的首个候选。
        """
        default_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        try:
            last_name = getattr(self, "_last_provider_name", None)
            if last_name and last_name in self._providers:
                return getattr(self._providers[last_name], "_last_usage", default_usage)
            provider = self._resolve_provider(purpose)
            return getattr(provider, "_last_usage", default_usage)
        except Exception:
            return default_usage

    def get_last_finish_reason(self, purpose: str = "agent_loop") -> str:
        """获取最近一次 LLM 调用的 finish_reason（"stop" / "length" / "tool_calls"…）。

        与 :meth:`get_last_usage` 同源（同一「实际成功 provider」），供 text 方言
        路径观测服务端截断：结构化原生路径已有聚合器持有 finish_reason，text 路径
        只能从这里取（docs/设计文档/执行层.md）。
        """
        try:
            last_name = getattr(self, "_last_provider_name", None)
            if last_name and last_name in self._providers:
                return getattr(self._providers[last_name], "_last_finish_reason", "") or ""
            provider = self._resolve_provider(purpose)
            return getattr(provider, "_last_finish_reason", "") or ""
        except Exception:
            return ""

    def is_available(self) -> bool:
        """检查是否有任何可用的 provider。"""
        for provider in self._providers.values():
            if provider.is_available():
                return True
        return False
