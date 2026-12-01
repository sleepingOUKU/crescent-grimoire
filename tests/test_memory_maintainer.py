"""MemoryMaintainer 单元测试。

测试记忆维护器的核心功能（原「异步压缩器」，与上下文压缩无关；会话消息归档/摘要
任务已随 append-only 改造移除，见 docs/实现细节/定时任务与主动聊天机制详解.md §3.5.1）：

1. 事件监听器注册
2. settle_user / settle_workspace — 权重派生结算 + 归档（节点 ②）
3. cleanup_queue — 队列清理
4. 定期触发机制
5. 合并产物的来源继承与记账累加（节点 ③）

口径见 docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.2 / §9.4。
"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from crescent.capability.memory.maintainer import ConsolidationPlan, MemoryMaintainer
from crescent.models.context import CompressionConfig


def _plan(merges=None, conflicts=None) -> ConsolidationPlan:
    """构造一次 LLM 复核产出（合并组 + 冲突组，docs §11.1 #3）。"""
    return ConsolidationPlan(merges=list(merges or []), conflicts=list(conflicts or []))


def _entry(**overrides) -> dict:
    """构造一条记忆条目（默认：活跃、importance 3）。"""
    base = {
        "key": "mem_1",
        "type": "fact",
        "value": "用户喜欢咖啡",
        "scope": "user",
        "status": "active",
        "importance": 3,
        "weight": 3,
        "ts": datetime.now().isoformat(),
        "source_task_ids": [],
        "source_session_ids": [],
    }
    base.update(overrides)
    return base


class MockStorageManager:
    """模拟 StorageManager，提供记忆池读写 / 记账 / 归档的方法签名。"""

    def __init__(self, entries: list[dict] | None = None) -> None:
        self.entries: list[dict] = entries if entries is not None else [_entry()]
        self.patched: list[dict] = []
        self.archived: list[tuple[list[str], str]] = []
        self.appended: list = []
        self.embedded: list[tuple[str, list[float], str]] = []
        self.queued_archives: int = 0

    async def get_user_memory(self, user_id: str) -> list[dict]:
        return self.entries

    async def get_workspace_memory(self, workspace_id: str) -> list[dict]:
        return []

    async def patch_memory_entries(self, patches: list[dict]) -> int:
        self.patched.extend(patches)
        return len(patches)

    async def archive_memory_entries(self, keys: list[str], reason: str, status: str = "") -> int:
        self.archived.append((list(keys), reason))
        return len(keys)

    async def append_memory_entry(self, user_id: str, entry, workspace_id=None) -> None:
        self.appended.append(entry)

    async def set_memory_embedding(self, key: str, embedding, model: str = "") -> bool:
        self.embedded.append((key, list(embedding or []), model))
        return True

    async def archive_queue(self) -> None:
        self.queued_archives += 1


class MockLLMEngine:
    """模拟 LLMEngine（结算路径不调用 LLM；合并路径返回构造的 JSON）。"""

    def __init__(self, response: str = "[]") -> None:
        self.response = response
        self.call_count = 0

    async def chat(self, messages: list, purpose: str | None = None) -> str:
        self.call_count += 1
        return self.response

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """模拟批量向量化（固定 3 维，只看「补算是否发生」）。"""
        return [[0.1, 0.2, 0.3] for _ in texts]


class MockEventBus:
    """模拟 EventBus，记录订阅和发布事件。"""

    def __init__(self) -> None:
        self.subscribers: dict = {}
        self.published_events: list[tuple] = []

    def subscribe(self, event_type, callback) -> None:
        if event_type not in self.subscribers:
            self.subscribers[event_type] = []
        self.subscribers[event_type].append(callback)

    async def publish(self, event_type, data: dict | None = None) -> None:
        self.published_events.append((event_type, data))

    def get_subscribers(self, event_type):
        return self.subscribers.get(event_type, [])


