"""版本号单一真源校验。

pyproject.toml 不再静态写 version，而是通过 [tool.setuptools.dynamic]
读取 src/crescent/__init__.py 的 __version__；本测试防止有人把静态版本写回去
或让两处再次漂移。
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from crescent import __version__

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_pyproject_uses_dynamic_version():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    assert "version" not in project, "pyproject 不应再写静态 version"
    assert "version" in project.get("dynamic", []), "project.dynamic 必须包含 version"
    assert data["tool"]["setuptools"]["dynamic"]["version"] == {
        "attr": "crescent.__version__"
    }


def test_installed_metadata_matches_code_constant():
    """已安装环境中，包元数据版本必须与代码常量一致。"""
    metadata = pytest.importorskip("importlib.metadata")
    try:
        installed = metadata.version("crescent-grimoire")
    except metadata.PackageNotFoundError:  # pragma: no cover - 未安装的运行方式
        pytest.skip("crescent-grimoire 未安装，跳过元数据比对")
    assert installed == __version__


def test_version_is_pep440_ish():
    parts = __version__.split(".")
    assert len(parts) >= 2 and all(part.isdigit() for part in parts[:2])
