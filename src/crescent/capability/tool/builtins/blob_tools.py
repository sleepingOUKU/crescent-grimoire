"""Blob tools — read_blob 工具实现。

提供 LLM 按需读取被 blob 化的工具结果完整内容的能力。
当工具结果超过 blob_threshold 时，完整内容被存入工作区 blobs/ 目录，
上下文中仅保留预览，LLM 可通过此工具获取完整内容。

返回值带元信息头（文件名 / 本次行范围 / 是否读完），行号语义与 file_read 一致
（1-based、end 含），便于 LLM 判断是否需要续读。

设计文档: docs/设计文档/存储层设计.md §4.1
"""

from __future__ import annotations

import logging

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.models.tool import ToolCallResult, ToolMeta
from crescent.storage.blob_store import BlobSlice

logger = logging.getLogger(__name__)

# 单次返回给 LLM 的正文字符上限（超出按整行截止，由 BlobStore 切）
_MAX_OUTPUT = 10000


def _as_int(value: object) -> int | None:
    """把参数宽松地转成 int（LLM 有时会传字符串）。"""
    if value is None or value == "":
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _format_slice(chunk: BlobSlice, ref_id: str) -> str:
    """组装返回给 LLM 的元信息头 + 正文。"""
    if chunk.has_more:
        remaining = chunk.total_lines - chunk.end_line
        nxt = chunk.end_line + 1
        span = max(1, chunk.end_line - chunk.start_line + 1)
        nxt_end = min(nxt + span - 1, chunk.total_lines)
        status = (
            f"未读完，还有 {remaining} 行未返回；"
            f'续读 read_blob(ref_id="{ref_id}", start_line={nxt}, end_line={nxt_end})'
        )
        if chunk.partial_line:
            status = f"末行过长已截断至 {_MAX_OUTPUT} 字符；{status}"
    elif chunk.partial_line:
        status = f"末行过长已截断至 {_MAX_OUTPUT} 字符，请缩小行范围重读该行"
    else:
        status = "已读完"

    header = (
        f"[文件: {chunk.file_name}]\n"
        f"[行范围: {chunk.start_line}-{chunk.end_line} / 总计 {chunk.total_lines} 行"
        f"（{chunk.total_chars} 字符）]\n"
        f"[状态: {status}]"
    )
    return f"{header}\n{chunk.text}"


class ReadBlobTool(BaseTool):
    """Blob 读取工具 — 按 ref_id 读取被外部化的工具结果完整内容。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="read_blob",
            capability_tags=["data"],
            description=(
                "读取被 blob 化的工具结果完整内容。"
                "仅当某次工具结果中明确出现 '[内容已存储为 blob...' 标记并给出 ref_id 时才使用；"
                "blob 归属工作区，同一工作区后续任务同样可以读取。"
                "结果会标明文件名、本次返回的行范围与是否读完，可据此续读。"
            ),
            category="context",
            keywords=["blob", "read", "读取", "完整内容", "工具结果"],
            param_schema={
                "type": "object",
                "properties": {
                    "ref_id": {
                        "type": "string",
                        "description": (
                            "Blob 引用 ID（形如 'web_search-2026101121563488465553'，"
                            "从工具结果的 blob 提示中获取）"
                        ),
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "起始行号（1-based，含；可选，缺省从第 1 行开始）",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "结束行号（1-based，含；可选，缺省读到末行）",
                    },
                },
                "required": ["ref_id"],
            },
            is_core=True,
            requires_confirmation=False,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        ref_id = str(params.get("ref_id") or "")
        if not ref_id:
            return ToolCallResult(success=False, error="ref_id is required")

        start_line = _as_int(params.get("start_line"))
        end_line = _as_int(params.get("end_line"))

        # 从 extras 获取 blob_store 和工作区上下文
        blob_store = ctx.extras.get("blob_store")
        if blob_store is None:
            return ToolCallResult(success=False, error="BlobStore not available")

        # workspace_id 由 ToolManager 按任务注入 per-call extras（恒非空）
        workspace_id = ctx.extras.get("workspace_id")
        if not workspace_id:
            return ToolCallResult(success=False, error="workspace_id not available in context")

        try:
            chunk = await blob_store.read(
                workspace_id=workspace_id,
                blob_id=ref_id,
                start_line=start_line,
                end_line=end_line,
                max_chars=_MAX_OUTPUT,
            )
        except Exception as e:
            logger.debug("read_blob: failed to read blob %s: %s", ref_id, e)
            return ToolCallResult(success=False, error=f"Failed to read blob: {e}")

        if chunk is None:
            # 两种可能：ref_id 写错，或该 blob 已超过 blob_retention_days 被定期
            # 清理删除（任务目录永久保留，只回收 blob）。明确让 LLM 重新查询，
            # 避免它反复重试同一个失效 ref_id，或误以为工具坏了。
            return ToolCallResult(
                success=False,
                error=(
                    f"Blob '{ref_id}' 不存在：ref_id 可能不正确，"
                    f"或该内容已超过保留期被系统清理（过期自动删除）。\n"
                    f"请勿重试同一个 ref_id。如需该内容，请重新执行产生它的原始查询"
                    f"（例如重新运行对应命令、重新读取该文件）。"
                ),
            )

        if chunk.start_line > chunk.total_lines:
            return ToolCallResult(
                success=False,
                error=(
                    f"起始行 {chunk.start_line} 超出 blob 总行数 ({chunk.total_lines} 行)\n"
                    f"提示: 该 blob 共 {chunk.total_lines} 行，"
                    f'请用 read_blob(ref_id="{ref_id}", start_line=1) 从头读取。'
                ),
            )

        return ToolCallResult(success=True, result=_format_slice(chunk, ref_id))
