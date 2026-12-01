"""MemoryExtractor — 记忆自动提取器（v2.2 分段消费 + 游标）。

v2.2（2026-10-20，docs §3.4 方案 B）：消费单元从「50 条消息」改成「一个已封口
**段**」。段由 ``segments.py`` 从会话消息流 + 游标确定性派生（不新增持久化状态），
按「间隔超时 / 顶格 / 会话静默」三条规则封口，两种会话模式共用一套规则。

为什么：一条消息就是一个任务时，「任务结束立即提取」等于每条消息一次 LLM 调用，
而单次调用的固定开销（静态 system prompt + 已有记忆两段）远大于新增对话本身；
攒成段再提取，固定开销只付一次（连发 ABC 三条 → 一次调用）。

v2.1（2026-10-14，docs/审查与方案/25 §9.2）：不再判 tier（必现状态由 ranking 派生）、
按五类白名单归一 type、事件型 fact 带 occurred_at、新条目写库时顺带算 embedding。

支持 scope(user/workspace) 隔离、supersedes 修正链（替换 = 归档旧条目）。

触发时机:
    - AGENT_TASK_END: 任务结束 → 消费已封口段（没有就空转），并重置静默封口钟
    - SESSION_IDLE: 静默满 idle_seal_minutes → 强制封口开放尾
    - 启动补扫: 进程重启后补重启前已静默会话的尾段

设计文档: docs/设计文档/能力层_上下文与记忆.md §3
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from functools import lru_cache
from typing import TYPE_CHECKING

from crescent.capability.context.rounds import parse_ts
from crescent.capability.context.segments import (
    SegmentPolicy,
    derive_task_runs,
    pack_segments,
    sealable_tail,
)
from crescent.capability.memory.ranking import (
    MemoryPolicy,
    effective_weight,
    filter_expired,
    is_expired,
    relevance_similarity,
    select_must_include,
    significant_words,
)
from crescent.capability.memory.visibility import resolve_workspace_user_memory_visible
from crescent.models.constants import OWNER_USER_ID
from crescent.models.context import ChatMessage
from crescent.models.memory import (
    FACT_KIND_EVENT,
    FACT_KIND_STATE,
    INVALIDATE_SUPERSEDED,
    MemoryEntry,
    normalize_fact_kind,
    normalize_memory_type,
)

if TYPE_CHECKING:
    from crescent.capability.context.memory_store import MemoryStore
    from crescent.core.event_bus import EventBus
    from crescent.core.llm_engine import LLMEngine
    from crescent.storage.storage_manager import StorageManager

logger = logging.getLogger(__name__)

# ── 记忆提取 Prompt 模板（拆分 system / user 以提升 KV cache 命中） ──────
#
# 设计目标：让 prompt 中"稳定不变"的部分（system）每次 byte-level 完全一致，
# 由 DeepSeek 等 prefix-cache 友好的 provider 自动命中。
#   - _EXTRACT_SYSTEM_PROMPT：完全静态，跨调用不变（KV cache 永久命中）
#   - _EXTRACT_USER_TEMPLATE：只承载运行时数据（对话、记忆列表、时间戳）
#
# 详见 docs/其他文档/memory_llm_cache优化方案.md

_EXTRACT_SYSTEM_PROMPT = """\
你是一个记忆提取助手。从对话中提取值得长期记住的信息，输出严格的 JSON 数组。

## 唯一信息来源
- 只依据「对话记录」中**用户的原话**提取，不得引用「已有记忆」段的措辞，不得编造对话中未出现的内容。
- 助手（assistant）的话只作语境参考；只有用户确认过的事，才能提取为用户事实。

## 类型定义与准入（不满足条件的不要提取）
1. preference — 用户**自己表达**的主观喜好；**不许由行为反推**（「他天天吃面」≠「他喜欢面」）。
2. fact — 客观、可核验、不由主观意愿改变的事实。分两种，用 `fact_kind` 标明：
   - 状态型（`fact_kind` = "state"）：换一年仍成立（属性、配置、外部约束，如「下班时间是 17:30」）
     → occurred_at 留空；用户明确说了有效期限时另填 valid_until
   - 事件型（`fact_kind` = "event"）：「这句话过一年还对吗？」可能不对（如「这周三去了杭州」）
     → **必须**填 occurred_at
   非 fact 类型一律不填 `fact_kind`（留空 null）。
3. correction — 用户对助手行为的纠正，必须能改写成「以后要 / 不要…」；纯观点分歧不算。
4. relationship — 用户与他人 / 角色的具体关系，**必须含具体对象**（称谓或名字）。
5. habit — 用户**稳定重复**出现的行为模式：本批对话里 ≥2 次独立出现，
   或用户自述（我习惯 / 通常 / 总是）。只出现过一次的事不算。

## 不提取（重要）
- 一次性事件、日程、提醒（如「明天 15:30 提醒我拿咖啡」）
- 相对时间表述（今天 / 最近 / 这周 / 刚刚）；换算不成明确绝对日期的，不提取
- 助手的建议、结论、计划，或用户尚未确认的猜测
- 从单次事件推断的「通常 / 总是」类泛化（只出现过一次的事不算习惯）
- 动机与心理推断（如「因为不想花钱」）
- 本轮对话的临时状态、待办、计划中的事（如「正在思考怎么改」）
- 寒暄、玩笑、情绪化的即时反应

## 粒度（一条一个事实）
- 每条记忆是独立、完整、能单独成立的句子，只承载一个事实。
- 一句话里有多个事实时**拆成多条**（如「喜欢猪脚饭」+「附近的猪脚饭店量足」）。
- 主题相同的多条状态型信息优先合并为一条，不要并列拆成多条。
- 质量优先于数量：没有值得长期记住的信息时，返回空数组是正确的。

## 发生时间（occurred_at）
- 只有**事件型 fact**（`fact_kind` = "event"）才填；格式 `YYYY-MM-DD`，精确到天。
- 对话里能推出明确日期就用它；推不出就用「当前时间」的日期兜底。
- 状态型 fact（`fact_kind` = "state"）以及 preference / habit / correction / relationship
  一律留空（null）。

## 时效（valid_until）
- 只有用户**明确说出**有效期限时才填（如「这个月月底前」「到国庆为止」）；
  格式 `YYYY-MM-DD`，结合「当前时间」换算。
- 换算不出明确日期就留空（null）；**不要**用推测的期限，也不要把习惯 / 偏好写成有期限的。
- 与 `occurred_at` 互不冲突：一条记忆可以既有发生时间，也有时效。

## 归属判断（scope）—— type 不含「项目/用户」维度，由 scope 单独表达
- user: 与用户个人相关，跨所有工作空间通用（如个人信息、通用偏好）
- workspace: 仅与当前工作空间/项目相关（如技术栈、项目约定）

