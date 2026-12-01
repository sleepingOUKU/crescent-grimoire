"""Blob 生命周期测试：工作区级存储 + 定期清理（7 天保留）+ read_blob 元信息。

背景：blob 原先按任务目录存放（workspaces/{ws}/tasks/{tid}/blobs），
换到别的任务就 read_blob 不到；现改为工作区级 workspaces/{ws}/blobs，
旧布局只做回读兼容。read_blob 返回的上下文里要带文件名、本次行范围、
是否读完，行号语义与 file_read 一致（1-based、end 含）。

另：blob 文件只增不减（delete 无调用方），任务目录永久保留的约定下只回收
blob；被清理的 ref_id 必须在 read_blob 处给出「已清理，请重新查询」的明确
提示，避免 LLM 反复重试失效 ref_id。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from crescent.capability.memory.maintainer import MemoryMaintainer
from crescent.capability.tool.base import ToolContext
from crescent.capability.tool.builtins.blob_tools import ReadBlobTool
from crescent.models.context import CompressionConfig
from crescent.storage.blob_store import BlobStore

OLD_DAYS = 10
FRESH_DAYS = 1


def _write_blob(
    base: Path,
    ws: str,
    blob_id: str,
    content: str,
    age_days: float,
    task: str | None = None,
) -> Path:
    """写一个 blob 文件并回拨 mtime。

    task 非空时写**历史**任务级布局（用于兼容回读测试）。
    """
    ws_dir = base / "workspaces" / ws
    blob_dir = ws_dir / "tasks" / task / "blobs" if task else ws_dir / "blobs"
    blob_dir.mkdir(parents=True, exist_ok=True)
    path = blob_dir / f"{blob_id}.txt"
    path.write_text(content, encoding="utf-8")
    mtime = time.time() - age_days * 86400
    os.utime(path, (mtime, mtime))
    return path


def _ctx(tmp_path: Path, store: object, ws: str = "ws1") -> ToolContext:
    return ToolContext(
        data_dir=tmp_path,
        allowed_dirs=[],
        extras={"blob_store": store, "workspace_id": ws, "task_id": "t1"},
    )


# ── 存储布局：工作区级 + 工具名前缀 ref_id ──────────────────────────────


@pytest.mark.asyncio
async def test_save_writes_to_workspace_level_dir(tmp_path: Path) -> None:
    """blob 落在工作区 blobs/ 下（不再挂任务目录），ref_id 带来源工具名前缀。"""
    store = BlobStore(tmp_path)

    blob_id = await store.save(workspace_id="ws1", content="hello", tool_name="web_search")

    assert blob_id.startswith("web_search-")
    saved = tmp_path / "workspaces" / "ws1" / "blobs" / f"{blob_id}.txt"
    assert saved.read_text(encoding="utf-8") == "hello"
    # 旧的任务级目录不再被写入
    assert not (tmp_path / "workspaces" / "ws1" / "tasks").exists()


@pytest.mark.asyncio
async def test_read_falls_back_to_legacy_task_level_blob(tmp_path: Path) -> None:
    """升级前写在任务目录下的 blob 仍能按 ref_id 回读（跨任务也能找到）。"""
    store = BlobStore(tmp_path)
    _write_blob(tmp_path, "ws1", "legacy123", "旧的完整内容", FRESH_DAYS, task="t-old")

    chunk = await store.read(workspace_id="ws1", blob_id="legacy123")

    assert chunk is not None
    assert chunk.text == "旧的完整内容"
    assert chunk.file_name == "legacy123.txt"


@pytest.mark.asyncio
async def test_read_rejects_path_traversal_ref_id(tmp_path: Path) -> None:
    """ref_id 来自 LLM，含路径分隔符时直接判为不存在（不越界读文件）。"""
    store = BlobStore(tmp_path)
    (tmp_path / "secret.txt").write_text("nope", encoding="utf-8")
    assert await store.read(workspace_id="ws1", blob_id="../secret") is None


# ── 行范围切片：1-based、end 含、带元信息 ──────────────────────────────


@pytest.mark.asyncio
async def test_read_range_is_one_based_and_inclusive(tmp_path: Path) -> None:
    """行号对齐 file_read：start_line 从 1 数、end_line 含在结果内。"""
    store = BlobStore(tmp_path)
    content = "\n".join(f"line{i}" for i in range(1, 11))
    blob_id = await store.save(workspace_id="ws1", content=content, tool_name="echo")

    chunk = await store.read(workspace_id="ws1", blob_id=blob_id, start_line=2, end_line=3)

    assert chunk is not None
    assert chunk.text == "line2\nline3"
    assert (chunk.start_line, chunk.end_line) == (2, 3)
    assert (chunk.total_lines, chunk.total_chars) == (10, len(content))
    assert chunk.has_more is True


@pytest.mark.asyncio
async def test_read_max_chars_cuts_at_whole_line(tmp_path: Path) -> None:
    """字符上限按整行截止：返回的行范围必须与正文严格对应。"""
    store = BlobStore(tmp_path)
    blob_id = await store.save(
        workspace_id="ws1", content="\n".join(["line1", "line2", "line3"]), tool_name="echo"
    )

    chunk = await store.read(workspace_id="ws1", blob_id=blob_id, max_chars=12)

    assert chunk is not None
    assert chunk.text == "line1\nline2"
    assert (chunk.start_line, chunk.end_line) == (1, 2)
    assert chunk.has_more is True
    assert chunk.partial_line is False


# ── read_blob 给 LLM 的上下文：文件名 / 行范围 / 是否读完 ───────────────


@pytest.mark.asyncio
async def test_read_blob_result_reports_file_range_and_progress(tmp_path: Path) -> None:
    """返回内容带元信息头：文件名、本次行范围、是否读完 + 续读指引。"""
    store = BlobStore(tmp_path)
    content = "\n".join(f"line{i}" for i in range(1, 11))
    blob_id = await store.save(workspace_id="ws1", content=content, tool_name="web_search")

    result = await ReadBlobTool().execute(
        {"ref_id": blob_id, "start_line": 2, "end_line": 4}, _ctx(tmp_path, store)
    )

    assert result.success
    text = result.result or ""
    assert f"[文件: {blob_id}.txt]" in text
    assert "[行范围: 2-4 / 总计 10 行" in text
    assert "未读完" in text and "还有 6 行未返回" in text
    assert f'续读 read_blob(ref_id="{blob_id}", start_line=5' in text
    assert "line2" in text and "line4" in text


@pytest.mark.asyncio
async def test_read_blob_full_read_is_marked_done(tmp_path: Path) -> None:
    """读完全文时状态行明确写「已读完」，不误报续读。"""
    store = BlobStore(tmp_path)
    blob_id = await store.save(
        workspace_id="ws1", content="\n".join(["a", "b", "c"]), tool_name="echo"
    )

    result = await ReadBlobTool().execute({"ref_id": blob_id}, _ctx(tmp_path, store))

    assert result.success
    text = result.result or ""
    assert "[行范围: 1-3 / 总计 3 行" in text
    assert "[状态: 已读完]" in text
    assert "续读" not in text


@pytest.mark.asyncio
async def test_read_blob_start_line_out_of_range(tmp_path: Path) -> None:
    """起始行越界时给出总行数与重读指引，而不是返回空内容。"""
    store = BlobStore(tmp_path)
    blob_id = await store.save(workspace_id="ws1", content="a\nb\nc", tool_name="echo")

    result = await ReadBlobTool().execute(
        {"ref_id": blob_id, "start_line": 99}, _ctx(tmp_path, store)
    )

    assert not result.success
    assert "起始行 99 超出 blob 总行数 (3 行)" in (result.error or "")


# ── 定期清理 ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cleanup_removes_only_expired(tmp_path: Path) -> None:
    """超期 blob 删除、未超期保留，并返回数量与释放字节数（新旧布局都扫）。"""
    store = BlobStore(tmp_path)
    expired = _write_blob(tmp_path, "ws1", "old1", "x" * 100, OLD_DAYS)
    expired_legacy = _write_blob(tmp_path, "ws1", "old2", "y" * 50, OLD_DAYS + 5, task="t2")
    fresh = _write_blob(tmp_path, "ws1", "new1", "z" * 30, FRESH_DAYS)
    # 任务目录里的其它文件不受影响
    loop_file = tmp_path / "workspaces" / "ws1" / "tasks" / "t1" / "task_loop.jsonl"
    loop_file.parent.mkdir(parents=True, exist_ok=True)
    loop_file.write_text("{}", encoding="utf-8")

    removed, freed = await store.cleanup_expired(7)

    assert removed == 2
    assert freed == 150
    assert not expired.exists()
    assert not expired_legacy.exists()
    assert fresh.exists()
    assert loop_file.exists()


@pytest.mark.asyncio
async def test_cleanup_disabled_and_missing_dir(tmp_path: Path) -> None:
    """retention<=0 不清理；数据目录不存在时静默返回 0。"""
    store = BlobStore(tmp_path)
    blob = _write_blob(tmp_path, "ws1", "old", "x", OLD_DAYS)
    assert await store.cleanup_expired(0) == (0, 0)
    assert blob.exists()

    empty_store = BlobStore(tmp_path / "nonexistent")
    assert await empty_store.cleanup_expired(7) == (0, 0)


class _NeverFoundStore:
    """read_blob 用：任何 ref_id 都读不到（模拟已被清理）。"""

    async def read(self, **kwargs) -> None:  # noqa: ANN003
        return None


@pytest.mark.asyncio
async def test_read_blob_missing_gives_requery_hint(tmp_path: Path) -> None:
    """blob 缺失时提示「已清理，请重新执行原查询」，而不是只报 not found。"""
    result = await ReadBlobTool().execute({"ref_id": "gone123"}, _ctx(tmp_path, _NeverFoundStore()))

    assert not result.success
    assert "保留期" in (result.error or "")
    assert "重新执行" in (result.error or "")
    assert "请勿重试同一个 ref_id" in (result.error or "")


class _RecordingStore:
    def __init__(self) -> None:
        self.calls: list[int] = []

    async def cleanup_expired(self, retention_days: int) -> tuple[int, int]:
        self.calls.append(retention_days)
        return 3, 2048


@pytest.mark.asyncio
async def test_periodic_cleanup_uses_configured_retention() -> None:
    """定期任务按 blob_retention_days 调用清理；未注入 blob_store 时静默跳过。"""
    store = _RecordingStore()
    compressor = MemoryMaintainer(
        storage_manager=None,  # type: ignore[arg-type]
        llm_engine=None,  # type: ignore[arg-type]
        event_bus=None,  # type: ignore[arg-type]
        config=CompressionConfig(blob_retention_days=3),
        blob_store=store,
    )
    await compressor.cleanup_expired_blobs()
    assert store.calls == [3]

    no_store = MemoryMaintainer(
        storage_manager=None,  # type: ignore[arg-type]
        llm_engine=None,  # type: ignore[arg-type]
        event_bus=None,  # type: ignore[arg-type]
    )
    await no_store.cleanup_expired_blobs()  # 不应抛异常
