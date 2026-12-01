"""首次安装与依赖同步脚本（uv + git 拉取部署）。

做四件事：
    1. 检查运行环境（Python ≥ 3.11、uv、git）
    2. uv sync 同步依赖（--inexact，含按需安装的可选 extras）
    3. 配置文件缺失时从 example 模板初始化
    4. 打印后续步骤，或渲染 systemd / launchd 托管单元

脚本刻意只依赖标准库：在 .venv 尚未创建时也必须能跑。
配置初始化委托 crescent.core.config_manager（复用 JSONC 剥离逻辑），
因此该步骤在 uv sync 之后用 .venv 解释器执行。

用法:
    python scripts/install.py                      # 交互式安装
    python scripts/install.py --extras qq,mcp      # 追加可选依赖
    python scripts/install.py --yes                # 非交互（不追加，已装的保留）
    python scripts/install.py --check              # 只做环境检查，不改动任何东西
    python scripts/install.py --render-unit systemd > crescent.service

依赖同步一律用 `uv sync --inexact`，并把"本次要求 + 环境已装"的 extras 一起带上：
漏写 --extras 不会卸载用户已装的 qq/mcp/knowledge。这与自动更新链路
（crescent.core.updater.build_sync_args、scripts/update_worker.py:sync_deps）一致。
反过来，--inexact 也不会替你移除某个 extra，要真卸载得自己跑精确同步。

设计文档: docs/开发与部署/部署指南.md
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

MIN_PYTHON = (3, 11)

# 可选依赖（与 pyproject.toml [project.optional-dependencies] 对应）
KNOWN_EXTRAS = ("qq", "mcp", "knowledge")

# 用于反推"环境里已经装了哪些 extras"的模块名标记。
# 与 crescent.core.updater._detect_extras / scripts/update_worker.py 保持一致。
_EXTRA_MARKERS = {
    "qq": ("qq_botpy",),
    "mcp": ("mcp",),
    "knowledge": ("pypdf", "docx"),
}

_UNIT_FILES = {
    "systemd": "crescent.service",
    "launchd": "com.crescent.grimoire.plist",
}


def project_root() -> Path:
    """项目根目录（scripts/install.py 向上两级）。"""
    return Path(__file__).resolve().parent.parent


def venv_python(root: Path) -> Path:
    """项目 .venv 解释器路径（POSIX: bin/python，Windows: Scripts/python.exe）。"""
    for rel in ("bin/python", "Scripts/python.exe"):
        candidate = root / ".venv" / rel
        if candidate.is_file():
            return candidate
    # 尚未创建 venv 时给出预期的 POSIX 路径（仅用于提示与 uv sync 后使用）
    return root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def check_python() -> tuple[bool, str]:
    """检查当前解释器版本是否满足 requires-python。"""
    if sys.version_info[:2] >= MIN_PYTHON:
        return True, f"Python {platform.python_version()}"
    return False, (
        f"Python {platform.python_version()} 低于最低要求 "
        f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}（uv sync 也可自动下载合适的解释器）"
    )


def check_uv() -> tuple[bool, str]:
    """检查 uv 是否可用。"""
    uv = shutil.which("uv")
    if uv:
        return True, f"uv: {uv}"
    return False, (
        "未找到 uv，请先安装：curl -LsSf https://astral.sh/uv/install.sh | sh"
        '（Windows: powershell -c "irm https://astral.sh/uv/install.ps1 | iex"）'
    )


def check_git(root: Path) -> tuple[bool, str]:
    """检查 git 与仓库状态（git 部署时自动更新依赖它）。"""
    git = shutil.which("git")
    if not git:
        return False, "未找到 git 命令（自动更新不可用，手动拉取代码也需要它）"
    if not (root / ".git").exists():
        return True, "当前目录不是 git 仓库（自动更新会自动降级为不可用）"
    return True, f"git: {git}"


def check_config(root: Path) -> tuple[bool, str]:
    """检查配置文件是否存在（缺失会在首次启动/安装时从模板初始化）。"""
    config = root / "config" / "global_config.yaml"
    example = root / "config" / "global_config.example.yaml"
    if config.is_file():
        return True, f"配置已存在: {config}"
    if example.is_file():
        return True, "配置待初始化（将复制 config/global_config.example.yaml）"
    return False, f"缺少配置模板 {example}，且无 global_config.yaml"


def check_venv(root: Path) -> tuple[bool, str]:
    """检查项目 .venv 是否存在（更新链路只同步该虚拟环境）。"""
    if venv_python(root).is_file():
        return True, f".venv 解释器: {venv_python(root)}"
    return False, ".venv 尚未创建（uv sync 会创建）"


def render_unit(root: Path, kind: str) -> str:
    """渲染托管单元模板，替换项目路径/用户/uv 目录占位符。"""
    template_path = root / "deploy" / _UNIT_FILES[kind]
    if not template_path.is_file():
        raise FileNotFoundError(f"单元模板不存在: {template_path}")

    uv_dir = str(Path(shutil.which("uv") or "").parent) or "/usr/local/bin"
    home = str(Path.home())
    replacements = {
        "__PROJECT_ROOT__": str(root),
        "__USER__": _current_user(),
        "__GROUP__": _current_group(),
        "__HOME__": home,
        "__UV_DIR__": uv_dir,
    }
    text = template_path.read_text(encoding="utf-8")
    for token, value in replacements.items():
        text = text.replace(token, value)
    return text


def _current_user() -> str:
    """当前用户名（取不到时回退 USER 环境变量）。"""
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError, AttributeError):
        return os.environ.get("USER", "root")


def _current_group() -> str:
    """当前用户主组名（Windows/异常时回退同名）。"""
    try:
        import grp
        import pwd

        gid = pwd.getpwuid(os.getuid()).pw_gid
        return grp.getgrgid(gid).gr_name
    except (ImportError, KeyError, AttributeError):
        return os.environ.get("USER", "root")


def run_uv_sync(root: Path, extras: list[str]) -> bool:
    """执行 uv sync（含所选 extras）。

    固定带 --inexact：uv sync 默认精确同步，会卸载「不在本次目标里」的包，
    用户漏写 --extras 时那样就会把已装的渠道依赖删掉。与自动更新链路
    （crescent.core.updater.build_sync_args、scripts/update_worker.py:sync_deps）保持同一语义。
    """
    cmd = [str(shutil.which("uv")), "sync", "--inexact"]
    for extra in extras:
        cmd.extend(["--extra", extra])
    print(f"$ {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(root), timeout=1800)
    return proc.returncode == 0


def init_config(root: Path, python: Path | None = None) -> tuple[bool, str]:
    """配置文件缺失时从 example 模板初始化（复用 ConfigManager 的模板初始化）。

    python 缺省用项目 .venv 解释器（uv sync 之后才存在），测试可显式传入。
    """
    config_path = root / "config" / "global_config.yaml"
    if config_path.is_file():
        return True, "配置文件已存在，未改动"

    code = (
        "import sys; sys.path.insert(0, r'{src}');"
        "from pathlib import Path;"
        "from crescent.core.config_manager import ensure_config_from_example;"
        "print('created' if ensure_config_from_example(Path(r'{cfg}')) else 'skipped')"
    ).format(src=root / "src", cfg=config_path)
    interpreter = python or venv_python(root)
    try:
        proc = subprocess.run(
            [str(interpreter), "-c", code],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=300,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"配置初始化命令执行失败: {e}"
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout).strip()[-300:]
    return True, "已从 config/global_config.example.yaml 初始化配置文件"


def prompt_extras() -> list[str]:
    """交互式选择可选依赖。"""
    if not sys.stdin.isatty():
        return []
    print("可选依赖（回车跳过，多个用逗号分隔）：")
    for name in KNOWN_EXTRAS:
        print(f"  - {name}")
    raw = input("> ").strip()
    if not raw:
        return []
    chosen = [item.strip() for item in raw.split(",") if item.strip()]
    unknown = [item for item in chosen if item not in KNOWN_EXTRAS]
    if unknown:
        print(f"忽略未知依赖: {', '.join(unknown)}", file=sys.stderr)
    return [item for item in chosen if item in KNOWN_EXTRAS]


def _markers_hit(find_spec: Callable[[str], object]) -> list[str]:
    """按给定的 find_spec 实现判定命中的 extras（顺序同 KNOWN_EXTRAS）。"""
    return [
        name for name in KNOWN_EXTRAS if any(find_spec(mod) for mod in _EXTRA_MARKERS.get(name, ()))
    ]


def _detect_extras_via(interpreter: Path) -> list[str] | None:
    """在指定解释器里探测已装 extras；返回 None 表示探测不可用（由调用方回退本进程）。"""
    code = (
        "import importlib.util, json, sys\n"
        "markers = json.loads(sys.argv[1])\n"
        "hit = [n for n, mods in markers.items() "
        "if any(importlib.util.find_spec(m) for m in mods)]\n"
        "print(json.dumps(hit))\n"
    )
    try:
        proc = subprocess.run(
            [str(interpreter), "-c", code, json.dumps(_EXTRA_MARKERS)],
            capture_output=True,
            text=True,
            timeout=60,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        hit = json.loads(proc.stdout.strip() or "[]")
    except json.JSONDecodeError:
        return None
    if not isinstance(hit, list):
        return None
    return [name for name in KNOWN_EXTRAS if name in hit]


def detect_installed_extras(root: Path) -> list[str]:
    """反推环境里已安装的 extras（顺序同 KNOWN_EXTRAS）。

    优先问项目 .venv 的解释器：uv sync 改的是 .venv，而用户完全可能用系统 python
    跑本脚本，拿系统 site-packages 判断会误判（系统里恰好装了 mcp 就会被误装进 .venv）。
    .venv 尚不存在时返回空——uv sync 会新建环境，本来就没有"已装"可保留。
    """
    interpreter = venv_python(root)
    if not interpreter.is_file():
        return []
    hit = _detect_extras_via(interpreter)
    # 探测子进程不可用时退回本进程（多为 `uv run scripts/install.py`，本进程即 .venv）
    return _markers_hit(importlib.util.find_spec) if hit is None else hit


def merge_extras(requested: list[str], installed: list[str]) -> list[str]:
    """合并「本次要求 + 环境已装」的 extras：去重，requested 在前。"""
    merged = list(dict.fromkeys(requested))
    merged.extend(name for name in installed if name not in merged)
    return merged


def print_next_steps(root: Path, installed_extras: list[str]) -> None:
    """打印安装后的后续步骤。"""
    print("\n安装完成。后续步骤：")
    print(f"  1) 编辑配置: {root / 'config' / 'global_config.yaml'}")
    print("     - providers/models: 至少配置一个 LLM 模型")
    print("     - auth.enabled=true 时，首次启动会打印一次性管理员密码（请立即登录修改）")
    print(f"  2) 前台试跑: {venv_python(root)} -m crescent")
    print("  3) 常驻托管（推荐）:")
    print(f"     {venv_python(root)} {root / 'scripts' / 'install.py'} \\")
    print("         --render-unit systemd > crescent.service")
    print("     sudo cp crescent.service /etc/systemd/system/ && sudo systemctl daemon-reload")
    print("     sudo systemctl enable --now crescent")
    print("     macOS: --render-unit launchd → ~/Library/LaunchAgents/")
    if not installed_extras:
        print("  4) 需要渠道能力时可补装: uv sync --extra qq")
    print("  详细说明见 docs/开发与部署/部署指南.md")


def main() -> int:
    parser = argparse.ArgumentParser(description="Crescent Grimoire 首次安装/依赖同步")
    parser.add_argument("--project-root", default=str(project_root()), help="项目根目录")
    extras_help = f"追加的可选依赖，逗号分隔: {','.join(KNOWN_EXTRAS)}（已装的自动保留）"
    parser.add_argument("--extras", default="", help=extras_help)
    parser.add_argument("--yes", action="store_true", help="非交互模式（不询问可选依赖）")
    parser.add_argument("--check", action="store_true", help="只做环境检查，不做任何改动")
    parser.add_argument(
        "--render-unit",
        choices=["none", *sorted(_UNIT_FILES)],
        default="none",
        help="渲染托管单元文件到标准输出",
    )
    args = parser.parse_args()
    root = Path(args.project_root).resolve()

    if args.render_unit != "none":
        sys.stdout.write(render_unit(root, args.render_unit))
        return 0

    checks: list[tuple[str, bool, str]] = []
    checks.append(("Python 版本", *check_python()))
    checks.append(("uv", *check_uv()))
    checks.append(("git", *check_git(root)))
    checks.append(("虚拟环境", *check_venv(root)))
    checks.append(("配置", *check_config(root)))

    print(f"项目根目录: {root}\n环境检查:")
    for name, ok, detail in checks:
        print(f"  [{'OK' if ok else '!!'}] {name}: {detail}")

    if args.check:
        return 0 if all(ok for _, ok, _ in checks) else 2

    if not checks[0][1] or not checks[1][1]:
        print("\n环境不满足，已中止。请先解决上述 [!!] 项。", file=sys.stderr)
        return 2

    requested = [item for item in args.extras.split(",") if item.strip()]
    if not requested and not args.yes:
        requested = prompt_extras()

    # 已装能力默认保留：漏写 --extras（尤其是 --yes）时既不该被卸载，也不该被忘掉，
    # 所以把探测到的已装 extras 一并带上，让重跑安装脚本始终是安全的幂等操作。
    extras = merge_extras(requested, detect_installed_extras(root))
    kept = [name for name in extras if name not in requested]
    if kept:
        print(f"保留已安装的可选依赖: {', '.join(kept)}")

    if not run_uv_sync(root, extras):
        print("\nuv sync 失败，请检查网络与上面的输出。", file=sys.stderr)
        return 1

    ok, detail = init_config(root)
    print(f"配置初始化: {detail}")
    if not ok:
        return 1

    print_next_steps(root, extras)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
