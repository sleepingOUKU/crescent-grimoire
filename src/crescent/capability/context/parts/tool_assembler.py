"""ToolAssemblerMixin — 稳定层 / 动态层工具解析。"""

from __future__ import annotations

import logging

from crescent.capability.tool.permission_guard import get_denied_tool_names
from crescent.models.context import StableContext
from crescent.models.task import Task

logger = logging.getLogger(__name__)


class ToolAssemblerMixin:
    """工具集装配：稳定层（core + skill required）+ 文本方言动态层（滑动窗口）。

    native 方言不下发动态层（改为全量固定，见 _resolve_tool_defs 注释）。
    """

    async def _resolve_stable_tools(
        self,
        task: Task,
        system_prompt: str,
        skill_bindings: list[str] | None,
        tool_bindings: list[str] | None,
        skip_skill_matching: bool = False,
    ) -> tuple[str, list[dict], list[str], str]:
        """技能匹配 + 稳定层工具解析（仅 core + skill required）。

        新设计（渐进式披露）:
        - user_command 类型 Skill: 仅将名称列表注入 system prompt，LLM 通过 skill 工具按需激活
        - scheduled/event 类型 Skill: 保留原有自动匹配 + 全量注入路径

        Args:
            skip_skill_matching: 跳过 Skill 匹配（子 Agent 轻量路径，
                避免短 goal 文本误匹配技能）。

        Returns:
            (skill_guidance, tool_schemas, stable_tool_names, tool_instruction)
            tool_instruction: 固定工具文档文本，由调用方拼接到 system prompt
        """
        # ── 技能匹配 ──
        skill_guidance = ""
        matched_skill = None

        if self._skill_manager and not skip_skill_matching:
            try:
                # 优先匹配 scheduled/event 类型 Skill（保留原有自动激活路径）
                if hasattr(self._skill_manager, "_matcher"):
                    matched_skill, confidence = self._skill_manager._matcher.find(task.description)
                    if (
                        matched_skill
                        and skill_bindings
                        and matched_skill.name not in skill_bindings
                    ):
                        matched_skill = None
                        confidence = 0.0

                if matched_skill and confidence > 0:
                    # 支持 scheduled/event 触发: 全量注入（原有自动激活路径）
                    if set(matched_skill.trigger_types) & {
                        "scheduled",
                        "event",
                    }:
                        content = self._skill_manager.get_skill_content(matched_skill.name)
                        if content:
                            skill_guidance = content
                        logger.debug(
                            "[Context] Skill 自动激活: name=%s, type=%s, confidence=%.2f",
                            matched_skill.name,
                            matched_skill.trigger_types,
                            confidence,
                        )
                    else:
                        # user_command 类型: 仅生成简短提示，引导 LLM 使用 skill 工具
                        skill_guidance = (
                            f"[提示] 技能 '{matched_skill.name}' 可能与此任务相关。"
                            f"请使用 skill 工具激活它以获取详细指令。"
                        )
                        logger.debug(
                            "[Context] Skill 按需激活提示: name=%s, confidence=%.2f",
                            matched_skill.name,
                            confidence,
                        )
            except Exception as e:
                logger.debug("Skill matching failed: %s", e)

        # ── 稳定层工具: core + skill required ──
        tool_schemas: list[dict] = []
        stable_tool_names: list[str] = []
        tool_instruction = ""

        if self._tool_manager:
            try:
                # 电脑能力权限级别门控：与工作区黑名单取并集，稳定层直接剔除，
                # 并随 StableContext.blocked_tool_names 传递到动态层。
                level_denied = self._get_level_denied_names(task)
                merged_bindings = list(set(tool_bindings or []) | level_denied)
                stable_tools = self._collect_stable_tools(matched_skill, merged_bindings)
                if stable_tools:
                    stable_tool_names = [t.name for t in stable_tools]
                    # 渠道门控：剔除不支持当前渠道的工具（ToolMeta.supported_channels）
                    unavailable = self._tool_manager.get_channel_unsupported_names(
                        task.metadata.get("source") or ""
                    )
                    stable_tool_names = [n for n in stable_tool_names if n not in unavailable]
                    tool_schemas = self._tool_manager.get_schemas(stable_tool_names)
                    tool_instruction = (
                        self._tool_manager.format_tools_for_prompt(stable_tool_names) or ""
                    )
                    logger.debug(
                        "[Context] 稳定层工具: count=%d, tools=%s",
                        len(stable_tool_names),
                        stable_tool_names,
                    )
            except Exception as e:
                logger.debug("Stable tool resolution failed: %s", e)

        return skill_guidance, tool_schemas, stable_tool_names, tool_instruction

    def _get_level_denied_names(self, task: Task) -> set[str]:
        """任务电脑能力权限级别下不允许使用的工具名集合。

        级别快照于任务创建时写入 metadata；配置缺失/未知级别时不限制，
        执行层（ToolManager.execute）另有同规则兜底。
        """
        # getattr 兼容未注入 config_manager 的 Mixin 使用方（如测试 stub）
        config_manager = getattr(self, "_config_manager", None)
        if not self._tool_manager or config_manager is None:
            return set()
        level = (task.metadata or {}).get("permission_level") or ""
        if not level:
            return set()
        try:
            ca_cfg = config_manager.get_computer_access_config()
        except Exception as e:
            logger.debug("读取 computer_access 配置失败，跳过级别门控: %s", e)
            return set()
        return get_denied_tool_names(self._tool_manager.get_registry(), ca_cfg, level)

    def _collect_stable_tools(
        self,
        skill,
        tool_bindings: list[str] | None,
    ) -> list:
        """收集稳定层工具：core 工具 + Skill 声明的 required_tools。

        工具绑定约束: tool_bindings 为黑名单，None/空=不限制；
        列表内工具在此工作区不可用，稳定层全部剔除。
        """
        blocked = set(tool_bindings or [])
        seen: set[str] = set()
        result: list = []

        # core 工具（黑名单内的除外）
        for tool in self._tool_manager.get_core_tools():
            if tool.name not in seen and tool.name not in blocked:
                seen.add(tool.name)
                result.append(tool)

        # Skill required 工具（黑名单内的除外）
        for tool in self._tool_manager.get_skill_tools(skill):
            if tool.name not in seen and tool.name not in blocked:
                seen.add(tool.name)
                result.append(tool)

        return result

    # ── 动态工具组装 ──

    def _resolve_dynamic_tools_instruction(
        self,
        task: Task,
        stable_ctx: StableContext,
    ) -> str:
        """每轮循环动态组装工具指令。

        策略：滑动窗口（最近 N 轮用过的工具） + 最新上下文关键词匹配新工具。
        """
        if not self._tool_manager:
            return ""
        all_dynamic_names = self._resolve_dynamic_tool_names(task, stable_ctx)
        if not all_dynamic_names:
            return ""
        return self._tool_manager.format_dynamic_tools_for_prompt(all_dynamic_names)

    def _resolve_dynamic_tool_names(
        self,
        task: Task,
        stable_ctx: StableContext,
    ) -> list[str]:
        """解析动态层当前可见工具名列表（文本方言专用）。

        仅供尾部易变块（_resolve_dynamic_tools_instruction）使用。native 方言已
        改为一次性下发全量可见工具（context_manager._resolve_tool_defs），不再做
        渐进式披露 —— 动态层增减会让 API tools 段每轮断裂，而文本方言下它注入在
        消息尾部，不破坏前缀缓存。
        """
        if not self._tool_manager:
            return []

        from crescent.capability.context.context_manager import DYNAMIC_TOOL_MAX_COUNT

        stable_names = set(stable_ctx.stable_tool_names)
        context_text = self._get_dynamic_tool_context(task)

        # 滑动窗口：提取近期使用过的工具名称
        recent_names = self._get_recent_tool_names(task)

        # 排除已在稳定层或滑动窗口中的工具、不支持当前渠道的工具，以及工作区黑名单工具
        channel_unavailable = self._tool_manager.get_channel_unsupported_names(
            task.metadata.get("source") or ""
        )
        blocked = set(getattr(stable_ctx, "blocked_tool_names", None) or [])
        exclude = stable_names | recent_names | channel_unavailable | blocked
        new_tools = self._tool_manager.get_intent_tools(
            context_text,
            exclude,
            max_count=DYNAMIC_TOOL_MAX_COUNT,
        )

        # 合并滑动窗口工具和新匹配工具（黑名单工具同样剔除，避免绕过工作区限制）
        all_dynamic_names = list(recent_names) + [t.name for t in new_tools]
        # 滑动窗口也可能带出渠道不支持的工具（LLM 幻觉调用后残留），同样门控
        all_dynamic_names = [
            n for n in all_dynamic_names
            if n not in channel_unavailable and n not in blocked
        ]
        if not all_dynamic_names:
            return []

        logger.debug(
            "[Context] 动态层工具: recent=%d, new=%d, total=%d",
            len(recent_names),
            len(new_tools),
            len(all_dynamic_names),
        )
        return all_dynamic_names

    def _get_dynamic_tool_context(self, task: Task) -> str:
        """获取动态工具匹配的上下文文本。

        Loop 1: 用户消息 (task.description)
        Loop N+: 上一轮工具名称 + 结果摘要
        """
        if not task.agent_loops:
            return task.description

        last_loop = task.agent_loops[-1]
        if not last_loop.execute:
            return task.description

        tool_name = last_loop.execute.get("tool_name", "")
        tool_result = last_loop.execute.get("tool_result", "")
        if tool_name:
            result_preview = tool_result[:500] if tool_result else ""
            return f"{tool_name} {result_preview}"
        return task.description

    def _get_recent_tool_names(self, task: Task) -> set[str]:
        """提取滑动窗口内使用过的工具名称。

        窗口大小复用 full_detail_loops 配置，与上下文可见范围对齐。
        """
        loops = task.agent_loops
        if not loops:
            return set()

        window_size = self._config.full_detail_loops
        recent_loops = loops[-window_size:]

        names: set[str] = set()
        for loop in recent_loops:
            if loop.execute:
                tool_name = loop.execute.get("tool_name", "")
                if tool_name:
                    names.add(tool_name)
        return names
