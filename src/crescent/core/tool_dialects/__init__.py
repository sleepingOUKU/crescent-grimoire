"""工具协议方言层（ToolDialect）— 上下文组装中「工具协议」抽象的统一实现入口。

定位：
    - ToolDialect 是「工具调用协议序列化/反解」的抽象方法族；
    - TextDialect（[[TOOL]] 哨兵）是通用格式的默认实现，未配置的模型一律走它；
    - 特化方言（如 DSML）是模型族定制实现，由 config/tool_dialects.json 按
      精确模型名 / 模型族前缀路由；
    - DialectRegistry.resolve 是唯一决议入口：命中配置走定制，未命中走通用。

对外入口：
    from crescent.core.tool_dialects import DialectRegistry

    registry = DialectRegistry.get()
    dialect = registry.resolve(model_name)      # 生成侧决议（无配置即通用格式）
    chain = registry.fallback_chain()           # 解析侧兜底链
"""

from crescent.core.tool_dialects.base import ToolDialect
from crescent.core.tool_dialects.native import NativeDialect
from crescent.core.tool_dialects.registry import DialectRegistry
from crescent.core.tool_dialects.text import TextDialect
from crescent.core.tool_dialects.xml import XMLDialect

__all__ = [
    "ToolDialect",
    "DialectRegistry",
    "TextDialect",
    "XMLDialect",
    "NativeDialect",
]
