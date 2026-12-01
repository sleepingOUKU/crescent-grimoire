"""`capability/memory/ranking.py` 纯函数单元测试。

覆盖 docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.3 / §9.4 / §9.5 的口径：
必现判定、命中率平滑、权重阶梯（含滞回与降级）、归档判据、相似度分布统计。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from crescent.capability.memory.ranking import (
    MemoryPolicy,
    compute_freq,
    decay_factor,
    dense_similarity,
    distribution_stats,
    effective_weight,
    entity_key,
    filter_expired,
    is_expired,
    is_must_include_candidate,
    is_stale_event,
    ladder,
    lexical_relevance,
    lexical_similarity,
    prior_hit_rate,
    relevance_similarity,
    select_must_include,
    settle_signals,
    should_archive,
    significant_words,
)


def _entry(**overrides) -> dict:
    base = {
        "key": "mem_1",
        "type": "fact",
        "importance": 3,
        "weight": 3,
        "freq": 0.0,
        "hits": 0,
        "hit_strength": 0.0,
        "exposure_strength": 0.0,
        "status": "active",
        "ts": datetime.now().isoformat(),
    }
    base.update(overrides)
    return base


class TestEffectiveWeight:
    def test_weight_zero_falls_back_to_importance(self):
        """weight 未落盘（0）时按 importance 兜底，保证 migrate 前的条目也有档位。"""
        assert effective_weight({"importance": 4, "weight": 0}) == 4

    def test_weight_wins_when_set(self):
        assert effective_weight({"importance": 2, "weight": 5}) == 5


class TestMustInclude:
    def test_correction_always_candidate(self):
        assert is_must_include_candidate(_entry(type="correction", weight=1, importance=1))

    def test_high_weight_and_importance_required(self):
        assert is_must_include_candidate(_entry(weight=4, importance=4))
        # 权重高但 importance 低：不自动必现（避免动态噪声污染硬保证）
        assert not is_must_include_candidate(_entry(weight=5, importance=3))

    def test_pinned_outranks_and_does_not_consume_cap(self):
        """pinned 不占 CAP：cap=1 时 1 条 pinned + 1 条候选都应入选。"""
        entries = [
            _entry(key="p1", pinned=True, weight=1, importance=1),
            _entry(key="c1", type="correction", weight=1, importance=1),
            _entry(key="c2", type="correction", weight=2, importance=5),
        ]
        picked = select_must_include(entries, cap=1)
        assert picked == {"p1", "c2"}  # c2 因 weight 更高挤掉 c1？——按 weight desc, freq desc
        assert "c1" not in picked

    def test_cap_zero_keeps_pinned_only(self):
        entries = [_entry(key="p1", pinned=True), _entry(key="c1", type="correction")]
        assert select_must_include(entries, cap=0) == {"p1"}


class TestFreqAndLadder:
    def test_prior_hit_rate_maps_importance(self):
        assert prior_hit_rate(1) == 0.0
        assert prior_hit_rate(5) == 1.0
        assert prior_hit_rate(3) == 0.5

    def test_zero_signal_starts_at_importance(self):
        """无任何信号时 freq ≈ 先验 → 初始权重天然等于 importance（无需初值特判）。"""
        assert compute_freq(0.0, 0.0, importance=3, alpha=5.0) == 0.5

    def test_ladder_monotonic(self):
        assert [ladder(v, 3) for v in (0.05, 0.2, 0.4, 0.65, 0.9)] == [1, 2, 3, 4, 5]

    def test_ladder_hysteresis_prevents_flapping(self):
        """降档线 = 升档线 − 滞回：身处高档时轻微下探不降级。"""
        # 5 档需 freq ≥ 0.875；降到 0.85（< 0.875 但 > 0.875-0.05）仍保持 5
        assert ladder(0.85, current_weight=5, hysteresis=0.05) == 5
        # 掉出滞回带（< 0.825）才降到 4
        assert ladder(0.80, current_weight=5, hysteresis=0.05) == 4

    def test_decay_factor_half_life(self):
        assert decay_factor(0, 30.0) == 1.0
        assert abs(decay_factor(30.0, 30.0) - 0.5) < 1e-9

    def test_settle_signals_decays_then_accumulates(self):
        """H / R 先按 Δdays 衰减再叠加本次计数（结算口径）。"""
        entry = _entry(
            importance=3,
            hit_strength=2.0,
            exposure_strength=4.0,
            hits_since_settle=2,
            rounds_since_settle=3,
            settled_at=datetime.now().isoformat(),
        )
        signals = settle_signals(entry, days=30.0, policy=MemoryPolicy(), cap_weight5=False)
        # Δdays=30 → 衰减到一半：H=1+2=3，R=2+3=5
        assert abs(signals["hit_strength"] - 3.0) < 1e-6
        assert abs(signals["exposure_strength"] - 5.0) < 1e-6
        assert signals["freq"] == (3.0 + 5.0 * 0.5) / (5.0 + 5.0)

    def test_settle_signals_weight5_cap(self):
        entry = _entry(importance=5, hit_strength=9.0, exposure_strength=9.0, settled_at="")
        capped = settle_signals(entry, days=0.0, policy=MemoryPolicy(), cap_weight5=True)
        assert capped["weight"] == 4  # 排名外封顶 4


class TestArchive:
    def test_expired_by_valid_until(self):
        assert is_expired({"valid_until": "2026-01-01"}, "2026-10-14")
        assert not is_expired({"valid_until": ""}, "2026-10-14")

    def test_filter_expired_keeps_long_lived(self):
        """候选池过滤：只剔除 valid_until 已过的条目（§9.3）。"""
        entries = [
            {"key": "a", "valid_until": "2026-01-01"},
            {"key": "b", "valid_until": ""},
            {"key": "c", "valid_until": "2030-01-01"},
            {"key": "d"},
        ]
        assert [e["key"] for e in filter_expired(entries, "2026-10-14")] == ["b", "c", "d"]
        assert filter_expired([], "2026-10-14") == []

    def test_expiry_boundary_is_exclusive(self):
        """当天到期 = 还有效（只有 valid_until < today 才算过期）。"""
        assert not is_expired({"valid_until": "2026-10-14"}, "2026-10-14")
        assert is_expired({"valid_until": "2026-10-13"}, "2026-10-14")

    def test_zero_hit_stale_archives(self):
        stale = (datetime.now() - timedelta(days=200)).isoformat()
        entry = _entry(
            importance=1,
            freq=0.01,
            exposure_strength=30.0,
            last_hit_at=stale,
            ts=stale,
        )
        assert should_archive(entry, datetime.now(), MemoryPolicy())

    def test_archive_needs_min_exposure(self):
        """新条目曝光不足不归档（刚建立还没被看到，不能判死刑）。"""
        stale = (datetime.now() - timedelta(days=200)).isoformat()
        entry = _entry(freq=0.0, exposure_strength=3.0, last_hit_at=stale, ts=stale)
        assert not should_archive(entry, datetime.now(), MemoryPolicy())

    def test_correction_and_pinned_never_archive(self):
        stale = (datetime.now() - timedelta(days=400)).isoformat()
        rule = _entry(type="correction", freq=0.0, exposure_strength=99.0, last_hit_at=stale)
        pinned = _entry(pinned=True, freq=0.0, exposure_strength=99.0, last_hit_at=stale)
        assert not should_archive(rule, datetime.now(), MemoryPolicy())
        assert not should_archive(pinned, datetime.now(), MemoryPolicy())


class TestDistributionStats:
    def test_empty(self):
        assert distribution_stats([]) == {"n": 0, "max": 0.0, "p50": 0.0, "p80": 0.0, "p90": 0.0}

    def test_single_value(self):
        stats = distribution_stats([0.42])
        assert stats["n"] == 1
        assert stats["p50"] == stats["p90"] == 0.42

    def test_percentiles_use_nearest_rank(self):
        """10 个值：p50 取第 5 个、p80 取第 8 个、p90 取第 9 个（最近秩法）。"""
        values = [i / 10 for i in range(1, 11)]  # 0.1 … 1.0
        stats = distribution_stats(values)
        assert stats["max"] == 1.0
        assert stats["p50"] == 0.5
        assert stats["p80"] == 0.8
        assert stats["p90"] == 0.9

    def test_unsorted_input_is_handled(self):
        assert distribution_stats([0.9, 0.1, 0.5])["max"] == 0.9


class TestPolicyFromConfig:
    """§11.2 #5：合并阈值（原 maintainer 硬编码常量）改为可配置。"""

    def test_defaults_when_config_missing(self):
        policy = MemoryPolicy.from_config(None)
        assert policy.cluster_min_size == 3
        assert policy.cluster_min_similarity == 0.9

    def test_reads_threshold_overrides_from_config(self):
        from crescent.models.context import CompressionConfig

        policy = MemoryPolicy.from_config(
            CompressionConfig(memory_cluster_min_size=2, memory_cluster_min_similarity=0.5)
        )
        assert policy.cluster_min_size == 2
        assert policy.cluster_min_similarity == 0.5

    def test_none_valued_config_falls_back_to_field_defaults(self):
        """回归：`pick` 的兜底曾用配置名去 getattr dataclass 字段名，会 AttributeError。"""

        class _AllNone:
            def __getattr__(self, name: str):
                return None

        policy = MemoryPolicy.from_config(_AllNone())
        assert policy.tau_recall == 0.35
        assert policy.cap_user == 15
        assert policy.recall_n == 5
        assert policy.cluster_min_size == 3
        assert policy.cluster_min_similarity == 0.9
        assert policy.habit_upgrade_min_events == 3
        assert policy.habit_upgrade_min_span_days == 30
        assert policy.habit_stale_event_days == 180

    def test_reads_habit_upgrade_keys_from_config(self):
        from crescent.models.context import CompressionConfig

        policy = MemoryPolicy.from_config(
            CompressionConfig(
                memory_habit_upgrade_min_events=5, memory_habit_upgrade_min_span_days=7
            )
        )
        assert policy.habit_upgrade_min_events == 5
        assert policy.habit_upgrade_min_span_days == 7

    def test_reads_stale_event_window_from_config(self):
        from crescent.models.context import CompressionConfig

        policy = MemoryPolicy.from_config(
            CompressionConfig(memory_habit_stale_event_days=200)
        )
        assert policy.habit_stale_event_days == 200


