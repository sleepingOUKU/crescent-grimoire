"""Cache 命中统计测试 — Provider usage 归一化 + UsageTracker 聚合链路。"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from crescent.core.providers.base_openai import BaseOpenAICompatibleProvider
from crescent.core.usage_tracker import UsageTracker

# ── _extract_usage 归一化 ─────────────────────────────────────────────────────


def test_extract_usage_deepseek_format():
    """DeepSeek 原生提供 hit/miss 字段，直接取值。"""
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
        "prompt_cache_hit_tokens": 80,
        "prompt_cache_miss_tokens": 20,
    }
    result = BaseOpenAICompatibleProvider._extract_usage(usage)
    assert result["prompt_tokens"] == 100
    assert result["completion_tokens"] == 50
    assert result["total_tokens"] == 150
    assert result["cache_hit_tokens"] == 80
    assert result["cache_miss_tokens"] == 20


def test_extract_usage_openai_details_format():
    """OpenAI 兼容: prompt_tokens_details.cached_tokens 为命中，miss 由减法推得。"""
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 30,
        "total_tokens": 130,
        "prompt_tokens_details": {"cached_tokens": 64},
    }
    result = BaseOpenAICompatibleProvider._extract_usage(usage)
    assert result["cache_hit_tokens"] == 64
    assert result["cache_miss_tokens"] == 36


def test_extract_usage_no_cache_fields():
    """无任何缓存字段（如 Ollama）时，命中记 0，未命中视为全部 prompt。"""
    usage = {"prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50}
    result = BaseOpenAICompatibleProvider._extract_usage(usage)
    assert result["cache_hit_tokens"] == 0
    assert result["cache_miss_tokens"] == 40  # miss = prompt - 0


def test_extract_usage_prompt_fallback_total():
    """embed/rerank 场景: prompt_tokens 缺失时回退 total_tokens。"""
    usage = {"total_tokens": 120}
    result = BaseOpenAICompatibleProvider._extract_usage(usage, prompt_fallback_total=True)
    assert result["prompt_tokens"] == 120
    assert result["completion_tokens"] == 0
    assert result["cache_hit_tokens"] == 0


# ── UsageTracker 记录与聚合 ───────────────────────────────────────────────────


@pytest.fixture
def tracker(tmp_path: Path) -> UsageTracker:
    return UsageTracker(tmp_path / "data")


async def test_record_and_today_stats_with_cache(tracker: UsageTracker):
    """record 带缓存字段 → 今日聚合输出 cache 字段与命中率。"""
    await tracker.record(
        provider="deepseek",
        model="deepseek-chat",
        purpose="agent_loop",
        success=True,
        first_token_ms=100,
        total_ms=2000,
        prompt_tokens=100,
        completion_tokens=50,
        total_tokens=150,
        cache_hit_tokens=80,
        cache_miss_tokens=20,
    )
    await tracker.record(
        provider="deepseek",
        model="deepseek-chat",
        purpose="chat",
        success=True,
        prompt_tokens=50,
        completion_tokens=10,
        total_tokens=60,
        cache_hit_tokens=0,
        cache_miss_tokens=50,
    )

    stats = tracker.get_today_stats()
    assert len(stats) == 1
    s = stats[0]
    assert s["prompt_tokens"] == 150
    assert s["cache_hit_tokens"] == 80
    assert s["cache_miss_tokens"] == 70
    assert s["cache_hit_rate"] == round(80 / 150, 4)

    summary = tracker.get_today_summary()
    assert summary["total_cache_hit_tokens"] == 80
    assert summary["cache_hit_rate"] == round(80 / 150, 4)


async def test_today_jsonl_contains_cache_fields(tracker: UsageTracker):
    """JSONL 持久化行包含缓存字段。"""
    await tracker.record(
        provider="openai",
        model="gpt-4o",
        purpose="chat",
        success=True,
        prompt_tokens=100,
        cache_hit_tokens=64,
        cache_miss_tokens=36,
    )
    today = date.today().isoformat()
    fp = tracker._dir / f"{today}.jsonl"
    assert fp.is_file()
    line = fp.read_text(encoding="utf-8").strip().splitlines()[-1]
    entry = json.loads(line)
    assert entry["cache_hit_tokens"] == 64
    assert entry["cache_miss_tokens"] == 36


async def test_legacy_records_without_cache_fields(tracker: UsageTracker):
    """旧格式记录（无缓存字段）聚合时按 0 处理，命中率 0。"""
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    legacy = {
        "ts": f"{yesterday}T10:00:00",
        "provider": "deepseek",
        "model": "deepseek-chat",
        "purpose": "chat",
        "success": True,
        "first_token_ms": 100,
        "total_ms": 1000,
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "total_tokens": 120,
    }
    fp = tracker._dir / f"{yesterday}.jsonl"
    fp.write_text(json.dumps(legacy) + "\n", encoding="utf-8")

    days = await tracker.query_by_day(date_from=yesterday, date_to=yesterday)
    assert len(days) == 1
    s = days[0]["stats"][0]
    assert s["cache_hit_tokens"] == 0
    assert s["cache_miss_tokens"] == 0
    assert s["cache_hit_rate"] == 0.0


async def test_archive_preserves_cache_fields(tracker: UsageTracker):
    """归档流程: JSONL → archive JSON 保留缓存字段，query_by_day 可回读。"""
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    entry = {
        "ts": f"{yesterday}T12:00:00",
        "provider": "openai",
        "model": "gpt-4o",
        "purpose": "agent_loop",
        "success": True,
        "first_token_ms": 200,
        "total_ms": 3000,
        "prompt_tokens": 200,
        "completion_tokens": 100,
        "total_tokens": 300,
        "cache_hit_tokens": 128,
        "cache_miss_tokens": 72,
    }
    fp = tracker._dir / f"{yesterday}.jsonl"
    fp.write_text(json.dumps(entry) + "\n", encoding="utf-8")

    await tracker.archive()

    # 归档文件已生成且含缓存字段
    archive_fp = tracker._archive_dir / f"{yesterday}.json"
    assert archive_fp.is_file()
    archived = json.loads(archive_fp.read_text(encoding="utf-8"))
    stat = archived["stats"][0]
    assert stat["cache_hit_tokens"] == 128
    assert stat["cache_miss_tokens"] == 72
    assert stat["cache_hit_rate"] == 0.64

    # 原始 JSONL 已删除
    assert not fp.exists()

    # query_by_day 回读归档
    days = await tracker.query_by_day(date_from=yesterday, date_to=yesterday)
    s = days[0]["stats"][0]
    assert s["cache_hit_tokens"] == 128
    assert s["cache_hit_rate"] == 0.64


async def test_archive_persists_by_purpose(tracker: UsageTracker):
    """归档 JSON 应包含按 purpose 分桶数据，query_by_purpose 可回读。"""
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    entries = [
        {
            "ts": f"{yesterday}T12:00:00",
            "provider": "openai", "model": "gpt-4o",
            "purpose": "agent_loop", "success": True,
            "first_token_ms": 200, "total_ms": 3000,
            "prompt_tokens": 4000, "completion_tokens": 100, "total_tokens": 4100,
            "cache_hit_tokens": 3000, "cache_miss_tokens": 1000,
        },
        {
            "ts": f"{yesterday}T12:05:00",
            "provider": "openai", "model": "gpt-4o",
            "purpose": "memory", "success": True,
            "first_token_ms": 100, "total_ms": 900,
            "prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050,
            "cache_hit_tokens": 0, "cache_miss_tokens": 1000,
        },
    ]
    fp = tracker._dir / f"{yesterday}.jsonl"
    fp.write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8"
    )

    await tracker.archive()

    # 归档文件含 by_purpose 字段
    archive_fp = tracker._archive_dir / f"{yesterday}.json"
    archived = json.loads(archive_fp.read_text(encoding="utf-8"))
    assert "by_purpose" in archived
    assert archived["by_purpose"]["agent_loop"]["cache_hit_rate"] == 0.75
    assert archived["by_purpose"]["memory"]["cache_hit_tokens"] == 0
    assert archived["by_purpose"]["memory"]["cache_hit_rate"] == 0.0

    # query_by_purpose 可回读归档
    days = await tracker.query_by_purpose(date_from=yesterday, date_to=yesterday)
    assert len(days) == 1
    bp = days[0]["by_purpose"]
    assert bp["agent_loop"]["call_count"] == 1
    assert bp["memory"]["cache_miss_tokens"] == 1000


async def test_query_by_purpose_filters_by_provider(tracker: UsageTracker):
    """query_by_purpose 指定 provider 时仅返回该 provider 的用途分桶。"""
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    entries = [
        {
            "ts": f"{yesterday}T12:00:00",
            "provider": "openai", "model": "gpt-4o",
            "purpose": "agent_loop", "success": True,
            "first_token_ms": 200, "total_ms": 3000,
            "prompt_tokens": 4000, "completion_tokens": 100, "total_tokens": 4100,
            "cache_hit_tokens": 3000, "cache_miss_tokens": 1000,
        },
        {
            "ts": f"{yesterday}T12:05:00",
            "provider": "openai", "model": "gpt-4o",
            "purpose": "memory", "success": True,
            "first_token_ms": 100, "total_ms": 900,
            "prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050,
            "cache_hit_tokens": 0, "cache_miss_tokens": 1000,
        },
        {
            "ts": f"{yesterday}T12:10:00",
            "provider": "anthropic", "model": "claude-3-5-sonnet",
            "purpose": "memory", "success": True,
            "first_token_ms": 150, "total_ms": 1200,
            "prompt_tokens": 2000, "completion_tokens": 80, "total_tokens": 2080,
            "cache_hit_tokens": 1000, "cache_miss_tokens": 1000,
        },
    ]
    fp = tracker._dir / f"{yesterday}.jsonl"
    fp.write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8"
    )

    await tracker.archive()

    # 归档含 provider 细分
    archive_fp = tracker._archive_dir / f"{yesterday}.json"
    archived = json.loads(archive_fp.read_text(encoding="utf-8"))
    bp_archived = archived["by_purpose"]
    assert bp_archived["memory"]["_providers"]["openai"]["cache_hit_tokens"] == 0
    assert bp_archived["memory"]["_providers"]["anthropic"]["cache_hit_tokens"] == 1000

    # 过滤 openai
    days = await tracker.query_by_purpose(date_from=yesterday, date_to=yesterday, provider="openai")
    bp = days[0]["by_purpose"]
    assert set(bp.keys()) == {"agent_loop", "memory"}
    assert bp["memory"]["cache_hit_tokens"] == 0
    assert bp["memory"]["call_count"] == 1

    # 过滤 anthropic：不应出现 agent_loop
    days = await tracker.query_by_purpose(date_from=yesterday, date_to=yesterday, provider="anthropic")
    bp = days[0]["by_purpose"]
    assert set(bp.keys()) == {"memory"}
    assert bp["memory"]["cache_hit_tokens"] == 1000

    # 不指定 provider：返回聚合视图（无 _providers 字段）
    days = await tracker.query_by_purpose(date_from=yesterday, date_to=yesterday)
    bp = days[0]["by_purpose"]
    assert "_providers" not in bp["memory"]
    assert bp["memory"]["call_count"] == 2
