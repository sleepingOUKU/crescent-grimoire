"""Tool manager — registration, filtering, and execution."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import replace as _dc_replace
from pathlib import Path
from typing import Any

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.capability.tool.builtins import (
    ArchiveManagerTool,
    CommandExecutorTool,
    CustomerInputTool,
    DataProcessorTool,
    DataQueryTool,
    DesktopNotificationTool,
    FileDeleteTool,
    FileEditTool,
    FileGrepTool,
    FileListTool,
    FileMoveTool,
    FileReadTool,
    FileRestoreTool,
    FileWriteTool,
    HttpRequestTool,
    KnowledgeCollectionTool,
    KnowledgeIngestTool,
    KnowledgeSearchTool,
    MCPCallTool,
    MCPServersTool,
    MCPToolsTool,
    MemoryManagerTool,
    MemorySearchTool,
    NetworkToolsTool,
    PlatformManagerTool,
    ProcessManagerTool,
    ReadBlobTool,
    RecallTaskDetailTool,
    RssReaderTool,
    ScheduleManagerTool,
    SendFileTool,
    SkillReadTool,
    SkillRunTool,
    SkillTool,
    SystemInfoTool,
    TextAnalyzerTool,
    WeatherQueryTool,
    WebFetchTool,
    WebSearchTool,
)
from crescent.capability.tool.builtins.danger_guard import check_danger, format_block_error
from crescent.capability.tool.permission_guard import is_tool_allowed
from crescent.capability.tool.tool_filter import ToolFilter
from crescent.capability.tool.tool_registry import ToolRegistry
from crescent.core import observability_log
from crescent.core.event_bus import EventBus, EventType
from crescent.models.skill import SkillMeta
from crescent.models.tool import ToolCallResult
from crescent.utils.request_context import get_call_context, get_trace_id

logger = logging.getLogger(__name__)

# 工具调用系统日志摘要的截断长度（全量入参/结果落 tool_call.log，不受此影响）
_SUMMARY_PARAMS_CHARS = 300
_SUMMARY_RESULT_CHARS = 500

# 排除 blob 化的工具：结果已自带"按需读取"机制，再 blob 会出现递归 blob + 预览截断
_BLOB_EXEMPT_TOOLS = frozenset(
    {
        "file_read",  # 文件已在磁盘，可直接通过 start_line/end_line 重读
        "read_blob",  # 本身就是从 blob 拉内容，再 blob 它本身毫无意义
        "skill_read",  # 技能文档读取，文件路径已知
    }
)


def _log_tool_summary(
    tool_name: str,
    task_id: str,
    session_id: str,
    params: dict[str, Any],
    result: ToolCallResult,
    elapsed_ms: int,
) -> None:
    """工具调用摘要进系统日志（INFO，内容按 truncate_middle 截断）。

    全量入参/结果落 ``tool_call.log``；这里只留一行可读摘要，带 ``task``/``loop``
    便于与 LLM 日志按同一组键对齐（docs/审查与方案/记忆类型定义与生命周期改造方案.md）。
    """
    ctx = get_call_context()
    logger.info(
        "[Tool] ← %s task=%s session=%s loop=%s ok=%s %dms params=%s result=%s%s",
        tool_name,
        task_id or "-",
        session_id or "-",
        ctx.loop,
        result.success,
        elapsed_ms,
        observability_log.truncate_middle(str(params), _SUMMARY_PARAMS_CHARS),
        observability_log.truncate_middle(result.result or "", _SUMMARY_RESULT_CHARS),
        f" error={result.error}" if result.error else "",
    )


class ToolManager:
    """工具管理器 — 组合注册表 + 过滤器，提供执行入口。"""

    def __init__(
        self,
        tool_registry: ToolRegistry,
        tool_filter: ToolFilter,
        event_bus: EventBus,
        data_dir: str | None = None,
        allowed_dirs: list[str] | None = None,
        storage_manager: Any | None = None,
        image_storage: Any | None = None,
        extras: dict[str, Any] | None = None,
    ) -> None:
        self._registry = tool_registry
        self._filter = tool_filter
        self._event_bus = event_bus

        # 构建共享上下文（替代原 BuiltinToolHandlers）
        from crescent.core.paths import resolve_dir

        # 未显式传入时走数据根目录（跟随 CRESCENT_DATA_DIR），不依赖 cwd
        resolved_data_dir = resolve_dir(data_dir).resolve()
        resolved_allowed = (
            [Path(d).resolve() for d in allowed_dirs] if allowed_dirs else [Path.cwd().resolve()]
        )
        # 始终包含 data_dir
        if resolved_data_dir not in resolved_allowed:
            resolved_allowed.insert(0, resolved_data_dir)
        self._ctx = ToolContext(
            data_dir=resolved_data_dir,
            allowed_dirs=resolved_allowed,
            storage_manager=storage_manager,
            image_storage=image_storage,
            extras=extras or {},
        )

    async def execute(
        self,
        tool_name: str,
        params: dict[str, Any],
        task_id: str,
        task_metadata: dict[str, Any] | None = None,
        session_id: str = "",
    ) -> ToolCallResult:
        """执行工具（带钩子调度 + 审批检查 + Blob 化）。

        门控链依次为：权限级别兜底 → 危险指令拦截 → 用户审批，任一环节拒绝
        即直接返回失败结果；全部通过后执行工具并 Blob 化超长结果。

        Args:
            task_metadata: 任务元数据（含 source 渠道信息），注入工具上下文
                供渠道敏感工具（如 customer_input）做门控判断。
            session_id: 任务所属会话 ID（供交互式工具定位前端展示）。
        """
        tool = self._registry.get(tool_name)
        if tool is None:
            logger.warning("[ToolManager] 工具不存在: %s", tool_name)
            return ToolCallResult(
                success=False, error=f"Tool '{tool_name}' not found", execution_time_ms=0
            )

        meta_task = task_metadata or {}
        permission_level = str(meta_task.get("permission_level") or "full")
        config_mgr = self._ctx.extras.get("config_manager")

        ca_cfg, rejection = self._gate_permission_level(
            tool, tool_name, permission_level, config_mgr
        )
        if rejection is not None:
            return rejection

        danger_confirm, rejection = self._check_danger_rules(tool_name, params, ca_cfg)
        if rejection is not None:
            return rejection

        rejection = await self._await_approval(
            tool, tool_name, params, task_id, permission_level, config_mgr, ca_cfg, danger_confirm
        )
        if rejection is not None:
            return rejection

        return await self._run_tool(
            tool, tool_name, params, task_id, meta_task, session_id, permission_level
        )

    def _gate_permission_level(
        self,
        tool: BaseTool,
        tool_name: str,
        permission_level: str,
        config_mgr: Any,
    ) -> tuple[dict[str, Any], ToolCallResult | None]:
        """权限级别门控兜底：工具不在级别允许集 → 拒绝（防幻觉绕过）。

        Returns:
            (电脑能力配置, 拒绝结果)。通过门控时拒绝结果为 None。
        """
        ca_cfg: dict[str, Any] = {}
        if config_mgr is None:
            return ca_cfg, None
        try:
            ca_cfg = config_mgr.get_computer_access_config()
            level_cfg = (ca_cfg.get("levels") or {}).get(permission_level)
            if level_cfg is not None and not is_tool_allowed(tool.meta, level_cfg):
                logger.warning(
                    "[ToolManager] 工具 %s 在权限级别 %s 下不可用，拒绝执行",
                    tool_name,
                    permission_level,
                )
                return ca_cfg, ToolCallResult(
                    success=False,
                    error=(
                        f"工具 '{tool_name}' 在当前电脑能力权限级别"
                        f"（{permission_level}）下不可用。"
                        f"请改用当前级别允许的工具完成任务。"
                    ),
                    execution_time_ms=0,
                )
        except Exception as e:
            logger.warning("[ToolManager] 权限级别门控检查失败（放行）: %s", e)
        return ca_cfg, None

    def _check_danger_rules(
        self, tool_name: str, params: dict[str, Any], ca_cfg: dict[str, Any]
    ) -> tuple[bool, ToolCallResult | None]:
        """危险指令拦截（danger_rules 按工具分组；block 拒绝 / confirm 转审批）。

        Returns:
            (是否需强制审批, 拒绝结果)。block 命中时拒绝结果非 None。
        """
        if not ca_cfg:
            return False, None
        verdict = check_danger(tool_name, params, ca_cfg.get("danger_rules") or {})
        if verdict is None:
            return False, None
        action, rule = verdict
        if action == "block":
            logger.warning(
                "[ToolManager] 危险指令拦截: tool=%s, pattern=%s",
                tool_name,
                rule.get("pattern"),
            )
            return False, ToolCallResult(
                success=False,
                error=format_block_error(tool_name, rule),
                execution_time_ms=0,
            )
        # confirm → 下方强制走一次审批（不受永久豁免影响）
        logger.info(
            "[ToolManager] 危险规则命中转审批: tool=%s, pattern=%s",
            tool_name,
            rule.get("pattern"),
        )
        return True, None

    async def _await_approval(
        self,
        tool: BaseTool,
        tool_name: str,
        params: dict[str, Any],
        task_id: str,
        permission_level: str,
        config_mgr: Any,
        ca_cfg: dict[str, Any],
        danger_confirm: bool,
    ) -> ToolCallResult | None:
        """审批检查：requires_confirmation 工具 / danger confirm 命中需用户确认。

        未触发审批或审批通过返回 None；审批被拒/超时返回失败结果。
        """
        if not (tool.requires_confirmation or danger_confirm):
            return None
        # 配置为 auto_approve_all 时跳过审批；但 approve 级别下不豁免（强制审批）
        auto_approve = (
            config_mgr.get("approval.auto_approve_all", False) if config_mgr else False
        )
        if permission_level == "approve":
            auto_approve = False
        if auto_approve:
            return None

        # 只读命令跳过逐次审批（ls / cat / git log 等让用户逐条点确认不可用）
        readonly_skip = self._should_skip_readonly_approval(
            tool_name, params, permission_level, danger_confirm, ca_cfg
        )

        approval_mgr = self._ctx.extras.get("approval_manager")
        # danger confirm 命中与 approve 级别均触发强制审批，忽略永久豁免清单；
        # 其余情况仅未永久豁免的工具走审批
        if approval_mgr is None or readonly_skip:
            return None
        if not (
            danger_confirm
            or permission_level == "approve"
            or not approval_mgr.is_permanently_approved(tool_name)
        ):
            return None

        logger.info("[ToolManager] 工具 %s 需要审批，暂停等待用户确认", tool_name)
        # 先创建审批请求拿到 request_id，再发布事件（修复 bug 1.12：
        # 此前事件 payload 无 request_id，前端弹窗无法直接操作审批）
        request_id = approval_mgr.create_request(tool_name, params, task_id)
        await self._event_bus.publish(
            EventType.APPROVAL_NEEDED,
            {
                "request_id": request_id,
                "tool_name": tool_name,
                "tool_params": params,
                "task_id": task_id,
            },
        )
        # 等待用户操作（带超时）
        approved, message = await approval_mgr.wait(request_id)
        if not approved:
            logger.info("[ToolManager] 工具 %s 审批未通过: %s", tool_name, message)
            await self._event_bus.publish(
                EventType.APPROVAL_RESOLVED,
                {
                    "request_id": request_id,
                    "tool_name": tool_name,
                    "task_id": task_id,
                    "approved": False,
                    "reason": message,
                },
            )
            return ToolCallResult(
                success=False,
                error=f"工具 {tool_name} 需要用户审批，但{message}",
                execution_time_ms=0,
            )
        logger.info("[ToolManager] 工具 %s 审批通过: %s", tool_name, message)
        await self._event_bus.publish(
            EventType.APPROVAL_RESOLVED,
            {
                "request_id": request_id,
                "tool_name": tool_name,
                "task_id": task_id,
                "approved": True,
            },
        )
        return None

    @staticmethod
    def _should_skip_readonly_approval(
        tool_name: str,
        params: dict[str, Any],
        permission_level: str,
        danger_confirm: bool,
        ca_cfg: dict[str, Any],
    ) -> bool:
        """只读命令是否跳过逐次审批（ls / cat / git log 等让用户逐条点确认不可用）。

        分类器从严（任何不确定都归写操作）；danger confirm 与 approve 级别
        不豁免。默认开启，可用 computer_access.readonly_skip_approval 关闭。
        """
        if (
            danger_confirm
            or permission_level == "approve"
            or tool_name != "command_executor"
            or not bool((ca_cfg or {}).get("readonly_skip_approval", True))
        ):
            return False
        from crescent.capability.tool.builtins.command_policy import is_read_only_command

        skip = is_read_only_command(str(params.get("command", "")))
        if skip:
            logger.debug(
                "[ToolManager] 只读命令跳过审批: %s",
                str(params.get("command", ""))[:120],
            )
        return skip

    async def _run_tool(
        self,
        tool: BaseTool,
        tool_name: str,
        params: dict[str, Any],
        task_id: str,
        meta_task: dict[str, Any],
        session_id: str,
        permission_level: str,
    ) -> ToolCallResult:
        """执行工具本体：上下文副本 → 调用 → 计时/兜底文案 → Blob 化。"""
        start = time.monotonic()
        await self._event_bus.publish(
            EventType.TOOL_EXECUTE_START, {"tool": tool_name, "task_id": task_id, "params": params}
        )
        try:
            # 注入 task_id 到每次调用的上下文副本（避免共享 ctx 的并发竞态）
            ws_id = str(meta_task.get("workspace_id") or self._ctx.extras.get("workspace_id"))
            ctx_overrides: dict[str, Any] = {
                "extras": {
                    **self._ctx.extras,
                    "task_id": task_id,
                    "task_metadata": meta_task,
                    "task_session_id": session_id,
                    "workspace_id": ws_id,
                    "permission_level": permission_level,
                    # 元工具（mcp_call）需要按目标工具名重新走一遍执行链
                    "tool_manager": self,
                },
            }
            # local 级别：路径沙盒收缩到工作区目录，相对路径解析到工作区根
            if permission_level == "local":
                from crescent.core.paths import workspace_dir

                ws_root = workspace_dir(ws_id, base=self._ctx.data_dir).resolve()
                ctx_overrides["allowed_dirs"] = [ws_root]
                ctx_overrides["workspace_root"] = ws_root
            else:
                # full/approve 级别：路径不限制（清空全局默认 allowed_dirs）
                ctx_overrides["allowed_dirs"] = []
            call_ctx = _dc_replace(self._ctx, **ctx_overrides)
            # BaseTool.execute 可以是 sync 或 async，自动检测
            if inspect.iscoroutinefunction(tool.execute):
                result = await tool.execute(params, call_ctx)
            else:
                # 同步工具可能长时间阻塞（command_executor 的 subprocess 最长
                # 60s），必须挪到线程池执行，否则会冻结整个事件循环
                # （Web/SSE/心跳全部停摆）。ctx 已按调用复制，工具实例无状态。
                result = await asyncio.to_thread(tool.execute, params, call_ctx)

            elapsed = int((time.monotonic() - start) * 1000)
            result.execution_time_ms = elapsed
            # 确保成功时 result 不为空
            if result.success and not result.result:
                result.result = "工具执行成功（无返回内容）"
            # 确保失败时 error 不为空
            if not result.success and not result.error:
                result.error = "工具执行失败（未知错误）"

            # ── Blob 化：结果超过阈值时存储为 blob ──
            result = await self._maybe_blobify(result, tool_name, ws_id)

            tc_result = result
            # 摘要进系统日志（INFO，内容按 truncate_middle 截断；不受 observability
            # 开关影响——关掉详情日志后仍要能看出本轮调了什么、结果多大）
            _log_tool_summary(tool_name, task_id, session_id, params, tc_result, elapsed)
            if observability_log.tool_call_enabled():
                observability_log.log_tool_call(
                    trace_id=get_trace_id() or "",
                    tool_name=tool_name,
                    task_id=task_id,
                    session_id=session_id,
                    params=params,
                    result=tc_result.result or "",
                    success=tc_result.success,
                    execution_time_ms=elapsed,
                    loop_index=get_call_context().loop_index,
                    error=tc_result.error,
                )
        except Exception as e:
            elapsed = int((time.monotonic() - start) * 1000)
            logger.error(
                "[ToolManager] 执行失败: tool=%s, error=%s, 耗时=%dms", tool_name, e, elapsed
            )
            tc_result = ToolCallResult(success=False, error=str(e), execution_time_ms=elapsed)
            _log_tool_summary(tool_name, task_id, session_id, params, tc_result, elapsed)
            if observability_log.tool_call_enabled():
                observability_log.log_tool_call(
                    trace_id=get_trace_id() or "",
                    tool_name=tool_name,
                    task_id=task_id,
                    session_id=session_id,
                    params=params,
                    result="",
                    success=False,
                    execution_time_ms=elapsed,
                    loop_index=get_call_context().loop_index,
                    error=str(e),
                )

        await self._event_bus.publish(
            EventType.TOOL_EXECUTE_END,
            {"tool": tool_name, "task_id": task_id, "success": tc_result.success},
        )
        return tc_result

    async def _maybe_blobify(
        self, result: ToolCallResult, tool_name: str, workspace_id: str
    ) -> ToolCallResult:
        """Blob 化处理：工具结果超过阈值时存储为 blob，返回预览 + ref_id。

        blob 存在工作区级目录，因此只需 workspace_id（不再依赖 task_id）。
        设计文档: docs/设计文档/存储层设计.md §4.1
        """
        from crescent.models.context import CompressionConfig

        # 仅对成功的结果进行 blob 化
        if not result.success or not result.result:
            return result

        # 排除已自带"按需读取"机制的工具，避免递归 blob：
        # - file_read: 文件已在磁盘，可直接通过 start_line/end_line 重读
        # - read_blob: 本身就是从 blob 中取内容，再 blob 它本身没意义
        if tool_name in _BLOB_EXEMPT_TOOLS:
            return result

        # 获取配置
        config: CompressionConfig = (
            self._ctx.extras.get("compression_config") or CompressionConfig()
        )
        threshold = config.blob_threshold
        preview_chars = config.blob_preview_chars

        # 未超过阈值，直接返回
        if len(result.result) <= threshold:
            return result

        # 获取 blob_store
        blob_store = self._ctx.extras.get("blob_store")
        if blob_store is None:
            # 没有 blob_store，回退到截断
            logger.debug("[ToolManager] BlobStore 不可用，回退截断: tool=%s", tool_name)
            return result

        if not workspace_id:
            return result

        try:
            # 原始长度必须在覆盖 result.result 之前取；否则日志/提示里的
            # 「共 N 字符」会变成预览文本的长度（曾误报为 294 等）。
            original_len = len(result.result)
            # 保存完整内容到 blob（工作区级：后续任务仍可 read_blob 回读）
            blob_id = await blob_store.save(
                workspace_id=workspace_id,
                content=result.result,
                tool_name=tool_name,
            )
            # 生成预览 + ref_id
            if tool_name == "command_executor" and original_len > preview_chars:
                # 命令输出的关键信息（报错、汇总）在尾部，预览保留头+尾
                head = int(preview_chars * 0.6)
                preview = (
                    result.result[:head]
                    + "\n... [中略] ...\n"
                    + result.result[-(preview_chars - head) :]
                )
            else:
                preview = result.result[:preview_chars]
            result.result = (
                f"{preview}...\n"
                f"[内容已存储为 blob，共 {original_len} 字符，"
                f'使用 read_blob(ref_id="{blob_id}") 查看完整内容]'
            )
            # 在 raw_output 中保存 blob_id 供后续引用
            result.raw_output = blob_id
            logger.debug(
                "[ToolManager] Blob 化: tool=%s, blob_id=%s, original_len=%d",
                tool_name,
                blob_id,
                original_len,
            )
        except Exception as e:
            logger.warning("[ToolManager] Blob 化失败: tool=%s, error=%s", tool_name, e)

        return result

    def get_registry(self) -> ToolRegistry:
        """公开：返回工具注册表（只读视图，供依赖校验/枚举工具名）。"""
        return self._registry

    def register_tool(self, tool: BaseTool) -> None:
        """公开：注册单个工具（供动态工具热更新使用）。"""
        self._registry.register(tool)

    def unregister_tool(self, name: str) -> None:
        """公开：注销单个工具。"""
        self._registry.unregister(name)

    def unregister_tools_by_prefix(self, prefix: str) -> int:
        """公开：按前缀批量注销动态工具，返回移除数量。"""
        return self._registry.unregister_by_prefix(prefix)

    def unregister_tools_by_source(self, source: str) -> int:
        """公开：按来源批量注销动态工具（MCP 适配器热更新的正确判据）。"""
        return self._registry.unregister_by_source(source)

    def set_extra(self, key: str, value: Any) -> None:
        """公开：向工具运行时上下文注入扩展组件。

        供晚于 ToolManager 创建、但早于任务执行的组件后置注入（如 mcp_client）。
        """
        self._ctx.extras[key] = value

    def get_schemas(self, tool_names: list[str]) -> list[dict]:
        """获取 function calling 参数 Schema。"""
        tools = self._registry.get_by_names(tool_names)
        schemas: list[dict] = []
        for t in tools:
            schema: dict = {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.param_schema
                    if t.param_schema
                    else {"type": "object", "properties": {}},
                },
            }
            schemas.append(schema)
        return schemas

    def format_tools_for_prompt(self, tool_names: list[str]) -> str:
        """将工具 schema 格式化为 system prompt 可嵌入的文本描述。

        仅输出工具列表（名称、说明、参数详情），不包含调用格式协议。
        调用格式协议由 ContextManager._build_messages 统一拼接到对话末尾。

        Args:
            tool_names: 需要格式化的工具名称列表。

        Returns:
            格式化后的文本，可直接追加到 system prompt。空列表时返回空字符串。
        """
        tools = self._registry.get_by_names(tool_names)
        if not tools:
            return ""

        lines: list[str] = []
        lines.append("## 可用工具\n")

        for tool in tools:
            lines.append(f"### {tool.name}")
            lines.append(f"说明: {tool.description}")

            # 格式化参数
            params = (tool.param_schema or {}).get("properties", {})
            required = (tool.param_schema or {}).get("required", [])
            if params:
                lines.append("参数:")
                for param_name, param_info in params.items():
                    req_mark = "（必填）" if param_name in required else "（可选）"
                    param_type = param_info.get("type", "any")
                    param_desc = param_info.get("description", "")
                    default = param_info.get("default", "")
                    default_str = f"，默认: {default}" if default != "" else ""
                    lines.append(
                        f"  - {param_name} ({param_type}){req_mark}: {param_desc}{default_str}"
                    )

            lines.append("")

        return "\n".join(lines)

    def format_dynamic_tools_for_prompt(self, tool_names: list[str]) -> str:
        """动态层工具列表格式化（不含调用协议）。

        与 format_tools_for_prompt 的区别：仅输出工具名称和参数说明，
        不附加调用格式（协议已随稳定层工具烘焙进 system_prompt）。
        """
        tools = self._registry.get_by_names(tool_names)
        if not tools:
            return ""

        lines: list[str] = ["## 补充可用工具（根据当前上下文动态匹配）\n"]
        for tool in tools:
            lines.append(f"### {tool.name}")
            lines.append(f"说明: {tool.description}")
            params = (tool.param_schema or {}).get("properties", {})
            required = (tool.param_schema or {}).get("required", [])
            if params:
                lines.append("参数:")
                for param_name, param_info in params.items():
                    req_mark = "（必填）" if param_name in required else "（可选）"
                    param_type = param_info.get("type", "any")
                    param_desc = param_info.get("description", "")
                    lines.append(f"  - {param_name} ({param_type}){req_mark}: {param_desc}")
            lines.append("")

        return "\n".join(lines)

    def get_intent_tools(
        self,
        context: str,
        exclude_names: set[str],
        max_count: int = 3,
    ) -> list[BaseTool]:
        """基于上下文关键词匹配工具（排除已在稳定层/滑动窗口中的工具）。"""
        return self._filter.get_intent_tools(context, exclude_names, max_count)

    def get_visible_tool_names(self, exclude_names: set[str] | None = None) -> list[str]:
        """全量可见工具名（已启用 + 平台支持，减去门控集合），按名称排序。"""
        return self._filter.get_visible_tool_names(exclude_names)

    def get_channel_unsupported_names(self, channel: str) -> set[str]:
        """不支持指定渠道的工具名集合（供上下文组装层渠道门控）。

        依据 ToolMeta.supported_channels：["all"] 全渠道可用，
        否则须显式包含当前渠道。channel 为空（来源未知）时仅 ["all"] 可用。
        """
        names: set[str] = set()
        for tool in self._registry.get_all():
            channels = tool.meta.supported_channels
            if "all" not in channels and channel not in channels:
                names.add(tool.name)
        return names

    def get_core_tools(self) -> list[BaseTool]:
        return self._filter._get_core_tools()

    def get_skill_tools(self, skill: SkillMeta | None) -> list[BaseTool]:
        """获取 Skill 声明的 required_tools。"""
        if skill is None:
            return []
        return self._filter._get_skill_tools(skill)

    def filter_tools(self, skill: SkillMeta | None, intent: str) -> list[BaseTool]:
        """委托给 ToolFilter（保留向后兼容）。"""
        return self._filter.filter(skill, intent)

    def register_builtin_tools(self) -> None:
        """实例化所有内置工具类并注册。

        工具列表:
          文件操作 (9): FileReadTool, FileWriteTool, FileEditTool,
                        FileListTool, FileDeleteTool, FileGrepTool,
                        FileMoveTool, FileRestoreTool, ArchiveManagerTool
          系统操作 (5): CommandExecutorTool, SystemInfoTool,
                        ProcessManagerTool, NetworkToolsTool,
                        DesktopNotificationTool
          数据处理 (3): DataQueryTool, DataProcessorTool, TextAnalyzerTool
          网络/Web (5): HttpRequestTool, WebFetchTool, WebSearchTool,
                        WeatherQueryTool, RssReaderTool
          定时 (1): ScheduleManagerTool
          平台管理 (3): PlatformManagerTool, MemorySearchTool, MemoryManagerTool
          知识库 (3): KnowledgeSearchTool, KnowledgeIngestTool,
                      KnowledgeCollectionTool
          回溯/Blob (2): RecallTaskDetailTool, ReadBlobTool
          交互工具 (1): CustomerInputTool
          多媒体 (1): SendFileTool
          Skill 系统 (3): SkillTool, SkillReadTool, SkillRunTool
          MCP 元工具 (3): MCPServersTool, MCPToolsTool, MCPCallTool
        """
        tools: list[BaseTool] = [
            # 文件操作
            FileReadTool(),
            FileWriteTool(),
            FileEditTool(),
            FileListTool(),
            FileDeleteTool(),
            FileGrepTool(),
            FileMoveTool(),
            FileRestoreTool(),
            ArchiveManagerTool(),
            # 系统操作
            CommandExecutorTool(),
            SystemInfoTool(),
            ProcessManagerTool(),
            NetworkToolsTool(),
            DesktopNotificationTool(),
            # 数据处理
            DataQueryTool(),
            DataProcessorTool(),
            TextAnalyzerTool(),
            # 网络/Web
            HttpRequestTool(),
            WebFetchTool(),
            WebSearchTool(),
            WeatherQueryTool(),
            RssReaderTool(),
            # 定时
            ScheduleManagerTool(),
            # 平台管理
            PlatformManagerTool(),
            # 记忆：读（memory_search）与增删改（memory_manager）分离
            MemorySearchTool(),
            MemoryManagerTool(),
            # 知识库（构造注入 manager 单实例，支持动态库清单 meta）
            KnowledgeSearchTool(self._ctx.extras.get("knowledge_manager")),
            KnowledgeIngestTool(self._ctx.extras.get("knowledge_manager")),
            KnowledgeCollectionTool(self._ctx.extras.get("knowledge_manager")),
            # 回溯/Blob
            RecallTaskDetailTool(),
            ReadBlobTool(),
            # 交互
            CustomerInputTool(),
            # 多媒体
            SendFileTool(),
            # Skill 系统（SkillTool 通过 ctx.extras["skill_manager"] 获取技能管理器）
            SkillTool(),
            SkillReadTool(),
            SkillRunTool(),
            # MCP 元工具（MCP 能力对 LLM 的唯一出口；通过 ctx.extras["mcp_client"] 取客户端）
            MCPServersTool(),
            MCPToolsTool(),
            MCPCallTool(),
        ]
        for tool in tools:
            self._registry.register(tool)
        logger.info("Registered %d builtin tools", len(tools))
