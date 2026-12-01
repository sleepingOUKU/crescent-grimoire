"""ApprovalManager — 工具调用审批管理器。

对 requires_confirmation=True 的危险工具，暂停执行并等待用户审批。
支持单次批准、永久批准、拒绝、超时自动拒绝。

调用链路:
    ToolManager.execute(tool_name)
    → tool.requires_confirmation?
    → ApprovalManager.request(tool_name, params, task_id)
    → 发布 APPROVAL_NEEDED 事件 → WebSocket 推送前端
    → asyncio.Event 等待用户操作
    → 批准 → 继续执行 / 拒绝 → 返回错误
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime

from crescent.utils.id_generator import generate_id

logger = logging.getLogger(__name__)

# 默认审批超时时间（秒）
_DEFAULT_TIMEOUT = 120

# P2-3: 超时后保留「迟到可操作」窗口（秒）——超过该时长仍未处理的僵尸请求将被清理
_TIMEOUT_GRACE_SECONDS = 10 * 60


@dataclass
class ApprovalRequest:
    """审批请求。"""

    request_id: str = ""
    tool_name: str = ""
    tool_params: dict = field(default_factory=dict)
    task_id: str = ""
    created_at: str = ""
    status: str = "pending"  # pending / approved / rejected / timeout
    timed_out_at: str = ""  # P2-3: 超时时间（TTL 清理依据）
    event: asyncio.Event = field(default_factory=asyncio.Event)

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "tool_name": self.tool_name,
            "tool_params": self.tool_params,
            "task_id": self.task_id,
            "created_at": self.created_at,
            "status": self.status,
        }


class ApprovalManager:
    """工具调用审批管理器。

    管理 pending 审批请求 + 永久批准白名单。
    """

    def __init__(self, timeout: int = _DEFAULT_TIMEOUT) -> None:
        self._pending: dict[str, ApprovalRequest] = {}
        self._permanently_approved: set[str] = set()
        self._timeout = timeout

    @property
    def timeout(self) -> int:
        return self._timeout

    def is_permanently_approved(self, tool_name: str) -> bool:
        """检查工具是否已被永久批准。"""
        return tool_name in self._permanently_approved

    def permanently_approve(self, tool_name: str) -> None:
        """永久批准某个工具，后续不再拦截。"""
        self._permanently_approved.add(tool_name)
        logger.info("工具 %s 已被永久批准", tool_name)

    def revoke_permanent(self, tool_name: str) -> None:
        """撤销永久批准。"""
        self._permanently_approved.discard(tool_name)
        logger.info("工具 %s 的永久批准已撤销", tool_name)

    def create_request(
        self,
        tool_name: str,
        tool_params: dict,
        task_id: str,
    ) -> str:
        """创建审批请求并返回 request_id（不等待）。

        调用方应先发布带 request_id 的 APPROVAL_NEEDED 事件，
        再调用 wait(request_id) 等待用户操作（修复 bug 1.12：
        此前 request_id 在内部生成，事件 payload 无法携带）。
        """
        request_id = generate_id()
        # P2-3: 创建新请求时顺带清理过期僵尸请求
        self._cleanup_expired()
        req = ApprovalRequest(
            request_id=request_id,
            tool_name=tool_name,
            tool_params=tool_params,
            task_id=task_id,
            created_at=datetime.now().isoformat(),
        )
        self._pending[request_id] = req

        logger.info(
            "审批请求已创建: id=%s, tool=%s, task=%s",
            request_id,
            tool_name,
            task_id,
        )
        return request_id

    async def wait(self, request_id: str) -> tuple[bool, str]:
        """等待审批请求被处理（带超时）。

        Returns:
            (approved, message) — 是否批准 + 说明信息。
        """
        req = self._pending.get(request_id)
        if req is None:
            return False, "审批请求不存在或已过期"

        # 等待用户操作（带超时）
        try:
            await asyncio.wait_for(req.event.wait(), timeout=self._timeout)
        except TimeoutError:
            req.status = "timeout"
            req.timed_out_at = datetime.now().isoformat()  # P2-3: 记录超时时间供 TTL 清理
            req.event.set()  # 唤醒可能存在的迟到 approve/reject
            logger.warning("审批请求超时: id=%s, tool=%s", request_id, req.tool_name)
            # 不立即清理 _pending，允许迟到用户操作（超过宽限期后由 cleanup 清理）
            return False, f"审批超时（{self._timeout}秒无响应）"

        # 清理 pending
        self._pending.pop(request_id, None)

        if req.status == "approved":
            return True, "用户已批准"
        elif req.status == "approved_always":
            self.permanently_approve(req.tool_name)
            return True, "用户已永久批准"
        else:
            return False, "用户已拒绝"

    async def request(
        self,
        tool_name: str,
        tool_params: dict,
        task_id: str,
    ) -> tuple[bool, str]:
        """创建审批请求并等待用户操作（旧签名，保持兼容）。

        新链路推荐 create_request + wait 组合，以便在等待前发布带 request_id 的事件。

        Returns:
            (approved, message) — 是否批准 + 说明信息。
        """
        # 永久批准 → 直接放行
        if self.is_permanently_approved(tool_name):
            logger.debug("工具 %s 已永久批准，跳过审批", tool_name)
            return True, "permanently approved"

        request_id = self.create_request(tool_name, tool_params, task_id)
        return await self.wait(request_id)

    def approve(self, request_id: str, permanent: bool = False) -> bool:
        """批准审批请求。"""
        req = self._pending.get(request_id)
        if req is None:
            logger.warning("审批请求不存在: %s", request_id)
            return False

        if req.status == "pending":
            req.status = "approved_always" if permanent else "approved"
            req.event.set()
            self._pending.pop(request_id, None)
            logger.info(
                "审批已批准: id=%s, tool=%s, permanent=%s", request_id, req.tool_name, permanent
            )
        elif req.status == "timeout":
            # 迟到的批准：更新状态并唤醒等待者
            req.status = "approved_always" if permanent else "approved"
            req.event.set()
            self._pending.pop(request_id, None)
            logger.info("审批迟到批准: id=%s, tool=%s (原状态=timeout)", request_id, req.tool_name)
        else:
            logger.warning("审批请求已处理: %s, status=%s", request_id, req.status)
            return False
        return True

    def reject(self, request_id: str) -> bool:
        """拒绝审批请求。"""
        req = self._pending.get(request_id)
        if req is None:
            logger.warning("审批请求不存在: %s", request_id)
            return False

        if req.status in ("pending", "timeout"):
            old_status = req.status
            req.status = "rejected"
            req.event.set()
            self._pending.pop(request_id, None)
            logger.info(
                "审批已拒绝: id=%s, tool=%s (原状态=%s)", request_id, req.tool_name, old_status
            )
        else:
            logger.warning("审批请求已处理: %s, status=%s", request_id, req.status)
            return False
        return True

    def get_pending(self) -> list[ApprovalRequest]:
        """获取所有待审批请求（P2-3: 先清理超时超过宽限期的僵尸条目）。"""
        self._cleanup_expired()
        return list(self._pending.values())

    def _cleanup_expired(self) -> None:
        """清理超时超过宽限期仍未处理的僵尸审批请求（保留「迟到可操作」语义）。"""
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
                    "清理过期审批请求: id=%s, tool=%s (超时超过宽限期)",
                    req_id,
                    req.tool_name,
                )

    def get_permanently_approved(self) -> list[str]:
        """获取所有永久批准的工具列表。"""
        return list(self._permanently_approved)
