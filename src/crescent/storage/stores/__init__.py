"""领域 Store Mixins — StorageManager 拆分后的领域实现。

设计（docs/审查与方案/未实现项重构方案.md E1）：
- 每个领域一个独立 Mixin 类，只依赖 ``self._state`` / ``self._append`` /
  ``self._base_dir`` / ``self._path_lock_registry``（由 StorageManager.__init__ 初始化）。
- ``StorageManager`` 通过多继承组合各 Mixin，保留全部对外方法签名（外部零改动）。
- 目的：职责清晰、消除跨领域重复扫描、为 F 轮公开访问器提供宿主。

领域划分：
- base.py      共享基础设施（路径解析、路径锁）
- common.py    通用状态 / Presence / 渠道消息 / 归档清理 / 存储统计
- memory.py    记忆索引 / 游标 / 压缩
- workspace.py 工作区 CRUD + 级联删除
- session.py   会话 / pinned / 消息 / 流式草稿
- task.py      任务 / 子任务 / 事件 / loop
- schedule.py  定时任务
- schedule_run.py 定时任务执行记录（JSONL）
- queue.py     队列事件
"""

from crescent.storage.stores.base import StoreBaseMixin
from crescent.storage.stores.common import GenericMixin
from crescent.storage.stores.memory import MemoryMixin
from crescent.storage.stores.queue import QueueMixin
from crescent.storage.stores.schedule import ScheduleMixin
from crescent.storage.stores.schedule_run import ScheduleRunMixin
from crescent.storage.stores.session import SessionMixin
from crescent.storage.stores.task import TaskMixin
from crescent.storage.stores.workspace import WorkspaceMixin

__all__ = [
    "StoreBaseMixin",
    "GenericMixin",
    "MemoryMixin",
    "WorkspaceMixin",
    "SessionMixin",
    "TaskMixin",
    "ScheduleMixin",
    "ScheduleRunMixin",
    "QueueMixin",
]
