"""CrescentApp — 应用入口（骨架）。

初始化所有组件、注册依赖、启动服务。单进程 asyncio 架构，通过 uvicorn 启动 FastAPI。

本模块只保留**实例状态**与**初始化编排**；各层组件的装配方法按阶段拆分到
``bootstrap/parts/`` 的 Mixin（拆分为纯搬运，方法体与拆分前的 ``main.py`` 逐字一致）。

设计文档: docs/设计文档/项目概览.md, docs/设计文档/系统架构与数据流转.md
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from crescent.bootstrap.logging_setup import setup_logging
from crescent.bootstrap.parts import (
    AdapterStepsMixin,
    CapabilityStepsMixin,
    ExecutionStepsMixin,
    FoundationStepsMixin,
    LifecycleMixin,
    RoutingStepsMixin,
    WebStepsMixin,
)
from crescent.core.paths import PROJECT_ROOT

logger = logging.getLogger(__name__)


class CrescentApp(
    FoundationStepsMixin,
    CapabilityStepsMixin,
    ExecutionStepsMixin,
    RoutingStepsMixin,
    AdapterStepsMixin,
    WebStepsMixin,
    LifecycleMixin,
):
    """应用入口 — 初始化所有组件并启动服务。

    启动顺序:
        1. 加载 global_config.yaml → ConfigManager
        2. 初始化 EventBus
        3. 初始化 StorageManager（StateStore + AppendStore）
        4. 初始化 LLMEngine（LLMProvider）
        5. 初始化 MemoryStore
        6. 初始化 SkillManager / ToolManager
        7. 初始化 ContextManager / ContextPipeline / MemoryMaintainer / MemoryExtractor
        8. 初始化 PluginManager / ListenerManager
        9. 初始化 TaskRegistry / TaskQueue
        10. 初始化 TaskAgent
        11. 初始化 IntentResolver / SessionManager
        12. 初始化 NotificationManager / SchedulerAgent
        13. 创建 WebApp（FastAPI）
        14. 启动 ListenerManager.start_all()
        15. 启动 SchedulerAgent.start()
        16. 启动 uvicorn（FastAPI）

    关闭顺序:
        1. ListenerManager.stop_all()
        2. SchedulerAgent.stop()
        3. TaskQueue 等待当前任务完成或超时
    """

    def __init__(self, config_path: str = "config/global_config.yaml") -> None:
        p = Path(config_path)
        self._config_path = str(p if p.is_absolute() else PROJECT_ROOT / p)
        self._components: dict[str, Any] = {}
        self._app = None
        self._server: Any = None  # uvicorn.Server 引用（更新功能触发的优雅停机）

    def initialize(self) -> None:
        """初始化所有组件（按依赖顺序）。"""
        import time

        t0 = time.monotonic()
        logger.info("=== CrescentApp 初始化开始 ===")
        self._init_config()
        self._init_data_version()  # 数据格式版本校验（必须早于任何存储写入）
        self._init_event_bus()
        self._init_storage()
        self._init_default_workspaces()  # 新增：创建默认工作区
        self._init_llm_engine()
        self._init_capability_layer()
        self._init_execution_layer()
        self._init_routing_layer()
        self._init_system_sessions()  # 新建：确保 general 和 channel 会话存在
        self._init_io_layer()
        self._init_proactive_layer()
        self._init_mcp_client()  # 新增：提前建实例，纳入 Web 依赖快照
        self._init_updater()
        self._init_web()
        elapsed = time.monotonic() - t0
        logger.info(
            "=== CrescentApp 初始化完成, 耗时 %.2fs, 共 %d 个组件 ===",
            elapsed,
            len(self._components),
        )


def _enable_system_trust_store() -> None:
    """让 TLS 证书校验复用操作系统信任库（Windows 走 Schannel）。

    背景: CPython 在 Windows 上只被动枚举 ``ROOT`` / ``CA`` 证书存储，不会触发系统的
    按需根证书拉取，而 Schannel（curl、浏览器）会。因此站点换到新根时（如
    ``bots.qq.com`` 切到 GlobalSign Atlas 链），curl 能通而 Python 报
    ``CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate``。
    注入 truststore 后校验交由系统原生实现完成，二者行为一致，且随系统补根自愈。

    必须在任何 TLS 连接建立之前调用；缺少该依赖时仅告警降级，不阻断启动。
    """
    try:
        import truststore

        truststore.inject_into_ssl()
    except ImportError:  # pragma: no cover - 依赖缺失时的降级路径
        logger.warning("未安装 truststore，TLS 校验退回 Python 内置信任库（可能缺少系统根证书）")
    except Exception:  # pragma: no cover - 注入失败同样降级，不影响启动
        logger.exception("truststore 注入失败，TLS 校验退回 Python 内置信任库")


def main() -> None:
    """CLI 入口函数。"""
    setup_logging()
    _enable_system_trust_store()  # 早于 app.start()/initialize() 里的任何 TLS 连接
    app = CrescentApp()
    app.initialize()
    asyncio.run(app.start())