class TestMemoryMaintainer:
    """MemoryMaintainer 单元测试套件。"""

    @pytest.fixture
    def storage_manager(self) -> MockStorageManager:
        return MockStorageManager()

    @pytest.fixture
    def llm_engine(self) -> MockLLMEngine:
        return MockLLMEngine()

    @pytest.fixture
    def event_bus(self) -> MockEventBus:
        return MockEventBus()

    @pytest.fixture
    def config(self) -> CompressionConfig:
        return CompressionConfig()

    @pytest.fixture
    def compressor(
        self,
        storage_manager: MockStorageManager,
        llm_engine: MockLLMEngine,
        event_bus: MockEventBus,
        config: CompressionConfig,
    ) -> MemoryMaintainer:
        return MemoryMaintainer(storage_manager, llm_engine, event_bus, config)

    # ===== 测试 1: 事件监听器注册 =====
    @pytest.mark.asyncio
    async def test_register_listeners(
        self,
        compressor: MemoryMaintainer,
        event_bus: MockEventBus,
    ) -> None:
        """测试事件监听器正确注册（归档任务移除后仅订阅 SESSION_IDLE）。"""
        from crescent.core.event_bus import EventType

        compressor.register()

        # AGENT_LOOP_END 空壳订阅已移除（docs/审查与方案/未实现项重构方案.md G4 删除假功能）
        # AGENT_TASK_END 订阅已随归档/摘要任务移除（docs/实现细节/定时任务与主动聊天机制详解.md）
        assert len(event_bus.get_subscribers(EventType.AGENT_TASK_END)) == 0
        assert len(event_bus.get_subscribers(EventType.SESSION_IDLE)) == 1

    # ===== 测试 2: settle_user（权重派生结算） =====
    @pytest.mark.asyncio
    async def test_settle_user_derives_weight(
        self,
        compressor: MemoryMaintainer,
        storage_manager: MockStorageManager,
    ) -> None:
        """结算应批量写回派生字段（weight / freq / settled_at），并清零待结算计数。"""
        storage_manager.entries = [
            _entry(importance=3, weight=3, hits=4, hits_since_settle=2, rounds_since_settle=3)
        ]

        result = await compressor.settle_user("user_001")

        assert result["settled"] == 1
        assert result["archived"] == 0
        assert len(storage_manager.patched) == 1
        patch = storage_manager.patched[0]
        for field in ("weight", "freq", "hit_strength", "exposure_strength", "settled_at"):
            assert field in patch
        assert patch["hits_since_settle"] == 0
        assert patch["rounds_since_settle"] == 0
        # H/R 折进强度后不该丢：hits 4 命中 → 命中强度 > 0
        assert patch["hit_strength"] > 0

    @pytest.mark.asyncio
    async def test_settle_user_archives_zero_hit_stale(
        self,
        compressor: MemoryMaintainer,
        storage_manager: MockStorageManager,
    ) -> None:
        """零命中超期（freq<0.05 且 R≥20 且 90 天无命中）→ 归档，理由 decayed。"""
        stale = (datetime.now() - timedelta(days=200)).isoformat()
        storage_manager.entries = [
            _entry(
                key="mem_stale",
                importance=1,
                weight=1,
                exposure_strength=30.0,
                hit_strength=0.0,
                hits=0,
                last_hit_at=stale,
                ts=stale,
            )
        ]

        result = await compressor.settle_user("user_001")

        assert result["archived"] == 1
        assert storage_manager.archived == [(["mem_stale"], "decayed")]

    @pytest.mark.asyncio
    async def test_settle_user_keeps_correction(
        self,
        compressor: MemoryMaintainer,
        storage_manager: MockStorageManager,
    ) -> None:
        """correction 不因零命中归档（规则不因「不常被提起」失效）。"""
        stale = (datetime.now() - timedelta(days=200)).isoformat()
        storage_manager.entries = [
            _entry(
                key="mem_rule",
                type="correction",
                importance=5,
                weight=5,
                exposure_strength=30.0,
                last_hit_at=stale,
                ts=stale,
            )
        ]

        result = await compressor.settle_user("user_001")

        assert result["archived"] == 0
        assert storage_manager.archived == []

    @pytest.mark.asyncio
    async def test_settle_user_archives_expired(
        self,
        compressor: MemoryMaintainer,
        storage_manager: MockStorageManager,
    ) -> None:
        """`valid_until` 到期 → 归档（理由 expired），且不再参与权重结算。"""
        storage_manager.entries = [
            _entry(key="mem_old", valid_until="2020-01-01"),
            _entry(key="mem_new", valid_until="2999-01-01"),
        ]

        result = await compressor.settle_user("user_001")

        assert result["archived"] == 1
        assert storage_manager.archived == [(["mem_old"], "expired")]
        assert [p["key"] for p in storage_manager.patched] == ["mem_new"]

    @pytest.mark.asyncio
    async def test_settle_user_backfills_archived_embeddings(
        self,
        storage_manager: MockStorageManager,
        event_bus: MockEventBus,
        config: CompressionConfig,
    ) -> None:
        """归档层也要补 embedding：否则「命中即复活」只能靠词面命中（§9.2 ②）。"""
        maintainer = MemoryMaintainer(
            storage_manager,
            MockLLMEngine(),
            event_bus,
            config,
            embedding_model="BAAI/bge-m3",
        )
        storage_manager.entries = [
            _entry(key="mem_a", embedding=[0.1, 0.2, 0.3], embedding_model="BAAI/bge-m3"),
            _entry(key="mem_z", status="archived"),
        ]

        result = await maintainer.settle_user("user_001")

        assert result["embedded"] == 1  # 只有归档那条缺向量
        assert [key for key, _, _ in storage_manager.embedded] == ["mem_z"]
        assert storage_manager.embedded[0][2] == "BAAI/bge-m3"

    # ===== 测试 3: cleanup_queue =====
    @pytest.mark.asyncio
    async def test_cleanup_queue(
        self,
        compressor: MemoryMaintainer,
        storage_manager: MockStorageManager,
    ) -> None:
        """测试队列清理功能。"""
        await compressor.cleanup_queue()

        # 验证归档了队列
        assert storage_manager.queued_archives == 1

    # ===== 测试 4: start_periodic_cleanup / stop_periodic_cleanup =====
    @pytest.mark.asyncio
    async def test_periodic_cleanup_lifecycle(
        self,
        compressor: MemoryMaintainer,
    ) -> None:
        """测试定期清理任务的启动和停止。"""
        # 启动定期任务
        compressor.start_periodic_cleanup()
        assert compressor._periodic_task is not None
        assert not compressor._periodic_task.done()

        # 停止定期任务
        await compressor.stop_periodic_cleanup()
        assert compressor._periodic_task.done()

    # ===== 测试 5: 错误处理 - embedding 补算失败不中断结算 =====
    @pytest.mark.asyncio
    async def test_settle_tolerates_embedding_failure(
        self,
        storage_manager: MockStorageManager,
        event_bus: MockEventBus,
        config: CompressionConfig,
    ) -> None:
        """LLM / 向量接口失败时结算仍应完成（补算失败下一周期重试）。"""
        failing_llm = MockLLMEngine()
        failing_llm.chat = AsyncMock(side_effect=Exception("LLM API error"))
        # 配置了向量模型才会走补算路径
        maintainer = MemoryMaintainer(
            storage_manager,
            failing_llm,
            event_bus,
            config,
            embedding_model="BAAI/bge-m3",
        )

        result = await maintainer.settle_user("user_001")

        assert result["settled"] == 1
        assert len(storage_manager.patched) == 1


