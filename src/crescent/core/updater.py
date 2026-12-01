"""自动更新服务。

通过 git pull + uv sync 实现进程内自更新：
    检查更新（fetch + 对比 origin/master）
    → 一键更新（进程内 pull → 写状态文件 → spawn 分离 worker → 优雅停机）
    → worker 负责等旧进程退出 → uv sync → 重启 → 健康检查 → 失败自动回滚

状态落盘 data/update_state.json（重启前后可读，前端靠它轮询进度），
回滚锚点为更新前的 HEAD commit；配置文件在 pull/reset 前备份到
data/update_backup/，操作后恢复，保证用户本地配置不被 git 操作破坏。

设计文档: docs/设计文档/系统架构与数据流转.md
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from crescent.core.paths import get_data_dir

logger = logging.getLogger(__name__)

# 项目根目录（pyproject.toml 所在位置）：core/updater.py 向上 core→crescent→src→根
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent

# 更新状态文件放在数据根目录下（跟随 CRESCENT_DATA_DIR，测试隔离）
STATE_FILE = get_data_dir() / "update_state.json"
LOCK_FILE = get_data_dir() / ".update.lock"
BACKUP_DIR = get_data_dir() / "update_backup"
WORKER_SCRIPT = PROJECT_ROOT / "scripts" / "update_worker.py"

# pull/reset 前需要备份恢复的配置文件（相对项目根）
_PROTECTED_FILES = (
    "config/global_config.yaml",
    "config/global_config.json",  # 存量兼容
    "config/.secret_key",
)

# 更新状态机的阶段值（落盘到 STATE_FILE.phase）
PHASE_PULLING = "pulling"  # 进程内 git pull 执行中
PHASE_RESTARTING = "restarting"  # 已拉取，等 worker 同步依赖并重启
PHASE_DONE = "done"  # 更新成功
PHASE_FAILED = "failed"  # 更新失败（可能已回滚，见 rolled_back）

# 中间态：启动时若发现处于这些阶段，说明上次更新中断，需要收敛恢复
_INTERMEDIATE_PHASES = (PHASE_PULLING, PHASE_RESTARTING)

_GIT_TIMEOUT = 60
_UV_TIMEOUT = 600

# 更新目标默认值（可被 update.remote / update.branch 配置覆盖）
_DEFAULT_REMOTE = "origin"
_DEFAULT_BRANCH = "master"


class UpdateError(Exception):
    """更新流程错误，message 面向用户展示。"""


def current_commit() -> str | None:
    """当前 HEAD commit（短哈希），非 git 环境返回 None。"""
    result = _run_git(["rev-parse", "--short", "HEAD"])
    return result.strip() if result else None


def _run_git(args: list[str], timeout: int = _GIT_TIMEOUT) -> str | None:
    """执行 git 命令，返回 stdout；失败返回 None（错误记日志）。"""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("git %s 执行失败: %s", args[0] if args else "", e)
        return None
    if proc.returncode != 0:
        logger.warning("git %s 失败: %s", args[0] if args else "", proc.stderr.strip())
        return None
    return proc.stdout


def _detect_extras() -> list[str]:
    """按已安装的可选依赖推断 uv sync 需要的 --extra。

    不做全量 --all-extras：避免给用户装上没用的重依赖；
    也绝不能丢 extras（uv sync 默认按 lockfile 精确匹配，会卸载多余包）。
    """
    import importlib.util

    markers = {
        "qq": ("qq_botpy",),
        "mcp": ("mcp",),
        "knowledge": ("pypdf", "docx"),
    }
    extras = [
        name for name, mods in markers.items() if any(importlib.util.find_spec(m) for m in mods)
    ]
    return extras


def _resolve_uv_path(configured: str | None = None) -> str | None:
    """定位 uv 可执行文件：优先显式配置（update.uv_path），其次 PATH 查找。

    systemd/launchd 下 PATH 往往不含用户级安装目录，配置绝对路径最稳。
    """
    if configured and configured.strip():
        p = Path(configured.strip()).expanduser()
        if p.is_file():
            return str(p)
        logger.warning("update.uv_path 指向的 uv 不存在: %s，回退 PATH 查找", configured)
    return shutil.which("uv")


def sync_command(uv_path: str | None = None) -> list[str]:
    """完整依赖同步命令：uv sync（uv 缺失时回退 venv 内 pip install -e .）。"""
    uv = _resolve_uv_path(uv_path)
    if uv:
        return [uv, *build_sync_args()]
    return [sys.executable, "-m", "pip", "install", "-e", "."]


def build_sync_args() -> list[str]:
    """uv sync 参数（extras 拼装），供本模块与 worker 脚本共用。"""
    args = ["sync", "--inexact"]
    for extra in _detect_extras():
        args.extend(["--extra", extra])
    return args


def backup_protected_files() -> list[str]:
    """把被跟踪的配置文件备份到 data/update_backup/，返回已备份的相对路径。"""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    backed_up = []
    for rel in _PROTECTED_FILES:
        src = PROJECT_ROOT / rel
        if src.is_file():
            shutil.copy2(src, BACKUP_DIR / Path(rel).name)
            backed_up.append(rel)
    return backed_up


def restore_protected_files() -> None:
    """从备份恢复配置文件（pull 移除跟踪后、reset --hard 后调用）。"""
    for rel in _PROTECTED_FILES:
        backup = BACKUP_DIR / Path(rel).name
        target = PROJECT_ROOT / rel
        if backup.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup, target)


def _write_state(state: dict[str, Any]) -> None:
    state["updated_at"] = time.time()
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def read_state() -> dict[str, Any]:
    """读取更新状态文件；不存在或损坏返回 idle 默认值。"""
    default: dict[str, Any] = {
        "phase": "idle",
        "current_version": None,
        "old_commit": None,
        "target_commit": None,
        "error": None,
        "rolled_back": False,
        "started_at": None,
        "updated_at": None,
    }
    if not STATE_FILE.is_file():
        return dict(default)
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("更新状态文件损坏，按 idle 处理")
        return dict(default)
    return {**default, **state}


class _UpdateLock:
    """更新互斥锁：data/.update.lock 以 O_EXCL 创建，内容含持有者 PID。

    worker 结束时删除；启动恢复时若持有者进程已死则视为陈旧锁、强制接管。
    """

    def __init__(self) -> None:
        self.acquired = False

    def acquire(self) -> None:
        LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if self._owner_alive():
                raise UpdateError("已有更新正在进行中，请稍后再试")
            logger.warning("发现陈旧的更新锁（持有者已退出），强制接管")
            LOCK_FILE.unlink(missing_ok=True)
            fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"owner_pid": os.getpid(), "ts": time.time()}, f)
        self.acquired = True

    @staticmethod
    def _owner_alive() -> bool:
        try:
            info = json.loads(LOCK_FILE.read_text(encoding="utf-8"))
            pid = int(info.get("owner_pid", 0))
        except (OSError, ValueError, json.JSONDecodeError):
            return False
        if pid <= 0:
            return False
        try:
            import psutil

            return bool(psutil.pid_exists(pid))
        except ImportError:
            # psutil 缺失时保守认为存活，避免误接管正在进行的更新
            return True

    def release(self) -> None:
        if self.acquired:
            LOCK_FILE.unlink(missing_ok=True)
            self.acquired = False


class UpdateService:
    """自动更新服务。

    由 CrescentApp 初始化并注入依赖容器；shutdown_callback 在 uvicorn
    server 创建后注入（lambda: server.should_exit 设 True）。
    """

    def __init__(self, config_manager: Any = None) -> None:
        self._config_manager = config_manager
        self._shutdown_callback: Callable[[], None] | None = None

    def set_shutdown_callback(self, callback: Callable[[], None]) -> None:
        """注入优雅停机回调（uvicorn server.should_exit = True）。"""
        self._shutdown_callback = callback

    @staticmethod
    def get_state() -> dict[str, Any]:
        """读取更新状态机的当前状态（落盘文件，重启前后一致）。"""
        return read_state()

    # ── 可用性 ────────────────────────────────────────────────────────────────

    def _update_cfg(self) -> dict[str, Any]:
        """update 配置段（读取失败时回落内置默认值，不影响更新链路）。"""
        if self._config_manager is None:
            return {}
        try:
            return dict(self._config_manager.get_update_config())
        except Exception as e:  # 配置读取异常不应让更新功能整体不可用
            logger.warning("读取 update 配置失败，使用内置默认值: %s", e)
            return {}

    def resolve_target_ref(self) -> tuple[str, str]:
        """解析更新目标 (remote, branch)。

        优先级：update.branch 配置 > 当前分支的 upstream > master。
        detached HEAD 或当前分支与目标分支不一致时明确报错，避免把其它分支的
        代码合进部署分支（pull --ff-only 会静默成功或产生误导性错误）。
        """
        cfg = self._update_cfg()
        remote = str(cfg.get("remote") or _DEFAULT_REMOTE)
        branch = str(cfg.get("branch") or "").strip()

        head_ref = (_run_git(["rev-parse", "--abbrev-ref", "HEAD"]) or "").strip()
        if head_ref in ("", "HEAD"):
            raise UpdateError(
                "当前处于 detached HEAD（游离提交），无法自动更新；"
                "请先 git checkout 到部署分支（如 master）"
            )

        if not branch:
            upstream = (
                _run_git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"]) or ""
            ).strip()
            if "/" in upstream:
                branch = upstream.split("/", 1)[1]
            else:
                branch = _DEFAULT_BRANCH
                logger.info("当前分支无 upstream，更新目标回退为 %s/%s", remote, branch)

        if branch != head_ref:
            raise UpdateError(
                f"当前分支 {head_ref} 与更新目标分支 {branch} 不一致；"
                f"请切换分支或修改 update.branch 配置"
            )
        return remote, branch

    def availability(self) -> dict[str, Any]:
        """更新功能是否可用（非 git 部署 / 缺 git 时降级为不可用）。"""
        from crescent import __version__

        if not (PROJECT_ROOT / ".git").exists():
            return {"available": False, "reason": "当前部署不是 git 仓库，自动更新不可用"}
        if shutil.which("git") is None:
            return {"available": False, "reason": "未找到 git 命令，自动更新不可用"}
        uv_path = str(self._update_cfg().get("uv_path") or "")
        if _resolve_uv_path(uv_path) is None and shutil.which("pip") is None:
            return {"available": False, "reason": "未找到 uv/pip 命令，无法同步依赖"}
        return {"available": True, "reason": None, "version": __version__}

    def is_available(self) -> bool:
        return bool(self.availability()["available"])

    # ── 检查更新 ──────────────────────────────────────────────────────────────

    def check(self) -> dict[str, Any]:
        """fetch 远端并对比更新目标分支，返回落后提交列表。"""
        from crescent import __version__

        avail = self.availability()
        if not avail["available"]:
            raise UpdateError(avail["reason"])

        state = read_state()
        if state["phase"] in _INTERMEDIATE_PHASES:
            raise UpdateError("更新正在进行中，请等待完成后再检查")

        remote, branch = self.resolve_target_ref()
        ref = f"{remote}/{branch}"

        if _run_git(["fetch", remote]) is None:
            raise UpdateError(f"无法连接远程仓库（git fetch {remote} 失败），请检查网络")

        head = current_commit()
        remote_commit = _run_git(["rev-parse", "--short", ref])
        if head is None or remote_commit is None:
            raise UpdateError(f"无法读取 git 提交信息（{ref}），请检查仓库状态")

        behind = 0
        commits: list[dict[str, str]] = []
        if head != remote_commit:
            count = _run_git(["rev-list", "--count", f"HEAD..{ref}"])
            behind = int(count.strip()) if count and count.strip().isdigit() else 0
            log = _run_git(["log", f"HEAD..{ref}", "--pretty=format:%h%x1f%s%x1f%ar", "-20"])
            for line in (log or "").splitlines():
                parts = line.split("\x1f")
                if len(parts) == 3:
                    commits.append({"hash": parts[0], "subject": parts[1], "date": parts[2]})

        return {
            "available": True,
            "current_version": __version__,
            "commit": head,
            "remote_commit": remote_commit,
            "remote": remote,
            "branch": branch,
            "behind": behind,
            "commits": commits,
        }

    # ── 执行更新 ──────────────────────────────────────────────────────────────

    def apply(self) -> dict[str, Any]:
        """执行更新：进程内 pull（源码文件运行期不被锁）→ spawn worker → 停机。

        uv sync 必须等本进程退出后执行（.venv 在 Windows 被锁），由
        scripts/update_worker.py 分离进程完成，本方法在 pull 成功后即返回。
        """
        from crescent import __version__

        avail = self.availability()
        if not avail["available"]:
            raise UpdateError(avail["reason"])

        lock = _UpdateLock()
        lock.acquire()
        try:
            return self._apply_locked(lock, __version__)
        except UpdateError:
            raise
        except Exception as e:
            logger.exception("更新流程异常")
            raise UpdateError(f"更新流程异常: {e}") from e
        finally:
            # 正常路径下锁交给 worker 负责删除；失败路径在这里兜底释放
            if lock.acquired:
                lock.release()

    def _apply_locked(self, lock: _UpdateLock, version: str) -> dict[str, Any]:
        state = read_state()
        old_commit = current_commit()
        if old_commit is None:
            raise UpdateError("无法读取当前 git commit")

        # 目标分支解析失败（detached HEAD / 分支不一致）时不落任何状态，直接报错
        remote, branch = self.resolve_target_ref()

        state.update(
            {
                "phase": PHASE_PULLING,
                "current_version": version,
                "old_commit": old_commit,
                "target_commit": None,
                "error": None,
                "rolled_back": False,
                "started_at": time.time(),
            }
        )
        _write_state(state)

        # 备份配置 → 丢弃被跟踪配置的本地改动（有备份）→ 保证 pull 不冲突
        backed_up = backup_protected_files()
        for rel in backed_up:
            _run_git(["checkout", "--", rel])

        # pull --ff-only：只允许快进，避免本地误提交引发合并；网络类失败重试
        pull_error: str | None = None
        for attempt in range(3):
            result = subprocess.run(
                ["git", "pull", "--ff-only", remote, branch],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT,
                encoding="utf-8",
                errors="replace",
            )
            if result.returncode == 0:
                pull_error = None
                break
            pull_error = (result.stderr or result.stdout).strip()[-500:]
            logger.warning("git pull 第 %d 次失败: %s", attempt + 1, pull_error)
            time.sleep(2 * (attempt + 1))

        if pull_error is not None:
            # pull 失败工作区未变，恢复配置备份即可，无需回滚代码
            restore_protected_files()
            state["phase"] = PHASE_FAILED
            state["error"] = f"git pull 失败: {pull_error}"
            _write_state(state)
            raise UpdateError(state["error"])

        target_commit = current_commit()
        logger.info("更新已拉取: %s -> %s", old_commit, target_commit)

        # pull 已把配置移出跟踪（或内容未变），恢复用户本地配置
        restore_protected_files()

        state["phase"] = PHASE_RESTARTING
        state["target_commit"] = target_commit
        _write_state(state)

        self._spawn_worker(old_pid=os.getpid())

        # 锁的所有权移交给 worker（由它在收尾时删除）；这里标记已移交，
        # 防止 finally 误删导致恢复逻辑误判
        lock.acquired = False

        if self._shutdown_callback is not None:
            logger.info("更新拉取完成，触发优雅停机，交由 update_worker 完成依赖同步与重启")
            self._shutdown_callback()
        else:
            # 无停机回调（异常场景）：标记失败并释放锁，保持当前进程可用
            logger.error("未注入停机回调，无法完成更新重启")
            state["phase"] = PHASE_FAILED
            state["error"] = "应用不支持自动重启（停机回调未注入），代码已拉取，请手动重启"
            _write_state(state)
            lock.acquired = True  # 交回 finally 释放

        return {
            "started": True,
            "old_commit": old_commit,
            "target_commit": target_commit,
        }

    def _spawn_worker(self, old_pid: int) -> None:
        """以分离进程启动 update_worker（父进程退出不影响它）。"""
        if not WORKER_SCRIPT.is_file():
            raise UpdateError(f"更新 worker 脚本不存在: {WORKER_SCRIPT}")

        port = 8127
        if self._config_manager is not None:
            port = int(self._config_manager.get("web.port", 8127) or 8127)

        cfg = self._update_cfg()
        cmd = [
            sys.executable,
            str(WORKER_SCRIPT),
            "--pid",
            str(old_pid),
            "--port",
            str(port),
            "--project-root",
            str(PROJECT_ROOT),
            "--uv-path",
            str(cfg.get("uv_path") or ""),
            "--keep-snapshots",
            str(int(cfg.get("keep_snapshots", 3))),
            "--snapshot-max-mb",
            str(int(cfg.get("snapshot_max_mb", 2048))),
        ]
        if not bool(cfg.get("snapshot_data", True)):
            cmd.append("--no-snapshot-data")
        kwargs: dict[str, Any] = {"cwd": str(PROJECT_ROOT)}
        if sys.platform == "win32":
            # Windows: 分离控制台 + 独立进程组，父进程退出不影响
            # Windows: DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP（分离控制台 + 独立进程组）
            kwargs["creationflags"] = 0x00000008 | 0x00000200
            kwargs["stdin"] = subprocess.DEVNULL
        else:
            kwargs["start_new_session"] = True  # POSIX: setsid 分离

        log_file = PROJECT_ROOT / "logs" / "update_worker.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        # 每次 update 重置单文件日志：截断旧内容（独立进程自写，不并入系统日志）
        with open(log_file, "w", encoding="utf-8") as log:
            subprocess.Popen(cmd, stdout=log, stderr=log, **kwargs)  # noqa: S603
        logger.info("更新 worker 已启动: pid=%s port=%s log=%s", old_pid, port, log_file)

    # ── 崩溃恢复 ──────────────────────────────────────────────────────────────

    def recover_if_needed(self) -> None:
        """启动时收敛中断的更新（对齐 mark_interrupted_drafts 的恢复先例）。

        场景：更新过程中断电/进程被杀，状态文件停在中间态。
        - 有存活持有者的锁 → worker 正在跑，不干预
        - HEAD == target_commit → pull 已完成，补跑 uv sync 收敛到 done
        - 其他（含脏树）→ reset --hard 旧 commit 回滚，恢复配置，标记 failed
        """
        state = read_state()
        if state["phase"] not in _INTERMEDIATE_PHASES:
            return

        if LOCK_FILE.exists() and _UpdateLock._owner_alive():
            logger.info("检测到更新 worker 仍在运行，跳过崩溃恢复")
            return

        logger.warning("检测到上次更新中断（phase=%s），开始收敛恢复", state["phase"])
        LOCK_FILE.unlink(missing_ok=True)

        uv_path = str(self._update_cfg().get("uv_path") or "")
        head = current_commit()
        target = state.get("target_commit")
        if head and target and head == target:
            # pull 已完成，只差依赖同步
            subprocess.run(
                sync_command(uv_path),
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=_UV_TIMEOUT,
            )
            state["phase"] = PHASE_DONE
            _write_state(state)
            logger.info("中断更新已收敛完成（依赖同步补跑）")
            return

        # 中间态但 HEAD 不对：回滚到更新前 commit（含配置备份恢复）
        old = state.get("old_commit")
        if old:
            subprocess.run(
                ["git", "reset", "--hard", old],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT,
            )
            restore_protected_files()
            subprocess.run(
                sync_command(uv_path),
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=_UV_TIMEOUT,
            )
        state["phase"] = PHASE_FAILED
        state["error"] = "上次更新中断，已回滚到更新前版本"
        state["rolled_back"] = True
        _write_state(state)
        logger.warning("中断更新已回滚到 %s", old)
