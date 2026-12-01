"""元数据 SQLite 存储 — workspace / session / task / schedule / memory 的权威源。

设计见 docs/审查与方案/存储选型评估.md（**B2：SQLite 为元数据唯一权威源**），
记忆条目迁入见 docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.6。

分工边界（务必守住）：
- 本模块承载「以 workspace / session / task / schedule / memory 为主语」的聚合
  查询所需的结构化数据：旧 ``workspace.json`` / ``session.json`` / ``task.json``、
  2026-10-13 从 ``schedules.json`` 迁入的定时任务，以及 2026-10-14 从
  ``memory_entries.jsonl`` 迁入的记忆条目（含向量 BLOB 列）；
- 消息（``session_messages.jsonl``）、执行回放（``task_loop.jsonl``）、折叠记录、
  pinned、context_state、stream_drafts、rounds、图片与 blob 仍留在文件层，
  由 FileStateStore / FileAppendStore 负责，一行不动。

两条实现约束（来自 docs/审查与方案/存储选型评估.md §3.1 / §3.5）：
1. 列只覆盖参与 ``WHERE`` / ``ORDER BY`` / ``JOIN`` 的字段（以及需要 O(1) UPDATE
   的计数列与向量列），其余字段整块进 ``payload``（TEXT 存 JSON）。读回时展开还原，
   **返回的字典形状与旧 JSON 文件完全一致**，因此上层 100+ 调用点无需改动。
2. 列表 / 计数 / 排序查询显式列出所需列，绝不 ``SELECT *``；``payload`` 只在
   按 id 取详情时读取。（memory 表例外：候选池必须拿到向量才能算相似度，
   见 ``list_memory_pool``。）

并发模型：与项目「单进程 asyncio」前提一致 —— 单个 ``sqlite3.Connection``
共享，``threading.Lock`` 串行化，阻塞调用走 ``asyncio.to_thread``（与
FileStateStore 同一先例）。这里刻意用 ``threading.Lock`` 而非 ``asyncio.Lock``：
``asyncio.Lock`` 一旦发生竞争就会绑定当时的事件循环，而启动引导阶段会多次
``asyncio.run``（各自新建又关闭一个循环），绑定后再进主循环会抛
「bound to a different event loop」；``threading.Lock`` 与循环无关。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


# ── 表结构定义 ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _TableSpec:
    """一张元数据表的列定义（schema 见模块底部 ``_SCHEMA``）。"""

    name: str
    columns: tuple[str, ...]
    #: 冲突键（UPSERT 的 ON CONFLICT 目标）
    conflict: tuple[str, ...]
    #: 需在 SQLite INTEGER 与 Python bool 之间转换的列
    bool_columns: tuple[str, ...] = ()
    #: 需强制转成 int 的列
    int_columns: tuple[str, ...] = ()
    #: 允许写 NULL 的列；其余列收到 None 时回退到 SQL DEFAULT
    nullable: tuple[str, ...] = ()
    #: 向量列：Python ``list[float]`` ↔ SQLite BLOB（float32 原生字节序）
    blob_columns: tuple[str, ...] = ()


WORKSPACE = _TableSpec(
    name="workspace",
    columns=(
        "workspace_id",
        "user_id",
        "name",
        "description",
        "is_default",
        "is_system",
        "allow_delete",
        "persona_id",
        "permission_level",
        "compression_mode",
        "created_at",
        "updated_at",
    ),
    conflict=("workspace_id",),
    bool_columns=("is_default", "is_system", "allow_delete"),
    nullable=("persona_id",),
)

SESSION = _TableSpec(
    name="session",
    columns=(
        "session_id",
        "user_id",
        "workspace_id",
        "channel_type",
        "session_type",
        "status",
        "message_count",
        "created_at",
        "last_active_at",
        "initial_workspace_id",
    ),
    conflict=("session_id",),
    int_columns=("message_count",),
)

TASK = _TableSpec(
    name="task",
    columns=(
        "task_id",
        "workspace_id",
        "user_id",
        "session_id",
        "parent_id",
        "status",
        "agent_type",
        "description",
        "total_tokens",
        "created_at",
        "updated_at",
        "completed_at",
    ),
    conflict=("workspace_id", "task_id"),
    int_columns=("total_tokens",),
    nullable=("parent_id", "completed_at"),
)

# 定时任务：只有 user_id 参与 WHERE（``get_scheduled_tasks`` 按用户过滤），
# 其余字段（名称 / 指令 / cron / 触发统计 …）整块进 payload —— 这是本模块
# 「列只覆盖 WHERE / ORDER BY / JOIN 字段」的既定口径（见模块 docstring 约束 1）。
SCHEDULE = _TableSpec(
    name="schedule",
    columns=(
        "schedule_id",
        "user_id",
    ),
    conflict=("schedule_id",),
)

# 记忆条目（2026-10-14，docs/审查与方案/25 §9.6 方案 B：由 memory_entries.jsonl
# 迁入）。列覆盖 WHERE / ORDER BY / 参与 Update 的数值字段 + 向量 BLOB；
# 文本正文（value / tags / source / 来源 id 等）整块进 payload。
# `weight` / `freq` / `hits*` 必须是真列：定时结算与记账走批量 UPDATE，
# 不能让每次记账都 read-modify-write 一坨 JSON。
MEMORY = _TableSpec(
    name="memory",
    columns=(
        "key",
        "user_id",
        "workspace_id",
        "scope",
        "type",
        "status",
        "pinned",
        "importance",
        "weight",
        "freq",
        "hits",
        "hit_strength",
        "exposure_strength",
        "hits_since_settle",
        "rounds_since_settle",
        "last_hit_at",
        "settled_at",
        "occurred_at",
        "valid_until",
        "ts",
        "invalidated_at",
        "invalidate_reason",
        "embedding_model",
        "embedding",
    ),
    conflict=("key",),
    bool_columns=("pinned",),
    int_columns=("importance", "weight", "hits", "hits_since_settle", "rounds_since_settle"),
    nullable=("occurred_at", "valid_until"),
    blob_columns=("embedding",),
)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS workspace (
    workspace_id     TEXT    PRIMARY KEY NOT NULL,
    user_id          TEXT    NOT NULL DEFAULT '',
    name             TEXT    NOT NULL DEFAULT '',
    description      TEXT    NOT NULL DEFAULT '',
    is_default       INTEGER NOT NULL DEFAULT 0,
    is_system        INTEGER NOT NULL DEFAULT 0,
    allow_delete     INTEGER NOT NULL DEFAULT 1,
    persona_id       TEXT,
    permission_level TEXT    NOT NULL DEFAULT 'approve',
    compression_mode TEXT    NOT NULL DEFAULT 'task',
    created_at       TEXT    NOT NULL DEFAULT '',
    updated_at       TEXT    NOT NULL DEFAULT '',
    payload          TEXT    NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_workspace_user
    ON workspace(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS session (
    session_id           TEXT    PRIMARY KEY NOT NULL,
    user_id              TEXT    NOT NULL DEFAULT '',
    workspace_id         TEXT    NOT NULL DEFAULT '',
    channel_type         TEXT    NOT NULL DEFAULT 'web',
    session_type         TEXT    NOT NULL DEFAULT 'regular',
    status               TEXT    NOT NULL DEFAULT 'active',
    message_count        INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT    NOT NULL DEFAULT '',
    last_active_at       TEXT    NOT NULL DEFAULT '',
    initial_workspace_id TEXT    NOT NULL DEFAULT '',
    payload              TEXT    NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_session_user_active
    ON session(user_id, last_active_at DESC);
CREATE INDEX IF NOT EXISTS idx_session_workspace
    ON session(workspace_id);
CREATE INDEX IF NOT EXISTS idx_session_type
    ON session(user_id, session_type, channel_type);

CREATE TABLE IF NOT EXISTS task (
    task_id      TEXT    NOT NULL,
    workspace_id TEXT    NOT NULL DEFAULT '',
    user_id      TEXT    NOT NULL DEFAULT '',
    session_id   TEXT    NOT NULL DEFAULT '',
    parent_id    TEXT,
    status       TEXT    NOT NULL DEFAULT 'pending',
    agent_type   TEXT    NOT NULL DEFAULT 'task',
    description  TEXT    NOT NULL DEFAULT '',
    total_tokens INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT    NOT NULL DEFAULT '',
    updated_at   TEXT    NOT NULL DEFAULT '',
    completed_at TEXT,
    payload      TEXT    NOT NULL DEFAULT '{}',
    PRIMARY KEY (workspace_id, task_id)
);
CREATE INDEX IF NOT EXISTS idx_task_id           ON task(task_id);
CREATE INDEX IF NOT EXISTS idx_task_user_status  ON task(user_id, status);
CREATE INDEX IF NOT EXISTS idx_task_parent       ON task(workspace_id, parent_id);
CREATE INDEX IF NOT EXISTS idx_task_session      ON task(session_id);

CREATE TABLE IF NOT EXISTS schedule (
    schedule_id TEXT PRIMARY KEY NOT NULL,
    user_id     TEXT NOT NULL DEFAULT '',
    payload     TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_schedule_user ON schedule(user_id);

CREATE TABLE IF NOT EXISTS memory (
    key                TEXT    PRIMARY KEY NOT NULL,
    user_id            TEXT    NOT NULL DEFAULT '',
    workspace_id       TEXT    NOT NULL DEFAULT '',
    scope              TEXT    NOT NULL DEFAULT 'user',
    type               TEXT    NOT NULL DEFAULT 'fact',
    status             TEXT    NOT NULL DEFAULT 'active',
    pinned             INTEGER NOT NULL DEFAULT 0,
    importance         INTEGER NOT NULL DEFAULT 3,
    weight             INTEGER NOT NULL DEFAULT 0,
    freq               REAL    NOT NULL DEFAULT 0,
    hits               INTEGER NOT NULL DEFAULT 0,
    hit_strength       REAL    NOT NULL DEFAULT 0,
    exposure_strength  REAL    NOT NULL DEFAULT 0,
    hits_since_settle  INTEGER NOT NULL DEFAULT 0,
    rounds_since_settle INTEGER NOT NULL DEFAULT 0,
    last_hit_at        TEXT    NOT NULL DEFAULT '',
    settled_at         TEXT    NOT NULL DEFAULT '',
    occurred_at        TEXT,
    valid_until        TEXT,
    ts                 TEXT    NOT NULL DEFAULT '',
    invalidated_at     TEXT    NOT NULL DEFAULT '',
    invalidate_reason  TEXT    NOT NULL DEFAULT '',
    embedding_model    TEXT    NOT NULL DEFAULT '',
    embedding          BLOB,
    payload            TEXT    NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_memory_user     ON memory(scope, user_id, status);
CREATE INDEX IF NOT EXISTS idx_memory_workspace ON memory(scope, workspace_id, status);
CREATE INDEX IF NOT EXISTS idx_memory_status   ON memory(status);
CREATE INDEX IF NOT EXISTS idx_memory_type     ON memory(type);
"""


