"""File operation tools — read, write, list, delete, search, move, restore, archive.

All file tools enforce path sandboxing via ToolContext.resolve_safe_path().
安全增强：设备文件屏蔽、二进制拒绝、读取去重、原子写入、历史快照。
"""

from __future__ import annotations

import logging
import re
import shutil
import tarfile
import zipfile
from datetime import datetime
from pathlib import Path

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.capability.tool.builtins.file_history import snapshot_before_write
from crescent.capability.tool.builtins.file_utils import (
    atomic_write_text,
    build_file_not_found_message,
    read_dedup_cache,
    validate_file_read_safety,
)
from crescent.models.stop_signal import StopSignalCode
from crescent.models.tool import ToolCallResult, ToolMeta

logger = logging.getLogger(__name__)

_MAX_READ_SIZE = 1024 * 1024  # 1 MB
_MAX_WRITE_SIZE = 5 * 1024 * 1024  # 5 MB
_MAX_EDIT_FILE_SIZE = 1024 * 1024  # 1 MiB — 编辑文件大小上限
_MAX_LIST_ITEMS = 500
_MAX_ARCHIVE_SIZE = 100 * 1024 * 1024  # 100 MB

# 全量读取时若超过该字符数，自动降级为按行预览（避免一次性塞满 LLM 上下文）
_DEFAULT_PREVIEW_MAX_CHARS = 30000  # 约 10K tokens，超出则按行切片
_DEFAULT_PREVIEW_LINES = 500  # 默认预览前 N 行


