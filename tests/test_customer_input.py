"""customer_input Web 专属改造测试。

覆盖:
1. CustomerInputManager: 创建/等待/回答唤醒、超时、迟到作答、重复作答
2. CustomerInputTool: 非 Web 渠道降级、Web 渠道真实等待、组件缺失降级
3. ToolAssembler 渠道过滤: 非 Web 来源任务不注入 customer_input
4. REST API: pending 列表 / respond 成功、404、400
"""

from __future__ import annotations

import asyncio
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from crescent.capability.context.parts.tool_assembler import ToolAssemblerMixin
from crescent.capability.tool.base import ToolContext
from crescent.capability.tool.builtins.special_tools import CustomerInputTool
from crescent.execution.customer_input_manager import CustomerInputManager
from crescent.models.context import StableContext
from crescent.models.task import Task
from crescent.models.tool import ToolMeta

# ── 1. CustomerInputManager ──────────────────────────────────


class TestCustomerInputManager:
    @pytest.mark.asyncio
    async def test_create_and_respond_wakes_wait(self) -> None:
        mgr = CustomerInputManager(timeout=5)
        rid = mgr.create_request("请选择城市", ["北京", "上海"], "task-1", "sess-1")

        async def _respond_later():
            await asyncio.sleep(0.05)
            assert mgr.respond(rid, "北京") is True

        task = asyncio.create_task(_respond_later())
        answered, answer = await mgr.wait(rid)
        await task

        assert answered is True
        assert answer == "北京"
        assert mgr.get_pending() == []

    @pytest.mark.asyncio
    async def test_wait_timeout(self) -> None:
        mgr = CustomerInputManager(timeout=1)
        rid = mgr.create_request("q", [], "task-1")
        answered, message = await mgr.wait(rid)
        assert answered is False
        assert "超时" in message

    @pytest.mark.asyncio
    async def test_late_respond_after_timeout(self) -> None:
        """超时后宽限窗口内迟到作答仍返回 True（状态更新），但 wait 已返回。"""
        mgr = CustomerInputManager(timeout=1)
        rid = mgr.create_request("q", [], "task-1")
        answered, _ = await mgr.wait(rid)
        assert answered is False
        # 迟到作答：请求仍在 pending（timeout 状态），respond 成功
        assert mgr.respond(rid, "迟到的答案") is True

    @pytest.mark.asyncio
    async def test_duplicate_respond_rejected(self) -> None:
        mgr = CustomerInputManager(timeout=5)
        rid = mgr.create_request("q", [], "task-1")
        assert mgr.respond(rid, "第一次") is True
        # 已处理的请求再次作答返回 False
        assert mgr.respond(rid, "第二次") is False

    def test_respond_unknown_request(self) -> None:
        mgr = CustomerInputManager()
        assert mgr.respond("nonexistent", "x") is False

    def test_get_pending_lists_requests(self) -> None:
        mgr = CustomerInputManager()
        rid = mgr.create_request("q", ["a"], "task-1", "sess-1")
        pending = mgr.get_pending()
        assert len(pending) == 1
        d = pending[0].to_dict()
        assert d["request_id"] == rid
        assert d["question"] == "q"
        assert d["options"] == ["a"]
        assert d["status"] == "pending"


# ── 2. CustomerInputTool ─────────────────────────────────────


def _ctx(**extras) -> ToolContext:
    return ToolContext(data_dir=Path("/tmp"), extras=extras)


