/**
 * settings.js — 设置页前端逻辑
 */

(function() {
    'use strict';

    const API = window.CrescentAPI;

    // 内置兜底（仅在后端字典接口失败时使用；正常由后端 /api/config/* 端点驱动，
    // 新增 provider 类型 / 能力 / 路由用途无需改前端）。
    const PROVIDER_TYPES_FALLBACK = [
        { value: 'siliconflow', label: 'SiliconFlow' },
        { value: 'deepseek', label: 'DeepSeek' },
        { value: 'dashscope', label: '阿里 DashScope' },
        { value: 'volcengine', label: '火山引擎' },
        { value: 'openai', label: 'OpenAI' },
        { value: 'openai_compatible', label: 'OpenAI 兼容' },
        { value: 'ollama', label: 'Ollama (本地)' },
    ];

    const ROUTING_PURPOSES_FALLBACK = [
        { key: 'agent_loop', label: '智能体循环 (Agent Loop)' },
        { key: 'intent', label: '意图解析 (Intent)' },
        { key: 'memory', label: '记忆提取 (Memory)' },
        { key: 'classify', label: '通用分类 (Classify)' },
        { key: 'generation', label: '单次生成 (人设/技能/日程)' },
        { key: 'embedding', label: '向量嵌入 (Embedding)' },
        { key: 'rerank', label: '检索重排 (Rerank)' },
    ];

    // 配置页合并展示的用途：key → {follows, label}
    // （底层仍是独立键，保存时写成与 follows 完全相同的降级链）
    const ROUTING_MIRRORS_FALLBACK = {
        compression: { follows: 'agent_loop', label: '上下文压缩' },
    };

    const CAPABILITY_GROUPS_FALLBACK = [
        { value: 'chat', label: '对话模型' },
        { value: 'embedding', label: '向量嵌入模型（知识库 RAG）' },
        { value: 'rerank', label: '重排序模型（知识库 RAG）' },
    ];

    // 路由用途 → 所需模型能力映射（未列出的用途默认需要 chat 模型）
    const PURPOSE_CAPABILITY_MAP = {
        embedding: 'embedding',
        rerank: 'rerank',
    };

    // 由后端字典端点填充（不再前端硬编码）
    let _providerTypes = [];
    let _capabilityGroups = [];
    let _routingPurposes = [];
    let _routingMirrors = { ...ROUTING_MIRRORS_FALLBACK };
    let _modelCatalog = {};

    let _providersData = {};  // Provider 账户（type/api_key/base_url）
    let _modelsData = {};     // 模型条目（provider 引用 + 模型参数）
    let _routingData = {};
    let _currentAddProvider = '';  // 添加模型弹窗当前目标 provider
    let _modelListLoaded = false;  // 添加模型弹窗：模型列表是否已拉取
    let _caData = {};         // 电脑能力权限配置（computer_access）

    // ===== 电脑能力权限级别（与后端 _COMPUTER_ACCESS_DEFAULTS 对齐）=====
    const CA_LEVELS = ['local', 'approve', 'full'];
    const CA_LEVEL_LABELS = {
        local: 'local — 受限（仅文件/网络工具，路径限工作区）',
        approve: 'approve — 审批（全部工具，危险操作需审批）',
        full: 'full — 全权（全部工具与路径）',
    };
    const CA_CAPABILITY_TAGS = ['file', 'network', 'execution', 'browser', 'system', 'data', 'knowledge', 'interaction', 'schedule', 'media'];
    const CA_DEFAULTS = {
        default_level: 'local',
        levels: {
            local: { capabilities: ['file', 'network'], extra_allow: [], extra_deny: [] },
            approve: { capabilities: ['*'], extra_allow: [], extra_deny: [] },
            full: { capabilities: ['*'], extra_allow: [], extra_deny: [] },
        },
        danger_rules: {},
    };

    // ===== 加载配置 =====
    async function loadDictionaries() {
        try {
            const [pt, cap, rp, cat] = await Promise.all([
                API.get('/api/config/provider-types'),
                API.get('/api/config/capabilities'),
                API.get('/api/config/routing-purposes'),
                API.get('/api/config/model-catalog'),
            ]);
            _providerTypes = (pt.provider_types && pt.provider_types.length) ? pt.provider_types : PROVIDER_TYPES_FALLBACK;
            _capabilityGroups = (cap.capabilities && cap.capabilities.length) ? cap.capabilities : CAPABILITY_GROUPS_FALLBACK;
            _routingPurposes = (rp.purposes && rp.purposes.length) ? rp.purposes : ROUTING_PURPOSES_FALLBACK;
            _routingMirrors = (rp.mirrors && Object.keys(rp.mirrors).length) ? rp.mirrors : { ...ROUTING_MIRRORS_FALLBACK };
            _modelCatalog = (cat.catalog && typeof cat.catalog === 'object') ? cat.catalog : {};
        } catch (e) {
            console.warn('[Settings] 加载字典失败，使用内置兜底:', e.message);
            _providerTypes = PROVIDER_TYPES_FALLBACK;
            _capabilityGroups = CAPABILITY_GROUPS_FALLBACK;
            _routingPurposes = ROUTING_PURPOSES_FALLBACK;
            _routingMirrors = { ...ROUTING_MIRRORS_FALLBACK };
            _modelCatalog = {};
        }
    }

    async function loadConfig() {
        try {
            await loadDictionaries();
            const config = await API.get('/api/config');
            populateConfig(config);
        } catch (e) {
            console.log('[Settings] 加载配置失败:', e.message);
        }
    }

    /**
     * 重算并渲染「当前生效预算」提示行。
     * 口径：显式覆盖（sync-token-threshold > 0）> agent_loop 模型 context_window > 系统默认 100000。
     * 用输入框现值 + 已加载的模型池数据计算，因此保存后与手动改预算时都能即时刷新。
     */
    function renderEffectiveBudget() {
        const el = document.getElementById('sync-budget-effective');
        if (!el) return;
        const override = parseInt(document.getElementById('sync-token-threshold')?.value) || 0;
        const loopModel = (_routingData?.agent_loop || [])[0];
        const modelWindow = parseInt(_modelsData?.[loopModel]?.context_window) || 0;
        if (override > 0) {
            el.textContent = `当前生效预算：${override.toLocaleString()}（来源：显式覆盖）`;
        } else if (modelWindow > 0) {
            el.textContent = `当前生效预算：${modelWindow.toLocaleString()}（来源：模型 ${loopModel} 的 context_window）`;
        } else {
            el.textContent = '当前生效预算：100,000（来源：系统默认）';
        }
    }

    function populateConfig(config) {
        const set = (id, val) => { const el = document.getElementById(id); if (el) { if (el.type === 'checkbox') el.checked = val; else el.value = val ?? ''; } };

        // Provider 账户 + 模型池 + 路由表
        _providersData = config.providers || {};
        _modelsData = config.models || {};
        _routingData = config.llm_routing || {};
        renderProviderModelView();
        renderRouting();

        // 意图解析
        set('intervention-keywords', (config.intent?.intervention_keywords || []).join(', '));
        set('intent-threshold', config.intent?.llm_confidence_threshold);
        const threshRange = document.getElementById('intent-threshold');
        if (threshRange) threshRange.dispatchEvent(new Event('input'));

        // 压缩
        // sync_token_threshold = 0/缺失 都表示「不覆盖，按模型 context_window」，输入框留空
        set('sync-token-threshold', config.compression?.sync_token_threshold || '');
        // 展示当前生效预算：显式覆盖 > agent_loop 模型 context_window > 系统默认 100000
        renderEffectiveBudget();
        set('compress-trigger-ratio', config.compression?.compress_trigger_ratio ?? 0.85);
        set('compress-target-ratio', config.compression?.compress_target_ratio ?? 0.15);
        set('keep-min-loops', config.compression?.keep_min_loops ?? 5);
        // chat 模式专属（compression.chat.*，2026-10-10 定稿）
        const chatCfg = config.compression?.chat || {};
        set('chat-round-gap-minutes', chatCfg.chat_round_gap_minutes ?? 30);
        set('chat-round-max-tasks', chatCfg.chat_round_max_tasks ?? 10);
        set('chat-heavy-loops', chatCfg.chat_heavy_loops ?? 3);
        set('chat-fold-target-ratio', chatCfg.chat_fold_target_ratio ?? 0.15);
        set('chat-keep-recent-rounds', chatCfg.chat_keep_recent_rounds ?? 10);
        set('chat-keep-recent-tokens', chatCfg.chat_keep_recent_tokens ?? 20000);
        set('chat-memory-recent-n', chatCfg.chat_memory_recent_n ?? 5);
        set('chat-memory-related-n', chatCfg.chat_memory_related_n ?? 5);
        set('chat-memory-scan-depth', chatCfg.chat_memory_scan_depth ?? 50);

        // 主动聊天
        set('proactive-enabled', config.proactive?.enabled ?? false);
        set('proactive-evaluation-interval', config.proactive?.evaluation_interval_minutes);
        set('proactive-min-interval', config.proactive?.min_interval_minutes);
        set('proactive-max-daily', config.proactive?.max_daily_messages);
        set('proactive-quiet-start', config.proactive?.quiet_hours_start);
        set('proactive-quiet-end', config.proactive?.quiet_hours_end);
        // 场景复选框
        const enabledScenes = config.proactive?.enabled_scenes || [];
        document.getElementById('proactive-scene-schedule').checked = enabledScenes.includes('schedule_reminder');
        document.getElementById('proactive-scene-follow').checked = enabledScenes.includes('conversation_follow');

        // 高级
        set('max-concurrent', config.task?.max_concurrent);

        // 电脑能力权限级别（配置缺失时用内置默认渲染）
        _caData = mergeCaConfig(config.computer_access || {});
        renderComputerAccess();

        // 回复分段（全局默认，与后端 DEFAULT_SPLITTING_CONFIG 对齐）
        const rs = config.reply_splitting || {};
        set('reply-split-enabled', rs.enabled ?? true);
        set('reply-split-pattern', rs.pattern ?? '.*?[。？！~…]+|.+$');
        set('reply-split-max-segments', rs.max_segments ?? 4);
        set('reply-split-min-chars', rs.min_split_chars ?? 30);
        set('reply-split-max-chars', rs.max_split_chars ?? 200);
        set('reply-split-interval-per-char', rs.interval_per_char_ms ?? 40);
        set('reply-split-interval-max', rs.interval_max_ms ?? 2000);
        set('reply-split-active', rs.split_active_messages ?? false);

        // 搜索（meta 驱动）
        _searchData = config.search || {};
        renderSearchView();

        // 认证与安全
        set('auth-username', config.auth?.username || 'admin');
        set('auth-enabled', config.auth?.enabled ?? false);
    }

    // ===== 以 Provider 为容器的层级渲染 =====
    function renderProviderModelView() {
        const container = document.getElementById('provider-model-container');
        if (!container) return;

        const providerNames = Object.keys(_providersData);
        if (providerNames.length === 0) {
            container.innerHTML = '<div class="empty-state">暂无 Provider，点击下方按钮添加</div>';
            updateStats();
            return;
        }

        container.innerHTML = providerNames.map(pName => providerSectionCard(pName, _providersData[pName] || {})).join('');
        updateStats();
    }

    function updateStats() {
        const statsEl = document.getElementById('provider-model-stats');
        if (!statsEl) return;
        const providerCount = Object.keys(_providersData).length;
        const modelCount = Object.keys(_modelsData).length;
        statsEl.textContent = `共 ${providerCount} 个 Provider，${modelCount} 个模型`;
    }

    function getProviderTypeLabel(typeValue) {
        const t = _providerTypes.find(t => t.value === typeValue);
        return t ? t.label : typeValue;
    }

    function providerSectionCard(pName, pCfg) {
        const modelNames = Object.keys(_modelsData).filter(m => _modelsData[m]?.provider === pName);
        const typeLabel = getProviderTypeLabel(pCfg.type);

        const modelsHtml = _capabilityGroups.map(g => {
            const groupModels = modelNames.filter(n => (_modelsData[n]?.capability || 'chat') === g.value);
            if (groupModels.length === 0) return '';
            const iconSvg = getCapabilityIcon(g.value);
            return `
                <div style="margin-bottom:16px">
                    <h3 style="font-size:13px;font-weight:600;color:var(--text);margin-bottom:8px;display:flex;align-items:center;gap:6px">
                        ${iconSvg}
                        ${escapeHtml(g.label)}（${groupModels.length}）
                    </h3>
                    <div style="display:flex;flex-direction:column;gap:8px">
                        ${groupModels.map(mName => modelCompactCard(mName, _modelsData[mName] || {})).join('')}
                    </div>
                </div>`;
        }).join('');

        return `
            <section class="provider-section" data-provider="${escapeHtml(pName)}" style="background:var(--bg-card);border:1px solid var(--border);border-radius:var(--radius);overflow:hidden;margin-bottom:16px">
                <!-- Provider 头部 -->
                <div style="padding:14px 20px;border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between">
                    <div>
                        <div style="display:flex;align-items:center;gap:8px">
                            <h2 style="font-size:14px;font-weight:600;color:var(--text)">${escapeHtml(pName)}</h2>
                            <span style="padding:2px 8px;border-radius:999px;background:var(--bg-hover);font-size:12px;color:var(--text-secondary)">${typeLabel}</span>
                        </div>
                        <p style="font-size:12px;color:var(--text-muted);margin-top:2px">Base URL: ${pCfg.base_url ? escapeHtml(pCfg.base_url) : '自动'} · 默认超时: ${pCfg.timeout_seconds ?? 60}s</p>
                    </div>
                    <div style="display:flex;align-items:center;gap:6px">
                        <button class="btn btn-secondary btn-sm" data-action="toggle-provider-edit" data-provider="${escapeAttr(pName)}">编辑</button>
                        <button class="btn btn-primary btn-sm" data-action="add-model-for-provider" data-provider="${escapeAttr(pName)}">添加模型</button>
                        <button class="btn-icon" data-action="remove-provider" data-provider="${escapeAttr(pName)}" aria-label="删除" style="color:var(--danger)">
                            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/></svg>
                        </button>
                    </div>
                </div>

                <!-- Provider 配置编辑区（可折叠） -->
                <div class="provider-edit-area" data-provider-edit="${escapeHtml(pName)}" style="display:none;padding:16px 20px;border-bottom:1px solid var(--border)">
                    <div class="form-row" style="grid-template-columns:1fr 2fr 2fr">
                        <div class="form-group" style="margin-bottom:8px">
                            <label class="form-label">类型</label>
                            <select class="form-select provider-type" data-provider-name="${escapeHtml(pName)}">
                                ${_providerTypes.map(t => `<option value="${escapeAttr(t.value)}" ${pCfg.type === t.value ? 'selected' : ''}>${escapeHtml(t.label)}</option>`).join('')}
                            </select>
                        </div>
                        <div class="form-group" style="margin-bottom:8px">
                            <label class="form-label">API Key</label>
                            <input class="form-input provider-api-key" data-provider-name="${escapeHtml(pName)}" type="password" value="${escapeHtml(pCfg.api_key || '')}" placeholder="sk-...">
                        </div>
                        <div class="form-group" style="margin-bottom:8px">
                            <label class="form-label">Base URL</label>
                            <input class="form-input provider-base-url" data-provider-name="${escapeHtml(pName)}" value="${escapeHtml(pCfg.base_url || '')}" placeholder="自动">
                        </div>
                    </div>
                    <div class="form-row" style="grid-template-columns:1fr">
                        <div class="form-group" style="margin-bottom:0;max-width:140px">
                            <label class="form-label">默认超时 (秒)</label>
                            <input class="form-input provider-timeout" data-provider-name="${escapeHtml(pName)}" type="number" value="${pCfg.timeout_seconds ?? 60}">
                        </div>
                    </div>
                    <div style="margin-top:12px;display:flex;gap:8px">
                        <button class="btn btn-primary btn-sm" data-action="save-provider-edit" data-provider="${escapeAttr(pName)}">保存</button>
                        <button class="btn btn-secondary btn-sm" data-action="toggle-provider-edit" data-provider="${escapeAttr(pName)}">取消</button>
                    </div>
                </div>

                <!-- 模型列表 -->
                <div style="padding:16px 20px">
                    ${modelNames.length > 0 ? modelsHtml : '<div class="empty-state" style="padding:12px 0 !important">暂无模型，点击右上角「添加模型」</div>'}
                </div>
            </section>`;
    }

    function getCapabilityIcon(cap) {
        switch(cap) {
            case 'chat':
                return '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>';
            case 'embedding':
                return '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/></svg>';
            case 'rerank':
                return '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m3 16 4 4 4-4"/><path d="M7 20V4"/><path d="m21 8-4-4-4 4"/><path d="M17 4v16"/></svg>';
            default:
                return '';
        }
    }

    function modelCompactCard(mName, cfg) {
        const isChat = (cfg.capability || 'chat') === 'chat';
        const providerNames = Object.keys(_providersData);
        return `
            <div class="model-compact" data-model="${escapeHtml(mName)}" style="border:1px solid var(--border);border-radius:var(--radius-sm);padding:12px;transition:border-color 0.2s">
                <div style="display:flex;align-items:flex-start;justify-content:space-between;margin-bottom:8px">
                    <div>
                        <div style="display:flex;align-items:center;gap:6px;margin-bottom:2px">
                            <span style="font-size:16px;font-weight:600;color:var(--text)">${escapeHtml(mName)}</span>
                            <span style="padding:2px 8px;border-radius:999px;background:var(--bg-hover);font-size:12px;color:var(--text-secondary)">${cfg.capability || 'chat'}</span>
                            ${cfg.provider ? `<span style="padding:2px 8px;border-radius:999px;background:var(--bg-hover);font-size:12px;color:var(--text-secondary);font-family:var(--font-mono)">@${escapeHtml(cfg.provider)}</span>` : ''}
                        </div>
                        <div style="font-size:16px;font-weight: 300;color:var(--text-muted);font-family:var(--font-mono)">${escapeHtml(cfg.model || '')}</div>
                    </div>
                    <div style="display:flex;align-items:center;gap:2px">
                        <button class="btn-icon" data-action="toggle-model-edit" data-model="${escapeAttr(mName)}" aria-label="编辑" style="padding:2px">
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
                        </button>
                        <button class="btn-icon" data-action="remove-model" data-model="${escapeAttr(mName)}" aria-label="删除" style="color:var(--danger);padding:2px">
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/></svg>
                        </button>
                    </div>
                </div>
                ${isChat ? `
                <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:6px;font-size:12px">
                    <div style="background:var(--bg-hover);border-radius:4px;padding:4px 8px">
                        <span style="color:var(--text-muted)">Temperature</span>
                        <span style="display:block;font-weight:500;margin-top:1px;color:var(--text)">${cfg.temperature ?? 0.7}</span>
                    </div>
                    <div style="background:var(--bg-hover);border-radius:4px;padding:4px 8px">
                        <span style="color:var(--text-muted)">Max Tokens</span>
                        <span style="display:block;font-weight:500;margin-top:1px;color:var(--text)">${cfg.max_tokens ?? '-'}</span>
                    </div>
                    <div style="background:var(--bg-hover);border-radius:4px;padding:4px 8px">
                        <span style="color:var(--text-muted)">Context</span>
                        <span style="display:block;font-weight:500;margin-top:1px;color:var(--text)">${cfg.context_window || '-'}</span>
                    </div>
                    <div style="background:var(--bg-hover);border-radius:4px;padding:4px 8px">
                        <span style="color:var(--text-muted)">超时</span>
                        <span style="display:block;font-weight:500;margin-top:1px;color:var(--text)">${cfg.timeout_seconds ?? 60}s</span>
                    </div>
                </div>
                ` : ''}
                <!-- 模型编辑区（可折叠） -->
                <div class="model-edit-area" data-model-edit="${escapeHtml(mName)}" style="display:none;margin-top:12px;padding-top:12px;border-top:1px solid var(--border)">
                    <div class="form-row" style="grid-template-columns:1fr 1fr 1fr 2fr">
                        <div class="form-group" style="margin-bottom:8px">
                            <label class="form-label">路由名称</label>
                            <input class="form-input model-alias" data-model-name="${escapeHtml(mName)}" value="${escapeHtml(mName)}" placeholder="如 deepseek-chat@siliconflow">
                        </div>
                        <div class="form-group" style="margin-bottom:8px">
                            <label class="form-label">能力</label>
                            <select class="form-select model-capability" data-model-name="${escapeHtml(mName)}">
                                ${_capabilityGroups.map(c => `<option value="${escapeAttr(c.value)}" ${(cfg.capability || 'chat') === c.value ? 'selected' : ''}>${escapeHtml(c.value)}</option>`).join('')}
                            </select>
                        </div>
                        <div class="form-group" style="margin-bottom:8px">
                            <label class="form-label">所属 Provider</label>
                            <select class="form-select model-provider" data-model-name="${escapeHtml(mName)}">
                                ${providerNames.map(p => `<option value="${escapeAttr(p)}" ${cfg.provider === p ? 'selected' : ''}>${escapeHtml(p)}</option>`).join('')}
                            </select>
                        </div>
                        <div class="form-group" style="margin-bottom:8px">
                            <label class="form-label">模型 ID</label>
                            <input class="form-input model-id" data-model-name="${escapeHtml(mName)}" value="${escapeHtml(cfg.model || '')}" placeholder="如 Qwen/Qwen2.5-7B-Instruct">
                        </div>
                    </div>
                    <div class="form-row model-chat-edit-fields" style="grid-template-columns:1fr 1fr 1fr;display:${isChat ? 'grid' : 'none'}">
                        <div class="form-group" style="margin-bottom:0">
                            <label class="form-label">Temperature</label>
                            <input class="form-input model-temp" data-model-name="${escapeHtml(mName)}" type="number" step="0.1" min="0" max="2" value="${cfg.temperature ?? 0.7}">
                        </div>
                        <div class="form-group" style="margin-bottom:0">
                            <label class="form-label">Max Tokens</label>
                            <input class="form-input model-max-tokens" data-model-name="${escapeHtml(mName)}" type="number" value="${cfg.max_tokens ?? ''}" placeholder="留空则不传">
                        </div>
                        <div class="form-group" style="margin-bottom:0">
                            <label class="form-label">Context Window</label>
                            <input class="form-input model-context-window" data-model-name="${escapeHtml(mName)}" type="number" value="${cfg.context_window ?? ''}" placeholder="如 131072">
                        </div>
                    </div>
                    <div class="form-row" style="grid-template-columns:1fr 2fr;margin-top:8px;align-items:center">
                        <div class="form-group" style="margin-bottom:0;max-width:140px">
                            <label class="form-label">超时 (秒)</label>
                            <input class="form-input model-timeout" data-model-name="${escapeHtml(mName)}" type="number" value="${cfg.timeout_seconds ?? 60}">
                        </div>
                        <div class="form-group model-chat-edit-fields" style="margin-bottom:0;display:${isChat ? 'flex' : 'none'};align-items:center;gap:8px">
                            <label class="toggle" style="margin:0">
                                <input type="checkbox" class="model-multimodal" data-model-name="${escapeHtml(mName)}" ${cfg.supports_multimodal ? 'checked' : ''}>
                                <span class="toggle-slider"></span>
                            </label>
                            <span style="font-size:13px;color:var(--text-secondary)">支持多模态（图片输入）</span>
                        </div>
                    </div>
                    <div style="margin-top:12px;display:flex;gap:8px">
                        <button class="btn btn-primary btn-sm" data-action="save-model-edit" data-model="${escapeAttr(mName)}">保存</button>
                        <button class="btn btn-secondary btn-sm" data-action="test-model" data-model="${escapeAttr(mName)}">测试</button>
                        <button class="btn btn-secondary btn-sm" data-action="toggle-model-edit" data-model="${escapeAttr(mName)}">取消</button>
                    </div>
                </div>
            </div>`;
    }

    // ===== Provider / Model 编辑折叠 =====
    window._toggleProviderEdit = function(pName) {
        const area = document.querySelector(`[data-provider-edit="${cssEscape(pName)}"]`);
        if (area) {
            area.style.display = area.style.display === 'none' ? 'block' : 'none';
        }
    };

    window._toggleModelEdit = function(mName) {
        const area = document.querySelector(`[data-model-edit="${cssEscape(mName)}"]`);
        if (area) {
            area.style.display = area.style.display === 'none' ? 'block' : 'none';
        }
    };

    window._saveModelEdit = async function(mName) {
        const getVal = (cls) => {
            const el = document.querySelector(`.${cls}[data-model-name="${cssEscape(mName)}"]`);
            return el ? el.value : '';
        };
        const getChecked = (cls) => {
            const el = document.querySelector(`.${cls}[data-model-name="${cssEscape(mName)}"]`);
            return el ? el.checked : false;
        };
        const capability = getVal('model-capability') || 'chat';
        const entry = {
            provider: getVal('model-provider'),
            capability: capability,
            model: getVal('model-id'),
            timeout_seconds: parseInt(getVal('model-timeout')) || 60,
        };
        const ctxWindow = parseInt(getVal('model-context-window'));
        if (ctxWindow) entry.context_window = ctxWindow;
        if (capability === 'chat') {
            entry.temperature = parseFloat(getVal('model-temp')) || 0.7;
            const maxTokens = parseInt(getVal('model-max-tokens'));
            if (maxTokens) entry.max_tokens = maxTokens;
            entry.supports_multimodal = getChecked('model-multimodal');
        }
        // 路由名是 models 段的键 + llm_routing 的引用值，改名须同步迁移路由表，
        // 否则路由会指向已不存在的旧键。
        const newName = (getVal('model-alias') || '').trim();
        if (!newName) { showToast('路由名称不能为空', 'error'); return; }
        const renamed = newName !== mName;
        if (renamed && _modelsData[newName]) {
            showToast(`路由名「${newName}」已被其他模型占用`, 'error');
            return;
        }
        if (renamed) {
            delete _modelsData[mName];
            for (const key of Object.keys(_routingData)) {
                const list = _routingData[key];
                if (Array.isArray(list)) {
                    _routingData[key] = list.map(n => (n === mName ? newName : n));
                } else if (list === mName) {
                    _routingData[key] = newName;
                }
            }
        }
        _modelsData[newName] = entry;
        renderProviderModelView();
        renderRouting();
        await saveModels();
        if (renamed) await saveRouting();
    };

    window._saveProviderEdit = function(pName) {
        const getVal = (cls) => {
            const el = document.querySelector(`.${cls}[data-provider-name="${cssEscape(pName)}"]`);
            return el ? el.value : '';
        };
        _providersData[pName] = {
            type: getVal('provider-type'),
            api_key: getVal('provider-api-key'),
            base_url: getVal('provider-base-url') || null,
            timeout_seconds: parseInt(getVal('provider-timeout')) || 60,
        };
        renderProviderModelView();
        renderRouting();
        saveProviders();
    };

    window._addModelForProvider = function(pName) {
        _currentAddProvider = pName;
        const modal = document.getElementById('model-add-modal');
        document.getElementById('model-add-title').textContent = `添加模型到 ${pName}`;
        // 重置表单
        document.getElementById('model-add-name').value = '';
        document.getElementById('model-add-id').value = '';
        const listSel = document.getElementById('model-add-list');
        listSel.innerHTML = '';
        _modelListLoaded = false;
        window._closeModelList();
        document.getElementById('model-add-context').value = '';
        document.getElementById('model-add-temp').value = '0.7';
        document.getElementById('model-add-maxtokens').value = '';
        document.getElementById('model-add-multimodal').checked = false;
        document.getElementById('model-add-fetch-status').textContent = '';
        // 能力下拉（后端驱动）
        const capSel = document.getElementById('model-add-capability');
        capSel.innerHTML = _capabilityGroups.map(c => `<option value="${escapeAttr(c.value)}">${escapeHtml(c.label)}</option>`).join('');
        capSel.value = 'chat';
        document.querySelector('.model-add-chat-fields').style.display = 'grid';
        // 展开弹窗并自动拉取模型列表
        modal.classList.remove('hidden');
        window._fetchProviderModels();
    };

    window._closeModelAddModal = function() {
        document.getElementById('model-add-modal').classList.add('hidden');
    };

    window._fetchProviderModels = async function() {
        const status = document.getElementById('model-add-fetch-status');
        const sel = document.getElementById('model-add-list');
        status.textContent = '获取中…';
        try {
            const data = await API.get(`/api/config/providers/${encodeURIComponent(_currentAddProvider)}/models`);
            const models = data.models || [];
            _modelListLoaded = true;
            if (models.length === 0) {
                status.textContent = '该 provider 未返回模型，请手动输入';
            } else {
                status.textContent = `共 ${models.length} 个`;
                sel.innerHTML = models.map(m => `<option value="${escapeHtml(m)}">${escapeHtml(m)}</option>`).join('');
            }
        } catch (e) {
            status.textContent = '获取失败，请手动输入';
        }
    };

    // 选择模型浮层：默认隐藏，点击「选择模型」展开；列表未加载则先拉取
    window._toggleModelList = function() {
        const pop = document.getElementById('model-add-list-pop');
        if (pop.classList.contains('hidden')) {
            pop.classList.remove('hidden');
            const sel = document.getElementById('model-add-list');
            if (!_modelListLoaded || sel.options.length === 0) {
                window._fetchProviderModels();
            }
        } else {
            window._closeModelList();
        }
    };

    window._closeModelList = function() {
        const pop = document.getElementById('model-add-list-pop');
        if (pop) pop.classList.add('hidden');
    };

    // 点击浮层外部时自动收起
    document.addEventListener('click', function(e) {
        const pop = document.getElementById('model-add-list-pop');
        if (!pop || pop.classList.contains('hidden')) return;
        const picker = pop.closest('.model-add-picker');
        if (picker && !picker.contains(e.target)) {
            pop.classList.add('hidden');
        }
    });

    // 生成不冲突的默认路由名：裸模型名 → 模型名@渠道 → 模型名@渠道-2。
    // 同一模型 ID 挂到不同渠道（如 DeepSeek 官方 + SiliconFlow）是合法配置，
    // 而路由名是 models 段的键、也是 llm_routing 唯一能引用的标识，必须唯一。
    function suggestModelAlias(modelId, providerName) {
        const base = (modelId || '').split('/').pop().trim() || 'model';
        if (!_modelsData[base]) return base;
        const qualified = `${base}@${providerName}`;
        if (!_modelsData[qualified]) return qualified;
        let i = 2;
        while (_modelsData[`${qualified}-${i}`]) i++;
        return `${qualified}-${i}`;
    }

    // 路由项展示名：别名后附所属渠道，避免同名模型跨渠道时分不清
    function modelRoutingLabel(name) {
        const provider = _modelsData[name]?.provider;
        return provider ? `${name} · ${provider}` : name;
    }

    // 从列表选择模型：镜像到输入框、路由名跟随所选模型、查目录自动填充
    window._onModelAddListChange = function() {
        const sel = document.getElementById('model-add-list');
        const input = document.getElementById('model-add-id');
        if (sel.value) {
            input.value = sel.value;
            // 路由名称跟随所选模型（取 / 最后一段）；同名条目已存在时补 @渠道 区分
            document.getElementById('model-add-name').value =
                suggestModelAlias(sel.value, _currentAddProvider);
        }
        applyCatalogAutofill(input.value);
        window._closeModelList();
    };

    // 手动输入模型 id：仅查目录自动填充，不回写输入框
    window._onModelAddInputChange = function() {
        applyCatalogAutofill(document.getElementById('model-add-id').value);
    };

    window._onModelAddCapabilityChange = function() {
        const isChat = (document.getElementById('model-add-capability').value || 'chat') === 'chat';
        document.querySelector('.model-add-chat-fields').style.display = isChat ? 'grid' : 'none';
    };

    function applyCatalogAutofill(modelId) {
        const norm = (modelId || '').split('/').pop().trim();
        const entry = norm ? (_modelCatalog[norm] || null) : null;
        const capSel = document.getElementById('model-add-capability');
        const ctx = document.getElementById('model-add-context');
        const temp = document.getElementById('model-add-temp');
        const max = document.getElementById('model-add-maxtokens');
        const mm = document.getElementById('model-add-multimodal');
        // 先清空/回到默认，避免上一个模型的残留值
        capSel.value = 'chat';
        ctx.value = '';
        temp.value = '0.7';
        max.value = '';
        mm.checked = false;
        // 命中目录则按条目覆盖（未定义字段保持默认，不再残留旧值）
        if (entry) {
            if (entry.capability) capSel.value = entry.capability;
            if (entry.context_window != null) ctx.value = entry.context_window;
            if (entry.temperature != null) temp.value = entry.temperature;
            if (entry.max_tokens != null) max.value = entry.max_tokens;
            if (entry.supports_multimodal != null) mm.checked = entry.supports_multimodal;
        }
        window._onModelAddCapabilityChange();
    }

    window._confirmAddModel = function() {
        const name = document.getElementById('model-add-name').value.trim();
        const modelId = document.getElementById('model-add-id').value.trim();
        const cap = document.getElementById('model-add-capability').value || 'chat';
        if (!name) { showToast('请填写路由名称', 'error'); return; }
        if (!modelId) { showToast('请选择或输入模型 ID', 'error'); return; }
        if (_modelsData[name]) {
            showToast(
                `路由名「${name}」已存在，可改用 ` +
                `${suggestModelAlias(modelId, _currentAddProvider)} 以区分不同渠道`,
                'error',
            );
            return;
        }
        const entry = {
            provider: _currentAddProvider,
            capability: cap,
            model: modelId,
            timeout_seconds: 60,
        };
        const ctx = parseInt(document.getElementById('model-add-context').value);
        if (ctx) entry.context_window = ctx;
        if (cap === 'chat') {
            entry.temperature = parseFloat(document.getElementById('model-add-temp').value) || 0.7;
            const addMaxTokens = parseInt(document.getElementById('model-add-maxtokens').value);
            if (addMaxTokens) entry.max_tokens = addMaxTokens;
            entry.supports_multimodal = document.getElementById('model-add-multimodal').checked;
        }
        _modelsData[name] = entry;
        window._closeModelAddModal();
        renderProviderModelView();
        renderRouting();
        saveModels();
    };

    function escapeHtml(str) {
        if (!str) return '';
        return String(str).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
    }

    // 根据路由用途获取匹配的模型列表
    function getModelsForPurpose(purposeKey) {
        const requiredCap = PURPOSE_CAPABILITY_MAP[purposeKey] || 'chat';
        return Object.keys(_modelsData).filter(name => {
            const model = _modelsData[name];
            const cap = (model && model.capability) || 'chat';
            return cap === requiredCap;
        });
    }

    // ===== 路由表渲染（引用模型名，按用途过滤模型下拉框） =====
    function renderRouting() {
        const container = document.getElementById('routing-table');
        if (!container) return;

        const allModelNames = Object.keys(_modelsData);
        if (allModelNames.length === 0) {
            container.innerHTML = '<div class="empty-state">请先在「模型配置」页添加模型，然后配置用途路由</div>';
            return;
        }

        container.innerHTML = _routingPurposes.map(p => {
            // 兼容旧格式（字符串）和新格式（数组）
            let models = _routingData[p.key];
            if (typeof models === 'string') {
                models = [models];
            } else if (!Array.isArray(models)) {
                models = [];
            }

            // 过滤掉不在当前模型池中的项（可能已删除的模型）
            models = models.filter(name => allModelNames.includes(name));

            // 按用途过滤可选模型
            const availableModels = getModelsForPurpose(p.key);
            const requiredCap = PURPOSE_CAPABILITY_MAP[p.key] || 'chat';
            const capLabel = (_capabilityGroups.find(g => g.value === requiredCap) || {}).label || requiredCap;

            // 合并到本用途的用途（如 compression 跟随 agent_loop），只作提示，不出独立配置框
            const mergedLabels = Object.values(_routingMirrors)
                .filter(m => m && m.follows === p.key)
                .map(m => m.label || '');
            const mergedHint = mergedLabels.length
                ? `<div style="font-size:12px;color:var(--text-muted);margin-top:4px">同时用于${mergedLabels.map(escapeHtml).join('、')}</div>`
                : '';

            return `
                <div class="form-row" style="grid-template-columns:1fr 2fr;align-items:start;padding:12px 0;border-bottom:1px solid var(--border-light)">
                    <label class="form-label" style="margin-bottom:0;font-size:14px;font-weight:600;color:var(--text-primary)">${p.label}${mergedHint}</label>
                    <div>
                        ${models.length > 0 ? `
                            <div class="routing-provider-list" data-purpose="${escapeAttr(p.key)}" style="display:flex;flex-direction:column;gap:6px;margin-bottom:8px">
                                ${models.map((m, idx) => `
                                    <span class="routing-tag" data-model="${escapeHtml(m)}" style="background:var(--bg-secondary);padding:6px 12px;border-radius:var(--radius-sm);font-size:14px;display:flex;align-items:center;gap:8px;border:1px solid var(--border-light)">
                                        <span style="width:18px;text-align:center;font-size:12px;color:var(--text-muted);flex:none">${idx + 1}</span>
                                        <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escapeHtml(modelRoutingLabel(m))}${idx === 0 ? '<span style="font-size:12px;color:var(--text-muted);margin-left:6px">主模型</span>' : ''}</span>
                                        <button type="button" data-action="move-routing-model" data-purpose="${escapeAttr(p.key)}" data-index="${idx}" data-delta="-1" style="background:none;border:none;cursor:${idx > 0 ? 'pointer' : 'default'};color:${idx > 0 ? 'var(--text-secondary)' : 'var(--text-muted)'};font-size:14px;line-height:1;flex:none" ${idx === 0 ? 'disabled' : ''} aria-label="上移">↑</button>
                                        <button type="button" data-action="move-routing-model" data-purpose="${escapeAttr(p.key)}" data-index="${idx}" data-delta="1" style="background:none;border:none;cursor:${idx < models.length - 1 ? 'pointer' : 'default'};color:${idx < models.length - 1 ? 'var(--text-secondary)' : 'var(--text-muted)'};font-size:14px;line-height:1;flex:none" ${idx === models.length - 1 ? 'disabled' : ''} aria-label="下移">↓</button>
                                        <button type="button" data-action="remove-routing-provider" data-purpose="${escapeAttr(p.key)}" data-index="${idx}" style="background:none;border:none;cursor:pointer;color:var(--danger);font-size:16px;line-height:1;flex:none" aria-label="移除">&times;</button>
                                    </span>
                                `).join('')}
                            </div>
                        ` : `
                            <div class="routing-provider-list" data-purpose="${escapeAttr(p.key)}" style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:8px;min-height:32px">
                                <span style="color:var(--danger);font-size:14px;font-style:italic">⚠ 未配置模型 — 调用该用途时将报错</span>
                            </div>
                        `}
                        <select class="form-select routing-add-select" data-purpose="${escapeAttr(p.key)}" style="font-size:14px;width:auto;display:inline-block;padding:6px 12px">
                            <option value="">+ 添加模型${availableModels.length < allModelNames.length ? '（仅显示' + capLabel + '）' : ''}</option>
                            ${availableModels.map(n => `<option value="${escapeHtml(n)}">${escapeHtml(modelRoutingLabel(n))}</option>`).join('')}
                            ${availableModels.length === 0 ? '<option value="" disabled>无可用模型，请先在模型配置中添加' + capLabel + '</option>' : ''}
                        </select>
                    </div>
                </div>`;
        }).join('');
    }

    // ===== 保存 =====
    function showToast(msg, type = 'success') {
        const toast = document.createElement('div');
        toast.style.cssText = `position:fixed;bottom:24px;right:24px;z-index:300;padding:10px 20px;border-radius:var(--radius);background:${type === 'error' ? 'var(--danger)' : 'var(--success)'};color:#fff;font-size:13px;font-weight:500;animation:slideUp 0.2s ease;`;
        toast.textContent = msg;
        document.body.appendChild(toast);
        setTimeout(() => toast.remove(), 3000);
    }

    function collectProviders() {
        const providers = {};
        document.querySelectorAll('.provider-card').forEach(card => {
            const nameInput = card.querySelector('strong');
            const name = nameInput ? nameInput.textContent.trim() : '';
            if (!name) return;
            const getVal = (cls) => {
                const el = card.querySelector('.' + cls);
                return el ? el.value : '';
            };
            providers[name] = {
                type: getVal('provider-type'),
                api_key: getVal('provider-api-key'),
                base_url: getVal('provider-base-url') || null,
                timeout_seconds: parseInt(getVal('provider-timeout')) || 60,
            };
        });
        return providers;
    }

    function collectModels() {
        const models = {};
        document.querySelectorAll('.model-card').forEach(card => {
            const nameInput = card.querySelector('strong');
            const name = nameInput ? nameInput.textContent.trim() : '';
            if (!name) return;
            const getVal = (cls) => {
                const el = card.querySelector('.' + cls);
                return el ? el.value : '';
            };
            const getChecked = (cls) => {
                const el = card.querySelector('.' + cls);
                return el ? el.checked : false;
            };
            const capability = getVal('model-capability') || 'chat';
            const entry = {
                provider: getVal('model-provider'),
                capability: capability,
                model: getVal('model-id'),
                timeout_seconds: parseInt(getVal('model-timeout')) || 60,
            };
            const ctxWindow = parseInt(getVal('model-context-window'));
            if (ctxWindow) entry.context_window = ctxWindow;
            // 仅 chat 模型下发采样/多模态参数
            if (capability === 'chat') {
                entry.temperature = parseFloat(getVal('model-temp')) || 0.7;
                const maxTokens = parseInt(getVal('model-max-tokens'));
            if (maxTokens) entry.max_tokens = maxTokens;
                entry.supports_multimodal = getChecked('model-multimodal');
            }
            models[name] = entry;
        });
        return models;
    }

    async function saveProviders() {
        try {
            await API.put('/api/config', { providers: _providersData });
            showToast('Provider 账户已保存');
        } catch (e) { showToast('保存失败: ' + e.message, 'error'); }
    }

    async function saveModels(silent = false) {
        try {
            await API.put('/api/config', { models: _modelsData });
            renderEffectiveBudget();
            if (!silent) showToast('模型配置已保存，Provider 正在重载');
        } catch (e) { showToast('保存失败: ' + e.message, 'error'); }
    }

    async function saveRouting() {
        // 以 _routingData 为准（渲染的 tag 里含序号/按钮文字，不再从 DOM 解析）；
        // 过滤已删除的模型，全用途完整替换（未配置用途保存为空数组）
        const routing = {};
        for (const p of _routingPurposes) {
            let list = _routingData[p.key];
            if (typeof list === 'string') list = [list];
            if (!Array.isArray(list)) list = [];
            routing[p.key] = list.filter(n => _modelsData[n]);
        }
        // 合并用途（compression 等）跟随主用途：底层仍是独立键，值写成与主用途一致
        for (const [key, mirror] of Object.entries(_routingMirrors)) {
            if (!mirror || !mirror.follows) continue;
            routing[key] = [...(routing[mirror.follows] || [])];
        }
        _routingData = routing;
        try {
            await API.put('/api/config', { llm_routing: routing });
            renderEffectiveBudget();
            showToast('路由表已保存，Provider 正在重载');
        } catch (e) { showToast('保存失败: ' + e.message, 'error'); }
    }

    function _normalizeRoutingList(purpose) {
        let list = _routingData[purpose];
        if (typeof list === 'string') list = [list];
        if (!Array.isArray(list)) list = [];
        _routingData[purpose] = list;
        return list;
    }

    // 添加降级 Provider
    window._addRoutingProvider = function(purpose, modelName) {
        if (!modelName) return;

        const list = _normalizeRoutingList(purpose);

        // 避免重复
        if (list.includes(modelName)) {
            showToast('该模型已在列表中', 'error');
            return;
        }

        list.push(modelName);
        renderRouting();
    };

    // 移动模型调整降级顺序（delta: -1 上移 / 1 下移）
    window._moveRoutingModel = function(purpose, index, delta) {
        const list = _normalizeRoutingList(purpose);
        const target = index + delta;
        if (index < 0 || target < 0 || target >= list.length) return;
        [list[index], list[target]] = [list[target], list[index]];
        renderRouting();
    };

    // 删除模型（允许删除任意项，含唯一模型；该用途未配置时调用将报错）
    window._removeRoutingProvider = function(purpose, index) {
        const list = _normalizeRoutingList(purpose);
        if (index < 0 || index >= list.length) return;
        list.splice(index, 1);
        renderRouting();
    };

    function addProvider() {
        const name = prompt('请输入 Provider 账户名称（如 siliconflow、deepseek）：');
        if (!name) return;
        if (_providersData[name]) {
            showToast('Provider 名称已存在', 'error');
            return;
        }
        _providersData[name] = { type: 'siliconflow', api_key: '', base_url: null, timeout_seconds: 60 };
        renderProviderModelView();
        renderRouting();
        saveProviders();
        // 自动展开编辑区
        setTimeout(() => window._toggleProviderEdit(name), 100);
    }

    window._removeProvider = async function(name) {
        const refModels = Object.entries(_modelsData)
            .filter(([, m]) => m.provider === name).map(([n]) => n);
        const hint = refModels.length
            ? `\n以下模型引用了此账户，将被一并删除：${refModels.join(', ')}\n路由表中引用这些模型的配置也会同步移除。`
            : '';
        if (!(await showConfirmModal(`确定删除 Provider 账户 "${name}"？${hint}`))) return;
        delete _providersData[name];
        // 同时删除关联的模型
        refModels.forEach(m => delete _modelsData[m]);
        // 同步清理路由表中对这些模型的引用
        for (const key of Object.keys(_routingData)) {
            const list = _routingData[key];
            if (Array.isArray(list)) {
                _routingData[key] = list.filter(n => !refModels.includes(n));
            } else if (typeof list === 'string' && refModels.includes(list)) {
                _routingData[key] = [];
            }
        }
        renderProviderModelView();
        renderRouting();
        await saveProviders();
        await saveModels();
        if (refModels.length) await saveRouting();
    };

    window._removeModel = async function(name) {
        if (!(await showConfirmModal(`确定删除模型 "${name}"？路由表中引用此模型的项将被移除。`))) return;
        delete _modelsData[name];
        // 清理路由表引用
        for (const key of Object.keys(_routingData)) {
            const list = _routingData[key];
            if (Array.isArray(list)) {
                _routingData[key] = list.filter(n => n !== name);
            } else if (list === name) {
                delete _routingData[key];
            }
        }
        renderProviderModelView();
        renderRouting();
        await saveModels();
        await saveRouting();
    };

    // 按模型单独测试连接（测试基于已保存配置，先静默保存当前表单）
    window._testModel = async function(mName) {
        if (_modelsData[mName]) await saveModels(true);
        showToast(`正在测试 ${mName} …`);
        try {
            const result = await API.post('/api/config/test-llm', { model: mName });
            if (result.success) {
                showToast(`${mName} 连接成功！延迟: ${result.latency_ms}ms`);
            } else {
                showToast(`${mName} 连接失败: ${result.error || '未知错误'}`, 'error');
            }
        } catch (e) { showToast(`测试失败: ${e.message}`, 'error'); }
    };

    async function saveIntent() {
        const data = {
            intent: {
                intervention_keywords: (document.getElementById('intervention-keywords')?.value || '').split(',').map(s => s.trim()).filter(Boolean),
                llm_confidence_threshold: parseFloat(document.getElementById('intent-threshold')?.value || 0.7),
            }
        };
        try {
            await API.put('/api/config', data);
            showToast('意图解析配置已保存');
        } catch (e) { showToast('保存失败', 'error'); }
    }

    async function saveCompression() {
        // 公共键 + chat 分节（compression.chat.*）；chat 九项由本页整体接管
        const num = (id, fallback) => {
            const raw = (document.getElementById(id)?.value ?? '').toString().trim();
            const v = parseFloat(raw);
            return Number.isFinite(v) ? v : fallback;
        };
        const budgetRaw = (document.getElementById('sync-token-threshold')?.value ?? '').toString().trim();
        const triggerRatio = num('compress-trigger-ratio', 0.85);
        // 目标比例必须低于触发比例，否则滞回失效（每轮反复折叠）
        const targetCeil = triggerRatio - 0.05;
        const data = {
            compression: {
                // 留空 → 写 0：后端视 0 为「未显式配置」，预算回到模型 context_window
                sync_token_threshold: budgetRaw ? parseInt(budgetRaw) || 0 : 0,
                compress_trigger_ratio: triggerRatio,
                compress_target_ratio: Math.min(num('compress-target-ratio', 0.15), targetCeil),
                keep_min_loops: Math.max(1, parseInt(num('keep-min-loops', 5)) || 5),
                chat: {
                    chat_round_gap_minutes: Math.max(1, parseInt(num('chat-round-gap-minutes', 30)) || 30),
                    chat_round_max_tasks: Math.max(2, parseInt(num('chat-round-max-tasks', 10)) || 10),
                    chat_heavy_loops: Math.max(1, parseInt(num('chat-heavy-loops', 3)) || 3),
                    chat_fold_target_ratio: Math.min(num('chat-fold-target-ratio', 0.15), targetCeil),
                    chat_keep_recent_rounds: Math.max(1, parseInt(num('chat-keep-recent-rounds', 10)) || 10),
                    chat_keep_recent_tokens: Math.max(1000, parseInt(num('chat-keep-recent-tokens', 20000)) || 20000),
                    chat_memory_recent_n: Math.max(0, parseInt(num('chat-memory-recent-n', 5)) || 0),
                    chat_memory_related_n: Math.max(0, parseInt(num('chat-memory-related-n', 5)) || 0),
                    chat_memory_scan_depth: Math.max(1, parseInt(num('chat-memory-scan-depth', 50)) || 50),
                },
            }
        };
        try {
            await API.put('/api/config', data);
            renderEffectiveBudget();
            showToast('压缩配置已保存');
        } catch (e) { showToast('保存失败: ' + e.message, 'error'); }
    }

    async function saveProactive() {
        const enabledScenes = [];
        if (document.getElementById('proactive-scene-schedule')?.checked) enabledScenes.push('schedule_reminder');
        if (document.getElementById('proactive-scene-follow')?.checked) enabledScenes.push('conversation_follow');

        const data = {
            enabled: document.getElementById('proactive-enabled')?.checked ?? false,
            evaluation_interval_minutes: parseInt(document.getElementById('proactive-evaluation-interval')?.value || 30),
            min_interval_minutes: parseInt(document.getElementById('proactive-min-interval')?.value || 60),
            max_daily_messages: parseInt(document.getElementById('proactive-max-daily')?.value || 8),
            quiet_hours_start: document.getElementById('proactive-quiet-start')?.value || '23:00',
            quiet_hours_end: document.getElementById('proactive-quiet-end')?.value || '08:00',
            enabled_scenes: enabledScenes,
        };
        try {
            // 正确端点：/api/proactive/config（原 PUT /api/config 会静默丢弃 proactive 段）
            const result = await API.put('/api/proactive/config', data);
            if (result && result.success === false) {
                showToast(result.error || '保存失败', 'error');
                return;
            }
            showToast('主动聊天配置已保存');
        } catch (e) { showToast('保存失败: ' + e.message, 'error'); }
    }

    async function testProactive() {
        try {
            const result = await API.post('/api/proactive/trigger', {});
            if (result.success) {
                showToast('评估已触发，请查看日志');
            } else {
                showToast('触发失败: ' + (result.error || '未知错误'), 'error');
            }
        } catch (e) { showToast('触发失败: ' + e.message, 'error'); }
    }

    async function saveAdvanced() {
        const maxConcurrent = parseInt(document.getElementById('max-concurrent')?.value || '3', 10);
        // 后端实际读取 task.max_concurrent（修复 bug 5.5：此前写 advanced.max_concurrent_tasks 不生效）
        const data = {
            task: {
                max_concurrent: maxConcurrent,
            },
        };
        try {
            await API.put('/api/config', data);
            showToast('高级设置已保存');
        } catch (e) { showToast('保存失败: ' + e.message, 'error'); }
    }

    // ===== 电脑能力权限级别（computer_access）=====
    function mergeCaConfig(userCfg) {
        const merged = {
            default_level: userCfg.default_level || CA_DEFAULTS.default_level,
            levels: {},
            danger_rules: userCfg.danger_rules || {},
        };
        CA_LEVELS.forEach(level => {
            merged.levels[level] = Object.assign({}, CA_DEFAULTS.levels[level], (userCfg.levels || {})[level] || {});
        });
        return merged;
    }

    function renderComputerAccess() {
        const defSel = document.getElementById('ca-default-level');
        if (defSel) defSel.value = _caData.default_level || 'local';
        const box = document.getElementById('ca-levels-container');
        if (!box) return;
        box.innerHTML = CA_LEVELS.map(level => {
            const cfg = _caData.levels[level] || {};
            const caps = cfg.capabilities || [];
            const all = caps.includes('*');
            const tagBoxes = CA_CAPABILITY_TAGS.map(tag => `
                <label class="checkbox-label" style="display:inline-flex;margin-right:12px">
                    <input type="checkbox" data-ca-level="${level}" data-ca-tag="${tag}" ${caps.includes(tag) || all ? 'checked' : ''} ${all ? 'disabled' : ''}>
                    <span>${tag}</span>
                </label>`).join('');
            return `
            <div style="border:1px solid var(--border);border-radius:var(--radius-sm);padding:12px;margin-bottom:10px">
                <div style="display:flex;align-items:center;gap:12px;margin-bottom:8px">
                    <strong style="font-size:13px">${CA_LEVEL_LABELS[level]}</strong>
                    <label class="checkbox-label" style="display:inline-flex">
                        <input type="checkbox" data-ca-all="${level}" ${all ? 'checked' : ''}>
                        <span>全部能力 (*)</span>
                    </label>
                </div>
                <div>${tagBoxes}</div>
                <div class="form-row" style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:8px">
                    <div class="form-group" style="margin:0">
                        <label class="form-label">额外放行工具（逗号分隔）</label>
                        <input id="ca-extra-allow-${level}" class="form-input" value="${escapeHtml((cfg.extra_allow || []).join(', '))}">
                    </div>
                    <div class="form-group" style="margin:0">
                        <label class="form-label">额外禁用工具（逗号分隔）</label>
                        <input id="ca-extra-deny-${level}" class="form-input" value="${escapeHtml((cfg.extra_deny || []).join(', '))}">
                    </div>
                </div>
            </div>`;
        }).join('');
        // "全部能力" 勾选时禁用/恢复各标签复选框（视觉上全部选中）
        box.querySelectorAll('input[data-ca-all]').forEach(cb => {
            cb.addEventListener('change', () => {
                const level = cb.dataset.caAll;
                box.querySelectorAll(`input[data-ca-level="${cssEscape(level)}"]`).forEach(t => {
                    t.disabled = cb.checked;
                    if (cb.checked) t.checked = true;
                });
            });
        });
        renderCaDangerGroups();
    }

    function caRuleRowHtml(rule = {}) {
        const action = rule.action || 'block';
        return `
        <div class="ca-rule" style="display:grid;grid-template-columns:2fr 1fr 1fr 2fr auto;gap:8px;margin-bottom:6px;align-items:center">
            <input class="form-input ca-rule-pattern" placeholder="正则，如 rm\\s+-rf\\s+/" value="${escapeHtml(rule.pattern || '')}">
            <input class="form-input ca-rule-match" placeholder="参数名（如 command）" value="${escapeHtml(rule.match || '')}">
            <select class="form-select ca-rule-action">
                <option value="block" ${action === 'block' ? 'selected' : ''}>block — 拒绝</option>
                <option value="confirm" ${action === 'confirm' ? 'selected' : ''}>confirm — 转审批</option>
            </select>
            <input class="form-input ca-rule-desc" placeholder="拒绝理由（可选，面向 LLM）" value="${escapeHtml(rule.description || '')}">
            <button type="button" class="btn-icon ca-del-rule" aria-label="删除规则" style="cursor:pointer">&times;</button>
        </div>`;
    }

    function caGroupHtml(toolName, rules) {
        return `
        <div class="ca-danger-group" style="border:1px solid var(--border);border-radius:var(--radius-sm);padding:12px;margin-bottom:10px">
            <div style="display:flex;gap:8px;align-items:center;margin-bottom:8px">
                <input class="form-input ca-tool-name" placeholder="工具名，如 command_executor" value="${escapeHtml(toolName)}" style="max-width:260px">
                <button type="button" class="btn btn-secondary btn-sm ca-add-rule">添加规则</button>
                <button type="button" class="btn btn-danger btn-sm ca-del-group" style="margin-left:auto">删除组</button>
            </div>
            <div class="ca-rules">${(rules || []).map(caRuleRowHtml).join('')}</div>
        </div>`;
    }

    function renderCaDangerGroups() {
        const box = document.getElementById('ca-danger-container');
        if (!box) return;
        const rules = _caData.danger_rules || {};
        const tools = Object.keys(rules);
        box.innerHTML = tools.length
            ? tools.map(t => caGroupHtml(t, rules[t])).join('')
            : '<div class="empty-state">暂无自定义规则（各工具使用内置默认规则）</div>';
        bindCaDangerEvents(box);
    }

    function bindCaDangerEvents(box) {
        box.querySelectorAll('.ca-del-group').forEach(btn => {
            btn.addEventListener('click', () => {
                btn.closest('.ca-danger-group').remove();
                if (!box.querySelector('.ca-danger-group')) {
                    box.innerHTML = '<div class="empty-state">暂无自定义规则（各工具使用内置默认规则）</div>';
                }
            });
        });
        box.querySelectorAll('.ca-add-rule').forEach(btn => {
            btn.addEventListener('click', () => {
                const group = btn.closest('.ca-danger-group');
                const rulesBox = group.querySelector('.ca-rules');
                rulesBox.insertAdjacentHTML('beforeend', caRuleRowHtml());
                rulesBox.querySelectorAll('.ca-del-rule').forEach(bindDelRule);
            });
        });
        box.querySelectorAll('.ca-del-rule').forEach(bindDelRule);
    }

    function bindDelRule(btn) {
        btn.addEventListener('click', () => btn.closest('.ca-rule').remove());
    }

    function addCaDangerGroup() {
        const box = document.getElementById('ca-danger-container');
        if (!box) return;
        box.querySelector('.empty-state')?.remove();
        box.insertAdjacentHTML('beforeend', caGroupHtml('', []));
        bindCaDangerEvents(box);
    }

    async function saveComputerAccess() {
        const levels = {};
        for (const level of CA_LEVELS) {
            const allChecked = document.querySelector(`input[data-ca-all="${cssEscape(level)}"]`)?.checked;
            const caps = allChecked
                ? ['*']
                : CA_CAPABILITY_TAGS.filter(tag =>
                    document.querySelector(`input[data-ca-level="${cssEscape(level)}"][data-ca-tag="${cssEscape(tag)}"]`)?.checked);
            const list = id => (document.getElementById(id)?.value || '').split(',').map(s => s.trim()).filter(Boolean);
            levels[level] = {
                capabilities: caps,
                extra_allow: list(`ca-extra-allow-${level}`),
                extra_deny: list(`ca-extra-deny-${level}`),
            };
        }
        const dangerRules = {};
        document.querySelectorAll('.ca-danger-group').forEach(g => {
            const tool = g.querySelector('.ca-tool-name')?.value.trim();
            if (!tool) return;
            const rules = [];
            g.querySelectorAll('.ca-rule').forEach(row => {
                const pattern = row.querySelector('.ca-rule-pattern')?.value.trim();
                if (!pattern) return;
                const rule = {
                    pattern,
                    match: row.querySelector('.ca-rule-match')?.value.trim() || 'command',
                    action: row.querySelector('.ca-rule-action')?.value || 'block',
                };
                const desc = row.querySelector('.ca-rule-desc')?.value.trim();
                if (desc) rule.description = desc;
                rules.push(rule);
            });
            if (rules.length) dangerRules[tool] = rules;
        });
        const data = {
            computer_access: {
                default_level: document.getElementById('ca-default-level')?.value || 'local',
                levels,
                danger_rules: dangerRules,
            },
        };
        try {
            await API.put('/api/config', data);
            showToast('电脑能力配置已保存');
        } catch (e) { showToast('保存失败: ' + e.message, 'error'); }
    }

    async function saveReplySplit() {
        const maxSegments = parseInt(document.getElementById('reply-split-max-segments')?.value || '4', 10);
        const minSplitChars = parseInt(document.getElementById('reply-split-min-chars')?.value || '30', 10);
        const maxSplitChars = parseInt(document.getElementById('reply-split-max-chars')?.value || '200', 10);
        const intervalPerChar = parseInt(document.getElementById('reply-split-interval-per-char')?.value || '40', 10);
        const intervalMax = parseInt(document.getElementById('reply-split-interval-max')?.value || '2000', 10);
        if (!(maxSegments >= 1)) {
            showToast('最大分段数至少为 1', 'error');
            return;
        }
        if (!(minSplitChars >= 1)) {
            showToast('最小分段字符数至少为 1', 'error');
            return;
        }
        if (!(maxSplitChars >= 0)) {
            showToast('最大分段字符数需为非负数（0 = 不设上限）', 'error');
            return;
        }
        if (maxSplitChars > 0 && maxSplitChars <= minSplitChars) {
            showToast('最大分段字符数需大于最小分段字符数，否则永远不会分段', 'error');
            return;
        }
        if (!(intervalMax >= 1)) {
            showToast('最大间隔至少为 1ms', 'error');
            return;
        }
        if (!(intervalPerChar >= 0)) {
            showToast('每字符间隔需为非负数', 'error');
            return;
        }
        const data = {
            reply_splitting: {
                enabled: document.getElementById('reply-split-enabled')?.checked ?? true,
                pattern: document.getElementById('reply-split-pattern')?.value || '',
                max_segments: maxSegments,
                min_split_chars: minSplitChars,
                max_split_chars: maxSplitChars,
                interval_per_char_ms: intervalPerChar,
                interval_max_ms: intervalMax,
                split_active_messages: document.getElementById('reply-split-active')?.checked ?? false,
            },
        };
        try {
            await API.put('/api/config', data);
            showToast('回复分段配置已保存，下一条回复即生效');
        } catch (e) { showToast('保存失败: ' + e.message, 'error'); }
    }

    async function changePassword() {
        const oldPwdEl = document.getElementById('auth-old-password');
        const newPwdEl = document.getElementById('auth-new-password');
        const confirmPwdEl = document.getElementById('auth-confirm-password');
        const oldPwd = oldPwdEl?.value || '';
        const newPwd = newPwdEl?.value || '';
        const confirmPwd = confirmPwdEl?.value || '';

        if (!oldPwd || !newPwd || !confirmPwd) {
            showToast('请填写所有密码字段', 'error');
            (!oldPwd ? oldPwdEl : !newPwd ? newPwdEl : confirmPwdEl)?.focus();
            return;
        }
        if (newPwd !== confirmPwd) {
            showToast('两次输入的新密码不一致', 'error');
            confirmPwdEl?.focus();
            return;
        }
        if (newPwd.length < 6) {
            showToast('新密码至少 6 个字符', 'error');
            newPwdEl?.focus();
            return;
        }

        try {
            const result = await API.post('/api/auth/change-password', {
                old_password: oldPwd,
                new_password: newPwd,
            });
            if (result.success) {
                // 后端改密会撤销所有 session（session_store.clear()），
                // 当前 token 已失效，必须跳转登录页重新登录（修复 bug 5.10）
                showToast('密码修改成功，请重新登录');
                localStorage.removeItem('crescent-auth-token');
                setTimeout(() => { window.location.href = '/login'; }, 1200);
            } else {
                showToast(result.error || '修改失败', 'error');
            }
        } catch (e) { showToast('修改失败: ' + e.message, 'error'); }
    }

    async function saveAuth() {
        const enabled = document.getElementById('auth-enabled')?.checked ?? false;
        const data = { auth: { enabled } };
        try {
            await API.put('/api/config', data);
            // 中间件运行时动态读取配置，无需重启（修复 bug 5.11）
            showToast('鉴权设置已保存，立即生效');
        } catch (e) { showToast('保存失败: ' + e.message, 'error'); }
    }

    // ===== 搜索配置（meta 驱动：链编排 + provider 表单动态渲染） =====
    let _searchMetaList = [];  // GET /api/config/search-providers 返回的 meta 列表
    let _searchData = {};      // config.search 段

    async function loadSearchProvidersMeta() {
        try {
            const res = await API.get('/api/config/search-providers');
            _searchMetaList = res.providers || [];
        } catch (e) {
            console.log('[Settings] 加载搜索 provider meta 失败:', e.message);
        }
    }

    // 默认降级链由 meta 动态推导：内置（无需配置）的搜索源自动兜底，新增内置源无需改前端
    function _searchDefaultChain() {
        return _searchMetaList.filter(m => m.builtin).map(m => m.name);
    }

    function _searchMetaByName(name) {
        return _searchMetaList.find(m => m.name === name);
    }

    function _searchChain() {
        const chain = _searchData.chain;
        return Array.isArray(chain) && chain.length ? chain : _searchDefaultChain();
    }

    function renderSearchView() {
        const maxResults = document.getElementById('search-max-results');
        if (maxResults) maxResults.value = _searchData.default_max_results ?? 5;
        const timeout = document.getElementById('search-timeout');
        if (timeout) timeout.value = _searchData.timeout ?? 10;
        renderSearchChain();
        renderSearchProviders();
    }

    // 降级链：序号 + 上移/下移/移除 + 添加下拉（复用路由表风格）
    function renderSearchChain() {
        const container = document.getElementById('search-chain-container');
        if (!container) return;
        const chain = _searchChain();

        const rows = chain.map((name, idx) => {
            const meta = _searchMetaByName(name);
            const label = meta ? meta.display_name : name;
            const builtinTag = meta?.builtin
                ? '<span style="padding:2px 8px;border-radius:999px;background:var(--bg-hover);font-size:12px;color:var(--text-secondary)">内置 · 无需配置</span>'
                : '';
            return `
                <div style="display:flex;align-items:center;gap:8px;padding:8px 10px;border:1px solid var(--border-light);border-radius:var(--radius-sm);margin-bottom:6px">
                    <span style="width:18px;text-align:center;font-size:12px;color:var(--text-muted)">${idx + 1}</span>
                    <span style="font-size:14px;color:var(--text-primary)">${escapeHtml(label)}</span>
                    <span style="font-size:12px;color:var(--text-muted)">(${escapeHtml(name)})</span>
                    ${builtinTag}
                    <span style="flex:1"></span>
                    <button type="button" data-action="search-move" data-name="${escapeAttr(name)}" data-delta="-1" style="background:none;border:none;cursor:pointer;color:${idx === 0 ? 'var(--text-muted)' : 'var(--text-secondary)'};font-size:14px;line-height:1" ${idx === 0 ? 'disabled' : ''} aria-label="上移">↑</button>
                    <button type="button" data-action="search-move" data-name="${escapeAttr(name)}" data-delta="1" style="background:none;border:none;cursor:pointer;color:${idx === chain.length - 1 ? 'var(--text-muted)' : 'var(--text-secondary)'};font-size:14px;line-height:1" ${idx === chain.length - 1 ? 'disabled' : ''} aria-label="下移">↓</button>
                    <button type="button" data-action="search-remove" data-name="${escapeAttr(name)}" style="background:none;border:none;cursor:pointer;color:var(--danger);font-size:16px;line-height:1" aria-label="移除">&times;</button>
                </div>`;
        }).join('');

        const candidates = _searchMetaList.filter(m => !chain.includes(m.name));
        const addSelect = candidates.length > 0 ? `
            <select class="form-select search-chain-add-select" style="font-size:14px;width:auto;display:inline-block;padding:6px 12px">
                <option value="">+ 添加搜索源</option>
                ${candidates.map(m => `<option value="${escapeHtml(m.name)}">${escapeHtml(m.display_name)}</option>`).join('')}
            </select>` : '';

        container.innerHTML = rows + addSelect;
    }

    window._searchMove = function(name, delta) {
        const chain = [..._searchChain()];
        const idx = chain.indexOf(name);
        const target = idx + delta;
        if (idx < 0 || target < 0 || target >= chain.length) return;
        [chain[idx], chain[target]] = [chain[target], chain[idx]];
        _searchData.chain = chain;
        renderSearchChain();
    };

    window._searchRemove = function(name) {
        _searchData.chain = _searchChain().filter(n => n !== name);
        renderSearchChain();
    };

    window._searchAdd = function(name) {
        if (!name) return;
        const chain = [..._searchChain()];
        if (chain.includes(name)) {
            showToast('该搜索源已在链中', 'error');
            return;
        }
        chain.push(name);
        _searchData.chain = chain;
        renderSearchChain();
    };

    // Provider 卡片：启用开关 + 按 meta.config_fields 动态生成输入项 + 测试连接
    function renderSearchProviders() {
        const container = document.getElementById('search-provider-container');
        if (!container) return;
        if (_searchMetaList.length === 0) {
            container.innerHTML = '<div class="empty-state">搜索 provider 元信息加载失败，请刷新页面重试</div>';
            return;
        }
        container.innerHTML = _searchMetaList.map(meta => searchProviderCard(meta)).join('');
    }

    function searchProviderCard(meta) {
        const pCfg = ((_searchData.providers || {})[meta.name]) || {};
        const enabled = pCfg.enabled ?? meta.builtin;

        const fieldsHtml = (meta.config_fields || []).map(f => {
            const value = pCfg[f.key] ?? f.default ?? '';
            const attrs = `data-provider="${escapeHtml(meta.name)}" data-field="${escapeHtml(f.key)}"`;
            let input;
            if (f.type === 'select') {
                input = `<select class="form-select search-field" ${attrs}>
                    ${(f.options || []).map(o => `<option value="${escapeHtml(o)}" ${value === o ? 'selected' : ''}>${escapeHtml(o)}</option>`).join('')}
                </select>`;
            } else if (f.type === 'password') {
                input = `<input class="form-input search-field" ${attrs} type="password" value="${escapeHtml(value)}" placeholder="${f.required ? '必填' : '可选'}" autocomplete="new-password">`;
            } else if (f.type === 'number') {
                input = `<input class="form-input search-field" ${attrs} type="number" value="${escapeHtml(value)}">`;
            } else {
                input = `<input class="form-input search-field" ${attrs} type="text" value="${escapeHtml(value)}" placeholder="${escapeHtml(f.default ?? '')}" spellcheck="false">`;
            }
            return `
                <div class="form-group" style="margin-bottom:8px">
                    <label class="form-label">${escapeHtml(f.label)}${f.required ? ' <span style="color:var(--danger)">*</span>' : ''}</label>
                    ${input}
                </div>`;
        }).join('');

        const headerRight = meta.builtin
            ? '<span style="padding:2px 8px;border-radius:999px;background:var(--bg-hover);font-size:12px;color:var(--text-secondary)">内置 · 无需配置</span>'
            : `<label class="toggle" title="启用">
                   <input type="checkbox" class="search-enabled" data-provider="${escapeHtml(meta.name)}" ${enabled ? 'checked' : ''}>
                   <span class="toggle-slider"></span>
               </label>`;

        return `
            <section style="background:var(--bg-card);border:1px solid var(--border);border-radius:var(--radius);margin-bottom:12px;overflow:hidden">
                <div style="padding:12px 16px;border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;gap:8px">
                    <div>
                        <div style="display:flex;align-items:center;gap:8px">
                            <span style="font-size:14px;font-weight:600;color:var(--text)">${escapeHtml(meta.display_name)}</span>
                            <span style="font-size:12px;color:var(--text-muted)">(${escapeHtml(meta.name)})</span>
                        </div>
                        ${meta.description ? `<p style="font-size:12px;color:var(--text-muted);margin-top:2px">${escapeHtml(meta.description)}</p>` : ''}
                    </div>
                    <div style="display:flex;align-items:center;gap:10px">
                        <button class="btn btn-secondary btn-sm" data-action="test-search-provider" data-provider="${escapeAttr(meta.name)}">测试连接</button>
                        ${headerRight}
                    </div>
                </div>
                ${fieldsHtml ? `<div style="padding:12px 16px">${fieldsHtml}</div>` : ''}
            </section>`;
    }

    // 返回该 provider 当前表单中「必填但未填」的字段标签列表（如 API Key）
    function _searchMissingRequiredFields(meta) {
        const existing = ((_searchData.providers || {})[meta.name]) || {};
        return (meta.config_fields || [])
            .filter(f => f.required)
            .filter(f => {
                const el = document.querySelector(`.search-field[data-provider="${cssEscape(meta.name)}"][data-field="${cssEscape(f.key)}"]`);
                const val = el ? el.value : (existing[f.key] ?? f.default ?? '');
                return !String(val ?? '').trim();
            })
            .map(f => f.label);
    }

    function collectSearchConfig() {
        const providers = {};
        for (const meta of _searchMetaList) {
            const cfg = {};
            const existing = ((_searchData.providers || {})[meta.name]) || {};
            if (meta.builtin) {
                cfg.enabled = true;
            } else {
                const en = document.querySelector(`.search-enabled[data-provider="${cssEscape(meta.name)}"]`);
                cfg.enabled = en ? en.checked : (existing.enabled ?? false);
            }
            for (const f of (meta.config_fields || [])) {
                const el = document.querySelector(`.search-field[data-provider="${cssEscape(meta.name)}"][data-field="${cssEscape(f.key)}"]`);
                cfg[f.key] = el ? el.value : (existing[f.key] ?? f.default ?? '');
            }
            providers[meta.name] = cfg;
        }
        return {
            chain: [..._searchChain()],
            default_max_results: parseInt(document.getElementById('search-max-results')?.value || '5', 10),
            timeout: parseInt(document.getElementById('search-timeout')?.value || '10', 10),
            // 熔断参数不在 UI 上暴露，透传已有值或默认值（与后端一致）
            circuit: _searchData.circuit || { failure_threshold: 3, cooldown_seconds: 300 },
            providers,
        };
    }

    async function saveSearch() {
        const search = collectSearchConfig();
        // 校验：已启用但必填字段（如 API Key）未填的 provider，阻止保存
        const invalid = [];
        for (const meta of _searchMetaList) {
            if (meta.builtin) continue;
            const cfg = search.providers[meta.name] || {};
            if (!cfg.enabled) continue;
            const missing = (meta.config_fields || [])
                .filter(f => f.required && !String(cfg[f.key] ?? '').trim())
                .map(f => f.label);
            if (missing.length) invalid.push(`${meta.display_name} 缺少 ${missing.join('、')}`);
        }
        if (invalid.length) {
            showToast('请先补全必填项再启用：' + invalid.join('；'), 'error');
            return false;
        }
        try {
            await API.put('/api/config', { search });
            _searchData = search;
            showToast('搜索配置已保存');
            return true;
        } catch (e) { showToast('保存失败: ' + e.message, 'error'); return false; }
    }

    window._testSearchProvider = async function(name) {
        // test-search 基于后端已保存的配置，先保存当前表单
        const ok = await saveSearch();
        if (!ok) return;
        try {
            const result = await API.post('/api/config/test-search', { provider: name });
            if (result.success) {
                showToast(`${name} 连接成功！延迟: ${result.latency_ms}ms，返回 ${result.results_count} 条结果`);
            } else {
                showToast(`${name} 连接失败: ${result.error || '未知错误'}`, 'error');
            }
        } catch (e) { showToast('测试失败: ' + e.message, 'error'); }
    };

    // ===== 初始化 =====
    async function init() {
        document.getElementById('btn-add-provider')?.addEventListener('click', addProvider);
        document.getElementById('btn-save-routing')?.addEventListener('click', saveRouting);
        document.getElementById('btn-save-intent')?.addEventListener('click', saveIntent);
        document.getElementById('btn-save-compression')?.addEventListener('click', saveCompression);
        document.getElementById('sync-token-threshold')?.addEventListener('input', renderEffectiveBudget);
        document.getElementById('btn-save-proactive')?.addEventListener('click', saveProactive);
        document.getElementById('btn-test-proactive')?.addEventListener('click', testProactive);
        document.getElementById('btn-save-advanced')?.addEventListener('click', saveAdvanced);
        document.getElementById('btn-save-computer-access')?.addEventListener('click', saveComputerAccess);
        document.getElementById('btn-add-danger-group')?.addEventListener('click', addCaDangerGroup);
        document.getElementById('btn-save-reply-split')?.addEventListener('click', saveReplySplit);
        document.getElementById('btn-save-search')?.addEventListener('click', saveSearch);
        document.getElementById('btn-change-password')?.addEventListener('click', changePassword);
        document.getElementById('btn-save-auth')?.addEventListener('click', saveAuth);

        // 列表/卡片内联事件统一走事件委托（动态值只放在 data-* 属性里，见 app.js#bindActions）
        bindActions('provider-model-container', {
            'toggle-provider-edit': el => window._toggleProviderEdit(el.dataset.provider),
            'add-model-for-provider': el => window._addModelForProvider(el.dataset.provider),
            'remove-provider': el => window._removeProvider(el.dataset.provider),
            'save-provider-edit': el => window._saveProviderEdit(el.dataset.provider),
            'toggle-model-edit': el => window._toggleModelEdit(el.dataset.model),
            'remove-model': el => window._removeModel(el.dataset.model),
            'save-model-edit': el => window._saveModelEdit(el.dataset.model),
            'test-model': el => window._testModel(el.dataset.model),
        });
        bindActions('routing-table', {
            'move-routing-model': el => window._moveRoutingModel(el.dataset.purpose, Number(el.dataset.index), Number(el.dataset.delta)),
            'remove-routing-provider': el => window._removeRoutingProvider(el.dataset.purpose, Number(el.dataset.index)),
        });
        bindActions('search-chain-container', {
            'search-move': el => window._searchMove(el.dataset.name, Number(el.dataset.delta)),
            'search-remove': el => window._searchRemove(el.dataset.name),
        });
        bindActions('search-provider-container', {
            'test-search-provider': el => window._testSearchProvider(el.dataset.provider),
        });

        // 全局事件委托
        document.addEventListener('change', (e) => {
            // 路由表：添加下拉框
            if (e.target.classList.contains('routing-add-select')) {
                const purpose = e.target.dataset.purpose;
                const modelName = e.target.value;
                if (modelName) {
                    window._addRoutingProvider(purpose, modelName);
                    e.target.value = ''; // 重置下拉框
                }
            }
            // 搜索降级链：添加下拉框
            if (e.target.classList.contains('search-chain-add-select')) {
                const name = e.target.value;
                if (name) {
                    window._searchAdd(name);
                    e.target.value = ''; // 重置下拉框
                }
            }
            // 搜索 provider：必填项（如 API Key）未填时不允许启用
            if (e.target.classList.contains('search-enabled') && e.target.checked) {
                const meta = _searchMetaByName(e.target.dataset.provider);
                if (meta) {
                    const missing = _searchMissingRequiredFields(meta);
                    if (missing.length) {
                        e.target.checked = false; // 回退开关状态
                        showToast(`${meta.display_name} 缺少必填项 ${missing.join('、')}，请填写后再启用`, 'error');
                    }
                }
            }
            // 模型编辑区：能力切换时显示/隐藏 chat 专属字段
            if (e.target.classList.contains('model-capability')) {
                const editArea = e.target.closest('.model-edit-area');
                if (editArea) {
                    const show = e.target.value === 'chat';
                    editArea.querySelectorAll('.model-chat-edit-fields').forEach(el => {
                        el.style.display = show ? (el.classList.contains('form-row') ? 'grid' : 'flex') : 'none';
                    });
                }
            }
        });

        // ===== 设置页侧边栏导航：点击平滑滚动 + 滚动高亮 =====
        function initSettingsNav() {
            document.querySelectorAll('.settings-layout').forEach(panel => {
                const navItems = panel.querySelectorAll('.settings-nav-item');
                const scrollContainer = panel;
                let _navScrolling = false;  // 点击导航后平滑滚动期间置 true

                function setActiveItem(target) {
                    navItems.forEach(n => n.classList.remove('active'));
                    target.classList.add('active');
                }

                // 点击导航项 → 立即高亮 + 平滑滚动
                navItems.forEach(item => {
                    item.addEventListener('click', () => {
                        const sectionId = item.dataset.section;
                        const section = document.getElementById(sectionId);
                        if (!section) return;
                        setActiveItem(item);
                        _navScrolling = true;
                        const offset = section.offsetTop - scrollContainer.offsetTop - 16;
                        scrollContainer.scrollTo({ top: offset, behavior: 'smooth' });
                    });
                });

                // 滚动时高亮当前 section
                // 策略：点击触发的滚动期间不更新高亮；滚动停止后才恢复
                let scrollStopTimer;
                const onScroll = () => {
                    clearTimeout(scrollStopTimer);
                    // 滚动过程中不更新高亮（等滚动停止后再计算）
                    scrollStopTimer = setTimeout(() => {
                        // 滚动已停止，恢复 scroll spy
                        _navScrolling = false;

                        const scrollTop = scrollContainer.scrollTop;
                        const maxScroll = scrollContainer.scrollHeight - scrollContainer.clientHeight;

                        // 接近底部时，直接选中最后一项
                        if (scrollTop >= maxScroll - 20) {
                            setActiveItem(navItems[navItems.length - 1]);
                            return;
                        }

                        let activeItem = navItems[0];
                        navItems.forEach(item => {
                            const section = document.getElementById(item.dataset.section);
                            if (section) {
                                const offset = section.offsetTop - scrollContainer.offsetTop - 16;
                                if (scrollTop >= offset - 40) {
                                    activeItem = item;
                                }
                            }
                        });
                        setActiveItem(activeItem);
                    }, 120);  // 滚动停止 120ms 后才更新高亮
                };
                scrollContainer.addEventListener('scroll', onScroll, { passive: true });
            });
        }
        initSettingsNav();

        // meta 需先于配置加载，渲染搜索区块时才能取到 display_name/config_fields
        await loadSearchProvidersMeta();
        loadConfig();
    }

    document.addEventListener('DOMContentLoaded', init);
})();
