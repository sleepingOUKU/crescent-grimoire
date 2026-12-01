"""部署环境自检 — 判断当前进程是否运行在「uv + git 拉取部署」的预期形态下。

更新链路的三个前提在部署时容易被破坏，且症状都很隐蔽：
    1. 运行进程必须来自项目 .venv（uv sync 只同步该环境，否则依赖更新不生效）
    2. uv / git 必须可被应用进程找到（systemd 的 PATH 很精简）
    3. 托管模式下服务管理器必须无条件拉起进程（Restart=always / KeepAlive）

本模块只做只读检查并返回结构化结论，供系统页展示；不修改任何状态。

设计文档: docs/开发与部署/部署指南.md
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 项目根目录（pyproject.toml 所在位置）：core/deploy_env.py 向上 core→crescent→src→根
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent

# 检查项级别（前端按级别着色）
LEVEL_OK = "ok"
LEVEL_INFO = "info"
LEVEL_WARNING = "warning"
LEVEL_ERROR = "error"


def venv_python(project_root: Path | None = None) -> Path | None:
    """项目 .venv 的解释器路径（POSIX: bin/python，Windows: Scripts/python.exe）。"""
    root = project_root or PROJECT_ROOT
    for rel in ("bin/python", "Scripts/python.exe"):
        candidate = root / ".venv" / rel
        if candidate.is_file():
            return candidate
    return None


def _item(level: str, code: str, message: str, hint: str = "") -> dict[str, str]:
    """构造一条检查结论（code 供前端/测试稳定匹配，message 面向用户）。"""
    return {"level": level, "code": code, "message": message, "hint": hint}


def check_interpreter(project_root: Path | None = None) -> dict[str, str]:
    """运行进程的解释器是否就是项目 .venv 的解释器。"""
    root = project_root or PROJECT_ROOT
    expected = venv_python(root)
    if expected is None:
        return _item(
            LEVEL_WARNING,
            "venv_missing",
            "项目 .venv 不存在，当前进程使用的是其它 Python 环境",
            "运行 scripts/install.py 或 uv sync 创建 .venv 后再启动",
        )
    try:
        same = Path(sys.executable).resolve() == expected.resolve()
    except OSError:
        same = False
    if same:
        return _item(LEVEL_OK, "venv_ok", f"运行环境为项目 .venv（{expected}）")
    return _item(
        LEVEL_WARNING,
        "venv_mismatch",
        f"当前进程不是项目 .venv 的解释器（当前: {sys.executable}，期望: {expected}）",
        "用 .venv 解释器启动（systemd 模板已按此配置），否则 uv sync 更新的依赖不会生效",
    )


def check_uv(config_manager: Any = None) -> dict[str, str]:
    """uv 是否可用（更新 worker 用它同步依赖）。"""
    configured = ""
    if config_manager is not None:
        try:
            configured = str(config_manager.get_update_config().get("uv_path") or "")
        except Exception as e:  # 配置读取异常不应让自检失败
            logger.warning("读取 update.uv_path 失败: %s", e)
    if configured.strip():
        if Path(configured).expanduser().is_file():
            return _item(LEVEL_OK, "uv_ok", f"uv: {configured}（来自 update.uv_path）")
        return _item(
            LEVEL_WARNING,
            "uv_path_invalid",
            f"update.uv_path 指向的 uv 不存在: {configured}",
            "改为可执行文件的绝对路径，或留空以从 PATH 查找",
        )
    found = shutil.which("uv")
    if found:
        return _item(LEVEL_OK, "uv_ok", f"uv: {found}")
    return _item(
        LEVEL_WARNING,
        "uv_missing",
        "未找到 uv 命令，更新时将退化为 pip install -e .（不带 extras、不按 lockfile）",
        "安装 uv，或在 update.uv_path 配置其绝对路径（systemd 下 PATH 常不含用户目录）",
    )


def check_git(project_root: Path | None = None) -> dict[str, str]:
    """git 是否可用、当前部署是否为 git 仓库。"""
    root = project_root or PROJECT_ROOT
    if shutil.which("git") is None:
        return _item(LEVEL_WARNING, "git_missing", "未找到 git 命令，自动更新不可用")
    if not (root / ".git").exists():
        return _item(
            LEVEL_INFO,
            "not_git_repo",
            "当前部署不是 git 仓库，自动更新不可用（手动更新同样需要 git）",
        )
    return _item(LEVEL_OK, "git_ok", "git 与 git 仓库正常")


def check_supervision() -> dict[str, str]:
    """是否由服务管理器托管（决定更新时重启由谁负责）。"""
    supervised = bool(
        os.environ.get("INVOCATION_ID")
        or os.environ.get("JOURNAL_STREAM")
        or os.environ.get("CRESCENT_SUPERVISED")
    )
    if supervised:
        return _item(
            LEVEL_OK,
            "supervised",
            "由服务管理器托管（更新时由服务管理器重启）",
        )
    return _item(
        LEVEL_INFO,
        "bare_run",
        "裸跑模式（更新时由 worker 自行拉起新进程）",
        "长期运行建议用 systemd/launchd 托管：scripts/install.py --render-unit systemd",
    )


def check_target_branch(update_service: Any = None) -> dict[str, str]:
    """更新目标分支能否解析（detached HEAD / 分支不一致会阻断更新）。"""
    if update_service is None:
        return _item(LEVEL_INFO, "update_unavailable", "更新服务未初始化")
    try:
        remote, branch = update_service.resolve_target_ref()
    except Exception as e:  # UpdateError 及其它解析失败都归为不可用
        return _item(
            LEVEL_WARNING,
            "target_unresolved",
            f"更新目标分支无法解析: {e}",
        )
    return _item(LEVEL_OK, "target_resolved", f"更新目标: {remote}/{branch}")


def check_auth(config_manager: Any = None) -> dict[str, str]:
    """认证是否已初始化为非默认状态。"""
    if config_manager is None:
        return _item(LEVEL_INFO, "auth_unknown", "无法读取认证配置")
    try:
        auth_cfg = config_manager.get("auth", {}) or {}
    except Exception as e:
        logger.warning("读取 auth 配置失败: %s", e)
        return _item(LEVEL_INFO, "auth_unknown", "无法读取认证配置")
    if not auth_cfg.get("enabled", False):
        return _item(
            LEVEL_WARNING,
            "auth_disabled",
            "未启用登录认证，任何能访问该端口的人都可以使用",
            "在配置中开启 auth.enabled，并设置用户名与密码哈希",
        )
    if auth_cfg.get("must_change_password", False):
        return _item(
            LEVEL_WARNING,
            "password_unchanged",
            "管理员仍在使用初始密码（must_change_password=true）",
            "登录后立即修改密码",
        )
    return _item(LEVEL_OK, "auth_ok", "登录认证已启用")


def check_data_version(project_root: Path | None = None) -> dict[str, str]:
    """数据格式版本与当前代码是否匹配（回滚保护）。"""
    from crescent.core.data_version import CURRENT_DATA_VERSION, read_data_version

    current = read_data_version(project_root)
    if current is None:
        return _item(LEVEL_INFO, "data_version_unknown", "数据格式版本标记缺失（启动时会初始化）")
    if current > CURRENT_DATA_VERSION:
        return _item(
            LEVEL_ERROR,
            "data_version_downgrade",
            f"数据由更新版本写入（数据 v{current} > 代码 v{CURRENT_DATA_VERSION}）",
            "用更新版本启动，或从 data/update_backup/ 的快照恢复数据",
        )
    return _item(
        LEVEL_OK, "data_version_ok", f"数据格式版本 v{current}（代码支持 v{CURRENT_DATA_VERSION}）"
    )


def check_environment(
    config_manager: Any = None,
    update_service: Any = None,
    project_root: Path | None = None,
) -> list[dict[str, str]]:
    """执行全部部署环境自检，返回结论列表（只读，不抛异常）。"""
    checks = [
        check_interpreter(project_root),
        check_uv(config_manager),
        check_git(project_root),
        check_supervision(),
        check_target_branch(update_service),
        check_auth(config_manager),
        check_data_version(project_root),
    ]
    return checks


def summarize(checks: list[dict[str, str]]) -> dict[str, int]:
    """按级别统计结论数量。"""
    summary = {LEVEL_OK: 0, LEVEL_INFO: 0, LEVEL_WARNING: 0, LEVEL_ERROR: 0}
    for item in checks:
        level = item.get("level", LEVEL_INFO)
        summary[level] = summary.get(level, 0) + 1
    return summary
