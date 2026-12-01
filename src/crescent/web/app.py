"""FastAPI 应用工厂。

创建并配置 FastAPI 实例，注册路由、中间件、静态文件服务和 WebSocket 端点。

设计文档: docs/设计文档/Web层.md
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.responses import JSONResponse

from crescent.utils.id_generator import generate_id
from crescent.utils.request_context import get_trace_id
from crescent.web.schemas.auth import ChangePasswordRequest, LoginRequest

if TYPE_CHECKING:
    from crescent.core.config_manager import ConfigManager
    from crescent.core.event_bus import EventBus
    from crescent.web.websocket import WebSocketManager

logger = logging.getLogger(__name__)


def _app_version() -> str:
    """应用版本号（单一来源 crescent.__version__，与 pyproject.toml 同步维护）。"""
    from crescent import __version__

    return __version__


# OpenAPI 标签元数据
_TAGS_METADATA = [
    {
        "name": "conversation",
        "description": "对话与会话管理：发送消息、获取 AI 回复、任务提交与干预。",
    },
    {
        "name": "channels",
        "description": "IM 渠道管理：渠道适配器安装、配置、启用/禁用。",
    },
    {
        "name": "plugins",
        "description": "AgentLoop 插件管理：中间件插件、审批队列。",
    },
    {
        "name": "schedules",
        "description": "定时任务管理：创建、编辑、启停、立即触发、执行历史。",
    },
    {
        "name": "config",
        "description": "系统配置：主题、LLM、行为等全局参数管理。",
    },
    {
        "name": "knowledge",
        "description": "知识库（RAG）：文档摄入、集合管理、检索测试。",
    },
]

# 路由注册表：(router_module, router_attr, tag)
_ROUTE_TABLE: list[tuple[str, str, str]] = [
    ("crescent.web.routers.conversation", "router", "conversation"),
    ("crescent.web.routers.conversation", "workspace_router", "workspaces"),
    ("crescent.web.routers.config", "router", "config"),
    ("crescent.web.routers.channels", "router", "channels"),
    ("crescent.web.routers.plugins", "router", "plugins"),
    ("crescent.web.routers.schedules", "router", "schedules"),
    ("crescent.web.routers.memory", "router", "memory"),
    ("crescent.web.routers.images", "router", "images"),
    ("crescent.web.routers.personas", "router", "personas"),
    ("crescent.web.routers.skills", "router", "skills"),
    ("crescent.web.routers.slash_commands", "router", "slash-commands"),
    ("crescent.web.routers.tools", "router", "tools"),
    ("crescent.web.routers.mcp", "router", "mcp"),
    ("crescent.web.routers.system", "router", "system"),
    ("crescent.web.routers.update", "router", "update"),
    ("crescent.web.routers.tasks", "router", "tasks"),
    ("crescent.web.routers.proactive", "router", "proactive"),
    ("crescent.web.routers.knowledge", "router", "knowledge"),
    ("crescent.web.routers.stream", "router", "stream"),
    ("crescent.web.routers.wechat_auth", "router", "wechat-auth"),
    ("crescent.web.routers.pages", "router", "pages"),
]


class WebApp:
    """FastAPI 应用包装器。

    职责:
        1. 创建 FastAPI 实例
        2. 注册所有路由模块
        3. 配置静态文件和模板
        4. 配置 CORS 中间件
        5. 注册 WebSocket 端点
        6. 设置应用生命周期事件（startup / shutdown）

    调用链路:
        CrescentApp.startup()
        → WebApp.create(config, event_bus, ...)
        → uvicorn.run(app)
    """

    def __init__(self) -> None:
        self._app = None  # FastAPI instance

    def create(
        self,
        config: ConfigManager,
        event_bus: EventBus,
        **components: object,
    ) -> object:
        """创建并配置 FastAPI 应用。

        Args:
            config: 配置管理器。
            event_bus: 事件总线。
            **components: 其他组件（通过依赖注入传递给路由）。

        Returns:
            配置完成的 FastAPI 实例。
        """
        from crescent.web.dependencies import AppDependencies, set_deps

        logger.info("创建 FastAPI 应用实例")

        app = self._create_fastapi_app()
        self._setup_cors(app, config)
        self._setup_auth_middleware(app, config)
        self._setup_trace_middleware(app)

        # 全局异常处理器：统一错误响应格式 {"error", "detail", "trace_id"}
        self._setup_exception_handlers(app)

        self._mount_static(app)

        # WebSocket + 事件桥接
        ws_manager = self._setup_ws_bridge(config, event_bus)

        # 依赖注入
        deps = AppDependencies(
            config_manager=config, event_bus=event_bus, ws_manager=ws_manager, **components
        )
        set_deps(deps)
        logger.debug("依赖注入配置完成, components=%d", len(components))

        # 注册路由
        self._register_routers(app)

        # 健康检查端点（白名单，无需认证）
        self._setup_health_endpoint(app, config)

        # 登录端点（白名单，无需认证）
        self._setup_auth_endpoint(app, config)

        # WebSocket 端点
        self._setup_websocket(app, ws_manager, config)

        self._app = app
        logger.info("WebApp 创建完成")
        return app

    @staticmethod
    def _create_fastapi_app() -> FastAPI:
        """构造 FastAPI 实例并安装 OpenAPI Bearer 安全方案。"""
        app = FastAPI(
            title="Crescent Grimoire",
            description=(
                "Crescent Grimoire 是一个智能 AI 助手平台，"
                "支持多渠道对话、任务调度、技能扩展和工具集成。"
            ),
            version=_app_version(),
            contact={
                "name": "Crescent Team",
                "url": "https://github.com/crescent-grimoire",
            },
            openapi_tags=_TAGS_METADATA,
            openapi_url="/openapi.json",
            docs_url="/docs",
            swagger_ui_parameters={
                "docExpansion": "none",  # 默认折叠所有接口
                "defaultModelsExpandDepth": -1,  # 隐藏底部 Models 面板
            },
        )
        # 注册 Bearer Token 安全方案，方便在 /docs 中调试
        app.openapi_schema = None  # 强制重新生成
        # 在 OpenAPI 中添加 securitySchemes
        original_openapi = app.openapi

        def _custom_openapi():
            if app.openapi_schema:
                return app.openapi_schema
            schema = original_openapi()
            schema.setdefault("components", {}).setdefault("securitySchemes", {})["BearerAuth"] = {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "session-token",
                "description": "登录成功后返回的 Session Token，格式: Bearer <token>",
            }
            app.openapi_schema = schema
            return app.openapi_schema

        app.openapi = _custom_openapi
        logger.debug("FastAPI 实例创建完成, version=%s", app.version)
        return app

    @staticmethod
    def _setup_cors(app: FastAPI, config: ConfigManager) -> None:
        """CORS — 从配置读取，默认仅允许本地访问。"""
        cors_origins = config.get(
            "web.cors_origins", ["http://localhost:8127", "http://127.0.0.1:8127"]
        )
        logger.debug("配置 CORS: origins=%s", cors_origins)
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @staticmethod
    def _setup_auth_middleware(app: FastAPI, config: ConfigManager) -> None:
        """注册认证中间件（启动时确保默认凭证存在）。"""
        from crescent.web.auth import AuthMiddleware, ensure_default_credentials

        # 启动时确保默认凭证存在
        ensure_default_credentials(config)
        # 重新加载 auth_config（可能被初始化更新）
        auth_config = config.get("auth", {"enabled": False})
        # 传入 ConfigManager：中间件运行时动态读取 auth.enabled（修复 bug 5.11）
        app.add_middleware(AuthMiddleware, config_manager=config)
        logger.info("认证中间件已注册: enabled=%s", auth_config.get("enabled", False))

    @staticmethod
    def _setup_trace_middleware(app: FastAPI) -> None:
        """请求追踪中间件（最外层，为每个请求注入 trace_id）。

        注意：Starlette 中间件按 LIFO 顺序执行，后注册的先执行。
        """
        from crescent.web.middleware import TraceMiddleware

        app.add_middleware(TraceMiddleware)
        logger.info("请求追踪中间件已注册")

    @staticmethod
    def _mount_static(app: FastAPI) -> None:
        """挂载前端静态文件目录到 /static。"""
        from pathlib import Path

        static_dir = Path(__file__).resolve().parent / "static"
        app.mount("/static", StaticFiles(directory=str(static_dir), html=False), name="static")
        logger.debug("挂载静态文件: /static -> %s", static_dir)

    @staticmethod
    def _setup_ws_bridge(config: ConfigManager, event_bus: EventBus) -> WebSocketManager:
        """创建 WebSocketManager 并注册 EventBus → WebSocket 桥接。"""
        from crescent.web.websocket import WebSocketManager
        from crescent.web.ws_event_bridge import setup_ws_event_bridge

        ws_max_connections = config.get("ws.max_connections", 10)
        ws_manager = WebSocketManager(max_connections=ws_max_connections)
        setup_ws_event_bridge(event_bus, ws_manager)
        logger.info("WebSocket 桥接初始化完成: max_connections=%d", ws_max_connections)
        return ws_manager

    @staticmethod
    def _setup_exception_handlers(app: FastAPI) -> None:
        """注册全局异常处理器，统一错误响应格式。

        所有错误响应均为 {"error": 错误摘要, "detail": 面向用户的详情, "trace_id": 链路ID}，
        与 schemas.common.ErrorResponse 一致；前端优先展示 detail。
        """

        @app.exception_handler(HTTPException)
        async def http_exception_handler(request: Request, exc: HTTPException):
            detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
            headers = getattr(exc, "headers", None)
            return JSONResponse(
                status_code=exc.status_code,
                content={"error": detail, "detail": detail, "trace_id": get_trace_id() or ""},
                headers=headers,
            )

        @app.exception_handler(RequestValidationError)
        async def validation_exception_handler(request: Request, exc: RequestValidationError):
            # 提取首条可读错误信息，避免向用户暴露 loc/type 等校验细节
            first = exc.errors()[0] if exc.errors() else {}
            msg = first.get("msg", "请求参数校验失败")
            if msg.startswith("Value error, "):
                msg = msg[len("Value error, "):]
            return JSONResponse(
                status_code=422,
                content={
                    "error": "请求参数校验失败",
                    "detail": msg,
                    "trace_id": get_trace_id() or "",
                },
            )

        @app.exception_handler(Exception)
        async def unhandled_exception_handler(request: Request, exc: Exception):
            # 未预期异常不向客户端泄漏内部堆栈，完整信息仅记录日志（含 trace_id）
            logger.exception("未处理的异常: %s %s", request.method, request.url.path)
            return JSONResponse(
                status_code=500,
                content={
                    "error": "服务器内部错误",
                    "detail": "服务器内部错误，请稍后重试",
                    "trace_id": get_trace_id() or "",
                },
            )

    @staticmethod
    def _register_routers(app: FastAPI) -> None:
        """注册所有 API 路由模块（页面路由最后注册，避免被覆盖）。"""
        import importlib

        for module_path, attr_name, tag in _ROUTE_TABLE:
            module = importlib.import_module(module_path)
            router = getattr(module, attr_name)
            app.include_router(router)
            logger.debug("注册路由: %s", tag)
        logger.info("路由注册完成, 共 %d 个模块", len(_ROUTE_TABLE))

    @staticmethod
    def _setup_health_endpoint(app: FastAPI, config: ConfigManager) -> None:
        """注册健康检查端点（白名单，无需认证）。

        返回版本与 commit：update_worker 重启后靠它验证新版本已就绪。
        """

        @app.get("/api/health")
        async def health_check():
            from crescent import __version__
            from crescent.core.updater import current_commit

            return {"status": "ok", "version": __version__, "commit": current_commit()}

    @staticmethod
    def _setup_auth_endpoint(app: FastAPI, config: ConfigManager) -> None:
        """注册登录和密码修改端点（白名单，无需认证）。"""
        from crescent.web.auth import (
            authenticate,
            change_password,
            check_login_rate_limit,
            get_session_store,
            register_login_failure,
            reset_login_failures,
        )

        @app.post("/api/auth/login")
        async def login(body: LoginRequest, request: Request):
            auth_cfg = config.get("auth", {})
            client_ip = request.client.host if request.client else "unknown"

            # 登录频率限制 / 防爆破
            allowed, retry_after = check_login_rate_limit(client_ip)
            if not allowed:
                return JSONResponse(
                    status_code=429,
                    headers={"Retry-After": str(retry_after)},
                    content={
                        "success": False,
                        "error": "登录尝试过于频繁，请稍后再试",
                        "retry_after": retry_after,
                    },
                )

            token = authenticate(body.username, body.password, auth_cfg)
            if token:
                reset_login_failures(client_ip)
                # 是否强制修改密码
                must_change = auth_cfg.get("must_change_password", False)
                return {
                    "success": True,
                    "token": token,
                    "username": body.username,
                    "must_change_password": must_change,
                }

            register_login_failure(client_ip)
            return JSONResponse(
                status_code=401,
                content={"success": False, "error": "用户名或密码错误"},
            )

        @app.post("/api/auth/change-password")
        async def change_pwd(body: ChangePasswordRequest):
            auth_cfg = config.get("auth", {})
            success, result = change_password(body.old_password, body.new_password, auth_cfg)
            if success:
                # 更新配置中的密码哈希
                config.set("auth.password_hash", result)
                # 清除强制修改密码标记
                config.set("auth.must_change_password", False)
                config.save()
                # 撤销所有现有 session（强制重新登录）
                get_session_store().clear()
                return {"success": True}
            return JSONResponse(
                status_code=400,
                content={"success": False, "error": result},
            )

        @app.post("/api/auth/logout")
        async def logout(request: Request):
            """登出：撤销当前 session。"""
            from crescent.web.auth import get_session_store

            auth_header = request.headers.get("Authorization", "")
            if auth_header.startswith("Bearer "):
                token = auth_header[7:]
                get_session_store().revoke_session(token)
            return {"success": True}

        @app.get("/api/auth/status")
        async def auth_status():
            """返回认证启用状态（白名单接口，供前端决定是否需要登录）。"""
            return {"enabled": bool(config.get("auth", {}).get("enabled", False))}

    @staticmethod
    def _setup_websocket(app: FastAPI, ws_manager, config: ConfigManager) -> None:
        """注册 WebSocket 端点。"""
        import json

        @app.websocket("/ws")
        async def websocket_endpoint(websocket: WebSocket):
            # WebSocket 认证
            from crescent.web.auth import verify_ws_token

            ws_auth_config = config.get("auth", {"enabled": False})
            if not verify_ws_token(websocket, ws_auth_config):
                await websocket.close(code=4001, reason="Unauthorized")
                return

            conn_id = generate_id()
            connected = await ws_manager.connect(conn_id, websocket)
            if not connected:
                return
            try:
                while True:
                    data = await websocket.receive_text()
                    try:
                        message = json.loads(data)
                        await ws_manager.handle_message(conn_id, message)
                    except json.JSONDecodeError:
                        logger.warning("Invalid WebSocket message from %s", conn_id)
            except WebSocketDisconnect:
                await ws_manager.disconnect(conn_id)
            except Exception as e:
                logger.error("WebSocket error for %s: %s", conn_id, e)
                await ws_manager.disconnect(conn_id)
