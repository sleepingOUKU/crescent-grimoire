#!/usr/bin/env python3
"""ContextPipeline / ContextRegistry / BaseContextStrategy 测试。

设计文档: docs/审查与方案/上下文管线架构方案.md §3

覆盖「统一入口 + 父类 + 注册表」三层：模式解析、回退、委托调用。
``BaseContextStrategy.assemble`` 已是模板方法（build_context → check_and_compress），
故假策略只需实现 ``meta`` 与 ``build_context``。
"""

from __future__ import annotations

import pytest

from crescent.capability.context.base import BaseContextStrategy, StrategyMeta
from crescent.capability.context.pipeline import ContextPipeline
from crescent.capability.context.registry import ContextRegistry
from crescent.models.context import AssembledContext
from crescent.models.task import Task


class FakeStrategy(BaseContextStrategy):
    """记录调用的假策略。"""

    def __init__(self, mode: str, prompt: str = "p") -> None:
        super().__init__()
        self._mode = mode
        self._prompt = prompt
        self.calls: list[tuple[Task, list[str] | None]] = []

    @property
    def meta(self) -> StrategyMeta:
        return StrategyMeta(mode=self._mode, display_name=self._mode.upper())

    async def build_context(
        self, task: Task, interventions: list[str] | None = None
    ) -> AssembledContext:
        self.calls.append((task, interventions))
        return AssembledContext(prompt=self._prompt, token_estimate=1)


def _task(**metadata) -> Task:
    return Task(
        task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1",
        description="d", metadata=metadata,
    )


class TestContextRegistry:
    def test_register_and_get(self):
        registry = ContextRegistry()
        strategy = FakeStrategy("task")
        registry.register(strategy)
        assert registry.get("task") is strategy
        assert registry.get("chat") is None
        assert registry.list_modes() == ["task"]
        assert "task" in registry and len(registry) == 1

    def test_register_empty_mode_rejected(self):
        registry = ContextRegistry()
        with pytest.raises(ValueError, match="meta.mode"):
            registry.register(FakeStrategy(""))

    def test_duplicate_register_overwrites(self, caplog):
        registry = ContextRegistry()
        first, second = FakeStrategy("task"), FakeStrategy("task")
        registry.register(first)
        with caplog.at_level("WARNING"):
            registry.register(second)
        assert registry.get("task") is second
        assert any("覆盖" in r.message for r in caplog.records)

    def test_unregister(self):
        registry = ContextRegistry()
        registry.register(FakeStrategy("task"))
        assert registry.unregister("task") is True
        assert registry.unregister("task") is False
        assert registry.list_modes() == []


class TestContextPipelineResolve:
    def test_metadata_mode_wins_over_default(self):
        registry = ContextRegistry()
        task_s, chat_s = FakeStrategy("task"), FakeStrategy("chat")
        registry.register(task_s)
        registry.register(chat_s)
        pipeline = ContextPipeline(registry, default_mode="task")
        assert pipeline.resolve(_task(compression_mode="chat")) is chat_s
        assert pipeline.mode_of(_task(compression_mode="chat")) == "chat"

    def test_falls_back_to_default_when_metadata_absent(self):
        registry = ContextRegistry()
        task_s = FakeStrategy("task")
        registry.register(task_s)
        pipeline = ContextPipeline(registry, default_mode="task")
        assert pipeline.resolve(_task()) is task_s

    def test_unknown_mode_falls_back_to_default_with_warning(self, caplog):
        registry = ContextRegistry()
        task_s = FakeStrategy("task")
        registry.register(task_s)
        pipeline = ContextPipeline(registry, default_mode="task")
        with caplog.at_level("WARNING"):
            resolved = pipeline.resolve(_task(compression_mode="nope"))
        assert resolved is task_s
        assert any("未注册" in r.message for r in caplog.records)

    def test_unknown_mode_warns_only_once(self, caplog):
        """chat 策略未落地时 IM 任务每轮都命中回退，告警只应打一次。"""
        registry = ContextRegistry()
        task_s = FakeStrategy("task")
        registry.register(task_s)
        pipeline = ContextPipeline(registry, default_mode="task")
        with caplog.at_level("WARNING"):
            pipeline.resolve(_task(compression_mode="chat"))
            pipeline.resolve(_task(compression_mode="chat"))
        assert len([r for r in caplog.records if "未注册" in r.message]) == 1

    def test_no_strategy_at_all_raises(self):
        pipeline = ContextPipeline(ContextRegistry(), default_mode="task")
        with pytest.raises(KeyError, match="无可用上下文策略"):
            pipeline.resolve(_task())

    def test_mode_resolver_takes_precedence(self):
        registry = ContextRegistry()
        task_s, chat_s = FakeStrategy("task"), FakeStrategy("chat")
        registry.register(task_s)
        registry.register(chat_s)
        pipeline = ContextPipeline(
            registry, default_mode="task", mode_resolver=lambda task: "chat"
        )
        assert pipeline.resolve(_task()) is chat_s

    def test_mode_resolver_exception_falls_back(self, caplog):
        registry = ContextRegistry()
        task_s = FakeStrategy("task")
        registry.register(task_s)

        def _boom(task):
            raise RuntimeError("storage down")

        pipeline = ContextPipeline(registry, default_mode="task", mode_resolver=_boom)
        with caplog.at_level("ERROR"):
            assert pipeline.resolve(_task()) is task_s
        assert any("mode_resolver" in r.message for r in caplog.records)

    def test_mode_resolver_returning_none_defers_to_metadata(self):
        registry = ContextRegistry()
        task_s, chat_s = FakeStrategy("task"), FakeStrategy("chat")
        registry.register(task_s)
        registry.register(chat_s)
        pipeline = ContextPipeline(
            registry, default_mode="task", mode_resolver=lambda task: None
        )
        assert pipeline.resolve(_task(compression_mode="chat")) is chat_s


class TestContextPipelineAssemble:
    @pytest.mark.asyncio
    async def test_assemble_delegates_to_resolved_strategy(self):
        registry = ContextRegistry()
        strategy = FakeStrategy("task", prompt="组装结果")
        registry.register(strategy)
        pipeline = ContextPipeline(registry, default_mode="task")
        task = _task()

        result = await pipeline.assemble(task, interventions=["停一下"])

        assert result.prompt == "组装结果"
        assert strategy.calls == [(task, ["停一下"])]

    @pytest.mark.asyncio
    async def test_assemble_passes_none_interventions_by_default(self):
        registry = ContextRegistry()
        strategy = FakeStrategy("task")
        registry.register(strategy)
        pipeline = ContextPipeline(registry, default_mode="task")
        await pipeline.assemble(_task())
        assert strategy.calls[0][1] is None
