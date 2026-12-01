"""技能接口路由。

技能列表/详情/编辑/启停/生成/删除。

GET  /api/skills              — 获取技能列表
GET  /api/skills/{name}       — 获取技能详情
PUT  /api/skills/{name}/toggle — 启用/禁用技能
POST /api/skills              — 创建技能
POST /api/skills/generate     — AI 生成技能草稿
POST /api/skills/import       — 导入技能 (文件上传)
DELETE /api/skills/{name}     — 删除技能

设计文档: docs/设计文档/Web层.md §3
"""

from __future__ import annotations

import json
import logging
import re

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile

from crescent.core.llm_engine import PURPOSE_GENERATION
from crescent.models.context import ChatMessage
from crescent.models.skill import VALID_TRIGGER_TYPES
from crescent.web.dependencies import AppDependencies, get_deps
from crescent.web.schemas.skill import SkillCreateRequest, SkillGenerateRequest, ToggleRequest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/skills", tags=["skills"])


# ── 路由 ───────────────────────────────────────────────────────────────────────


@router.get("", summary="获取技能列表")
async def list_skills(
    trigger: str | None = None,
    q: str | None = None,
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """返回所有已加载的技能列表（支持三层匹配：精确名称→标签→关键词）。"""
    skill_mgr = deps.skill_manager
    skills = skill_mgr.get_all_skills()

    # 过滤
    if trigger and trigger != "all":
        skills = [s for s in skills if trigger in s.trigger_types]
    if q:
        q_lower = q.lower()
        # 三层匹配: 精确名称 → 标签匹配 → 关键词/语义搜索
        exact = [s for s in skills if q_lower == s.name.lower()]
        tag_match = [s for s in skills if any(q_lower in t.lower() for t in s.tags)]
        keyword_match = [
            s
            for s in skills
            if q_lower in (s.name + s.description + " ".join(s.tags)).lower()
            and s not in exact
            and s not in tag_match
        ]
        skills = exact + tag_match + keyword_match

    return [
        {
            "id": s.name,
            "name": s.name,
            "title": s.title,
            "description": s.description,
            "source": s.source,
            "trigger_types": s.trigger_types,
            "tags": s.tags,
            "enabled": s.enabled,
            "version": s.version,
            "metadata": s.metadata,
        }
        for s in skills
    ]


@router.get("/dependencies/status", summary="获取所有技能的依赖状态")
async def get_dependency_status(
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """验证所有技能的 required_tools 依赖，返回可用/缺失/映射状态。"""
    skill_mgr = deps.skill_manager
    tool_mgr = deps.tool_manager
    result = skill_mgr.validate_dependencies(tool_mgr.get_registry())
    # 统计
    total_missing = sum(len(v["missing"]) for v in result.values())
    total_mapped = sum(len(v["mapped"]) for v in result.values())
    return {
        "skills_checked": len(result),
        "total_missing": total_missing,
        "total_mapped": total_mapped,
        "details": result,
    }


@router.post("/generate", summary="AI 生成技能草稿")
async def generate_skill(
    body: SkillGenerateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """根据自然语言描述，由 LLM 生成技能草稿（修复 bug 2.3）。"""
    llm = deps.get("llm_engine")
    if llm is None or not llm.is_available():
        raise HTTPException(status_code=503, detail="LLM 引擎不可用，请先在设置页配置模型")

    # 当前可披露给 LLM 的工具名（供 LLM 选择 required_tools）。
    # 用披露集合而非注册表全量：MCP 工具（source="mcp"）已退出 LLM 可见集合，
    # 技能若声明它会得到一条永远不生效的依赖；此类需求应声明 mcp_call 元工具。
    tool_mgr = deps.tool_manager
    tool_names = tool_mgr.get_visible_tool_names()
    system_prompt = (
        "你是技能生成助手，根据用户描述生成一份 AI 技能（Skill）草稿。"
        "生成结果将自动填充到新建技能表单（标题、标签、适用范围、技能内容等），供用户检查完善后保存。\n"
        "只输出一个 JSON 对象，不要输出任何其他文字、代码围栏或解释，格式：\n"
        '{"name": "kebab-case 英文 id", "title": "中文标题", "description": "一句话描述",'
        ' "tags": ["标签"], "trigger_types": ["触发方式"], "applicable_tasks": ["适用任务"],'
        ' "required_tools": ["依赖工具"], "content": "Markdown 正文"}。\n'
        "各字段要求：\n"
        "- name: 必须满足 ^[a-z][a-z0-9-]*$，不得包含空格或大写字母\n"
        "- title: 简洁的中文标题，不超过 20 字\n"
        "- tags: 2~5 个短关键词标签，用于技能检索与匹配（如 代码、审查、提醒）\n"
        "- applicable_tasks: 3~6 条用户可能说出的自然语言任务描述，用于任务匹配"
        "（如 \"帮我审查这段代码\"）\n"
        "- content: 完整的 Markdown 操作指南，含 ## 使用场景、## 使用步骤 等章节\n"
        "- trigger_types: 只能从 user_command / scheduled / event 中选择，可多选\n"
        f"- required_tools: 只能从可用工具列表中选择或留空数组。可用工具列表: "
        f"{', '.join(tool_names) or '（无）'}\n"
    )

    try:
        result = await llm.chat(
            messages=[
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="user", content=f"用户需求：{body.description}"),
            ],
            stream=False,
            purpose=PURPOSE_GENERATION,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[Skills] AI 生成技能失败: %s", e)
        raise HTTPException(status_code=502, detail=f"LLM 调用失败: {e}") from None

    raw = result if isinstance(result, str) else ""
    draft = _parse_skill_draft(raw)
    name = str(draft.get("name", "")).strip()
    if not name or not re.match(r"^[a-z][a-z0-9-]*$", name):
        raise HTTPException(status_code=502, detail=f"生成的技能名称非法: {name or '（空）'}")
    skill_mgr = deps.skill_manager
    if skill_mgr.get_skill(name):
        raise HTTPException(status_code=409, detail=f"技能 '{name}' 已存在，请改名后保存")
    logger.info("AI 生成技能草稿成功: %s", name)
    return {
        "name": name,
        "title": str(draft.get("title", "")),
        "description": str(draft.get("description", "")),
        "tags": draft.get("tags", []) or [],
        "trigger_types": [
            str(t) for t in (draft.get("trigger_types", []) or []) if str(t) in VALID_TRIGGER_TYPES
        ]
        or ["user_command"],
        "applicable_tasks": draft.get("applicable_tasks", []) or [],
        "required_tools": draft.get("required_tools", []) or [],
        "metadata": draft.get("metadata", {}) or {},
        "content": str(draft.get("content", "")),
        "message": "生成成功，请检查并完善后保存",
    }


def _parse_skill_draft(raw: str) -> dict:
    """解析 LLM 输出的技能草稿 JSON（容错剥离代码围栏）。"""
    text = raw.strip()
    if not text:
        raise HTTPException(status_code=502, detail="LLM 返回为空")
    # 剥离可能的 ```json ... ``` 围栏
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # 截取第一个 { 到最后一个 }
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                pass
        raise HTTPException(status_code=502, detail="LLM 输出无法解析为技能草稿") from None


@router.get("/{name}", summary="获取技能详情")
async def get_skill(
    name: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """获取指定技能的详细信息（含 Markdown 正文）。"""
    skill_mgr = deps.skill_manager
    skill = skill_mgr.get_skill(name)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{name}' not found")

    content = skill_mgr.get_skill_content(name)
    dep_status = skill_mgr.get_skill_dependency_status(name) or {}
    return {
        "id": skill.name,
        "name": skill.name,
        "title": skill.title,
        "description": skill.description,
        "source": skill.source,
        "trigger_types": skill.trigger_types,
        "tags": skill.tags,
        "enabled": skill.enabled,
        "version": skill.version,
        "content": content,
        "required_tools": skill.required_tools,
        "applicable_tasks": skill.applicable_tasks,
        "metadata": skill.metadata,
        "dependency_status": dep_status,
    }


@router.put("/{name}/toggle", summary="启用/禁用技能")
async def toggle_skill(
    name: str,
    body: ToggleRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """切换技能的启用/禁用状态。

    启用前会检查 required_tools 是否齐全，如果有缺失工具则拒绝启用。
    """
    skill_mgr = deps.skill_manager
    if body.enabled:
        # 启用前检查工具依赖
        tool_mgr = deps.tool_manager
        all_tool_names = {t.name for t in tool_mgr.get_registry().get_all()}
        skill = skill_mgr.get_skill(name)
        if not skill:
            raise HTTPException(status_code=404, detail=f"Skill '{name}' not found")
        missing = [t for t in skill.required_tools if t not in all_tool_names]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"无法启用：存在缺失工具 {missing}，请先修改 required_tools",
            )
        skill_mgr.enable_skill(name)
    else:
        skill_mgr.disable_skill(name)
    logger.info("技能 %s 已%s", name, "启用" if body.enabled else "禁用")
    return {"name": name, "enabled": body.enabled}


@router.post("", summary="创建技能")
async def create_skill(
    body: SkillCreateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """通过表单创建新技能。"""
    skill_mgr = deps.skill_manager
    # 检查重名
    if skill_mgr.get_skill(body.name):
        raise HTTPException(status_code=409, detail=f"技能 '{body.name}' 已存在")
    meta = skill_mgr.create_skill(
        name=body.name,
        title=body.title,
        description=body.description,
        tags=body.tags,
        trigger_types=body.trigger_types,
        applicable_tasks=body.applicable_tasks,
        required_tools=body.required_tools,
        metadata=body.metadata,
        content=body.content,
    )
    logger.info("创建技能成功: %s", meta.name)
    return {"name": meta.name, "message": "创建成功"}


@router.put("/{name}", summary="更新技能")
async def update_skill(
    name: str,
    body: SkillCreateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """更新已有技能（仅 custom/imported 来源）。"""
    skill_mgr = deps.skill_manager
    skill = skill_mgr.get_skill(name)
    if not skill:
        raise HTTPException(status_code=404, detail=f"技能 '{name}' 不存在")
    if skill.source not in ("custom", "imported"):
        raise HTTPException(status_code=400, detail="仅 custom/imported 类型的技能可以编辑")
    meta = skill_mgr.update_skill(
        name=name,
        title=body.title,
        description=body.description,
        tags=body.tags,
        trigger_types=body.trigger_types,
        applicable_tasks=body.applicable_tasks,
        required_tools=body.required_tools,
        metadata=body.metadata,
        content=body.content,
    )
    if not meta:
        raise HTTPException(status_code=500, detail="更新技能失败")
    logger.info("更新技能成功: %s", name)
    return {"name": name, "message": "更新成功"}


@router.post("/import", summary="导入技能")
async def import_skill(
    file: UploadFile = File(...),
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """通过上传 SKILL.md 文件导入技能。

    如果 required_tools 中有缺失的工具，自动设置 enabled=false。
    """
    if not file.filename or not file.filename.endswith(".md"):
        raise HTTPException(status_code=400, detail="请上传 .md 文件")
    content = (await file.read()).decode("utf-8")
    skill_mgr = deps.skill_manager
    tool_mgr = deps.tool_manager
    # 传入 tool_registry 用于验证依赖
    meta = skill_mgr.import_skill(content, tool_registry=tool_mgr.get_registry())
    # 获取依赖状态
    dep_status = skill_mgr.get_skill_dependency_status(meta.name) or {}
    missing = dep_status.get("missing", [])
    logger.info("导入技能成功: %s (enabled=%s)", meta.name, meta.enabled)
    return {
        "name": meta.name,
        "enabled": meta.enabled,
        "missing_tools": missing,
        "message": "导入成功" if meta.enabled else "导入成功，但存在缺失工具，已自动禁用",
    }


@router.delete("/{name}", summary="删除技能")
async def delete_skill(
    name: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """删除指定技能。"""
    skill_mgr = deps.skill_manager
    ok = skill_mgr.delete_skill(name)
    if not ok:
        raise HTTPException(status_code=404, detail=f"技能 '{name}' 不存在")
    logger.info("删除技能成功: %s", name)
    return {"name": name, "message": "删除成功"}
