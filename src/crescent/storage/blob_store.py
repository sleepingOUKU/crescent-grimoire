"""BlobStore — 工具结果 Blob 化存储。

当工具执行结果超过 blob_threshold 时，将完整内容存入独立文件，
上下文中仅保留预览 + blob_ref 引用，LLM 可通过 read_blob 工具按需读取。

存储路径: workspaces/{ws}/blobs/{tool_name}-{blob_id}.txt
    blob 归属**工作区**而非任务：同一工作区的后续任务仍能回读。
    历史布局 workspaces/{ws}/tasks/{task_id}/blobs/ 只做回读兼容，不再写入。
设计文档: docs/设计文档/存储层设计.md §4.1
"""

from __future__ import annotations

import asyncio
import glob as globlib
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

from crescent.utils.id_generator import generate_id

logger = logging.getLogger(__name__)

# 工具名要进文件名，只保留文件名安全字符（防路径穿越 / 非法字符）
_TOOL_NAME_UNSAFE = re.compile(r"[^0-9A-Za-z_.-]+")
# ref_id 由 LLM 回填，读取前先校验字符集（同样防路径穿越）
_SAFE_BLOB_ID = re.compile(r"\A[0-9A-Za-z_.-]{1,96}\Z")


@dataclass(frozen=True)
class BlobSlice:
    """一次 blob 读取的实际结果（read_blob 据此组装给 LLM 的元信息头）。

    ``start_line`` / ``end_line`` 是**实际返回**的范围（1-based、含），
    与 file_read 的行号语义一致。
    """

    text: str
    file_name: str
    total_lines: int
    total_chars: int
    start_line: int  # 1-based，本次返回的首行
    end_line: int  # 1-based，本次返回的末行（含）；空切片 = start_line - 1
    has_more: bool  # 其后仍有未返回的行（含因字符上限中断）
    partial_line: bool = False  # 末行因字符上限被截断


