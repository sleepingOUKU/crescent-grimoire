"""StreamRequestManager — 流式请求管理器。

管理 Web SSE 流式请求的生命周期：
1. send 接口创建 Runner（asyncio.Task），与 SSE 连接解耦
2. Runner 将事件写入 asyncio.Queue（pub/sub）+ stream_drafts（持久化）
3. SSE 端点从 Queue 消费事件
4. 支持 cancel / pause / resume
5. TTL 超时清理

架构关键：执行（Runner）与投递（SSE）解耦。
客户端断线不影响 Runner，恢复从 stream_drafts 回放。

设计文档: docs/设计文档/Web层.md §4
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from crescent.execution.task_agent import TaskAgent
    from crescent.models.task import Task
    from crescent.storage.storage_manager import StorageManager

logger = logging.getLogger(__name__)

# 流式事件节奏诊断（默认关闭）：设置 CRESCENT_STREAM_TRACE=1 后，Runner 每 50 个事件
# 打印一次 monotonic 时间戳与段开关，用于判断后端是「逐 token 稳定外发」还是
# 「生成期静默、末尾批量外发」。生产环境保持关闭，零开销。
_STREAM_TRACE = os.environ.get("CRESCENT_STREAM_TRACE", "") == "1"

# 视为「仍活跃」的 request 状态（会话门控判据，docs/设计文档/执行层.md）：
# - streaming：Runner 正在执行
# - waiting_children：父任务等 delegation 子任务终态，request 保活中。
#   此时 Runner 的 asyncio.Task 已结束，但恢复执行会接续同一 request，
#   若按 Runner 是否 done 判断会误判为空闲，导致用户可在 delegation 中途插话。
_ACTIVE_STATUSES = ("streaming", "waiting_children")


class StreamRequestManager:
    """流式请求管理器 — Runner 与 SSE 投递解耦。

    Runner 是独立 asyncio.Task，持续将事件写入：
    - asyncio.Queue（供 SSE 端点实时消费）
    - stream_drafts（持久化，支持断线恢复）

    SSE 端点仅是 Queue 的订阅者，断线不影响 Runner。
    """

    # Runner 最大超时（秒）
    _RUNNER_TIMEOUT = 300  # 5 minutes

    def __init__(
        self,
        storage_manager: StorageManager,
        task_agent: TaskAgent,
    ) -> None:
        """
        Args:
            storage_manager: 存储管理器。
            task_agent: TaskAgent 实例（复用单例）。
        """
        self._storage = storage_manager
        self._task_agent = task_agent
        # request_id -> Runner info
        self._runners: dict[str, dict] = {}
        # request_id -> asyncio.Queue (pub/sub channel)
        self._queues: dict[str, asyncio.Queue] = {}
        # session_id -> set of request_ids (index for cleanup)
        self._session_index: dict[str, set[str]] = {}

    async def mark_interrupted_drafts(self) -> None:
        """P2-11: 服务启动时调用——把 status=streaming/paused 的草稿标记为 interrupted。

        上次进程崩溃/重启后遗留的流式草稿不再可恢复，标记后前端可提示用户。
        """
        try:
            drafts = await self._storage.scan_interrupted_drafts()
            for draft in drafts:
                session_id = draft.get("session_id", "")
                request_id = draft.get("request_id", "")
                if not session_id or not request_id:
                    continue
                await self._storage.save_stream_draft(
                    session_id,
                    request_id,
                    status="interrupted",
                    full_text=draft.get("full_text", ""),
                    task_id=draft.get("task_id", ""),
                )
            if drafts:
                logger.info("已标记 %d 个中断草稿为 interrupted", len(drafts))
        except Exception as e:
            logger.warning("mark_interrupted_drafts failed: %s", e)

    def create_request(self, task: Task, request_id: str | None = None) -> str:
        """为流式任务创建请求并启动 Runner。

        Args:
            task: 任务对象（由 SessionManager.process_input_stream 创建）。
            request_id: 请求 ID，不指定则自动生成。

        Returns:
            request_id
        """
        if request_id is None:
            request_id = str(uuid4()).replace("-", "")[:20]

        task._request_id = request_id
        # 同步落进 metadata：DelegationWatcher 唤醒父任务时从存储读回的是**新构造**
        # 的 Task 对象，运行时属性 _request_id 会丢失，恢复执行只能靠 metadata 关联
        # 回原 request（docs/设计文档/执行层.md）。
        task.metadata["request_id"] = request_id
        queue: asyncio.Queue = asyncio.Queue(maxsize=10000)
        cancel_event = asyncio.Event()

        runner_task = asyncio.create_task(
            self._run_stream(task, request_id, queue, cancel_event),
            name=f"stream-runner-{request_id}",
        )

        self._runners[request_id] = {
            "task": runner_task,
            "cancel_event": cancel_event,
            "session_id": task.session_id,
            "task_id": task.task_id,
            "created_at": time.monotonic(),
            # ── 恢复流接续状态（docs/设计文档/执行层.md）──
            # 父任务提交 delegation 后 request 需保活，等待子任务全部终态后由恢复
            # 执行接续发布事件；为此必须保留 task 引用、累计序号与全文。
            # status: streaming | waiting_children | done | cancelled | interrupted
            "task_ref": task,
            "status": "streaming",
            "seq": 0,
            "full_text": "",
        }
        self._queues[request_id] = queue

        # session index
        sid = task.session_id
        if sid not in self._session_index:
            self._session_index[sid] = set()
        self._session_index[sid].add(request_id)
        return request_id

    async def consume(
        self,
        request_id: str,
        after_seq: int = -1,
    ) -> AsyncGenerator[dict, None]:
        """SSE 端点调用：消费流式事件。

        先从 stream_drafts 回放缺失事件（after_seq 之后），
        再从 Queue 实时消费。

        Args:
            request_id: 请求 ID。
            after_seq: 从该 seq 之后开始回放（断线恢复用）。
        """
        # 1. 回放缺失事件
        if request_id in self._runners:
            session_id = self._runners[request_id]["session_id"]
            if after_seq >= 0:
                events = await self._storage.get_stream_draft_events(
                    session_id, request_id, after_seq=after_seq
                )
                for evt in events:
                    yield evt
            elif after_seq == -1:
                # 首次连接：回放所有已缓存事件
                events = await self._storage.get_stream_draft_events(session_id, request_id)
                for evt in events:
                    yield evt

        # 2. 实时消费 Queue
        queue = self._queues.get(request_id)
        if queue is None:
            yield {"type": "error", "code": "not_found", "message": "请求不存在或已过期"}
            return

        while True:
            info = self._runners.get(request_id)
            if info is None:
                return
            waiting = info.get("status") == "waiting_children"
            # TTL 兜底：运行超过 _RUNNER_TIMEOUT 的请求强制取消并清理。
            # 等待 delegation 子任务期间豁免——该阶段的终止保证来自子任务自身
            # max_loops（无墙钟超时设计），若按 TTL 清理会切断恢复流
            # （docs/设计文档/执行层.md）。
            if not waiting and time.monotonic() - info["created_at"] > self._RUNNER_TIMEOUT:
                info["cancel_event"].set()
                await self.cleanup(request_id)
                yield {"type": "error", "code": "timeout", "message": "流式请求超时"}
                return

            try:
                evt = await asyncio.wait_for(queue.get(), timeout=15.0)
            except TimeoutError:
                # 心跳保活；request 已终态或已清理时终止，
                # 避免迟到/重复订阅者无限挂起
                info = self._runners.get(request_id)
                if info is None:
                    return
                status = info.get("status", "streaming")
                if status == "waiting_children":
                    # 等待态：runner 虽已结束，但 request 期望被恢复执行接续。
                    # 此处返回会让 EventSource 断流重连并触发 404 噪声，
                    # 故必须保持连接直到恢复阶段到达终态。
                    yield {"type": "heartbeat"}
                    continue
                if status not in _ACTIVE_STATUSES or info["task"].done():
                    return
                yield {"type": "heartbeat"}
                continue

            if evt is None:
                # Runner 发送 None 表示结束
                break

            yield evt

    async def cancel(self, request_id: str) -> bool:
        """取消流式请求。"""
        info = self._runners.get(request_id)
        if info is None:
            return False
        info["cancel_event"].set()
        if info.get("status") == "waiting_children":
            # 等待态时 runner 已结束，set cancel_event 已无人监听；置为 cancelled
            # 以阻止后续恢复执行再把本 request 接回去（attach 只认 waiting_children）。
            # 同时必须自己走收尾流程：runner 停在等待态返回时**没有**安排延迟清理
            # （否则恢复流会被切断），此处若不补上，request 会永久滞留在
            # _runners/_queues 里，SSE 订阅端也收不到结束信号
            # （docs/设计文档/执行层.md）。
            info["status"] = "cancelled"
            task = info.get("task_ref")
            session_id = info.get("session_id", "")
            if task is not None and session_id:
                await self._save_draft(
                    session_id,
                    request_id,
                    task,
                    "cancelled",
                    full_text=info.get("full_text", ""),
                    last_seq=int(info.get("seq", 0)),
                )
            queue = self._queues.get(request_id)
            if queue is not None:
                await self._finish_stream(queue, request_id)
            logger.info("Stream cancel requested（等待态）: request_id=%s", request_id)
            return True
        logger.info("Stream cancel requested: request_id=%s", request_id)
        return True

    def get_request_info(self, request_id: str) -> dict | None:
        """获取请求信息。"""
        info = self._runners.get(request_id)
        if info is None:
            return None
        status = info.get("status", "streaming")
        return {
            "request_id": request_id,
            "session_id": info["session_id"],
            "task_id": info["task_id"],
            "status": status,
            # waiting_children 的 Runner 已结束但 request 仍活跃，故按状态而非
            # task.done() 判断（与 has_active_requests 同源，§10.3）
            "running": status in _ACTIVE_STATUSES,
        }

    def get_session_requests(self, session_id: str) -> list[str]:
        """获取会话的所有活跃 request_id。"""
        return list(self._session_index.get(session_id, set()))

    def has_active_requests(self, session_id: str) -> bool:
        """会话是否存在未完成的流式请求（Web 单任务门控用，多任务队列设计 §5）。

        判据是 request 的显式 ``status``（streaming / waiting_children），而不是
        Runner 的 asyncio.Task 是否结束：

        - 等待态（waiting_children）的 Runner 虽已结束，但 request 期望被恢复执行
          接续。这是 §5.1 让 delegation 子任务跳过会话门闩后的门控补偿——子任务
          不再占用 `_session_running`，若此处也返回 False，用户就可在 delegation
          进行中插入新消息（docs/设计文档/执行层.md）。
        - 恢复执行期间（status 回到 streaming）Runner 同样是已完成的那个 Task，
          按 task.done() 判断也会误判为空闲。
        """
        for request_id in self._session_index.get(session_id, set()):
            info = self._runners.get(request_id)
            if info is None:
                continue
            if info.get("status") in _ACTIVE_STATUSES:
                return True
        return False

    def get_active_request_for_task(self, session_id: str, task_id: str) -> str | None:
        """会话内是否有活跃流请求正执行指定任务，返回 request_id（无则 None）。

        Web 任务经流式执行、不提交 TaskQueue，不占用会话门闩；干预归属校验
        （渠道分源，多任务队列设计 §6.3）的 Web 侧判据用本方法。活跃判据与
        has_active_requests 同源（显式 status，含 delegation 等待态）。
        """
        for request_id in self._session_index.get(session_id, set()):
            info = self._runners.get(request_id)
            if info is None:
                continue
            if info.get("task_id") == task_id and info.get("status") in _ACTIVE_STATUSES:
                return request_id
        return None

    # ── 恢复流接续（docs/设计文档/执行层.md）──────────────────────────────

    def is_waiting(self, request_id: str) -> bool:
        """request 是否处于 delegation 等待态（等子任务全部终态）。"""
        info = self._runners.get(request_id)
        return bool(info) and info.get("status") == "waiting_children"

    def get_request_id_for_task(self, task: Task) -> str:
        """取任务关联的 request_id（优先运行时属性，其次持久化 metadata）。

        恢复执行时 DelegationWatcher 从存储读回的是新构造的 Task 对象，
        运行时属性 ``_request_id`` 已丢失，必须依赖 metadata 中的持久化值。
        """
        rid = getattr(task, "_request_id", "") or ""
        if rid:
            return rid
        return str((task.metadata or {}).get("request_id", "") or "")

    async def attach(self, request_id: str, task: Task) -> bool:
        """把恢复执行的父任务接回原 request（等待态 → streaming）。

        Returns:
            True 表示已接续，调用方应把后续每个事件交给 :meth:`publish` 发布；
            False 表示该 request 不存在或不在等待态，调用方应按普通后台任务
            处理（只消费终态）。
        """
        info = self._runners.get(request_id)
        if info is None or self._queues.get(request_id) is None:
            return False
        if info.get("status") != "waiting_children":
            return False
        info["status"] = "streaming"
        info["task_id"] = task.task_id
        info["task_ref"] = task
        # 续接计时从恢复点重新起算，避免等待期间耗尽 _RUNNER_TIMEOUT
        info["created_at"] = time.monotonic()
        task._request_id = request_id
        logger.info(
            "Stream 恢复执行接回原 request: request_id=%s, task_id=%s, 续接 seq=%s",
            request_id,
            task.task_id,
            info.get("seq", 0),
        )
        return True

    async def publish(self, request_id: str, evt: dict[str, Any]) -> bool:
        """恢复执行期间把事件发布到已存在的 request（序号续接、写草稿、入队）。

        与 ``_publish_stream_event()`` 共用同一条发布路径，保证 seq 单调、全文
        累积与草稿状态由同一个发布者维护（docs/设计文档/执行层.md）。
        """
        info = self._runners.get(request_id)
        queue = self._queues.get(request_id)
        if info is None or queue is None:
            return False
        task = info.get("task_ref")
        if task is None:
            return False
        seq = int(info.get("seq", 0)) + 1
        info["seq"] = seq
        full_text = await self._publish_stream_event(
            evt, seq, info.get("full_text", ""), task, request_id, queue
        )
        info["full_text"] = full_text
        if evt.get("type") == "waiting_children":
            # 多轮 delegation：汇总阶段又派生了新一批子任务，重新进入等待态。
            # 终止保证来自子任务自身 max_loops，此处不设墙钟超时。
            info["status"] = "waiting_children"
        return True

    async def finish(self, request_id: str) -> None:
        """恢复执行到达终态：结束 request（写终态草稿 + 清理 + 发结束信号）。

        与 ``_run_stream`` 正常结束路径保持一致：先落一份终态草稿（便于断线回放
        拿到最后一帧），再删除草稿（结果已写入 ``session_messages.jsonl``），
        最后发结束信号并延迟清理 request 资源。
        """
        info = self._runners.get(request_id)
        queue = self._queues.get(request_id)
        if queue is None:
            return
        task = info.get("task_ref") if info else None
        session_id = info.get("session_id", "") if info else ""
        if info is not None:
            info["status"] = "done"
        if task is not None and session_id:
            await self._save_draft(
                session_id,
                request_id,
                task,
                "done",
                full_text=info.get("full_text", ""),
                last_seq=int(info.get("seq", 0)),
            )
            await self._storage.delete_stream_draft(session_id, request_id)
        logger.info("Stream 恢复执行完成: request_id=%s", request_id)
        await self._finish_stream(queue, request_id)

    async def cleanup(self, request_id: str) -> None:
        """清理请求资源。"""
        info = self._runners.pop(request_id, None)
        self._queues.pop(request_id, None)
        if info:
            sid = info["session_id"]
            self._session_index.get(sid, set()).discard(request_id)
            if not info["task"].done():
                info["task"].cancel()
        logger.debug("Stream cleanup: request_id=%s", request_id)

    async def cleanup_all(self) -> None:
        """清理所有请求（服务关闭时）。"""
        for rid in list(self._runners.keys()):
            await self.cleanup(rid)

    async def _run_stream(
        self,
        task: Task,
        request_id: str,
        queue: asyncio.Queue[Any],
        cancel_event: asyncio.Event,
    ) -> None:
        """Runner 协程：执行 TaskAgent.execute_stream 并分发事件。

        每个事件同时写入：
        1. asyncio.Queue（供 SSE 实时消费）
        2. stream_drafts（持久化，支持回放）

        特殊路径（docs/设计文档/执行层.md）：父任务提交 delegation 后进入
        ``WAITING_CHILDREN``，``execute_stream`` 随之结束。此时**不能**结束本
        request——前端仍在原气泡等待汇总阶段，DelegationWatcher 会在子任务全部
        终态后唤醒父任务、由恢复执行接续发布事件。故该路径只把 request 置为等待态
        并保活（保留队列、序号、全文与 task 引用），不发结束信号、不清理资源。
        """
        seq = 0
        full_text = ""
        session_id = task.session_id
        parked = False
        gen = self._task_agent.execute_stream(task, cancel_event=cancel_event)

        try:
            # 初始化草稿
            await self._save_draft(session_id, request_id, task, "streaming")

            async for evt in gen:
                seq += 1
                full_text = await self._publish_stream_event(
                    evt, seq, full_text, task, request_id, queue
                )
                if evt.get("type") == "waiting_children":
                    parked = True
                    break

            if parked:
                # 显式关闭上游生成器：break 只是放弃继续迭代，不触发其 finally；
                # 不关会让 TaskAgent 的运行表注销、干预队列清理等收尾延迟到 GC
                await self._aclose_generator(gen)
                await self._park_request(request_id, task, session_id, full_text, seq)
                logger.info(
                    "Stream Runner 进入等待态（delegation 子任务执行中）: request_id=%s, seq=%d",
                    request_id,
                    seq,
                )
                return

            # 正常结束
            await self._save_draft(
                session_id, request_id, task, "done", full_text=full_text, last_seq=seq
            )
            logger.info("Stream Runner completed: request_id=%s, seq=%d", request_id, seq)

            # 任务完成后清理 stream_drafts（结果已写入 session_messages.jsonl）
            await self._storage.delete_stream_draft(session_id, request_id)
            logger.debug("Stream drafts cleaned: request_id=%s", request_id)

        except asyncio.CancelledError:
            await self._save_draft(
                session_id, request_id, task, "cancelled", full_text=full_text, last_seq=seq
            )
            logger.info("Stream Runner cancelled: request_id=%s", request_id)

        except Exception as e:
            await self._handle_stream_error(
                e, task, request_id, session_id, full_text, seq, queue
            )

        finally:
            # 等待态不做收尾：_finish_stream 会发结束信号并延迟清理 request，
            # 那正是恢复流无法接续的根因（§10.3）
            if not parked:
                await self._finish_stream(queue, request_id)

    @staticmethod
    async def _aclose_generator(gen: Any) -> None:
        """安全关闭异步生成器（已结束/正在运行/不支持 aclose 时静默跳过）。"""
        try:
            await gen.aclose()
        except (RuntimeError, AttributeError):
            pass

    async def _park_request(
        self,
        request_id: str,
        task: Task,
        session_id: str,
        full_text: str,
        seq: int,
    ) -> None:
        """把 request 置为等待态并保活（不发结束信号、不清理资源）。

        等待期间前端 EventSource 保持连接（``consume()`` 持续发心跳、TTL 豁免），
        DelegationWatcher 唤醒父任务后由 ``attach()`` + ``publish()`` 接续同一
        request 的事件流（seq 连续），直到最终终态才 ``finish()``。
        """
        info = self._runners.get(request_id)
        if info is not None:
            info["status"] = "waiting_children"
            info["seq"] = seq
            info["full_text"] = full_text
        # 复用 _save_draft：草稿写失败绝不影响任务（等待态本身已在内存置好，
        # 落盘只是恢复辅助）
        await self._save_draft(
            session_id, request_id, task, "waiting_children", full_text=full_text, last_seq=seq
        )

    async def _save_draft(
        self,
        session_id: str,
        request_id: str,
        task: Task,
        status: str,
        full_text: str = "",
        last_seq: int = 0,
    ) -> None:
        """持久化流式草稿快照（初始化 / 周期快照 / 终态共用）。

        草稿是「尽力而为」的断线恢复辅助，**不是任务交付物**：写入失败绝不能
        中断流式执行——否则一次瞬时的文件写竞争（Windows 下 ``os.replace`` 与
        并发读取草稿的请求撞车，抛 ``PermissionError [WinError 5]``）就会让整个
        任务被判为失败（见 logs/crescent.log 2026-10-02 13:25:09 事故）。

        ``full_text`` 为累计全文，本次失败的内容会在下一次周期/终态快照中一并
        写入（即「累加到下一次保存」）。故对瞬时失败做少量快速重试，仍失败则
        仅告警放弃本次写入，绝不向上抛异常。
        """
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                await self._storage.save_stream_draft(
                    session_id,
                    request_id,
                    status=status,
                    full_text=full_text,
                    task_id=task.task_id,
                    last_seq=last_seq,
                )
                return
            except Exception as e:  # noqa: BLE001 — 草稿写失败绝不影响任务执行
                last_err = e
                if attempt < 2:
                    # 短退避后重试：Windows 文件占用通常瞬时可释放
                    await asyncio.sleep(0.15 * (attempt + 1))
        logger.warning(
            "流式草稿保存失败（不影响任务，内容累加到下次快照）: "
            "request_id=%s status=%s last_seq=%d err=%s",
            request_id,
            status,
            last_seq,
            last_err,
        )

    async def _publish_stream_event(
        self,
        evt: dict[str, Any],
        seq: int,
        full_text: str,
        task: Task,
        request_id: str,
        queue: asyncio.Queue[Any],
    ) -> str:
        """分发单个流式事件：补序号 → 累积文本 → 持久化 → 入队 → 周期快照。

        返回累积后的全文（token 事件累加，其它事件原样透传）。
        """
        evt["seq"] = seq
        evt["request_id"] = request_id
        session_id = task.session_id

        if _STREAM_TRACE and (
            evt.get("type") == "segment_open"
            or evt.get("type") == "segment_close"
            or seq % 50 == 0
        ):
            logger.debug(
                "[StreamTrace] req=%s seq=%d type=%s kind=%s content_len=%d t=%.3f",
                request_id,
                seq,
                evt.get("type", ""),
                evt.get("kind", ""),
                len(evt.get("content", "") or ""),
                time.monotonic(),
            )

        # 追踪文本内容
        if evt.get("type") == "token":
            full_text += evt.get("content", "")

        # 持久化到 events.jsonl（纯追加 O(1)）
        if evt.get("type") not in ("_loop_result",):
            await self._storage.append_stream_draft_event(session_id, request_id, evt)

        # 推入 Queue（非阻塞，满则丢弃旧事件）
        try:
            queue.put_nowait(evt)
        except asyncio.QueueFull:
            logger.warning("Stream queue full: request_id=%s, dropping event", request_id)

        # 定期更新草稿快照（每 20 个事件）
        if seq % 20 == 0:
            await self._save_draft(
                session_id,
                request_id,
                task,
                "streaming",
                full_text=full_text,
                last_seq=seq,
            )
        return full_text

    async def _handle_stream_error(
        self,
        exc: Exception,
        task: Task,
        request_id: str,
        session_id: str,
        full_text: str,
        seq: int,
        queue: asyncio.Queue[Any],
    ) -> None:
        """异常终态：记录 error 事件 + 草稿置 interrupted + 入队 error 事件。"""
        logger.exception("Stream Runner error: request_id=%s", request_id)
        error_evt = {
            "type": "error",
            "code": "runner_error",
            "message": str(exc),
            "request_id": request_id,
            "session_id": session_id,
            "seq": seq + 1,
        }
        await self._storage.append_stream_draft_event(session_id, request_id, error_evt)
        await self._save_draft(
            session_id, request_id, task, "interrupted", full_text=full_text, last_seq=seq
        )
        try:
            queue.put_nowait(error_evt)
        except asyncio.QueueFull:
            pass

    async def _finish_stream(self, queue: asyncio.Queue[Any], request_id: str) -> None:
        """收尾：发送结束信号，并延迟清理请求资源。"""
        # 置终态：仅覆盖活跃态，保留已显式取消/完成的语义。
        # has_active_requests() 依赖该状态而非 Runner 是否 done（§10.3）。
        info = self._runners.get(request_id)
        if info is not None and info.get("status") in _ACTIVE_STATUSES:
            info["status"] = "done"

        # 发送结束信号
        try:
            queue.put_nowait(None)
        except asyncio.QueueFull:
            pass

        # 延迟清理请求资源：给正在消费的 SSE 订阅者留出排空队列的时间
        # （避免 _runners/_queues 永久增长造成内存泄漏）
        async def _delayed_cleanup() -> None:
            await asyncio.sleep(30.0)
            await self.cleanup(request_id)

        asyncio.create_task(_delayed_cleanup(), name=f"stream-cleanup-{request_id}")
