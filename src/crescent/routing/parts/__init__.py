"""SessionManager 拆分后的领域 Mixins（docs/审查与方案/未实现项重构方案.md E4）。

- presence.py       用户 Presence 更新（内存缓存 + 落盘策略）
- message_store.py  会话消息持久化与计数

模块级工具 _now_iso 定义于 session_manager.py，mixin 采用延迟 import。
"""

from crescent.routing.parts.message_store import MessageStoreMixin
from crescent.routing.parts.presence import PresenceMixin

__all__ = ["MessageStoreMixin", "PresenceMixin"]