class TestConsolidationProducts:
    """合并产物必须继承来源（docs/审查与方案/上下文压缩定稿速查.md chat 节「记忆轴」）。

    否则合并条目 ``source_session_ids`` 为空 → 组装侧「来源仍在上下文中则过滤」
    永不成立 → 永不被过滤，与折叠概况并存时组装层就重叠了。
    """

    def _maintainer(self) -> MemoryMaintainer:
        return MemoryMaintainer(
            MockStorageManager(), MockLLMEngine(), MockEventBus(), CompressionConfig()
        )

    def test_kept_entry_inherits_union_of_sources(self) -> None:
        maintainer = self._maintainer()
        keep = {
            "key": "a",
            "value": "用户喜欢咖啡",
            "importance": 3,
            "source_task_ids": ["t1", "t2"],
            "source_session_ids": ["s1"],
        }
        dropped = {
            "key": "b",
            "value": "用户喜欢拿铁",
            "importance": 4,
            "source_task_ids": ["t3"],
            "source_session_ids": ["s2"],
        }
        sources = maintainer._collect_cluster_sources([dropped])

        merged = maintainer._merged_entry(
            keep,
            {"new_value": "用户喜欢咖啡与拿铁", "new_importance": 4},
            [dropped],
            sources,
        )

        assert merged["source_task_ids"] == ["t1", "t2", "t3"]
        assert merged["source_session_ids"] == ["s1", "s2"]
        assert merged["source"] == "consolidation"
        assert merged["value"] == "用户喜欢咖啡与拿铁"
        assert merged["importance"] == 4

    def test_merged_entry_accumulates_bookkeeping(self) -> None:
        """合并必须累加 hits / H / R，否则高频记忆被并一次就"重新出生"。"""
        maintainer = self._maintainer()
        keep = {
            "key": "a",
            "hits": 5,
            "hit_strength": 3.0,
            "exposure_strength": 10.0,
            "weight": 4,
        }
        dropped = {
            "key": "b",
            "hits": 2,
            "hit_strength": 1.5,
            "exposure_strength": 6.0,
            "weight": 3,
        }

        merged = maintainer._merged_entry(keep, {}, [dropped], {"task_ids": [], "session_ids": []})

        assert merged["hits"] == 7
        assert merged["hit_strength"] == 4.5
        assert merged["exposure_strength"] == 16.0
        assert merged["weight"] == 4

    def test_new_consolidation_entry_carries_sources(self) -> None:
        maintainer = self._maintainer()
        dropped = {
            "key": "b",
            "type": "habit",
            "value": "用户喜欢拿铁",
            "importance": 3,
            "source_task_ids": ["t3"],
            "source_session_ids": ["s2"],
            "ts": "2026-01-01T00:00:00",
        }
        sources = maintainer._collect_cluster_sources([dropped])

        created = maintainer._new_consolidated_entry(
            {"new_value": "合并后", "new_tags": ["咖啡"]}, [dropped], sources
        )

        assert created["source_task_ids"] == ["t3"]
        assert created["source_session_ids"] == ["s2"]
        assert created["type"] == "habit"  # type 继承簇，不再硬编码 fact
        assert created["key"].startswith("mem_")

    def test_missing_source_fields_degrade_to_empty_lists(self) -> None:
        maintainer = self._maintainer()
        dropped = {"key": "b", "value": "x"}
        sources = maintainer._collect_cluster_sources([dropped])

        created = maintainer._new_consolidated_entry({"new_value": "合并后"}, [dropped], sources)

        assert created["source_task_ids"] == []
        assert created["source_session_ids"] == []


