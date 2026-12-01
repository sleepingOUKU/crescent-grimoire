"""一次性迁移：``memory_entries.jsonl`` → SQLite ``memory`` 表。

背景：记忆条目 2026-10-14 由 JSONL 迁入 ``data/crescent.db``（方案 B，
docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.6）。按主人的口径：

- **不做**数据存储版本升级（``CURRENT_DATA_VERSION`` 保持 2）；
- **不做**启动时自动迁移（不在应用引导链路里）；
- 旧数据要么不管，要么用本脚本一次性搬过去。

脚本是**幂等**的：已存在的 key 默认跳过（``--force`` 覆盖）。
JSONL 源文件**不删除**（保留为备份；确认无误后请自行处理）。

字段映射（旧 → 新，见 docs §9.1 差异清单）：

| 旧 | 新 |
|---|---|
| ``active=True/False`` | ``status=active`` / ``status=archived`` + ``invalidate_reason=migrated`` |
| ``tier``（core/normal） | 删除（读取时由 ``capability/memory/ranking.py`` 派生必现状态） |
| ``access_count`` / ``last_accessed_at`` | 删除（旧口径衡量的是存在时长，不是有用性） |
| ``decay_score`` | 删除（派生，不落盘） |
| ``importance`` | 保留为静态字段；``weight`` 初值 = ``importance`` |
| — | 新增 ``occurred_at`` / ``valid_until`` / ``embedding`` / 记账字段（初值空） |

用法::

    .venv/bin/python scripts/migrate_memory_to_sqlite.py --dry-run   # 先看会搬什么
    .venv/bin/python scripts/migrate_memory_to_sqlite.py
    .venv/bin/python scripts/migrate_memory_to_sqlite.py --force     # 覆盖同 key
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from crescent.models.memory import (  # noqa: E402
    INVALIDATE_MIGRATED,
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    MemoryEntry,
)
from crescent.storage.storage_manager import StorageManager  # noqa: E402

_ENTRY_FILE = "memory_entries.jsonl"


def _read_jsonl(path: Path) -> list[dict]:
    """读取 JSONL（坏行跳过并打点）。"""
    entries: list[dict] = []
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                print(f"  ! 跳过坏行 {path}:{lineno}")
                continue
            if isinstance(record, dict):
                entries.append(record)
    return entries


def _convert(raw: dict, *, user_id: str, workspace_id: str) -> dict | None:
    """旧条目字典 → 新 MemoryEntry 的存储行字典（None = 无 key，丢弃）。"""
    key = str(raw.get("key") or "").strip()
    if not key:
        return None

    was_active = bool(raw.get("active", True))
    entry = MemoryEntry(
        key=key,
        type=raw.get("type", "fact"),
        value=str(raw.get("value", "")),
        tags=list(raw.get("tags") or []),
        importance=int(raw.get("importance", 3) or 3),
        scope=raw.get("scope", "user"),
        source=raw.get("source", "auto_extract"),
        pinned=bool(raw.get("pinned", False)),
        status=STATUS_ACTIVE if was_active else STATUS_ARCHIVED,
        supersedes_key=raw.get("supersedes_key"),
        correction_reason=str(raw.get("correction_reason", "") or ""),
        occurred_at=raw.get("occurred_at"),
        valid_until=raw.get("valid_until"),
        source_task_ids=list(raw.get("source_task_ids") or []),
        source_session_ids=list(raw.get("source_session_ids") or []),
        ts=str(raw.get("ts", "") or datetime.now().isoformat()),
        invalidated_at="" if was_active else datetime.now().isoformat(),
        invalidate_reason="" if was_active else INVALIDATE_MIGRATED,
    )
    row = entry.__dict__.copy()
    row["user_id"] = user_id
    row["workspace_id"] = workspace_id
    return row


async def _migrate(data_dir: Path, *, dry_run: bool, force: bool) -> dict[str, int]:
    """执行迁移，返回统计计数。"""
    storage = StorageManager(base_dir=str(data_dir))
    stats = {
        "files": 0,
        "records": 0,
        "imported": 0,
        "skipped_existing": 0,
        "archived": 0,
        "invalid": 0,
    }
    try:
        jobs: list[tuple[Path, str, str]] = []
        for path in sorted((data_dir / "users").glob(f"*/{_ENTRY_FILE}")):
            jobs.append((path, path.parent.name, ""))
        # 工作区记忆的归属用户从 workspace 表解析（迁移后维护任务按 workspace 迭代）
        for path in sorted((data_dir / "workspaces").glob(f"*/{_ENTRY_FILE}")):
            ws_id = path.parent.name
            owner = ""
            try:
                workspace = await storage.get_workspace(ws_id)
                owner = str((workspace or {}).get("user_id") or "")
            except Exception:  # noqa: BLE001 — 工作区不在库里时留空即可
                owner = ""
            jobs.append((path, owner, ws_id))

        for path, user_id, workspace_id in jobs:
            records = _read_jsonl(path)
            if not records:
                continue
            stats["files"] += 1
            print(f"- {path.relative_to(data_dir.parent)}: {len(records)} 条")
            for raw in records:
                stats["records"] += 1
                row = _convert(raw, user_id=user_id, workspace_id=workspace_id)
                if row is None:
                    stats["invalid"] += 1
                    continue
                if not force and await storage.get_memory_entry(row["key"]):
                    stats["skipped_existing"] += 1
                    continue
                if row["status"] == STATUS_ARCHIVED:
                    stats["archived"] += 1
                stats["imported"] += 1
                if not dry_run:
                    await storage.append_memory_entry(
                        user_id,
                        MemoryEntry(**{k: v for k, v in row.items()
                                       if k in MemoryEntry.__dataclass_fields__}),
                        workspace_id=workspace_id or None,
                    )
    finally:
        storage.close()
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="把 JSONL 记忆一次性迁入 SQLite")
    parser.add_argument("--data-dir", default="", help="数据根目录（默认跟随 CRESCENT_DATA_DIR）")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写入")
    parser.add_argument("--force", action="store_true", help="同 key 已存在时覆盖")
    args = parser.parse_args()

    if args.data_dir:
        data_dir = Path(args.data_dir).resolve()
    else:
        from crescent.core.paths import data_path

        data_dir = Path(data_path()).resolve()

    print(f"数据根目录: {data_dir}")
    if not data_dir.exists():
        print("数据根目录不存在，没有任何需要迁移的记忆")
        return 0

    stats = asyncio.run(_migrate(data_dir, dry_run=args.dry_run, force=args.force))
    mode = "（dry-run，未写入）" if args.dry_run else ""
    print(
        f"\n完成{mode}: 文件 {stats['files']} 个 / 读到 {stats['records']} 条 / "
        f"导入 {stats['imported']} 条（其中归档 {stats['archived']}）/ "
        f"跳过已存在 {stats['skipped_existing']} / 无效 {stats['invalid']}"
    )
    print("JSONL 源文件未改动：确认数据库无误后请自行备份或删除它们。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
