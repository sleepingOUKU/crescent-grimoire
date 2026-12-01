"""SlashCommand — 斜杠指令解析与执行。

在 SessionManager.process_input() 的最前端拦截 "/" 开头的消息，
匹配内置或插件注册的指令后直接返回 ProcessResult，短路后续 IntentResolver。

指令通过 channels 字段声明适用渠道（None = 全渠道），解析时按来源渠道过滤，
不适用视同未注册（降级为普通消息）。handler 统一接收 SlashCommandContext，
从中取 session_id / channel_type / user_id。

设计文档: docs/设计文档/IM端斜杠指令设计.md §6.1
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from crescent.models.constants import OWNER_USER_ID
from crescent.models.process import ProcessResult

logger = logging.getLogger(__name__)

# 指令 handler 签名: async (args: list[str], ctx: SlashCommandContext) -> ProcessResult
SlashHandler = Callable[[list[str], "SlashCommandContext"], Awaitable[ProcessResult]]


@dataclass
class SlashCommandContext:
    """指令执行上下文 — handler 的第二参数。

    Attributes:
        session_id: 消息所属会话（斜杠拦截发生在会话准备之后，必非空）
        channel_type: 来源渠道（"web" / "qq" / "wechat" / ...），用于渠道过滤与输出差异
        user_id: 发送者（单人系统下恒为 OWNER_USER_ID，保留字段以备多用户）
    """

    session_id: str
    channel_type: str = "web"
    user_id: str = OWNER_USER_ID


@dataclass
class SlashCommand:
    """单个斜杠指令的定义。

    Attributes:
        name: 指令名称（不含 "/" 前缀，如 "help"）
        description: 简要说明（用于 /help 列表展示）
        handler: 异步处理函数，接收 (args, ctx)，返回 ProcessResult
        enabled: 是否启用（可通过配置禁用）
        channels: 适用渠道列表；None 表示全渠道（设计文档 §6.1）
    """

    name: str
    description: str
    handler: SlashHandler
    enabled: bool = True
    channels: list[str] | None = field(default=None)

    def supports_channel(self, channel_type: str) -> bool:
        """该指令是否适用于指定渠道。"""
        return self.channels is None or channel_type in self.channels


class SlashCommandRegistry:
    """斜杠指令注册表。

    管理所有已注册的斜杠指令，支持按名称查询、列出全部/已启用的指令。
    指令通过 register() 动态注册，插件（目录自动发现）可在启动期调用 register 扩展。
    """

    def __init__(self) -> None:
        self._commands: dict[str, SlashCommand] = {}

    def register(self, command: SlashCommand) -> None:
        """注册一个斜杠指令。同名指令后者覆盖前者。"""
        self._commands[command.name] = command
        logger.debug("注册斜杠指令: /%s (enabled=%s)", command.name, command.enabled)

    def get(self, name: str) -> SlashCommand | None:
        """按名称获取指令（仅返回已启用的）。"""
        cmd = self._commands.get(name)
        if cmd and cmd.enabled:
            return cmd
        return None

    def list_all(self) -> list[SlashCommand]:
        """列出所有已注册的指令（含已禁用的）。"""
        return list(self._commands.values())

    def list_enabled(self, channel: str | None = None) -> list[SlashCommand]:
        """列出所有已启用的指令；指定 channel 时仅返回适用于该渠道的。"""
        return [
            c
            for c in self._commands.values()
            if c.enabled and (channel is None or c.supports_channel(channel))
        ]

    def set_enabled(self, name: str, enabled: bool) -> None:
        """设置指令启用/禁用状态。"""
        cmd = self._commands.get(name)
        if cmd:
            cmd.enabled = enabled
            logger.info("斜杠指令 /%s %s", name, "启用" if enabled else "禁用")


class SlashCommandResolver:
    """斜杠指令解析器。

    在消息处理管线的最前端检查消息是否以 "/" 开头，
    若匹配已注册且适用于来源渠道的指令则调用 handler 并返回 ProcessResult，
    未匹配时返回 None，由 SessionManager 继续走普通消息处理路径。
    """

    def __init__(self, registry: SlashCommandRegistry) -> None:
        self._registry = registry

    async def resolve(self, content: str, ctx: SlashCommandContext) -> ProcessResult | None:
        """解析消息内容中的斜杠指令。

        Args:
            content: 用户消息全文
            ctx: 执行上下文（session_id / channel_type / user_id）

        Returns:
            ProcessResult 若匹配到指令，否则 None（降级为普通消息）
        """
        stripped = content.strip()
        if not stripped.startswith("/"):
            return None

        # 按空格分割：首段为指令名，其余为参数
        parts = stripped.split()
        command_name = parts[0][1:]  # 去掉 "/" 前缀
        args = parts[1:] if len(parts) > 1 else []

        cmd = self._registry.get(command_name)
        if cmd is None or not cmd.supports_channel(ctx.channel_type):
            # 未注册 / 已禁用 / 渠道不适用，均降级为普通消息
            logger.debug("未匹配斜杠指令: /%s，降级为普通消息", command_name)
            return None  # 降级

        logger.info(
            "执行斜杠指令: /%s, args=%s, session=%s, channel=%s",
            command_name,
            args,
            ctx.session_id,
            ctx.channel_type,
        )
        return await cmd.handler(args, ctx)