class TestConsolidationThresholdIsConfigurable:
    """§11.2 #5：合并触发阈值改读 `MemoryPolicy.cluster_min_*`，不再硬编码。"""

    def _maintainer(
        self, config: CompressionConfig
    ) -> tuple[MemoryMaintainer, MockStorageManager, AsyncMock]:
        storage = MockStorageManager()
        maintainer = MemoryMaintainer(storage, MockLLMEngine(), MockEventBus(), config)
        review = AsyncMock(return_value=_plan())
        maintainer._request_consolidation = review  # type: ignore[method-assign]
        return maintainer, storage, review

    @pytest.mark.asyncio
    async def test_default_threshold_skips_two_entry_cluster(self) -> None:
        maintainer, storage, review = self._maintainer(CompressionConfig())
        storage.entries = [_entry(key="mem_1", value="a"), _entry(key="mem_2", value="b")]

        assert await maintainer.consolidate_user("user_001") == 0
        review.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_lowered_threshold_reaches_llm_review(self) -> None:
        maintainer, storage, review = self._maintainer(
            CompressionConfig(memory_cluster_min_size=2)
        )
        storage.entries = [_entry(key="mem_1", value="a"), _entry(key="mem_2", value="b")]

        assert await maintainer.consolidate_user("user_001") == 0
        review.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_expired_entries_are_not_merge_candidates(self) -> None:
        maintainer, storage, review = self._maintainer(
            CompressionConfig(memory_cluster_min_size=2)
        )
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        storage.entries = [
            _entry(key="mem_1", value="a", valid_until=yesterday),
            _entry(key="mem_2", value="b"),
        ]

        assert await maintainer.consolidate_user("user_001") == 0
        review.assert_not_awaited()


