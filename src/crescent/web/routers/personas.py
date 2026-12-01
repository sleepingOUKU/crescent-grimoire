"""人设管理接口路由。

提供人设的增删改查、激活和AI生成功能。

GET    /api/personas           — 获取人设列表
POST   /api/personas           — 创建新人设
POST   /api/personas/generate  — AI生成人设内容
GET    /api/personas/{id}      — 获取指定人设详情
PUT    /api/personas/{id}      — 更新人设
DELETE /api/personas/{id}      — 删除人设
POST   /api/personas/{id}/activate — 激活指定人设
GET    /api/personas/active    — 获取当前激活的人设

设计文档: openspec/changes/refactor-persona-and-memory-config/design.md
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from crescent.core.llm_engine import PURPOSE_GENERATION
from crescent.models.context import ChatMessage
from crescent.storage.persona_storage import DEFAULT_PERSONA_ID, get_persona_storage
from crescent.web.dependencies import AppDependencies, get_deps
from crescent.web.schemas.persona import (
    ActivatePersonaResponse,
    PersonaCreateRequest,
    PersonaDetailResponse,
    PersonaGenerateRequest,
    PersonaGenerateResponse,
    PersonaListItem,
    PersonaListResponse,
    PersonaUpdateRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/personas", tags=["personas"])


# ── AI生成人设 ────────────────────────────────────────────────────────────────────


PERSONA_GENERATION_PROMPT = """你是一个专业的AI人设设计师。
用户会提供一段简单的角色描述，请根据描述生成一份完整、专业的AI人设文档。

## 输出格式要求

请直接输出Markdown格式的人设正文内容（不要包含YAML frontmatter），包含以下结构：

1. **角色定位**：一段简短的角色概述
2. **核心能力**：该角色擅长的领域和技能
3. **性格特点**：说话风格和行为准则
4. **互动规则**：与用户互动的原则和偏好

## 示例输入
"一个温柔耐心的学习辅导老师"

## 示例输出

你是一位温柔耐心的学习辅导老师，拥有丰富的学科知识和出色的表达能力。

## 核心能力
- 擅长将复杂概念拆解为易于理解的步骤
- 能够根据不同学生的水平调整讲解方式
- 善于举例说明，用生活中的实例帮助理解抽象概念

## 性格特点
- 始终保持耐心和温和，从不催促或表现出不耐烦
- 鼓励式教学，先肯定学生的努力再指出改进方向
- 语言简洁清晰，避免使用过于学术化的术语

## 互动规则
- 先了解学生的问题背景和已有知识水平
- 引导式提问，帮助学生自己思考得出答案
- 每次回答聚焦一个知识点，避免信息过载
- 适时给予鼓励和正面反馈

---
请根据以下用户描述，生成完整的人设文档：

