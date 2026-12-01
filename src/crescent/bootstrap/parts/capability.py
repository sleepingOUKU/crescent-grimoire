"""CapabilityStepsMixin — 能力层装配（Step 4 – 7）。

LLM 引擎与用量追踪 / 记忆与上下文 / 技能与工具 / 知识库 / ToolManager 组装 /
压缩器 / 插件。方法体自 ``main.py`` 原样搬运。

注意 ``skills`` 目录取的是**仓库根下的资产目录**（``PROJECT_ROOT / "skills"``），
与 ``core.paths.skills_dir()``（数据根下的用户技能目录）语义不同，勿混用。
"""

from __future__ import annotations

import logging
from typing import Any

from crescent.core.paths import PROJECT_ROOT

logger = logging.getLogger(__name__)


class CapabilityStepsMixin:
    """Step 4 – 7：LLM 引擎、能力层、知识库、工具与压缩器。"""

    def _init_llm_engine(self) -> None:
        """Step 4: 初始化 LLM 引擎 + 用量追踪器。"""
        logger.debug("[初始化] Step 4: 初始化 LLM 引擎")
        from crescent.core.llm_engine import LLMEngine
        from crescent.core.usage_tracker import UsageTracker

        usage_tracker = UsageTracker()
        self._components["usage_tracker"] = usage_tracker

        llm = LLMEngine(self._components["config_manager"], usage_tracker=usage_tracker)
        self._components["llm_engine"] = llm
        logger.info("LLM 引擎初始化完成（Provider 延迟到 start() 时加载）")

    def _init_capability_layer(self) -> None:
        """Step 5-7: 初始化能力层组件。"""
        logger.debug("[初始化] Step 5-7: 初始化能力层")
        from crescent.capability.context.context_manager import ContextManager
        from crescent.capability.context.memory_extractor import MemoryExtractor
        from crescent.capability.context.memory_store import MemoryStore
        from crescent.capability.skill.skill_index import SkillIndex
        from crescent.capability.skill.skill_manager import SkillManager
        from crescent.capability.skill.skill_matcher import SkillMatcher
        from crescent.capability.tool.tool_filter import ToolFilter
        from crescent.capability.tool.tool_registry import ToolRegistry
        from crescent.storage.blob_store import BlobStore

        memory_store = MemoryStore()
        # 只读扫描仓库技能资产；运行时创建/导入的技能写入数据根下的 skills/（SkillManager 默认）
        skill_manager = SkillManager([str(PROJECT_ROOT / "skills")], self._components["event_bus"])
        # 扫描技能目录（含用户目录），解析 YAML Front Matter，构建内存索引
        discovered_skills = skill_manager.discover()
        skill_index = SkillIndex()
        skill_index.build(discovered_skills)
        skill_matcher = SkillMatcher(skill_index)
        skill_manager.attach_matcher(skill_matcher)
        logger.info(
            "Skill system ready: %d skills indexed（用户技能目录: %s）",
            len(discovered_skills),
            skill_manager.user_skills_dir,
        )

        tool_registry = ToolRegistry()
        tool_filter = ToolFilter(tool_registry)
        # 创建 BlobStore（Phase 2: 工具结果 blob 化存储，工作区级）
        blob_store = BlobStore()

        knowledge_manager = self._init_knowledge_manager()

        # 共享同一份 CompressionConfig（读配置而非默认值）：
        # ContextManager._apply_dynamic_token_budget 按模型 context_window 改写预算时，
        # 上下文策略 / ToolManager blob 阈值也能同步生效，避免配置段失效（P0-3）
        compression_config = self._components["config_manager"].get_compression_config()
        tool_manager = self._build_tool_manager(
            tool_registry,
            tool_filter,
            blob_store,
            memory_store,
            skill_manager,
            knowledge_manager,
            compression_config,
        )
        supports_multimodal = self._components["config_manager"].supports_multimodal()
        context_manager = ContextManager(
            self._components["storage_manager"],
            memory_store,
            config_manager=self._components["config_manager"],
            skill_manager=skill_manager,
            tool_manager=tool_manager,
            image_storage=self._components["image_storage"],
            supports_multimodal=supports_multimodal,
            llm_engine=self._components["llm_engine"],
            config=compression_config,
        )
        context_pipeline, memory_maintainer = self._build_context_services(
            compression_config, blob_store, context_manager, memory_store
        )
        # 抽取侧也用同一套记忆配置 + 向量模型（新条目落库时顺带算 embedding）
        memory_cfg = dict(self._components["config_manager"].get("memory") or {})
        memory_cfg.setdefault("embedding_model", self._embedding_model_name())
        memory_extractor = MemoryExtractor(
            self._components["llm_engine"],
            self._components["storage_manager"],
            memory_store,
            self._components["event_bus"],
            # 传入 memory 配置段（必现池名额 / 抽取去抖与批量 / 向量模型等）
            config=memory_cfg,
        )
        memory_extractor.register()
        plugin_manager = self._init_plugin_manager()

        self._components.update(
            {
                "memory_store": memory_store,
                "memory_extractor": memory_extractor,
                "skill_manager": skill_manager,
                "tool_manager": tool_manager,
                "context_manager": context_manager,
                "context_pipeline": context_pipeline,
                "memory_maintainer": memory_maintainer,
                "plugin_manager": plugin_manager,
                "blob_store": blob_store,
                "compression_config": compression_config,
            }
        )
        logger.info("能力层初始化完成")

    def _embedding_model_name(self) -> str:
        """向量模型别名（``models.embedding.model``）；未配置返回空串（不向量化）。"""
        models = self._components["config_manager"].get("models") or {}
        embedding = models.get("embedding") if isinstance(models, dict) else None
        return str((embedding or {}).get("model", "") or "")

    def _init_knowledge_manager(self) -> Any:
        """知识库门面（BM25 + dense + rerank 检索）；禁用时不注入，Web 层返回 503。"""
        from crescent.capability.knowledge.knowledge_manager import KnowledgeManager
        from crescent.capability.knowledge.retriever import KnowledgeRetriever
        from crescent.capability.knowledge.router import KnowledgeRouter

        knowledge_cfg = self._components["config_manager"].get_knowledge_config()
        if not knowledge_cfg.get("enabled", True):
            logger.info("知识库模块已禁用（knowledge.enabled=false）")
            return None

        from crescent.storage.knowledge_store import KnowledgeStore

        # 单实例 store 注入 manager + retriever，避免双实例缓存错配
        # （目录缺省 = 数据根目录下的 knowledge/，见 core.paths）
        knowledge_store = KnowledgeStore()
        knowledge_manager = KnowledgeManager(
            self._components["llm_engine"],
            self._components["config_manager"],
            store=knowledge_store,
        )
        knowledge_retriever = KnowledgeRetriever(
            self._components["llm_engine"],
            self._components["config_manager"],
            knowledge_store,
        )
        knowledge_router = KnowledgeRouter(
            self._components["llm_engine"],
            self._components["config_manager"],
            knowledge_store,
        )
        knowledge_manager.attach_retriever(knowledge_retriever)
        knowledge_manager.attach_router(knowledge_router)
        self._components["knowledge_manager"] = knowledge_manager
        logger.info("知识库模块已启用（collection 真相来源 = data/knowledge/ 目录）")
        return knowledge_manager

    def _build_tool_manager(
        self,
        tool_registry: Any,
        tool_filter: Any,
        blob_store: Any,
        memory_store: Any,
        skill_manager: Any,
        knowledge_manager: Any,
        compression_config: Any,
    ) -> Any:
        """组装 ToolManager（注入共享依赖）并注册内置工具与入口点工具。"""
        from crescent.capability.tool.tool_manager import ToolManager

        tool_manager = ToolManager(
            tool_registry,
            tool_filter,
            self._components["event_bus"],
            storage_manager=self._components["storage_manager"],
            image_storage=self._components["image_storage"],
            extras={
                "config_manager": self._components["config_manager"],
                "skill_manager": skill_manager,
                # 与 SkillManager 实际扫描范围保持一致（只读资产目录 + 可写用户目录），
                # 避免工具层白名单与扫描目录脱节
                "skill_dirs": skill_manager.scan_dirs,
                "blob_store": blob_store,
                "memory_store": memory_store,
                "knowledge_manager": knowledge_manager,
                "compression_config": compression_config,
            },
        )
        # 注册内置工具到注册表（24 个工具）
        tool_manager.register_builtin_tools()
        tool_registry.discover_from_entry_points()
        return tool_manager

    def _build_context_services(
        self,
        compression_config: Any,
        blob_store: Any,
        context_manager: Any,
        memory_store: Any = None,
    ) -> tuple[Any, Any]:
        """构建上下文管线（组装+压缩统一入口）与记忆维护器。

        形态见 docs/审查与方案/上下文管线架构方案.md §3：
        策略注册表 + 统一入口，``agent_loop`` 只调 ``ContextPipeline.assemble()``。
        """
        from crescent.capability.memory.maintainer import MemoryMaintainer
        from crescent.capability.memory.ranking import MemoryPolicy
        from crescent.capability.context.pipeline import ContextPipeline
        from crescent.capability.context.registry import ContextRegistry
        from crescent.capability.context.strategies import register_strategies

        # 上下文策略注册表（模式名 → 策略）。每个任务走哪套策略由
        # task.metadata["compression_mode"]（创建工作区时快照，见 session_manager
        # ._resolve_compression_mode）决定，default_mode 只是兜底（docs/审查与方案/上下文管线架构方案.md §4）。
        # 参数按模式分节取：compression.task.* / compression.chat.*（未分节时
        # 两模式都回退到 compression.*，见 ConfigManager.get_compression_config）。
        # storage_manager：S0 会话游标折叠需读写 context_state.json（缺失则自动降级）
        context_registry = ContextRegistry()
        chat_compression_config = self._components[
            "config_manager"
        ].get_compression_config(mode="chat")
        registered_modes = register_strategies(
            context_registry,
            context_manager=context_manager,
            llm_engine=self._components["llm_engine"],
            config=compression_config,
            chat_config=chat_compression_config,
            storage_manager=self._components["storage_manager"],
        )
        context_pipeline = ContextPipeline(context_registry, default_mode="task")
        logger.debug("[初始化] 上下文策略已注册: %s", registered_modes)

        memory_maintainer = MemoryMaintainer(
            storage_manager=self._components["storage_manager"],
            llm_engine=self._components["llm_engine"],
            event_bus=self._components["event_bus"],
            config=compression_config,
            blob_store=blob_store,
            # 记忆口径（阈值 / 名额 / 半衰期）与向量模型：结算与合并都按同一套口径
            memory_policy=MemoryPolicy.from_config(compression_config),
            embedding_model=self._embedding_model_name(),
            memory_store=memory_store,
        )
        memory_maintainer.register()
        return context_pipeline, memory_maintainer

    def _init_plugin_manager(self) -> Any:
        """插件：内置目录 src/crescent/plugins/ + 用户目录 data/plugins/（支持运行时热加载）。"""
        from crescent.capability.extension.plugin_manager import PluginManager

        from crescent.core.paths import plugins_dir

        plugins_dir().mkdir(parents=True, exist_ok=True)
        plugin_manager = PluginManager()
        plugin_manager.discover()
        return plugin_manager
