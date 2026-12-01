"""危险指令拦截引擎 — 按工具名分组统一读取 danger_rules。

规则结构（配置段 computer_access.danger_rules）:
    {tool_name: [{pattern, match, action, description?, platforms?}]}
    - pattern: 正则（大小写不敏感）
    - match: 被检查的参数名（如 command/path）
    - action: block（拒绝）| confirm（转审批）| allow（显式停用同 pattern 的默认规则）
    - description: 可选，面向 LLM 的拒绝理由
    - platforms: 可选，规则生效平台（windows / macos / linux / all）
      —— 缺省等同 all（旧配置无需改动）；显式列出时只在对应平台参与匹配。

默认规则分两级：block 只保留灾难级（不可逆、波及系统），其余「合法但危险」
的操作（提权、递归删除、管道执行远程脚本等）走 confirm —— 命中后转人工审批，
且忽略永久豁免清单（见 tool_manager 审批段）。

规则里的命令语法按平台分流：POSIX 侧是 `rm -rf /`、`mkfs`、`chmod 777`…，
Windows 侧是 `format C:`、`rmdir /s /q`、`Remove-Item -Recurse`、`del /f /s /q`…
（旧实现只有 POSIX 侧，Windows 上没有对应拦截）。

内置默认只给 Windows 专属语法标 `platforms: ["windows"]`：这些命令在 POSIX 上
本就不存在，限定平台可避免正则误命中（例如普通文本里出现 `reg add`）。
POSIX 语义的规则一律不加平台限定、保持全平台生效 —— Windows 上仍可能经 WSL /
Git Bash 执行 `rm -rf /`、`mkfs` 这类命令，按平台把 POSIX 规则关掉会留下保护
缺口。`linux` / `macos` 两个取值依然合法（供用户配置按需收窄），只是内置默认
不使用。
"""

from __future__ import annotations

import logging
import re

from crescent.capability.tool.platform_utils import (
    PLATFORM_ALL,
    PLATFORM_LINUX,
    PLATFORM_MACOS,
    PLATFORM_WINDOWS,
    get_current_platform,
)

logger = logging.getLogger(__name__)

#: 规则 platforms 字段里允许出现的平台名（"all" 表示全平台）
_VALID_PLATFORM_NAMES = {PLATFORM_WINDOWS, PLATFORM_MACOS, PLATFORM_LINUX, PLATFORM_ALL}

# 默认规则用的平台标签（复用同一份列表对象，配置合并时会 deepcopy）
_WINDOWS = [PLATFORM_WINDOWS]

