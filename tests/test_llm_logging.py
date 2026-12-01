#!/usr/bin/env python3
"""测试 LLM 对话日志功能"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import httpx
import pytest

from crescent.capability.context.context_manager import ContextManager
from crescent.capability.context.memory_store import MemoryStore
from crescent.capability.context.pipeline import ContextPipeline
from crescent.capability.context.registry import ContextRegistry
from crescent.capability.context.strategies import register_strategies
from crescent.capability.extension.plugin_manager import PluginManager
from crescent.capability.skill.skill_manager import SkillManager
from crescent.capability.tool.tool_filter import ToolFilter
from crescent.capability.tool.tool_manager import ToolManager
from crescent.capability.tool.tool_registry import ToolRegistry
from crescent.core.config_manager import ConfigManager
from crescent.core.event_bus import EventBus
from crescent.core.llm_engine import LLMEngine
from crescent.execution.task_agent import TaskAgent
from crescent.execution.task_registry import TaskRegistry
from crescent.models.task import Task, TaskStatus
from crescent.storage.file_stores import FileAppendStore, FileStateStore
from crescent.storage.storage_manager import StorageManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_CONFIG_PATH = _PROJECT_ROOT / "config" / "global_config.json"


def _llm_reachable(config: ConfigManager) -> bool:
    llm_cfg = config.get_llm_config() or {}
    base_url = llm_cfg.get("base_url")
    if not base_url:
        return False
    try:
        httpx.get(base_url, timeout=2.0)
        return True
    except Exception:
        return False


@pytest.mark.asyncio
async def test_llm_logging(tmp_path):
    if os.environ.get("CRESCENT_RUN_LIVE_LLM") != "1":
        pytest.skip("manual live LLM test; set CRESCENT_RUN_LIVE_LLM=1 to run")
    if not _CONFIG_PATH.exists():
        pytest.skip("全局配置不存在，跳过 LLM 日志测试")

    config = ConfigManager(str(_CONFIG_PATH))
    config.load()
    if not config.get_llm_config():
        pytest.skip("未配置 LLM，跳过 LLM 日志测试")
    if not _llm_reachable(config):
        pytest.skip("LLM 服务不可达，跳过 LLM 日志测试")

    state_store = FileStateStore(str(tmp_path))
    append_store = FileAppendStore(str(tmp_path))
    storage = StorageManager(state_store, append_store, base_dir=str(tmp_path))
    event_bus = EventBus()
    plugin_mgr = PluginManager()

    llm_engine = LLMEngine(config)
    await llm_engine.initialize()

    memory_store = MemoryStore()
    tool_registry = ToolRegistry()
    tool_filter = ToolFilter(tool_registry)
    tool_mgr = ToolManager(
        tool_registry,
        tool_filter,
        event_bus,
        data_dir=str(tmp_path),
        storage_manager=storage,
    )
    skill_mgr = SkillManager([], event_bus)
    compression_config = config.get_compression_config()
    context_mgr = ContextManager(
        storage,
        memory_store,
        config_manager=config,
        skill_manager=skill_mgr,
        tool_manager=tool_mgr,
        config=compression_config,
        llm_engine=llm_engine,
    )
    context_registry = ContextRegistry()
    register_strategies(
        context_registry,
        context_manager=context_mgr,
        llm_engine=llm_engine,
        config=compression_config,
        storage_manager=storage,
    )
    context_pipeline = ContextPipeline(context_registry, default_mode="task")

    task_agent = TaskAgent(
        llm_engine=llm_engine,
        context_manager=context_mgr,
        context_pipeline=context_pipeline,
        tool_manager=tool_mgr,
        plugin_manager=plugin_mgr,
        task_registry=TaskRegistry(),
        storage_manager=storage,
        event_bus=event_bus,
    )

    task = Task(
        workspace_id="default",
        task_id="test-llm-log-001",
        user_id="test-user",
        session_id="test-session",
        description="创建一个定时提醒：晚上10点喂猫",
        status=TaskStatus.PENDING,
    )

    events = []
    async for event in task_agent._execute_loop_stream(
        task, loop_index=0, interventions=[], cancel_event=None
    ):
        events.append(event)

    assert events, "AgentLoop 未产生任何事件"
