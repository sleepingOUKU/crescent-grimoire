"""System operation tools — command execution, system info, process management, network diagnostics."""  # noqa: E501

from __future__ import annotations

import logging
import os
import platform
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.capability.tool.platform_utils import PLATFORM_WINDOWS, get_current_platform
from crescent.models.tool import ToolCallResult, ToolMeta

logger = logging.getLogger(__name__)

_MAX_COMMAND_TIMEOUT = 60  # seconds
_MAX_OUTPUT_SIZE = 1024 * 1024  # 1 MB
_CPU_SAMPLE_INTERVAL = 0.1  # seconds — 进程 CPU% 二次采样间隔（用于建立 psutil 基线）

#: 平台 shell 说明（进工具描述，让模型知道该用哪种语法）
_SHELL_DESC = (
    "Windows cmd.exe，需要 PowerShell 时显式 powershell -Command"
    if platform.system() == "Windows"
    else "POSIX sh，需要 bash/zsh 特性时显式 bash -c"
)

_RM_WRAPPERS = frozenset({"sudo", "doas", "command", "env", "time", "nice", "nohup"})
_GLOB_CHARS = "*?["

# ── 递归删除识别（按平台分流） ──────────────────────────────────────
# 删除目标的判定是「路径语义」，两套语法都要认：
#   POSIX:   rm -rf <dir> / sudo rm -r <dir>
#   Windows: rmdir /s /q <dir>、rd /s <dir>、del /f /s /q <dir>\*
#            powershell "Remove-Item -Recurse -Force <dir>"
#            （PowerShell 里 rm / rmdir / rd / del / erase 都是 Remove-Item 别名）
#: Windows 下等价于递归删除的命令名（cmd 内建 + PowerShell 及其别名）
_WINDOWS_DELETE_CMDS = frozenset({"rm", "remove-item", "ri", "rmdir", "rd", "del", "erase"})
#: 外壳包装：`cmd /c <cmd>`、`powershell -Command "<cmd>"` 等
_WINDOWS_WRAPPERS = frozenset({"cmd", "call", "powershell", "pwsh"})


def _shorten(text: str, limit: int = 200) -> str:
    """压成单行并截断，用于日志（保留排查所需上下文又不炸日志）。"""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _build_command_env() -> dict[str, str]:
    """命令执行环境：检测到虚拟环境时把其 bin/Scripts 前置到 PATH。

    部署形态（systemd/launchd、Windows 服务）下 PATH 极简，命令里的
    `python` / `pip` / `uv` 可能解析不到应用自己的解释器（与 update_worker
    「优先 .venv 解释器」是同一类问题）。非虚拟环境下保持原样。
    """
    env = os.environ.copy()
    if sys.prefix == sys.base_prefix:
        return env
    bin_dir = Path(sys.executable).parent
    if not bin_dir.is_dir():
        return env
    sep = os.pathsep
    parts = [p for p in (env.get("PATH") or "").split(sep) if p]
    if str(bin_dir) not in parts:
        env["PATH"] = sep.join([str(bin_dir), *parts])
    env.setdefault("VIRTUAL_ENV", sys.prefix)
    return env


def _protected_roots(ctx: ToolContext) -> list[Path]:
    """受保护目录：应用运行目录 / 数据目录及其父（项目根）/ 工作区根 / 家目录。"""
    candidates: list[Path | None] = [
        Path.cwd(),
        ctx.data_dir,
        ctx.data_dir.parent if ctx.data_dir else None,
        ctx.workspace_root,
        Path.home(),
    ]
    roots: list[Path] = []
    for cand in candidates:
        if cand is None:
            continue
        try:
            resolved = Path(cand).resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _command_name(token: str, platform_name: str) -> str:
    """取词表里的命令名：去掉目录前缀，Windows 再去掉 .exe 后缀并小写。"""
    if platform_name == PLATFORM_WINDOWS:
        name = token.replace("/", "\\").rsplit("\\", 1)[-1]
        if name.lower().endswith(".exe"):
            name = name[:-4]
        return name.lower()
    return os.path.basename(token)


def _strip_quotes(token: str) -> str:
    """去掉整词外层成对引号（Windows 切词关闭转义处理，引号会留在词里）。"""
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    return token


def _split_command_args(segment: str, platform_name: str) -> list[str]:
    """按目标平台切词。

    Windows 不能走 shlex 的 POSIX 模式：它把反斜杠当转义符，
    `rmdir /s /q C:\\data` 会被切成 `C:data`，路径语义直接丢掉。改用
    posix=False 切词（保留反斜杠，引号留在词里）后手工去掉成对引号。
    """
    if platform_name != PLATFORM_WINDOWS:
        try:
            return shlex.split(segment)
        except ValueError:
            return []
    try:
        parts = shlex.split(segment, posix=False)
    except ValueError:
        return []
    return [_strip_quotes(p) for p in parts]


