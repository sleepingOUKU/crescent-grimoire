"""Context assembly models."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ImageRef:
    """图片引用元数据 — 消息和会话中只存路径引用，按需加载。"""

    path: str = ""  # 相对路径 (images/session_id/xxx.jpg)
    mime_type: str = "image/jpeg"  # image/jpeg, image/png, image/webp
    width: int = 0
    height: int = 0
    size_bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "mime_type": self.mime_type,
            "width": self.width,
            "height": self.height,
            "size_bytes": self.size_bytes,
        }

    @staticmethod
    def from_dict(d: dict) -> ImageRef:
        return ImageRef(
            path=d.get("path", ""),
            mime_type=d.get("mime_type", "image/jpeg"),
            width=d.get("width", 0),
            height=d.get("height", 0),
            size_bytes=d.get("size_bytes", 0),
        )


@dataclass
class ChatMessage:
    """LLM 兼容的消息格式。

    content 支持两种形式:
      - str: 纯文本（向后兼容）
      - list[dict]: OpenAI 多模态格式, 如:
        [{"type": "text", "text": "看看这张图"},
         {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,..."}}]
    """

    role: str  # "system" | "user" | "assistant" | "tool"
    content: str | list[dict] = ""
    name: str | None = None
    tool_call_id: str | None = None
    # 结构化工具调用（OpenAI 格式 [{id, type, function:{name, arguments}}]，
    # 原生方言 assistant 消息使用；text 方言为空列表）
    tool_calls: list[dict] = field(default_factory=list)
    image_refs: list[ImageRef] = field(default_factory=list)  # 图片引用（组装前暂存）

    @property
    def has_images(self) -> bool:
        """检查消息是否包含图片内容。"""
        if isinstance(self.content, list):
            return any(p.get("type") == "image_url" for p in self.content)
        return bool(self.image_refs)

    @property
    def text_content(self) -> str:
        """提取纯文本内容（忽略图片部分）。"""
        if isinstance(self.content, str):
            return self.content
        return "".join(p.get("text", "") for p in self.content if p.get("type") == "text")


def make_image_content(text: str, images: list[dict] | None = None) -> str | list[dict]:
    """构造多模态 content。

    Args:
        text: 文本内容
        images: 图片 URL 列表, 每项格式 {"url": "data:image/jpeg;base64,..."} 或 {"url": "https://..."}

    Returns:
        images 为空时返回 str，否则返回 list[dict] 多模态格式
    """
    if not images:
        return text
    parts: list[dict] = [{"type": "text", "text": text}]
    for img in images:
        parts.append({"type": "image_url", "image_url": {"url": img["url"]}})
    return parts


@dataclass
class StableContext:
    """跨循环稳定的上下文缓存（按 task_id 键控）。

    采用两级稳定性设计：
      - Workspace 级：system_prompt（人设 + overlay + 固定工具），同 workspace 跨任务不变
      - Task 级：user_memory + workspace_memory + skill_guidance，任务内循环不变，跨任务可变

    动态层工具由 ContextManager.build() 每轮循环按需组装。
    """

    system_prompt: str = ""
    user_memory_text: str = ""
    workspace_memory_text: str = ""
    skill_guidance: str = ""
    tool_schemas: list[dict] = field(default_factory=list)
    stable_tool_names: list[str] = field(default_factory=list)
    blocked_tool_names: list[str] = field(default_factory=list)  # 工作区工具黑名单，动态层同样剔除
    token_breakdown: dict = field(default_factory=dict)


@dataclass
class ContextUnit:
    """上下文的最小裁剪单位：一个任务的一轮执行记录。

    游标机制下详细区由若干 ContextUnit 顺序拼接而成（时序正排）。
    折叠决策以 unit 为粒度，保证「一次折叠只移动游标、不重排已保留内容」。
    """

    task_id: str = ""
    loop_index: int = 0
    is_current_task: bool = False  # 是否属于当前任务（仅用于布局分派，不再影响可折叠性）
    tokens: int = 0  # 该 unit 渲染后的 token 估算（含 loop 消息对）
    text: str = ""  # 折叠时供记录正文生成的纯文本（避免二次 IO）
    msg_line: int = -1  # 所属任务的 task_result 行号（未终结 → -1）
    # 所属任务 User 行的会话消息行号（= 游标 anchor_line）。任务创建前该行已
    # 落盘（message_store._ensure_task_id 预分配 task_id），故当前任务也有值；
    # 仅当会话中确实查不到该任务的 User 行时为 -1。
    anchor_line: int = -1


@dataclass
class FoldRecord:
    """一条折叠记录：一次 S0 折叠的产物（docs/审查与方案/上下文压缩目标形态.md §3）。

    不变量：
      - 一次折叠只产出一条记录；``coverage`` 描述它覆盖的 unit 区间（首尾相接、
        无空洞无重叠），**允许在 task 内部起止**（长任务二次折叠时同一 task 会出现
        在多条记录中）；
      - 淘汰单位是**整条记录**（不裁剪 coverage），FIFO 上限 ``fold_max_records``，
        保留下限 ``fold_min_records``；
      - ``text`` 是 LLM 压出的正文，落独立文件（``fold_records/<id>.json``，
        一条记录一个文件，见 ``docs/审查与方案/上下文压缩目标形态.md`` §3）。
    """

    id: int = 0
    coverage: dict[str, dict] = field(default_factory=dict)  # {"from": {task_id, loop_index}, "to": {...}}
    text: str = ""
    created_at: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "coverage": self.coverage,
            "text": self.text,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> FoldRecord:
        coverage = data.get("coverage")
        return cls(
            id=int(data.get("id") or 0),
            coverage=dict(coverage) if isinstance(coverage, dict) else {},
            text=str(data.get("text") or ""),
            created_at=str(data.get("created_at") or ""),
        )


@dataclass
class ContextPlan:
    """build() 产出的详细区规划，供压缩器做折叠决策（单一预算裁剪器）。

    不变量：游标之前的内容不进入 units（已由折叠记录承载）；build() 不删任何
    unit，只告知「可折叠前缀 + 当前总量 + 阈值」，删不删由上下文策略定。
    """

    session_id: str = ""
    units: list[ContextUnit] = field(default_factory=list)
    fold_candidates: list[ContextUnit] = field(default_factory=list)  # units 的可折叠前缀
    cursor: dict = field(default_factory=dict)  # 折叠前的游标（task_id / loop_index / anchor_line）
    total_tokens: int = 0  # messages 全量估算（含固定段）
    history_tokens: int = 0  # units 合计
    trigger_tokens: int = 0  # 超此值才折叠（token_budget * compress_trigger_ratio）
    target_tokens: int = 0  # 折叠到此值以下为止（token_budget * compress_target_ratio）
    # 折叠原料与既有记录（避免压缩器二次 IO / 二次渲染）
    fold_records: list[FoldRecord] = field(default_factory=list)  # 既有记录（FIFO 正序）
    # 任务索引（装载期派生）：已折叠覆盖的已完成任务，渲染在折叠记录之后
    task_index: list[dict] = field(default_factory=list)
    task_facts: dict[str, dict] = field(default_factory=dict)  # task_id → 结论/描述/行号

    @property
    def over_trigger(self) -> bool:
        """当前总量是否已超过折叠触发阈值。"""
        return self.trigger_tokens > 0 and self.total_tokens > self.trigger_tokens

    @property
    def foldable_tokens(self) -> int:
        """可折叠部分合计 token（为空时说明无可折叠内容，只能走 S3/S4）。"""
        return sum(u.tokens for u in self.fold_candidates)


@dataclass
class AssembledContext:
    """单次 LLM 调用的完整上下文。"""

    prompt: str = ""
    messages: list[ChatMessage] = field(default_factory=list)
    tool_definitions: list[dict] = field(default_factory=list)
    token_estimate: int = 0
    token_breakdown: dict = field(default_factory=dict)
    compressed: bool = False
    compress_stages: list[str] = field(default_factory=list)
    plan: ContextPlan | None = None  # 详细区规划（None = 子 Agent / 无会话上下文）
    rebuilt_required: bool = False  # 压缩器已移动游标，TaskAgent 需重新 build 一次
    # 上一轮 LLM 调用的真实输入 tokens（usage 口径，非估算）。折叠触发判定的
    # 依据：估算与真实分词在代码/JSON 密集负载下偏差可达 ~20%，按估算判定
    # 会漏触发直至撑爆窗口。0 = 无真实值可用（会话首轮），压缩器回退估算判定。
    last_real_prompt_tokens: int = 0


@dataclass
class CompressionConfig:
    """可调压缩参数。

    设计基准：全窗口（默认 100K）装载，超触发阈值才折叠。
    所有数值均为配置项，通过 global_config.yaml 的 compression 字段配置。

    设计原则（游标 + 折叠记录）：
      - 详细区不再按条数/子预算从头裁剪，只有「超过 trigger」一个裁剪点
      - 触发阈值与目标阈值分离（0.85 / 0.15）构成滞回，避免每轮反复折叠
      - 游标之前的历史由折叠记录承载，记录写入后逐字节不变
    """

    # ━━ 上下文窗口与预算 ━━
    # 预算兜底默认：实际预算 = 显式配置(sync_token_threshold) > 模型 context_window > 此值
    token_budget: int = 100000
    compress_trigger_ratio: float = 0.85  # 折叠触发比例
    compress_target_ratio: float = 0.15  # 折叠后目标比例（滞回下界）
    token_budget_from_config: bool = False  # True = 用户显式配置，不被模型窗口覆盖

    # ━━ 详细区保留下限 ━━
    keep_min_loops: int = 5  # 详细区尾部保留下限（个 unit）；当前任务轮次同样按此窗口约束

    # ━━ 游标与折叠记录 ━━
    # 冷启动不设尾部有界窗口：无游标时从会话流起点全量装载
    # （docs/审查与方案/上下文压缩目标形态.md §5），由 S0 折叠立即收敛
    overview_max_chars: int = 3000  # 单条折叠记录正文上限
    # 单条记录超长容差：≤ overview_max_chars × 此比例时原文整条发送，
    # 超出才前后各半截断到上限内（截断丢中段，容差内不截）
    overview_tolerance_ratio: float = 1.25
    fold_max_records: int = 20  # 折叠记录条数上限（FIFO 整条淘汰）
    fold_min_records: int = 1  # 折叠记录保留下限（S2 删到此值仍超窗 → 终结任务）
    fold_input_max_chars: int = 12000  # 喂给 LLM 生成记录正文的原始内容上限
    # 记录正文长度软提示（l）：只写进 prompt 提示模型，不做硬截断
    fold_text_hint: str = ""
    # ━━ 任务索引（装载期派生，不调 LLM、不落盘） ━━
    # 只收录「已完成且已被折叠记录覆盖」的任务（含部分折叠的边界任务），
    # 取既有 description / result / created_at，紧跟在折叠记录之后渲染
    task_index_max_entries: int = 20  # 索引最多保留最近多少条（取尾）
    task_index_desc_chars: int = 60  # 索引行任务描述截断长度
    task_index_result_chars: int = 120  # 索引行任务结论截断长度
    loops_cache_max_tasks: int = 200  # 已完成任务 loops 内存缓存条目上限（LRU）

    # ━━ chat 模式专属（compression.chat.*） ━━
    # Round = chat 的压缩与记忆单位（语义单位），由 Task 流前向打包派生；
    # 详见 docs/审查与方案/上下文压缩定稿速查.md chat 节。
    chat_round_gap_minutes: int = 30  # 相邻任务「尾-起」间隔超此值即分轮
    chat_round_max_tasks: int = 10  # 单个 Round 最多包含的任务数（顶格即封口）
    chat_heavy_loops: int = 3  # form 判定：任务 loop 数 ≥ 此值算重任务（过程型）
    chat_keep_recent_rounds: int = 10  # 近端逐字窗保底轮数
    chat_keep_recent_tokens: int = 20000  # 近端逐字窗保底 token（与轮数取先到者）
    chat_memory_recent_n: int = 5  # ① 历史记忆条数（来源已滑出上下文的最近 N 条）
    chat_memory_related_n: int = 5  # ⑥ 相关记忆条数（每任务按 description 重算）
    chat_memory_scan_depth: int = 50  # ① 溯源过滤向回扫描的条目上限
    chat_fold_target_ratio: float = 0.15  # chat 折叠目标线（独立于 compress_target_ratio）

    # ━━ Blob 化 ━━
    blob_threshold: int = 10000  # 工具结果 blob 化阈值（字符）
    blob_preview_chars: int = 500  # blob 化后保留的预览长度
    # blob 文件保留天数：超期由定期清理任务删除（0 = 不清理）。
    # 任务目录本身永久保留；被清理的 blob 在 read_blob 时返回「已清理，
    # 请重新执行原查询」提示，避免 LLM 反复重试同一个失效 ref_id
    blob_retention_days: int = 7

    # ━━ NOTE 池 ━━
    # NOTE 池：会话级、跨任务持久、仅内存（不随任务切换重置，仅 /clear 清空）；
    # LLM 自行维护（pin_replace 原位替换 / 多编号批量合并，未指定且满则 FIFO 淘汰最旧）
    pinned_max_count: int = 10

    # ━━ 内容截断预算（兼容旧逻辑） ━━
    user_memory_budget: int = 600
    workspace_memory_budget: int = 1500
    task_results_budget: int = 500
    session_memory_budget: int = 1000
    tool_result_max_chars: int = 8000
    #: S1 兜底截断预算（t）：工具入参/结果按此长度前后各半截断（丢中段）
    tool_preview_chars: int = 800
    prev_result_max_chars: int = 500  # 前序任务轮次收尾结论的最大字符数
    old_loop_summary_chars: int = 200
    full_detail_loops: int = 5
    brief_summary_loops: int = 8
    session_message_max_tokens: int = 300

    # ━━ 后台维护（定期清理 / 记忆合并） ━━
    # 归档保留天数与会话空闲阈值不再是配置项：前者是 MemoryMaintainer 的内置
    # 常量（capability/memory/maintainer.py::_ARCHIVE_RETENTION_DAYS），后者由
    # SessionManager 内置默认（routing/session_manager.py::_idle_minutes）承担。
    periodic_hours: int = 6  # 定期清理/合并周期（小时）

    # ━━ 记忆派生口径（docs/审查与方案/25 §9.7） ━━
    # 口径与默认值的真源在 capability/memory/ranking.py::MemoryPolicy；这里同名同值，
    # 只为让 compression 段可以覆盖（config_manager.pick 取 dataclass 默认值）。
    memory_tau_recall: float = 0.35  # 检索段最低相似度（hybrid 融合分）
    memory_tau_hit: float = 0.6  # 判定「命中」的相似度阈值（首要标定对象）
    memory_prior_alpha: float = 5.0  # 命中率平滑先验强度
    memory_weight_hysteresis: float = 0.05  # 权重阶梯滞回带（防边界抖动）
    memory_half_life_days: float = 30.0  # H / R 的遗忘半衰期（天）
    memory_must_include_cap_user: int = 15  # 用户级必现池名额（旧键 memory.core_max_user）
    memory_must_include_cap_workspace: int = 10  # 工作区级必现池名额
    memory_weight5_cap: int = 15  # 5 分池上限（超额按 freq 排名，排名外封顶 4）
    memory_must_include_budget_ratio: float = 1 / 3  # 必现段独立预算占 user_memory_budget 比例
    memory_archive_freq: float = 0.05  # 归档判据：freq 低于此值
    memory_archive_min_exposure: float = 20.0  # 归档判据：曝光强度下限
    memory_archive_idle_days: int = 90  # 归档判据：距最后命中超过此天数
    memory_revive_on_hit: bool = True  # 命中即复活：归档条目达到 τ_hit 时恢复 active（§9.5）
    # 合并（同 type 子簇触发，见 docs §9.2 ③ / §11.2 #5）
    memory_cluster_min_size: int = 3  # 子簇条数下限（原 maintainer._CLUSTER_MIN_SIZE）
    memory_cluster_min_similarity: float = 0.9  # 子簇内最大相似度下限
    # 同实体「事件型 fact → habit」升级（docs §11.1 #1）
    memory_habit_upgrade_min_events: int = 3  # 同实体事件型 fact 条数下限
    memory_habit_upgrade_min_span_days: int = 30  # 事件跨度下限（天）
    memory_habit_stale_event_days: int = 180  # 老事件型 fact 退出合并池天数（仅排除、不归档）