class FileReadTool(BaseTool):
    """读取文件内容。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="file_read",
            capability_tags=["file"],
            description=(
                "读取指定路径文件的内容。支持文本文件，可指定行范围精准读取。"
                "通过 direction 参数控制读取方向：forward 从 start_line 向后读取；"
                "backward 从 start_line 向前（往文件开头方向）读取，常用于查看末尾日志或代码尾部。"
            ),
            category="file",
            keywords=["read", "file", "读取", "文件", "查看", "cat", "open", "line", "行", "tail", "末尾"],
            param_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径（绝对或相对路径）"},
                    "encoding": {
                        "type": "string",
                        "description": "文件编码，默认 utf-8",
                        "default": "utf-8",
                    },
                    "max_lines": {
                        "type": "integer",
                        "description": "最大读取行数，0=不限制",
                        "default": 0,
                    },
                    "start_line": {
                        "type": "integer",
                        "description": (
                            "起始行号（从 1 开始）。forward 时从该行向后读；backward 时以该行为终点向文件头读。"
                            "传 -1 表示末行（实际当作文件总行数），常用于 backward + max_lines=N 读取最后 N 行，"
                            "无需先查文件总行数。"
                        ),
                        "default": 1,
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "结束行号（包含该行），0 表示到文件末尾。仅 forward 方向生效",
                        "default": 0,
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["forward", "backward"],
                        "description": (
                            "读取方向：forward（默认）从 start_line 向文件尾读取；"
                            "backward 从 start_line 向文件头读取（如 tail -n 语义，"
                            "例 start_line=10 max_lines=2 返回第 9、10 行）"
                        ),
                        "default": "forward",
                    },
                },
                "required": ["path"],
            },
            is_core=True,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        try:
            safe_path = ctx.resolve_safe_path(params["path"])
        except PermissionError as e:
            return ToolCallResult(success=False, error=str(e))

        if not safe_path.is_file():
            return ToolCallResult(success=False, error=build_file_not_found_message(safe_path))

        # 安全防线：设备文件屏蔽 + 二进制拒绝
        safety_reason = validate_file_read_safety(safe_path)
        if safety_reason:
            return ToolCallResult(success=False, error=safety_reason)

        # 提取参数（提前获取行范围参数，供去重缓存判断）
        encoding = params.get("encoding", "utf-8")
        start_line = params.get("start_line", 1)
        end_line = params.get("end_line", 0)
        max_lines = params.get("max_lines", 0)
        direction = params.get("direction", "forward")
        if direction not in ("forward", "backward"):
            return ToolCallResult(
                success=False,
                error=f"direction 必须是 'forward' 或 'backward'，当前值: {direction}",
            )

        # 读取去重：仅对全量读取生效（指定行范围或非 forward 默认读取时跳过缓存）
        has_line_range = start_line > 1 or end_line > 0 or direction == "backward" or start_line == -1
        if not has_line_range:
            dedup_result = read_dedup_cache.check(safe_path)
            if dedup_result == "file_unchanged":
                return ToolCallResult(
                    success=True,
                    result=f"[file_unchanged] 文件未修改: {params['path']}（内容与上次读取一致）",
                    stop_signal=StopSignalCode.UNCHANGED,
                )

        # 验证行参数的合理性
        invalid = self._validate_read_params(start_line, end_line, max_lines, direction)
        if invalid is not None:
            return invalid

        size = safe_path.stat().st_size
        if size > _MAX_READ_SIZE:
            # 大小驱动的预期行为（有 _MAX_READ_SIZE 上限），不是异常 → info
            logger.info("File %s is large (%d bytes), truncating", params["path"], size)

        content = safe_path.read_text(encoding=encoding, errors="replace")
        lines = content.split("\n")
        total_lines = len(lines)

        # start_line=-1 表示末行（仅在获取到总行数后才能解析）
        if start_line == -1:
            start_line = total_lines

        # 提取指定行范围 [start_line, end_line]
        if start_line > 1 or (end_line > 0 and end_line < total_lines) or direction == "backward":
            ranged = self._read_line_range(
                params["path"], lines, start_line, end_line, max_lines, total_lines, direction
            )
            if isinstance(ranged, ToolCallResult):
                return ranged
            content = ranged
        elif max_lines > 0:
            # 仅使用 max_lines 模式（向后兼容）
            if len(lines) > max_lines:
                content = "\n".join(lines[:max_lines])
                content += f"\n\n... (truncated, {len(lines) - max_lines} lines omitted, total {len(lines)} lines)"  # noqa: E501
        else:
            content = self._read_full_content(
                params["path"], safe_path, lines, size, total_lines
            )

        return ToolCallResult(success=True, result=self._truncate_content(content))

    @staticmethod
    def _validate_read_params(
        start_line: int, end_line: int, max_lines: int, direction: str
    ) -> ToolCallResult | None:
        """校验行参数合理性，非法时返回失败结果。"""
        if start_line < 1 and start_line != -1:
            return ToolCallResult(
                success=False,
                error=f"start_line 必须 >= 1 或为 -1（表示末行），当前值: {start_line}",
            )
        if end_line > 0 and end_line < start_line and start_line != -1:
            return ToolCallResult(
                success=False, error=f"end_line ({end_line}) 不能小于 start_line ({start_line})"
            )
        if max_lines < 0:
            return ToolCallResult(
                success=False, error=f"max_lines 必须 >= 0，当前值: {max_lines}"
            )
        if direction == "backward" and end_line > 0:
            return ToolCallResult(
                success=False,
                error="direction=backward 时不支持 end_line（向前读取范围由 max_lines 决定）",
            )
        return None

    @staticmethod
    def _read_line_range(
        path_str: str,
        lines: list[str],
        start_line: int,
        end_line: int,
        max_lines: int,
        total_lines: int,
        direction: str,
    ) -> ToolCallResult | str:
        """按行范围提取内容（含元信息头与上下文省略提示）。

        起始行越界时返回失败结果，调用方需按 ToolCallResult 处理。
        """
        # 行范围提取（Python 列表是 0-indexed，所以需要 -1）
        line_start = start_line - 1
        line_end = end_line if end_line > 0 else total_lines

        # 检查行范围是否超出文件实际行数
        if start_line > total_lines:
            return ToolCallResult(
                success=False,
                error=(
                    f"起始行 {start_line} 超出文件总行数 ({total_lines} 行)\n"
                    f"提示: 文件只有 {total_lines} 行，请调整 start_line 或使用 file_list 查看文件结构"  # noqa: E501
                ),
            )

        # 向后读取：等效 tail -n —— 以 start_line 为终点向前取 max_lines 行
        if direction == "backward":
            if max_lines > 0:
                backward_count = min(max_lines, start_line)
            else:
                backward_count = start_line
            line_start = start_line - backward_count  # 包含 start_line 在内
            line_end = start_line  # 切片上界不含 line_end，所以用 start_line 即可

        # 截取目标行片段
        snippet_lines = lines[line_start:line_end]
        content = "\n".join(snippet_lines)

        # 添加元信息头
        if direction == "backward":
            meta_header = (
                f"[文件: {path_str}]\n"
                f"[方向: backward / 范围: {line_start + 1}-{start_line} / 总计 {total_lines} 行]\n"  # noqa: E501
            )
        else:
            meta_header = (
                f"[文件: {path_str}]\n"
                f"[行范围: {start_line}-{line_end if end_line > 0 else 'END'} / 总计 {total_lines} 行]\n"  # noqa: E501
            )

        # 如果未读到内容
        if not content.strip():
            content = meta_header + f"[空范围: {start_line}-{line_end} 无内容]"
        else:
            content = meta_header + content

        # 显示上下文省略信息
        if direction == "backward":
            omitted_before = line_start  # 前方省略的行数
            omitted_after = max(0, total_lines - start_line)
            extra_info: list[str] = []
            if omitted_before > 0:
                extra_info.append(f"前 {omitted_before} 行已省略")
            if omitted_after > 0:
                extra_info.append(f"后 {omitted_after} 行已省略")
        else:
            omitted_before = start_line - 1
            omitted_after = max(0, total_lines - line_end) if end_line > 0 else 0
            extra_info = []
            if omitted_before > 0:
                extra_info.append(f"前 {omitted_before} 行已省略")
            if omitted_after > 0:
                extra_info.append(f"后 {omitted_after} 行已省略")
        if extra_info:
            content += f"\n\n[{', '.join(extra_info)}]"
        return content

    @staticmethod
    def _read_full_content(
        path_str: str, safe_path: Path, lines: list[str], size: int, total_lines: int
    ) -> str:
        """全量读取：内容过长时自动降级为按行预览，避免一次性塞满 LLM 上下文。"""
        full_content = "\n".join(lines)
        if len(full_content) <= _DEFAULT_PREVIEW_MAX_CHARS:
            # 记录到去重缓存（仅对真正全量读取的小文件生效）
            if len(full_content) <= _MAX_READ_SIZE:
                read_dedup_cache.record(safe_path, full_content)
            return full_content

        # 超出默认阈值，返回前 N 行（同时受字符上限约束）+ 元信息 + 续读提示
        preview_lines: list[str] = []
        preview_len = 0
        for line in lines:
            if len(preview_lines) >= _DEFAULT_PREVIEW_LINES:
                break
            if preview_len + len(line) + 1 > _DEFAULT_PREVIEW_MAX_CHARS:
                break
            preview_lines.append(line)
            preview_len += len(line) + 1
        shown = len(preview_lines)
        omitted = len(lines) - shown
        return (
            f"[文件: {path_str}]\n"
            f"[行范围: 1-{shown} / 总计 {total_lines} 行 "
            f"({size} 字节)]\n"
            + "\n".join(preview_lines)
            + f"\n\n[已省略后 {omitted} 行（共 {len(full_content)} 字符）。"
            f"如需继续阅读，请使用 start_line/end_line 分段读取，"
            f"例如 file_read(path=..., start_line={shown + 1}, "
            f"end_line={min(total_lines, shown + _DEFAULT_PREVIEW_LINES)})]"
        )

    @staticmethod
    def _truncate_content(content: str) -> str:
        """最终截断保护。"""
        if len(content) <= _MAX_READ_SIZE:
            return content
        if "[文件:" in content:
            return content[:_MAX_READ_SIZE] + f"\n\n[已截断至 {_MAX_READ_SIZE} 字符]"
        return content[:_MAX_READ_SIZE] + f"\n\n... (已截断至 {_MAX_READ_SIZE} 字符，原始文件更大)"


class FileWriteTool(BaseTool):
    """写入文件内容。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="file_write",
            capability_tags=["file"],
            description="将内容写入指定路径文件。自动创建父目录。",
            category="file",
            keywords=["write", "file", "写入", "文件", "保存", "create"],
            param_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "content": {"type": "string", "description": "要写入的内容"},
                    "encoding": {"type": "string", "description": "文件编码", "default": "utf-8"},
                    "append": {"type": "boolean", "description": "是否追加模式", "default": False},
                },
                "required": ["path", "content"],
            },
            is_core=True,
            requires_confirmation=True,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        try:
            safe_path = ctx.resolve_safe_path(params["path"])
        except PermissionError as e:
            return ToolCallResult(success=False, error=str(e))

        # 安全防线：二进制文件拒绝写入
        ext = safe_path.suffix.lower()
        from crescent.capability.tool.builtins.file_utils import BINARY_EXTENSIONS

        if ext in BINARY_EXTENSIONS:
            return ToolCallResult(
                success=False, error=f"拒绝写入二进制文件 ({ext}): {safe_path.name}"
            )

        content = params["content"]
        encoding = params.get("encoding", "utf-8")
        append = params.get("append", False)

        if len(content.encode(encoding, errors="replace")) > _MAX_WRITE_SIZE:
            return ToolCallResult(
                success=False, error=f"Content exceeds max write size ({_MAX_WRITE_SIZE} bytes)"
            )

        # 写入前历史快照（仅非追加模式）
        is_new_file = not safe_path.is_file()
        if not append:
            snapshot_before_write(safe_path)
            # 清除去重缓存
            read_dedup_cache.invalidate(safe_path)

        safe_path.parent.mkdir(parents=True, exist_ok=True)

        if append:
            # 追加模式：直接追加
            with open(safe_path, "a", encoding=encoding) as f:
                f.write(content)
            action = "追加到"
        else:
            # 全量写入：使用原子写入防止并发损坏
            atomic_write_text(safe_path, content, encoding)
            action = "写入"

        # 构造面向 LLM 的清晰反馈
        file_status = "新建" if is_new_file else "覆盖"
        return ToolCallResult(
            success=True,
            result=f"文件{action}成功: {params['path']} ({file_status}, {len(content)} 字符)",
        )


