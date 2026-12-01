"""Text analysis tool — calculate, date diff, regex match.

All text tools are sync (pure computation, no I/O).
"""

from __future__ import annotations

import ast
import logging
import math
import operator
import re
from datetime import datetime

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.models.tool import ToolCallResult, ToolMeta

logger = logging.getLogger(__name__)

# ── 安全数学运算 ──────────────────────────────────────────────────

_SAFE_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}

_SAFE_FUNCTIONS = {
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "sum": sum,
    "int": int,
    "float": float,
    "sqrt": math.sqrt,
    "log": math.log,
    "log10": math.log10,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "pi": math.pi,
    "e": math.e,
    "ceil": math.ceil,
    "floor": math.floor,
}


def _safe_eval(expr: str) -> float | int:
    """安全地计算数学表达式（不使用 eval）。"""

    def _eval_node(node: ast.AST) -> float | int:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)):
                return node.value
            raise ValueError(f"Unsupported constant type: {type(node.value)}")
        elif isinstance(node, ast.BinOp):
            op_type = type(node.op)
            if op_type not in _SAFE_OPERATORS:
                raise ValueError(f"Unsupported operator: {op_type.__name__}")
            left = _eval_node(node.left)
            right = _eval_node(node.right)
            # 防止超大幂运算
            if op_type == ast.Pow and abs(right) > 1000:
                raise ValueError("Exponent too large (max 1000)")
            return _SAFE_OPERATORS[op_type](left, right)
        elif isinstance(node, ast.UnaryOp):
            op_type = type(node.op)
            if op_type not in _SAFE_OPERATORS:
                raise ValueError(f"Unsupported unary operator: {op_type.__name__}")
            return _SAFE_OPERATORS[op_type](_eval_node(node.operand))
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _SAFE_FUNCTIONS:
                func = _SAFE_FUNCTIONS[node.func.id]
                args = [_eval_node(arg) for arg in node.args]
                return func(*args)
            raise ValueError(f"Unsupported function: {ast.dump(node.func)}")
        elif isinstance(node, ast.Name):
            if node.id in _SAFE_FUNCTIONS:
                val = _SAFE_FUNCTIONS[node.id]
                if isinstance(val, (int, float)):
                    return val
            raise ValueError(f"Unknown variable: {node.id}")
        else:
            raise ValueError(f"Unsupported expression node: {type(node).__name__}")

    tree = ast.parse(expr, mode="eval")
    return _eval_node(tree.body)


# ═══════════════════════════════════════════════════════════════════
# TextAnalyzerTool
# ═══════════════════════════════════════════════════════════════════


class TextAnalyzerTool(BaseTool):
    """文本分析与计算工具 — 数学计算、日期差、正则匹配。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="text_analyzer",
            capability_tags=["data"],
            description="文本分析与计算：数学表达式求值、日期差计算、正则匹配。",
            category="data",
            keywords=[
                "calculate",
                "regex",
                "date",
                "计算",
                "正则",
                "日期",
            ],
            param_schema={
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "description": "分析模式",
                        "enum": ["calculate", "date_diff", "regex_match"],
                    },
                    "expression": {
                        "type": "string",
                        "description": "数学表达式（calculate 模式）",
                    },
                    "text": {
                        "type": "string",
                        "description": "待分析文本（regex_match 模式）",
                    },
                    "pattern": {
                        "type": "string",
                        "description": "正则表达式（regex_match 模式）",
                    },
                    "date_a": {
                        "type": "string",
                        "description": "日期 A，格式 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS（date_diff 模式）",  # noqa: E501
                    },
                    "date_b": {
                        "type": "string",
                        "description": "日期 B（默认为当前时间）",
                    },
                },
                "required": ["mode"],
            },
            is_core=False,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        mode = params.get("mode", "")
        handlers = {
            "calculate": self._calculate,
            "date_diff": self._date_diff,
            "regex_match": self._regex_match,
        }
        handler = handlers.get(mode)
        if handler is None:
            return ToolCallResult(
                success=False,
                error=f"Unknown mode '{mode}'. Supported: {list(handlers.keys())}",
            )
        try:
            return handler(params)
        except Exception as e:
            logger.debug("TextAnalyzer %s failed: %s", mode, e)
            return ToolCallResult(success=False, error=f"{mode} failed: {e}")

    @staticmethod
    def _calculate(params: dict) -> ToolCallResult:
        expr = params.get("expression", "")
        if not expr.strip():
            return ToolCallResult(success=False, error="expression is required for calculate mode")
        result = _safe_eval(expr.strip())
        # 格式化输出
        if isinstance(result, float) and result == int(result):
            result = int(result)
        return ToolCallResult(success=True, result=f"{expr.strip()} = {result}")

    @staticmethod
    def _date_diff(params: dict) -> ToolCallResult:
        date_a_str = params.get("date_a", "")
        if not date_a_str:
            return ToolCallResult(success=False, error="date_a is required for date_diff mode")

        formats = ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"]

        def _parse(s: str) -> datetime:
            for fmt in formats:
                try:
                    return datetime.strptime(s.strip(), fmt)
                except ValueError:
                    continue
            raise ValueError(f"Cannot parse date: {s}")

        date_a = _parse(date_a_str)

        date_b_str = params.get("date_b", "")
        date_b = _parse(date_b_str) if date_b_str else datetime.now()

        diff = date_b - date_a
        total_seconds = int(diff.total_seconds())
        abs_seconds = abs(total_seconds)
        direction = "ago" if total_seconds > 0 else "from now" if total_seconds < 0 else "same time"

        days = abs_seconds // 86400
        hours = (abs_seconds % 86400) // 3600
        minutes = (abs_seconds % 3600) // 60

        result = (
            f"Date Difference:\n"
            f"  Date A: {date_a}\n"
            f"  Date B: {date_b}\n"
            f"  Direction: {direction}\n"
            f"  Days: {days}\n"
            f"  Hours: {hours}\n"
            f"  Minutes: {minutes}\n"
            f"  Total seconds: {abs(total_seconds)}"
        )
        return ToolCallResult(success=True, result=result)

    @staticmethod
    def _regex_match(params: dict) -> ToolCallResult:
        text = params.get("text", "")
        pattern = params.get("pattern", "")
        if not pattern:
            return ToolCallResult(success=False, error="pattern is required for regex_match mode")

        try:
            compiled = re.compile(pattern)
        except re.error as e:
            return ToolCallResult(success=False, error=f"Invalid regex: {e}")

        matches = compiled.findall(text)
        if not matches:
            return ToolCallResult(success=True, result=f"No matches for pattern '{pattern}'")

        lines = [f"Found {len(matches)} match(es) for '{pattern}':"]
        for i, m in enumerate(matches[:20], 1):
            if isinstance(m, tuple):
                lines.append(f"  {i}. groups: {m}")
            else:
                display = m[:100] + "..." if len(m) > 100 else m
                lines.append(f"  {i}. {display}")
        if len(matches) > 20:
            lines.append(f"  ... ({len(matches) - 20} more)")
        return ToolCallResult(success=True, result="\n".join(lines))
