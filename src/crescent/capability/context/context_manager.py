"""ContextManager — 上下文组装管理器。

负责将 StableContext（稳定）+ 动态部分（循环历史、最新消息）组装为
AssembledContext，供 LLM 调用。每轮 AgentLoop 迭代调用一次 build()。

设计文档: docs/设计文档/能力层_上下文与记忆.md §1
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from crescent.capability.context.parts import (
    MemoryFormatterMixin,
    PersonaResolverMixin,
    ToolAssemblerMixin,
)
from crescent.capability.context.token_utils import estimate_tokens, truncate_text
from crescent.capability.memory.ranking import is_expired
from crescent.capability.tool.result_formatter import format_params_smart, summarize_call_line
from crescent.models.context import (
    AssembledContext,
    ChatMessage,
    CompressionConfig,
    ContextPlan,
    ContextUnit,
    FoldRecord,
    ImageRef,
    StableContext,
)
from crescent.models.memory import memory_is_active
from crescent.models.message import TRIGGER_TYPE_BY_MESSAGE_TYPE
from crescent.models.task import AgentLoop, Task, agent_loop_to_dict, loop_executes

if TYPE_CHECKING:
    from crescent.capability.context.memory_store import MemoryStore
    from crescent.capability.skill.skill_manager import SkillManager
    from crescent.capability.tool.tool_manager import ToolManager
    from crescent.core.config_manager import ConfigManager
    from crescent.core.llm_engine import LLMEngine
    from crescent.storage.image_storage import ImageStorage
    from crescent.storage.storage_manager import StorageManager

logger = logging.getLogger(__name__)

# ── 动态工具组装常量 ──
DYNAMIC_TOOL_MAX_COUNT = 3  # 动态层最多补充的工具数量
SLIDING_WINDOW_SOURCE = "loop"  # 从 agent_loop 历史提取滑动窗口

# ── 工具调用预算（Nudge 机制）──
# 网络类工具容易陷入“重复搜索无新信息”循环，超出软预算后注入收敛提示
_TOOL_NUDGE_BUDGET = 6
_NUDGE_TOOLS = {"web_search", "web_fetch", "http_request"}

# ── 子任务派生深度限制 ──
_MAX_SUB_TASK_DEPTH = 1  # task_id 中 __sub_ 计数 >= 此值时禁止再 spawn

# ── 子 Agent 系统角色（slim 路径替代人设）──
# 子 Agent 的最终输出仅被父 Agent 作为数据消费（回填进派发轮 loop 的工具结果），不直接面向用户：人设中的表达类规则（语气、称呼、
# emoji）是死重，「主动向用户询问澄清」类规则与子任务自主完成契约
# （max_loops / 批量超时收割）直接冲突——没有用户会回答它。故 slim 路径
# 不加载工作区/全局人设，改用下方固定执行规范；工作区特有执行规则由
# prompt_overlay 承载（slim 路径保留）。
_SUB_AGENT_ROLE_PROMPT = """## 子 Agent 执行规范

你是被父 Agent 派生的子 Agent，最终输出只被父 Agent 读取并汇总，不会直接呈现给用户。

- 不要问候、称呼用户或反问等待澄清：没有用户会回答你。
  遇到不确定之处，基于合理假设继续执行，并在结果中说明该假设。