class FileEditTool(BaseTool):
    """精确字符串替换 — 查找 old_str 并替换为 new_str。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="file_edit",
            capability_tags=["file"],
            description=(
                "对文件进行精确的字符串替换：查找 old_str 并替换为 new_str。"
                "old_str 必须在文件中唯一出现一次，否则拒绝执行。"
                "适用于修改文件的局部内容，无需重写整个文件。"
            ),
            category="file",
            keywords=["edit", "replace", "修改", "替换", "编辑", "文件"],
            param_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "old_str": {
                        "type": "string",
                        "description": "要被替换的原始字符串（必须在文件中唯一出现）",
                    },
                    "new_str": {"type": "string", "description": "替换后的新字符串"},
                },
                "required": ["path", "old_str", "new_str"],
            },
            is_core=True,
            requires_confirmation=True,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        try:
            safe_path = ctx.resolve_safe_path(params["path"])
        except PermissionError as e:
            return ToolCallResult(success=False, error=str(e))

        if not safe_path.is_file():
            return ToolCallResult(success=False, error=build_file_not_found_message(safe_path))

        # 安全防线
        safety_reason = validate_file_read_safety(safe_path)
        if safety_reason:
            return ToolCallResult(success=False, error=safety_reason)

        old_str = params["old_str"]
        new_str = params["new_str"]

        if not old_str:
            return ToolCallResult(success=False, error="old_str 不能为空")

        # 文件大小检查
        file_size = safe_path.stat().st_size
        if file_size > _MAX_EDIT_FILE_SIZE:
            return ToolCallResult(
                success=False,
                error=f"文件过大 ({ctx.format_size(file_size)})，超过编辑上限 ({ctx.format_size(_MAX_EDIT_FILE_SIZE)})，请使用 file_write 全量重写",  # noqa: E501
            )

        # 读取当前内容
        content = safe_path.read_text(encoding="utf-8", errors="replace")

        # 查找匹配
        count = content.count(old_str)
        if count == 0:
            return ToolCallResult(
                success=False,
                error="未找到匹配的 old_str。请确认要替换的文本在文件中存在且拼写正确。",
            )
        if count > 1:
            return ToolCallResult(
                success=False,
                error=f"old_str 在文件中出现了 {count} 次，必须唯一。请提供更多上下文以精确定位。",
            )

        # 写入前快照 + 清除去重缓存
        snapshot_before_write(safe_path)
        read_dedup_cache.invalidate(safe_path)

        # 执行替换 + 原子写入
        new_content = content.replace(old_str, new_str, 1)
        atomic_write_text(safe_path, new_content, "utf-8")

        # 计算 diff 统计
        old_lines = content.splitlines()
        new_lines = new_content.splitlines()
        added = sum(1 for line in new_lines if line not in old_lines)
        removed = sum(1 for line in old_lines if line not in new_lines)

        return ToolCallResult(
            success=True,
            result=(
                f"文件编辑成功: {params['path']}\n"
                f"替换: {len(old_str)} 字符 → {len(new_str)} 字符\n"
                f"变更: +{added} / -{removed} 行"
            ),
        )


class FileListTool(BaseTool):
    """列出目录内容。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="file_list",
            capability_tags=["file"],
            description="列出指定目录的文件和子目录。支持 glob 模式和递归搜索。",
            category="file",
            keywords=["list", "directory", "ls", "search", "find", "目录", "列表", "文件", "搜索"],
            param_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录路径"},
                    "pattern": {"type": "string", "description": "glob 匹配模式", "default": "*"},
                    "recursive": {
                        "type": "boolean",
                        "description": "是否递归子目录",
                        "default": False,
                    },
                    "include_mtime": {
                        "type": "boolean",
                        "description": "是否为文件附带修改时间",
                        "default": False,
                    },
                },
                "required": ["path"],
            },
            is_core=True,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        try:
            safe_path = ctx.resolve_safe_path(params["path"])
        except PermissionError as e:
            return ToolCallResult(success=False, error=str(e))

        if not safe_path.is_dir():
            return ToolCallResult(success=False, error=f"Directory not found: {params['path']}")

        pattern = params.get("pattern", "*")
        recursive = params.get("recursive", False)
        include_mtime = params.get("include_mtime", False)
        entries = sorted(safe_path.rglob(pattern) if recursive else safe_path.glob(pattern))

        items: list[str] = []
        for entry in entries[:_MAX_LIST_ITEMS]:
            rel = entry.relative_to(safe_path)
            if entry.is_dir():
                items.append(f"  {rel}/")
            else:
                size = ctx.format_size(entry.stat().st_size)
                if include_mtime:
                    mtime = datetime.fromtimestamp(entry.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                    items.append(f"  {rel}  ({size}, modified {mtime})")
                else:
                    items.append(f"  {rel}  ({size})")

        header = f"目录列表: {params['path']} (共 {len(entries)} 项)"
        if len(entries) > _MAX_LIST_ITEMS:
            header += f" (仅显示前 {_MAX_LIST_ITEMS} 项)"
        result = header + "\n" + "\n".join(items) if items else f"{params['path']} (空目录)"
        return ToolCallResult(success=True, result=result)


class FileDeleteTool(BaseTool):
    """删除文件或空目录。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="file_delete",
            capability_tags=["file"],
            description="删除文件或空目录。需要用户确认。",
            category="file",
            keywords=["delete", "remove", "删除", "移除", "文件"],
            param_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "要删除的文件或目录路径"},
                },
                "required": ["path"],
            },
            is_core=False,
            requires_confirmation=True,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        try:
            safe_path = ctx.resolve_safe_path(params["path"])
        except PermissionError as e:
            return ToolCallResult(success=False, error=str(e))

        if not safe_path.exists():
            return ToolCallResult(success=False, error=f"Path not found: {params['path']}")

        if safe_path.is_file():
            safe_path.unlink()
            return ToolCallResult(success=True, result=f"文件删除成功: {params['path']}")
        elif safe_path.is_dir():
            try:
                safe_path.rmdir()
                return ToolCallResult(success=True, result=f"空目录删除成功: {params['path']}")
            except OSError:
                return ToolCallResult(success=False, error=f"目录非空，无法删除: {params['path']}")

        return ToolCallResult(success=False, error=f"Path does not exist: {params['path']}")


# ═══════════════════════════════════════════════════════════════════
# FileMoveTool — 移动 / 复制 / 重命名 / 建目录（跨平台，免 shell）
# ═══════════════════════════════════════════════════════════════════


class FileMoveTool(BaseTool):
    """移动/复制文件或目录（move 兼做重命名），或创建目录。

    与 command_executor 的 mv/cp 相比：跨平台行为一致（Windows 无 mv）、
    沙箱校验、默认不覆盖已存在目标。
    """

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="file_move",
            capability_tags=["file"],
            description=(
                "跨平台移动或复制文件/目录（move 到同目录即重命名），或创建新目录。"
                "不依赖 shell 命令（mv/cp/mkdir），Windows/macOS/Linux 行为一致。"
                "目标已存在时拒绝执行，不做覆盖。"
            ),
            category="file",
            keywords=[
                "move", "copy", "rename", "mkdir",
                "移动", "复制", "重命名", "改名", "建目录",
            ],
            param_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["move", "copy", "mkdir"],
                        "description": "move=移动/重命名；copy=复制；mkdir=创建目录",
                    },
                    "source": {
                        "type": "string",
                        "description": "源文件/目录路径（move/copy 必填）",
                    },
                    "destination": {
                        "type": "string",
                        "description": (
                            "目标路径（必填）。move/copy 时若为已存在的目录，"
                            "则移入/复制到该目录下并保留原文件名"
                        ),
                    },
                },
                "required": ["action", "destination"],
            },
            is_core=False,
            requires_confirmation=True,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        action = (params.get("action") or "").strip()
        try:
            safe_dest = ctx.resolve_safe_path(params["destination"])
            if action == "mkdir":
                return self._mkdir(safe_dest, params["destination"])
            safe_src = ctx.resolve_safe_path(params["source"])
        except KeyError as e:
            return ToolCallResult(
                success=False, error=f"{action or 'move/copy'} 缺少必填参数: {e}"
            )
        except PermissionError as e:
            return ToolCallResult(success=False, error=str(e))

        if action not in ("move", "copy"):
            return ToolCallResult(
                success=False, error=f"未知 action: {action}（可选 move/copy/mkdir）"
            )
        if not safe_src.exists():
            return ToolCallResult(success=False, error=f"源路径不存在: {params['source']}")

        # 目标解析：dest 为已存在目录时移入其下（mv 语义）；否则按字面目标路径
        target = safe_dest / safe_src.name if safe_dest.is_dir() else safe_dest
        if target.exists():
            return ToolCallResult(
                success=False,
                error=f"目标已存在，拒绝覆盖: {target}（如需覆盖请先 file_delete）",
            )
        # 环形防护：不允许把目录移入/复制到自身内部
        if safe_src.is_dir() and target.resolve() != safe_src.resolve():
            try:
                target.resolve().relative_to(safe_src.resolve())
            except ValueError:
                pass
            else:
                return ToolCallResult(
                    success=False, error="目标位于源目录内部，拒绝执行（环形移动）"
                )

        try:
            if action == "move":
                shutil.move(str(safe_src), str(target))
                read_dedup_cache.invalidate(safe_src)
                read_dedup_cache.invalidate(target)
                verb = "移动"
            else:
                if safe_src.is_dir():
                    shutil.copytree(str(safe_src), str(target))
                else:
                    shutil.copy2(str(safe_src), str(target))
                read_dedup_cache.invalidate(target)
                verb = "复制"
        except OSError as e:
            return ToolCallResult(success=False, error=f"{verb}失败: {e}")

        kind = "目录" if safe_src.is_dir() else "文件"
        return ToolCallResult(
            success=True,
            result=f"{kind}{verb}成功: {params['source']} → {target}",
        )

    @staticmethod
    def _mkdir(safe_dest: Path, raw: str) -> ToolCallResult:
        if safe_dest.exists():
            return ToolCallResult(success=False, error=f"路径已存在: {raw}")
        try:
            safe_dest.mkdir(parents=True)
        except OSError as e:
            return ToolCallResult(success=False, error=f"目录创建失败: {e}")
        return ToolCallResult(success=True, result=f"目录创建成功: {raw}")


# ═══════════════════════════════════════════════════════════════════
# FileRestoreTool — 历史快照查询 / 回滚
# ═══════════════════════════════════════════════════════════════════


class FileRestoreTool(BaseTool):
    """查看文件历史快照或将文件回滚到某个快照版本。

    file_write/file_edit 每次覆盖写入前自动保存旧内容快照
    （file_history，最多 100 份、内容 sha256 去重）——本工具是该基础设施
    的唯一消费入口。
    """

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="file_restore",
            capability_tags=["file"],
            description=(
                "查看文件的历史快照，或将文件回滚到某个快照版本。"
                "file_write/file_edit 覆盖写入前会自动保存旧内容快照（最多 100 份，内容去重）。"
                "action=list 列出可用快照；action=restore 回滚，version 省略时取最新。"
                "回滚前会先快照当前内容，因此回滚本身也可再回滚。"
            ),
            category="file",
            keywords=[
                "restore", "rollback", "revert", "snapshot",
                "恢复", "回滚", "撤销", "快照", "历史版本",
            ],
            param_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "restore"],
                        "description": "list=列出快照；restore=回滚到指定快照",
                    },
                    "path": {"type": "string", "description": "文件路径"},
                    "version": {
                        "type": "integer",
                        "description": "快照编号（action=list 输出中的 [N]，0=最新；省略取最新）",
                    },
                },
                "required": ["action", "path"],
            },
            is_core=False,
            requires_confirmation=True,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        action = (params.get("action") or "").strip()
        if action not in ("list", "restore"):
            return ToolCallResult(
                success=False, error=f"未知 action: {action}（可选 list/restore）"
            )
        try:
            safe_path = ctx.resolve_safe_path(params["path"])
        except PermissionError as e:
            return ToolCallResult(success=False, error=str(e))

        from crescent.capability.tool.builtins.file_history import file_history

        snapshots = file_history.get_all_snapshots_for(safe_path)
        if not snapshots:
            return ToolCallResult(
                success=False,
                error=(
                    f"该文件没有可用快照: {params['path']}。"
                    "快照仅在 file_write/file_edit 覆盖已存在文件时产生。"
                ),
            )

        if action == "list":
            lines = [f"可用快照 {len(snapshots)} 份（编号 0 = 最新，回滚用 version 指定）："]
            for idx, snap in enumerate(snapshots):
                size = len(snap.content)
                lines.append(
                    f"  [{idx}] {snap.timestamp} · {size} 字符 · sha256:{snap.content_hash[:8]}"
                )
            return ToolCallResult(success=True, result="\n".join(lines))

        # restore
        version = params.get("version")
        if version is None:
            snap = snapshots[0]
            version = 0
        else:
            try:
                version = int(version)
                if version < 0:
                    raise ValueError
                snap = snapshots[version]
            except (ValueError, IndexError):
                return ToolCallResult(
                    success=False,
                    error=(
                        f"无效的快照编号: {params.get('version')}"
                        f"（有效范围 0~{len(snapshots) - 1}）"
                    ),
                )

        # 回滚前先快照当前内容（当前内容与快照相同时自动跳过）
        snapshot_before_write(safe_path)
        try:
            atomic_write_text(safe_path, snap.content)
        except OSError as e:
            return ToolCallResult(success=False, error=f"回滚写入失败: {e}")
        read_dedup_cache.invalidate(safe_path)
        return ToolCallResult(
            success=True,
            result=(
                f"已回滚: {params['path']} → 快照 [{version}]"
                f"（{snap.timestamp}，{len(snap.content)} 字符）。当前内容已另存快照，可再次回滚。"
            ),
        )


# ═══════════════════════════════════════════════════════════════════
# FileGrepTool — 文件内容搜索
# ═══════════════════════════════════════════════════════════════════

# 二进制文件扩展名黑名单，跳过搜索
_BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".bmp",
        ".ico",
        ".webp",
        ".svg",
        ".mp3",
        ".mp4",
        ".avi",
        ".mov",
        ".wav",
        ".flac",
        ".ogg",
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".7z",
        ".rar",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".bin",
        ".pyc",
        ".pyo",
        ".class",
        ".o",
        ".obj",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
        ".db",
        ".sqlite",
        ".sqlite3",
    }
)


class FileGrepTool(BaseTool):
    """在文件中按正则表达式搜索文本内容（类似 grep/ripgrep）。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="file_grep",
            capability_tags=["file"],
            description=(
                "在目录或文件中按正则表达式搜索匹配的文本内容行。"
                "类似 grep/ripgrep，返回匹配的文件路径、行号和行内容。"
                "适用于：查找函数定义、变量引用、配置项、错误信息等。"
            ),
            category="file",
            keywords=[
                "grep",
                "search",
                "find",
                "regex",
                "pattern",
                "搜索",
                "查找",
                "匹配",
                "内容",
                "文本",
            ],
            param_schema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "搜索根目录或具体文件路径",
                    },
                    "pattern": {
                        "type": "string",
                        "description": "正则表达式模式（Python re 语法）",
                    },
                    "file_pattern": {
                        "type": "string",
                        "description": "文件名 glob 过滤，如 '*.py'、'*.{js,ts}'，默认搜索所有文本文件",  # noqa: E501
                        "default": "",
                    },
                    "ignore_case": {
                        "type": "boolean",
                        "description": "是否忽略大小写",
                        "default": False,
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "最大返回匹配数",
                        "default": 50,
                    },
                    "context_lines": {
                        "type": "integer",
                        "description": "匹配行前后显示的上下文行数",
                        "default": 0,
                    },
                },
                "required": ["path", "pattern"],
            },
            is_core=True,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        try:
            safe_path = ctx.resolve_safe_path(params["path"])
        except PermissionError as e:
            return ToolCallResult(success=False, error=str(e))

        if not safe_path.exists():
            return ToolCallResult(success=False, error=f"Path not found: {params['path']}")

        pattern_str = params["pattern"]
        try:
            flags = re.IGNORECASE if params.get("ignore_case", False) else 0
            regex = re.compile(pattern_str, flags)
        except re.error as e:
            return ToolCallResult(success=False, error=f"Invalid regex: {e}")

        file_pattern = params.get("file_pattern", "")
        max_results = min(params.get("max_results", 50), 200)
        context_lines = min(params.get("context_lines", 0), 5)

        # 确定要搜索的文件列表
        files_to_search = self._resolve_search_files(safe_path, file_pattern)

        # 搜索文件内容
        matches, files_searched, total_matches = self._collect_matches(
            files_to_search, safe_path, regex, max_results, context_lines
        )

        if not matches:
            return ToolCallResult(
                success=True,
                result=f"未找到匹配 '{pattern_str}' 的内容（已搜索 {files_searched} 个文件）",
            )

        header = f"找到 {total_matches} 处匹配 '{pattern_str}'（搜索了 {files_searched} 个文件"
        if len(matches) >= max_results:
            header += f"，已达上限 {max_results}"
        header += "):"

        return ToolCallResult(success=True, result=header + "\n" + "\n".join(matches))

    @staticmethod
    def _resolve_search_files(safe_path: Path, file_pattern: str) -> list[Path]:
        """确定要搜索的文件列表（文件直接返回；目录按 file_pattern 展开）。"""
        if safe_path.is_file():
            return [safe_path]
        if not file_pattern:
            return [f for f in safe_path.rglob("*") if f.is_file()]
        # 支持多扩展名: *.{py,js} → 逐个 glob
        if "{" in file_pattern and "}" in file_pattern:
            prefix = file_pattern.split("{")[0]
            exts = file_pattern.split("{")[1].split("}")[0].split(",")
            files: list[Path] = []
            for ext in exts:
                files.extend(safe_path.rglob(f"{prefix}{ext.strip()}"))
            return files
        return list(safe_path.rglob(file_pattern))

    @staticmethod
    def _collect_matches(
        files_to_search: list[Path],
        safe_path: Path,
        regex: re.Pattern[str],
        max_results: int,
        context_lines: int,
    ) -> tuple[list[str], int, int]:
        """逐文件搜索正则，返回 (匹配行块列表, 已搜索文件数, 总匹配数)。"""
        matches: list[str] = []
        files_searched = 0
        total_matches = 0

        for file_path in sorted(files_to_search):
            if len(matches) >= max_results:
                break
            # 跳过二进制文件
            if file_path.suffix.lower() in _BINARY_EXTENSIONS:
                continue
            # 跳过隐藏文件和常见非文本目录
            rel_parts = file_path.relative_to(
                safe_path if safe_path.is_dir() else safe_path.parent
            ).parts
            if any(
                p.startswith(".") or p in ("__pycache__", "node_modules", ".git", ".venv", "venv")
                for p in rel_parts
            ):
                continue

            try:
                content = file_path.read_text(encoding="utf-8", errors="ignore")
            except (OSError, PermissionError):
                continue

            files_searched += 1
            lines = content.splitlines()

            for line_idx, line in enumerate(lines):
                if regex.search(line):
                    total_matches += 1
                    if len(matches) >= max_results:
                        break

                    # 计算相对路径
                    try:
                        rel = (
                            file_path.relative_to(safe_path)
                            if safe_path.is_dir()
                            else file_path.name
                        )
                    except ValueError:
                        rel = file_path.name

                    if context_lines > 0:
                        start = max(0, line_idx - context_lines)
                        end = min(len(lines), line_idx + context_lines + 1)
                        ctx_block = []
                        for ci in range(start, end):
                            marker = ">>>" if ci == line_idx else "   "
                            ctx_block.append(f"  {marker} L{ci + 1}: {lines[ci][:200]}")
                        matches.append(f"\n{rel}:")
                        matches.extend(ctx_block)
                    else:
                        matches.append(f"  {rel}:L{line_idx + 1}: {line[:200]}")

        return matches, files_searched, total_matches