class TestCustomerInputTool:
    def test_channel_declared_in_meta(self) -> None:
        """渠道归属声明在 meta：customer_input 仅 web，默认全渠道。"""
        assert CustomerInputTool().meta.supported_channels == ["web"]
        assert ToolMeta().supported_channels == ["all"]

    @pytest.mark.asyncio
    async def test_non_web_channel_rejected(self) -> None:
        """QQ 渠道调用 → 降级错误，引导 LLM 直接提问。"""
        tool = CustomerInputTool()
        ctx = _ctx(task_metadata={"source": "qq"})
        result = await tool.execute({"question": "哪个城市？"}, ctx)
        assert result.success is False
        assert "直接" in result.error

    @pytest.mark.asyncio
    async def test_missing_metadata_rejected(self) -> None:
        """无 task_metadata（来源未知）→ 同样拒绝。"""
        tool = CustomerInputTool()
        result = await tool.execute({"question": "q"}, _ctx())
        assert result.success is False

    @pytest.mark.asyncio
    async def test_manager_missing_degrades(self) -> None:
        """Web 渠道但 manager 未注入 → 降级错误而非崩溃。"""
        tool = CustomerInputTool()
        ctx = _ctx(task_metadata={"source": "web"})
        result = await tool.execute({"question": "q"}, ctx)
        assert result.success is False
        assert "直接" in result.error

    @pytest.mark.asyncio
    async def test_empty_question_rejected(self) -> None:
        tool = CustomerInputTool()
        result = await tool.execute({"question": "  "}, _ctx(task_metadata={"source": "web"}))
        assert result.success is False

    @pytest.mark.asyncio
    async def test_web_channel_waits_and_returns_answer(self) -> None:
        """Web 渠道：挂起等待，并发 respond 后返回用户答案。"""
        mgr = CustomerInputManager(timeout=5)
        published: list[tuple] = []

        class _Bus:
            async def publish(self, event_type, data):
                published.append((event_type, data))

        tool = CustomerInputTool()
        ctx = _ctx(
            task_metadata={"source": "web"},
            customer_input_manager=mgr,
            event_bus=_Bus(),
            task_id="task-1",
            task_session_id="sess-1",
        )

        async def _respond_when_pending():
            # 等待请求创建后作答
            for _ in range(100):
                pending = mgr.get_pending()
                if pending:
                    assert mgr.respond(pending[0].request_id, "上海") is True
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("请求未创建")

        responder = asyncio.create_task(_respond_when_pending())
        result = await tool.execute({"question": "哪个城市？", "options": ["北京", "上海"]}, ctx)
        await responder

        assert result.success is True
        assert "上海" in result.result
        # 事件：needed + resolved 各一次
        event_names = [str(e.value) for e, _ in published]
        assert "customer_input_needed" in event_names
        assert "customer_input_resolved" in event_names
        needed = next(d for e, d in published if str(e.value) == "customer_input_needed")
        assert needed["question"] == "哪个城市？"
        assert needed["options"] == ["北京", "上海"]
        assert needed["task_id"] == "task-1"
        assert needed["session_id"] == "sess-1"

    @pytest.mark.asyncio
    async def test_web_channel_timeout(self) -> None:
        """Web 渠道超时 → success=False 并提示合理假设继续。"""
        mgr = CustomerInputManager(timeout=1)
        tool = CustomerInputTool()
        ctx = _ctx(task_metadata={"source": "web"}, customer_input_manager=mgr)
        result = await tool.execute({"question": "q"}, ctx)
        assert result.success is False
        assert "超时" in result.error


# ── 3. ToolAssembler 渠道过滤 ────────────────────────────────


class _StubToolManager:
    """稳定层强制包含 customer_input，动态层按关键词匹配。"""

    _ALL_TOOLS = None

    def _tools(self):
        if _StubToolManager._ALL_TOOLS is None:
            _StubToolManager._ALL_TOOLS = [CustomerInputTool()]
        return _StubToolManager._ALL_TOOLS

    def get_core_tools(self):
        return self._tools()

    def get_channel_unsupported_names(self, channel):
        # 与 ToolManager 同逻辑：依据 meta.supported_channels 判定
        return {
            t.name
            for t in self._tools()
            if "all" not in t.meta.supported_channels
            and channel not in t.meta.supported_channels
        }

    def get_skill_tools(self, skill):
        return []

    def get_schemas(self, names):
        return [{"name": n} for n in names]

    def format_tools_for_prompt(self, names):
        return ",".join(names)

    def get_intent_tools(self, context, exclude_names, max_count=3):
        if "customer_input" not in exclude_names and "确认" in context:
            return [CustomerInputTool()]
        return []

    def format_dynamic_tools_for_prompt(self, names):
        return ",".join(names)


class _Assembler(ToolAssemblerMixin):
    def __init__(self):
        self._tool_manager = _StubToolManager()
        self._skill_manager = None
        self._config = types.SimpleNamespace(full_detail_loops=5)


