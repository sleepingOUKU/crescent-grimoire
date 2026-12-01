"""微信长轮询监控循环。

持续调用 getUpdates 获取新消息，通过回调传递给 WeChatChannelListener。
支持 sync_buf 断点续传、errcode=-14 暂停、指数退避重连。

对应 openclaw-weixin/src/monitor/monitor.ts。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from crescent.channels.wechat.models import WeixinMessage
from crescent.channels.wechat.session_guard import SESSION_EXPIRED_ERRCODE, SessionGuard
from crescent.channels.wechat.state_persistence import StatePersistence
from crescent.channels.wechat.wechat_client import WeChatAPIClient

logger = logging.getLogger(__name__)

# 消息回调签名：async def callback(msg: WeixinMessage) -> None
MessageCallback = Callable[[WeixinMessage], Awaitable[None]]


class WeChatMonitor:
    """微信长轮询监控器。

    使用 asyncio.Task 在后台持续轮询 getUpdates API，
    通过注册的回调函数将新消息分发给 WeChatChannelListener。

    停止机制:
        _stop_event 置位后，下一次循环迭代时退出；
        若当前正 hold 在长轮询请求中，cancel Task 立即中断。
    """

    def __init__(
        self,
        api_client: WeChatAPIClient,
        state_persistence: StatePersistence,
        session_guard: SessionGuard,
        account_id: str,
        long_poll_timeout_ms: int = 35_000,
        max_consecutive_failures: int = 3,
        backoff_delay_ms: int = 30_000,
        retry_delay_ms: int = 2_000,
    ) -> None:
        self._api = api_client
        self._state = state_persistence
        self._guard = session_guard
        self._account_id = account_id
        self._long_poll_timeout_ms = long_poll_timeout_ms
        self._max_failures = max_consecutive_failures
        self._backoff_ms = backoff_delay_ms
        self._retry_ms = retry_delay_ms
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._on_message_callback: MessageCallback | None = None

    def on_message(self, callback: MessageCallback) -> None:
        """注册入站消息回调。"""
        self._on_message_callback = callback

    async def start(self) -> None:
        """启动长轮询循环（创建后台 asyncio.Task，非阻塞）。"""
        self._stop_event.clear()
        self._task = asyncio.create_task(
            self._poll_loop(),
            name=f"wechat-monitor-{self._account_id}",
        )
        logger.info("Monitor task started for account=%s", self._account_id)

    async def stop(self) -> None:
        """优雅停止长轮询循环。"""
        self._stop_event.set()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        logger.info("Monitor stopped for account=%s", self._account_id)

    async def _poll_loop(self) -> None:
        """核心长轮询循环。"""
        sync_buf = self._state.load_sync_buf(self._account_id) or ""
        if sync_buf:
            logger.info(
                "Resuming from sync_buf (%d bytes) for account=%s", len(sync_buf), self._account_id
            )
        else:
            logger.info("No previous sync_buf, starting fresh for account=%s", self._account_id)

        next_timeout_ms = self._long_poll_timeout_ms
        consecutive_failures = 0

        while not self._stop_event.is_set():
            if self._guard.is_paused(self._account_id):
                remaining_ms = self._guard.remaining_ms(self._account_id)
                # 会话守卫暂停是设计内行为（暂停原因已由 session_guard / 过期路径 ERROR 记录）
                logger.info(
                    "Session paused for account=%s, sleeping %d min",
                    self._account_id,
                    remaining_ms // 60_000,
                )
                await self._interruptible_sleep(remaining_ms / 1000.0)
                continue

            try:
                resp = await self._api.get_updates(
                    get_updates_buf=sync_buf,
                    timeout_ms=next_timeout_ms,
                )
                is_error, consecutive_failures, next_timeout_ms = await self._handle_response(
                    resp,
                    consecutive_failures,
                )
                if is_error:
                    # 错误响应不保存游标、不分发消息（对齐官方 monitor.ts 的 continue），
                    # 防止错误响应携带的 get_updates_buf 推进游标导致丢消息
                    continue
                # 更新 sync_buf
                if resp.get_updates_buf:
                    self._state.save_sync_buf(self._account_id, resp.get_updates_buf)
                    sync_buf = resp.get_updates_buf
                    logger.debug("Saved new sync_buf (%d bytes)", len(sync_buf))
                # 分发消息
                await self._dispatch_messages(resp.msgs or [])

            except asyncio.CancelledError:
                logger.info("Monitor poll loop cancelled for account=%s", self._account_id)
                return
            except Exception as e:
                if self._stop_event.is_set():
                    return
                consecutive_failures = await self._handle_poll_error(
                    e,
                    consecutive_failures,
                )

        logger.info("Monitor poll loop exited normally for account=%s", self._account_id)

    async def _handle_response(
        self, resp, failures: int
    ) -> tuple[bool, int, int]:
        """处理 API 响应，返回 (是否错误, 更新后 failures, next_timeout_ms)。"""
        next_timeout_ms = self._long_poll_timeout_ms
        if resp.longpolling_timeout_ms and resp.longpolling_timeout_ms > 0:
            next_timeout_ms = resp.longpolling_timeout_ms
            logger.debug("Updated poll timeout to %dms", next_timeout_ms)

        is_error = (resp.ret is not None and resp.ret != 0) or (
            resp.errcode is not None and resp.errcode != 0
        )
        if not is_error:
            return False, 0, next_timeout_ms  # 成功：重置失败计数

        failures = await self._handle_api_error(resp, failures, next_timeout_ms)
        return True, failures, next_timeout_ms

    async def _handle_api_error(self, resp, failures: int, next_timeout_ms: int) -> int:
        """处理 API 错误，返回更新后的失败计数。"""
        # 会话过期 → 暂停
        if resp.errcode == SESSION_EXPIRED_ERRCODE or resp.ret == SESSION_EXPIRED_ERRCODE:
            self._guard.pause(self._account_id)
            pause_ms = self._guard.remaining_ms(self._account_id)
            logger.error(
                "Session expired (errcode=%d), pausing %d min for account=%s",
                SESSION_EXPIRED_ERRCODE,
                pause_ms // 60_000,
                self._account_id,
            )
            await self._interruptible_sleep(pause_ms / 1000.0)
            return 0

        failures += 1
        # 单次轮询失败属可重试的瞬时异常 → WARNING（连续失败达上限另有 ERROR）
        logger.warning(
            "getUpdates failed: ret=%s errcode=%s errmsg=%s (%d/%d) for account=%s",
            resp.ret,
            resp.errcode,
            resp.errmsg,
            failures,
            self._max_failures,
            self._account_id,
        )
        if failures >= self._max_failures:
            logger.error(
                "%d consecutive failures, backing off %dms for account=%s",
                self._max_failures,
                self._backoff_ms,
                self._account_id,
            )
            await self._interruptible_sleep(self._backoff_ms / 1000.0)
            return 0
        await self._interruptible_sleep(self._retry_ms / 1000.0)
        return failures

    async def _dispatch_messages(self, msgs: list) -> None:
        """分发入站消息到回调。"""
        for msg in msgs:
            logger.info(
                "inbound message: from=%s types=%s",
                msg.from_user_id,
                ",".join(str(i.type) for i in (msg.item_list or [])) or "none",
            )
            if self._on_message_callback:
                try:
                    await self._on_message_callback(msg)
                except Exception as e:
                    logger.error("Message callback error: %s", e, exc_info=True)

    async def _handle_poll_error(self, error: Exception, failures: int) -> int:
        """处理轮询异常，返回更新后的失败计数。"""
        failures += 1
        # 单次轮询异常属可重试的瞬时异常 → WARNING（连续失败达上限另有 ERROR）
        logger.warning(
            "getUpdates error (%d/%d) for account=%s: %s",
            failures,
            self._max_failures,
            self._account_id,
            error,
            exc_info=True,
        )
        if failures >= self._max_failures:
            logger.error(
                "%d consecutive failures, backing off %dms", self._max_failures, self._backoff_ms
            )
            await self._interruptible_sleep(self._backoff_ms / 1000.0)
            return 0
        await self._interruptible_sleep(self._retry_ms / 1000.0)
        return failures

    async def _interruptible_sleep(self, seconds: float) -> None:
        """可中断的睡眠：在 stop_event 置位时立即返回。"""
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
            # wait() 返回 True 说明 event 已置位 → 停止
        except TimeoutError:
            pass  # 正常超时，继续循环
