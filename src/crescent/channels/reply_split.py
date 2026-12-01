"""IM 回复分段投递 — 渠道无关纯函数模块。

设计文档: docs/其他文档/IM回复分段发送设计.md

分段是纯投递层行为：消息持久化（完整一条 assistant 消息）在此之前已完成，
本模块只负责把回复按句末标点（。？！~…）切成多条消息依次投递，
模拟 IM"一条条冒出来"的聊天节奏。

三层防御（配错不阻断投递）：
    1. 正则编译缓存（lru_cache），避免每条消息重复编译；
    2. 非法正则 → 记 warning 并回退内置官方正则；
    3. 切分异常 / 结果为空 → 整条发送；分段中途失败 → 剩余段合并补发。
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache

logger = logging.getLogger(__name__)

# 官方默认正则：按句末标点（。？！~…）切分，`.+$` 兜底收尾段
DEFAULT_PATTERN = r".*?[。？！~…]+|.+$"

DEFAULT_MAX_SEGMENTS = 4

# 全文低于该字符数不分段（短回复整条发出更自然，也省去多余 API 调用）
DEFAULT_MIN_SPLIT_CHARS = 30

# 全文达到该字符数不分段（长文本多为解释性长文，切条反而割裂阅读；0 = 不设上限）
DEFAULT_MAX_SPLIT_CHARS = 200

# 段间停顿默认：与段字数成正比（每字符基准毫秒），封顶 2s；超 2s 时取 1~2s 随机
DEFAULT_INTERVAL_PER_CHAR_MS = 40
DEFAULT_INTERVAL_MAX_MS = 2000

# 仅对话类响应参与分段；系统类短文本（通知/干预应答/错误）整条发送
SPLITTABLE_RESPONSE_TYPES = {"chat", "task_result"}

# 内置默认配置（ConfigManager.get_reply_splitting_config 的三级回退兜底）
DEFAULT_SPLITTING_CONFIG: dict = {
    "enabled": True,
    "pattern": DEFAULT_PATTERN,
    "max_segments": DEFAULT_MAX_SEGMENTS,
    "min_split_chars": DEFAULT_MIN_SPLIT_CHARS,
    "max_split_chars": DEFAULT_MAX_SPLIT_CHARS,
    "interval_per_char_ms": DEFAULT_INTERVAL_PER_CHAR_MS,
    "interval_max_ms": DEFAULT_INTERVAL_MAX_MS,
    "split_active_messages": False,
}


@dataclass
class ReplySplitConfig:
    """分段投递配置（已由 ConfigManager 完成三级合并）。"""

    enabled: bool = True
    pattern: str = DEFAULT_PATTERN
    max_segments: int = DEFAULT_MAX_SEGMENTS
    # 全文低于该字符数不分段（短回复整条发出更自然）
    min_split_chars: int = DEFAULT_MIN_SPLIT_CHARS
    # 全文达到该字符数不分段（长文本多为解释性长文，切条反而割裂阅读；0 = 不设上限）
    max_split_chars: int = DEFAULT_MAX_SPLIT_CHARS
    # 段间停顿：与目标段字数成正比；段过长时回退 1~2s 随机
    interval_per_char_ms: int = DEFAULT_INTERVAL_PER_CHAR_MS
    interval_max_ms: int = DEFAULT_INTERVAL_MAX_MS
    # 主动/定时推送（无 msg_id）是否分段；QQ 主动消息有频控，默认关闭
    split_active_messages: bool = False

    @classmethod
    def from_dict(cls, raw: dict | None) -> ReplySplitConfig:
        """从合并后的配置字典构造；字段缺失/非法时回退内置默认值。"""
        raw = raw or {}

        def _bounded_int(name: str, default: int, minimum: int = 0) -> int:
            try:
                return max(minimum, int(raw.get(name, default)))
            except (TypeError, ValueError):
                return default

        return cls(
            enabled=bool(raw.get("enabled", True)),
            pattern=str(raw.get("pattern") or DEFAULT_PATTERN),
            max_segments=_bounded_int("max_segments", DEFAULT_MAX_SEGMENTS, 1),
            min_split_chars=_bounded_int(
                "min_split_chars", DEFAULT_MIN_SPLIT_CHARS, 1
            ),
            # 下限 0：0 表示不设上限（任意长文本都参与分段）
            max_split_chars=_bounded_int(
                "max_split_chars", DEFAULT_MAX_SPLIT_CHARS, 0
            ),
            interval_per_char_ms=_bounded_int(
                "interval_per_char_ms", DEFAULT_INTERVAL_PER_CHAR_MS, 0
            ),
            interval_max_ms=_bounded_int(
                "interval_max_ms", DEFAULT_INTERVAL_MAX_MS, 1
            ),
            split_active_messages=bool(raw.get("split_active_messages", False)),
        )


@lru_cache(maxsize=32)
def _compile_pattern(pattern: str) -> re.Pattern[str]:
    """编译分段正则（缓存）；非法正则回退内置官方正则。"""
    try:
        return re.compile(pattern, re.DOTALL)
    except re.error as e:
        logger.warning("回复分段正则非法 %r (%s)，回退内置官方正则", pattern, e)
        return re.compile(DEFAULT_PATTERN, re.DOTALL)


def split_reply(text: str, cfg: ReplySplitConfig, budget: int | None = None) -> list[str]:
    """将回复切分为多条消息。

    Args:
        text: 完整回复文本。
        cfg: 分段配置。
        budget: 平台剩余被动回复配额（QQ 专用）；None 表示无平台限制。
            配额 < 2 时不分段（保留唯一一次机会整条发送）。

    Returns:
        切分后的消息段列表；空文本返回空列表。任何异常都降级为整条发送，
        绝不抛出（分段失败不能阻断投递）。

    门控（任一命中即整条发送）：未启用分段、平台配额不足、全文短于
    `cfg.min_split_chars`、全文达到 `cfg.max_split_chars`（长解释性文本）、
    含代码块围栏、切出 ≤ 1 段。
    """
    content = (text or "").strip()
    if not content:
        return []
    if not cfg.enabled:
        return [content]
    if budget is not None and budget < 2:
        return [content]
    if len(content) < cfg.min_split_chars:
        return [content]
    # 超长文本（≥ max_split_chars）多为解释性长文，整条发出更连贯；0 = 不设上限
    if cfg.max_split_chars > 0 and len(content) >= cfg.max_split_chars:
        return [content]
    # 代码块围栏保护：围栏内常出现中文标点，一期整条不切
    if "```" in content:
        return [content]

    try:
        pattern = _compile_pattern(cfg.pattern)
        segments = [s.strip() for s in pattern.findall(content)]
    except Exception as e:  # noqa: BLE001 — 防御性兜底，分段异常不阻断投递
        logger.warning("回复切分异常，整条发送: %s", e)
        return [content]

    segments = [s for s in segments if s]
    if len(segments) <= 1:
        return [content]

    cap = cfg.max_segments if budget is None else min(cfg.max_segments, budget)
    if cap < 2:
        return [content]
    if len(segments) > cap:
        # 超出上限：按字符长度均匀重排，避免"最后一段超长"
        segments = _balance_segments(segments, cap)
    return segments


def _balance_segments(segments: list[str], cap: int) -> list[str]:
    """把 N 个句子段合并为恰好 cap 段，各段字符长度尽量均匀。

    贪心逐组：每组从当前未分配句子的剩余量里，按"距目标均长更近"
    截取尽可能多的句子（最少 1 句，并给后续组各留至少 1 句），直到
    累计超过目标均长且继续追加只会更失衡为止。最后一组收下全部剩余。
    句子段以空串拼接，完整还原原文（不增改字符、不丢失内容）。
    """
    n = len(segments)
    if n <= cap:
        return segments
    result: list[str] = []
    i = 0
    groups_left = cap
    while groups_left > 1:
        remaining_n = n - i
        # 最多取的句子数：再多就会让后续组无句可分
        max_take = remaining_n - (groups_left - 1)
        total_left = sum(len(s) for s in segments[i:])
        target = total_left / groups_left
        take = 1
        current = len(segments[i])
        while take < max_take:
            nxt = len(segments[i + take])
            if current + nxt > target:
                # 加入后更接近目标均长才追加，否则收束本组
                if abs(current + nxt - target) < abs(current - target):
                    current += nxt
                    take += 1
                break
            current += nxt
            take += 1
        result.append("".join(segments[i : i + take]))
        i += take
        groups_left -= 1
    result.append("".join(segments[i:]))
    return result


async def send_reply_segmented(
    content: str,
    response_type: str,
    cfg: ReplySplitConfig,
    send_one: Callable[[str], Awaitable[None]],
    budget: int | None = None,
    split_allowed: bool = True,
) -> None:
    """分段投递回复：切分 → 逐段发送（段间随机间隔）→ 失败合并补发。

    Args:
        content: 完整回复文本（不可变，整发兜底时用原文）。
        response_type: ChannelResponse.response_type，仅对话类参与分段。
        cfg: 分段配置。
        send_one: 单条消息发送协程（由渠道实现，异常应向上抛出）。
        budget: 平台剩余被动回复配额（QQ 专用），None 表示无限制。
        split_allowed: 渠道侧前置门控（如 QQ 主动消息默认不分段）。

    降级铁律：不满足分段条件 → 整条发送；某段发送失败 → 剩余段
    （含失败段，宁可重复不可丢失）合并为一条补发。
    """
    if not split_allowed or not cfg.enabled or response_type not in SPLITTABLE_RESPONSE_TYPES:
        await send_one(content)
        return

    segments = split_reply(content, cfg, budget=budget)
    if len(segments) <= 1:
        await send_one(content)
        return

    for i, segment in enumerate(segments):
        try:
            await send_one(segment)
        except Exception as e:  # noqa: BLE001 — 渠道发送异常，合并剩余段补发
            logger.error(
                "分段回复第 %d/%d 段发送失败: %s，剩余段合并补发", i + 1, len(segments), e
            )
            rest = "\n".join(segments[i:])
            try:
                await send_one(rest)
            except Exception as e2:  # noqa: BLE001
                logger.error("分段回复合并补发失败（内容丢失风险）: %s", e2)
            return
        # 段间停顿：与已发送段字数成正比，模拟"字越多想得越久"；最后一段后不等待
        if i < len(segments) - 1:
            await asyncio.sleep(_segment_interval_seconds(segment, cfg))


def _segment_interval_seconds(segment: str, cfg: ReplySplitConfig) -> float:
    """按段字数计算段间随机停顿（秒），模拟人为打字/思考节奏。

    规则（可配置）：
      - 基准：字数 × interval_per_char_ms，段越长相隔越久；
      - 随机：基准乘 [0.75, 1.25] 抖动，避免两条回复节奏完全一致；
      - 封顶：基准（含抖动）达到 interval_max_ms 时，在 [1s, interval_max_ms]
        内随机一个，避免超长段间的停顿过长出戏；
      - 基准为 0（测试/关闭）时立即返回 0，不等待。
    """
    base = len(segment) * cfg.interval_per_char_ms / 1000
    max_sec = cfg.interval_max_ms / 1000
    if base <= 0:
        return 0.0
    base *= random.uniform(0.75, 1.25)
    if base >= max_sec:
        return random.uniform(1.0, max_sec)
    return base
