"""File history snapshot system — 写入前自动备份，支持回滚。

每次 Edit/Write 操作前调用 snapshot_before_write() 保存旧内容，
最多保留 MAX_SNAPSHOTS 个快照，通过内容哈希去重。
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_SNAPSHOTS = 100  # 最多保留的快照数量


@dataclass
class FileSnapshot:
    """单个文件快照。"""

    path: str
    content: str
    content_hash: str
    timestamp: str  # ISO 格式时间戳
    task_id: str = ""  # 关联的任务 ID（可选）


@dataclass
class FileHistoryState:
    """文件历史状态 — 管理快照集合。"""

    snapshots: list[FileSnapshot] = field(default_factory=list)
    _hash_set: set[str] = field(default_factory=set)  # 内容哈希去重

    def add_snapshot(self, path: Path, content: str, task_id: str = "") -> bool:
        """添加快照。

        Args:
            path: 文件路径
            content: 文件内容
            task_id: 关联的任务 ID

        Returns:
            True 表示新增成功，False 表示内容未变（已存在相同快照）。
        """
        content_hash = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()

        # 去重：同一文件的同一内容不重复保存
        dedup_key = f"{path}:{content_hash}"
        if dedup_key in self._hash_set:
            logger.debug("File history dedup hit: %s", path)
            return False

        snapshot = FileSnapshot(
            path=str(path),
            content=content,
            content_hash=content_hash,
            timestamp=datetime.now().isoformat(timespec="seconds"),
            task_id=task_id,
        )

        self.snapshots.append(snapshot)
        self._hash_set.add(dedup_key)

        # 容量控制：超过上限时移除最早的快照
        if len(self.snapshots) > MAX_SNAPSHOTS:
            removed = self.snapshots.pop(0)
            removed_key = f"{removed.path}:{removed.content_hash}"
            self._hash_set.discard(removed_key)
            logger.debug("File history evicted oldest snapshot: %s", removed.path)

        return True

    def get_latest_snapshot(self, path: Path) -> FileSnapshot | None:
        """获取指定文件的最新快照。"""
        path_str = str(path)
        for snapshot in reversed(self.snapshots):
            if snapshot.path == path_str:
                return snapshot
        return None

    def get_all_snapshots_for(self, path: Path) -> list[FileSnapshot]:
        """获取指定文件的全部快照（按时间倒序）。"""
        path_str = str(path)
        return [s for s in reversed(self.snapshots) if s.path == path_str]

    @property
    def snapshot_count(self) -> int:
        return len(self.snapshots)


# 模块级单例
file_history = FileHistoryState()


def snapshot_before_write(path: Path, task_id: str = "") -> bool:
    """写入前快照 — 如果文件存在则保存旧内容。

    Args:
        path: 即将被写入的文件路径
        task_id: 关联的任务 ID

    Returns:
        True 表示已保存快照，False 表示文件不存在或内容未变。
    """
    if not path.is_file():
        return False

    try:
        old_content = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        logger.warning("Failed to read file for snapshot: %s, error: %s", path, e)
        return False

    return file_history.add_snapshot(path, old_content, task_id)
