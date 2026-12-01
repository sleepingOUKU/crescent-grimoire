"""LLMEngine 拆分后的领域 Mixins（docs/审查与方案/未实现项重构方案.md E5）。

- provider_factory.py          Provider 实例化 / 路由表加载 / 热重载
- provider_router.py           按 purpose 路由 / 熔断降级 / 能力探测
- stats_aggregator.py          统计聚合 / 用量记录
- segment_id_allocator.py      段 ID 单调分配器（native 双事件源共享）
- native_stream_aggregator.py  原生 tool_call 流式聚合器（native 方言）
- llm_call_trace.py            请求级调用追踪（单行 JSON 落独立文件，排查缓存命中）
"""

from crescent.core.parts.native_stream_aggregator import NativeStreamAggregator
from crescent.core.parts.provider_factory import ProviderFactoryMixin
from crescent.core.parts.provider_router import ProviderRouterMixin
from crescent.core.parts.segment_id_allocator import SegmentIdAllocator
from crescent.core.parts.stats_aggregator import StatsAggregatorMixin

__all__ = [
    "ProviderFactoryMixin",
    "ProviderRouterMixin",
    "StatsAggregatorMixin",
    "SegmentIdAllocator",
    "NativeStreamAggregator",
]