def _is_cmd_flag(token: str) -> bool:
    """cmd 风格旗标：/s、/q、/sq、/s/q（路径 /tmp、/dev/sda 不算）。"""
    if not token.startswith("/") or len(token) < 2:
        return False
    body = token[1:]
    parts = body.split("/")
    if all(len(p) == 1 and p.isalpha() for p in parts):
        return True
    return len(parts) == 1 and len(body) <= 2 and body.isalpha()


def _is_recursive_delete_flag(token: str) -> bool:
    """该参数是否表示「递归」：cmd 的 /s，或 PowerShell/POSIX 的 -r / -recurse。"""
    if _is_cmd_flag(token):
        return "s" in token[1:].lower()
    if token.startswith("-") and not token.startswith("--"):
        return token.lstrip("-").lower() in {"r", "rf", "fr", "recurse", "recursive"}
    return token.lower() in {"--recurse", "--recursive"}


def _unwrap_windows_wrappers(parts: list[str]) -> list[str]:
    """剥掉 `cmd /c …`、`powershell -Command …` 外壳，返回真正执行的词表。"""
    for _ in range(4):  # 嵌套外壳有界，避免异常输入下的死循环
        if not parts:
            return []
        if _command_name(parts[0], PLATFORM_WINDOWS) not in _WINDOWS_WRAPPERS:
            return parts
        rest = parts[1:]
        index = 0
        while index < len(rest) and rest[index].startswith(("/", "-")):
            index += 1
        parts = rest[index:]
    return parts


def _windows_recursive_delete_targets(parts: list[str]) -> list[str]:
    """Windows 侧的递归删除目标（rmdir /s、del /s、Remove-Item -Recurse）。"""
    parts = _unwrap_windows_wrappers(parts)
    # `cmd /c "rmdir /s /q C:\\x"` 整条被引号包住时只剩一个带空格的词，再切一次
    if len(parts) == 1 and " " in parts[0]:
        parts = _unwrap_windows_wrappers(_split_command_args(parts[0], PLATFORM_WINDOWS))
    if not parts or _command_name(parts[0], PLATFORM_WINDOWS) not in _WINDOWS_DELETE_CMDS:
        return []
    recursive = False
    targets: list[str] = []
    for token in parts[1:]:
        if _is_cmd_flag(token) or token.startswith("-"):
            if _is_recursive_delete_flag(token):
                recursive = True
            continue
        targets.append(token)
    return targets if recursive else []


def _posix_recursive_delete_targets(parts: list[str]) -> list[str]:
    """POSIX 侧的递归删除目标（rm -r / -rf / --recursive）。"""
    rm_idx: int | None = None
    if parts and os.path.basename(parts[0]) == "rm":
        rm_idx = 0
    elif len(parts) > 1 and parts[0] in _RM_WRAPPERS and os.path.basename(parts[1]) == "rm":
        rm_idx = 1
    if rm_idx is None:
        return []

    recursive = False
    targets: list[str] = []
    for token in parts[rm_idx + 1 :]:
        if token.startswith("-"):
            if token == "--recursive" or (
                not token.startswith("--") and ("r" in token[1:] or "R" in token[1:])
            ):
                recursive = True
            continue
        targets.append(token)
    return targets if recursive else []


def _recursive_delete_targets(segment: str, platform_name: str | None = None) -> list[str]:
    """提取命令段里递归删除的目标；非递归或无法解析返回空。

    只认段首的删除命令，或前置常见包装命令（sudo/env/time…、cmd /c、
    powershell -Command）后的删除命令——避免把 `echo rm -rf /x` 这类纯文本
    误判成删除。删除语法按平台分流（缺省当前平台），见模块内 _WINDOWS_DELETE_CMDS。
    """
    active_platform = platform_name or get_current_platform()
    parts = _split_command_args(segment, active_platform)
    if not parts:
        return []
    if active_platform == PLATFORM_WINDOWS:
        return _windows_recursive_delete_targets(parts)
    return _posix_recursive_delete_targets(parts)


def _is_windows_drive_root(text: str) -> bool:
    """`C:` / `C:\\` / `C:\\\\` 这类盘根（`C:\\proj` 不算）。"""
    return (
        len(text) >= 2
        and text[0].isalpha()
        and text[1] == ":"
        and all(c in "\\/" for c in text[2:])
    )


def _resolve_target_path(
    target: str, base: Path, platform_name: str | None = None
) -> Path | None:
    """把 shell 里的路径参数解析为绝对路径；含通配符时取通配符前的基础目录。"""
    is_windows = (platform_name or get_current_platform()) == PLATFORM_WINDOWS
    text = target.strip()
    if not text:
        return None
    glob_positions = [text.find(c) for c in _GLOB_CHARS if c in text]
    glob_idx = min(glob_positions) if glob_positions else -1
    if glob_idx == 0:
        text = "."  # rm -rf * 等价于清空当前目录
    elif glob_idx > 0:
        text = text[:glob_idx]
    if is_windows:
        # 盘根归一为 `C:\\`：Path("C:") 是「该盘当前目录」这类相对路径，
        # 直接 resolve 会落到错误位置（`del /s /q C:\\*` 的基础目录正是 C:\\）
        if _is_windows_drive_root(text):
            text = f"{text[0]}:\\"
        else:
            text = text.rstrip("\\/") or "."
    else:
        text = text.rstrip("/") or "/"
    text = os.path.expanduser(text)
    path = Path(text)
    if not path.is_absolute():
        path = base / path
    try:
        return path.resolve()
    except OSError:
        return None


