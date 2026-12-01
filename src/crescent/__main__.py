"""`python -m crescent` 入口（与 `crescent` 控制台脚本等价）。

部署脚本、更新 worker 与文档统一用该命令拉起应用；
缺少本模块时 `python -m crescent` 会直接报 ModuleNotFoundError。
"""

from __future__ import annotations

from crescent.main import main

if __name__ == "__main__":
    main()
