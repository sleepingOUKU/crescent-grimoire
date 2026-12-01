"""日程接口路由。

定时任务 CRUD + 启停 + 立即触发 + 执行记录。

GET    /api/schedules                       — 获取定时任务列表（分页 + 筛选）
POST   /api/schedules                       — 创建新定时任务
POST   /api/schedules/generate              — AI 生成定时任务草稿
PUT    /api/schedules/{schedule_id}          — 更新定时任务配置
DELETE /api/schedules/{schedule_id}          — 删除定时任务
PUT    /api/schedules/{schedule_id}/toggle   — 启用/禁用
POST   /api/schedules/{schedule_id}/trigger  — 立即触发一次
GET    /api/schedules/runs                   — 获取执行记录（倒序游标分页）

设计文档: docs/设计文档/Web层.md §3
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from crescent.core.llm_engine import PURPOSE_GENERATION
from crescent.models.context import ChatMessage
from crescent.models.schedule import ScheduledTask
from crescent.presets.schedule_presets import (
    get_preset_categories,
    get_presets_by_category,
)
from crescent.web.dependencies import AppDependencies, get_deps
from crescent.web.schemas.schedule import (
    PresetResponse,
    ScheduleCreateRequest,
    ScheduleGenerateRequest,
    ScheduleResponse,
    ScheduleUpdateRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/schedules", tags=["schedules"])


_DEFAULT_PAGE_SIZE = 20
_MAX_PAGE_SIZE = 200


def _task_to_response(task: ScheduledTask) -> ScheduleResponse:
    """ScheduledTask → ScheduleResponse（字段一一对应，直接派生）。"""
    return ScheduleResponse(**asdict(task))


def _schedule_sort_key(task: ScheduledTask) -> tuple[int, float, str]:
    """列表默认排序：启用的在前 → 下次执行升序（无下次执行的排最后）→ 名称。"""
    enabled_rank = 0 if task.enabled else 1
    ts = float("inf")
    if task.next_run:
        try:
            ts = datetime.fromisoformat(task.next_run).timestamp()
        except ValueError:
            ts = float("inf")
    return (enabled_rank, ts, task.name or "")


# ── 路由 ──────────────────────────────────────────────────────────


@router.get("/presets", summary="获取预设定时任务模板")
async def get_presets(
    category: str | None = None,
) -> list[PresetResponse]:
    """获取预设定时任务模板列表，支持按分类过滤。

    预设模板默认 enabled=False，用户可通过创建接口一键启用。
    分类: daily（日常）, health（健康）, productivity（效率）
    """
    presets = get_presets_by_category(category)
    return [
        PresetResponse(
            name=p.name,
            task_type=p.task_type,
            cron_expression=p.cron_expression,
            run_at=p.run_at,
            instruction=p.instruction,
            skill_name=p.skill_name,
            category=p.category,
            description=p.description,
            enabled=p.enabled,
            target_channel=p.target_channel,
        )
        for p in presets
    ]


@router.get("/presets/categories", summary="获取预设分类列表")
async def get_preset_categories_endpoint() -> list[str]:
    """获取所有预设定时任务的分类名称。"""
    return get_preset_categories()


@router.post("/presets/{preset_name}/apply", summary="应用预设创建定时任务")
async def apply_preset(
    preset_name: str,
    enabled: bool = True,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """根据预设模板创建定时任务。

    从预设列表中找到对应 name 的模板，创建一个新的 ScheduledTask。
    """
    presets = get_presets_by_category(None)
    preset = next((p for p in presets if p.name == preset_name), None)
    if preset is None:
        raise HTTPException(status_code=404, detail=f"预设 '{preset_name}' 不存在")

    scheduler = deps.scheduler_agent
    task = ScheduledTask(
        name=preset.name,
        task_type=preset.task_type,
        cron_expression=preset.cron_expression,
        run_at=preset.run_at,
        instruction=preset.instruction,
        skill_name=preset.skill_name,
        enabled=enabled,
        user_id=preset.user_id,
        target_channel=preset.target_channel,
    )
    result = await scheduler.add_task(task)
    response = _task_to_response(result)
    logger.info("已从预设 '%s' 创建定时任务: %s", preset_name, result.schedule_id)
    return response


@router.post("/generate", summary="AI 生成定时任务草稿")
async def generate_schedule(
    body: ScheduleGenerateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """根据自然语言描述，由 LLM 生成定时任务草稿（自动填充新建任务表单）。"""
    llm = deps.get("llm_engine")
    if llm is None or not llm.is_available():
        raise HTTPException(status_code=503, detail="LLM 引擎不可用，请先在设置页配置模型")

    # 支持定时触发的技能列表（供 LLM 选择 skill_name）
    skill_mgr = deps.skill_manager
    schedulable_skills = [
        s.name for s in skill_mgr.get_all_skills() if "scheduled" in s.trigger_types
    ]

    try:
        result = await llm.chat(
            messages=[
                ChatMessage(role="system", content=_build_generate_prompt(schedulable_skills)),
                ChatMessage(role="user", content=f"用户需求：{body.description}"),
            ],
            stream=False,
            purpose=PURPOSE_GENERATION,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[Schedules] AI 生成定时任务失败: %s", e)
        raise HTTPException(status_code=502, detail=f"LLM 调用失败: {e}") from None

    raw = result if isinstance(result, str) else ""
    draft = _parse_schedule_draft(raw)

    name = str(draft.get("name", "")).strip()
    if not name:
        raise HTTPException(status_code=502, detail="生成的任务名称为空")

    payload = _normalize_schedule_draft(draft, schedulable_skills, name)
    logger.info("AI 生成定时任务草稿成功: %s", name)
    payload["message"] = "生成成功，请检查各项配置后保存"
    return payload


def _build_generate_prompt(schedulable_skills: list[str]) -> str:
    """构造定时任务草稿生成的 system prompt（含可用技能列表）。"""
    return (
        "你是定时任务生成助手，根据用户描述为 AI 助手平台生成一份定时任务草稿。"
        "生成结果将自动填充到新建任务表单（名称、触发规则、指导文本等），供用户检查调整后保存。\n"
        "只输出一个 JSON 对象，不要输出任何其他文字、代码围栏或解释，格式：\n"
        '{"name": "任务名称", "task_type": "recurring 或 once", "cron_expression": "cron 表达式",'
        ' "run_at": "执行时间", "max_runs": 0, "skill_name": "关联技能",'
        ' "instruction": "指导文本"}。\n'
        "各字段要求：\n"
        "- name: 简洁的中文任务名称，不超过 20 字\n"
        "- task_type: recurring（周期重复）或 once（一次性）\n"
        "- cron_expression: 标准 5 段 cron 表达式，仅 recurring 类型输出"
        "（如 \"0 8 * * *\" 表示每天 8:00），once 类型输出空字符串\n"
        "- run_at: ISO 8601 格式 \"YYYY-MM-DDTHH:MM:SS\"，仅 once 类型根据用户提及的时间输出，"
        "recurring 类型输出 null\n"
        "- max_runs: 最大执行次数，0 表示无限，除非用户明确指定否则为 0\n"
        f"- skill_name: 只能从可用技能列表中选择或留空字符串。可用技能列表: "
        f"{', '.join(schedulable_skills) or '（无）'}\n"
        "- instruction: 任务触发时发送给 LLM 的指导文本，用中文清晰描述 AI 应该做什么\n"
    )


def _normalize_schedule_draft(
    draft: dict[str, Any], schedulable_skills: list[str], name: str
) -> dict[str, Any]:
    """校验并归一化 LLM 草稿字段；非法值清空，交由用户补填。"""
    task_type = str(draft.get("task_type", "recurring")).strip()
    if task_type not in ("once", "recurring"):
        task_type = "recurring"

    # cron 表达式非法时清空，交由用户补填
    cron = str(draft.get("cron_expression", "") or "").strip()
    if cron:
        try:
            from croniter import croniter

            croniter(cron)
        except (ValueError, KeyError):
            cron = ""
        except ImportError:
            pass

    # run_at 非法时置空，交由用户补填
    run_at = draft.get("run_at")
    if run_at:
        try:
            datetime.fromisoformat(str(run_at))
            run_at = str(run_at)
        except ValueError:
            run_at = None
    else:
        run_at = None

    try:
        max_runs = max(0, int(draft.get("max_runs", 0) or 0))
    except (TypeError, ValueError):
        max_runs = 0

    # skill_name 不在可定时触发技能列表内则丢弃
    skill_name = str(draft.get("skill_name", "") or "").strip()
    if skill_name and skill_name not in schedulable_skills:
        skill_name = ""

    return {
        "name": name,
        "task_type": task_type,
        "cron_expression": cron,
        "run_at": run_at,
        "max_runs": max_runs,
        "skill_name": skill_name,
        "instruction": str(draft.get("instruction", "") or "").strip(),
    }


def _parse_schedule_draft(raw: str) -> dict:
    """解析 LLM 输出的定时任务草稿 JSON（容错剥离代码围栏）。"""
    text = raw.strip()
    if not text:
        raise HTTPException(status_code=502, detail="LLM 返回为空")
    # 剥离可能的 ```json ... ``` 围栏
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # 截取第一个 { 到最后一个 }
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                raise HTTPException(status_code=502, detail="LLM 输出无法解析为任务草稿") from None
        else:
            raise HTTPException(status_code=502, detail="LLM 输出无法解析为任务草稿") from None
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="LLM 输出无法解析为任务草稿")
    return data


@router.get("", summary="获取定时任务列表（分页 + 筛选）")
async def list_schedules(
    q: str = "",
    status: str = "all",
    type: str = "all",
    page: int = 1,
    page_size: int = 20,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """返回定时任务列表，支持关键词/状态/类型筛选 + 分页。

    筛选与排序都在服务端做，`total` 是**筛选后**的总数：前端若只在当前页内
    筛选，翻页时会漏数据；排序在服务端做才能保证翻页顺序稳定。

    - `q`: 关键词，命中 name / instruction / skill_name
    - `status`: all | enabled | disabled
    - `type`: all | recurring | once
    """
    tasks = list(deps.scheduler_agent.list_tasks())

    keyword = (q or "").strip().lower()
    if keyword:
        tasks = [
            t
            for t in tasks
            if keyword in f"{t.name or ''} {t.instruction or ''} {t.skill_name or ''}".lower()
        ]
    if status == "enabled":
        tasks = [t for t in tasks if t.enabled]
    elif status == "disabled":
        tasks = [t for t in tasks if not t.enabled]
    if type in ("recurring", "once"):
        tasks = [t for t in tasks if (t.task_type or "recurring") == type]

    tasks.sort(key=_schedule_sort_key)

    total = len(tasks)
    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or _DEFAULT_PAGE_SIZE), _MAX_PAGE_SIZE))
    start = (page - 1) * page_size
    return {
        "items": [_task_to_response(t) for t in tasks[start : start + page_size]],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.post("", summary="创建定时任务", response_model=ScheduleResponse)
async def create_schedule(
    body: ScheduleCreateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> ScheduleResponse:
    """创建新的定时任务。"""
    # cron 表达式语法校验
    if body.task_type == "recurring" and body.cron_expression:
        try:
            from croniter import croniter

            croniter(body.cron_expression.strip())
        except (ValueError, KeyError) as e:
            raise HTTPException(status_code=400, detail=f"无效的 cron 表达式: {e}")
        except ImportError:
            pass  # croniter 未安装时跳过校验

    scheduler = deps.scheduler_agent
    task = ScheduledTask(
        name=body.name,
        task_type=body.task_type,
        instruction=body.instruction,
        cron_expression=body.cron_expression,
        run_at=body.run_at,
        max_runs=body.max_runs,
        skill_name=body.skill_name,
        user_id=body.user_id,
        target_channel=body.target_channel,
        enabled=body.enabled,
        metadata=body.metadata,
    )
    task = await scheduler.add_task(task)
    # 发布定时任务变更事件
    event_bus = deps.event_bus
    from crescent.core.event_bus import EventType

    await event_bus.publish(
        EventType.SCHEDULE_CHANGED, {"action": "create", "schedule_id": task.schedule_id}
    )
    return _task_to_response(task)


@router.put("/{schedule_id}", summary="更新定时任务")
async def update_schedule(
    schedule_id: str,
    body: ScheduleUpdateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> ScheduleResponse:
    """更新定时任务配置。"""
    scheduler = deps.scheduler_agent
    updates = body.model_dump(exclude_none=True)
    if not updates:
        task = scheduler.get_task(schedule_id)
        if task is None:
            return ScheduleResponse(
                schedule_id=schedule_id, name="", enabled=False, user_id="", target_channel="web"
            )
        return _task_to_response(task)

    task = await scheduler.update_task(schedule_id, updates)
    if task is None:
        return ScheduleResponse(
            schedule_id=schedule_id, name="", enabled=False, user_id="", target_channel="web"
        )
    # 发布定时任务变更事件
    event_bus = deps.event_bus
    from crescent.core.event_bus import EventType

    await event_bus.publish(
        EventType.SCHEDULE_CHANGED, {"action": "update", "schedule_id": schedule_id}
    )
    return _task_to_response(task)


@router.delete("/{schedule_id}", summary="删除定时任务")
async def delete_schedule(
    schedule_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """删除指定的定时任务。"""
    scheduler = deps.scheduler_agent
    removed = await scheduler.remove_task(schedule_id)
    # 发布定时任务变更事件
    event_bus = deps.event_bus
    from crescent.core.event_bus import EventType

    await event_bus.publish(
        EventType.SCHEDULE_CHANGED, {"action": "delete", "schedule_id": schedule_id}
    )
    return {"schedule_id": schedule_id, "deleted": removed}


@router.put("/{schedule_id}/toggle", summary="启用/禁用定时任务")
async def toggle_schedule(
    schedule_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> ScheduleResponse:
    """切换定时任务的启用/禁用状态。"""
    scheduler = deps.scheduler_agent
    task = await scheduler.toggle_task(schedule_id)
    if task is None:
        return ScheduleResponse(
            schedule_id=schedule_id, name="", enabled=False, user_id="", target_channel="web"
        )
    # 发布定时任务变更事件
    event_bus = deps.event_bus
    from crescent.core.event_bus import EventType

    await event_bus.publish(
        EventType.SCHEDULE_CHANGED,
        {"action": "toggle", "schedule_id": schedule_id, "enabled": task.enabled},
    )
    return _task_to_response(task)


@router.post("/{schedule_id}/trigger", summary="立即触发一次")
async def trigger_schedule(
    schedule_id: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """立即触发一次（不等待到期）。"""
    scheduler = deps.scheduler_agent
    triggered = await scheduler.trigger_now(schedule_id)
    return {"schedule_id": schedule_id, "triggered": triggered}


@router.get("/runs", summary="获取定时任务执行记录")
async def get_schedule_runs(
    limit: int = 20,
    before: str = "",
    schedule_id: str = "",
    deps: AppDependencies = Depends(get_deps),
) -> list[dict]:
    """按时间倒序读取执行记录（一行 = 一次运行，游标分页）。

    Args:
        limit: 本页条数（默认 20，上限 200）。
        before: 游标 —— 只返回 ``finished_at`` 早于它的记录；把上一页最后一条的
            ``finished_at`` 原样回传即可继续往前翻。
        schedule_id: 只看某个任务的记录（留空返回全部）。
    """
    storage = deps.storage_manager
    return await storage.get_schedule_runs(limit=limit, before=before, schedule_id=schedule_id)


@router.post("/preview-cron", summary="预览 cron 表达式未来执行时间")
async def preview_cron_runs(
    cron_expression: str = "",
    count: int = 5,
) -> dict:
    """预览 cron 表达式的未来 N 次执行时间。

    Args:
        cron_expression: cron 表达式（如 "0 8 * * *"）
        count: 需要计算的次数，默认 5，最大 10

    Returns:
        {"runs": ["2026-07-05T08:00:00", ...]}
    """
    from crescent.io.scheduler_agent import SchedulerAgent

    if not cron_expression or not cron_expression.strip():
        return {"runs": []}

    # 限制最大次数
    count = min(max(1, count), 10)

    runs = SchedulerAgent._compute_next_n_runs(cron_expression.strip(), count)
    return {"runs": runs}
