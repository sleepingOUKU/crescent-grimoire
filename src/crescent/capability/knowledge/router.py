"""KnowledgeRouter — 多库路由（query → 目标 collection 列表）。

两级路由:
  L0 短路: 无库 → empty；单库 → single；route.enabled=False → fanout 全库
  L1 关键词打分: keywords 整串命中 +2.0、name 命中 +1.5、description 分词交集 +1.0/词（上限 3）
     best >= keyword_min_score 且 best >= second * margin → keyword 命中
  L2 歧义/全 0: use_llm_fallback 且配置了 classify 模型 → LLM 选库；失败降级 top-k/全量 fanout

Router 归 KnowledgeManager 持有调用，Retriever 保持纯检索（只接受明确 collection 列表）。

设计文档: docs/设计文档/知识库与RAG.md §5.2
"""

from __future__ import annotations

import logging

from crescent.capability.knowledge.tokenize import tokenize
from crescent.models.knowledge import CollectionMeta, RouteDecision
from crescent.storage.knowledge_store import KnowledgeStore

logger = logging.getLogger(__name__)

_KW_HIT = 2.0  # keywords 整串命中
_NAME_HIT = 1.5  # name 命中
_DESC_PER_TOKEN = 1.0
_DESC_CAP = 3.0  # description 分词交集加分上限


class KnowledgeRouter:
    """知识库路由器 — 按 query 语义自动选择目标 collection。"""

    def __init__(self, engine, config_manager, store: KnowledgeStore) -> None:
        self._engine = engine
        self._config = config_manager
        self._store = store

    def _route_cfg(self) -> dict:
        cfg = self._config.get_knowledge_config().get("route", {})
        return {
            "enabled": cfg.get("enabled", True),
            "max_collections": cfg.get("max_collections", 2),
            "keyword_min_score": cfg.get("keyword_min_score", 1.0),
            "margin": cfg.get("margin", 1.5),
            "use_llm_fallback": cfg.get("use_llm_fallback", True),
            "max_fanout": cfg.get("max_fanout", 3),
        }

    async def route(
        self,
        query: str,
        max_collections: int | None = None,
    ) -> RouteDecision:
        """为 query 选择目标 collection 列表。"""
        rcfg = self._route_cfg()
        metas = self._store.list_collection_metas()
        max_collections = max_collections or rcfg["max_collections"]

        # L0 短路
        if not metas:
            return RouteDecision(collections=[], method="empty", reason="无任何知识库")
        if len(metas) == 1:
            return RouteDecision(
                collections=[metas[0].name],
                method="single",
                reason="仅一个知识库",
            )
        if not rcfg["enabled"]:
            return RouteDecision(
                collections=[m.name for m in metas][: rcfg["max_fanout"]],
                method="fanout",
                reason="路由已禁用，全库检索",
            )

        # L1 关键词打分
        scores = self._keyword_scores(query, metas)
        ranked = sorted(scores.items(), key=lambda x: -x[1])
        best_name, best_score = ranked[0]
        second_score = ranked[1][1] if len(ranked) > 1 else 0.0

        if best_score >= rcfg["keyword_min_score"] and best_score >= second_score * rcfg["margin"]:
            selected = [best_name]
            # 次优库也显著相关时并入（不超过 max_collections）
            for name, sc in ranked[1:]:
                if len(selected) >= max_collections:
                    break
                if sc >= rcfg["keyword_min_score"]:
                    selected.append(name)
            logger.debug(
                "[Router] keyword 命中: query=%.60r → %s (scores=%s)",
                query,
                selected,
                scores,
            )
            return RouteDecision(
                collections=selected,
                method="keyword",
                reason=f"关键词命中 {best_name} (score={best_score:.1f})",
                scores=scores,
            )

        # L2 歧义/全 0 → LLM 兜底（失败降级 fanout）
        if rcfg["use_llm_fallback"]:
            picked = await self._llm_classify(query, metas)
            if picked:
                logger.info("[Router] LLM 选库: query=%.60r → %s", query, picked)
                return RouteDecision(
                    collections=picked[:max_collections],
                    method="llm",
                    reason="LLM 分类选库",
                    scores=scores,
                )

        # 降级：有分取 top-k，全 0 全量 fanout
        if best_score > 0:
            selected = [name for name, _ in ranked[:max_collections]]
            reason = "关键词打分歧义，取 top-k"
        else:
            selected = [m.name for m in metas][: rcfg["max_fanout"]]
            reason = "无可判别特征，全库检索"
        logger.info("[Router] fanout: query=%.60r → %s (%s)", query, selected, reason)
        return RouteDecision(collections=selected, method="fanout", reason=reason, scores=scores)

    # ── L1: 关键词打分 ────────────────────────────────────

    @staticmethod
    def _keyword_scores(query: str, metas: list[CollectionMeta]) -> dict[str, float]:
        """keywords 整串命中 +2.0、name 命中 +1.5、description 分词交集 +1.0/词（上限 3）。"""
        q = query.lower()
        q_tokens = set(tokenize(query))
        scores: dict[str, float] = {}
        for meta in metas:
            score = 0.0
            for kw in meta.keywords:
                if kw and kw.lower() in q:
                    score += _KW_HIT
            if meta.name and meta.name.lower() in q:
                score += _NAME_HIT
            if meta.description:
                overlap = q_tokens & set(tokenize(meta.description))
                score += min(len(overlap) * _DESC_PER_TOKEN, _DESC_CAP)
            scores[meta.name] = score
        return scores

    # ── L2: LLM 分类兜底 ──────────────────────────────────

    async def _llm_classify(self, query: str, metas: list[CollectionMeta]) -> list[str]:
        """调用 classify 模型选库；过滤非法名，失败返回 []（由上层降级 fanout）。"""
        from crescent.core.llm_engine import PURPOSE_CLASSIFY

        if not self._engine.has_purpose(PURPOSE_CLASSIFY):
            return []

        valid = {m.name for m in metas}
        lines = "\n".join(
            f"- {m.name}: {m.description or '(无描述)'} | 关键词: {', '.join(m.keywords) or '(无)'}"
            for m in metas
        )
        prompt = (
            "你是知识库路由器。根据用户问题选择最相关的知识库（可多选，最多 2 个，无相关则返回空列表）。\n"  # noqa: E501
            f"可用知识库:\n{lines}\n\n"
            f"用户问题: {query}\n\n"
            '请以 JSON 返回: {"collections": ["库名", ...]}'
        )
        try:
            result = await self._engine.classify(prompt)
            picked = result.get("collections", []) if isinstance(result, dict) else []
            if isinstance(picked, str):
                picked = [picked]
            picked = [name for name in picked if isinstance(name, str) and name in valid]
            # 去重保序
            seen: set[str] = set()
            return [name for name in picked if not (name in seen or seen.add(name))]
        except Exception as e:  # noqa: BLE001
            logger.warning("[Router] LLM 选库失败，降级 fanout: %s", e)
            return []
