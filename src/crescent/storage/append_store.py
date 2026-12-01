"""Abstract append store — JSONL append-only log operations."""

from __future__ import annotations

from abc import ABC, abstractmethod


class AppendStore(ABC):
    """事件层抽象 — 负责 JSONL 追加日志的写入和读取。

    每行一个独立 JSON 对象，行尾 \\n 分隔。
    """

    @abstractmethod
    async def append(self, path: str, record: dict) -> None:
        """追加一条 JSON 行。O(1) 操作。"""
        ...

    @abstractmethod
    async def append_many(self, path: str, records: list[dict]) -> None:
        """批量追加多条 JSON 行。"""
        ...

    @abstractmethod
    async def read_all(self, path: str) -> list[dict]:
        """读取所有行，跳过格式错误的行。"""
        ...

    @abstractmethod
    async def read_last(self, path: str, n: int) -> list[dict]:
        """从文件末尾反向读取最后 N 行（seek from EOF）。"""
        ...

    async def read_from(self, path: str, start_line: int) -> list[dict]:
        """从第 start_line 行（0-based）读到文件末尾。

        用于会话上下文游标：只读游标之后的记录，避免随会话增长而线性变大的 IO。
        start_line <= 0 等价于 read_all；越界时返回 []。
        """
        return [rec for _, rec in await self.read_from_indexed(path, start_line)]

    @abstractmethod
    async def read_from_indexed(self, path: str, start_line: int) -> list[tuple[int, dict]]:
        """read_from 的行号版本，返回 [(物理行号, 记录), ...]。

        行号是游标锚点的落盘依据：折叠时把「新上下文起点所在行」写入
        context_state.json 的 cursor.msg_line，下轮即可走 read_from_indexed 快路径。
        """
        ...

    @abstractmethod
    async def read_filtered(self, path: str, predicate: callable) -> list[dict]:
        """按条件过滤读取。"""
        ...

    @abstractmethod
    async def count_lines(self, path: str) -> int:
        """统计行数（不全量加载）。"""
        ...

    @abstractmethod
    async def rewrite(self, path: str, records: list[dict]) -> None:
        """全量重写 JSONL 为给定记录列表（原子：先写唯一 .tmp 再 rename）。"""
        ...

    @abstractmethod
    async def update_by_key(self, path: str, key: str, updates: dict) -> bool:
        """按 key 定位到唯一一行并合并更新该行字段（读全量→改命中行→原子重写）。

        与并发 append / rewrite 共用协程锁，杜绝覆盖丢失。
        Returns:
            是否命中并更新。
        """
        ...

    @abstractmethod
    async def rewrite_with_backup(self, path: str, records: list[dict]) -> str | None:
        """原子重写 JSONL 并备份旧内容到 .bak，返回备份路径（无旧文件返回 None）。"""
        ...
