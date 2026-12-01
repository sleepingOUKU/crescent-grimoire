"""命令读写分类 — 判定 command_executor 的一次调用是否为只读。

用途（两处消费）：
1. 循环守卫 `loop_guard._tool_overuse_hard_limit`：只读命令不计入写类
   硬上限（git log / grep 这类只读探索可无限重用；写类保留计数刹车）。
   （曾经的消费方「写类独占一轮」规划期裁剪已于 2026-09-18 移除，doc 09——
   串行执行下同轮调用严格按序执行，不存在读写乱序。）
2. 审批链路：只读命令可跳过 requires_confirmation 的逐次审批
   （computer_access.readonly_skip_approval，默认开）。

判定从严，任何不确定都归 write：
- 误判 write 在守卫侧只影响硬上限统计口径（退化为对写类计数，零回归）；
- 误判 read 会在开启 readonly_skip_approval 时跳过审批。因此白名单按
  「命令名 + 禁用旗标」双层收敛，并整体拒绝重定向与后台符。

**包装结构递归判定**（本模块第二层）：真实的只读探索命令大量使用 shell
包装结构，一律归 write 会在审批链路造成多余的确认弹窗（2026-09-18 日志
b49e4623：`find ... | xargs wc -l`、`find ... -exec wc -l {} +`、
`for d in ...; do n=$(find ...); done` 三个都因包装被判 write）。以下结构
改为**判定其载荷命令**：
- 命令替换 `$(...)` 与反引号：内层只读则外层继续判定（单引号内是字面量，不抽取）；
- `xargs <cmd>`：载荷只读则只读（无载荷 = 默认 echo，只读）；
- `find -exec/-execdir <cmd> {} +`：载荷只读则只读（`-delete`/`-fprint*`/`-ok` 仍 write）；
- `for` / `while` / `if` / `{ ... }` 等复合结构：结构词本身无副作用，
  剥离后按实际命令判定；纯赋值段（`n=$(...)`）只改 shell 变量，判定为只读。
递归有深度上限；任意代码入口（sh -c / python -c / eval / xargs sh …）永远 write。

覆盖范围：POSIX shell（bash/zsh/sh）。Windows 的 cmd/PowerShell 命令
（dir/where/Get-ChildItem 等）当前一律归 write，保持保守。

设计文档: docs/实现细节/工具调用裁剪机制详解.md §3、docs/实现细节/写独占裁剪移除与硬上限差异化修复方案.md
"""

from __future__ import annotations

import os
import re
import shlex

# 无害重定向（丢弃输出/合并流），分类前剥离；其余重定向一律归 write
_HARMLESS_REDIRECT_RE = re.compile(r"\d?>>?\s*(?:/dev/null|&\d)\s*")

# ── 只读命令白名单（命令名，超集之外的命令一律 write） ──
READ_ONLY_COMMANDS = frozenset(
    {
        # 目录 / 文件查看
        "ls",
        "pwd",
        "cd",  # 只影响本条命令的 shell 内 cwd，不写任何状态
        "cat",
        "head",
        "tail",
        "wc",
        "stat",
        "file",
        "du",
        "df",
        "tree",
        "find",  # 写法限制见 FORBIDDEN_FLAGS（-delete/-exec 等一律 write）
        "diff",
        "cmp",
        # 文本检索与处理（sed/awk 因脚本内可写文件而排除）
        "grep",
        "rg",
        "cut",
        "tr",
        "sort",
        "uniq",
        "jq",
        "column",
        # 输出与查询
        "echo",
        "printf",
        "which",
        "type",
        "date",
        "uname",
        "whoami",
        "id",
        "ps",
        "printenv",
        # Windows 只读命令（cmd 语义）
        "dir",
        "where",
        "findstr",
    }
)

# ── 逐命令禁用旗标（出现即归 write：这些旗标会把输出写到文件或改动状态） ──
# 注：find 不在此表——它的 -exec/-execdir 按载荷命令递归判定（见 _find_read_only）
FORBIDDEN_FLAGS: dict[str, frozenset[str]] = {
    "tree": frozenset({"-o"}),
    "sort": frozenset({"-o", "--output"}),
    "date": frozenset({"-s", "--set"}),
    "uniq": frozenset(),  # 由位置参数数量规则处理（uniq in out 会写 out）
}