class TestSharedRelevanceScoring:
    """§11.1 #4：词面/dense 打分抽成纯函数后注入侧与提取侧共用同一口径。"""

    def test_empty_query_is_neutral(self):
        assert lexical_relevance(_entry(), "") == 1.0
        assert lexical_similarity(_entry(), "") == 0.5

    def test_lexical_relevance_stays_within_bounds(self):
        entry = _entry(tags=["咖啡", "拿铁"], value="用户喜欢咖啡和拿铁")
        assert 0.0 <= lexical_relevance(entry, "咖啡 拿铁 用户") <= 2.0

    def test_lexical_similarity_is_relevance_over_two(self):
        entry = _entry(value="用户喜欢咖啡")
        assert lexical_similarity(entry, "咖啡") == lexical_relevance(entry, "咖啡") / 2.0

    def test_dense_similarity_unavailable_cases(self):
        assert dense_similarity(_entry(), None) == -1.0
        assert dense_similarity(_entry(embedding=[1.0, 0.0]), [1.0]) == -1.0
        assert dense_similarity(_entry(embedding=None), [1.0, 0.0]) == -1.0

    def test_dense_similarity_is_dot_product(self):
        assert dense_similarity(_entry(embedding=[0.5, 0.25]), [2.0, 4.0]) == 2.0

    def test_relevance_similarity_prefers_the_higher_of_the_two(self):
        entry = _entry(value="毫不相关的文本", embedding=[1.0, 0.0])
        assert relevance_similarity(entry, "咖啡", [1.0, 0.0]) == 1.0
        assert relevance_similarity(entry, "咖啡", None) == 0.0

    def test_relevance_similarity_falls_back_to_lexical(self):
        entry = _entry(value="用户喜欢咖啡")
        assert relevance_similarity(entry, "咖啡", None) == lexical_similarity(entry, "咖啡")


