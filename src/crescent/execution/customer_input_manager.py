"""CustomerInputManager — customer_input 工具的用户输入等待管理器。

对 customer_input 工具调用，暂停执行并等待 Web 前端用户作答。
仅 Web 渠道可用（渠道门控由工具与上下文组装层负责），IM 渠道不暴露该工具。

调用链路:
    CustomerInputTool.execute()
    → CustomerInputManager.create_request(question, options, task_id, session_id)
    → 发布 CUSTOMER_INPUT_NEEDED 事件 → WebSocket 推送前端交互卡片
    → asyncio.Event 等待用户作答
    → 作答 → 返回用户输入继续执行 / 超时 → 返回错误由 LLM 决策
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime

from crescent.utils.id_generator import generate_id

logger = logging.getLogger(__name__)

# 默认等待用户输入超时时间（秒）
_DEFAULT_TIMEOUT = 300

# 超时后保留「迟到可作答」窗口（秒）——超过该时长仍未处理的僵尸请求将被清理
_TIMEOUT_GRACE_SECONDS = 10 * 60


@dataclass
class CustomerInputRequest:
    """用户输入请求。"""

    request_id: str = ""
    question: str = ""
    options: list[str] = field(default_factory=list)
    task_id: str = ""
    session_id: str = ""
    created_at: str = ""
    status: str = "pending"  # pending / answered / timeout
    answer: str = ""
    timed_out_at: str = ""  # 超时时间（TTL 清理依据）
    event: asyncio.Event = field(default_factory=asyncio.Event)

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "question": self.question,
            "options": self.options,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "created_at": self.created_at,
            "status": self.status,
            "answer": self.answer,
        }


class CustomerInputManager:
    """用户输入等待管理器。

    管理 pending 输入请求，支持作答唤醒、超时兜底与迟到作答。
    """

    def __init__(self, timeout: int = _DEFAULT_TIMEOUT) -> None:
        self._pending: dict[str, CustomerInputRequest] = {}
        self._timeout = timeout

    @property
    def timeout(self) -> int:
        return self._timeout

    def create_request(
        self,
        question: str,
        options: list[str],
        task_id: str,
        session_id: str = "",
    ) -> str:
        """创建输入请求并返回 request_id（不等待）。

        调用方应先发布带 request_id 的 CUSTOMER_INPUT_NEEDED 事件，
        再调用 wait(request_id) 等待用户作答。
        """
        request_id = generate_id()
        # 创建新请求时顺带清理过期僵尸请求
        self._cleanup_expired()
        req = CustomerInputRequest(
            request_id=request_id,
            question=question,
            options=list(options or []),
            task_id=task_id,
            session_id=session_id,
            created_at=datetime.now().isoformat(),
        )
        self._pending[request_id] = req

        logger.info(
            "用户输入请求已创建: id=%s, task=%s, session=%s",
            request_id,
            task_id,
            session_id,
        )
        return request_id

    async def wait(self, request_id: str) -> tuple[bool, str]:
        """等待用户作答（带超时）。

        Returns:
            (answered, answer_or_message) — 是否已作答 + 用户回答或超时说明。
        """
        req = self._pending.get(request_id)
        if req is None:
            return False, "输入请求不存在或已过期"

        try:
            await asyncio.wait_for(req.event.wait(), timeout=self._timeout)
        except TimeoutError:
            req.status = "timeout"
            req.timed_out_at = datetime.now().isoformat()
            req.event.set()  # 唤醒可能存在的迟到作答
            logger.warning("用户输入请求超时: id=%s, task=%s", request_id, req.task_id)
            # 不立即清理 _pending，允许迟到作答（超过宽限期后由 cleanup 清理）
            return False, f"等待用户输入超时（{self._timeout}秒无响应）"

        # 清理 pending
        self._pending.pop(request_id, None)

        if req.status == "answered":
            return True, req.answer
        return False, "等待用户输入超时"

    def respond(self, request_id: str, answer: str) -> bool:
        """提交用户回答，唤醒等待中的工具执行。"""
        req = self._pending.get(request_id)
        if req is None:
            logger.warning("用户输入请求不存在: %s", request_id)
            return False

        if req.status in ("pending", "timeout"):
            old_status = req.status
            req.status = "answered"
            req.answer = answer
            req.event.set()
            self._pending.pop(request_id, None)
            logger.info(
                "用户输入已提交: id=%s, task=%s (原状态=%s)",
                request_id,
                req.task_id,
                old_status,
            )
        else:
            logger.warning("用户输入请求已处理: %s, status=%s", request_id, req.status)
            return False
        return True

    def get_pending(self) -> list[CustomerInputRequest]:
        """获取所有待回答请求（先清理超时超过宽限期的僵尸条目）。"""
        self._cleanup_expired()
        return list(self._pending.values())

    def _cleanup_expired(self) -> None:
        """清理超时超过宽限期仍未作答的僵尸请求（保留「迟到可作答」语义）。"""
        now = datetime.now()
        for req_id in list(self._pending):
            req = self._pending[req_id]
            if req.status != "timeout" or not req.timed_out_at:
                continue
            try:
                t = datetime.fromisoformat(req.timed_out_at)
                expired = (now - t).total_seconds() > _TIMEOUT_GRACE_SECONDS
            except (ValueError, TypeError):
                expired = True
            if expired:
                self._pending.pop(req_id, None)
                # 纯家务：超时本身已在上游 warning 过，这里只是把过期项清出内存 → debug
                logger.debug(
                    "清理过期用户输入请求: id=%s, task=%s (超时超过宽限期)",
                    req_id,
                    req.task_id,
                )
