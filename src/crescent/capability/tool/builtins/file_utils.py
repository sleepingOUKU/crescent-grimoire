"""File tool shared utilities — security checks, dedup cache, smart suggestions.

被 file_tools.py 中的各工具类共享使用，避免重复逻辑。
"""

from __future__ import annotations

import difflib
import logging
import os
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════════
# 安全防线
# ═══════════════════════════════════════════════════════════════════

# 设备文件黑名单 — 防止无限输出或阻塞挂起
BLOCKED_DEVICE_PATHS: set[str] = {
    "/dev/zero",
    "/dev/random",
    "/dev/urandom",
    "/dev/null",
    "/dev/tty",
    "/dev/console",
    "/dev/stdin",
    "/dev/stdout",
    "/dev/stderr",
}

# 二进制文件扩展名 — 拒绝读取非文本文件
BINARY_EXTENSIONS: set[str] = {
    # 可执行文件
    ".exe",
    ".dll",
    ".so",
    ".dylib",
    ".bin",
    ".o",
    ".a",
    # 归档/压缩（由 ArchiveManagerTool 专门处理）
    ".zip",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".7z",
    ".rar",
    # 图片（未来多模态路径单独处理）
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".bmp",
    ".ico",
    ".webp",
    ".svg",
    # 音视频
    ".mp3",
    ".mp4",
    ".wav",
    ".flac",
    ".avi",
    ".mkv",
    ".mov",
    # 文档/数据库
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".sqlite",
    ".db",
    # 编译产物
    ".pyc",
    ".pyo",
    ".class",
    ".wasm",
    # 其他二进制
    ".iso",
    ".img",
    ".ttf",
    ".otf",
    ".woff",
    ".woff2",
}


def check_device_path(path: Path) -> str | None:
    """检查路径是否为被屏蔽的设备文件。

    Returns:
        拒绝原因字符串，None 表示通过检查。
    """
    path_str = str(path)
    if path_str in BLOCKED_DEVICE_PATHS:
        return f"拒绝访问设备文件: {path_str}"
    # 检查 /dev/ 前缀（防止变体路径）
    if path_str.startswith("/dev/") and not path_str.startswith("/dev/fd/"):
        return f"拒绝访问设备目录: {path_str}"
    return None


def check_binary_extension(path: Path) -> str | None:
    """检查文件扩展名是否为二进制格式。

    Returns:
        拒绝原因字符串，None 表示通过检查。
    """
    ext = path.suffix.lower()
    if ext in BINARY_EXTENSIONS:
        return f"拒绝读取二进制文件 ({ext}): {path.name}"
    return None


def validate_file_read_safety(path: Path) -> str | None:
    """综合安全检查（读取操作前调用）。

    Returns:
        拒绝原因字符串，None 表示全部检查通过。
    """
    # 设备文件检查
    reason = check_device_path(path)
    if reason:
        return reason
    # 二进制文件检查
    reason = check_binary_extension(path)
    if reason:
        return reason
    return None


# ═══════════════════════════════════════════════════════════════════
# 智能文件建议（LLM 上下文优化）
# ═══════════════════════════════════════════════════════════════════


def _find_all_similar_files(target_path: Path, max_suggestions: int = 5) -> list[str]:
    """查找所有可能的相似文件（优先级排序）。"""
    parent = target_path.parent
    if not parent.is_dir():
        return []

    target_name = target_path.name
    target_stem = target_path.stem
    siblings = [p for p in parent.iterdir() if p.is_file()]
    if not siblings:
        return []

    suggestions: list[tuple[float, Path]] = []

    for sibling in siblings:
        score = 0.0
        name = sibling.name

        # 优先级 1：stem 匹配（test.py <-> test_utl.py）
        if sibling.stem == target_stem:
            score = 100.0
        # 优先级 2：完整文件名精确匹配但扩展名不同
        elif name == target_name:
            score = 90.0
        # 优先级 3：模糊匹配（拼写错误检测）
        else:
            ratio = difflib.SequenceMatcher(None, target_name, name).ratio()
            if ratio > 0.6:
                score = ratio * 50

        if score > 0:
            suggestions.append((score, sibling))

    # 按分数降序排序
    suggestions.sort(key=lambda x: x[0], reverse=True)
    return [str(s.name) for _, s in suggestions[:max_suggestions]]


