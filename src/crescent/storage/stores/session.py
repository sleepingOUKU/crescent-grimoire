"""SessionMixin — 会话 / pinned / 消息 / 列表 / 删除 / 流式草稿。"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from datetime import datetime
from pathlib import Path

from crescent.models.constants import (
    SESSION_TYPE_CHANNEL,
    SESSION_TYPE_GENERAL,
)

logger = logging.getLogger(__name__)

# 系统级会话类型（general / channel）：列表接口始终返回，不受 limit 约束。
_SYSTEM_SESSION_TYPES = (SESSION_TYPE_GENERAL, SESSION_TYPE_CHANNEL)

# 未终结的流式草稿状态。
# - streaming / paused：Runner 尚未收尾
# - waiting_children：父任务在等 delegation 子任务终态，request 保活中
#   （docs/设计文档/执行层.md），刷新页面时仍应能被发现并接回
_STREAM_DRAFT_UNFINISHED = ("streaming", "paused", "waiting_children")


class SessionMixin:
    """会话元数据、消息与流式草稿。"""

    # ── 路径 ──────────────────────────────────────────────────

    @staticmethod
    def _session_messages_path(session_id: str) -> str:
        return f"sessions/{session_id}/session_messages.jsonl"

    @staticmethod
    def _session_pinned_path(session_id: str) -> str:
        return f"sessions/{session_id}/pinned.json"

    @staticmethod
    def _session_context_state_path(session_id: str) -> str:
        # 上下文游标（两次折叠之间逐字节不变，保住 KV Cache 前缀）
        return f"sessions/{session_id}/context_state.json"

    @staticmethod
    def _session_fold_records_dir(session_id: str) -> str:
        # 折叠记录目录：一条记录一个文件（FIFO 整条淘汰 = 删一个文件；见 docs/审查与方案/上下文压缩目标形态.md §3）
        return f"sessions/{session_id}/fold_records"

    @staticmethod
    def _session_fold_records_legacy_path(session_id: str) -> str:
        # 旧物理形态：单文件 JSON 数组，已被目录取代（读取时自动迁移）
        return f"sessions/{session_id}/fold_records.json"

    @staticmethod
    def _session_rounds_path(session_id: str) -> str:
        # chat 模式的 Round 分区缓存（append-only，一行一个已封口 Round）。
        # 纯缓存：丢失 / 写失败只是下次重新分区，不影响正确性（见 rounds.py）
        return f"sessions/{session_id}/rounds.jsonl"

    @staticmethod
    def _status_queries_path(session_id: str) -> str:
        # 状态查询类问答的后台留档（不入会话历史，见多任务队列设计 §6.2）
        return f"sessions/{session_id}/status_queries.jsonl"

    @staticmethod
    def _session_memory_cursor_path(session_id: str) -> str:
        # 记忆提取游标（每 session 一个文件）。2026-10-10 起由
        # users/{uid}/memory_cursor/{sid}.json 迁到 session 目录：游标本就按
        # session 隔离，放这里与历史/折叠记录同生共死，且删除时无需反查 user_id。
        return f"sessions/{session_id}/memory_cursor.json"

    # ── 会话元数据 ─────────────────────────────────────────────

    async def get_session(self, session_id: str) -> dict | None:
        """读取会话元数据。"""
        return await self._meta.get_session(session_id)

    async def update_session(self, session_id: str, data: dict) -> None:
        """更新会话元数据（不存在则创建）。

        ``create_session`` 正是靠本方法落库（先有 10 键全量数据后有行），
        因此这里必须是 upsert 语义，且与 ``patch_session`` 共用同一条路径。
        """
        await self._meta.patch_session(session_id, data)

    async def increment_message_count(self, session_id: str) -> None:
        """原子递增会话消息计数（单条 UPDATE，由 SQLite 保证原子性）。"""
        await self._meta.increment_message_count(session_id)

    # ── Session Pinned（会话级关键结论）───────────────────────────

    async def read_session_pinned(self, session_id: str) -> list[dict]:
        """读取会话级 Pinned 结论列表。"""
        data = await self._state.read(self._session_pinned_path(session_id))
        if data is None:
            return []
        return data if isinstance(data, list) else []

    async def write_session_pinned(self, session_id: str, entries: list[dict]) -> None:
        """写入会话级 Pinned 结论列表（全量覆盖）。"""
        await self._state.write(self._session_pinned_path(session_id), entries)

    # ── 会话上下文游标 + 折叠记录 ───────────────────────

    async def read_session_context_state(self, session_id: str) -> dict:
        """读取会话上下文游标状态（不存在/损坏时返回空字典 = 无游标）。

        字段约定：
          cursor: {"task_id", "loop_index", "anchor_line"} —— 上下文开始的位置；
              anchor_line 是该任务 **User 行**在 session_messages.jsonl 的行号
              （见 docs/审查与方案/上下文压缩目标形态.md §2）
          last_estimate_tokens / last_prompt_tokens: int —— 滞回判定与校准参考

        折叠记录不在此文件：见 ``read_fold_records``（独立 ``fold_records/`` 目录）。
        """
        data = await self._state.read(self._session_context_state_path(session_id))
        return data if isinstance(data, dict) else {}

    async def update_session_context_state(self, session_id: str, updates: dict) -> dict:
        """per-path 锁包裹的 read-modify-write 更新游标状态，返回更新后的完整状态。

        会话级任务串行保证天然单写者，加锁为防未来并发路径误写。
        """
        path = self._session_context_state_path(session_id)
        lock = self._path_lock_registry.get_lock(path)
        async with lock:
            existing = await self._state.read(path)
            merged = dict(existing) if isinstance(existing, dict) else {}
            merged.update(updates)
            await self._state.write(path, merged)
        return merged

    async def reset_session_context_state(self, session_id: str) -> None:
        """清空游标（/clear 等历史整体失效时调用）。"""
        await self._state.write(self._session_context_state_path(session_id), {})

    # ── 折叠记录（FoldRecord，一条一个文件）────────────────────

    @staticmethod
    def _fold_record_path(session_id: str, name: str) -> str:
        return f"{SessionMixin._session_fold_records_dir(session_id)}/{name}.json"

    async def _list_fold_record_files(self, session_id: str) -> list[str]:
        """列出折叠记录目录下的记录文件（只含目录内的路径）。

        过滤 ``<dir>/`` 前缀：``InMemoryStateStore.list_files`` 用的是 ``startswith``
        裸前缀匹配，会把同级的旧文件 ``fold_records.json`` 也一并返回。
        """
        directory = self._session_fold_records_dir(session_id)
        prefix = f"{directory}/"
        return [p for p in await self._state.list_files(directory) if p.startswith(prefix)]

    @staticmethod
    def _fold_record_names(records: list[dict]) -> list[str]:
        """给每条记录分配文件名（不含扩展名）：``id`` 零填充，保证字典序 = 时间序。

        ``id`` 由 ``FoldRecord`` 保证为正整数且单调递增（``max(id)+1``），但存储层
        不依赖上游正确性：缺失/重复时按序号补位，避免两条记录落到同一文件。
        """
        names: list[str] = []
        used: set[str] = set()
        for index, record in enumerate(records):
            try:
                rid = int(record.get("id") or 0)
            except (TypeError, ValueError):
                rid = 0
            name = f"{rid:06d}" if rid > 0 else f"x{index:06d}"
            while name in used:
                name += "a"
            used.add(name)
            names.append(name)
        return names

    async def read_fold_records(self, session_id: str) -> list[dict]:
        """读取折叠记录（FIFO 正序：最旧在前）。不存在/损坏时返回空列表。

        物理形态：``sessions/<sid>/fold_records/<id>.json``，一条记录一个文件。
        单条文件损坏只丢该条，不影响其余；排序按记录自带 ``id``。
        """
        paths = await self._list_fold_record_files(session_id)
        if not paths:
            return await self._migrate_legacy_fold_records(session_id)
        records: list[dict] = []
        for path in paths:
            data = await self._state.read(path)
            if isinstance(data, dict):
                records.append(data)
        records.sort(key=lambda r: int(r.get("id") or 0))
        return records

    async def _migrate_legacy_fold_records(self, session_id: str) -> list[dict]:
        """旧形态（单文件 ``fold_records.json``）一次性迁移到分文件目录。

        只在目录为空时触发：读到旧列表则写成分文件并删掉旧文件，返回该列表。
        """
        legacy = self._session_fold_records_legacy_path(session_id)
        data = await self._state.read(legacy)
        if not isinstance(data, list):
            return []
        records = [r for r in data if isinstance(r, dict)]
        if records:
            await self.write_fold_records(session_id, records)
        await self._state.delete(legacy)
        return records

    async def write_fold_records(self, session_id: str, records: list[dict]) -> None:
        """把折叠记录目录对齐到给定列表（per-path 锁序列化并发写）。

        仍是「全量覆盖」语义（调用方无需知道物理形态）：写给定记录、删掉不在
        列表中的记录文件。记录数上限为 ``fold_max_records``（默认 20）、单条
        正文上限 ``overview_max_chars``（默认 3000 字符），故重写代价可忽略。
        """
        directory = self._session_fold_records_dir(session_id)
        lock = self._path_lock_registry.get_lock(directory)
        async with lock:
            records = list(records)
            names = self._fold_record_names(records)
            keep: set[str] = set()
            for record, name in zip(records, names):
                path = self._fold_record_path(session_id, name)
                keep.add(path)
                await self._state.write(path, record)
            for path in await self._list_fold_record_files(session_id):
                if path not in keep:
                    await self._state.delete(path)
            await self._state.delete(self._session_fold_records_legacy_path(session_id))

    async def clear_fold_records(self, session_id: str) -> None:
        """清空折叠记录（/clear 时与会话历史一同失效）。"""
        await self.write_fold_records(session_id, [])

    # ── Round 分区缓存（chat 模式，append-only）────────────────

    async def read_rounds(self, session_id: str) -> list[dict]:
        """读取已封口 Round（FIFO 正序：最旧在前）。不存在 / 损坏返回空列表。

        纯缓存：读不到（比如换了会话目录）时调用方会从装载区重新分区。
        """
        rows = await self._append.read_all(self._session_rounds_path(session_id))
        return [row for row in rows if isinstance(row, dict)]

    async def append_round(self, session_id: str, record: dict) -> None:
        """追加一个已封口 Round（JSONL 追加，永不改写已有行）。"""
        await self._append.append(self._session_rounds_path(session_id), record)

    async def clear_rounds(self, session_id: str) -> None:
        """清空 Round 分区缓存（/clear 时与游标、折叠记录一同失效）。

        走 AppendStore.rewrite（两套后端都有），不用 StateStore.delete：rounds.jsonl
        是追加存储里的文件，StateStore 看不到它。
        """
        await self._append.rewrite(self._session_rounds_path(session_id), [])

    # ── 会话消息 ───────────────────────────────────────────────

    async def append_session_message(self, session_id: str, message: dict) -> None:
        """追加会话消息到 JSONL（O(1) 追加）。"""
        await self._append.append(self._session_messages_path(session_id), message)

    async def get_recent_messages(self, session_id: str, n: int, offset: int = 0) -> list[dict]:
        """获取会话最近 N 条消息（从 JSONL 尾部读取）。

        offset > 0 时再往前跳过 offset 条（分页读更早历史）：
        返回倒数第 offset+N 至倒数第 offset 条，仍按时间正序排列。
        """
        if offset > 0:
            rows = await self._append.read_last(
                self._session_messages_path(session_id), n + offset
            )
            return rows[:-offset]
        return await self._append.read_last(self._session_messages_path(session_id), n)

    async def get_messages_from_indexed(
        self, session_id: str, start_line: int
    ) -> list[tuple[int, dict]]:
        """从第 start_line 行（0-based）读到尾，返回 [(行号, 记录), ...]。

        带行号是为了折叠时能直接算出新游标的 msg_line 锚点，无需二次全文件扫描。
        """
        return await self._append.read_from_indexed(
            self._session_messages_path(session_id), start_line
        )

    async def get_session_message_count(self, session_id: str) -> int:
        """统计会话消息数。"""
        return await self._append.count_lines(self._session_messages_path(session_id))

    async def clear_session_messages(self, session_id: str) -> None:
        """清空会话的消息文件（保留会话元数据）。

        供 /clear 斜杠指令使用：仅清除上下文消息，不删除会话实体。
        """
        path = self._session_messages_path(session_id)
        fp = self._full_path(path)
        if fp.is_file():
            await asyncio.to_thread(fp.write_text, "", "utf-8")
        # 重置消息计数
        await self.update_session(session_id, {"message_count": 0})
        # 历史已清空，旧游标失效（anchor_line 会指向不存在的位置）——一并重置
        await self.reset_session_context_state(session_id)
        # 折叠记录承载的是被清掉的历史，同步清空
        await self.clear_fold_records(session_id)
        # Round 分区缓存同样基于被清掉的历史（chat 模式）
        await self.clear_rounds(session_id)
        # NOTE 池（sessions/<sid>/pinned.json）是会话级集合，历史清空即失去来源
        await self.write_session_pinned(session_id, [])
        # 记忆提取游标同样失效：残留的 last_scanned_msg_index 会跳过清空后的
        # 新消息（前 N 条永不抽取）
        await self.delete_session_cursor(session_id)
        logger.info("会话消息已清空: session_id=%s", session_id)

    # ── 状态查询留档（不入会话历史）─────────────────────

    async def append_status_query(self, session_id: str, record: dict) -> None:
        """追加一条状态查询留档到 status_queries.jsonl（仅后台数据，前端不展示）。"""
        await self._append.append(self._status_queries_path(session_id), record)

    async def get_status_queries(self, session_id: str, n: int = 20) -> list[dict]:
        """读取最近 N 条状态查询留档。"""
        return await self._append.read_last(self._status_queries_path(session_id), n)

    # ── 会话列表 ───────────────────────────────────────────────

    async def list_sessions(self, user_id: str) -> list[dict]:
        """列出用户的所有会话（按 session_id 升序）。"""
        return await self._meta.list_sessions(user_id)

    async def list_all_sessions(self) -> list[dict]:
        """列出全部会话（启动补扫用；不读 payload）。"""
        return await self._meta.list_all_sessions()

    async def get_session_by_type(
        self,
        user_id: str,
        session_type: str,
        channel_type: str | None = None,
    ) -> dict | None:
        """按 session_type 查询会话（可选按 channel_type 进一步过滤）。

        Args:
            user_id: 用户 ID。
            session_type: "general" / "regular" / "channel"。
            channel_type: 仅对 channel 类型会话生效，按来源渠道过滤。

        Returns:
            首个匹配的会话 dict，不存在则返回 None。
        """
        return await self._meta.get_session_by_type(user_id, session_type, channel_type)

    async def list_recent_sessions(
        self,
        user_id: str,
        limit: int = 20,
    ) -> list[dict]:
        """获取用户最近活跃的会话列表（跨 workspace 合并，含 workspace 信息）。

        返回按 last_active_at 倒序排列的会话列表，每条包含：
        - 原始 session 字段
        - workspace_name（从关联 workspace 补充）
        - preview（最后一条消息摘要）

        系统级会话（general + channel）始终会被返回，即使它们不在最近 limit 范围内。
        """
        sessions = await self._meta.list_recent_sessions(user_id, limit)
        system_sessions: list[dict] = []
        regular_sessions: list[dict] = []
        for s in sessions:
            if s.get("session_type", "") in _SYSTEM_SESSION_TYPES:
                system_sessions.append(s)
            else:
                regular_sessions.append(s)

        all_sessions = system_sessions + regular_sessions

        workspaces = await self.list_workspaces(user_id)
        ws_map: dict[str, dict] = {ws.get("workspace_id", ""): ws for ws in workspaces}

        enriched: list[dict] = []
        for s in all_sessions:
            ws_id = s.get("workspace_id", "")
            ws = ws_map.get(ws_id, {})

            sid = s.get("session_id", "")
            preview = ""
            try:
                last_msgs = await self.get_recent_messages(sid, 1)
                if last_msgs:
                    m = last_msgs[0]
                    # task_result 无 content 字段，预览取任务描述
                    text = (
                        m.get("description", "")
                        if m.get("type") == "task_result"
                        else m.get("content", "")
                    )
                    preview = (text or "")[:80]
            except Exception:
                pass

            enriched.append(
                {
                    **s,
                    "workspace_name": ws.get("name", ws_id),
                    "preview": preview,
                }
            )

        enriched.sort(key=lambda x: x.get("last_active_at", ""), reverse=True)
        return enriched

    # ── 删除 ───────────────────────────────────────────────────

    async def delete_session(self, session_id: str) -> bool:
        """删除会话元数据与其消息文件。

        幂等：会话已不存在时视为删除成功。
        文件系统异常不会抛出，而是返回 False，由上层路由转换为结构化错误响应。
        """
        session_dir = Path(self._base_dir) / "sessions" / session_id
        try:
            if session_dir.is_dir():
                await asyncio.to_thread(shutil.rmtree, session_dir)
            else:
                # 目录不存在时，尝试清理可能遗留的松散文件（同样幂等）
                await self._state.delete(self._session_messages_path(session_id))
            await self._meta.delete_session(session_id)
        except FileNotFoundError:
            # 并发删除或已清理：视为成功（幂等空操作，属例行细节）
            logger.debug("会话已不存在，视为删除成功: %s", session_id)
            return True
        except OSError as e:
            logger.error("删除会话 %s 失败: %s", session_id, e)
            return False

        logger.info("已删除会话: %s", session_id)
        return True

    # ── Stream Drafts ─────────────────────────────────────────

    @staticmethod
    def _stream_draft_meta_path(session_id: str, request_id: str) -> str:
        return f"sessions/{session_id}/stream_drafts/{request_id}.json"

    @staticmethod
    def _stream_draft_events_path(session_id: str, request_id: str) -> str:
        return f"sessions/{session_id}/stream_drafts/{request_id}.events.jsonl"

    async def save_stream_draft(
        self,
        session_id: str,
        request_id: str,
        status: str,
        full_text: str,
        task_id: str = "",
        segments: list[dict] | None = None,
        last_seq: int = 0,
    ) -> None:
        """保存/更新流式草稿元数据快照。

        锁内 RMW（read→merge→write）：草稿存在并发写场景（runner 周期快照、
        mark_interrupted_drafts、waiting 态落盘），原先「exists→read→write」
        不加锁会丢失 ``created_at``（后写覆盖先写）。``segments`` 未传时保留原值。
        """
        now = datetime.now().isoformat()
        path = self._stream_draft_meta_path(session_id, request_id)

        def _merge(existing: dict | None) -> dict:
            base = existing or {}
            return {
                "request_id": request_id,
                "session_id": session_id,
                "task_id": task_id,
                "status": status,
                "full_text": full_text,
                "segments": segments if segments is not None else base.get("segments", []),
                "last_seq": last_seq,
                "created_at": base.get("created_at", now),
                "updated_at": now,
            }

        await self.write_with_lock(path, _merge)

    async def get_stream_draft(self, session_id: str, request_id: str) -> dict | None:
        """获取单个草稿元数据。"""
        path = self._stream_draft_meta_path(session_id, request_id)
        if not await self._state.exists(path):
            return None
        return await self._state.read(path)

    async def append_stream_draft_event(
        self, session_id: str, request_id: str, event: dict
    ) -> None:
        """追加事件到草稿事件日志（JSONL，纯追加 O(1)）。"""
        path = self._stream_draft_events_path(session_id, request_id)
        await self._append.append(path, event)

    async def get_stream_draft_events(
        self, session_id: str, request_id: str, after_seq: int = -1
    ) -> list[dict]:
        """读取草稿事件日志，可选从 after_seq 之后开始。"""
        path = self._stream_draft_events_path(session_id, request_id)
        events = await self._append.read_all(path)
        if after_seq >= 0:
            events = [e for e in events if e.get("seq", 0) > after_seq]
        return events

    async def list_stream_drafts(self, session_id: str) -> list[dict]:
        """列出会话所有未终结草稿（streaming / paused / waiting_children）。"""
        drafts_dir = Path(self._base_dir) / "sessions" / session_id / "stream_drafts"
        if not drafts_dir.is_dir():
            return []
        results = []
        for f in drafts_dir.glob("*.json"):
            if f.name.endswith(".events.jsonl"):
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if data.get("status") in _STREAM_DRAFT_UNFINISHED:
                    results.append(data)
            except Exception:
                continue
        return results

    async def scan_interrupted_drafts(self) -> list[dict]:
        """扫描所有会话中未终结的草稿（服务重启用）。

        含 ``waiting_children``：进程重启后 request 保活通道（内存中的 Runner/Queue）
        必然已随进程消失，该状态的草稿不可能再被接续，必须一并标记为 interrupted，
        否则会永久滞留在未终结状态。
        """
        base = Path(self._base_dir) / "sessions"
        interrupted = []
        if not base.is_dir():
            return interrupted
        for drafts_dir in base.glob("*/stream_drafts"):
            for f in drafts_dir.glob("*.json"):
                if f.name.endswith(".events.jsonl"):
                    continue
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                    if data.get("status") in _STREAM_DRAFT_UNFINISHED:
                        interrupted.append(data)
                except Exception:
                    continue
        return interrupted

    async def delete_stream_draft(self, session_id: str, request_id: str) -> None:
        """删除草稿元数据和事件日志。

        注意：Windows 上可能因文件被占用而删除失败（PermissionError），
        此时会静默跳过，等待后续清理（如服务重启时的 scan_interrupted_drafts）。
        """
        meta_path = Path(self._base_dir) / self._stream_draft_meta_path(session_id, request_id)
        events_path = Path(self._base_dir) / self._stream_draft_events_path(session_id, request_id)

        # 先删除 meta（标记为 done），再尝试删除 events
        # meta 文件通常不会被读取占用，先删除可以让后续判断状态为 done
        if meta_path.exists():
            try:
                meta_path.unlink()
            except PermissionError:
                pass  # Windows 文件占用，跳过

        if events_path.exists():
            try:
                events_path.unlink()
            except PermissionError:
                # Windows 上 SSE 消费者可能正在读取 events.jsonl
                # 跳过删除，等待后续清理
                pass
