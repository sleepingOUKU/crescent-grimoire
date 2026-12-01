"""统一路径解析 — 项目根目录、数据根目录与数据目录布局。

数据根目录支持通过环境变量 ``CRESCENT_DATA_DIR`` 覆盖，用途：
- **测试隔离**：pytest 指向临时目录，避免测试向真实 ``data/`` 写数据；
- **多实例部署**：同一份代码挂载不同数据目录。

为什么需要：改造前 ``main.py`` / ``channels/service.py`` / ``persona_storage.py``
等多处各自硬编码 ``_PROJECT_ROOT / "data"``，测试只替换了 config_path，
数据根目录却仍指向仓库内真实目录，导致会话/记忆/用量等被测试数据污染。

本模块同时是**数据目录布局的唯一真相**（见文件下半部分的布局访问器）：各存储
组件（Store / Blob / Knowledge / Vector / Image）统一通过 ``resolve_dir()``
取默认目录，调用方不再需要知道 ``knowledge`` / ``workspaces`` 这些子目录名。

设计约束：
- 只暴露**函数**，不在模块导入期固化 data 路径（环境变量可能在 import 之后才设置）；
- 相对路径统一以项目根目录为基准，但 ``data/...`` 前缀会自动改写到数据根目录，
  使渠道配置里的 ``data/wechat`` 也能跟随覆盖。

设计文档: docs/开发与部署/部署指南.md
"""

from __future__ import annotations

import os
from pathlib import Path

# 数据根目录覆盖环境变量名
DATA_DIR_ENV = "CRESCENT_DATA_DIR"

# 项目根目录（pyproject.toml 所在位置）：core/paths.py 向上 core→crescent→src→根
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent

# 数据根目录内的子目录名（用于识别「相对于数据根」的配置路径）
_DATA_PREFIX = "data"


def get_project_root() -> Path:
    """返回项目根目录（只读，不受环境变量影响）。"""
    return PROJECT_ROOT