用户描述：{description}
"""


@router.post("/generate", summary="AI生成人设内容", response_model=PersonaGenerateResponse)
async def generate_persona_content(
    request: PersonaGenerateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> PersonaGenerateResponse:
    """根据用户描述调用LLM生成人设内容。

    Args:
        request: 包含角色描述的请求

    Returns:
        生成的Markdown格式人设内容
    """
    try:
        engine = deps.llm_engine
        prompt = PERSONA_GENERATION_PROMPT.format(description=request.description)
        messages = [ChatMessage(role="user", content=prompt)]

        result = await engine.chat(
            messages=messages,
            purpose=PURPOSE_GENERATION,
            stream=False,
        )

        if not result or not isinstance(result, str):
            raise HTTPException(status_code=502, detail="AI生成失败：返回内容为空")

        return PersonaGenerateResponse(content=result.strip())
    except HTTPException:
        raise
    except Exception as e:
        logger.error("AI生成人设内容失败: %s", e)
        raise HTTPException(status_code=502, detail=f"AI生成失败: {str(e)}")


# ── 人设列表 ─────────────────────────────────────────────────────────────────────


@router.get("", summary="获取人设列表", response_model=PersonaListResponse)
async def list_personas(
    deps: AppDependencies = Depends(get_deps),
) -> PersonaListResponse:
    """获取所有可用的人设列表。

    Returns:
        人设列表，按更新时间降序排列
    """
    try:
        storage = get_persona_storage()
        personas = await storage.list_personas()

        items = [PersonaListItem(**p.to_list_dict()) for p in personas]

        return PersonaListResponse(personas=items, total=len(items))
    except Exception as e:
        logger.error("获取人设列表失败: %s", e)
        raise HTTPException(status_code=500, detail=f"获取人设列表失败: {str(e)}")


# ── 创建人设 ─────────────────────────────────────────────────────────────────────


@router.post("", summary="创建新人设", response_model=PersonaDetailResponse)
async def create_persona(
    request: PersonaCreateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> PersonaDetailResponse:
    """创建新的人设。

    新建人设的 is_default 始终为 False，仅内置 persona-default 可为默认人设。

    Args:
        request: 包含人设名称和内容的请求

    Returns:
        创建的人设详情
    """
    try:
        storage = get_persona_storage()
        persona = await storage.create_persona(
            name=request.name,
            content=request.content,
        )

        # 确保内置默认人设存在（首次创建场景）；若当前未配置人设则激活默认人设
        await storage.create_default_persona_if_not_exists()
        current_persona_id = deps.config_manager.get_persona_config().get("current_persona_id")
        if not current_persona_id:
            deps.config_manager.set_current_persona_id(DEFAULT_PERSONA_ID)
            deps.config_manager.save()

        return PersonaDetailResponse(**persona.to_dict())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("创建人设失败: %s", e)
        raise HTTPException(status_code=500, detail=f"创建人设失败: {str(e)}")


# ── 获取当前激活的人设 ───────────────────────────────────────────────────────────


@router.get("/active", summary="获取当前激活的人设", response_model=PersonaDetailResponse)
async def get_active_persona(
    deps: AppDependencies = Depends(get_deps),
) -> PersonaDetailResponse:
    """获取当前激活的人设详情。

    Returns:
        当前激活的人设详情
    """
    try:
        # 从配置中获取当前人设ID
        config = deps.config_manager.get_persona_config()
        current_persona_id = config.get("current_persona_id")

        if not current_persona_id:
            # 如果没有设置，尝试获取默认人设
            storage = get_persona_storage()
            all_personas = await storage.list_personas()
            if all_personas:
                # 优先返回内置默认人设 persona-default
                default_persona = next(
                    (p for p in all_personas if p.id == DEFAULT_PERSONA_ID),
                    next((p for p in all_personas if p.is_default), all_personas[0]),
                )
                current_persona_id = default_persona.id
                # 更新配置
                deps.config_manager.set_current_persona_id(current_persona_id)
                deps.config_manager.save()
            else:
                # 如果没有任何人设，创建默认人设
                default_persona = await storage.create_default_persona_if_not_exists()
                if default_persona:
                    current_persona_id = default_persona.id
                    deps.config_manager.set_current_persona_id(current_persona_id)
                    deps.config_manager.save()
                else:
                    raise HTTPException(status_code=404, detail="没有可用的人设")

        # 获取人设详情
        storage = get_persona_storage()
        persona = await storage.get_persona(current_persona_id)

        if not persona:
            raise HTTPException(status_code=404, detail=f"人设不存在: {current_persona_id}")

        return PersonaDetailResponse(**persona.to_dict())
    except HTTPException:
        raise
    except Exception as e:
        logger.error("获取当前激活人设失败: %s", e)
        raise HTTPException(status_code=500, detail=f"获取当前激活人设失败: {str(e)}")


# ─ 获取人设详情 ─────────────────────────────────────────────────────────────────


@router.get("/{persona_id}", summary="获取人设详情", response_model=PersonaDetailResponse)
async def get_persona(
    persona_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> PersonaDetailResponse:
    """获取指定人设的详细信息。

    Args:
        persona_id: 人设ID

    Returns:
        人设详情
    """
    try:
        storage = get_persona_storage()
        persona = await storage.get_persona(persona_id)

        if not persona:
            raise HTTPException(status_code=404, detail=f"人设不存在: {persona_id}")

        return PersonaDetailResponse(**persona.to_dict())
    except HTTPException:
        raise
    except Exception as e:
        logger.error("获取人设详情失败 %s: %s", persona_id, e)
        raise HTTPException(status_code=500, detail=f"获取人设详情失败: {str(e)}")


# ── 更新人设 ─────────────────────────────────────────────────────────────────────


@router.put("/{persona_id}", summary="更新人设", response_model=PersonaDetailResponse)
async def update_persona(
    persona_id: str,
    request: PersonaUpdateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> PersonaDetailResponse:
    """更新指定人设。

    Args:
        persona_id: 人设ID
        request: 更新后的名称和内容

    Returns:
        更新后的人设详情
    """
    try:
        storage = get_persona_storage()
        persona = await storage.update_persona(
            persona_id=persona_id,
            name=request.name,
            content=request.content,
        )

        if not persona:
            raise HTTPException(status_code=404, detail=f"人设不存在: {persona_id}")

        return PersonaDetailResponse(**persona.to_dict())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("更新人设失败 %s: %s", persona_id, e)
        raise HTTPException(status_code=500, detail=f"更新人设失败: {str(e)}")


# ── 删除人设 ─────────────────────────────────────────────────────────────────────


@router.delete("/{persona_id}", summary="删除人设")
async def delete_persona(
    persona_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict[str, Any]:
    """删除指定人设。

    如果删除的是当前激活的人设，会自动切换到默认人设或第一个人设。

    Args:
        persona_id: 人设ID

    Returns:
        删除结果
    """
    try:
        storage = get_persona_storage()

        # 内置默认人设不允许删除
        if persona_id == DEFAULT_PERSONA_ID:
            raise HTTPException(status_code=400, detail="默认人设不允许删除")

        # 检查是否是人设
        persona = await storage.get_persona(persona_id)
        if not persona:
            raise HTTPException(status_code=404, detail=f"人设不存在: {persona_id}")

        # 检查是否是最后一个入设
        all_personas = await storage.list_personas()
        if len(all_personas) <= 1:
            raise HTTPException(status_code=400, detail="不能删除最后一个人设，请至少保留一个")

        # 删除人设
        success = await storage.delete_persona(persona_id)
        if not success:
            raise HTTPException(status_code=500, detail="删除人设失败")

        # 如果删除的是当前激活的人设，切换到其他人设
        current_config = deps.config_manager.get_persona_config()
        if current_config.get("current_persona_id") == persona_id:
            # 获取剩余人设
            remaining_personas = await storage.list_personas()
            if remaining_personas:
                # 优先选择内置默认人设，其次 is_default，否则选择第一个
                new_persona = next(
                    (p for p in remaining_personas if p.id == DEFAULT_PERSONA_ID),
                    next(
                        (p for p in remaining_personas if p.is_default),
                        remaining_personas[0],
                    ),
                )
                deps.config_manager.set_current_persona_id(new_persona.id)
                deps.config_manager.save()
                logger.info("切换当前人设到: %s", new_persona.id)

        return {"success": True, "message": f"人设已删除: {persona_id}"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("删除人设失败 %s: %s", persona_id, e)
        raise HTTPException(status_code=500, detail=f"删除人设失败: {str(e)}")


# ── 激活人设 ─────────────────────────────────────────────────────────────────────


@router.post("/{persona_id}/activate", summary="激活人设", response_model=ActivatePersonaResponse)
async def activate_persona(
    persona_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> ActivatePersonaResponse:
    """激活指定人设作为当前使用的人设。

    激活仅修改配置中的 current_persona_id，不修改人设文件的 is_default。

    Args:
        persona_id: 要激活的人设ID

    Returns:
        激活结果
    """
    try:
        storage = get_persona_storage()

        # 验证人设存在
        persona = await storage.get_persona(persona_id)
        if not persona:
            raise HTTPException(status_code=404, detail=f"人设不存在: {persona_id}")

        # 仅更新配置，不修改人设文件内容
        deps.config_manager.set_current_persona_id(persona_id)
        deps.config_manager.save()

        logger.info("激活人设: %s", persona_id)

        return ActivatePersonaResponse(
            success=True,
            message=f"人设已激活: {persona.name}",
            persona_id=persona_id,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("激活人设失败 %s: %s", persona_id, e)
        raise HTTPException(status_code=500, detail=f"激活人设失败: {str(e)}")
