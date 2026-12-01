"""按初始化阶段拆分的 ``CrescentApp`` Mixin。

每个模块承载一个「层」的组件装配。方法体自 ``main.py`` 原样搬运，彼此之间只通过
宿主类的 ``self._components`` / ``self._config_path`` 共享状态，不各自持有实例属性——
因此拆分是**纯搬运**：任意 Mixin 单独看都能追溯到 ``main.py`` 的对应段落。

拆分理由：原 ``main.py`` 是 1115 行的单文件，入口类同时承担「进程级配置」「生命周期
编排」「七个层的装配」三类职责，阅读与定位成本高。

设计文档: docs/设计文档/项目概览.md, docs/设计文档/系统架构与数据流转.md
"""

from crescent.bootstrap.parts.adapters import AdapterStepsMixin
from crescent.bootstrap.parts.capability import CapabilityStepsMixin
from crescent.bootstrap.parts.execution import ExecutionStepsMixin, StreamEventSink
from crescent.bootstrap.parts.foundation import FoundationStepsMixin
from crescent.bootstrap.parts.lifecycle import LifecycleMixin
from crescent.bootstrap.parts.routing import RoutingStepsMixin
from crescent.bootstrap.parts.web import WebStepsMixin

__all__ = [
    "AdapterStepsMixin",
    "CapabilityStepsMixin",
    "ExecutionStepsMixin",
    "FoundationStepsMixin",
    "LifecycleMixin",
    "RoutingStepsMixin",
    "StreamEventSink",
    "WebStepsMixin",
]