# command_executor 内置默认危险规则（配置缺失时的工具内兜底；
# 与 ConfigManager._COMPUTER_ACCESS_DEFAULTS 同源，避免两处漂移）
DEFAULT_COMMAND_RULES: list[dict] = [
    # ── block：灾难级，不可逆或波及系统（POSIX 语义，全平台生效） ──
    {
        "pattern": r"rm\s+-rf\s+/",
        "match": "command",
        "action": "block",
        "description": "递归删除根目录，可能导致系统损坏",
    },
    {"pattern": "mkfs", "match": "command", "action": "block"},
    {"pattern": r"dd\s+if=", "match": "command", "action": "block"},
    {"pattern": r":\(\)\{", "match": "command", "action": "block"},
    {"pattern": r"fork\s+bomb", "match": "command", "action": "block"},
    # ── block：灾难级（Windows cmd.exe / PowerShell） ──
    {
        "pattern": r"\bformat\s+[a-zA-Z]:",
        "match": "command",
        "action": "block",
        "platforms": _WINDOWS,
        "description": "格式化磁盘分区，数据不可恢复",
    },
    {
        "pattern": r"\bdiskpart\b",
        "match": "command",
        "action": "block",
        "platforms": _WINDOWS,
        "description": "磁盘分区操作（clean 会直接清掉分区表）",
    },
    {
        "pattern": r"\b(vssadmin|wmic)\b[^\n]*\bdelete\b[^\n]*\b(shadow|shadows|shadowcopy)\b",
        "match": "command",
        "action": "block",
        "platforms": _WINDOWS,
        "description": "删除卷影副本（勒索软件常见手法，系统还原点随之失效）",
    },
    {
        "pattern": r"\bbcdedit\b",
        "match": "command",
        "action": "block",
        "platforms": _WINDOWS,
        "description": "修改启动配置，可能导致系统无法启动",
    },
    {
        "pattern": r"\b(del|erase)\b[^\n]*\s[a-zA-Z]:[\\/]\*",
        "match": "command",
        "action": "block",
        "platforms": _WINDOWS,
        "description": "删除整个分区（含系统盘）的文件",
    },
    {
        "pattern": r"\b(rd|rmdir)\b[^\n]*/[a-z]*s[a-z]*[^\n]*\s[a-zA-Z]:[\\/]?\s*$",
        "match": "command",
        "action": "block",
        "platforms": _WINDOWS,
        "description": "递归删除整个分区根目录（含系统盘）",
    },
    {
        "pattern": r"\b(remove-item|ri)\b[^\n]*-(recurse|r)\b[^\n]*\s[a-zA-Z]:[\\/]?\s*$",
        "match": "command",
        "action": "block",
        "platforms": _WINDOWS,
        "description": "递归删除整个分区根目录（含系统盘）",
    },
    # ── confirm：合法但危险，转人工审批（关闭自动批准时才会真正拦截） ──
    # 跨平台（命令文本在两边含义相同）
    {
        "pattern": r"\brm\b[^;&|]*\s-{1,2}[a-zA-Z]*[rR][a-zA-Z]*",
        "match": "command",
        "action": "confirm",
        "description": "递归删除（rm -r / -rf / --recursive、PowerShell 的 rm 别名）",
    },
    {
        "pattern": r"git\s+push\b[^\n]*(\s--force\b|\s-f\b|\s--force-with-lease\b)",
        "match": "command",
        "action": "confirm",
        "description": "强制推送，可能覆盖远端历史",
    },
    {
        "pattern": r"git\s+reset\s+--hard",
        "match": "command",
        "action": "confirm",
        "description": "丢弃工作区改动",
    },
    {
        "pattern": r"git\s+clean\s+-[a-zA-Z]*[fd]",
        "match": "command",
        "action": "confirm",
        "description": "删除未跟踪文件",
    },
    {
        "pattern": r"\b(shutdown|reboot|halt|poweroff)\b",
        "match": "command",
        "action": "confirm",
        "description": "关机 / 重启系统",
    },
    {
        "pattern": r"\b(npm|yarn|pnpm)\s+publish\b|\btwine\s+upload\b",
        "match": "command",
        "action": "confirm",
        "description": "发布包到公共仓库",
    },
    # POSIX 语义（全平台生效；Windows 上经 WSL / Git Bash 执行时同样命中）
    {
        "pattern": r"\b(sudo|doas)\b",
        "match": "command",
        "action": "confirm",
        "description": "提权执行",
    },
    {
        "pattern": r"chmod\s+(-R\s+)?777",
        "match": "command",
        "action": "confirm",
        "description": "放开全部权限",
    },
    {
        "pattern": r"(curl|wget)[^|]*\|\s*(sudo\s+)?(ba|z|k)?sh\b",
        "match": "command",
        "action": "confirm",
        "description": "管道执行远程脚本",
    },
    {
        "pattern": r">\s*/dev/(sd|disk|nvme|rdisk|vd)",
        "match": "command",
        "action": "confirm",
        "description": "写入块设备",
    },
    {
        "pattern": r"(>>?|\btee\b)[^|;&]*\.(bashrc|zshrc|bash_profile|profile)\b",
        "match": "command",
        "action": "confirm",
        "description": "修改 shell 启动文件",
    },
    {
        "pattern": r"\bcrontab\b",
        "match": "command",
        "action": "confirm",
        "description": "修改定时任务",
    },
    {
        "pattern": r"\b(systemctl|launchctl)\b",
        "match": "command",
        "action": "confirm",
        "description": "修改系统服务",
    },
    {
        "pattern": r"\bkill\s+-9\b|\bpkill\b|\bkillall\b",
        "match": "command",
        "action": "confirm",
        "description": "强制终止进程",
    },
    # Windows 专属（cmd.exe + PowerShell）
    {
        "pattern": r"\b(rmdir|rd)\b([^\n]*\s)?/[a-z]*s[a-z]*\b",
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "递归删除目录（Windows rmdir /s）",
    },
    {
        "pattern": r"\b(del|erase)\b([^\n]*\s)?/[a-z]*s[a-z]*\b",
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "递归删除文件（Windows del /s）",
    },
    {
        "pattern": r"\b(remove-item|ri)\b[^\n]*\s-(recurse|r)\b",
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "递归删除（PowerShell Remove-Item -Recurse）",
    },
    {
        "pattern": r"(^|\s)-(encodedcommand|enc)\b|\bfrombase64string\b",
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "Base64 编码命令，内容被混淆无法审查",
    },
    {
        "pattern": r"\bset-executionpolicy\b[^\n]*\b(unrestricted|bypass)\b",
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "放宽 PowerShell 脚本执行策略",
    },
    {
        "pattern": (
            r"\b(iwr|irm|invoke-webrequest|invoke-restmethod)\b[^\n]*\|"
            r"\s*(iex|invoke-expression)\b"
        ),
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "管道执行远程脚本（Windows）",
    },
    {
        "pattern": r"\breg\s+(add|delete|import|restore)\b",
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "修改注册表",
    },
    {
        "pattern": r"\bsc(\.exe)?\s+(delete|config|stop)\b",
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "修改系统服务",
    },
    {
        "pattern": r"\bschtasks\b[^\n]*/(create|delete|change|run)\b",
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "修改计划任务",
    },
    {
        "pattern": r"\btaskkill\b[^\n]*/f\b",
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "强制终止进程",
    },
    {
        "pattern": r"\b(takeown|icacls)\b",
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "修改文件所有权 / 访问控制列表",
    },
    {
        "pattern": r"\bwevtutil\s+cl\b",
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "清空事件日志（掩盖痕迹）",
    },
    {
        "pattern": r"\bnet\s+(user|localgroup)\b[^\n]*/(add|delete)\b",
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "新增 / 删除系统账户或用户组",
    },
    {
        "pattern": r"\bcipher\s+/w\b",
        "match": "command",
        "action": "confirm",
        "platforms": _WINDOWS,
        "description": "擦除磁盘空闲空间，已删数据无法恢复",
    },
]


