"""兼容入口 — 实现已迁移至 ``crescent.bootstrap``。

保留本模块只为不打断既有引用（``tests/conftest.py``、``tests/run_server.py``、
``tests/run_server_config.py``、``crescent/__main__.py`` 以及 ``python -m crescent.main``）。
新代码请直接从 ``crescent.bootstrap`` 导入。

原 1115 行单文件的拆分对照见 ``crescent/bootstrap/__init__.py`` 的目录约定。
"""

from crescent.bootstrap import (
    PROJECT_ROOT as _PROJECT_ROOT,
)
from crescent.bootstrap import (
    CrescentApp,
    StreamEventSink,
    main,
)
from crescent.bootstrap import (
    setup_logging as _setup_logging,
)

__all__ = [
    "CrescentApp",
    "StreamEventSink",
    "_PROJECT_ROOT",
    "_setup_logging",
    "main",
]


if __name__ == "__main__":
    main()
