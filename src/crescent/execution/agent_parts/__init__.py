"""TaskAgent 拆分后的领域 Mixins（docs/审查与方案/未实现项重构方案.md E2）。

- response_parser.py   LLM 响应解析 / 工具调用执行 / 调试日志
- loop_guard.py        循环终止 / 卡死 / 过度使用启发式
- sub_task_executor.py 子任务派发 / 批量执行 / 反馈格式化
- result_persister.py  循环结果 / pinned / 会话写回 / 完成-取消-失败 IO
"""

from crescent.execution.agent_parts.loop_guard import LoopGuardMixin
from crescent.execution.agent_parts.response_parser import ResponseParserMixin
from crescent.execution.agent_parts.result_persister import ResultPersisterMixin
from crescent.execution.agent_parts.sub_task_executor import SubTaskExecutorMixin

__all__ = [
    "LoopGuardMixin",
    "ResponseParserMixin",
    "ResultPersisterMixin",
    "SubTaskExecutorMixin",
]
