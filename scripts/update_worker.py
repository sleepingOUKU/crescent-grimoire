"""自动更新 worker（分离进程，父应用退出后独立完成数据快照、依赖同步与重启）。

由 crescent.core.updater.UpdateService 在 git pull 成功后以分离进程启动：
    等待旧进程退出 → data/ 快照 → uv sync → （裸跑模式）拉起新进程 → 轮询健康检查
    → 失败则 git reset --hard 旧 commit 回滚 → 恢复配置 → 再重启

脚本刻意保持自包含（仅标准库 + psutil 基础依赖）：即使 uv sync 破坏了
crescent 包本身，回滚路径也必须还能执行。日志写入 logs/update_worker.log。

用法:
    python scripts/update_worker.py --pid <旧进程PID> --port <web端口> \
        --project-root <项目根> [--mode auto|supervised|bare] \
        [--uv-path <uv绝对路径>] [--no-snapshot-data] \
        [--keep-snapshots N] [--snapshot-max-mb N]

supervised 模式（systemd/launchd 托管，或 CRESCENT_SUPERVISED=1）下不自行
拉起应用，只做监控与回滚——重启由服务管理器负责，避免双实例竞争。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

_PROTECTED_FILES = (
    "config/global_config.yaml",
    "config/global_config.json",  # 存量兼容
    "config/.secret_key",
)
PHASE_RESTARTING = "restarting"
PHASE_DONE = "done"
PHASE_FAILED = "failed"

# extras 检测标记：与 crescent.core.updater._detect_extras 保持一致
_EXTRA_MARKERS = {
    "qq": ("qq_botpy",),
    "mcp": ("mcp",),
    "knowledge": ("pypdf", "docx"),
}

# 数据快照排除项：可再生目录（用量统计）、备份目录自身、临时文件
_SNAPSHOT_EXCLUDE_DIRS = {"llm_usage", "update_backup", "__pycache__"}


def log(msg: str) -> None:
    """写 worker 日志（logs/update_worker.log + stdout）。"""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [update_worker] {msg}"
    print(line, flush=True)


def write_state(project_root: Path, **updates) -> None:
    """增量写更新状态文件。"""
    path = project_root / "data" / "update_state.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state = {}
    state.update(updates)
    state["updated_at"] = time.time()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def run(cmd: list[str], timeout: int) -> tuple[bool, str]:
    """执行命令，返回 (是否成功, 输出摘要)。"""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    output = (proc.stderr or proc.stdout or "").strip()
    return proc.returncode == 0, output[-500:]


def backup_protected_files(project_root: Path) -> None:
    """再次备份配置（pull 阶段已备过一次，此处兜底刷新）。"""
    backup_dir = project_root / "data" / "update_backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    for rel in _PROTECTED_FILES:
        src = project_root / rel
        if src.is_file():
            shutil.copy2(src, backup_dir / Path(rel).name)


def restore_protected_files(project_root: Path) -> None:
    """从备份恢复配置（reset --hard 会覆盖/恢复被跟踪版本，必须还原用户配置）。"""
    backup_dir = project_root / "data" / "update_backup"
    for rel in _PROTECTED_FILES:
        backup = backup_dir / Path(rel).name
        target = project_root / rel
        if backup.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup, target)


def _snapshot_ignore(_dir: str, names: list[str]) -> set[str]:
    """copytree 排除规则：可再生目录、备份目录自身、临时文件。"""
    return {n for n in names if n in _SNAPSHOT_EXCLUDE_DIRS or n.endswith(".tmp")}


def measure_tree_mb(path: Path) -> float:
    """统计目录体积（MB），用于快照前的容量判断。"""
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total / (1024 * 1024)


def prune_snapshots(backup_dir: Path, keep: int) -> None:
    """只保留最近 keep 份数据快照（目录名 data-<commit>-<时间戳>，按名排序即时间序）。"""
    if keep <= 0:
        return
    snapshots = sorted(
        (p for p in backup_dir.glob("data-*") if p.is_dir()),
        key=lambda p: p.name,
        reverse=True,
    )
    for stale in snapshots[keep:]:
        shutil.rmtree(stale, ignore_errors=True)
        log(f"清理旧数据快照: {stale.name}")


def snapshot_data(project_root: Path, old_commit: str, keep: int, max_mb: int) -> Path | None:
    """升级前对 data/ 做快照（在旧进程退出、数据静止后执行）。

    用真实拷贝而非硬链接：AppendStore 是原地追加写，硬链接快照会被后续写入污染。
    超过 max_mb 时跳过并告警（避免把更新窗口拖到不可接受的长度）。
    """
    data_dir = project_root / "data"
    if not data_dir.is_dir():
        log("data/ 不存在，跳过数据快照")
        return None

    size_mb = measure_tree_mb(data_dir)
    if max_mb > 0 and size_mb > max_mb:
        log(f"data/ 体积 {size_mb:.1f}MB 超过 snapshot_max_mb={max_mb}，跳过数据快照")
        return None

    backup_dir = data_dir / "update_backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"data-{old_commit or 'unknown'}-{time.strftime('%Y%m%d%H%M%S')}"
    started = time.time()
    try:
        shutil.copytree(data_dir, target, ignore=_snapshot_ignore)
    except (OSError, shutil.Error) as e:
        log(f"数据快照失败（继续更新）: {e}")
        shutil.rmtree(target, ignore_errors=True)
        return None
    log(f"数据快照完成: {target.name}（{time.time() - started:.1f}s, {size_mb:.1f}MB）")
    prune_snapshots(backup_dir, keep)
    return target


def read_old_commit(project_root: Path) -> str:
    """读取更新状态下记录的更新前 commit（供快照命名）。"""
    path = project_root / "data" / "update_state.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    return str(state.get("old_commit") or "")


def wait_pid_exit(pid: int, timeout: int = 120) -> bool:
    """等待旧进程退出。"""
    try:
        import psutil
    except ImportError:
        # psutil 缺失时退化为定时等待（应用优雅停机一般 <30s）
        log(f"psutil 不可用，固定等待 15s 让旧进程({pid})退出")
        time.sleep(15)
        return True
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not psutil.pid_exists(pid):
            return True
        time.sleep(1)
    return False


def detect_extras() -> list[str]:
    """按已安装的可选依赖推断 uv sync 的 --extra。"""
    import importlib.util

    return [
        name
        for name, mods in _EXTRA_MARKERS.items()
        if any(importlib.util.find_spec(m) for m in mods)
    ]


def resolve_uv(uv_path: str = "") -> str | None:
    """定位 uv：优先 update.uv_path 配置传入的绝对路径，其次 PATH。"""
    if uv_path.strip():
        p = Path(uv_path.strip()).expanduser()
        if p.is_file():
            return str(p)
        log(f"配置的 uv 路径不存在: {uv_path}，回退 PATH 查找")
    return shutil.which("uv")


def venv_python(project_root: Path) -> Path | None:
    """项目 .venv 的解释器路径（POSIX: bin/python，Windows: Scripts/python.exe）。

    依赖同步只写项目 .venv；若运行进程来自其它环境（conda/系统 Python），
    重启仍会用旧解释器，依赖更新将静默不生效，故重启一律优先 .venv。
    """
    for rel in ("bin/python", "Scripts/python.exe"):
        candidate = project_root / ".venv" / rel
        if candidate.is_file():
            return candidate
    return None


def sync_deps(project_root: Path, uv_path: str = "") -> tuple[bool, str]:
    """uv sync（--inexact 防止移除用户额外安装的包），uv 缺失时回退 pip。"""
    uv = resolve_uv(uv_path)
    if uv:
        cmd = [uv, "sync", "--inexact"]
        for extra in detect_extras():
            cmd.extend(["--extra", extra])
    else:
        log("uv 不在 PATH，回退 pip install -e .（不带 extras、不按 lockfile）")
        cmd = [sys.executable, "-m", "pip", "install", "-e", "."]
    ok, output = run(cmd, timeout=600)
    return ok, f"{' '.join(cmd[:3])}...: {output}"


def spawn_app(project_root: Path) -> subprocess.Popen | None:
    """分离进程拉起新版应用（优先项目 .venv 解释器）。"""
    interpreter = venv_python(project_root) or Path(sys.executable)
    log(f"使用解释器拉起应用: {interpreter}")
    kwargs: dict = {"cwd": str(project_root)}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["start_new_session"] = True
    log_file = project_root / "logs" / "crescent.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with open(log_file, "a", encoding="utf-8") as sink:
        # 用 python -m crescent 启动（与 crescent 控制台入口等价）
        return subprocess.Popen(
            [str(interpreter), "-m", "crescent"],
            stdout=sink,
            stderr=sink,
            **kwargs,
        )


def kill_app(proc: subprocess.Popen) -> None:
    """终止回滚前拉起的（失败的）应用进程。"""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    except OSError as e:
        log(f"终止应用进程失败: {e}")


def poll_health(port: int, timeout: int) -> bool:
    """轮询 /api/health，确认新版本应用已就绪。"""
    url = f"http://127.0.0.1:{port}/api/health"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:  # noqa: S310
                if resp.status == 200:
                    body = json.loads(resp.read().decode("utf-8"))
                    log(f"健康检查通过: {body}")
                    return True
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        time.sleep(2)
    return False


def is_supervised(mode: str) -> bool:
    """是否由服务管理器托管重启（systemd / launchd / 显式环境变量）。"""
    if mode == "supervised":
        return True
    if mode == "bare":
        return False
    # auto: systemd 注入 INVOCATION_ID / JOURNAL_STREAM；launchd 可显式设 CRESCENT_SUPERVISED=1
    return bool(
        os.environ.get("INVOCATION_ID")
        or os.environ.get("JOURNAL_STREAM")
        or os.environ.get("CRESCENT_SUPERVISED")
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="crescent 自动更新 worker")
    parser.add_argument("--pid", type=int, required=True, help="旧应用进程 PID")
    parser.add_argument("--port", type=int, required=True, help="Web 端口（健康检查用）")
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--mode", default="auto", choices=["auto", "supervised", "bare"])
    parser.add_argument("--uv-path", default="", help="uv 可执行文件路径（update.uv_path）")
    parser.add_argument(
        "--snapshot-data",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="升级前对 data/ 做快照（update.snapshot_data）",
    )
    parser.add_argument("--keep-snapshots", type=int, default=3, help="保留快照份数")
    parser.add_argument("--snapshot-max-mb", type=int, default=2048, help="快照体积上限(MB)")
    args = parser.parse_args()
    project_root = Path(args.project_root).resolve()

    log(f"worker 启动: 旧进程={args.pid} port={args.port} mode={args.mode}")

    # 1. 等旧进程退出（uvicorn 优雅停机 + CrescentApp.stop() 清理）
    if not wait_pid_exit(args.pid):
        log(f"旧进程 {args.pid} 超时未退出，继续执行（依赖可能仍被锁定）")
    time.sleep(2)  # 留出文件句柄释放时间（Windows）

    # 2. 数据快照（此时旧进程已退出、数据静止）→ 备份配置 → uv sync
    if args.snapshot_data:
        snapshot = snapshot_data(
            project_root, read_old_commit(project_root), args.keep_snapshots, args.snapshot_max_mb
        )
        write_state(project_root, snapshot_dir=str(snapshot) if snapshot else None)
    backup_protected_files(project_root)
    write_state(project_root, phase=PHASE_RESTARTING, error=None)
    ok, detail = sync_deps(project_root, args.uv_path)
    if not ok:
        log(f"依赖同步失败: {detail}")
        return _rollback(project_root, args, reason=f"依赖同步失败: {detail}")
    log("依赖同步完成")
    write_state(project_root, phase=PHASE_RESTARTING)

    # 3. 拉起新应用（托管模式下由服务管理器负责）
    app_proc = None
    if not is_supervised(args.mode):
        app_proc = spawn_app(project_root)
        log(f"新应用已拉起: pid={app_proc.pid if app_proc else '?'}")
    else:
        log("托管模式：等待服务管理器重启应用")

    # 4. 健康检查
    if poll_health(args.port, timeout=120):
        write_state(project_root, phase=PHASE_DONE, error=None)
        (project_root / "data" / ".update.lock").unlink(missing_ok=True)
        log("更新完成")
        return 0

    # 5. 失败 → 杀掉拉起的失败应用 → 自动回滚
    if app_proc is not None:
        kill_app(app_proc)
    return _rollback(project_root, args, reason="新版本健康检查超时")


def _rollback(project_root: Path, args, reason: str) -> int:
    """回滚到更新前 commit：reset --hard + 恢复配置 + 重装依赖 + 重启。"""
    write_state(project_root, phase=PHASE_RESTARTING, error=reason)
    log(f"开始回滚: {reason}")

    state = {}
    try:
        state_path = project_root / "data" / "update_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    old_commit = state.get("old_commit")

    if old_commit:
        ok, output = run(["git", "reset", "--hard", old_commit], timeout=60)
        if not ok:
            log(f"git reset --hard {old_commit} 失败: {output}")
        restore_protected_files(project_root)
    else:
        log("状态文件缺少 old_commit，无法回滚代码")

    ok, detail = sync_deps(project_root, args.uv_path)
    log("回滚后依赖同步" + ("完成" if ok else f"失败: {detail}"))

    if not is_supervised(args.mode):
        spawn_app(project_root)
        if not poll_health(args.port, timeout=120):
            log("回滚后健康检查仍失败，请查看日志排查")
            write_state(
                project_root,
                phase=PHASE_FAILED,
                error=f"{reason}；回滚后仍无法启动，请查看 logs/crescent.log",
                rolled_back=True,
            )
            (project_root / "data" / ".update.lock").unlink(missing_ok=True)
            return 1
    else:
        # 托管模式：退出非零让服务管理器重启（此刻代码已回到旧版本）
        time.sleep(5)

    write_state(
        project_root,
        phase=PHASE_FAILED,
        error=f"{reason}；已自动回滚到旧版本",
        rolled_back=True,
    )
    (project_root / "data" / ".update.lock").unlink(missing_ok=True)
    log("已回滚到旧版本")
    return 1


if __name__ == "__main__":
    sys.exit(main())
