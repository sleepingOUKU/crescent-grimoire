"""平台检测与系统信息工具模块。

提供：
- 当前平台名称检测（windows / macos / linux）
- 平台兼容性检查
- 系统信息摘要（供 LLM 上下文注入）
"""

from __future__ import annotations

import platform
import shutil
from pathlib import Path

# ── 平台常量 ──────────────────────────────────────────────────────

PLATFORM_WINDOWS = "windows"
PLATFORM_MACOS = "macos"
PLATFORM_LINUX = "linux"
PLATFORM_ALL = "all"

_VALID_PLATFORMS = {PLATFORM_WINDOWS, PLATFORM_MACOS, PLATFORM_LINUX, PLATFORM_ALL}


def get_current_platform() -> str:
    """获取当前操作系统平台标识。

    Returns:
        "windows" | "macos" | "linux"
    """
    system = platform.system()
    if system == "Windows":
        return PLATFORM_WINDOWS
    elif system == "Darwin":
        return PLATFORM_MACOS
    else:
        # Linux, FreeBSD 等归为 linux
        return PLATFORM_LINUX


def is_platform_supported(supported_platforms: list[str]) -> bool:
    """检查当前平台是否在支持列表中。

    Args:
        supported_platforms: 支持的平台列表，["all"] 表示全平台支持

    Returns:
        True 表示当前平台支持
    """
    if not supported_platforms:
        return True
    if PLATFORM_ALL in supported_platforms:
        return True
    return get_current_platform() in supported_platforms


def get_system_info_summary() -> str:
    """获取系统信息摘要，用于注入 LLM 上下文。

    返回简洁的系统信息字符串，包含：
    - 操作系统
    - 架构
    - Python 版本
    - Shell 环境
    - 主机名
    """
    system = platform.system()
    release = platform.release()
    machine = platform.machine()
    python_version = platform.python_version()
    hostname = platform.node()

    # 检测 shell 环境
    shell = _detect_shell()

    # 检测包管理器
    package_managers = _detect_package_managers()

    lines = [
        f"操作系统: {system} {release} ({machine})",
        f"Python: {python_version}",
        f"Shell: {shell}",
        f"主机名: {hostname}",
    ]

    if package_managers:
        lines.append(f"包管理器: {', '.join(package_managers)}")

    # 磁盘空间
    try:
        disk = shutil.disk_usage(str(Path.home()))
        free_gb = disk.free / (1024**3)
        lines.append(f"磁盘可用: {free_gb:.1f} GB")
    except OSError:
        pass

    return "\n".join(lines)


def _detect_shell() -> str:
    """检测当前 shell 环境。"""
    import os

    system = platform.system()

    if system == "Windows":
        # 检查常见 Windows shell
        comspec = os.environ.get("COMSPEC", "")
        if "powershell" in comspec.lower():
            return "PowerShell"
        if comspec:
            return f"cmd ({comspec})"
        # 检查是否在 Git Bash 中
        if os.environ.get("MSYSTEM"):
            return f"Git Bash ({os.environ['MSYSTEM']})"
        return "cmd"
    else:
        # Unix-like
        shell_env = os.environ.get("SHELL", "")
        if shell_env:
            return Path(shell_env).name
        return "unknown"


def _detect_package_managers() -> list[str]:
    """检测系统中可用的包管理器。"""
    managers = []
    system = platform.system()

    if system == "Windows":
        if shutil.which("choco"):
            managers.append("chocolatey")
        if shutil.which("scoop"):
            managers.append("scoop")
        if shutil.which("winget"):
            managers.append("winget")
    elif system == "Darwin":
        if shutil.which("brew"):
            managers.append("homebrew")
        if shutil.which("port"):
            managers.append("macports")
    else:
        # Linux
        if shutil.which("apt"):
            managers.append("apt")
        if shutil.which("yum"):
            managers.append("yum")
        if shutil.which("dnf"):
            managers.append("dnf")
        if shutil.which("pacman"):
            managers.append("pacman")
        if shutil.which("apk"):
            managers.append("apk")

    # 通用
    if shutil.which("pip"):
        managers.append("pip")
    if shutil.which("npm"):
        managers.append("npm")

    return managers
