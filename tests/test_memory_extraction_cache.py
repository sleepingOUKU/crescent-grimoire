"""记忆提取 LLM 缓存命中率优化单元测试。

- system / user 消息拆分：验证 system prompt 跨调用 byte-level 一致
- normal 记忆列表稳定排序：验证相同输入输出完全相同
- UsageTracker 按 purpose 分桶统计 cache 命中率

详见 docs/其他文档/memory_llm_cache优化方案.md
"""
from __future__ import annotations

import asyncio
import json
import tempfile
from dataclasses import asdict
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.capability.context.memory_extractor import (
    _EXTRACT_SYSTEM_PROMPT,
    _EXTRACT_USER_TEMPLATE,
    MemoryExtractor,
)
from crescent.capability.context.memory_store import MemoryStore
from crescent.core.event_bus import EventType
from crescent.core.usage_tracker import UsageTracker
from crescent.models.memory import MemoryEntry, normalize_fact_kind

# ── 共享 fixtures ──────────────────────────────────────────────────────────


def _make_extractor(
    llm_response: str = "[]",
) -> tuple[MemoryExtractor, MagicMock, MagicMock, MagicMock]:
    """构造一个最小可用的 MemoryExtractor，所有依赖 mock 化。"""
    llm = MagicMock()
    llm.chat = AsyncMock(return_value=llm_response)

    storage = MagicMock()
    # 游标已按 session 拆分为独立文件（docs/实现细节/定时任务与主动聊天机制详解.md）
    storage.load_session_cursor = AsyncMock(return_value={})
    storage.get_messages_from_indexed = AsyncMock(return_value=[])
    storage.save_session_cursor = AsyncMock()
    storage.append_memory_entry = AsyncMock()
    storage.rebuild_memory_index = AsyncMock()

    memory_store = MagicMock()
    memory_store.get_user_memories.return_value = []
    memory_store.get_workspace_memories.return_value = []
    memory_store.invalidate = MagicMock()
    memory_store.mark_modified = MagicMock()

    event_bus = MagicMock()
    event_bus.subscribe = MagicMock()
    event_bus.publish = AsyncMock()

    extractor = MemoryExtractor(
        llm_engine=llm,
        storage_manager=storage,
        memory_store=memory_store,
        event_bus=event_bus,
    )
    return extractor, llm, storage, event_bus


def _make_entry(key: str, value: str, weight: int = 0, importance: int = 3) -> MemoryEntry:
    """构造一条测试用记忆（weight=0 时初始权重由 importance 派生）。"""
    return MemoryEntry(
        type="preference",
        key=key,
        value=value,
        tags=[],
        importance=importance,
        weight=weight,
        scope="user",
    )


# ═══════════════════════════════════════════════════════════════════════════════
# PR-1: system / user 消息拆分 — byte-level 一致性
# ═══════════════════════════════════════════════════════════════════════════════


class TestSystemUserSplit:
    """验证 system 消息跨调用 byte-level 一致，user 消息承载动态数据。"""

    @pytest.mark.asyncio
    async def test_sends_two_messages(self) -> None:
        """应传入 [system, user] 两条消息。"""
        extractor, llm, _, _ = _make_extractor()
        await extractor._call_extraction_llm(
            conversation="u: 你好",
            core_text="(空)",
            normal_text="(空)",
        )
        assert llm.chat.await_count == 1
        msgs = llm.chat.await_args.args[0]
        assert len(msgs) == 2, "应发 2 条消息 (system + user)"
        assert msgs[0].role == "system"
        assert msgs[1].role == "user"
        assert msgs[0].content == _EXTRACT_SYSTEM_PROMPT

    @pytest.mark.asyncio
    async def test_system_prompt_byte_level_identical_across_calls(self) -> None:
        """连续多次调用：system 消息内容 byte-level 完全一致（KV cache 命中前提）。"""
        extractor, llm, _, _ = _make_extractor()
        seen_system_hashes: set[int] = set()

        for i in range(5):
            await extractor._call_extraction_llm(
                conversation=f"u: 第 {i} 轮对话",
                core_text="(空)",
                normal_text="(空)",
            )
            msgs = llm.chat.await_args.args[0]
            seen_system_hashes.add(hash(msgs[0].content))

        assert len(seen_system_hashes) == 1, (
            f"system 消息跨调用必须 byte-level 一致，实际出现 {len(seen_system_hashes)} 个不同值"
        )

    @pytest.mark.asyncio
    async def test_user_message_contains_dynamic_data(self) -> None:
        """user 消息应包含对话内容、记忆列表、时间戳。"""
        extractor, llm, _, _ = _make_extractor()
        await extractor._call_extraction_llm(
            conversation="u: 我喜欢蓝色",
            core_text="- [k1] 用户喜欢蓝色",
            normal_text="(空)",
        )
        user_msg = llm.chat.await_args.args[0][1]
        assert "我喜欢蓝色" in user_msg.content
        assert "用户喜欢蓝色" in user_msg.content
        # 时间戳应存在（格式 YYYY-MM-DD HH:MM:SS）
        import re

        assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", user_msg.content), (
            "user 消息应包含时间戳"
        )

    @pytest.mark.asyncio
    async def test_purpose_is_memory(self) -> None:
        """LLM 调用 purpose 必须是 'memory'（便于用量追踪）。"""
        extractor, llm, _, _ = _make_extractor()
        await extractor._call_extraction_llm("u: x", "(空)", "(空)")
        assert llm.chat.await_args.kwargs.get("purpose") == "memory"


# ═══════════════════════════════════════════════════════════════════════════════
# PR-2: normal 记忆列表稳定排序
# ═══════════════════════════════════════════════════════════════════════════════


