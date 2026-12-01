"""流水号生成器。

格式: yyyyMMddHHmmssSSSS + 4位随机数（共 22 位）
- 时间戳部分: 18 位（精确到毫秒）
- 随机数部分: 4 位（0000-9999）
"""

from __future__ import annotations

import random
from datetime import datetime


class IDGenerator:
    """流水号生成器。

    生成规则: yyyyMMddHHmmssSSSS + 4位随机数
    示例: 2026070514302512345678

    线程安全说明: 单进程内 random.randint 是线程安全的（CPython GIL），
    但不保证全局唯一；如需高并发场景下的唯一性，可结合进程 ID 或机器编号。
    """

    _PREFIX: str = ""

    @staticmethod
    def generate(prefix: str = "") -> str:
        """生成一个流水号。

        Args:
            prefix: 可选前缀，如 "task-"、"session-" 等。

        Returns:
            22 位流水号字符串（不含前缀）。
        """
        now = datetime.now()
        # yyyyMMddHHmmss + 4位毫秒（microsecond // 100 → 0-9999）
        timestamp = now.strftime("%Y%m%d%H%M%S")
        millis = f"{now.microsecond // 100:04d}"
        random_part = f"{random.randint(0, 9999):04d}"
        return f"{prefix}{timestamp}{millis}{random_part}"


# 模块级快捷函数
def generate_id(prefix: str = "") -> str:
    """生成流水号（快捷函数）。

    Args:
        prefix: 可选前缀。

    Returns:
        流水号字符串。
    """
    return IDGenerator.generate(prefix)
