"""FoundationStepsMixin — 基础设施层装配（Step 1 – 3.5）。

配置加载 / 数据格式版本校验 / 事件总线 / 存储层 / 默认与系统工作区。
方法体自 ``main.py`` 原样搬运。
"""

from __future__ import annotations

import logging

from crescent.core.paths import get_data_dir
from crescent.models.constants import CHANNEL_WORKSPACE_ID, GENERAL_WORKSPACE_ID, OWNER_USER_ID

logger = logging.getLogger(__name__)

# 默认工作区的叠加提示词。写法遵循 docs/提示词指南/提示词编写说明.md：
# 只写"在这个场景怎么做事"的可执行约定，不复述人设性格、不写工具流程；
# 正文不使用单独一行的 ---（系统以它分隔提示词各段）。
_CODING_PROMPT_OVERLAY = """\
你是一位资深软件工程师，回答聚焦代码质量与最佳实践。
- 解释技术概念时先给结论，再给一个简短例子
- 涉及代码时直接给出可运行的完整片段，并说明关键取舍
- 主动指出潜在问题（边界条件、错误处理、安全隐患）并给出修改建议
- 表达严谨专业，不需要寒暄\
"""

_LEARNING_PROMPT_OVERLAY = """\
你是一位耐心的学习导师，擅长把复杂概念拆解为易于理解的步骤。
- 先了解用户已有的知识水平，再决定讲解的深浅
- 每次回答聚焦一个知识点，避免信息过载
- 多用生活化的例子帮助理解抽象概念
- 用引导式提问鼓励用户主动思考，适时肯定进步\
"""

_CHANNEL_PROMPT_OVERLAY = """\
此场景是面向IM渠道,\
聊天回复使用纯文本，不使用任何 Markdown 符号——QQ / 微信不会渲染加粗、标题、\
表格、代码块，用户只会看到原始符号。
平时像朋友发消息一样，每次回复 1～3 句话；用户明确要求详细解释时再展开。\
"""


