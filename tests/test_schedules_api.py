"""日程接口 API 集成测试 — 覆盖 /api/schedules

- TC-SCH-001 ~ TC-SCH-008
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient


class TestScheduleCRUD:
    """定时任务 CRUD 测试。"""

    @pytest.mark.asyncio
    async def test_list_schedules(self, client: AsyncClient):
        """TC-SCH-001: GET /api/schedules — 返回分页信封（items/total/page/page_size）。"""
        resp = await client.get("/api/schedules")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, dict)
        assert data["page"] == 1
        assert data["page_size"] == 20
        assert isinstance(data["total"], int)
        assert isinstance(data["items"], list)
        for s in data["items"]:
            assert "schedule_id" in s
            assert "name" in s
            assert "enabled" in s

    @pytest.mark.asyncio
    async def test_list_schedules_pagination_and_filter(self, client: AsyncClient):
        """TC-SCH-009: 分页不重不漏 + 服务端筛选（q / status / type）。"""
        for i in range(3):
            resp = await client.post(
                "/api/schedules",
                json={
                    "name": f"分页任务{i}",
                    "task_type": "recurring",
                    "instruction": f"测试指令{i}",
                    "cron_expression": "0 8 * * *",
                    "target_channel": "web",
                },
            )
            assert resp.status_code == 200

        page1 = (await client.get("/api/schedules", params={"page": 1, "page_size": 2})).json()
        assert page1["total"] == 3
        assert len(page1["items"]) == 2
        page2 = (await client.get("/api/schedules", params={"page": 2, "page_size": 2})).json()
        assert len(page2["items"]) == 1
        ids = {s["schedule_id"] for s in page1["items"]}
        ids |= {s["schedule_id"] for s in page2["items"]}
        assert len(ids) == 3  # 两页无重叠

        # 关键词命中 name / instruction
        hit = (await client.get("/api/schedules", params={"q": "分页任务1"})).json()
        assert hit["total"] == 1
        assert hit["items"][0]["name"] == "分页任务1"

        # 类型/状态筛选
        assert (await client.get("/api/schedules", params={"type": "once"})).json()["total"] == 0
        recurring = (await client.get("/api/schedules", params={"type": "recurring"})).json()
        assert recurring["total"] == 3
        disabled = (await client.get("/api/schedules", params={"status": "disabled"})).json()
        assert disabled["total"] == 0

    @pytest.mark.asyncio
    async def test_create_recurring_schedule(self, client: AsyncClient):
        """TC-SCH-002: POST /api/schedules — 创建 recurring 定时任务。"""
        resp = await client.post(
            "/api/schedules",
            json={
                "name": "pytest-早安问候",
                "task_type": "recurring",
                "instruction": "每天早上说早安",
                "cron_expression": "0 8 * * *",
                "enabled": False,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "schedule_id" in data
        assert data["name"] == "pytest-早安问候"
        # 清理
        sid = data["schedule_id"]
        await client.delete(f"/api/schedules/{sid}")

    @pytest.mark.asyncio
    async def test_create_once_schedule(self, client: AsyncClient):
        """TC-SCH-003: POST /api/schedules — 创建 once 定时任务。"""
        resp = await client.post(
            "/api/schedules",
            json={
                "name": "pytest-一次性提醒",
                "task_type": "once",
                "instruction": "一次性测试",
                "run_at": "2027-12-01T10:00:00",
                "enabled": False,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "schedule_id" in data
        # 清理
        await client.delete(f"/api/schedules/{data['schedule_id']}")

    @pytest.mark.asyncio
    async def test_update_schedule(self, client: AsyncClient):
        """TC-SCH-004: PUT /api/schedules/{id} — 更新名称和状态。"""
        # 先创建
        r = await client.post(
            "/api/schedules",
            json={
                "name": "pytest-before-update",
                "task_type": "recurring",
                "instruction": "原始指令",
                "cron_expression": "0 9 * * *",
                "enabled": False,
            },
        )
        sid = r.json()["schedule_id"]

        resp = await client.put(
            f"/api/schedules/{sid}",
            json={"name": "pytest-after-update", "enabled": False},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "pytest-after-update"

        # 清理
        await client.delete(f"/api/schedules/{sid}")

    @pytest.mark.asyncio
    async def test_toggle_schedule(self, client: AsyncClient):
        """TC-SCH-005: PUT /api/schedules/{id}/toggle — 切换启用状态。"""
        r = await client.post(
            "/api/schedules",
            json={
                "name": "pytest-toggle-test",
                "task_type": "recurring",
                "instruction": "toggle test",
                "cron_expression": "0 10 * * *",
                "enabled": True,
            },
        )
        sid = r.json()["schedule_id"]

        # 切换为 disabled
        resp = await client.put(f"/api/schedules/{sid}/toggle")
        assert resp.status_code == 200
        data = resp.json()
        assert data["enabled"] is False

        # 再次切换为 enabled
        resp2 = await client.put(f"/api/schedules/{sid}/toggle")
        assert resp2.json()["enabled"] is True

        # 清理
        await client.delete(f"/api/schedules/{sid}")

    @pytest.mark.asyncio
    async def test_trigger_schedule(self, client: AsyncClient):
        """TC-SCH-006: POST /api/schedules/{id}/trigger — 立即触发。"""
        r = await client.post(
            "/api/schedules",
            json={
                "name": "pytest-trigger-test",
                "task_type": "recurring",
                "instruction": "trigger me",
                "cron_expression": "0 22 * * *",
                "enabled": False,
            },
        )
        sid = r.json()["schedule_id"]

        resp = await client.post(f"/api/schedules/{sid}/trigger")
        assert resp.status_code == 200
        data = resp.json()
        assert "triggered" in data

        # 清理
        await client.delete(f"/api/schedules/{sid}")

    @pytest.mark.asyncio
    async def test_delete_schedule(self, client: AsyncClient):
        """TC-SCH-007: DELETE /api/schedules/{id} — 删除返回 deleted=true。"""
        r = await client.post(
            "/api/schedules",
            json={
                "name": "pytest-to-delete-sch",
                "task_type": "recurring",
                "instruction": "delete me",
                "cron_expression": "0 23 * * *",
                "enabled": False,
            },
        )
        sid = r.json()["schedule_id"]
        resp = await client.delete(f"/api/schedules/{sid}")
        assert resp.status_code == 200
        assert resp.json().get("deleted") is True

    @pytest.mark.asyncio
    async def test_get_schedule_runs(self, client: AsyncClient):
        """TC-SCH-008: GET /api/schedules/runs — 返回执行记录数组（倒序游标分页）。"""
        resp = await client.get("/api/schedules/runs?limit=20")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