## importance（1-5，必填，按长期价值打分）
- 5: 核心身份或长期硬约束（姓名、生日、职业、健康限制）
- 4: 稳定偏好或固定规律（长期作息、明确的喜好与禁忌）
- 3: 有价值的一般事实（项目约定、常用技术栈、重要关系）
- 2: 弱偏好、或许有用的细节（某家店好吃、某个小习惯）
- 1: 边缘信息，尽量不提
importance 只描述**长期价值**，与「这轮对话提得多少」无关。

## 去重与修正（对每条准备提取的记忆，先与「已有记忆」逐条对比）
- 全新：与已有记忆无相似 → 正常新增
- 重复：已有等价信息 → 跳过，不要提取
- 注意：「已有普通记忆」只是全部记忆的一部分，若新信息可能与未列出的记忆重复，宁可跳过也不要新增
- 修正：已有相关但过时/错误 → 提取新记忆，附 supersedes_key + correction_reason
  - supersedes_key 必须**逐字复制**「已有记忆」列表中该条的 [key]（形如 mem_xxxxxxxx）
  - 无法确定对应哪条时**不要填写**（填错会误删无关记忆），按「全新」处理

## tags
1-5 个检索关键词：优先同义词、上位词、别名，不要复述 value 的原文措辞。

## 输出格式（严格 JSON 数组，不要任何额外文字）
[
  {
    "type": "preference|fact|correction|relationship|habit",
    "value": "记忆内容（一句话，一个事实）",
    "tags": ["关键词1", "关键词2"],
    "importance": 3,
    "fact_kind": "event|state|null",
    "occurred_at": null,
    "valid_until": null,
    "scope": "user|workspace",
    "supersedes_key": null,
    "correction_reason": ""
  }
]

如果不需要提取任何新记忆，返回空数组 []。
"""

_EXTRACT_USER_TEMPLATE = """\
## 对话记录
{conversation_transcript}

---

## 已有必现记忆（全量，含用户显式「记住」的条目）
{core_memories_list}

---

## 已有其他记忆（按与本批对话的相关性取前 N 条；可能与本批重复，也可能是要修正的对象）
{normal_memories_stable}

---

## 当前时间
{ts}