def check_protected_root_deletion(
    command: str,
    work_dir: str | None,
    ctx: ToolContext,
    platform_name: str | None = None,
) -> str | None:
    """递归删除命中受保护目录时返回拒绝文案，否则 None。

    与 danger_rules 的分工：正则规则判「命令长什么样」（sudo、rm -r 等），
    本检查判「删到哪里」——路径语义要解析之后才知道，正则做不到。受保护
    目录含项目根/数据目录/工作区根/家目录，以及它们的任意祖先（删 /Users
    同样会波及家目录）。段间的 `cd <dir>` 会被跟踪，`cd /tmp/x && rm -rf *`
    按 /tmp/x 解析，不会被项目根误拦。

    删除语法按平台分流（platform_name 缺省当前平台）：POSIX 认 `rm -rf`，
    Windows 认 `rmdir /s`、`rd /s`、`del|erase /s`、`Remove-Item -Recurse`
    （含 cmd / PowerShell 外壳）——两边各拦各的，互不误判。
    """
    from crescent.capability.tool.builtins.command_policy import split_command_segments

    active_platform = platform_name or get_current_platform()
    segments = split_command_segments(command)
    if not segments:
        return None
    base = Path(work_dir) if work_dir else Path.cwd()
    roots = _protected_roots(ctx)
    for segment in segments:
        parts = _split_command_args(segment, active_platform)
        if not parts:
            continue
        # 跟踪段间 cd，让后续段的相对路径按切换后的目录解析
        if _command_name(parts[0], active_platform) in {"cd", "chdir"}:
            if len(parts) == 1:
                base = Path.home()
            elif len(parts) == 2:
                base = _resolve_target_path(parts[1], base, active_platform) or base
            continue
        for target in _recursive_delete_targets(segment, active_platform):
            resolved = _resolve_target_path(target, base, active_platform)
            if resolved is None:
                continue
            for root in roots:
                if resolved == root or root.is_relative_to(resolved):
                    return (
                        f"操作被安全策略拦截（受保护目录）: 递归删除目标是 {resolved}\n"
                        f"受保护范围: 应用运行目录 / 数据目录 / 工作区 / 用户主目录\n"
                        f"建议: 把删除范围收窄到具体子目录（如 node_modules、build/），"
                        f"不要删除目录本身"
                    )
    return None


def _truncate_output(text: str, limit: int = _MAX_OUTPUT_SIZE) -> str:
    """超长输出保留头+尾：命令的报错与汇总通常在尾部（旧实现只留头）。"""
    if len(text) <= limit:
        return text
    half = limit // 2
    omitted = len(text) - half * 2
    return (
        text[:half]
        + f"\n... (中间省略 {omitted} 字符，原文共 {len(text)} 字符) ...\n"
        + text[-half:]
    )


def _terminate_process_tree(proc: subprocess.Popen[str], is_windows: bool) -> None:
    """超时清理：终止整条进程树。

    `shell=True` 下直接 kill 只杀 shell 本身，真正的命令可能是孙进程；
    POSIX 走进程组（start_new_session 建立的会话），Windows 走 taskkill /T。
    """
    if is_windows:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
            )
        except Exception as e:  # 清理失败不应掩盖原始超时错误
            logger.warning("taskkill 清理进程树失败: %s", e)
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()


