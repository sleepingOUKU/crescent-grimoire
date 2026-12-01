"""ExecutionStepsMixin — 执行层装配（Step 8 – 10）+ ``StreamEventSink`` 协议。

任务注册表 / 审批与用户输入 / 任务队列 / delegation 唤醒器 / TaskAgent /
流式请求管理 / TaskQueue 执行器。方法体自 ``main.py`` 原样搬运。
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class StreamEventSink(Protocol):
    """流式事件接收端协议（由 Web 层 ``StreamRequestManager`` 实现）。

    队列执行器只依赖这 5 个方法，不直接依赖 Web 层具体类型，以维持分层
    （docs/设计文档/执行层.md）。实现方负责统一维护事件的序号、全文累积与
    草稿状态，避免执行器与 StreamRequestManager 各自编号造成重复或乱序
    （docs/设计文档/执行层.md）。
    """

    def get_request_id_for_task(self, task: Any) -> str: ...

    def is_waiting(self, request_id: str) -> bool: ...

    async def attach(self, request_id: str, task: Any) -> bool: ...

    async def publish(self, request_id: str, evt: dict[str, Any]) -> bool: ...

    async def finish(self, request_id: str) -> None: ...


class ExecutionStepsMixin:
    """Step 8 – 10：执行层组件与 TaskQueue 执行器。"""

    def _init_execution_layer(self) -> None:
        """Step 8-10: 初始化执行层组件。"""
        logger.debug("[初始化] Step 8-10: 初始化执行层")
        from crescent.execution.approval_manager import ApprovalManager
        from crescent.execution.customer_input_manager import CustomerInputManager
        from crescent.execution.task_agent import TaskAgent
        from crescent.execution.task_queue import TaskQueue
        from crescent.execution.task_registry import TaskRegistry

        task_registry = TaskRegistry()
        approval_manager = ApprovalManager(
            timeout=self._components["config_manager"].get("approval.timeout_seconds", 120),
        )
        customer_input_manager = CustomerInputManager(
            timeout=self._components["config_manager"].get("customer_input.timeout_seconds", 300),
        )
        task_queue = TaskQueue(
            self._components["storage_manager"],
            self._components["event_bus"],
            max_concurrent=self._components["config_manager"].get("task.max_concurrent", 3),
            max_waiting_per_session=self._components["config_manager"].get(
                "task.max_waiting_per_session", 3
            ),
        )
        # 原生 delegation：父任务等待子 Agent 终态后的唤醒器（设计大纲 §4.5.2）
        from crescent.execution.delegation_watcher import DelegationWatcher

        delegation_watcher = DelegationWatcher(
            self._components["event_bus"],
            task_queue,
            self._components["storage_manager"],
            # 子结果回填与工具结果同策略（超阈值 blob 化 + read_blob）
            blob_store=self._components["blob_store"],
            compression_config=self._components["compression_config"],
        )
        delegation_watcher.register()
        task_agent = TaskAgent(
            self._components["llm_engine"],
            self._components["context_manager"],
            self._components["context_pipeline"],
            self._components["tool_manager"],
            self._components["plugin_manager"],
            task_registry,
            self._components["storage_manager"],
            self._components["event_bus"],
            # P1-4: 循环上限 / 超时配置化（原 hardcode + 死配置）
            max_loop_iterations=self._components["config_manager"].get(
                "task.max_loop_iterations", 30
            ),
            loop_timeout_seconds=self._components["config_manager"].get(
                "task.loop_timeout_seconds", 300
            ),
            loop_step_timeout_seconds=self._components["config_manager"].get(
                "task.loop_step_timeout_seconds", 300
            ),
            task_queue=task_queue,
            delegation_watcher=delegation_watcher,
        )

        # StreamRequestManager（Web SSE 流式请求管理）
        # 必须先于 set_executor 构造：队列执行器需要拿到它作为流式事件接收端，
        # 以便 delegation 恢复执行把事件接回原 request（§10.3）
        from crescent.web.stream_manager import StreamRequestManager

        stream_manager = StreamRequestManager(
            storage_manager=self._components["storage_manager"],
            task_agent=task_agent,
        )

        task_queue.set_executor(
            self._build_task_executor(task_agent, task_queue, event_sink=stream_manager)
        )

        self._components.update(
            {
                "task_registry": task_registry,
                "task_queue": task_queue,
                "task_agent": task_agent,
                "approval_manager": approval_manager,
                "customer_input_manager": customer_input_manager,
                "stream_manager": stream_manager,
                "delegation_watcher": delegation_watcher,
            }
        )
        logger.info(
            "执行层初始化完成: max_concurrent=%s",
            self._components["config_manager"].get("task.max_concurrent", 3),
        )

    def _build_task_executor(
        self,
        task_agent: Any,
        task_queue: Any,
        event_sink: StreamEventSink | None = None,
    ) -> Any:
        """构造 TaskQueue 执行器。

        统一走流式执行（``execute_stream``）。默认只消费终态事件产出
        ``ProcessResult``，即渠道任务的「后台执行」语义。

        若该任务关联着一个处于 delegation 等待态的 Web 流式 request，则先把
        request 接回来（``attach``，等待态 → streaming），再把恢复阶段（父任务
        汇总 loop）的每个事件交给 ``event_sink`` 发布，使前端同一个气泡继续收到
        流式 token，直到最终终态才收尾（docs/设计文档/执行层.md）。
        """
        from crescent.models.process import ProcessResult

        async def _executor(entry: Any) -> Any:
            # 底层统一走流式执行（execute_stream），非流式入口仅消费最终结果事件
            cancel_event = task_queue.get_cancel_event(entry.task_id)
            resume_event = task_queue.get_resume_event(entry.task_id)
            result = ProcessResult(
                type="task_result",
                content="",
                task_id=entry.task_id,
            )

            # 恢复流接续：仅当存在关联 request 且它正处于等待态时接管；
            # 渠道任务或 request 已终结/被取消时保持原后台执行模式
            request_id = ""
            attached = False
            if event_sink is not None:
                request_id = event_sink.get_request_id_for_task(entry.task)
                if request_id and event_sink.is_waiting(request_id):
                    attached = await event_sink.attach(request_id, entry.task)
                    if not attached:
                        logger.debug(
                            "恢复流接续失败（request 已终结或不存在），按后台任务执行: "
                            "request_id=%s, task_id=%s",
                            request_id,
                            entry.task_id,
                        )

            try:
                async for evt in task_agent.execute_stream(
                    entry.task,
                    cancel_event=cancel_event,
                    resume_event=resume_event,
                ):
                    evt_type = evt.get("type")
                    # 转发必须在终态判定之前：done/cancelled/error 事件本身也要送达前端
                    if attached:
                        attached = await event_sink.publish(request_id, evt)
                    if evt_type == "done":
                        result = ProcessResult(
                            type="task_result",
                            content=evt.get("content", ""),
                            task_id=entry.task_id,
                        )
                    elif evt_type == "cancelled":
                        result = ProcessResult(
                            type="task_cancelled",
                            content="任务已被取消",
                            task_id=entry.task_id,
                        )
                    elif evt_type == "error":
                        result = ProcessResult(
                            type="task_error",
                            content=evt.get("message", "任务执行失败"),
                            task_id=entry.task_id,
                        )
            finally:
                # 多轮 delegation：恢复阶段又派生了新一批子任务时会重新进入等待态，
                # 此时不能收尾，否则会切断下一轮的恢复流（§10.3）
                if attached and not event_sink.is_waiting(request_id):
                    await event_sink.finish(request_id)

            return result

        return _executor
