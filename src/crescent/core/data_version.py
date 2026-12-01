"""数据格式版本标记 — 记录 data/ 内的数据由哪一代代码写入，并承载迁移入口。

为什么需要：自动回滚只会把代码 `git reset` 回旧 commit，**不会**回滚 data/。
若某个版本改变了落盘格式，旧代码读写新格式数据可能造成不可逆损坏。这里用
data/.data_version 记录格式代次：
    - 标记低于当前代码版本 → 依次执行迁移函数后更新标记
    - 标记高于当前代码版本 → 说明发生了回滚，拒绝启动（避免旧代码覆写新格式）

版本标记是存储层元数据，必须在 StorageManager 初始化之前读取，因此不经
StorageManager 直接读写（与 updater 写 data/update_state.json 同一先例），
写入走「临时文件 + os.replace」保证原子性。

设计文档: docs/开发与部署/部署指南.md
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path

from crescent.core.paths import get_data_dir

logger = logging.getLogger(__name__)

# 当前代码支持的数据格式版本。改变落盘格式时必须 +1 并在 _MIGRATIONS 注册迁移。
CURRENT_DATA_VERSION = 2


class DataVersionError(RuntimeError):
    """数据格式版本不兼容（数据来自更新的代码），message 面向用户展示。"""


def _migrate_v1_to_v2() -> None:
    """v1 → v2：工作区 / 会话 / 任务元数据由各自的 JSON 文件迁入 SQLite。

    见 docs/审查与方案/存储选型评估.md。本仓库尚无历史数据，故不搬迁旧
    JSON：迁移只负责建立 ``data/crescent.db`` 的三张表与索引，让 v2 数据目录
    开箱可用。幂等（``CREATE TABLE/INDEX IF NOT EXISTS``）。
    """
    from crescent.storage.meta_db import MetaDB

    db_path = get_data_dir() / "crescent.db"
    db = MetaDB(db_path)
    db.close()
    logger.info("[数据迁移] v1 → v2 完成：元数据库已就绪 %s", db_path)


# 迁移注册表：目标版本 → 迁移函数。迁移函数必须幂等，并在失败时抛异常。
# 例：{2: _migrate_v1_to_v2}
_MIGRATIONS: dict[int, Callable[[], None]] = {2: _migrate_v1_to_v2}


def _version_file(project_root: Path | None) -> Path:
    """版本标记文件路径。

    显式传入 project_root 时（测试用 tmp_path）按该根目录下的 data/ 解析；
    未传入时跟随数据根目录（受 CRESCENT_DATA_DIR 覆盖），保证测试不写真实标记。
    """
    if project_root is None:
        return get_data_dir() / ".data_version"
    return project_root / "data" / ".data_version"


def read_data_version(project_root: Path | None = None) -> int | None:
    """读取数据格式版本；文件缺失或损坏返回 None。"""
    path = _version_file(project_root)
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    except UnicodeDecodeError as e:
        logger.warning("数据版本文件 %s 编码异常，按缺失处理: %s", path, e)
        return None
    if not text.isdigit():
        logger.warning("数据版本文件 %s 内容非法（%r），按缺失处理", path, text[:32])
        return None
    return int(text)


def write_data_version(version: int, project_root: Path | None = None) -> None:
    """原子写入数据格式版本（临时文件 + os.replace）。"""
    path = _version_file(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".data_version.{os.getpid()}.tmp"
    tmp.write_text(f"{version}\n", encoding="utf-8")
    os.replace(tmp, path)


def check_and_migrate(
    project_root: Path | None = None,
    migrations: dict[int, Callable[[], None]] | None = None,
) -> dict[str, object]:
    """启动时校准数据格式版本，必要时执行迁移。

    Returns:
        {"action": "initialized" | "ok" | "migrated", "from": int | None, "to": int}

    Raises:
        DataVersionError: 数据版本高于当前代码（回滚场景），或迁移失败。
    """
    registry = _MIGRATIONS if migrations is None else migrations
    current = read_data_version(project_root)

    if current is None:
        write_data_version(CURRENT_DATA_VERSION, project_root)
        logger.info("数据格式版本标记已初始化: v%d", CURRENT_DATA_VERSION)
        return {"action": "initialized", "from": None, "to": CURRENT_DATA_VERSION}

    if current > CURRENT_DATA_VERSION:
        raise DataVersionError(
            f"数据目录已由更新版本写入（数据 v{current} > 当前代码 v{CURRENT_DATA_VERSION}），"
            f"继续运行可能损坏数据。请：① 用更新版本启动；或 "
            f"② 从 data/update_backup/ 的快照恢复 data/ 后重试。"
        )

    if current < CURRENT_DATA_VERSION:
        for target in range(current + 1, CURRENT_DATA_VERSION + 1):
            migration = registry.get(target)
            if migration is None:
                raise DataVersionError(
                    f"缺少 v{target} 的数据迁移实现，无法从 v{current} 升级到 "
                    f"v{CURRENT_DATA_VERSION}"
                )
            logger.info("执行数据迁移: v%d → v%d", target - 1, target)
            try:
                migration()
            except Exception as e:
                raise DataVersionError(f"数据迁移 v{target - 1} → v{target} 失败: {e}") from e
        write_data_version(CURRENT_DATA_VERSION, project_root)
        logger.info("数据格式已迁移: v%d → v%d", current, CURRENT_DATA_VERSION)
        return {"action": "migrated", "from": current, "to": CURRENT_DATA_VERSION}

    return {"action": "ok", "from": current, "to": CURRENT_DATA_VERSION}