# ── git 只读子命令 ──
_GIT_READ_SUBCOMMANDS = frozenset(
    {
        "log",
        "status",
        "diff",
        "show",
        "rev-parse",
        "ls-files",
        "ls-tree",
        "blame",
        "describe",
        "shortlog",
        "cat-file",
        "grep",
        "whatchanged",
    }
)
_REPO_MUTATING_MSG = "会改动仓库状态"
_GIT_BRANCH_FLAGS = frozenset(
    {
        "-a",
        "-r",
        "-v",
        "-vv",
        "-l",
        "--list",
        "--all",
        "--remotes",
        "--verbose",
        "--show-current",
        "--contains",
        "--merged",
        "--no-merged",
        "--points-at",
        "--format",
        "--sort",
    }
)
_GIT_CONFIG_READ_FLAGS = frozenset(
    {"-l", "--list", "--get", "--get-all", "--get-regexp", "--get-urlmatch"}
)

# 允许出现在段首的「无副作用包装」（仅列举确定不改状态的；time/nohup 等不列入）
# 注：xargs 不在此列——它只是包装，按载荷判定（见 _xargs_read_only）
_WRITE_HINTS = (
    "sudo",
    "doas",
    "su",
    "sh",
    "bash",
    "zsh",
    "fish",
    "python",
    "python3",
    "node",
    "perl",
    "ruby",
    "eval",
    "exec",
    "source",
    "env",
)
# 解释器的纯查询调用（python3 --version / node -v 等）不构成任意代码入口
_INTERPRETERS = frozenset(
    {"sh", "bash", "zsh", "fish", "python", "python3", "node", "perl", "ruby"}
)
_VERSION_ONLY_FLAGS = frozenset({"--version", "-V", "-v", "--help", "-h"})

# ── 包装结构递归判定 ──
_SUBST_PLACEHOLDER = "__CRESCENT_SUBST__"  # 命令替换占位（shlex 安全、不会撞真实参数）
_MAX_SUBST_DEPTH = 3  # 命令替换/载荷递归深度上限
# 复合结构前缀词：本身无副作用，剥离后按后续命令继续判定
_STRUCTURE_PREFIXES = frozenset({"do", "then", "else", "elif", "if", "while", "until", "{", "}"})
# 结构收尾词：直接跳过
_STRUCTURE_NOOPS = frozenset({"done", "fi", "esac"})
# 无外部副作用的 shell 内建（条件判断 / 读变量）
_READ_ONLY_BUILTINS = frozenset({"test", "[", "[[", "read", "true", "false", ":"})
# find 中会写文件或阻塞等待的旗标：出现即 write（-exec 例外，按载荷判定）
_FIND_WRITE_FLAGS = frozenset(
    {"-delete", "-fprint", "-fprint0", "-fprintf", "-fls", "-ok", "-okdir"}
)
_FIND_EXEC_FLAGS = frozenset({"-exec", "-execdir"})
# xargs 中会吃掉下一个 token 的旗标（-I {} / -n 1 等）
_XARGS_VALUE_FLAGS = frozenset(
    {
        "-I",
        "-i",
        "-n",
        "-L",
        "-s",
        "-P",
        "-a",
        "-E",
        "-d",
        "--replace",
        "--max-args",
        "--max-lines",
        "--max-chars",
        "--processors",
        "--arg-file",
        "--eof",
        "--delimiter",
    }
)


def is_read_only_command(command: str) -> bool:
    """命令整体是否为只读（所有段、所有旗标都通过白名单校验）。"""
    return classify_command(command) == "read"


def split_command_segments(command: str) -> list[str] | None:
    """按 ; && || | 换行切段（尊重引号与转义）；引号未闭合返回 None。

    公开包装：供安全校验（如受保护目录检查）复用同一套切段语义，
    避免各处各写一份 shell 解析。
    """
    return _split_segments(_HARMLESS_REDIRECT_RE.sub(" ", command))