class TestSignificantWords:
    """关键词提取口径已上移为共享纯函数（合并分簇的「实体词」也用它）。"""

    def test_keeps_nouns_and_drops_stop_words(self):
        words = significant_words("用户喜欢咖啡")
        assert "咖啡" in words
        assert "用户" not in words

    def test_empty_text_returns_empty_set(self):
        assert significant_words("") == frozenset()


class TestEntityKey:
    """§11.1 #2：tags 近似实体键（方案 A，将来换 LLM 抽实体名只改这一个函数）。"""

    def test_takes_lexicographically_smallest_tag(self):
        assert entity_key(_entry(tags=["tea", "coffee"])) == "coffee"

    def test_normalizes_case_and_whitespace(self):
        assert entity_key(_entry(tags=[" Coffee ", "coffee"])) == "coffee"

    def test_is_empty_without_usable_tags(self):
        assert entity_key(_entry()) == ""
        assert entity_key(_entry(tags=["", "   "])) == ""
        assert entity_key(_entry(tags=None)) == ""
        assert entity_key(_entry(tags="coffee")) == "coffee"

    def test_order_of_tags_does_not_matter(self):
        assert entity_key(_entry(tags=["a", "b"])) == entity_key(_entry(tags=["b", "a"]))


class TestStaleEvent:
    """§11.1 #1④：老的（已归档性质）事件型 fact 退出合并候选池，且不归档。"""

    _TODAY = "2026-03-31"

    def test_event_older_than_span_is_stale(self):
        assert is_stale_event(
            _entry(fact_kind="event", occurred_at="2026-02-01"), self._TODAY, 30
        )

    def test_event_within_span_is_not_stale(self):
        assert not is_stale_event(
            _entry(fact_kind="event", occurred_at="2026-03-15"), self._TODAY, 30
        )

    def test_boundary_is_exclusive(self):
        assert not is_stale_event(
            _entry(fact_kind="event", occurred_at="2026-03-01"), self._TODAY, 30
        )

    def test_state_and_undated_entries_are_never_stale(self):
        assert not is_stale_event(
            _entry(fact_kind="state", occurred_at="2020-01-01"), self._TODAY, 30
        )
        assert not is_stale_event(_entry(fact_kind="event", occurred_at=""), self._TODAY, 30)
        assert not is_stale_event(_entry(fact_kind="event"), self._TODAY, 30)
        assert not is_stale_event(_entry(occurred_at="2020-01-01"), self._TODAY, 30)


class TestStaleEventWindowIsConfigurable:
    """退出合并池的时限必须是**独立配置键**，且严格大于升级跨度。"""

    def test_default_is_strictly_greater_than_the_upgrade_span(self):
        policy = MemoryPolicy()
        assert policy.habit_stale_event_days == 180
        # 同值会让「池内事件全落在最近 N 天内」抵消升级跨度条件，升级永不触发
        assert policy.habit_stale_event_days > policy.habit_upgrade_min_span_days

    def test_misconfigured_window_is_clamped(self):
        """审查 M4：配置把两者写成同值/倒挂时兜底校正，而不是让「升级」静默失效。"""
        policy = MemoryPolicy(habit_upgrade_min_span_days=30, habit_stale_event_days=30)

        assert policy.habit_stale_event_days == 31

    def test_budget_ratio_is_clamped_into_open_interval(self):
        """必现段预算比例越界会吃掉整个预算，或让必现段拿不到预算。"""
        assert MemoryPolicy(must_include_budget_ratio=0.0).must_include_budget_ratio == 1 / 3
        assert MemoryPolicy(must_include_budget_ratio=1.5).must_include_budget_ratio == 1 / 3