请仅返回 JSON 数组。
"""

# 关键词提取（语义去重 / 实体近似）的停用词与「泛化动词」表已上移为共享口径，
# 见 capability/memory/ranking.py::significant_words（合并分簇需要同一套实体词口径）。

# ── 准入护栏（docs §3 门 1 / §6 P0）────────────────────────────────────────
# 小模型（deepseek-v4-flash）在类型判定上不稳定，prompt 要求之外必须有确定性兜底：
# 否则「一次性的日程 / 事件」会被写成 habit，纯观点会被写成 correction 并白占必现名额。

#: 自述 / 频率词：出现即视为用户自己表达了「稳定重复」的行为模式
_HABIT_SELF_DESCRIPTORS: tuple[str, ...] = (
    "习惯", "通常", "一般", "总是", "经常", "每天", "每周", "每月", "向来", "一贯", "老是",
)

#: 一次性事件 / 日程标记：与自述词同时出现时不承认「习惯」证据
#: （「用户有喝咖啡的习惯，曾设定下午 15:24 提醒去拿咖啡」= 习惯 + 一次性日程 的混合句）
_ONE_OFF_HINTS: tuple[str, ...] = (
    "提醒", "曾设定", "一次性", "曾经", "当时", "那天",
)

#: 规则表述标记：correction 必须能改写成「以后要 / 不要…」
_CORRECTION_MARKERS: tuple[str, ...] = (
    "以后", "下次", "不要", "别", "禁止", "必须", "记得", "不能", "不用",
)

#: 明确的「过去事件」时间词：事件型 fact 缺 occurred_at 时用当天兜底
_EVENT_TIME_HINTS: tuple[str, ...] = (
    "今天", "昨天", "前天", "那天", "当时", "刚才", "上周", "上个月", "去年",
)

#: 判定「本批重复出现」的语义重叠率（与去重的 0.5 同口径）
_HABIT_EVIDENCE_RATIO: float = 0.5

#: 提取侧 query 向量化超时（秒）：超时/失败就退化为纯词面排序（与注入侧同值）
_QUERY_EMBED_TIMEOUT: float = 5.0

#: 提取侧「相关性 query」的构造上限：只取对话尾部若干非空行、再截到该字符数。
#: 目的有二：① 词面相似度的分母是 query 词数，用整批 50 条转写会把分数稀释到 0.01 量级；
#: ② embedding 输入不该是整批对话（超长会失败并静默退化）。见审查 M1。
_RELEVANCE_QUERY_TAIL_LINES: int = 6
_RELEVANCE_QUERY_MAX_CHARS: int = 600


class MemoryExtractor:
    """记忆自动提取器（v2 — 滑动窗口 + 游标）。

    核心变更（相比 v1）：
    - 移除复杂度分级（不再按 loops 数跳过/分批/立即）
    - 统一滑动窗口：每个 session 维护游标，从游标到最新全量扫描
    - 游标成功后才推进，失败可重试（幂等）
    - 支持 scope 分层（用户 / 工作区）+ supersedes 修正链
    """

    def __init__(
        self,
        llm_engine: LLMEngine,
        storage_manager: StorageManager,
        memory_store: MemoryStore,
        event_bus: EventBus,
        config: dict | None = None,
    ) -> None:
        self._llm = llm_engine
        self._storage = storage_manager
        self._memory_store = memory_store
        self._event_bus = event_bus
        # 配置
        cfg = config or {}
        # 必现状态是派生量（capability/memory/ranking.py），这里只取它的名额上限，
        # 用于「已有记忆」上下文的两段截断（LLM 不再自己判 tier）。
        self._policy = MemoryPolicy(
            cap_user=int(cfg.get("must_include_cap_user", cfg.get("core_max_user", 15))),
            cap_workspace=int(
                cfg.get("must_include_cap_workspace", cfg.get("core_max_workspace", 10))
            ),
        )
        # 新条目写库时顺带向量化（失败不影响落库，见 _embed_entries）
        self._embedding_model: str = str(cfg.get("embedding_model", "") or "")
        self._embedding_enabled: bool = bool(cfg.get("embedding_enabled", True))
        # 分段策略（docs §3.4 方案 B）：两种会话模式共用一套阈值，不按模式分叉
        self._segment_policy = SegmentPolicy.from_config(cfg)
        # 静默封口：最后一段等这么久没有新任务就封口提取（>=5min 的块状对话才有意义）
        self._idle_seal_secs: int = max(1, int(cfg.get("idle_seal_minutes", 5))) * 60
        # 段首回带的上文消息条数（只当「上文背景」，不是本段提取重点）
        self._overlap_messages: int = max(0, int(cfg.get("context_overlap_messages", 4)))
        # 未终结任务的宽限期：失败任务不会写 task_result 行，超期视为可封口，防止游标卡死
        self._unfinished_task_grace_minutes: int = max(
            0, int(cfg.get("unfinished_task_grace_minutes", 30))
        )
        self._batch_max: int = int(cfg.get("extraction_batch_max", 50))
        # 单次触发最多消费的批数：防长积压时长时间占用事件循环，余量交
        # SESSION_IDLE / 启动补扫兜底（docs/实现细节/定时任务与主动聊天机制详解.md）
        self._max_batches_per_trigger: int = int(cfg.get("max_batches_per_trigger", 8))
        self._normal_inject_top_n: int = int(cfg.get("normal_inject_top_n", 15))
        # 静默封口定时器：session_id → 延迟任务句柄
        self._pending_tasks: dict[str, asyncio.Task] = {}
        # 同 session 抽取互斥：锁 + 脏标记（在跑期间再触发 → 补跑一轮，不并发不丢弃）
        self._extract_locks: dict[str, asyncio.Lock] = {}
        self._dirty: set[str] = set()

    def register(self) -> None:
        """注册 EventBus 监听。"""
        from crescent.core.event_bus import EventType

        self._event_bus.subscribe(EventType.AGENT_TASK_END, self._on_task_end)
        self._event_bus.subscribe(EventType.SESSION_IDLE, self._on_session_idle)

    # ── 事件处理 ──────────────────────────────────────────────────────────────

    async def _on_task_end(self, data: dict) -> None:
        """监听 AGENT_TASK_END — 任务结束只是「可能封口」的信号。

        不再「任务一结束就提取整段对话」：一条消息就是一个任务时，那等于每条
        消息一次 LLM 调用，而单次提取的固定开销（system prompt + 已有记忆两段）
        远大于新增对话本身——碎片化的根源在这里，不在提取器架构。

        现在的做法：先消费已经封口的段（间隔超时/顶格封口时才存在，没有就是
        空转，不产生 LLM 调用），再给开放尾挂一个静默封口钟。

        特例（与压缩机制配合，docs §3.4）：如果**折叠边界已经越过记忆游标**，说明
        这段对话已被移出模型可见范围（只剩折叠摘要），此时不等静默、立刻封口提取，
        否则「摘要里没有的细节」在提取落库前对模型是不可见的。
        """
        session_id = data.get("session_id")
        user_id = data.get("user_id")
        workspace_id = data.get("workspace_id")
        if not session_id:
            return
        if not workspace_id:
            logger.warning("AGENT_TASK_END 缺少 workspace_id，跳过提取: session=%s", session_id)
            return
        user_id = user_id or OWNER_USER_ID
        if await self._folded_beyond_cursor(session_id):
            logger.debug("折叠已越过记忆游标，立即封口提取: session=%s", session_id)
            self._cancel_pending(session_id)
            asyncio.create_task(
                self._guarded_extract(session_id, user_id, workspace_id, seal_open=True),
                name=f"memory_extract_fold_{session_id}",
            )
            return
        asyncio.create_task(
            self._guarded_extract(session_id, user_id, workspace_id, seal_open=False),
            name=f"memory_extract_{session_id}",
        )
        self._schedule_seal(session_id, user_id, workspace_id)

    async def _folded_beyond_cursor(self, session_id: str) -> bool:
        """折叠边界（上下文游标）是否已越过记忆游标。

        折叠只写 ``fold_records/`` + ``context_state.json::cursor.msg_line``，原始
        ``session_messages.jsonl`` 保持 append-only（唯一截断点是 /clear 与删除会话），
        所以这里**不存在数据丢失**；风险是「可见性窗口」——被折的那段只剩折叠摘要，
        细节要等记忆提取落库才对模型可见。折叠先于提取时，说明该提前提取了。
        """
        try:
            state = await self._storage.read_session_context_state(session_id)
            fold_line = int((state.get("cursor") or {}).get("msg_line") or -1)
            if fold_line <= 0:
                return False
            cursor = await self._storage.load_session_cursor(session_id)
            memory_line = int(cursor.get("last_scanned_msg_index", 0))
            return fold_line > memory_line
        except Exception:  # noqa: BLE001 — 读不到就当没折叠，退回静默钟
            logger.debug("读取折叠边界失败: session=%s", session_id, exc_info=True)
            return False

    async def _on_session_idle(self, data: dict) -> None:
        """监听 SESSION_IDLE — 静默已满 idle_seal 分钟，强制封口开放尾。"""
        session_id = data.get("session_id")
        user_id = data.get("user_id")
        workspace_id = data.get("workspace_id")
        if not session_id:
            return
        if not workspace_id:
            logger.warning("SESSION_IDLE 缺少 workspace_id，跳过提取: session=%s", session_id)
            return
        self._cancel_pending(session_id)
        asyncio.create_task(
            self._guarded_extract(
                session_id, user_id or OWNER_USER_ID, workspace_id, seal_open=True
            ),
            name=f"memory_extract_idle_{session_id}",
        )

    # ── 静默封口调度 ─────────────────────────────────────────────────────────

    def _schedule_seal(self, session_id: str, user_id: str, workspace_id: str) -> None:
        """给开放尾挂/重置静默封口钟（同一 session 后到的任务会重置它）。

        静默阈值 ``idle_seal_minutes``（默认 5 分钟）：块状对话（连发几条 ABC）
        在这段窗口内会被攒成一个段；真的只剩一条消息时，也只在会话安静后才
        提取一次。
        """
        self._cancel_pending(session_id)
        task = asyncio.create_task(
            self._delayed_seal(session_id, user_id, workspace_id),
            name=f"memory_seal_{session_id}",
        )
        self._pending_tasks[session_id] = task

    async def _delayed_seal(self, session_id: str, user_id: str, workspace_id: str) -> None:
        """静默钟到期：封口并提取开放尾。"""
        try:
            await asyncio.sleep(self._idle_seal_secs)
        finally:
            # 只弹出自己，避免误清后挂的静默钟（重新调度会 cancel 旧的）
            if self._pending_tasks.get(session_id) is asyncio.current_task():
                self._pending_tasks.pop(session_id, None)
        logger.debug("记忆提取静默封口: session=%s", session_id)
        await self._guarded_extract(session_id, user_id, workspace_id, seal_open=True)

    async def _guarded_extract(
        self,
        session_id: str,
        user_id: str,
        workspace_id: str,
        *,
        seal_open: bool = False,
    ) -> None:
        """同 session 抽取互斥（脏标记）：已有抽取在跑则只打标记，跑完补一轮。

        locked() 检查与 acquire() 快路径之间无 await，asyncio 单线程下
        不会插入其他协程，判定无竞态。不同 session 各持各的锁，互不影响。
        """
        lock = self._extract_locks.setdefault(session_id, asyncio.Lock())
        if lock.locked():
            self._dirty.add(session_id)
            return
        first_pass = True
        async with lock:
            while True:
                self._dirty.discard(session_id)
                # 脏标记意味着本轮抽取期间又有任务结束——会话并没有真的静默，
                # 补跑这一轮只消费已封口段，不再替它封开放尾（否则碎任务又被拆开）
                await self._extract_session(
                    session_id,
                    user_id,
                    workspace_id,
                    seal_open=seal_open and first_pass,
                )
                first_pass = False
                if session_id not in self._dirty:
                    break

    def _cancel_pending(self, session_id: str) -> None:
        """取消指定 session 的 pending 延迟任务。"""
        pending = self._pending_tasks.pop(session_id, None)
        if pending and not pending.done():
            pending.cancel()

    # ── 核心提取流程 ──────────────────────────────────────────────────────────

    async def _extract_session(
        self,
        session_id: str,
        user_id: str,
        workspace_id: str,
        *,
        seal_open: bool = False,
    ) -> None:
        """按「段」消费游标之后的会话消息（docs §3.4 方案 B）。

        段由 ``segments.derive_task_runs`` + ``pack_segments`` 从消息流**确定性
        派生**，不落任何新状态：游标仍是唯一游标，只是推进单位从「一批消息」
        变成「一个已封口段」——段内某批失败则整段重试（去重兜住重复），绝不把
        半段当成已消费。

        ``seal_open``：本次调用是否把开放尾（最后一段）也封口提取。静默钟、启动
        补扫、折叠越过游标都传 True；普通任务结束只消费已封口的段。
        """
        # P1-10: 发布提取开始事件（供前端展示「正在提取记忆」状态）
        from crescent.core.event_bus import EventType

        try:
            # 1. 起始快照：本轮只消费这份列表，之后追加的消息不在其中，
            #    天然留给下次触发（防活锁）
            cursor_data = await self._storage.load_session_cursor(session_id)
            cursor_line = int(cursor_data.get("last_scanned_msg_index", 0))
            # 游标越界自愈：行号游标的前提是文件 append-only。若游标大于当前行数，
            # 说明文件被截断过（/clear 之外的意外路径），继续读会永远读不到新消息
            # → 宁可整段重提（去重兜住重复），也不能静默跳过。
            try:
                message_count = await self._storage.get_session_message_count(session_id)
            except Exception:  # noqa: BLE001 — 计数不可用就不做校验，不影响正常提取
                message_count = -1
            if message_count >= 0 and cursor_line > message_count:
                logger.warning(
                    "记忆游标越界（cursor=%d > 消息数=%d），文件疑似被截断，"
                    "重置为 0 重提: session=%s",
                    cursor_line,
                    message_count,
                    session_id,
                )
                cursor_line = 0
            # 多读一段游标之前的消息：段首回带「上文背景」（只作指代理解，不是本段重点）
            context = await self._storage.get_messages_from_indexed(
                session_id, max(0, cursor_line - self._overlap_messages)
            )
            records = [(line, row) for line, row in context if line >= cursor_line]
            if not records:
                logger.debug(
                    "No new messages for session %s (cursor_line=%d)", session_id, cursor_line
                )
                return

            # 2. 派生段：已封口的段直接消费，开放尾只在 seal_open 时封口
            closed, open_runs = pack_segments(derive_task_runs(records), self._segment_policy)
            if seal_open:
                tail = sealable_tail(
                    open_runs,
                    now_ts=time.time(),
                    grace_minutes=self._unfinished_task_grace_minutes,
                )
                if tail is not None:
                    closed.append(tail)
            if not closed:
                logger.debug(
                    "无可封口段，等待会话静默或下一个任务: session=%s（开放尾 %d 个任务）",
                    session_id,
                    len(open_runs),
                )
                return

            # P1-10: 确有可提取的段时发布开始事件（整体发布，开始一次结束一次）
            await self._event_bus.publish(
                EventType.MEMORY_EXTRACT_START,
                {"session_id": session_id, "user_id": user_id},
            )

            # 工作区不可见用户级（全局）记忆时（docs/设计文档/配置说明.md §4.6）：
            # 提取不再产出用户级记忆，也不把用户级已有记忆喂给模型
            # （否则模型会拿看不见的全局记忆去重/替换）
            user_memory_visible = await resolve_workspace_user_memory_visible(
                self._storage, workspace_id
            )
            if not user_memory_visible:
                logger.debug(
                    "用户级记忆在本工作区不可见，提取只产出工作区级记忆: ws=%s",
                    workspace_id,
                )

            processed_total = 0
            batches = 0
            for segment in closed:
                if batches >= self._max_batches_per_trigger:
                    logger.info(
                        "Memory extraction hit batch limit (%d) for session %s; "
                        "remaining segments left for next trigger (cursor_line=%d)",
                        self._max_batches_per_trigger,
                        session_id,
                        cursor_line,
                    )
                    break

                segment_records = [
                    (line, row)
                    for line, row in records
                    if segment.start_line <= line <= segment.end_line
                ]
                if not segment_records:
                    # 段区间取自同一份 records，理论上不会为空；防御性跳过并推进游标
                    cursor_line = segment.end_line + 1
                    await self._storage.save_session_cursor(
                        session_id,
                        {
                            "last_scanned_msg_index": cursor_line,
                            "last_extraction_at": datetime.now().isoformat(),
                            "last_result": "empty",
                            "last_segment": segment.key,
                        },
                    )
                    continue

                extracted = 0
                for i in range(0, len(segment_records), self._batch_max):
                    batch = segment_records[i : i + self._batch_max]
                    # 本批对话 + 上文背景（同一段内第二批不再回带，段首背景已足够）
                    conversation = self._format_batch_with_context(context, batch)

                    # 获取已有记忆（用于 prompt 注入）
                    core_text, normal_text = await self._build_existing_memories_context(
                        user_id,
                        workspace_id,
                        conversation,
                        include_user=user_memory_visible,
                    )

                    # 调用 LLM 提取
                    response = await self._call_extraction_llm(
                        conversation=conversation,
                        core_text=core_text,
                        normal_text=normal_text,
                    )

                    # 后处理（去重 + supersedes + 容量校验）
                    processed = await self._post_process(
                        self._parse_llm_response(response),
                        user_id,
                        workspace_id,
                        force_workspace=not user_memory_visible,
                    )

                    # 写入存储（来源 task 由段派生，供记忆溯源）
                    if processed:
                        await self._save_memories(
                            processed,
                            user_id,
                            workspace_id,
                            list(segment.task_ids),
                            [session_id],
                        )
                        logger.info(
                            "Extracted %d memories from session %s segment=%s (line %d→%d)",
                            len(processed),
                            session_id,
                            segment.key,
                            batch[0][0],
                            batch[-1][0] + 1,
                        )
                    extracted += len(processed)
                    batches += 1

                # 段内全部批成功后才推进游标：整段原子推进，失败即整段重试
                cursor_line = segment.end_line + 1
                await self._storage.save_session_cursor(
                    session_id,
                    {
                        "last_scanned_msg_index": cursor_line,
                        "last_extraction_at": datetime.now().isoformat(),
                        "last_result": f"extracted_{extracted}" if extracted else "empty",
                        "last_segment": segment.key,
                    },
                )
                processed_total += extracted

            # P1-10: 发布提取完成事件（带本次触发提取的总条数）
            await self._event_bus.publish(
                EventType.MEMORY_EXTRACT_END,
                {
                    "session_id": session_id,
                    "user_id": user_id,
                    "extracted": processed_total,
                },
            )

        except Exception:
            logger.exception("Memory extraction failed for session %s", session_id)
            # 游标停留在最后一个成功段，下次重试（去重兜住段内重复）

    # ── 启动补扫 ─────────────────────────────────────────────────────────────

    async def startup_sweep(self) -> None:
        """进程启动后补扫「重启前已静默但未封口」的尾段。

        SESSION_IDLE 只由进程内的活跃表驱动（routing 的 ``_session_last_active``），
        静默钟也只在进程内；两者都断在重启上——重启前就安静下来的会话会永远
        收不到事件。这里按「有未消费消息 + 末条消息已静默」补一次封口提取
        （顺带补上本模块文档里一直挂着未接的「6h 全量游标校验」）。
        """
        try:
            sessions = await self._storage.list_all_sessions()
        except Exception:
            logger.warning("启动补扫：会话列表读取失败，跳过记忆补扫", exc_info=True)
            return

        now = time.time()
        swept = 0
        for session in sessions:
            session_id = session.get("session_id")
            if not session_id:
                continue
            try:
                cursor_data = await self._storage.load_session_cursor(session_id)
                cursor_line = int(cursor_data.get("last_scanned_msg_index", 0))
                count = await self._storage.get_session_message_count(session_id)
                if count <= cursor_line:
                    continue
                records = await self._storage.get_messages_from_indexed(session_id, cursor_line)
                if not records:
                    continue
                last_ts = parse_ts(records[-1][1].get("ts"))
                if last_ts > 0 and now - last_ts < self._idle_seal_secs:
                    continue  # 仍在活跃窗口内，交给静默钟
                workspace_id = str(session.get("workspace_id") or "")
                if not workspace_id:
                    continue
                user_id = str(session.get("user_id") or OWNER_USER_ID)
                await self._guarded_extract(session_id, user_id, workspace_id, seal_open=True)
                swept += 1
            except Exception:
                logger.debug("启动补扫单会话失败: session=%s", session_id, exc_info=True)
        if swept:
            logger.info("启动补扫完成：补提取 %d 个会话的尾段记忆", swept)

    # ── LLM 调用 ─────────────────────────────────────────────────────────────

    async def _call_extraction_llm(
        self,
        conversation: str,
        core_text: str,
        normal_text: str,
    ) -> str:
        """调用 LLM 进行记忆提取。

        始终采用「system + user」拆分方案以最大化 KV cache 命中：
        - system prompt 完全静态，跨调用 byte-level 一致 → DeepSeek prefix cache 永久命中
        - user 消息承载运行时数据（对话、记忆列表、时间戳）

        详见 docs/其他文档/memory_llm_cache优化方案.md
        """
        user_content = _EXTRACT_USER_TEMPLATE.format(
            conversation_transcript=conversation,
            core_memories_list=core_text,
            normal_memories_stable=normal_text,
            ts=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        messages = [
            ChatMessage(role="system", content=_EXTRACT_SYSTEM_PROMPT),
            ChatMessage(role="user", content=user_content),
        ]
        result = await self._llm.chat(messages, purpose="memory", stream=False)
        # stream=False 时 LLMEngine.chat 必返回 str，但类型签名仍是 union
        assert isinstance(result, str)
        return result

    # ── 后处理 ────────────────────────────────────────────────────────────────

    async def _post_process(
        self,
        raw_memories: list[dict],
        user_id: str,
        workspace_id: str,
        *,
        force_workspace: bool = False,
    ) -> list[dict]:
        """LLM 返回后的确定性校验。

        Args:
            force_workspace: 本工作区不可见用户级记忆时传 True——产出条目一律
                ``scope=workspace``，且去重 / supersede 只在工作区级已有记忆范围内判断
                （避免与模型看不见的全局记忆撞车，或误归档全局条目）。
        """
        if not raw_memories:
            return []

        today = datetime.now().strftime("%Y-%m-%d")

        # 0. 确定性归一：type 白名单（非法值降 fact）、scope、fact_kind、
        #    occurred_at / valid_until 格式
        normalized: list[dict] = []
        for m in raw_memories:
            value = str(m.get("value", "")).strip()
            if not value:
                continue
            m["value"] = value
            m["type"] = normalize_memory_type(m.get("type"))
            m["scope"] = (
                "workspace" if force_workspace or m.get("scope") == "workspace" else "user"
            )
            m["fact_kind"] = normalize_fact_kind(m.get("fact_kind"))
            m["occurred_at"] = self._normalize_day(m.get("occurred_at"))
            m["valid_until"] = self._normalize_day(m.get("valid_until"))
            normalized.append(m)

        # 0.5 加载已有记忆（**提前到护栏之前**：habit 证据判定要读已有 habit 的
        #     evidence_count，见 docs §11.1 #1③）。缓存为空时回退磁盘，
        #     避免拿到空的已有记忆上下文
        existing_entries = await self._load_existing_entries(user_id, workspace_id)
        if force_workspace:
            # 全局记忆对本工作区不可见：不参与去重，也不允许被 supersedes 归档
            existing_entries = [
                e for e in existing_entries if getattr(e, "scope", "user") == "workspace"
            ]
        # 已过期的条目不再当作「已有」：时效过了就该允许重新提取，而不是挡住新信息
        usable_entries = [
            e for e in existing_entries if e.is_active and not is_expired(e, today)
        ]

        # 0.6 准入护栏（docs §3 / §6 P0）：类型定义不能只靠模型自觉
        for m in normalized:
            self._apply_admission_guards(m, normalized, today, existing_entries=usable_entries)
        existing_values = {e.value for e in usable_entries}

        results: list[dict] = []
        for m in normalized:
            value = m["value"]

            # 1. 去重兜底：value 完全相同 → 丢弃
            if value in existing_values:
                logger.debug("Skipping duplicate memory: %s", value)
                continue

            # 2. 语义去重：措辞不同但信息等价 → 丢弃
            #    带 supersedes_key 的修正类跳过（语义相似是预期，用于替换旧记忆）
            supersedes = m.get("supersedes_key")
            if not supersedes:
                dup = self._find_semantic_duplicate(
                    value, m.get("tags", []) or [], usable_entries
                )
                if dup is not None:
                    logger.debug("Skipping semantic duplicate memory: %s (≈ %s)", value, dup)
                    continue

            # 3. supersedes 链执行：归档旧条目（key 不存在则丢弃指针，不写悬空引用）
            if supersedes:
                archived = await self._archive_entry(supersedes)
                if not archived:
                    logger.debug("supersedes_key 未命中已有记忆，忽略: %s", supersedes)
                    m["supersedes_key"] = None

            results.append(m)
            existing_values.add(value)  # 防止批次内重复
            usable_entries.append(
                MemoryEntry(type=m.get("type", "fact"), value=value, tags=m.get("tags", []) or [])
            )

        return results

    def _apply_admission_guards(
        self,
        m: dict,
        batch: list[dict],
        today: str,
        existing_entries: list[MemoryEntry] | None = None,
    ) -> None:
        """准入护栏：类型不满足准入条件时降级，而不是照单全收（docs §3 门 1）。

        `existing_entries` 可选：传入已有活跃记忆后，habit 候选还能靠「已有 habit 的
        `evidence_count >= 2`」取得跨批次证据（docs §11.1 #1③）；
        **不传时行为与改造前完全一致**。

        - `habit` 必须能证明「稳定重复」：本批另有相似行为、用户自述，或已有 habit 证据；
        - `correction` 必须能改写成「以后要 / 不要…」，否则降级 `fact`
          （否则纯观点会白占必现名额、还免疫零命中归档）；
        - `fact_kind` 与 `occurred_at` 保持一致：状态型清空发生时间；事件型必须有
          发生时间（含明确过去时间词的用当天兜底，模型判为事件型但没给日期也兜底当天）；
          未判定时按 `occurred_at` 是否为空反向推导事件型。
        """
        value = str(m.get("value") or "")
        if m.get("type") == "habit":
            evidence = self._habit_evidence(value, m, batch, existing_entries)
            if evidence <= 0:
                logger.debug("habit 证据不足 → 降级 fact: %s", value)
                m["type"] = "fact"
            else:
                # 记下本条代表的「独立出现次数」下界：写库后跨批次证据才接得上。
                # 缺了这一步 `evidence_count` 永远停在默认 1，§11.1 #1③ 的跨批证据链是断的
                # —— 审查 H1，`_save_memories` 负责把它落盘
                m["evidence_count"] = max(int(m.get("evidence_count") or 0), evidence, 1)
        if m.get("type") == "correction" and not any(
            marker in value for marker in _CORRECTION_MARKERS
        ):
            logger.debug("correction 无法改写成规则 → 降级 fact: %s", value)
            m["type"] = "fact"
        if m.get("type") == "fact":
            # raw 可能缺字段或给非法值，先归一到白名单（"" = 未判定）
            m["fact_kind"] = normalize_fact_kind(m.get("fact_kind"))
            if m["fact_kind"] == FACT_KIND_STATE:
                # 状态型没有发生时间；模型若同时给了 occurred_at，以 fact_kind 为准
                if m.get("occurred_at"):
                    logger.debug("状态型 fact 清空 occurred_at: %s", value)
                m["occurred_at"] = None
            elif m.get("occurred_at"):
                # 有日期即事件型（也覆盖「未判定」时的反向推导）
                m["fact_kind"] = FACT_KIND_EVENT
            elif any(hint in value for hint in _EVENT_TIME_HINTS):
                m["occurred_at"] = today
                m["fact_kind"] = FACT_KIND_EVENT
                logger.debug("事件型 fact 缺日期 → 兜底当天 %s: %s", today, value)
            elif m["fact_kind"] == FACT_KIND_EVENT:
                # 模型判为事件型、既无日期也无时间词：按 prompt「推不出就用当前时间」
                # 兜底当天，保证 event ⇒ occurred_at 非空
                m["occurred_at"] = today
                logger.debug("事件型 fact 推不出日期 → 兜底当天 %s: %s", today, value)
            # 其余：未判定 + 无日期 → 保持 occurred_at=None / fact_kind=""（未知而非状态型）
        else:
            # fact_kind 只对 fact 有效，其他类型一律留空
            m["fact_kind"] = ""

    def _habit_evidence(
        self,
        value: str,
        m: dict,
        batch: list[dict],
        existing_entries: list[MemoryEntry] | None = None,
    ) -> int:
        """habit 的证据强度：返回「本条代表的独立出现次数」下界，`0` = 证据不足。

        「独立出现」有三个来源，取三者最大：
        - 用户自述 / 频率词（`_HABIT_SELF_DESCRIPTORS`，且不含 `_ONE_OFF_HINTS`）→ 1；
        - 本批另有 N 条语义相近（重叠 ≥`_HABIT_EVIDENCE_RATIO`）的 habit 候选 → 1 + N；
        - **已有活跃 habit 且 `evidence_count >= 2`**（docs §11.1 #1③ 的跨批次证据）→ 2。

        返回次数而不是布尔值，是为了让调用方把次数写进 `evidence_count`
        （否则跨批次证据判据永远读不到 ≥2，审查 H1）。
        """
        evidence = 0
        if any(word in value for word in _HABIT_SELF_DESCRIPTORS) and not any(
            hint in value for hint in _ONE_OFF_HINTS
        ):
            evidence = 1
        words = self._significant_words(value)
        if not words:
            return evidence
        repeats = 0
        for other in batch:
            if other is m or other.get("type") != "habit":
                continue
            other_words = self._significant_words(str(other.get("value") or ""))
            if not other_words:
                continue
            if len(words & other_words) / max(1, len(words)) >= _HABIT_EVIDENCE_RATIO:
                repeats += 1
        if repeats:
            evidence = max(evidence, 1 + repeats)
        for entry in existing_entries or []:
            if str(getattr(entry, "type", "") or "") != "habit":
                continue
            if max(1, int(getattr(entry, "evidence_count", 0) or 0)) < 2:
                continue
            other_words = self._significant_words(str(getattr(entry, "value", "") or ""))
            if not other_words:
                continue
            if len(words & other_words) / max(1, len(words)) >= _HABIT_EVIDENCE_RATIO:
                evidence = max(evidence, 2)
                break
        return evidence

    @staticmethod
    def _normalize_day(value: object) -> str | None:
        """把 `occurred_at` / `valid_until` 归一为 YYYY-MM-DD（空或非法 → None）。"""
        if not value:
            return None
        text = str(value).strip()[:10]
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            logger.debug("丢弃非法日期: %r", value)
            return None
        return text

    async def _load_existing_entries(
        self,
        user_id: str,
        workspace_id: str,
    ) -> list[MemoryEntry]:
        """读取已有记忆（user + workspace，含磁盘回退）。

        MemoryStore 缓存只由上下文构建路径填充；若缓存为空（例如刚写入后
        invalidate、或进程内尚未构建过上下文），直接从 storage 加载并回填缓存，
        避免提取时"已有记忆"上下文为空导致重复提取。
        """
        user_entries = self._memory_store.get_user_memories(user_id)
        if not user_entries:
            try:
                raw = await self._storage.get_user_memory(user_id)
                if raw:
                    self._memory_store.load_index(user_id, raw)
                    user_entries = self._memory_store.get_user_memories(user_id)
            except Exception:
                logger.debug("加载用户记忆失败: user_id=%s", user_id, exc_info=True)
                user_entries = []

        ws_entries = self._memory_store.get_workspace_memories(user_id, workspace_id)
        if not ws_entries:
            try:
                raw = await self._storage.get_workspace_memory(workspace_id)
                if raw:
                    self._memory_store.load_index(f"{user_id}:{workspace_id}", raw)
                    ws_entries = self._memory_store.get_workspace_memories(user_id, workspace_id)
            except Exception:
                logger.debug("加载工作区记忆失败: ws=%s", workspace_id, exc_info=True)
                ws_entries = []

        return list(user_entries) + list(ws_entries)

    async def _archive_entry(self, key: str) -> bool:
        """归档被替换的旧条目（supersedes 链执行），返回是否真的归档了一条。

        key 是全局唯一的 ``mem_xxx``，因此按 key 归档即可（无需再按 scope 扫两份）。
        """
        archived = await self._storage.archive_memory_entries([key], INVALIDATE_SUPERSEDED)
        if archived:
            logger.debug("Archived superseded entry: key=%s", key)
            return True
        return False

    # ── 语义去重 ──────────────────────────────────────────────────────────────

    @staticmethod
    @lru_cache(maxsize=2048)
    def _significant_words(text: str) -> frozenset[str]:
        """jieba 词性标注提取有效关键词（带缓存）。

        分词口径已抽成共享纯函数
        `capability/memory/ranking.py::significant_words`（合并分簇要用同一套「实体词」），
        此处只保留 `lru_cache` 语义，缓存行为与改造前一致。
        """
        return significant_words(text)

    @staticmethod
    def _find_semantic_duplicate(
        value: str,
        tags: list[str],
        existing_entries: list[MemoryEntry],
    ) -> str | None:
        """基于 jieba 词重叠 + tags 重叠的语义去重。

        与已有记忆"措辞不同但信息等价"时返回被匹配的已有记忆 value，否则 None。
        词重叠率取双向（候选 / 已有）较大者，避免长句稀释重叠比例。
        """
        cand_words = MemoryExtractor._significant_words(value)
        if not cand_words:
            return None
        cand_tags = set(tags)

        for existing in existing_entries:
            existing_words = MemoryExtractor._significant_words(existing.value)
            if not existing_words:
                continue
            overlap = cand_words & existing_words
            if not overlap:
                continue
            ratio = max(
                len(overlap) / len(cand_words),
                len(overlap) / len(existing_words),
            )
            if ratio >= 0.5:
                return existing.value
            # 词重叠较低但 tags 明确重合时，也判定为等价
            if ratio >= 0.35 and (cand_tags & set(getattr(existing, "tags", []) or [])):
                return existing.value
        return None

    # ── 存储 ──────────────────────────────────────────────────────────────────

    async def _save_memories(
        self,
        memories: list[dict],
        user_id: str,
        workspace_id: str,
        source_task_ids: list[str] | None = None,
        source_session_ids: list[str] | None = None,
    ) -> None:
        """将新记忆写入 SQLite（含向量化）并失效缓存。

        source_task_ids / source_session_ids：本次提取的来源（延迟提取可能跨
        多个 task/session），写入条目用于溯源。
        """
        now = datetime.now().isoformat()
        entries = [
            MemoryEntry(
                type=m.get("type", "fact"),
                value=m.get("value", ""),
                tags=m.get("tags", []),
                importance=m.get("importance", 3),
                scope=m.get("scope", "user"),
                source="auto_extract",
                supersedes_key=m.get("supersedes_key"),
                correction_reason=m.get("correction_reason", ""),
                fact_kind=m.get("fact_kind", ""),
                occurred_at=m.get("occurred_at"),
                valid_until=m.get("valid_until"),
                # 独立出现次数（护栏算出的下界，缺省 1）：落地后跨批次证据链才接得上（审查 H1）
                evidence_count=max(1, int(m.get("evidence_count") or 1)),
                ts=now,
                source_task_ids=source_task_ids or [],
                source_session_ids=source_session_ids or [],
            )
            for m in memories
        ]
        if not entries:
            return

        # 向量化：失败只记日志，绝不因为 embedding 不可用丢记忆（检索侧会自动降级为词法）
        await self._embed_entries(entries)

        for entry in entries:
            await self._storage.append_memory_entry(user_id, entry, workspace_id)

        # 失效缓存 + bump 版本，使增量记忆检测（本轮新增）生效
        self._memory_store.invalidate()
        self._memory_store.mark_modified()

    async def _embed_entries(self, entries: list[MemoryEntry]) -> None:
        """批量为新条目算向量（未配置模型或调用失败时静默跳过，留空待补算）。"""
        if not self._embedding_enabled or not self._embedding_model:
            return
        try:
            from crescent.capability.knowledge.embedder import embed_texts

            vectors = await embed_texts(self._llm, [e.value for e in entries])
        except Exception:
            logger.warning("记忆向量化失败，本次条目 embedding 留空待补算", exc_info=True)
            return
        for entry, vector in zip(entries, vectors, strict=False):
            if vector:
                entry.embedding = list(vector)
                entry.embedding_model = self._embedding_model

    # ── 辅助方法 ──────────────────────────────────────────────────────────────

    async def _build_existing_memories_context(
        self,
        user_id: str,
        workspace_id: str,
        conversation: str,
        *,
        include_user: bool = True,
    ) -> tuple[str, str]:
        """构建已有记忆上下文（必现段全量 + 其余按本批对话相关性取 top-N）。

        必现段由 ranking.select_must_include 派生（pinned / correction / weight≥4 且
        importance≥4），用户级与工作区级各按自己的名额截断，且**顺序稳定**；
        其余条目按与本批对话的相关性排序取 top-N（§11.1 #4）——原先是全局
        (weight, importance) stable 排序，与本批对话无关，模型看不到「这批对话可能
        重复的那几条」，去重与 supersede 判断都缺依据。

        前缀稳定性：`_EXTRACT_USER_TEMPLATE` 把 `{conversation_transcript}` 放在最前，
        user 消息整体本就无法命中 prefix cache；本段改相关性排序只影响本段，
        system prompt 与必现段的顺序都不动。
        """
        # 必现段（缓存为空时回退磁盘，避免"暂无记忆"导致重复提取）
        all_memories = await self._load_existing_entries(user_id, workspace_id)
        # 已过期的条目不再进「已有记忆」上下文（docs §9.3 候选池要求未过期）：
        # 否则模型会把过期信息当作「已有」而跳过重新提取
        active = filter_expired(
            [e for e in all_memories if e.is_active], datetime.now().strftime("%Y-%m-%d")
        )

        user_entries = (
            [e for e in active if getattr(e, "scope", "user") != "workspace"]
            if include_user
            else []
        )
        ws_entries = [e for e in active if getattr(e, "scope", "user") == "workspace"]
        # 候选池只由上面两个池组成：include_user=False 时全局条目必须**整体**排除
        # （否则仍会从必现段/其余段漏进 prompt）
        candidates = user_entries + ws_entries
        must_keys = select_must_include(user_entries, self._policy.cap_user) | select_must_include(
            ws_entries, self._policy.cap_workspace
        )
        must_entries = [e for e in candidates if e.key in must_keys]
        other_entries = [e for e in candidates if e.key not in must_keys]

        # 必现段全量格式化（按 stable 顺序，确保 byte-level 一致）
        if must_entries:
            core_lines = [
                f"- [{e.key}] [{e.type}] {e.value}"
                for e in self._stable_sort_memories(must_entries)
            ]
            core_text = "\n".join(core_lines)
        else:
            core_text = "（暂无必现记忆）"

        # 其余记忆按与本批对话的相关性取 top-N（§11.1 #4）
        if other_entries:
            query = self._build_relevance_query(conversation)
            ranked = await self._rank_relevant_memories(other_entries, query)
            top_n = ranked[: self._normal_inject_top_n]
            normal_lines = [f"- [{e.key}] [{e.type}] {e.value}" for e in top_n]
            normal_text = "\n".join(normal_lines)
        else:
            normal_text = "（暂无其他记忆）"

        return core_text, normal_text

    @staticmethod
    def _stable_sort_memories(entries: list[MemoryEntry]) -> list[MemoryEntry]:
        """稳定排序记忆条目：先按派生权重降序，再按 importance 降序，最后按 key 字典序。

        用于**必现段**：同一记忆库状态下输出完全一致，让该段在多次调用间 byte-level
        稳定；也用作「没有对话文本可依据」时其余段的兜底（`_rank_relevant_memories`）。
        """
        return sorted(
            entries,
            key=lambda e: (
                -int(getattr(e, "weight", 0) or 0),
                -int(getattr(e, "importance", 0) or 0),
                getattr(e, "key", "") or "",
            ),
        )

    @staticmethod
    def _build_relevance_query(conversation: str) -> str:
        """把整批对话转写压成一小段 query：取尾部若干非空行，再截到字数上限。

        不能直接拿整批转写当 query（审查 M1）：词面相似度的分母是 query 的词数，
        整批 50 条对话会把每条记忆的分数稀释一个量级；embedding 也不该吃整批对话
        （超长会失败并静默退化）。取尾部 ≈「这批对话最后在聊什么」，与 §11.1 #4 的
        「对话尾部 + 关键词」口径一致——关键词由尾部文本自身承载。
        """
        lines = [line.strip() for line in (conversation or "").splitlines() if line.strip()]
        if not lines:
            return ""
        tail = "\n".join(lines[-_RELEVANCE_QUERY_TAIL_LINES:])
        return tail[-_RELEVANCE_QUERY_MAX_CHARS:]

    async def _rank_relevant_memories(
        self, entries: list[MemoryEntry], query: str
    ) -> list[MemoryEntry]:
        """按与 query（对话尾部）的相关性排序（§11.1 #4）。

        打分口径与注入侧检索段一致（`ranking.relevance_similarity` = `max(词面, dense)`），
        但排序键**相关性优先**、`effective_weight` 只做同分次序：提取侧挑这批记忆是为了
        让模型看见「可能重复的已有条目」，一条高相关但权重低的条目同样必须进场；
        注入侧的 `sim × weight` 是「给用户看什么」的取舍，与这里不同。

        query 为空、未开向量、或条目本身没有向量时自动退化为词面乃至稳定排序，
        不会因为取不到 query 向量而让本段报错或清空。
        """
        if not query:
            return self._stable_sort_memories(entries)
        query_vector = await self._embed_query_vector(query)
        return sorted(
            entries,
            key=lambda e: (
                -relevance_similarity(e, query, query_vector),
                -effective_weight(e),
                getattr(e, "key", "") or "",
            ),
        )

    async def _embed_query_vector(self, query: str) -> list[float] | None:
        """query 文本的向量；未开向量 / 未配模型 / 失败 / 超时都返回 None（退化为纯词面）。"""
        if not self._embedding_enabled or not self._embedding_model or not query:
            return None
        try:
            from crescent.capability.knowledge.embedder import embed_query

            return await asyncio.wait_for(
                embed_query(self._llm, query), timeout=_QUERY_EMBED_TIMEOUT
            )
        except Exception:
            logger.debug("[Memory] 提取侧 query 向量化失败，本段退化为词面排序", exc_info=True)
            return None

    def _format_batch_with_context(
        self,
        context: list[tuple[int, dict]],
        batch: list[tuple[int, dict]],
    ) -> str:
        """本批对话 + 段首回带的「上文背景」。

        为什么回带：段是后验切的（间隔/顶格），段首那几条消息常带「它/那个/
        继续」之类的指代，孤立一段会读不出指代对象。背景只作理解用——按需求
        不宣称「已提取」，让模型仍然可以把上段没提干净的事实补进来，重复交给
        确定性去重（``_post_process``）兜住。
        """
        batch_text = self._format_conversation([row for _, row in batch])
        if self._overlap_messages <= 0 or not batch:
            return batch_text
        background = [
            (line, row) for line, row in context if line < batch[0][0]
        ][-self._overlap_messages :]
        if not background:
            return batch_text
        bg_text = self._format_conversation([row for _, row in background])
        if not bg_text:
            return batch_text
        return f"【上文背景】\n{bg_text}\n\n【本次对话】\n{batch_text}"

    @staticmethod
    def _format_conversation(messages: list[dict]) -> str:
        """将消息列表格式化为对话文本（包含时间戳和 agent 回复）。"""
        lines: list[str] = []
        for m in messages:
            role = m.get("role", "unknown")
            msg_type = m.get("type", "")
            ts = m.get("ts", "")

            # 跳过系统消息
            if msg_type == "system":
                continue

            # 确定内容：task_result 使用 result 字段（干净的回复文本）
            if msg_type == "task_result":
                content = m.get("result") or m.get("description", "")
            else:
                content = m.get("content", "")

            if not content:
                continue

            prefix = f"[{ts}] " if ts else ""
            lines.append(f"{prefix}{role}: {content}")
        return "\n".join(lines)

    @staticmethod
    def _parse_llm_response(response: str) -> list[dict]:
        """解析 LLM 返回的 JSON 数组。"""
        if not response:
            return []
        try:
            parsed = json.loads(response)
            if isinstance(parsed, list):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
        # 尝试从 markdown code block 提取
        import re

        match = re.search(r"```(?:json)?\s*\n?(.*?)```", response, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(1).strip())
                if isinstance(parsed, list):
                    return parsed
            except (json.JSONDecodeError, TypeError):
                pass
        logger.warning("Failed to parse LLM memory extraction response")
        return []
