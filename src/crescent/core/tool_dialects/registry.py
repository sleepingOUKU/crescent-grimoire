"""DialectRegistry — 工具协议方言注册表与模型族路由。

职责：
1. 注册内置方言（text / xml），预留特化方言注册入口（如 dsml，P1 不实现）
2. 读取 config/tool_dialects.json，按「精确模型名 > 模型族前缀 > 默认」
   三级决议出生成侧方言
3. 提供解析侧兜底链（按配置顺序依次尝试各方言的 parse）

配置结构（config/tool_dialects.json）：
    {
        "default_dialect": "native",
        "fallback_chain": ["text", "xml"],
        "rules": [
            {"models": ["deepseek-v4"], "dialect": "native"},
            {"prefixes": ["deepseek-"], "dialect": "native"}
        ]
    }
rules 按序匹配、首中即止；models 为精确匹配，prefixes 为前缀匹配。

**默认方言为 native**（2026-11-03 定案，此前为 text）：未命中任何规则、或
`model_name` 为 None 时一律走 native——工具调用由 provider 的 `tools` 通道
承载，不走文本哨兵。`fallback_chain`（text → xml）只服务**解析侧**：存量
会话历史回放、旧版 XML/哨兵输出的兼容识别。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from crescent.core.tool_dialects.base import ToolDialect

logger = logging.getLogger(__name__)

# config/tool_dialects.json：项目根目录下的 config/
# registry.py 在 src/crescent/core/tool_dialects/ 下，需要 5 层 parent 到项目根
_CONFIG_PATH = (
    Path(__file__).resolve().parent.parent.parent.parent.parent
    / "config"
    / "tool_dialects.json"
)

_DEFAULT_CONFIG: dict = {
    "default_dialect": "native",
    "fallback_chain": ["text", "xml"],
    "rules": [],
}


class DialectRegistry:
    """方言注册表（进程内单例，经 get() 获取）。"""

    _instance: DialectRegistry | None = None

    def __init__(self, config_path: Path | str | None = None):
        self._dialects: dict[str, ToolDialect] = {}
        self._config: dict = {}
        self._warned_missing: set[str] = set()  # 未注册方言只告警一次
        self._register_builtins()
        self._load_config(Path(config_path) if config_path else _CONFIG_PATH)

    @classmethod
    def get(cls) -> DialectRegistry:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def reset(cls) -> None:
        """测试用：清空单例。"""
        cls._instance = None

    # ── 注册 ────────────────────────────────────────────────

    def _register_builtins(self) -> None:
        from crescent.core.tool_dialects.native import NativeDialect
        from crescent.core.tool_dialects.text import TextDialect
        from crescent.core.tool_dialects.xml import XMLDialect

        for dialect_cls in (TextDialect, XMLDialect, NativeDialect):
            self.register(dialect_cls())

    def register(self, dialect: ToolDialect) -> None:
        """注册方言实例；特化方言（如 DSML）实现后在此接入。"""
        self._dialects[dialect.name] = dialect
        logger.debug("注册工具方言: %s", dialect.name)

    # ── 配置 ────────────────────────────────────────────────

    def _load_config(self, path: Path) -> None:
        try:
            if path.exists():
                with open(path, encoding="utf-8") as f:
                    self._config = json.load(f)
                logger.info("已加载工具方言配置: %s", path)
            else:
                self._config = {}
                logger.warning("工具方言配置不存在: %s，使用内置默认", path)
        except (json.JSONDecodeError, OSError) as e:
            self._config = {}
            logger.error("工具方言配置加载失败(%s): %s，使用内置默认", path, e)
        # 缺省项兜底
        for key, val in _DEFAULT_CONFIG.items():
            self._config.setdefault(key, val)

    # ── 查询 ────────────────────────────────────────────────

    def get_dialect(self, name: str) -> ToolDialect:
        """按名称取方言；未注册时回退默认方言并告警。"""
        dialect = self._dialects.get(name)
        if dialect is None:
            default = self._config["default_dialect"]
            if name not in self._warned_missing:
                self._warned_missing.add(name)
                logger.warning(
                    "方言 %r 未注册（可能为预留特化方言未实现），回退默认方言 %r",
                    name,
                    default,
                )
            dialect = self._dialects.get(default) or self._dialects["text"]
        return dialect

    def resolve(self, model_name: str | None) -> ToolDialect:
        """生成侧决议：精确模型名 > 模型族前缀 > 默认方言。"""
        if model_name:
            normalized = model_name.strip().lower()
            for rule in self._config.get("rules", []):
                models = [m.lower() for m in rule.get("models", [])]
                if normalized in models:
                    return self.get_dialect(rule.get("dialect", ""))
                for prefix in rule.get("prefixes", []):
                    if prefix and normalized.startswith(prefix.lower()):
                        return self.get_dialect(rule.get("dialect", ""))
        return self.get_dialect(self._config["default_dialect"])

    def fallback_chain(self) -> list[ToolDialect]:
        """解析侧兜底链：按配置顺序返回各方言实例（去重，末尾保底 text+xml）。"""
        seen: set[str] = set()
        chain: list[ToolDialect] = []
        names = list(self._config.get("fallback_chain", []))
        # 保底：确保 text 与 xml 始终在链中（存量历史回放兼容）
        for tail in ("text", "xml"):
            if tail not in names:
                names.append(tail)
        for name in names:
            if name in seen:
                continue
            seen.add(name)
            dialect = self._dialects.get(name)
            if dialect is None:
                logger.debug("兜底链中的方言 %r 未注册，跳过", name)
                continue
            chain.append(dialect)
        return chain
