"""Abstract state store — JSON state file read/write."""

from __future__ import annotations

from abc import ABC, abstractmethod


class StateStore(ABC):
    """状态层抽象 — 负责小量 JSON 状态文件的读写。

    封装 read-modify-write 逻辑，文件通常 < 10KB。
    """

    @abstractmethod
    async def read(self, path: str) -> dict | None:
        """读取 JSON 文件，文件不存在返回 None。"""
        ...

    @abstractmethod
    async def write(self, path: str, data: dict) -> None:
        """原子写入（先写 .tmp 再 rename）。"""
        ...

    @abstractmethod
    async def exists(self, path: str) -> bool:
        """检查文件是否存在。"""
        ...

    @abstractmethod
    async def delete(self, path: str) -> None:
        """删除状态文件。"""
        ...

    @abstractmethod
    async def list_files(self, directory: str) -> list[str]:
        """列出目录下的 JSON 文件路径。"""
        ...
