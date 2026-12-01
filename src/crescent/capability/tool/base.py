"""BaseTool abstract class + ToolContext shared runtime context.

Every tool inherits from BaseTool, implements `meta` property and `execute` method.
ToolContext provides shared utilities (path sandbox, storage reference) injected at runtime.
"""

from __future__ import annotations

import abc
from collections.abc import Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from crescent.models.tool import ToolCallResult, ToolMeta


@dataclass
class ToolContext:
    """工具运行时共享上下文 — 注入到每个工具的 execute 方法。

    提供文件沙盒验证、格式化工具函数、存储管理器引用。
    不需要这些能力的工具可以忽略 ctx 参数。

    extras 字段用于按需注入扩展组件（如 scheduler_agent、config_manager 等），
    工具通过 ctx.extras["component_name"] 访问。
    """

    data_dir: Path
    allowed_dirs: list[Path] = field(default_factory=list)
    # 工作区根目录（local 权限级别下相对路径解析到这里）；None 时相对路径按进程 cwd 解析
    workspace_root: Path | None = None
    storage_manager: Any | None = None
    image_storage: Any | None = None  # ImageStorage instance (optional)
    extras: dict[str, Any] = field(default_factory=dict)  # 扩展组件注入

    def resolve_safe_path(self, path: str) -> Path:
        """解析路径并验证是否在沙盒范围内。

        相对路径：设置了 workspace_root 时（local 级别）解析到工作区根，
        否则按进程 cwd 解析。绝对路径直接校验是否在 allowed_dirs 内；
        allowed_dirs 为空列表表示不限制路径（full/approve 级别）。

        Raises:
            PermissionError: 路径超出允许范围
        """
        p = Path(path)
        if not p.is_absolute() and self.workspace_root is not None:
            resolved = (self.workspace_root / p).resolve()
        else:
            resolved = p.resolve()
        if not self.allowed_dirs:
            return resolved
        for allowed in self.allowed_dirs:
            try:
                resolved.relative_to(allowed)
                return resolved
            except ValueError:
                continue
        raise PermissionError(
            f"Path '{path}' is outside allowed directories: {[str(d) for d in self.allowed_dirs]}"
        )

    @staticmethod
    def format_size(size_bytes: int) -> str:
        """将字节数格式化为人类可读的字符串。"""
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if abs(size_bytes) < 1024:
                return f"{size_bytes:.1f} {unit}" if unit != "B" else f"{size_bytes} B"
            size_bytes /= 1024
        return f"{size_bytes:.1f} PB"


class BaseTool(abc.ABC):
    """工具抽象基类。

    每个工具继承此类，实现:
      - ``meta`` 属性: 返回 ToolMeta 纯数据元信息
      - ``execute`` 方法: 工具执行逻辑（sync 或 async）

    便捷代理属性（name, description, category 等）委托给 meta，
    使 ToolRegistry / ToolFilter 可直接访问而无需 ``tool.meta.name``。
    """

    @property
    @abc.abstractmethod
    def meta(self) -> ToolMeta:
        """工具元数据（纯数据，不含 handler）。"""

    @abc.abstractmethod
    def execute(
        self, params: dict, ctx: ToolContext
    ) -> ToolCallResult | Coroutine[Any, Any, ToolCallResult]:
        """执行工具。

        - 纯内存 / 本地文件操作: 实现为普通 def
        - 含异步 I/O（网络、存储层）: 实现为 async def
        """

    # ── 便捷代理属性（委托给 meta） ─────────────────────────────

    @property
    def name(self) -> str:
        return self.meta.name

    @property
    def description(self) -> str:
        return self.meta.description

    @property
    def category(self) -> str:
        return self.meta.category

    @property
    def keywords(self) -> list[str]:
        return self.meta.keywords

    @property
    def param_schema(self) -> dict:
        return self.meta.param_schema

    @property
    def is_core(self) -> bool:
        return self.meta.is_core

    @property
    def requires_confirmation(self) -> bool:
        return self.meta.requires_confirmation

    @property
    def source(self) -> str:
        return self.meta.source

    @property
    def enabled(self) -> bool:
        return self.meta.enabled

    @property
    def produces_images(self) -> bool:
        return self.meta.produces_images

    @property
    def supported_content_types(self) -> list[str]:
        """工具产出结果支持的内容类型。默认仅 text。
        产出图片的工具覆写此属性返回 ["text", "image"]。
        """
        if self.produces_images:
            return ["text", "image"]
        return ["text"]

    @property
    def supported_platforms(self) -> list[str]:
        """工具支持的操作系统平台。默认 ["all"] 表示全平台支持。

        可能的值: "all" | "windows" | "macos" | "linux"
        """
        return self.meta.supported_platforms