# ── 行列互转 ───────────────────────────────────────────────────────────────


def _pack_vector(values: Any) -> bytes | None:
    """`list[float]` → float32 原生字节序 BLOB（已是 bytes 时原样返回）。"""
    if values is None:
        return None
    if isinstance(values, (bytes, bytearray, memoryview)):
        return bytes(values)
    try:
        return array("f", (float(v) for v in values)).tobytes()
    except (TypeError, ValueError):
        logger.warning("向量列打包失败（按 NULL 处理）")
        return None


def _unpack_vector(blob: Any) -> list[float] | None:
    """float32 BLOB → `list[float]`。"""
    if blob is None:
        return None
    if isinstance(blob, str):  # 历史误写成 JSON 文本时兜底
        try:
            loaded = json.loads(blob)
        except (TypeError, ValueError):
            return None
        return [float(v) for v in loaded] if isinstance(loaded, list) else None
    if isinstance(blob, (bytes, bytearray, memoryview)):
        arr = array("f")
        arr.frombytes(bytes(blob))
        return list(arr)
    return [float(v) for v in blob]  # type: ignore[union-attr]


def _to_columns(spec: _TableSpec, data: dict) -> tuple[dict[str, Any], dict[str, Any]]:
    """把业务字典拆成 (列值, payload)。

    只提取 ``data`` 中**实际出现**的列：未出现的列不参与 UPSERT，交由 SQL
    DEFAULT 兜底（这正是 ``create_session`` 与 ``update_session`` 复用的关键）。
    """
    cols: dict[str, Any] = {}
    for col in spec.columns:
        if col not in data:
            continue
        value = data[col]
        if value is None and col not in spec.nullable:
            continue
        if col in spec.blob_columns:
            value = _pack_vector(value)
            if value is None:
                continue
        elif col in spec.bool_columns:
            value = 1 if value else 0
        elif col in spec.int_columns:
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
        cols[col] = value
    payload = {k: v for k, v in data.items() if k not in spec.columns}
    return cols, payload


