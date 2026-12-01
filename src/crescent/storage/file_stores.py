"""File-based implementations of StateStore and AppendStore.

StateStore → JSON 状态文件读写（原子写入：先 .tmp 再 rename）
AppendStore → JSONL 追加日志（每行一条 JSON，O(1) append）

设计文档: docs/设计文档/存储层设计.md §2
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

from crescent.storage.append_store import AppendStore
from crescent.storage.state_store import StateStore
from crescent.utils.file_lock import lock_file, unlock_file
from crescent.utils.id_generator import generate_id

logger = logging.getLogger(__name__)

# ── 跨平台文件锁 ─────────────────────────────────────────────
# 跨平台文件锁实现已迁移至 crescent.utils.file_lock（Windows: msvcrt / Unix: fcntl）


# ── 原子替换（Windows 文件占用的短退避重试）─────────────────
# Windows 下 os.replace（MoveFileEx REPLACE_EXISTING）在目标文件被其他进程/线程
# 以读取方式打开时会抛 PermissionError [WinError 5]（见 logs/crescent.log
# 2026-10-02 13:25:09）。文件占用通常是瞬时的，对此做少量短退避重试，避免一次
# 并发的读（前端拉状态、草稿回放、列表扫描等）就让写方整体失败。
# 仅重试 PermissionError，其它异常不吞（该写失败往往是真实错误）。
_ATOMIC_REPLACE_RETRIES = 5
_ATOMIC_REPLACE_BACKOFF = 0.05  # 秒；线性退避 0.05/0.10/0.15/0.20，总计 ≤0.5s


def _replace_with_retry(tmp: Path, fp: Path) -> None:
    """原子替换：``os.replace`` 遇 PermissionError（Windows 文件占用）短退避重试。

    在 ``asyncio.to_thread`` 的工作线程内执行，``time.sleep`` 不阻塞事件循环。
    """
    for attempt in range(_ATOMIC_REPLACE_RETRIES):
        try:
            os.replace(tmp, fp)
            return
        except PermissionError:
            if attempt + 1 >= _ATOMIC_REPLACE_RETRIES:
                raise
            time.sleep(_ATOMIC_REPLACE_BACKOFF * (attempt + 1))


class FileStateStore(StateStore):
    """文件状态存储 — JSON 状态文件的原子读写。

    所有路径相对于 base_dir，写入时先写 .tmp 再 os.replace 保证原子性。
    base_dir 缺省时落在数据根目录（跟随 CRESCENT_DATA_DIR）。
    """

    def __init__(self, base_dir: str | Path | None = None) -> None:
        from crescent.core.paths import resolve_dir

        self._base = resolve_dir(base_dir)

    def _full_path(self, path: str) -> Path:
        return self._base / path

    async def read(self, path: str) -> dict | None:
        """读取 JSON 文件，文件不存在返回 None。"""
        fp = self._full_path(path)
        if not fp.is_file():
            return None
        try:
            return json.loads(await asyncio.to_thread(fp.read_text, encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("Failed to read state file %s: %s", path, exc)
            return None

    async def write(self, path: str, data: dict) -> None:
        """原子写入（先写唯一 .tmp 再 rename）。

        每次写入使用 uuid 生成唯一临时文件名，避免并发写入时
        多个协程共用同一 .tmp 路径导致的 FileNotFoundError。
        """
        fp = self._full_path(path)
        await asyncio.to_thread(fp.parent.mkdir, parents=True, exist_ok=True)
        # 使用流水号生成唯一临时文件名，防止并发竞态
        tmp = fp.parent / f"{fp.stem}.{generate_id()}.tmp"
        content = json.dumps(data, ensure_ascii=False, indent=2)

        def _atomic_write() -> None:
            tmp.write_text(content, encoding="utf-8")
            _replace_with_retry(tmp, fp)

        await asyncio.to_thread(_atomic_write)

    async def exists(self, path: str) -> bool:
        """检查文件是否存在。"""
        return self._full_path(path).is_file()

    async def delete(self, path: str) -> None:
        """删除状态文件。"""
        fp = self._full_path(path)
        if fp.is_file():
            await asyncio.to_thread(fp.unlink)

    async def list_files(self, directory: str) -> list[str]:
        """列出目录下的 JSON 文件路径（返回相对于 base_dir 的路径）。"""
        dir_path = self._base / directory
        if not dir_path.is_dir():
            return []

        def _scan() -> list[str]:
            return sorted(
                str(p.relative_to(self._base)) for p in dir_path.rglob("*.json") if p.is_file()
            )

        return await asyncio.to_thread(_scan)


class FileAppendStore(AppendStore):
    """文件追加存储 — JSONL 日志的追加与读取。

    每行一个独立 JSON 对象，行尾 ``\\n`` 分隔。
    追加操作 O(1)，不读取已有内容。

    并发模型（两层）：
    - 协程级：经 PathLockRegistry 按 path 串行化 read/write/rewrite，
      避免同一文件上 append 与 rewrite/compact 交错。
    - 跨进程：写盘时仍使用 utils/file_lock 的文件锁。
    """

    def __init__(self, base_dir: str | Path | None = None) -> None:
        from crescent.core.paths import resolve_dir

        self._base = resolve_dir(base_dir)
        from crescent.utils.path_lock import get_path_lock_registry

        self._path_lock_registry = get_path_lock_registry()

    def _full_path(self, path: str) -> Path:
        return self._base / path

    def _lock(self, path: str) -> asyncio.Lock:
        """返回路径对应的协程级锁（key 与 StorageManager 一致：相对 path）。"""
        return self._path_lock_registry.get_lock(path)

    async def append(self, path: str, record: dict) -> None:
        """追加一条 JSON 行（协程锁 + 文件锁保护）。O(1) 操作。"""
        fp = self._full_path(path)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        lock = self._lock(path)

        async with lock:
            await asyncio.to_thread(fp.parent.mkdir, parents=True, exist_ok=True)

            def _append() -> None:
                with fp.open("a", encoding="utf-8") as f:
                    lock_file(f)
                    try:
                        f.write(line)
                        f.flush()
                    finally:
                        unlock_file(f)

            await asyncio.to_thread(_append)

    async def append_many(self, path: str, records: list[dict]) -> None:
        """批量追加多条 JSON 行（与 append 共用协程锁，避免行交错）。"""
        if not records:
            return
        fp = self._full_path(path)
        lines = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
        lock = self._lock(path)

        async with lock:
            await asyncio.to_thread(fp.parent.mkdir, parents=True, exist_ok=True)

            def _append() -> None:
                with fp.open("a", encoding="utf-8") as f:
                    lock_file(f)
                    try:
                        f.write(lines)
                        f.flush()
                    finally:
                        unlock_file(f)

            await asyncio.to_thread(_append)

    async def read_all(self, path: str) -> list[dict]:
        """读取所有行，跳过格式错误的行。"""
        fp = self._full_path(path)
        if not fp.is_file():
            return []

        def _read() -> list[dict]:
            results: list[dict] = []
            with fp.open("r", encoding="utf-8") as f:
                for lineno, line in enumerate(f, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        results.append(json.loads(line))
                    except json.JSONDecodeError:
                        logger.warning("Malformed JSONL at %s:%d, skipped", path, lineno)
            return results

        return await asyncio.to_thread(_read)

    async def read_from_indexed(self, path: str, start_line: int) -> list[tuple[int, dict]]:
        """从第 start_line 行（0-based）读到文件末尾，带物理行号（会话游标快路径）。

        与 read_all 相比不重复解析游标之前的行（仅按行跳过，不做 JSON 解析）。
        行号为物理行序（空行不产生记录但仍占行），与 read_from 的行跳过语义一致。
        """
        fp = self._full_path(path)
        if not fp.is_file():
            return []

        def _read() -> list[tuple[int, dict]]:
            results: list[tuple[int, dict]] = []
            with fp.open("r", encoding="utf-8") as f:
                for lineno, line in enumerate(f):
                    if lineno < start_line:
                        continue
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        results.append((lineno, json.loads(stripped)))
                    except json.JSONDecodeError:
                        logger.warning("Malformed JSONL at %s:%d, skipped", path, lineno + 1)
            return results

        return await asyncio.to_thread(_read)

    async def read_last(self, path: str, n: int) -> list[dict]:
        """从文件末尾反向读取最后 N 行（优化版：O(n) 而非 O(总行数)）。"""
        fp = self._full_path(path)
        if not fp.is_file():
            return []

        def _read() -> list[dict]:
            results: list[str] = []
            with fp.open("rb") as f:
                # 定位到文件末尾
                f.seek(0, 2)  # SEEK_END
                file_size = f.tell()
                if file_size == 0:
                    return []

                # 从末尾反向读取
                pos = file_size
                buffer = b""
                while pos > 0 and len(results) < n:
                    # 每次读取 4KB
                    read_size = min(4096, pos)
                    pos -= read_size
                    f.seek(pos)
                    chunk = f.read(read_size)
                    buffer = chunk + buffer

                    # 按行分割并计数
                    lines = buffer.split(b"\n")
                    if len(lines) > 1:
                        # 有完整行：保留第一段（可能不完整）作为 buffer
                        buffer = lines[0]
                        # 从后往前收集完整的行
                        for line in reversed(lines[1:]):
                            line = line.strip()
                            if line:
                                results.append(line.decode("utf-8"))
                                if len(results) >= n:
                                    break
                    else:
                        # 无 newline：整个 buffer 仍是不完整行，保留等待下一轮
                        pass

            # 处理剩余的 buffer（当整个文件在一块中读取时，第一行被保留在 buffer 中）
            if buffer and len(results) < n:
                remaining = buffer.strip()
                if remaining:
                    results.append(remaining.decode("utf-8"))

            # 反转结果（因为是从后往前读取的）
            results.reverse()

            # 解析 JSON
            parsed: list[dict] = []
            for line in results:
                try:
                    parsed.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            return parsed

        return await asyncio.to_thread(_read)

    async def read_filtered(self, path: str, predicate: callable) -> list[dict]:
        """按条件过滤读取。"""
        all_records = await self.read_all(path)
        return [r for r in all_records if predicate(r)]

    async def count_lines(self, path: str) -> int:
        """统计行数（不全量加载，逐行计数）。"""
        fp = self._full_path(path)
        if not fp.is_file():
            return 0

        def _count() -> int:
            count = 0
            with fp.open("r", encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        count += 1
            return count

        return await asyncio.to_thread(_count)

    async def rewrite(self, path: str, records: list[dict]) -> None:
        """全量重写 JSONL 为给定记录列表（原子：先写唯一 .tmp 再 rename）。

        用于逻辑过滤后的归档（如清理已完成任务事件），避免
        ``archive(keep_last_n)`` 按物理行数截断导致的错误保留。
        与 append 共用协程锁，防止重写期间并发追加丢失。
        """
        fp = self._full_path(path)
        lines = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
        tmp = fp.parent / f"{fp.stem}.{generate_id()}.tmp"

        lock = self._lock(path)
        async with lock:
            await asyncio.to_thread(fp.parent.mkdir, parents=True, exist_ok=True)

            def _rewrite() -> None:
                tmp.write_text(lines, encoding="utf-8")
                _replace_with_retry(tmp, fp)

            await asyncio.to_thread(_rewrite)

    async def update_by_key(self, path: str, key: str, updates: dict) -> bool:
        """按 key 定位到唯一一行并合并更新该行字段（读全量→改命中行→原子重写）。"""
        fp = self._full_path(path)
        if not fp.is_file():
            return False

        lock = self._lock(path)
        async with lock:
            records = await self.read_all(path)
            found = False
            for r in records:
                if r.get("key") == key:
                    r.update(updates)
                    found = True
                    break
            if not found:
                return False

            lines = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
            tmp = fp.parent / f"{fp.stem}.{generate_id()}.tmp"

            def _write() -> None:
                tmp.write_text(lines, encoding="utf-8")
                _replace_with_retry(tmp, fp)

            await asyncio.to_thread(_write)
        return True

    async def rewrite_with_backup(self, path: str, records: list[dict]) -> str | None:
        """原子重写 JSONL，旧内容备份为带秒级时间戳的 .bak。返回备份路径。

        供 ``compact_memory_entries`` 等"压缩+归档"场景使用：整段操作在
        协程锁内完成（rename + 原子重写），与并发 append 互斥，杜绝
        rename→rewrite 窗口内追加数据被覆盖丢失。
        """
        fp = self._full_path(path)
        if not fp.is_file():
            return None

        from datetime import datetime

        date_str = datetime.now().strftime("%Y%m%d%H%M%S")
        archive_path = str(fp) + f".{date_str}.bak"
        lines = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
        tmp = fp.parent / f"{fp.stem}.{generate_id()}.tmp"

        lock = self._lock(path)
        async with lock:
            await asyncio.to_thread(fp.parent.mkdir, parents=True, exist_ok=True)

            def _rewrite() -> None:
                fp.rename(Path(archive_path))
                tmp.write_text(lines, encoding="utf-8")
                _replace_with_retry(tmp, fp)

            await asyncio.to_thread(_rewrite)
        return archive_path
