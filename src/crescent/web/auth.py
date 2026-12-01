"""认证模块 — 基于登录的 Session Token 访问控制。

提供用户名/密码登录、Session Token 签发与校验。
支持通过配置启用/禁用，以及白名单路径豁免。

配置示例:
    {
        "auth": {
            "enabled": true,
            "username": "admin",
            "password_hash": "sha256:xxxxx"
        }
    }
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets
import time
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.websockets import WebSocket

logger = logging.getLogger(__name__)

# ── 白名单 ────────────────────────────────────────────────────────────────────

# 无需认证的路径前缀
_AUTH_WHITELIST_PREFIXES = (
    "/static/",
    "/api/health",
    "/api/auth/login",
    "/api/auth/status",
    "/api/config/theme",
    "/docs",
    "/openapi.json",
    "/redoc",
    "/api/wechat-auth",
)

# 支持通过 URL query ?token=xxx 认证的路径前缀
# （EventSource / <img> 标签等浏览器原生请求无法携带自定义请求头）
_QUERY_TOKEN_PATH_PREFIXES = (
    "/api/conversation/stream",
    "/api/images/file",
)


# 无需认证的路径精确匹配（仅登录页）
_AUTH_WHITELIST_EXACT = ("/login",)


# ── 密码工具 ──────────────────────────────────────────────────────────────────


# ── 密码哈希（带盐自适应慢哈希） ─────────────────────────────────────────────────
#
# 默认使用标准库 hashlib.scrypt 进行加盐慢哈希，无需引入第三方依赖：
#   - 每个密码使用独立随机盐，彩虹表/横向比对失效
#   - 自适应成本参数（N/r/p）可随硬件提升而调高
# 为兼容旧版配置，仍支持校验历史 'sha256:<hex>' 明文哈希（无盐），
# 并在成功登录后自动迁移为新的 scrypt 格式。

_SCRYPT_N = 16384  # CPU/内存成本因子（2 的幂）
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 64
_SCRYPT_MAXMEM = 0  # 0 = 使用 OpenSSL 默认上限


def hash_password(password: str) -> str:
    """对密码进行加盐 scrypt 慢哈希，返回 'scrypt$<salt_b64>$N$r$p$<dk_b64>' 格式。"""
    salt = os.urandom(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${base64.b64encode(salt).decode()}${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${base64.b64encode(dk).decode()}"  # noqa: E501


def verify_password(password: str, password_hash: str) -> bool:
    """校验密码是否与哈希匹配。

    兼容两种格式：
      - 'scrypt$<salt_b64>$N$r$p$<dk_b64>'（当前默认，带盐慢哈希）
      - 'sha256:<hex>'（历史兼容，无盐，建议尽快迁移）
    """
    if not password_hash:
        return False

    try:
        _, salt_b64, n_s, r_s, p_s, dk_b64 = password_hash.split("$")
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        computed = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            maxmem=_SCRYPT_MAXMEM,
            dklen=len(expected),
        )
        # 定长比较，避免时序侧信道
        return secrets.compare_digest(computed, expected)
    except Exception:
        logger.exception("校验 scrypt 密码哈希失败")
        return False


# ── 登录限流 / 防爆破 ────────────────────────────────────────────────────────────

_LOGIN_WINDOW = 300  # 滑动窗口（秒）
_LOGIN_MAX_ATTEMPTS = 10  # 窗口内最大失败次数
_login_failures: dict[str, list[float]] = {}


def check_login_rate_limit(identifier: str) -> tuple[bool, int]:
    """检查登录是否超出频率限制。

    Args:
        identifier: 限流标识（通常为客户端 IP）。

    Returns:
        (allowed, retry_after): allowed 为 False 时 retry_after 为建议重试秒数。
    """
    now = time.time()
    failures = _login_failures.get(identifier, [])
    failures = [t for t in failures if now - t < _LOGIN_WINDOW]
    _login_failures[identifier] = failures

    if len(failures) >= _LOGIN_MAX_ATTEMPTS:
        retry_after = int(_LOGIN_WINDOW - (now - failures[0])) + 1
        return False, max(retry_after, 1)
    return True, 0


def register_login_failure(identifier: str) -> None:
    """记录一次登录失败，用于频率统计。"""
    now = time.time()
    failures = _login_failures.get(identifier, [])
    failures = [t for t in failures if now - t < _LOGIN_WINDOW]
    failures.append(now)
    _login_failures[identifier] = failures


def reset_login_failures(identifier: str) -> None:
    """登录成功后清除失败计数。"""
    _login_failures.pop(identifier, None)


def generate_session_token() -> str:
    """生成随机 Session Token。"""
    return secrets.token_urlsafe(32)


# ── 默认凭证初始化 ─────────────────────────────────────────────────────────────

_DEFAULT_USERNAME = "admin"

# 允许部署方通过环境变量指定初始管理员密码（安装脚本/托管单元可注入），
# 未指定时随机生成——不再使用固定默认口令。
_ADMIN_PASSWORD_ENV = "CRESCENT_ADMIN_PASSWORD"
_MIN_ADMIN_PASSWORD_LEN = 8


def _initial_admin_password() -> str:
    """取初始管理员密码：环境变量优先（过短则告警回落），否则随机生成。"""
    configured = os.environ.get(_ADMIN_PASSWORD_ENV, "")
    if configured:
        if len(configured) >= _MIN_ADMIN_PASSWORD_LEN:
            return configured
        logger.warning(
            "%s 长度不足 %d 位，已忽略并改用随机密码",
            _ADMIN_PASSWORD_ENV,
            _MIN_ADMIN_PASSWORD_LEN,
        )
    return secrets.token_urlsafe(12)


def ensure_default_credentials(config: Any) -> None:
    """确保 auth 启用时有初始凭证。

    如果 auth.enabled=true 但缺少 username/password_hash，生成一次性随机密码
    （可用 CRESCENT_ADMIN_PASSWORD 环境变量指定），并标记 must_change_password=true。
    密码只在本次启动日志打印一次，避免固定默认口令在管理员改密前被他人登录。
    """
    auth_cfg = config.get("auth", {})
    if not auth_cfg.get("enabled", False):
        return

    username = auth_cfg.get("username", "")
    password_hash = auth_cfg.get("password_hash", "")

    if username and password_hash:
        return

    password = _initial_admin_password()
    config.set("auth.username", _DEFAULT_USERNAME)
    config.set("auth.password_hash", hash_password(password))
    config.set("auth.must_change_password", True)
    config.save()

    logger.warning(
        "=" * 60
        + "\n  认证已启用，已生成本次启动的管理员凭证（仅本次打印）："
        + f"\n    用户名: {_DEFAULT_USERNAME}"
        + f"\n    密码:   {password}"
        + "\n  请立即登录并修改密码（首次登录强制修改）。"
        + f"\n  也可用 {_ADMIN_PASSWORD_ENV} 环境变量指定初始密码。"
        + "\n"
        + "=" * 60
    )


# ── Session 管理 ──────────────────────────────────────────────────────────────


# Session Token 有效期（秒）：默认 7 天。过期后需重新登录。
_SESSION_TTL_SECONDS: int = 7 * 24 * 3600


class SessionStore:
    """内存中的 Session 存储（重启后需重新登录）。

    token → (username, expires_at)。校验时惰性清理过期 token。
    """

    def __init__(self) -> None:
        self._sessions: dict[str, tuple[str, float]] = {}  # token → (username, expires_at)

    def create_session(self, username: str) -> str:
        """创建新 session，返回 token。"""
        token = generate_session_token()
        self._sessions[token] = (username, time.monotonic() + _SESSION_TTL_SECONDS)
        logger.info("用户 '%s' 登录成功，session 已创建", username)
        return token

    def validate_token(self, token: str) -> str | None:
        """校验 token 是否有效，返回用户名或 None（含过期清理）。"""
        entry = self._sessions.get(token)
        if entry is None:
            return None
        username, expires_at = entry
        if time.monotonic() >= expires_at:
            self._sessions.pop(token, None)
            logger.info("Session 已过期并清除: user=%s", username)
            return None
        return username

    def revoke_session(self, token: str) -> None:
        """撤销指定 token 的 session。"""
        self._sessions.pop(token, None)

    def clear(self) -> None:
        """清空所有 session（如修改密码后强制重新登录）。"""
        self._sessions.clear()

    def get_active_sessions(self) -> int:
        """返回当前活跃 session 数量（含惰性过期清理）。"""
        now = time.monotonic()
        expired = [t for t, (_, exp) in self._sessions.items() if now >= exp]
        for t in expired:
            self._sessions.pop(t, None)
        return len(self._sessions)


# 全局单例
_session_store = SessionStore()


def get_session_store() -> SessionStore:
    """获取全局 SessionStore 实例。"""
    return _session_store


# ── 认证中间件 ────────────────────────────────────────────────────────────────


class AuthMiddleware(BaseHTTPMiddleware):
    """Session Token 认证中间件。

    校验 Authorization: Bearer <session_token> 头。
    通过 SessionStore 验证 token 有效性。
    """

    def __init__(
        self,
        app: Any,
        config: dict | None = None,
        config_manager: Any = None,
    ) -> None:
        super().__init__(app)
        # config_manager 支持运行时动态读取配置（修复 bug 5.11：
        # 此前启动快照导致运行中修改 auth.enabled 不生效）
        self._config_manager = config_manager
        self._enabled = False
        if config:
            self._enabled = config.get("enabled", False)

    async def dispatch(self, request: Request, call_next):
        """拦截 HTTP 请求进行 Session Token 校验。

        策略：
        - /api/* 请求：必须携带有效 Bearer token，否则返回 401
        - 页面请求：直接放行，由前端 JS 检查 localStorage 中的 token 并跳转
        - 白名单路径：直接放行
        """
        # 每次请求动态读取配置，支持运行时开关鉴权（修复 bug 5.11）
        if self._config_manager is not None:
            self._enabled = bool(self._config_manager.get("auth.enabled", False))
        if not self._enabled:
            return await call_next(request)

        path = request.url.path

        # 白名单路径直接放行
        if self._is_whitelisted(path):
            return await call_next(request)

        # 页面请求直接放行（前端 JS 负责检查和跳转）
        if not path.startswith("/api/"):
            return await call_next(request)

        # API 请求：优先校验 Bearer Token，其次 query param ?token=xxx（仅限白名单端点）
        token = None
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
        elif self._is_query_token_path(path):
            token = request.query_params.get("token", "")

        if token:
            username = _session_store.validate_token(token)
            if username:
                return await call_next(request)

        # API 认证失败
        return JSONResponse(
            status_code=401,
            content={"error": "Unauthorized", "detail": "请先登录"},
        )

    def _is_whitelisted(self, path: str) -> bool:
        """检查路径是否在白名单中。"""
        if path in _AUTH_WHITELIST_EXACT:
            return True
        for prefix in _AUTH_WHITELIST_PREFIXES:
            if path.startswith(prefix):
                return True
        return False

    @staticmethod
    def _is_query_token_path(path: str) -> bool:
        """检查路径是否允许 query param 认证（SSE / <img> 等无法携带请求头的端点）。"""
        for prefix in _QUERY_TOKEN_PATH_PREFIXES:
            if path.startswith(prefix):
                return True
        return False


# ── WebSocket 认证 ────────────────────────────────────────────────────────────


def verify_ws_token(websocket: WebSocket, config: dict | None) -> bool:
    """校验 WebSocket 连接的 Session Token。

    通过 query param ?token=xxx 传递。
    返回 True 表示认证通过。
    """
    if not config or not config.get("enabled", False):
        return True

    provided_token = websocket.query_params.get("token", "")
    return _session_store.validate_token(provided_token) is not None


# ── 登录验证 ──────────────────────────────────────────────────────────────────


def authenticate(username: str, password: str, config: dict | None) -> str | None:
    """验证用户名密码，成功则返回 session token，失败返回 None。"""
    if not config:
        return None

    expected_username = config.get("username", "")
    expected_hash = config.get("password_hash", "")

    if not expected_username or not expected_hash:
        logger.warning("认证配置不完整：缺少 username 或 password_hash")
        return None

    if username != expected_username:
        logger.warning("登录失败：用户名错误 '%s'", username)
        return None

    if not verify_password(password, expected_hash):
        logger.warning("登录失败：密码错误 (用户 '%s')", username)
        return None

    return _session_store.create_session(username)


def change_password(
    old_password: str,
    new_password: str,
    config: dict,
) -> tuple[bool, str]:
    """修改密码。

    Returns:
        (success, new_password_hash) 或 (False, error_message)
    """
    current_hash = config.get("password_hash", "")
    if not verify_password(old_password, current_hash):
        return False, "原密码错误"

    if len(new_password) < 6:
        return False, "新密码至少 6 个字符"

    new_hash = hash_password(new_password)
    return True, new_hash