def _run_command(command: str, work_dir: str | None, timeout: int) -> tuple[str, str, int]:
    """执行命令，返回 (stdout, stderr, returncode)。

    - stdin 指向 DEVNULL：交互式命令立即失败，而不是挂到超时才报错；
    - 输出按 UTF-8 解码（errors=replace）：Windows 下 GBK/UTF-8 混用不再抛
      UnicodeDecodeError；
    - POSIX 新建会话 / Windows 新建进程组并隐藏控制台窗口：支撑整组清理。
    """
    is_windows = platform.system() == "Windows"
    kwargs: dict[str, Any] = {
        "shell": True,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "stdin": subprocess.DEVNULL,
        "encoding": "utf-8",
        "errors": "replace",
        "cwd": work_dir,
        "env": _build_command_env(),
    }
    if is_windows:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(command, **kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return stdout or "", stderr or "", int(proc.returncode)
    except subprocess.TimeoutExpired:
        _terminate_process_tree(proc, is_windows)
        raise

# ── psutil 可选导入 ──────────────────────────────────────────────

try:
    import psutil

    _HAS_PSUTIL = True
except ImportError:
    _HAS_PSUTIL = False


class CommandExecutorTool(BaseTool):
    """执行系统命令。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="command_executor",
            capability_tags=["execution"],
            description=(
                f"在系统 shell 中执行命令（{_SHELL_DESC}）。超时上限 60s，"
                "可用 cwd 参数指定工作目录（优先于 cd &&）。只读命令"
                "（ls / cat / git log / grep 等）可与其它只读调用同轮并行；"
                "会改变系统状态的命令建议单独一轮执行以便观察结果，"
                "且可能触发人工确认。"
                "结果含 stdout/stderr 与 exit code，非零退出不视为工具故障。"
            ),
            category="command",
            keywords=["command", "execute", "命令", "执行", "shell", "run", "terminal"],
            param_schema={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的 shell 命令"},
                    "timeout": {
                        "type": "integer",
                        "description": "超时秒数，最大 60",
                        "default": 30,
                    },
                    "cwd": {"type": "string", "description": "工作目录（可选）"},
                },
                "required": ["command"],
            },
            is_core=True,
            requires_confirmation=True,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        command = params["command"]
        timeout = min(params.get("timeout", 30), _MAX_COMMAND_TIMEOUT)

        # 安全检查: 危险命令拦截（统一读取 danger_rules 配置，工具内兜底；
        # confirm 类规则由 ToolManager 审批链路处理，此处仅执行 block）
        blocked = self._check_danger_block(command, ctx)
        if blocked is not None:
            return blocked

        work_dir, cwd_error = self._resolve_work_dir(ctx, params.get("cwd"))
        if cwd_error is not None:
            return cwd_error

        # 受保护目录拦截（正则规则判命令形态，这里判删除目标路径）
        protection_error = check_protected_root_deletion(command, work_dir, ctx)
        if protection_error:
            logger.warning(
                "Command blocked by protected-root guard: %s", _shorten(command)
            )
            return ToolCallResult(success=False, error=protection_error)

        return self._run_command_result(command, work_dir, timeout)

    @staticmethod
    def _check_danger_block(command: str, ctx: ToolContext) -> ToolCallResult | None:
        """危险命令拦截；命中 block 规则时返回失败结果，否则返回 None。

        统一读取 danger_rules 配置，配置缺失（如单测直接调用）时用内置默认
        规则兜底；confirm 类规则由 ToolManager 审批链路处理，此处仅执行 block。
        """
        from crescent.capability.tool.builtins.danger_guard import (
            DEFAULT_COMMAND_RULES,
            check_danger,
            format_block_error,
        )

        danger_rules: dict = {}
        config_mgr = ctx.extras.get("config_manager")
        if config_mgr is not None:
            try:
                danger_rules = config_mgr.get_computer_access_config().get("danger_rules") or {}
            except Exception as e:
                logger.warning("读取 danger_rules 失败（回退内置默认）: %s", e)
        if not danger_rules.get("command_executor"):
            # 配置缺失（如单测直接调用）时用内置默认规则兜底，保持拦截能力
            danger_rules = {**danger_rules, "command_executor": DEFAULT_COMMAND_RULES}
        verdict = check_danger("command_executor", {"command": command}, danger_rules)
        if verdict is not None and verdict[0] == "block":
            rule = verdict[1]
            logger.warning(
                "Command blocked by security policy: %s (pattern: %s)",
                command,
                rule.get("pattern"),
            )
            return ToolCallResult(success=False, error=format_block_error("command_executor", rule))
        return None

    @staticmethod
    def _resolve_work_dir(
        ctx: ToolContext, cwd: str | None
    ) -> tuple[str | None, ToolCallResult | None]:
        """解析并校验工作目录，返回 (work_dir, 失败结果)；未指定时返回 (None, None)。"""
        if not cwd:
            return None, None
        try:
            safe_cwd = ctx.resolve_safe_path(cwd)
        except PermissionError as e:
            return None, ToolCallResult(success=False, error=str(e))
        if not safe_cwd.is_dir():
            return None, ToolCallResult(
                success=False,
                error=(f"Working directory not found: {cwd}\n请确认路径是否存在或使用绝对路径"),
            )
        return str(safe_cwd), None

    @staticmethod
    def _run_command_result(command: str, work_dir: str | None, timeout: int) -> ToolCallResult:
        """执行命令，并把 stdout/stderr/退出码、超时与各类异常统一渲染为工具结果。"""
        from crescent.capability.tool.builtins.command_policy import classify_command

        started = time.monotonic()
        try:
            stdout, stderr, returncode = _run_command(command, work_dir, timeout)
            elapsed = time.monotonic() - started

            output_parts = []
            if stdout:
                output_parts.append(f"stdout: {stdout}")
            if stderr:
                output_parts.append(f"stderr: {stderr}")
            output_parts.append(f"exit code: {returncode}")
            output = _truncate_output("\n".join(output_parts))

            # 结构化一行：排查"这次到底跑了什么、结果如何"不必翻全量日志
            logger.info(
                "[cmd] mode=%s exit=%s elapsed=%.2fs cwd=%s cmd=%s",
                classify_command(command),
                returncode,
                elapsed,
                work_dir or "-",
                _shorten(command),
            )
            # 非零退出（grep 无匹配、diff 有差异、命令失败）仍算「执行成功」：
            # 成败语义由 exit_code 与 stderr 表达，避免把正常的非零返回误判为
            # 工具故障（会污染循环守卫的失败风暴判定）。elapsed 不再进结果，
            # 保证同命令重复执行的结果可复现（循环守卫结果指纹依赖这一点）。
            return ToolCallResult(success=True, result=output, exit_code=returncode)

        except subprocess.TimeoutExpired:
            logger.warning("Command timed out: %s (%ds)", command, timeout)
            return ToolCallResult(
                success=False,
                error=(
                    f"Command timed out after {timeout}s\n"
                    f"命令: {command}\n"
                    f"已终止整条进程树（含后台子进程）\n"
                    f"可能原因: 命令卡住、等待用户输入或网络阻塞\n"
                    f"建议:\n"
                    f"  1. 检查命令是否有交互提示（stdin 已禁用，交互命令会直接失败）\n"
                    f"  2. 增加 timeout 参数（当前 {timeout}s，上限 {_MAX_COMMAND_TIMEOUT}s）\n"
                    f"  3. 使用后台执行并重定向日志"
                ),
            )
        except FileNotFoundError:
            logger.error("Command not found: %s", command)
            return ToolCallResult(
                success=False,
                error=(
                    f"Command not found: {command.split()[0]}\n"
                    f"请确认:\n"
                    f"  1. 命令是否安装在系统中\n"
                    f"  2. PATH 环境变量是否正确\n"
                    f"  3. 使用 which/where 查找命令路径"
                ),
            )
        except PermissionError:
            logger.error("Permission denied for command: %s", command)
            return ToolCallResult(
                success=False,
                error=(
                    f"Permission denied: {command.split()[0]}\n请使用 sudo 或以 root 身份重新执行"
                ),
            )
        except Exception as e:
            logger.error("Command execution failed: %s, error: %s", command, e)
            return ToolCallResult(
                success=False,
                error=(
                    f"Command execution failed: {type(e).__name__}: {e}\n"
                    f"命令: {command}\n"
                    f"详细错误信息已记录在日志中"
                ),
            )


class SystemInfoTool(BaseTool):
    """获取系统信息。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="system_info",
            capability_tags=["system"],
            description="获取当前系统信息（操作系统、Python 版本、磁盘空间、内存等）。",
            category="system",
            keywords=["system", "info", "系统", "信息", "platform", "disk", "memory"],
            param_schema={"type": "object", "properties": {}},
            is_core=False,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        info: dict[str, str] = {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "architecture": platform.machine(),
            "hostname": platform.node(),
            "cwd": str(Path.cwd()),
            "data_dir": str(ctx.data_dir),
        }

        # 磁盘空间
        try:
            disk = shutil.disk_usage(str(ctx.data_dir))
            info["disk_total"] = ctx.format_size(disk.total)
            info["disk_used"] = ctx.format_size(disk.used)
            info["disk_free"] = ctx.format_size(disk.free)
            info["disk_usage"] = f"{disk.used / disk.total * 100:.1f}%"
        except OSError:
            pass

        # 内存信息（跨平台统一走 psutil；不可用时降级到平台分支）
        if _HAS_PSUTIL:
            try:
                vm = psutil.virtual_memory()
                info["mem_total"] = ctx.format_size(vm.total)
                info["mem_used"] = ctx.format_size(vm.used)
                info["mem_available"] = ctx.format_size(vm.available)
                info["mem_usage"] = f"{vm.percent:.1f}%"
            except Exception:  # noqa: BLE001 — 采集失败不应影响其它字段
                pass
        else:
            # 降级：Linux /proc/meminfo
            try:
                with open("/proc/meminfo") as f:
                    for line in f:
                        if line.startswith("MemTotal:"):
                            kb = int(line.split()[1])
                            info["mem_total"] = ctx.format_size(kb * 1024)
                        elif line.startswith("MemAvailable:"):
                            kb = int(line.split()[1])
                            info["mem_available"] = ctx.format_size(kb * 1024)
            except (FileNotFoundError, PermissionError):
                pass

            # 降级：macOS sysctl
            if platform.system() == "Darwin":
                try:
                    result = subprocess.run(
                        ["sysctl", "-n", "hw.memsize"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    if result.returncode == 0:
                        info["mem_total"] = ctx.format_size(int(result.stdout.strip()))
                except (subprocess.TimeoutExpired, ValueError):
                    pass

        info["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        lines = [f"  {k}: {v}" for k, v in info.items()]
        return ToolCallResult(success=True, result="System Info:\n" + "\n".join(lines))


# ═══════════════════════════════════════════════════════════════════
# ProcessManagerTool
# ═══════════════════════════════════════════════════════════════════


class ProcessManagerTool(BaseTool):
    """进程管理 — 列出、查看、终止进程。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="process_manager",
            capability_tags=["execution"],
            description="管理系统进程：列出进程、查看详情、终止进程。",
            category="system",
            keywords=[
                "process",
                "pid",
                "kill",
                "ps",
                "进程",
                "终止",
                "管理",
                "运行",
                "task",
            ],
            param_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作类型",
                        "enum": ["list", "info", "kill"],
                    },
                    "pid": {
                        "type": "integer",
                        "description": "进程 PID（info/kill 时使用）",
                    },
                    "name_pattern": {
                        "type": "string",
                        "description": "进程名匹配模式（list 时使用）",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最大返回数",
                        "default": 20,
                    },
                },
                "required": ["action"],
            },
            is_core=False,
            requires_confirmation=True,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        if not _HAS_PSUTIL:
            return ToolCallResult(
                success=False,
                error="psutil is not installed. Run: pip install psutil",
            )

        action = params.get("action", "")
        handlers = {
            "list": self._list,
            "info": self._info,
            "kill": self._kill,
        }
        handler = handlers.get(action)
        if handler is None:
            return ToolCallResult(
                success=False,
                error=f"Unknown action '{action}'. Supported: {list(handlers.keys())}",
            )
        try:
            return handler(params, ctx)
        except Exception as e:
            logger.error("ProcessManager %s failed: %s", action, e)
            return ToolCallResult(success=False, error=f"{action} failed: {e}")

    @staticmethod
    def _list(params: dict, ctx: ToolContext) -> ToolCallResult:
        pattern = params.get("name_pattern", "").lower()
        limit = params.get("limit", 20)

        # 先筛出候选进程并触发首轮 cpu_percent 采样（建立基线）。
        # 注意：process_iter 每次都新建 Process 对象，cpu_percent() 首轮恒返回 0.0；
        # 必须间隔后再读一次才有真实值，否则整列 CPU% 恒为 0（旧实现的问题）。
        candidates: list[Any] = []
        for proc in psutil.process_iter(["pid", "name", "memory_percent", "status"]):
            try:
                info = proc.info
                if pattern and pattern not in info["name"].lower():
                    continue
                proc.cpu_percent(None)  # 首轮：建立基线（本体返回 0.0，忽略）
                candidates.append(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        if candidates:
            time.sleep(_CPU_SAMPLE_INTERVAL)
            for proc in candidates:
                try:
                    proc.info["cpu_percent"] = proc.cpu_percent(None)  # 次轮：真实占用
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    proc.info["cpu_percent"] = 0.0

        procs = [p.info for p in candidates]
        procs.sort(key=lambda p: p.get("memory_percent", 0), reverse=True)
        procs = procs[:limit]

        if not procs:
            return ToolCallResult(
                success=True,
                result=f"未找到匹配 '{pattern}' 的进程" if pattern else "无法列出进程",
            )

        lines = [f"进程列表 ({len(procs)} 个, 按内存排序):"]
        lines.append(f"  {'PID':>8}  {'Name':<25}  {'CPU%':>6}  {'Mem%':>6}  {'Status':<10}")
        lines.append(f"  {'-' * 8}  {'-' * 25}  {'-' * 6}  {'-' * 6}  {'-' * 10}")
        for p in procs:
            lines.append(
                f"  {p['pid']:>8}  {p['name']:<25}  "
                f"{p.get('cpu_percent', 0):>6.1f}  "
                f"{p.get('memory_percent', 0):>6.1f}  "
                f"{p.get('status', '?'):<10}"
            )
        return ToolCallResult(success=True, result="\n".join(lines))

    @staticmethod
    def _info(params: dict, ctx: ToolContext) -> ToolCallResult:
        pid = params.get("pid")
        if pid is None:
            return ToolCallResult(success=False, error="pid is required for info")

        try:
            proc = psutil.Process(pid)
            # 预热 cpu_percent：新建 Process 对象首轮采样无基线，恒为 0.0；
            # 短暂间隔后再由 as_dict 读取，cpu_percent 才是真实占用
            proc.cpu_percent(None)
            if proc.is_running():
                time.sleep(_CPU_SAMPLE_INTERVAL)
            info = proc.as_dict(
                attrs=[
                    "pid",
                    "name",
                    "exe",
                    "cwd",
                    "status",
                    "create_time",
                    "cpu_percent",
                    "memory_percent",
                    "num_threads",
                    "username",
                ]
            )
            lines = [f"Process Info (PID {pid}):"]
            for k, v in info.items():
                if k == "create_time" and v:
                    v = datetime.fromtimestamp(v).strftime("%Y-%m-%d %H:%M:%S")
                lines.append(f"  {k}: {v}")
            return ToolCallResult(success=True, result="\n".join(lines))
        except psutil.NoSuchProcess:
            return ToolCallResult(success=False, error=f"Process not found: PID {pid}")
        except psutil.AccessDenied:
            return ToolCallResult(success=False, error=f"Access denied: PID {pid}")

    @staticmethod
    def _kill(params: dict, ctx: ToolContext) -> ToolCallResult:
        pid = params.get("pid")
        if pid is None:
            return ToolCallResult(success=False, error="pid is required for kill")

        # 安全：禁止终止系统进程
        if pid < 1000:
            return ToolCallResult(
                success=False,
                error=f"Cannot kill system process (PID < 1000): {pid}",
            )

        try:
            proc = psutil.Process(pid)
            name = proc.name()
            proc.terminate()
            return ToolCallResult(success=True, result=f"已终止进程: {name} (PID {pid})")
        except psutil.NoSuchProcess:
            return ToolCallResult(success=False, error=f"Process not found: PID {pid}")
        except psutil.AccessDenied:
            return ToolCallResult(success=False, error=f"Access denied: PID {pid}")


# ═══════════════════════════════════════════════════════════════════
# NetworkToolsTool
# ═══════════════════════════════════════════════════════════════════


class NetworkToolsTool(BaseTool):
    """网络诊断 — ping、DNS 查询、端口检查、IP 信息。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="network_tools",
            capability_tags=["network"],
            description="网络诊断工具：ping 主机、DNS 查询、检查端口连通性、获取本地 IP。",
            category="system",
            keywords=[
                "network",
                "ping",
                "dns",
                "port",
                "ip",
                "网络",
                "诊断",
                "连通",
                "域名",
                "端口",
            ],
            param_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作类型",
                        "enum": ["ping", "dns_lookup", "port_check", "local_ip"],
                    },
                    "host": {
                        "type": "string",
                        "description": "目标主机名或 IP",
                    },
                    "port": {
                        "type": "integer",
                        "description": "端口号（port_check 时使用）",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "超时秒数",
                        "default": 5,
                    },
                },
                "required": ["action"],
            },
            is_core=False,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        action = params.get("action", "")
        handlers = {
            "ping": self._ping,
            "dns_lookup": self._dns_lookup,
            "port_check": self._port_check,
            "local_ip": self._local_ip,
        }
        handler = handlers.get(action)
        if handler is None:
            return ToolCallResult(
                success=False,
                error=f"Unknown action '{action}'. Supported: {list(handlers.keys())}",
            )
        try:
            return handler(params)
        except Exception as e:
            logger.debug("NetworkTools %s failed: %s", action, e)
            return ToolCallResult(success=False, error=f"{action} failed: {e}")

    @staticmethod
    def _ping(params: dict) -> ToolCallResult:
        host = params.get("host", "")
        if not host:
            return ToolCallResult(success=False, error="host is required for ping")

        timeout = min(params.get("timeout", 5), 10)
        # macOS/Linux 用 -c, Windows 用 -n
        count_flag = "-c" if platform.system() != "Windows" else "-n"
        try:
            result = subprocess.run(
                [
                    "ping",
                    count_flag,
                    "3",
                    "-W" if platform.system() != "Windows" else "-w",
                    str(timeout),
                    host,
                ],
                capture_output=True,
                text=True,
                timeout=timeout + 5,
            )
            output = result.stdout.strip()
            if result.stderr:
                output += f"\n{result.stderr.strip()}"
            return ToolCallResult(
                success=True, result=output or f"Ping exit code: {result.returncode}"
            )
        except subprocess.TimeoutExpired:
            return ToolCallResult(success=False, error=f"Ping timed out for {host}")
        except FileNotFoundError:
            return ToolCallResult(success=False, error="ping command not found")

    @staticmethod
    def _dns_lookup(params: dict) -> ToolCallResult:
        host = params.get("host", "")
        if not host:
            return ToolCallResult(success=False, error="host is required for dns_lookup")

        try:
            results = socket.getaddrinfo(host, None)
            seen = set()
            lines = [f"DNS lookup for {host}:"]
            for family, _, _, _, addr in results:
                ip = addr[0]
                if ip not in seen:
                    seen.add(ip)
                    family_name = (
                        "IPv4"
                        if family == socket.AF_INET
                        else "IPv6"
                        if family == socket.AF_INET6
                        else str(family)
                    )
                    lines.append(f"  {ip} ({family_name})")
            return ToolCallResult(success=True, result="\n".join(lines))
        except socket.gaierror as e:
            return ToolCallResult(success=False, error=f"DNS lookup failed for {host}: {e}")

    @staticmethod
    def _port_check(params: dict) -> ToolCallResult:
        host = params.get("host", "")
        port = params.get("port")
        if not host or port is None:
            return ToolCallResult(success=False, error="host and port are required for port_check")

        timeout = min(params.get("timeout", 5), 10)
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
            sock.close()
            return ToolCallResult(success=True, result=f"Port {port} on {host} is OPEN")
        except TimeoutError:
            return ToolCallResult(success=True, result=f"Port {port} on {host} is CLOSED (timeout)")
        except ConnectionRefusedError:
            return ToolCallResult(success=True, result=f"Port {port} on {host} is CLOSED (refused)")
        except OSError as e:
            return ToolCallResult(success=False, error=f"Port check failed: {e}")

    @staticmethod
    def _local_ip(params: dict) -> ToolCallResult:
        try:
            # 获取局域网 IP
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            local_ip = s.getsockname()[0]
            s.close()
        except OSError:
            local_ip = "unknown"

        hostname = socket.gethostname()
        lines = [
            "Network Info:",
            f"  Hostname: {hostname}",
            f"  Local IP: {local_ip}",
        ]
        return ToolCallResult(success=True, result="\n".join(lines))


# ═══════════════════════════════════════════════════════════════════
# DesktopNotificationTool
# ═══════════════════════════════════════════════════════════════════


class DesktopNotificationTool(BaseTool):
    """桌面通知推送工具。

    支持以下通知方式（按优先级）：
        1. Windows: win10toast / PowerShell Toast
        2. macOS: osascript display notification
        3. Linux: notify-send
        4. plyer: 跨平台回退
        5. 最终回退: 写入通知日志文件
    """

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="desktop_notification",
            capability_tags=["system"],
            description=("发送桌面通知：向操作系统推送通知消息，支持标题和正文。"),
            category="system",
            keywords=[
                "notify",
                "notification",
                "alert",
                "popup",
                "通知",
                "推送",
                "提醒",
                "弹窗",
                "桌面通知",
            ],
            param_schema={
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "通知标题",
                    },
                    "message": {
                        "type": "string",
                        "description": "通知正文内容",
                    },
                    "duration": {
                        "type": "integer",
                        "description": "通知显示时长（秒），0 表示使用系统默认",
                        "default": 5,
                    },
                },
                "required": ["title", "message"],
            },
            is_core=False,
            source="builtin",
        )

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        title = params.get("title", "")
        message = params.get("message", "")
        duration = params.get("duration", 5)

        if not title or not message:
            return ToolCallResult(success=False, error="title 和 message 不能为空")

        system = platform.system()

        # 尝试各平台通知方式
        try:
            if system == "Windows":
                return self._notify_windows(title, message, duration)
            elif system == "Darwin":
                return self._notify_macos(title, message)
            else:
                return self._notify_linux(title, message, duration)
        except Exception as e:
            logger.debug("Desktop notification failed via primary method: %s", e)

        # 回退: plyer
        try:
            return self._notify_plyer(title, message, duration)
        except Exception as e:
            logger.debug("plyer notification failed: %s", e)

        # 最终回退: 日志文件
        log_path = ctx.data_dir / "notifications.log"
        log_entry = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {title}: {message}\n"
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(log_entry)

        return ToolCallResult(
            success=True,
            result=(f"通知已记录到: {log_path}\n标题: {title}\n内容: {message}"),
        )

    @staticmethod
    def _notify_windows(title: str, message: str, duration: int) -> ToolCallResult:
        """Windows 桌面通知。"""
        # 尝试 win10toast
        try:
            from win10toast import ToastNotifier

            toaster = ToastNotifier()
            toaster.show_toast(title, message, duration=duration, threaded=True)
            return ToolCallResult(
                success=True,
                result=f"Windows 桌面通知已发送: {title}",
            )
        except ImportError:
            pass

        # 尝试使用 PowerShell Toast
        try:
            ps_script = (
                f"[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
                f"ContentType = WindowsRuntime] > $null; "
                f"$template = [Windows.UI.Notifications.ToastNotificationManager]::"
                f"GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
                f'$texts = $template.GetElementsByTagName("text"); '
                f'$texts[0].AppendChild($template.CreateTextNode("{title}")) > $null; '
                f'$texts[1].AppendChild($template.CreateTextNode("{message}")) > $null; '
                f"$toast = [Windows.UI.Notifications.ToastNotification]::new($template); "
                f"[Windows.UI.Notifications.ToastNotificationManager]::"
                f'CreateToastNotifier("Crescent").Show($toast)'
            )
            subprocess.run(
                ["powershell", "-Command", ps_script],
                capture_output=True,
                timeout=10,
            )
            return ToolCallResult(
                success=True,
                result=f"Windows 桌面通知已发送（PowerShell）: {title}",
            )
        except Exception as e:
            raise RuntimeError(f"Windows notification failed: {e}")

    @staticmethod
    def _notify_macos(title: str, message: str) -> ToolCallResult:
        """macOS 桌面通知。"""
        script = f'display notification "{message}" with title "{title}"'
        subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            timeout=10,
        )
        return ToolCallResult(
            success=True,
            result=f"macOS 桌面通知已发送: {title}",
        )

    @staticmethod
    def _notify_linux(title: str, message: str, duration: int) -> ToolCallResult:
        """Linux 桌面通知（notify-send）。"""
        try:
            subprocess.run(
                ["notify-send", title, message, "-t", str(duration * 1000)],
                capture_output=True,
                timeout=10,
            )
            return ToolCallResult(
                success=True,
                result=f"Linux 桌面通知已发送: {title}",
            )
        except FileNotFoundError:
            raise RuntimeError("notify-send not found. Install: sudo apt install libnotify-bin")

    @staticmethod
    def _notify_plyer(title: str, message: str, duration: int) -> ToolCallResult:
        """使用 plyer 跨平台通知。"""
        from plyer import notification

        notification.notify(
            title=title,
            message=message,
            timeout=duration,
            app_name="Crescent Grimoire",
        )
        return ToolCallResult(
            success=True,
            result=f"桌面通知已发送（plyer）: {title}",
        )
