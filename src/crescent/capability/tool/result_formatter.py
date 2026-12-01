"""Tool result formatter — 统一的工具执行结果格式化。

提供将工具调用信息（名称、参数、结果）格式化为 LLM 可读文本的工具函数。
支持参数截断、结果截断，确保传递给 LLM 的上下文简洁明了。
"""

from __future__ import annotations

import json
from typing import Any

from crescent.models.tool import ToolCallResult

# ═══════════════════════════════════════════════════════════════════
# Configuration
# ═══════════════════════════════════════════════════════════════════

MAX_PARAM_CHARS = 1000  # 参数展示最大字符数（仅影响渲染副本，不影响持久化）
MAX_RESULT_CHARS = 35000  # 结果展示最大字符数（工具自身已控制输出量，这里仅作安全上限）
MAX_ERROR_CHARS = 1000  # 错误信息最大字符数
# 截断时保留的尾部字符数：工具的行范围/续读指引等元信息通常在结果末尾，不能丢
TRUNCATE_TAIL_CHARS = 800


def truncate_text(text: str, max_chars: int) -> str:
    """截断文本到指定长度，保留头尾并在中间标注省略量。

    尾部保留很重要：工具（如 file_read）的行范围、剩余行数、续读指引等
    元信息通常附在结果末尾，仅保留 "[已截断]" 会让 LLM 无法得知如何继续读取。
    """
    if not text or len(text) <= max_chars:
        return text
    total = len(text)
    if max_chars <= TRUNCATE_TAIL_CHARS + 200:
        # 预算太小，退化为仅头部截断（附总量信息）
        return text[:max_chars] + f"... [已截断：仅显示前 {max_chars} 字符，共 {total} 字符]"
    head_chars = max_chars - TRUNCATE_TAIL_CHARS
    omitted = total - head_chars - TRUNCATE_TAIL_CHARS
    return (
        text[:head_chars]
        + f"\n... [中间已省略 {omitted} 字符（原文共 {total} 字符），保留尾部如下] ...\n"
        + text[-TRUNCATE_TAIL_CHARS:]
    )


def format_params(params: dict | None, max_chars: int = MAX_PARAM_CHARS) -> str:
    """格式化参数字典为 JSON 字符串，支持截断。

    Args:
        params: 参数字典
        max_chars: 最大字符数

    Returns:
        格式化后的参数字符串，超长时自动截断
    """
    if not params:
        return "{}"
    try:
        params_str = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return "{参数序列化失败}"

    return truncate_text(params_str, max_chars)


# 写类工具的“大块负载参数”：内容已落盘，真相源是磁盘文件，
# 展示时用摘要替代盲截头部，避免丢失语义（如 file_write 的 content）
_PAYLOAD_PARAMS: dict[str, tuple[str, ...]] = {
    "file_write": ("content",),
    "file_edit": ("old_str", "new_str"),
}
# 负载参数摘要化前保留的预览长度（短内容直接展示，不摘要）
_PAYLOAD_PREVIEW_CHARS = 80


def format_params_smart(
    tool_name: str, params: dict | None, max_chars: int = MAX_PARAM_CHARS
) -> str:
    """格式化参数（工具语义感知）：写类工具的大块负载参数以摘要替代盲截。

    普通工具行为同 format_params；写类工具的 content/old_str/new_str 等
    超长负载替换为“<N 字符，以磁盘文件为准>”，保留 path 等关键参数。
    """
    display = dict(params or {})
    for key in _PAYLOAD_PARAMS.get(tool_name, ()):
        value = display.get(key)
        if isinstance(value, str) and len(value) > _PAYLOAD_PREVIEW_CHARS:
            display[key] = f"<{len(value)} 字符，已写入文件，以磁盘内容为准>"
    return format_params(display, max_chars)


def summarize_call_line(tool_name: str, params: dict | None, call_info: str) -> str:
    """将调用信息的首行 [工具调用] 替换为参数摘要版，其余内容不动。

    持久化保留全量参数，面向 LLM 组装上下文时才做摘要化：写类工具的负载参数
    变为摘要（内容可从磁盘重读），非写类工具维持原有参数截断策略。
    """
    if not call_info or not call_info.startswith("[工具调用]"):
        return call_info
    head, sep, rest = call_info.partition("\n")
    summary_params = format_params_smart(tool_name, params)
    new_head = f"[工具调用] {tool_name}({summary_params})"
    return new_head + sep + rest if sep else new_head


def format_tool_call_for_llm(
    tool_name: str,
    params: dict | None,
    result: ToolCallResult,
    max_param_chars: int = MAX_PARAM_CHARS,
    max_result_chars: int = MAX_RESULT_CHARS,
    max_error_chars: int = MAX_ERROR_CHARS,
) -> str:
    """将工具调用信息格式化为 LLM 可读的结构化文本。

    统一格式：
    ```
    [工具调用] {tool_name}({params})
    [执行成功] {result}
    ```
    或
    ```
    [工具调用] {tool_name}({params})
    [执行失败] {error}
    ```

    Args:
        tool_name: 工具名称
        params: 参数字典
        result: 工具执行结果
        max_param_chars: 参数最大字符数
        max_result_chars: 结果最大字符数
        max_error_chars: 错误信息最大字符数

    Returns:
        格式化的工具调用文本
    """
    lines: list[str] = []

    # 工具调用行
    params_str = format_params(params, max_param_chars)
    lines.append(f"[工具调用] {tool_name}({params_str})")

    # 结果行（包含成功/失败状态）
    if result.success:
        result_text = result.result or "工具执行成功（无返回内容）"
        result_text = truncate_text(result_text, max_result_chars)
        lines.append(f"[执行成功] {result_text}")
    else:
        error_text = result.error or "工具执行失败（未知错误）"
        error_text = truncate_text(error_text, max_error_chars)
        lines.append(f"[执行失败] {error_text}")

    return "\n".join(lines)


