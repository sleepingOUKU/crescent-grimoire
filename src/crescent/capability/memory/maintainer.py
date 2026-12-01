"""MemoryMaintainer（异步记忆维护，**与上下文压缩无关**）。

对应 docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.2 的节点 ② 与 ③：

- **触发**：`SESSION_IDLE`（轻量：结算 + 归档，不做 LLM 合并）；
  periodic 每 6h（`periodic_hours`）全量：补算 embedding → 结算 → 归档 → 合并 →
  旧归档 / blob / 队列清理。
- **结算**（②）：把本轮记账（`hits_since_settle` / `rounds_since_settle`）按半衰期
  遗忘后累加进 `H` / `R` → 派生 `freq` → `ladder()` 派生 `weight`（5 分池超额按
  `freq` 排名封顶 4），**一整个池子一次批量 UPDATE**；归档层也顺带补算 embedding，
  这样「命中即复活」在归档条目上也能用 dense 相似度。
- **归档**（②）：`freq` 过低 + 曝光足够 + 长期无命中 → `status=archived`
  （`invalidate_reason=decayed`，可复活）；`valid_until` 已过 → `expired`；
  `correction` / `pinned` 不走「零命中」这条路。
- **覆盖范围**：用户级与工作区级**都**结算（旧实现只处理用户级，
  见 docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.8「覆盖范围」）。
- **合并**（③）：同 `type` 簇内条数 ≥`policy.cluster_min_size`（默认 3）或簇内最大相似度
  ≥`policy.cluster_min_similarity`（默认 0.9）时交给 LLM 复核，产物继承簇的 `type`、
  `importance` 取 max、`hits` / `H` / `R` 累加；阈值可配置（docs §11.2 #5）。

本模块原名 ``capability/context/compressor.py``，因「挂在压缩包里」长期造成误解，
已按 docs/审查与方案/上下文管线架构方案.md §5/§6 迁出到 ``capability/memory/``。

上下文压缩 / 折叠已迁至策略层（docs/审查与方案/上下文管线架构方案.md §3）：
  - 父类模板方法（触发判定 / 降级阶梯 S0→S1→S2 / 折叠后重建握手）
    → ``capability/context/base.py``
  - ``task`` 模式折叠（游标 + 折叠记录）
    → ``capability/context/strategies/task.py``

设计文档: docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.2、
docs/设计文档/能力层_上下文与记忆.md §2
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from crescent.capability.memory.ranking import (
    MemoryPolicy,
    effective_weight,
    entity_key,
    is_expired,
    is_stale_event,
    settle_signals,
    should_archive,
)
from crescent.models.context import ChatMessage, CompressionConfig
from crescent.models.memory import (
    FACT_KIND_EVENT,
    INVALIDATE_CONFLICT,
    INVALIDATE_CONSOLIDATED,
    INVALIDATE_DECAYED,
    INVALIDATE_EXPIRED,
    STATUS_ARCHIVED,
    VALID_MEMORY_TYPES,
    normalize_memory_type,
)

logger = logging.getLogger(__name__)

#: 队列归档文件保留天数（内置常量）。
#: 原 ``compression.archive_retention_days``：异步压缩机制移除后该配置项已删除，
#: 定期清理仍需要一个保留期，故收敛为常量（2026-10-10）。
_ARCHIVE_RETENTION_DAYS = 30

# 合并触发的两个阈值（簇内条数下限 / 簇内最大相似度下限）已收编为配置项，
# 见 capability/memory/ranking.py::MemoryPolicy.cluster_min_size /
# cluster_min_similarity（docs §11.2 #5：原 _CLUSTER_MIN_SIZE / _CLUSTER_MIN_SIMILARITY，
# 并取代了没有读取者的 memory_consolidation_threshold / _interval_hours）。


@dataclass
class ConsolidationPlan:
    """一次 LLM 复核的产出：**合并组** + **冲突组**（docs §11.1 #3）。

    两者语义不同，必须分开表达：

    - `merges`：「信息等价 / 可归纳」→ 合成一条，被并条目归档（`consolidated`）；
    - `conflicts`：「同实体同维度但值互斥」→ 只能留一条，其余归档（`conflict`）。

    兼容旧格式：模型只返回裸数组时视为「只有合并组、没有冲突」。
    """

    merges: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[list[str]] = field(default_factory=list)


if TYPE_CHECKING:
    from crescent.core.event_bus import EventBus
    from crescent.core.llm_engine import LLMEngine
    from crescent.storage.blob_store import BlobStore
    from crescent.storage.storage_manager import StorageManager
else:
    from crescent.core.event_bus import EventType


class MemoryMaintainer:
    """异步记忆维护器（**与上下文压缩无关**）。

    监听 EventBus 事件，在后台执行记忆结算 / 归档 / 合并 / 清理。

    触发条件:
        - on_session_idle: 空闲时结算 + 归档（不调 LLM）
        - periodic: 每 6 小时补算 embedding + 结算 + 归档 + 合并 + 清理旧归档/blob/队列

    调用链路:
        EventBus.publish(SESSION_IDLE) → MemoryMaintainer._on_session_idle()

    说明：本类不做任何上下文压缩 / 折叠；上下文管线见
    ``docs/审查与方案/上下文管线架构方案.md``。
    """

    def __init__(
        self,
        storage_manager: StorageManager,
        llm_engine: LLMEngine,
        event_bus: EventBus,
        config: CompressionConfig | None = None,
        blob_store: BlobStore | None = None,
        memory_policy: MemoryPolicy | None = None,
        embedding_model: str = "",
        memory_store: Any = None,
    ) -> None:
        self._storage = storage_manager
        self._llm = llm_engine
        self._event_bus = event_bus
        self._config = config or CompressionConfig()
        self._policy = memory_policy or MemoryPolicy.from_config(self._config)
        # 补算 embedding 用（空 = 未配置向量模型，跳过补算）
        self._embedding_model = embedding_model
        # 内存缓存（可选注入）：结算后把新 weight 同步进缓存，下次注入立即生效
        self._memory_store = memory_store
        # 任务级 blob 存储（可选注入）：定期清理超期 blob 文件用；
        # 任务目录本身永久保留，只回收 blob（blob_retention_days）
        self._blob_store = blob_store
        self._periodic_task: asyncio.Task | None = None

    def register(self) -> None:
        """注册 EventBus 监听。

        归档/摘要任务已随 append-only 改造移除（docs/实现细节/定时任务与主动聊天机制详解.md），
        AGENT_TASK_END 不再订阅——记忆提取由 MemoryExtractor 负责。
        """
        self._event_bus.subscribe(EventType.SESSION_IDLE, self._on_session_idle)

    async def _on_session_idle(self, data: dict) -> None:
        """监听 SESSION_IDLE — 空闲时结算记忆（轻量分支，不调 LLM）。"""
        user_id = data.get("user_id", "") if data else ""
        workspace_id = data.get("workspace_id", "") if data else ""
        if not user_id:
            return
        await self.settle_user(user_id)
        if workspace_id:
            await self.settle_workspace(user_id, workspace_id)

    # ── 节点 ②：结算 + 归档 ────────────────────────────────────────────────

    async def settle_user(self, user_id: str) -> dict[str, int]:
        """结算用户级记忆池（补算 embedding → 重算 weight → 归档）。"""
        entries = await self._storage.get_user_memory(user_id)
        active = [e for e in entries if self._is_active(e)]
        archived = [e for e in entries if self._is_archived(e)]
        result = (
            await self._settle_pool(active, scope="user", user_id=user_id, workspace_id="")
            if active
            else {"settled": 0, "archived": 0, "embedded": 0}
        )
        # 归档层也要有向量：「命中即复活」用同一套相似度口径扫归档条目（docs §9.2 ②/§9.5）
        result["embedded"] += await self._backfill_embeddings(archived)
        return result

    async def settle_workspace(self, user_id: str, workspace_id: str) -> dict[str, int]:
        """结算工作区记忆池（旧实现完全不处理工作区记忆）。"""
        entries = await self._storage.get_workspace_memory(workspace_id)
        active = [e for e in entries if self._is_active(e)]
        archived = [e for e in entries if self._is_archived(e)]
        result = (
            await self._settle_pool(
                active, scope="workspace", user_id=user_id, workspace_id=workspace_id
            )
            if active
            else {"settled": 0, "archived": 0, "embedded": 0}
        )
        result["embedded"] += await self._backfill_embeddings(archived)
        return result

    async def settle_all(self) -> None:
        """结算所有用户 + 所有工作区的记忆池（定期任务）。"""
        try:
            user_ids = await self._storage.list_user_ids()
        except Exception as e:
            logger.warning("settle_all 读取用户列表失败: %s", e)
            return
        for uid in user_ids:
            try:
                await self.settle_user(uid)
                for workspace in await self._storage.list_workspaces(uid):
                    ws_id = str((workspace or {}).get("workspace_id") or "")
                    if ws_id:
                        await self.settle_workspace(uid, ws_id)
            except Exception as e:
                logger.warning("settle_all 处理用户 %s 失败: %s", uid, e)
        logger.info("记忆定期结算完成: %d 个用户", len(user_ids))

    async def _settle_pool(
        self,
        active: list[dict],
        *,
        scope: str,
        user_id: str,
        workspace_id: str,
    ) -> dict[str, int]:
        """结算一个池子：embedding 补算 → 派生 freq/weight → 归档。

        结算公式见 docs §9.4；这里只做「一个池子一次批量 UPDATE」，不再逐条写盘。
        """
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        embedded = await self._backfill_embeddings(active)

        patches: list[dict] = []
        archive_keys: list[str] = []
        expired_keys: list[str] = []
        for entry in active:
            key = str(entry.get("key") or "")
            # 时效到期：不再参与召回（注入侧已过滤），这里是它的归宿（docs §9.5）
            if is_expired(entry, today):
                expired_keys.append(key)
                continue
            days = self._days_since_settle(entry, now)
            patch = settle_signals(entry, days, self._policy)
            patch["key"] = key
            patch["settled_at"] = now.isoformat()
            if int(entry.get("hits_since_settle") or 0) > 0:
                # 本轮有命中 → 刷新 last_hit_at：归档判据里的「闲置天数」读的是它（§9.4）
                patch["last_hit_at"] = now.isoformat()
            # 记账清零：本轮记账已折进 H / R
            patch["hits_since_settle"] = 0
            patch["rounds_since_settle"] = 0
            patches.append(patch)
            if should_archive(entry, now, self._policy):
                archive_keys.append(patch["key"])

        self._cap_weight5(patches)
        settled = await self._storage.patch_memory_entries(
            [p for p in patches if p.get("key")]
        )
        archived = 0
        if archive_keys:
            archived = await self._storage.archive_memory_entries(
                archive_keys, INVALIDATE_DECAYED
            )
            logger.info(
                "记忆归档 %d 条（零命中超期）: scope=%s user=%s ws=%s",
                archived,
                scope,
                user_id,
                workspace_id or "-",
            )
        if expired_keys:
            expired = await self._storage.archive_memory_entries(
                expired_keys, INVALIDATE_EXPIRED
            )
            archived += expired
            logger.info(
                "记忆归档 %d 条（时效到期）: scope=%s user=%s ws=%s",
                expired,
                scope,
                user_id,
                workspace_id or "-",
            )
        # 结算结果同步回内存缓存（下次注入读到的就是新权重）
        if self._memory_store is not None:
            self._memory_store.apply_patches(patches)
            # 被归档/到期的条目要从缓存里立刻消失，否则下次注入仍可能读到它们
            if archive_keys or expired_keys:
                self._memory_store.invalidate()

        if settled or archived:
            logger.debug(
                "记忆结算: scope=%s user=%s ws=%s settled=%d embedded=%d archived=%d",
                scope,
                user_id,
                workspace_id or "-",
                settled,
                embedded,
                archived,
            )
        return {"settled": settled, "archived": archived, "embedded": embedded}

    @staticmethod
    def _is_active(entry: dict) -> bool:
        return (
            entry.get("status", "active" if entry.get("active", True) else "archived") == "active"
        )

    @staticmethod
    def _is_archived(entry: dict) -> bool:
        """归档状态（兼容迁移前 `active=False` 的旧数据）；`deleted` 不算。"""
        status = entry.get("status") or ("active" if entry.get("active", True) else "archived")
        return status == STATUS_ARCHIVED

    @staticmethod
    def _days_since_settle(entry: dict, now: datetime) -> float:
        """距上次结算的天数（`settled_at` → 回退 `ts`）；缺失/非法按 0 处理。"""
        stamp = str(entry.get("settled_at") or entry.get("ts") or "")
        if not stamp:
            return 0.0
        try:
            return max(0.0, (now - datetime.fromisoformat(stamp)).total_seconds() / 86400.0)
        except (ValueError, TypeError):
            return 0.0

    def _cap_weight5(self, patches: list[dict]) -> None:
        """5 分池名额：`weight=5` 超额时按 `freq` 排名，排名外封顶 4（docs §9.4）。"""
        cap = max(1, int(self._policy.weight5_cap or 1))
        fives = [p for p in patches if p.get("weight") == 5]
        if len(fives) <= cap:
            return
        fives.sort(key=lambda p: (-float(p.get("freq", 0.0)), str(p.get("key", ""))))
        for patch in fives[cap:]:
            patch["weight"] = 4
        logger.debug("5 分池超额：%d → %d 条封顶 4", len(fives), len(fives) - cap)

    async def _backfill_embeddings(self, entries: list[dict]) -> int:
        """补齐缺失 / 待重算的 embedding（失败只记日志，不阻塞结算）。

        待重算 = 有 `embedding_model` 且与当前配置模型不一致（换模型后的旧向量）。
        """
        if not self._embedding_model:
            return 0
        targets = [
            e
            for e in entries
            if not e.get("embedding")
            or (
                str(e.get("embedding_model") or "")
                and str(e.get("embedding_model")) != self._embedding_model
            )
        ]
        if not targets:
            return 0
        try:
            from crescent.capability.knowledge.embedder import embed_texts

            vectors = await embed_texts(self._llm, [str(e.get("value") or "") for e in targets])
        except Exception:
            logger.warning("记忆 embedding 补算失败（下一周期重试）", exc_info=True)
            return 0
        done = 0
        for entry, vector in zip(targets, vectors, strict=False):
            if not vector:
                continue
            await self._storage.set_memory_embedding(
                str(entry.get("key") or ""), list(vector), self._embedding_model
            )
            done += 1
        return done

    # ── 节点 ③：按类型簇合并 ──────────────────────────────────────────────

    async def consolidate_user(self, user_id: str) -> int:
        """用户级记忆合并（按类型 + 实体分簇 → 升级判定 → LLM 复核）。返回被并条数。"""
        # 候选池门槛：未过期（docs §9.3）。periodic 里 settle 先归档过期条目，但合并被
        # 单点调用时不能依赖那个顺序，故这里独立再过滤一次（与 settle 同口径）。
        today = datetime.now().strftime("%Y-%m-%d")
        stale_days = self._policy.habit_stale_event_days
        entries = [
            e
            for e in await self._storage.get_user_memory(user_id)
            if self._is_active(e)
            and not is_expired(e, today)
            # 已「退出合并池」的老事件（docs §11.1 #1④）：只是不再参与合并，**不归档**。
            # 时限 = `habit_stale_event_days` 独立配置（与升级跨度同值会让升级永不触发）
            and not is_stale_event(e, today, stale_days)
        ]
        if len(entries) < self._policy.cluster_min_size:
            return 0
        return await self._consolidate_pool(entries, user_id=user_id, workspace_id="")

    async def consolidate_workspace(self, user_id: str, workspace_id: str) -> int:
        """工作区级记忆合并（旧实现完全不处理工作区记忆）。"""
        today = datetime.now().strftime("%Y-%m-%d")
        stale_days = self._policy.habit_stale_event_days
        entries = [
            e
            for e in await self._storage.get_workspace_memory(workspace_id)
            if self._is_active(e)
            and not is_expired(e, today)
            and not is_stale_event(e, today, stale_days)
        ]
        if len(entries) < self._policy.cluster_min_size:
            return 0
        return await self._consolidate_pool(
            entries, user_id=user_id, workspace_id=workspace_id
        )

    async def consolidate_all(self) -> None:
        """对全部用户 + 全部工作区执行合并（定期任务）。"""
        try:
            user_ids = await self._storage.list_user_ids()
        except Exception as e:
            logger.warning("consolidate_all 读取用户列表失败: %s", e)
            return
        for uid in user_ids:
            try:
                await self.consolidate_user(uid)
                for workspace in await self._storage.list_workspaces(uid):
                    ws_id = str((workspace or {}).get("workspace_id") or "")
                    if ws_id:
                        await self.consolidate_workspace(uid, ws_id)
            except Exception as e:
                logger.warning("consolidate_all 处理用户 %s 失败: %s", uid, e)
        logger.info("记忆定期合并完成: %d 个用户", len(user_ids))

    async def _consolidate_pool(
        self, entries: list[dict], *, user_id: str, workspace_id: str
    ) -> int:
        """一个池子内的合并：三层分簇后送 LLM 复核（docs §11.1 #1 / #2）。

        第 1 层 `type`：不同记忆类型不互并（`correction` 整体跳过）。
        第 2 层 `entity_key`：同类型内**不同实体 / 主题不互并**（tags 近似实体，见
        `ranking.entity_key`；无 tags 的条目同属 `""` 桶 → 与改造前的整簇行为一致）。
        第 3 层沿用「组内 ≥`cluster_min_size` 条 或 组内最大相似度 ≥`cluster_min_similarity`」，
        且判定在**实体组内**做。组内满足升级条件时给 LLM 发升级指令（#1），但是否真把产物写成
        `habit` 由 `_consolidate_cluster` 在**产物子集**上重判一次（审查 #3）。
        """
        merged_total = 0
        for mem_type in VALID_MEMORY_TYPES:
            # correction 不参与普通合并（每条纠正都是独立规则，只允许被 supersede 替换）
            if mem_type == "correction":
                continue
            typed = [e for e in entries if normalize_memory_type(e.get("type")) == mem_type]
            if len(typed) < 2:
                continue
            for entity, group in self._group_by_entity(typed).items():
                if len(group) < 2:
                    continue
                # 触发条件（在实体组内判定）：组内 ≥N 条，或组内最大相似度 ≥S
                if (
                    len(group) < self._policy.cluster_min_size
                    and self._max_pairwise_similarity(group)
                    < self._policy.cluster_min_similarity
                ):
                    continue
                upgrade_allowed = self._should_upgrade_to_habit(group)
                try:
                    merged_total += await self._consolidate_cluster(
                        group,
                        user_id=user_id,
                        workspace_id=workspace_id,
                        upgrade_allowed=upgrade_allowed,
                    )
                except Exception as e:
                    logger.warning(
                        "合并簇失败: type=%s entity=%s user=%s: %s",
                        mem_type,
                        entity or "-",
                        user_id,
                        e,
                    )
        return merged_total

    @staticmethod
    def _group_by_entity(entries: list[dict]) -> dict[str, list[dict]]:
        """按 `ranking.entity_key` 把同类型条目分成实体组（键 `""` = 无实体，归一桶）。"""
        groups: dict[str, list[dict]] = {}
        for entry in entries:
            groups.setdefault(entity_key(entry), []).append(entry)
        return groups

    def _should_upgrade_to_habit(self, group: list[dict]) -> bool:
        """同实体事件型 fact 组是否满足「多次独立事件 → 习惯」的升级条件（docs §11.1 #1）。

        口径**偏保守**：要求组内**全部**条目都是 `fact` 且 `fact_kind == "event"`——混入
        一条状态型或其他类型，就说明这个实体不只是「反复发生的事件」，不该被归成习惯。
        其余条件：**独立出现次数合计**（`evidence_count`，缺省按 1 计）≥
        `habit_upgrade_min_events`，`occurred_at` 跨度 ≥ `habit_upgrade_min_span_days` 天，
        且**能证明是同一实体**（非空实体键 + 相似度，见下）。
        """
        policy = self._policy
        # 条数阈值看「独立出现次数」而不是条目数（审查 M2）：一条 `evidence_count=2` 的
        # 条目本身就承载两次独立出现，不能因为"只有两条"就判定证据不足；反过来，
        # 合并过的产物也不会因为「只剩一条」而永远无法升级。
        occurrences = sum(max(1, int(e.get("evidence_count") or 0)) for e in group)
        if occurrences < policy.habit_upgrade_min_events:
            return False
        # 「同一实体」证据一：tags 归一出非空实体键。无 tags 的条目全落 `""` 桶，
        # 不能因为「三条都有 occurred_at」就断言它们是同一件事（会误升成习惯）
        if not entity_key(group[0]):
            return False
        for entry in group:
            if normalize_memory_type(entry.get("type")) != "fact":
                return False
            if str(entry.get("fact_kind") or "") != FACT_KIND_EVENT:
                return False
        # 「同一实体」证据二：有向量时要求真的像同一件事
        if self._upgrade_similarity(group) < policy.cluster_min_similarity:
            return False
        span = self._occurred_span_days(group)
        return span is not None and span >= policy.habit_upgrade_min_span_days

    def _upgrade_similarity(self, group: list[dict]) -> float:
        """升级所需的「同一实体」相似度：≥2 条带向量时取最大两两余弦，否则用标签交集兜底。"""
        vectors = [e.get("embedding") for e in group if e.get("embedding")]
        if len(vectors) >= 2:
            return self._max_pairwise_similarity(group)
        common: set[str] = set()
        for index, entry in enumerate(group):
            tags = {str(t) for t in (entry.get("tags") or []) if str(t)}
            common = tags if index == 0 else common & tags
        return 1.0 if common else 0.0


    @staticmethod
    def _occurred_span_days(group: list[dict]) -> int | None:
        """组内 `occurred_at` 的时间跨度（天）；可用日期少于 2 个或全部非法时返回 None。"""
        days: list[datetime] = []
        for entry in group:
            text = str(entry.get("occurred_at") or "")[:10]
            if not text:
                continue
            try:
                days.append(datetime.strptime(text, "%Y-%m-%d"))
            except ValueError:
                continue
        if len(days) < 2:
            return None
        return (max(days) - min(days)).days

    @staticmethod
    def _max_pairwise_similarity(cluster: list[dict]) -> float:
        """簇内最大两两余弦（无向量的条目跳过；少于 2 条带向量时返回 0）。"""
        vectors = [e.get("embedding") for e in cluster if e.get("embedding")]
        best = 0.0
        for i, left in enumerate(vectors):
            for right in vectors[i + 1 :]:
                if len(left) != len(right):
                    continue
                best = max(
                    best,
                    sum(float(a) * float(b) for a, b in zip(left, right, strict=False)),
                )
        return best

    async def _consolidate_cluster(
        self,
        cluster: list[dict],
        *,
        user_id: str,
        workspace_id: str,
        upgrade_allowed: bool = False,
    ) -> int:
        """LLM 复核一个簇 → 写回合并产物（含记账累加）→ 归档被并条目（`consolidated`）。

        `upgrade_allowed` 只表示「整组满足升级判据，可以给 LLM 发升级指令」；**是否真把
        产物改成 habit，要在产物子集上重判一次**（docs §11.1 #1 / 审查 #3）——否则组内
        只并了两条、时间跨度不足的子集也会被强行写成 habit。
        """
        plan = await self._request_consolidation(
            cluster, upgrade_to="habit" if upgrade_allowed else ""
        )
        by_key = {str(e.get("key") or ""): e for e in cluster}
        merged_keys: list[str] = []
        product_keys: set[str] = set()
        for item in plan.merges:
            keep_key = str(item.get("keep_key") or "")
            merge_keys = [str(k) for k in (item.get("merge_keys") or []) if k != keep_key]
            merge_entries = [by_key[k] for k in merge_keys if k in by_key]
            if not merge_entries:
                continue
            sources = self._collect_cluster_sources(merge_entries)
            keep = by_key.get(keep_key)

            if keep is None:
                # LLM 没给（或给了不存在的）keep_key：新建一条（继承簇的 type / scope）
                keep = self._new_consolidated_entry(item, merge_entries, sources)
                subset = list(merge_entries)
            else:
                subset = [keep, *merge_entries]
                keep = self._merged_entry(keep, item, merge_entries, sources)
            if upgrade_allowed and self._should_upgrade_to_habit(subset):
                # 升级产物：覆盖 type，fact_kind 与 type 保持一致，时间取子集里最早的事件
                keep["type"] = "habit"
                keep["fact_kind"] = ""
                keep["occurred_at"] = self._earliest_occurred_at(subset)
            product_key = str(keep.get("key") or "")
            await self._storage.append_memory_entry(
                user_id, self._entry_from_dict(keep), workspace_id or None
            )
            if product_key:
                # 合并改了 value / type → 旧向量不再对应当前文本，显式清空待下次结算重算
                await self._storage.set_memory_embedding(product_key, None, "")
                keep["embedding"] = None
                keep["embedding_model"] = ""
                product_keys.add(product_key)
            by_key[product_key] = keep
            merged_keys.extend(str(e.get("key") or "") for e in merge_entries)

        # 去重，且绝不能归档本轮刚写出的产物（LLM 可能把产物 key 又列进另一条的 merge_keys）
        archive_keys = [
            key for key in dict.fromkeys(merged_keys) if key and key not in product_keys
        ]
        # 冲突（docs §11.1 #3）：在同一簇里判「同实体同维度、值互斥」，只留一条
        conflict_keys = self._resolve_conflicts(
            plan.conflicts, by_key, consumed=set(merged_keys) | product_keys
        )
        archived = 0
        if archive_keys:
            await self._storage.archive_memory_entries(archive_keys, INVALIDATE_CONSOLIDATED)
            archived = len(archive_keys)
            logger.info(
                "合并记忆 %d 条: user=%s ws=%s",
                archived,
                user_id,
                workspace_id or "-",
            )
        if conflict_keys:
            await self._storage.archive_memory_entries(conflict_keys, INVALIDATE_CONFLICT)
            logger.info(
                "冲突归档 %d 条: user=%s ws=%s keys=%s",
                len(conflict_keys),
                user_id,
                workspace_id or "-",
                ",".join(conflict_keys),
            )
        if (archive_keys or conflict_keys) and self._memory_store is not None:
            self._memory_store.invalidate()
        return archived

    def _resolve_conflicts(
        self,
        groups: list[list[str]],
        by_key: dict[str, dict],
        *,
        consumed: set[str],
    ) -> list[str]:
        """把 LLM 报出的冲突组落成「一条胜出、其余归档 `conflict`」。

        确定性护栏（不信 LLM 的自我判断，只借它的语义判断）：

        - 组里只保留**同一簇内、还没被合并吃掉**的条目；
        - 只有 `_is_conflict_eligible` 的条目才算数——事件型 fact / habit / correction
          即便模型把它们列进冲突组也一律忽略；
        - 有效条目不足两条 → 整组跳过；
        - 胜者由 `_conflict_winner` 纯函数决定，同一输入永远同一结果；
        - 一条条目在多个组里出局时只归档一次（`consumed` 累积）。
        """
        losers: list[str] = []
        for group in groups:
            keys = list(dict.fromkeys(str(k) for k in group if str(k)))
            entries = [
                by_key[key]
                for key in keys
                if key in by_key
                and key not in consumed
                and self._is_conflict_eligible(by_key[key])
            ]
            if len(entries) < 2:
                continue
            winner = self._conflict_winner(entries)
            winner_key = str(winner.get("key") or "")
            group_losers = [
                str(entry.get("key") or "")
                for entry in entries
                if str(entry.get("key") or "") != winner_key
            ]
            losers.extend(key for key in group_losers if key)
            consumed.update(group_losers)
            logger.info(
                "冲突判定: 保留 %s（weight=%s），归档 %s",
                winner_key,
                effective_weight(winner),
                ",".join(key for key in group_losers if key),
            )
        return list(dict.fromkeys(key for key in losers if key))

    @staticmethod
    def _is_conflict_eligible(entry: dict) -> bool:
        """能否参与「互斥不并存」判定（docs §11.1 #3）。

        只有**同一维度可以取不同值**的类型才谈得上冲突：`preference` / `relationship`，
        以及**状态型** `fact`；事件型 fact 只是时间不同、`habit` 是行为规律、
        `correction` 是规则，都不判冲突（它们分别交给合并 / 归档 / supersede）。
        """
        mem_type = normalize_memory_type(entry.get("type"))
        if mem_type in ("preference", "relationship"):
            return True
        if mem_type != "fact":
            return False
        return str(entry.get("fact_kind") or "") != FACT_KIND_EVENT and not entry.get("occurred_at")

    @staticmethod
    def _conflict_winner(entries: list[dict]) -> dict:
        """互斥条目的胜者：`pinned` 优先 → `weight` → `importance` → `ts` 新者。

        纯确定性（不摇骰子）：同一输入永远给同一结果，否则每次结算都会换一条留下。
        """
        return max(
            entries,
            key=lambda e: (
                1 if e.get("pinned") else 0,
                effective_weight(e),
                int(e.get("importance") or 3),
                str(e.get("ts") or ""),
            ),
        )

    def _merged_entry(
        self,
        keep: dict,
        item: dict,
        merge_entries: list[dict],
        sources: dict[str, list[str]],
    ) -> dict:
        """被保留条目的合并结果：改 value/tags/importance + **记账累加**（docs §9.2 ③）。

        记账必须累加：否则「被并进高权重条目」的历史命中会凭空消失，
        `freq` 被稀释成「刚出生的条目」，合并反而惩罚了高频记忆。
        """
        merged = dict(keep)
        merged["value"] = str(item.get("new_value") or keep.get("value") or "")
        merged["tags"] = list(item.get("new_tags") or keep.get("tags") or [])
        merged["importance"] = max(
            int(keep.get("importance") or 3),
            int(item.get("new_importance") or 3),
            *(int(e.get("importance") or 3) for e in merge_entries),
        )
        merged["source"] = "consolidation"
        merged["source_task_ids"] = self._merge_ids(
            keep.get("source_task_ids"), sources["task_ids"]
        )
        merged["source_session_ids"] = self._merge_ids(
            keep.get("source_session_ids"), sources["session_ids"]
        )
        merged.update(self._accumulate_signals([keep, *merge_entries]))
        # fact_kind 继承：keep 优先，缺失则取被并条目里第一个非空
        merged["fact_kind"] = str(
            keep.get("fact_kind")
            or next((e.get("fact_kind") for e in merge_entries if e.get("fact_kind")), "")
        )
        # 证据累加：每次合并都在累积「独立出现次数」（升级判据与跨批次 habit 证据要用）
        merged["evidence_count"] = self._accumulate_evidence([keep, *merge_entries])
        if not merged.get("occurred_at"):
            merged["occurred_at"] = self._earliest_occurred_at(merge_entries)
        return merged

    @staticmethod
    def _accumulate_signals(entries: list[dict]) -> dict[str, Any]:
        """命中 / 曝光的累加（hits、待结算计数、带遗忘强度全加上）。"""
        return {
            "hits": sum(int(e.get("hits") or 0) for e in entries),
            "hits_since_settle": sum(int(e.get("hits_since_settle") or 0) for e in entries),
            "rounds_since_settle": sum(int(e.get("rounds_since_settle") or 0) for e in entries),
            "hit_strength": sum(float(e.get("hit_strength") or 0.0) for e in entries),
            "exposure_strength": sum(float(e.get("exposure_strength") or 0.0) for e in entries),
            "weight": max(int(e.get("weight") or 0) for e in entries),
        }

    @staticmethod
    def _accumulate_evidence(entries: list[dict]) -> int:
        """`evidence_count` 累加：每个条目至少代表 1 次独立出现（缺字段时退化为条目数）。"""
        return sum(max(1, int(e.get("evidence_count") or 0)) for e in entries)

    def _new_consolidated_entry(
        self,
        item: dict,
        merge_entries: list[dict],
        sources: dict[str, list[str]],
    ) -> dict:
        """LLM 未给 keep_key 时新建合并产物（type 继承簇，权重取簇内 max）。"""
        from crescent.models.memory import generate_key

        newest = max(merge_entries, key=lambda e: str(e.get("ts") or ""))
        return {
            "type": normalize_memory_type(newest.get("type")),
            "key": generate_key(),
            "value": str(item.get("new_value") or ""),
            "tags": list(item.get("new_tags") or []),
            "importance": max(int(e.get("importance") or 3) for e in merge_entries),
            "scope": newest.get("scope", "user"),
            "source": "consolidation",
            "status": "active",
            "source_task_ids": sources["task_ids"],
            "source_session_ids": sources["session_ids"],
            "ts": datetime.now().isoformat(),
            "occurred_at": self._earliest_occurred_at(merge_entries),
            # 上一批发现的字段丢失：新建产物必须带上 fact_kind 与 evidence_count，
            # 否则合并一次就把「事件型」和「独立出现次数」丢掉（升级判据随之失效）
            "fact_kind": next(
                (str(e.get("fact_kind")) for e in merge_entries if e.get("fact_kind")), ""
            ),
            "evidence_count": self._accumulate_evidence(merge_entries),
            **self._accumulate_signals(merge_entries),
        }

    @staticmethod
    def _earliest_occurred_at(cluster: list[dict]) -> str | None:
        """合并产物取簇内最早的 occurred_at（事件型事实合并时保留最初发生日）。"""
        days = sorted(str(e.get("occurred_at")) for e in cluster if e.get("occurred_at"))
        return days[0] if days else None

    @staticmethod
    def _entry_from_dict(data: dict):
        """dict → MemoryEntry（丢弃非模型字段，如 workspace_id）。"""
        from crescent.models.memory import MemoryEntry

        return MemoryEntry(
            **{k: v for k, v in data.items() if k in MemoryEntry.__dataclass_fields__}
        )

    @staticmethod
    def _merge_ids(existing: Any, extra: list[str]) -> list[str]:
        """合并来源 id（保序去重）。"""
        values = existing if isinstance(existing, list) else [existing] if existing else []
        merged = [str(v) for v in values if v]
        merged.extend(v for v in extra if v not in merged)
        return merged

    @staticmethod
    def _collect_cluster_sources(entries: list[dict]) -> dict[str, list[str]]:
        """收集被并条目的来源 id（合并产物要**并集继承**，否则溯源过滤永不生效）。"""
        bucket: dict[str, list[str]] = {"task_ids": [], "session_ids": []}
        for entry in entries:
            # 变量名避开 dataclasses.field（本模块 import 了它，F402 会报遮蔽）
            for attr, key in (
                ("source_task_ids", "task_ids"),
                ("source_session_ids", "session_ids"),
            ):
                values = entry.get(attr) or []
                if isinstance(values, str):
                    values = [values]
                for value in values:
                    text = str(value or "")
                    if text and text not in bucket[key]:
                        bucket[key].append(text)
        return bucket

    async def _request_consolidation(
        self, cluster: list[dict], *, upgrade_to: str = ""
    ) -> ConsolidationPlan:
        """向 LLM 请求**同类型同实体簇内**的合并建议与冲突组。

        `upgrade_to == "habit"` 时追加方向性指令：把「同一实体的多次事件」归纳成一条
        **习惯型**记忆（写行为规律 / 频次，不罗列单次事件），见 docs §11.1 #1。
        冲突（§11.1 #3）与合并**分别**输出：合并是「等价 → 合成一条」，冲突是
        「互斥 → 只能留一条」。
        """
        memory_lines = [
            f"- [{e.get('type', 'fact')}] key={e.get('key', '')} tags={e.get('tags', [])}: "
            f"{e.get('value', '')} (importance={e.get('importance', 3)})"
            f"{' (冲突可判)' if self._is_conflict_eligible(e) else ''}"
            for e in cluster
        ]
        memory_text = "\n".join(memory_lines)

        # 升级路径（docs §11.1 #1）：本组是「同一实体的多次事件」，要归纳成习惯而非罗列
        upgrade_rule = (
            "6. 【升级】以上条目是**同一实体的多次事件**，请归纳出一条**习惯型**记忆："
            "value 写行为规律 / 频次（例如「每周至少喝 3 次咖啡」），不要罗列单次事件；"
            "keep_key 选最能代表该条规律的一条\n"
            if upgrade_to == "habit"
            else ""
        )

        prompt = (
            "你是一个记忆整理助手。请分析以下**同一类型**的用户记忆列表，"
            "识别语义重复或相近的条目并合并，并指出**互相矛盾**的条目。\n\n"
            f"## 当前记忆列表\n{memory_text[:4000]}\n\n"
            "## 合并规则\n"
            "1. 只合并表达相同或高度相似信息的条目，语义不同的不要强行合并\n"
            "2. 合并后的 value 应保留最重要的信息，避免冗余\n"
            "3. 被合并条目的关键标签要合并进 new_tags\n"
            "4. new_importance 取被合并条目中的最高值\n"
            "5. 同一主题的事件型事实若只是时间不同，不要合并（交给归档）\n"
            f"{upgrade_rule}"
            "7. 【冲突】同一实体、同一维度、值互相排斥的条目（例如「下班时间是 17:30」"
            "与「下班时间是 18:00」、「喜欢咖啡」与「不喜欢咖啡」）不能并存：把互斥的 key "
            "放进同一个 conflicts 组。**只对标注了「冲突可判」的条目判断**；可以共存的"
            "（时间不同的事件、互补的属性）不算冲突；冲突条目**不要**再放进 merges\n"
            "## 返回格式\n"
            '返回 JSON 对象：{"merges": [{"keep_key": "...", "merge_keys": ["..."], '
            '"new_value": "...", "new_tags": ["..."], "new_importance": 3, "reason": "..."}], '
            '"conflicts": [{"keys": ["...", "..."], "reason": "..."}]}\n'
            "没有可合并的条目时 merges 给 []，没有冲突时 conflicts 给 []。"
        )

        response = await self._llm.chat(
            [ChatMessage(role="user", content=prompt)],
            purpose="memory",
        )
        return self._parse_consolidation_response(response)

    # 兼容旧名（Web / 测试仍可能引用）：语义已改为「结算」与「按簇合并」
    async def merge_memories(self, user_id: str) -> None:
        """Deprecated alias：结算用户级记忆（旧名保留一个版本周期）。"""
        await self.settle_user(user_id)

    async def merge_all_memories(self) -> None:
        """Deprecated alias：结算全部用户 + 工作区。"""
        await self.settle_all()

    async def consolidate_memories(self, user_id: str) -> None:
        """Deprecated alias：用户级合并。"""
        await self.consolidate_user(user_id)

    async def consolidate_all_memories(self) -> None:
        """Deprecated alias：全部用户 + 工作区合并。"""
        await self.consolidate_all()

    @staticmethod
    def _parse_consolidation_response(response: str) -> ConsolidationPlan:
        """解析 LLM 返回的合并 / 冲突建议。

        接受两种形状：新格式（对象，`merges` + `conflicts`）与**旧格式裸数组**
        （只当合并组，冲突为空）——小模型偶尔会退化成旧格式，不能因此丢掉整批合并。
        """
        if not response:
            return ConsolidationPlan()
        import json
        import re

        text = response.strip()
        match = re.search(r"```(?:json)?\s*\n?(.*?)```", response, re.DOTALL)
        if match:
            text = match.group(1).strip()
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            logger.warning("Failed to parse consolidation response")
            return ConsolidationPlan()

        if isinstance(payload, list):
            return ConsolidationPlan(merges=[i for i in payload if isinstance(i, dict)])
        if not isinstance(payload, dict):
            logger.warning("Failed to parse consolidation response")
            return ConsolidationPlan()

        raw_merges = payload.get("merges")
        if raw_merges is None:
            raw_merges = payload.get("consolidations") or []
        merges = [i for i in raw_merges if isinstance(i, dict)]

        conflicts: list[list[str]] = []
        for group in payload.get("conflicts") or []:
            if isinstance(group, dict):
                raw_keys = group.get("keys") or group.get("merge_keys") or []
            elif isinstance(group, list):
                raw_keys = group
            else:
                continue
            keys = list(dict.fromkeys(str(k) for k in raw_keys if str(k)))
            if len(keys) >= 2:
                conflicts.append(keys)
        return ConsolidationPlan(merges=merges, conflicts=conflicts)

    # ── 定期清理（与记忆无关的旧归档 / blob / 队列） ────────────────────────

    async def cleanup_queue(self) -> None:
        """清理队列: 归档已完成的事件，保留活跃事件。"""
        try:
            await self._storage.archive_queue()
            logger.debug("Queue cleanup completed")
        except Exception as e:
            logger.warning("cleanup_queue failed: %s", e)

    def start_periodic_cleanup(self) -> None:
        """启动定期任务（默认每 6 小时，periodic_hours 可配置）。"""
        interval = self._config.periodic_hours * 3600

        async def _periodic():
            while True:
                await asyncio.sleep(interval)  # periodic_hours 小时
                logger.debug("MemoryMaintainer: 执行定期维护")
                # ② 结算 + 归档（含 embedding 补算） → ③ 按类型簇合并
                await self.settle_all()
                await self.consolidate_all()
                try:
                    removed = await self._storage.cleanup_old_archives(_ARCHIVE_RETENTION_DAYS)
                    if removed:
                        logger.info("Archives cleaned: %d files", len(removed))
                except Exception as e:
                    logger.warning("cleanup_old_archives failed: %s", e)
                await self.cleanup_expired_blobs()
                await self.cleanup_all_queues()

        self._periodic_task = asyncio.create_task(_periodic())

    async def stop_periodic_cleanup(self) -> None:
        """停止定期清理任务。"""
        if self._periodic_task:
            self._periodic_task.cancel()
            try:
                await self._periodic_task
            except asyncio.CancelledError:
                pass

    async def cleanup_expired_blobs(self) -> None:
        """定期任务：清理超期 blob 文件（任务目录永久保留）。

        被清理的 ref_id 在 read_blob 时返回「已清理，请重新查询」提示
        （见 blob_tools.ReadBlobTool），保留天数由 blob_retention_days 控制。
        """
        if self._blob_store is None:
            return
        try:
            removed, freed = await self._blob_store.cleanup_expired(
                self._config.blob_retention_days
            )
            if removed:
                logger.info("Blob cleanup: %d files, %.1f KB freed", removed, freed / 1024)
        except Exception as e:
            logger.warning("cleanup_expired_blobs failed: %s", e)

    async def cleanup_all_queues(self) -> None:
        """清理所有队列（定期任务）。"""
        try:
            await self.cleanup_queue()
        except Exception as e:
            logger.warning("cleanup_all_queues failed: %s", e)
