"""对话 & 工作区 API 集成测试 — 覆盖 /api/conversation 和 /api/workspaces

- TC-CONV-001 ~ TC-CONV-008
- TC-WS-001 ~ TC-WS-008
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from crescent.web.dependencies import AppDependencies
from crescent.web.routers.conversation import get_session_context_info

# ═══════════════════════════════════════════════════════════════════════════════
# 对话接口 — /api/conversation
# ═══════════════════════════════════════════════════════════════════════════════


# 辅助：安全调用 send（处理 LLM 不可用场景）
async def _safe_send(client: AsyncClient, payload: dict) -> tuple[int, dict]:
    """调用 /api/conversation/send，LLM 不可用时跳过。"""
    try:
        resp = await client.post("/api/conversation/send", json=payload)
        code, data = resp.status_code, resp.json()
    except Exception as e:
        msg = str(e)
        if "StopIteration" in msg or "provider" in msg.lower():
            pytest.skip("LLM 后端不可用，跳过 send 测试")
        raise
    # agent_loop 未配置可用模型 → 环境无 LLM，跳过（send 前置校验的 fail-fast 语义）
    if code == 400 and "未配置可用模型" in str(data.get("detail", "")):
        pytest.skip("LLM 后端不可用，跳过 send 测试")
    return code, data


class TestConversationSend:
    """消息发送相关测试。"""

    # TC-CONV-001: 发送消息 — 正常对话
    @pytest.mark.asyncio
    async def test_send_message_normal(self, client: AsyncClient):
        """POST /api/conversation/send — 发送普通文本消息（需 LLM）。"""
        code, data = await _safe_send(
            client,
            {
                "content": "你好",
                "user_id": "default",
                "workspace_id": "default",
                "channel_type": "web",
                "message_type": "text",
            },
        )
        assert code == 200
        assert "type" in data, f"响应缺少 type 字段, got: {data}"
        assert data["type"] in (
            "chat_response", "task_submitted", "confirm_intent",
        ), f"未知消息类型: {data['type']}"
        assert "session_id" in data

    # TC-CONV-002: 发送消息 — 空内容
    @pytest.mark.asyncio
    async def test_send_message_empty_content(self, client: AsyncClient):
        """POST /api/conversation/send — 发送空内容消息。"""
        code, _ = await _safe_send(
            client,
            {
                "content": "",
                "user_id": "default",
                "workspace_id": "default",
                "channel_type": "web",
                "message_type": "text",
            },
        )
        assert code in (200, 400, 422)

    # TC-CONV-003: 发送消息 — 超长内容
    @pytest.mark.asyncio
    async def test_send_message_long_content(self, client: AsyncClient):
        """POST /api/conversation/send — 发送超长内容（系统不应崩溃）。"""
        long_text = "测试内容 " * 2000
        code, _ = await _safe_send(
            client,
            {
                "content": long_text,
                "user_id": "default",
                "workspace_id": "default",
                "channel_type": "web",
                "message_type": "text",
            },
        )
        assert code in (200, 400, 422)


class TestConversationSessions:
    """会话消息/历史/CRUD 测试。"""

    # TC-CONV-004: 获取会话消息历史
    @pytest.mark.asyncio
    async def test_get_session_messages(self, client: AsyncClient, created_session: str):
        """GET /api/conversation/sessions/{id}/messages — 返回消息列表。"""
        resp = await client.get(
            f"/api/conversation/sessions/{created_session}/messages?limit=10"
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "session_id" in data
        assert "messages" in data
        assert isinstance(data["messages"], list)

    # TC-CONV-005: 获取不存在会话的消息
    @pytest.mark.asyncio
    async def test_get_messages_nonexistent_session(self, client: AsyncClient):
        """GET /api/conversation/sessions/nonexistent/messages — 返回 404。"""
        resp = await client.get("/api/conversation/sessions/nonexistent-xxxx/messages")
        assert resp.status_code == 404

    # TC-CONV-004b: 会话消息尾部窗口分页（limit/offset/has_more）
    @pytest.mark.asyncio
    async def test_messages_pagination_windows(
        self, client: AsyncClient, created_session: str, app_with_config
    ):
        """分页语义：offset 从尾部往前跳过，返回时间正序窗口 + has_more。"""
        storage = app_with_config._components["storage_manager"]
        for i in range(25):
            await storage.append_session_message(
                created_session,
                {"ts": f"2026-10-02T10:{i:02d}:00", "role": "user", "content": f"msg_{i:02d}"},
            )

        base = f"/api/conversation/sessions/{created_session}/messages"

        # 第一页：最新 10 条（msg_15..msg_24），还有更早历史
        resp = await client.get(f"{base}?limit=10&offset=0")
        assert resp.status_code == 200
        data = resp.json()
        assert data["has_more"] is True
        assert [m["content"] for m in data["messages"]] == [f"msg_{i:02d}" for i in range(15, 25)]

        # 第二页：再往前 10 条（msg_05..msg_14），仍有更早
        resp = await client.get(f"{base}?limit=10&offset=10")
        assert resp.status_code == 200
        data = resp.json()
        assert data["has_more"] is True
        assert [m["content"] for m in data["messages"]] == [f"msg_{i:02d}" for i in range(5, 15)]

        # 第三页：最早 5 条（msg_00..msg_04），无更早
        resp = await client.get(f"{base}?limit=10&offset=20")
        assert resp.status_code == 200
        data = resp.json()
        assert data["has_more"] is False
        assert [m["content"] for m in data["messages"]] == [f"msg_{i:02d}" for i in range(0, 5)]

        # 越界 offset：空窗口且无更早
        resp = await client.get(f"{base}?limit=10&offset=100")
        assert resp.status_code == 200
        data = resp.json()
        assert data["messages"] == []
        assert data["has_more"] is False

    # TC-CONV-006: 获取最近活跃会话
    @pytest.mark.asyncio
    async def test_get_recent_sessions(self, client: AsyncClient):
        """GET /api/conversation/recent — 返回 groups 和 sessions。"""
        resp = await client.get("/api/conversation/recent?limit=5")
        assert resp.status_code == 200
        data = resp.json()
        assert "sessions" in data
        assert "groups" in data
        assert isinstance(data["sessions"], list)
        assert isinstance(data["groups"], list)

    # TC-CONV-007: 手动创建新会话
    @pytest.mark.asyncio
    async def test_create_session(self, client: AsyncClient):
        """POST /api/conversation/sessions — 创建新会话并返回 session_id。"""
        resp = await client.post(
            "/api/conversation/sessions",
            json={"workspace_id": "default", "channel_type": "web"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "session_id" in data
        assert len(data["session_id"]) > 0

    # TC-CONV-008: 删除会话
    @pytest.mark.asyncio
    async def test_delete_session(self, client: AsyncClient, created_session: str):
        """DELETE /api/conversation/sessions/{id} — 删除会话返回 deleted=true。"""
        resp = await client.delete(f"/api/conversation/sessions/{created_session}")
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("deleted") is True


# ═══════════════════════════════════════════════════════════════════════════════
# 上下文长度指示器 — /api/conversation/sessions/{id}/context-info
# ═══════════════════════════════════════════════════════════════════════════════


class _StubStorage:
    """只实现 context-info 用到的三个方法的存储桩。"""

    def __init__(self, prompt_tokens: int) -> None:
        self._prompt_tokens = prompt_tokens

    async def get_session(self, session_id: str) -> dict:
        return {"session_id": session_id}

    async def get_recent_messages(self, session_id: str, limit: int) -> list[dict]:
        return [{"task_id": "task-1", "workspace_id": "default"}]

    async def get_task_last_loop_tokens(self, task_id: str, workspace_id: str) -> dict:
        return {"prompt_tokens": self._prompt_tokens}


class _StubLLM:
    """返回固定 context_window 的 LLM 引擎桩（0 = 模型未配置窗口）。"""

    def __init__(self, context_window: int) -> None:
        self._context_window = context_window

    def get_context_window(self, purpose: str = "agent_loop") -> int:
        return self._context_window


def _make_context_info_deps(
    compression: dict,
    context_window: int,
    prompt_tokens: int = 96100,
) -> AppDependencies:
    from crescent.core.config_manager import ConfigManager

    cm = ConfigManager(config_path="/nonexistent/path.json")
    cm._data = {"compression": compression} if compression else {}
    return AppDependencies(
        storage_manager=_StubStorage(prompt_tokens),
        config_manager=cm,
        llm_engine=_StubLLM(context_window),
    )


class TestContextInfoBudget:
    """指示器分母与折叠阈值必须同用一份「有效预算」，口径同 ContextManager。

    历史 bug：端点用静态配置默认值（100K）× 0.85 算阈值，却把模型窗口（200K）
    当分母展示，于是 96.1K 的会话既显示 200K 窗口、又被标记「已超折叠阈值」。
    """

    @pytest.mark.asyncio
    async def test_trigger_follows_model_window(self):
        """未显式配置 → 预算跟随模型窗口：200K 窗口对应 170K 折叠线。"""
        deps = _make_context_info_deps(compression={}, context_window=200000)

        info = await get_session_context_info("sess-1", deps)

        assert info["context_window"] == 200000
        assert info["compress_trigger"] == 170000
        assert info["token_estimate"] == 96100
        assert info["token_estimate"] <= info["compress_trigger"], (
            "96.1K 距 200K 窗口的折叠线尚远，前端不应打「已超折叠阈值」"
        )

    @pytest.mark.asyncio
    async def test_trigger_honors_explicit_budget(self):
        """显式配置 sync_token_threshold → 窗口与阈值都用它，不被模型窗口覆盖。"""
        deps = _make_context_info_deps(
            compression={"sync_token_threshold": 128000}, context_window=200000
        )

        info = await get_session_context_info("sess-1", deps)

        assert info["context_window"] == 128000
        assert info["compress_trigger"] == 108800

    @pytest.mark.asyncio
    async def test_trigger_falls_back_when_window_unknown(self):
        """模型未配 context_window（返回 0）→ 沿用压缩配置默认预算 100K。"""
        deps = _make_context_info_deps(compression={}, context_window=0)

        info = await get_session_context_info("sess-1", deps)

        assert info["context_window"] == 100000
        assert info["compress_trigger"] == 85000


# ═══════════════════════════════════════════════════════════════════════════════
# 工作空间接口 — /api/workspaces
# ═══════════════════════════════════════════════════════════════════════════════


class TestWorkspaceEndpoints:
    """工作空间 CRUD 测试。"""

    @pytest.mark.asyncio
    async def test_list_workspaces(self, client: AsyncClient):
        """TC-WS-001: GET /api/workspaces — 返回数组。"""
        resp = await client.get("/api/workspaces")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)

    @pytest.mark.asyncio
    async def test_create_workspace_basic(self, client: AsyncClient):
        """TC-WS-002: POST /api/workspaces — 创建基础工作区。"""
        resp = await client.post(
            "/api/workspaces",
            json={
                "name": "pytest-basic-ws",
                "description": "pytest 创建的基础工作区",
                "context_facts": ["fact_a", "fact_b"],
                "is_default": False,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "workspace_id" in data
        assert data["name"] == "pytest-basic-ws"
        await client.delete(f"/api/workspaces/{data['workspace_id']}")

    @pytest.mark.asyncio
    async def test_create_workspace_with_persona(self, client: AsyncClient):
        """TC-WS-003: POST /api/workspaces — 创建含专家人设的工作区。"""
        resp = await client.post(
            "/api/workspaces",
            json={
                "name": "pytest-persona-ws",
                "expert_persona": {
                    "role_name": "Python专家",
                    "speaking_style": "专业简洁",
                    "avatar_emoji": "🐍",
                },
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "workspace_id" in data
        await client.delete(f"/api/workspaces/{data['workspace_id']}")

    @pytest.mark.asyncio
    async def test_create_duplicate_name(self, client: AsyncClient):
        """TC-WS-004: 同名工作区可创建。"""
        name = "pytest-dup-ws"
        r1 = await client.post("/api/workspaces", json={"name": name})
        r2 = await client.post("/api/workspaces", json={"name": name})
        assert r1.status_code == 200
        assert r2.status_code == 200
        id1 = r1.json()["workspace_id"]
        await client.delete(f"/api/workspaces/{id1}")

    @pytest.mark.asyncio
    async def test_update_workspace(self, client: AsyncClient):
        """TC-WS-005: PUT /api/workspaces/{id} — 更新工作区名称。"""
        r = await client.post("/api/workspaces", json={"name": "before-update"})
        ws_id = r.json()["workspace_id"]
        resp = await client.put(
            f"/api/workspaces/{ws_id}", json={"name": "after-update"}
        )
        assert resp.status_code == 200
        r2 = await client.get("/api/workspaces")
        updated = next(w for w in r2.json() if w["workspace_id"] == ws_id)
        assert updated["name"] == "after-update"
        await client.delete(f"/api/workspaces/{ws_id}")

    @pytest.mark.asyncio
    async def test_update_nonexistent_workspace(self, client: AsyncClient):
        """TC-WS-006: PUT /api/workspaces/nonexistent — 容错返回。"""
        resp = await client.put(
            "/api/workspaces/nonexistent-zzz", json={"name": "x"}
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "workspace_id" in data

    @pytest.mark.asyncio
    async def test_delete_workspace(self, client: AsyncClient):
        """TC-WS-007: DELETE /api/workspaces/{id} — 删除返回 deleted=true。"""
        r = await client.post("/api/workspaces", json={"name": "to-delete"})
        ws_id = r.json()["workspace_id"]
        resp = await client.delete(f"/api/workspaces/{ws_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("deleted") is True

    @pytest.mark.asyncio
    async def test_list_workspace_sessions_removed(self, client: AsyncClient, created_workspace: str):
        """TC-WS-008: workspace 只承担编辑操作，会话列表接口已移除。"""
        resp = await client.get(f"/api/workspaces/{created_workspace}/sessions")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_workspace_compression_mode(self, client: AsyncClient):
        """TC-WS-009: compression_mode — 创建/列表/更新往返，非法值 422。"""
        r = await client.post(
            "/api/workspaces",
            json={"name": "pytest-compression-ws", "compression_mode": "chat"},
        )
        assert r.status_code == 200
        ws_id = r.json()["workspace_id"]

        listing = await client.get("/api/workspaces")
        created = next(w for w in listing.json() if w["workspace_id"] == ws_id)
        assert created["compression_mode"] == "chat"

        resp = await client.put(
            f"/api/workspaces/{ws_id}", json={"compression_mode": "task"}
        )
        assert resp.status_code == 200
        listing = await client.get("/api/workspaces")
        updated = next(w for w in listing.json() if w["workspace_id"] == ws_id)
        assert updated["compression_mode"] == "task"

        bad = await client.post(
            "/api/workspaces",
            json={"name": "pytest-bad-mode", "compression_mode": "fancy"},
        )
        assert bad.status_code == 422

        await client.delete(f"/api/workspaces/{ws_id}")

    @pytest.mark.asyncio
    async def test_workspace_user_memory_visible(self, client: AsyncClient):
        """TC-WS-010: user_memory_visible — 普通工作区默认不可见，可开可关。"""
        r = await client.post("/api/workspaces", json={"name": "pytest-visibility-ws"})
        assert r.status_code == 200
        ws_id = r.json()["workspace_id"]

        listing = await client.get("/api/workspaces")
        created = next(w for w in listing.json() if w["workspace_id"] == ws_id)
        assert created["user_memory_visible"] is False

        resp = await client.put(
            f"/api/workspaces/{ws_id}", json={"user_memory_visible": True}
        )
        assert resp.status_code == 200
        listing = await client.get("/api/workspaces")
        updated = next(w for w in listing.json() if w["workspace_id"] == ws_id)
        assert updated["user_memory_visible"] is True

        await client.put(f"/api/workspaces/{ws_id}", json={"user_memory_visible": False})
        listing = await client.get("/api/workspaces")
        toggled = next(w for w in listing.json() if w["workspace_id"] == ws_id)
        assert toggled["user_memory_visible"] is False

        await client.delete(f"/api/workspaces/{ws_id}")

    @pytest.mark.asyncio
    async def test_system_workspace_user_memory_always_visible(self, client: AsyncClient):
        """TC-WS-011: 系统工作区恒可见，且 API 不能改写该配置（前端也不展示开关）。"""
        listing = await client.get("/api/workspaces")
        system = [w for w in listing.json() if w.get("is_system")]
        assert system, "应存在系统工作区"
        for ws in system:
            assert ws["user_memory_visible"] is True

        target = system[0]["workspace_id"]
        resp = await client.put(
            f"/api/workspaces/{target}", json={"user_memory_visible": False}
        )
        assert resp.status_code == 200
        listing = await client.get("/api/workspaces")
        after = next(w for w in listing.json() if w["workspace_id"] == target)
        assert after["user_memory_visible"] is True
