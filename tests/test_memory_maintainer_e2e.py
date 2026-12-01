"""MemoryMaintainer 端到端集成测试。

会话消息压缩/归档已随 append-only 改造移除
（docs/实现细节/定时任务与主动聊天机制详解.md §3.5.1），
保留记忆结算（节点 ②）与周期任务的端到端验证。

这里用**真实 StorageManager**（临时目录 + SQLite）：记忆条目已迁入
``crescent.db`` 的 ``memory`` 表（25 号方案 §9.6），旧的 JSONL 假存储
已无法覆盖「批量 UPDATE / 归档」这两条真实路径。
"""

import asyncio
import tempfile
from datetime import datetime, timedelta

import pytest

from crescent.capability.memory.maintainer import MemoryMaintainer
from crescent.core.event_bus import EventBus, EventType
from crescent.models.context import CompressionConfig
from crescent.models.memory import STATUS_ACTIVE, STATUS_ARCHIVED, MemoryEntry
from crescent.storage.storage_manager import StorageManager


class MockLLMEngine:
    """模拟 LLM Engine（结算路径不调用，仅满足构造签名）。"""

    def __init__(self) -> None:
        self.call_count = 0

    async def chat(self, messages: list, purpose: str | None = None) -> str:
        """模拟 LLM 调用。"""
        self.call_count += 1
        await asyncio.sleep(0.01)  # 模拟网络延迟
        return "[]"


@pytest.fixture
def temp_dir() -> str:
    """创建临时目录。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield tmpdir


@pytest.fixture
def storage_manager(temp_dir: str):
    """创建真实 StorageManager（临时目录下的 SQLite 权威源）。"""
    storage = StorageManager(base_dir=temp_dir)
    yield storage
    storage.close()


@pytest.fixture
def llm_engine() -> MockLLMEngine:
    """创建模拟的 LLM Engine。"""
    return MockLLMEngine()


@pytest.fixture
def event_bus() -> EventBus:
    """创建真实的 EventBus。"""
    return EventBus()


@pytest.fixture
def config() -> CompressionConfig:
    """创建压缩配置。"""
    return CompressionConfig()


@pytest.fixture
def compressor(
    storage_manager: StorageManager,
    llm_engine: MockLLMEngine,
    event_bus: EventBus,
    config: CompressionConfig,
) -> MemoryMaintainer:
    """创建 MemoryMaintainer 实例。"""
    return MemoryMaintainer(storage_manager, llm_engine, event_bus, config)


class TestMemoryMaintainerE2E:
    """端到端集成测试套件。"""

    @pytest.mark.asyncio
    async def test_idle_session_settles_memory(
        self,
        compressor: MemoryMaintainer,
        storage_manager: StorageManager,
        event_bus: EventBus,
    ) -> None:
        """空闲会话触发结算：weight / freq / settled_at 落盘，条目仍在生效。"""
        compressor.register()

        user_id = "test_user_001"
        await storage_manager.append_memory_entry(
            user_id,
            MemoryEntry(type="fact", key="mem_1", value="用户喜欢咖啡", importance=5),
        )

        # 触发 SESSION_IDLE 事件
        await event_bus.publish(EventType.SESSION_IDLE, {"user_id": user_id})
        await asyncio.sleep(0.1)

        entries = await storage_manager.get_user_memory(user_id)
        assert [e["key"] for e in entries] == ["mem_1"]
        entry = entries[0]
        assert entry["status"] == STATUS_ACTIVE
        assert entry["settled_at"]  # 结算已写回
        assert entry["weight"] == 5  # 未命中 → freq 贴近 importance 先验 → 档位不变

    @pytest.mark.asyncio
    async def test_idle_session_archives_zero_hit_stale(
        self,
        compressor: MemoryMaintainer,
        storage_manager: StorageManager,
        event_bus: EventBus,
    ) -> None:
        """零命中超期（freq<0.05 且 R≥20 且 90 天无命中）在空闲时被归档。"""
        compressor.register()

        user_id = "test_user_002"
        stale = (datetime.now() - timedelta(days=200)).isoformat()
        await storage_manager.append_memory_entry(
            user_id,
            MemoryEntry(
                type="fact",
                key="mem_stale",
                value="很久以前提过的事",
                importance=1,
                exposure_strength=30.0,
                ts=stale,
                last_hit_at=stale,
            ),
        )

        await event_bus.publish(EventType.SESSION_IDLE, {"user_id": user_id})
        await asyncio.sleep(0.1)

        entries = await storage_manager.get_user_memory(user_id)
        assert entries[0]["status"] == STATUS_ARCHIVED
        assert entries[0]["invalidate_reason"] == "decayed"
        assert entries[0]["invalidated_at"]

    @pytest.mark.asyncio
    async def test_periodic_cleanup_integration(
        self,
        compressor: MemoryMaintainer,
    ) -> None:
        """测试定期清理任务的集成。"""
        # 启动定期任务
        compressor.start_periodic_cleanup()

        # 验证任务已启动
        assert compressor._periodic_task is not None
        assert not compressor._periodic_task.done()

        # 运行一小段时间
        await asyncio.sleep(0.1)

        # 停止定期任务
        await compressor.stop_periodic_cleanup()

        # 验证任务已停止
        assert compressor._periodic_task.done()


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
