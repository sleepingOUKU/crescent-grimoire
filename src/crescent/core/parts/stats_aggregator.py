"""StatsAggregatorMixin — 统计聚合 / 用量记录。"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class StatsAggregatorMixin:
    """LLM 调用统计聚合（UsageTracker 优先，内存 ProviderStats 回退）。"""

    def get_stats(self) -> dict[str, Any]:
        """返回按 provider 分组的调用统计 + 汇总。

        优先从 UsageTracker 获取今日持久化数据，回退到内存 ProviderStats。
        """
        # 优先使用 UsageTracker（持久化数据）
        if self._usage_tracker:
            providers = self._usage_tracker.get_today_stats()
            summary = self._usage_tracker.get_today_summary()
            return {
                "providers": providers,
                **summary,
            }

        # 回退：纯内存统计
        result: list[dict] = []
        for name, provider in self._providers.items():
            if name in self._stats:
                result.append(self._stats[name].to_dict(name, provider.get_model_name()))

        # 汇总统计
        total_calls = sum(s.call_count for s in self._stats.values())
        total_success = sum(s.success_count for s in self._stats.values())
        total_fail = sum(s.fail_count for s in self._stats.values())
        all_latencies: list[float] = []
        for s in self._stats.values():
            all_latencies.extend(s.latencies)
        if all_latencies:
            sorted_lat = sorted(all_latencies)
            p50 = sorted_lat[len(sorted_lat) // 2]
            p95_idx = int(len(sorted_lat) * 0.95)
            p95 = sorted_lat[min(p95_idx, len(sorted_lat) - 1)]
        else:
            p50 = p95 = 0.0

        return {
            "providers": result,
            "total_call_count": total_calls,
            "total_success": total_success,
            "total_fail": total_fail,
            "success_rate": round(total_success / total_calls, 4) if total_calls > 0 else 1.0,
            "p50_first_token_ms": round(p50, 1),
            "p95_first_token_ms": round(p95, 1),
            "total_tokens": sum(s.total_tokens for s in self._stats.values()),
            "total_cache_hit_tokens": sum(s.cache_hit_tokens for s in self._stats.values()),
            "cache_hit_rate": (
                round(
                    sum(s.cache_hit_tokens for s in self._stats.values())
                    / sum(s.prompt_tokens for s in self._stats.values()),
                    4,
                )
                if sum(s.prompt_tokens for s in self._stats.values()) > 0
                else 0.0
            ),
        }

    def _record_usage(
        self,
        provider_name: str,
        model_name: str,
        purpose: str,
        success: bool,
        first_token_ms: float,
        total_ms: float,
        usage: dict[str, int],
    ) -> None:
        """将调用记录写入 UsageTracker（fire-and-forget，不阻塞主流程）。"""
        if not self._usage_tracker:
            return
        import asyncio

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(
                self._usage_tracker.record(
                    provider=provider_name,
                    model=model_name,
                    purpose=purpose,
                    success=success,
                    first_token_ms=first_token_ms,
                    total_ms=total_ms,
                    prompt_tokens=usage.get("prompt_tokens", 0),
                    completion_tokens=usage.get("completion_tokens", 0),
                    total_tokens=usage.get("total_tokens", 0),
                    cache_hit_tokens=usage.get("cache_hit_tokens", 0),
                    cache_miss_tokens=usage.get("cache_miss_tokens", 0),
                )
            )
        except RuntimeError:
            # 无事件循环时跳过（如测试环境）
            pass
