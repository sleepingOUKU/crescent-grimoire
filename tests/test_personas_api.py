"""Persona 路由测试 — 覆盖 CRUD、激活切换、AI 生成、列表排序。

设计文档: 项目审查问题改进方案 §8.2
"""

import json
import os
import tempfile

import pytest
from httpx import ASGITransport, AsyncClient


@pytest.fixture
def persona_app():
    """创建带临时配置的 CrescentApp。"""
    from crescent.main import CrescentApp

    config = {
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
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=4)
        config_path = f.name
    app = CrescentApp(config_path=config_path)
    app.initialize()
    yield app
    os.unlink(config_path)


@pytest.fixture
async def persona_client(persona_app):
    """创建 Persona 测试用 AsyncClient。"""
    transport = ASGITransport(app=persona_app._app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


class TestPersonaList:
    @pytest.mark.asyncio
    async def test_list_personas_returns_array(self, persona_client):
        resp = await persona_client.get("/api/personas")
        assert resp.status_code == 200
        data = resp.json()
        assert "personas" in data
        assert "total" in data
        assert isinstance(data["personas"], list)

    @pytest.mark.asyncio
    async def test_list_personas_item_fields(self, persona_client):
        resp = await persona_client.get("/api/personas")
        assert resp.status_code == 200
        for item in resp.json()["personas"]:
            assert "id" in item
            assert "name" in item


class TestPersonaCRUD:
    @pytest.mark.asyncio
    async def test_create_persona(self, persona_client):
        resp = await persona_client.post(
            "/api/personas", json={"name": "测试人设", "content": "# 测试\n测试内容"}
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "测试人设"
        assert "id" in data
        await persona_client.delete(f"/api/personas/{data['id']}")

    @pytest.mark.asyncio
    async def test_create_persona_empty_name(self, persona_client):
        resp = await persona_client.post("/api/personas", json={"name": "", "content": "x"})
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_get_persona_detail(self, persona_client):
        r = await persona_client.post(
            "/api/personas", json={"name": "详情", "content": "# 详情\n内容"}
        )
        pid = r.json()["id"]
        resp = await persona_client.get(f"/api/personas/{pid}")
        assert resp.status_code == 200
        assert resp.json()["name"] == "详情"
        await persona_client.delete(f"/api/personas/{pid}")

    @pytest.mark.asyncio
    async def test_get_nonexistent_persona(self, persona_client):
        resp = await persona_client.get("/api/personas/nonexistent-xyz")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_update_persona(self, persona_client):
        r1 = await persona_client.post(
            "/api/personas", json={"name": "原始", "content": "# 原始\n内容"}
        )
        r2 = await persona_client.post(
            "/api/personas", json={"name": "占位", "content": "# 占位\n内容"}
        )
        pid = r1.json()["id"]
        resp = await persona_client.put(
            f"/api/personas/{pid}", json={"name": "更新", "content": "# 更新\n内容"}
        )
        assert resp.status_code == 200
        assert resp.json()["name"] == "更新"
        await persona_client.delete(f"/api/personas/{pid}")
        await persona_client.delete(f"/api/personas/{r2.json()['id']}")

    @pytest.mark.asyncio
    async def test_delete_persona(self, persona_client):
        r1 = await persona_client.post(
            "/api/personas", json={"name": "待删", "content": "# 待删\n内容"}
        )
        r2 = await persona_client.post(
            "/api/personas", json={"name": "保留", "content": "# 保留\n内容"}
        )
        pid = r1.json()["id"]
        resp = await persona_client.delete(f"/api/personas/{pid}")
        assert resp.status_code == 200
        assert resp.json().get("success") is True
        await persona_client.delete(f"/api/personas/{r2.json()['id']}")

    @pytest.mark.asyncio
    async def test_create_persona_is_default_always_false(self, persona_client):
        """新建人设的 is_default 始终为 False。"""
        resp = await persona_client.post(
            "/api/personas", json={"name": "非默认", "content": "# 非默认\n内容"}
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["is_default"] is False
        await persona_client.delete(f"/api/personas/{data['id']}")

    @pytest.mark.asyncio
    async def test_delete_default_persona_forbidden(self, persona_client):
        """内置默认人设 persona-default 不允许删除。"""
        resp = await persona_client.delete("/api/personas/persona-default")
        assert resp.status_code == 400
        assert "默认人设不允许删除" in resp.json()["detail"]
        # 确认文件仍存在
        from crescent.storage.persona_storage import get_persona_storage

        storage = get_persona_storage()
        persona = await storage.get_persona("persona-default")
        assert persona is not None


class TestPersonaActivation:
    @pytest.mark.asyncio
    async def test_activate_persona(self, persona_client):
        r1 = await persona_client.post(
            "/api/personas", json={"name": "A", "content": "# A\nA"}
        )
        r2 = await persona_client.post(
            "/api/personas", json={"name": "B", "content": "# B\nB"}
        )
        id_b = r2.json()["id"]
        resp = await persona_client.post(f"/api/personas/{id_b}/activate")
        assert resp.status_code == 200
        assert resp.json()["success"] is True
        await persona_client.delete(f"/api/personas/{r1.json()['id']}")
        await persona_client.delete(f"/api/personas/{id_b}")

    @pytest.mark.asyncio
    async def test_activate_does_not_modify_persona_file(self, persona_client):
        """激活仅修改配置中的 current_persona_id，不修改人设文件的 is_default。"""
        r = await persona_client.post(
            "/api/personas", json={"name": "激活测试", "content": "# 激活测试\n内容"}
        )
        pid = r.json()["id"]
        try:
            resp = await persona_client.post(f"/api/personas/{pid}/activate")
            assert resp.status_code == 200
            # 激活后该人设的 is_default 仍为 False（文件未被修改）
            detail = await persona_client.get(f"/api/personas/{pid}")
            assert detail.json()["is_default"] is False
            # 当前激活人设为该人设（配置已更新）
            active = await persona_client.get("/api/personas/active")
            assert active.json()["id"] == pid
        finally:
            await persona_client.delete(f"/api/personas/{pid}")
            # 恢复激活到内置默认人设
            await persona_client.post("/api/personas/persona-default/activate")

    @pytest.mark.asyncio
    async def test_activate_nonexistent(self, persona_client):
        resp = await persona_client.post("/api/personas/nonexistent/activate")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_get_active_persona(self, persona_client):
        resp = await persona_client.get("/api/personas/active")
        assert resp.status_code in (200, 404)
        if resp.status_code == 200:
            data = resp.json()
            assert "id" in data
            assert "name" in data


class TestPersonaGeneration:
    @pytest.mark.asyncio
    async def test_generate_persona(self, persona_client):
        try:
            resp = await persona_client.post(
                "/api/personas/generate", json={"description": "温柔的老师"}
            )
            if resp.status_code == 502:
                pytest.skip("LLM 不可用")
            assert resp.status_code == 200
            assert "content" in resp.json()
        except Exception as e:
            if "provider" in str(e).lower():
                pytest.skip("LLM 不可用")
            raise

    @pytest.mark.asyncio
    async def test_generate_empty_description(self, persona_client):
        resp = await persona_client.post("/api/personas/generate", json={"description": ""})
        assert resp.status_code == 422


class TestUnifiedErrorFormat:
    """统一错误响应格式测试：所有错误均为 {"error", "detail", "trace_id"}。

    前端提示优先展示 detail，见 web/app.py _setup_exception_handlers。
    """

    @pytest.mark.asyncio
    async def test_404_error_format(self, persona_client):
        resp = await persona_client.get("/api/personas/nonexistent-xyz")
        assert resp.status_code == 404
        data = resp.json()
        assert isinstance(data.get("detail"), str) and data["detail"]
        assert "error" in data
        assert "trace_id" in data

    @pytest.mark.asyncio
    async def test_422_error_format(self, persona_client):
        resp = await persona_client.post("/api/personas", json={"name": "", "content": "x"})
        assert resp.status_code == 422
        data = resp.json()
        # 校验失败也应是可读字符串 detail，而非 FastAPI 默认的 loc/msg 数组
        assert isinstance(data.get("detail"), str) and data["detail"]
        assert "trace_id" in data

    @pytest.mark.asyncio
    async def test_delete_last_persona_400_with_detail(self, persona_client, monkeypatch):
        from crescent.storage.persona_storage import DEFAULT_PERSONA_ID, get_persona_storage

        storage = get_persona_storage()
        personas = await storage.list_personas()
        # 选一个非内置默认人设的对象，避免命中"默认人设不允许删除"的前置校验
        target = next((p for p in personas if p.id != DEFAULT_PERSONA_ID), None)
        if target is None:
            pytest.skip("测试环境缺少非默认人设")

        # mock 列表仅剩一个，触发"不能删除最后一个人设"校验，不真实删除数据
        async def _only_one():
            return [target]

        monkeypatch.setattr(storage, "list_personas", _only_one)

        resp = await persona_client.delete(f"/api/personas/{target.id}")
        assert resp.status_code == 400
        data = resp.json()
        assert "不能删除最后一个人设" in data["detail"]
        assert data["error"] == data["detail"]
        assert "trace_id" in data
