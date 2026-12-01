"""数据格式版本标记（crescent.core.data_version）测试。

覆盖：
- 首次启动初始化标记
- 版本一致时不写盘
- 旧数据 + 注册迁移 → 依次执行并提升版本
- 数据版本高于代码（回滚场景）→ 拒绝启动
- 标记缺失/损坏/迁移缺失/迁移失败的容错
"""

from __future__ import annotations

import pytest

from crescent.core.data_version import (
    CURRENT_DATA_VERSION,
    DataVersionError,
    check_and_migrate,
    read_data_version,
    write_data_version,
)


class TestReadWrite:
    def test_write_then_read(self, tmp_path):
        write_data_version(7, tmp_path)
        assert read_data_version(tmp_path) == 7
        assert (tmp_path / "data" / ".data_version").read_text(encoding="utf-8").strip() == "7"

    def test_read_missing(self, tmp_path):
        assert read_data_version(tmp_path) is None

    def test_read_corrupt_is_none(self, tmp_path):
        path = tmp_path / "data" / ".data_version"
        path.parent.mkdir(parents=True)
        path.write_text("v1-beta", encoding="utf-8")
        assert read_data_version(tmp_path) is None


class TestCheckAndMigrate:
    def test_initializes_on_first_run(self, tmp_path):
        result = check_and_migrate(tmp_path)
        assert result["action"] == "initialized"
        assert result["from"] is None
        assert read_data_version(tmp_path) == CURRENT_DATA_VERSION

    def test_ok_when_versions_match(self, tmp_path):
        write_data_version(CURRENT_DATA_VERSION, tmp_path)
        result = check_and_migrate(tmp_path)
        assert result["action"] == "ok"
        assert result["to"] == CURRENT_DATA_VERSION

    def test_migrates_from_older_version(self, tmp_path, monkeypatch):
        """旧数据版本 + 注册迁移 → 执行迁移并提升标记。"""
        monkeypatch.setattr("crescent.core.data_version.CURRENT_DATA_VERSION", 3)
        write_data_version(1, tmp_path)
        calls: list[int] = []

        result = check_and_migrate(
            tmp_path,
            migrations={2: lambda: calls.append(2), 3: lambda: calls.append(3)},
        )

        assert result["action"] == "migrated"
        assert result["from"] == 1
        assert calls == [2, 3]
        assert read_data_version(tmp_path) == 3

    def test_downgrade_raises(self, tmp_path):
        write_data_version(CURRENT_DATA_VERSION + 1, tmp_path)
        with pytest.raises(DataVersionError, match="更新版本写入"):
            check_and_migrate(tmp_path)

    def test_missing_migration_raises(self, tmp_path, monkeypatch):
        monkeypatch.setattr("crescent.core.data_version.CURRENT_DATA_VERSION", 3)
        write_data_version(2, tmp_path)
        with pytest.raises(DataVersionError, match="缺少 v3 的数据迁移"):
            check_and_migrate(tmp_path, migrations={})

    def test_migration_failure_raises_and_keeps_old_marker(self, tmp_path, monkeypatch):
        monkeypatch.setattr("crescent.core.data_version.CURRENT_DATA_VERSION", 2)
        write_data_version(1, tmp_path)

        def boom() -> None:
            raise RuntimeError("磁盘满")

        with pytest.raises(DataVersionError, match="数据迁移 v1 → v2 失败"):
            check_and_migrate(tmp_path, migrations={2: boom})
        assert read_data_version(tmp_path) == 1  # 失败时不得提升版本

    def test_corrupt_marker_reinitialized(self, tmp_path):
        path = tmp_path / "data" / ".data_version"
        path.parent.mkdir(parents=True)
        path.write_text("not-a-number", encoding="utf-8")

        result = check_and_migrate(tmp_path)

        assert result["action"] == "initialized"
        assert read_data_version(tmp_path) == CURRENT_DATA_VERSION
