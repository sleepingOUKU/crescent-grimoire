"""记忆 API 集成测试 — 覆盖 /api/memory

- TC-MEM-001 ~ TC-MEM-012
"""

from __future__ import annotations

from datetime import datetime

import pytest
from httpx import AsyncClient

# ═══════════════════════════════════════════════════════════════════════════════
# 记忆 CRUD — /api/memory/memories
# ═══════════════════════════════════════════════════════════════════════════════


class TestMemoryCRUD:
    """记忆条目 CRUD 测试。"""

    @pytest.mark.asyncio
    async def test_list_memories(self, client: AsyncClient):
        """TC-MEM-001: GET /api/memory/memories — 返回分页对象，元素含必要字段。"""
        resp = await client.get("/api/memory/memories")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, dict)
        assert "items" in data
        assert "total" in data
        for item in data["items"]:
            assert "id" in item
            assert "content" in item
            assert "type" in item
            assert "tags" in item

    @pytest.mark.asyncio
    async def test_list_memories_filter_by_type(self, client: AsyncClient):
        """TC-MEM-002: GET /api/memory/memories?type=preference — 按类型过滤。"""
        resp = await client.get("/api/memory/memories?type=preference")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, dict)
        for item in data["items"]:
            assert item.get("type") == "preference"

    @pytest.mark.asyncio
    async def test_list_memories_search(self, client: AsyncClient):
        """TC-MEM-003: GET /api/memory/memories?q=xxx — 搜索过滤。"""
        resp = await client.get("/api/memory/memories?q=nonexistent_xyz")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, dict)
        assert data["items"] == []

    @pytest.mark.asyncio
    async def test_list_memories_filter_by_date(self, client: AsyncClient):
        """GET /api/memory/memories?start_date=&end_date= — 按天过滤（含边界）。"""
        resp = await client.post(
            "/api/memory/memories",
            json={"type": "fact", "tags": ["date_probe"], "value": "按天过滤探针记忆"},
        )
        assert resp.status_code == 200
        today = datetime.now().strftime("%Y-%m-%d")

        # 当天范围能查到刚创建的记忆
        resp = await client.get(
            f"/api/memory/memories?q=date_probe&start_date={today}&end_date={today}"
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] >= 1
        assert all(item["created_at"][:10] == today for item in data["items"])

        # 旧日期范围查不到刚创建的记忆
        resp = await client.get(
            "/api/memory/memories?q=date_probe&start_date=2000-01-01&end_date=2000-01-02"
        )
        assert resp.status_code == 200
        assert resp.json()["items"] == []

    @pytest.mark.asyncio
    async def test_list_memories_invalid_date(self, client: AsyncClient):
        """GET /api/memory/memories?start_date=非法格式 — 返回 400。"""
        resp = await client.get("/api/memory/memories?start_date=2026/09/30")
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_list_memories_start_after_end(self, client: AsyncClient):
        """GET /api/memory/memories — start_date 晚于 end_date 返回 400。"""
        resp = await client.get("/api/memory/memories?start_date=2026-09-30&end_date=2026-09-01")
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_create_memory(self, client: AsyncClient):
        """TC-MEM-004: POST /api/memory/memories — 添加记忆返回 created=true，key 自动生成。"""
        resp = await client.post(
            "/api/memory/memories",
            json={
                "type": "fact",
                "tags": ["favorite_color"],
                "value": "蓝色",
                "importance": 4,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("created") is True
        assert data.get("key", "").startswith("mem_")  # 自动生成唯一标识
        assert data.get("scope") == "user"

    @pytest.mark.asyncio
    async def test_create_memory_invalid_importance(self, client: AsyncClient):
        """TC-MEM-005: POST /api/memory/memories — importance 超范围返回 422。"""
        resp = await client.post(
            "/api/memory/memories",
            json={
                "type": "fact",
                "value": "x",
                "importance": 10,  # 超出 1-5 范围
            },
        )
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_create_workspace_memory_requires_workspace_id(self, client: AsyncClient):
        """TC-MEM-006: POST /api/memory/memories — workspace 级记忆必须指定 workspace_id。"""
        resp = await client.post(
            "/api/memory/memories",
            json={"type": "fact", "value": "x", "scope": "workspace"},
        )
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_update_memory(self, client: AsyncClient):
        """TC-MEM-007: PUT /api/memory/memories/{id} — 编辑记忆。"""
        # 先创建
        r = await client.post(
            "/api/memory/memories",
            json={"type": "fact", "value": "原始值", "importance": 3},
        )
        assert r.status_code == 200
        mem_id = r.json()["key"]

        # 编辑
        resp = await client.put(
            f"/api/memory/memories/{mem_id}",
            json={"value": "已更新的值", "importance": 5},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("updated") is True

    @pytest.mark.asyncio
    async def test_revive_archived_memory(self, client: AsyncClient, app_with_config):
        """PUT status=active 复活归档条目（25 号方案 §9.5「用户显式复活」）。"""
        storage = app_with_config._components["storage_manager"]
        r = await client.post(
            "/api/memory/memories",
            json={"type": "fact", "value": "会归档的记忆", "importance": 2},
        )
        mem_id = r.json()["key"]

        # 模拟定时结算的归档结果（归档 = 不永久删除）
        await storage.archive_memory_entries([mem_id], "decayed")
        archived = await client.get("/api/memory/memories", params={"status": "archived"})
        item = next(i for i in archived.json()["items"] if i["id"] == mem_id)
        assert item["status"] == "archived"
        assert item["invalidated_at"]

        # 复活
        resp = await client.put(f"/api/memory/memories/{mem_id}", json={"status": "active"})
        assert resp.status_code == 200
        assert resp.json().get("updated") is True

        active = await client.get("/api/memory/memories", params={"status": "active"})
        revived = next(i for i in active.json()["items"] if i["id"] == mem_id)
        assert revived["status"] == "active"
        assert not revived["invalidated_at"]  # 失效痕迹已清空
        assert revived["invalidate_reason"] == ""

    @pytest.mark.asyncio
    async def test_update_status_rejects_deleted(self, client: AsyncClient):
        """status 只允许 active / archived，deleted 走删除接口。"""
        r = await client.post("/api/memory/memories", json={"type": "fact", "value": "x"})
        mem_id = r.json()["key"]

        resp = await client.put(f"/api/memory/memories/{mem_id}", json={"status": "deleted"})
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_list_exposes_fact_kind_and_evidence(self, client: AsyncClient, app_with_config):
        """v2 语义字段要能被前端看到（审查 M5）。"""
        storage = app_with_config._components["storage_manager"]
        r = await client.post("/api/memory/memories", json={"type": "fact", "value": "喝咖啡"})
        mem_id = r.json()["key"]
        await storage.update_memory_entry(
            "default", mem_id, {"fact_kind": "event", "evidence_count": 3}
        )

        resp = await client.get("/api/memory/memories")

        item = next(i for i in resp.json()["items"] if i["id"] == mem_id)
        assert item["fact_kind"] == "event"
        assert item["evidence_count"] == 3

    @pytest.mark.asyncio
    async def test_update_type_clears_fact_kind(self, client: AsyncClient, app_with_config):
        """改成非 fact 类型时 `fact_kind` 必须清空，否则「事件型」判据继续生效（审查 M5）。"""
        storage = app_with_config._components["storage_manager"]
        r = await client.post("/api/memory/memories", json={"type": "fact", "value": "喝咖啡"})
        mem_id = r.json()["key"]
        await storage.update_memory_entry("default", mem_id, {"fact_kind": "event"})

        resp = await client.put(f"/api/memory/memories/{mem_id}", json={"type": "preference"})
        assert resp.status_code == 200

        listing = await client.get("/api/memory/memories")
        item = next(i for i in listing.json()["items"] if i["id"] == mem_id)
        assert item["type"] == "preference"
        assert item["fact_kind"] == ""

    @pytest.mark.asyncio
    async def test_create_rejects_invalid_date(self, client: AsyncClient):
        """日期入口校验：宽松字符串会让时效比较静默失效（docs 25 §11.2 #3）。"""
        resp = await client.post(
            "/api/memory/memories",
            json={"type": "fact", "value": "x", "occurred_at": "2026/10/14"},
        )

        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_create_keeps_valid_until(self, client: AsyncClient):
        """创建接口要能写入有效期（此前只声明了 occurred_at）。"""
        resp = await client.post(
            "/api/memory/memories",
            json={"type": "fact", "value": "限时活动", "valid_until": "2026-12-31"},
        )
        mem_id = resp.json()["key"]

        listing = await client.get("/api/memory/memories")
        item = next(i for i in listing.json()["items"] if i["id"] == mem_id)
        assert item["valid_until"] == "2026-12-31"

    @pytest.mark.asyncio
    async def test_update_clears_date_with_empty_value(self, client: AsyncClient):
        """传空串 / null = 清空日期（按字段是否提供判断，否则前端清不掉已填日期）。"""
        created = await client.post(
            "/api/memory/memories",
            json={"type": "fact", "value": "x", "occurred_at": "2026-10-01"},
        )
        mem_id = created.json()["key"]

        resp = await client.put(f"/api/memory/memories/{mem_id}", json={"occurred_at": ""})
        assert resp.status_code == 200

        listing = await client.get("/api/memory/memories")
        item = next(i for i in listing.json()["items"] if i["id"] == mem_id)
        assert item["occurred_at"] == ""

    @pytest.mark.asyncio
    async def test_update_nonexistent_memory(self, client: AsyncClient):
        """TC-MEM-008: PUT /api/memory/memories/999 — 返回 404。"""
        resp = await client.put(
            "/api/memory/memories/999",
            json={"value": "x"},
        )
        assert resp.status_code == 404
        data = resp.json()
        assert "detail" in data

    @pytest.mark.asyncio
    async def test_delete_memory(self, client: AsyncClient):
        """TC-MEM-009: DELETE /api/memory/memories/{id} — 删除返回 deleted=true。"""
        # 先创建
        r = await client.post(
            "/api/memory/memories",
            json={"type": "fact", "value": "待删除", "importance": 2},
        )
        assert r.status_code == 200
        mem_id = r.json()["key"]

        resp = await client.delete(f"/api/memory/memories/{mem_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("deleted") is True


# ═══════════════════════════════════════════════════════════════════════════════
# 会话历史 — /api/memory/sessions
# ═══════════════════════════════════════════════════════════════════════════════


class TestMemorySessions:
    """内存模块中会话历史接口测试（会话级分页契约）。"""

    @pytest.mark.asyncio
    async def test_list_sessions_paginated(self, client: AsyncClient):
        """TC-MEM-010: GET /api/memory/sessions — 返回分页对象，元素为会话级字段。"""
        resp = await client.get("/api/memory/sessions")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, dict)
        assert "items" in data
        assert "total" in data
        assert data["page"] == 1
        assert data["page_size"] == 10
        assert isinstance(data["items"], list)
        for s in data["items"]:
            assert "session_id" in s
            assert "title" in s
            assert "message_count" in s
            assert "last_active" in s
            assert "session_type" in s
            assert "workspace_name" in s

    @pytest.mark.asyncio
    async def test_list_sessions_page_size_capped(self, client: AsyncClient):
        """TC-MEM-011: GET /api/memory/sessions?page_size=999 — page_size 上限 50。"""
        resp = await client.get("/api/memory/sessions?page=1&page_size=999")
        assert resp.status_code == 200
        data = resp.json()
        assert data["page_size"] == 50
        assert len(data["items"]) <= 50
        assert data["total"] >= len(data["items"])

    @pytest.mark.asyncio
    async def test_memory_level_delete_removed(self, client: AsyncClient, created_session: str):
        """TC-MEM-012: 会话删除已收敛到 /api/conversation/sessions/{id}，内存路由不再提供删除。"""
        resp = await client.delete(f"/api/memory/sessions/{created_session}")
        assert resp.status_code in (404, 405)