class TestStableSortMemories:
    """验证 stable 排序：先 weight（派生权重）desc，再 importance desc，再 key asc。"""

    def test_higher_weight_first(self) -> None:
        entries = [
            _make_entry("n1", "low-weight", weight=1, importance=5),
            _make_entry("c1", "high-weight", weight=5, importance=1),
        ]
        sorted_entries = MemoryExtractor._stable_sort_memories(entries)
        assert sorted_entries[0].key == "c1"
        assert sorted_entries[1].key == "n1"

    def test_higher_importance_first(self) -> None:
        entries = [
            _make_entry("a", "low", weight=2, importance=2),
            _make_entry("b", "high", weight=2, importance=5),
        ]
        sorted_entries = MemoryExtractor._stable_sort_memories(entries)
        assert sorted_entries[0].key == "b"
        assert sorted_entries[1].key == "a"

    def test_key_ascending_tiebreaker(self) -> None:
        """同 weight 同 importance 时按 key 字典序升序。"""
        entries = [
            _make_entry("z", "v1", importance=3),
            _make_entry("a", "v2", importance=3),
            _make_entry("m", "v3", importance=3),
        ]
        sorted_entries = MemoryExtractor._stable_sort_memories(entries)
        assert [e.key for e in sorted_entries] == ["a", "m", "z"]

    def test_sort_is_deterministic(self) -> None:
        """同一输入多次排序结果完全相同。"""
        entries = [
            _make_entry(f"k{i}", f"v{i}", importance=(i % 5) + 1)
            for i in range(20)
        ]
        first = MemoryExtractor._stable_sort_memories(entries)
        second = MemoryExtractor._stable_sort_memories(entries)
        assert [e.key for e in first] == [e.key for e in second]

    @pytest.mark.asyncio
    async def test_other_memories_follow_conversation_relevance(self) -> None:
        """必现段与对话无关；其余记忆按「对话尾部」的相关性排序（§11.1 #4）。

        旧契约是「其余记忆列表与 conversation 无关」，那正是 §11.1 #4 要修掉的问题
        （2026-10-14 提交审查：该断言当时只是碰巧成立——候选恰好只剩一条）。
        """
        extractor, _, _, _ = _make_extractor()
        extractor._embedding_enabled = False  # 纯词面，不依赖 mock 的向量
        memory_store = extractor._memory_store
        memory_store.get_user_memories.return_value = [
            _make_entry("k_core", "用户喜欢蓝色", weight=5, importance=5),
            _make_entry("k_cat", "用户养了一只猫", importance=1),
            _make_entry("k_city", "用户在杭州工作", importance=1),
        ]

        core_a, normal_a = await extractor._build_existing_memories_context(
            user_id="u1", workspace_id=None, conversation="u: 我家猫最近生病了"
        )
        core_b, normal_b = await extractor._build_existing_memories_context(
            user_id="u1", workspace_id=None, conversation="u: 杭州房租好贵"
        )

        assert core_a == core_b, "必现段不应受 conversation 影响"
        assert normal_a.splitlines()[0].startswith("- [k_cat]")
        assert normal_b.splitlines()[0].startswith("- [k_city]")

    @pytest.mark.asyncio
    async def test_normal_top_n_capped(self) -> None:
        """其余记忆不应超过 normal_inject_top_n。"""
        extractor, _, _, _ = _make_extractor()
        memory_store = extractor._memory_store
        memory_store.get_user_memories.return_value = [
            _make_entry(f"k{i}", f"v{i}", importance=1) for i in range(50)
        ]
        extractor._normal_inject_top_n = 5

        _, normal_text = await extractor._build_existing_memories_context(
            user_id="u1", workspace_id=None, conversation="u: x"
        )
        # 应有 5 条，每条以 "- [k" 开头
        lines = [ln for ln in normal_text.split("\n") if ln.startswith("- [k")]
        assert len(lines) == 5


# ═══════════════════════════════════════════════════════════════════════════════
# 端到端 _extract_session 验证
# ═══════════════════════════════════════════════════════════════════════════════