class TestThreeLayerClusteringAndHabitUpgrade:
    """§11.1 #1/#2：type → entity_key → 相似度 三层分簇 + 事件型 fact 升级 habit。"""

    _UPGRADE_PROPOSAL = {
        "keep_key": "mem_1",
        "merge_keys": ["mem_2", "mem_3"],
        "new_value": "每周至少喝 3 次咖啡",
        "new_tags": ["coffee"],
        "new_importance": 3,
        "reason": "同实体多次事件",
    }

    def _setup(
        self, config: CompressionConfig | None = None
    ) -> tuple[MemoryMaintainer, MockStorageManager, AsyncMock]:
        storage = MockStorageManager()
        maintainer = MemoryMaintainer(
            storage,
            MockLLMEngine(),
            MockEventBus(),
            config or CompressionConfig(memory_cluster_min_size=2),
        )
        review = AsyncMock(return_value=_plan())
        maintainer._request_consolidation = review  # type: ignore[method-assign]
        return maintainer, storage, review

    @staticmethod
    def _day(offset: int) -> str:
        return (datetime.now() - timedelta(days=offset)).strftime("%Y-%m-%d")

    @pytest.mark.asyncio
    async def test_different_entities_are_not_clustered_together(self) -> None:
        maintainer, storage, review = self._setup()
        storage.entries = [
            _entry(key="mem_1", value="a", tags=["coffee"]),
            _entry(key="mem_2", value="b", tags=["tea"]),
        ]

        assert await maintainer.consolidate_user("user_001") == 0
        review.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_entries_without_tags_share_one_bucket(self) -> None:
        maintainer, storage, review = self._setup()
        storage.entries = [_entry(key="mem_1", value="a"), _entry(key="mem_2", value="b")]

        await maintainer.consolidate_user("user_001")

        review.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_event_facts_upgrade_to_habit(self) -> None:
        maintainer, storage, review = self._setup(CompressionConfig(memory_cluster_min_size=3))
        storage.entries = [
            _entry(
                key=f"mem_{i}",
                value=f"第 {i} 次喝咖啡",
                tags=["coffee"],
                fact_kind="event",
                occurred_at=self._day(offset),
            )
            for i, offset in enumerate((30, 15, 0), start=1)
        ]
        review.return_value = _plan([self._UPGRADE_PROPOSAL])

        assert await maintainer.consolidate_user("user_001") == 2
        assert review.await_args.kwargs["upgrade_to"] == "habit"
        merged = storage.appended[0]
        assert merged.type == "habit"
        assert merged.fact_kind == ""
        assert merged.occurred_at == self._day(30)
        assert merged.evidence_count == 3

    @pytest.mark.asyncio
    async def test_short_span_keeps_plain_fact_merge(self) -> None:
        maintainer, storage, review = self._setup(CompressionConfig(memory_cluster_min_size=3))
        storage.entries = [
            _entry(
                key=f"mem_{i}",
                value=f"第 {i} 次喝咖啡",
                tags=["coffee"],
                fact_kind="event",
                occurred_at=self._day(offset),
            )
            for i, offset in enumerate((2, 1, 0), start=1)
        ]
        review.return_value = _plan([self._UPGRADE_PROPOSAL])

        await maintainer.consolidate_user("user_001")

        assert review.await_args.kwargs["upgrade_to"] == ""
        assert storage.appended[0].type == "fact"

    @pytest.mark.asyncio
    async def test_mixed_fact_kinds_do_not_upgrade(self) -> None:
        maintainer, storage, review = self._setup(CompressionConfig(memory_cluster_min_size=3))
        storage.entries = [
            _entry(
                key="mem_1",
                value="a",
                tags=["coffee"],
                fact_kind="event",
                occurred_at=self._day(30),
            ),
            _entry(
                key="mem_2",
                value="b",
                tags=["coffee"],
                fact_kind="event",
                occurred_at=self._day(15),
            ),
            _entry(key="mem_3", value="c", tags=["coffee"], occurred_at=self._day(0)),
        ]
        review.return_value = _plan([self._UPGRADE_PROPOSAL])

        await maintainer.consolidate_user("user_001")

        assert review.await_args.kwargs["upgrade_to"] == ""
        assert storage.appended[0].type == "fact"

    @pytest.mark.asyncio
    async def test_events_spanning_months_still_upgrade(self) -> None:
        """回归：退出合并池的时限（跨度 × 6）必须 **大于** 升级跨度，否则升级永不触发。"""
        maintainer, storage, review = self._setup(CompressionConfig(memory_cluster_min_size=3))
        storage.entries = [
            _entry(
                key=f"mem_{i}",
                value=f"第 {i} 次喝咖啡",
                tags=["coffee"],
                fact_kind="event",
                occurred_at=self._day(offset),
            )
            for i, offset in enumerate((150, 75, 0), start=1)
        ]
        review.return_value = _plan([self._UPGRADE_PROPOSAL])

        await maintainer.consolidate_user("user_001")

        assert review.await_args.kwargs["upgrade_to"] == "habit"

    @pytest.mark.asyncio
    async def test_stale_events_leave_pool_without_being_archived(self) -> None:
        maintainer, storage, review = self._setup(CompressionConfig(memory_cluster_min_size=3))
        storage.entries = [
            _entry(
                key=f"mem_{i}",
                value=f"第 {i} 次喝咖啡",
                tags=["coffee"],
                fact_kind="event",
                occurred_at=self._day(offset),
            )
            for i, offset in enumerate((400, 390, 380), start=1)
        ]

        assert await maintainer.consolidate_user("user_001") == 0
        review.assert_not_awaited()
        assert storage.archived == []


