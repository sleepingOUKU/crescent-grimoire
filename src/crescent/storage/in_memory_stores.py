"""In-memory implementations of StateStore and AppendStore for testing and development."""

from __future__ import annotations

from crescent.storage.append_store import AppendStore
from crescent.storage.state_store import StateStore


class InMemoryStateStore(StateStore):
    """内存状态存储 — 用于测试和开发环境。"""

    def __init__(self) -> None:
        self._data: dict[str, dict] = {}

    async def read(self, path: str) -> dict | None:
        """读取 JSON 文件，文件不存在返回 None。"""
        return self._data.get(path)

    async def write(self, path: str, data: dict) -> None:
        """原子写入（先写 .tmp 再 rename）。"""
        self._data[path] = data

    async def exists(self, path: str) -> bool:
        """检查文件是否存在。"""
        return path in self._data

    async def delete(self, path: str) -> None:
        """删除状态文件。"""
        self._data.pop(path, None)

    async def list_files(self, directory: str) -> list[str]:
        """列出目录下的 JSON 文件路径。"""
        return [path for path in self._data if path.startswith(directory)]


class InMemoryAppendStore(AppendStore):
    """内存追加存储 — 用于测试和开发环境。"""

    def __init__(self) -> None:
        self._data: dict[str, list[dict]] = {}

    async def append(self, path: str, record: dict) -> None:
        """追加一条 JSON 行。O(1) 操作。"""
        self._data.setdefault(path, []).append(record)

    async def append_many(self, path: str, records: list[dict]) -> None:
        """批量追加多条 JSON 行。"""
        self._data.setdefault(path, []).extend(records)

    async def read_all(self, path: str) -> list[dict]:
        """读取所有行，跳过格式错误的行。"""
        return list(self._data.get(path, []))

    async def read_last(self, path: str, n: int) -> list[dict]:
        """从文件末尾反向读取最后 N 行（seek from EOF）。"""
        records = self._data.get(path, [])
        return records[-n:] if records else []

    async def read_from_indexed(self, path: str, start_line: int) -> list[tuple[int, dict]]:
        """从第 start_line 行（0-based）读到末尾，带行号。"""
        records = self._data.get(path, [])
        offset = max(0, start_line)
        return [(offset + i, r) for i, r in enumerate(records[offset:])]

    async def read_filtered(self, path: str, predicate: callable) -> list[dict]:
        """按条件过滤读取。"""
        records = self._data.get(path, [])
        return [r for r in records if predicate(r)]

    async def count_lines(self, path: str) -> int:
        """统计行数（不全量加载）。"""
        return len(self._data.get(path, []))

    async def archive(self, path: str, keep_last_n: int) -> str:
        """归档旧数据：重命名旧文件为 .bak，重写仅保留最后 N 行。返回归档路径。"""
        records = self._data.get(path, [])
        if not records:
            return path + ".bak"
        archive_path = path + ".bak"
        self._data[archive_path] = list(records)
        self._data[path] = records[-keep_last_n:] if keep_last_n > 0 else []
        return archive_path

    async def rewrite(self, path: str, records: list[dict]) -> None:
        """全量重写 JSONL 为给定记录列表。"""
        self._data[path] = list(records)

    async def update_by_key(self, path: str, key: str, updates: dict) -> bool:
        """按 key 定位到唯一一行并合并更新该行字段（内存实现）。"""
        records = self._data.get(path, [])
        for r in records:
            if r.get("key") == key:
                r.update(updates)
                return True
        return False

    async def rewrite_with_backup(self, path: str, records: list[dict]) -> str | None:
        """原子重写并备份旧内容（内存实现：旧列表移到 .bak）。"""
        if path not in self._data:
            return None
        archive_path = path + ".bak"
        self._data[archive_path] = self._data[path]
        self._data[path] = list(records)
        return archive_path
