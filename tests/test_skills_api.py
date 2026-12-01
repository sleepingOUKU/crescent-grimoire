"""技能接口 API 集成测试 — 覆盖 /api/skills

- TC-SKILL-001 ~ TC-SKILL-009
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient


class TestSkillList:
    """技能列表 & 过滤测试。"""

    @pytest.mark.asyncio
    async def test_list_skills(self, client: AsyncClient):
        """TC-SKILL-001: GET /api/skills — 返回数组，每个元素含必要字段。"""
        resp = await client.get("/api/skills")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        for s in data:
            assert "id" in s
            assert "name" in s
            assert "title" in s
            assert "trigger_types" in s
            assert "enabled" in s

    @pytest.mark.asyncio
    async def test_list_skills_filter_trigger(self, client: AsyncClient):
        """TC-SKILL-002: GET /api/skills?trigger=user_command — 按触发方式过滤。"""
        resp = await client.get("/api/skills?trigger=user_command")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        for s in data:
            assert "user_command" in s.get("trigger_types", [])


class TestSkillDetail:
    """技能详情测试。"""

    @pytest.mark.asyncio
    async def test_get_skill_detail(self, client: AsyncClient):
        """TC-SKILL-003: GET /api/skills/{name} — 含 content 等详细字段。"""
        # 先获取列表找出一个技能
        r = await client.get("/api/skills")
        skills = r.json()
        if not skills:
            pytest.skip("无可用技能数据，跳过详情测试")
        name = skills[0]["name"]

        resp = await client.get(f"/api/skills/{name}")
        assert resp.status_code == 200
        data = resp.json()
        assert "name" in data
        # content / required_tools / applicable_tasks 至少有一个存在
        assert any(k in data for k in ("content", "required_tools", "applicable_tasks"))

    @pytest.mark.asyncio
    async def test_get_skill_not_found(self, client: AsyncClient):
        """TC-SKILL-004: GET /api/skills/nonexistent — 返回 404。"""
        resp = await client.get("/api/skills/nonexistent-skill-zzz")
        assert resp.status_code == 404
        data = resp.json()
        assert "detail" in data


class TestSkillCRUD:
    """技能 CRUD & 导入测试。"""

    @pytest.mark.asyncio
    async def test_toggle_skill(self, client: AsyncClient):
        """TC-SKILL-005: PUT /api/skills/{name}/toggle — 启用/禁用。"""
        r = await client.get("/api/skills")
        skills = r.json()
        if not skills:
            pytest.skip("无可用技能，跳过 toggle 测试")
        name = skills[0]["name"]

        resp = await client.put(
            f"/api/skills/{name}/toggle", json={"enabled": False}
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("enabled") is False

        # 恢复
        await client.put(f"/api/skills/{name}/toggle", json={"enabled": True})

    @pytest.mark.asyncio
    async def test_create_skill(self, client: AsyncClient):
        """TC-SKILL-006: POST /api/skills — 创建技能返回成功。"""
        resp = await client.post(
            "/api/skills",
            json={
                "name": "pytest-test-skill",
                "title": "Pytest 测试技能",
                "description": "由测试创建的技能",
                "content": "# 测试内容",
                "trigger_types": ["user_command"],
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("message") == "创建成功"
        # 清理
        await client.delete("/api/skills/pytest-test-skill")

    @pytest.mark.asyncio
    async def test_create_duplicate_skill(self, client: AsyncClient):
        """TC-SKILL-007: 创建重名技能应返回 409。"""
        name = "pytest-dup-skill"
        # 清理历史残留，保证从干净状态开始
        await client.delete(f"/api/skills/{name}")

        # 第一次创建
        r1 = await client.post(
            "/api/skills",
            json={"name": name, "title": "dup", "content": "# test"},
        )
        assert r1.status_code == 200

        # 第二次创建（重名）
        resp = await client.post(
            "/api/skills",
            json={"name": name, "title": "dup2", "content": "# test2"},
        )
        assert resp.status_code == 409
        data = resp.json()
        assert "detail" in data
        # 清理
        await client.delete(f"/api/skills/{name}")

    @pytest.mark.asyncio
    async def test_delete_skill(self, client: AsyncClient):
        """TC-SKILL-009: DELETE /api/skills/{name} — 删除返回成功。"""
        # 先创建
        await client.post(
            "/api/skills",
            json={
                "name": "pytest-to-delete",
                "title": "待删除",
                "content": "# delete me",
            },
        )
        resp = await client.delete("/api/skills/pytest-to-delete")
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("message") == "删除成功"