class TestExtractSessionEnd2End:
    """验证 _extract_session 按「段」消费会话消息并推进游标（docs §3.4 方案 B）。

    读取走 get_messages_from_indexed，返回 [(物理行号, 记录), ...]；
    游标语义为物理行号（最后一个已消费段的结束行 + 1），按**段原子推进**。
    """

    @staticmethod
    def _task_rows(
        start: int,
        task_id: str,
        *,
        ts: str,
        complete: bool = True,
    ) -> list[tuple[int, dict]]:
        """构造一个任务的落盘行：user 行 +（可选）task_result 终态行。"""
        rows: list[tuple[int, dict]] = [
            (start, {"role": "user", "content": f"q-{task_id}", "ts": ts, "task_id": task_id})
        ]
        if complete:
            rows.append(
                (
                    start + 1,
                    {
                        "role": "assistant",
                        "type": "task_result",
                        "description": f"task-{task_id}",
                        "result": f"a-{task_id}",
                        "ts": ts,
                        "task_id": task_id,
                    },
                )
            )
        return rows

    @pytest.mark.asyncio
    async def test_no_new_messages_skips_llm(self) -> None:
        """无新消息时不应调用 LLM。"""
        extractor, llm, storage, _ = _make_extractor()
        storage.get_messages_from_indexed.return_value = []
        await extractor._extract_session("s1", "u1", None)
        llm.chat.assert_not_called()

    @pytest.mark.asyncio
    async def test_open_tail_is_not_extracted(self) -> None:
        """开放尾（无间隔/顶格/静默信号）不提取——碎片化修复的核心行为。"""
        extractor, llm, storage, _ = _make_extractor()
        storage.get_messages_from_indexed.return_value = self._task_rows(
            0, "t1", ts="2026-10-20T10:00:00"
        )
        await extractor._extract_session("s1", "u1", None)  # seal_open=False
        llm.chat.assert_not_called()
        storage.save_session_cursor.assert_not_called()

    @pytest.mark.asyncio
    async def test_seal_open_extracts_tail(self) -> None:
        """静默封口（seal_open=True）提取尾段，仍下发 [system, user] 两条消息。"""
        extractor, llm, storage, _ = _make_extractor()
        storage.get_messages_from_indexed.return_value = self._task_rows(
            0, "t1", ts="2026-10-20T10:00:00"
        )
        await extractor._extract_session("s1", "u1", None, seal_open=True)
        assert llm.chat.await_count == 1
        msgs = llm.chat.await_args.args[0]
        assert len(msgs) == 2
        assert msgs[0].role == "system"

    @pytest.mark.asyncio
    async def test_cursor_advances_on_success(self) -> None:
        """成功后游标推进到段结束行的下一行（每 session 独立游标文件）。"""
        extractor, _, storage, _ = _make_extractor(llm_response="[]")
        rows = self._task_rows(0, "t1", ts="2026-10-20T10:00:00")
        rows.append((2, {"role": "assistant", "content": "补充", "ts": "2026-10-20T10:00:01"}))
        storage.get_messages_from_indexed.return_value = rows
        await extractor._extract_session("s1", "u1", None, seal_open=True)
        storage.save_session_cursor.assert_called_once()
        args = storage.save_session_cursor.call_args.args
        assert args[0] == "s1"
        assert args[1]["last_scanned_msg_index"] == 3

    @pytest.mark.asyncio
    async def test_segment_batches_but_cursor_advances_once(self) -> None:
        """段内超单批上限要拆批调用，但游标整段只推进一次（段原子）。"""
        extractor, llm, storage, _ = _make_extractor(llm_response="[]")
        extractor._batch_max = 2
        rows = self._task_rows(0, "t1", ts="2026-10-20T10:00:00")
        rows.extend(
            (i, {"role": "assistant", "content": f"msg-{i}", "ts": "2026-10-20T10:00:01"})
            for i in range(2, 5)
        )
        storage.get_messages_from_indexed.return_value = rows
        await extractor._extract_session("s1", "u1", None, seal_open=True)
        # 5 条按 2 条一批 → 3 次 LLM 调用
        assert llm.chat.await_count == 3
        # 游标只在新段完成时写一次，且推进到段尾之后
        assert storage.save_session_cursor.await_count == 1
        assert storage.save_session_cursor.call_args.args[1]["last_scanned_msg_index"] == 5

    @pytest.mark.asyncio
    async def test_batch_limit_stops_consumption(self) -> None:
        """达到 max_batches_per_trigger 后停止，余量留给下次触发。"""
        extractor, llm, storage, _ = _make_extractor(llm_response="[]")
        extractor._batch_max = 2
        extractor._max_batches_per_trigger = 2
        # 三个任务各间隔 1 小时 → 前两个各自成段并封口，第三个是开放尾
        storage.get_messages_from_indexed.return_value = (
            self._task_rows(0, "t1", ts="2026-10-20T08:00:00")
            + self._task_rows(2, "t2", ts="2026-10-20T09:00:00")
            + self._task_rows(4, "t3", ts="2026-10-20T10:00:00")
        )
        await extractor._extract_session("s1", "u1", None)
        # 两个已封口段各一批 = 2 次调用，游标停在第二段之后（行 3 + 1）
        assert llm.chat.await_count == 2
        assert storage.save_session_cursor.call_args.args[1]["last_scanned_msg_index"] == 4

    @pytest.mark.asyncio
    async def test_events_published(self) -> None:
        """开始/结束事件应通过 EventBus 发出（整体各一次）。"""
        extractor, _, storage, event_bus = _make_extractor()
        storage.get_messages_from_indexed.return_value = self._task_rows(
            0, "t1", ts="2026-10-20T10:00:00"
        )
        await extractor._extract_session("s1", "u1", None, seal_open=True)
        published = [c.args[0] for c in event_bus.publish.await_args_list]
        assert EventType.MEMORY_EXTRACT_START in published
        assert EventType.MEMORY_EXTRACT_END in published

    @pytest.mark.asyncio
    async def test_overlap_marked_as_context(self) -> None:
        """段首回带上文时带「上文背景」标记，且不宣称「已提取」。"""
        extractor, llm, storage, _ = _make_extractor()
        # 游标已在行 1：行 0 是上一段（上文背景），行 1-2 是本次段
        storage.load_session_cursor = AsyncMock(return_value={"last_scanned_msg_index": 1})
        rows = self._task_rows(0, "t1", ts="2026-10-20T10:00:00") + self._task_rows(
            2, "t2", ts="2026-10-20T10:00:10"
        )
        storage.get_messages_from_indexed.return_value = rows
        await extractor._extract_session("s1", "u1", None, seal_open=True)
        user_content = llm.chat.await_args.args[0][1].content
        assert "【上文背景】" in user_content
        assert "已提取" not in user_content

    @pytest.mark.asyncio
    async def test_guarded_extract_skips_concurrent_and_sets_dirty(self) -> None:
        """同 session 已有抽取在跑时，再次触发只打脏标记、不并发执行。"""
        extractor, _, _, _ = _make_extractor()

        started = asyncio.Event()
        release = asyncio.Event()
        ran: list[int] = []

        async def slow_extract(session_id, user_id, workspace_id, *, seal_open=False) -> None:
            ran.append(1)
            started.set()
            await release.wait()

        extractor._extract_session = slow_extract  # type: ignore[method-assign]

        first = asyncio.create_task(extractor._guarded_extract("s1", "u1", "ws1"))
        await started.wait()  # 第一次抽取已在跑

        second = asyncio.create_task(extractor._guarded_extract("s1", "u1", "ws1"))
        await asyncio.sleep(0.05)
        # 第二次立即返回（脏标记），未并发执行 _extract_session
        assert len(ran) == 1
        assert "s1" in extractor._dirty
        assert second.done()

        release.set()
        await first
        # 等待第二次任务收尾
        await asyncio.wait_for(second, timeout=1)
        # 脏标记触发补跑一轮
        assert len(ran) == 2
        assert "s1" not in extractor._dirty


