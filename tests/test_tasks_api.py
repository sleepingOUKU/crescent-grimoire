"""任务接口 API 集成测试 — 覆盖 /api/tasks

- TC-TASK-001 ~ TC-TASK-009
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient


class TestTaskList:
    """任务列表 & 筛选测试。"""

    @pytest.mark.asyncio
    async def test_list_tasks(self, client: AsyncClient):
        """TC-TASK-001: GET /api/tasks — 返回数组，每个元素含 task_id/description/status。"""
        resp = await client.get("/api/tasks")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        for t in data:
            assert "task_id" in t
            assert "description" in t
            assert "status" in t

    @pytest.mark.asyncio
    async def test_list_tasks_filter_by_status(self, client: AsyncClient):
        """TC-TASK-002: GET /api/tasks?status=completed — 按状态筛选。"""
        resp = await client.get("/api/tasks?status=completed")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        for t in data:
            assert t.get("status") == "completed"

    @pytest.mark.asyncio
    async def test_list_running_tasks(self, client: AsyncClient):
        """TC-TASK-003: GET /api/tasks/running — 返回运行中任务数组。"""
        resp = await client.get("/api/tasks/running")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        for t in data:
            assert "task_id" in t
            assert "current_loop" in t
            assert "started_at" in t

    @pytest.mark.asyncio
    async def test_task_history(self, client: AsyncClient):
        """TC-TASK-004: GET /api/tasks/history — 返回已完成/失败/取消的任务。"""
        resp = await client.get("/api/tasks/history?limit=10")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        terminal_statuses = {"completed", "failed", "cancelled"}
        for t in data:
            assert t.get("status") in terminal_statuses, (
                f"历史任务不应包含状态 {t.get('status')}"
            )

    @pytest.mark.asyncio
    async def test_task_history_filter_by_session(self, client: AsyncClient):
        """TC-TASK-005: GET /api/tasks/history?session_id=xxx — 按会话筛选。"""
        resp = await client.get("/api/tasks/history?session_id=nonexistent-xxxx")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        # 不存在的 session 应返回空列表
        assert len(data) == 0

    @pytest.mark.asyncio
    async def test_task_history_paginated(self, client: AsyncClient):
        """GET /api/tasks/history?page=1 — 返回分页对象，total 为过滤后全量条数（不被 limit 截断）。"""
        resp = await client.get("/api/tasks/history?page=1&page_size=10")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, dict)
        assert data["page"] == 1
        assert data["page_size"] == 10
        assert isinstance(data["items"], list)
        assert data["total"] >= len(data["items"])
        terminal_statuses = {"completed", "failed", "cancelled"}
        for t in data["items"]:
            assert t.get("status") in terminal_statuses
            assert "session_id" in t
            assert "workspace_id" in t


class TestTaskDetail:
    """任务详情 & 取消测试。"""

    @pytest.mark.asyncio
    async def test_get_task_detail(self, client: AsyncClient):
        """TC-TASK-006: GET /api/tasks/{id} — 含 agent_loops 的详情。"""
        # 先获取任务列表
        r = await client.get("/api/tasks")
        tasks = r.json()
        if not tasks:
            pytest.skip("无可用任务数据，跳过详情测试")
        task_id = tasks[0]["task_id"]

        resp = await client.get(f"/api/tasks/{task_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert "task_id" in data
        assert "agent_loops" in data
        assert "session_id" in data

    @pytest.mark.asyncio
    async def test_get_task_detail_not_found(self, client: AsyncClient):
        """TC-TASK-007: GET /api/tasks/nonexistent — 返回 404。"""
        resp = await client.get("/api/tasks/nonexistent-task-zzzz")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_cancel_task(self, client: AsyncClient):
        """TC-TASK-008: POST /api/tasks/{id}/cancel — 已完成/非运行中任务返回 404。"""
        r = await client.get("/api/tasks")
        tasks = r.json()
        if not tasks:
            pytest.skip("无可用任务数据，跳过取消测试")
        task_id = tasks[0]["task_id"]
        resp = await client.post(f"/api/tasks/{task_id}/cancel")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_cancel_nonexistent_task(self, client: AsyncClient):
        """TC-TASK-009: POST /api/tasks/nonexistent/cancel — 返回 404。"""
        resp = await client.post("/api/tasks/nonexistent-zzz/cancel")
        assert resp.status_code == 404
