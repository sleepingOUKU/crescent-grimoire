"""首次凭证初始化（web.auth.ensure_default_credentials）测试。

覆盖：
- 未配置凭证时生成随机密码（不再是固定 admin123），并标记强制改密
- CRESCENT_ADMIN_PASSWORD 环境变量可指定初始密码；过短则回落随机
- 已有凭证不被改写；auth 未启用时不做任何事
"""

from __future__ import annotations

import pytest

from crescent.web.auth import (
    _ADMIN_PASSWORD_ENV,
    _DEFAULT_USERNAME,
    ensure_default_credentials,
    hash_password,
    verify_password,
)


class _Config:
    """最小 ConfigManager 替身（仅 auth 段读写与 save 计数）。"""

    def __init__(self, auth: dict | None = None) -> None:
        self.data: dict = {"auth": auth if auth is not None else {"enabled": True}}
        self.saves = 0

    def get(self, key, default=None):
        if key == "auth":
            return self.data.get("auth", default)
        return default

    def set(self, key: str, value) -> None:
        section, _, field = key.partition(".")
        self.data.setdefault(section, {})[field] = value

    def save(self) -> None:
        self.saves += 1


class TestRandomPassword:
    def test_generates_random_password_and_verifies(self):
        config = _Config({"enabled": True})

        ensure_default_credentials(config)

        auth = config.data["auth"]
        assert auth["username"] == _DEFAULT_USERNAME
        assert auth["must_change_password"] is True
        assert config.saves == 1
        # 密码不是固定默认口令，且哈希可校验
        assert not verify_password("admin123", auth["password_hash"])
        assert auth["password_hash"].startswith("scrypt$")

    def test_generated_passwords_differ_between_runs(self):
        """两次初始化生成不同密码（随机性回归：不再固定 admin123）。"""
        first, second = _Config({"enabled": True}), _Config({"enabled": True})

        ensure_default_credentials(first)
        ensure_default_credentials(second)

        assert first.data["auth"]["password_hash"] != second.data["auth"]["password_hash"]

    def test_env_override_is_used(self, monkeypatch):
        monkeypatch.setenv(_ADMIN_PASSWORD_ENV, "my-strong-pass")
        config = _Config({"enabled": True})

        ensure_default_credentials(config)

        assert verify_password("my-strong-pass", config.data["auth"]["password_hash"])

    def test_too_short_env_falls_back_to_random(self, monkeypatch):
        monkeypatch.setenv(_ADMIN_PASSWORD_ENV, "short")
        config = _Config({"enabled": True})

        ensure_default_credentials(config)

        assert not verify_password("short", config.data["auth"]["password_hash"])


class TestNoopCases:
    def test_existing_credentials_untouched(self, monkeypatch):
        existing_hash = hash_password("already-set-password")
        monkeypatch.setenv(_ADMIN_PASSWORD_ENV, "should-be-ignored")
        config = _Config(
            {"enabled": True, "username": "root", "password_hash": existing_hash}
        )

        ensure_default_credentials(config)

        assert config.data["auth"]["username"] == "root"
        assert config.data["auth"]["password_hash"] == existing_hash
        assert config.saves == 0

    def test_disabled_auth_noop(self):
        config = _Config({"enabled": False})

        ensure_default_credentials(config)

        assert config.saves == 0
        assert "username" not in config.data["auth"]

    @pytest.mark.parametrize("auth_cfg", [{"enabled": True, "username": "admin"}])
    def test_partial_credentials_get_password(self, auth_cfg):
        """只配了 username 没配 hash → 视为未初始化，补随机密码。"""
        config = _Config(dict(auth_cfg))

        ensure_default_credentials(config)

        assert config.data["auth"]["password_hash"]
        assert config.data["auth"]["must_change_password"] is True
