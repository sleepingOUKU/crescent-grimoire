"""一次性重分类：把迁移进来的旧记忆按 v2 准入护栏重新分类。

背景：``scripts/migrate_memory_to_sqlite.py`` 把旧 JSONL **原样**导入 SQLite，
所以改造前的四类脏数据（一次性事件被写成 habit、动机推断、上下文泄漏…）
仍然躺在库里（docs/审查与方案/记忆类型定义与生命周期改造方案.md §2、§11.2 #4）。
新抽取的条目已经过准入护栏，但旧条目没人复核过。

本脚本只做**确定性**重分类：不改文案、不调 LLM、不合并、不动权重：

1. ``type`` 白名单归一（``workspace_fact`` / ``project_fact`` → ``fact``）；
2. ``habit`` 复核：证据不足 → 降级 ``fact``；
3. ``correction`` 复核：改不成「以后要 / 不要…」→ 降级 ``fact``；
4. ``fact_kind`` 与 ``occurred_at`` 保持一致：有日期 → ``event``；
   有明确过去时间词但没日期 → 用 ``ts`` 的日期兜底（打印时标注「推定」）；
5. 旧 ``active=False`` / 状态缺失 → ``archived`` + ``migrated``。

与抽取器 ``memory_extractor._apply_admission_guards`` 的口径差异：habit 的
「本批重复」与「已有 habit 证据」两条来源依赖抽取时的批次与 ``evidence_count``，
旧数据两者都不存在，因此脚本只复核**单条文本可判定**的自述 / 频率词证据
（词表直接 import 抽取器，避免两处漂移）。

默认 dry-run，``--apply`` 才写库。建议在应用停止时执行：运行中的应用收不到变更
通知（没有 ``MEMORY_CHANGED`` 事件），它的记忆缓存要等重启或下一轮结算才刷新。

用法::

    .venv/bin/python scripts/reclassify_memory.py            # 预览（默认）
    .venv/bin/python scripts/reclassify_memory.py --apply    # 落库
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from crescent.capability.context.memory_extractor import (  # noqa: E402
    _CORRECTION_MARKERS,
    _EVENT_TIME_HINTS,
    _HABIT_SELF_DESCRIPTORS,
    _ONE_OFF_HINTS,
)
from crescent.models.memory import (  # noqa: E402
    FACT_KIND_EVENT,
    FACT_KIND_STATE,
    INVALIDATE_MIGRATED,
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    memory_is_active,
    normalize_fact_kind,
    normalize_memory_type,
)
from crescent.storage.storage_manager import StorageManager  # noqa: E402

#: 仅供 dry-run 提示：这些词往往意味着「临时状态 / 动机推断」，本脚本不敢自动改写
_ADVISORY_MARKERS: tuple[str, ...] = ("正在", "打算", "因为", "计划")


def _has_habit_self_evidence(value: str) -> bool:
    """单条文本上的 habit 证据：用户自述 / 频率词，且不含一次性标记。"""
    return any(word in value for word in _HABIT_SELF_DESCRIPTORS) and not any(
        hint in value for hint in _ONE_OFF_HINTS
    )


def _date_from_ts(ts: object) -> str:
    """取写入时间的日期部分（事件型 fact 缺日期时的兜底，失败返回空串）。"""
    text = str(ts or "")
    return text[:10] if len(text) >= 10 and text[4] == "-" and text[7] == "-" else ""


def _plan_entry(entry: dict) -> tuple[dict, list[str]]:
    """算出单条旧记忆要改写哪些字段。

    返回 ``(patch, notes)``：``patch`` 为空 = 无需改动；``notes`` 只用于打印。
    """
    patch: dict = {}
    notes: list[str] = []
    value = str(entry.get("value") or "")

    # 1. type 白名单（旧别名 workspace_fact / project_fact → fact）
    raw_type = entry.get("type")
    new_type = normalize_memory_type(raw_type)
    if new_type != raw_type:
        patch["type"] = new_type

    # 2. habit / correction 准入复核（单条文本可判定的部分）
    if new_type == "habit" and not _has_habit_self_evidence(value):
        patch["type"] = "fact"
        new_type = "fact"
        notes.append("habit 无自述/频率证据 → fact")
    if new_type == "correction" and not any(marker in value for marker in _CORRECTION_MARKERS):
        patch["type"] = "fact"
        new_type = "fact"
        notes.append("correction 无规则词（以后要/不要…）→ fact")

    # 3. fact_kind 与 occurred_at 保持一致
    occurred = entry.get("occurred_at")
    kind = normalize_fact_kind(entry.get("fact_kind"))
    if new_type == "fact":
        if kind == FACT_KIND_STATE:
            if occurred:
                patch["occurred_at"] = None
                notes.append("状态型 fact 清空 occurred_at")
        elif occurred:
            if kind != FACT_KIND_EVENT:
                patch["fact_kind"] = FACT_KIND_EVENT
                notes.append("有发生时间 → 事件型")
        elif any(hint in value for hint in _EVENT_TIME_HINTS):
            guess = _date_from_ts(entry.get("ts"))
            if guess:
                patch["occurred_at"] = guess
                patch["fact_kind"] = FACT_KIND_EVENT
                notes.append(f"有过去时间词 → 事件型（日期按写入时间推定 {guess}）")
        # 其余（没有日期也没有时间词）：保持未判定，不硬推 state
    elif entry.get("fact_kind"):
        patch["fact_kind"] = ""
        notes.append("非 fact 清空 fact_kind")

    # 4. 状态兜底：旧数据只有 active 布尔、没有 status
    if not entry.get("status"):
        status = STATUS_ACTIVE if memory_is_active(entry) else STATUS_ARCHIVED
        patch["status"] = status
        if status == STATUS_ARCHIVED and not entry.get("invalidate_reason"):
            patch["invalidate_reason"] = INVALIDATE_MIGRATED
        notes.append(f"补 status={status}")

    return patch, notes


def _format_entry(entry: dict) -> str:
    text = str(entry.get("value") or "").replace("\n", " ")
    return text if len(text) <= 40 else text[:40] + "…"


def _bump_stats(stats: dict[str, int], patch: dict, notes: list[str]) -> None:
    """按改动内容累计统计（只用于最后的汇总行）。"""
    if any("habit" in note for note in notes):
        stats["habit_downgraded"] += 1
    if any("correction" in note for note in notes):
        stats["correction_downgraded"] += 1
    if "fact_kind" in patch and patch["fact_kind"] == FACT_KIND_EVENT:
        stats["fact_kind_filled"] += 1
    if any("推定" in note for note in notes):
        stats["date_backfilled"] += 1
    if "status" in patch:
        stats["status_fixed"] += 1


async def _reclassify(data_dir: Path, *, apply: bool) -> dict[str, int]:
    """执行（或预览）重分类，返回统计计数。"""
    storage = StorageManager(base_dir=str(data_dir))
    stats = {
        "entries": 0,
        "changed": 0,
        "applied": 0,
        "habit_downgraded": 0,
        "correction_downgraded": 0,
        "fact_kind_filled": 0,
        "date_backfilled": 0,
        "status_fixed": 0,
        "advisory": 0,
    }
    try:
        jobs: list[tuple[str, str]] = [(user_id, "") for user_id in await storage.list_user_ids()]
        for user_id, _ in list(jobs):
            for workspace in await storage.list_workspaces(user_id):
                ws_id = str(workspace.get("workspace_id") or "")
                if ws_id:
                    jobs.append((user_id, ws_id))

        for user_id, ws_id in jobs:
            entries = (
                await storage.get_workspace_memory(ws_id)
                if ws_id
                else await storage.get_user_memory(user_id)
            )
            scope_label = f"工作区 {ws_id}" if ws_id else f"用户 {user_id or '(空)'}"
            scope_changed = 0
            for entry in entries:
                stats["entries"] += 1
                patch, notes = _plan_entry(entry)
                value = str(entry.get("value") or "")
                if not memory_is_active(entry) or any(m in value for m in _ADVISORY_MARKERS):
                    stats["advisory"] += 1
                if not patch:
                    continue
                scope_changed += 1
                stats["changed"] += 1
                _bump_stats(stats, patch, notes)
                print(f"[改] {entry.get('key')}  {_format_entry(entry)}")
                print("     " + ", ".join(f"{k}={v!r}" for k, v in patch.items()))
                if notes:
                    print("     理由: " + "; ".join(notes))
                if apply and await storage.update_memory_entry(
                    user_id, str(entry.get("key")), patch, workspace_id=ws_id or None
                ):
                    stats["applied"] += 1
            print(f"- {scope_label}: {len(entries)} 条（待改 {scope_changed}）")
    finally:
        storage.close()
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="按 v2 准入护栏重分类旧记忆")
    parser.add_argument("--data-dir", default="", help="数据根目录（默认跟随 CRESCENT_DATA_DIR）")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只预览）")
    args = parser.parse_args()

    if args.data_dir:
        data_dir = Path(args.data_dir).resolve()
    else:
        from crescent.core.paths import data_path

        data_dir = Path(data_path()).resolve()

    print(f"数据根目录: {data_dir}")
    if not data_dir.exists():
        print("数据根目录不存在，没有任何需要重分类的记忆")
        return 0

    stats = asyncio.run(_reclassify(data_dir, apply=args.apply))
    mode = "（已落库）" if args.apply else "（dry-run，未写入）"
    print(
        f"\n完成{mode}: 共 {stats['entries']} 条 / 待改 {stats['changed']} 条"
        f"（habit→fact {stats['habit_downgraded']}、correction→fact "
        f"{stats['correction_downgraded']}、补 fact_kind {stats['fact_kind_filled']}、"
        f"推定日期 {stats['date_backfilled']}、补 status {stats['status_fixed']}）"
        f" / 已写 {stats['applied']} 条"
    )
    if stats["advisory"]:
        print(
            f"提示: {stats['advisory']} 条归档条目或含「临时状态 / 动机推断」字样的条目"
            "未被本脚本改动，需要人工或模型复核（docs 25 §11.2 #4）。"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