def format_tool_result_only(
    result: ToolCallResult,
    max_result_chars: int = MAX_RESULT_CHARS,
    max_error_chars: int = MAX_ERROR_CHARS,
) -> str:
    """仅格式化工具执行结果（不含调用信息）。

    用于在已有工具调用记录的场景下，单独提取结果部分。

    Args:
        result: 工具执行结果
        max_result_chars: 结果最大字符数
        max_error_chars: 错误信息最大字符数

    Returns:
        格式化的结果文本，格式为 "[执行成功] xxx" 或 "[执行失败] xxx"
    """
    if result.success:
        result_text = result.result or "工具执行成功（无返回内容）"
        result_text = truncate_text(result_text, max_result_chars)
        return f"[执行成功] {result_text}"
    else:
        error_text = result.error or "工具执行失败（未知错误）"
        error_text = truncate_text(error_text, max_error_chars)
        return f"[执行失败] {error_text}"


def build_llm_feedback(
    tool_name: str,
    params: dict | None,
    result: ToolCallResult,
    max_param_chars: int = MAX_PARAM_CHARS,
    max_result_chars: int = MAX_RESULT_CHARS,
    max_error_chars: int = MAX_ERROR_CHARS,
) -> dict[str, Any]:
    """构建完整的 LLM 反馈数据结构。

    返回包含原始数据和格式化文本的字典，方便不同场景使用。

    Args:
        tool_name: 工具名称
        params: 参数字典
        result: 工具执行结果
        max_param_chars: 参数最大字符数
        max_result_chars: 结果最大字符数
        max_error_chars: 错误信息最大字符数

    Returns:
        包含以下字段的字典：
        - success: 是否成功
        - result: 结果文本（截断后）
        - error: 错误文本（截断后）
        - llm_feedback: 完整格式化的反馈文本（含工具调用+结果）
        - full_call_info: 完整的工具调用+结果信息（含参数）
    """
    # 确保结果始终有明确描述（使用全量文本，保证持久化/回溯信息完整）
    result_text = result.result or ""
    error_text = result.error or ""
    if result.success and not result_text:
        result_text = "工具执行成功（无返回内容）"
    if not result.success and not error_text:
        error_text = "工具执行失败（未知错误）"

    # 展示副本才做截断：full_call_info / llm_feedback 仅用于即时展示与日志，
    # 面向后续轮次的截取在上下文组装环节按预算执行（避免信息在源头永久丢失）
    shown_result = truncate_text(result_text, max_result_chars)
    shown_error = truncate_text(error_text, max_error_chars)

    # 构造面向 LLM 的反馈（展示副本）
    if result.success:
        llm_feedback = f"[执行成功] {shown_result}"
    else:
        llm_feedback = f"[执行失败] {shown_error}"

    return {
        "success": result.success,
        "result": result_text,
        "error": error_text,
        # 命令类工具的退出码（其他工具为 None）：随执行槽位进入 agent_loops，
        # 供循环守卫/回溯查看（非零退出不代表 success=False）
        "exit_code": result.exit_code,
        # 停止信号码（StopSignalCode 封闭枚举 / None）：随执行槽位进入 agent_loops，
        # 循环守卫的"停止信号"快速路径只读该字段，不扫描结果文本
        "stop_signal": result.stop_signal,
        "llm_feedback": llm_feedback,
        "full_call_info": format_tool_call_for_llm(
            tool_name, params, result, max_param_chars, max_result_chars, max_error_chars
        ),
        # 不截断的完整版：供持久化/回溯使用，面向 LLM 的截取在上下文组装环节执行；
        # 仍保留 200KB 硬上限防止病态参数（如巨型内联内容）击穿磁盘存储
        "full_call_info_full": format_tool_call_for_llm(
            tool_name, params, result,
            max_param_chars=200_000, max_result_chars=200_000, max_error_chars=10_000,
        ),
    }


def validate_and_enhance_result(
    tool_name: str,
    result: ToolCallResult,
    action_description: str = "",
) -> ToolCallResult:
    """验证并增强工具执行结果，确保 LLM 能清晰理解。

    这个函数可以在工具内部使用，用于在返回前检查结果的质量，
    并根据需要添加额外的说明信息。

    Args:
        tool_name: 工具名称
        result: 原始执行结果
        action_description: 操作的描述（如"创建任务"、"读取文件"等）

    Returns:
        增强后的 ToolCallResult
    """
    if result.success:
        # 成功时，确保结果不为空且包含明确的完成标识
        if not result.result:
            result.result = f"{tool_name} 执行成功"
        elif action_description and not any(
            keyword in result.result.lower() for keyword in ["成功", "完成", "success", "completed"]
        ):
            # 如果结果中没有明确表示成功的词汇，添加操作描述
            result.result = f"{action_description}完成: {result.result}"
    else:
        # 失败时，确保错误信息不为空且具体
        if not result.error:
            result.error = f"{tool_name} 执行失败（未知错误）"
        elif len(result.error) < 10:
            # 错误信息太短，可能不够具体
            result.error = f"{tool_name} 执行失败: {result.error}"

    return result
