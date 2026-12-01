"""测试配置与共享 fixtures。

提供统一的 app/client/session 创建方式，所有测试文件均复用此处的 fixtures。

**数据隔离（重要）**：测试启动的 CrescentApp 会把会话 / 记忆 / 用量 / 任务等
写入数据根目录。若数据根目录指向仓库内真实 `data/`，跑一次测试就会污染生产数据
（历史事故：`data/users/default/memory_entries.jsonl` 被写入 15 条测试记忆）。

因此这里在 **conftest 导入期**（早于任何测试模块与 src 模块导入）就把
`CRESCENT_DATA_DIR` 指向一个独立临时目录，使所有路径解析都落在临时目录内：

- 导入期设置：`updater` 等模块在 import 时求值的路径常量也能跟上；
- 测试进程结束：session 级 fixture 自动清理临时目录。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Iterator
from typing import AsyncGenerator

import pytest
from httpx import AsyncClient, ASGITransport


# ── 路径配置 ────────────────────────────────────────────────────────────────

import sys
from pathlib import Path

_src = str(Path(__file__).resolve().parent.parent / "src")
if _src not in sys.path:
    sys.path.insert(0, _src)


# ── 数据目录隔离 ────────────────────────────────────────────────────────────

# 必须在导入任何 src.crescent 模块之前设置：部分模块在 import 期就把
# data 路径固化成模块常量（如 core/updater.py 的 STATE_FILE）。
_ISOLATED_DATA_DIR = Path(tempfile.mkdtemp(prefix="crescent-test-data-"))
os.environ["CRESCENT_DATA_DIR"] = str(_ISOLATED_DATA_DIR)


@pytest.fixture(scope="session", autouse=True)
def isolated_data_dir() -> Iterator[Path]:
    """确认数据目录已隔离到临时目录，并在测试结束后清理。"""
    from crescent.core.paths import get_data_dir

    resolved = get_data_dir()
    assert resolved == _ISOLATED_DATA_DIR.resolve(), (
        f"数据目录未隔离：{resolved} != {_ISOLATED_DATA_DIR.resolve()}；"
        "测试会写入真实 data/，请检查 CRESCENT_DATA_DIR 是否被覆盖"
    )
    yield resolved
    shutil.rmtree(_ISOLATED_DATA_DIR, ignore_errors=True)


# ── 基础 fixtures ───────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def sample_config() -> dict:
    """返回一套完整的测试配置。"""
    return {
        "llm": {"provider": "ollama", "model": "qwen2.5:7b"},
        "providers": {},
        "llm_routing": {},
        "web": {"host": "127.0.0.1", "port": 8127, "theme": "light"},
        "intent": {
            "intervention_keywords": ["干预", "暂停"],
            "llm_confidence_threshold": 0.7,
        },
        "compression": {"sync_token_threshold": 8000},
        "listeners": {},
    }


@pytest.fixture
def app_with_config(sample_config: dict):
    """创建一个带临时配置文件的 CrescentApp。

    每次测试独立创建/销毁，确保测试间隔离。
    """
    from crescent.main import CrescentApp

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", delete=False, encoding="utf-8"
    ) as f:
        json.dump(sample_config, f, ensure_ascii=False, indent=4)
        config_path = f.name

    app = CrescentApp(config_path=config_path)
    app.initialize()
    yield app
    os.unlink(config_path)


@pytest.fixture
async def client(
    app_with_config,
) -> AsyncGenerator[AsyncClient, None]:
    """基于 CrescentApp 的 FastAPI ASGI app 创建异步测试客户端。"""
    transport = ASGITransport(app=app_with_config._app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# ── CRUD 辅助 fixtures ──────────────────────────────────────────────────────


@pytest.fixture
async def created_workspace(client: AsyncClient) -> str:
    """创建一个临时工作区并返回 workspace_id。"""
    resp = await client.post(
        "/api/workspaces",
        json={"name": "fixture-workspace", "description": "由 fixture 创建"},
    )
    data = resp.json()
    ws_id = data.get("workspace_id", "")
    yield ws_id
    # 清理：级联删除工作区
    await client.delete(f"/api/workspaces/{ws_id}")


@pytest.fixture
async def created_session(client: AsyncClient) -> str:
    """创建一个临时会话并返回 session_id（测试结束自动删除）。"""
    resp = await client.post(
        "/api/conversation/sessions",
        json={"workspace_id": "default", "channel_type": "web"},
    )
    data = resp.json()
    session_id = data.get("session_id", "")
    yield session_id
    # 清理：删除会话，避免测试残留会话目录（历史上泄漏了 8 个空会话）
    if session_id:
        await client.delete(f"/api/conversation/sessions/{session_id}")