class TestConsolidationProductFieldsKept:
    """§11.1 #1 顺手补齐：合并产物必须保留 fact_kind 并累加 evidence_count。"""

    def _maintainer(self) -> MemoryMaintainer:
        return MemoryMaintainer(
            MockStorageManager(), MockLLMEngine(), MockEventBus(), CompressionConfig()
        )

    def test_merged_entry_accumulates_evidence_and_inherits_fact_kind(self) -> None:
        maintainer = self._maintainer()
        keep = _entry(key="mem_1", fact_kind="event", evidence_count=2)
        entries = [_entry(key="mem_2", evidence_count=1)]
        sources = maintainer._collect_cluster_sources(entries)

        merged = maintainer._merged_entry(keep, {"new_value": "合并后"}, entries, sources)

        assert merged["fact_kind"] == "event"
        assert merged["evidence_count"] == 3

    def test_new_consolidated_entry_keeps_fact_kind_and_evidence(self) -> None:
        maintainer = self._maintainer()
        entries = [
            _entry(key="mem_1", fact_kind="event", evidence_count=2),
            _entry(key="mem_2", fact_kind="event", evidence_count=3),
        ]
        sources = maintainer._collect_cluster_sources(entries)

        created = maintainer._new_consolidated_entry({"new_value": "合并后"}, entries, sources)

        assert created["fact_kind"] == "event"
        assert created["evidence_count"] == 5


class MockMemoryStore:
    """只记录缓存同步调用（结算归档后条目要立刻从缓存消失，审查 A-8）。"""

    def __init__(self) -> None:
        self.patched: list[dict] = []
        self.invalidated = 0

    def apply_patches(self, patches: list[dict]) -> None:
        self.patched.extend(patches)

    def invalidate(self) -> None:
        self.invalidated += 1


