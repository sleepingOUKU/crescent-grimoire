"""部署环境自检（crescent.core.deploy_env + /api/system/env）测试。

覆盖：
- venv_python 布局探测
- 各项检查的级别判定（解释器是否 .venv / uv 路径配置 / 托管方式 / 更新目标 / 认证）
- /api/system/env 接口返回结构与只读性
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from httpx import AsyncClient

from crescent.core import deploy_env
from crescent.core.deploy_env import (
    LEVEL_INFO,
    LEVEL_OK,
    LEVEL_WARNING,
    check_auth,
    check_environment,
    check_interpreter,
    check_supervision,
    check_target_branch,
    check_uv,
    summarize,
    venv_python,
)


class _StubConfig:
    def __init__(self, update_cfg: dict | None = None, auth_cfg: dict | None = None) -> None:
        self._update_cfg = update_cfg or {}
        self._auth_cfg = auth_cfg or {}

    def get(self, key: str, default=None):
        return self._auth_cfg if key == "auth" else default

    def get_update_config(self) -> dict:
        return {"uv_path": "", **self._update_cfg}


class _StubUpdater:
    def __init__(self, result=None, error: Exception | None = None) -> None:
        self._result = result or ("origin", "master")
        self._error = error

    def resolve_target_ref(self):
        if self._error is not None:
            raise self._error
        return self._result


class TestVenvPython:
    def test_posix_layout(self, tmp_path):
        exe = tmp_path / ".venv" / "bin" / "python"
        exe.parent.mkdir(parents=True)
        exe.write_text("", encoding="utf-8")
        assert venv_python(tmp_path) == exe

    def test_missing(self, tmp_path):
        assert venv_python(tmp_path) is None


class TestInterpreterCheck:
    def test_ok_when_running_in_project_venv(self, tmp_path, monkeypatch):
        exe = tmp_path / ".venv" / "bin" / "python"
        exe.parent.mkdir(parents=True)
        exe.write_text("", encoding="utf-8")
        monkeypatch.setattr(sys, "executable", str(exe))

        item = check_interpreter(tmp_path)

        assert item["level"] == LEVEL_OK
        assert item["code"] == "venv_ok"

    def test_warns_on_interpreter_mismatch(self, tmp_path, monkeypatch):
        exe = tmp_path / ".venv" / "bin" / "python"
        exe.parent.mkdir(parents=True)
        exe.write_text("", encoding="utf-8")
        monkeypatch.setattr(sys, "executable", str(tmp_path / "other-python"))

        item = check_interpreter(tmp_path)

        assert item["level"] == LEVEL_WARNING
        assert item["code"] == "venv_mismatch"
        assert item["hint"]

    def test_warns_when_venv_missing(self, tmp_path):
        item = check_interpreter(tmp_path)
        assert item["level"] == LEVEL_WARNING
        assert item["code"] == "venv_missing"


class TestUvCheck:
    def test_ok_with_configured_path(self, tmp_path):
        fake_uv = tmp_path / "uv"
        fake_uv.write_text("", encoding="utf-8")
        item = check_uv(_StubConfig({"uv_path": str(fake_uv)}))
        assert item["level"] == LEVEL_OK
        assert "update.uv_path" in item["message"]

    def test_warns_when_configured_path_missing(self, tmp_path):
        item = check_uv(_StubConfig({"uv_path": str(tmp_path / "nope")}))
        assert item["level"] == LEVEL_WARNING
        assert item["code"] == "uv_path_invalid"

    def test_falls_back_to_path_lookup(self, monkeypatch):
        monkeypatch.setattr(deploy_env.shutil, "which", lambda name: "/usr/bin/uv")
        item = check_uv(_StubConfig())
        assert item["level"] == LEVEL_OK
        assert "/usr/bin/uv" in item["message"]

    def test_warns_when_uv_absent(self, monkeypatch):
        monkeypatch.setattr(deploy_env.shutil, "which", lambda name: None)
        item = check_uv(_StubConfig())
        assert item["level"] == LEVEL_WARNING
        assert item["code"] == "uv_missing"


class TestSupervisionCheck:
    def test_detects_supervised(self, monkeypatch):
        monkeypatch.setenv("CRESCENT_SUPERVISED", "1")
        assert check_supervision()["level"] == LEVEL_OK

    def test_detects_bare_run(self, monkeypatch):
        for name in ("INVOCATION_ID", "JOURNAL_STREAM", "CRESCENT_SUPERVISED"):
            monkeypatch.delenv(name, raising=False)
        item = check_supervision()
        assert item["level"] == LEVEL_INFO
        assert item["code"] == "bare_run"


class TestTargetBranchCheck:
    def test_resolved(self):
        item = check_target_branch(_StubUpdater(("origin", "release")))
        assert item["level"] == LEVEL_OK
        assert "origin/release" in item["message"]

    def test_unresolved_reports_reason(self):
        from crescent.core.updater import UpdateError

        item = check_target_branch(_StubUpdater(error=UpdateError("当前处于 detached HEAD")))
        assert item["level"] == LEVEL_WARNING
        assert "detached HEAD" in item["message"]

    def test_no_service(self):
        assert check_target_branch(None)["code"] == "update_unavailable"


class TestAuthCheck:
    def test_ok_when_enabled_and_changed(self):
        item = check_auth(_StubConfig(auth_cfg={"enabled": True, "must_change_password": False}))
        assert item["level"] == LEVEL_OK

    def test_warns_when_disabled(self):
        item = check_auth(_StubConfig(auth_cfg={"enabled": False}))
        assert item["level"] == LEVEL_WARNING
        assert item["code"] == "auth_disabled"

    def test_warns_when_password_not_changed(self):
        item = check_auth(_StubConfig(auth_cfg={"enabled": True, "must_change_password": True}))
        assert item["level"] == LEVEL_WARNING
        assert item["code"] == "password_unchanged"


class TestCheckEnvironment:
    def test_returns_all_checks_and_summary(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "executable", "/nonexistent/python")
        checks = check_environment(_StubConfig(), _StubUpdater(), project_root=tmp_path)

        codes = {item["code"] for item in checks}
        assert {"venv_missing", "uv_ok", "target_resolved", "auth_disabled"} <= codes
        total = summarize(checks)
        assert total["warning"] + total["ok"] + total["info"] == len(checks)

    @pytest.mark.asyncio
    async def test_api_endpoint(self, client: AsyncClient):
        resp = await client.get("/api/system/env")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data["checks"], list) and data["checks"]
        assert set(data["summary"]) >= {"ok", "warning"}
        for item in data["checks"]:
            assert item["level"] in {"ok", "info", "warning", "error"}
            assert item["message"]


class TestProjectRoot:
    def test_points_at_repo_root(self):
        assert (deploy_env.PROJECT_ROOT / "pyproject.toml").is_file()
        assert Path(deploy_env.__file__).resolve().parent.parent.parent.parent == (
            deploy_env.PROJECT_ROOT
        )