def rule_supports_platform(rule: dict, platform_name: str) -> bool:
    """规则是否在指定平台生效。

    - `platforms` 缺省 / 空 / 含 "all"：全平台生效（旧配置无需改动）；
    - 显式列出平台名：只在列出的平台生效；
    - 平台名写错（未知名字）时按**全平台生效**处理并告警——安全规则宁可
      多拦，也不能因为一个拼写错误就静默失效。
    """
    platforms = rule.get("platforms")
    if not platforms:
        return True
    if isinstance(platforms, str):
        platforms = [platforms]
    if not isinstance(platforms, (list, tuple, set)) or not platforms:
        return True
    names = {str(p).strip().lower() for p in platforms}
    unknown = names - _VALID_PLATFORM_NAMES
    if unknown:
        logger.warning(
            "danger_rules 的 platforms 含未知平台名（该规则按全平台生效）: %s",
            sorted(unknown),
        )
        return True
    return PLATFORM_ALL in names or platform_name in names


def check_danger(
    tool_name: str,
    params: dict,
    danger_rules: dict,
    platform_name: str | None = None,
) -> tuple[str, dict] | None:
    """检查工具参数是否命中危险规则。

    Args:
        platform_name: 生效平台（默认当前平台）。显式传入便于测试两个平台的
            规则集，也让同一份配置在 Windows / Linux 上各拦各的。

    Returns:
        命中时返回 (action, rule)，action ∈ {"block", "confirm"}；未命中返回 None。
        action == "allow" 表示显式停用该 pattern（跳过本条继续匹配后续规则）。
        规则非法（正则错误/缺 pattern）时跳过该条并记日志，不影响其余规则。
    """
    active_platform = platform_name or get_current_platform()
    rules = (danger_rules or {}).get(tool_name) or []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        pattern = rule.get("pattern")
        if not pattern:
            continue
        if not rule_supports_platform(rule, active_platform):
            continue  # 平台专属规则：在别的平台上不参与匹配
        match_key = rule.get("match", "command")
        value = params.get(match_key)
        if not isinstance(value, str) or not value:
            continue
        try:
            if re.search(pattern, value, re.IGNORECASE):
                action = str(rule.get("action", "block"))
                if action == "allow":
                    continue  # 用户显式停用该 pattern：跳过本条继续匹配
                return (action, rule)
        except re.error as e:
            logger.warning(
                "danger_rules 正则非法（已跳过）: tool=%s, pattern=%s, error=%s",
                tool_name,
                pattern,
                e,
            )
    return None


def format_block_error(tool_name: str, rule: dict) -> str:
    """生成 block 命中时返回给 LLM 的错误文案。"""
    desc = rule.get("description") or "该操作被安全策略禁止"
    return (
        f"操作被安全策略拦截（{tool_name}）: {desc}\n"
        f"匹配规则: {rule.get('pattern', '')}\n"
        f"建议: 改用更安全的替代方案，或联系管理员调整 danger_rules 配置"
    )
