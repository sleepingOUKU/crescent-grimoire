"""XMLDialect — 旧版 XML 协议方言（仅解析兜底，不再生成）。

自 P1 起，XML 四标签不再作为任何模型的生成目标格式；本类保留工具调用与
语义段（thinking / summary / result）的解析能力，作为方言兜底链的最后一环
（存量会话历史回放、模型回退输出旧格式时仍可正确识别）。
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence

from crescent.core.tool_dialects.base import ToolDialect

logger = logging.getLogger(__name__)


class XMLDialect(ToolDialect):
    """旧版 XML 标签方言（parse-only 兜底）。"""

    name = "xml"

    # ── 生成侧（仅兜底渲染，正常路径不会使用） ──────────────

    def render_tool_call(self, tool_name: str, tool_params: dict | None) -> str:
        params_str = (
            json.dumps(tool_params, ensure_ascii=False) if tool_params else "{}"
        )
        return "{tc_o}{nm_o}{tool}{nm_c}{pm_o}{params}{pm_c}{tc_c}".format(
            tc_o='<tool_call>', tc_c='</tool_call>', nm_o='<name>', nm_c='</name>',
            pm_o='<params>', pm_c='</params>', tool=tool_name, params=params_str,
        )

    # ── 解析侧 ──────────────────────────────────────────────

    def parse_tool_calls(self, text: str) -> list[dict]:
        """提取响应中的**全部**工具调用（按输出顺序）。

        主正则要求开闭标签完整匹配（兼容闭标签中可能有空格）；一个都没匹配到时
        才退化到「仅开标签 + name」的后备匹配（LLM 偶尔省略闭标签）。
        """
        if not text:
            return []
        calls: list[dict] = []
        for m in re.finditer(
            '<tool_call>' + r"(.*?)<\/\s*tool_call>", text, re.DOTALL
        ):
            one = self._parse_tool_call_content(m.group(1))
            if one:
                calls.append(one)
        if calls:
            return calls
        # 后备：仅要求开标签 + name 标签
        for m in re.finditer(
            '<tool_call>' + r"\s*(" + '<name>' + r".*?" + '</name>'
            + r"(?:.*?" + '</params>' + r")?)",
            text,
            re.DOTALL,
        ):
            one = self._parse_tool_call_content(m.group(1))
            if one:
                calls.append(one)
        if calls:
            logger.debug("xml 兜底: tool_call 闭标签缺失，使用后备匹配（%d 个）", len(calls))
        return calls

    def parse_tool_call(self, text: str) -> dict | None:
        """取首个工具调用（兼容路径）。"""
        calls = self.parse_tool_calls(text)
        return calls[0] if calls else None

    @staticmethod
    def _parse_tool_call_content(content: str) -> dict | None:
        """解析单个 tool_call 块的内容（name + params）。"""
        name_match = re.search('<name>' + r"(.*?)" + '</name>', content, re.DOTALL)
        if not name_match:
            return None
        tool_name = name_match.group(1).strip()
        if not tool_name:
            return None
        tool_params: dict = {}
        params_match = re.search('<params>' + r"(.*?)" + '</params>', content, re.DOTALL)
        if params_match:
            try:
                parsed = json.loads(params_match.group(1).strip())
                if isinstance(parsed, dict):
                    tool_params = parsed
            except (json.JSONDecodeError, TypeError):
                logger.debug("xml 兜底: params JSON 解析失败")
        return {"tool_name": tool_name, "tool_params": tool_params}

    # ── 语义段（P2 兜底：解析旧版标签；渲染仅供历史回放） ──────

    def render_summary(
        self,
        content: str,
        persist: bool = False,
        pin_replace: int | Sequence[int] | None = None,
    ) -> str:
        attrs = ""
        if persist:
            attrs += ' persist="true"'
        attrs += self.pin_replace_attr(pin_replace)
        return '<summary' + attrs + '>' + content + '</summary>'

    def render_result(self, content: str, finish: bool | None = None) -> str:
        """渲染最终回复段（旧版 XML 标签无 finish 属性，参数仅为契约一致而接受）。"""
        return '<result>' + content + '</result>'

    def parse_result(self, text: str) -> dict | None:
        """提取最终回复段。

        旧版 XML 标签没有 finish 属性 → 恒返回 ``finish=None``（未标注）。这正是
        `task_agent._finalize_task` 回退旧行为所依赖的形态：存量历史与 xml 兜底
        输出不会被误认成「模型显式声明收尾」。
        """
        if not text:
            return None
        m = re.search('<result>' + r"(.*?)" + '</result>', text, re.DOTALL)
        if not m:
            # 后备：result 闭标签缺失（LLM 偶尔省略或流式截断丢失）
            m = re.search('<result>' + r"(.*)", text, re.DOTALL)
            if m:
                logger.debug("xml 兜底: result 闭标签缺失，使用后备正则")
        if not m:
            return None
        return {"text": m.group(1).strip(), "finish": None}

    def parse_summary(self, text: str) -> dict | None:
        if not text:
            return None
        m = re.search('<summary' + r"([^>]*)>(.*?)" + '</summary>', text, re.DOTALL)
        if not m:
            return None
        attrs = self.parse_attrs(m.group(1))
        persist = str(attrs.get("persist", "")).lower() == "true"
        pin_replace = self.parse_pin_replace(attrs.get("pin_replace", ""))
        return {"text": m.group(2).strip(), "persist": persist, "pin_replace": pin_replace}

    # ── 指令渲染（兜底方言不用于生成指令，给出旧格式占位） ────

    def tool_call_block(self) -> str:
        return "{tc_o}{nm_o}工具名称{nm_c}{pm_o}JSON 参数{pm_c}{tc_c}".format(
            tc_o='<tool_call>', nm_o='<name>', nm_c='</name>',
            pm_o='<params>', pm_c='</params>', tc_c='</tool_call>',
        )

    def tool_tag_desc(self) -> str:
        return '<tool_call>' + " 工具调用标签"

    def params_rule(self) -> str:
        return (
            '<params>' + " 与 " + '</params>'
            + " 之间必须是合法的 JSON 对象（参数内容）。"
        )

    def summary_ref(self) -> str:
        return '<summary>' + " 总结标签"

    def result_ref(self) -> str:
        return '<result>' + " 最终回复标签"

    def summary_example(self, hint: str) -> str:
        return '<summary>' + hint + '</summary>'

    def result_example(self, hint: str, finish: bool | None = None) -> str:
        """格式示范中的最终回复示例（旧版 XML 标签无 finish 属性）。"""
        return '<result>' + hint + '</result>'

    def summary_attr_rule(self) -> str:
        return (
            '<summary>' + ' 可选属性: '
            'pin_replace="N" 或 pin_replace="3,5"（把上下文尾部「关键结论」池中这几个'
            "编号的条目合并成一条，内容写到最小编号位、其余编号删除，0 最旧；"
            "池满时优先用它合并，不要直接追加）。"
        )

    def optional_note(self) -> str:
        return '<summary>' + " 为可选标签，仅在需要时输出。"
