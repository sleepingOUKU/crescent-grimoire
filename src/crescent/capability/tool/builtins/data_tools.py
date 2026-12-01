"""Data query and processing tools — query platform data + JSON/CSV processing."""

from __future__ import annotations

import csv
import io
import json
import logging

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.models.constants import OWNER_USER_ID
from crescent.models.tool import ToolCallResult, ToolMeta

logger = logging.getLogger(__name__)


class DataQueryTool(BaseTool):
    """查询平台内部数据（会话、任务、存储统计）。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="data_query",
            capability_tags=["data"],
            description="查询平台内部数据：会话历史、任务列表、存储统计。",
            category="data",
            keywords=["data", "query", "session", "task", "数据", "查询", "会话"],
            param_schema={
                "type": "object",
                "properties": {
                    "query_type": {
                        "type": "string",
                        "description": "查询类型",
                        "enum": ["sessions", "tasks", "stats"],
                    },
                    "user_id": {"type": "string", "description": "用户 ID", "default": "default"},
                    "limit": {"type": "integer", "description": "返回条目数上限", "default": 10},
                },
                "required": ["query_type"],
            },
            is_core=False,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        """async — 委托 StorageManager 的异步 I/O 操作。"""
        if ctx.storage_manager is None:
            logger.error("StorageManager not available for data query")
            return ToolCallResult(success=False, error="Storage manager not available")

        query_type = params["query_type"]
        user_id = params.get("user_id", OWNER_USER_ID)
        limit = params.get("limit", 10)

        try:
            if query_type == "sessions":
                return await self._query_sessions(ctx, user_id, limit)
            elif query_type == "tasks":
                return await self._query_tasks(ctx, user_id, limit)
            elif query_type == "stats":
                return await self._query_stats(ctx)
            else:
                return ToolCallResult(
                    success=False,
                    error=f"Unknown query_type '{query_type}'. Supported: sessions, tasks, stats",
                )
        except Exception as e:
            logger.error("DataQuery failed: %s", e)
            return ToolCallResult(success=False, error=str(e))

    async def _query_sessions(self, ctx: ToolContext, user_id: str, limit: int) -> ToolCallResult:
        sessions = await ctx.storage_manager.list_sessions(user_id)
        if not sessions:
            return ToolCallResult(success=True, result=f"No sessions for user '{user_id}'")
        lines = [f"Sessions for user '{user_id}' ({len(sessions)}):"]
        for s in sessions[:limit]:
            sid = s.get("session_id", "?")
            created = s.get("created_at", "?")
            summary = s.get("summary", "(no summary)")[:60]
            lines.append(f"  {sid}: created={created}, summary={summary}")
        return ToolCallResult(success=True, result="\n".join(lines))

    async def _query_tasks(self, ctx: ToolContext, user_id: str, limit: int) -> ToolCallResult:
        tasks = await ctx.storage_manager.list_tasks(user_id)
        if not tasks:
            return ToolCallResult(success=True, result=f"No tasks for user '{user_id}'")
        lines = [f"Tasks for user '{user_id}' ({len(tasks)}):"]
        for t in tasks[:limit]:
            lines.append(
                f"  {t.task_id}: status={t.status.value}, "
                f"desc={t.description[:50]}, tokens={t.total_tokens}"
            )
        return ToolCallResult(success=True, result="\n".join(lines))

    async def _query_stats(self, ctx: ToolContext) -> ToolCallResult:
        stats = await ctx.storage_manager.get_storage_stats()
        lines = ["Storage Statistics:"]
        for k, v in stats.items():
            if "bytes" in k:
                lines.append(f"  {k}: {ctx.format_size(v)}")
            else:
                lines.append(f"  {k}: {v}")
        return ToolCallResult(success=True, result="\n".join(lines))


# ═══════════════════════════════════════════════════════════════════
# DataProcessorTool
# ═══════════════════════════════════════════════════════════════════


class DataProcessorTool(BaseTool):
    """JSON/CSV 数据处理 — 解析、查询、统计、格式转换。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="data_processor",
            capability_tags=["data"],
            description="处理 JSON/CSV 数据：解析、JSONPath 查询、CSV 统计、格式转换。",
            category="data",
            keywords=[
                "json",
                "csv",
                "data",
                "parse",
                "query",
                "transform",
                "数据",
                "解析",
                "转换",
                "统计",
                "表格",
            ],
            param_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作类型",
                        "enum": [
                            "json_parse",
                            "json_query",
                            "json_pretty",
                            "csv_read",
                            "csv_stats",
                            "json_to_csv",
                            "csv_to_json",
                        ],
                    },
                    "data": {
                        "type": "string",
                        "description": "数据内容（JSON 或 CSV 字符串）",
                    },
                    "query": {
                        "type": "string",
                        "description": "JSONPath 查询表达式（json_query 模式），如 'store.books[*].title'",  # noqa: E501
                    },
                    "limit": {
                        "type": "integer",
                        "description": "返回条目数上限",
                        "default": 50,
                    },
                },
                "required": ["action", "data"],
            },
            is_core=False,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        action = params.get("action", "")
        data = params.get("data", "")
        if not data:
            return ToolCallResult(success=False, error="data is required")

        handlers = {
            "json_parse": self._json_parse,
            "json_query": self._json_query,
            "json_pretty": self._json_pretty,
            "csv_read": self._csv_read,
            "csv_stats": self._csv_stats,
            "json_to_csv": self._json_to_csv,
            "csv_to_json": self._csv_to_json,
        }
        handler = handlers.get(action)
        if handler is None:
            return ToolCallResult(
                success=False,
                error=f"Unknown action '{action}'. Supported: {list(handlers.keys())}",
            )
        try:
            return handler(params)
        except Exception as e:
            logger.debug("DataProcessor %s failed: %s", action, e)
            return ToolCallResult(success=False, error=f"{action} failed: {e}")

    @staticmethod
    def _json_parse(params: dict) -> ToolCallResult:
        data = json.loads(params["data"])
        if isinstance(data, list):
            return ToolCallResult(
                success=True,
                result=f"JSON Array: {len(data)} items\n{json.dumps(data[:5], ensure_ascii=False, indent=2)}",  # noqa: E501
            )
        elif isinstance(data, dict):
            keys = list(data.keys())[:20]
            return ToolCallResult(
                success=True,
                result=f"JSON Object: {len(data)} keys\nKeys: {', '.join(keys)}\n{json.dumps(data, ensure_ascii=False, indent=2)[:4000]}",  # noqa: E501
            )
        else:
            return ToolCallResult(
                success=True, result=f"JSON Value: {json.dumps(data, ensure_ascii=False)}"
            )

    @staticmethod
    def _json_query(params: dict) -> ToolCallResult:
        data = json.loads(params["data"])
        query = params.get("query", "")
        if not query:
            return ToolCallResult(success=False, error="query is required for json_query")

        # 简单的点号路径查询（如 "store.books[0].title"）
        result = DataProcessorTool._simple_json_path(data, query)
        return ToolCallResult(
            success=True,
            result=f"Query: {query}\nResult: {json.dumps(result, ensure_ascii=False, indent=2)}",
        )

    @staticmethod
    def _simple_json_path(data: any, path: str) -> any:
        """简单的 JSONPath 实现，支持点号分隔和数组索引。"""
        import re

        parts = re.split(r"\.(?![^\[]*\])", path)
        current = data
        for part in parts:
            if not part:
                continue
            # 数组索引: key[0] 或 key[*]
            match = re.match(r"(\w+)\[(\d+|\*)\]", part)
            if match:
                key, index = match.groups()
                if key:
                    current = current[key] if isinstance(current, dict) else current
                if index == "*":
                    if isinstance(current, list):
                        # 保持列表，后续路径继续遍历
                        return current
                else:
                    idx = int(index)
                    current = (
                        current[idx] if isinstance(current, list) and idx < len(current) else None
                    )
            elif part == "*":
                if isinstance(current, list):
                    return current
            else:
                if isinstance(current, dict):
                    current = current.get(part)
                else:
                    return None
        return current

    @staticmethod
    def _json_pretty(params: dict) -> ToolCallResult:
        data = json.loads(params["data"])
        result = json.dumps(data, ensure_ascii=False, indent=2)
        if len(result) > 8000:
            result = result[:8000] + "\n... (truncated)"
        return ToolCallResult(success=True, result=result)

    @staticmethod
    def _csv_read(params: dict) -> ToolCallResult:
        data = params["data"]
        limit = params.get("limit", 50)
        reader = csv.DictReader(io.StringIO(data))
        rows = list(reader)
        if not rows:
            return ToolCallResult(success=True, result="CSV has no data rows")

        fields = reader.fieldnames or []
        display_rows = rows[:limit]

        lines = [f"CSV: {len(rows)} rows, {len(fields)} columns"]
        lines.append(f"Columns: {', '.join(fields)}")
        lines.append("")

        # 表格显示
        for i, row in enumerate(display_rows):
            values = [f"{k}={v}" for k, v in row.items()]
            lines.append(f"  Row {i + 1}: {' | '.join(values)}")

        if len(rows) > limit:
            lines.append(f"  ... ({len(rows) - limit} more rows)")

        return ToolCallResult(success=True, result="\n".join(lines))

    @staticmethod
    def _csv_stats(params: dict) -> ToolCallResult:
        data = params["data"]
        reader = csv.DictReader(io.StringIO(data))
        rows = list(reader)
        if not rows:
            return ToolCallResult(success=True, result="CSV has no data rows")

        fields = reader.fieldnames or []
        lines = [f"CSV Statistics: {len(rows)} rows, {len(fields)} columns\n"]

        for field in fields:
            values = [row.get(field, "") for row in rows]
            non_empty = [v for v in values if v.strip()]

            lines.append(f"Column: {field}")
            lines.append(f"  Non-empty: {len(non_empty)}/{len(values)}")

            # 尝试数值统计
            numeric_vals = []
            for v in non_empty:
                try:
                    numeric_vals.append(float(v))
                except ValueError:
                    break

            if len(numeric_vals) == len(non_empty) and numeric_vals:
                lines.append("  Type: numeric")
                lines.append(f"  Min: {min(numeric_vals)}")
                lines.append(f"  Max: {max(numeric_vals)}")
                lines.append(f"  Sum: {sum(numeric_vals)}")
                lines.append(f"  Avg: {sum(numeric_vals) / len(numeric_vals):.2f}")
            else:
                unique = len(set(non_empty))
                lines.append("  Type: text")
                lines.append(f"  Unique values: {unique}")
                if unique <= 10:
                    from collections import Counter

                    counts = Counter(non_empty)
                    top = counts.most_common(5)
                    lines.append(f"  Top values: {', '.join(f'{k}({v})' for k, v in top)}")
            lines.append("")

        return ToolCallResult(success=True, result="\n".join(lines))

    @staticmethod
    def _json_to_csv(params: dict) -> ToolCallResult:
        data = json.loads(params["data"])
        if not isinstance(data, list) or not data:
            return ToolCallResult(
                success=False, error="data must be a non-empty JSON array of objects"
            )

        if not isinstance(data[0], dict):
            return ToolCallResult(success=False, error="array items must be objects")

        fields = list(data[0].keys())
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in data:
            writer.writerow({k: str(v) for k, v in row.items() if k in fields})

        result = output.getvalue()
        if len(result) > 8000:
            result = result[:8000] + "\n... (truncated)"
        return ToolCallResult(success=True, result=f"JSON → CSV ({len(data)} rows):\n{result}")

    @staticmethod
    def _csv_to_json(params: dict) -> ToolCallResult:
        data = params["data"]
        reader = csv.DictReader(io.StringIO(data))
        rows = list(reader)
        if not rows:
            return ToolCallResult(success=True, result="[]")

        # 类型推断：将 CSV 字符串值转为合适的 Python 类型
        typed_rows = [{k: DataProcessorTool._infer_type(v) for k, v in row.items()} for row in rows]

        result = json.dumps(typed_rows, ensure_ascii=False, indent=2)
        if len(result) > 8000:
            result = result[:8000] + "\n... (truncated)"
        return ToolCallResult(success=True, result=f"CSV → JSON ({len(rows)} rows):\n{result}")

    @staticmethod
    def _infer_type(value: str) -> str | int | float | bool | None:
        """将 CSV 字符串值推断为合适的 Python 类型。"""
        if not isinstance(value, str):
            return value
        stripped = value.strip()
        # 空值 → None
        if stripped == "":
            return None
        # 布尔值
        if stripped.lower() == "true":
            return True
        if stripped.lower() == "false":
            return False
        # null
        if stripped.lower() in ("null", "none"):
            return None
        # 整数
        try:
            int_val = int(stripped)
            return int_val
        except ValueError:
            pass
        # 浮点数
        try:
            float_val = float(stripped)
            return float_val
        except ValueError:
            pass
        # 原样返回字符串
        return value
