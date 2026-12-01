"""PersonaResolverMixin — 工作区 / 全局人设加载。"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class PersonaResolverMixin:
    """人设解析：工作区专属人设 → 全局默认人设。"""

    def _warn_persona_missing_once(self, key: str, message: str, *args) -> None:
        """人设悬空的告警去重：同一 key（工作区/全局人设 id）只警告一次。

        `_load_workspace_persona` 每次构建上下文都会被调用，若某工作区绑定的
        persona_id 已失效（人设被删），不去重会每一轮都刷一条 WARNING。
        去重后信号仍可见（配置悬空值得注意），但不刷屏。
        """
        warned = getattr(self, "_persona_missing_warned", None)
        if warned is None:
            warned = set()
            self._persona_missing_warned = warned
        if key in warned:
            return
        warned.add(key)
        logger.warning(message, *args)

    async def _load_workspace_persona(self, workspace_id: str) -> str:
        """加载工作区人设：工作区绑定了 persona_id → 用它；否则用全局默认人设。"""
        ws_config = await self._load_workspace_config(workspace_id)
        if ws_config:
            persona_id = ws_config.get("persona_id")
            if persona_id:
                from crescent.storage.persona_storage import get_persona_storage

                try:
                    storage = get_persona_storage()
                    persona = await storage.get_persona(persona_id)
                    if persona:
                        logger.debug(
                            "[Context] 使用工作区专属人设: workspace=%s, persona=%s",
                            workspace_id,
                            persona_id,
                        )
                        return persona.get_body_content()
                    self._warn_persona_missing_once(
                        f"ws:{workspace_id}:{persona_id}",
                        "[Context] 工作区人设不存在: %s，回退全局默认（workspace=%s，同类不再重复告警）",
                        persona_id,
                        workspace_id,
                    )
                except Exception as e:
                    logger.error("[Context] 加载工作区人设失败: %s", e)
        # 回退到全局默认人设
        return await self._load_persona_prompt()

    async def _load_persona_prompt(self) -> str:
        """从人设系统加载 system prompt。"""
        if not self._config_manager:
            return ""
        from crescent.storage.persona_storage import get_persona_storage

        try:
            persona_config = self._config_manager.get_persona_config()
            current_persona_id = persona_config.get("current_persona_id")
            storage = get_persona_storage()

            if current_persona_id:
                return await self._load_persona_by_id(storage, current_persona_id)
            # 没有设置人设，创建默认人设
            return await self._create_and_load_default_persona(storage)
        except Exception as e:
            logger.error("加载人设失败: %s", e)
            return ""

    async def _load_persona_by_id(self, storage, persona_id: str) -> str:
        """按 ID 加载人设，不存在则 fallback 到内置默认人设。"""
        from crescent.storage.persona_storage import DEFAULT_PERSONA_ID

        persona = await storage.get_persona(persona_id)
        if persona:
            return persona.get_body_content()
        self._warn_persona_missing_once(
            f"global:{persona_id}",
            "人设不存在: %s，尝试获取默认人设（同类不再重复告警）",
            persona_id,
        )
        all_personas = await storage.list_personas()
        if all_personas:
            default = next(
                (p for p in all_personas if p.id == DEFAULT_PERSONA_ID),
                next((p for p in all_personas if p.is_default), all_personas[0]),
            )
            self._config_manager.set_current_persona_id(default.id)
            self._config_manager.save()
            return default.get_body_content()
        return ""

    async def _create_and_load_default_persona(self, storage) -> str:
        """创建默认人设并返回其内容。"""
        default_persona = await storage.create_default_persona_if_not_exists()
        if default_persona:
            self._config_manager.set_current_persona_id(default_persona.id)
            self._config_manager.save()
            return default_persona.get_body_content()
        return ""
