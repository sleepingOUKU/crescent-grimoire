"""会话暂停/冷却管理器。

当微信服务端返回 errcode=-14（会话过期）时，暂停该账号的所有 API 请求 1 小时。
对应 openclaw-weixin/src/api/session-guard.ts。
"""

from __future__ import annotations

import logging
import time

logger = logging.getLogger(__name__)

SESSION_PAUSE_DURATION_MS = 60 * 60 * 1000  # 1 小时
SESSION_EXPIRED_ERRCODE = -14


class SessionGuard:
    """会话冷却管理器。

    errcode=-14 表示 bot_token 已失效，需要用户重新扫码登录。
    暂停期间 Monitor 循环保持存活但跳过 API 调用，等待 1 小时后自动恢复。
    """

    def __init__(self) -> None:
        self._pause_until: dict[str, float] = {}  # account_id → 暂停截止时间戳(ms)

    def pause(self, account_id: str) -> None:
        """暂停指定账号，持续 SESSION_PAUSE_DURATION_MS 毫秒。"""
        until = time.time() * 1000 + SESSION_PAUSE_DURATION_MS
        self._pause_until[account_id] = until
        logger.info(
            "Session paused: account=%s until=%s (%.0f min)",
            account_id,
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(until / 1000)),
            SESSION_PAUSE_DURATION_MS / 60_000,
        )

    def is_paused(self, account_id: str) -> bool:
        """检查账号是否处于暂停状态。"""
        until = self._pause_until.get(account_id)
        if until is None:
            return False
        if time.time() * 1000 >= until:
            del self._pause_until[account_id]
            logger.info("Session pause expired: account=%s", account_id)
            return False
        return True

    def remaining_ms(self, account_id: str) -> int:
        """获取暂停剩余毫秒数（未暂停时返回 0）。"""
        until = self._pause_until.get(account_id)
        if until is None:
            return 0
        remaining = until - time.time() * 1000
        if remaining <= 0:
            del self._pause_until[account_id]
            return 0
        return int(remaining)

    def assert_active(self, account_id: str) -> None:
        """断言账号处于活跃状态，暂停中则抛出 RuntimeError。"""
        if self.is_paused(account_id):
            remaining_min = (self.remaining_ms(account_id) + 59_999) // 60_000
            raise RuntimeError(
                f"Session paused for account={account_id}, "
                f"{remaining_min} min remaining (errcode {SESSION_EXPIRED_ERRCODE})"
            )

    def resume(self, account_id: str) -> None:
        """手动恢复暂停的账号（QR 重新登录成功后调用）。"""
        if account_id in self._pause_until:
            del self._pause_until[account_id]
            logger.info("Session manually resumed: account=%s", account_id)
