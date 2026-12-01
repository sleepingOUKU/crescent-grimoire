"""NativeDialect — 原生 function calling 方言（OpenAI 兼容工具协议）。

定位（《原生工具调用方言（Native ToolDialect）设计大纲》§4.1）：
- 工具调用由 API 的 tools 参数与结构化 tool_calls 承载，文本路径不再渲染/解析工具块；
  `render_tool_call` 返回空串（few-shot 示范由 API 的 tools 声明承担）。
- 语义段中 summary / result 与 delegation 标签同属 content 内哨兵标签体系
  （[[NOTE]]/[[ANSWER]] 与 [[DELEGATE]]），继承 TextDialect 的渲染/解析；
  **thinking 不再由 content 标签承载**，改由 StreamDelta 的 reasoning_content 提供；
  旧版 XML 标签由注册表兜底链（fallback_chain 含 xml）承接。
- 结构化 tool_calls 通过独立的 `normalize_tool_calls` 接口进入，避免把非文本对象
  塞入文本解析接口；文本路径 `parse_tool_calls` 恒返回 []（兜底防御：验证阶段省略，
  文本残片视为模型异常行为直接暴露）。
"""

from __future__ import annotations

import json
import logging
import re

from crescent.core.tool_dialects.text import TextDialect

logger = logging.getLogger(__name__)

# ── delegation 流式标签（内容内语义标签，与 summary/result 同体系）──
DELEGATE_OPEN_PREFIX = "[[DELEGATE"
DELEGATE_CLOSE = "[[/DELEGATE]]"
_DELEGATE_OPEN_RE = re.compile(r"^[ \t]*\[\[DELEGATE[^\]\n]*\]\]", re.MULTILINE)