# ═══════════════════════════════════════════════════════════════════
# ArchiveManagerTool
# ═══════════════════════════════════════════════════════════════════


class ArchiveManagerTool(BaseTool):
    """压缩/解压归档文件 — 支持 zip、tar.gz、tar.bz2。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="archive_manager",
            capability_tags=["file"],
            description="压缩或解压文件/目录。支持 zip、tar.gz、tar.bz2 格式。",
            category="file",
            keywords=[
                "archive",
                "compress",
                "zip",
                "tar",
                "gzip",
                "bzip2",
                "压缩",
                "解压",
                "归档",
                "打包",
            ],
            param_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作类型",
                        "enum": ["compress", "extract", "list_archive"],
                    },
                    "source": {
                        "type": "string",
                        "description": "源路径（文件或目录）",
                    },
                    "destination": {
                        "type": "string",
                        "description": "目标路径（压缩输出或解压目录）",
                    },
                    "format": {
                        "type": "string",
                        "description": "归档格式",
                        "enum": ["zip", "tar.gz", "tar.bz2"],
                        "default": "zip",
                    },
                },
                "required": ["action", "source"],
            },
            is_core=False,
            requires_confirmation=True,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        action = params.get("action", "")
        handlers = {
            "compress": self._compress,
            "extract": self._extract,
            "list_archive": self._list_archive,
        }
        handler = handlers.get(action)
        if handler is None:
            return ToolCallResult(
                success=False,
                error=f"Unknown action '{action}'. Supported: {list(handlers.keys())}",
            )
        try:
            return handler(params, ctx)
        except Exception as e:
            logger.error("ArchiveManager %s failed: %s", action, e)
            return ToolCallResult(success=False, error=f"{action} failed: {e}")

    @staticmethod
    def _compress(params: dict, ctx: ToolContext) -> ToolCallResult:
        source = params.get("source", "")
        destination = params.get("destination", "")
        fmt = params.get("format", "zip")

        try:
            safe_source = ctx.resolve_safe_path(source)
        except PermissionError as e:
            return ToolCallResult(success=False, error=str(e))

        if not safe_source.exists():
            return ToolCallResult(success=False, error=f"Source not found: {source}")

        if not destination:
            destination = f"{source}.{fmt}"

        try:
            safe_dest = ctx.resolve_safe_path(destination)
        except PermissionError as e:
            return ToolCallResult(success=False, error=str(e))

        safe_dest.parent.mkdir(parents=True, exist_ok=True)

        if fmt == "zip":
            with zipfile.ZipFile(safe_dest, "w", zipfile.ZIP_DEFLATED) as zf:
                if safe_source.is_file():
                    zf.write(safe_source, safe_source.name)
                else:
                    for file in safe_source.rglob("*"):
                        if file.is_file():
                            zf.write(file, file.relative_to(safe_source))

        elif fmt in ("tar.gz", "tar.bz2"):
            mode = "w:gz" if fmt == "tar.gz" else "w:bz2"
            with tarfile.open(safe_dest, mode) as tf:
                if safe_source.is_file():
                    tf.add(safe_source, safe_source.name)
                else:
                    tf.add(safe_source, arcname=safe_source.name)

        size = safe_dest.stat().st_size
        return ToolCallResult(
            success=True,
            result=f"压缩完成: {destination} ({ctx.format_size(size)}, 格式={fmt})",
        )

    @staticmethod
    def _extract(params: dict, ctx: ToolContext) -> ToolCallResult:
        source = params.get("source", "")
        destination = params.get("destination", "")

        try:
            safe_source = ctx.resolve_safe_path(source)
        except PermissionError as e:
            return ToolCallResult(success=False, error=str(e))

        if not safe_source.is_file():
            return ToolCallResult(success=False, error=f"Archive not found: {source}")

        if not destination:
            destination = str(Path(source).stem)

        try:
            safe_dest = ctx.resolve_safe_path(destination)
        except PermissionError as e:
            return ToolCallResult(success=False, error=str(e))

        safe_dest.mkdir(parents=True, exist_ok=True)

        suffix = safe_source.suffix.lower()
        name_lower = safe_source.name.lower()

        if suffix == ".zip":
            with zipfile.ZipFile(safe_source, "r") as zf:
                # 安全检查：防止路径穿越
                for member in zf.namelist():
                    if member.startswith("/") or ".." in member:
                        return ToolCallResult(
                            success=False,
                            error=f"Unsafe path in archive: {member}",
                        )
                zf.extractall(safe_dest)
                count = len(zf.namelist())

        elif name_lower.endswith(".tar.gz") or suffix in (".tgz", ".gz"):
            with tarfile.open(safe_source, "r:gz") as tf:
                for member in tf.getmembers():
                    if member.name.startswith("/") or ".." in member.name:
                        return ToolCallResult(
                            success=False,
                            error=f"Unsafe path in archive: {member.name}",
                        )
                tf.extractall(safe_dest)
                count = len(tf.getmembers())

        elif name_lower.endswith(".tar.bz2") or suffix == ".bz2":
            with tarfile.open(safe_source, "r:bz2") as tf:
                for member in tf.getmembers():
                    if member.name.startswith("/") or ".." in member.name:
                        return ToolCallResult(
                            success=False,
                            error=f"Unsafe path in archive: {member.name}",
                        )
                tf.extractall(safe_dest)
                count = len(tf.getmembers())

        elif suffix == ".tar":
            with tarfile.open(safe_source, "r:") as tf:
                for member in tf.getmembers():
                    if member.name.startswith("/") or ".." in member.name:
                        return ToolCallResult(
                            success=False,
                            error=f"Unsafe path in archive: {member.name}",
                        )
                tf.extractall(safe_dest)
                count = len(tf.getmembers())

        else:
            return ToolCallResult(
                success=False,
                error=f"Unsupported archive format: {suffix}",
            )

        return ToolCallResult(
            success=True,
            result=f"解压完成: {count} 个文件 → {destination}",
        )

    @staticmethod
    def _list_archive(params: dict, ctx: ToolContext) -> ToolCallResult:
        source = params.get("source", "")

        try:
            safe_source = ctx.resolve_safe_path(source)
        except PermissionError as e:
            return ToolCallResult(success=False, error=str(e))

        if not safe_source.is_file():
            return ToolCallResult(success=False, error=f"Archive not found: {source}")

        suffix = safe_source.suffix.lower()
        name_lower = safe_source.name.lower()

        try:
            if suffix == ".zip":
                with zipfile.ZipFile(safe_source, "r") as zf:
                    members = zf.namelist()
                    lines = [f"Archive: {source} (zip, {len(members)} entries):"]
                    for m in members[:50]:
                        info = zf.getinfo(m)
                        lines.append(f"  {m}  ({ctx.format_size(info.file_size)})")
                    if len(members) > 50:
                        lines.append(f"  ... ({len(members) - 50} more)")

            elif name_lower.endswith((".tar.gz", ".tgz", ".tar.bz2")) or suffix in (
                ".gz",
                ".bz2",
                ".tar",
            ):
                mode = (
                    "r:gz"
                    if name_lower.endswith(".tar.gz") or suffix == ".gz"
                    else "r:bz2"
                    if suffix == ".bz2"
                    else "r:"
                )
                with tarfile.open(safe_source, mode) as tf:
                    members = tf.getmembers()
                    lines = [f"Archive: {source} ({len(members)} entries):"]
                    for m in members[:50]:
                        size = ctx.format_size(m.size) if m.isfile() else "-"
                        lines.append(f"  {m.name}  ({size})")
                    if len(members) > 50:
                        lines.append(f"  ... ({len(members) - 50} more)")

            else:
                return ToolCallResult(success=False, error=f"Unsupported format: {suffix}")

            return ToolCallResult(success=True, result="\n".join(lines))

        except Exception as e:
            return ToolCallResult(success=False, error=f"Failed to list archive: {e}")
