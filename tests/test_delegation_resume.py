"""delegation 父任务恢复流 + watcher 唤醒可靠性测试。

对应设计与裁定: docs/设计文档/执行层.md
§10.3（恢复执行接回原 request）、§10.4（父任务输入取完整结果）、
§10.5（finish=length 受限续写）、§10.7（幂等重试与可恢复状态）、§10.8（测试护栏）。

覆盖此前**零覆盖**的三块能力：
- StreamRequestManager 请求生命周期（等待态保活 / 续接 / 取消 / 草稿）
- 同一 request 的 waiting_children → resumed → done 状态机（seq 单调、无缺口）
- DelegationWatcher 聚合、完整结果补充、唤醒入队失败重试与幂等
- TaskAgent 在 finish=length 下的受限续写与结果完整性元数据
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.core.event_bus import EventType
from crescent.execution.agent_parts.result_persister import loop_to_event
from crescent.execution.delegation_watcher import DelegationWatcher
from crescent.execution.task_agent import SPAWN_SUB_TASKS, TaskAgent
from crescent.models.context import CompressionConfig
from crescent.models.task import AgentLoop, Task, TaskStatus, loop_executes
from crescent.storage.blob_store import BlobStore
from crescent.storage.file_stores import FileAppendStore, FileStateStore
from crescent.storage.storage_manager import StorageManager
from crescent.web.stream_manager import StreamRequestManager


# ── fixtures / 辅助 ────────────────────────────────────────────────────────


@pytest.fixture
def storage():
    """真实（临时目录）存储：流式草稿与任务都需要落盘行为。"""
    with tempfile.TemporaryDirectory() as d:
        yield StorageManager(FileStateStore(d), FileAppendStore(d), base_dir=d)


async def _wait_until(cond, timeout: float = 2.0, interval: float = 0.01) -> bool:
    """轮询等待条件成立（避免依赖固定 sleep 时长）。"""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if cond():
            return True
        await asyncio.sleep(interval)
    return cond()


async def _wait_parked(mgr: StreamRequestManager, request_id: str) -> bool:
    """等到 runner 协程真正返回（而非仅内存状态已置等待态）。

    内存 status 在落草稿之前就被设置，只等 ``is_waiting`` 会与草稿写入竞争；
    等 runner task 结束可以确保 ``_park_request`` 已完成全部 await。
    """
    return await _wait_until(
        lambda: mgr.is_waiting(request_id) and mgr._runners[request_id]["task"].done()
    )


class _ScriptedAgent:
    """按脚本产出事件的假 TaskAgent（仅实现 execute_stream 契约）。"""

    def __init__(self, script: list[dict]):
        self._script = script
        self.calls = 0

    async def execute_stream(self, task, cancel_event=None, resume_event=None):
        self.calls += 1
        for evt in self._script:
            yield dict(evt)


class _BlockingAgent:
    """在收到放行信号前不产出任何事件的假 TaskAgent（用于观察运行中状态）。

    注意：放行用 Event 必须被强引用（挂在本对象上），匿名 ``asyncio.Event()``
    在事件循环被复用时会失效。
    """

    def __init__(self):
        self.release = asyncio.Event()
        self.started = asyncio.Event()

    async def execute_stream(self, task, cancel_event=None, resume_event=None):
        self.started.set()
        await self.release.wait()
        yield {"type": "done", "content": ""}


class _FakeQueue:
    """可控的 TaskQueue 替身：按序列返回 submit 结果并记录调用。"""

    def __init__(self, results: list[dict], delay: float = 0.0):
        self._results = list(results)
        self.delay = delay
        self.calls = 0
        self.entries: list = []

    async def submit(self, entry) -> dict:
        self.calls += 1
        self.entries.append(entry)
        if self.delay:
            await asyncio.sleep(self.delay)
        if len(self._results) > 1:
            return self._results.pop(0)
        return self._results[0]


def _task(task_id: str, **kw) -> Task:
    base = {
        "task_id": task_id,
        "user_id": "u1",
        "session_id": "s1",
        "workspace_id": "w1",
    }
    base.update(kw)
    return Task(**base)


# ═══════════════════════════════════════════════════════════════════════════════
# 一、恢复流接续（§10.3）
# ═══════════════════════════════════════════════════════════════════════════════


class TestStreamResume:
    """"同一 request 可续接事件通道"的状态机。"""

    @pytest.mark.asyncio
    async def test_waiting_request_is_kept_alive_without_end_signal(self, storage):
        """进入 waiting_children 后不发结束信号、不清理 request（前端不断流）。"""
        agent = _ScriptedAgent(
            [
                {"type": "segment_open", "kind": "result", "seg_id": 1},
                {"type": "token", "content": "abc", "seg_id": 1},
                {"type": "waiting_children", "task_id": "t1"},
            ]
        )
        mgr = StreamRequestManager(storage_manager=storage, task_agent=agent)
        task = _task("t1")
        rid = mgr.create_request(task)

        assert await _wait_parked(mgr, rid)
        # 等待态仍视为活跃：这是 §5.1 让子任务跳过会话门闩后的门控补偿
        assert mgr.has_active_requests("s1") is True
        # request_id 必须落到持久化 metadata（恢复时的唯一关联依据）
        assert task.metadata["request_id"] == rid

        queue = mgr._queues[rid]
        assert not any(item is None for item in list(queue._queue)), (
            "等待态不应发送结束信号，否则前端会断开并重连"
        )

        draft = await storage.get_stream_draft("s1", rid)
        assert draft["status"] == "waiting_children", "草稿须留在未终结状态以便刷新后接回"

    @pytest.mark.asyncio
    async def test_resume_continues_same_request_with_monotonic_seq(self, storage):
        """等待 → 接回 → 终态全在同一 request，seq 单调无缺口。"""
        agent = _ScriptedAgent(
            [
                {"type": "segment_open", "kind": "result", "seg_id": 1},
                {"type": "token", "content": "前半", "seg_id": 1},
                {"type": "waiting_children", "task_id": "t1"},
            ]
        )
        mgr = StreamRequestManager(storage_manager=storage, task_agent=agent)
        task = _task("t1")
        rid = mgr.create_request(task)
        assert await _wait_parked(mgr, rid)

        # DelegationWatcher 唤醒时读出的是**新构造**的 Task（运行时属性已丢失），
        # 只能靠 metadata 关联回原 request
        resumed = _task("t1", metadata={"request_id": rid})
        assert mgr.get_request_id_for_task(resumed) == rid
        assert mgr.is_waiting(rid) is True
        assert await mgr.attach(rid, resumed) is True
        assert mgr.is_waiting(rid) is False
        assert mgr.has_active_requests("s1") is True, "恢复执行期间会话仍应视为忙"

        await mgr.publish(rid, {"type": "segment_open", "kind": "result", "seg_id": 2})
        await mgr.publish(rid, {"type": "token", "content": "后半", "seg_id": 2})
        # 多轮 delegation：恢复阶段又进入等待态时不得收尾
        await mgr.publish(rid, {"type": "waiting_children", "task_id": "t1"})
        assert mgr.is_waiting(rid) is True
        assert await mgr.attach(rid, resumed) is True
        await mgr.publish(rid, {"type": "done", "content": "前半后半"})

        events = await storage.get_stream_draft_events("s1", rid)
        seqs = [e["seq"] for e in events]
        assert seqs == [1, 2, 3, 4, 5, 6, 7], f"seq 必须续接且无缺口: {seqs}"

        await mgr.finish(rid)
        assert mgr.is_waiting(rid) is False
        assert mgr.has_active_requests("s1") is False
        # 终态：草稿已清理（结果已写入会话消息）
        assert await storage.get_stream_draft("s1", rid) is None

    @pytest.mark.asyncio
    async def test_attach_rejected_when_request_not_waiting(self, storage):
        """非等待态不接续：渠道任务/运行中 request 保持后台执行语义。"""
        agent = _BlockingAgent()
        mgr = StreamRequestManager(storage_manager=storage, task_agent=agent)
        task = _task("t1")
        rid = mgr.create_request(task)
        # 等 runner 真正开始执行（仍在 streaming，未收到任何事件）
        await asyncio.wait_for(agent.started.wait(), timeout=2.0)

        # 运行中（streaming）不允许接续
        assert await mgr.attach(rid, task) is False
        # 不存在的 request
        assert await mgr.attach("no-such-request", task) is False
        # 没有关联 request 的任务返回空串
        assert mgr.get_request_id_for_task(_task("t9")) == ""

        agent.release.set()
        assert await _wait_until(lambda: mgr._runners[rid]["task"].done())

    @pytest.mark.asyncio
    async def test_cancel_during_waiting_closes_stream_and_blocks_resume(self, storage):
        """等待态取消：发结束信号 + 延迟清理 + 阻止恢复执行再接回。"""
        agent = _ScriptedAgent(
            [
                {"type": "token", "content": "x", "seg_id": 1},
                {"type": "waiting_children", "task_id": "t1"},
            ]
        )
        mgr = StreamRequestManager(storage_manager=storage, task_agent=agent)
        task = _task("t1")
        rid = mgr.create_request(task)
        assert await _wait_parked(mgr, rid)

        assert await mgr.cancel(rid) is True
        assert mgr.is_waiting(rid) is False
        assert mgr.has_active_requests("s1") is False
        queue = mgr._queues[rid]
        assert any(item is None for item in list(queue._queue)), "取消后必须发结束信号"
        # 已取消的 request 不接受恢复接续
        assert await mgr.attach(rid, _task("t1", metadata={"request_id": rid})) is False
        assert await storage.get_stream_draft("s1", rid) is not None
        draft = await storage.get_stream_draft("s1", rid)
        assert draft["status"] == "cancelled"

    @pytest.mark.asyncio
    async def test_waiting_draft_discoverable_by_list(self, storage):
        """等待态草稿必须能被列表接口发现（页面刷新后接回）。"""
        agent = _ScriptedAgent(
            [
                {"type": "token", "content": "x", "seg_id": 1},
                {"type": "waiting_children", "task_id": "t1"},
            ]
        )
        mgr = StreamRequestManager(storage_manager=storage, task_agent=agent)
        rid = mgr.create_request(_task("t1"))
        assert await _wait_parked(mgr, rid)

        drafts = await storage.list_stream_drafts("s1")
        assert [d["request_id"] for d in drafts] == [rid]

    @pytest.mark.asyncio
    async def test_waiting_draft_marked_interrupted_on_restart(self, storage):
        """进程重启后等待态草稿不可能再被接续，必须标记 interrupted 而非滞留。"""
        agent = _ScriptedAgent(
            [
                {"type": "token", "content": "x", "seg_id": 1},
                {"type": "waiting_children", "task_id": "t1"},
            ]
        )
        mgr = StreamRequestManager(storage_manager=storage, task_agent=agent)
        rid = mgr.create_request(_task("t1"))
        assert await _wait_parked(mgr, rid)

        fresh = StreamRequestManager(storage_manager=storage, task_agent=agent)
        await fresh.mark_interrupted_drafts()
        draft = await storage.get_stream_draft("s1", rid)
        assert draft["status"] == "interrupted"
        assert await storage.scan_interrupted_drafts() == []
        await mgr.cleanup(rid)


# ═══════════════════════════════════════════════════════════════════════════════
# 二、DelegationWatcher：完整结果 + 唤醒可靠性（§10.4 / §10.5 / §10.7）
# ═══════════════════════════════════════════════════════════════════════════════


async def _seed_delegation(storage, child_result: str, child_meta: dict | None = None):
    """落盘一对「等待子任务的父任务 + 已终态子任务」。

    父任务含**派发轮** loop（loop_index=0，带 ``delegations`` + ``waiting_children``）：
    子 Agent 结果必须回填到该轮（与普通工具结果同路），而不是另开一条汇总消息。
    """
    parent = _task(
        "parent1",
        description="父任务",
        status=TaskStatus.WAITING_CHILDREN,
        metadata={
            "delegations": [
                {
                    "delegation_id": "d1",
                    "status": "running",
                    "child_task_ids": ["parent1__sub_alpha"],
                    "loop_index": 0,
                    "agents": [
                        {
                            "sub_task_id": "parent1__sub_alpha",
                            "sub_id": "alpha",
                            "goal": "子任务 alpha",
                        }
                    ],
                }
            ]
        },
    )
    await storage.save_task(parent)
    dispatch_loop = AgentLoop(
        loop_index=0,
        thinking={"result": ""},
        delegations=[
            {
                "delegation_id": "d1",
                "type": "sub_agent",
                "status": "submitted",
                "max_parallel": 3,
            }
        ],
        waiting_children=True,
        timestamp="2026-10-09T00:00:00",
    )
    await storage.append_task_event(parent, loop_to_event(dispatch_loop))
    child = _task(
        "parent1__sub_alpha",
        parent_id="parent1",
        description="子任务 alpha",
        status=TaskStatus.COMPLETED,
        result=child_result,
        metadata={"sub_id": "alpha", "delegation_id": "d1", **(child_meta or {})},
    )
    await storage.save_task(child)
    return parent, child


async def _backfilled_results(storage) -> list[dict]:
    """取父任务全部 loop 里回填的 execute 条目（按轮次顺序）。"""
    reloaded = await storage.get_task_with_loops("parent1", "w1")
    return [ex for loop in reloaded.agent_loops for ex in loop_executes(loop)]


def _watcher(storage, queue, blob_store=None, compression_config=None) -> DelegationWatcher:
    w = DelegationWatcher(
        AsyncMock(),
        queue,
        storage,
        blob_store=blob_store,
        compression_config=compression_config,
    )
    # 测试内不真等退避延迟
    w._wake_retry_base_delay = 0.0
    w._wake_retry_attempts = 3
    return w


def _pending(
    results: dict | None = None,
    children: dict | None = None,
) -> dict:
    return {
        "parent_task_id": "parent1",
        "workspace_id": "w1",
        "children": children or {"parent1__sub_alpha": "parent1__sub_alpha"},
        "finished": set(),
        "results": results if results is not None else {},
    }


class TestDelegationWatcherWake:
    @pytest.mark.asyncio
    async def test_parent_gets_full_child_result_not_display_summary(self, storage):
        """父 Agent 输入取完整 result，而不是事件里的 500 字符展示摘要。"""
        long_result = "A" * 800 + "【末尾结论】"
        parent, _ = await _seed_delegation(storage, long_result)
        queue = _FakeQueue([{"status": "running"}])
        watcher = _watcher(storage, queue)

        # 模拟事件携带的展示摘要（被截断到 500）
        await watcher._wake_parent(
            "d1",
            _pending(
                results={
                    "parent1__sub_alpha": {
                        "task_id": "parent1__sub_alpha",
                        "sub_id": "alpha",
                        "goal": "子任务 alpha",
                        "success": True,
                        "summary": long_result[:500],
                        "error": "",
                    }
                }
            ),
        )

        reloaded = await storage.get_task_with_loops("parent1", "w1")
        entries = await _backfilled_results(storage)
        assert len(entries) == 1, "子结果应回填进派发轮（而不是新开一条消息/新开一轮）"
        assert entries[0]["tool_name"] == SPAWN_SUB_TASKS
        result_text = entries[0]["tool_result"]
        assert "【末尾结论】" in result_text, "末尾结论必须出现在父任务上下文中"
        assert len(result_text) > 800
        assert "结果 806 字符" in result_text, "应显式给出结果长度，便于判断完整性"
        assert reloaded.status == TaskStatus.RUNNING
        assert queue.calls == 1
        # 派发轮自身的 delegation 信息（只给前端）必须原样保留
        assert reloaded.agent_loops[0].delegations[0]["delegation_id"] == "d1"

    @pytest.mark.asyncio
    async def test_incomplete_reason_and_loop_guard_surface_to_parent(self, storage):
        """子任务被截断/被循环保护终止时，父 Agent 必须看得到区分信息。"""
        parent, _ = await _seed_delegation(
            storage,
            "半截内容" * 50,
            child_meta={
                "incomplete_reason": "finish_length",
                "last_finish_reason": "length",
                "loop_guard": {"triggered": True, "reason": "overuse", "after_truncation": True},
            },
        )
        queue = _FakeQueue([{"status": "running"}])
        watcher = _watcher(storage, queue)
        await watcher._wake_parent("d1", _pending())

        entries = await _backfilled_results(storage)
        result_text = entries[0]["tool_result"]
        assert "完整性: 结果被服务端长度上限截断" in result_text
        assert "循环保护介入（overuse，发生在截断之后）" in result_text

    @pytest.mark.asyncio
    async def test_submit_retry_succeeds_after_transient_rejection(self, storage):
        """入队被拒（会话队列深度上限）是瞬时的，应退避重试而非直接放弃。"""
        await _seed_delegation(storage, "ok")
        queue = _FakeQueue(
            [
                {"status": "rejected", "reason": "session_queue_full"},
                {"status": "rejected", "reason": "session_queue_full"},
                {"status": "running"},
            ]
        )
        watcher = _watcher(storage, queue)
        await watcher._wake_parent("d1", _pending())

        assert queue.calls == 3
        parent = await storage.get_task("parent1", "w1")
        assert parent.status == TaskStatus.RUNNING
        delegations = parent.metadata["delegations"]
        assert delegations[0]["status"] == "completed"
        assert "d1" not in watcher._pending

    @pytest.mark.asyncio
    async def test_final_rejection_keeps_parent_recoverable(self, storage):
        """重试耗尽后父任务不得变成孤儿：保持等待态 + delegation 未完结 + 保留登记。"""
        await _seed_delegation(storage, "ok")
        queue = _FakeQueue([{"status": "rejected", "reason": "session_queue_full"}])
        watcher = _watcher(storage, queue)
        watcher._pending["d1"] = _pending()
        await watcher._wake_parent("d1", _pending())

        assert queue.calls == 3, "应尝试到上限次数"
        parent = await storage.get_task("parent1", "w1")
        # 关键：状态未被改写 → 重启 recover() 仍能扫到它并重试
        assert parent.status == TaskStatus.WAITING_CHILDREN
        assert parent.metadata["delegations"][0]["status"] == "running"
        assert "d1" in watcher._pending, "不能丢掉 watcher 登记"
        assert "completed_at" not in parent.metadata["delegations"][0]

    @pytest.mark.asyncio
    async def test_wake_is_idempotent_for_completed_delegation(self, storage):
        """同一 delegation 已唤醒过则跳过，避免重复入队。"""
        parent, _ = await _seed_delegation(storage, "ok")
        parent.metadata["delegations"][0]["status"] = "completed"
        await storage.save_task(parent)
        queue = _FakeQueue([{"status": "running"}])
        watcher = _watcher(storage, queue)
        await watcher._wake_parent("d1", _pending())
        assert queue.calls == 0

    @pytest.mark.asyncio
    async def test_concurrent_wake_only_submits_once(self, storage):
        """事件路径与启动恢复路径并发触发时只入队一次。"""
        await _seed_delegation(storage, "ok")
        queue = _FakeQueue([{"status": "running"}], delay=0.05)
        watcher = _watcher(storage, queue)

        await asyncio.gather(
            watcher._wake_parent("d1", _pending()),
            watcher._wake_parent("d1", _pending()),
        )
        assert queue.calls == 1

    @pytest.mark.asyncio
    async def test_wake_parent_missing_parent_clears_pending(self, storage):
        """父任务不存在时清理登记（无法恢复，不应无限持有）。"""
        queue = _FakeQueue([{"status": "running"}])
        watcher = _watcher(storage, queue)
        watcher._pending["d1"] = _pending()
        await watcher._wake_parent("d1", _pending())
        assert "d1" not in watcher._pending
        assert queue.calls == 0

    @pytest.mark.asyncio
    async def test_rebuild_from_task_keeps_full_result(self, storage):
        """重启恢复路径同样不得截断子结果，且父任务被成功唤醒。"""
        long_result = "B" * 700 + "【恢复路径末尾】"
        await _seed_delegation(storage, long_result)
        queue = _FakeQueue([{"status": "running"}])
        watcher = _watcher(storage, queue)
        parent = await storage.get_task("parent1", "w1")
        await watcher._rebuild_from_task(parent)

        assert queue.calls == 1, "全部子任务已终态 → 重建时直接唤醒父任务"
        entries = await _backfilled_results(storage)
        assert "【恢复路径末尾】" in entries[0]["tool_result"], "恢复路径的子结果也必须是全文"
        assert "d1" not in watcher._pending


# ═══════════════════════════════════════════════════════════════════════════════
# 二·补、批次终态事件（前端子 Agent 卡片收尾）
# ═══════════════════════════════════════════════════════════════════════════════


class TestChildResultBackfill:
    """子 Agent 结果回填派发轮：与普通工具结果同路（用户口径 2026-10-09）。

    此前结果以 ``metadata["delegation_summary"]`` 另起一条 ``[K+1.5]`` user 消息，
    位置固定在用户输入之后 → 每批唤醒都改动该位置，打断其后的全部前缀缓存
    （KV 断裂），且后一批会覆盖前一批（旧缺口 G6）。
    """

    @pytest.mark.asyncio
    async def test_backfill_is_idempotent(self, storage):
        """重复唤醒/重试/重入不得重复回填同一条结果。"""
        await _seed_delegation(storage, "ok")
        watcher = _watcher(storage, _FakeQueue([{"status": "running"}]))
        parent = await storage.get_task_with_loops("parent1", "w1")

        await watcher._write_child_results_to_loop(parent, "d1", _pending())
        await watcher._write_child_results_to_loop(parent, "d1", _pending())

        entries = await _backfilled_results(storage)
        assert len(entries) == 1
        assert entries[0]["delegation_id"] == "d1"

    @pytest.mark.asyncio
    async def test_loop_event_deduped_by_loop_index(self, storage):
        """同 loop_index 的补写事件按「最后一条」去重，轮次顺序与数量不变。"""
        await _seed_delegation(storage, "ok")
        watcher = _watcher(storage, _FakeQueue([{"status": "running"}]))
        parent = await storage.get_task_with_loops("parent1", "w1")
        pending = _pending(
            results={
                "parent1__sub_alpha": {
                    "sub_id": "alpha",
                    "goal": "子任务 alpha",
                    "success": True,
                    "summary": "回填正文",
                    "error": "",
                }
            }
        )
        await watcher._write_child_results_to_loop(parent, "d1", pending)

        raw_events = await storage.read_task_events("parent1", "w1")
        assert len(raw_events) == 1, "读取侧按 loop_index 去重"
        # 文件里确实是两条（append-only O(1)：补写不重写已有事件）
        task = await storage.get_task("parent1", "w1")
        loop_path = storage._resolve_task_loop_path(task)
        assert len(await storage._append.read_all(loop_path)) == 2
        reloaded = await storage.get_task_with_loops("parent1", "w1")
        assert len(reloaded.agent_loops) == 1, "读取侧必须按 loop_index 去重"
        # 去重后取的是最后一条（已含回填结果），而不是最初那条
        assert "回填正文" in loop_executes(reloaded.agent_loops[0])[0]["tool_result"]

    @pytest.mark.asyncio
    async def test_large_child_results_are_blobified(self, storage, tmp_path):
        """子结果超阈值与工具结果同策略：上下文留预览 + read_blob 引用。"""
        long_text = "子结果正文" * 60
        await _seed_delegation(storage, long_text)
        blob_store = BlobStore(base_dir=tmp_path)
        config = CompressionConfig(blob_threshold=100, blob_preview_chars=20)
        watcher = _watcher(
            storage,
            _FakeQueue([{"status": "running"}]),
            blob_store=blob_store,
            compression_config=config,
        )
        parent = await storage.get_task_with_loops("parent1", "w1")
        await watcher._write_child_results_to_loop(
            parent,
            "d1",
            _pending(
                results={
                    "parent1__sub_alpha": {
                        "sub_id": "alpha",
                        "goal": "子任务 alpha",
                        "success": True,
                        "summary": long_text,
                        "error": "",
                    }
                }
            ),
        )

        result_text = (await _backfilled_results(storage))[0]["tool_result"]
        assert "read_blob(ref_id=" in result_text
        assert len(result_text) < len(long_text)
        blob_ids = await blob_store.list_blobs("w1")
        assert len(blob_ids) == 1, "完整子结果必须可在 blob 中取回"
        chunk = await blob_store.read("w1", blob_ids[0])
        assert chunk is not None and long_text in chunk.text

    @pytest.mark.asyncio
    async def test_missing_dispatch_loop_is_tolerated(self, storage):
        """派发轮找不到（历史数据/已清理）时只告警，不影响唤醒入队。"""
        parent = _task(
            "parent1",
            description="父任务",
            status=TaskStatus.WAITING_CHILDREN,
            metadata={
                "delegations": [
                    {"delegation_id": "d1", "status": "running", "loop_index": 7}
                ]
            },
        )
        await storage.save_task(parent)
        queue = _FakeQueue([{"status": "running"}])
        watcher = _watcher(storage, queue)

        await watcher._write_child_results_to_loop(parent, "d1", _pending())
        assert await _backfilled_results(storage) == []


class TestDelegationBatchEndEvent:
    """delegation 路径必须发布 SUB_AGENTS_BATCH_END。

    此前全仓只有 spawn 路径的 ``_publish_spawn_batch_end``，delegation 路径没有任何
    发布者 → 前端批次头徽标永远关不掉，子项全部 ✓ 之后仍停在「执行中」
    （前端 ``chat.js`` 的 ``sub_agents_batch_end`` 分支是唯一的收尾入口）。
    """

    @staticmethod
    def _payloads(watcher) -> list[dict]:
        return [
            call.args[1]
            for call in watcher._event_bus.publish.await_args_list
            if call.args and call.args[0] == EventType.SUB_AGENTS_BATCH_END
        ]

    @staticmethod
    def _one_child_results(success: bool = True) -> dict:
        return {
            "parent1__sub_alpha": {
                "sub_id": "alpha",
                "goal": "子任务 alpha",
                "success": success,
                "summary": "摘要",
            }
        }

    @pytest.mark.asyncio
    async def test_payload_carries_container_locator(self, storage):
        """载荷必须带 parent_task_id / session_id / loop_index——前端靠这三项定位容器。"""
        parent, _ = await _seed_delegation(storage, "子结果")
        # 父任务第 2 轮提交的 delegation：容器 data-loop-index 也是这个值
        parent.metadata["delegations"][0]["loop_index"] = 1
        await storage.save_task(parent)
        watcher = _watcher(storage, _FakeQueue([{"status": "running"}]))

        await watcher._wake_parent("d1", _pending(results=self._one_child_results()))

        payloads = self._payloads(watcher)
        assert len(payloads) == 1, "批次终态事件必须恰好发布一次"
        payload = payloads[0]
        assert payload["parent_task_id"] == "parent1"
        assert payload["session_id"] == "s1"
        assert payload["loop_index"] == 1, "loop_index 必须与容器 data-loop-index 同源"
        assert payload["delegation_id"] == "d1"
        # 前端只读 results 的 .length 与 .success
        assert payload["results"] == [{"sub_id": "alpha", "success": True}]

    @pytest.mark.asyncio
    async def test_payload_does_not_leak_full_child_result(self, storage):
        """绝不能把 _hydrate_full_results 灌进去的**完整** result 当 WS 载荷发出去。

        展示摘要必须保持有界（06 §10.4）；发全文会让 WebSocket 载荷暴涨。
        """
        long_result = "B" * 5000 + "【尾部结论】"
        await _seed_delegation(storage, long_result)
        watcher = _watcher(storage, _FakeQueue([{"status": "running"}]))

        await watcher._wake_parent("d1", _pending(results=self._one_child_results()))

        raw = json.dumps(self._payloads(watcher)[0], ensure_ascii=False)
        assert len(raw) < 500, f"批次终态载荷必须保持有界，实际 {len(raw)} 字符"
        assert "B" * 100 not in raw, "完整子结果不得进 WS 载荷"

    @pytest.mark.asyncio
    async def test_published_even_when_wake_ultimately_fails(self, storage):
        """入队最终失败也要发布：批次完成是子任务的事实，不能挂在「执行中」。"""
        await _seed_delegation(storage, "子结果")
        queue = _FakeQueue([{"status": "rejected", "reason": "会话队列已满"}])
        watcher = _watcher(storage, queue)

        await watcher._wake_parent("d1", _pending(results=self._one_child_results()))

        assert queue.calls == 3, "前提：入队被拒且重试耗尽"
        assert self._payloads(watcher), "入队失败时批次终态事件仍须发布，否则徽标挂死"

    @pytest.mark.asyncio
    async def test_failed_child_reported_in_payload(self, storage):
        """失败子任务照实上报，前端才好显示「n/m 成功」。"""
        await _seed_delegation(storage, "子结果")
        watcher = _watcher(storage, _FakeQueue([{"status": "running"}]))

        await watcher._wake_parent(
            "d1", _pending(results=self._one_child_results(success=False))
        )

        assert self._payloads(watcher)[0]["results"] == [
            {"sub_id": "alpha", "success": False}
        ]

    @pytest.mark.asyncio
    async def test_no_duplicate_event_for_already_completed_delegation(self, storage):
        """已唤醒过的 delegation 走幂等跳过分支，不得重复发布。"""
        parent, _ = await _seed_delegation(storage, "子结果")
        parent.metadata["delegations"][0]["status"] = "completed"
        await storage.save_task(parent)
        watcher = _watcher(storage, _FakeQueue([{"status": "running"}]))

        await watcher._wake_parent("d1", _pending(results=self._one_child_results()))

        assert self._payloads(watcher) == [], "幂等跳过分支不应发布批次终态事件"

    @pytest.mark.asyncio
    async def test_published_on_restart_recovery_path(self, storage):
        """重启恢复（_rebuild_from_task）也必须发布，否则重启后徽标挂死。"""
        await _seed_delegation(storage, "子结果")
        watcher = _watcher(storage, _FakeQueue([{"status": "running"}]))

        await watcher._rebuild_from_task(await storage.get_task("parent1", "w1"))

        assert len(self._payloads(watcher)) == 1


# ═══════════════════════════════════════════════════════════════════════════════
# 三、finish=length 受限续写与完整性元数据（§5.4 / §10.5）
# ═══════════════════════════════════════════════════════════════════════════════


def _make_agent() -> TaskAgent:
    """构造仅需循环守卫/续写逻辑的轻量 TaskAgent。"""
    from crescent.core.tool_dialects import DialectRegistry

    llm = MagicMock()
    llm.get_last_finish_reason = MagicMock(return_value="stop")
    llm.get_tool_dialect = MagicMock(return_value=DialectRegistry.get().get_dialect("native"))
    return TaskAgent(
        llm_engine=llm,
        context_manager=MagicMock(),
        context_pipeline=AsyncMock(),
        tool_manager=MagicMock(),
        plugin_manager=AsyncMock(),
        task_registry=MagicMock(),
        storage_manager=AsyncMock(),
        event_bus=AsyncMock(),
    )


class TestLengthContinuation:
    def test_truncated_final_round_triggers_one_continuation(self):
        agent = _make_agent()
        task = _task("t1")
        loop = AgentLoop(loop_index=0, finish_reason="length")

        assert (
            agent._should_continue_after_truncation(task, loop, False, 0, 30) is True
        )
        assert task.metadata["length_continuations"] == 1
        # 第二次不再续写（上限 1）
        assert agent._should_continue_after_truncation(task, loop, False, 1, 30) is False

        prompt = agent._build_truncation_continuation_prompt()
        assert "不要再调用任何工具" in prompt
        assert "思考段" in prompt, "必须同时约束思考段长度，否则续写轮会再次截断"
        assert "最终结果" in prompt

    def test_no_continuation_when_tools_were_called(self):
        """截断发生在工具调用轮：交给无效调用解析路径，不在协议中途盲目续写。"""
        agent = _make_agent()
        task = _task("t1")
        loop = AgentLoop(loop_index=0, finish_reason="length")
        assert (
            agent._should_continue_after_truncation(task, loop, True, 0, 30) is False
        )
        assert "length_continuations" not in task.metadata

    def test_no_continuation_without_budget_or_without_length(self):
        agent = _make_agent()
        task = _task("t1")
        # 无循环预算（本轮即最后一轮）
        assert (
            agent._should_continue_after_truncation(
                task, AgentLoop(loop_index=29, finish_reason="length"), False, 29, 30
            )
            is False
        )
        # 正常收尾
        assert (
            agent._should_continue_after_truncation(
                task, AgentLoop(loop_index=0, finish_reason="stop"), False, 0, 30
            )
            is False
        )

    def test_resolve_finish_reason_uses_aggregator(self):
        agent = _make_agent()
        agg = MagicMock()
        agg.finish_reason = "length"
        holder: dict = {"native_aggregator": agg}
        assert agent._resolve_loop_finish_reason(holder) == "length"
        # 无聚合器（流中断/降级/纯字符串兜底）→ 回落 provider 侧记录
        assert agent._resolve_loop_finish_reason({}) == "stop"

    def test_integrity_metadata_marks_finish_length(self):
        agent = _make_agent()
        task = _task("t1")
        task.agent_loops = [
            AgentLoop(loop_index=0, finish_reason="stop"),
            AgentLoop(loop_index=1, finish_reason="length"),
        ]
        agent._record_integrity_metadata(task)
        assert task.metadata["incomplete_reason"] == "finish_length"
        assert task.metadata["last_finish_reason"] == "length"

    def test_integrity_metadata_records_loop_guard(self):
        agent = _make_agent()
        task = _task("t1")
        loop_a = AgentLoop(loop_index=0, finish_reason="stop")
        loop_a.executes = [{"tool_name": "web_search"}, {"tool_name": "file_read"}]
        loop_b = AgentLoop(
            loop_index=1,
            finish_reason="length",
            force_stop=True,
            force_stop_reason="overuse",
        )
        loop_b.executes = [{"tool_name": "file_read"}, {"tool_name": "file_read"}]
        task.agent_loops = [loop_a, loop_b]

        agent._record_integrity_metadata(task)
        guard = task.metadata["loop_guard"]
        assert guard["triggered"] is True
        assert guard["reason"] == "overuse"
        assert guard["repeated_tools"] == {"file_read": 3}
        assert guard["repeated_total"] == 3
        assert guard["after_truncation"] is True
        assert task.metadata["incomplete_reason"] == "finish_length"

    def test_integrity_metadata_clears_stale_incomplete_flag(self):
        """上一轮唤醒留下的截断标记在新一轮正常收尾时必须清除。"""
        agent = _make_agent()
        task = _task("t1")
        task.metadata["incomplete_reason"] = "finish_length"
        task.agent_loops = [AgentLoop(loop_index=0, finish_reason="stop")]
        agent._record_integrity_metadata(task)
        assert "incomplete_reason" not in task.metadata
        assert task.metadata["loop_guard"]["triggered"] is False


class TestFinishNContinuation:
    """「finish=N 却零工具调用」→ 一次受限续写。

    事故形态（2026-11-02 实测，task 2026110216482168559395）：九轮实验后收尾轮
    输出 ``[[ANSWER finish=N]]…现在开始整理呀``、无工具调用 → 循环按「无工具调用」
    停止 → 全任务无 ``finish=Y`` → 交付物回退成这句过程说明。
    """

    @staticmethod
    def _loop(
        index: int = 0, finish: bool | None = False, result: str = "现在开始整理呀"
    ) -> AgentLoop:
        thinking: dict = {"result": result}
        if finish is not None:
            thinking["result_finish"] = finish
        return AgentLoop(loop_index=index, thinking=thinking)

    def test_explicit_finish_n_without_tools_triggers_one_continuation(self):
        agent = _make_agent()
        task = _task("t1")
        loop = self._loop()

        assert agent._should_continue_after_finish_n(task, loop, False, 0, 30) is True
        assert task.metadata["finish_n_continuations"] == 1
        # 第二次不再续写（上限 1）：再误标也只多花一轮
        assert agent._should_continue_after_finish_n(task, loop, False, 1, 30) is False

        prompt = agent._build_finish_n_continuation_prompt()
        assert "finish=N" in prompt and "finish=Y" in prompt
        assert "工具" in prompt, "必须点明「还需要执行就在本轮调用工具」这条出路"
        assert "征询用户意见" in prompt, "向用户提问是合法收尾，不能逼模型硬编一个交付"
        # 标记形态随当轮方言渲染，不硬编码 [[ANSWER]]
        assert "[[ANSWER finish=Y]]" in prompt

    def test_no_continuation_when_tools_were_called(self):
        """有工具调用的 finish=N 是正常形态（过程说明 + 继续干活），不干预。"""
        agent = _make_agent()
        task = _task("t1")
        assert agent._should_continue_after_finish_n(task, self._loop(), True, 0, 30) is False
        assert "finish_n_continuations" not in task.metadata

    def test_no_continuation_for_unlabeled_or_finish_y(self):
        agent = _make_agent()
        task = _task("t1")
        # 未标注（存量会话 / 模型忘标注）→ 旧行为不变，不额外跑轮次
        assert (
            agent._should_continue_after_finish_n(task, self._loop(finish=None), False, 0, 30)
            is False
        )
        # finish=Y 且零工具调用 = 正常收尾
        assert (
            agent._should_continue_after_finish_n(task, self._loop(finish=True), False, 0, 30)
            is False
        )
        assert "finish_n_continuations" not in task.metadata

    def test_no_continuation_without_budget(self):
        agent = _make_agent()
        task = _task("t1")
        # 本轮已是最后一轮（无循环预算）→ 只能带着标记收尾
        assert (
            agent._should_continue_after_finish_n(
                task, self._loop(index=29), False, 29, 30
            )
            is False
        )

    def test_integrity_metadata_marks_finish_n_only(self):
        agent = _make_agent()
        task = _task("t1")
        task.agent_loops = [
            AgentLoop(loop_index=0, finish_reason="stop"),
            self._loop(index=1),
        ]
        agent._record_integrity_metadata(task)
        assert task.metadata["incomplete_reason"] == "finish_n_only"

    def test_integrity_metadata_prefers_finish_length(self):
        """截断与 finish=N 同时出现时，finish_length 是更具体的原因。"""
        agent = _make_agent()
        task = _task("t1")
        task.agent_loops = [
            AgentLoop(
                loop_index=0,
                finish_reason="length",
                thinking={"result": "半句", "result_finish": False},
            )
        ]
        agent._record_integrity_metadata(task)
        assert task.metadata["incomplete_reason"] == "finish_length"

    def test_integrity_metadata_not_marked_when_finish_y_exists(self):
        agent = _make_agent()
        task = _task("t1")
        task.agent_loops = [
            AgentLoop(
                loop_index=0,
                finish_reason="stop",
                thinking={"result": "交付", "result_finish": True},
            ),
            self._loop(index=1),
        ]
        agent._record_integrity_metadata(task)
        assert "incomplete_reason" not in task.metadata


# ═══════════════════════════════════════════════════════════════════════════════
# 四、并发复用同一 TaskAgent 时的 per-call 状态隔离
# ═══════════════════════════════════════════════════════════════════════════════


class TestConcurrentPerCallState:
    """TaskAgent 被并发任务复用时，本轮状态必须落在 per-call holder 上。

    回归 ``docs/审查与方案/代码审查报告.md`` §并发：``bootstrap/parts/execution.py``
    全进程只创建一个 ``TaskAgent``，被所有并发任务复用（delegation 同批子 Agent 亦然）。
    曾把 native 聚合器与 reasoning 累积挂到 ``self`` 上——同批并发时**后启动任务会覆盖
    先启动任务的聚合器**，``finish_reason`` 与工具桶错配 → ``parsed["tool_calls"]`` 恒空
    → 工具一个都不执行。实测 3 路并发中 2 路零工具调用（日志特征：
    ``native 流完成 … tool_calls=3`` 紧接着 ``native 解析 … tool_calls=0``）。
    """

    @staticmethod
    def _pieces(index: int, name: str | None, args: str | None) -> dict:
        """构造一片 tool_call delta（与 ``_build_tool_call_pieces`` 同形）。

        真实流式里 name/id 只在首片出现，arguments 是同一个 JSON 的逐段切片——
        所以续片必须省略 name，参数按片段切分而不是拼接两个完整 JSON。
        """
        piece: dict = {"index": index}
        if name:
            piece["name"] = name
        if args:
            piece["arguments"] = args
        return piece

    async def _drive(
        self,
        agent: TaskAgent,
        deltas: list,
        gate: asyncio.Event | None = None,
        task_id: str = "t",
    ) -> tuple[dict, dict]:
        """跑完一次 native 流消费 + 结构合并，返回 (parsed, holder)。

        ``gate`` 非空时：首块之后等待它 set，用于把本路流停在半途、让出执行权，
        从而复现「A 半途 → B 全跑完 → A 再收尾」的并发交错。
        """
        from crescent.core.parts import SegmentIdAllocator
        from crescent.core.tool_dialects import DialectRegistry
        from crescent.execution.xml_stream_parser import XMLStreamParser

        allocator = SegmentIdAllocator()
        parser = XMLStreamParser(allocator=allocator)
        holder: dict = {}
        task = _task(task_id)

        async def _stream():
            for i, delta in enumerate(deltas):
                if gate is not None and i == 1:
                    await gate.wait()
                yield delta

        async for _ in agent._consume_structured_stream(
            task,
            _stream(),
            parser,
            allocator,
            lambda evt: {"type": "segment", "_evt": evt},
            None,
            0,
            holder,
        ):
            pass

        parsed: dict = {}
        agent._merge_structured_parsed(
            task,
            0,
            parsed,
            parser.full_text,
            DialectRegistry.get().get_dialect("native"),
            holder,
            use_api_tools=True,
        )
        return parsed, holder

    @pytest.mark.asyncio
    async def test_concurrent_rounds_keep_own_tool_calls(self):
        """A 路半途被 B 路插进并跑完，A 收尾时仍必须解析出自己的工具调用。"""
        from crescent.core.llm_engine import StreamDelta

        agent = _make_agent()
        gate = asyncio.Event()

        deltas_a = [
            StreamDelta(reasoning_content="甲的推理"),
            StreamDelta(tool_call_delta=[self._pieces(0, "file_read", '{"path": "')]),
            StreamDelta(tool_call_delta=[self._pieces(0, None, 'a.py"}')]),
            StreamDelta(finish_reason="tool_calls"),
        ]
        deltas_b = [
            StreamDelta(tool_call_delta=[self._pieces(0, "command_executor", '{"command": "ls"}')]),
            StreamDelta(tool_call_delta=[self._pieces(1, "file_list", '{"path": "."}')]),
            StreamDelta(finish_reason="tool_calls"),
        ]

        round_a = asyncio.create_task(self._drive(agent, deltas_a, gate, task_id="sub_a"))
        round_b = asyncio.create_task(self._drive(agent, deltas_b, None, task_id="sub_b"))
        # A 先启动（已写入自己的聚合器）后在首块处挂起 → B 完整跑完一轮
        parsed_b, _ = await round_b
        gate.set()
        parsed_a, _ = await round_a

        assert [c["tool_name"] for c in parsed_b["tool_calls"]] == [
            "command_executor",
            "file_list",
        ]
        assert [c["tool_name"] for c in parsed_a["tool_calls"]] == ["file_read"], (
            "A 路被 B 路聚合器覆盖时会拿到 B 的调用（或空）→ 工具静默不执行"
        )
        assert len(parsed_a["tool_calls"]) == 1, "同 index 的两片参数必须聚合成一个调用"
        assert parsed_a["tool_calls"][0]["tool_params"] == {"path": "a.py"}

    @pytest.mark.asyncio
    async def test_per_call_state_never_lives_on_the_shared_agent(self):
        """两轮之间不共享聚合器 / reasoning，且 self 上不得残留本轮状态。"""
        from crescent.core.llm_engine import StreamDelta

        agent = _make_agent()
        _, holder_a = await self._drive(
            agent,
            [StreamDelta(reasoning_content="甲的推理"), StreamDelta(finish_reason="stop")],
            task_id="sub_a",
        )
        _, holder_b = await self._drive(
            agent,
            [StreamDelta(reasoning_content="乙的推理"), StreamDelta(finish_reason="stop")],
            task_id="sub_b",
        )

        assert holder_a["native_reasoning"] == "甲的推理"
        assert holder_b["native_reasoning"] == "乙的推理"
        assert holder_a["native_aggregator"] is not holder_b["native_aggregator"]
        # 核心不变量：per-call 状态不得挂到被复用的实例上
        assert getattr(agent, "_native_aggregator", None) is None
        assert getattr(agent, "_native_reasoning", None) is None

    @pytest.mark.asyncio
    async def test_native_round_does_not_leak_reasoning_into_text_round(self):
        """native 轮之后紧跟文本方言轮：后者思考段不得继承前者的 reasoning。"""
        from crescent.capability.extension.base_plugin import HookContext
        from crescent.core.llm_engine import StreamDelta
        from crescent.core.parts import SegmentIdAllocator
        from crescent.core.tool_dialects import DialectRegistry
        from crescent.execution.task_agent import _make_event_framer
        from crescent.execution.xml_stream_parser import XMLStreamParser

        agent = _make_agent()
        await self._drive(
            agent,
            [StreamDelta(reasoning_content="上一轮的推理"), StreamDelta(finish_reason="stop")],
            task_id="sub_a",
        )

        captured: list[str] = []
        real_parse = agent._parse_llm_response

        def _spy(full_response, dialect, native_reasoning=""):
            captured.append(native_reasoning)
            return real_parse(full_response, dialect, native_reasoning=native_reasoning)

        agent._parse_llm_response = _spy  # type: ignore[method-assign]

        # 文本方言轮：走 _consume_llm_result 的 str 降级分支 + _finalize_llm_response
        task = _task("sub_b")
        parser = XMLStreamParser(allocator=SegmentIdAllocator())
        holder: dict = {}
        async for _ in agent._consume_llm_result(
            task,
            "[[ANSWER]]文本轮结果[[/ANSWER]]",
            parser,
            SegmentIdAllocator(),
            _make_event_framer(task, 0, 0),
            None,
            0,
            holder,
        ):
            pass
        async for _ in agent._finalize_llm_response(
            task,
            0,
            parser,
            HookContext(task_id=task.task_id, loop_index=0, data={}),
            _make_event_framer(task, 0, 0),
            DialectRegistry.get().get_dialect("text"),
            holder,
        ):
            pass

        assert captured == [""], "文本轮不得继承上一轮 native reasoning（旧实现挂 self 会串台）"