class NativeDialect(TextDialect):
    """原生 function calling 方言（工具调用走 API tools，不走文本协议）。

    语义段 summary/result 的渲染/解析继承 TextDialect（[[NOTE]]/[[ANSWER]] 哨兵，
    与 [[DELEGATE]] 同体系）；thinking 由 reasoning_content 提供，方言层不渲染/解析；
    工具调用相关方法全部覆写为原生协议形态。
    """

    name = "native"

    # ── 生成侧 ──────────────────────────────────────────────

    def render_tool_call(self, tool_name: str, tool_params: dict | None) -> str:
        """few-shot 示范由 API 的 tools 声明承担，无文本示范。"""
        return ""

    # ── 解析侧 ──────────────────────────────────────────────

    def parse_tool_call(self, text: str) -> dict | None:
        """文本路径不承载工具调用，恒返回 None。"""
        return None

    def parse_tool_calls(self, text: str) -> list[dict]:
        """文本路径不承载工具调用，恒返回 []。

        结构化调用由 `normalize_tool_calls` 独立接口进入（见 §4.1），
        不在文本解析接口中处理非文本对象。
        """
        return []

    def normalize_tool_calls(self, tool_calls: list[dict]) -> list[dict]:
        """把 provider 返回的结构化 tool_calls（OpenAI 格式）规范化为内部表示。

        Args:
            tool_calls: [{id, type, function: {name, arguments}}]，调用方需保证
                已按 index 升序排序。

        Returns:
            [{"tool_call_id", "tool_name", "tool_params", "raw_arguments"}...]
            顺序与输入一致（= index 顺序）。`raw_arguments` 保留原始 JSON 字符串，
            解析后的 dict 仅作为执行输入。
        """
        result: list[dict] = []
        if not tool_calls:
            return result
        for tc in tool_calls:
            fn = tc.get("function") or {}
            tool_name = fn.get("name", "") or ""
            raw_arguments = fn.get("arguments", "") or ""
            tool_params: dict = {}
            if raw_arguments:
                try:
                    parsed = json.loads(raw_arguments)
                    if isinstance(parsed, dict):
                        tool_params = parsed
                except (json.JSONDecodeError, TypeError):
                    logger.warning(
                        "native: arguments JSON 解析失败（回灌 tool error 供模型自纠）: %s",
                        raw_arguments[:200],
                    )
            result.append(
                {
                    "tool_call_id": tc.get("id", "") or "",
                    "tool_name": tool_name,
                    "tool_params": tool_params,
                    "raw_arguments": raw_arguments,
                }
            )
        return result

    # ── delegation 标签解析（验证阶段仅 native 启用） ────────

    def parse_delegations(self, text: str) -> list[dict]:
        """从完整响应中提取 delegation 声明（流式标签的静态解析版）。

        Returns:
            [{"type": str, "payload": dict, "raw": str}...]；
            type 缺省视为 "sub_agent"。payload JSON 非法时保留 raw 并记录告警，
            由提交侧统一校验拒绝。
        """
        if not text:
            return []
        results: list[dict] = []
        for m in _DELEGATE_OPEN_RE.finditer(text):
            header = m.group(0).strip()[2:-2].strip()
            attrs = self.parse_attrs(header)
            d_type = attrs.get("type", "") or "sub_agent"
            body_start = m.end()
            close_idx = text.find(DELEGATE_CLOSE, body_start)
            body = text[body_start:close_idx] if close_idx >= 0 else text[body_start:]
            raw = body.strip()
            payload: dict = {}
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        payload = parsed
                    else:
                        logger.warning(
                            "native: delegation payload 非 JSON 对象: %s", raw[:200]
                        )
                except (json.JSONDecodeError, TypeError):
                    logger.warning(
                        "native: delegation payload JSON 非法: %s", raw[:200]
                    )
            results.append({"type": d_type, "payload": payload, "raw": raw})
        if results:
            logger.debug("native: 解析到 %d 个 delegation 声明", len(results))
        return results

    # ── 指令渲染（大幅缩短：无工具格式示范，仅保留语义约束） ──

    def tool_call_block(self) -> str:
        return "工具通过 API tools 参数提供，直接调用即可（无需输出任何工具标记文本）。"

    def multi_tool_call_block(self) -> str:
        return "多个互不依赖的工具可并行调用，同样通过 API tools 直接声明。"

    def tool_tag_desc(self) -> str:
        return "工具调用（API tools）"

    def params_rule(self) -> str:
        return "工具参数通过 API tools 的 JSON Schema 约定，调用时按 schema 填充即可。"

    # summary/result 的 ref/example/属性规则继承 TextDialect（哨兵体系）

    def render_instruction(self, mode: str) -> str:
        """尾部格式提醒：单份格式表（最终回复 / 调用工具两种形态同表）。

        工具调用由 API tools 承载（协议正确性由 API 保证），因此示范里不出现
        工具调用块——只保留 finish 标注、summary 属性规则与「写操作建议单独
        一轮」约束（原「写类独占一轮」已降级为建议，doc 09）。原「简单直答 /
        需要工具」两分支已合并为一份（2026-09-24 协议统一）。
        """
        note_line = self.summary_example("需长期保留的关键结论（可选）")
        final_line = self.result_example("面向用户的回复", finish=True)
        interim_line = self.result_example("本轮的过程说明（可选）", finish=False)
        common_rules = (
            "规则：\n"
            "1. 工具已通过 API tools 参数提供，直接调用即可；"
            "不要输出任何工具调用的文本标记。\n"
            f"2. {self.summary_ref()} 为可选，仅在需要时输出。\n"
            f"3. {self.finish_rule()}\n"
            f"4. {self.summary_ref()} 定义：需要跨多轮长期保留的关键结论（≤50字），"
            "写入上下文尾部的「关键结论」池（最多 10 条）,"
            "供后续轮次查阅；仅在有值得长期保留的结论时输出，不要记录流水账式进展。\n"
            "   一条只记一件事（不要把人/事/计划混在一条里）；"
            "已在「用户记忆」「工作区记忆」里的事实不必再写进池子。\n"
            f"5. {self.summary_attr_rule()}\n"
            "6. 多个互不依赖的工具可并行调用；只读命令（如 ls / cat / git log / grep）"
            "可与其它只读调用同轮。写操作（file_write / 会改变系统状态的命令 / "
            "发送消息类等）建议单独一轮发出，待结果返回后再决定后续动作。"
            f"{self.max_tools_rule()}\n"
            "7. 收到工具执行结果后，继续处理或输出最终回复。"
        )
        header = (
            "请继续处理上述任务。回复内容使用以下标签,且标签必须是闭合的,需要严格按照下列的标签顺序,不允许标签嵌套：\n\n"
            if mode == "continue"
            else "你的回复必须使用以下标签格式,且标签必须是闭合的,需要严格按照下列的标签顺序,不允许标签嵌套：\n\n"
        )
        return (
            f"{header}"
            "最终回复（本次交付给用户的答复）：\n"
            f"{final_line}\n{note_line}\n\n"
            "调用工具的那一轮（工具通过 API tools 直接调用，正文可给过程说明）：\n"
            f"{interim_line}\n{note_line}\n\n"
            f"{common_rules}"
        )

    def render_spawn_example(self) -> str:
        """delegation 标签示范（与语义标签示范同源渲染）。

        能否仅凭标签定义稳定触发 delegation 是验证阶段观察点之一。
        """
        payload = {
            "agents": [
                {"id": "beijing", "goal": "查询北京天气"},
                {"id": "shanghai", "goal": "查询上海天气"},
            ],
            "max_parallel": 2,
        }
        return (
            "[[DELEGATE type=sub_agent]]\n"
            f"{json.dumps(payload, ensure_ascii=False)}\n"
            "[[/DELEGATE]]"
        )
