"""MemoryFormatterMixin — 记忆获取：两段式注入 + 相似度记账。

对应 docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.3 / §9.4：

- **必现段**：`pinned` ∪ top(CAP, weight desc, freq desc)，先渲染、独立预算
  （不与检索段抢同一个池子）；
- **检索段**：候选池 − 必现段，`score = 相似度 × weight`，`相似度 ≥ τ_recall` 才入选；
- **记账**：每 task 一次（构建 StableContext 时）——全部 active 条目 +1 轮曝光，
  实际渲染且 `相似度 ≥ τ_hit` 的条目 +1 命中。

工作区可见性（docs/设计文档/配置说明.md §4.6）：工作区配置 `user_memory_visible=false` 时，
用户级（全局）记忆**不参与注入、复活与记账**（记忆轴只剩工作区级）；工作区级路径不受影响。

相似度 = `max(词面, dense)`：词面沿用 jieba 重叠（归一化到 0-1），dense 是条目
`embedding` 与 query 向量的余弦（bge-m3 两端都 L2 归一化 → 点积）。阈值口径需要可比
尺度，所以不用 RRF 的排名分（RRF 只给排名、不给相似度尺度）。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, NamedTuple

from crescent.capability.context.token_utils import estimate_tokens
from crescent.capability.memory.ranking import (
    MemoryPolicy,
    dense_similarity,
    distribution_stats,
    effective_weight,
    filter_expired,
    lexical_similarity,
    select_must_include,
)
from crescent.capability.memory.visibility import resolve_workspace_user_memory_visible
from crescent.models.memory import STATUS_ACTIVE

logger = logging.getLogger(__name__)


def _today() -> str:
    """今天的 `YYYY-MM-DD`（`valid_until` 比较基准）。"""
    return datetime.now().strftime("%Y-%m-%d")


class _Scored(NamedTuple):
    """一条候选的相似度打分（retrieval 段）。"""

    entry: Any
    sim: float  # hybrid 相似度（τ_recall 与排序用）
    hit_sim: float  # 记账相似度（dense 优先，无向量时退化为词面）


class MemoryFormatterMixin:
    """记忆检索、排序、截断与格式化（两段式注入 + 记账）。"""

    #: query 向量缓存条数上限（同一进程内同一 query 只算一次）
    _QUERY_EMBED_CACHE_MAX = 64
    #: query 向量化超时（秒）：超时/失败则本轮退化为纯词面检索
    _QUERY_EMBED_TIMEOUT = 5.0

    # ── 记忆口径 ────────────────────────────────────────────────────────────

    def _memory_policy(self) -> MemoryPolicy:
        """当前记忆口径（CompressionConfig → ranking.MemoryPolicy）。"""
        return MemoryPolicy.from_config(self._config)

    async def _is_user_memory_visible(self, workspace_id: str) -> bool:
        """本工作区是否可见用户级（全局）记忆（docs/设计文档/配置说明.md §4.6）。

        取不到配置 / 无 workspace_id 时按**可见**处理（fail-open，保持历史行为）。
        """
        return await resolve_workspace_user_memory_visible(self._storage, workspace_id)

    # ── 读取入口（task 模式：用户 / 工作区各自成段） ────────────────────────

    async def _load_user_memories(
        self, user_id: str, query: str = "", workspace_id: str = ""
    ) -> str:
        """加载用户记忆（必现段 + 检索段）并记账。

        工作区不可见用户级记忆时直接返回空串（不注入、不复活、不记账）。
        """
        if not await self._is_user_memory_visible(workspace_id):
            logger.debug("用户级记忆在本工作区不可见，跳过注入: ws=%s", workspace_id or "-")
            return ""
        entries = await self._ensure_user_entries(user_id)
        policy = self._memory_policy()
        # 命中即复活：在检索前跑，复活的条目本轮就能参与召回（docs §9.5）
        if await self._revive_matched_archived(user_id, "", query, policy):
            entries = await self._ensure_user_entries(user_id)
        # 候选池门槛：status=active（缓存保证）且未过期（docs §9.3）
        entries = filter_expired(entries, _today())
        if not entries:
            return ""
        text, hit_keys = await self._render_two_stage(
            entries,
            query=query,
            title="用户记忆",
            budget=self._config.user_memory_budget,
            cap=policy.cap_user,
            policy=policy,
        )
        await self._record_memory_round(user_id, "", hit_keys)
        return text

    async def _load_workspace_memories(
        self, user_id: str, workspace_id: str, query: str = ""
    ) -> str:
        """加载工作区记忆（必现段 + 检索段）并记账。

        工作区不可见用户级记忆时，复活的存量扫描也只扫工作区归档池。
        """
        entries = await self._ensure_workspace_entries(user_id, workspace_id)
        policy = self._memory_policy()
        if await self._revive_matched_archived(
            user_id,
            workspace_id,
            query,
            policy,
            include_user=await self._is_user_memory_visible(workspace_id),
        ):
            entries = await self._ensure_workspace_entries(user_id, workspace_id)
        entries = filter_expired(entries, _today())
        if not entries:
            return ""
        text, hit_keys = await self._render_two_stage(
            entries,
            query=query,
            title="工作空间记忆",
            budget=self._config.workspace_memory_budget,
            cap=policy.cap_workspace,
            policy=policy,
        )
        await self._record_memory_round(user_id, workspace_id, hit_keys)
        return text

    async def _ensure_user_entries(self, user_id: str) -> list:
        """取用户记忆条目（内存缓存未命中时从 storage 异步加载并注入缓存）。"""
        entries = self._memory_store.get_user_memories(user_id)
        if entries:
            return entries
        try:
            raw_entries = await self._storage.get_user_memory(user_id)
            if raw_entries:
                self._memory_store.load_index(user_id, raw_entries)
                entries = self._memory_store.get_user_memories(user_id)
        except Exception:
            logger.debug("读取用户记忆失败: user_id=%s", user_id, exc_info=True)
        return entries

    async def _ensure_workspace_entries(self, user_id: str, workspace_id: str) -> list:
        """取工作区记忆条目（内存缓存未命中时从 storage 异步加载并注入缓存）。"""
        entries = self._memory_store.get_workspace_memories(user_id, workspace_id)
        if entries:
            return entries
        try:
            raw_entries = await self._storage.get_workspace_memory(workspace_id)
            if raw_entries:
                self._memory_store.load_index(f"{user_id}:{workspace_id}", raw_entries)
                entries = self._memory_store.get_workspace_memories(user_id, workspace_id)
        except Exception:
            logger.debug("读取工作区记忆失败: ws=%s", workspace_id, exc_info=True)
        return entries

    # ── chat ⑥：两份记忆合并召回（排除 ① 已占用的条目） ─────────────────────

    async def _load_related_memories(
        self,
        user_id: str,
        workspace_id: str,
        query: str = "",
        *,
        exclude_keys: set[str] | None = None,
        max_entries: int = 0,
    ) -> tuple[str, str]:
        """chat ⑥：两份记忆**合并**召回（必现段 + 检索段），再按 scope 分组渲染。

        与 task 侧的两处差异（docs/审查与方案/上下文压缩定稿速查.md chat 节「记忆轴」）：

          - selection 不分 scope：用户记忆与工作区记忆合并后排序，按**条数**上限截断
            （task 是各自按 token 预算）；`max_entries` 只约束检索段，必现段不参与竞争；
          - **必须排除 ① 历史记忆已占用的条目**（同一信息在轴上只出现一次）。

        记账在本方法内完成（合并渲染只记一次）。

        Returns:
            (用户记忆文本, 工作区记忆文本)，无内容时为空串。
        """
        policy = self._memory_policy()
        # 工作区不可见用户级记忆时：合并召回只剩工作区级一份（不注入/不复活/不记账）
        visible = await self._is_user_memory_visible(workspace_id)
        user_entries = await self._ensure_user_entries(user_id) if visible else []
        ws_entries = await self._ensure_workspace_entries(user_id, workspace_id)
        if await self._revive_matched_archived(
            user_id, workspace_id, query, policy, include_user=visible
        ):
            user_entries = await self._ensure_user_entries(user_id) if visible else []
            ws_entries = await self._ensure_workspace_entries(user_id, workspace_id)
        user_entries = [
            e for e in user_entries if not exclude_keys or e.key not in exclude_keys
        ]
        ws_entries = [e for e in ws_entries if not exclude_keys or e.key not in exclude_keys]
        # 候选池门槛：未过期（docs §9.3）
        today = _today()
        user_entries = filter_expired(user_entries, today)
        ws_entries = filter_expired(ws_entries, today)
        if not user_entries and not ws_entries:
            return "", ""

        must_keys = select_must_include(
            user_entries, policy.cap_user
        ) | select_must_include(ws_entries, policy.cap_workspace)
        must_entries = [e for e in user_entries + ws_entries if e.key in must_keys]
        others = [e for e in user_entries + ws_entries if e.key not in must_keys]

        scored = await self._score_entries(others, query, policy, label="相关记忆(合并)")
        limit = max_entries if max_entries > 0 else policy.recall_n
        retrieval = [s for s in scored if s.sim >= policy.tau_recall][:limit]

        user_text, user_hits = self._render_scope_block(
            [e for e in must_entries if getattr(e, "scope", "user") != "workspace"],
            [s.entry for s in retrieval if getattr(s.entry, "scope", "user") != "workspace"],
            title="用户记忆",
            budget=self._config.user_memory_budget,
            ratio=policy.must_include_budget_ratio,
            hit_map={s.entry.key: s.hit_sim for s in retrieval},
            tau_hit=policy.tau_hit,
        )
        ws_text, ws_hits = self._render_scope_block(
            [e for e in must_entries if getattr(e, "scope", "user") == "workspace"],
            [s.entry for s in retrieval if getattr(s.entry, "scope", "user") == "workspace"],
            title="工作空间记忆",
            budget=self._config.workspace_memory_budget,
            ratio=policy.must_include_budget_ratio,
            hit_map={s.entry.key: s.hit_sim for s in retrieval},
            tau_hit=policy.tau_hit,
        )

        # 记账：两段渲染只记一次（user / workspace 各自的池子各 +1 轮曝光）
        # 用户级不可见时用户池没有参与渲染，记一轮会让未被注入的条目白白老化
        if visible:
            await self._record_memory_round(user_id, "", user_hits)
        await self._record_memory_round(user_id, workspace_id, ws_hits)
        return user_text, ws_text

    # ── 两段式渲染 ──────────────────────────────────────────────────────────

    async def _render_two_stage(
        self,
        entries: list,
        *,
        query: str,
        title: str,
        budget: int,
        cap: int,
        policy: MemoryPolicy,
    ) -> tuple[str, list[str]]:
        """单 scope 的两段式渲染（必现段独立预算 + 检索段剩余预算）。"""
        must_keys = select_must_include(entries, cap)
        must_entries = [e for e in entries if e.key in must_keys]
        scored = await self._score_entries(
            [e for e in entries if e.key not in must_keys], query, policy, label=title
        )
        retrieval = [s for s in scored if s.sim >= policy.tau_recall]
        return self._render_scope_block(
            must_entries,
            [s.entry for s in retrieval],
            title=title,
            budget=budget,
            ratio=policy.must_include_budget_ratio,
            hit_map={s.entry.key: s.hit_sim for s in retrieval},
            tau_hit=policy.tau_hit,
        )

    def _render_scope_block(
        self,
        must_entries: list,
        retrieval_entries: list,
        *,
        title: str,
        budget: int,
        ratio: float,
        hit_map: dict[str, float],
        tau_hit: float,
    ) -> tuple[str, list[str]]:
        """渲染一个 scope 的记忆块，返回 (文本, 命中 key)。

        必现段先渲染且只吃独立预算（`budget × ratio`），保证「必须在场」的条目
        不会因为相似度低而被检索段挤掉——这是「硬保证」的落点（docs §9.3）。
        """
        must_lines, must_keys, must_tokens = self._render_segment(
            must_entries, max(0, int(budget * max(0.0, min(1.0, ratio))))
        )
        rest_budget = max(0, budget - must_tokens)
        ret_lines, ret_keys, _ = self._render_segment(retrieval_entries, rest_budget)

        lines = must_lines + ret_lines
        if not lines:
            return "", []
        hit_keys = [k for k in ret_keys if hit_map.get(k, 0.0) >= tau_hit]
        if must_keys:
            logger.debug(
                "[Memory] %s: 必现 %d 条 / 检索 %d 条", title, len(must_keys), len(ret_keys)
            )
        return f"{title}:\n" + "\n".join(lines), hit_keys

    @staticmethod
    def _render_segment(entries: list, budget: int) -> tuple[list[str], list[str], int]:
        """按 token 预算渲染条目行，返回 (行, key, 消耗 token)。"""
        lines: list[str] = []
        keys: list[str] = []
        total = 0
        for entry in entries:
            line = f"- [{entry.type}] {entry.value}"
            line_tokens = estimate_tokens(line)
            if total + line_tokens > budget:
                break
            lines.append(line)
            keys.append(entry.key)
            total += line_tokens
        return lines, keys, total

    # ── 相似度与记账 ────────────────────────────────────────────────────────

    async def _score_entries(
        self, entries: list, query: str, policy: MemoryPolicy, *, label: str = ""
    ) -> list[_Scored]:
        """候选打分：`score = 相似度 × weight` 降序（无 query 时退化为 weight 排序）。"""
        if not entries:
            return []
        if not query:
            return [
                _Scored(entry=e, sim=1.0, hit_sim=0.0)
                for e in sorted(entries, key=lambda e: -effective_weight(e))
            ]
        query_vector = await self._query_vector(query)
        scored = [self._score_entry(e, query, query_vector) for e in entries]
        scored.sort(key=lambda s: (-(s.sim * effective_weight(s.entry)), -s.sim, s.entry.key))
        self._log_similarity_distribution(
            label or "记忆", scored, policy, dense=bool(query_vector)
        )
        return scored

    def _score_entry(self, entry, query: str, query_vector: list[float] | None) -> _Scored:
        """单条打分：词面（jieba 归一化）与 dense（余弦）取较大者。"""
        lexical = lexical_similarity(entry, query)
        dense = dense_similarity(entry, query_vector)
        sim = max(lexical, max(0.0, dense))
        # 记账口径按 §9.4：优先用 embedding 余弦；没有向量时才退化为词面
        hit_sim = dense if dense >= 0.0 else lexical
        return _Scored(entry=entry, sim=sim, hit_sim=hit_sim)

    async def _query_vector(self, query: str) -> list[float] | None:
        """query 向量（带缓存 + 超时 + 失败降级）：拿不到就只走词面。"""
        engine = getattr(self, "_llm_engine", None)
        if not query or engine is None:
            return None
        cache = self.__dict__.setdefault("_query_embed_cache", {})
        if query in cache:
            return cache[query]
        try:
            from crescent.capability.knowledge.embedder import embed_query

            vector = await asyncio.wait_for(
                embed_query(engine, query), timeout=self._QUERY_EMBED_TIMEOUT
            )
        except Exception:
            logger.debug("[Memory] query 向量化失败，本轮退化为词面检索", exc_info=True)
            return None
        if not vector:
            return None
        if len(cache) >= self._QUERY_EMBED_CACHE_MAX:
            cache.clear()
        cache[query] = vector
        return vector

    def suppress_memory_round(self, suppressed: bool) -> None:
        """临时关闭注入侧记账（S0 折叠后的二次 build 不该再记一轮曝光，审查 P2）。

        `base.assemble` 在「折叠后重建」时会再跑一次 `build_context`；若不关掉，
        同一个 task 的同一批记忆会记满两轮 R（提前触发归档、freq 被压低）。
        """
        self._memory_round_suppressed = suppressed

    async def _record_memory_round(
        self, user_id: str, workspace_id: str, hit_keys: list[str]
    ) -> None:
        """记账一轮：全部 active 条目 +1 轮曝光，命中条目 +1 命中（缓存 + 批量 UPDATE）。"""
        if getattr(self, "_memory_round_suppressed", False):
            return
        scope = "workspace" if workspace_id else "user"
        cache_key = f"{user_id}:{workspace_id}" if workspace_id else user_id
        self._memory_store.apply_round(cache_key, hit_keys)
        try:
            await self._storage.record_memory_round(
                user_id, workspace_id or None, hit_keys, scope
            )
        except Exception:
            logger.debug(
                "记忆记账失败: user=%s ws=%s", user_id, workspace_id or "-", exc_info=True
            )

    # ── 命中即复活（归档层） ─────────────────────────────────────────────────

    async def _revive_matched_archived(
        self,
        user_id: str,
        workspace_id: str,
        query: str,
        policy: MemoryPolicy,
        *,
        include_user: bool = True,
    ) -> list[str]:
        """命中即复活：归档条目达到 `tau_hit` 就恢复 active（docs §9.5，P1）。

        归档 = 「不参与常规召回」而不是「永久删除」，所以这里用**同一套相似度口径**
        在归档层再扫一遍：命中即回到 active 池（本轮立即可被检索），不命中就继续躺着。
        `pinned` / `correction` 本就不会被归档，不需要在这里特判。

        Args:
            include_user: 是否扫描用户级归档池（工作区不可见用户级记忆时传 False）。

        Returns:
            被复活的 key 列表（无 query / 开关关闭 / 无命中时为空）。
        """
        if not policy.revive_on_hit or not query:
            return []
        entries: list = (
            list(self._memory_store.get_archived_user_memories(user_id)) if include_user else []
        )
        if workspace_id:
            entries.extend(
                self._memory_store.get_archived_workspace_memories(user_id, workspace_id)
            )
        # 时效已过的归档条目不该被「复活」回热路径（命中即复活 ≠ 复活过期信息）
        entries = filter_expired(entries, _today())
        if not entries:
            return []
        scored = await self._score_entries(entries, query, policy, label="归档复活")
        revived = [s.entry.key for s in scored if s.hit_sim >= policy.tau_hit]
        if not revived:
            return []
        patches = [
            {
                "key": key,
                "status": STATUS_ACTIVE,
                "invalidated_at": "",
                "invalidate_reason": "",
            }
            for key in revived
        ]
        try:
            await self._storage.patch_memory_entries(patches)
        except Exception:
            logger.debug("[Memory] 命中即复活写回失败", exc_info=True)
            return []
        # 失效缓存：下轮从库里重新加载，复活条目回到 active 池
        self._memory_store.invalidate()
        self._memory_store.mark_modified()
        logger.info(
            "[Memory] 命中即复活 %d 条: %s", len(revived), ", ".join(sorted(revived)[:10])
        )
        return revived

    @staticmethod
    def _log_similarity_distribution(
        label: str, scored: list[_Scored], policy: MemoryPolicy, *, dense: bool
    ) -> None:
        """记录相似度分布（τ_recall / τ_hit 的标定数据，docs §9.4）。

        上面分别采样两套值：`sim` 是排序 / τ_recall 用的 hybrid 分，`hit` 是 τ_hit
        判定用的分（有向量时即余弦，无向量时退化为词面）。一行一条便于 grep / 后处理：

            [Memory] 相似度分布 label=用户记忆 n=12 dense=1 tau_recall=0.35 ... top=[...]
        """
        sims = [float(s.sim) for s in scored]
        hits = [float(s.hit_sim) for s in scored]
        sim_stats = distribution_stats(sims)
        hit_stats = distribution_stats(hits)
        over_recall = sum(1 for v in sims if v >= policy.tau_recall)
        over_hit = sum(1 for v in hits if v >= policy.tau_hit)
        top_sim = ", ".join(f"{v:.3f}" for v in sorted(sims, reverse=True)[:5])
        top_hit = ", ".join(f"{v:.3f}" for v in sorted(hits, reverse=True)[:5])
        logger.info(
            "[Memory] 相似度分布 label=%s n=%d dense=%d tau_recall=%.2f tau_hit=%.2f "
            "sim[max=%.3f p50=%.3f p80=%.3f p90=%.3f over=%d top=[%s]] "
            "hit[max=%.3f p50=%.3f p80=%.3f p90=%.3f over=%d top=[%s]]",
            label,
            sim_stats["n"],
            1 if dense else 0,
            policy.tau_recall,
            policy.tau_hit,
            sim_stats["max"],
            sim_stats["p50"],
            sim_stats["p80"],
            sim_stats["p90"],
            over_recall,
            top_sim,
            hit_stats["max"],
            hit_stats["p50"],
            hit_stats["p80"],
            hit_stats["p90"],
            over_hit,
            top_hit,
        )

    async def _load_workspace_config(self, workspace_id: str) -> dict | None:
        """加载工作区配置元数据，获取专家人设和 bindings。"""
        try:
            return await self._storage.get_workspace(workspace_id)
        except Exception as e:
            logger.debug("Failed to load workspace config: %s", e)
            return None
