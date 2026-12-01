"""Memory models.

记忆条目 v2（docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.1）：

- 类型收敛为五个白名单值（preference / fact / correction / relationship / habit）；
- `active: bool` 升级为 `status`（active / archived / deleted）三态状态机；
- `tier`（core/normal）删除，改为**派生的必现状态**（见 capability/memory/ranking.py）；
- 新增动态权重链：`hits / hit_strength / exposure_strength / freq → weight`
  （`importance` 保持静态、只由 LLM 判，`weight` 由定时结算派生）；
- 新增 `occurred_at`（事实发生时间，事件型 fact 必填）、`fact_kind`（fact 二分
  event / state，见 §11.1 #1/#2）与 `valid_until`（时效）；
- 新增 `embedding`（float32 向量，SQLite 里存 BLOB）+ `embedding_model`（换模型后筛出待重算）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from crescent.utils.id_generator import generate_id

# ── 类型白名单 ─────────────────────────────────────────────────────────────

#: 合法类型（顺序即注入分组顺序）
VALID_MEMORY_TYPES: tuple[str, ...] = (
    "preference",
    "fact",
    "correction",
    "relationship",
    "habit",
)

#: 历史遗留别名 → 归一到 fact（旧数据 / 旧调用里出现过 workspace_fact 等）
_LEGACY_TYPE_ALIASES: dict[str, str] = {
    "workspace_fact": "fact",
    "project_fact": "fact",
    "user_fact": "fact",
}

# ── fact 二分 ──────────────────────────────────────────────────────────────

#: 事件型：一次性发生，「过一年还对吗」可能不对，靠 `occurred_at` 定位
FACT_KIND_EVENT = "event"
#: 状态型：换一年仍成立的属性 / 配置 / 外部约束，没有发生时间
FACT_KIND_STATE = "state"

#: 合法 fact_kind（仅 fact 使用；其余类型与「未判定」一律留空字符串）
VALID_FACT_KINDS: tuple[str, ...] = (FACT_KIND_EVENT, FACT_KIND_STATE)

# ── 生命周期状态 ───────────────────────────────────────────────────────────

STATUS_ACTIVE = "active"
STATUS_ARCHIVED = "archived"
STATUS_DELETED = "deleted"

VALID_MEMORY_STATUSES: tuple[str, ...] = (STATUS_ACTIVE, STATUS_ARCHIVED, STATUS_DELETED)

#: 归档 / 软删原因（落 `invalidate_reason`，对用户可见）
INVALIDATE_SUPERSEDED = "superseded"  # 被新的修正记忆替换
INVALIDATE_DECAYED = "decayed"  # 长期零命中、衰减到底
INVALIDATE_EXPIRED = "expired"  # 时效到期（valid_until 已过）
INVALIDATE_CONSOLIDATED = "consolidated"  # 被合并进另一条
INVALIDATE_CONFLICT = "conflict"  # 同实体同维度值互斥，被更高权重的那条挤掉
INVALIDATE_USER_DELETED = "user_deleted"  # 用户显式删除
INVALIDATE_MIGRATED = "migrated"  # 旧数据迁移时本就 inactive

VALID_INVALIDATE_REASONS: tuple[str, ...] = (
    INVALIDATE_SUPERSEDED,
    INVALIDATE_DECAYED,
    INVALIDATE_EXPIRED,
    INVALIDATE_CONSOLIDATED,
    INVALIDATE_CONFLICT,
    INVALIDATE_USER_DELETED,
    INVALIDATE_MIGRATED,
)


def generate_key() -> str:
    """生成记忆唯一标识，不参与业务逻辑。"""
    return f"mem_{generate_id()}"


def normalize_memory_type(value: object) -> str:
    """把任意输入归一为白名单内的 type（非法值降级 `fact`）。"""
    text = str(value or "").strip().lower()
    if text in VALID_MEMORY_TYPES:
        return text
    return _LEGACY_TYPE_ALIASES.get(text, "fact")


def normalize_fact_kind(value: object) -> str:
    """把任意输入归一为 fact_kind（空 / 未知 / 非法值统一返回 `""`）。

    返回 `""` 表示「**未判定**」而不是「状态型」：调用方需再按 `occurred_at`
    反向推导，否则会把「事件型漏填日期」误标成状态型，进而在合并里被
    「同实体保留最新」吞掉（docs §11.1 #1/#2 前置）。
    """
    text = str(value or "").strip().lower()
    return text if text in VALID_FACT_KINDS else ""


def normalize_memory_status(value: object) -> str:
    """把任意输入归一为合法状态（非法值降级 `active`）。"""
    text = str(value or "").strip().lower()
    return text if text in VALID_MEMORY_STATUSES else STATUS_ACTIVE


@dataclass
class MemoryEntry:
    """单条记忆条目（v2）。"""

    type: str = "fact"  # 语义类别（项目/用户维度由 scope 表达），白名单见 VALID_MEMORY_TYPES
    key: str = field(default_factory=generate_key)  # 自动生成唯一标识（mem_xxx）
    value: str = ""
    tags: list[str] = field(default_factory=list)  # 检索标签，支持多个
    #: 静态长期价值（1-5，LLM 判）：必现判据与 `weight` 先验的输入，运行时不修改
    importance: int = 3
    #: 动态权重（1-5，定时结算由 freq 派生）：0 表示未结算，读取时回退 importance
    weight: int = 0
    #: 平滑近期命中率（weight 的派生来源，见 ranking.py）
    freq: float = 0.0
    scope: str = "user"  # "user"（全 workspace 共享）| "workspace"（单 workspace 可见）
    source: str = "auto_extract"  # "auto_extract" | "user_explicit" | "consolidation"
    #: 用户显式「记住」→ 强制必现，不参与阈值竞争
    pinned: bool = False
    #: 生命周期状态（替代旧 `active`）
    status: str = STATUS_ACTIVE
    supersedes_key: str | None = None  # 本条记忆替换了哪条旧记忆
    correction_reason: str = ""  # 修正原因（supersedes 时填写）
    #: 事实发生时间（YYYY-MM-DD，事件型 fact 必填；与写入时间 ts 是两个概念）
    occurred_at: str | None = None
    #: fact 二分：`event`（一次性发生，必有 occurred_at）/ `state`（长期成立）；
    #: 非 fact 或未判定为 `""`（取值见 normalize_fact_kind）
    fact_kind: str = ""
    #: 独立出现次数（合并时累加，≥1；docs §11.1 #1 的「多次出现 → habit」判据）
    evidence_count: int = 0
    #: 时效失效点（YYYY-MM-DD；空 = 长期有效）
    valid_until: str | None = None
    #: 语义向量（BAAI/bge-m3，L2 归一化后存 SQLite BLOB）；None = 待补算
    embedding: list[float] | None = None
    embedding_model: str = ""
    # ── 记账与派生（docs §9.4） ──
    hits: int = 0  # 累计命中次数（审计用）
    hit_strength: float = 0.0  # H_i：带遗忘的命中强度
    exposure_strength: float = 0.0  # R_i：带遗忘的曝光强度（该条存在期间的轮次）
    hits_since_settle: int = 0  # 距上次结算的命中次数（结算后清零）
    rounds_since_settle: int = 0  # 距上次结算的轮次数（结算后清零）
    last_hit_at: str = ""  # 最后命中时刻（新时间基准）
    #: 上次结算时刻（H/R 遗忘的 Δdays 基准；空 = 从未结算，回退 ts）
    settled_at: str = ""
    # 来源追溯：一次延迟提取可能来自多个 task/session（可能有多值）
    source_task_ids: list[str] = field(default_factory=list)
    source_session_ids: list[str] = field(default_factory=list)
    ts: str = field(default_factory=lambda: datetime.now().isoformat())
    # 归档 / 软删审计
    invalidated_at: str = ""
    invalidate_reason: str = ""

    def __post_init__(self) -> None:
        """归一 type / status / fact_kind，并让「初始权重 = importance」自动成立。"""
        self.type = normalize_memory_type(self.type)
        self.status = normalize_memory_status(self.status)
        self.fact_kind = normalize_fact_kind(self.fact_kind)
        # 向后兼容推导：老数据只有 occurred_at，没有 fact_kind。有日期即事件型；
        # 无日期**不**推导 state —— 事件型漏填日期也是无日期，硬推会丢事件。
        # 只对 fact 推导：habit 等类型即使带 occurred_at（如事件升级成习惯的产物）
        # 也不该被标成事件型（fact_kind 语义上只属于 fact）。
        if not self.fact_kind and self.occurred_at and self.type == "fact":
            self.fact_kind = FACT_KIND_EVENT
        # 每条记忆至少代表 1 次独立出现（合并时累加，绝不递减到 0）
        self.evidence_count = max(1, int(self.evidence_count or 0))
        if not self.weight:
            self.weight = max(1, min(5, int(self.importance or 3)))

    @property
    def is_active(self) -> bool:
        """是否处于活跃状态（参与召回）。"""
        return self.status == STATUS_ACTIVE


def memory_is_active(entry: dict) -> bool:
    """读取字典形态条目的活跃状态（兼容迁移前的 `active` 字段）。"""
    if "status" in entry:
        return entry.get("status") == STATUS_ACTIVE
    return bool(entry.get("active", True))


def memory_is_archived(entry: dict) -> bool:
    """读取字典形态条目的归档状态（兼容迁移前 `active=False` 的旧数据）。

    归档是「不参与常规召回」而不是「永久删除」，所以需要单独可读：
    命中即复活（docs/审查与方案/25 §9.5）要按这个口径捞出归档层条目。
    """
    status = entry.get("status")
    if status is not None:
        return normalize_memory_status(status) == STATUS_ARCHIVED
    return entry.get("active") is False


def normalize_query_date(value: str) -> str:
    """校验按天查询的日期参数（YYYY-MM-DD），非法输入抛 ValueError。"""
    value = value.strip()
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as e:
        raise ValueError(f"日期格式应为 YYYY-MM-DD，收到: '{value}'") from e
    return value


def ts_in_date_range(ts: str, start_date: str | None, end_date: str | None) -> bool:
    """按天（含边界）判断 ts 是否落在 [start_date, end_date] 内。

    ts 兼容 "YYYY-MM-DDTHH:MM:SS" 与 "YYYY-MM-DD HH:MM:SS" 两种写入格式，
    取前 10 位日期做字典序比较即可。任一边界为 None 表示不限制；
    需要日期过滤但 ts 缺失/非法时视为不匹配，保证按天查询的精确性。
    """
    if not start_date and not end_date:
        return True
    day = ts[:10] if ts else ""
    if len(day) != 10:
        return False
    if start_date and day < start_date:
        return False
    if end_date and day > end_date:
        return False
    return True
