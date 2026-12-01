"""工具接口路由。

工具列表/详情/启停/测试执行 + customer_input 用户输入回传。

GET /api/tools              — 获取工具列表
GET /api/tools/{name}       — 获取工具详情
PUT /api/tools/{name}/toggle — 启用/禁用工具
GET  /api/tools/customer-input/pending            — 待回答的用户输入请求
POST /api/tools/customer-input/{request_id}/respond — 提交用户回答

设计文档: docs/设计文档/Web层.md §3
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException

from crescent.capability.tool.platform_utils import get_current_platform, is_platform_supported
from crescent.web.dependencies import AppDependencies, get_deps
from crescent.web.schemas.tool import ToggleRequest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/tools", tags=["tools"])


# ── 路由 ───────────────────────────────────────────────────────────────────────


@router.get("", summary="获取工具列表")
async def list_tools(
    category: str | None = None,
    q: str | None = None,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """返回所有已注册的工具列表，按平台兼容性分组。

    返回结构:
    {
        "current_platform": "windows",
        "tools": [...],
        "supported": [...],      # 当前平台支持的工具
        "unsupported": [...],    # 当前平台不支持的工具
    }
    """
    tool_mgr = deps.tool_manager
    # 访问内部 registry 获取全部工具（含禁用）
    all_tools = list(tool_mgr.get_registry()._tools.values())

    # 过滤
    if category and category != "all":
        all_tools = [t for t in all_tools if t.category == category]
    if q:
        q_lower = q.lower()
        all_tools = [
            t
            for t in all_tools
            if q_lower in (t.name + t.description + " ".join(t.keywords)).lower()
        ]

    current_platform = get_current_platform()
    supported_list = []
    unsupported_list = []

    tools_data = []
    for t in all_tools:
        platforms = t.meta.supported_platforms
        compatible = is_platform_supported(platforms)
        tool_info = {
            "name": t.name,
            "description": t.description,
            "category": t.category,
            "source": t.source,
            "enabled": t.enabled,
            "is_core": t.is_core,
            "requires_approval": t.requires_confirmation,
            "keywords": t.keywords,
            "param_schema": t.param_schema,
            "supported_platforms": platforms,
            "platform_compatible": compatible,
            "supported_channels": t.meta.supported_channels,
        }
        tools_data.append(tool_info)
        if compatible:
            supported_list.append(tool_info)
        else:
            unsupported_list.append(tool_info)

    return {
        "current_platform": current_platform,
        "tools": tools_data,
        "supported": supported_list,
        "unsupported": unsupported_list,
    }


# ── customer_input 用户输入回传（Web 专属，声明在 /{name} 系列路由之前）──


@router.get("/customer-input/pending", summary="获取待回答的用户输入请求")
async def list_customer_input_pending(
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """返回当前等待用户回答的 customer_input 请求。"""
    input_mgr = deps.get("customer_input_manager")
    if input_mgr is None:
        raise HTTPException(status_code=500, detail="customer_input_manager 未初始化")
    return [req.to_dict() for req in input_mgr.get_pending()]


@router.post("/customer-input/{request_id}/respond", summary="提交用户回答")
async def respond_customer_input(
    request_id: str,
    body: dict,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """提交用户对 customer_input 请求的回答，唤醒等待中的工具执行。"""
    input_mgr = deps.get("customer_input_manager")
    if input_mgr is None:
        raise HTTPException(status_code=500, detail="customer_input_manager 未初始化")

    answer = str(body.get("answer", "")).strip() if body else ""
    if not answer:
        raise HTTPException(status_code=400, detail="answer 不能为空")

    if not input_mgr.respond(request_id, answer):
        raise HTTPException(status_code=404, detail="请求不存在或已处理")
    return {"request_id": request_id, "answered": True}


@router.post("/{name}/test", summary="测试执行工具")
async def test_tool(
    name: str,
    body: dict,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """测试执行指定工具，接收参数并返回执行结果。

    请求体为 JSON 对象，键值对对应工具 param_schema 中定义的参数。

    安全约束：必须开启登录鉴权（auth.enabled=true）才允许测试，
    避免无鉴权状态下直接执行工具带来的安全风险。
    """
    # 强制校验登录鉴权开关（动态读取，支持运行时修改）
    config_mgr = deps.config_manager
    if not bool(config_mgr.get("auth.enabled", False)):
        raise HTTPException(
            status_code=403,
            detail="请先在设置中开启登录鉴权后再测试工具",
        )

    tool_mgr = deps.tool_manager
    tool = tool_mgr.get_registry().get(name)
    if tool is None:
        raise HTTPException(status_code=404, detail=f"Tool '{name}' not found")

    # 使用工具默认值填充缺失参数
    params = dict(body) if body else {}
    schema = tool.param_schema or {}
    for prop_name, prop_info in schema.get("properties", {}).items():
        if prop_name not in params and "default" in prop_info:
            params[prop_name] = prop_info["default"]

    logger.info("测试执行工具: %s, params=%s", name, params)
    result = await tool_mgr.execute(name, params, task_id="test")
    return {
        "name": name,
        "success": result.success,
        "result": result.result,
        "error": result.error,
        "execution_time_ms": result.execution_time_ms,
    }


@router.get("/{name}", summary="获取工具详情")
async def get_tool(
    name: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """获取指定工具的详细信息。"""
    tool_mgr = deps.tool_manager
    tool = tool_mgr.get_registry().get(name)
    if tool is None:
        raise HTTPException(status_code=404, detail=f"Tool '{name}' not found")

    platforms = tool.meta.supported_platforms
    return {
        "name": tool.name,
        "description": tool.description,
        "category": tool.category,
        "source": tool.source,
        "enabled": tool.enabled,
        "is_core": tool.is_core,
        "requires_approval": tool.requires_confirmation,
        "keywords": tool.keywords,
        "param_schema": tool.param_schema,
        "supported_platforms": platforms,
        "platform_compatible": is_platform_supported(platforms),
        "supported_channels": tool.meta.supported_channels,
    }


@router.put("/{name}/toggle", summary="启用/禁用工具")
async def toggle_tool(
    name: str,
    body: ToggleRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """切换工具的启用/禁用状态。"""
    tool_mgr = deps.tool_manager
    tool = tool_mgr.get_registry().get(name)
    if tool is None:
        raise HTTPException(status_code=404, detail=f"Tool '{name}' not found")

    # 修改 meta.enabled
    tool.meta.enabled = body.enabled
    logger.info("工具 %s 已%s", name, "启用" if body.enabled else "禁用")
    return {"name": name, "enabled": body.enabled}
