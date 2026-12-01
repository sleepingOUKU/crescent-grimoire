"""页面路由 — Jinja2 HTML 模板服务。

GET / — 对话页
GET /personas — 人设管理页
GET /memory — 记忆页
GET /knowledge — 知识库页
GET /capabilities — 能力页
GET /schedules — 日程页
GET /workspaces — 工作区页
GET /channels — 渠道页
GET /plugins — 插件页
GET /system — 系统页
GET /settings — 设置页

设计文档: docs/设计文档/Web层.md §6
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.templating import Jinja2Templates

from crescent.web.dependencies import AppDependencies, get_deps

router = APIRouter(tags=["pages"])

_templates_dir = Path(__file__).resolve().parent.parent / "templates"
_templates = Jinja2Templates(directory=str(_templates_dir))


def _render(
    request: Request,
    template: str,
    active_page: str,
    deps: AppDependencies,
):
    theme = deps.config_manager.get("web.theme", "light")
    return _templates.TemplateResponse(
        request,
        template,
        context={"active_page": active_page, "theme": theme},
    )


@router.get("/")
async def page_chat(request: Request, deps: AppDependencies = Depends(get_deps)):
    return _render(request, "chat.html", "chat", deps)


@router.get("/personas")
async def page_personas(request: Request, deps: AppDependencies = Depends(get_deps)):
    return _render(request, "personas.html", "personas", deps)


@router.get("/memory")
async def page_memory(request: Request, deps: AppDependencies = Depends(get_deps)):
    return _render(request, "memory.html", "memory", deps)


@router.get("/knowledge")
async def page_knowledge(request: Request, deps: AppDependencies = Depends(get_deps)):
    return _render(request, "knowledge.html", "knowledge", deps)


@router.get("/capabilities")
async def page_capabilities(request: Request, deps: AppDependencies = Depends(get_deps)):
    return _render(request, "capabilities.html", "capabilities", deps)


@router.get("/schedules")
async def page_schedules(request: Request, deps: AppDependencies = Depends(get_deps)):
    return _render(request, "schedules.html", "schedules", deps)


@router.get("/workspaces")
async def page_workspaces(request: Request, deps: AppDependencies = Depends(get_deps)):
    return _render(request, "workspaces.html", "workspaces", deps)


@router.get("/channels")
async def page_channels(request: Request, deps: AppDependencies = Depends(get_deps)):
    return _render(request, "channels.html", "channels", deps)


@router.get("/plugins")
async def page_plugins(request: Request, deps: AppDependencies = Depends(get_deps)):
    return _render(request, "plugins.html", "plugins", deps)


@router.get("/system")
async def page_system(request: Request, deps: AppDependencies = Depends(get_deps)):
    return _render(request, "system.html", "system", deps)


@router.get("/settings")
async def page_settings(request: Request, deps: AppDependencies = Depends(get_deps)):
    return _render(request, "settings.html", "settings", deps)


@router.get("/login")
async def page_login(request: Request):
    """登录页（不依赖 AppDependencies，无需认证）。"""
    return _templates.TemplateResponse(
        request,
        "login.html",
        context={"active_page": "login"},
    )
