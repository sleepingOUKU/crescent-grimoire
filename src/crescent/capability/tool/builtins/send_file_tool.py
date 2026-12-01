"""send_file 工具 — 把本地文件发送到当前对话来源 IM 渠道。

设计文档: docs/其他文档/IM渠道文件发送设计.md

工具本身渠道无关：
- 目标渠道上下文从 ctx.extras["task_metadata"] 自动注入
  （source / channel_metadata，由 SessionManager 建任务时挂入），
  agent 无需也不应指定 channel/user 参数；
- 渠道能力差异经 ChannelService.file_capabilities 预检、
  ChannelService.send_file 多态分发；
- 失败以结构化错误码 + fallback_hint 回流，agent 自主降级表达。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from crescent.capability.tool.base import BaseTool
from crescent.models.media import (
    FileTarget,
    SendFileErrorCode,
    SendFileResult,
    file_spec_from_path,
)
from crescent.models.tool import ToolCallResult, ToolMeta

if TYPE_CHECKING:
    from crescent.capability.tool.base import ToolContext

logger = logging.getLogger(__name__)


class SendFileTool(BaseTool):
    """发送本地文件到当前 IM 对话（微信任意文件/图片；QQ 能力受限，详见渠道能力）。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="send_file",
            capability_tags=["file"],
            description=(
                "把本地文件发送到当前 IM 对话（微信/QQ）。"
                "仅在用户明确索要文件、或任务天然产出文件（如生成的报表）时使用。"
                "file_path 必须是沙盒目录内的已有文件（工作区、data/audio 等）。"
                "渠道不支持该文件类型时会返回降级建议，此时应把建议转告用户。"
                "Web 会话/定时任务无 IM 目标，调用会返回 NO_CHANNEL_CONTEXT。"
            ),
            category="media",
            keywords=["发送文件", "发文件", "send file", "附件", "发送图片"],
            param_schema={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "要发送的本地文件路径（须在沙盒目录内）",
                    },
                    "caption": {
                        "type": "string",
                        "description": "随文件附带的说明文本（可选）",
                        "default": "",
                    },
                },
                "required": ["file_path"],
            },
            is_core=True,
            # 外发副作用：纳入审批管线
            requires_confirmation=True,
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        file_path = (params.get("file_path") or "").strip()
        caption = (params.get("caption") or "").strip()
        if not file_path:
            return _fail(SendFileErrorCode.VALIDATION_FAILED, "file_path 参数不能为空")

        # 1. 渠道上下文（任务元数据注入；Web/定时任务无 IM 目标）
        task_metadata = ctx.extras.get("task_metadata") or {}
        source = task_metadata.get("source") or ""
        if not source or source == "web" or task_metadata.get("source_type") == "scheduler":
            return _fail(
                SendFileErrorCode.NO_CHANNEL_CONTEXT,
                "当前会话无 IM 渠道来源，无法发送文件",
                "告知用户到 Web 端下载/查看该文件",
            )

        channel_service = ctx.extras.get("channel_service")
        if channel_service is None:
            return _fail(
                SendFileErrorCode.UNSUPPORTED_CHANNEL,
                "渠道服务不可用（未启用任何 IM 渠道）",
                "告知用户到 Web 端下载/查看该文件",
            )

        # 2. 沙盒校验 + FileSpec 构造
        try:
            resolved = ctx.resolve_safe_path(file_path)
        except PermissionError as e:
            return _fail(SendFileErrorCode.VALIDATION_FAILED, str(e))
        try:
            spec = file_spec_from_path(resolved, caption=caption)
        except FileNotFoundError:
            return _fail(
                SendFileErrorCode.VALIDATION_FAILED,
                f"文件不存在: {file_path}",
                "确认文件已生成且路径正确",
            )

        # 3. 渠道能力预检（避免无谓上传）
        caps = channel_service.file_capabilities(source)
        if spec.media_type not in caps.supported_media_types:
            return _fail(
                SendFileErrorCode.UNSUPPORTED_TYPE,
                f"渠道 {source} 不支持发送 {spec.media_type.value} 类型文件"
                + (f"（{caps.note}）" if caps.note else ""),
                caps.note or "可告知用户到 Web 端获取文件",
            )
        if caps.max_bytes and spec.size > caps.max_bytes:
            return _fail(
                SendFileErrorCode.VALIDATION_FAILED,
                f"文件大小 {spec.size} 超过渠道上限 {caps.max_bytes}",
                "压缩/拆分文件，或告知用户到 Web 端获取",
            )

        # 4. 构造目标并委托渠道发送
        channel_metadata = dict(task_metadata.get("channel_metadata") or {})
        target = FileTarget(
            channel_type=source,
            user_id=channel_metadata.get("platform_sender_id", ""),
            account_id=channel_metadata.get("account_id"),
            metadata=channel_metadata,
        )
        result: SendFileResult = await channel_service.send_file(spec, target)
        if result.success:
            logger.info("send_file 成功: channel=%s file=%s", source, spec.filename)
            return ToolCallResult(
                success=True,
                result=f"文件已发送到 {source}: {spec.filename}",
            )
        return _fail(
            result.error_code or SendFileErrorCode.SEND_FAILED,
            result.error,
            result.fallback_hint,
        )


def _fail(code: str, error: str, hint: str = "") -> ToolCallResult:
    """组装带错误码与降级建议的失败结果（供 agent 阅读并降级表达）。"""
    text = f"[{code}] {error}"
    if hint:
        text += f"（建议：{hint}）"
    return ToolCallResult(success=False, error=text)