def get_data_dir() -> Path:
    """返回数据根目录（``CRESCENT_DATA_DIR`` 覆盖优先，否则项目根下 ``data/``）。

    每次调用都重新读取环境变量，保证测试在导入后设置也能生效。
    """
    override = os.environ.get(DATA_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return PROJECT_ROOT / _DATA_PREFIX


def resolve_path(raw: str | Path) -> Path:
    """把配置中的路径解析为绝对路径。

    - 绝对路径：原样返回；
    - 以 ``data/`` 开头的相对路径：挂到数据根目录下（跟随 ``CRESCENT_DATA_DIR``）；
    - 其它相对路径：挂到项目根目录下。
    """
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path
    if path.parts and path.parts[0] == _DATA_PREFIX:
        return get_data_dir().joinpath(*path.parts[1:])
    return PROJECT_ROOT / path


# ── 数据目录布局（唯一真相） ────────────────────────────────────────────────
#
# 磁盘布局集中定义在这里，各存储组件不再自行拼接前缀：既避免同一条路径规则
# 在多处漂移，也让「组件默认落在哪」只由这里决定。
#
#   data/
#     users/{user_id}/            记忆、presence
#     sessions/{session_id}/      会话状态、消息、草稿
#     workspaces/{workspace_id}/  工作区与任务（含 blobs/、tasks/{task_id}/）
#     knowledge/                  知识库（collection 子目录 + 向量）
#     personas/  plugins/
#     skills/                     运行时创建的用户技能（仓库内置技能不在此处）
#     llm_usage/
#
# 与 storage/stores/ 的分工（改布局前务必读）：
#   本模块负责「绝对路径」——数据根 + 跨组件共享的目录树前缀。任何组件要落到
#   数据目录下的某处，都从这里取，不要在组件里手拼。
#   storage/stores/ 各 Mixin 负责「相对路径」——它们面向 StateStore/AppendStore
#   的相对路径模型，且该相对路径同时充当 per-path 锁的 key，因此保持在 Mixin
#   内以字符串形式书写，不要改写成绝对路径。


def data_path(*parts: str) -> Path:
    """数据根目录下的子路径。例：``data_path("workspaces", ws_id)``。"""
    return get_data_dir().joinpath(*parts)


def resolve_dir(raw: str | Path | None, *default_parts: str) -> Path:
    """解析存储组件的目录参数。

    - ``raw is None``：落在数据根目录下的默认子目录（``default_parts``）；
    - 显式传入：走 :func:`resolve_path`，相对路径不再依赖进程 cwd。

    各存储组件统一用这一句，避免「有的收绝对路径、有的按 cwd 解析」的不一致。
    """
    if raw is None:
        return data_path(*default_parts)
    return resolve_path(raw)


# 布局访问器统一接受可选的 ``base``：缺省 = 数据根目录；显式传入 = 以该目录为根。
# 这样组件既能「默认落在标准位置」，又保留了依赖注入 / 测试用 tmp_path 的能力。


def _root(base: str | Path | None = None) -> Path:
    """布局根目录：显式 base 优先，否则数据根目录。"""
    return get_data_dir() if base is None else Path(base)


def workspaces_dir(base: str | Path | None = None) -> Path:
    return _root(base) / "workspaces"


def workspace_dir(workspace_id: str, base: str | Path | None = None) -> Path:
    return _root(base) / "workspaces" / workspace_id


def workspace_blobs_dir(workspace_id: str, base: str | Path | None = None) -> Path:
    """工作区级 Blob 目录：``workspaces/{ws}/blobs``。

    Blob 属于工作区而非任务——同一工作区的后续任务仍能 read_blob 回读。
    历史实现放在 ``tasks/{task_id}/blobs``（见 :func:`task_blobs_dir`），
    那里的文件只在回读时兼容识别，不再写入。
    """
    return workspace_dir(workspace_id, base) / "blobs"


def user_dir(user_id: str, base: str | Path | None = None) -> Path:
    return _root(base) / "users" / user_id


def session_dir(session_id: str, base: str | Path | None = None) -> Path:
    return _root(base) / "sessions" / session_id


def task_dir(workspace_id: str, task_id: str, base: str | Path | None = None) -> Path:
    """任务目录：``workspaces/{ws}/tasks/{task_id}``。"""
    return workspace_dir(workspace_id, base) / "tasks" / task_id


def task_blobs_dir(workspace_id: str, task_id: str, base: str | Path | None = None) -> Path:
    """任务级 Blob 目录（**历史布局，只读兼容**）：``workspaces/{ws}/tasks/{task_id}/blobs``。

    新写入一律走 :func:`workspace_blobs_dir`；此处仅供 BlobStore 回读旧数据与清理。
    """
    return task_dir(workspace_id, task_id, base) / "blobs"


def session_files_dir(
    workspace_id: str, session_id: str, base: str | Path | None = None
) -> Path:
    """会话媒体目录：``workspaces/{ws}/files/{session_id}``。"""
    return workspace_dir(workspace_id, base) / "files" / session_id


def knowledge_dir(base: str | Path | None = None) -> Path:
    return _root(base) / "knowledge"


def skills_dir(base: str | Path | None = None) -> Path:
    """用户技能目录（运行时创建，可写）：``<data>/skills/{name}/SKILL.md``。

    注意与**随仓库分发**的技能区分：``<project_root>/skills/builtin`` 与
    ``<project_root>/skills/custom`` 是仓库资产（只读、随代码提交）；运行时通过
    Web API 创建/导入的技能属于用户数据，落在这里，因此测试写入的是临时目录，
    不会污染项目文件夹。存放方式与 ``plugins_dir()`` 一致（每个技能一个子目录）。
    """
    return _root(base) / "skills"


def personas_dir(base: str | Path | None = None) -> Path:
    return _root(base) / "personas"


def plugins_dir(base: str | Path | None = None) -> Path:
    return _root(base) / "plugins"


def llm_usage_dir(base: str | Path | None = None) -> Path:
    return _root(base) / "llm_usage"
