"""M-9 回归：连接失败/热重连不得遗留 anyio 取消风暴（幽灵任务）。

背景见 ``docs/设计文档/能力层_技能工具与插件.md`` §5：
旧实现用 ``asyncio.wait_for`` 包裹传输 CM 进入，使 anyio CancelScope 跨任务退出，
已终结任务永久滞留在已取消 scope 的 ``_tasks`` 中，触发
``CancelScope._deliver_cancellation`` 永久自旋（启动即烧 ~20-29% 事件循环 CPU）。

这里用两个信号断言修复生效：
1. ``_deliver_cancellation`` 在空闲窗口内的调用数应为 0（允许极小噪声，阈值为 100）；
2. gc 扫描不得存在「已取消且 ``_tasks`` 非空」的 CancelScope。
"""

from __future__ import annotations

import asyncio
import gc

import pytest

pytest.importorskip("mcp", reason="未安装可选依赖 mcp（pip install crescent[mcp]）")

anyio_asyncio = pytest.importorskip("anyio._backends._asyncio")

from crescent.capability.extension.mcp_client import MCPClient  # noqa: E402

_DEAD_URL = "http://127.0.0.1:59999/mcp"


@pytest.fixture
def storm_gauge(monkeypatch):
    """统计空闲窗口内 _deliver_cancellation 的自旋次数。"""
    counter = {"n": 0}
    original = anyio_asyncio.CancelScope._deliver_cancellation

    def _counting(self, origin):
        # origin 是发起取消的 scope；只有它已取消且仍挂着任务时才是风暴
        if origin._cancel_called and len(origin._tasks):
            counter["n"] += 1
        return original(self, origin)

    monkeypatch.setattr(anyio_asyncio.CancelScope, "_deliver_cancellation", _counting)
    return counter


def _storm_scopes() -> list[list[tuple[str, bool]]]:
    """gc 扫描：已取消且仍持有任务的 CancelScope（幽灵任务的温床）。"""
    gc.collect()
    found: list[list[tuple[str, bool]]] = []
    for obj in gc.get_objects():
        if isinstance(obj, anyio_asyncio.CancelScope) and obj._cancel_called and obj._tasks:
            found.append([(t.get_name(), t.done()) for t in obj._tasks])
    return found


async def _assert_clean(gauge) -> None:
    gauge["n"] = 0
    await asyncio.sleep(0.3)
    assert gauge["n"] < 100, f"空闲 0.3s 内 _deliver_cancellation 自旋 {gauge['n']} 次"
    assert _storm_scopes() == [], f"存在幽灵取消 scope: {_storm_scopes()}"


class TestMcpNoCancelStorm:
    async def test_failed_connect_leaves_no_ghost_scope(self, storm_gauge):
        """连接死端口失败后，不得残留取消风暴。"""
        client = MCPClient(
            {
                "enabled": True,
                "servers": {
                    "dead": {"transport": "streamable-http", "url": _DEAD_URL, "timeout": 3}
                },
            }
        )
        tools = await client.initialize()
        assert tools == []
        assert client.get_sessions() == {}
        await _assert_clean(storm_gauge)
        await client.shutdown()
        await _assert_clean(storm_gauge)

    async def test_repeated_shutdown_is_clean(self, storm_gauge):
        """反复 initialize→shutdown（模拟热重连/停机）不得累积风暴 scope。"""
        for _ in range(5):
            client = MCPClient(
                {
                    "enabled": True,
                    "servers": {
                        "dead": {"transport": "streamable-http", "url": _DEAD_URL, "timeout": 3}
                    },
                }
            )
            await client.initialize()
            await client.shutdown()
        await _assert_clean(storm_gauge)
