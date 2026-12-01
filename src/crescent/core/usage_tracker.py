"""LLM 用量追踪器 — 按天持久化统计 + 定时归档。

每次 LLM 调用完成后追加一条 JSONL 记录到 data/llm_usage/YYYY-MM-DD.jsonl，
同时维护当天内存缓存以支持快速聚合查询。

详细数据（JSONL）仅保留当天，历史数据通过定时归档任务压缩为每日聚合文件：
    data/llm_usage/archive/YYYY-MM-DD.json

归档策略:
    - 触发时机: 项目启动时 + 每 1 小时
    - 向前归档窗口: 最多 3 天（超过 3 天的详细数据直接删除）
    - 归档后删除原始 JSONL 文件

存储格式（JSONL 每行一条 JSON）:
    {"ts": "...", "provider": "...", "model": "...", "purpose": "...",
     "success": true, "first_token_ms": 320.5, "total_ms": 2100.0,
     "prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150,
     "cache_hit_tokens": 80, "cache_miss_tokens": 20}

缓存字段兼容说明: 早期记录不含 cache_hit_tokens / cache_miss_tokens，
读取时一律按 0 处理，无需迁移。

归档格式（archive/YYYY-MM-DD.json）:
    {"date": "...", "stats": [{provider, model, call_count, ...}]}

延迟说明:
    - first_token_ms: 流式调用的首字延迟 (TTFT)，非流式时等于 total_ms
    - total_ms: 从请求发出到完整响应结束的总耗时

设计文档: LLM Token 按天统计方案
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class UsageTracker:
    """LLM 用量追踪器。

    - record(): 追加 JSONL + 更新内存缓存
    - query(): 按日期范围聚合查询
    - get_today_stats(): 快速返回今日统计（内存缓存）
    """

    # 归档窗口：最多向前归档 N 天，超过则直接删除
    ARCHIVE_LOOKBACK_DAYS = 3
    # 定时间隔（秒）
    ARCHIVE_INTERVAL_SECONDS = 3600  # 1 小时

    def __init__(self, base_dir: str | Path | None = None) -> None:
        """初始化。

        Args:
            base_dir: 数据根目录；缺省时跟随 CRESCENT_DATA_DIR。
                JSONL 落在 ``<base_dir>/llm_usage/`` 下（布局见 core.paths）。
        """
        from crescent.core.paths import llm_usage_dir

        self._dir = llm_usage_dir(base_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._archive_dir = self._dir / "archive"
        self._archive_dir.mkdir(parents=True, exist_ok=True)
        # 当天内存缓存: {(provider, model): {call_count, success_count, ...}}
        self._cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._cache_date: str = ""  # 缓存对应的日期字符串
        # P3-2: 按 purpose 分桶的 cache 命中率（用于 /api/system/stats 监控）
        # 结构: {purpose: {"prompt_tokens", "cache_hit_tokens", "cache_miss_tokens"}}
        self._by_purpose: dict[str, dict[str, int]] = {}
        self._lock = asyncio.Lock()
        self._archive_task: asyncio.Task | None = None
        # 初始化缓存日期
        self._ensure_cache_date()

    def _ensure_cache_date(self) -> None:
        """确保缓存日期为今天，跨天时重置缓存。"""
        today = date.today().isoformat()
        if self._cache_date != today:
            self._cache_date = today
            self._cache = {}
            self._by_purpose = {}

    def _today_file(self) -> Path:
        """今天的 JSONL 文件路径。"""
        return self._dir / f"{self._cache_date}.jsonl"

    def _date_file(self, d: str) -> Path:
        """指定日期的 JSONL 文件路径。"""
        return self._dir / f"{d}.jsonl"

    # ── 写入 ──────────────────────────────────────────────────────────────

    async def record(
        self,
        provider: str,
        model: str,
        purpose: str,
        success: bool,
        first_token_ms: float = 0.0,
        total_ms: float = 0.0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        cache_hit_tokens: int = 0,
        cache_miss_tokens: int = 0,
    ) -> None:
        """记录一次 LLM 调用（追加 JSONL + 更新内存缓存）。

        Args:
            first_token_ms: 首字延迟 (TTFT)，流式为第一个 token 到达时间，非流式等于 total_ms。
            total_ms: 从请求发出到完整响应结束的总耗时。
            cache_hit_tokens: 命中缓存的 prompt token 数。
            cache_miss_tokens: 未命中缓存的 prompt token 数。
        """
        entry = {
            "ts": datetime.now().isoformat(),
            "provider": provider,
            "model": model,
            "purpose": purpose,
            "success": success,
            "first_token_ms": round(first_token_ms, 1),
            "total_ms": round(total_ms, 1),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "cache_hit_tokens": cache_hit_tokens,
            "cache_miss_tokens": cache_miss_tokens,
        }

        # 追加到 JSONL 文件
        try:
            await self._append_jsonl(entry)
        except Exception as e:
            logger.warning("UsageTracker 写入失败: %s", e)

        # 更新内存缓存
        self._update_cache(entry)

    async def _append_jsonl(self, entry: dict) -> None:
        """追加一条记录到当天的 JSONL 文件。"""
        self._ensure_cache_date()
        fp = self._today_file()
        line = json.dumps(entry, ensure_ascii=False) + "\n"

        def _write() -> None:
            with fp.open("a", encoding="utf-8") as f:
                f.write(line)

        await asyncio.to_thread(_write)

    def _update_cache(self, entry: dict) -> None:
        """更新内存缓存中的聚合数据。"""
        self._ensure_cache_date()
        key = (entry["provider"], entry["model"])
        if key not in self._cache:
            self._cache[key] = {
                "call_count": 0,
                "success_count": 0,
                "fail_count": 0,
                "first_token_latencies": [],
                "total_latencies": [],
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "cache_hit_tokens": 0,
                "cache_miss_tokens": 0,
            }
        c = self._cache[key]
        c["call_count"] += 1
        if entry["success"]:
            c["success_count"] += 1
            c["first_token_latencies"].append(entry.get("first_token_ms", 0))
            c["total_latencies"].append(entry.get("total_ms", 0))
            # 保留最近 1000 个延迟样本
            if len(c["first_token_latencies"]) > 1000:
                c["first_token_latencies"] = c["first_token_latencies"][-1000:]
                c["total_latencies"] = c["total_latencies"][-1000:]
        else:
            c["fail_count"] += 1
        c["prompt_tokens"] += entry.get("prompt_tokens", 0)
        c["completion_tokens"] += entry.get("completion_tokens", 0)
        c["total_tokens"] += entry.get("total_tokens", 0)
        c["cache_hit_tokens"] += entry.get("cache_hit_tokens", 0)
        c["cache_miss_tokens"] += entry.get("cache_miss_tokens", 0)

        # P3-2: 按 purpose 累加（监控 KV cache 命中率分桶），并附带按 provider 细分
        purpose = entry.get("purpose", "unknown") or "unknown"
        provider = entry.get("provider", "") or ""
        bp = self._by_purpose.setdefault(
            purpose,
            {
                "prompt_tokens": 0,
                "cache_hit_tokens": 0,
                "cache_miss_tokens": 0,
                "call_count": 0,
                "_providers": {},
            },
        )
        bp["prompt_tokens"] += entry.get("prompt_tokens", 0)
        bp["cache_hit_tokens"] += entry.get("cache_hit_tokens", 0)
        bp["cache_miss_tokens"] += entry.get("cache_miss_tokens", 0)
        bp["call_count"] += 1
        pp = bp["_providers"].setdefault(
            provider,
            {"prompt_tokens": 0, "cache_hit_tokens": 0, "cache_miss_tokens": 0, "call_count": 0},
        )
        pp["prompt_tokens"] += entry.get("prompt_tokens", 0)
        pp["cache_hit_tokens"] += entry.get("cache_hit_tokens", 0)
        pp["cache_miss_tokens"] += entry.get("cache_miss_tokens", 0)
        pp["call_count"] += 1

    async def load_today_cache(self) -> None:
        """启动时加载当天 JSONL 到内存缓存，避免重启后当天统计丢失。

        仅在缓存为空时加载（避免与 record() 的增量累加重复计数）。
        """
        self._ensure_cache_date()
        if self._cache:
            return  # 缓存已有数据，跳过
        records = await self._read_day_file(self._cache_date)
        for entry in records:
            self._update_cache(entry)
        if records:
            logger.debug("UsageTracker 已加载当天用量缓存: %d 条记录", len(records))

    # ── 归档 ──────────────────────────────────────────────────────────────

    def start_periodic_archive(self) -> None:
        """启动定时归档任务（启动时立即执行一次，之后每小时执行）。"""
        if self._archive_task and not self._archive_task.done():
            return  # 已在运行
        self._archive_task = asyncio.create_task(self._periodic_archive_loop())
        logger.info("UsageTracker 定时归档任务已启动（间隔 %ds）", self.ARCHIVE_INTERVAL_SECONDS)

    def stop_periodic_archive(self) -> None:
        """停止定时归档任务。"""
        if self._archive_task and not self._archive_task.done():
            self._archive_task.cancel()
            self._archive_task = None

    async def _periodic_archive_loop(self) -> None:
        """归档循环：启动时立即执行，之后每隔 N 秒执行。"""
        while True:
            try:
                await self.archive()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("UsageTracker 归档异常: %s", e)
            try:
                await asyncio.sleep(self.ARCHIVE_INTERVAL_SECONDS)
            except asyncio.CancelledError:
                break

    async def archive(self) -> None:
        """执行一次归档：扫描历史 JSONL，聚合→归档→删除。

        规则:
            - 跳过今天的文件
            - 距今 ≤ ARCHIVE_LOOKBACK_DAYS 天：聚合为归档 JSON 后删除 JSONL
            - 距今 > ARCHIVE_LOOKBACK_DAYS 天：直接删除 JSONL
        """
        today = date.today()
        today_str = today.isoformat()
        # 匹配 YYYY-MM-DD.jsonl 文件名
        pattern = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")

        jsonl_files = list(self._dir.glob("*.jsonl"))
        archived_count = 0
        deleted_count = 0

        for fp in jsonl_files:
            m = pattern.match(fp.name)
            if not m:
                continue
            d_str = m.group(1)
            if d_str == today_str:
                continue  # 跳过今天

            try:
                file_date = date.fromisoformat(d_str)
            except ValueError:
                continue

            age_days = (today - file_date).days

            if age_days <= self.ARCHIVE_LOOKBACK_DAYS:
                # 在归档窗口内：聚合后归档
                try:
                    await self._archive_day(d_str, fp)
                    archived_count += 1
                except Exception as e:
                    logger.warning("归档 %s 失败: %s", d_str, e)
                    continue
            # 超过窗口或归档成功后：删除原始文件
            try:
                fp.unlink()
                deleted_count += 1
            except OSError as e:
                logger.warning("删除 %s 失败: %s", fp.name, e)

        if archived_count or deleted_count:
            logger.info(
                "UsageTracker 归档完成: 归档 %d 天, 删除 %d 个文件", archived_count, deleted_count
            )

    async def _archive_day(self, d_str: str, jsonl_path: Path) -> None:
        """将一天的 JSONL 聚合为归档 JSON 文件。

        归档内容：`stats`（provider/model 维度）+ `by_purpose`（purpose 维度）。
        """
        records = await self._read_day_file(d_str)
        if not records:
            return

        # 按 (provider, model) 聚合
        aggregated: dict[tuple[str, str], dict[str, Any]] = {}
        for entry in records:
            key = (entry.get("provider", ""), entry.get("model", ""))
            if key not in aggregated:
                aggregated[key] = {
                    "call_count": 0,
                    "success_count": 0,
                    "fail_count": 0,
                    "first_token_latencies": [],
                    "total_latencies": [],
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "cache_hit_tokens": 0,
                    "cache_miss_tokens": 0,
                }
            c = aggregated[key]
            c["call_count"] += 1
            if entry.get("success", False):
                c["success_count"] += 1
                ft = entry.get("first_token_ms", 0)
                tt = entry.get("total_ms", 0)
                if ft:
                    c["first_token_latencies"].append(ft)
                if tt:
                    c["total_latencies"].append(tt)
            else:
                c["fail_count"] += 1
            c["prompt_tokens"] += entry.get("prompt_tokens", 0)
            c["completion_tokens"] += entry.get("completion_tokens", 0)
            c["total_tokens"] += entry.get("total_tokens", 0)
            c["cache_hit_tokens"] += entry.get("cache_hit_tokens", 0)
            c["cache_miss_tokens"] += entry.get("cache_miss_tokens", 0)

        stats = []
        for (provider, model), c in aggregated.items():
            stats.append(self._aggregate_to_dict(provider, model, c))

        # P3-2: 同步归档 purpose 维度，支持历史按用途分桶查询（含 provider 细分）
        by_purpose = self._by_purpose_with_providers(records)

        archive_data = {
            "date": d_str,
            "archived_at": datetime.now().isoformat(),
            "stats": stats,
            "by_purpose": by_purpose,
        }

        archive_fp = self._archive_dir / f"{d_str}.json"

        def _write() -> None:
            with archive_fp.open("w", encoding="utf-8") as f:
                json.dump(archive_data, f, ensure_ascii=False, indent=2)

        await asyncio.to_thread(_write)
        logger.debug("已归档 %s → %s (%d 条记录)", d_str, archive_fp.name, len(records))

    @staticmethod
    def _aggregate_by_purpose(
        records: list[dict[str, Any]], provider: str | None = None
    ) -> dict[str, dict[str, Any]]:
        """按 purpose 分桶聚合（用于归档落盘 _by_purpose 字段）。

        Args:
            provider: 若指定，仅统计该 provider 的记录。

        Returns:
            {purpose: {"call_count", "prompt_tokens", "cache_hit_tokens",
                       "cache_miss_tokens", "cache_hit_rate"}}
        """
        buckets: dict[str, dict[str, Any]] = {}
        for entry in records:
            purpose = entry.get("purpose", "unknown") or "unknown"
            ep = entry.get("provider", "") or ""
            if provider is not None and ep != provider:
                continue
            b = buckets.setdefault(
                purpose,
                {
                    "call_count": 0,
                    "prompt_tokens": 0,
                    "cache_hit_tokens": 0,
                    "cache_miss_tokens": 0,
                },
            )
            b["call_count"] += 1
            b["prompt_tokens"] += entry.get("prompt_tokens", 0)
            b["cache_hit_tokens"] += entry.get("cache_hit_tokens", 0)
            b["cache_miss_tokens"] += entry.get("cache_miss_tokens", 0)

        for b in buckets.values():
            prompt = b["prompt_tokens"]
            b["cache_hit_rate"] = round(b["cache_hit_tokens"] / prompt, 4) if prompt > 0 else 0.0
        return buckets

    @staticmethod
    def _by_purpose_with_providers(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """按 purpose + provider 分桶聚合（归档落盘，供详情按 provider 过滤）。

        Returns:
            {purpose: {"call_count", ..., "_providers": {provider: {...}}}}
        """
        buckets: dict[str, dict[str, Any]] = {}
        for entry in records:
            purpose = entry.get("purpose", "unknown") or "unknown"
            ep = entry.get("provider", "") or ""
            b = buckets.setdefault(
                purpose,
                {
                    "call_count": 0,
                    "prompt_tokens": 0,
                    "cache_hit_tokens": 0,
                    "cache_miss_tokens": 0,
                    "_providers": {},
                },
            )
            b["call_count"] += 1
            b["prompt_tokens"] += entry.get("prompt_tokens", 0)
            b["cache_hit_tokens"] += entry.get("cache_hit_tokens", 0)
            b["cache_miss_tokens"] += entry.get("cache_miss_tokens", 0)
            pp = b["_providers"].setdefault(
                ep,
                {"call_count": 0, "prompt_tokens": 0, "cache_hit_tokens": 0, "cache_miss_tokens": 0},
            )
            pp["call_count"] += 1
            pp["prompt_tokens"] += entry.get("prompt_tokens", 0)
            pp["cache_hit_tokens"] += entry.get("cache_hit_tokens", 0)
            pp["cache_miss_tokens"] += entry.get("cache_miss_tokens", 0)
        for b in buckets.values():
            prompt = b["prompt_tokens"]
            b["cache_hit_rate"] = round(b["cache_hit_tokens"] / prompt, 4) if prompt > 0 else 0.0
            for pp in b["_providers"].values():
                pprompt = pp["prompt_tokens"]
                pp["cache_hit_rate"] = round(pp["cache_hit_tokens"] / pprompt, 4) if pprompt > 0 else 0.0
        return buckets

    @staticmethod
    def _filter_by_purpose_by_provider(
        by_purpose: dict[str, dict[str, Any]], provider: str
    ) -> dict[str, dict[str, Any]]:
        """从归档的 by_purpose（含 _providers）中筛出指定 provider 的用途分桶。"""
        result: dict[str, dict[str, Any]] = {}
        for purpose, bp in by_purpose.items():
            pp = (bp or {}).get("_providers", {}).get(provider)
            if pp is None:
                continue
            prompt = pp.get("prompt_tokens", 0)
            hit = pp.get("cache_hit_tokens", 0)
            result[purpose] = {
                "call_count": pp.get("call_count", 0),
                "prompt_tokens": prompt,
                "cache_hit_tokens": hit,
                "cache_miss_tokens": pp.get("cache_miss_tokens", 0),
                "cache_hit_rate": round(hit / prompt, 4) if prompt > 0 else 0.0,
            }
        return result

    @staticmethod
    def _strip_providers(
        by_purpose: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """移除归档 by_purpose 中的 _providers 细分，返回聚合视图。"""
        result: dict[str, dict[str, Any]] = {}
        for purpose, bp in by_purpose.items():
            item = dict(bp or {})
            item.pop("_providers", None)
            result[purpose] = item
        return result

    # ── 查询 ──────────────────────────────────────────────────────────────

    def get_today_stats(self) -> list[dict[str, Any]]:
        """快速返回今日统计（从内存缓存，无需读文件）。"""
        self._ensure_cache_date()
        result = []
        for (provider, model), c in self._cache.items():
            result.append(self._aggregate_to_dict(provider, model, c))
        return result

    def get_today_cache_by_purpose(
        self, provider: str | None = None
    ) -> dict[str, dict[str, Any]]:
        """返回今日按 purpose 分桶的 cache 命中率（P3-2 监控埋点）。

        Args:
            provider: 若指定，仅返回该 provider 的用途分桶。

        Returns:
            {
              "agent_loop": {
                "call_count": 10,
                "prompt_tokens": 36910,
                "cache_hit_tokens": 25856,
                "cache_miss_tokens": 11059,
                "cache_hit_rate": 0.7004,
              },
              "memory": {...},
              ...
            }
        """
        self._ensure_cache_date()
        result: dict[str, dict[str, Any]] = {}
        for purpose, bp in self._by_purpose.items():
            src = bp
            if provider is not None:
                src = (bp or {}).get("_providers", {}).get(provider)
                if src is None:
                    continue
            prompt = src.get("prompt_tokens", 0)
            hit = src.get("cache_hit_tokens", 0)
            miss = src.get("cache_miss_tokens", 0)
            result[purpose] = {
                "call_count": src.get("call_count", 0),
                "prompt_tokens": prompt,
                "cache_hit_tokens": hit,
                "cache_miss_tokens": miss,
                "cache_hit_rate": round(hit / prompt, 4) if prompt > 0 else 0.0,
            }
        return result

    def get_today_summary(self) -> dict[str, Any]:
        """返回今日汇总统计（供概览页使用）。"""
        self._ensure_cache_date()
        total_calls = 0
        total_success = 0
        total_fail = 0
        total_tokens = 0
        total_prompt = 0
        total_cache_hit = 0
        all_first_token: list[float] = []

        for c in self._cache.values():
            total_calls += c["call_count"]
            total_success += c["success_count"]
            total_fail += c["fail_count"]
            total_tokens += c["total_tokens"]
            total_prompt += c.get("prompt_tokens", 0)
            total_cache_hit += c.get("cache_hit_tokens", 0)
            all_first_token.extend(c.get("first_token_latencies", []))

        if all_first_token:
            sorted_lat = sorted(all_first_token)
            p50 = sorted_lat[len(sorted_lat) // 2]
            p95_idx = int(len(sorted_lat) * 0.95)
            p95 = sorted_lat[min(p95_idx, len(sorted_lat) - 1)]
        else:
            p50 = p95 = 0.0

        return {
            "total_call_count": total_calls,
            "total_success": total_success,
            "total_fail": total_fail,
            "success_rate": round(total_success / total_calls, 4) if total_calls > 0 else 1.0,
            "p50_first_token_ms": round(p50, 1),
            "p95_first_token_ms": round(p95, 1),
            "total_tokens": total_tokens,
            "total_cache_hit_tokens": total_cache_hit,
            "cache_hit_rate": round(total_cache_hit / total_prompt, 4) if total_prompt > 0 else 0.0,
            "cache_hit_by_purpose": self.get_today_cache_by_purpose(),
        }

    async def query_by_day(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> list[dict[str, Any]]:
        """按天分组查询，每天独立返回统计。

        Returns:
            [{"date": "YYYY-MM-DD", "stats": [{provider, model, ...}]}]
            按日期降序排列（最新在前）。无数据的日期不包含在结果中。
        """
        today = date.today().isoformat()
        if not date_from:
            date_from = today
        if not date_to:
            date_to = date_from

        results: list[dict[str, Any]] = []
        current = date.fromisoformat(date_to)
        start = date.fromisoformat(date_from)

        # 从新到旧遍历
        while current >= start:
            d_str = current.isoformat()
            day_stats = await self._get_day_stats(d_str)
            if day_stats:
                results.append({"date": d_str, "stats": day_stats})
            current -= timedelta(days=1)

        return results

    async def query_by_purpose(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
        provider: str | None = None,
    ) -> list[dict[str, Any]]:
        """按天分组查询 purpose 分桶统计（P3-2 监控埋点）。

        Args:
            provider: 若指定，仅返回该 provider 的用途分桶。

        Returns:
            [{"date": "YYYY-MM-DD", "by_purpose": {
                "memory": {"call_count", "prompt_tokens", "cache_hit_tokens",
                           "cache_miss_tokens", "cache_hit_rate"},
                "agent_loop": {...}, ...}}]
            按日期降序排列（最新在前）。无数据的日期不包含在结果中。
        """
        today = date.today().isoformat()
        if not date_from:
            date_from = today
        if not date_to:
            date_to = date_from

        results: list[dict[str, Any]] = []
        current = date.fromisoformat(date_to)
        start = date.fromisoformat(date_from)

        while current >= start:
            d_str = current.isoformat()
            if d_str == today:
                by_purpose = self.get_today_cache_by_purpose(provider)
            else:
                # 优先读归档（含 by_purpose），否则从 JSONL 聚合
                payload = await self._read_archive_payload(d_str)
                if payload is not None:
                    by_purpose = payload.get("by_purpose", {})
                    if provider is not None:
                        by_purpose = self._filter_by_purpose_by_provider(by_purpose, provider)
                    else:
                        by_purpose = self._strip_providers(by_purpose)
                else:
                    records = await self._read_day_file(d_str)
                    by_purpose = self._aggregate_by_purpose(records, provider) if records else {}

            if by_purpose:
                results.append({"date": d_str, "by_purpose": by_purpose})
            current -= timedelta(days=1)

        return results

    async def _get_day_stats(self, d_str: str) -> list[dict[str, Any]]:
        """获取指定日期的统计（不跨天聚合）。"""
        today = date.today().isoformat()
        if d_str == today:
            return self.get_today_stats()

        # 优先读归档
        archive_data = await self._read_archive(d_str)
        if archive_data:
            return archive_data

        # 回退：从 JSONL 聚合
        records = await self._read_day_file(d_str)
        if not records:
            return []

        aggregated: dict[tuple[str, str], dict[str, Any]] = {}
        for entry in records:
            key = (entry.get("provider", ""), entry.get("model", ""))
            if key not in aggregated:
                aggregated[key] = self._empty_agg()
            c = aggregated[key]
            c["call_count"] += 1
            if entry.get("success", False):
                c["success_count"] += 1
                ft = entry.get("first_token_ms", 0)
                tt = entry.get("total_ms", 0)
                if ft:
                    c["first_token_latencies"].append(ft)
                if tt:
                    c["total_latencies"].append(tt)
            else:
                c["fail_count"] += 1
            c["prompt_tokens"] += entry.get("prompt_tokens", 0)
            c["completion_tokens"] += entry.get("completion_tokens", 0)
            c["total_tokens"] += entry.get("total_tokens", 0)
            c["cache_hit_tokens"] += entry.get("cache_hit_tokens", 0)
            c["cache_miss_tokens"] += entry.get("cache_miss_tokens", 0)

        return [
            self._aggregate_to_dict(provider, model, c)
            for (provider, model), c in aggregated.items()
        ]

    async def query(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> list[dict[str, Any]]:
        """按日期范围聚合查询（跨天合并为一条）。

        数据源优先级:
            - 今天 → 内存缓存
            - 历史 → 归档文件 (archive/YYYY-MM-DD.json)
            - 若归档不存在但 JSONL 存在 → 从 JSONL 聚合（兼容未归档场景）

        Args:
            date_from: 起始日期 (YYYY-MM-DD)，默认今天。
            date_to: 结束日期 (YYYY-MM-DD)，默认同 date_from。

        Returns:
            按 (provider, model) 聚合的统计列表。
        """
        today = date.today().isoformat()
        if not date_from:
            date_from = today
        if not date_to:
            date_to = date_from

        # 如果只查今天，直接返回缓存
        if date_from == today and date_to == today:
            return self.get_today_stats()

        # 读取日期范围内的数据并聚合
        aggregated: dict[tuple[str, str], dict[str, Any]] = {}
        current = date.fromisoformat(date_from)
        end = date.fromisoformat(date_to)

        while current <= end:
            d_str = current.isoformat()
            if d_str == today:
                # 今天用内存缓存
                for item in self.get_today_stats():
                    self._merge_stat_item(aggregated, item)
            else:
                # 历史：优先读归档文件
                archive_data = await self._read_archive(d_str)
                if archive_data:
                    for item in archive_data:
                        self._merge_stat_item(aggregated, item)
                else:
                    # 回退：从 JSONL 聚合（尚未归档的情况）
                    records = await self._read_day_file(d_str)
                    for entry in records:
                        key = (entry.get("provider", ""), entry.get("model", ""))
                        if key not in aggregated:
                            aggregated[key] = self._empty_agg()
                        c = aggregated[key]
                        c["call_count"] += 1
                        if entry.get("success", False):
                            c["success_count"] += 1
                            ft = entry.get("first_token_ms", 0)
                            tt = entry.get("total_ms", 0)
                            if ft:
                                c["first_token_latencies"].append(ft)
                            if tt:
                                c["total_latencies"].append(tt)
                        else:
                            c["fail_count"] += 1
                        c["prompt_tokens"] += entry.get("prompt_tokens", 0)
                        c["completion_tokens"] += entry.get("completion_tokens", 0)
                        c["total_tokens"] += entry.get("total_tokens", 0)
                        c["cache_hit_tokens"] += entry.get("cache_hit_tokens", 0)
                        c["cache_miss_tokens"] += entry.get("cache_miss_tokens", 0)
            current += timedelta(days=1)

        result = []
        for (provider, model), c in aggregated.items():
            result.append(self._aggregate_to_dict(provider, model, c))
        return result

    @staticmethod
    def _empty_agg() -> dict[str, Any]:
        """创建空的聚合结构。"""
        return {
            "call_count": 0,
            "success_count": 0,
            "fail_count": 0,
            "first_token_latencies": [],
            "total_latencies": [],
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cache_hit_tokens": 0,
            "cache_miss_tokens": 0,
        }

    @staticmethod
    def _merge_stat_item(
        aggregated: dict[tuple[str, str], dict[str, Any]],
        item: dict[str, Any],
    ) -> None:
        """将一个已聚合的 stat item 合并到 aggregated 中。"""
        key = (item.get("provider", ""), item.get("model", ""))
        if key not in aggregated:
            aggregated[key] = UsageTracker._empty_agg()
        c = aggregated[key]
        c["call_count"] += item.get("call_count", 0)
        c["success_count"] += item.get("success_count", 0)
        c["fail_count"] += item.get("fail_count", 0)
        c["prompt_tokens"] += item.get("prompt_tokens", 0)
        c["completion_tokens"] += item.get("completion_tokens", 0)
        c["total_tokens"] += item.get("total_tokens", 0)
        c["cache_hit_tokens"] += item.get("cache_hit_tokens", 0)
        c["cache_miss_tokens"] += item.get("cache_miss_tokens", 0)
        # 归档的百分位数据以加权方式近似合并（存储 p50/p95 值）
        # 简化处理：将归档的 p50/p95 作为代表值放入 latencies 列表
        count = item.get("call_count", 0)
        if count > 0:
            p50_ft = item.get("p50_first_token_ms", 0)
            p95_ft = item.get("p95_first_token_ms", 0)
            p50_tt = item.get("p50_total_ms", 0)
            p95_tt = item.get("p95_total_ms", 0)
            if p50_ft or p95_ft:
                c["first_token_latencies"].extend([p50_ft, p95_ft])
            if p50_tt or p95_tt:
                c["total_latencies"].extend([p50_tt, p95_tt])

    async def _read_archive(self, d_str: str) -> list[dict] | None:
        """读取归档文件，返回 stats 列表。不存在则返回 None。"""
        payload = await self._read_archive_payload(d_str)
        return payload.get("stats") if payload else None

    async def _read_archive_payload(self, d_str: str) -> dict[str, Any] | None:
        """读取归档文件完整内容（含按 purpose 分桶）。不存在则返回 None。"""
        fp = self._archive_dir / f"{d_str}.json"
        if not fp.is_file():
            return None

        def _read() -> dict[str, Any] | None:
            try:
                with fp.open("r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, OSError):
                return None

        return await asyncio.to_thread(_read)

    async def _read_day_file(self, d: str) -> list[dict]:
        """读取指定日期的 JSONL 文件。"""
        fp = self._date_file(d)
        if not fp.is_file():
            return []

        def _read() -> list[dict]:
            results: list[dict] = []
            with fp.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        results.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
            return results

        return await asyncio.to_thread(_read)

    # ── 工具方法 ──────────────────────────────────────────────────────────

    @staticmethod
    def _aggregate_to_dict(provider: str, model: str, c: dict[str, Any]) -> dict[str, Any]:
        """将聚合缓存转换为 API 返回格式。"""
        call_count = c["call_count"]
        success_count = c["success_count"]
        fail_count = c["fail_count"]
        first_token_lats = c.get("first_token_latencies", [])
        total_lats = c.get("total_latencies", [])

        def _percentiles(lats: list[float]) -> tuple[float, float]:
            if not lats:
                return 0.0, 0.0
            s = sorted(lats)
            p50 = s[len(s) // 2]
            p95 = s[min(int(len(s) * 0.95), len(s) - 1)]
            return round(p50, 1), round(p95, 1)

        ft_p50, ft_p95 = _percentiles(first_token_lats)
        tt_p50, tt_p95 = _percentiles(total_lats)

        prompt_tokens = c.get("prompt_tokens", 0)
        cache_hit_tokens = c.get("cache_hit_tokens", 0)

        return {
            "provider": provider,
            "model": model,
            "call_count": call_count,
            "success_count": success_count,
            "fail_count": fail_count,
            "success_rate": round(success_count / call_count, 4) if call_count > 0 else 1.0,
            "p50_first_token_ms": ft_p50,
            "p95_first_token_ms": ft_p95,
            "p50_total_ms": tt_p50,
            "p95_total_ms": tt_p95,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": c.get("completion_tokens", 0),
            "total_tokens": c.get("total_tokens", 0),
            "cache_hit_tokens": cache_hit_tokens,
            "cache_miss_tokens": c.get("cache_miss_tokens", 0),
            "cache_hit_rate": (
                round(cache_hit_tokens / prompt_tokens, 4) if prompt_tokens > 0 else 0.0
            ),
        }