def _from_row(spec: _TableSpec, row: sqlite3.Row, include_payload: bool = True) -> dict:
    """把一行还原成与旧 JSON 文件同形状的字典（payload 展开在前）。"""
    data: dict[str, Any] = {}
    if include_payload:
        raw = row["payload"]
        if raw:
            try:
                loaded = json.loads(raw)
            except (TypeError, ValueError):
                logger.warning("%s: payload 解析失败，按空处理", spec.name)
                loaded = None
            if isinstance(loaded, dict):
                data.update(loaded)
    for col in spec.columns:
        value = row[col]
        if col in spec.blob_columns:
            value = _unpack_vector(value)
        elif col in spec.bool_columns:
            value = bool(value)
        elif col in spec.int_columns and value is not None:
            value = int(value)
        data[col] = value
    return data


def _upsert_sql(spec: _TableSpec, cols: dict[str, Any], write_payload: bool) -> str:
    """生成 UPSERT：仅覆盖本次提供的列（未提供的列保持原值）。"""
    updates = [f"{col}=excluded.{col}" for col in cols]
    if write_payload:
        updates.append("payload=excluded.payload")
    names = ", ".join(cols) + ", payload"
    placeholders = ", ".join("?" * (len(cols) + 1))
    conflict = ", ".join(spec.conflict)
    return (
        f"INSERT INTO {spec.name} ({names}) VALUES ({placeholders}) "
        f"ON CONFLICT({conflict}) DO UPDATE SET {', '.join(updates)}"
    )


