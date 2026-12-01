"""斜杠指令 API 路由。

GET /api/slash-commands — 返回所有可用斜杠指令列表（供前端补全使用）
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends

from crescent.web.dependencies import AppDependencies, get_deps

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/slash-commands", tags=["slash-commands"])


@router.get("", summary="获取可用斜杠指令列表")
async def list_slash_commands(
    channel: str | None = None,
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """返回所有已启用的斜杠指令名称和描述，供前端输入框补全使用。

    Args:
        channel: 按来源渠道过滤（如 web/qq/wechat）；缺省返回全部已启用指令。
    """
    try:
        registry = deps.get("slash_registry")
        if registry is None:
            return []
        commands = registry.list_enabled(channel=channel)
        return [
            {
                "name": c.name,
                "description": c.description,
                "channels": c.channels,
            }
            for c in commands
        ]
    except Exception as e:
        logger.warning("获取斜杠指令列表失败: %s", e)
        return []
