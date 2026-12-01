"""进程级日志初始化（系统日志 + 三类观测日志）。

自 ``main.py`` 原样搬运（原 ``_load_config_dict`` / ``_setup_logging``）。与
``CrescentApp`` 无关：本模块在配置正式加载前运行，只读原始 JSON，不依赖任何组件。

设计文档: docs/日志拆分与多流观测方案.md, docs/日志打印点清单.md
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import TimedRotatingFileHandler

from crescent.core.paths import PROJECT_ROOT

logger = logging.getLogger(__name__)


def load_config_dict() -> dict:
    """读取全局配置供日志初始化使用（observability / system 段）。

    setup_logging 在配置正式加载前运行，这里直接读原始文件
    （优先 global_config.yaml，兼容存量 global_config.json；无敏感字段
    依赖），失败则回退空 dict 走代码默认。配置热更新不影响日志 Handler
    （开关需重启生效）。
    """
    from crescent.core.config_manager import load_config_file

    for name in ("global_config.yaml", "global_config.json"):
        cfg_path = PROJECT_ROOT / "config" / name
        if not cfg_path.exists():
            continue
        try:
            return dict(load_config_file(cfg_path) or {})
        except Exception:
            continue
    return {}


def setup_logging() -> None:
    """配置日志: 系统运行日志(crescent.log) + 三类独立观测日志，全部按天轮转保留 7 天。

    系统日志（控制台 + 文件）使用普通 ``logging.Formatter``，**不做全局长度限制**：
    单条日志是否截断由打印点（call site）自行决定（用 ``observability_log.truncate_middle``），
    全局截断会把本应落盘的日志吞掉。长文本（LLM 请求/响应、工具调用）的完整内容
    由三类观测日志（llm_request / llm_response / tool_call）承担，关闭时完全静默。
    前端只监听 crescent.log，本函数不改动前端。
    """
    log_dir = PROJECT_ROOT / "logs"
    log_dir.mkdir(exist_ok=True)

    # 注册 TraceIdFilter：将 trace_id 注入到每条 LogRecord
    # 配合 formatter 中的 %(trace_id)s 占位符输出
    from crescent.utils.request_context import TraceIdFilter
    from crescent.core.observability_log import setup_observability

    trace_filter = TraceIdFilter()

    fmt_str = (
        "%(asctime)s.%(msecs)03d | %(levelname)-5s | [%(threadName)s] [%(trace_id)s] "
        "%(name)s [%(lineno)d] | %(message)s"
    )
    datefmt = "%Y-%m-%d %H:%M:%S"

    cfg = load_config_dict()

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    # 清理已有 handler（避免重复注册，便于热重载）
    for h in list(root.handlers):
        root.removeHandler(h)

    # 控制台：输出到 stdout，避免 PyCharm 控制台将 stderr 全量渲染为红色，
    # 从而无法区分真正的异常堆栈（未捕获异常仍由解释器走 stderr，保持红色）
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter(fmt_str, datefmt=datefmt))
    console.addFilter(trace_filter)
    root.addHandler(console)

    # 文件: 每天轮转，保留 7 天。不在 setup_logging 处做全局长度限制——
    # 单条日志是否截断由打印点（call site）自行决定（用 observability_log.truncate_middle），
    # 全局截断会把本应落盘的日志吞掉。长文本（LLM/工具）的完整内容已分流到观测日志。
    file_handler = TimedRotatingFileHandler(
        filename=str(log_dir / "crescent.log"),
        when="midnight",
        backupCount=7,
        encoding="utf-8",
    )
    file_handler.setFormatter(logging.Formatter(fmt_str, datefmt=datefmt))
    file_handler.addFilter(trace_filter)
    root.addHandler(file_handler)

    # uvicorn 日志纳入统一管理：使用项目格式，输出到控制台 + 日志文件
    for uvicorn_logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uv_logger = logging.getLogger(uvicorn_logger_name)
        uv_logger.handlers.clear()  # 移除 uvicorn 默认 handler
        uv_logger.propagate = False  # 防止重复输出到 root
        uv_logger.setLevel(logging.INFO)
        # 复用 root 的 handler（已配置好格式 + 文件输出 + trace_id filter）
        for handler in root.handlers:
            uv_logger.addHandler(handler)

    # 三类独立观测日志（llm_request / llm_response / tool_call）：按配置开关挂载 Handler，
    # 受 observability.<cat>.enabled 控制；默认全关，开箱即用的只有系统日志。
    setup_observability(cfg, log_dir)