class MetaDB:
    """workspace / session / task / schedule 元数据的 SQLite 权威源。"""

    def __init__(self, db_path: str | Path) -> None:
        """建表并打开连接。

        传 ``":memory:"`` 时使用进程内私有库（测试用内存 Store 的场景）。
        """
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if self.db_path != ":memory:":
            # WAL：读写不互相阻塞；synchronous=FULL 保证提交落盘（元数据是权威源）
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            # 同进程内可能存在多个连接（测试每个用例各建一个 StorageManager），
            # 让并发写等待而不是立刻抛 "database is locked"
            self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        """关闭连接（应用退出 / 测试清理）。"""
        try:
            self._conn.close()
        except sqlite3.Error:  # pragma: no cover - 关闭失败不影响退出
            logger.debug("关闭 meta db 失败: %s", self.db_path, exc_info=True)

    # ── 基础设施 ───────────────────────────────────────────────

    async def _run(self, fn, *args) -> Any:
        """串行化执行阻塞型 sqlite 调用（业务库单连接）。"""
        return await asyncio.to_thread(self._locked, fn, args)

    def _locked(self, fn, args: tuple) -> Any:
        """在工作线程内持锁执行（``threading.Lock`` 与事件循环无关）。"""
        with self._lock:
            return fn(*args)

    def _fetchall(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return self._conn.execute(sql, params).fetchall()

    def _fetchone(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        return self._conn.execute(sql, params).fetchone()

    def _execute(self, sql: str, params: tuple = ()) -> int:
        cur = self._conn.execute(sql, params)
        self._conn.commit()
        return cur.rowcount

    def _upsert(self, spec: _TableSpec, data: dict, replace_payload: bool) -> None:
        """UPSERT 单行。

        Args:
            replace_payload: True = 整体替换（``save_task`` / ``create_workspace``
                语义，payload 以本次数据为准，旧的多余键随之消失）；
                False = 局部更新（只在本次带了 payload 键时才合并写入，
                否则保持库中原值，避免 ``update_session(last_active_at=...)``
                这类单列更新把 payload 清空）。
        """
        cols, payload = _to_columns(spec, data)
        if not cols:
            return
        if replace_payload:
            write_payload = True
        elif payload:
            conflict_values = [cols.get(c) for c in spec.conflict]
            if all(v is not None for v in conflict_values):
                row = self._fetchone(
                    f"SELECT payload FROM {spec.name} WHERE "
                    + " AND ".join(f"{c}=?" for c in spec.conflict),
                    tuple(conflict_values),
                )
                merged: dict[str, Any] = {}
                if row is not None and row["payload"]:
                    try:
                        existing = json.loads(row["payload"])
                    except (TypeError, ValueError):
                        existing = None
                    if isinstance(existing, dict):
                        merged.update(existing)
                merged.update(payload)
                payload = merged
            write_payload = True
        else:
            write_payload = False
        sql = _upsert_sql(spec, cols, write_payload=write_payload)
        params = tuple(cols.values()) + (json.dumps(payload, ensure_ascii=False),)
        self._conn.execute(sql, params)
        # 必须显式提交：sqlite3 默认隔离级别下 DML 会开启隐式事务，
        # 不提交会一直持有写锁，同进程的下一个连接直接 "database is locked"
        self._conn.commit()

    def _patch_row(
        self,
        spec: _TableSpec,
        key_col: str,
        key: str,
        data: dict,
        require_existing: bool = False,
    ) -> sqlite3.Row | None:
        """局部更新一行并回读它（**写入与回读在同一次线程往返内完成**）。

        供 ``patch_session`` / ``patch_workspace`` 使用，两点原因：

        1. 省一次 ``asyncio.to_thread`` 派发。实测一次 ``_run`` 往返约 36–42 µs，
           而它包住的 SQL 只要约 4 µs —— 往返次数才是成本，不是语句条数。
        2. 避免两次 ``_run`` 之间被其他协程插队：分开调用时回读到的可能是
           别人改过的值，现在读回的必然是自己刚写的那一行。

        ``require_existing`` 为 True 时仅在行已存在时更新（不隐式创建），
        不存在则返回 None —— 这是 ``patch_workspace`` 的契约。
        """
        if require_existing:
            if self._fetchone(f"SELECT 1 FROM {spec.name} WHERE {key_col}=?", (key,)) is None:
                return None
        self._upsert(spec, {key_col: key, **data}, False)
        return self._fetchone(f"SELECT * FROM {spec.name} WHERE {key_col}=?", (key,))

    # ── workspace ──────────────────────────────────────────────

    async def get_workspace(self, workspace_id: str) -> dict | None:
        """按 id 读取工作区（读 payload）。"""
        row = await self._run(
            self._fetchone,
            "SELECT * FROM workspace WHERE workspace_id=?",
            (workspace_id,),
        )
        return _from_row(WORKSPACE, row) if row else None

    async def list_workspaces(self, user_id: str) -> list[dict]:
        """列出用户全部工作区，按 created_at 倒序（新建在前）。"""
        rows = await self._run(
            self._fetchall,
            "SELECT * FROM workspace WHERE user_id=? ORDER BY created_at DESC",
            (user_id,),
        )
        return [_from_row(WORKSPACE, r) for r in rows]

    async def list_workspaces_by_ids(self, workspace_ids: list[str]) -> dict[str, dict]:
        """按 id 批量取工作区，返回 {workspace_id: dict}（用于列表页补名称）。"""
        ids = [w for w in dict.fromkeys(workspace_ids) if w]
        if not ids:
            return {}
        marks = ", ".join("?" * len(ids))
        rows = await self._run(
            self._fetchall,
            f"SELECT * FROM workspace WHERE workspace_id IN ({marks})",
            tuple(ids),
        )
        return {r["workspace_id"]: _from_row(WORKSPACE, r) for r in rows}

    async def count_workspaces(self) -> int:
        """工作区总数（首次启动判定用，不读 payload）。"""
        row = await self._run(self._fetchone, "SELECT COUNT(*) AS n FROM workspace")
        return int(row["n"]) if row else 0

    async def upsert_workspace(self, data: dict) -> None:
        """整体写入工作区（create_workspace 用，payload 直接覆盖）。"""
        await self._run(self._upsert, WORKSPACE, data, True)

    async def patch_workspace(self, workspace_id: str, data: dict) -> dict | None:
        """局部更新工作区，返回更新后的完整字典；**不存在返回 None**（不隐式创建）。

        与 ``patch_session`` 的差异是刻意的：会话在 ``create_session`` 时正是靠
        ``update_session`` 落库（先有数据后有行），工作区则先 ``create_workspace``。
        """
        row = await self._run(
            self._patch_row, WORKSPACE, "workspace_id", workspace_id, data, True
        )
        return _from_row(WORKSPACE, row) if row else None

    async def delete_workspace(self, workspace_id: str) -> int:
        """删除工作区行及其全部任务行，返回删除行数。"""
        deleted = await self._run(
            self._execute, "DELETE FROM task WHERE workspace_id=?", (workspace_id,)
        )
        deleted += await self._run(
            self._execute, "DELETE FROM workspace WHERE workspace_id=?", (workspace_id,)
        )
        return deleted

    # ── session ────────────────────────────────────────────────

    async def get_session(self, session_id: str) -> dict | None:
        """按 id 读取会话。"""
        row = await self._run(
            self._fetchone, "SELECT * FROM session WHERE session_id=?", (session_id,)
        )
        return _from_row(SESSION, row) if row else None

    async def list_sessions(self, user_id: str) -> list[dict]:
        """列出用户全部会话（按 session_id 升序，与旧路径扫描顺序一致）。"""
        rows = await self._run(
            self._fetchall,
            "SELECT * FROM session WHERE user_id=? ORDER BY session_id",
            (user_id,),
        )
        return [_from_row(SESSION, r) for r in rows]

    async def list_all_sessions(self) -> list[dict]:
        """列出全部会话（跨用户；启动时记忆补扫用，默认不读 payload）。"""
        rows = await self._run(self._fetchall, "SELECT * FROM session ORDER BY session_id")
        return [_from_row(SESSION, r, False) for r in rows]

    async def list_sessions_by_workspace(
        self, workspace_id: str, include_payload: bool = False
    ) -> list[dict]:
        """列出某工作区下的全部会话（级联删除用，默认不读 payload）。"""
        rows = await self._run(
            self._fetchall,
            "SELECT * FROM session WHERE workspace_id=? ORDER BY session_id",
            (workspace_id,),
        )
        return [_from_row(SESSION, r, include_payload) for r in rows]

    async def list_recent_sessions(self, user_id: str, limit: int) -> list[dict]:
        """按 last_active_at 倒序取最近 limit 个普通会话；系统会话全部返回。

        对应旧 ``list_recent_sessions`` 的「全量加载后在内存排序取前 N」，
        现在由 SQL 直接完成排序与截断。
        """
        from crescent.models.constants import SESSION_TYPE_CHANNEL, SESSION_TYPE_GENERAL

        system_rows = await self._run(
            self._fetchall,
            "SELECT * FROM session WHERE user_id=? AND session_type IN (?, ?) "
            "ORDER BY last_active_at DESC",
            (user_id, SESSION_TYPE_GENERAL, SESSION_TYPE_CHANNEL),
        )
        regular_rows = await self._run(
            self._fetchall,
            "SELECT * FROM session WHERE user_id=? AND session_type NOT IN (?, ?) "
            "ORDER BY last_active_at DESC LIMIT ?",
            (user_id, SESSION_TYPE_GENERAL, SESSION_TYPE_CHANNEL, max(0, limit)),
        )
        return [_from_row(SESSION, r) for r in list(system_rows) + list(regular_rows)]

    async def get_session_by_type(
        self, user_id: str, session_type: str, channel_type: str | None = None
    ) -> dict | None:
        """按 session_type（可选 channel_type）取首个会话。"""
        sql = "SELECT * FROM session WHERE user_id=? AND session_type=?"
        params: list[Any] = [user_id, session_type]
        if channel_type:
            sql += " AND channel_type=?"
            params.append(channel_type)
        sql += " ORDER BY session_id LIMIT 1"
        row = await self._run(self._fetchone, sql, tuple(params))
        return _from_row(SESSION, row) if row else None

    async def patch_session(self, session_id: str, data: dict) -> dict | None:
        """局部更新会话并返回更新后的完整字典（缺失时隐式创建）。

        写入与回读在同一次线程往返内完成（见 ``_patch_row``）。改之前这里是
        ``_upsert`` + ``get_session`` 两次 ``_run``，实测 139 µs/op，其中绝大部分
        是 ``asyncio.to_thread`` 派发开销而非 SQL。
        """
        row = await self._run(
            self._patch_row, SESSION, "session_id", session_id, data
        )
        return _from_row(SESSION, row) if row else None

    async def increment_message_count(self, session_id: str) -> None:
        """原子递增消息计数（由 SQL 完成 +1，无读改写窗口）。"""
        await self._run(
            self._execute,
            "UPDATE session SET message_count = message_count + 1 WHERE session_id=?",
            (session_id,),
        )

    async def delete_session(self, session_id: str) -> int:
        """删除会话行，返回删除行数。"""
        return await self._run(
            self._execute, "DELETE FROM session WHERE session_id=?", (session_id,)
        )

    # ── task ───────────────────────────────────────────────────

    async def get_task(self, task_id: str, workspace_id: str = "") -> dict | None:
        """按 (workspace_id, task_id) 读取任务；workspace_id 缺省时按 task_id 直查。"""
        if workspace_id:
            row = await self._run(
                self._fetchone,
                "SELECT * FROM task WHERE workspace_id=? AND task_id=?",
                (workspace_id, task_id),
            )
        else:
            row = await self._run(
                self._fetchone,
                "SELECT * FROM task WHERE task_id=? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            )
        return _from_row(TASK, row) if row else None

    async def list_tasks(
        self,
        user_id: str,
        status: str | None = None,
        include_sub_tasks: bool = False,
    ) -> list[dict]:
        """列出用户的任务（跨工作区 JOIN 已由 SQL 完成）。"""
        sql = "SELECT * FROM task WHERE user_id=?"
        params: list[Any] = [user_id]
        if status is not None:
            sql += " AND status=?"
            params.append(status)
        if not include_sub_tasks:
            sql += " AND parent_id IS NULL"
        sql += " ORDER BY created_at DESC"
        rows = await self._run(self._fetchall, sql, tuple(params))
        return [_from_row(TASK, r) for r in rows]

    async def list_tasks_by_status(
        self, status: str, include_sub_tasks: bool = False
    ) -> list[dict]:
        """按状态列出全部任务（跨用户 / 跨工作区，供 DelegationWatcher 恢复）。"""
        sql = "SELECT * FROM task WHERE status=?"
        if not include_sub_tasks:
            sql += " AND parent_id IS NULL"
        rows = await self._run(self._fetchall, sql, (status,))
        return [_from_row(TASK, r) for r in rows]

    async def list_sub_tasks(self, parent_task_id: str, workspace_id: str) -> list[dict]:
        """列出指定父任务下的子任务。"""
        rows = await self._run(
            self._fetchall,
            "SELECT * FROM task WHERE workspace_id=? AND parent_id=? ORDER BY created_at",
            (workspace_id, parent_task_id),
        )
        return [_from_row(TASK, r) for r in rows]

    async def upsert_task(self, data: dict) -> None:
        """整体写入任务（save_task 用，payload 直接覆盖）。"""
        await self._run(self._upsert, TASK, data, True)

    async def delete_task(self, task_id: str, workspace_id: str) -> int:
        """删除单个任务行。"""
        return await self._run(
            self._execute,
            "DELETE FROM task WHERE workspace_id=? AND task_id=?",
            (workspace_id, task_id),
        )

    # ── schedule ───────────────────────────────────────────────

    async def list_scheduled_tasks(self, user_id: str) -> list[dict]:
        """列出定时任务（``user_id`` 为空时全部），保持写入顺序（rowid）。

        顺序与旧 ``schedules.json`` 的追加顺序一致，调用方（SchedulerAgent）
        无需感知存储形态变化。
        """
        if user_id:
            rows = await self._run(
                self._fetchall,
                "SELECT * FROM schedule WHERE user_id=? ORDER BY rowid",
                (user_id,),
            )
        else:
            rows = await self._run(self._fetchall, "SELECT * FROM schedule ORDER BY rowid")
        return [_from_row(SCHEDULE, r) for r in rows]

    async def count_scheduled_tasks(self) -> int:
        """定时任务行数（旧 ``schedules.json`` 的迁移判定用，不读 payload）。"""
        row = await self._run(self._fetchone, "SELECT COUNT(*) AS n FROM schedule")
        return int(row["n"]) if row else 0

    async def upsert_scheduled_task(self, data: dict) -> None:
        """整体写入定时任务（save_scheduled_task 用，payload 直接覆盖）。"""
        await self._run(self._upsert, SCHEDULE, data, True)

    async def delete_scheduled_task(self, schedule_id: str) -> int:
        """删除单个定时任务行。"""
        return await self._run(
            self._execute, "DELETE FROM schedule WHERE schedule_id=?", (schedule_id,)
        )

    # ── memory（docs/审查与方案/25 §9.6：条目由 memory_entries.jsonl 迁入） ──

    async def get_memory_entry(self, key: str) -> dict | None:
        """按 key 读取单条记忆（读 payload，含向量列）。"""
        row = await self._run(self._fetchone, "SELECT * FROM memory WHERE key=?", (key,))
        return _from_row(MEMORY, row) if row else None

    async def list_memory_entries(
        self,
        user_id: str | None = None,
        workspace_id: str | None = None,
        scope: str | None = None,
        status: str | None = None,
    ) -> list[dict]:
        """按维度列出记忆条目（含归档，顺序 = ts 倒序 + key 升序，渲染稳定）。

        参数全为 None 时即全表扫描（迁移脚本 / 维护任务用）。
        """
        sql = "SELECT * FROM memory WHERE 1=1"
        params: list[Any] = []
        if user_id is not None:
            sql += " AND user_id=?"
            params.append(user_id)
        if workspace_id is not None:
            sql += " AND workspace_id=?"
            params.append(workspace_id)
        if scope is not None:
            sql += " AND scope=?"
            params.append(scope)
        if status is not None:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY ts DESC, key ASC"
        rows = await self._run(self._fetchall, sql, tuple(params))
        return [_from_row(MEMORY, r) for r in rows]

    async def list_memory_pool(
        self, user_id: str, workspace_id: str, status: str = "active"
    ) -> list[dict]:
        """召回候选池：该用户的用户级记忆 + 该工作区的工作区级记忆。"""
        rows = await self._run(
            self._fetchall,
            "SELECT * FROM memory WHERE status=? AND "
            "((scope='user' AND user_id=?) OR (scope='workspace' AND workspace_id=?)) "
            "ORDER BY ts DESC, key ASC",
            (status, user_id, workspace_id),
        )
        return [_from_row(MEMORY, r) for r in rows]

    async def count_memory_entries(
        self,
        user_id: str | None = None,
        workspace_id: str | None = None,
        status: str | None = None,
    ) -> int:
        """记忆条数（迁移幂等检查 / 统计用，不读 payload 与向量）。"""
        sql = "SELECT COUNT(*) AS n FROM memory WHERE 1=1"
        params: list[Any] = []
        if user_id is not None:
            sql += " AND user_id=?"
            params.append(user_id)
        if workspace_id is not None:
            sql += " AND workspace_id=?"
            params.append(workspace_id)
        if status is not None:
            sql += " AND status=?"
            params.append(status)
        row = await self._run(self._fetchone, sql, tuple(params))
        return int(row["n"]) if row else 0

    async def upsert_memory_entry(self, data: dict, replace_payload: bool = True) -> None:
        """写入一条记忆（整体替换 payload；局部更新请用 ``patch_memory_entry``）。"""
        await self._run(self._upsert, MEMORY, data, replace_payload)

    async def patch_memory_entry(self, key: str, data: dict) -> dict | None:
        """局部更新一条记忆并返回更新后的完整字典；**不存在返回 None**。"""
        row = await self._run(self._patch_row, MEMORY, "key", key, data, True)
        return _from_row(MEMORY, row) if row else None

    async def batch_patch_memory_entries(self, patches: list[dict]) -> int:
        """批量局部更新（只处理列字段，不碰 payload），返回更新行数。

        供定时结算（weight / freq / H / R）与记账使用：一次线程往返完成
        ≤200 行 UPDATE，避免逐条 ``asyncio.to_thread`` 派发开销。
        """
        if not patches:
            return 0
        return await self._run(self._batch_patch, MEMORY, "key", patches)

    async def bump_memory_rounds(
        self,
        user_id: str,
        workspace_id: str,
        hit_keys: list[str],
        now: str,
        scope: str = "user",
    ) -> int:
        """记账（每 task 一次）：候选池全部 active 条目 +1 轮，命中条目 +1 命中。

        `scope` 决定记哪个池子：`user`（按 user_id）或 `workspace`（按 workspace_id）——
        必须显式指定，否则一次渲染会把两个池子都 +1（GET 侧两个池子各渲染一次）。
        """
        return await self._run(
            self._bump_rounds, user_id, workspace_id, list(hit_keys or []), now, scope
        )

    async def archive_memory_entries(
        self,
        keys: list[str],
        reason: str,
        status: str = "archived",
        now: str = "",
    ) -> int:
        """批量归档 / 软删（写 status + invalidated_at + invalidate_reason）。"""
        if not keys:
            return 0
        return await self._run(self._archive_many, list(keys), reason, status, now)

    async def replace_memory_scope(
        self,
        entries: list[dict],
        user_id: str,
        workspace_id: str,
        scope: str,
    ) -> int:
        """全量写回某个作用域的条目集合（不在列表里的 key 将被删除）。

        语义等价于旧 ``save_memory_entries`` 的整文件 rewrite。
        """
        return await self._run(
            self._replace_memory_scope, entries, user_id, workspace_id, scope
        )

    async def delete_memory_entries(self, keys: list[str]) -> int:
        """物理删除（仅迁移脚本 / 测试清理用；业务侧一律软删）。"""
        if not keys:
            return 0
        return await self._run(self._delete_memory_keys, list(keys))

    async def clear_memory_embedding(self, key: str, model: str = "") -> int:
        """清除某条记忆的向量（换 embedding 模型后待重算）。"""
        return await self._run(
            self._execute,
            "UPDATE memory SET embedding=NULL, embedding_model=? WHERE key=?",
            (model, key),
        )

    # ── memory 内部实现（同一线程往返内完成） ──────────────────

    def _batch_patch(self, spec: _TableSpec, key_col: str, patches: list[dict]) -> int:
        count = 0
        for patch in patches:
            key = str(patch.get(key_col) or "")
            if not key:
                continue
            cols, _payload = _to_columns(spec, patch)
            cols.pop(key_col, None)
            if not cols:
                continue
            assignments = ", ".join(f"{col}=?" for col in cols)
            self._conn.execute(
                f"UPDATE {spec.name} SET {assignments} WHERE {key_col}=?",
                tuple(cols.values()) + (key,),
            )
            count += 1
        self._conn.commit()
        return count

    def _bump_rounds(
        self,
        user_id: str,
        workspace_id: str,
        hit_keys: list[str],
        now: str,
        scope: str = "user",
    ) -> int:
        if scope == "workspace":
            where, params = "scope='workspace' AND workspace_id=?", (workspace_id,)
        else:
            where, params = "scope='user' AND user_id=?", (user_id,)
        rounds = self._conn.execute(
            f"UPDATE memory SET rounds_since_settle = rounds_since_settle + 1 "
            f"WHERE status='active' AND {where}",
            params,
        ).rowcount
        if hit_keys:
            marks = ", ".join("?" * len(hit_keys))
            self._conn.execute(
                "UPDATE memory SET hits = hits + 1, "
                "hits_since_settle = hits_since_settle + 1, last_hit_at = ? "
                f"WHERE key IN ({marks})",
                (now, *hit_keys),
            )
        self._conn.commit()
        return rounds

    def _archive_many(self, keys: list[str], reason: str, status: str, now: str) -> int:
        marks = ", ".join("?" * len(keys))
        cur = self._conn.execute(
            f"UPDATE memory SET status=?, invalidated_at=?, invalidate_reason=? "
            f"WHERE key IN ({marks}) AND status='active'",
            (status, now, reason, *keys),
        )
        self._conn.commit()
        return cur.rowcount

    def _delete_memory_keys(self, keys: list[str]) -> int:
        marks = ", ".join("?" * len(keys))
        cur = self._conn.execute(f"DELETE FROM memory WHERE key IN ({marks})", tuple(keys))
        self._conn.commit()
        return cur.rowcount

    def _replace_memory_scope(
        self, entries: list[dict], user_id: str, workspace_id: str, scope: str
    ) -> int:
        if scope == "workspace":
            where, params = "scope='workspace' AND workspace_id=?", [workspace_id]
        else:
            where, params = "scope='user' AND user_id=?", [user_id]
        keys = [str(e.get("key") or "") for e in entries if e.get("key")]
        if keys:
            marks = ", ".join("?" * len(keys))
            cur = self._conn.execute(
                f"DELETE FROM memory WHERE {where} AND key NOT IN ({marks})",
                (*params, *keys),
            )
        else:
            cur = self._conn.execute(f"DELETE FROM memory WHERE {where}", tuple(params))
        removed = cur.rowcount
        for entry in entries:
            data = dict(entry)
            data.setdefault("user_id", user_id)
            data.setdefault("workspace_id", workspace_id if scope == "workspace" else "")
            data.setdefault("scope", scope)
            self._upsert(MEMORY, data, True)
        self._conn.commit()
        return removed
