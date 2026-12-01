"""记忆派生规则 — 必现判定、命中率平滑、权重阶梯、归档判据。

对应 docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.3 / §9.4：
本模块只放**纯函数**（不碰存储、不碰 LLM），条目既可以是 `MemoryEntry`
也可以是 dict，便于在注入侧（读缓存）与定时侧（读 DB 行）复用同一套口径。

四个核心口径：

1. **必现段**（原 core）：`pinned` ∪ top(CAP, 排序 = weight desc, freq desc)，
   排序子集 = `{type=correction}` ∪ `{weight ≥ 4 且 importance ≥ 4}`。入 / 出全自动，
   不再由 LLM 判 tier，也不需要「出名额」特判。
2. **权重派生**：`freq = (H + α·p) / (R + α)` → 阶梯（带滞回）→ `weight`。
   命中减少时 `H` 停涨而 `R` 继续涨 → `freq` 下降 → 档位自动回落，
   因此**降级不需要专门机制**，4/3/2 层不会单调膨胀。
3. **归档出口**：`freq < 0.05` 且 `R ≥ 20` 且 90 天无命中 → archived（可复活）；
   `correction` 不因零命中归档（规则不因「不常被提起」而失效）。
4. **相似度口径**：`max(词面, dense)`。词面是 jieba 词级重叠（归一化 0-1），
   dense 是条目向量与 query 向量的余弦；dense 不可用时自动退化为纯词面。
   注入侧（`memory_formatter`）与提取侧（`memory_extractor`）共用这三个函数，
   避免两处各写一套打分导致「同一对条目、两个分数」。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from crescent.models.memory import FACT_KIND_EVENT

#: `type=correction` 自动进必现候选
_MUST_INCLUDE_TYPES = ("correction",)


@dataclass(frozen=True)
class MemoryPolicy:
    """记忆链路口径参数（默认值即 docs §9.7，配置可覆盖）。"""

    #: 检索段最低相似度（hybrid 融合分）
    tau_recall: float = 0.35
    #: 判定「命中」的相似度阈值（首要标定对象；固定阈值不适配时用分位数口径）
    tau_hit: float = 0.6
    #: 命中率平滑先验强度（小样本时贴近 importance 先验）
    prior_alpha: float = 5.0
    #: 阶梯滞回带（升降档线错开，防边界抖动）
    hysteresis: float = 0.05
    #: H / R 的遗忘半衰期（天）
    half_life_days: float = 30.0
    #: 必现池上限（沿用旧 core_max_user / core_max_workspace）
    cap_user: int = 15
    cap_workspace: int = 10
    #: 5 分池上限（超额按 freq 排名，排名外封顶 4）
    weight5_cap: int = 15
    #: 必现段独立预算占 user_memory_budget 的比例
    must_include_budget_ratio: float = 1 / 3
    #: 检索段条数上限（chat_memory_related_n）
    recall_n: int = 5
    #: 归档条件：freq 低于此值 && R 不低于 min_exposure && 距 last_hit_at 超过 idle_days
    archive_freq: float = 0.05
    archive_min_exposure: float = 20.0
    archive_idle_days: int = 90
    #: 命中即复活：检索时归档条目若达到 `tau_hit` 则恢复 active（P1）
    revive_on_hit: bool = True
    #: 合并触发：同 type 子簇条数下限（原 maintainer._CLUSTER_MIN_SIZE，docs §11.2 #5）
    cluster_min_size: int = 3
    #: 合并触发：子簇内最大相似度下限（条数不足时的第二条件）
    cluster_min_similarity: float = 0.9
    #: 升级：同一实体的「事件型 fact」**独立出现次数**下限（`evidence_count` 合计，
    #: 缺省每条按 1 计），达到即可归纳为 `habit`（docs §11.1 #1）
    habit_upgrade_min_events: int = 3
    #: 升级：事件时间跨度下限（天）。同一个键还用来换算「事件型 fact 退出合并候选池」的
    #: 天数由 `habit_stale_event_days` 独立配置；早于该天数的事件型 fact 不再参与合并，但**不归档**
    habit_upgrade_min_span_days: int = 30
    #: 事件型 fact「退出合并候选池」的天数（只排除、不归档）。
    #: 必须**严格大于** `habit_upgrade_min_span_days`：退出池判据是「早于 today - N 天」，
    #: 若两者同值，池内事件全部落在最近 N 天内 → 组内跨度最多 N 天 → 升级条件永不达标。
    habit_stale_event_days: int = 180

    def __post_init__(self) -> None:
        """不变量兜底：配置写错时就地校正，而不是让「升级」静默失效（审查 M4）。

        - `habit_stale_event_days` 必须严格大于 `habit_upgrade_min_span_days`（理由见上）
        - `must_include_budget_ratio` 必须落在 (0, 1) 开区间
        这里刻意不记日志：`from_config` 在每次注入都会构造一次策略，记日志会刷屏。
        """
        if self.habit_stale_event_days <= self.habit_upgrade_min_span_days:
            object.__setattr__(
                self, "habit_stale_event_days", self.habit_upgrade_min_span_days + 1
            )
        if not 0.0 < self.must_include_budget_ratio < 1.0:
            object.__setattr__(self, "must_include_budget_ratio", 1 / 3)

    @classmethod
    def from_config(cls, config: Any) -> MemoryPolicy:
        """从 CompressionConfig 构造（字段缺失时取本 dataclass 默认值）。"""
        if config is None:
            return cls()

        def pick(name: str) -> Any:
            value = getattr(config, name, None)
            # 配置项缺失（None）时回落到 dataclass 默认值。配置名（memory_* / chat_*）
            # 与字段名并不一致（如 memory_must_include_cap_user → cap_user），
            # 所以必须查 _CONFIG_FIELD_MAP，不能直接 getattr(cls, name)。
            return getattr(cls, _CONFIG_FIELD_MAP[name]) if value is None else value

        return cls(
            tau_recall=float(pick("memory_tau_recall")),
            tau_hit=float(pick("memory_tau_hit")),
            prior_alpha=float(pick("memory_prior_alpha")),
            hysteresis=float(pick("memory_weight_hysteresis")),
            half_life_days=float(pick("memory_half_life_days")),
            cap_user=int(pick("memory_must_include_cap_user")),
            cap_workspace=int(pick("memory_must_include_cap_workspace")),
            weight5_cap=int(pick("memory_weight5_cap")),
            must_include_budget_ratio=float(pick("memory_must_include_budget_ratio")),
            recall_n=int(pick("chat_memory_related_n")),
            archive_freq=float(pick("memory_archive_freq")),
            archive_min_exposure=float(pick("memory_archive_min_exposure")),
            archive_idle_days=int(pick("memory_archive_idle_days")),
            revive_on_hit=bool(pick("memory_revive_on_hit")),
            cluster_min_size=int(pick("memory_cluster_min_size")),
            cluster_min_similarity=float(pick("memory_cluster_min_similarity")),
            habit_upgrade_min_events=int(pick("memory_habit_upgrade_min_events")),
            habit_upgrade_min_span_days=int(pick("memory_habit_upgrade_min_span_days")),
            habit_stale_event_days=int(pick("memory_habit_stale_event_days")),
        )


#: `MemoryPolicy.from_config` 的配置名 → 字段名映射（用于取 dataclass 默认值兜底）。
_CONFIG_FIELD_MAP: dict[str, str] = {
    "memory_tau_recall": "tau_recall",
    "memory_tau_hit": "tau_hit",
    "memory_prior_alpha": "prior_alpha",
    "memory_weight_hysteresis": "hysteresis",
    "memory_half_life_days": "half_life_days",
    "memory_must_include_cap_user": "cap_user",
    "memory_must_include_cap_workspace": "cap_workspace",
    "memory_weight5_cap": "weight5_cap",
    "memory_must_include_budget_ratio": "must_include_budget_ratio",
    "chat_memory_related_n": "recall_n",
    "memory_archive_freq": "archive_freq",
    "memory_archive_min_exposure": "archive_min_exposure",
    "memory_archive_idle_days": "archive_idle_days",
    "memory_revive_on_hit": "revive_on_hit",
    "memory_cluster_min_size": "cluster_min_size",
    "memory_cluster_min_similarity": "cluster_min_similarity",
    "memory_habit_upgrade_min_events": "habit_upgrade_min_events",
    "memory_habit_upgrade_min_span_days": "habit_upgrade_min_span_days",
    "memory_habit_stale_event_days": "habit_stale_event_days",
}


# ── 通用取值（兼容 dict / MemoryEntry） ────────────────────────────────────


def _get(entry: Any, name: str, default: Any = None) -> Any:
    if isinstance(entry, dict):
        return entry.get(name, default)
    return getattr(entry, name, default)


def effective_weight(entry: Any) -> int:
    """动态权重：未结算（0 / 缺失）时回退 `importance`。"""
    weight = _get(entry, "weight", 0) or 0
    if weight:
        return max(1, min(5, int(weight)))
    return max(1, min(5, int(_get(entry, "importance", 3) or 3)))


def is_pinned(entry: Any) -> bool:
    """用户显式「记住」→ 强制必现。"""
    return bool(_get(entry, "pinned", False))


def is_must_include_candidate(entry: Any) -> bool:
    """是否进入必现排序子集（pinned 与 correction 天然在列）。"""
    if is_pinned(entry):
        return True
    if str(_get(entry, "type", "") or "") in _MUST_INCLUDE_TYPES:
        return True
    importance = int(_get(entry, "importance", 3) or 3)
    return effective_weight(entry) >= 4 and importance >= 4


def select_must_include(entries: list[Any], cap: int) -> set[str]:
    """选出必现段的 key 集合：`pinned` ∪ top(CAP, weight desc, freq desc)。

    `pinned` 不占 CAP 名额（用户显式要求必须在场）；CAP 只截断阈值候选，
    这样「满额挤占」的语义从「谁进 core」变成「谁的 freq 排名靠前」。
    """
    must: set[str] = set()
    scored: list[tuple[int, float, str]] = []
    for entry in entries:
        key = str(_get(entry, "key", "") or "")
        if not key:
            continue
        if is_pinned(entry):
            must.add(key)
            continue
        if is_must_include_candidate(entry):
            scored.append(
                (effective_weight(entry), float(_get(entry, "freq", 0.0) or 0.0), key)
            )
    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
    for _, _, key in scored[: max(0, cap)]:
        must.add(key)
    return must


# ── 权重派生（§9.4） ──────────────────────────────────────────────────────


def prior_hit_rate(importance: int) -> float:
    """先验命中率 `p = (importance − 1) / 4`：imp 1→0、2→0.25、3→0.5、4→0.75、5→1.0。"""
    return (max(1, min(5, int(importance or 3))) - 1) / 4.0


def compute_freq(
    hit_strength: float,
    exposure_strength: float,
    importance: int,
    alpha: float = 5.0,
) -> float:
    """平滑近期命中率 `freq = (H + α·p) / (R + α)`。"""
    prior = prior_hit_rate(importance)
    return (max(0.0, hit_strength) + alpha * prior) / (max(0.0, exposure_strength) + alpha)


def ladder(freq: float, current_weight: int, hysteresis: float = 0.05) -> int:
    """`freq` → `weight` 阶梯（带滞回，防边界抖动）。

    升降档线错开 `hysteresis`：已经在某档时，需要跌破「该档下端线 − 滞回」才降档，
    升档仍按原始阈值。台阶阈值 `T_k = (k − 1.5) / 4`。
    """
    current = max(1, min(5, int(current_weight or 1)))

    def threshold(weight: int) -> float:
        return (weight - 1.5) / 4.0

    weight = current
    # 升档：逐档检查是否越过原始阈值
    while weight < 5 and freq >= threshold(weight + 1):
        weight += 1
    # 降档：跌破「当前档下端线 − 滞回」才降
    while weight > 1 and freq < threshold(weight) - max(0.0, hysteresis):
        weight -= 1
    return weight


def decay_factor(days: float, half_life_days: float = 30.0) -> float:
    """`d = e^(−λ·Δdays)`，λ 对应半衰期（天）。"""
    if half_life_days <= 0:
        return 0.0
    lam = math.log(2) / half_life_days
    return math.exp(-lam * max(0.0, days))


def settle_signals(
    entry: Any,
    days: float,
    policy: MemoryPolicy,
    *,
    cap_weight5: bool = False,
) -> dict[str, Any]:
    """把一个结算周期内的记账折进 H / R，并派生 freq / weight。

    返回需要写回存储的字段补丁（不动 `hits_since_settle` / `rounds_since_settle`
    的清零逻辑——那是调用方的职责，便于批量 UPDATE）。
    """
    d = decay_factor(days, policy.half_life_days)
    hit_strength = float(_get(entry, "hit_strength", 0.0) or 0.0) * d + float(
        _get(entry, "hits_since_settle", 0) or 0
    )
    exposure_strength = float(_get(entry, "exposure_strength", 0.0) or 0.0) * d + float(
        _get(entry, "rounds_since_settle", 0) or 0
    )
    importance = int(_get(entry, "importance", 3) or 3)
    freq = compute_freq(hit_strength, exposure_strength, importance, policy.prior_alpha)
    current = effective_weight(entry)
    weight = ladder(freq, current, policy.hysteresis)
    if cap_weight5 and weight == 5:
        weight = 4  # 5 分池超额 → 排名外封顶 4（排名由调用方按 freq 决定）
    return {
        "hit_strength": hit_strength,
        "exposure_strength": exposure_strength,
        "freq": freq,
        "weight": weight,
    }


# ── 归档 / 时效 ───────────────────────────────────────────────────────────


def is_expired(entry: Any, today: str) -> bool:
    """`valid_until` 早于今天 → 已失效（空 = 长期有效）。"""
    valid_until = str(_get(entry, "valid_until", "") or "")
    return bool(valid_until) and valid_until < today


def filter_expired(entries: list[Any], today: str) -> list[Any]:
    """候选池过滤：剔除已过期条目（docs §9.3「候选池 … 且未过期」）。

    过期条目既不进必现段也不进检索段，因此也不会被记账命中；
    它们的归宿是下一次结算时归档（`invalidate_reason=expired`，见 maintainer）。
    """
    if not entries:
        return []
    return [e for e in entries if not is_expired(e, today)]


def should_archive(entry: Any, now: datetime, policy: MemoryPolicy) -> bool:
    """零命中超期 → 归档（correction 与 pinned 永不走这条路）。"""
    if str(_get(entry, "type", "") or "") in _MUST_INCLUDE_TYPES or is_pinned(entry):
        return False
    if float(_get(entry, "exposure_strength", 0.0) or 0.0) < policy.archive_min_exposure:
        return False
    if float(_get(entry, "freq", 0.0) or 0.0) >= policy.archive_freq:
        return False
    last_hit = str(_get(entry, "last_hit_at", "") or "") or str(_get(entry, "ts", "") or "")
    if not last_hit:
        return True
    try:
        last_dt = datetime.fromisoformat(last_hit)
    except (ValueError, TypeError):
        return False
    return (now - last_dt).days > policy.archive_idle_days


# ── 标定观测（τ_recall / τ_hit 用真实数据回填） ───────────────────────────


def distribution_stats(values: list[float]) -> dict[str, float]:
    """相似度分布摘要（最近秩法分位数）。

    τ_recall / τ_hit 是**尺度相关**的硬阈值，必须用真实 query 的相似度分布标定：
    bge-m3 对相关短句常落在 0.5-0.8，固定 0.6 可能「全员命中 → 全员 5 分」。
    本函数只算数，调用方负责记日志（见 memory_formatter 的相似度分布日志）。

    Args:
        values: 相似度列表（可为空）。

    Returns:
        `{"n", "max", "p50", "p80", "p90"}`；空列表时 n=0、其余 0.0。
    """
    if not values:
        return {"n": 0, "max": 0.0, "p50": 0.0, "p80": 0.0, "p90": 0.0}
    ordered = sorted(float(v) for v in values)

    def percentile(p: float) -> float:
        """最近秩法：取第 ceil(p × n) 个（p=0 → 最小值）。"""
        if p <= 0:
            return ordered[0]
        index = min(len(ordered) - 1, max(0, math.ceil(p * len(ordered)) - 1))
        return ordered[index]

    return {
        "n": len(ordered),
        "max": ordered[-1],
        "p50": percentile(0.50),
        "p80": percentile(0.80),
        "p90": percentile(0.90),
    }


# ── 相似度口径（注入侧与提取侧共用） ────────────────────────────────────────

#: 词面打分的停用词表。模块级常量：原先内联在函数体里，每条目都重建一次 frozenset。
_LEXICAL_STOP_WORDS = frozenset(
    {
        "的",
        "了",
        "在",
        "是",
        "我",
        "有",
        "和",
        "就",
        "不",
        "人",
        "都",
        "一",
        "一个",
        "上",
        "也",
        "很",
        "到",
        "说",
        "要",
        "去",
        "你",
        "会",
        "着",
        "没有",
        "看",
        "好",
        "自己",
        "这",
        "他",
        "她",
        "它",
        "们",
        "那",
        "什么",
        "怎么",
        "一下",
        "吧",
        "吗",
        "呢",
        "啊",
        "哦",
        "嗯",
        "可以",
        "应该",
        "对",
        "还",
        "这个",
        "那个",
        "哪个",
        "能",
        "被",
        "把",
        "从",
        "让",
        "所以",
        "因为",
        "但是",
        "如果",
        "然后",
        "已经",
        "还是",
        "只是",
        "一些",
        "这些",
        "那些",
        "可能",
        "需要",
        "知道",
        "觉得",
    }
)


def lexical_relevance(entry: Any, query: str) -> float:
    """基于 jieba 分词的词级重叠评分 (0.0-2.0)。

    对 `entry.tags + entry.value` 与 query 做中文分词后计算重叠比例，
    停用词自动过滤，返回值上限 2.0（调用方归一化到 0-1）。
    条目既可以是 `MemoryEntry` 也可以是 dict。
    """
    if not query:
        return 1.0

    import jieba

    query_words = set(jieba.cut_for_search(query.lower())) - _LEXICAL_STOP_WORDS
    if not query_words:
        return 1.0

    tags = _get(entry, "tags", []) or []
    tags_text = " ".join(str(t) for t in tags)
    entry_text = f"{tags_text} {_get(entry, 'value', '') or ''}".lower()
    entry_words = set(jieba.cut_for_search(entry_text)) - _LEXICAL_STOP_WORDS

    overlap = len(query_words & entry_words)
    # 重叠比例 × 2 倍加权（上限 2.0）
    return min(2.0, (overlap / len(query_words)) * 2.0)


def lexical_similarity(entry: Any, query: str) -> float:
    """词面相似度归一化到 0-1（`lexical_relevance` 除以 2 后截断）。"""
    return min(1.0, lexical_relevance(entry, query) / 2.0)


def dense_similarity(entry: Any, query_vector: list[float] | None) -> float:
    """条目向量与 query 向量的余弦（两端 L2 归一化 → 点积）；不可用时返回 -1.0。"""
    if not query_vector:
        return -1.0
    vector = _get(entry, "embedding", None)
    if not vector or len(vector) != len(query_vector):
        return -1.0
    return sum(float(a) * float(b) for a, b in zip(vector, query_vector, strict=False))


def relevance_similarity(entry: Any, query: str, query_vector: list[float] | None) -> float:
    """检索段统一口径：`max(词面, dense)`；dense 不可用时退化为纯词面。"""
    return max(lexical_similarity(entry, query), max(0.0, dense_similarity(entry, query_vector)))


# ── 实体键与合并分簇（docs §11.1 #1 / #2） ──────────────────────────────────

#: 关键词提取（实体近似）的停用词表。原先内联在
#: `capability/context/memory_extractor.py`，合并分簇需要同一套「实体词」口径，故上移。
_SIGNIFICANT_STOP_WORDS: frozenset[str] = frozenset(
    {
        "的", "了", "在", "是", "我", "有", "和", "就", "不", "人", "都", "一",
        "一个", "上", "也", "很", "到", "说", "要", "去", "你", "会", "着",
        "没有", "看", "好", "自己", "这", "他", "她", "它", "们", "那", "什么",
        "怎么", "一下", "吧", "吗", "呢", "啊", "哦", "嗯", "可以", "应该", "对",
        "还", "这个", "那个", "哪个", "能", "被", "把", "从", "让", "所以",
        "因为", "但是", "如果", "然后", "已经", "还是", "只是", "一些", "这些",
        "那些", "可能", "需要", "知道", "觉得", "认为", "用户", "正在", "进行",
        "近期", "亲自", "直接", "目前", "现在", "本人", "自身",
    }
)

#: 提取关键词时视为「泛化动词」的词（不参与重叠计算，避免「喜欢咖啡」与「喜欢茶」误判等价）
_GENERIC_VERBS: frozenset[str] = frozenset(
    {
        "喜欢", "爱", "需要", "进行", "是", "有", "去", "要", "会", "能", "让",
        "给", "做", "用", "觉得", "知道", "认为", "希望", "想要", "正在", "属于",
        "位于", "成为", "打算", "计划", "准备",
    }
)


def significant_words(text: str) -> frozenset[str]:
    """jieba 词性标注提取有效关键词（名词类 / 英文词 / 非泛义动词）。

    只保留 `flag` 以 `n` 开头、等于 `eng`，或以 `v` 开头且不在 `_GENERIC_VERBS` 里的词，
    过滤停用词、纯数字与空白，避免通用动词 / 标点拉高重叠率造成误判。

    本函数**不加缓存**（保持纯函数无状态）；调用方需要缓存请自行包 `@lru_cache`。
    """
    if not text:
        return frozenset()
    try:
        import jieba.posseg as pseg
    except ImportError:
        return frozenset()

    words: set[str] = set()
    for word, flag in pseg.cut(text.lower()):
        word = word.strip()
        if not word or word in _SIGNIFICANT_STOP_WORDS or word.isdigit():
            continue
        if flag.startswith("n") or flag == "eng":
            words.add(word)
        elif flag.startswith("v") and word not in _GENERIC_VERBS:
            words.add(word)
    return frozenset(words)


def entity_key(entry: Any) -> str:
    """条目所属「实体 / 主题」的近似键：tags 里字典序最小的非空标签。

    **这是近似实体**：tags 是当前唯一现成的实体信号（prompt 已要求 tags 优先写同义词 /
    上位词 / 别名，不要复述 value）。取字典序最小是为了让「同一组 tags」稳定映射到同一个
    键，与 tags 的书写顺序无关。

    没有 tags（或 tag 全是空白）时返回 `""`，表示「无实体」——所有无 tags 条目仍归同一个
    桶，因此行为不比改造前（按 type 整簇合并）更退化。

    将来若改成让 LLM 直接抽实体名（方案 B），**只需替换本函数的实现**：分簇的
    「type → entity_key → 相似度」三层结构、以及簇键语义都不受影响。
    """
    tags = _get(entry, "tags", None) or []
    if isinstance(tags, str):
        tags = [tags]
    names = sorted({str(tag).strip().lower() for tag in tags if str(tag).strip()})
    return names[0] if names else ""


def is_stale_event(entry: Any, today: str, span_days: int) -> bool:
    """事件型 fact 是否已「退出合并候选池」（docs §11.1 #1④：只排除，**不归档**）。

    判据：`fact_kind == "event"` 且 `occurred_at` 早于 `today - span_days` 天。
    日期按 `%Y-%m-%d` 字符串比较，与 `is_expired` 同口径；缺日期的事件型一律不算过期
    （没有日期无从判断，宁可让它继续参与合并）。

    调用方请传 `policy.habit_stale_event_days`（独立配置键，默认 180），它必须**严格大于**
    `habit_upgrade_min_span_days`，否则退出池会把参与升级的事件提前踢出去。
    """
    if str(_get(entry, "fact_kind", "") or "") != FACT_KIND_EVENT:
        return False
    occurred_at = str(_get(entry, "occurred_at", "") or "")[:10]
    if not occurred_at:
        return False
    try:
        cutoff = datetime.strptime(today, "%Y-%m-%d") - timedelta(days=max(0, int(span_days)))
    except (TypeError, ValueError):
        return False
    return occurred_at < cutoff.strftime("%Y-%m-%d")