class BlobStore:
    """工作区级 Blob 存储 — 大文本结果的外部化存储。

    职责：
      - save(): 将超长工具结果写入工作区 blobs/ 子目录（ref_id 带来源工具名前缀）
      - read(): 按 blob_id 读取内容（1-based、end 含的行范围切片 + 元信息）
      - list_blobs(): 列出工作区下所有 blob
      - cleanup_expired(): 按 mtime 清理过期 blob（新旧两处布局都扫）

    调用链路:
        ToolManager.execute() → result > threshold → BlobStore.save()
        ReadBlobTool.execute() → BlobStore.read()
    """

    def __init__(self, base_dir: str | Path | None = None) -> None:
        """初始化 Blob 存储。

        Args:
            base_dir: 数据根目录（通常是 data/）；缺省时跟随 CRESCENT_DATA_DIR。
        """
        from crescent.core.paths import resolve_dir

        self._base = resolve_dir(base_dir)

    # ── 路径 ────────────────────────────────────────────────────────────

    def _blob_dir(self, workspace_id: str) -> Path:
        """工作区级 blobs 目录（布局定义见 core.paths.workspace_blobs_dir）。"""
        from crescent.core.paths import workspace_blobs_dir

        return workspace_blobs_dir(workspace_id, base=self._base)

    def _resolve_path(self, workspace_id: str, blob_id: str) -> Path | None:
        """定位 blob 文件：优先工作区级新布局，回退历史任务级布局（只读）。

        回退是为了让升级前写入的 blob 仍能被 read_blob 找到——旧数据分散在
        ``tasks/{task_id}/blobs/`` 下，任务 ID 不参与寻址，所以全工作区搜一遍。
        """
        if not _SAFE_BLOB_ID.match(blob_id):
            return None

        from crescent.core.paths import workspace_dir

        direct = self._blob_dir(workspace_id) / f"{blob_id}.txt"
        if direct.is_file():
            return direct

        pattern = f"tasks/*/blobs/{globlib.escape(blob_id)}.txt"
        for legacy in workspace_dir(workspace_id, base=self._base).glob(pattern):
            if legacy.is_file():
                return legacy
        return None

    def _make_blob_id(self, tool_name: str) -> str:
        """生成带来源工具名前缀的 blob_id（文件名即能看出内容来源）。"""
        safe = _TOOL_NAME_UNSAFE.sub("_", tool_name.strip()).strip("_")[:32]
        return generate_id(prefix=f"{safe}-" if safe else "")

    # ── 读写 ────────────────────────────────────────────────────────────

    async def save(self, workspace_id: str, content: str, tool_name: str = "") -> str:
        """保存 blob 内容，返回 blob_id（工作区级，跨任务可读）。

        Args:
            workspace_id: 工作空间 ID
            content: 完整工具结果文本
            tool_name: 来源工具名称（作为 blob_id 前缀，便于辨认）

        Returns:
            blob_id: 唯一标识符，用于后续 read_blob 调用
        """
        blob_id = self._make_blob_id(tool_name)
        blob_dir = self._blob_dir(workspace_id)

        def _write() -> None:
            blob_dir.mkdir(parents=True, exist_ok=True)
            (blob_dir / f"{blob_id}.txt").write_text(content, encoding="utf-8")

        await asyncio.to_thread(_write)
        logger.debug(
            "[BlobStore] 保存 blob: workspace=%s, blob_id=%s, tool=%s, len=%d",
            workspace_id,
            blob_id,
            tool_name,
            len(content),
        )
        return blob_id

    async def read(
        self,
        workspace_id: str,
        blob_id: str,
        start_line: int | None = None,
        end_line: int | None = None,
        max_chars: int | None = None,
    ) -> BlobSlice | None:
        """读取 blob 内容（可选的行范围切片，1-based、end 含）。

        Args:
            workspace_id: 工作空间 ID
            blob_id: Blob 标识符（save() 返回的 ref_id）
            start_line: 起始行号（1-based，含）；缺省 = 第 1 行
            end_line: 结束行号（1-based，含）；缺省 = 末行
            max_chars: 正文长度上限，超出时按**整行**截止，
                保证返回的 start_line/end_line 与正文严格对应

        Returns:
            BlobSlice（文件名 / 总行数 / 实际行范围 / 是否还有剩余行）；
            文件不存在时返回 None
        """
        blob_path = self._resolve_path(workspace_id, blob_id)
        if blob_path is None:
            return None

        def _read() -> BlobSlice | None:
            if not blob_path.is_file():
                return None
            content = blob_path.read_text(encoding="utf-8")
            lines = content.splitlines()
            total_lines = len(lines)

            start = 1 if start_line is None else max(1, int(start_line))
            if end_line is None or int(end_line) <= 0:
                end = total_lines
            else:
                end = min(int(end_line), total_lines)

            if start > total_lines or end < start:
                # 空切片：调用方据 start_line/total_lines 给出越界提示
                return BlobSlice(
                    text="",
                    file_name=blob_path.name,
                    total_lines=total_lines,
                    total_chars=len(content),
                    start_line=start,
                    end_line=start - 1,
                    has_more=False,
                )

            pieces: list[str] = []
            used = 0
            last = start - 1
            partial = False
            for idx in range(start - 1, end):
                line = lines[idx]
                need = len(line) + (1 if pieces else 0)  # 行间换行符
                if max_chars is not None and max_chars > 0:
                    if pieces and used + need > max_chars:
                        break  # 整行截断：这一行留给下次续读
                    if not pieces and len(line) > max_chars:
                        # 单行本身超限：截断该行，避免返回空切片
                        pieces.append(line[:max_chars])
                        used = max_chars
                        last = idx + 1
                        partial = True
                        break
                pieces.append(line)
                used += need
                last = idx + 1

            return BlobSlice(
                text="\n".join(pieces),
                file_name=blob_path.name,
                total_lines=total_lines,
                total_chars=len(content),
                start_line=start,
                end_line=last,
                has_more=last < total_lines,
                partial_line=partial,
            )

        return await asyncio.to_thread(_read)

    async def list_blobs(self, workspace_id: str) -> list[str]:
        """列出工作区下所有 blob ID（含历史任务级布局）。"""
        blob_dir = self._blob_dir(workspace_id)

        from crescent.core.paths import workspace_dir

        ws_dir = workspace_dir(workspace_id, base=self._base)

        def _list() -> list[str]:
            ids: list[str] = []
            if blob_dir.is_dir():
                ids.extend(f.stem for f in blob_dir.glob("*.txt"))
            for legacy in ws_dir.glob("tasks/*/blobs/*.txt"):
                if legacy.is_file():
                    ids.append(legacy.stem)
            return sorted(set(ids))

        return await asyncio.to_thread(_list)

    async def delete(self, workspace_id: str, blob_id: str) -> bool:
        """删除指定 blob。"""
        blob_path = self._resolve_path(workspace_id, blob_id)
        if blob_path is None:
            return False

        def _delete() -> bool:
            if blob_path.is_file():
                blob_path.unlink()
                return True
            return False

        return await asyncio.to_thread(_delete)

    async def cleanup_expired(self, retention_days: int) -> tuple[int, int]:
        """删除超过保留期的 blob 文件，返回 (删除文件数, 释放字节数)。

        只清理 blob 文件，任务目录（task_loop.jsonl）与任务元数据永久保留；
        被清理的 ref_id 在 read_blob 时会得到「已清理」提示（见 blob_tools）。
        保留期按文件 mtime 判定——运行中任务的 blob 总是新写入的，不会被误删。
        新布局（工作区级）与历史布局（任务级）都会扫。
        retention_days <= 0 表示不清理。
        """
        if retention_days <= 0:
            return 0, 0

        cutoff = time.time() - retention_days * 86400

        def _sweep() -> tuple[int, int]:
            removed = 0
            freed = 0
            from crescent.core.paths import workspaces_dir

            root = workspaces_dir(base=self._base)
            if not root.is_dir():
                return 0, 0
            candidates: list[Path] = []
            candidates.extend(root.glob("*/blobs/*.txt"))  # 新布局
            candidates.extend(root.glob("*/tasks/*/blobs/*.txt"))  # 历史布局
            for blob_path in candidates:
                try:
                    stat = blob_path.stat()
                except OSError:
                    continue  # 并发删除/权限问题：跳过
                if stat.st_mtime >= cutoff:
                    continue
                try:
                    blob_path.unlink()
                except OSError as e:
                    logger.warning("[BlobStore] 清理失败 %s: %s", blob_path, e)
                    continue
                removed += 1
                freed += stat.st_size
            return removed, freed

        removed, freed = await asyncio.to_thread(_sweep)
        if removed:
            logger.info(
                "[BlobStore] 清理过期 blob: %d 个文件, 释放 %.1f KB（保留 %d 天）",
                removed,
                freed / 1024,
                retention_days,
            )
        return removed, freed

    @staticmethod
    def make_preview(content: str, preview_chars: int = 200) -> str:
        """生成 blob 预览文本（保留前 N 字符 + 省略标记）。

        Args:
            content: 完整内容
            preview_chars: 预览长度

        Returns:
            预览文本
        """
        if len(content) <= preview_chars:
            return content
        return (
            content[:preview_chars]
            + f"... [内容已存储为 blob，共 {len(content)} 字符，使用 read_blob(ref_id) 查看完整内容]"  # noqa: E501
        )