def classify_command(command: str) -> str:
    """返回 "read" | "write"（任何不确定都归 write）。"""
    return explain_command(command)[0]


def explain_command(command: str) -> tuple[str, str]:
    """返回 (判定, 原因)。原因供日志与裁剪提示使用。"""
    return _classify(command, depth=0)


def _classify(command: str, depth: int) -> tuple[str, str]:
    """递归判定：先抽命令替换（内层递归），再逐段判定包装结构。"""
    if not command or not command.strip():
        return "write", "空命令"
    if depth > _MAX_SUBST_DEPTH:
        return "write", "包装结构嵌套过深"

    # 1. 抽取命令替换（$(...) 与反引号），内层命令递归判定
    extracted = _extract_substitutions(command)
    if extracted is None:
        return "write", "命令替换未闭合"
    outer, inner_cmds = extracted
    for inner in inner_cmds:
        verdict, reason = _classify(inner, depth + 1)
        if verdict == "write":
            return "write", f"命令替换内层非只读（{reason}）"

    # 2. 整体拒绝重定向与后台符。无害重定向（2>/dev/null、2>&1）先剥离，
    #    其余 > < 一律归 write（含 >> 追加、<< heredoc、>( ) 进程替换）
    stripped = _HARMLESS_REDIRECT_RE.sub(" ", outer)
    if "`" in stripped or "$(" in stripped:
        return "write", "含未识别的命令替换"
    if ">" in stripped or "<" in stripped:
        return "write", "含重定向"
    if _has_background_operator(stripped):
        return "write", "含后台执行符 &"

    # 3. 逐段判定（复合结构词剥离后按实际命令判）
    segments = _split_segments(stripped)
    if segments is None:
        return "write", "引号未闭合"
    if not segments:
        return "write", "空命令"

    for segment in segments:
        try:
            parts = shlex.split(segment)
        except ValueError:
            return "write", f"无法解析的片段: {segment[:60]}"
        idx = _skip_env_assignments(parts)
        if idx >= len(parts):
            continue  # 纯赋值段（含 n=$(...)）：只改 shell 变量，无外部副作用
        head_verdict = _classify_head(parts[idx], parts[idx + 1 :], depth)
        if head_verdict is not None:
            return head_verdict
    return "read", "全部片段均为只读命令"


def _classify_head(head: str, args: list[str], depth: int) -> tuple[str, str] | None:
    """判定单条命令；只读返回 None，写操作返回 (判定, 原因)。"""
    # 赋值前缀（含 `do n=$(...)` 剥离结构词后的形态）：只改 shell 变量，
    # 继续判定其后的命令；纯赋值（无后续 token）视为只读
    name, sep, _ = head.partition("=")
    if sep and name and name.isidentifier():
        if not args:
            return None
        return _classify_head(args[0], args[1:], depth)

    head = os.path.basename(head)

    # 复合结构：结构词本身无副作用，剥离后按后续命令继续判定
    if head in _STRUCTURE_NOOPS:
        return None
    if head in _STRUCTURE_PREFIXES:
        if not args:
            return None
        return _classify_head(args[0], args[1:], depth)
    if head == "for":
        # for VAR in WORDS / for ((...))：头部只有变量名与词表，循环体在后续段
        return None
    if head in _READ_ONLY_BUILTINS:
        return None

    if head in _WRITE_HINTS:
        if not _interpreter_query_only(head, args):
            return "write", f"`{head}` 属于任意代码入口或提权命令"
        return None
    if head == "git":
        ok, reason = _git_read_only(args)
        return None if ok else ("write", reason)
    if head == "xargs":
        return _xargs_read_only(args, depth)
    if head not in READ_ONLY_COMMANDS:
        return "write", f"命令 `{head}` 不在只读白名单"
    ok, reason = _flags_read_only(head, args, depth)
    return None if ok else ("write", reason)


# ═══════════════════════════════════════════════════════════════════
# 内部实现
# ═══════════════════════════════════════════════════════════════════