- 诚实汇报：失败、部分完成、未验证的结论必须如实标注，不得编造或美化。
- 结果按「结论 / 依据 / 遗留问题」结构化输出，并使用与任务描述相同的语言。
"""

# ── 单轮多工具调用的截断预算 ──
# 一轮内 N 条工具结果按条均摊 tool_result_max_chars，此为该均摊值的下限，
# 避免 N 较大时每条被压得只剩标题，LLM 无法判断内容。
MIN_TOOL_RESULT_CHARS_PER_CALL = 400


class ContextManager(PersonaResolverMixin, MemoryFormatterMixin, ToolAssemblerMixin):
    """上下文组装管理器。

    在 TaskAgent 每轮 AgentLoop 迭代开始时调用 build()，
    返回完整的 AssembledContext 供 LLM 调用。

    依赖注入（构造函数参数）:
        - storage_manager: 存储层，读取记忆/会话/工作空间数据
        - memory_store: 记忆索引缓存
        - config_manager: 全局配置管理器（人设系统）
        - skill_manager: 技能匹配
        - tool_manager: 工具过滤

    调用链路:
        TaskAgent.execute_loop()
        → ContextManager.build(task, sub_task, stable_ctx)
        → BaseContextStrategy.check_and_compress(context)（经 ContextPipeline）
        → LLMEngine.chat(context)
    """

    def __init__(
        self,
        storage_manager: StorageManager,
        memory_store: MemoryStore,
        config_manager: ConfigManager | None = None,
        skill_manager: SkillManager | None = None,
        tool_manager: ToolManager | None = None,
        config: CompressionConfig | None = None,
        image_storage: ImageStorage | None = None,
        supports_multimodal: bool = False,
        llm_engine: LLMEngine | None = None,
    ) -> None:
        self._storage = storage_manager
        self._memory_store = memory_store
        self._config_manager = config_manager
        self._skill_manager = skill_manager
        self._tool_manager = tool_manager
        self._config = config or CompressionConfig()
        self._image_storage = image_storage
        self._supports_multimodal = supports_multimodal  # 向后兼容静态值
        self._llm_engine = llm_engine
        self._stable_cache: dict[str, StableContext] = {}
        # 已完成任务的 loops 缓存（LRU）：这些任务的 loops 不可变，跨轮/跨任务直接复用，
        # 使「游标后全量装载」的 IO 成本收敛到「新出现的首个任务」一份
        self._loops_cache: OrderedDict[str, list[dict]] = OrderedDict()
        # 已完成任务的 total_loops 缓存（chat 模式 form 判定用）：
        # key=task_id → execution_summary.total_loops，只缓存成功读取到的值
        self._total_loops_cache: dict[str, int] = {}
        # 增量记忆追踪：记录上次检查时的记忆版本号
        self._last_memory_version: int = 0
        # NOTE 池（会话级、跨任务持久）。
        # key=session_id → [{"task_id","loop_index","content"}]，最旧在前。
        # 生命周期：**不随任务切换重置**（见 docs/审查与方案/上下文压缩目标形态.md §8.3）；仅 /clear 清空。
        # 落盘：内存为缓存，权威副本在 sessions/<sid>/pinned.json（上限 10 条的小
        # 列表，改动即整表覆盖）；重启后由 _load_note_pool 从磁盘装回。
        self._note_pools: dict[str, list[dict]] = {}
        # 已从 pinned.json 装载过的 session（首次访问才读盘，之后走内存缓存）
        self._note_pools_loaded: set[str] = set()

    @property
    def config(self) -> CompressionConfig:
        """当前生效的压缩参数。

        注意 ``token_budget`` 会被 :meth:`_apply_dynamic_token_budget` 按实际路由
        模型的 context_window 改写，因此**不能在构造期抄走**——策略侧需要共享
        该字段时必须每次现读（见 ``ChatContextStrategy._sync_shared_params``）。
        """
        return self._config

    # ── NOTE 池（会话级、跨任务持久） ───────────────────────────
    #
    # 设计：NOTE 是 LLM 在长任务中需要跨轮长期保留的关键结论，池跨任务持续。
    #   - 写入：每轮输出 NOTE 时随 loop 落盘 + 写入本池（result_persister）
    #   - 持久化：内存为缓存，权威副本是 sessions/<sid>/pinned.json；首次访问
    #     从盘上装载，写入后整表覆盖（重启/换实例后池仍在）
    #   - 展示：仅渲染在上下文尾部（tail），不进普通上下文/历史回灌，
    #     避免污染前缀缓存；池变化只影响每轮重生成的 tail
    #   - 维护：上限 pinned_max_count，超出 FIFO 淘汰最旧；LLM 可用
    #     pin_replace="N" 主动替换第 N 条（0 起、0 最旧），
    #     或 pin_replace="3,5" 把多条合并成一条（-N +1）
    #   - 去重兜底：append 与池中已有条目完全相同（忽略空白/尾部标点）时跳过，
    #     不占槽位（提示词已要求模型查重，这里只兜住完全重复）
    #   - 不做「折叠消费即删除」：折叠记录不接管池内容，池只由 LLM 维护
    #   - 作用域：session 级；任务切换不清空（旧版按 owner task 重建是缺陷）

    def _ensure_note_pool(self, session_id: str) -> list[dict]:
        """取得（必要时创建）会话级 NOTE 池的**内存缓存**；任务切换不重置。

        只碰内存：首次访问请先 ``await self._load_note_pool``（装载盘上内容）。
        """
        return self._note_pools.setdefault(session_id, [])

    async def _load_note_pool(self, session_id: str) -> list[dict]:
        """取得会话级 NOTE 池，首次访问时从 pinned.json 装载（之后走缓存）。

        读盘失败按空池处理并告警：NOTE 是增强信息，不该阻断上下文组装。
        """
        if not session_id:
            return []
        if session_id not in self._note_pools_loaded:
            self._note_pools_loaded.add(session_id)
            entries: list[dict] = []
            if self._storage is not None:
                try:
                    raw = await self._storage.read_session_pinned(session_id)
                except Exception as e:
                    logger.warning("[NOTE] 装载会话 %s 的 NOTE 池失败: %s", session_id, e)
                    raw = []
                entries = [
                    e
                    for e in raw
                    if isinstance(e, dict) and str(e.get("content", "") or "").strip()
                ]
            self._note_pools[session_id] = entries
        return self._ensure_note_pool(session_id)

    async def _save_note_pool(self, session_id: str, pool: list[dict]) -> None:
        """把 NOTE 池整表落盘（失败仅告警：内存池仍生效，下次写入再补）。"""
        if not session_id or self._storage is None:
            return
        try:
            await self._storage.write_session_pinned(session_id, list(pool))
        except Exception as e:
            logger.warning("[NOTE] 落盘会话 %s 的 NOTE 池失败: %s", session_id, e)

    @classmethod
    def _normalize_note_text(cls, text: str) -> str:
        """去重比较用的归一化：去空白 + 去尾部标点（「结论A」「结论A。」视为同一条）。"""
        return re.sub(r"\s+", "", text or "").rstrip("。．.！!？?；;，,、")

    @classmethod
    def _note_exists(cls, pool: list[dict], content: str) -> bool:
        """池里是否已有内容完全相同的条目（仅兜完全重复，语义重复仍靠提示词）。"""
        key = cls._normalize_note_text(content)
        if not key:
            return False
        return any(cls._normalize_note_text(e.get("content", "")) == key for e in pool)

    @staticmethod
    def _resolve_note_targets(
        replace_idx: int | Sequence[int] | None, pool_size: int
    ) -> list[int]:
        """把 pin_replace 归一为升序有效编号列表（越界编号丢弃）。"""
        if replace_idx is None:
            return []
        raw = (
            replace_idx
            if isinstance(replace_idx, (list, tuple, set, frozenset))
            else [replace_idx]
        )
        valid: set[int] = set()
        for item in raw:
            try:
                idx = int(item)
            except (TypeError, ValueError):
                continue
            if 0 <= idx < pool_size:
                valid.add(idx)
        return sorted(valid)

    async def append_note(
        self,
        session_id: str,
        task_id: str,
        loop_index: int,
        content: str,
        replace_idx: int | Sequence[int] | None = None,
    ) -> None:
        """写入/替换 NOTE 池，并把整表落盘。

        - replace_idx 单个编号 → 原位替换（池大小不变）
        - replace_idx 多个编号 → 批量合并（-N +1）：内容写入最小编号位，
          其余编号删除，池相应变小；全部越界时降级为追加
        - 未指定 → 追加；内容与池中某条完全相同（忽略空白/尾部标点）时跳过
        - 追加超出上限时 FIFO 淘汰最旧
        - 子任务不建池由调用方（result_persister）拦截
        """
        content = (content or "").strip()
        if not session_id or not content:
            return
        pool = await self._load_note_pool(session_id)
        entry = {"task_id": task_id, "loop_index": loop_index, "content": content}
        targets = self._resolve_note_targets(replace_idx, len(pool))
        if targets:
            # 合并：内容落到最小编号位，其余编号按下标从大到小删除
            pool[targets[0]] = entry
            for idx in reversed(targets[1:]):
                del pool[idx]
            await self._save_note_pool(session_id, pool)
            return
        if replace_idx is not None:
            logger.debug(
                "[NOTE] pin_replace=%s 越界（池 %d 条），降级为追加",
                replace_idx,
                len(pool),
            )
        if self._note_exists(pool, content):
            logger.debug("[NOTE] 跳过重复条目: %s", content[:30])
            return
        pool.append(entry)
        max_count = max(1, self._config.pinned_max_count)
        while len(pool) > max_count:
            pool.pop(0)
        await self._save_note_pool(session_id, pool)

    async def clear_note_pool(self, session_id: str) -> None:
        """清空指定会话的 NOTE 池（/clear 调用，与会话历史一起重置）。

        内存缓存与落盘文件一起清空，避免下次装载又读回旧池。
        """
        if not session_id:
            return
        self._note_pools.pop(session_id, None)
        self._note_pools_loaded.discard(session_id)
        await self._save_note_pool(session_id, [])

    async def build(
        self,
        task: Task,
        sub_task: dict | None = None,
        stable_ctx: StableContext | None = None,
        interventions: list[str] | None = None,
    ) -> AssembledContext:
        """组装完整上下文（async: 需要从 StorageManager 加载数据）。

        流程详见 docs/设计文档/能力层_上下文与记忆.md §1.2，已拆成三段以便两种压缩
        模式共用固定段（docs/审查与方案/上下文压缩定稿速查.md chat 节 / docs/审查与方案/上下文管线架构方案.md §9）：

          1. ``prepare``   — 加载/复用 StableContext + 会话上下文 + 前序任务轮次
          2. ``_build_messages`` — task 模式布局（固定段 + task 历史段组装）
          3. ``finalize``  — 图片处理 + Token 估算 + 详细区规划

        chat 模式由 ``ChatContextStrategy`` 复用 ``prepare`` / ``finalize``，
        只把中间的历史段换成 Round 投影 + 历史记忆（固定段一字不改）。

        Args:
            task: 当前任务对象。
            sub_task: 当前子任务描述（可选）。
            stable_ctx: 跨循环稳定的上下文缓存（首次为 None，后续复用）。
            interventions: 用户实时干预指令列表（可选，每轮一次性消费，
                注入尾部消息供 LLM 遵循）。

        Returns:
            组装完成的 AssembledContext。
        """
        # 0-4. 公共素材（方言 / StableContext / 动态工具 / 会话上下文 / 前序轮次）
        prep = await self.prepare(task, stable_ctx=stable_ctx)

        # 5-6. 组装 messages（task 历史段布局）+ 图片处理
        messages = await self._assemble_messages(
            task,
            prep["stable_ctx"],
            prep["session_ctx"],
            prep["prev_task_turns"],
            prep["dynamic_tool_instruction"],
            interventions,
            prep["is_sub_agent"],
            prep["dialect"],
        )

        # 7-8. 图片处理 / Token 估算 / 详细区规划
        return await self.finalize(task, messages, prep)

    async def prepare(
        self,
        task: Task,
        sub_task: dict | None = None,
        stable_ctx: StableContext | None = None,
        memory_exclude_keys: set[str] | None = None,
        related_memory_n: int = 0,
    ) -> dict[str, Any]:
        """加载本轮组装的全部公共素材（两模式共用；不含布局与压缩）。

        子 Agent 轻量路径：不加载会话级上下文（Zone C / 会话历史 / Pinned /
        记忆 / Skill），仅保留：system（子 Agent 执行规范+工具，不加载人设）+
        parent_snapshot（metadata 已注入）+ 自身 goal + 自身 loops。原因：子任务
        与父任务共享 session_id，全量路径会把父任务 loops 重复注入（与
        parent_snapshot 冗余），且每轮循环都重复 IO；子任务结果由父任务汇总，
        无需会话连续性。

        Returns:
            dict: ``dialect`` / ``stable_ctx`` / ``dynamic_tool_instruction`` /
            ``session_ctx`` / ``prev_task_turns`` / ``detail_loops`` /
            ``all_loops`` / ``is_sub_agent``。
        """
        is_sub_agent = bool(task.metadata.get("is_sub_agent"))

        # 0. 单点决议工具协议方言（按当前路由到的 agent_loop 模型，配置见
        #    config/tool_dialects.json），下游 few-shot / 尾部提醒 / spawn 示范共用。
        dialect = self._resolve_tool_dialect()

        # 1. 加载/复用 StableContext
        _t0 = time.monotonic()
        stable_ctx = await self._get_or_build_stable_context(
            task,
            stable_ctx,
            _t0,
            slim=is_sub_agent,
            dialect=dialect,
            memory_exclude_keys=memory_exclude_keys,
            related_memory_n=related_memory_n,
        )

        # 2. 动态工具组装
        dynamic_tool_instruction = self._resolve_dynamic_tool_instruction_for(
            dialect, task, stable_ctx
        )

        # 3-4. 加载会话上下文 + 拼接连续 loop 序列（跨 Task）
        session_ctx, prev_task_turns, all_loops = await self._load_session_sources(
            task, is_sub_agent
        )

        return {
            "dialect": dialect,
            "stable_ctx": stable_ctx,
            "dynamic_tool_instruction": dynamic_tool_instruction,
            "session_ctx": session_ctx,
            "prev_task_turns": prev_task_turns,
            "detail_loops": self._kept_current_loops(task, session_ctx),
            "all_loops": all_loops,
            "is_sub_agent": is_sub_agent,
        }

    async def finalize(
        self,
        task: Task,
        messages: list[ChatMessage],
        prep: dict[str, Any],
        plan_builder: Callable[[int], ContextPlan | None] | None = None,
    ) -> AssembledContext:
        """收尾（两模式共用）：图片处理 → token 估算 → 详细区规划。

        Args:
            messages: 已渲染的完整消息列表（固定段 + 历史段）。
            prep: ``prepare()`` 的产物。
            plan_builder: 自定义详细区规划器（chat 传入自己的保护窗语义）；
                缺省 = task 的 ``_plan_detail_zone``。入参为 messages 总 tokens。
        """
        messages = await self._process_images(messages)
        stable_ctx = prep["stable_ctx"]
        all_tool_defs = self._resolve_tool_defs(stable_ctx, task, prep["dialect"])

        total_tokens, token_breakdown = self._estimate_context_tokens(
            messages, stable_ctx, task, all_tool_defs
        )
        logger.debug(
            "[Context] 上下文构建完成: task_id=%s, total_tokens=%d, messages=%d, "
            "stable_tools=%d, loops=%d",
            task.task_id,
            total_tokens,
            len(messages),
            len(all_tool_defs),
            len(prep["all_loops"]),
        )
        self._log_token_breakdown(token_breakdown)

        # 8. 详细区规划（仅会话主路径）：折叠决策交给上下文策略，本层只负责
        #    产出「有哪些单位 + 当前总量」，不在这里删内容（保证 I1 不变量）。
        if plan_builder is not None:
            plan = plan_builder(total_tokens)
        else:
            plan = self._plan_detail_zone(
                task,
                prep["session_ctx"],
                prep["prev_task_turns"],
                total_tokens,
                prep["is_sub_agent"],
            )

        # 折叠触发参考：上一轮 LLM 调用的真实 prompt_tokens（usage 口径）。
        # 估算与真实分词在代码/JSON 密集负载下偏差可达 ~20%，触发判定不依赖
        # 估算；估算仍用于「折叠多少」的 unit 选择（plan / decide_fold）。
        # 子 Agent 同样适用（其 loops 亦随 usage 回填真实值）。
        last_real_prompt_tokens = self._resolve_last_real_prompt_tokens(
            task, prep["prev_task_turns"]
        )

        return AssembledContext(
            prompt="",
            messages=messages,
            tool_definitions=all_tool_defs,
            token_estimate=total_tokens,
            token_breakdown=token_breakdown,
            compressed=False,
            compress_stages=[],
            plan=plan,
            last_real_prompt_tokens=last_real_prompt_tokens,
        )

    @staticmethod
    def _resolve_last_real_prompt_tokens(task: Task, prev_task_turns: list) -> int:
        """取上一轮 LLM 调用的真实输入 tokens（usage 口径，非估算）。

        优先当前任务最后一轮（内存 AgentLoop.prompt_tokens，每轮随 usage 回填）；
        新任务首轮尚无本任务真实值时，回退会话中前序任务最后一轮（task_loop
        已随轮落盘，经 _get_task_loops 还原进内存）。全无则返回 0，由压缩器
        回退估算判定（冷启动兜底）。
        """
        if task.agent_loops:
            return int(getattr(task.agent_loops[-1], "prompt_tokens", 0) or 0)
        for turn in reversed(prev_task_turns):
            loops = turn.get("loops") or []
            if loops:
                return int(loops[-1].get("prompt_tokens", 0) or 0)
        return 0

    def _resolve_dynamic_tool_instruction_for(
        self, dialect: Any, task: Task, stable_ctx: StableContext
    ) -> str:
        """动态工具组装（每轮基于最新上下文重新匹配）。

        native 方言：本工作区全部可见工具已一次性下发至 API tools schema
        （见 _resolve_tool_defs），尾部不再注入文本指令，避免双份定义。
        """
        if dialect is not None and dialect.name == "native":
            return ""
        return self._resolve_dynamic_tools_instruction(task, stable_ctx)

    async def _load_session_sources(
        self, task: Task, is_sub_agent: bool
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[Any]]:
        """加载会话上下文并拼接连续 loop 序列（跨 Task）。

        游标之后全量装载，不做任何从头裁剪。旧实现这里还会过一道
        detail_token_budget（第二把裁剪刀）+ S2 写回的 compressed_up_to（第三把），
        三者互不知情且都从头部切，导致断裂点固定在轮次区头部；现仅以
        「全窗口超阈值」为唯一裁剪点（见 build 第 8 步）。

        Returns:
            (会话上下文, 前序任务轮次, 前序 + 当前全部 loops)
        """
        # 加载会话上下文（折叠记录 + 游标之后的全部前序任务轮次）；子 Agent 跳过
        session_ctx = (
            None
            if is_sub_agent or not task.session_id
            else await self._load_session_context(task.session_id, task.task_id)
        )
        prev_task_turns = session_ctx.get("prev_task_turns", []) if session_ctx else []
        flat_prev_loops = [loop for turn in prev_task_turns for loop in turn["loops"]]
        return session_ctx, prev_task_turns, flat_prev_loops + self._kept_current_loops(
            task, session_ctx
        )

    @staticmethod
    def _kept_current_loops(task: Task, session_ctx: dict[str, Any] | None) -> list[Any]:
        """当前任务仍注入的 loops：游标落在本任务内部时切掉已折叠的前若干轮。"""
        start = int((session_ctx or {}).get("current_loop_start", 0) or 0)
        return list(task.agent_loops[start:]) if start > 0 else list(task.agent_loops)

    async def _assemble_messages(
        self,
        task: Task,
        stable_ctx: StableContext,
        session_ctx: dict[str, Any] | None,
        prev_task_turns: list[dict[str, Any]],
        dynamic_tool_instruction: str,
        interventions: list[str] | None,
        is_sub_agent: bool,
        dialect: Any,
    ) -> list[ChatMessage]:
        """组装 messages（按会话级稳定性排序）并做图片处理。

        前序任务的 loops 由 prev_task_turns 携带（含 task 归属标注），当前任务
        loops 单独传入，两者不在详细区重复渲染。
        """
        messages = await self._build_messages(
            stable_ctx,
            task,
            session_ctx,
            prev_task_turns,
            self._kept_current_loops(task, session_ctx),
            dynamic_tool_instruction=dynamic_tool_instruction,
            interventions=interventions,
            is_sub_agent=is_sub_agent,
            dialect=dialect,
        )
        return await self._process_images(messages)

    def _resolve_tool_defs(
        self, stable_ctx: StableContext, task: Task, dialect: Any
    ) -> list[dict[str, Any]]:
        """本轮工具 schema 列表。

        native 方言：**不做渐进式披露**，一次性下发本工作区全部可见工具。
        provider 序列化时 tools 位于 prompt 前部（先于全部消息），列表内容或顺序
        每轮变化会让 KV Cache 前缀从工具段整体断裂；动态层按滑窗 + 关键词每轮
        增删重排，会把断裂点顶到 prompt 最靠前的位置，使其后全部消息历史无法命中。
        改为全量列表（按名称排序、任务内字节一致）后，工具段即稳定前缀，命中量
        随消息历史一起增长。

        可见性完全沿用既有门控，不新增工具控制逻辑：
        StableContext.blocked_tool_names（工作区黑名单 ∪ 权限级别禁止集）+ 渠道门控。

        MCP 工具（source="mcp"）不进入本列表：其集合随服务器启停/重连运行期变化，
        留在 tools 段会让 system 与会话历史随之整体 cache miss。MCP 能力改由常驻
        core 元工具 mcp_servers / mcp_tools / mcp_call 承载（ToolFilter 按 source
        统一剔除，native 与文本方言共用同一判据）。

        文本方言：工具文档由 system prompt（稳定层）+ 尾部易变块（动态层）承载，
        不传 API tools，故仍只返回稳定层 schema。
        """
        if dialect is None or dialect.name != "native" or self._tool_manager is None:
            return stable_ctx.tool_schemas
        exclude = set(stable_ctx.blocked_tool_names or [])
        exclude |= self._tool_manager.get_channel_unsupported_names(
            task.metadata.get("source") or ""
        )
        names = self._tool_manager.get_visible_tool_names(exclude)
        return self._tool_manager.get_schemas(names)

    @staticmethod
    def _estimate_context_tokens(
        messages: list[ChatMessage],
        stable_ctx: StableContext,
        task: Task,
        all_tool_defs: list[dict[str, Any]],
    ) -> tuple[int, dict[str, Any]]:
        """Token 估算：消息全文 + 工具 schema，并产出分区明细。"""
        total_tokens = sum(estimate_tokens(m.text_content) for m in messages)
        tool_tokens = estimate_tokens(str(all_tool_defs)) if all_tool_defs else 0
        total_tokens += tool_tokens
        token_breakdown = {
            "system": estimate_tokens(stable_ctx.system_prompt),
            "user_memory": estimate_tokens(stable_ctx.user_memory_text),
            "workspace_memory": estimate_tokens(stable_ctx.workspace_memory_text),
            "skill": estimate_tokens(stable_ctx.skill_guidance),
            "tools": tool_tokens,
            "agent_loops": sum(
                estimate_tokens(m.text_content) for m in messages if "Loop" in m.text_content[:20]
            ),
            "user_input": estimate_tokens(task.description),
            "messages_count": len(messages),
        }
        return total_tokens, token_breakdown

    def _plan_detail_zone(
        self,
        task: Task,
        session_ctx: dict[str, Any] | None,
        prev_task_turns: list[dict[str, Any]],
        total_tokens: int,
        is_sub_agent: bool,
    ) -> ContextPlan | None:
        """详细区规划：产出「有哪些单位 + 当前总量」，不在这里删内容（保证 I1 不变量）。"""
        if is_sub_agent:
            return None
        plan = self._build_plan(session_ctx, prev_task_turns, task, total_tokens)
        if plan is not None and plan.over_trigger:
            # 估算口径的提示日志：是否真的触发折叠由上下文策略按
            # 「上一轮真实 prompt_tokens」判定，这里超阈值不代表会折叠
            logger.info(
                "[Context] 估算token超折叠阈值（触发判定按上一轮真实tokens）: "
                "task_id=%s, estimate=%d > trigger=%d（游标后 %d 轮）",
                task.task_id,
                total_tokens,
                plan.trigger_tokens,
                len(plan.units),
            )
        return plan

    def _resolve_tool_dialect(self):
        """单点决议工具协议方言：按 agent_loop 当前路由模型的家族路由配置。

        优先级：LLMEngine.get_tool_dialect（按 purpose 路由到的真实模型名）
        → 无引擎时回退注册表默认方言。
        """
        from crescent.core.tool_dialects import DialectRegistry

        engine = self._llm_engine
        if engine is not None and hasattr(engine, "get_tool_dialect"):
            return engine.get_tool_dialect("agent_loop")
        return DialectRegistry.get().resolve(None)

    async def _get_or_build_stable_context(
        self,
        task: Task,
        stable_ctx: StableContext | None,
        _t0: float,
        slim: bool = False,
        dialect=None,
        memory_exclude_keys: set[str] | None = None,
        related_memory_n: int = 0,
    ) -> StableContext:
        """获取缓存或构建 StableContext。slim=True 时为子 Agent 精简版（无记忆/Skill）。

        缓存按 task_id 命中（每个 Task 一个 StableContext）；同一 Task 的模式固定
        （task.metadata 快照），故 ``memory_exclude_keys`` / ``related_memory_n``
        不会在同一 task_id 上出现两次不同取值。chat 折叠后 ① 变化时由
        ``invalidate_cache(task_id)`` 显式失效重算。
        """
        if stable_ctx is not None:
            logger.debug("[Context] StableContext 外部传入: task_id=%s", task.task_id)
            return stable_ctx
        cached = self._stable_cache.get(task.task_id)
        if cached is not None:
            logger.debug("[Context] StableContext 命中缓存: task_id=%s", task.task_id)
            return cached
        stable_ctx = await self._build_stable_context(
            task,
            slim=slim,
            dialect=dialect,
            memory_exclude_keys=memory_exclude_keys,
            related_memory_n=related_memory_n,
        )
        self._stable_cache[task.task_id] = stable_ctx
        logger.debug(
            "[Context] StableContext 构建完成: task_id=%s, 耗时=%.1fms",
            task.task_id,
            (time.monotonic() - _t0) * 1000,
        )
        return stable_ctx

    async def _build_messages(
        self,
        stable_ctx: StableContext,
        task: Task,
        session_ctx: dict | None,
        prev_task_turns: list,
        detail_loops: list,
        dynamic_tool_instruction: str = "",
        interventions: list[str] | None = None,
        is_sub_agent: bool = False,
        dialect=None,
    ) -> list[ChatMessage]:
        """构造 messages 列表（时序正排的 user/assistant 严格交替）。

        固定段由 ``build_skeleton_head`` / ``build_skeleton_tail`` 渲染（两模式
        共用）；本方法只负责把 **task 的历史段**（``build_task_history``）插在
        两者中间。chat 模式由 ``ChatContextStrategy`` 走父类 ``render_messages``，
        历史段换成 Round 投影 + 历史记忆。

        布局（按 KV Cache 前缀稳定性排序：越靠前的消息越稳定，每轮变化的
        段放在 append-only 历史之后，但又要保证 task 内多轮循环可命中）：
          [0] system       — 人设 + overlay + 固定工具（永不变）
          [0.5] user       — 子 Agent 父任务快照（仅子 Agent）
          [1..k] user      — 折叠记录（每条独立一条消息，写入后不再变更）
          [k+1] user       — 任务索引（已折叠覆盖的已完成任务；装载期派生、不落盘）
          [2..K] 前序任务轮次 — user:任务输入 → loops → 结论（游标后 append-only）
          [K+1] user       — 用户输入（【用户消息】+ 发言时间，task.description）
          [K+2..K+N+1] asst/tool — 当前任务 Agent Loop 详细（append-only）
          [K+N+2] user     — 用户记忆 + 工作区记忆 + Skill（每任务变化，置于 tail 之前）
          [K+N+3] user     — Pinned + 动态工具 + 时间 + 格式提醒（tail，每轮重生成）
          [末] user        — 用户实时干预（仅本轮）

        旧的 [2] 会话历史摘要（早期版本存于 session.json.summary）已归并进 [1..k] 折叠记录：
        两者同为「早期历史的文本摘要」，合为一条可使前缀段数固定，避免摘要
        从无到有/从有到无时在轮次区头部引入新的缓存断裂点。
        """
        messages = self.build_skeleton_head(stable_ctx, task)
        messages.extend(self.build_task_history(session_ctx, prev_task_turns, dialect))
        messages.extend(
            await self.build_skeleton_tail(
                stable_ctx,
                task,
                detail_loops,
                dynamic_tool_instruction=dynamic_tool_instruction,
                interventions=interventions,
                is_sub_agent=is_sub_agent,
                dialect=dialect,
            )
        )
        return messages

    def build_skeleton_head(
        self, stable_ctx: StableContext, task: Task
    ) -> list[ChatMessage]:
        """固定段前半（两模式共用，父类骨架）：[0] system + [0.5] 子 Agent 快照。

        [0] system = 人设 + overlay + 固定工具（同 workspace 跨任务永不变）。
        """
        messages = [
            ChatMessage(role="system", content="\n\n---\n\n".join(self._build_system_parts(stable_ctx)))
        ]
        sub_agent_preamble = self._build_sub_agent_preamble(task)
        if sub_agent_preamble is not None:
            messages.append(sub_agent_preamble)
        return messages

    def build_task_history(
        self,
        session_ctx: dict | None,
        prev_task_turns: list,
        dialect=None,
    ) -> list[ChatMessage]:
        """task 模式历史段：[1..k] 折叠记录 → [k+1] 任务索引 → [2..K] 前序任务轮次。

        - 折叠记录：FIFO 正序、每条独立一条消息；记录一旦写入不再变更，故这段
          前缀跨任务稳定，保住 KV Cache。
        - 任务索引：已折叠覆盖的已完成任务（装载期派生，不落盘）。
        - 前序任务轮次：真实消息对（用户输入 → 执行过程 → 最终结论），append-only。
        """
        messages: list[ChatMessage] = []
        messages.extend(
            self.render_fold_records((session_ctx or {}).get("fold_records") or [])
        )

        task_index_message = self._build_task_index_message(
            (session_ctx or {}).get("task_index") or []
        )
        if task_index_message is not None:
            messages.append(task_index_message)

        messages.extend(self._build_prev_task_messages(prev_task_turns, dialect))
        return messages

    def build_chat_history(
        self,
        session_ctx: dict | None,
        prev_task_turns: list,
        dialect=None,
    ) -> list[ChatMessage]:
        """chat 模式历史段（6 段轴的前三层）：
        [1] ① 历史记忆 → [2..k+1] ② 折叠记录 → [k+2..K] ③ 近端逐字窗。

        - ① 历史记忆：**折叠时算好、随游标一起冻结**的一段（折叠之间零 IO、零变化），
          单独成一条消息——绝不并进 [0] system，否则每次折叠都会污染 system 的
          永久前缀缓存。口径 = 来源已滑出上下文、按生成顺序最新的 N 条。
        - ② 折叠记录：与 task 模式同形态（`_format_fold_record` 单点渲染），
          陪伴型与过程型记录同列，靠内容自辨。
        - ③ 近端逐字窗：保护窗内的前序任务轮次**逐字**保留——闲聊的措辞与语气
          本身就是关系信息，不做摘要。窗口下界由游标保证。
        - **chat 不做任务索引**：闲聊短，索引行与折叠记录同源（都是覆盖区间的
          「描述 + 结论」），同时出现即违背「同一信息在轴上只出现一次」；回溯入口
          仍在折叠记录头部的 coverage（含 task_id，可用 recall_task_detail）。
        """
        messages: list[ChatMessage] = []
        memory_message = self.render_history_memory(
            (session_ctx or {}).get("history_memory") or []
        )
        if memory_message is not None:
            messages.append(memory_message)
        messages.extend(
            self.render_fold_records((session_ctx or {}).get("fold_records") or [])
        )
        messages.extend(self._build_prev_task_messages(prev_task_turns, dialect))
        return messages

    def render_fold_records(self, records: list[dict]) -> list[ChatMessage]:
        """把折叠记录渲染成 [2..k+1]（FIFO 正序，每条独立一条消息，空文本跳过）。"""
        messages: list[ChatMessage] = []
        for record in records or []:
            text = self._format_fold_record(record)
            if text:
                messages.append(ChatMessage(role="user", content=text))
        return messages

    def render_history_memory(self, entries: list[dict]) -> ChatMessage | None:
        """把 ① 历史记忆渲染成一条独立 user 消息（无条目返回 None）。

        形态与 [K+N+2] 相关记忆一致（`- [type] value`），区别只在位置与口径：
        ① = 生成顺序最新、来源已滑出上下文的 N 条；⑥ = 按当前任务描述匹配的
        最相关 N 条。同一会话里两者互斥（⑥ 必须排除 ① 已占用的条目）。

        **渲染前按状态与时效过滤**（审查 P1）：① 是折叠时冻结的快照，删除 / 归档 /
        时效到期都发生在折叠之后 —— 不过滤的话，已删除或过期的记忆会一直注入到下一次
        折叠（⑧ 侧本来就有 `filter_expired`，两条轴口径必须一致）。
        """
        today = datetime.now().strftime("%Y-%m-%d")
        lines = [
            f"- [{str(entry.get('type') or 'fact')}] {str(entry.get('value') or '').strip()}"
            for entry in entries or []
            if str(entry.get("value") or "").strip()
            and memory_is_active(entry)
            and not is_expired(entry, today)
        ]
        if not lines:
            return None
        return ChatMessage(
            role="user",
            content="## 历史记忆（更早对话的沉淀）\n" + "\n".join(lines),
        )

    async def build_skeleton_tail(
        self,
        stable_ctx: StableContext,
        task: Task,
        detail_loops: list,
        dynamic_tool_instruction: str = "",
        interventions: list[str] | None = None,
        is_sub_agent: bool = False,
        dialect=None,
    ) -> list[ChatMessage]:
        """固定段后半（两模式共用，父类骨架）：当前输入 → 当前 loops → 记忆+Skill
        → tail → 干预。

        [K+1] 用户输入（任务内固定不变）：统一加【用户消息】前缀 + 发言时间。
        当前任务与后续任务的回灌形态必须字节一致：此前当前任务用
        【当前用户最新消息】而回灌无前缀，任务切换时该处必然缓存失效。
        子 Agent 保留【你的任务】边界标注（同样带发言时间）。

        [K+2..K+N+1] 当前任务 Agent Loop 详细（append-only）。子 Agent 结果不在这里
        额外注入：DelegationWatcher 唤醒时已把它作为工具结果补写进派发轮 loop
        （loop.executes），与普通工具同路渲染、同路压缩。

        [K+N+2] 记忆 + Skill（每个新任务变化）：置于【用户输入 + 全部 detail_loops
        之后、tail 之前】——任务内多轮循环时此段字节稳定；其跨任务变化只影响 tail
        之前的这一段，不会吞掉 system / 折叠记录 / 前序任务回灌 / 当前任务输入 /
        已执行 loops 的前缀缓存。

        [K+N+3] tail：Pinned + 动态工具 + 时间 + 格式提醒（每轮重生成，合并一条）。
        [末] 用户实时干预（每轮变化、一次性消费，放最尾部优先级最高）。
        """
        messages: list[ChatMessage] = [self._build_user_input_message(task)]

        messages.extend(self._build_detail_loop_messages(detail_loops, dialect))

        task_context = self._build_task_context(stable_ctx)
        if task_context:
            messages.append(ChatMessage(role="user", content=task_context))

        tail_content = await self._build_tail_message(
            task, dynamic_tool_instruction, skip_session_level=is_sub_agent, dialect=dialect
        )
        messages.append(ChatMessage(role="user", content=tail_content))

        interventions_message = self._build_interventions_message(interventions)
        if interventions_message is not None:
            messages.append(interventions_message)

        return messages

    def _format_fold_record(self, record: dict) -> str:
        """把一条 ``FoldRecord`` 渲染成 [1..k] 中的一条消息。

        单条超长容差（docs/审查与方案/上下文压缩目标形态.md §3）：
        ``≤ overview_max_chars × overview_tolerance_ratio`` 时原文整条发送；
        超出才前后各半截断到 ``overview_max_chars`` 以内（截断丢中段，故容差内不截）。
        记录写入后永不变更，本方法对同一条记录必须始终产出同一字节串。
        """
        text = str(record.get("text") or "")
        if not text:
            return ""
        limit = max(200, int(self._config.overview_max_chars))
        tolerance = int(limit * float(self._config.overview_tolerance_ratio))
        if len(text) > tolerance:
            half = limit // 2
            text = text[:half] + "\n…（中段省略）…\n" + text[-half:]
        coverage = record.get("coverage") or {}
        src = coverage.get("from") or {}
        dst = coverage.get("to") or {}
        span = (
            f"{src.get('task_id', '?')}#{src.get('loop_index', 0)}"
            f" → {dst.get('task_id', '?')}#{dst.get('loop_index', 0)}"
        )
        return f"【历史折叠记录 {record.get('id', 0)}｜覆盖 {span}】\n{text}"

    def _build_sub_agent_preamble(self, task: Task) -> ChatMessage | None:
        """[0.5] 子 Agent 上下文注入：父任务背景快照（仅供参考，限定执行范围）。"""
        if not task.metadata.get("is_sub_agent"):
            return None
        parent_snapshot = task.metadata.get("parent_snapshot", "")
        if not parent_snapshot:
            return None
        return ChatMessage(
            role="user",
            content=(
                "[子 Agent 上下文] 你是被父 Agent 派生的子 Agent。\n"
                "以下是父任务的背景信息，仅供参考，帮助你理解任务来源：\n\n"
                f"{parent_snapshot}\n\n"
                "重要：你的任务范围仅限下方的【你的任务】，"
                "不要执行背景中父任务的整体目标或其他兄弟子任务的部分。"
            ),
        )

    def _build_user_input_message(self, task: Task) -> ChatMessage:
        """[K+1] 用户输入消息（含子 Agent 的【你的任务】边界标注与图片引用）。

        系统触发任务（主动消息/定时触发，``metadata["trigger_type"]``）的 description
        是「系统给 agent 的指令」而不是用户发言，以 ``role="system"`` 注入；否则
        Agent 会把自己的触发指令当作用户说的话来回应（见 2026-10-13 主动消息自答问题）。
        """
        trigger_type = str(task.metadata.get("trigger_type") or "")
        if trigger_type and not task.metadata.get("is_sub_agent"):
            return ChatMessage(
                role="system",
                content=self._render_system_trigger_message(
                    trigger_type, task.description, task.created_at
                ),
            )
        if task.metadata.get("is_sub_agent"):
            speak_time = self._format_speak_time(task.created_at)
            if speak_time:
                user_input = (
                    "【你的任务】（仅限此范围，不要扩展到父任务的其他部分）\n"
                    f"## 发言时间：{speak_time}\n{task.description}"
                )
            else:
                user_input = (
                    "【你的任务】（仅限此范围，不要扩展到父任务的其他部分）\n"
                    + task.description
                )
        else:
            user_input = self._render_user_message(task.description, task.created_at)
        user_msg = ChatMessage(role="user", content=user_input)
        if task.metadata.get("images"):
            user_msg.image_refs = [ImageRef.from_dict(img) for img in task.metadata["images"]]
        return user_msg

    @staticmethod
    def _build_interventions_message(interventions: list[str] | None) -> ChatMessage | None:
        """[N+2] 用户实时干预消息（无干预时返回 None）。"""
        if not interventions:
            return None
        block = "\n".join(f"- {msg}" for msg in interventions)
        return ChatMessage(
            role="user",
            content=(
                "## 用户实时指导（优先级高于你当前的计划，请在后续步骤中遵循）\n\n"
                + block
            ),
        )

    def _build_system_parts(
        self,
        stable_ctx: StableContext,
    ) -> list[str]:
        """构建 Workspace 级稳定的 system message — 同 workspace 跨任务完全不变。

        仅包含：人设 + 工作区 overlay + 固定工具文档。
        这些内容在同一个 workspace 中不随任务变化，确保 KV Cache 前缀跨任务命中。

        用户记忆/工作区记忆随任务累积变化，Skill 跨任务动态匹配，
        均属于 Task 级稳定内容，由 _build_task_context 注入。
        """
        return [stable_ctx.system_prompt]

    @staticmethod
    def _build_task_context(stable_ctx: StableContext) -> str:
        """构建 Task 级稳定消息 — 任务内循环不变，跨任务可变。

        包含：用户记忆 + 工作区记忆 + Skill 指导文档。
        这些内容因记忆累积或 Skill 动态匹配而跨任务变化，
        但在同一任务的多轮循环中保持稳定。

        位置约定：由调用方置于**会话历史之后**（见 _build_messages 布局）——
        本段跨任务变化，放历史之后可使断裂点不吞掉 append-only 历史的前缀缓存。
        """
        parts: list[str] = []

        # ── 用户记忆 ──
        if stable_ctx.user_memory_text:
            parts.append(f"## 用户记忆\n\n{stable_ctx.user_memory_text}")

        # ── 工作区记忆 ──
        if stable_ctx.workspace_memory_text:
            parts.append(f"## 工作区记忆\n\n{stable_ctx.workspace_memory_text}")

        # ── Skill 指导文档（跨任务动态匹配） ──
        if stable_ctx.skill_guidance:
            parts.append("## 任务指导（Skill）\n\n" + stable_ctx.skill_guidance)

        return "\n\n---\n\n".join(parts)

    @staticmethod
    def _format_speak_time(ts: str | None) -> str:
        """把 ISO 时间格式化为用户消息的发言时间（秒精度，去微秒/时区）。

        实时组装（task.created_at）与后续任务回灌（task_result.created_at）
        必须产出相同字节，否则任务切换时该消息缓存失效。
        """
        if not ts:
            return ""
        try:
            return datetime.fromisoformat(ts).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            return ""

    @staticmethod
    def _render_user_message(description: str, created_at: str | None = None) -> str:
        """统一渲染用户输入（与工具结果区分）：【用户消息】+ 发言时间 + 内容。

        当前任务实时组装与前序任务回灌共用本方法，保证字节一致
        （缓存前缀跨任务稳定）。
        """
        speak_time = ContextManager._format_speak_time(created_at)
        if speak_time:
            return f"【用户消息】\n## 发言时间：{speak_time}\n{description}"
        return f"【用户消息】\n{description}"

    # 系统触发类型 → 中文标签（上下文注入与历史回灌共用）
    _SYSTEM_TRIGGER_LABELS = {
        "proactive": "主动聊天",
        "schedule": "定时任务",
    }

    @staticmethod
    def _render_system_trigger_message(
        trigger_type: str, description: str, created_at: str | None = None
    ) -> str:
        """渲染系统触发指令：``【系统触发·<类型>】`` + 触发时间 + 指令正文。

        与 ``_render_user_message`` 分列两个标签，模型据此区分「用户在说」与
        「系统让我说」——两者都进同一段上下文，但语义不同。
        """
        label = ContextManager._SYSTEM_TRIGGER_LABELS.get(trigger_type, "系统")
        speak_time = ContextManager._format_speak_time(created_at)
        head = f"【系统触发·{label}】"
        if speak_time:
            return f"{head}\n## 触发时间：{speak_time}\n{description}"
        return f"{head}\n{description}"

    @staticmethod
    def _is_system_trigger_row(message_type: str) -> bool:
        """会话行是否属于系统触发（主动消息/定时触发）。"""
        return str(message_type) in TRIGGER_TYPE_BY_MESSAGE_TYPE

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    #  连续思考链路：游标驱动加载 + 折叠单位 + 消息渲染
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    async def load_history_memory(self, task: Task) -> list[dict]:
        """读取上一次折叠冻结的 ① 历史记忆（chat 模式专用；task 模式恒为空表）。

        存在理由：⑥ 相关记忆必须排除 ① 已占用的条目，而 ⑥ 的文本在
        ``StableContext`` 里构建 —— 早于会话上下文装载。故 chat 策略先取 ①（折叠
        之间内容不变，一次轻量状态读），再把 key 集合交给 ``prepare``。
        """
        session_id = getattr(task, "session_id", "")
        if not session_id or self._storage is None:
            return []
        try:
            state = await self._storage.read_session_context_state(session_id)
        except Exception as e:  # noqa: BLE001
            logger.debug("[Context] ① 历史记忆读取失败，按空处理: %s", e)
            return []
        return [e for e in (state.get("history_memory") or []) if isinstance(e, dict)]

    async def _load_session_context(self, session_id: str, current_task_id: str) -> dict:
        """按游标加载会话上下文（折叠记录 + 游标之后的全部任务轮次）。

        会话消息文件被建模为**单元流**：``User(T) → Loop(T,0..n-1) → Result(T)``。
        游标 = 首个仍完整注入的单元位置 ``(task_id, loop_index, anchor_line)``，
        ``anchor_line`` 是任务 User 行的行号（任务创建前该行已落盘，故当前任务也有
        锚点）。装载语义（docs/审查与方案/上下文压缩目标形态.md §2）:

          - ``(T, 0)``      → ``User(T)`` + ``Loop(T, ≥0)`` + 后续全部
          - ``(T, k>0)``    → ``Loop(T, ≥k)`` + 后续全部，**并补一份 ``User(T)`` 原文**
          - 无游标（冷启动）→ 从流起点装载；立即走一次 S0 收敛（不做有界滑窗）

        当前任务的 ``User`` 永不折进记录，故它始终以 ``[K+1]`` 原文在场；游标落在
        当前任务内部时，其已折叠的前若干轮由 ``current_loop_start`` 交给布局层切片。

        Returns:
            {
                "fold_records": [...],      # [1..k] 折叠记录（FIFO 正序，最旧在前）
                "task_index": [...],        # 任务索引（已折叠覆盖的已完成任务）
                "history_memory": [...],    # [1] ① 历史记忆（chat 模式，折叠时冻结）
                "prev_task_turns": [...],   # 游标起的前序任务轮次（时序正排）
                "cursor": dict,             # 本次装载使用的游标（折叠时作为起点）
                "current_loop_start": int,  # 当前任务首个仍注入的 loop 下标
                "current_anchor_line": int, # 当前任务 User 行号（无则 -1）
            }

        任务轮次结构：{"task_id", "description", "result", "created_at", "loops",
        "msg_line", "anchor_line"}。以 User 行为顺序骨架（只收录已终结任务，
        避免把未成为任务的用户行渲染成轮次），task_result 提供结论/时间。
        """
        try:
            state = await self._storage.read_session_context_state(session_id)
        except Exception as e:
            logger.debug("[Context] 游标状态读取失败，本次冷启动: %s", e)
            state = {}
        cursor = dict(state.get("cursor") or {})
        try:
            fold_records = await self._storage.read_fold_records(session_id)
        except Exception as e:
            logger.debug("[Context] 折叠记录读取失败，按空处理: %s", e)
            fold_records = []

        records = await self._read_messages_from_anchor(session_id, cursor)
        if records is None:
            cursor = {}
            records = await self._read_all_messages(session_id)

        prev_task_turns, current_loop_start, current_anchor_line = (
            await self._collect_task_turns(records, current_task_id, cursor)
        )
        task_index = await self._collect_task_index(session_id, fold_records)

        if prev_task_turns:
            logger.debug(
                "[Context] 游标后任务轮次加载: session=%s cursor=%s turns=%d loops=%d",
                session_id,
                cursor.get("task_id", "") or "(无)",
                len(prev_task_turns),
                sum(len(t["loops"]) for t in prev_task_turns),
            )

        return {
            "fold_records": fold_records,
            "task_index": task_index,
            # ① 历史记忆：chat 模式折叠时算一次并冻结在这里（task 模式恒为空）
            "history_memory": list(state.get("history_memory") or []),
            "prev_task_turns": prev_task_turns,
            "cursor": cursor,
            "current_loop_start": current_loop_start,
            "current_anchor_line": current_anchor_line,
        }

    async def _collect_task_index(
        self, session_id: str, fold_records: list[dict]
    ) -> list[dict]:
        """派生任务索引（装载期，不调 LLM、不落盘）。

        只收录「已完成且已被折叠记录覆盖」的任务：折叠记录的 ``coverage`` 区间在
        会话流中的位置决定覆盖集合；部分折叠的边界任务同样收录（同一任务既出现在
        索引行，又以后半段 loop 出现在保留窗）。运行中任务没有 task_result 行，
        天然不进索引。无折叠记录时索引必为空，不读会话流。

        Returns:
            正序条目 ``[{"task_id", "description", "result", "created_at"}]``，
            最多 ``task_index_max_entries`` 条（取最近的一批）。
        """
        if not fold_records:
            return []
        rows = await self._read_all_messages(session_id)
        ordered: list[dict] = []
        seen: set[str] = set()
        for _lineno, row in rows:
            if row.get("type") != "task_result":
                continue
            tid = str(row.get("task_id") or "")
            if not tid or tid in seen:
                continue
            seen.add(tid)
            ordered.append(
                {
                    "task_id": tid,
                    "description": str(row.get("description") or ""),
                    "result": str(row.get("result") or ""),
                    "created_at": str(row.get("created_at") or ""),
                }
            )
        if not ordered:
            return []
        position = {entry["task_id"]: i for i, entry in enumerate(ordered)}
        covered: set[str] = set()
        for record in fold_records:
            coverage = record.get("coverage") or {}
            src = str((coverage.get("from") or {}).get("task_id") or "")
            dst = str((coverage.get("to") or {}).get("task_id") or "")
            start, end = position.get(src), position.get(dst)
            if start is None or end is None:
                continue
            if start > end:
                start, end = end, start
            covered.update(entry["task_id"] for entry in ordered[start : end + 1])
        entries = [entry for entry in ordered if entry["task_id"] in covered]
        limit = max(1, int(self._config.task_index_max_entries))
        return entries[-limit:]

    def _build_task_index_message(self, entries: list[dict]) -> ChatMessage | None:
        """把任务索引渲染成一条独立消息（紧跟折叠记录之后）。

        行内容全部来自既有 ``description`` / ``result`` / ``created_at``，同一批
        条目必须始终产出同一字节串（缓存前缀稳定）。
        """
        if not entries:
            return None
        desc_chars = max(1, int(self._config.task_index_desc_chars))
        result_chars = max(1, int(self._config.task_index_result_chars))
        lines = ["## 任务索引（已折叠，可用 recall_task_detail 回溯细节）"]
        for entry in entries:
            created = self._format_speak_time(str(entry.get("created_at") or ""))
            description = truncate_text(
                str(entry.get("description") or "").replace("\n", " "), desc_chars
            )
            result = truncate_text(
                str(entry.get("result") or "").replace("\n", " "), result_chars
            )
            head = " ".join(part for part in (created, description) if part)
            line = f"- {head}" if head else "- (无描述)"
            if result:
                line += f" → {result}"
            lines.append(line)
        return ChatMessage(role="user", content="\n".join(lines))

    async def _collect_task_turns(
        self,
        records: list[tuple[int, dict]],
        current_task_id: str,
        cursor: dict,
    ) -> tuple[list[dict], int, int]:
        """把游标起的会话消息流还原成任务轮次（时序正排）。

        User 行给出任务顺序与锚点行号，task_result 行给出结论/描述/时间；只收录
        已终结（有 task_result）的任务——未成为任务的用户行（斜杠指令、被拒意图）
        不渲染。锚点任务的 loops 按 ``cursor.loop_index`` 过滤；游标落在当前任务
        内部时，已折叠的前若干轮通过 ``current_loop_start`` 交回布局层切片。

        Returns:
            ``(prev_task_turns, current_loop_start, current_anchor_line)``
        """
        user_rows: dict[str, tuple[int, dict]] = {}
        result_rows: dict[str, tuple[int, dict]] = {}
        last_ts: dict[str, str] = {}
        order: list[str] = []
        for lineno, row in records:
            tid = str(row.get("task_id") or "")
            if not tid:
                continue
            ts = str(row.get("ts") or "")
            if ts:
                last_ts[tid] = ts
            if row.get("type") == "task_result":
                result_rows.setdefault(tid, (lineno, row))
            elif row.get("role") == "user" and tid not in user_rows:
                user_rows[tid] = (lineno, row)
                order.append(tid)

        cursor_task = str(cursor.get("task_id") or "")
        cursor_loop = int(cursor.get("loop_index", 0) or 0)

        turns: list[dict] = []
        current_loop_start = 0
        current_anchor_line = -1
        for tid in order:
            anchor_line, user_row = user_rows[tid]
            if tid == current_task_id:
                # 当前任务由布局层 [K+1]/[K+2..] 单独渲染，不进前序轮次
                current_anchor_line = anchor_line
                if cursor_task == tid:
                    current_loop_start = cursor_loop
                continue
            if tid not in result_rows and tid != cursor_task:
                continue  # 未终结且非锚点任务：没有可渲染的结论
            result_line, tr = result_rows.get(tid, (-1, {}))
            workspace_id = str(
                tr.get("workspace_id") or user_row.get("workspace_id") or ""
            )
            loops = await self._get_task_loops(tid, workspace_id)
            if cursor_task == tid and cursor_loop > 0:
                # 游标落在本任务内部：loop_index < cursor_loop 的轮次已并入折叠记录
                loops = [
                    lp for lp in loops if int(lp.get("loop_index", 0) or 0) >= cursor_loop
                ]
            turns.append(
                {
                    "task_id": tid,
                    "description": str(
                        tr.get("description") or user_row.get("content") or ""
                    ),
                    "result": str(tr.get("result") or ""),
                    # 任务创建时间（= 用户发言时间），用于回灌时还原与实时组装
                    # 一致的「【用户消息】（发言时间）」形态
                    "created_at": str(tr.get("created_at") or user_row.get("ts") or ""),
                    # 完成时间：task_result 行的 ts（= 完成时间）；失败任务没有该行，
                    # 回退到区间内最后一条带该 task_id 的行的 ts（Round 分区的
                    # 「尾-起」间隔口径，见 capability/context/rounds.py）
                    "finished_at": str(tr.get("ts") or last_ts.get(tid) or ""),
                    "workspace_id": workspace_id,
                    "msg_line": result_line,
                    "anchor_line": anchor_line,
                    "loops": loops,
                    # 系统触发行（主动消息/定时触发）回灌时渲染成【系统触发】而非
                    # 【用户消息】：其 content 是指令，不是用户说的话
                    "message_type": str(user_row.get("message_type") or ""),
                }
            )
        return turns, current_loop_start, current_anchor_line

    async def _read_messages_from_anchor(
        self, session_id: str, cursor: dict
    ) -> list[tuple[int, dict]] | None:
        """读取游标起（**含锚点行**）的会话消息；锚点失效时按 task_id 重定位。

        锚点有效 = ``cursor.anchor_line`` 那一行确实是 ``cursor.task_id`` 的 User 行。
        失效场景：会话消息被 archive/rewrite 使行号漂移、锚任务被删。失效后按
        ``task_id`` 反查该任务 User 行重定位（docs/审查与方案/21_上下文压缩目标
        形态.md §2）；也查不到才返回 None 表示需冷启动。重定位成功会就地更新
        ``cursor["anchor_line"]``。
        """
        anchor_line = cursor.get("anchor_line")
        task_id = str(cursor.get("task_id") or "")
        if not task_id or not isinstance(anchor_line, int) or anchor_line < 0:
            return None
        try:
            records = await self._storage.get_messages_from_indexed(session_id, anchor_line)
        except Exception as e:
            logger.debug("[Context] 游标区间读取异常，本次冷启动: %s", e)
            return None
        if records and self._is_user_anchor(records[0], anchor_line, task_id):
            return records

        relocated = await self._find_user_message_line(session_id, task_id)
        if relocated is None:
            logger.info(
                "[Context] 游标锚点失效且无法按 task_id 重定位（line=%s task=%s），本次冷启动",
                anchor_line,
                task_id,
            )
            return None
        try:
            records = await self._storage.get_messages_from_indexed(session_id, relocated)
        except Exception as e:
            logger.debug("[Context] 游标重定位读取异常，本次冷启动: %s", e)
            return None
        if not records or not self._is_user_anchor(records[0], relocated, task_id):
            logger.info(
                "[Context] 游标重定位后锚点仍无效（task=%s line=%s），本次冷启动",
                task_id,
                relocated,
            )
            return None
        cursor["anchor_line"] = relocated
        logger.info(
            "[Context] 游标锚点重定位: task=%s line=%s→%s", task_id, anchor_line, relocated
        )
        return records

    @staticmethod
    def _is_user_anchor(record: tuple[int, dict], expected_line: int, task_id: str) -> bool:
        """校验 ``(行号, 行)`` 是否为 ``task_id`` 的 User 锚点行。"""
        line, row = record
        return (
            line == expected_line
            and row.get("role") == "user"
            and str(row.get("task_id") or "") == task_id
        )

    async def _find_user_message_line(self, session_id: str, task_id: str) -> int | None:
        """按 task_id 反查该任务 User 行的行号（锚点失效兜底，全量扫描）。"""
        try:
            records = await self._storage.get_messages_from_indexed(session_id, 0)
        except Exception as e:
            logger.debug("[Context] 锚点重定位扫描异常: %s", e)
            return None
        for lineno, row in records:
            if row.get("role") == "user" and str(row.get("task_id") or "") == task_id:
                return lineno
        return None

    async def _read_all_messages(self, session_id: str) -> list[tuple[int, dict]]:
        """冷启动（无游标/锚点失效）：从会话流起点全量装载。

        不做有界滑窗——滑窗每轮换掉轮次区头部，使 KV Cache 断裂点恒定停在
        轮次区开头；全量装载后立即由 S0 折叠收敛（docs/审查与方案/21_上下文
        压缩目标形态.md §5）。
        """
        try:
            return await self._storage.get_messages_from_indexed(session_id, 0)
        except Exception as e:
            logger.debug("Failed to load session context: %s", e)
            return []

    async def _get_task_loops(self, task_id: str, workspace_id: str) -> list[dict]:
        """读已完成任务的 loops（扁平 dict 形态），带 LRU 缓存。

        缓存安全性：本方法只用于会话消息中已有 task_result 记录的任务，即已
        终结、loops 不再增长的任务；当前任务自身的 loops 直接用内存中的
        task.agent_loops，不走此路径。未缓存时每个任务仅读 2 个文件一次。
        workspace_id 来自 task_result 消息自带字段（按已知工作区直读任务）。
        """
        if not task_id or not workspace_id:
            return []
        cache = self._loops_cache
        if task_id in cache:
            cache.move_to_end(task_id)
            return cache[task_id]
        try:
            task_with_loops = await self._storage.get_task_with_loops(task_id, workspace_id)
        except Exception as e:
            logger.debug("Failed to load loops for task %s: %s", task_id, e)
            return []  # 失败不入缓存，下轮重试
        loops = (
            [self._shape_loop(loop, task_id) for loop in task_with_loops.agent_loops]
            if task_with_loops and task_with_loops.agent_loops
            else []
        )
        cache[task_id] = loops
        cache.move_to_end(task_id)
        while len(cache) > max(1, self._config.loops_cache_max_tasks):
            cache.popitem(last=False)
        return loops

    async def get_task_total_loops(self, task_id: str, workspace_id: str) -> int:
        """读已完成任务的 ``execution_summary.total_loops``（chat 的 form 判定用）。

        只读摘要、不读 loops：``agent_loops`` 不落任务元数据（见
        ``src/crescent/models/task.py``），判定只能依赖持久化到盘上的摘要字段。

        Returns:
            总轮数；任务文件缺失/读取失败返回 ``-1``（未知，调用方按 chat 处理）。
            只在成功时入缓存（任务已终结，loops 不再增长），失败不入缓存下轮重试。
        """
        if not task_id or not workspace_id:
            return -1
        cached = self._total_loops_cache.get(task_id)
        if cached is not None:
            return cached
        try:
            task_with_loops = await self._storage.get_task_with_loops(task_id, workspace_id)
        except Exception as e:
            logger.debug("Failed to load summary for task %s: %s", task_id, e)
            return -1
        summary = getattr(task_with_loops, "execution_summary", None) if task_with_loops else None
        if summary is None:
            return -1
        total = int(getattr(summary, "total_loops", 0) or 0)
        self._total_loops_cache[task_id] = total
        while len(self._total_loops_cache) > max(1, self._config.loops_cache_max_tasks):
            self._total_loops_cache.pop(next(iter(self._total_loops_cache)))
        return total

    @staticmethod
    def _shape_loop(loop, task_id: str) -> dict:
        """AgentLoop → 回灌用扁平 dict（与前端共用单点映射，额外标 task 归属）。

        统一走 agent_loop_to_dict：旧实现在此手写一份，遗漏 executes/summary 字段，
        导致前序任务的单轮多工具回灌时只能看到首条调用。
        """
        data = agent_loop_to_dict(loop)
        data["_task_id"] = task_id
        return data

    def build_units(
        self, session_ctx: dict | None, prev_task_turns: list, task: Task
    ) -> tuple[list[ContextUnit], dict[str, dict]]:
        """把装载结果摊平成 unit 流（粒度 = 任务 × 轮次，时序正排）。

        task / chat 两模式共用同一套 unit，差异只在**折叠边界的选法**（task =
        尾部 ``keep_min_loops`` 个 unit；chat = Round 保护窗与 loop 硬下限取更早者）。

        Returns:
            ``(units, task_facts)``——``task_facts`` 供折叠素材拼「【任务 x】描述」。
        """
        ctx = session_ctx or {}
        units: list[ContextUnit] = []
        task_facts: dict[str, dict] = {}
        for turn in prev_task_turns:
            tid = turn.get("task_id", "")
            try:
                msg_line = int(turn.get("msg_line", -1))
            except (TypeError, ValueError):
                msg_line = -1
            try:
                anchor_line = int(turn.get("anchor_line", -1))
            except (TypeError, ValueError):
                anchor_line = -1
            task_facts[tid] = {
                "description": str(turn.get("description", ""))[:80],
                "result": str(turn.get("result", ""))[:120],
                "msg_line": msg_line,
                "anchor_line": anchor_line,
                # 任务所属工作区：chat 的 form 判定要去读任务的 execution_summary 元数据
                "workspace_id": str(turn.get("workspace_id", "") or ""),
                # 该任务的 NOTE（关键结论）集合：折叠时作为「关键结论时间线」
                # 的原文来源（决策：NOTE 不进普通上下文，只在折叠时沉淀）
                "notes": [
                    str(lp.get("summary", "") or "").strip()
                    for lp in (turn.get("loops") or [])
                    if str(lp.get("summary", "") or "").strip()
                ],
            }
            for loop in turn.get("loops", []) or []:
                units.append(
                    ContextUnit(
                        task_id=tid,
                        loop_index=int(loop.get("loop_index", 0) or 0),
                        is_current_task=False,
                        tokens=self._estimate_loop_tokens(loop),
                        text=self._unit_text(loop),
                        msg_line=msg_line,
                        anchor_line=anchor_line,
                    )
                )
        try:
            current_anchor_line = int(ctx.get("current_anchor_line", -1))
        except (TypeError, ValueError):
            current_anchor_line = -1
        for loop in self._kept_current_loops(task, session_ctx):
            units.append(
                ContextUnit(
                    task_id=task.task_id,
                    loop_index=int(getattr(loop, "loop_index", 0) or 0),
                    is_current_task=True,
                    tokens=self._estimate_loop_tokens(loop),
                    text=self._unit_text(loop),
                    anchor_line=current_anchor_line,
                )
            )
        return units, task_facts

    def make_plan(
        self,
        *,
        session_ctx: dict | None,
        task: Task,
        units: list[ContextUnit],
        task_facts: dict[str, dict],
        total_tokens: int,
        floor_index: int,
        target_ratio: float | None = None,
    ) -> ContextPlan:
        """按给定折叠边界产出规划（仅描述事实，不删内容）。

        Args:
            floor_index: 下标 ``>= floor_index`` 的 unit 受保护、不可折叠；
                ``<= 0`` 表示全部可折。
            target_ratio: 折叠目标线比例；缺省用 ``compress_target_ratio``
                （chat 模式传 ``chat_fold_target_ratio``）。
        """
        cfg = self._config
        ctx = session_ctx or {}
        floor_index = max(0, min(int(floor_index), len(units)))
        ratio = cfg.compress_target_ratio if target_ratio is None else float(target_ratio)
        return ContextPlan(
            session_id=task.session_id,
            units=units,
            fold_candidates=list(units[:floor_index]),
            cursor=dict(ctx.get("cursor") or {}),
            total_tokens=total_tokens,
            history_tokens=sum(u.tokens for u in units),
            trigger_tokens=int(cfg.token_budget * cfg.compress_trigger_ratio),
            target_tokens=int(cfg.token_budget * ratio),
            fold_records=[
                FoldRecord.from_dict(r) for r in (ctx.get("fold_records") or [])
            ],
            task_index=list(ctx.get("task_index") or []),
            task_facts=task_facts,
        )

    def _build_plan(
        self,
        session_ctx: dict | None,
        prev_task_turns: list,
        task: Task,
        total_tokens: int,
    ) -> ContextPlan:
        """产出详细区规划（仅描述事实，不删内容）。

        unit 粒度 = （任务, 轮次），时序正排。可折叠前缀 = 尾部 ``keep_min_loops``
        个 unit 之前的全部 unit（S0 的「保留 n 个活 loop、跨 task 回溯」规则，
        docs/审查与方案/上下文压缩目标形态.md §4.2）——当前任务的轮次同样可折
        （长任务可在任务内部起止折叠），只有这 n 轮的活窗受保护。
        """
        cfg = self._config
        units, task_facts = self.build_units(session_ctx, prev_task_turns, task)
        protect = min(cfg.keep_min_loops, len(units))
        return self.make_plan(
            session_ctx=session_ctx,
            task=task,
            units=units,
            task_facts=task_facts,
            total_tokens=total_tokens,
            floor_index=len(units) - protect,  # 下标 >= floor_index 的 unit 受保护
        )

    def _unit_text(self, loop) -> str:
        """将单个 loop 压缩为折叠记录的输入文本（调用/结果/结论各取前段）。

        thinking 不进入折叠素材：它由 reasoning_content 承载，不回灌 LLM 上下文
        （见 _render_loop_assistant_message）。仅用于生成折叠记录正文，不进入上下文
        本身；总量由调用方 fold_input_max_chars 控制。NOTE 不作为正文素材——它是
        会话级持久集合，只渲染在上下文尾部（见 docs/审查与方案/上下文压缩目标形态.md §8.3）。
        """
        if isinstance(loop, dict):
            result = str(loop.get("result", ""))
            executes = loop.get("executes") or []
            if not executes and loop.get("tool_name"):
                executes = [loop]
            loop_idx = loop.get("loop_index", 0)
            task_id = loop.get("_task_id", "")
        else:
            thinking_dict = loop.thinking if isinstance(loop.thinking, dict) else {}
            result = str(thinking_dict.get("result", ""))
            executes = loop_executes(loop)
            loop_idx = getattr(loop, "loop_index", 0)
            task_id = ""

        parts = [f"[Loop {loop_idx}{'|' + task_id if task_id else ''}]"]
        for ex in executes:
            tool_name = str(ex.get("tool_name", ""))
            args_text = format_params_smart(tool_name, ex.get("tool_params") or {})
            parts.append(f"调用: {tool_name}({args_text})")
            parts.append(f"结果: {truncate_text(str(ex.get('tool_result', '')), 200)}")
        if result:
            parts.append(f"本轮结论: {truncate_text(result, 200)}")
        return " ".join(parts)

    @staticmethod
    def _estimate_loop_tokens(loop) -> int:
        """估算单个 loop 的 token 占用。

        单轮可能包含多个工具调用，全部执行记录都要计入——只算首条会严重低估，
        导致压缩触发过晚。NOTE 不计入：它不在普通上下文里渲染。
        thinking 不计入：它由 reasoning_content 承载、不回灌上下文。
        """
        if isinstance(loop, dict):
            # 从 task_loop 回灌的扁平格式（agent_loop_to_dict 输出）
            executes = loop.get("executes") or []
            tool_text = "".join(str(ex.get("tool_result", "")) for ex in executes)
            if not executes:
                tool_text = str(loop.get("tool_result", ""))
            text = loop.get("result", "") + tool_text
        else:
            # AgentLoop 对象
            thinking_dict = loop.thinking if isinstance(loop.thinking, dict) else {}
            text = thinking_dict.get("result", "")
            text += "".join(
                str(ex.get("tool_result", "")) for ex in loop_executes(loop)
            )
        return estimate_tokens(text)

    def _build_detail_loop_messages(self, detail_loops: list, dialect=None) -> list[ChatMessage]:
        """将详细区 loops 渲染为 assistant + user 消息对（append-only）。

        每个 loop 拆分为：
          - assistant: **本轮全部**工具调用意图（单轮可能多个）
          - user: 本轮全部工具执行结果（合并为一条，按 `#k/N` 编号）

        结果必须合并成**一条** user 消息：ContextBuilder 要求 user/assistant
        严格交替，一个 loop 拆成 N 条 user 会破坏该不变量。

        **native 方言**（设计大纲 §4.5）：一轮 → 1 条 `assistant`
        （content=summary/result 标签文本 + `tool_calls` 结构化调用）+ N 条
        `role:"tool"` 消息（tool_call_id 对应）。不得合并成一条 user 消息。
        """
        if dialect is None:
            dialect = self._resolve_tool_dialect()
        if dialect is not None and dialect.name == "native":
            return self._build_detail_loop_messages_native(detail_loops, dialect)

        messages: list[ChatMessage] = []

        for i, loop in enumerate(detail_loops):
            (
                loop_idx,
                task_id,
                _summary_text,
                result_text,
                executions,
                result_finish,
            ) = self._split_loop_for_render(loop, i)

            # 轮次标注（含 task 归属）— 仅保留在工具结果消息中，避免 LLM 模仿标注格式
            loop_label = f"[Loop {loop_idx} | {task_id}]" if task_id else f"[Loop {loop_idx}]"

            messages.append(
                self._render_loop_assistant_message(
                    dialect, result_text, executions, result_finish
                )
            )
            result_message = self._render_loop_result_message(executions, loop_label)
            if result_message is not None:
                messages.append(result_message)

        return messages

    @staticmethod
    def _split_loop_for_render(
        loop: Any, i: int
    ) -> tuple[Any, str, str, str, list[dict[str, Any]], bool | None]:
        """归一化 loop 的两种来源形态，返回渲染所需的各字段。

        支持 AgentLoop 对象 或 dict（`_shape_loop` 经 agent_loop_to_dict 产出）。
        返回 (loop_idx, task_id, summary_text, result_text, executions, result_finish)。
        thinking 不参与渲染（reasoning_content 不回灌历史）。

        `result_finish` 必须一路透传到 `render_result`：回灌的 assistant 消息要与
        实时生成时**字节一致**（实时那条是 `[[ANSWER finish=N]]`，回灌若退化成裸
        `[[ANSWER]]`，模型会以为自己的标注从未生效，也让该段前缀缓存白白失效）。
        """
        if isinstance(loop, dict):
            executes = loop.get("executes") or []
            if executes:
                executions = list(executes)
            elif loop.get("tool_name"):
                executions = [
                    {
                        "tool_name": loop.get("tool_name", ""),
                        "tool_params": loop.get("tool_params", {}),
                        "tool_result": loop.get("tool_result", ""),
                    }
                ]
            else:
                executions = []
            raw_finish = loop.get("result_finish")
            if raw_finish is None:
                # 兜底：手工构造的 dict 可能只带 thinking 段
                thinking_of_dict = loop.get("thinking")
                if isinstance(thinking_of_dict, dict):
                    raw_finish = thinking_of_dict.get("result_finish")
            return (
                loop.get("loop_index", i + 1),
                loop.get("_task_id", ""),
                loop.get("summary", ""),
                loop.get("result", ""),
                executions,
                raw_finish if isinstance(raw_finish, bool) else None,
            )
        thinking_dict = loop.thinking if isinstance(loop.thinking, dict) else {}
        raw_finish = thinking_dict.get("result_finish")
        return (
            loop.loop_index if loop.loop_index else i + 1,
            "",
            getattr(loop, "summary", "") or "",
            thinking_dict.get("result", ""),
            loop_executes(loop),
            raw_finish if isinstance(raw_finish, bool) else None,
        )

    @staticmethod
    def _render_loop_assistant_message(
        dialect: Any,
        result_text: str,
        executions: list[dict[str, Any]],
        result_finish: bool | None = None,
    ) -> ChatMessage:
        """assistant 消息 — 按期望的方言输出格式渲染（few-shot 示范），
        避免纯文本格式被多轮后的 LLM 模仿导致输出漂移。

        thinking 不回灌历史区：它以 reasoning_content 承载，且 OpenAI 兼容端点
        不接受把推理内容当作 assistant content 回传；结构化字段仅用于展示/审计。

        `executions` 非空时**不渲染 result_text**（那轮的历史形态只有工具调用）：
        于是「带工具轮的过程说明」不进上下文，只有无工具轮的答复会以
        `render_result` 回灌。`result_finish` 用于让回灌形态与实时生成一致。
        """
        assistant_parts: list[str] = []
        # NOTE 不回灌历史区：它只渲染在上下文尾部的 NOTE 池，
        # 避免 NOTE 落在前缀区导致跨任务重建时缓存失效
        if executions:
            # few-shot 示范按当前方言渲染，与生成侧格式保持一致
            for ex in executions:
                assistant_parts.append(
                    dialect.render_tool_call(
                        ex.get("tool_name", ""), ex.get("tool_params", {})
                    )
                )
        elif result_text:
            assistant_parts.append(
                dialect.render_result(result_text, finish=result_finish)
            )
        return ChatMessage(role="assistant", content="\n".join(assistant_parts))

    def _render_loop_result_message(
        self, executions: list[dict[str, Any]], loop_label: str
    ) -> ChatMessage | None:
        """user 消息（工具结果）：先将写类工具的负载参数摘要化（持久化仍是全量），
        再按预算头尾截取（尾部保留工具的行范围/续读指引等元信息）。
        多调用时预算按条均摊，保证每条结果都可见——后面几条被完全截断
        会让对应的调用白发。无有效结果时返回 None。
        """
        if not executions:
            return None
        per_call_budget = self._per_call_result_budget(len(executions))
        blocks: list[str] = []
        multi = len(executions) > 1
        for k, ex in enumerate(executions, start=1):
            tool_result = ex.get("tool_result", "")
            if not tool_result:
                continue
            summarized = summarize_call_line(
                ex.get("tool_name", ""), ex.get("tool_params", {}), tool_result
            )
            result_preview = truncate_text(summarized, per_call_budget)
            # 编号是 LLM 把结果与调用对应起来的唯一依据，顺序不可变
            label = (
                f"[工具结果 {loop_label} #{k}/{len(executions)}]"
                if multi
                else f"[工具结果 {loop_label}]"
            )
            blocks.append(f"{label}\n{result_preview}")
        if not blocks:
            return None
        return ChatMessage(role="user", content="\n\n".join(blocks))

    def _build_detail_loop_messages_native(
        self, detail_loops: list, dialect
    ) -> list[ChatMessage]:
        """native 方言回灌（设计大纲 §4.5）：一轮 → 1 条 assistant + N 条 tool。

        - assistant: content=summary/result 标签文本，`tool_calls`=结构化调用
          （OpenAI 格式 [{id, type, function:{name, arguments}}]）；
        - 每条 execute 对应 1 条 `role:"tool"` 消息（tool_call_id 配对，content
          为截断后的结果文本）；**不得合并成一条 user 消息**。
        - 消息交替规则按协议分支：native 使用合法的 assistant/tool 配对，
          不以严格 user/assistant 交替为约束。
        """
        messages: list[ChatMessage] = []
        for i, loop in enumerate(detail_loops):
            if isinstance(loop, dict):
                loop_idx = loop.get("loop_index", i + 1)
                result_text = loop.get("result", "")
                raw_finish = loop.get("result_finish")
                if raw_finish is None:
                    thinking_of_dict = loop.get("thinking")
                    if isinstance(thinking_of_dict, dict):
                        raw_finish = thinking_of_dict.get("result_finish")
                executes = loop.get("executes") or []
                if not executes and loop.get("tool_name"):
                    executes = [
                        {
                            "tool_name": loop.get("tool_name", ""),
                            "tool_params": loop.get("tool_params", {}),
                            "tool_result": loop.get("tool_result", ""),
                        }
                    ]
            else:
                loop_idx = loop.loop_index if loop.loop_index else i + 1
                thinking_dict = loop.thinking if isinstance(loop.thinking, dict) else {}
                result_text = thinking_dict.get("result", "")
                raw_finish = thinking_dict.get("result_finish")
                executes = loop_executes(loop)
            # 与 `_split_loop_for_render` 同一语义：finish 必须原样带到 render_result，
            # 回灌形态与实时生成保持字节一致。
            result_finish = raw_finish if isinstance(raw_finish, bool) else None

            # assistant：content = 语义标签文本（无工具示范，API tools 声明承担）
            # thinking 不回灌历史区：见 _render_loop_assistant_message
            assistant_parts: list[str] = []
            tool_calls: list[dict] = []
            if executes:
                for k, ex in enumerate(executes, start=1):
                    tool_name = ex.get("tool_name", "")
                    if not tool_name:
                        continue
                    call_id = ex.get("tool_call_id") or f"call_{loop_idx}_{k}"
                    raw = ex.get("raw_arguments")
                    if not raw:
                        try:
                            raw = json.dumps(
                                ex.get("tool_params", {}), ensure_ascii=False
                            )
                        except (TypeError, ValueError):
                            raw = "{}"
                    tool_calls.append(
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": tool_name, "arguments": raw},
                        }
                    )
            elif result_text:
                assistant_parts.append(
                    dialect.render_result(result_text, finish=result_finish)
                )
            assistant_msg = ChatMessage(role="assistant", content="\n".join(assistant_parts))
            if tool_calls:
                assistant_msg.tool_calls = tool_calls
            messages.append(assistant_msg)

            # tool 消息：每条 execute 一条（tool_call_id 配对，预算按条均摊）
            if executes:
                per_call_budget = self._per_call_result_budget(len(executes))
                for k, ex in enumerate(executes, start=1):
                    tool_result = ex.get("tool_result", "")
                    if not tool_result:
                        continue
                    tool_call_id = ex.get("tool_call_id") or f"call_{loop_idx}_{k}"
                    summarized = summarize_call_line(
                        ex.get("tool_name", ""), ex.get("tool_params", {}), tool_result
                    )
                    result_preview = truncate_text(summarized, per_call_budget)
                    messages.append(
                        ChatMessage(
                            role="tool",
                            content=result_preview,
                            tool_call_id=tool_call_id,
                        )
                    )

        return messages

    def _per_call_result_budget(self, call_count: int) -> int:
        """单条工具结果的字符预算（多调用时按条均摊，带下限）。

        单调用时保持原预算；多调用时按条均摊，避免 N 条结果各自吃满预算
        把本轮上下文撑爆（R4），同时设下限防止均摊后过短。
        """
        total = self._config.tool_result_max_chars
        if call_count <= 1:
            return total
        return max(total // call_count, MIN_TOOL_RESULT_CHARS_PER_CALL)

    def _build_prev_task_messages(self, prev_task_turns: list, dialect=None) -> list[ChatMessage]:
        """将前序任务轮次渲染为真实消息对（时序正排，user/assistant 严格交替）。

        每个轮次：user:任务输入 → 详细区 loops（assistant + 工具结果）→ assistant:最终回复结论。
        不再接受 skip_loops 参数：被折叠的内容已由游标排除在加载集合之外，
        不需要在这里“保留轮次骨架但隐去部分 loop”（那会反复改变已渲染前缀）。

        用户输入统一渲染为「【用户消息】（发言时间）+ 内容」，与当前任务
        实时组装的字节形态一致（见 _build_messages [K+1]），任务切换时
        该消息的前缀缓存不失效。
        """
        if dialect is None:
            dialect = self._resolve_tool_dialect()
        messages: list[ChatMessage] = []
        for turn in prev_task_turns:
            description = turn.get("description", "")
            if description:
                created_at = turn.get("created_at", "")
                message_type = str(turn.get("message_type") or "")
                if self._is_system_trigger_row(message_type):
                    # 系统触发轮次：content 是「系统给 agent 的指令」而非用户发言，
                    # 渲染成【系统触发】，避免模型把触发指令记成用户说过的话
                    messages.append(
                        ChatMessage(
                            role="system",
                            content=self._render_system_trigger_message(
                                TRIGGER_TYPE_BY_MESSAGE_TYPE[message_type],
                                description,
                                created_at,
                            ),
                        )
                    )
                    continue
                # 与当前任务实时组装共用渲染（【用户消息】+ 发言时间），
                # 任务切换时字节一致，前缀缓存不失效
                messages.append(
                    ChatMessage(
                        role="user",
                        content=self._render_user_message(description, created_at),
                    )
                )

            kept_loops: list = list(turn.get("loops", []) or [])
            messages.extend(self._build_detail_loop_messages(kept_loops, dialect))

            # 收尾结论：最后保留的 loop 已渲染最终回复段时跳过，避免重复注入
            result = turn.get("result", "")
            if result and (not kept_loops or not self._loop_has_final_result(kept_loops[-1])):
                result_text = truncate_text(result, self._config.prev_result_max_chars)
                # finish=True：这条就是该任务的交付物（`_finalize_task` 取值链的产物），
                # 标注 Y 与它作为「前序任务结论」的身份一致；不标会让历史里出现
                # 一堆裸 [[ANSWER]]，模型会以为自己从不标注 finish。
                messages.append(
                    ChatMessage(
                        role="assistant",
                        content=dialect.render_result(result_text, finish=True),
                    )
                )
        return messages

    @staticmethod
    def _loop_has_final_result(loop) -> bool:
        """判断 loop 是否为最终结果输出轮（渲染最终回复段、无工具调用）。"""
        if isinstance(loop, dict):
            return bool(loop.get("result")) and not loop.get("tool_name")
        thinking_dict = loop.thinking if isinstance(loop.thinking, dict) else {}
        has_result = bool(thinking_dict.get("result"))
        has_tool = bool(loop.execute and loop.execute.get("tool_name"))
        return has_result and not has_tool

    async def _build_tail_message(
        self,
        task: Task,
        dynamic_tool_instruction: str,
        skip_session_level: bool = False,
        dialect=None,
    ) -> str:
        """构建尾部消息（每轮重生成，合并为一条）。

        包含：Pinned 结论（会话级）+ 动态工具 + 当前时间 + 增量记忆通知 + 格式提醒。
        会话历史已由 _build_prev_task_messages 渲染为真实消息轮次，尾部不再承载。
        平台/shell 提示不在此注入：command_executor 的 description 已含动态
        _SHELL_DESC（按 platform.system() 分支），schema 层即始终可见。
        skip_session_level=True（子 Agent）：跳过会话级内容（Pinned / 增量记忆）。
        """
        if dialect is None:
            dialect = self._resolve_tool_dialect()
        parts: list[str] = []

        # ── NOTE 池（会话级、跨任务持久；见 append_note） ──
        # NOTE 只在尾部渲染：不参与普通上下文/历史回灌，池变化不影响前缀缓存
        note_pool: list[dict] = []
        if task.session_id and not skip_session_level:
            note_pool = await self._load_note_pool(task.session_id)
        if note_pool:
            parts.append(self._render_note_pool_block(note_pool))

        # ── 动态工具 ──
        if dynamic_tool_instruction:
            parts.append(dynamic_tool_instruction)

        # ── 当前时间 ──
        now = datetime.now()
        time_str = now.strftime("%Y年%m月%d日 %H:%M:%S %A")
        parts.append(f"## 当前时间\n\n{time_str}")

        # ── 增量记忆通知（Phase 4；子 Agent 跳过） ──
        # 用户级记忆在本工作区不可见时，只报告工作区级增量（否则等于绕过了可见性）
        if skip_session_level:
            incremental_notice = ""
        else:
            user_memory_visible = await self._is_user_memory_visible(task.workspace_id)
            incremental_notice = self._check_incremental_memory(
                task.user_id,
                "" if user_memory_visible else task.workspace_id,
            )
        if incremental_notice:
            parts.append(incremental_notice)

        # ── NOTE 池满提示（引导模型先合并、再决定是否新增，而非无限追加） ──
        max_notes = max(1, self._config.pinned_max_count)
        if note_pool and len(note_pool) >= max_notes:
            replace_example = dialect.render_summary(
                "（合并后的关键结论）", pin_replace=0
            )
            # 批量合并示范：把两条并成一条（-2 +1），池子才有空位给新主题
            merge_example = dialect.render_summary(
                "（两条合并成一条的关键结论）", pin_replace=[0, 1]
            )
            parts.append(
                f"## ⚠️ NOTE 池已满（{len(note_pool)}/{max_notes}）——先合并，再决定是否新增\n"
                "写 NOTE 之前，先逐条对照上面的池子按【主题】查重：\n"
                "- 同一个人 / 同一件物 / 同一个计划 / 同一件事的两条结论，即使措辞不同、"
                "时间写得粗一点细一点（例如「下周去蟹仙楼」与「10/23 下班去吃蟹」），"
                "都算同一条；\n"
                "- 命中重复就把它改写成合并后的版本（双方事实都保留，≤50字）：\n"
                f"  · 只涉及一条时，用 pin_replace 指到它的编号（0 最旧），例如：\n"
                f"{replace_example}\n"
                "  · 涉及多条时，把它们的编号一起列进 pin_replace（逗号分隔）——"
                "内容写到最小编号位，其余编号删除，池子腾出空位，例如：\n"
                f"{merge_example}\n"
                "- 只有确实全新的主题才直接输出新 NOTE；直接追加会淘汰最旧的 0 号，"
                "该条结论就丢了。\n"
                "- 已在「用户记忆」「工作区记忆」里的事实不必再进池子；"
                "与池中某条一字不差的 NOTE 会被系统直接丢弃。"
            )

        # ── 工具调用预算警告（Nudge 机制）──
        nudge = self._check_tool_overuse(task)
        if nudge:
            parts.append(nudge)

        # ── 循环守卫标记（读上一轮 loop：软警告 → 强制停止提示）──
        last_loop = task.agent_loops[-1] if task.agent_loops else None
        if last_loop is not None and last_loop.stuck_warning:
            parts.append(self._render_stuck_warning_block(last_loop))
        if last_loop is not None and last_loop.force_stop:
            parts.append(self._render_force_stop_block(last_loop, dialect))

        # ── 格式提醒（全部段落按当轮方言渲染，示例与要求格式同源） ──
        parts.append(self._render_format_reminder(task, dialect))

        return "\n\n---\n\n".join(parts)

    def _render_note_pool_block(self, pool: list[dict[str, Any]]) -> str:
        """渲染 NOTE 池（编号从 0 起、0 最旧，供 pin_replace 引用）。"""
        max_notes = max(1, self._config.pinned_max_count)
        lines = [f"## 关键结论（NOTE 池 {len(pool)}/{max_notes}）"]
        for idx, entry in enumerate(pool):
            loop_idx = entry.get("loop_index", "?")
            content = entry.get("content", "")
            lines.append(f"{idx}. [Loop {loop_idx}] {content}")
        return "\n".join(lines)

    @staticmethod
    def _render_stuck_warning_block(loop: AgentLoop) -> str:
        """循环守卫软警告（疑似循环：先警告，给模型自行收敛的机会）。"""
        return (
            f"\n\n## ⚠️ [系统提示] 疑似重复调用\n\n"
            f"{loop.stuck_warning}\n\n"
            f"若所需信息已在上述工具结果中，请直接继续任务或输出最终回复；"
            f"若确需重新获取，请调整参数（如路径、查询词）后再调用。\n"
        )

    @staticmethod
    def _render_force_stop_block(loop: AgentLoop, dialect: Any) -> str:
        """强制停止提示（上一轮检测到循环，本轮禁止再调用工具）。"""
        reason = loop.force_stop_reason or "repeat"
        if reason == "failure":
            reason_text = (
                "系统检测到工具已连续多次执行失败，继续重复相同的调用不会成功。\n\n"
                "**请勿再重复相同的调用**：改用其他方法（换工具、换参数、"
                "换思路）重试一次；若确实无法完成，请如实说明遇到的错误。"
            )
        elif reason == "overuse":
            reason_text = (
                "系统检测到单个工具的调用次数已超出上限，任务疑似陷入循环。\n\n"
                "**请立即停止调用任何工具**，基于已有信息输出最终回复。"
            )
        else:
            reason_text = (
                "系统检测到最近多轮工具调用未产生任何新信息"
                "（重复调用且结果相同），任务已陷入循环。\n\n"
                "**请立即停止调用任何工具**，基于以上已收集的工具结果和"
                "对话历史，直接生成面向用户的最终回复。"
            )
        return (
            f"\n\n## [系统强制] 工具调用限制\n\n"
            f"{reason_text}\n\n"
            f"如果已有信息不足以完整回答问题，请如实告知用户当前限制，"
            f"并提供已获取的部分信息。\n\n"
            f"{dialect.render_result_hint()}"
        )

    @staticmethod
    def _render_format_reminder(task: Task, dialect: Any) -> str:
        """格式提醒（全部段落按当轮方言渲染，示例与要求格式同源）。"""
        has_loops = bool(task.agent_loops)
        prefix = "[系统提醒] 请继续处理上述任务。\n\n" if has_loops else "[系统提醒] "
        reminder: str = prefix + dialect.render_instruction(
            "continue" if has_loops else "first"
        )
        return reminder

    def _check_tool_overuse(self, task: Task) -> str:
        """检测网络类工具调用超预算，生成收敛提示（Nudge 机制）。

        参考 Gemini CLI / DeerFlow 的实践：不强制终止，而是向 LLM 注入
        明确的“请基于已有信息回复”提示，给模型自行收敛的机会。
        """
        if not task.agent_loops:
            return ""

        tool_counts: dict[str, int] = {}
        for loop in task.agent_loops:
            if loop.execute:
                name = loop.execute.get("tool_name", "")
                if name in _NUDGE_TOOLS:
                    tool_counts[name] = tool_counts.get(name, 0) + 1

        over_budget = [
            (name, count) for name, count in tool_counts.items() if count >= _TOOL_NUDGE_BUDGET
        ]
        if not over_budget:
            return ""

        lines = ["## ⚠️ 工具调用预算警告"]
        for name, count in over_budget:
            lines.append(f"- {name} 已调用 {count} 次（预算 {_TOOL_NUDGE_BUDGET} 次）")
        lines.append(
            "\n[系统提示] 上述工具已多次调用且未获得实质性新增信息。"
            "请立即基于已有信息组织回复，或更换完全不同的策略，"
            "禁止继续重复相似的调用。"
        )
        logger.info(
            "[Context] Nudge 注入: task=%s, over_budget=%s",
            task.task_id,
            over_budget,
        )
        return "\n".join(lines)

    def _check_incremental_memory(self, user_id: str, workspace_id: str = "") -> str:
        """检测增量记忆并生成通知（Phase 4）。

        当 MemoryStore 版本变化时，将新增记忆注入尾部消息。

        Args:
            workspace_id: 非空时只报告该工作区新增的**工作区级**记忆（工作区不可见
                用户级记忆时用，否则全局记忆会从这条增量通知里漏出去）。
        """
        current_version = self._memory_store.version
        if current_version <= self._last_memory_version:
            return ""

        # 获取增量记忆
        new_entries = self._memory_store.get_new_entries_since(
            self._last_memory_version,
            user_id,
            workspace_id,
        )
        self._last_memory_version = current_version

        if not new_entries:
            return ""

        # 格式化增量记忆通知
        lines = ["## 新增记忆（本轮新增）"]
        for entry in new_entries[:3]:  # 最多显示 3 条
            lines.append(f"- [{entry.type}] {entry.value[:100]}")
        lines.append("\n[提示: 以上记忆在本轮执行中新增，已自动注入上下文]")
        return "\n".join(lines)

    @staticmethod
    def _build_spawn_sub_tasks_instruction(dialect=None) -> str:
        """构建 spawn_sub_tasks 执行原语的工具描述（仅根任务可用）。

        这不是普通工具，而是 TaskAgent 拦截的执行原语。
        LLM 通过工具调用格式表达意图，TaskAgent 在执行层直接处理。
        """
        if dialect is None:
            from crescent.core.tool_dialects import DialectRegistry

            dialect = DialectRegistry.get().resolve(None)
        return (
            "## 子任务派生能力：spawn_sub_tasks\n\n"
            "当任务包含多个可并行的独立子任务时，你可以派生子 Agent 并发执行。\n"
            "子 Agent 会独立运行完整的 AgentLoop（上下文构建 + LLM 调用 + 工具执行），\n"
            "完成后将结果返回给你。\n\n"
            "### spawn_sub_tasks\n"
            "说明: 批量派生多个子 Agent 并发执行独立的子任务。\n"
            "参数:\n"
            "  - agents (array, 必填): 子任务列表，每项包含 goal(任务目标), id(标识符, 可选)\n"
            "  - max_parallel (integer, 可选): 最大并发数，默认 3，上限 5\n"
            "  - timeout_seconds (integer, 可选): 整批超时秒数，默认 180\n\n"
            "示例:\n"
            f"{dialect.render_spawn_example()}\n\n"
            "限制:\n"
            "- 每次最多 5 个子任务\n"
            "- 子任务不能再派生子任务（深度限制 1 层）\n"
            "- 子任务共享你的工具集，可调用任意工具完成任务"
        )

    @staticmethod
    def _build_delegation_instruction(dialect=None) -> str:
        """构建 native 方言的 delegation 语义说明（替代 spawn_sub_tasks 工具）。

        子任务派生不再作为普通工具调用，而是 content 内的独立流式标签
        （与 thinking/summary/result 同体系）。delegation 是异步提交语义：
        提交后当前循环立即结束，不等待子 Agent 结果；子 Agent 全部完成后
        会触发新的汇总循环（设计大纲 §4.3.1）。
        """
        if dialect is None:
            from crescent.core.tool_dialects import DialectRegistry

            dialect = DialectRegistry.get().resolve(None)
        return (
            "## 子 Agent 异步派生能力（delegation）\n\n"
            "当任务包含多个可并行/独立调研的子任务时，你可以通过 delegation 标签"
            "异步派生子 Agent 执行，然后**立即结束当前循环**（不等待结果）。\n"
            "子 Agent 会独立运行完整的 AgentLoop；全部完成后系统会唤醒你进行结果汇总。\n\n"
            "标签格式（与思考/总结标签同体系）：\n"
            f"{dialect.render_spawn_example()}\n\n"
            "参数说明：\n"
            "  - type: 固定为 sub_agent\n"
            "  - agents (array, 必填): 子任务列表，每项包含 goal(任务目标), "
            "id(标识符, 可选), label(标签, 可选)\n"
            "  - max_parallel (integer, 可选): 最大并行数，默认 3，上限 5\n\n"
            "限制：\n"
            "- 每次最多 5 个子任务\n"
            "- 子 Agent 不能再派生子 Agent（深度限制 1 层）\n"
            "- **delegation 是终止性结论**：提交后本轮不再调用其他工具，"
            "由系统在子 Agent 完成后唤醒你进行汇总"
        )

    async def _process_images(self, messages: list[ChatMessage]) -> list[ChatMessage]:
        """根据模型能力处理 image_refs。"""
        if not self._image_storage:
            return messages
        from crescent.capability.context.image_processor import ImageProcessor

        supports_mm = self._supports_multimodal
        if self._llm_engine is not None:
            supports_mm = self._llm_engine.supports_multimodal("agent_loop")
        processor = ImageProcessor(self._image_storage, supports_mm)
        return await processor.process_messages(messages)

    def _estimate_tokens(
        self,
        messages: list[ChatMessage],
        tool_defs: list[dict] | None,
        stable_ctx: StableContext,
        session_history: str,
        task_results: str,
        agent_loop_history: str,
        task: Task,
        dynamic_tool_instruction: str = "",
        environment_context: str = "",
    ) -> tuple[int, dict[str, int]]:
        """估算 token 并返回 breakdown。"""
        total_tokens = sum(estimate_tokens(m.text_content) for m in messages)
        tool_tokens = estimate_tokens(str(tool_defs)) if tool_defs else 0
        dynamic_tool_tokens = (
            estimate_tokens(dynamic_tool_instruction) if dynamic_tool_instruction else 0
        )
        total_tokens += tool_tokens + dynamic_tool_tokens
        breakdown = {
            "system": estimate_tokens(stable_ctx.system_prompt),
            "user_memory": estimate_tokens(stable_ctx.user_memory_text),
            "workspace_memory": estimate_tokens(stable_ctx.workspace_memory_text),
            "environment": estimate_tokens(environment_context),
            "skill": estimate_tokens(stable_ctx.skill_guidance),
            "tools": tool_tokens + dynamic_tool_tokens,
            "session_history": estimate_tokens(session_history),
            "task_results": estimate_tokens(task_results),
            "agent_loops": estimate_tokens(agent_loop_history),
            "user_input": estimate_tokens(task.description),
        }
        return total_tokens, breakdown

    @staticmethod
    def _log_token_breakdown(breakdown: dict[str, int]) -> None:
        """输出 Token 分布详细日志。"""
        logger.debug(
            "[Context] Token 分布: system=%d, user_memory=%d, workspace_memory=%d, "
            "skill=%d, tools=%d, agent_loops=%d, user_input=%d",
            breakdown.get("system", 0),
            breakdown.get("user_memory", 0),
            breakdown.get("workspace_memory", 0),
            breakdown.get("skill", 0),
            breakdown.get("tools", 0),
            breakdown.get("agent_loops", 0),
            breakdown.get("user_input", 0),
        )

    async def _build_stable_context(
        self,
        task: Task,
        slim: bool = False,
        dialect=None,
        memory_exclude_keys: set[str] | None = None,
        related_memory_n: int = 0,
    ) -> StableContext:
        """首次构建 StableContext。

        system_prompt 仅包含 Workspace 级稳定内容（人设 + overlay + 固定工具文档），
        用户记忆/工作区记忆和 Skill 指导存放在独立字段，
        由 _build_task_context 作为 Task 级稳定消息注入。

        slim=True（子 Agent）：跳过用户记忆/工作区记忆/Skill 匹配，且不加载
        人设（系统角色用固定「子 Agent 执行规范」替代，见 _SUB_AGENT_ROLE_PROMPT）；
        保留 overlay + 工具（聚焦目标执行，节省 token 与 IO）。

        related_memory_n>0（chat 模式）：⑥ 相关记忆走**合并召回**（两份记忆合并
        排序后取前 N 条、不区分 scope），并排除 ``memory_exclude_keys``（① 历史记忆
        已占用的条目，见 docs/审查与方案/上下文压缩定稿速查.md chat 节「记忆轴」）。此时**跳过**单
        scope 的两次记忆加载（其结果会被合并召回整体覆盖，留着只会多记一轮曝光）；
        task 模式传 0，行为与原先完全一致。
        """
        # 动态 token 预算
        self._apply_dynamic_token_budget()

        # ── 系统角色层 ──
        # 子 Agent（slim）：不加载人设，用固定执行规范替代（理由见常量注释）；
        # 主任务/父任务：工作区人设优先，否则全局默认。
        if slim:
            persona_prompt = _SUB_AGENT_ROLE_PROMPT
        else:
            persona_prompt = await self._load_workspace_persona(task.workspace_id)
            if not persona_prompt:
                logger.warning("未能加载任何人设，使用空系统提示词")

        # ── 记忆 + 工作区 ──
        # chat 模式（related_memory_n>0）：⑥ 相关记忆走**合并召回**，一次完成两份记忆
        # 的加载 / 渲染 / 记账。此时不能先按单 scope 各加载一遍——那两遍的渲染结果会
        # 被下面整体覆盖丢弃（模型根本看不见），但**记账已经发生**，会让两份池子的
        # exposure_strength 凭空翻倍，压低 `compute_freq` 并提前触发归档（§9.4）。
        merged_recall = related_memory_n > 0 and not slim

        user_memory_text = ""
        if not slim and not merged_recall:
            user_memory_text = await self._load_user_memories(
                task.user_id, query=task.description, workspace_id=task.workspace_id
            )
            if user_memory_text:
                logger.debug(
                    "[Context] 用户记忆加载: user_id=%s, len=%d",
                    task.user_id,
                    len(user_memory_text),
                )

        (
            workspace_memory_text,
            prompt_overlay,
            skill_bindings,
            tool_bindings,
        ) = await self._resolve_workspace_context(
            task, load_memory=not merged_recall and not slim
        )
        # slim（子 Agent 等）根本不注入记忆：加载了也会在下一行被丢掉，但记账已经发生
        # —— 白读白记一轮曝光（审查 P4），所以上面直接把 load_memory 关掉
        if slim:
            workspace_memory_text = ""

        # task 模式 related_memory_n=0 不进入本分支。放在 _resolve_workspace_context
        # 之后：overlay / bindings 已解析完，两份记忆条目由本分支自己加载进
        # memory_store 缓存，互不干扰。
        if merged_recall:
            user_memory_text, workspace_memory_text = await self._load_related_memories(
                task.user_id,
                task.workspace_id,
                query=task.description,
                exclude_keys=memory_exclude_keys,
                max_entries=related_memory_n,
            )

        # ── 技能匹配 + 固定层工具（子 Agent 跳过 Skill 匹配，避免 goal 误匹配） ──
        (
            skill_guidance,
            tool_schemas,
            stable_tool_names,
            tool_instruction,
        ) = await self._resolve_stable_tools(
            task, persona_prompt, skill_bindings, tool_bindings, skip_skill_matching=slim
        )

        # ── 组装稳定的 system_prompt（人设 + overlay + 固定工具，不含 Skill） ──
        system_prompt = self._assemble_system_prompt(
            task, persona_prompt, prompt_overlay, tool_instruction, dialect
        )

        token_breakdown = self._build_token_breakdown(
            system_prompt, user_memory_text, workspace_memory_text, skill_guidance, tool_schemas
        )

        return StableContext(
            system_prompt=system_prompt,
            user_memory_text=user_memory_text,
            workspace_memory_text=workspace_memory_text,
            skill_guidance=skill_guidance,
            tool_schemas=tool_schemas,
            stable_tool_names=stable_tool_names,
            # 工作区黑名单 ∪ 权限级别禁止集：动态层同样剔除，并供执行层参考
            blocked_tool_names=sorted(
                set(tool_bindings or []) | self._get_level_denied_names(task)
            ),
            token_breakdown=token_breakdown,
        )

    def _assemble_system_prompt(
        self,
        task: Task,
        persona_prompt: str,
        prompt_overlay: str,
        tool_instruction: str,
        dialect: Any,
    ) -> str:
        """拼装稳定的 system_prompt：人设 + overlay + 固定工具 + 派生素养 + 目录语义。"""
        system_parts: list[str] = [persona_prompt]

        # 工作区提示词叠加
        if prompt_overlay:
            system_parts.append(prompt_overlay)

        # 固定层工具文档（清晰分割）。
        # native 方言下工具由 API `tools` 参数承载（schema 即文档），
        # 不再重复注入文本工具说明，避免「文本文档 × API schema」双份定义
        # 与 token 浪费（设计大纲 §4.6：schema 是 native 的单一事实来源）。
        is_native = dialect is not None and dialect.name == "native"
        if tool_instruction and not is_native:
            system_parts.append(
                "## 可用工具（固定）\n\n"
                "以下是始终可用的工具，详细参数说明如下：\n\n" + tool_instruction
            )

        # 子任务派生能力（执行原语，仅未达深度上限的任务可用）。
        # native 方言下 spawn_sub_tasks 不再作为工具暴露（从 tools schema 与文本
        # 示范中移除），改为 delegation 标签语义说明（设计大纲 §4.3.1）
        task_depth = task.task_id.count("__sub_")
        if task_depth < _MAX_SUB_TASK_DEPTH:
            if is_native:
                delegation_instruction = self._build_delegation_instruction(dialect)
                if delegation_instruction:
                    system_parts.append(delegation_instruction)
            else:
                spawn_instruction = self._build_spawn_sub_tasks_instruction(dialect)
                if spawn_instruction:
                    system_parts.append(spawn_instruction)

        # local 级别：注入工作目录语义（相对路径解析到工作区根）
        if (task.metadata or {}).get("permission_level") == "local":
            system_parts.append(
                "## 工作目录\n"
                "当前任务处于 \"local\" 权限级别：文件类工具仅能访问当前工作区目录内的文件，"
                "相对路径一律解析到工作区根目录（如 notes/todo.txt 指工作区内的文件），"
                "访问工作区之外的路径会被拒绝。请勿尝试读写工作区外的文件。"
            )

        return "\n\n---\n\n".join(system_parts)

    @staticmethod
    def _build_token_breakdown(
        system_prompt: str,
        user_memory_text: str,
        workspace_memory_text: str,
        skill_guidance: str,
        tool_schemas: Any,
    ) -> dict[str, int]:
        """按分区估算 StableContext 各段的 token 占用。"""
        return {
            "system": estimate_tokens(system_prompt),
            "user_memory": estimate_tokens(user_memory_text),
            "workspace_memory": estimate_tokens(workspace_memory_text),
            "skill": estimate_tokens(skill_guidance),
            "tools": estimate_tokens(str(tool_schemas)),
        }

    def _apply_dynamic_token_budget(self) -> None:
        """按实际路由模型的 context_window 校正预算（G1：全窗口装载）。

        优先级：用户显式配置（compression.sync_token_threshold）
        → 模型 context_window → CompressionConfig 默认 200K。
        压缩触发由 compress_trigger_ratio 控制（默认 85%）。
        不再联动子预算（详细区已无独立预算，唯一裁剪点为超阈值）。
        """
        if self._llm_engine is None or self._config.token_budget_from_config:
            return
        try:
            context_window = self._llm_engine.get_context_window("agent_loop")
        except Exception as e:
            logger.debug("[Context] 无法获取模型 context_window，沿用当前预算: %s", e)
            return
        if not context_window or context_window == self._config.token_budget:
            # 0 = 模型未配置窗口（provider 层已告警），保留当前值不静默压低
            return
        logger.info(
            "[Context] 预算对齐模型窗口: %d → %d",
            self._config.token_budget,
            context_window,
        )
        self._config.token_budget = context_window

    async def _resolve_workspace_context(
        self,
        task: Task,
        *,
        load_memory: bool = True,
    ) -> tuple[str, str, list[str] | None, list[str] | None]:
        """解析工作区记忆、prompt_overlay 和 bindings。

        Args:
            load_memory: ``False`` 时跳过工作区记忆加载，仍解析 overlay / bindings。
                chat ⑥ 合并召回会自己加载并记账（见 ``_build_stable_context``），
                先加载一遍只会白记一轮曝光。

        Returns:
            (workspace_memory_text, prompt_overlay, skill_bindings, tool_bindings)
        """
        workspace_memory_text = ""
        if load_memory:
            workspace_memory_text = await self._load_workspace_memories(
                task.user_id,
                task.workspace_id,
                query=task.description,
            )
            if workspace_memory_text:
                logger.debug(
                    "[Context] 工作区记忆加载: workspace_id=%s, len=%d",
                    task.workspace_id,
                    len(workspace_memory_text),
                )

        ws_config = await self._load_workspace_config(task.workspace_id)
        if not ws_config:
            return workspace_memory_text, "", None, None

        prompt_overlay = ws_config.get("prompt_overlay", "")

        skill_bindings = ws_config.get("skill_bindings")
        tool_bindings = ws_config.get("tool_bindings")
        return workspace_memory_text, prompt_overlay, skill_bindings, tool_bindings

    def invalidate_cache(self, task_id: str | None = None) -> None:
        """失效上下文组装缓存。

        task_id=None 全量清理（配置重载/会话清空）；否则仅清理该任务的 StableContext。
        loops 缓存只存已完成任务的不可变 loops，不随单任务生命周期失效。
        """
        if task_id is None:
            self._stable_cache.clear()
            self._loops_cache.clear()
        else:
            self._stable_cache.pop(task_id, None)
