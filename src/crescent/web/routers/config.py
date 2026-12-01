"""配置接口路由。

系统配置 CRUD + LLM 配置 + 连接测试。

GET  /api/config          — 获取完整配置
PUT  /api/config          — 更新配置（部分更新）
POST /api/config/test-llm — 测试 LLM 连接
GET  /api/config/theme    — 获取当前主题
PUT  /api/config/theme    — 更新主题设置

设计文档: docs/设计文档/Web层.md §3
"""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Depends, HTTPException

from crescent.core.llm_engine import (
    PURPOSE_AGENT_LOOP,
    PURPOSE_CLASSIFY,
    PURPOSE_COMPRESSION,
    PURPOSE_EMBEDDING,
    PURPOSE_GENERATION,
    PURPOSE_INTENT,
    PURPOSE_MEMORY,
    PURPOSE_RERANK,
    ROUTING_PURPOSE_MIRRORS,
)
from crescent.core.model_catalog import load_model_catalog
from crescent.core.providers import PROVIDER_REGISTRY
from crescent.models.context import ChatMessage
from crescent.models.skill import VALID_TRIGGER_TYPES
from crescent.web.dependencies import AppDependencies, get_deps
from crescent.web.schemas.config import (
    ConfigUpdateRequest,
    TestLLMRequest,
    TestLLMResponse,
    TestSearchRequest,
    TestSearchResponse,
    ThemeResponse,
    ThemeUpdateRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/config", tags=["config"])

_SENSITIVE_KEY_PATTERN = "****"


def _preserve_masked_api_keys(existing: dict, incoming: dict) -> dict:
    """保留被脱敏的敏感字段：收到的 api_key 含 '****' 时，用已有配置恢复原始值。

    适用于 name → cfg 结构的段（providers 与 search.providers）。
    """
    for name, cfg in incoming.items():
        if not isinstance(cfg, dict):
            continue
        api_key = cfg.get("api_key", "")
        if isinstance(api_key, str) and _SENSITIVE_KEY_PATTERN in api_key:
            original = existing.get(name, {})
            if isinstance(original, dict) and "api_key" in original:
                cfg["api_key"] = original["api_key"]
                logger.debug("保留 '%s' 的 API Key（收到的值已脱敏）", name)
    return incoming


def _preserve_masked_keys(cm, providers: dict) -> dict:
    """LLM providers 段脱敏保留（向后兼容入口）。"""
    return _preserve_masked_api_keys(cm.get_providers_config(), providers)


# ── Theme ──────────────────────────────────────────────────────────────────────


@router.get("/theme", response_model=ThemeResponse, summary="获取当前主题")
async def get_theme(
    deps: AppDependencies = Depends(get_deps),
) -> ThemeResponse:
    """返回当前配置中的 UI 主题。"""
    theme = deps.config_manager.get("web.theme", "light")
    return ThemeResponse(theme=theme)


@router.put("/theme", response_model=ThemeResponse, summary="更新主题")
async def update_theme(
    body: ThemeUpdateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> ThemeResponse:
    """更新 UI 主题并持久化到配置文件。"""
    if body.theme not in ("light", "dark"):
        body.theme = "light"
    deps.config_manager.set("web.theme", body.theme)
    deps.config_manager.save()
    # 发布配置变更事件
    from crescent.core.event_bus import EventType

    await deps.event_bus.publish(EventType.CONFIG_CHANGED, {"sections": ["theme"]})
    logger.info("主题已更新: %s", body.theme)
    return ThemeResponse(theme=body.theme)


# ── 完整配置 ──────────────────────────────────────────────────────────────────────


@router.get("", summary="获取完整配置")
async def get_config(
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """返回完整配置（脱敏副本）。"""
    result = deps.config_manager.get_all()
    if not isinstance(result, dict):
        logger.warning("config_manager.get_all() returned %s, expected dict", type(result).__name__)
        result = {}
    return result


@router.put("", summary="更新配置")
async def update_config(
    body: ConfigUpdateRequest,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """部分更新配置并持久化。"""
    cm = deps.config_manager
    updates = body.model_dump(exclude_none=True)

    # providers / models / llm_routing / search / computer_access 作为整体段替换
    for section in ("providers", "models", "llm_routing", "search", "computer_access"):
        if section in updates:
            section_value = updates.pop(section)
            if section == "providers":
                section_value = _preserve_masked_keys(cm, section_value)
            elif section == "search":
                # search.providers.*.api_key 同样保护脱敏值
                existing_search = cm.get("search", {}) or {}
                incoming_providers = section_value.get("providers")
                if isinstance(incoming_providers, dict):
                    section_value["providers"] = _preserve_masked_api_keys(
                        existing_search.get("providers", {}) or {},
                        incoming_providers,
                    )
            cm.set(section, section_value)

    # 其余段（intent、safety 等）保持逐key合并
    for section, values in updates.items():
        if isinstance(values, dict):
            for key, val in values.items():
                cm.set(f"{section}.{key}", val)
    cm.save()

    # 触发 LLM 引擎异步重载
    import asyncio

    asyncio.create_task(deps.llm_engine.reload_provider())

    # 发布配置变更事件
    from crescent.core.event_bus import EventType

    await deps.event_bus.publish(
        EventType.CONFIG_CHANGED,
        {
            "sections": list(body.model_dump(exclude_none=True).keys()),
        },
    )

    logger.info("配置已更新: sections=%s", list(body.model_dump(exclude_none=True).keys()))
    return cm.get_all()


# ── LLM 连接测试 ──────────────────────────────────────────────────────────────────


@router.post("/test-llm", response_model=TestLLMResponse, summary="测试 LLM 连接")
async def test_llm(
    body: TestLLMRequest | None = None,
    deps: AppDependencies = Depends(get_deps),
) -> TestLLMResponse:
    """测试 LLM 连接。

    - 指定 model：按已保存配置直接实例化该模型实测（chat/embedding/rerank 按能力选择探测方式）；
    - 未指定 model：按路由表走 agent_loop 用途（旧行为）。
    失败一律返回 success=false + error，前端直接展示原因。
    """
    model_name = (body.model if body else None) or ""
    if model_name:
        return await _test_single_model(model_name, deps)

    try:
        engine = deps.llm_engine
        start = time.monotonic()
        messages = [ChatMessage(role="user", content="ping")]
        reply = await engine.chat(messages, purpose=PURPOSE_AGENT_LOOP)
        latency = int((time.monotonic() - start) * 1000)
        return TestLLMResponse(success=bool(reply), latency_ms=latency)
    except Exception as e:
        logger.warning("LLM 连接测试失败: %s", e)
        return TestLLMResponse(success=False, error=str(e))


async def _test_single_model(model_name: str, deps: AppDependencies) -> TestLLMResponse:
    """对单个模型条目做真实连接测试（不经路由表，不依赖引擎状态）。"""
    models_cfg = deps.config_manager.get_models_config()
    mcfg = models_cfg.get(model_name)
    if not isinstance(mcfg, dict) or not mcfg:
        return TestLLMResponse(success=False, error=f"未找到模型: {model_name}")

    providers_cfg = deps.config_manager.get_providers_config()
    account = providers_cfg.get(mcfg.get("provider", ""))
    if not isinstance(account, dict) or not account:
        return TestLLMResponse(
            success=False,
            error=f"模型 '{model_name}' 引用的 provider '{mcfg.get('provider', '')}' 不存在",
        )

    provider_type = (account.get("type") or "").lower()
    provider_cls = PROVIDER_REGISTRY.get(provider_type)
    if provider_cls is None:
        return TestLLMResponse(success=False, error=f"未知 provider 类型: {provider_type}")

    cfg = {**account, **mcfg}
    provider = provider_cls(
        api_key=cfg.get("api_key", ""),
        model=cfg.get("model", ""),
        base_url=cfg.get("base_url"),
        temperature=cfg.get("temperature", 0.7),
        max_tokens=cfg.get("max_tokens"),
        timeout=cfg.get("timeout_seconds", 60),
        capability=cfg.get("capability", "chat"),
    )
    capability = (cfg.get("capability") or "chat").lower()
    start = time.monotonic()
    try:
        if capability == "embedding":
            await provider.embed(["ping"])
        elif capability == "rerank":
            await provider.rerank("天气", ["北京天气", "上海天气"], top_n=2)
        else:
            reply = await provider.chat(
                [ChatMessage(role="user", content="ping")], stream=False
            )
            if not reply:
                return TestLLMResponse(
                    success=False, error="模型返回空回复", latency_ms=int((time.monotonic() - start) * 1000)
                )
        latency = int((time.monotonic() - start) * 1000)
        return TestLLMResponse(success=True, latency_ms=latency)
    except Exception as e:
        latency = int((time.monotonic() - start) * 1000)
        logger.warning("模型 '%s' 连接测试失败: %s", model_name, e)
        return TestLLMResponse(success=False, error=str(e), latency_ms=latency)
    finally:
        client = getattr(provider, "_client", None)
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass


# ── 搜索 provider ────────────────────────────────────────────────────────────────────


@router.get("/search-providers", summary="获取搜索 provider 元信息列表")
async def list_search_providers() -> dict:
    """遍历注册表返回各搜索 provider 的 meta（含配置字段声明），供前端动态渲染表单。"""
    from crescent.capability.tool.builtins.search import SEARCH_PROVIDER_REGISTRY

    providers = [cls.meta.to_dict() for cls in SEARCH_PROVIDER_REGISTRY.values()]
    return {"providers": providers}


# ── 模型配置字典（解耦前端硬编码选项）─────────────────────────────────────────
# 这些端点的数据全部来自后端注册表 / 配置文件，前端不再写死选项列表。
# 对应需求：新增 provider 类型 / 能力分组 / 路由用途 / 已知模型，无需改前端代码。

_PROVIDER_TYPE_LABELS = {
    "siliconflow": "SiliconFlow",
    "deepseek": "DeepSeek",
    "dashscope": "阿里 DashScope",
    "volcengine": "火山引擎",
    "openai": "OpenAI",
    "openai_compatible": "OpenAI 兼容",
    "ollama": "Ollama (本地)",
}

_CAPABILITY_LABELS = [
    {"value": "chat", "label": "对话模型"},
    {"value": "embedding", "label": "向量嵌入模型（知识库 RAG）"},
    {"value": "rerank", "label": "重排序模型（知识库 RAG）"},
]

# 配置页展示的用途（压缩等跟随主用途的键不出现在这里，见 ROUTING_PURPOSE_MIRRORS）
_ROUTING_PURPOSE_LABELS = [
    (PURPOSE_AGENT_LOOP, "智能体循环 (Agent Loop)"),
    (PURPOSE_INTENT, "意图解析 (Intent)"),
    (PURPOSE_MEMORY, "记忆提取 (Memory)"),
    (PURPOSE_CLASSIFY, "通用分类 (Classify)"),
    (PURPOSE_GENERATION, "单次生成 (人设/技能/日程)"),
    (PURPOSE_EMBEDDING, "向量嵌入 (Embedding)"),
    (PURPOSE_RERANK, "检索重排 (Rerank)"),
]

# 合并展示用途的展示名（跟随关系见 llm_engine.ROUTING_PURPOSE_MIRRORS）
_ROUTING_MIRROR_LABELS = {
    PURPOSE_COMPRESSION: "上下文压缩",
}


@router.get("/provider-types", summary="获取 provider 类型列表")
async def list_provider_types() -> dict:
    """返回所有受支持的 provider 类型（来自后端 PROVIDER_REGISTRY）。

    前端「添加 Provider」的类型下拉由此驱动，新增 provider 实现后自动出现。
    """
    return {
        "provider_types": [
            {"value": k, "label": _PROVIDER_TYPE_LABELS.get(k, k)}
            for k in PROVIDER_REGISTRY.keys()
        ]
    }


@router.get("/capabilities", summary="获取模型能力分组列表")
async def list_capabilities() -> dict:
    """返回模型能力分组（chat/embedding/rerank）。"""
    return {"capabilities": _CAPABILITY_LABELS}


@router.get("/routing-purposes", summary="获取路由用途列表")
async def list_routing_purposes() -> dict:
    """返回所有路由用途（来自后端 PURPOSE_* 常量）。

    前端「用途路由」页的用途列表由此驱动，新增用途常量后自动出现。
    ``mirrors`` 是配置页合并展示的用途（key → {follows, label}）：那些键不出现在
    ``purposes`` 里，保存时由前端写成与 ``follows`` 完全相同的降级链。
    """
    return {
        "purposes": [
            {"key": key, "label": label} for key, label in _ROUTING_PURPOSE_LABELS
        ],
        "mirrors": {
            key: {
                "follows": master,
                "label": _ROUTING_MIRROR_LABELS.get(key, key),
            }
            for key, master in ROUTING_PURPOSE_MIRRORS.items()
        },
    }


@router.get("/model-catalog", summary="获取模型目录")
async def get_model_catalog() -> dict:
    """返回模型目录（按裸模型名 key 的固定属性字典）。

    前端「添加模型」选中列表项后，按模型名归一化查此目录自动填充
    context_window / supports_multimodal / capability 等固定属性。
    """
    return {"catalog": load_model_catalog()}


# ── 业务字典（解耦前端硬编码选项）────────────────────────────────────────
# 与上方 model 字典同一套思路：选项列表由后端来源驱动，前端不再写死。
# 对应需求：新增记忆类型 / 状态、技能触发方式、MCP 传输方式、日程目标渠道，无需改前端代码。

# 记忆类型：type 仅表示「语义类别」，项目/用户这一维度由 scope 单独表达
# （scope=user 全 workspace 共享；scope=workspace 仅当前项目可见 —— 见 models/memory.py）
_MEMORY_TYPE_LABELS = [
    {"value": "fact", "label": "事实"},
    {"value": "preference", "label": "偏好"},
    {"value": "habit", "label": "习惯"},
    {"value": "correction", "label": "纠正"},
    {"value": "relationship", "label": "关系"},
]

# 记忆状态：与 models/memory.py 的 STATUS_ACTIVE/ARCHIVED/DELETED 保持一致
# （原「层级 tier=core/normal」已取消：必现状态由 weight / type 派生，见 docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.3）
_MEMORY_STATUS_LABELS = [
    {"value": "active", "label": "生效中"},
    {"value": "archived", "label": "已归档"},
    {"value": "deleted", "label": "已删除"},
]

# 技能触发方式：value 与 models/skill.py VALID_TRIGGER_TYPES 保持一致
_SKILL_TRIGGER_LABELS = {
    "user_command": "用户指令",
    "scheduled": "定时触发",
    "event": "事件触发",
}

# MCP 传输方式：与 mcp_client.py 的 streamable-http / stdio 保持一致
_MCP_TRANSPORT_LABELS = [
    {"value": "streamable-http", "label": "streamable-http (远程)"},
    {"value": "stdio", "label": "stdio (本地进程)"},
]


@router.get("/memory-types", summary="获取记忆类型列表")
async def list_memory_types() -> dict:
    """返回记忆类型字典（供「记忆」页类型下拉与筛选使用）。"""
    return {"memory_types": _MEMORY_TYPE_LABELS}


@router.get("/memory-statuses", summary="获取记忆状态列表")
async def list_memory_statuses() -> dict:
    """返回记忆状态字典（供「记忆」页状态筛选使用）。"""
    return {"memory_statuses": _MEMORY_STATUS_LABELS}


@router.get("/skill-triggers", summary="获取技能触发方式列表")
async def list_skill_triggers() -> dict:
    """返回技能触发方式字典（来自后端 VALID_TRIGGER_TYPES）。

    前端「技能」表单的触发方式 checkbox 由此驱动，新增触发类型后自动出现。
    """
    return {
        "trigger_types": [
            {"value": t, "label": _SKILL_TRIGGER_LABELS.get(t, t)}
            for t in VALID_TRIGGER_TYPES
        ]
    }


@router.get("/mcp-transports", summary="获取 MCP 传输方式列表")
async def list_mcp_transports() -> dict:
    """返回 MCP 服务器传输方式字典（流式 HTTP / 本地 stdio）。"""
    return {"transports": _MCP_TRANSPORT_LABELS}


@router.get("/schedule-channels", summary="获取日程目标渠道列表")
async def list_schedule_channels(
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """返回日程任务可选的「目标渠道」字典。

    含虚拟入口 auto（按最近活跃渠道自动选择）与内置 web，
    以及所有已注册渠道类型（安装新渠道后无需改前端）。
    """
    channels = [
        {"value": "auto", "label": "自动选择（按最近活跃渠道）"},
        {"value": "web", "label": "Web"},
    ]
    seen = {"auto", "web"}
    listener_mgr = deps.get("listener_manager")
    if listener_mgr is not None:
        for listener in listener_mgr.get_channel_listeners():
            channel_type = getattr(listener, "channel_type", "") or ""
            if channel_type and channel_type not in seen:
                seen.add(channel_type)
                channels.append(
                    {
                        "value": channel_type,
                        "label": getattr(listener, "name", channel_type) or channel_type,
                    }
                )
    return {"channels": channels}


@router.get("/providers/{provider_name}/models", summary="列出 provider 可用模型")
async def list_provider_models(
    provider_name: str,
    deps: AppDependencies = Depends(get_deps),
) -> dict:
    """临时实例化指定 provider 账户，调用其 list_models() 返回可用模型 id 列表。

    用于前端「添加模型」时拉取该 provider 的真实模型清单，避免手填。
    列表接口不可用 / 账户未配置时返回空列表（前端降级为手动输入）。
    """
    providers_cfg = deps.config_manager.get_providers_config()
    account = providers_cfg.get(provider_name)
    if not isinstance(account, dict) or not account:
        raise HTTPException(status_code=404, detail=f"未找到 provider 账户: {provider_name}")

    provider_type = (account.get("type") or "").lower()
    provider_cls = PROVIDER_REGISTRY.get(provider_type)
    if provider_cls is None:
        raise HTTPException(status_code=400, detail=f"未知 provider 类型: {provider_type}")

    provider = provider_cls(
        api_key=account.get("api_key", ""),
        model=account.get("model", "catalog-placeholder"),
        base_url=account.get("base_url"),
        timeout=account.get("timeout_seconds", 60),
    )
    try:
        models = await provider.list_models()
    finally:
        client = getattr(provider, "_client", None)
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass
    return {"models": models}


@router.post("/test-search", response_model=TestSearchResponse, summary="测试搜索 provider 连接")
async def test_search(
    body: TestSearchRequest,
    deps: AppDependencies = Depends(get_deps),
) -> TestSearchResponse:
    """按当前配置实例化指定搜索 provider，用固定 query 实测一次搜索。"""
    from crescent.capability.tool.builtins.search import SEARCH_PROVIDER_REGISTRY

    cls = SEARCH_PROVIDER_REGISTRY.get(body.provider)
    if cls is None:
        raise HTTPException(
            status_code=404,
            detail=f"未知搜索 provider: {body.provider}（可用: {list(SEARCH_PROVIDER_REGISTRY)}）",
        )

    search_cfg = deps.config_manager.get("search", {}) or {}
    provider_cfg = dict((search_cfg.get("providers") or {}).get(body.provider, {}) or {})
    provider_cfg.setdefault("timeout", search_cfg.get("timeout", 10))

    provider = cls(provider_cfg)
    if not provider.is_configured():
        missing = [
            f.label
            for f in cls.meta.config_fields
            if f.required and not str(provider_cfg.get(f.key, f.default) or "").strip()
        ]
        return TestSearchResponse(
            success=False,
            error=f"配置不完整，缺少: {', '.join(missing) or '必填字段'}",
        )

    start = time.monotonic()
    try:
        response = await provider.search("天气", max_results=3)
        latency = int((time.monotonic() - start) * 1000)
        return TestSearchResponse(
            success=True,
            latency_ms=latency,
            results_count=len(response.results),
        )
    except Exception as e:
        latency = int((time.monotonic() - start) * 1000)
        logger.warning("搜索 provider '%s' 连接测试失败: %s", body.provider, e)
        return TestSearchResponse(success=False, error=str(e), latency_ms=latency)
