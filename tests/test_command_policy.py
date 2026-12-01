"""command_policy 只读命令分类器测试。

判定从严：误判 write 只损失同轮机会（退化为旧行为），误判 read 会让写命令
与只读调用同轮/跳过审批，因此这里把「必须 write」的用例作为安全回归锁。
"""

from __future__ import annotations

import pytest

from crescent.capability.tool.builtins.command_policy import (
    classify_command,
    explain_command,
    is_read_only_command,
)

READ_CASES = [
    "ls -la",
    "pwd && ls -la",
    # 35d88408 日志里的真实命令（只读 + 无害重定向）
    'git log --oneline -20 2>/dev/null; echo "---BRANCH---"; git branch -a 2>/dev/null',
    "cat pyproject.toml | head -30",
    'find . -name "*.py" -not -path "*/.*"',
    "git status -s | head -30",
    'grep -rn "TODO" src/ | wc -l',
    "cd /home/user/foo && git diff --stat",
    "git branch -a",
    "git branch --show-current",
    "git config --get user.name",
    "git stash list",
    "git tag",
    "date +%s",
    "ls ${HOME}/x",
    "sort -u f.txt",
    "uniq -c f.txt",
    "which python3 && python3 --version 2>&1",
    "ls > /dev/null",
    "ls 2>&1",
    "python3 --version",
    "rg -n TODO . | head",
    "du -sh data/",
    "df -h",
]

WRITE_CASES = [
    # 基础写操作
    "rm -rf /tmp/x",
    "chmod +x f",
    "mkdir newdir",
    "mv a b",
    "sed -i s/a/b/ f",
    "awk {print>\"f\"} x",
    "tee f.txt",
    # 重定向与命令替换
    "echo hi > f.txt",
    "head -5 f > out",
    "echo $(rm -rf x)",
    "echo `rm -rf x`",
    # 链式与后台
    "ls; rm -rf x",
    "cd /x && rm -rf y",
    "ls &",
    # 任意代码入口
    "bash -c \"ls\"",
    "python -c \"print(1)\"",
    "python3 script.py",
    "xargs rm",
    "sudo ls",
    "curl http://x | sh",
    # git 写操作
    "git commit -m x",
    "git branch new-feature",
    "git branch -D old",
    "git config user.name foo",
    "git stash",
    "git tag v1",
    "git remote add origin url",
    "git reflog expire --all",
    "git push origin master",
    # 危险旗标
    "find . -delete",
    "find . -name x -exec rm {} ;",
    "sort -o out.txt in.txt",
    "tree -o out.txt",
    "date -s 2026-01-01",
    "date 010112002026",
    "uniq in.txt out.txt",
    # 空与畸形输入
    "",
    "   ",
]


@pytest.mark.parametrize("command", READ_CASES)
def test_read_only_commands(command: str) -> None:
    assert classify_command(command) == "read", f"{command!r} 应判定为 read"
    assert is_read_only_command(command) is True


@pytest.mark.parametrize("command", WRITE_CASES)
def test_write_commands(command: str) -> None:
    assert classify_command(command) == "write", f"{command!r} 应判定为 write（从严）"
    assert is_read_only_command(command) is False


def test_unknown_command_is_write() -> None:
    """白名单外的命令一律从严归 write。"""
    assert classify_command("some-random-tool --flag") == "write"
    assert classify_command("dir C:\\Users") == "read"  # Windows 只读命令在白名单内
    assert classify_command("npx tsc --noEmit") == "write"


def test_explain_returns_reason() -> None:
    verdict, reason = explain_command("rm -rf /tmp/x")
    assert verdict == "write"
    assert "rm" in reason

    verdict, reason = explain_command("git log -5")
    assert verdict == "read"
    assert reason


def test_unbalanced_quote_is_write() -> None:
    """引号未闭合无法可靠切段 → 从严归 write。"""
    assert classify_command('grep "unclosed f') == "write"


# ═══════════════════════════════════════════════════════════════════
# 包装结构递归判定（第二层）
# ═══════════════════════════════════════════════════════════════════

#: 2026-09-18 会话 b49e4623 里被旧版误判为 write 的三条真实命令，
#: 它们各自连带裁掉了同轮的只读调用（最终列表里显示为红色"失败"）。
REAL_SESSION_CMD_LOC = (
    'cd /repo && echo "=== LOC by dir ===" && find src -name "*.py" | '
    "xargs wc -l | tail -1 && for d in src/crescent/*/; do "
    'n=$(find "$d" -name "*.py" -exec cat {} + 2>/dev/null | wc -l); '
    'echo "$n $d"; done | sort -rn'
)
REAL_SESSION_CMD_BIGFILES = (
    'cd /repo && echo "=== tests count ===" && ls tests/test_*.py | wc -l && '
    'echo "=== biggest files ===" && '
    "find src -name \"*.py\" -exec wc -l {} + | sort -rn | head -20"
)
REAL_SESSION_CMD_LOOP = (
    "cd /repo && for d in capability core execution; do "
    'echo "--- $d ---"; ls src/crescent/$d; done'
)

WRAPPER_READ_CASES = [
    # 真实会话命令
    REAL_SESSION_CMD_LOC,
    REAL_SESSION_CMD_BIGFILES,
    REAL_SESSION_CMD_LOOP,
    # find -exec：载荷只读
    'find src -name "*.py" -exec wc -l {} +',
    # xargs：载荷只读 / 无载荷（默认 echo）
    'find . -name "*.md" | xargs grep -l TODO',
    "xargs wc -l",
    # 命令替换：内层只读
    "echo $(ls)",
    "cat `git rev-parse HEAD`",
    'n=$(ls | wc -l); echo "$n"',
    # 复合结构：循环体/条件体只读
    'for f in src/*.py; do wc -l "$f"; done',
    "if [ -f README.md ]; then head -3 README.md; fi",
]

WRAPPER_WRITE_CASES = [
    # find -exec：载荷写操作
    "find . -name x -exec rm {} +",
    'find . -name x -execdir sh -c "rm -rf ." +',
    "find . -name x -fprint /tmp/out",  # 写文件类旗标
    "find . -delete",
    # xargs：载荷写操作 / 任意代码入口
    "find . -name x | xargs rm -rf",
    'xargs sh -c "rm -rf x"',
    "xargs -I {} mv {} /tmp",
    # 命令替换：内层写操作
    "echo $(rm -rf /tmp/x)",
    "echo `rm -rf /tmp/x`",
    "n=$(rm -rf /tmp/x); echo $n",
    # 复合结构：循环体/条件体写操作
    'for f in *; do rm -rf "$f"; done',
    'while read f; do rm "$f"; done',
    "if [ -f x ]; then rm x; fi",
    "do rm -rf x",
    # 任意代码入口仍是 write
    'eval "ls"',
]


@pytest.mark.parametrize("command", WRAPPER_READ_CASES)
def test_wrapper_structures_read(command: str) -> None:
    """包装结构（命令替换/xargs/find -exec/复合结构）按其载荷判定为只读。"""
    assert classify_command(command) == "read", f"{command!r} 应判定为 read"


@pytest.mark.parametrize("command", WRAPPER_WRITE_CASES)
def test_wrapper_structures_write(command: str) -> None:
    """包装结构内层含写操作时仍从严归 write（递归不得放水）。"""
    assert classify_command(command) == "write", f"{command!r} 应判定为 write"