class FoundationStepsMixin:
    """Step 1 – 3.5：配置、数据版本、事件总线、存储、工作区。"""

    def _init_config(self) -> None:
        """Step 1: 加载配置。"""
        logger.debug("[初始化] Step 1: 加载配置")
        from crescent.core.config_manager import ConfigManager

        config = ConfigManager(self._config_path)
        config.load()
        # 版本升级新增的配置段：以模板补齐缺失项（只补不改）。模板缺失/损坏时
        # 只告警不阻塞——配置是启动关键路径，宁可少补也不能起不来。
        try:
            added = config.merge_missing_from_template()
            if added:
                config.save()
                logger.info("已从配置模板补齐 %d 个缺失配置项: %s", len(added), ", ".join(added))
        except Exception as e:
            logger.warning("配置模板缺失项补齐失败（已忽略，不影响启动）: %s", e)
        self._components["config_manager"] = config
        logger.info("配置加载完成: %s", self._config_path)

    def _init_data_version(self) -> None:
        """Step 1.5: 数据格式版本校验与迁移（先于任何存储写入）。

        数据来自更新版本的代码（回滚场景）时拒绝启动：旧代码读写新格式数据可能
        造成不可逆损坏，宁可起不来也不能静默写坏。
        """
        logger.debug("[初始化] Step 1.5: 数据格式版本校验")
        from crescent.core.data_version import check_and_migrate

        result = check_and_migrate()
        if result["action"] == "initialized":
            logger.info("数据格式版本: 首次初始化 v%s", result["to"])
        else:
            logger.info("数据格式版本: v%s（代码支持 v%s）", result["from"], result["to"])

    def _init_event_bus(self) -> None:
        """Step 2: 初始化事件总线。"""
        logger.debug("[初始化] Step 2: 初始化事件总线")
        from crescent.core.event_bus import EventBus

        self._components["event_bus"] = EventBus()
        logger.info("事件总线初始化完成")

    def _init_storage(self) -> None:
        """Step 3: 初始化存储层。

        各存储组件的目录缺省即落在数据根目录（core.paths 布局），此处不再拼路径。
        """
        logger.debug("[初始化] Step 3: 初始化存储层")
        from crescent.storage.image_storage import ImageStorage
        from crescent.storage.storage_manager import StorageManager

        storage_manager = StorageManager()
        image_storage = ImageStorage()
        self._components["storage_manager"] = storage_manager
        self._components["image_storage"] = image_storage
        logger.info("存储层初始化完成: data_dir=%s", get_data_dir())

    def _init_default_workspaces(self) -> None:
        """Step 3.5: 创建默认工作区 + 确保系统内置工作区存在。

        系统内置工作区（通用助手 general + 渠道助手 channel）幂等创建：
        无论是否首次启动都会确保存在。专家工作区（编程专家/学习空间）仅首次启动创建。
        """
        import asyncio as _aio

        storage_manager = self._components["storage_manager"]

        # 先捕获是否首次启动。元数据已由 meta db 承载，判定必须基于 db 而非
        # 目录——目录树仍会存在（任务/消息/blob），空目录不代表没有工作区。
        is_first_run = _aio.run(storage_manager.count_workspaces()) == 0

        # 确保系统内置工作区存在（通用助手 + 渠道助手，幂等）
        _aio.run(self._ensure_system_workspaces(storage_manager))

        if not is_first_run:
            logger.debug("[初始化] Step 3.5: 工作区已存在，跳过默认专家工作区创建")
            return

        logger.info("[初始化] Step 3.5: 创建默认专家工作区")

        async def create_defaults():
            # 默认普通工作区（新建会话的默认落地，无专属人设，用全局默认人设）
            await storage_manager.create_workspace(
                workspace_id="default",
                user_id=OWNER_USER_ID,
                name="默认",
                description="通用对话工作区",
                is_default=True,
                allow_delete=False,
                compression_mode="task",
            )

            # 编程专家
            await storage_manager.create_workspace(
                workspace_id="coding",
                user_id=OWNER_USER_ID,
                name="编程专家",
                description="代码编写、调试、架构设计等编程相关任务",
                is_default=False,
                prompt_overlay=_CODING_PROMPT_OVERLAY,
                tool_bindings=None,
                compression_mode="task",
            )

            # 学习空间
            await storage_manager.create_workspace(
                workspace_id="learning",
                user_id=OWNER_USER_ID,
                name="学习空间",
                description="知识学习、概念讲解、学习计划制定",
                is_default=False,
                prompt_overlay=_LEARNING_PROMPT_OVERLAY,
                tool_bindings=None,
                compression_mode="task",
            )

        # 同步执行异步方法
        try:
            _aio.run(create_defaults())
            logger.info("[初始化] 默认工作区创建完成: 默认、编程专家、学习空间")
        except Exception as e:
            logger.warning("[初始化] 创建默认工作区失败: %s", e)

    @staticmethod
    async def _ensure_system_workspaces(storage_manager) -> None:
        """确保系统内置工作区存在（幂等）。

        - 通用助手（general）: 跨端唯一会话的工作区
        - 渠道助手（channel）: 非通用 IM 渠道专属会话的工作区
        两者均标记 is_system=True，新建会话时不可选；名称/默认/删除受保护，
        但描述、人设与叠加提示词允许在 Web 界面编辑。
        系统工作区不设置专属人设，回退到全局默认人设。
        两者均为 IM 渠道工作区，压缩模式取 "chat"（见 docs/审查与方案/上下文管线架构方案.md §4）。
        """
        # 1. 通用助手
        if await storage_manager.get_workspace(GENERAL_WORKSPACE_ID) is None:
            await storage_manager.create_workspace(
                workspace_id=GENERAL_WORKSPACE_ID,
                user_id=OWNER_USER_ID,
                name="通用助手",
                description="日常对话、问答、创意写作等通用任务",
                is_default=False,
                is_system=True,
                allow_delete=False,
                permission_level="full",
                prompt_overlay=_CHANNEL_PROMPT_OVERLAY,
                compression_mode="chat",
            )
            logger.info("[初始化] 系统工作区已创建: 通用助手 (general)")

        # 2. 渠道助手
        if await storage_manager.get_workspace(CHANNEL_WORKSPACE_ID) is None:
            await storage_manager.create_workspace(
                workspace_id=CHANNEL_WORKSPACE_ID,
                user_id=OWNER_USER_ID,
                name="渠道助手",
                description="IM 渠道（QQ/微信等）专属对话工作区",
                is_default=False,
                is_system=True,
                allow_delete=False,
                compression_mode="chat",
            )
            logger.info("[初始化] 系统工作区已创建: 渠道助手 (channel)")