# ═══════════════════════════════════════════════════════════════════════════════
# 去重：缓存空回退磁盘 + jieba 语义去重
# ═══════════════════════════════════════════════════════════════════════════════


class TestDeduplication:
    """验证缓存空回退磁盘 + 语义去重，避免同一信息被重复提取。"""

    @pytest.mark.asyncio
    async def test_load_existing_entries_falls_back_to_disk(self) -> None:
        """MemoryStore 缓存为空时应回退读磁盘并回填。"""
        extractor, _, storage, _ = _make_extractor()
        extractor._memory_store = MemoryStore()
        raw = [
            {
                "type": "fact",
                "key": "k1",
                "value": "用户居住在长沙。",
                "tags": ["长沙"],
                "active": True,
            },
        ]
        storage.get_user_memory = AsyncMock(return_value=raw)
        storage.get_workspace_memory = AsyncMock(return_value=[])

        entries = await extractor._load_existing_entries("u1", "ws1")

        assert [e.value for e in entries] == ["用户居住在长沙。"]
        storage.get_user_memory.assert_awaited_once_with("u1")

    @pytest.mark.asyncio
    async def test_post_process_skips_semantic_duplicates(self) -> None:
        """措辞不同但信息等价的记忆应被丢弃。"""
        extractor, _, storage, _ = _make_extractor()
        extractor._memory_store = MemoryStore()
        extractor._memory_store.load_index(
            "u1",
            [
                {
                    "type": "fact",
                    "key": "k1",
                    "value": "用户居住在长沙。",
                    "tags": ["长沙", "居住地", "城市"],
                    "active": True,
                },
                {
                    "type": "fact",
                    "key": "k2",
                    "value": "用户近期在进行房屋装修，2026年9月中旬的周末需要去盯装修进度。",
                    "tags": ["装修", "周末安排", "房屋"],
                    "active": True,
                },
            ],
        )
        storage.get_workspace_memory = AsyncMock(return_value=[])

        raw = [
            {"type": "fact", "value": "用户所在城市是长沙。", "tags": ["长沙", "所在地", "位置"]},
            {
                "type": "fact",
                "value": "用户正在进行房屋装修，需要亲自跑工地盯装修进度与验收。",
                "tags": ["装修", "盯工地", "房屋", "验收"],
            },
            {"type": "fact", "value": "用户养了一只橘猫。", "tags": ["宠物", "猫"]},
        ]
        result = await extractor._post_process(raw, "u1", None)

        assert [m["value"] for m in result] == ["用户养了一只橘猫。"]

    @pytest.mark.asyncio
    async def test_post_process_keeps_distinct_short_preferences(self) -> None:
        """短句共享泛化动词（喜欢）不应被误判为重复。"""
        extractor, _, storage, _ = _make_extractor()
        extractor._memory_store = MemoryStore()
        extractor._memory_store.load_index(
            "u1",
            [
                {
                    "type": "preference",
                    "key": "k1",
                    "value": "用户喜欢茶。",
                    "tags": ["饮品", "茶"],
                    "active": True,
                },
            ],
        )
        storage.get_workspace_memory = AsyncMock(return_value=[])

        result = await extractor._post_process(
            [{"type": "preference", "value": "用户喜欢咖啡。", "tags": ["饮品", "咖啡"]}],
            "u1",
            None,
        )

        assert [m["value"] for m in result] == ["用户喜欢咖啡。"]

    def test_find_semantic_duplicate_returns_matched_value(self) -> None:
        existing = [
            MemoryEntry(type="fact", value="用户居住在长沙。", tags=["长沙", "居住地"]),
        ]
        assert (
            MemoryExtractor._find_semantic_duplicate("用户所在城市是长沙。", ["长沙"], existing)
            == "用户居住在长沙。"
        )
        assert MemoryExtractor._find_semantic_duplicate("用户喜欢咖啡。", [], existing) is None


# ═══════════════════════════════════════════════════════════════════════════════
# UsageTracker 按 purpose 分桶
# ═══════════════════════════════════════════════════════════════════════════════