def _list_top_level_files(path: Path, limit: int = 10) -> str | None:
    """列出目录顶层文件（用于快速定位）。"""
    if not path.is_dir():
        return None

    files = [p.name for p in path.iterdir() if p.is_file()][:limit]
    if not files:
        return "(空目录)"

    lines = ["可用的文件:"]
    for f in files:
        lines.append(f"  - {f}")
    return "\n".join(lines)


def build_file_not_found_message(target_path: Path, context_info: dict | None = None) -> str:
    """构建文件未找到时的结构化智能提示消息（面向 LLM 优化）。

    返回包含多层信息的字符串，帮助 LLM 快速判断：
    1. 基础错误信息
    2. 相似文件推荐（按优先级排序）
    3. 目录结构概览（可选）
    4. 操作建议

    Args:
        target_path: 目标路径
        context_info: 额外上下文（如 allowed_dirs 中的其他路径）

    Returns:
        面向 LLM 的结构化错误消息
    """
    msg_parts = [f"File not found: {target_path}"]

    # 第一层：相似文件推荐
    similar = _find_all_similar_files(target_path)
    if similar:
        msg_parts.append("\nDid you mean one of these?")
        for i, suggestion in enumerate(similar, 1):
            msg_parts.append(f"  {i}. {suggestion}")

    # 第二层：目录列表（如果父目录存在）
    parent = target_path.parent
    if parent.is_dir():
        dir_list = _list_top_level_files(parent, limit=8)
        if dir_list:
            msg_parts.append(f"\nParent directory '{parent}':")
            msg_parts.append(dir_list)

    # 第三层：通用操作建议
    msg_parts.append("\nTips:")
    msg_parts.append("  - Use file_list to check available files")
    msg_parts.append("  - Check for typos in the file path or extension")

    return "\n".join(msg_parts)


# ═══════════════════════════════════════════════════════════════════
# 读取去重缓存
# ═══════════════════════════════════════════════════════════════════


@dataclass
class ReadCacheEntry:
    """单次读取缓存条目。"""

    mtime_ns: int = 0
    content: str = ""
    size: int = 0


class ReadDedupCache:
    """文件读取去重缓存。

    当 AI 重复读取同一文件的同一版本时，返回 file_unchanged 标记
    而非完整内容，节省 token 消耗。

    设计要点:
    - 仅对 FileReadTool 的全量读取生效（分页读取不缓存）
    - Edit/Write 操作后清除对应文件的缓存
    - 通过 mtime 比对确保文件未被外部修改
    """

    def __init__(self, max_entries: int = 200) -> None:
        self._cache: dict[str, ReadCacheEntry] = {}
        self._max_entries = max_entries

    def check(self, path: Path) -> str | None:
        """检查文件是否已被读取且未变更。

        Returns:
            "file_unchanged" 表示文件未变（无需重新读取），
            None 表示需要重新读取。
        """
        path_str = str(path)
        entry = self._cache.get(path_str)
        if entry is None:
            return None

        try:
            current_mtime = path.stat().st_mtime_ns
        except OSError:
            return None

        if current_mtime == entry.mtime_ns:
            logger.debug("Read dedup hit: %s", path_str)
            return "file_unchanged"

        # mtime 变了，清除缓存
        del self._cache[path_str]
        return None

    def record(self, path: Path, content: str) -> None:
        """记录一次读取结果，供后续去重。"""
        # 容量控制：超过上限时清空一半
        if len(self._cache) >= self._max_entries:
            keys_to_remove = list(self._cache.keys())[: self._max_entries // 2]
            for k in keys_to_remove:
                del self._cache[k]

        try:
            mtime = path.stat().st_mtime_ns
            size = path.stat().st_size
        except OSError:
            return

        self._cache[str(path)] = ReadCacheEntry(
            mtime_ns=mtime,
            content=content,
            size=size,
        )

    def invalidate(self, path: Path) -> None:
        """文件被修改后清除缓存（Edit/Write 调用）。"""
        self._cache.pop(str(path), None)

    def clear(self) -> None:
        """清空全部缓存。"""
        self._cache.clear()


# 模块级单例，供所有文件工具共享
read_dedup_cache = ReadDedupCache()


# ═══════════════════════════════════════════════════════════════════
# 原子写入辅助
# ═══════════════════════════════════════════════════════════════════


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """原子写入文本文件（先写 .tmp 再 os.replace）。

    防止并发写入或中途崩溃导致文件损坏。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding=encoding)
    os.replace(tmp, path)
