"""安装脚本（scripts/install.py）测试。

覆盖：
- --help / --check 退出码与环境检查输出
- --render-unit 渲染 systemd / launchd 单元（占位符替换、关键指令存在）
- init_config 复用 ConfigManager 的模板初始化（真实执行 .venv 解释器子进程）
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_PATH = REPO_ROOT / "scripts" / "install.py"


def _load_install():
    """按文件路径加载安装脚本（scripts/ 不在包导入路径内）。"""
    spec = importlib.util.spec_from_file_location("install_under_test", INSTALL_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def install():
    return _load_install()


class TestCli:
    def test_help_exits_zero(self):
        proc = subprocess.run(
            [sys.executable, str(INSTALL_PATH), "--help"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0
        assert "--render-unit" in proc.stdout

    def test_check_reports_environment(self, tmp_path):
        """--check 在任意项目根都能给出检查结论，且不修改任何文件。"""
        proc = subprocess.run(
            [sys.executable, str(INSTALL_PATH), "--check", "--project-root", str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        # 缺 .venv/配置等前置项时退出码为 2；齐全时为 0
        assert proc.returncode in (0, 2)
        assert "环境检查" in proc.stdout
        assert "Python 版本" in proc.stdout
        assert not (tmp_path / "config" / "global_config.yaml").exists()


class TestRenderUnit:
    def test_systemd_unit_rendered(self, install):
        text = install.render_unit(REPO_ROOT, "systemd")
        for placeholder in ("__PROJECT_ROOT__", "__USER__", "__GROUP__", "__HOME__", "__UV_DIR__"):
            assert placeholder not in text  # 占位符必须全部替换
        assert str(REPO_ROOT) in text
        assert "ExecStart=" + str(REPO_ROOT / ".venv" / "bin" / "python") + " -m crescent" in text
        # 一键更新依赖正常退出后仍被拉起：必须是 always
        assert "Restart=always" in text
        assert "CRESCENT_SUPERVISED=1" in text
        assert "WorkingDirectory=" + str(REPO_ROOT) in text

    def test_launchd_plist_rendered(self, install):
        text = install.render_unit(REPO_ROOT, "launchd")
        assert "<key>KeepAlive</key>" in text and "<true/>" in text
        assert "<key>CRESCENT_SUPERVISED</key>" in text
        assert str(REPO_ROOT / ".venv" / "bin" / "python") in text

    def test_render_unit_cli_writes_stdout(self):
        proc = subprocess.run(
            [sys.executable, str(INSTALL_PATH), "--render-unit", "systemd"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0
        assert "Restart=always" in proc.stdout


class TestProjectLayout:
    def test_venv_python_posix_layout(self, install, tmp_path):
        exe = tmp_path / ".venv" / "bin" / "python"
        exe.parent.mkdir(parents=True)
        exe.write_text("", encoding="utf-8")
        assert install.venv_python(tmp_path) == exe

    def test_venv_python_defaults_to_expected_posix_path(self, install, tmp_path):
        got = install.venv_python(tmp_path)
        assert got == tmp_path / ".venv" / ("Scripts" if sys.platform == "win32" else "bin") / (
            "python.exe" if sys.platform == "win32" else "python"
        )


class TestInitConfig:
    def _fake_project(self, tmp_path: Path) -> Path:
        """搭一个最小项目根：src + config 模板（不含 .venv）。"""
        root = tmp_path / "proj"
        shutil.copytree(REPO_ROOT / "src", root / "src")
        (root / "config").mkdir(parents=True)
        shutil.copy2(
            REPO_ROOT / "config" / "global_config.example.yaml",
            root / "config" / "global_config.example.yaml",
        )
        return root

    def test_creates_config_from_example(self, install, tmp_path):
        root = self._fake_project(tmp_path)

        ok, detail = install.init_config(root, python=Path(sys.executable))

        assert ok is True, detail
        created = root / "config" / "global_config.yaml"
        assert created.is_file()
        assert "web:" in created.read_text(encoding="utf-8")

    def test_existing_config_untouched(self, install, tmp_path):
        root = self._fake_project(tmp_path)
        config = root / "config" / "global_config.yaml"
        config.write_text("web:\n  port: 1234\n", encoding="utf-8")

        ok, detail = install.init_config(root, python=Path(sys.executable))

        assert ok is True
        assert "已存在" in detail
        assert config.read_text(encoding="utf-8") == "web:\n  port: 1234\n"


class TestExtrasSync:
    """依赖同步不得卸载用户已装的 extra。

    历史事故：`uv sync` 默认精确同步（删除集合外的包），而 `--extras` 缺省为空，
    于是 `uv run scripts/install.py --yes` 重跑一次就把 qq/mcp/knowledge 全删了。
    """

    def _record_sync(self, install, monkeypatch, returncode: int = 0) -> list[list[str]]:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, returncode)

        monkeypatch.setattr(install.shutil, "which", lambda name: f"/fake/{name}")
        monkeypatch.setattr(install.subprocess, "run", fake_run)
        return calls

    def test_run_uv_sync_is_inexact(self, install, monkeypatch, capsys):
        calls = self._record_sync(install, monkeypatch)

        assert install.run_uv_sync(REPO_ROOT, ["qq", "mcp"]) is True

        assert calls == [
            ["/fake/uv", "sync", "--inexact", "--extra", "qq", "--extra", "mcp"],
        ]
        assert "--inexact" in capsys.readouterr().out

    def test_run_uv_sync_without_extras_still_inexact(self, install, monkeypatch):
        """--extras 为空正是事故现场：这条命令必须带 --inexact，否则会静默删包。"""
        calls = self._record_sync(install, monkeypatch, returncode=1)

        assert install.run_uv_sync(REPO_ROOT, []) is False

        assert calls == [["/fake/uv", "sync", "--inexact"]]

    def test_merge_extras_appends_installed(self, install):
        assert install.merge_extras(["mcp"], ["qq", "mcp"]) == ["mcp", "qq"]
        assert install.merge_extras([], ["qq"]) == ["qq"]
        assert install.merge_extras(["qq", "qq"], []) == ["qq"]
        assert install.merge_extras([], []) == []

    def test_detect_extras_via_subprocess_matches_local(self, install):
        """指定解释器探测（.venv 那条路）走子进程，结果应与本进程探测一致。"""
        via = install._detect_extras_via(Path(sys.executable))
        assert via is not None
        assert via == install._markers_hit(importlib.util.find_spec)

    def _run_main(self, install, monkeypatch, tmp_path, argv: list[str]) -> dict[str, list[str]]:
        recorded: dict[str, list[str]] = {}

        def fake_sync(root, extras):
            recorded["extras"] = list(extras)
            return True

        monkeypatch.setattr(install.shutil, "which", lambda name: f"/fake/{name}")
        monkeypatch.setattr(install, "run_uv_sync", fake_sync)
        monkeypatch.setattr(install, "init_config", lambda root, python=None: (True, "stub"))
        monkeypatch.setattr(install, "print_next_steps", lambda root, extras: None)
        monkeypatch.setattr(sys, "argv", ["install.py", "--project-root", str(tmp_path), *argv])
        assert install.main() == 0
        return recorded

    def test_main_keeps_installed_extras_without_extras_flag(
        self, install, monkeypatch, tmp_path, capsys
    ):
        monkeypatch.setattr(install, "detect_installed_extras", lambda root: ["qq", "knowledge"])

        recorded = self._run_main(install, monkeypatch, tmp_path, ["--yes"])

        assert recorded["extras"] == ["qq", "knowledge"]
        assert "保留已安装的可选依赖: qq, knowledge" in capsys.readouterr().out

    def test_main_appends_requested_extras(self, install, monkeypatch, tmp_path, capsys):
        """只写 --extras mcp 时，已装的 qq 仍要一起带上（追加语义）。"""
        monkeypatch.setattr(install, "detect_installed_extras", lambda root: ["qq"])

        recorded = self._run_main(install, monkeypatch, tmp_path, ["--yes", "--extras", "mcp"])

        assert recorded["extras"] == ["mcp", "qq"]
        assert "保留已安装的可选依赖: qq" in capsys.readouterr().out

    def test_detect_installed_extras_prefers_venv(self, install, monkeypatch, tmp_path):
        """有 .venv 解释器时优先问它（uv sync 作用的对象），不拿系统环境判断。"""
        exe = tmp_path / ".venv" / "bin" / "python"
        exe.parent.mkdir(parents=True)
        exe.write_text("", encoding="utf-8")
        monkeypatch.setattr(install, "_detect_extras_via", lambda interpreter: ["mcp"])

        assert install.detect_installed_extras(tmp_path) == ["mcp"]

    def test_detect_installed_extras_without_venv_is_empty(self, install, monkeypatch, tmp_path):
        """.venv 还不存在时没有"已装"可保留，更不能拿系统环境去猜。"""
        monkeypatch.setattr(
            install,
            "_detect_extras_via",
            lambda interpreter: pytest.fail("无 .venv 时不应探测解释器"),
        )

        assert install.detect_installed_extras(tmp_path) == []
