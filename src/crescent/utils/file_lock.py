"""跨平台文件锁工具 — Windows 与 Unix 统一抽象。

Windows 下 fcntl 模块不可用，使用 msvcrt.locking；
Unix/Linux/macOS 使用 fcntl.flock。

使用方式:
    from crescent.utils.file_lock import lock_file, unlock_file

    with fp.open("a", encoding="utf-8") as f:
        lock_file(f)
        try:
            f.write(line)
            f.flush()
        finally:
            unlock_file(f)

共享使用方: FileAppendStore、VectorStore（vectors.f32 追加写）。
"""

from __future__ import annotations

import os
from typing import IO

_WINDOWS = os.name == "nt"

if _WINDOWS:
    import msvcrt

    def lock_file(f: IO) -> None:
        """对文件加排他锁（阻塞式）。Windows: msvcrt.locking。"""
        msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)

    def unlock_file(f: IO) -> None:
        """释放文件锁。Windows: msvcrt.locking LK_UNLCK。"""
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:
    import fcntl

    def lock_file(f: IO) -> None:
        """对文件加排他锁（阻塞式）。Unix: fcntl.flock LOCK_EX。"""
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)

    def unlock_file(f: IO) -> None:
        """释放文件锁。Unix: fcntl.flock LOCK_UN。"""
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