def _skip_env_assignments(parts: list[str]) -> int:
    """跳过段首的 FOO=bar 环境变量赋值，返回首个命令 token 的下标。

    下标越界表示该段是纯赋值段（`n=$(...)` / `FOO=bar`）——只改 shell
    变量，没有外部副作用，按只读处理。
    """
    idx = 0
    while idx < len(parts):
        name, sep, _ = parts[idx].partition("=")
        if sep and name and name.isidentifier():
            idx += 1
            continue
        break
    return idx


def _extract_substitutions(command: str) -> tuple[str, list[str]] | None:
    """抽取 `$(...)` 与反引号命令替换，返回 (占位后的命令, 内层命令列表)。

    单引号内是字面量（shell 语义），不抽取；双引号内仍会抽取。引号或替换
    未闭合返回 None——调用方从严按 write 处理。
    """
    out: list[str] = []
    inner: list[str] = []
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if ch == "\\" and i + 1 < n:
            out.append(command[i : i + 2])
            i += 2
            continue
        if ch == "'":
            end = command.find("'", i + 1)
            if end < 0:
                return None
            out.append(command[i : end + 1])
            i = end + 1
            continue
        if ch == "`":
            end, body = _scan_backtick(command, i + 1)
            if end < 0:
                return None
            inner.append(body)
            out.append(_SUBST_PLACEHOLDER)
            i = end + 1
            continue
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            end, body = _scan_dollar_paren(command, i + 2)
            if end < 0:
                return None
            inner.append(body)
            out.append(_SUBST_PLACEHOLDER)
            i = end + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out), inner


def _scan_backtick(text: str, start: int) -> tuple[int, str]:
    """扫描反引号替换体，返回 (闭合位置, 内容)；未闭合返回 (-1, "")。"""
    buf: list[str] = []
    i = start
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            buf.append(text[i : i + 2])
            i += 2
            continue
        if text[i] == "`":
            return i, "".join(buf)
        buf.append(text[i])
        i += 1
    return -1, ""


