"""自动更新功能测试 — /api/system/update 与 UpdateService。

覆盖：
- GET  /api/system/update/status — 状态读取（含默认 idle）
- GET  /api/system/update/check  — 检查更新（正常/落后/不可用降级）
- UpdateService.apply — pull 失败不重启并标记 failed / 成功触发停机回调
- UpdateService.recover_if_needed — 中断更新的收敛恢复各分支
- 更新锁互斥与陈旧锁接管
"""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest
from httpx import AsyncClient

from crescent.core import updater
from crescent.core.updater import UpdateError, UpdateService

# ── 公共 fixture：把状态/锁/备份路径指到临时目录，隔离真实 data/ ────────────────


@pytest.fixture
def isolated_updater(tmp_path, monkeypatch):
    """将 updater 的落盘路径重定向到 tmp_path，避免污染真实 data/。"""
    monkeypatch.setattr(updater, "STATE_FILE", tmp_path / "update_state.json")
    monkeypatch.setattr(updater, "LOCK_FILE", tmp_path / ".update.lock")
    monkeypatch.setattr(updater, "BACKUP_DIR", tmp_path / "update_backup")
    return tmp_path


def _fake_completed(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _git_table(overrides: dict | None = None):
    """构造 _run_git 假实现：默认部署分支 master、upstream 为 origin/master。"""
    table: dict[tuple[str, ...], str] = {
        ("rev-parse", "--abbrev-ref", "HEAD"): "master",
        ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"): "origin/master",
        ("fetch", "origin"): "",
    }
    if overrides:
        table.update(overrides)
    return lambda args, timeout=updater._GIT_TIMEOUT: table.get(tuple(args), "")


# ═══════════════════════════════════════════════════════════════════════════════
# 状态接口
# ═══════════════════════════════════════════════════════════════════════════════


class TestUpdateStatus:
    @pytest.mark.asyncio
    async def test_status_default_idle(self, client: AsyncClient, isolated_updater):
        """无状态文件时返回 idle 默认状态。"""
        resp = await client.get("/api/system/update/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["phase"] == "idle"
        assert "error" in data
        assert "rolled_back" in data

    @pytest.mark.asyncio
    async def test_status_reads_state_file(self, client: AsyncClient, isolated_updater):
        """已有状态文件时返回落盘内容。"""
        updater.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        updater.STATE_FILE.write_text(
            json.dumps({"phase": "restarting", "old_commit": "aaa", "target_commit": "bbb"}),
            encoding="utf-8",
        )
        resp = await client.get("/api/system/update/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["phase"] == "restarting"
        assert data["old_commit"] == "aaa"
        assert data["target_commit"] == "bbb"


# ═══════════════════════════════════════════════════════════════════════════════
# 检查更新
# ═══════════════════════════════════════════════════════════════════════════════


class TestUpdateCheck:
    @pytest.mark.asyncio
    async def test_check_up_to_date(self, client: AsyncClient, isolated_updater, monkeypatch):
        """HEAD 与 origin/master 一致 → behind=0，无提交列表。"""
        monkeypatch.setattr(
            updater,
            "_run_git",
            _git_table(
                {
                    ("rev-parse", "--short", "HEAD"): "aaa1111",
                    ("rev-parse", "--short", "origin/master"): "aaa1111",
                }
            ),
        )
        resp = await client.get("/api/system/update/check")
        assert resp.status_code == 200
        data = resp.json()
        assert data["behind"] == 0
        assert data["commit"] == "aaa1111"
        assert data["remote_commit"] == "aaa1111"
        assert data["commits"] == []
        assert data["current_version"]
        # 目标远端/分支按当前分支的 upstream 推导，供前端与系统页环境检查展示
        assert data["remote"] == "origin"
        assert data["branch"] == "master"

    @pytest.mark.asyncio
    async def test_check_behind_with_commits(
        self, client: AsyncClient, isolated_updater, monkeypatch
    ):
        """落后 2 个提交 → 返回提交列表（hash|subject|date 解析）。"""

        monkeypatch.setattr(
            updater,
            "_run_git",
            _git_table(
                {
                    ("rev-parse", "--short", "HEAD"): "aaa1111",
                    ("rev-parse", "--short", "origin/master"): "bbb2222",
                    ("rev-list", "--count", "HEAD..origin/master"): "2\n",
                    ("log", "HEAD..origin/master", "--pretty=format:%h%x1f%s%x1f%ar", "-20"):
                        "c1\x1f修复登录问题\x1f2 days ago\nc2\x1f新增导出功能\x1f3 days ago\n",
                }
            ),
        )
        resp = await client.get("/api/system/update/check")
        assert resp.status_code == 200
        data = resp.json()
        assert data["behind"] == 2
        assert len(data["commits"]) == 2
        assert data["commits"][0]["hash"] == "c1"
        assert data["commits"][0]["subject"] == "修复登录问题"

    @pytest.mark.asyncio
    async def test_check_fetch_failure_503(
        self, client: AsyncClient, isolated_updater, monkeypatch
    ):
        """git fetch 失败（网络问题）→ 503 且错误信息可读。"""

        def fake_git(args, timeout=updater._GIT_TIMEOUT):
            if args[0] == "fetch":
                return None
            if tuple(args[:2]) == ("rev-parse", "--abbrev-ref"):
                return "master"
            return ""

        monkeypatch.setattr(updater, "_run_git", fake_git)
        resp = await client.get("/api/system/update/check")
        assert resp.status_code == 503
        assert "fetch" in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_check_unavailable_degrades(
        self, client: AsyncClient, isolated_updater, monkeypatch
    ):
        """非 git 部署 → 更新功能降级，check 返回 503。"""
        monkeypatch.setattr(
            UpdateService, "availability",
            lambda self: {"available": False, "reason": "当前部署不是 git 仓库，自动更新不可用"},
        )
        resp = await client.get("/api/system/update/check")
        assert resp.status_code == 503


# ═══════════════════════════════════════════════════════════════════════════════
# UpdateService.apply
# ═══════════════════════════════════════════════════════════════════════════════


class TestUpdateApply:
    @pytest.mark.asyncio
    async def test_apply_pull_failure_marks_failed(
        self, isolated_updater, monkeypatch
    ):
        """pull 失败 → 抛 UpdateError、状态 failed、不触发停机。"""
        monkeypatch.setattr(updater, "backup_protected_files", lambda: [])
        monkeypatch.setattr(updater, "restore_protected_files", lambda: None)
        monkeypatch.setattr(updater, "current_commit", lambda: "aaa1111")
        monkeypatch.setattr(updater, "_run_git", _git_table())
        monkeypatch.setattr(
            updater.subprocess,
            "run",
            lambda *a, **kw: _fake_completed(returncode=1, stderr="conflict"),
        )
        service = UpdateService()
        callbacks = []
        service.set_shutdown_callback(lambda: callbacks.append(1))

        with pytest.raises(UpdateError, match="git pull 失败"):
            service.apply()

        state = updater.read_state()
        assert state["phase"] == "failed"
        assert "conflict" in state["error"]
        assert callbacks == []

    @pytest.mark.asyncio
    async def test_apply_success_triggers_shutdown(
        self, isolated_updater, monkeypatch
    ):
        """pull 成功 → 状态 restarting、spawn worker、触发停机回调、锁移交 worker。"""
        commits = iter(["aaa1111", "bbb2222"])
        monkeypatch.setattr(updater, "current_commit", lambda: next(commits))
        monkeypatch.setattr(updater, "backup_protected_files", lambda: [])
        monkeypatch.setattr(updater, "restore_protected_files", lambda: None)
        monkeypatch.setattr(updater, "_run_git", _git_table())
        monkeypatch.setattr(
            updater.subprocess, "run", lambda *a, **kw: _fake_completed()
        )
        spawned = []
        monkeypatch.setattr(
            UpdateService, "_spawn_worker", lambda self, old_pid: spawned.append(old_pid)
        )

        service = UpdateService()
        callbacks = []
        service.set_shutdown_callback(lambda: callbacks.append(1))

        result = service.apply()

        assert result["old_commit"] == "aaa1111"
        assert result["target_commit"] == "bbb2222"
        assert spawned == [updater.os.getpid()]
        assert callbacks == [1]
        state = updater.read_state()
        assert state["phase"] == "restarting"
        # 锁文件保留（由 worker 收尾删除），但服务侧已放弃持有权
        assert updater.LOCK_FILE.exists()

    def test_apply_detached_head_writes_no_state(self, isolated_updater, monkeypatch):
        """detached HEAD → 明确报错且不落任何更新状态（避免误判为进行中）。"""
        monkeypatch.setattr(updater, "current_commit", lambda: "aaa1111")
        monkeypatch.setattr(
            updater,
            "_run_git",
            _git_table({("rev-parse", "--abbrev-ref", "HEAD"): "HEAD"}),
        )
        service = UpdateService()
        with pytest.raises(UpdateError, match="detached HEAD"):
            service.apply()
        assert updater.read_state()["phase"] == "idle"

    def test_apply_lock_blocks_concurrency(self, isolated_updater, monkeypatch):
        """已有活跃更新的锁 → 再次 apply 报「已有更新正在进行中」。"""
        updater.LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        updater.LOCK_FILE.write_text(
            json.dumps({"owner_pid": updater.os.getpid(), "ts": 0}), encoding="utf-8"
        )
        # 持有者 PID 为当前测试进程 → 视为存活
        service = UpdateService()
        with pytest.raises(UpdateError, match="已有更新正在进行中"):
            service.apply()


# ═══════════════════════════════════════════════════════════════════════════════
# 更新目标分支解析（update 配置段）
# ═══════════════════════════════════════════════════════════════════════════════


class _StubConfigManager:
    """最小 ConfigManager 替身：只提供更新链路用到的两个读取口。"""

    def __init__(self, update_cfg: dict | None = None, port: int = 8127) -> None:
        self._update_cfg = update_cfg or {}
        self._port = port

    def get(self, key: str, default=None):
        return self._port if key == "web.port" else default

    def get_update_config(self) -> dict:
        base = {
            "remote": "origin",
            "branch": "",
            "uv_path": "",
            "snapshot_data": True,
            "keep_snapshots": 3,
            "snapshot_max_mb": 2048,
        }
        base.update(self._update_cfg)
        return base


class TestTargetRefResolution:
    def test_follows_current_branch_upstream(self, monkeypatch):
        """未配置 branch → 跟随当前分支的 upstream（非 master 分支部署同样可用）。"""
        monkeypatch.setattr(
            updater,
            "_run_git",
            _git_table(
                {
                    ("rev-parse", "--abbrev-ref", "HEAD"): "release",
                    ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"):
                        "origin/release",
                }
            ),
        )
        service = UpdateService(_StubConfigManager())
        assert service.resolve_target_ref() == ("origin", "release")

    def test_configured_branch_wins(self, monkeypatch):
        """update.branch 显式配置优先，且校验与当前分支一致。"""
        monkeypatch.setattr(
            updater,
            "_run_git",
            _git_table({("rev-parse", "--abbrev-ref", "HEAD"): "release"}),
        )
        service = UpdateService(
            _StubConfigManager({"branch": "release", "remote": "upstream"})
        )
        assert service.resolve_target_ref() == ("upstream", "release")

    def test_falls_back_to_master_without_upstream(self, monkeypatch):
        """当前分支无 upstream → 回退默认 master。"""
        monkeypatch.setattr(
            updater,
            "_run_git",
            _git_table(
                {
                    ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"): None,
                }
            ),
        )
        service = UpdateService(_StubConfigManager())
        assert service.resolve_target_ref() == ("origin", "master")

    def test_detached_head_rejected(self, monkeypatch):
        """detached HEAD → 明确报错（不能拿游离提交当回滚锚点）。"""
        monkeypatch.setattr(
            updater,
            "_run_git",
            _git_table({("rev-parse", "--abbrev-ref", "HEAD"): "HEAD"}),
        )
        service = UpdateService(_StubConfigManager())
        with pytest.raises(UpdateError, match="detached HEAD"):
            service.resolve_target_ref()

    def test_branch_mismatch_rejected(self, monkeypatch):
        """当前分支与 update.branch 不一致 → 拒绝（避免把别的分支合进来）。"""
        monkeypatch.setattr(
            updater,
            "_run_git",
            _git_table({("rev-parse", "--abbrev-ref", "HEAD"): "dev"}),
        )
        service = UpdateService(_StubConfigManager({"branch": "master"}))
        with pytest.raises(UpdateError, match="不一致"):
            service.resolve_target_ref()

    def test_sync_command_honors_configured_uv_path(self, monkeypatch, tmp_path):
        """update.uv_path 命中真实文件时，依赖同步用该绝对路径调 uv。"""
        monkeypatch.setattr(updater, "_detect_extras", lambda: [])
        fake_uv = tmp_path / "uv"
        fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
        cmd = updater.sync_command(str(fake_uv))
        assert cmd == [str(fake_uv), "sync", "--inexact"]

    def test_bogus_uv_path_falls_back_to_path_lookup(self, monkeypatch, tmp_path):
        """配置的 uv 路径不存在 → 回退 PATH 查找并告警。"""
        monkeypatch.setattr(updater.shutil, "which", lambda name: "/usr/bin/uv")
        assert updater._resolve_uv_path(str(tmp_path / "missing-uv")) == "/usr/bin/uv"

    def test_spawn_worker_passes_update_config(self, tmp_path, monkeypatch):
        """worker 启动参数携带 uv 路径与快照开关。"""
        script = tmp_path / "scripts" / "update_worker.py"
        script.parent.mkdir(parents=True)
        script.write_text("# stub", encoding="utf-8")
        monkeypatch.setattr(updater, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(updater, "WORKER_SCRIPT", script)
        captured: dict = {}
        monkeypatch.setattr(
            updater.subprocess,
            "Popen",
            lambda cmd, **kw: captured.setdefault("cmd", list(cmd)) and None,
        )
        cfg = _StubConfigManager(
            {"uv_path": "/opt/uv/bin/uv", "snapshot_data": False, "keep_snapshots": 5}
        )
        UpdateService(cfg)._spawn_worker(old_pid=4242)

        cmd = captured["cmd"]
        assert "--uv-path" in cmd and "/opt/uv/bin/uv" in cmd
        assert "--no-snapshot-data" in cmd
        assert cmd[cmd.index("--keep-snapshots") + 1] == "5"
        assert cmd[cmd.index("--pid") + 1] == "4242"
        assert cmd[cmd.index("--port") + 1] == "8127"


# ═══════════════════════════════════════════════════════════════════════════════
# UpdateService.recover_if_needed（崩溃恢复）
# ═══════════════════════════════════════════════════════════════════════════════


class TestRecoverIfNeeded:
    def test_recover_noop_when_done(self, isolated_updater):
        """phase=done（正常收尾）→ 不做任何恢复。"""
        updater.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        updater.STATE_FILE.write_text(json.dumps({"phase": "done"}), encoding="utf-8")
        UpdateService().recover_if_needed()
        assert updater.read_state()["phase"] == "done"

    def test_recover_skips_when_worker_alive(self, isolated_updater, monkeypatch):
        """锁存在且持有者存活 → worker 正在跑，不干预。"""
        updater.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        updater.STATE_FILE.write_text(json.dumps({"phase": "restarting"}), encoding="utf-8")
        updater.LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        updater.LOCK_FILE.write_text(
            json.dumps({"owner_pid": 999999, "ts": 0}), encoding="utf-8"
        )
        monkeypatch.setattr(updater._UpdateLock, "_owner_alive", staticmethod(lambda: True))
        UpdateService().recover_if_needed()
        assert updater.read_state()["phase"] == "restarting"
        assert updater.LOCK_FILE.exists()

    def test_recover_completes_when_head_at_target(self, isolated_updater, monkeypatch):
        """pull 已完成（HEAD == target）→ 补跑 uv sync 后标记 done。"""
        updater.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        updater.STATE_FILE.write_text(
            json.dumps({"phase": "restarting", "old_commit": "aaa", "target_commit": "bbb"}),
            encoding="utf-8",
        )
        monkeypatch.setattr(updater, "current_commit", lambda: "bbb")
        monkeypatch.setattr(updater.subprocess, "run", lambda *a, **kw: _fake_completed())
        UpdateService().recover_if_needed()
        state = updater.read_state()
        assert state["phase"] == "done"

    def test_recover_rolls_back_when_head_mismatch(self, isolated_updater, monkeypatch):
        """HEAD 既不是 target 也不是正常态 → 回滚到旧 commit，标记 failed。"""
        updater.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        updater.STATE_FILE.write_text(
            json.dumps({"phase": "pulling", "old_commit": "aaa", "target_commit": "bbb"}),
            encoding="utf-8",
        )
        monkeypatch.setattr(updater, "current_commit", lambda: "ccc")
        monkeypatch.setattr(updater, "restore_protected_files", lambda: None)
        git_commands = []
        monkeypatch.setattr(
            updater.subprocess,
            "run",
            lambda cmd, *a, **kw: (git_commands.append(list(map(str, cmd))), _fake_completed())[1],
        )
        UpdateService().recover_if_needed()
        state = updater.read_state()
        assert state["phase"] == "failed"
        assert state["rolled_back"] is True
        assert any("reset" in " ".join(map(str, cmd)) and "aaa" in " ".join(map(str, cmd))
                   for cmd in git_commands)


# ═══════════════════════════════════════════════════════════════════════════════
# extras 检测与同步命令构造
# ═══════════════════════════════════════════════════════════════════════════════


class TestSyncArgs:
    def test_build_sync_args_base(self):
        """基础参数：uv sync --inexact（防止移除用户额外安装的包）。"""
        args = updater.build_sync_args()
        assert args[:2] == ["sync", "--inexact"]

    def test_build_sync_args_extras_detected(self, monkeypatch):
        """检测到可选依赖已安装时附加对应 --extra。"""
        monkeypatch.setattr(
            updater, "_detect_extras", lambda: ["qq", "mcp"]
        )
        args = updater.build_sync_args()
        assert args == ["sync", "--inexact", "--extra", "qq", "--extra", "mcp"]

    @pytest.mark.asyncio
    async def test_health_has_version_and_commit(self, client: AsyncClient):
        resp = await client.get("/api/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert "version" in data
        assert "commit" in data
