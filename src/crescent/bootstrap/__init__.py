"""CrescentApp 应用装配包。

对外公开的入口：``CrescentApp``（应用）、``main``（CLI）、``setup_logging``（进程级日志）、
``StreamEventSink``（流式事件接收端协议）与 ``PROJECT_ROOT``。

目录约定：
- ``app.py``          — 实例状态与初始化编排（唯一持有 ``self._components`` 的地方）
- ``logging_setup.py``— 进程级日志初始化，与 ``CrescentApp`` 无耦合
- ``parts/``          — 按阶段拆分的 ``CrescentApp`` Mixin

``crescent.main`` 仍是等价的兼容入口（供既有 ``tests/`` / ``scripts/`` 与
``python -m crescent.main`` 使用），新代码请直接从本包导入。
"""

from crescent.bootstrap.app import CrescentApp, main
from crescent.bootstrap.logging_setup import load_config_dict, setup_logging
from crescent.bootstrap.parts import StreamEventSink
from crescent.core.paths import PROJECT_ROOT

__all__ = [
    "CrescentApp",
    "PROJECT_ROOT",
    "StreamEventSink",
    "load_config_dict",
    "main",
    "setup_logging",
]