class TestReviewFixes:
    """提交 404c63a 审查后的修复回归（H2 / H3 + 合并产物卫生 + 结算缓存同步）。"""

    @staticmethod
    def _day(offset: int) -> str:
        return (datetime.now() - timedelta(days=offset)).strftime("%Y-%m-%d")

    @classmethod
    def _event(
        cls, index: int, offset: int, *, tags: list[str] | None = None, **extra
    ) -> dict:
        return _entry(
            key=f"mem_{index}",
            value=f"第 {index} 次喝咖啡",
            tags=["coffee"] if tags is None else tags,
            fact_kind="event",
            occurred_at=cls._day(offset),
            **extra,
        )

    @staticmethod
    def _setup(
        config: CompressionConfig | None = None,
        storage: MockStorageManager | None = None,
        memory_store: MockMemoryStore | None = None,
    ) -> tuple[MemoryMaintainer, MockStorageManager, AsyncMock]:
        storage = storage if storage is not None else MockStorageManager()
        maintainer = MemoryMaintainer(
            storage,
            MockLLMEngine(),
            MockEventBus(),
            config or CompressionConfig(memory_cluster_min_size=3),
            memory_store=memory_store,
        )
        review = AsyncMock(return_value=_plan())
        maintainer._request_consolidation = review  # type: ignore[method-assign]
        return maintainer, storage, review

    @pytest.mark.asyncio
    async def test_untagged_events_do_not_upgrade(self) -> None:
        """审查 H2：无 tags 的条目全落 `""` 实体桶，不能仅凭「都有发生时间」升成 habit。"""
        maintainer, storage, review = self._setup()
        storage.entries = [
            self._event(i, offset, tags=[]) for i, offset in enumerate((40, 20, 0), 1)
        ]
        review.return_value = _plan([{"keep_key": "mem_1", "merge_keys": ["mem_2", "mem_3"]}])

        await maintainer.consolidate_user("user_001")

        assert review.await_args.kwargs["upgrade_to"] == ""
        assert storage.appended[0].type == "fact"

    @pytest.mark.asyncio
    async def test_orthogonal_embeddings_block_upgrade(self) -> None:
        """审查 H2：同 tag 但向量毫不相似时也不升级（有向量时以最大两两余弦为准）。"""
        maintainer, storage, review = self._setup()
        storage.entries = [
            self._event(1, 40, embedding=[1.0, 0.0]),
            self._event(2, 20, embedding=[0.0, 1.0]),
            self._event(3, 0, embedding=[-1.0, 0.0]),
        ]
        review.return_value = _plan([{"keep_key": "mem_1", "merge_keys": ["mem_2", "mem_3"]}])

        await maintainer.consolidate_user("user_001")

        assert review.await_args.kwargs["upgrade_to"] == ""
        assert storage.appended[0].type == "fact"

    @pytest.mark.asyncio
    async def test_upgrade_decided_on_product_subset_not_whole_group(self) -> None:
        """审查 H3：整组够条件，但 LLM 只并了跨度不足的两条 → 产物仍是 fact。"""
        maintainer, storage, review = self._setup()
        storage.entries = [self._event(i, offset) for i, offset in enumerate((60, 45, 1, 0), 1)]
        review.return_value = _plan(
            [{"keep_key": "mem_3", "merge_keys": ["mem_4"], "new_value": "最近喝了两次咖啡"}]
        )

        assert await maintainer.consolidate_user("user_001") == 1
        assert review.await_args.kwargs["upgrade_to"] == "habit"  # 整组达标 → 给 LLM 升级指令
        assert storage.appended[0].type == "fact"  # 子集跨度不足 → 不升级

    @pytest.mark.asyncio
    async def test_qualifying_subset_upgrades(self) -> None:
        """审查 H3：子集自身达标（条数 + 跨度）时照常升级，时间取子集最早事件。"""
        maintainer, storage, review = self._setup()
        storage.entries = [self._event(i, offset) for i, offset in enumerate((60, 45, 1, 0), 1)]
        review.return_value = _plan([{"keep_key": "mem_1", "merge_keys": ["mem_2", "mem_3"]}])

        await maintainer.consolidate_user("user_001")

        merged = storage.appended[0]
        assert merged.type == "habit"
        assert merged.occurred_at == self._day(60)

    @pytest.mark.asyncio
    async def test_upgrade_threshold_counts_occurrences_not_entries(self) -> None:
        """审查 M2：`habit_upgrade_min_events` 数的是独立出现次数（evidence_count 合计）。"""
        maintainer, storage, review = self._setup(CompressionConfig(memory_cluster_min_size=2))
        storage.entries = [
            self._event(1, 40, evidence_count=2),
            self._event(2, 0, evidence_count=2),
        ]
        review.return_value = _plan([{"keep_key": "mem_1", "merge_keys": ["mem_2"]}])

        await maintainer.consolidate_user("user_001")

        assert storage.appended[0].type == "habit"
        assert storage.appended[0].evidence_count == 4

    @pytest.mark.asyncio
    async def test_merge_keys_deduped_and_products_never_archived(self) -> None:
        """审查 H3b：merge_keys 去重，且本轮刚写出的产物绝不能被归档；旧向量要清空。"""
        storage = MockStorageManager()
        maintainer, storage, review = self._setup(
            CompressionConfig(memory_cluster_min_size=2), storage=storage
        )
        storage.entries = [
            _entry(key="mem_1", value="a", tags=["coffee"]),
            _entry(key="mem_2", value="b", tags=["coffee"]),
            _entry(key="mem_3", value="c", tags=["coffee"]),
        ]
        review.return_value = _plan([
            {"keep_key": "mem_1", "merge_keys": ["mem_2"]},
            {"keep_key": "mem_2", "merge_keys": ["mem_2", "mem_3"], "new_value": "再次合并"},
        ])

        await maintainer.consolidate_user("user_001")

        assert storage.archived == [(["mem_3"], "consolidated")]
        assert storage.embedded == [("mem_1", [], ""), ("mem_2", [], "")]

    @pytest.mark.asyncio
    async def test_settle_invalidates_cache_after_archive(self) -> None:
        """审查 A-8：归档条目要立刻从注入缓存消失，不能等到下次 invalidate。"""
        store = MockMemoryStore()
        stale = (datetime.now() - timedelta(days=200)).isoformat()
        storage = MockStorageManager(
            [
                _entry(
                    key="mem_stale",
                    importance=1,
                    weight=1,
                    exposure_strength=30.0,
                    last_hit_at=stale,
                    ts=stale,
                )
            ]
        )
        maintainer, _, _ = self._setup(storage=storage, memory_store=store)

        result = await maintainer.settle_user("user_001")

        assert result["archived"] == 1
        assert store.invalidated == 1

    @pytest.mark.asyncio
    async def test_settle_refreshes_last_hit_at_when_hit(self) -> None:
        """审查 A-6：本轮有命中的条目要刷新 last_hit_at（归档的「闲置天数」判据读它）。"""
        storage = MockStorageManager([_entry(hits_since_settle=1, rounds_since_settle=2)])
        maintainer, _, _ = self._setup(storage=storage)

        await maintainer.settle_user("user_001")

        assert storage.patched[0]["last_hit_at"]



