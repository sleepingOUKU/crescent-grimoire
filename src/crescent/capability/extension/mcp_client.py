"""MCP Client — manages connections to external MCP servers.

Supports two transport modes:
- stdio: local process communication (command + args)
- streamable-http: remote HTTP server

The client discovers tools from MCP servers and provides a unified
interface for calling them.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

logger = logging.getLogger(__name__)

# Maximum result size from MCP tool calls (16 KB)
_MAX_MCP_RESULT_SIZE = 16 * 1024

# ── 调用失败自愈（call_tool）──
# 失败分两类，恢复动作不同：服务端明确报错（MCPError，连接是好的）→ 刷新方法清单；
# 传输层异常（连接已断）→ 重连（含重新发现）后重试一次。
# 两个冷却防止"服务器长时间不可用/模型反复调错方法"时把任务拖死：
# 重连要重起 stdio 子进程并等待连接超时（默认 30s），代价高；清单刷新只是一次
# tools/list 往返，代价低但也不该在每个参数错误上重复。
_RECONNECT_COOLDOWN_SECONDS = 30.0
_REFRESH_COOLDOWN_SECONDS = 10.0

#: MCP SDK 的异常（可选依赖，缺失时退化为"一律按传输层失败"处理）。
#: 注意不能用异常类型区分失败性质——SDK 文档明确 MCPError 同时表示
#: "error response / read timeout / connection closed"，必须看 code。
try:  # mcp 2.x
    from mcp.shared.exceptions import MCPError as _MCPError
except ImportError:  # mcp 1.x
    try:
        from mcp.shared.exceptions import McpError as _MCPError
    except ImportError:  # mcp 是可选依赖（pip install crescent[mcp]）
        _MCPError = None  # type: ignore[assignment,misc]

_MCP_ERRORS: tuple[type[BaseException], ...] = (_MCPError,) if _MCPError else ()

#: 连接被传输层关闭（dispatcher 用该 code 唤醒挂起请求）→ 值得重连。
_MCP_CODE_CONNECTION_CLOSED = -32000
#: 读超时 → 视为"工具慢/对端无响应"，与本地 wait_for 超时同策略：不重连。
_MCP_CODE_REQUEST_TIMEOUT = -32001

_FailureKind = Literal["", "method", "transport"]


def _mcp_error_code(exc: BaseException) -> int | None:
    """取 MCP 协议错误码（兼容 2.x ``.code`` 与 1.x ``.error.code``）。"""
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    error = getattr(exc, "error", None)
    nested = getattr(error, "code", None) if error is not None else None
    return nested if isinstance(nested, int) else None


def _mcp_error_message(exc: BaseException) -> str:
    """取 MCP 协议错误文本（兼容 2.x ``.message`` 与 1.x ``.error.message``）。"""
    message = getattr(exc, "message", None)
    if not message:
        error = getattr(exc, "error", None)
        message = getattr(error, "message", None) if error is not None else None
    return message or str(exc)


#: 失败文本的约定前缀。``MCPToolAdapter`` 只据此判定 ``success=False``（不解析文本），
#: 因此 call_tool 的**每一个**失败分支都必须带此前缀，否则调用失败会被上报成成功。
MCP_ERROR_MARK = "[MCP Error]"


def _as_mcp_error(text: str) -> str:
    """给失败文本补上约定前缀（已有则不重复加）。"""
    return text if text.startswith(MCP_ERROR_MARK) else f"{MCP_ERROR_MARK} {text}"


def _strip_mcp_error(text: str) -> str:
    """去掉内层失败前缀，避免拼进提示后出现两遍 ``[MCP Error]``。"""
    if text.startswith(MCP_ERROR_MARK):
        return text[len(MCP_ERROR_MARK) :].lstrip()
    return text


@dataclass
class _CallAttempt:
    """一次 MCP 调用的结果与失败分类。"""

    text: str
    failure: _FailureKind = ""
    #: 失败时使用的会话对象；用于识别"期间已被他人重连"（避免并发调用各自重连一次）
    session: Any | None = None


@dataclass
class MCPToolSchema:
    """Schema of a tool exposed by an MCP server."""

    server_name: str
    tool_name: str
    description: str
    input_schema: dict  # JSON Schema for input parameters


@dataclass
class MCPServerConfig:
    """Configuration for a single MCP server."""

    name: str
    # HTTP transport
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    # stdio transport
    command: str | None = None
    args: list[str] = field(default_factory=list)
    transport: str = "streamable-http"  # "streamable-http" | "stdio"
    # Optional
    timeout: int = 30
    env: dict[str, str] = field(default_factory=dict)
    # 单服务器启停开关；False 时 reload/connect 均跳过并断开既有连接
    enabled: bool = True


def _resolve_env_vars(value: str) -> str:
    """Resolve ${ENV_VAR} patterns in string values."""

    def replace(match):
        var_name = match.group(1)
        return os.environ.get(var_name, match.group(0))

    return re.sub(r"\$\{(\w+)\}", replace, value)


def _resolve_headers(headers: dict[str, str]) -> dict[str, str]:
    """Resolve environment variables in header values."""
    return {k: _resolve_env_vars(v) for k, v in headers.items()}


def _unwrap_exception(e: BaseException) -> str:
    """把 TaskGroup 的 ``BaseExceptionGroup`` 解包成根因文本（宿主任务失败路径用）。"""
    if isinstance(e, BaseExceptionGroup):
        return _unwrap_exception(e.exceptions[0])
    return f"{type(e).__name__}: {e}"


@dataclass
class _ConnectionHost:
    """单个 MCP server 的连接宿主任务及其握手/停止信号。

    ``task`` 是整个传输 + 会话生命周期的**唯一宿主**：CM 在其内部 ``__enter__``
    与 ``__exit__``，因此 anyio CancelScope 的簿记始终完整。其余代码只通过
    ``ready``（连接结果 Future）与 ``stop``（停止信号）与之交互，绝不跨任务退出
    CM。
    """

    task: asyncio.Task | None = None
    ready: asyncio.Future | None = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)


class MCPClient:
    """MCP Client — connects to configured MCP servers and manages tool discovery.

    Usage:
        client = MCPClient(config)
        await client.initialize()
        tools = client.list_tools()
        result = await client.call_tool("server_name", "tool_name", {"arg": "value"})
        await client.shutdown()
    """

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        """Initialize MCP client with configuration.

        Args:
            config: MCP configuration from global_config.json:
                {
                    "enabled": true,
                    "servers": {
                        "server_name": {
                            "url": "https://...",
                            "headers": {"Authorization": "Bearer ${API_KEY}"},
                            "transport": "streamable-http",
                            "timeout": 30
                        },
                        "local_server": {
                            "command": "python",
                            "args": ["-m", "mcp_server"],
                            "transport": "stdio"
                        }
                    }
                }
        """
        self._config = config or {}
        self._enabled = self._config.get("enabled", False)
        self._servers: dict[str, MCPServerConfig] = {}
        self._tools: dict[str, MCPToolSchema] = {}  # prefixed_name -> schema
        # “最后已知 schema”：与 _tools 不同，server 停用/断开后**不清理**，仅在其
        # 从配置中移除时清理。用于把「调用类型不存在」与「服务器已停用」区分开——
        # 后者要给 LLM 一个可自纠的明确原因，而不是笼统的 unknown tool。
        self._known_schemas: dict[str, MCPToolSchema] = {}
        self._sessions: dict[str, Any] = {}  # server_name -> session/client
        self._initialized = False
        # 每个 server 一个「宿主任务」：传输 + 会话 CM 完整生命周期都在该任务内进出
        # （anyio 铁律：谁进入谁退出）。连接期间还持有 (ready, stop) 两个事件。
        # 详见 §M-9 宿主任务模式：跨任务 __aexit__ 会让 anyio CancelScope 出账失败，
        # 遗留幽灵任务导致 _deliver_cancellation 永久自旋烧 CPU。
        self._host_tasks: dict[str, _ConnectionHost] = {}
        # 拓扑变更（连接/断开/整体 reload）串行锁，避免并发重连互相踩踏
        self._lock = asyncio.Lock()
        # 每 server 一把锁：call_tool 持有期间，断开/重连会等待在途调用结束（§M-1 竞态）
        self._server_locks: dict[str, asyncio.Lock] = {}
        # 自愈冷却截止时刻（monotonic 秒）：服务器持续不可用时避免每次调用都重连/重查
        self._reconnect_blocked_until: dict[str, float] = {}
        self._refresh_blocked_until: dict[str, float] = {}
        # 工具集变化回调：由工具层（bootstrap）接到 sync_mcp_tools，使自愈后注册表与新
        # 清单一致——否则会出现「mcp_tools 列出了新方法，但 mcp_call 说未注册」的死结。
        self._on_tools_changed: Callable[[], None] | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    def _server_lock(self, name: str) -> asyncio.Lock:
        lock = self._server_locks.get(name)
        if lock is None:
            lock = asyncio.Lock()
            self._server_locks[name] = lock
        return lock

    def update_config(self, config: dict[str, Any] | None) -> None:
        """热更新配置（不触发连接）；配合 reload()/connect_server() 使用。"""
        self._config = config or {}
        self._enabled = self._config.get("enabled", False)
        self._prune_known_schemas()

    def _prune_known_schemas(self) -> None:
        """清理「最后已知 schema」中已从配置移除的 server（停用的保留）。"""
        configured = set((self._config.get("servers") or {}).keys())
        if all(s.server_name in configured for s in self._known_schemas.values()):
            return
        self._known_schemas = {
            k: v for k, v in self._known_schemas.items() if v.server_name in configured
        }

    def set_tools_changed_callback(self, callback: Callable[[], None] | None) -> None:
        """注册"工具集发生变化"回调（工具层接 sync_mcp_tools）。

        仅在**客户端自行发现工具集变化**时触发（失败自愈路径）。配置驱动的重连
        （Web 路由）已显式调用 sync，不再重复触发。
        """
        self._on_tools_changed = callback

    def _notify_tools_changed(self) -> None:
        """通知工具层重同步注册表；回调异常不得影响调用结果。"""
        if self._on_tools_changed is None:
            return
        try:
            self._on_tools_changed()
        except Exception as e:  # 回调属旁路，失败只记日志
            logger.warning("MCP 工具集变化回调执行失败: %s", e)

    def _tools_signature(self) -> str:
        """当前工具集的指纹（名称 + 描述 + 入参 schema），用于判断清单是否真的变了。"""
        payload = json.dumps(
            sorted(
                [
                    k,
                    v.server_name,
                    v.tool_name,
                    v.description,
                    json.dumps(v.input_schema, sort_keys=True, ensure_ascii=False),
                ]
                for k, v in self._tools.items()
            ),
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode()).hexdigest()

    @staticmethod
    def _parse_server(name: str, cfg: dict[str, Any]) -> MCPServerConfig:
        """由单个 config 字典构造 MCPServerConfig。"""
        transport = cfg.get("transport", "stdio" if cfg.get("command") else "streamable-http")
        return MCPServerConfig(
            name=name,
            url=cfg.get("url"),
            headers=cfg.get("headers", {}),
            command=cfg.get("command"),
            args=cfg.get("args", []),
            transport=transport,
            timeout=cfg.get("timeout", 30),
            env=cfg.get("env", {}),
            enabled=cfg.get("enabled", True),
        )

    def _parse_server_configs(self) -> None:
        """Parse server configurations from config dict（整体替换，移除的 server 不再残留）。"""
        servers_config = self._config.get("servers", {}) or {}
        parsed: dict[str, MCPServerConfig] = {}
        for name, cfg in servers_config.items():
            if not isinstance(cfg, dict):
                continue
            parsed[name] = self._parse_server(name, cfg)
        self._servers = parsed
        self._prune_known_schemas()

    async def initialize(self) -> list[MCPToolSchema]:
        """Connect to all configured MCP servers and discover their tools.

        Returns:
            List of all discovered tool schemas.
        """
        if not self._enabled:
            logger.info("MCP client is disabled")
            return []

        all_tools = await self.reload()
        logger.info(
            "MCP client initialized: %d tools from %d servers", len(all_tools), len(self._sessions)
        )
        return all_tools

    async def reload(self) -> list[MCPToolSchema]:
        """重读配置并重建全部连接（热重载入口）。

        - `enabled=false`：断开全部并清空工具；
        - 已移除的 server：断开并注销工具；
        - 其余 server 全部重连（保证 headers/env/timeout 等改动生效）。

        Returns:
            重建后所有可用工具 schema。
        """
        async with self._lock:
            # 显式重载清空自愈冷却：用户操作不应被自动重试的退避挡住
            self._reconnect_blocked_until.clear()
            self._refresh_blocked_until.clear()
            if not self._enabled:
                for name in list(self._sessions):
                    async with self._server_lock(name):
                        await self._teardown_server(name)
                self._servers = {}
                self._known_schemas = {}
                self._initialized = True
                logger.info("MCP 已禁用：所有连接与工具已清理")
                return []

            self._parse_server_configs()
            if not self._servers:
                logger.info("No MCP servers configured")
                # 仍要清掉可能残留的旧连接
                for name in list(self._sessions):
                    async with self._server_lock(name):
                        await self._teardown_server(name)
                self._initialized = True
                return []

            # 断开已从配置移除或已停用的 server
            for name in list(self._sessions):
                cfg = self._servers.get(name)
                if cfg is None or not cfg.enabled:
                    async with self._server_lock(name):
                        await self._teardown_server(name)

            all_tools: list[MCPToolSchema] = []
            for name, server_config in self._servers.items():
                if not server_config.enabled:
                    logger.info("MCP server '%s' is disabled, skip", name)
                    continue
                try:
                    tools = await self._connect_server_locked(name, server_config)
                    all_tools.extend(tools)
                    logger.info("MCP server '%s': discovered %d tools", name, len(tools))
                except Exception as e:
                    logger.warning("Failed to connect to MCP server '%s': %s", name, e)

            self._initialized = True
            return all_tools

    async def _connect_server_locked(
        self,
        name: str,
        config: MCPServerConfig,
    ) -> list[MCPToolSchema]:
        """连接（或重连）单个 server，调用方须已持有拓扑锁。"""
        async with self._server_lock(name):
            # 先断开旧连接（等待在途调用结束）并清理旧工具
            await self._teardown_server(name)
            self._servers[name] = config
            return await self._connect_server(name, config)

    async def connect_server(
        self,
        name: str,
        config: MCPServerConfig | None = None,
    ) -> list[MCPToolSchema]:
        """连接（或重连）单个 server 并发现工具。

        Args:
            name: server 名称。
            config: 显式配置；为 None 时从当前 ``self._config`` 解析。
        """
        async with self._lock:
            if config is None:
                self._parse_server_configs()
                config = self._servers.get(name)
            if config is None:
                logger.warning("MCP server '%s' 无配置，无法连接", name)
                return []
            if not config.enabled:
                logger.info("MCP server '%s' 已停用，跳过连接", name)
                return []

            tools = await self._connect_server_locked(name, config)
            self._initialized = True
            # 显式重连（Web 路由/用户操作）不受自愈冷却限制
            self._reconnect_blocked_until.pop(name, None)
            self._refresh_blocked_until.pop(name, None)
            return tools

    async def disconnect_server(self, name: str) -> None:
        """断开单个 server 并注销其工具。"""
        async with self._lock:
            async with self._server_lock(name):
                await self._teardown_server(name)
                self._servers.pop(name, None)

    async def _teardown_server(self, name: str) -> None:
        """关闭 session + transport 并移除该 server 的工具（调用方须持有 server 锁）。

        宿主任务模式：会话与传输 CM 的退出**完全由宿主任务负责**，本方法只发停止
        信号并等宿主自行退出（谁进入谁退出）。此处**不得**再调 ``session.__aexit__``：
        那是在另一个任务里退出会话，会触发 SDK TaskGroup 的双重退出错误。
        """
        self._sessions.pop(name, None)
        await self._stop_host(name)
        logger.debug("MCP server '%s' disconnected", name)
        # 移除该 server 的工具
        self._tools = {k: v for k, v in self._tools.items() if v.server_name != name}

    async def _stop_host(self, name: str) -> None:
        """向宿主任务发停止信号并等待其退出（必须用 ``asyncio.wait``，非 ``wait_for``）。

        ``asyncio.wait_for`` 超时会 cancel 宿主任务，把外层取消注回 anyio scope，
        正是 M-9 的病灶；``asyncio.wait`` 超时只放弃等待，宿主任务由 httpx 自身超时
        兜底自行退出，anyio 簿记仍能走完。
        """
        host = self._host_tasks.pop(name, None)
        if host is None:
            return
        host.stop.set()
        task = host.task
        if task is not None and not task.done():
            try:
                await asyncio.wait([task], timeout=15)
            except Exception as e:  # noqa: BLE001
                logger.debug("Error waiting MCP host '%s' to stop: %s", name, e)

    async def _connect_server(self, name: str, config: MCPServerConfig) -> list[MCPToolSchema]:
        """连接单个 MCP server 并发现工具（宿主任务模式，见 §M-9）。

        连接过程交给一个**独立宿主任务**执行：传输 + 会话 CM 都由该任务进入与退出，
        从而满足 anyio「谁进入谁退出」的约束。本方法只等待握手结果 Future，不再
        用 ``asyncio.wait_for`` 包裹 CM 进入过程（那会把 CM 放进内层任务，导致后续
        跨任务退出、幽灵任务与取消风暴）。
        """
        try:
            import mcp  # noqa: F401
        except ImportError:
            logger.error("MCP SDK not installed. Install with: pip install mcp")
            return []

        # 同一 server 不应有两个宿主并存：先停掉旧的（正常情况下已被 _teardown_server 清理）
        await self._stop_host(name)

        # stdio 需要命令，http 需要 url；缺一即视为配置错误，不建宿主
        if not (config.transport == "stdio" and config.command) and not (
            config.transport == "streamable-http" and config.url
        ):
            logger.warning(
                "MCP server '%s': invalid config (need url for http or command for stdio)", name
            )
            return []

        loop = asyncio.get_running_loop()
        host = _ConnectionHost(ready=loop.create_future())
        self._host_tasks[name] = host
        host.task = asyncio.create_task(
            self._connection_main(name, config, host.ready, host.stop),
            name=f"mcp-host-{name}",
        )
        try:
            status, payload = await host.ready
        except asyncio.CancelledError:
            # 外层被取消（如 reload 并发/停机）：先收拾宿主再让取消继续传播
            await self._stop_host(name)
            raise

        if status == "ok":
            self._sessions[name] = payload
            tools = await self._discover_tools(name, payload)
            return tools

        logger.warning("Failed to connect MCP '%s': %s", name, payload)
        await self._stop_host(name)
        return []

    async def _connection_main(
        self,
        name: str,
        config: MCPServerConfig,
        ready: asyncio.Future,
        stop: asyncio.Event,
    ) -> None:
        """连接宿主任务：在**本任务内**完整进出传输 + 会话 CM，直到收到停止信号。

        **不使用任何外层超时原语包裹 CM 进入/``initialize``**：
        mcp 2.x 的 ``ClientSession.__aenter__`` / ``streamable_http_client`` 会进入
        各自的 anyio TaskGroup，而 ``initialize`` 内部（dispatcher）又层层进入
        ``fail_after`` / ``move_on_after`` scope。无论是 ``asyncio.wait_for`` 还是
        同一任务内的 ``move_on_after``/``asyncio.timeout``，只要取消落在这些已进入
        的 scope 上（超时或半途取消），就会触发 SDK 注释里明写的 "exited non-innermost
        cancel scope" / "Attempted to exit cancel scope in a different task"，
        进而遗留幽灵任务与取消风暴（M-9）。连接超时改由传输自身承担：

        - HTTP：``create_mcp_http_client`` 的 httpx 连接/写/pool 超时（默认 30s，
          这里传 ``config.timeout``）——连接不通由 httpx 自己抛 ``ConnectError``；
        - stdio：子进程启动本身很快，随后 ``session.initialize`` 走内存流，由
          SDK dispatcher 的请求超时兜底。

        传输与会话都挂在同一个 ``AsyncExitStack`` 上并用 ``async with`` 持有，
        保证退出严格 LIFO（会话先退、传输后退）且在同一任务内完成。
        """
        from contextlib import AsyncExitStack

        from mcp import ClientSession

        session: Any | None = None
        try:
            async with AsyncExitStack() as stack:
                read, write = await self._open_transport(stack, config)
                session = await stack.enter_async_context(ClientSession(read, write))

                await session.initialize()
                self._sessions[name] = session
                self._set_ready(ready, ("ok", session))
                await stop.wait()
                # 退出 async with：会话与传输在宿主任务内 LIFO 退出
        except asyncio.CancelledError:
            raise
        except BaseException as e:  # noqa: BLE001 —— 失败必须回传，不能让任务静默死掉
            self._set_ready(ready, ("fail", _unwrap_exception(e)))
        finally:
            self._sessions.pop(name, None)
            if not ready.done():
                self._set_ready(ready, ("fail", "connection host exited unexpectedly"))

    @staticmethod
    def _set_ready(ready: asyncio.Future, payload: tuple) -> None:
        """安全地填充握手 Future（已取消/已完成则忽略）。"""
        if ready.done():
            return
        try:
            ready.set_result(payload)
        except asyncio.InvalidStateError:
            pass

    async def _open_transport(self, stack: Any, config: MCPServerConfig):
        """在传入的 ExitStack 上进入传输，返回 ``(read, write)``（宿主任务内调用）。"""
        if config.transport == "stdio" and config.command:
            env = {**os.environ, **config.env} if config.env else None
            return await stack.enter_async_context(
                self._create_stdio_transport([config.command] + config.args, env)
            )
        resolved_headers = _resolve_headers(config.headers)
        return await stack.enter_async_context(
            self._create_http_transport(config.url, resolved_headers, config.timeout)
        )

    @contextlib.asynccontextmanager
    async def _create_stdio_transport(self, command: list[str], env: dict | None):
        """stdio 传输（仅限宿主任务内进出）。"""
        from mcp.client.stdio import StdioServerParameters, stdio_client

        params = StdioServerParameters(
            command=command[0],
            args=command[1:],
            env=env,
        )
        async with stdio_client(params) as (read, write):
            yield read, write

    @contextlib.asynccontextmanager
    async def _create_http_transport(self, url: str, headers: dict[str, str], timeout: int):
        """HTTP 传输（仅限宿主任务内进出）。

        mcp 2.x：``streamable_http_client(url)``，headers/超时经 ``create_mcp_http_client``
        传入；该 http client 与传输 CM 同属一个 ExitStack，全部在宿主任务内进出。
        显式自建 client（而非依赖 SDK 默认）以便把 ``config.timeout`` 落到
        httpx 连接超时上，替代已废弃的 ``asyncio.wait_for`` 外层超时。
        """
        from contextlib import AsyncExitStack

        from mcp.client.streamable_http import streamable_http_client  # mcp >= 2.0
        from mcp.shared._httpx_utils import MCP_DEFAULT_TIMEOUT, create_mcp_http_client, httpx2

        effective = timeout or MCP_DEFAULT_TIMEOUT
        async with AsyncExitStack() as stack:
            http_client = await stack.enter_async_context(
                create_mcp_http_client(
                    headers=headers or None,
                    timeout=httpx2.Timeout(effective, read=effective),
                )
            )
            streams = await stack.enter_async_context(
                streamable_http_client(url, http_client=http_client)
            )
            yield streams[0], streams[1]

    @staticmethod
    def _tool_input_schema(tool) -> dict:
        """兼容 mcp 1.x (`inputSchema`) 与 2.x (`input_schema`) 的入参 schema 字段。"""
        schema = getattr(tool, "inputSchema", None)
        if schema is None:
            schema = getattr(tool, "input_schema", None)
        return schema if isinstance(schema, dict) else {}

    async def _discover_tools(self, server_name: str, session) -> list[MCPToolSchema]:
        """Discover tools from a connected MCP server session."""
        try:
            result = await session.list_tools()
            tools: list[MCPToolSchema] = []

            # 先清掉本 server 的旧条目：原地刷新时 server 已删除的方法不会被本次返回，
            # 不清理就会留下陈旧方法（模型照着旧清单调用必然失败）。
            self._tools = {k: v for k, v in self._tools.items() if v.server_name != server_name}

            for tool in result.tools:
                prefixed_name = f"mcp_{server_name}_{tool.name}"
                schema = MCPToolSchema(
                    server_name=server_name,
                    tool_name=tool.name,
                    description=getattr(tool, "description", None) or "",
                    input_schema=self._tool_input_schema(tool),
                )
                self._tools[prefixed_name] = schema
                self._known_schemas[prefixed_name] = schema
                tools.append(schema)

            return tools
        except Exception as e:
            logger.warning("Failed to discover tools from MCP '%s': %s", server_name, e)
            return []

    async def call_tool(self, prefixed_name: str, arguments: dict) -> str:
        """Call a tool on an MCP server（含失败自愈，见 §失败自愈）。

        Args:
            prefixed_name: Tool name with server prefix (e.g., "mcp_servername_toolname")
            arguments: Tool arguments as a dict

        Returns:
            Tool result as a string.
        """
        schema = self._tools.get(prefixed_name)
        if not schema:
            # 曾发现过但当前不在可用集合里：给出状态原因，别让模型读成"方法不存在"
            known = self._known_schemas.get(prefixed_name)
            if known is not None:
                return _as_mcp_error(
                    f"MCP 方法 '{prefixed_name}' 当前不可用"
                    f"（服务器 '{known.server_name}' 未连接或已停用）。"
                    "可用 mcp_servers 查看服务器状态，或在能力页手动重连。"
                )
            return _as_mcp_error(f"未知的 MCP 方法 '{prefixed_name}'")

        server_name = schema.server_name
        attempt = await self._invoke_once(schema, arguments)

        # 传输层断开 → 重连（含重新发现）后重试一次
        if attempt.failure == "transport":
            reason = await self._recover_server(server_name, attempt.session)
            if reason:
                return _as_mcp_error(
                    f"MCP 服务器 '{server_name}' 不可用（{reason}）。"
                    "可用 mcp_servers 查看服务器状态，或在能力页手动重连。"
                    f"原始错误：{_strip_mcp_error(attempt.text)}"
                )
            retry = await self._invoke_once(schema, arguments)
            if retry.failure == "transport":
                return _as_mcp_error(
                    f"MCP 服务器 '{server_name}' 连接异常（自动重连后仍失败）。"
                    "可用 mcp_servers 查看服务器状态，或在能力页手动重连。"
                    f"原始错误：{_strip_mcp_error(retry.text)}"
                )
            attempt = retry

        # 服务端明确报错 → 连接是好的，但本地方法清单可能已过期（增删/改名/schema 变更）。
        # 原地刷新一次并据此改写提示：清单确实变了就让模型重查；没变则原样回灌（属参数问题）。
        if attempt.failure == "method":
            changed = await self._refresh_server_tools(server_name)
            if changed:
                return _as_mcp_error(
                    f"MCP 服务器 '{server_name}' 的方法清单已变化"
                    "（本地缓存已过期），你手上的「调用类型/调用参数」可能已失效。"
                    f"请重新调用 mcp_tools(server='{server_name}') 取最新清单后再试。"
                    f"服务端原始错误：{_strip_mcp_error(attempt.text)}"
                )
        return attempt.text

    async def try_reconnect(self, server_name: str) -> bool:
        """server 不在连接态时尝试重连（带冷却），返回最终是否可用。

        供工具层在"未连接"分支上主动自愈：否则一次连接失败会让该服务器在此后
        每次调用都被直接拒绝，直到用户手动重连或重启进程。
        """
        if self.is_connected(server_name):
            return True
        if self.get_server_enabled(server_name) is not True:
            return False
        reason = await self._recover_server(server_name, self._sessions.get(server_name))
        return not reason and self.is_connected(server_name)

    async def _invoke_once(self, schema: MCPToolSchema, arguments: dict) -> _CallAttempt:
        """执行一次调用并分类失败：'' 成功 / 'method' 服务端报错 / 'transport' 连接异常。"""
        server_name = schema.server_name
        prefixed_name = f"mcp_{server_name}_{schema.tool_name}"
        # 持有该 server 的锁：断开/重连会等待本次调用结束，避免在途 session 被抽走
        async with self._server_lock(server_name):
            session = self._sessions.get(server_name)
            if not session:
                return _CallAttempt(
                    text=_as_mcp_error(f"MCP 服务器 '{server_name}' 未连接"),
                    failure="transport",
                )

            server_cfg = self._servers.get(server_name)
            timeout = server_cfg.timeout if server_cfg and server_cfg.timeout else 60

            try:
                result = await asyncio.wait_for(
                    session.call_tool(schema.tool_name, arguments=arguments),
                    timeout=timeout,
                )

                # Format result content
                content_parts = []
                for item in getattr(result, "content", None) or []:
                    if getattr(item, "text", None) is not None:
                        content_parts.append(item.text)
                    elif getattr(item, "data", None) is not None:
                        content_parts.append(str(item.data))
                    else:
                        content_parts.append(str(item))

                # mcp 2.x 可能只给 structured_content（无文本块）时兜底序列化
                if not content_parts:
                    structured = getattr(result, "structured_content", None)
                    if structured is not None:
                        content_parts.append(json.dumps(structured, ensure_ascii=False))

                output = "\n".join(content_parts)

                # Truncate if too large
                if len(output) > _MAX_MCP_RESULT_SIZE:
                    output = (
                        output[:_MAX_MCP_RESULT_SIZE]
                        + f"\n\n[MCP result truncated: {len(output)} chars total]"
                    )

                # 兼容 mcp 1.x 的 isError 与 2.x 的 is_error
                is_error = getattr(result, "is_error", None)
                if is_error is None:
                    is_error = getattr(result, "isError", False)
                if is_error:
                    return _CallAttempt(text=f"[MCP Error] {output}", failure="method")
                return _CallAttempt(text=output)

            except TimeoutError:
                # 工具自身慢，不代表连接坏了：不触发重连（否则慢工具会导致重连风暴）。
                # 若超时确实把流留在了错位状态，后续调用会以传输层异常暴露并自愈。
                return _CallAttempt(
                    text=_as_mcp_error(f"MCP 方法调用超时（{timeout}s）：{prefixed_name}")
                )
            except _MCP_ERRORS as e:
                message = _mcp_error_message(e)
                code = _mcp_error_code(e)
                if code == _MCP_CODE_CONNECTION_CLOSED:
                    return _CallAttempt(
                        text=_as_mcp_error(f"MCP 连接已关闭：{prefixed_name}: {message}"),
                        failure="transport",
                        session=session,
                    )
                if code == _MCP_CODE_REQUEST_TIMEOUT:
                    # 与本地超时同策略：不重连（对端可能只是慢，重连代价更高）
                    return _CallAttempt(
                        text=_as_mcp_error(f"MCP 方法调用超时：{prefixed_name}: {message}")
                    )
                # 服务端返回的业务错误（-32601/-32602/-32603 等）：连接完好，
                # 但本地方法清单可能已过期 → 交由 call_tool 刷新后再定夺
                return _CallAttempt(text=f"[MCP Error] {message}", failure="method")
            except Exception as e:
                # 其余异常（流已关闭/中断、协议校验失败等）一律视为"本会话状态不可信"
                return _CallAttempt(
                    text=_as_mcp_error(f"MCP 调用失败：{prefixed_name}: {e}"),
                    failure="transport",
                    session=session,
                )

    async def _recover_server(self, server_name: str, failed_session: Any) -> str:
        """重连（含重新发现）并重同步注册表。

        限频依据是「该 server 最近一次传输层失败的时刻」而非"上次重连是否成功"：
        对"能连上、但每次调用都断"的 flaky 服务器（尤其 stdio 子进程），若只在重连
        失败时限频，就会变成每次调用都重起一次进程 + 等一次连接超时。

        Returns:
            空串表示可以继续重试；否则返回不可恢复的简短原因（供调用方拼装提示）。
        """
        # 并发调用各自重连没有意义：期间若已有他人换上了可用会话，直接用它重试
        current = self._sessions.get(server_name)
        if current is not None and current is not failed_session:
            return ""

        now = time.monotonic()
        blocked_until = self._reconnect_blocked_until.get(server_name, 0.0)
        if now < blocked_until:
            return f"连接反复异常，{int(blocked_until - now) + 1} 秒内不再自动重试"

        logger.info("MCP 服务器 '%s' 连接异常，尝试自动重连", server_name)
        try:
            tools = await self.connect_server(server_name)
        except Exception as e:
            logger.warning("MCP 服务器 '%s' 自动重连失败: %s", server_name, e)
            tools = []
        # 记账放在重连之后：connect_server 是显式入口、会清掉冷却，自愈路径必须重新
        # 记账，否则"重连成功但调用又断"的 flaky 服务器会每次调用都重连一次。
        self._reconnect_blocked_until[server_name] = time.monotonic() + _RECONNECT_COOLDOWN_SECONDS

        if not tools and self._sessions.get(server_name) is None:
            return "自动重连失败"

        logger.info("MCP 服务器 '%s' 自动重连成功，发现 %d 个方法", server_name, len(tools))
        # 重连可能带出新工具集；注册表必须同步，否则 mcp_tools 与 mcp_call 会不一致
        self._notify_tools_changed()
        return ""

    async def _refresh_server_tools(self, server_name: str) -> bool:
        """原地重新发现该 server 的工具（不重连）。

        Returns:
            工具集是否真的发生了变化（决定错误提示是"清单已更新"还是"参数不对"）。
        """
        now = time.monotonic()
        blocked_until = self._refresh_blocked_until.get(server_name, 0.0)
        if now < blocked_until:
            return False

        before = self._tools_signature()
        async with self._server_lock(server_name):
            session = self._sessions.get(server_name)
            if session is None:
                return False
            await self._discover_tools(server_name, session)
        changed = self._tools_signature() != before
        if changed:
            logger.info("MCP 服务器 '%s' 的方法清单已变化，注册表需重同步", server_name)
            self._notify_tools_changed()
        # 冷却只针对"无变化"的重复刷新（参数错误场景），真实变化应立即可再检测
        self._refresh_blocked_until[server_name] = now + _REFRESH_COOLDOWN_SECONDS
        return changed

    def list_tools(self) -> list[MCPToolSchema]:
        """Return all discovered tool schemas."""
        return list(self._tools.values())

    def get_sessions(self) -> dict[str, Any]:
        """公开：返回已连接会话的只读视图。"""
        return dict(self._sessions)

    def get_servers(self) -> dict[str, MCPServerConfig]:
        """公开：返回服务器配置的只读视图。"""
        return dict(self._servers)

    def get_tool_schema(self, prefixed_name: str) -> MCPToolSchema | None:
        """Get a specific tool schema by prefixed name."""
        return self._tools.get(prefixed_name)

    def get_known_tool_schema(self, prefixed_name: str) -> MCPToolSchema | None:
        """按调用类型取 schema：当前可用优先，回退「最后已知」。

        回退分支服务于报错定位——server 停用/断开后 ``_tools`` 已无该工具，
        但仍能据此告出「属于哪个 server、该 server 当前什么状态」。
        """
        return self._tools.get(prefixed_name) or self._known_schemas.get(prefixed_name)

    def resolve_server(self, prefixed_name: str) -> str | None:
        """调用类型 → server 名（未知名返回 None）。"""
        schema = self.get_known_tool_schema(prefixed_name)
        return schema.server_name if schema else None

    def is_connected(self, server_name: str) -> bool:
        """该 server 当前是否有活跃会话。"""
        return server_name in self._sessions

    def get_server_enabled(self, server_name: str) -> bool | None:
        """配置中该 server 的启停开关；未配置该 server 时返回 None。

        以原始配置为准而非 ``_servers``：停用走 ``disconnect_server``，会把它从
        ``_servers`` 摘掉，而配置里仍保留 ``enabled=false``。
        """
        cfg = (self._config.get("servers") or {}).get(server_name)
        if not isinstance(cfg, dict):
            return None
        return bool(cfg.get("enabled", True))

    def list_servers_state(self) -> list[dict[str, Any]]:
        """各 server 概览（名称/传输/启停/连接/工具数），含已停用的 server。

        停用或未连上的 server 用「最后已知工具数」，便于判断它是否有过工具、
        而不是笼统显示 0。
        """
        live_counts: dict[str, int] = {}
        for schema in self._tools.values():
            live_counts[schema.server_name] = live_counts.get(schema.server_name, 0) + 1
        known_counts: dict[str, int] = {}
        for schema in self._known_schemas.values():
            known_counts[schema.server_name] = known_counts.get(schema.server_name, 0) + 1

        states: list[dict[str, Any]] = []
        for name, cfg in (self._config.get("servers") or {}).items():
            if not isinstance(cfg, dict):
                continue
            connected = self.is_connected(name)
            states.append(
                {
                    "name": name,
                    "transport": cfg.get("transport")
                    or ("stdio" if cfg.get("command") else "streamable-http"),
                    "enabled": bool(cfg.get("enabled", True)),
                    "connected": connected,
                    "tool_count": live_counts.get(name, 0)
                    if connected
                    else known_counts.get(name, 0),
                }
            )
        return states

    async def shutdown(self) -> None:
        """Disconnect from all MCP servers（session + transport）。"""
        async with self._lock:
            for name in list(self._sessions):
                async with self._server_lock(name):
                    await self._teardown_server(name)

            # 保险：清理没有 session 的残留宿主（连接中途失败/未完成等）
            for name in list(self._host_tasks):
                await self._stop_host(name)

            self._sessions.clear()
            self._tools.clear()
            self._known_schemas.clear()
            self._servers.clear()
            self._initialized = False
        logger.info("MCP client shut down")
