"""对运行中的服务器进行真实 HTTP API 集成测试"""
import json

import httpx
import pytest

BASE = "http://127.0.0.1:18902"


def test_live_http_api():
    try:
        httpx.get(f"{BASE}/api/system/stats", timeout=3)
    except Exception:
        pytest.skip(f"live HTTP server not running at {BASE}")

    results = {}
    failures = []

    def call(name, method, path, expected_status=200, **kwargs):
        r = getattr(httpx, method)(f"{BASE}{path}", timeout=10, **kwargs)
        try:
            data = r.json()
        except Exception:
            data = r.text[:200]
        results[name] = {"status": r.status_code, "data": data}
        if r.status_code != expected_status:
            failures.append(f"{name}: expected {expected_status}, got {r.status_code}")
        return r

    call("stats", "get", "/api/system/stats")
    call("llm_stats", "get", "/api/system/llm-stats")
    call("task_queue", "get", "/api/system/task-queue")
    call("logs", "get", "/api/system/logs?limit=3")

    call("schedules_list", "get", "/api/schedules")
    r = call(
        "schedule_create",
        "post",
        "/api/schedules",
        json={
            "name": "HTTP集成测试",
            "task_type": "recurring",
            "instruction": "测试指令",
            "cron_expression": "0 8 * * *",
            "target_channel": "web",
        },
    )
    sid = r.json().get("schedule_id", "")
    if sid:
        call("schedule_toggle", "put", f"/api/schedules/{sid}/toggle", json={"enabled": False})
        call("schedule_trigger", "post", f"/api/schedules/{sid}/trigger")
        call("schedule_runs", "get", "/api/schedules/runs?limit=5")
        call("schedule_delete", "delete", f"/api/schedules/{sid}")
    call("schedules_after", "get", "/api/schedules")

    call("config_get", "get", "/api/config")
    call("theme_get", "get", "/api/config/theme")
    call("theme_update", "put", "/api/config/theme", json={"theme": "dark"})
    call("theme_restore", "put", "/api/config/theme", json={"theme": "light"})

    call("plugins_list", "get", "/api/plugins")
    call("plugins_available", "get", "/api/plugins/available")
    call(
        "plugin_toggle_nonexist",
        "put",
        "/api/plugins/nonexist/toggle",
        json={"enabled": False},
    )

    call("channels_list", "get", "/api/channels")
    call("channels_available", "get", "/api/channels/available")

    call("workspaces_list", "get", "/api/workspaces")

    call("tasks_list", "get", "/api/tasks")
    call("tasks_running", "get", "/api/tasks?status=running")
    call("tasks_history", "get", "/api/tasks/history")

    call("memory_profile", "get", "/api/memory/profile")
    call("memory_list", "get", "/api/memory/memories")

    call("skills_list", "get", "/api/skills")
    call("tools_list", "get", "/api/tools")

    for page in [
        "",
        "/memory",
        "/channels",
        "/plugins",
        "/schedules",
        "/workspaces",
        "/capabilities",
        "/system",
        "/settings",
    ]:
        call(f"page_{page or 'index'}", "get", page)

    print(json.dumps(results, indent=2, ensure_ascii=False, default=str))
    assert not failures, "HTTP integration failures:\n" + "\n".join(failures)