class TestUsageTrackerByPurpose:
    """验证 UsageTracker 按 purpose 分桶的 cache 命中率统计。"""

    @pytest.mark.asyncio
    async def _run_tracker(self, records: list[dict]) -> tuple[UsageTracker, dict[str, Any]]:
        with tempfile.TemporaryDirectory() as tmp:
            ut = UsageTracker(tmp)
            for r in records:
                await ut.record(**r)
            return ut, ut.get_today_cache_by_purpose()

    @pytest.mark.asyncio
    async def test_cache_hit_by_purpose_basic(self) -> None:
        _, by_purpose = await self._run_tracker(
            [
                {
                    "provider": "p1", "model": "m1", "purpose": "memory",
                    "success": True, "first_token_ms": 100, "total_ms": 200,
                    "prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050,
                    "cache_hit_tokens": 500, "cache_miss_tokens": 500,
                },
                {
                    "provider": "p1", "model": "m1", "purpose": "agent_loop",
                    "success": True, "first_token_ms": 100, "total_ms": 200,
                    "prompt_tokens": 4000, "completion_tokens": 50, "total_tokens": 4050,
                    "cache_hit_tokens": 3000, "cache_miss_tokens": 1000,
                },
            ]
        )
        assert "memory" in by_purpose
        assert "agent_loop" in by_purpose
        # memory: 500/1000 = 0.5
        assert by_purpose["memory"]["cache_hit_rate"] == 0.5
        assert by_purpose["memory"]["cache_hit_tokens"] == 500
        assert by_purpose["memory"]["cache_miss_tokens"] == 500
        assert by_purpose["memory"]["call_count"] == 1
        # agent_loop: 3000/4000 = 0.75
        assert by_purpose["agent_loop"]["cache_hit_rate"] == 0.75

    @pytest.mark.asyncio
    async def test_cache_hit_by_purpose_zero_prompt_returns_zero(self) -> None:
        _, by_purpose = await self._run_tracker(
            [
                {
                    "provider": "p1", "model": "m1", "purpose": "memory",
                    "success": True, "first_token_ms": 0, "total_ms": 0,
                    "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                    "cache_hit_tokens": 0, "cache_miss_tokens": 0,
                },
            ]
        )
        # 0 prompt 时命中率应为 0（避免 ZeroDivisionError）
        assert by_purpose["memory"]["cache_hit_rate"] == 0.0

    @pytest.mark.asyncio
    async def test_today_summary_contains_by_purpose(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ut = UsageTracker(tmp)
            await ut.record(
                provider="p1", model="m1", purpose="memory", success=True,
                first_token_ms=100, total_ms=200,
                prompt_tokens=100, completion_tokens=10, total_tokens=110,
                cache_hit_tokens=0, cache_miss_tokens=100,
            )
            summary = ut.get_today_summary()
            assert "cache_hit_by_purpose" in summary
            assert "memory" in summary["cache_hit_by_purpose"]


# ═══════════════════════════════════════════════════════════════════════════════
# 模板常量回归
# ═══════════════════════════════════════════════════════════════════════════════


class TestPromptTemplates:
    """验证提取模板的内部一致性。"""

    def test_system_prompt_mentions_types(self) -> None:
        # type 仅含语义类别；项目/用户维度由 scope 表达，不再出现 workspace_fact
        for t in ("preference", "fact", "correction", "relationship", "habit"):
            assert t in _EXTRACT_SYSTEM_PROMPT, f"system prompt 缺少 type: {t}"
        assert "workspace_fact" not in _EXTRACT_SYSTEM_PROMPT, (
            "workspace_fact 不应再作为 type 出现，应由 scope 表达项目/用户维度"
        )

    def test_user_template_placeholders(self) -> None:
        for ph in (
            "{conversation_transcript}",
            "{core_memories_list}",
            "{normal_memories_stable}",
            "{ts}",
        ):
            assert ph in _EXTRACT_USER_TEMPLATE, f"user 模板缺少占位符: {ph}"

    def test_templates_are_separated(self) -> None:
        """确认 system 和 user 模板已分离（旧 _EXTRACT_PROMPT_TEMPLATE 不应再被引用）。"""
        from crescent.capability.context import memory_extractor as me_module

        assert not hasattr(me_module, "_EXTRACT_PROMPT_TEMPLATE"), (
            "旧的合并 prompt 模板应被移除"
        )


# ═══════════════════════════════════════════════════════════════════════════════
# 准入护栏（docs §3 门 1 / §6 P0）
# ═══════════════════════════════════════════════════════════════════════════════


class TestAdmissionGuards:
    """类型定义不能只靠小模型自觉：准入不满足时确定性降级。"""

    _TODAY = "2026-10-14"

    def _guard(self, memories: list[dict]) -> list[dict]:
        extractor, *_ = _make_extractor()
        for m in memories:
            extractor._apply_admission_guards(m, memories, self._TODAY)
        return memories

    def test_one_off_event_downgraded_from_habit(self) -> None:
        """一次性日程被写成 habit → 降级 fact（主人最初痛点的那类数据）。"""
        memories = [
            {"type": "habit", "value": "用户有喝咖啡的习惯，曾设定下午 15:24 提醒去拿咖啡"}
        ]

        self._guard(memories)

        assert memories[0]["type"] == "fact"

    def test_habit_kept_when_user_self_describes(self) -> None:
        memories = [{"type": "habit", "value": "用户习惯早上先喝一杯咖啡"}]

        self._guard(memories)

        assert memories[0]["type"] == "habit"

    def test_habit_kept_when_repeated_in_batch(self) -> None:
        """本批 ≥2 次独立出现 = 稳定重复，保留 habit。"""
        memories = [
            {"type": "habit", "value": "用户每天早上去公园跑步"},
            {"type": "habit", "value": "用户早上去公园跑步"},
        ]

        self._guard(memories)

        assert [m["type"] for m in memories] == ["habit", "habit"]

    def test_correction_without_rule_marker_downgraded(self) -> None:
        """纯观点分歧不该拿到 correction 的必现特权。"""
        memories = [{"type": "correction", "value": "用户觉得助手刚才的代码风格不好看"}]

        self._guard(memories)

        assert memories[0]["type"] == "fact"

    def test_correction_with_rule_marker_kept(self) -> None:
        memories = [{"type": "correction", "value": "以后不要用 emoji 回复"}]

        self._guard(memories)

        assert memories[0]["type"] == "correction"

    def test_event_fact_without_date_falls_back_to_today(self) -> None:
        memories = [{"type": "fact", "value": "用户昨天去了杭州"}]

        self._guard(memories)

        assert memories[0]["occurred_at"] == self._TODAY

    def test_state_fact_keeps_occurred_at_empty(self) -> None:
        """状态型事实不该被硬填「首次得知日」。"""
        memories = [{"type": "fact", "value": "用户的下班时间是下午 5 点半"}]

        self._guard(memories)

        assert memories[0].get("occurred_at") is None

    def test_prompt_asks_for_valid_until(self) -> None:
        assert "valid_until" in _EXTRACT_SYSTEM_PROMPT
        assert "## 时效（valid_until）" in _EXTRACT_SYSTEM_PROMPT

    def test_prompt_asks_for_fact_kind(self) -> None:
        """fact 二分必须落成字段（§11.1 #1/#2 前置），否则事件型漏填日期会被吞。"""
        assert "fact_kind" in _EXTRACT_SYSTEM_PROMPT
        assert '"fact_kind": "event|state|null"' in _EXTRACT_SYSTEM_PROMPT
        assert "状态型（`fact_kind` = \"state\"）" in _EXTRACT_SYSTEM_PROMPT
        assert "事件型（`fact_kind` = \"event\"）" in _EXTRACT_SYSTEM_PROMPT


class TestFactKindGuards:
    """`fact_kind` 与 `occurred_at` 的一致性护栏。"""

    _TODAY = "2026-10-14"

    def _guard(self, memories: list[dict]) -> list[dict]:
        extractor, *_ = _make_extractor()
        for m in memories:
            extractor._apply_admission_guards(m, memories, self._TODAY)
        return memories

    def test_state_fact_clears_occurred_at(self) -> None:
        """状态型不该带发生时间：模型同时给了就清空，避免被当成事件型。"""
        memories = [
            {
                "type": "fact",
                "value": "用户的下班时间是下午 5 点半",
                "fact_kind": "state",
                "occurred_at": self._TODAY,
            }
        ]

        self._guard(memories)

        assert memories[0]["fact_kind"] == "state"
        assert memories[0]["occurred_at"] is None

    def test_event_fact_keeps_its_own_date(self) -> None:
        memories = [
            {
                "type": "fact",
                "value": "用户昨天去了杭州",
                "fact_kind": "event",
                "occurred_at": "2026-10-13",
            }
        ]

        self._guard(memories)

        assert memories[0]["fact_kind"] == "event"
        assert memories[0]["occurred_at"] == "2026-10-13"

    def test_unknown_fact_with_date_derives_event(self) -> None:
        """未判定 + 有日期 → 反向推导事件型（老数据 / 模型漏填字段）。"""
        memories = [
            {"type": "fact", "value": "用户参加了技术分享会", "occurred_at": "2026-10-07"}
        ]

        self._guard(memories)

        assert memories[0]["fact_kind"] == "event"

    def test_unknown_fact_without_date_stays_unknown(self) -> None:
        """未判定 + 无日期 → 保持 ""，绝不硬判 state（硬判会丢事件）。"""
        memories = [{"type": "fact", "value": "用户常驻北京"}]

        self._guard(memories)

        assert memories[0]["fact_kind"] == ""
        assert memories[0].get("occurred_at") is None

    def test_event_fact_without_any_date_falls_back_to_today(self) -> None:
        """模型判为事件型但既无日期也无时间词 → 兜底当天，保证 event ⇒ 有日期。"""
        memories = [{"type": "fact", "value": "用户参加了一场发布会", "fact_kind": "event"}]

        self._guard(memories)

        assert memories[0]["occurred_at"] == self._TODAY
        assert memories[0]["fact_kind"] == "event"

    def test_non_fact_type_drops_fact_kind(self) -> None:
        """fact_kind 只对 fact 有效。"""
        memories = [
            {"type": "preference", "value": "用户喜欢喝咖啡", "fact_kind": "event"},
            {"type": "habit", "value": "用户习惯早上先喝一杯咖啡", "fact_kind": "state"},
        ]

        self._guard(memories)

        assert [m["fact_kind"] for m in memories] == ["", ""]


class TestHabitEvidenceAcrossBatches:
    """§11.1 #1③：已有活跃 habit 的 `evidence_count >= 2` 也算跨批次证据。"""

    _TODAY = "2026-10-14"

    def _guard(
        self, memories: list[dict], existing: list[MemoryEntry] | None = None
    ) -> list[dict]:
        extractor, *_ = _make_extractor()
        for m in memories:
            extractor._apply_admission_guards(
                m, memories, self._TODAY, existing_entries=existing
            )
        return memories

    def test_without_existing_entries_behaviour_is_unchanged(self) -> None:
        """不传已有条目时行为与改造前完全一致：无证据的新 habit 候选仍降级成 fact。"""
        memories = [{"type": "habit", "value": "用户喝咖啡", "fact_kind": ""}]

        self._guard(memories)

        assert memories[0]["type"] == "fact"

    def test_existing_habit_with_evidence_keeps_candidate(self) -> None:
        memories = [{"type": "habit", "value": "用户喝咖啡", "fact_kind": ""}]
        existing = [
            MemoryEntry(key="mem_old", type="habit", value="用户喝咖啡", evidence_count=2)
        ]

        self._guard(memories, existing)

        assert memories[0]["type"] == "habit"

    def test_existing_habit_with_single_evidence_still_downgrades(self) -> None:
        memories = [{"type": "habit", "value": "用户喝咖啡", "fact_kind": ""}]
        existing = [
            MemoryEntry(key="mem_old", type="habit", value="用户喝咖啡", evidence_count=1)
        ]

        self._guard(memories, existing)

        assert memories[0]["type"] == "fact"

    def test_unrelated_existing_habit_does_not_help(self) -> None:
        memories = [{"type": "habit", "value": "用户喝咖啡", "fact_kind": ""}]
        existing = [
            MemoryEntry(key="mem_old", type="habit", value="每天跑步五公里", evidence_count=9)
        ]

        self._guard(memories, existing)

        assert memories[0]["type"] == "fact"


class TestFactKindModel:
    """`MemoryEntry.fact_kind` 的归一、向后兼容推导与存储往返。"""

    def test_normalize_fact_kind_accepts_only_whitelist(self) -> None:
        assert normalize_fact_kind("event") == "event"
        assert normalize_fact_kind("STATE") == "state"
        assert normalize_fact_kind(" state ") == "state"

    def test_normalize_fact_kind_rejects_junk(self) -> None:
        assert normalize_fact_kind(None) == ""
        assert normalize_fact_kind("") == ""
        assert normalize_fact_kind("啥也不是") == ""
        assert normalize_fact_kind("fact_kind") == ""

    def test_entry_derives_event_from_occurred_at(self) -> None:
        """向后兼容：老数据只有 occurred_at。"""
        entry = MemoryEntry(type="fact", value="用户去了杭州", occurred_at="2026-10-13")
        assert entry.fact_kind == "event"

    def test_entry_does_not_assume_state_without_date(self) -> None:
        """无日期**不**推导 state（事件型漏填也是无日期，硬推会丢事件）。"""
        entry = MemoryEntry(type="fact", value="用户常驻北京")
        assert entry.fact_kind == ""

    def test_entry_keeps_explicit_state_with_date(self) -> None:
        """显式 state 优先于 occurred_at 推导。"""
        entry = MemoryEntry(type="fact", value="用户常驻北京", fact_kind="state")
        assert entry.fact_kind == "state"

    def test_entry_normalizes_junk_fact_kind(self) -> None:
        entry = MemoryEntry(type="fact", value="x", fact_kind="随便写的")
        assert entry.fact_kind == ""

    def test_prompt_type_templates_still_intact(self) -> None:
        """改动 prompt 时不能碰掉 user 模板的占位符顺序。"""
        order = [
            _EXTRACT_USER_TEMPLATE.index("{conversation_transcript}"),
            _EXTRACT_USER_TEMPLATE.index("{core_memories_list}"),
            _EXTRACT_USER_TEMPLATE.index("{normal_memories_stable}"),
            _EXTRACT_USER_TEMPLATE.index("{ts}"),
        ]
        assert order == sorted(order)

    @pytest.mark.asyncio
    async def test_fact_kind_survives_payload_round_trip(self, tmp_path) -> None:
        """payload-only 字段：不入 SQL 列，但能被原样存回／读出，无需 schema 迁移。"""
        from crescent.storage.meta_db import MEMORY, MetaDB, _to_columns

        entry = MemoryEntry(
            type="fact",
            value="用户昨天去了杭州",
            fact_kind="event",
            occurred_at="2026-10-13",
        )
        data = asdict(entry)
        data["user_id"] = "u1"
        data["workspace_id"] = ""

        _cols, payload = _to_columns(MEMORY, data)
        assert "fact_kind" not in MEMORY.columns
        assert payload["fact_kind"] == "event"

        meta = MetaDB(tmp_path / "meta.db")
        try:
            await meta.upsert_memory_entry(data, replace_payload=True)
            row = await meta.get_memory_entry(entry.key)
        finally:
            meta.close()

        assert row is not None
        assert row["fact_kind"] == "event"
        assert row["occurred_at"] == "2026-10-13"
        # 读回形状与 MemoryEntry 兼容（memory_store 的复原方式）
        restored = MemoryEntry(
            **{k: v for k, v in row.items() if k in MemoryEntry.__dataclass_fields__}
        )
        assert restored.fact_kind == "event"
        assert restored.occurred_at == "2026-10-13"


# ═══════════════════════════════════════════════════════════════════════════════
# 提交审查后的修复回归（H1 / M1）
# ═══════════════════════════════════════════════════════════════════════════════


class TestReviewFixes:
    """审查 H1（evidence_count 断链）与 M1（相关性 query 用整批对话）。"""

    _TODAY = "2026-10-14"

    def _guard(self, memories: list[dict], existing: list[MemoryEntry] | None = None) -> None:
        extractor, *_ = _make_extractor()
        for m in memories:
            extractor._apply_admission_guards(
                m, memories, self._TODAY, existing_entries=existing
            )

    def test_batch_repeat_records_evidence_count(self) -> None:
        """同批两条相似 habit → 各自代表「2 次独立出现」，不能停在默认 1（审查 H1）。"""
        memories = [
            {"type": "habit", "value": "用户习惯早上先喝一杯咖啡"},
            {"type": "habit", "value": "用户习惯早上先喝一杯咖啡"},
        ]

        self._guard(memories)

        assert [m["type"] for m in memories] == ["habit", "habit"]
        assert [m["evidence_count"] for m in memories] == [2, 2]

    @pytest.mark.asyncio
    async def test_saved_entries_carry_evidence_count(self) -> None:
        """落盘必须带上证据次数，否则跨批次证据链永远断在默认值 1（审查 H1）。"""
        extractor, _llm, storage, _bus = _make_extractor()

        await extractor._save_memories(
            [{"type": "habit", "value": "用户习惯早上喝咖啡", "evidence_count": 2}],
            "user_001",
            "",
        )

        saved = storage.append_memory_entry.await_args.args[1]
        assert saved.evidence_count == 2

    def test_relevance_query_keeps_the_tail_lines(self) -> None:
        """M1：相关性 query 取对话尾部，而不是整批转写。"""
        text = "\n".join(f"line{i}" for i in range(10))

        query = MemoryExtractor._build_relevance_query(text)

        assert query.splitlines() == [f"line{i}" for i in range(4, 10)]

    def test_relevance_query_caps_length(self) -> None:
        """M1：再长的单条也要截到上限（否则 embedding 超长 + 词面分数被稀释）。"""
        query = MemoryExtractor._build_relevance_query("x" * 5000)

        assert len(query) == 600

    def test_template_header_matches_relevance_ranking(self) -> None:
        """模板段落名要与实际排序一致（原先写「按权重 / 重要性」，会误导模型）。"""
        assert "相关性" in _EXTRACT_USER_TEMPLATE


# ═══════════════════════════════════════════════════════════════════════════════
# 工作区用户记忆可见性：提取只产出工作区级记忆
# ═══════════════════════════════════════════════════════════════════════════════


class TestWorkspaceUserMemoryVisibility:
    """不可见用户级记忆的工作区，提取不得产出用户级记忆（配置说明 §4.6）。

    否则会凭空往全局池里塞「工作区私事」，而该工作区自己也看不见这些记忆。
    """

    _RAW = [
        {"type": "preference", "value": "用户喜欢美式咖啡", "tags": ["饮品", "咖啡"]},
        {"type": "fact", "value": "项目代码在 D 盘", "tags": ["项目"]},
    ]

    def _extractor(self, *, visible: bool):
        extractor, llm, storage, _bus = _make_extractor(
            llm_response=json.dumps(self._RAW, ensure_ascii=False)
        )
        storage.get_workspace = AsyncMock(return_value={"user_memory_visible": visible})
        storage.get_messages_from_indexed = AsyncMock(
            return_value=[
                (0, {"role": "user", "content": "记住我喜欢美式", "ts": "2026-10-18T09:00:00"}),
            ]
        )
        extractor._memory_store = MemoryStore()
        return extractor, llm, storage

    def _with_existing(self, extractor) -> None:
        extractor._memory_store.load_index(
            "u1",
            [{"type": "fact", "key": "g1", "value": "全局事实", "scope": "user", "active": True}],
        )
        extractor._memory_store.load_index(
            "u1:ws1",
            [{"type": "fact", "key": "w1", "value": "工作区事实", "scope": "workspace",
              "active": True}],
        )

    @pytest.mark.asyncio
    async def test_extract_session_forces_workspace_scope_when_invisible(self) -> None:
        extractor, _llm, storage = self._extractor(visible=False)

        await extractor._extract_session("s1", "u1", "ws1", seal_open=True)

        assert storage.append_memory_entry.await_count == 2
        for call in storage.append_memory_entry.await_args_list:
            assert call.args[1].scope == "workspace"
            assert call.args[2] == "ws1"

    @pytest.mark.asyncio
    async def test_extract_session_keeps_user_scope_when_visible(self) -> None:
        extractor, _llm, storage = self._extractor(visible=True)

        await extractor._extract_session("s1", "u1", "ws1", seal_open=True)

        scopes = [c.args[1].scope for c in storage.append_memory_entry.await_args_list]
        assert "user" in scopes

    @pytest.mark.asyncio
    async def test_existing_context_excludes_user_entries_when_invisible(self) -> None:
        """不可见时不能把全局记忆喂给模型（否则模型会去重/覆盖看不见的条目）。"""
        extractor, _llm, _storage = self._extractor(visible=False)
        self._with_existing(extractor)

        core, normal = await extractor._build_existing_memories_context(
            "u1", "ws1", "u: 随便聊聊", include_user=False
        )
        text = core + normal
        assert "工作区事实" in text
        assert "全局事实" not in text

        core2, normal2 = await extractor._build_existing_memories_context(
            "u1", "ws1", "u: 随便聊聊", include_user=True
        )
        assert "全局事实" in core2 + normal2

    @pytest.mark.asyncio
    async def test_post_process_ignores_global_entries_for_dedup_when_forced(self) -> None:
        """强制工作区级时：全局池里的同名条目不算重复（本工作区看不见它）。"""
        extractor, _llm, _storage = self._extractor(visible=False)
        extractor._memory_store = MemoryStore()
        extractor._memory_store.load_index(
            "u1",
            [{"type": "preference", "key": "g1", "value": "用户喜欢美式咖啡",
              "scope": "user", "active": True}],
        )

        forced = await extractor._post_process(
            [{"type": "preference", "value": "用户喜欢美式咖啡"}],
            "u1",
            "ws1",
            force_workspace=True,
        )
        assert [m["scope"] for m in forced] == ["workspace"]
        assert len(forced) == 1

        # 不强制时：全局池里的同 value 条目照旧去重（回归保护）
        visible_run = await extractor._post_process(
            [{"type": "preference", "value": "用户喜欢美式咖啡"}],
            "u1",
            "ws1",
            force_workspace=False,
        )
        assert visible_run == []

    @pytest.mark.asyncio
    async def test_post_process_normalizes_scope_without_force(self) -> None:
        extractor, _llm, _storage = self._extractor(visible=True)
        result = await extractor._post_process(
            [
                {"type": "fact", "value": "项目代码放在 D 盘目录", "scope": "workspace"},
                {"type": "fact", "value": "用户喜欢在清晨读一会儿书", "scope": "user"},
                {"type": "fact", "value": "用户的生日是 3 月 12 日"},
            ],
            "u1",
            "ws1",
        )
        assert [m["scope"] for m in result] == ["workspace", "user", "user"]