class TestToolAssemblerChannelFilter:
    @pytest.mark.asyncio
    async def test_stable_layer_excluded_for_qq(self) -> None:
        asm = _Assembler()
        task = Task(
            task_id="t1", workspace_id="ws1",
            description="帮我确认天气", metadata={"source": "qq"},
        )
        _guidance, schemas, names, instruction = await asm._resolve_stable_tools(
            task, system_prompt="", skill_bindings=None, tool_bindings=None
        )
        assert "customer_input" not in names
        assert all(s["name"] != "customer_input" for s in schemas)
        assert "customer_input" not in instruction

    @pytest.mark.asyncio
    async def test_stable_layer_kept_for_web(self) -> None:
        asm = _Assembler()
        task = Task(
            task_id="t1", workspace_id="ws1",
            description="帮我确认天气", metadata={"source": "web"},
        )
        _guidance, _schemas, names, instruction = await asm._resolve_stable_tools(
            task, system_prompt="", skill_bindings=None, tool_bindings=None
        )
        assert "customer_input" in names
        assert "customer_input" in instruction

    def test_dynamic_layer_excluded_for_qq(self) -> None:
        asm = _Assembler()
        task = Task(
            task_id="t1", workspace_id="ws1",
            description="请向用户确认", metadata={"source": "qq"},
        )
        stable_ctx = StableContext(stable_tool_names=[])
        instruction = asm._resolve_dynamic_tools_instruction(task, stable_ctx)
        assert "customer_input" not in instruction

    def test_dynamic_layer_kept_for_web(self) -> None:
        asm = _Assembler()
        task = Task(
            task_id="t1", workspace_id="ws1",
            description="请向用户确认", metadata={"source": "web"},
        )
        stable_ctx = StableContext(stable_tool_names=[])
        instruction = asm._resolve_dynamic_tools_instruction(task, stable_ctx)
        assert "customer_input" in instruction


class TestToolAssemblerBlacklist:
    """工作区 tool_bindings 黑名单语义：列表内工具剔除，空/None 不限制。"""

    @pytest.mark.asyncio
    async def test_blacklist_excludes_stable_tool(self) -> None:
        asm = _Assembler()
        task = Task(
            task_id="t1", workspace_id="ws1",
            description="帮我确认天气", metadata={"source": "web"},
        )
        _guidance, schemas, names, instruction = await asm._resolve_stable_tools(
            task, system_prompt="", skill_bindings=None, tool_bindings=["customer_input"]
        )
        assert "customer_input" not in names
        assert all(s["name"] != "customer_input" for s in schemas)
        assert "customer_input" not in instruction

    @pytest.mark.asyncio
    async def test_empty_blacklist_no_restriction(self) -> None:
        asm = _Assembler()
        task = Task(
            task_id="t1", workspace_id="ws1",
            description="帮我确认天气", metadata={"source": "web"},
        )
        _guidance, _schemas, names, _instruction = await asm._resolve_stable_tools(
            task, system_prompt="", skill_bindings=None, tool_bindings=[]
        )
        assert "customer_input" in names

    def test_blacklist_excludes_dynamic_tool(self) -> None:
        asm = _Assembler()
        task = Task(
            task_id="t1", workspace_id="ws1",
            description="请向用户确认", metadata={"source": "web"},
        )
        stable_ctx = StableContext(stable_tool_names=[], blocked_tool_names=["customer_input"])
        instruction = asm._resolve_dynamic_tools_instruction(task, stable_ctx)
        assert "customer_input" not in instruction


# ── 4. REST API ──────────────────────────────────────────────


class _Deps:
    """最小依赖替身 — 仅提供 customer_input_manager。"""

    def __init__(self, mgr):
        self._mgr = mgr

    def get(self, name, default=None):
        return self._mgr if name == "customer_input_manager" else default


@pytest.fixture
def api_client():
    from crescent.web.dependencies import get_deps
    from crescent.web.routers.tools import router

    mgr = CustomerInputManager(timeout=5)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_deps] = lambda: _Deps(mgr)
    client = TestClient(app)
    yield client, mgr
    app.dependency_overrides.clear()


class TestCustomerInputAPI:
    def test_pending_empty(self, api_client) -> None:
        client, _mgr = api_client
        resp = client.get("/api/tools/customer-input/pending")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_respond_success(self, api_client) -> None:
        client, mgr = api_client
        rid = mgr.create_request("q", [], "task-1")
        resp = client.post(
            f"/api/tools/customer-input/{rid}/respond", json={"answer": "北京"}
        )
        assert resp.status_code == 200
        assert resp.json() == {"request_id": rid, "answered": True}

    def test_respond_unknown_404(self, api_client) -> None:
        client, _mgr = api_client
        resp = client.post(
            "/api/tools/customer-input/nope/respond", json={"answer": "x"}
        )
        assert resp.status_code == 404

    def test_respond_empty_answer_400(self, api_client) -> None:
        client, mgr = api_client
        rid = mgr.create_request("q", [], "task-1")
        resp = client.post(
            f"/api/tools/customer-input/{rid}/respond", json={"answer": "  "}
        )
        assert resp.status_code == 400

    def test_pending_lists_request(self, api_client) -> None:
        client, mgr = api_client
        rid = mgr.create_request("选择城市", ["北京"], "task-1", "sess-1")
        resp = client.get("/api/tools/customer-input/pending")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["request_id"] == rid
        assert data[0]["question"] == "选择城市"
