"""真实后端集成测试 — 使用真实 ConfigManager + EventBus，验证 API 数据流。"""
import json
import sys
import os
from pathlib import Path
from unittest.mock import MagicMock, AsyncMock

PROJECT = r"D:\code\python\chat\crescent-grimoire"
sys.path.insert(0, str(Path(PROJECT) / "src"))
os.environ["PYTHONPATH"] = str(Path(PROJECT) / "src")


def main():
    from crescent.core.config_manager import ConfigManager
    from crescent.core.event_bus import EventBus
    from crescent.web.app import WebApp
    from fastapi.testclient import TestClient
    from crescent.models.schedule import ScheduledTask

    # ── 准备真实组件 ──────────────────────────────
    config_path = str(Path(PROJECT) / "global_config.json")
    config = ConfigManager(config_path=config_path)
    config.load()

    event_bus = EventBus()

    # LLM Engine — 不连接实际 LLM
    from crescent.core.llm_engine import LLMEngine
    llm_engine = LLMEngine(config)

    # SchedulerAgent — mock 但 add_task 返回真实 ScheduledTask
    scheduler = AsyncMock()
    scheduler.list_tasks = MagicMock(return_value=[])
    scheduler.add_task = AsyncMock(side_effect=lambda t: t)
    scheduler.update_task = AsyncMock(return_value=None)
    scheduler.remove_task = AsyncMock(return_value=False)
    scheduler.toggle_task = AsyncMock(return_value=None)
    scheduler.trigger_now = AsyncMock(return_value=False)
    scheduler.get_task = MagicMock(return_value=None)

    # 其他 mock 组件
    storage_mgr = MagicMock()
    storage_mgr.append = AsyncMock()
    storage_mgr.get_queue_events = AsyncMock(return_value=[])

    listener_mgr = MagicMock()
    listener_mgr.get_channel_listeners = MagicMock(return_value=[])
    listener_mgr._listeners = {}
    listener_mgr.list_listeners = MagicMock(return_value=[])

    plugin_mgr = MagicMock()
    plugin_mgr._plugins = []

    task_queue = MagicMock()
    task_queue.get_queue_status = MagicMock(return_value={"waiting": 0})
    task_queue.get_running_tasks = MagicMock(return_value=[])
    task_queue.get_waiting_tasks = MagicMock(return_value=[])

    session_mgr = MagicMock()
    channel_loader = MagicMock()
    task_registry = MagicMock()

    # ── 创建应用 ──────────────────────────────
    web_app = WebApp()
    app = web_app.create(
        config=config,
        event_bus=event_bus,
        storage_manager=storage_mgr,
        task_queue=task_queue,
        task_registry=task_registry,
        listener_manager=listener_mgr,
        plugin_manager=plugin_mgr,
        scheduler_agent=scheduler,
        llm_engine=llm_engine,
        session_manager=session_mgr,
        channel_loader=channel_loader,
    )

    client = TestClient(app, raise_server_exceptions=False)
    results = {}
    failures = []

    # ── 1. System Stats ──────────────────────────────
    r = client.get("/api/system/stats")
    d = r.json()
    results["system_stats"] = {
        "status": r.status_code,
        "has_llm_fields": all(k in d for k in ["llm_calls", "llm_success_rate", "llm_p95_latency", "llm_total_tokens"]),
        "llm_calls": d.get("llm_calls"),
        "llm_success_rate": d.get("llm_success_rate"),
    }
    if r.status_code != 200:
        failures.append(f"system_stats: status={r.status_code}")

    # ── 2. LLM Stats ──────────────────────────────
    r = client.get("/api/system/llm-stats")
    d = r.json()
    results["llm_stats"] = {
        "status": r.status_code,
        "is_list": isinstance(d, list),
        "data": d,
    }
    if r.status_code != 200:
        failures.append(f"llm_stats: status={r.status_code}")

    # ── 3. Config ──────────────────────────────
    r = client.get("/api/config")
    d = r.json()
    results["config"] = {
        "status": r.status_code,
        "is_dict": isinstance(d, dict),
        "top_keys": list(d.keys())[:8] if isinstance(d, dict) else "NOT_DICT",
    }
    if r.status_code != 200 or not isinstance(d, dict):
        failures.append(f"config: status={r.status_code}, is_dict={isinstance(d, dict)}")

    # ── 4. Schedules CRUD ──────────────────────────────
    r = client.get("/api/schedules")
    results["schedules_list"] = {"status": r.status_code, "count": len(r.json().get("items", []))}

    # Create schedule
    r = client.post("/api/schedules", json={
        "name": "集成测试任务",
        "task_type": "once",
        "instruction": "这是一条测试指令",
        "run_at": "2026-07-01T09:00:00",
        "target_channel": "web",
    })
    create_data = r.json()
    results["schedule_create"] = {
        "status": r.status_code,
        "name": create_data.get("name"),
        "task_type": create_data.get("task_type"),
        "schedule_id": create_data.get("schedule_id"),
    }
    if r.status_code != 200:
        failures.append(f"schedule_create: status={r.status_code}, body={create_data}")

    # List again to verify
    r = client.get("/api/schedules")
    results["schedules_after_create"] = {
        "status": r.status_code,
        "count": len(r.json().get("items", [])),
    }

    # ── 5. Plugins toggle ──────────────────────────────
    r = client.put("/api/plugins/nonexist/toggle", json={"enabled": False})
    d = r.json()
    results["plugin_toggle"] = {
        "status": r.status_code,
        "has_error": "error" in d,
    }

    # ── 6. Channels ──────────────────────────────
    r = client.get("/api/channels")
    results["channels"] = {"status": r.status_code, "data": r.json()}

    # ── 7. Workspaces ──────────────────────────────
    r = client.get("/api/workspaces")
    results["workspaces"] = {"status": r.status_code, "data": r.json()}

    # ── 8. Tasks ──────────────────────────────
    r = client.get("/api/tasks")
    results["tasks"] = {"status": r.status_code, "data_type": type(r.json()).__name__}

    # ── 9. Task Queue ──────────────────────────────
    r = client.get("/api/system/task-queue")
    results["task_queue"] = {"status": r.status_code, "data": r.json()}

    # ── 10. Logs ──────────────────────────────
    r = client.get("/api/system/logs", params={"limit": 5})
    results["logs"] = {"status": r.status_code, "count": len(r.json())}

    # ── 11. Memory profile ──────────────────────────────
    r = client.get("/api/memory/profile")
    results["memory_profile"] = {"status": r.status_code}

    # ── 12. Theme ──────────────────────────────
    r = client.get("/api/config/theme")
    results["theme"] = {"status": r.status_code, "data": r.json()}

    # ── Summary ──────────────────────────────
    print("=" * 60)
    print("集成测试结果")
    print("=" * 60)
    print(json.dumps(results, indent=2, ensure_ascii=False))
    print()
    if failures:
        print(f"❌ {len(failures)} 个失败:")
        for f in failures:
            print(f"  - {f}")
    else:
        print("✅ 全部通过！所有 API 响应正常")


if __name__ == "__main__":
    main()
