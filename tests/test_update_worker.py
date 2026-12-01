"""更新 worker（scripts/update_worker.py）单元测试。

覆盖：
- venv_python — 项目 .venv 解释器探测（POSIX/Windows 布局）
- resolve_uv — uv 路径配置优先、失效回落 PATH
- snapshot_data — 升级前数据快照（排除可再生目录、体积上限、失败不致命）
- prune_snapshots — 快照保留份数
- read_old_commit — 快照命名用旧 commit 读取
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

WORKER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "update_worker.py"


def _load_worker():
    """按文件路径加载 worker 脚本（scripts/ 不在包的导入路径内）。"""
    spec = importlib.util.spec_from_file_location("update_worker_under_test", WORKER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def worker():
    return _load_worker()


class TestVenvPython:
    def test_posix_layout(self, worker, tmp_path):
        exe = tmp_path / ".venv" / "bin" / "python"
        exe.parent.mkdir(parents=True)
        exe.write_text("", encoding="utf-8")
        assert worker.venv_python(tmp_path) == exe

    def test_windows_layout(self, worker, tmp_path):
        exe = tmp_path / ".venv" / "Scripts" / "python.exe"
        exe.parent.mkdir(parents=True)
        exe.write_text("", encoding="utf-8")
        assert worker.venv_python(tmp_path) == exe

    def test_missing_venv(self, worker, tmp_path):
        assert worker.venv_python(tmp_path) is None


class TestResolveUv:
    def test_configured_path_wins(self, worker, tmp_path):
        fake_uv = tmp_path / "uv"
        fake_uv.write_text("", encoding="utf-8")
        assert worker.resolve_uv(str(fake_uv)) == str(fake_uv)

    def test_bogus_path_falls_back_to_path_lookup(self, worker, monkeypatch, tmp_path):
        monkeypatch.setattr(worker.shutil, "which", lambda name: "/usr/bin/uv")
        assert worker.resolve_uv(str(tmp_path / "missing")) == "/usr/bin/uv"


class TestSnapshotData:
    def _make_data(self, tmp_path) -> Path:
        data = tmp_path / "data"
        (data / "sessions" / "s1").mkdir(parents=True)
        (data / "sessions" / "s1" / "session_messages.jsonl").write_text(
            '{"content": "hi"}\n', encoding="utf-8"
        )
        (data / "personas").mkdir()
        (data / "personas" / "persona-default.md").write_text("# 默认人设", encoding="utf-8")
        # 可再生 / 自引用目录：不应进入快照
        (data / "llm_usage").mkdir()
        (data / "llm_usage" / "2026-09-14.jsonl").write_text("{}", encoding="utf-8")
        (data / "update_backup").mkdir()
        (data / "update_backup" / "old.txt").write_text("old", encoding="utf-8")
        (data / "tmp.tmp").write_text("tmp", encoding="utf-8")
        return data

    def test_snapshot_copies_user_data_and_excludes_regenerable(self, worker, tmp_path):
        self._make_data(tmp_path)

        target = worker.snapshot_data(tmp_path, "abc1234", keep=3, max_mb=0)

        assert target is not None and target.is_dir()
        assert target.name.startswith("data-abc1234-")
        assert (target / "sessions" / "s1" / "session_messages.jsonl").is_file()
        assert (target / "personas" / "persona-default.md").is_file()
        assert not (target / "llm_usage").exists()
        assert not (target / "update_backup").exists()
        assert not (target / "tmp.tmp").exists()

    def test_snapshot_skipped_when_over_size_limit(self, worker, tmp_path):
        data = self._make_data(tmp_path)
        (data / "big.bin").write_bytes(b"x" * (2 * 1024 * 1024))

        assert worker.snapshot_data(tmp_path, "abc1234", keep=3, max_mb=1) is None

    def test_snapshot_missing_data_dir(self, worker, tmp_path):
        assert worker.snapshot_data(tmp_path, "abc1234", keep=3, max_mb=0) is None

    def test_prune_keeps_newest(self, worker, tmp_path):
        backup = tmp_path / "data" / "update_backup"
        backup.mkdir(parents=True)
        for stamp in (
            "data-a-20260901120000",
            "data-b-20260902120000",
            "data-c-20260903120000",
        ):
            (backup / stamp).mkdir()

        worker.prune_snapshots(backup, keep=2)

        remaining = sorted(p.name for p in backup.iterdir())
        assert remaining == ["data-b-20260902120000", "data-c-20260903120000"]


class TestReadOldCommit:
    def test_reads_state_file(self, worker, tmp_path):
        state = tmp_path / "data" / "update_state.json"
        state.parent.mkdir(parents=True)
        state.write_text('{"old_commit": "deadbee"}', encoding="utf-8")
        assert worker.read_old_commit(tmp_path) == "deadbee"

    def test_missing_state_file(self, worker, tmp_path):
        assert worker.read_old_commit(tmp_path) == ""