class TestConflictDetection:
    """§11.1 #3：同实体同维度、值互斥 → 只留一条，其余归档 `conflict`。"""

    def _setup(
        self, entries: list[dict], *, cluster_min_size: int = 2
    ) -> tuple[MemoryMaintainer, MockStorageManager, AsyncMock]:
        storage = MockStorageManager(entries)
        maintainer = MemoryMaintainer(
            storage,
            MockLLMEngine(),
            MockEventBus(),
            CompressionConfig(memory_cluster_min_size=cluster_min_size),
        )
        review = AsyncMock(return_value=_plan())
        maintainer._request_consolidation = review  # type: ignore[method-assign]
        return maintainer, storage, review

    @pytest.mark.asyncio
    async def test_conflict_archives_lower_weight(self) -> None:
        """权重高者留、低者归档，理由是 `conflict`（不是 `consolidated`）。"""
        maintainer, storage, review = self._setup(
            [
                _entry(key="mem_1", value="用户的下班时间是 18:00", tags=["下班"], weight=5),
                _entry(key="mem_2", value="用户的下班时间是 17:30", tags=["下班"], weight=2),
            ]
        )
        review.return_value = _plan(conflicts=[["mem_1", "mem_2"]])

        assert await maintainer.consolidate_user("user_001") == 0

        assert storage.archived == [(["mem_2"], "conflict")]
        assert storage.appended == []

    @pytest.mark.asyncio
    async def test_pinned_wins_even_with_lower_weight(self) -> None:
        """pinned 优先级最高（用户明确要求永远记住的那条不能被挤掉）。"""
        maintainer, storage, review = self._setup(
            [
                _entry(key="mem_1", value="a", tags=["x"], weight=5),
                _entry(key="mem_2", value="b", tags=["x"], weight=1, pinned=True),
            ]
        )
        review.return_value = _plan(conflicts=[["mem_1", "mem_2"]])

        await maintainer.consolidate_user("user_001")

        assert storage.archived == [(["mem_1"], "conflict")]

    @pytest.mark.asyncio
    async def test_event_facts_are_not_conflict_eligible(self) -> None:
        """事件型 fact 只是时间不同，即使 LLM 把它们列成冲突组也一律忽略。"""
        maintainer, storage, review = self._setup(
            [
                _entry(
                    key="mem_1",
                    value="去了咖啡店",
                    tags=["咖啡"],
                    fact_kind="event",
                    occurred_at="2026-09-01",
                ),
                _entry(
                    key="mem_2",
                    value="又去了咖啡店",
                    tags=["咖啡"],
                    fact_kind="event",
                    occurred_at="2026-10-01",
                ),
            ]
        )
        review.return_value = _plan(conflicts=[["mem_1", "mem_2"]])

        await maintainer.consolidate_user("user_001")

        assert storage.archived == []

    @pytest.mark.asyncio
    async def test_unknown_and_singleton_groups_ignored(self) -> None:
        """只有一个有效 key / 引用了不存在的 key 的冲突组直接跳过。"""
        maintainer, storage, review = self._setup(
            [
                _entry(key="mem_1", value="a", tags=["x"]),
                _entry(key="mem_2", value="b", tags=["x"]),
            ]
        )
        review.return_value = _plan(conflicts=[["mem_1", "mem_999"], ["mem_1"]])

        await maintainer.consolidate_user("user_001")

        assert storage.archived == []

    @pytest.mark.asyncio
    async def test_merged_entries_do_not_also_get_conflict_archived(self) -> None:
        """同一轮里先合并后冲突判定：被并掉的条目不会二次归档（也不会把产物归档）。"""
        maintainer, storage, review = self._setup(
            [
                _entry(key="mem_1", value="a", tags=["x"]),
                _entry(key="mem_2", value="b", tags=["x"]),
            ]
        )
        review.return_value = _plan(
            merges=[{"keep_key": "mem_1", "merge_keys": ["mem_2"]}],
            conflicts=[["mem_1", "mem_2"]],
        )

        assert await maintainer.consolidate_user("user_001") == 1

        assert storage.archived == [(["mem_2"], "consolidated")]

    def test_parser_accepts_object_with_conflicts(self) -> None:
        plan = MemoryMaintainer._parse_consolidation_response(
            '{"merges": [{"keep_key": "a", "merge_keys": ["b"]}], '
            '"conflicts": [{"keys": ["c", "d"], "reason": "值互斥"}]}'
        )

        assert plan.merges == [{"keep_key": "a", "merge_keys": ["b"]}]
        assert plan.conflicts == [["c", "d"]]

    def test_parser_accepts_legacy_array(self) -> None:
        """小模型退化成旧格式（裸数组）时，合并组照收、冲突为空。"""
        plan = MemoryMaintainer._parse_consolidation_response(
            '[{"keep_key": "a", "merge_keys": ["b"]}]'
        )

        assert len(plan.merges) == 1
        assert plan.conflicts == []

    def test_parser_handles_garbage_and_fences(self) -> None:
        assert MemoryMaintainer._parse_consolidation_response("not json").merges == []

        plan = MemoryMaintainer._parse_consolidation_response(
            '```json\n{"merges": [], "conflicts": [["a", "b"], ["c"]]}\n```'
        )

        assert plan.merges == []
        assert plan.conflicts == [["a", "b"]]  # 只有单条 key 的组不算冲突