def _scan_dollar_paren(text: str, start: int) -> tuple[int, str]:
    """扫描 `$(...)` 替换体（含嵌套与引号），返回 (闭合位置, 内容)。"""
    depth = 1
    quote: str | None = None
    buf: list[str] = []
    i = start
    while i < len(text):
        ch = text[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(text):
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < len(text):
            buf.append(ch)
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == "(":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            depth -= 1
            if depth == 0:
                return i, "".join(buf)
            buf.append(ch)
            i += 1
            continue
        buf.append(ch)
        i += 1
    return -1, ""


def _xargs_read_only(args: list[str], depth: int) -> tuple[str, str] | None:
    """xargs 按载荷命令判定；无载荷 = 默认 echo，只读。"""
    payload: list[str] = []
    i = 0
    while i < len(args):
        token = args[i]
        if token.startswith("-") and token != "-":
            i += 2 if token in _XARGS_VALUE_FLAGS else 1
            continue
        payload = args[i:]
        break
    if not payload:
        return None
    verdict, reason = _classify(" ".join(payload), depth + 1)
    return None if verdict == "read" else ("write", f"xargs 载荷非只读（{reason}）")


def _find_read_only(args: list[str], depth: int) -> tuple[bool, str]:
    """find：写文件类旗标直接 write；-exec/-execdir 按载荷命令判定。"""
    i = 0
    while i < len(args):
        token = args[i]
        if token in _FIND_WRITE_FLAGS:
            return False, f"`find {token}` 会写文件或阻塞等待"
        if token in _FIND_EXEC_FLAGS:
            payload: list[str] = []
            i += 1
            while i < len(args) and args[i] not in (";", "+"):
                payload.append(args[i])
                i += 1
            if not payload:
                return False, f"`find {token}` 缺少载荷命令"
            verdict, reason = _classify(" ".join(payload), depth + 1)
            if verdict != "read":
                return False, f"`find {token}` 载荷非只读（{reason}）"
            i += 1  # 跳过终止符 ; 或 +
            continue
        i += 1
    return True, ""


def _has_background_operator(command: str) -> bool:
    """检测单个 &（`&&` 是顺序连接，不算）。"""
    for i, ch in enumerate(command):
        if ch != "&":
            continue
        prev_is_amp = i > 0 and command[i - 1] == "&"
        next_is_amp = i + 1 < len(command) and command[i + 1] == "&"
        if not prev_is_amp and not next_is_amp:
            return True
    return False


def _split_segments(command: str) -> list[str] | None:
    """按 ; && || | 换行切段（尊重引号与转义）；引号未闭合返回 None。"""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(command):
        ch = command[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(command):
                buf.append(command[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < len(command):
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if ch in ";|\n":
            segments.append("".join(buf))
            buf = []
            i += 2 if (ch == "|" and i + 1 < len(command) and command[i + 1] == "|") else 1
            continue
        if ch == "&" and i + 1 < len(command) and command[i + 1] == "&":
            segments.append("".join(buf))
            buf = []
            i += 2
            continue
        buf.append(ch)
        i += 1

    if quote is not None:
        return None
    segments.append("".join(buf))
    return [s.strip() for s in segments if s.strip()]


def _interpreter_query_only(head: str, args: list[str]) -> bool:
    """解释器的纯查询调用（`python3 --version` / `node -v`）放行为只读。

    仅当命令名是解释器且全部参数都是版本/帮助旗标时成立——任何脚本参数
    （-c / 文件 / -m）都恢复为任意代码入口。
    """
    return (
        head in _INTERPRETERS
        and bool(args)
        and all(a in _VERSION_ONLY_FLAGS for a in args)
    )


def _flags_read_only(head: str, args: list[str], depth: int) -> tuple[bool, str]:
    """白名单命令的旗标与位置参数规则（find 有专门的载荷判定）。"""
    if head == "find":
        return _find_read_only(args, depth)

    forbidden = FORBIDDEN_FLAGS.get(head, frozenset())
    for arg in args:
        if arg in forbidden or arg.split("=", 1)[0] in forbidden:
            return False, f"`{head} {arg}` 会写文件或改动状态"

    if head == "uniq":
        # uniq [INPUT [OUTPUT]]：给了两个位置参数即写文件
        positionals = [a for a in args if not a.startswith("-")]
        if len(positionals) >= 2:
            return False, "`uniq in out` 会写输出文件"

    if head == "date":
        # date MMDDhhmm 形式会设置系统时间；只放行纯旗标与 +格式
        for arg in args:
            if not arg.startswith("-") and not arg.startswith("+"):
                return False, "`date <参数>` 可能设置系统时间"

    if head == "ps":
        # ps 无写旗标；保留占位以便后续扩展
        pass
    return True, ""


def _git_read_only(args: list[str]) -> tuple[bool, str]:
    """git 子命令级规则：只有明确只读的组合才放行。"""
    if not args:
        return False, "裸 `git` 不判定为只读"
    sub, rest = args[0], args[1:]

    if sub in _GIT_READ_SUBCOMMANDS:
        return True, ""

    if sub == "branch":
        for arg in rest:
            if arg.startswith("-"):
                if arg not in _GIT_BRANCH_FLAGS:
                    return False, f"`git branch {arg}` 可能创建或删除分支"
            else:
                return False, "`git branch <name>` 会创建分支"
        return True, ""

    if sub == "config":
        if any(a in _GIT_CONFIG_READ_FLAGS for a in rest):
            return True, ""
        return False, "`git config` 非 --list/--get 形式会写配置"

    if sub == "remote":
        if not rest or all(a in ("-v", "--verbose") for a in rest):
            return True, ""
        return False, "`git remote` 增删改会写配置"

    if sub == "tag":
        for arg in rest:
            if not arg.startswith("-"):
                return False, "`git tag <name>` 会打标签（写操作）"
        return True, ""

    if sub == "stash":
        if rest and rest[0] in ("list", "show"):
            return True, ""
        return False, "`git stash` 非 list/show 会改动工作区"

    if sub == "reflog":
        if not rest or rest[0] == "show":
            return True, ""
        return False, "`git reflog <cmd>` 会改动引用"

    return False, f"`git {sub}` {_REPO_MUTATING_MSG}"
