/**
 * memory.js — 记忆页前端逻辑（v3 紧凑版）
 * 用户记忆 / 项目记忆 / 会话历史 分 Tab 展示；前两者为紧凑行卡片，
 * 会话历史为任务级卡片（按项目 + 状态筛选，点卡片打开任务详情）
 */

(function() {
    'use strict';

    const API = window.CrescentAPI;
    let editingMemoryId = null;
    let modalScope = 'user';   // 模态框当前归属（由所在 Tab 决定，不再手动选择）
    let modalTags = [];
    let workspacesCache = [];  // 工作区列表缓存（含系统工作区，见 loadWorkspaces 说明）
    const memoryItemsById = {};  // 编辑时按 id 取原始对象，避免把内容塞进 data 属性（修复 bug 4.2）

    // ===== 字典项（记忆类型 / 状态） — 优先后端 /api/config/* 驱动，失败用内置兜底 =====
    // type 仅表示「语义类别」；项目/用户归属由 scope（用户 Tab / 项目 Tab）单独表达
    // 必现与否不再由「层级」表达：由类型（correction）+ 派生权重决定，用户可手动 pinned
    const MEMORY_TYPE_FALLBACK = [
        { value: 'fact', label: '事实' },
        { value: 'preference', label: '偏好' },
        { value: 'habit', label: '习惯' },
        { value: 'correction', label: '纠正' },
        { value: 'relationship', label: '关系' },
    ];
    const MEMORY_STATUS_FALLBACK = [
        { value: 'active', label: '生效中' },
        { value: 'archived', label: '已归档' },
        { value: 'deleted', label: '已删除' },
    ];
    // 历史遗留类型的展示映射（旧数据可能存有 workspace_fact/project_fact）
    const LEGACY_MEMORY_TYPE_LABELS = { workspace_fact: '项目事实', project_fact: '项目事实' };
    let _memoryTypes = [];
    let _memoryStatuses = [];

    async function loadDictionaries() {
        try {
            const [mt, st] = await Promise.all([
                API.get('/api/config/memory-types'),
                API.get('/api/config/memory-statuses'),
            ]);
            _memoryTypes = (mt.memory_types && mt.memory_types.length) ? mt.memory_types : MEMORY_TYPE_FALLBACK;
            _memoryStatuses = (st.memory_statuses && st.memory_statuses.length) ? st.memory_statuses : MEMORY_STATUS_FALLBACK;
        } catch (e) {
            console.warn('[Memory] 加载字典失败，使用内置兜底:', e.message);
            _memoryTypes = MEMORY_TYPE_FALLBACK;
            _memoryStatuses = MEMORY_STATUS_FALLBACK;
        }
        populateMemorySelects();
        populateTypeFilters();
        populateStatusFilters();
    }

    function memoryTypeLabel(value) {
        const found = _memoryTypes.find(t => t.value === value);
        if (found) return found.label;
        return LEGACY_MEMORY_TYPE_LABELS[value] || value;
    }
    function memoryStatusLabel(value) {
        const found = _memoryStatuses.find(t => t.value === value);
        return found ? found.label : value;
    }

    // 归档 / 软删原因（invalidate_reason）→ 中文提示，用作状态徽章的 title
    const MEMORY_REASON_LABELS = {
        superseded: '已被新的修正记忆替换',
        decayed: '长期零命中，已归档',
        expired: '时效已过，已归档',
        consolidated: '已被合并进另一条',
        conflict: '与另一条互斥（同实体同维度），已归档',
        user_deleted: '用户删除',
        migrated: '迁移时的旧归档数据',
    };

    function memoryReasonLabel(value) {
        return MEMORY_REASON_LABELS[value] || value || '';
    }

    // 添加/编辑模态框的类型下拉
    function populateMemorySelects() {
        const typeSel = document.getElementById('memory-type');
        if (typeSel) typeSel.innerHTML = _memoryTypes.map(t => `<option value="${escapeAttr(t.value)}">${escapeHtml(t.label)}</option>`).join('');
    }

    // 下拉框填充工具：保留已选值（若仍存在），否则回落到首项
    function fillSelect(id, items, current) {
        const sel = document.getElementById(id);
        if (!sel) return;
        const prev = sel.value;
        sel.innerHTML = items.map(it => `<option value="${escapeAttr(it.value)}">${escapeHtml(it.label)}</option>`).join('');
        if ([...sel.options].some(o => o.value === prev)) sel.value = prev;
        else if ([...sel.options].some(o => o.value === current)) sel.value = current;
        else if (items[0]) sel.value = items[0].value;
    }

    // 类型筛选下拉（用户 / 项目两个 Tab，均含虚拟入口「全部类型」= all）
    function populateTypeFilters() {
        const items = [{ value: 'all', label: '全部类型' }, ..._memoryTypes];
        fillSelect('memory-type-filter', items, userState.type);
        fillSelect('ws-type-filter', items, wsState.type);
    }
    // 状态筛选下拉（用户 / 项目两个 Tab，均含虚拟入口「全部状态」= all）
    // 默认只看生效中的条目；归档 / 已删除需要显式选择（或选「全部状态」）
    function populateStatusFilters() {
        const items = [{ value: 'all', label: '全部状态' }, ..._memoryStatuses];
        fillSelect('memory-status-filter', items, userState.status);
        fillSelect('ws-status-filter', items, wsState.status);
    }

    window._onMemoryFilterChange = function(kind, scope, value) {
        if (scope === 'user') {
            if (kind === 'type') userState.type = value;
            else if (kind === 'status') userState.status = value;
            userState.page = 1;
            loadUserMemories();
        } else {
            if (kind === 'type') wsState.type = value;
            else if (kind === 'status') wsState.status = value;
            wsState.page = 1;
            loadWorkspaceMemories();
        }
    };

    // 各 Tab 独立过滤状态
    const userState = { type: 'all', status: 'active', query: '', page: 1 };
    const wsState = { type: 'all', status: 'active', query: '', workspace_id: '', page: 1 };

    // ===== 工作区列表 =====
    // ⚠️ 系统工作区（通用助手 general / 渠道助手 channel，is_system=true）必须保留：
    //    它们同样承载项目记忆（自动提取会把记忆写进 general），若在此过滤掉会导致
    //    ① 项目筛选下拉选不到系统工作区；② 归属项目下拉无法选择；
    //    ③ workspaceName() 解析失败退化成裸 id。
    //    仅「新建会话」场景（chat.js）才需要排除系统工作区，那是有意设计。
    function wsOptionLabel(w) {
        const name = w.name || w.workspace_id;
        return w.is_system ? `${name}（系统）` : name;
    }

    // 排序：默认自定义工作区 → 其他自定义工作区 → 系统工作区（置底，避免抢占默认归属）
    function sortWorkspaces(list) {
        const rank = w => (w.is_system ? 2 : (w.is_default ? 0 : 1));
        return [...list].sort((a, b) => {
            const d = rank(a) - rank(b);
            if (d !== 0) return d;
            return String(a.name || a.workspace_id || '')
                .localeCompare(String(b.name || b.workspace_id || ''), 'zh-CN');
        });
    }

    async function loadWorkspaces() {
        try {
            const workspaces = await API.get('/api/workspaces');
            workspacesCache = sortWorkspaces(workspaces || []);
        } catch (e) {
            workspacesCache = [];
        }
        // 项目下拉：项目记忆筛选 / 会话历史筛选 / 添加记忆模态框 —— 三处共用同一份选项
        // （模态框的归属项目是必填，因此不加「全部项目」空选项）
        [
            { id: 'ws-project-filter', withAll: true },
            { id: 'sessions-project-filter', withAll: true },
            { id: 'memory-workspace', withAll: false },
        ].forEach(({ id, withAll }) => {
            const sel = document.getElementById(id);
            if (!sel) return;
            const cur = sel.value;
            sel.innerHTML = (withAll ? '<option value="">全部项目</option>' : '') +
                workspacesCache.map(w => `<option value="${escapeAttr(w.workspace_id)}">${escapeHtml(wsOptionLabel(w))}</option>`).join('');
            if ([...sel.options].some(o => o.value === cur)) sel.value = cur;
        });
    }

    function workspaceName(id) {
        const ws = workspacesCache.find(w => w.workspace_id === id);
        return ws ? (ws.name || ws.workspace_id) : (id || '');
    }

    /** 该工作区是否为系统工作区（用于徽章提示文案） */
    function isSystemWorkspace(id) {
        const ws = workspacesCache.find(w => w.workspace_id === id);
        return !!(ws && ws.is_system);
    }

    // ===== 分页控件（与知识库样式统一：左信息 + 右按钮） =====
    function renderPagination(id, page, total, pageSize, onPrev, onNext) {
        const el = document.getElementById(id);
        if (!el) return;
        const pages = Math.max(1, Math.ceil(total / (pageSize || 10)));
        if (pages <= 1) { el.innerHTML = ''; return; }
        el.style.cssText = 'display:flex;justify-content:space-between;align-items:center;margin-top:10px';
        el.innerHTML = `
            <span style="font-size:12px;color:var(--text-muted)">共 ${total} 条 · 第 ${page}/${pages} 页</span>
            <div style="display:flex;gap:6px">
                <button class="btn btn-secondary btn-sm" ${page <= 1 ? 'disabled' : ''}>‹ 上一页</button>
                <button class="btn btn-secondary btn-sm" ${page >= pages ? 'disabled' : ''}>下一页 ›</button>
            </div>`;
        el.querySelectorAll('button')[0]?.addEventListener('click', () => { if (page > 1) onPrev(); });
        el.querySelectorAll('button')[1]?.addEventListener('click', () => { if (page < pages) onNext(); });
    }

    // ===== 数据加载 =====
    async function loadUserMemories() {
        const params = ['scope=user'];
        if (userState.type !== 'all') params.push(`type=${userState.type}`);
        if (userState.status !== 'all') params.push(`status=${userState.status}`);
        if (userState.query) params.push(`q=${encodeURIComponent(userState.query)}`);
        params.push(`page=${userState.page}`, 'page_size=10');
        try {
            const resp = await API.get('/api/memory/memories?' + params.join('&'));
            const items = resp.items || [];
            renderCompactList(items, 'user-memories-list', '暂无用户记忆');
            renderPagination('user-pagination', resp.page, resp.total, resp.page_size,
                () => { userState.page = Math.max(1, userState.page - 1); loadUserMemories(); },
                () => { userState.page += 1; loadUserMemories(); });
        } catch (e) {
            console.log('[Memory] 加载用户记忆失败:', e.message);
            renderCompactList([], 'user-memories-list', '暂无用户记忆');
            return false;
        }
    }

    async function loadWorkspaceMemories() {
        const params = ['scope=workspace'];
        if (wsState.type !== 'all') params.push(`type=${wsState.type}`);
        if (wsState.workspace_id) params.push(`workspace_id=${wsState.workspace_id}`);
        if (wsState.status !== 'all') params.push(`status=${wsState.status}`);
        if (wsState.query) params.push(`q=${encodeURIComponent(wsState.query)}`);
        params.push(`page=${wsState.page}`, 'page_size=10');
        try {
            const resp = await API.get('/api/memory/memories?' + params.join('&'));
            const items = resp.items || [];
            renderCompactList(items, 'workspace-memories-list', '暂无项目记忆');
            renderPagination('ws-pagination', resp.page, resp.total, resp.page_size,
                () => { wsState.page = Math.max(1, wsState.page - 1); loadWorkspaceMemories(); },
                () => { wsState.page += 1; loadWorkspaceMemories(); });
        } catch (e) {
            console.log('[Memory] 加载项目记忆失败:', e.message);
            renderCompactList([], 'workspace-memories-list', '暂无项目记忆');
            return false;
        }
    }

    // ===== 卡片渲染（原始 card 结构，按钮合并到元数据行） =====
    function renderCompactList(entries, targetId, emptyText) {
        const list = document.getElementById(targetId);
        if (!list) return;

        if (!entries || entries.length === 0) {
            list.innerHTML = `<div class="empty-state" style="padding:32px 0;text-align:center;color:var(--text-muted);font-size:13px">${emptyText}</div>`;
            return;
        }

        list.innerHTML = entries.map(m => {
            memoryItemsById[m.id] = m;
            const tagsHtml = (m.tags || []).map(t =>
                `<span class="filter-chip" style="font-size:10px;padding:2px 8px;background:var(--bg-input);color:var(--text-secondary)">${escapeHtml(t)}</span>`).join('');
            const pinnedBadge = m.pinned ? '<span class="filter-chip" style="font-size:10px;padding:2px 8px" title="必现记忆：每轮都注入，不受检索相关性影响">★ 必现</span>' : '';
            const statusBadge = (m.status && m.status !== 'active')
                ? `<span class="filter-chip" style="font-size:10px;padding:2px 8px;background:var(--bg-input);color:var(--text-muted)" title="${escapeAttr(memoryReasonLabel(m.invalidate_reason))}">${escapeHtml(memoryStatusLabel(m.status))}</span>`
                : '';
            const projectBadge = m.workspace_id
                ? `<span class="filter-chip" style="font-size:10px;padding:2px 8px;background:var(--bg-input);color:var(--text-secondary)" title="${isSystemWorkspace(m.workspace_id) ? '所属系统工作区' : '所属项目'}">${escapeHtml(workspaceName(m.workspace_id))}</span>`
                : '';
            const supersededHtml = m.supersedes_key ? `<span style="font-size:10px;color:var(--text-muted)" title="修正自 ${escapeAttr(m.supersedes_key)}">↻</span>` : '';
            // v2 语义字段（docs §11.2 #2 / #8）：事件型/状态型、发生时间、时效、跨批次证据
            const today = new Date().toISOString().slice(0, 10);
            const expired = !!m.valid_until && m.valid_until < today;
            const metaBits = [
                `重要度: ${m.importance || 0}`,
                `权重: ${m.weight || 0}`,
                `命中: ${m.hits || 0}次`,
                `创建: ${m.created_at ? new Date(m.created_at).toLocaleDateString('zh-CN') : '-'}`,
            ];
            if (m.type === 'fact' && m.fact_kind) {
                metaBits.push(m.fact_kind === 'event' ? '事件型' : '状态型');
            }
            if (m.occurred_at) metaBits.push(`发生: ${m.occurred_at}`);
            if (m.valid_until) metaBits.push(`${expired ? '已过期' : '有效期至'}: ${m.valid_until}`);
            if ((m.evidence_count || 0) > 1) metaBits.push(`证据: ${m.evidence_count}次`);
            const expiredBadge = expired
                ? '<span class="filter-chip" style="font-size:10px;padding:2px 8px;background:var(--bg-input);color:var(--text-muted)" title="时效已过：注入时被过滤，定时任务会归档（可恢复）">已过期</span>'
                : '';
            return `
            <div class="card" data-id="${escapeAttr(m.id)}">
                <div class="card-header" style="margin-bottom:8px">
                    <span class="card-title text-clamp" style="--clamp:2;flex:1;min-width:0" title="${escapeAttr(m.content || '')}">${pinnedBadge} ${statusBadge} ${expiredBadge} ${escapeHtml(m.content || '')}</span>
                    <div style="display:flex;gap:6px;align-items:center;flex-shrink:0;white-space:nowrap">
                        ${supersededHtml}
                        ${projectBadge}
                        <span class="source-tag source-${m.source || 'auto_extract'}">${m.source || 'auto_extract'}</span>
                        <span class="filter-chip" style="font-size:10px;padding:2px 8px">${memoryTypeLabel(m.type || 'fact')}</span>
                    </div>
                </div>
                <div class="card-body">
                    ${tagsHtml ? `<div style="display:flex;flex-wrap:wrap;gap:4px;margin-bottom:6px">${tagsHtml}</div>` : ''}
                    <div style="display:flex;align-items:center;justify-content:space-between">
                        <span style="font-size:11px;color:var(--text-muted)">
                            ${metaBits.join(' | ')}
                        </span>
                        <span style="display:flex;gap:6px">
                            ${m.status && m.status !== 'active' ? `<button class="btn btn-secondary btn-sm mem-revive" data-id="${escapeAttr(m.id)}">恢复</button>` : ''}
                            <button class="btn btn-secondary btn-sm mem-edit" data-id="${escapeAttr(m.id)}">编辑</button>
                            <button class="btn btn-danger btn-sm mem-delete" data-id="${escapeAttr(m.id)}">删除</button>
                        </span>
                    </div>
                </div>
            </div>`;
        }).join('');

        list.querySelectorAll('.mem-edit').forEach(btn =>
            btn.addEventListener('click', () => openMemoryModal(memoryItemsById[btn.dataset.id] || btn.dataset)));
        list.querySelectorAll('.mem-revive').forEach(btn =>
            btn.addEventListener('click', () => reviveMemory(btn.dataset.id)));
        list.querySelectorAll('.mem-delete').forEach(btn =>
            btn.addEventListener('click', () => deleteMemory(btn.dataset.id)));
    }

    // ===== 标签管理 =====
    function renderModalTags() {
        const container = document.getElementById('memory-tags-container');
        if (!container) return;
        container.innerHTML = modalTags.map((tag, i) => `
            <span style="display:inline-flex;align-items:center;gap:4px;padding:2px 8px;background:var(--accent);color:#fff;border-radius:var(--radius-sm);font-size:12px">
                ${escapeHtml(tag)}
                <button type="button" class="btn-remove-tag" data-index="${i}" style="background:none;border:none;color:#fff;cursor:pointer;font-size:14px;line-height:1;padding:0 2px">&times;</button>
            </span>
        `).join('');
        container.querySelectorAll('.btn-remove-tag').forEach(btn => {
            btn.addEventListener('click', () => {
                modalTags.splice(parseInt(btn.dataset.index), 1);
                renderModalTags();
            });
        });
    }

    function addTag(text) {
        const tag = text.trim();
        if (tag && !modalTags.includes(tag)) {
            modalTags.push(tag);
            renderModalTags();
        }
    }

    // ===== 模态框 =====
    function updateScopeHint(data) {
        const hint = document.getElementById('memory-scope-hint');
        const wsGroup = document.getElementById('memory-workspace-group');
        if (!hint) return;
        if (editingMemoryId !== null) {
            // 编辑模式：归属不可变，仅展示当前归属
            if (modalScope === 'workspace') {
                const name = workspaceName(data?.workspace_id || '');
                hint.textContent = `当前记忆归属：项目级${name ? `（${name}）` : ''}，编辑不会改变归属`;
            } else {
                hint.textContent = '当前记忆归属：用户级，编辑不会改变归属';
            }
            if (wsGroup) wsGroup.classList.add('hidden');
        } else if (modalScope === 'workspace') {
            hint.textContent = '当前添加的是「项目级」记忆，仅在所选项目内生效';
            if (wsGroup) wsGroup.classList.remove('hidden');
        } else {
            hint.textContent = '当前添加的是「用户级」记忆，对所有项目生效';
            if (wsGroup) wsGroup.classList.add('hidden');
        }
    }

    function openMemoryModal(data = null, scope = 'user') {
        const modal = document.getElementById('memory-modal');
        const title = document.getElementById('memory-modal-title');
        if (!modal) return;

        if (data && data.id !== undefined) {
            editingMemoryId = data.id;
            modalScope = data.scope || 'user';
            if (title) title.textContent = '编辑记忆';
            document.getElementById('memory-type').value = data.type || 'fact';
            // 传入原始对象时 tags 为数组；兼容旧的 data 属性（JSON 字符串）
            const tags = Array.isArray(data.tags)
                ? [...data.tags]
                : (() => { try { return JSON.parse(data.tags || '[]'); } catch { return []; } })();
            modalTags = tags;
            document.getElementById('memory-value').value = data.value || data.content || '';
            document.getElementById('memory-importance').value = data.importance || 3;
            document.getElementById('memory-pinned').checked = !!data.pinned;
            document.getElementById('memory-occurred-at').value = data.occurred_at || '';
            document.getElementById('memory-valid-until').value = data.valid_until || '';
        } else {
            editingMemoryId = null;
            modalScope = scope;
            if (title) title.textContent = '添加记忆';
            document.getElementById('memory-type').value = 'fact';
            modalTags = [];
            document.getElementById('memory-value').value = '';
            document.getElementById('memory-importance').value = 3;
            document.getElementById('memory-pinned').checked = false;
            document.getElementById('memory-occurred-at').value = '';
            document.getElementById('memory-valid-until').value = '';
            // 项目级添加：默认选中当前筛选的项目，其次默认工作区，再次首个自定义工作区
            // （系统工作区已置底，仅在无自定义工作区时才会成为兜底）
            const wsSelect = document.getElementById('memory-workspace');
            if (wsSelect && wsSelect.options.length > 0) {
                const preferred = wsState.workspace_id
                    || (workspacesCache.find(w => w.is_default && !w.is_system)
                        || workspacesCache.find(w => !w.is_system)
                        || workspacesCache[0] || {}).workspace_id;
                if ([...wsSelect.options].some(o => o.value === preferred)) wsSelect.value = preferred;
            }
        }
        updateScopeHint(data);
        renderModalTags();
        const tagInput = document.getElementById('memory-tags-input');
        if (tagInput) tagInput.value = '';
        modal.classList.remove('hidden');
    }

    async function saveMemoryFromModal() {
        const type = document.getElementById('memory-type')?.value || 'fact';
        const valueEl = document.getElementById('memory-value');
        const value = valueEl?.value || '';
        const importance = parseInt(document.getElementById('memory-importance')?.value || '3', 10);
        const pinned = !!document.getElementById('memory-pinned')?.checked;
        // 时效字段：留空 = 事件型无发生时间 / 长期有效（空字符串会被 API 拒，故转 null）
        const occurredAt = document.getElementById('memory-occurred-at')?.value || null;
        const validUntil = document.getElementById('memory-valid-until')?.value || null;
        const scope = modalScope;

        if (!value && modalTags.length === 0) {
            showToast('请填写内容或标签', 'error');
            valueEl?.focus();
            return;
        }

        try {
            if (editingMemoryId !== null) {
                await API.put(`/api/memory/memories/${editingMemoryId}`, {
                    type, tags: modalTags, value, importance, pinned, scope,
                    occurred_at: occurredAt, valid_until: validUntil,
                });
                showToast('已更新');
            } else {
                const payload = {
                    type, tags: modalTags, value, importance, pinned, scope,
                    occurred_at: occurredAt, valid_until: validUntil,
                };
                // 项目记忆需指定所选工作区，避免落入幻影 default 工作区（修复 bug 4.1）
                if (scope === 'workspace') {
                    payload.workspace_id = document.getElementById('memory-workspace')?.value || '';
                    if (!payload.workspace_id) {
                        showToast('请选择归属项目', 'error');
                        return;
                    }
                }
                await API.post('/api/memory/memories', payload);
                showToast('已添加');
            }
            document.getElementById('memory-modal').classList.add('hidden');
            loadUserMemories();
            loadWorkspaceMemories();
        } catch (e) {
            showToast('保存失败: ' + e.message, 'error');
        }
    }

    async function deleteMemory(id) {
        if (!(await showConfirmModal('确定删除此条目？'))) return;
        try {
            await API.delete(`/api/memory/memories/${id}`);
            showToast('已删除');
            loadUserMemories();
            loadWorkspaceMemories();
        } catch (e) {
            showToast('删除失败: ' + e.message, 'error');
        }
    }

    /** 复活归档条目（status=active）——归档不是永久删除，恢复后重新参与检索 */
    async function reviveMemory(id) {
        if (!(await showConfirmModal('恢复这条记忆？恢复后重新参与检索与权重结算。'))) return;
        try {
            await API.put(`/api/memory/memories/${id}`, { status: 'active' });
            showToast('已恢复');
            loadUserMemories();
            loadWorkspaceMemories();
        } catch (e) {
            showToast('恢复失败: ' + e.message, 'error');
        }
    }

    // ===== 会话历史（任务级：一个历史任务一张卡片，对应 /api/tasks/history 分页契约） =====
    // 这里展示的是「任务」而非「会话」：接口只返回已结束（completed/failed/cancelled）的任务，
    // 点卡片走 app.js 的 showTaskDetail 打开任务详情弹窗（弹窗见 memory.html）。
    const historyState = { status: '', workspace_id: '', page: 1 };
    const TASK_STATUS_LABELS = { completed: '已完成', failed: '失败', cancelled: '已取消', running: '进行中' };

    /** 任务时间用固定的「月/日 时:分」短格式（两端成对出现，相对时间读不出区间） */
    function formatHistoryTime(value) {
        if (!value) return '';
        const d = new Date(value);
        if (Number.isNaN(d.getTime())) return '';
        return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
    }

    async function loadTaskHistory() {
        const params = [`page=${historyState.page}`, 'page_size=10'];
        // ⚠️ 「全部状态」必须整个省略 status 参数：后端 list_tasks 用 `status is not None` 判断，
        //    传空串会被当成「筛选 status=''」，结果恒为空。
        if (historyState.status) params.push(`status=${encodeURIComponent(historyState.status)}`);
        if (historyState.workspace_id) params.push(`workspace_id=${encodeURIComponent(historyState.workspace_id)}`);
        try {
            const resp = await API.get('/api/tasks/history?' + params.join('&'));
            // 传 page 时返回 {items,total,page,page_size}；不传时为数组（向后兼容）
            const paginated = !Array.isArray(resp);
            renderTaskHistory(paginated ? (resp.items || []) : (resp || []));
            if (paginated) {
                renderPagination('sessions-pagination', resp.page, resp.total, resp.page_size,
                    () => { historyState.page = Math.max(1, historyState.page - 1); loadTaskHistory(); },
                    () => { historyState.page += 1; loadTaskHistory(); });
            }
        } catch (e) {
            console.error('[Memory] 加载会话历史失败:', e.message);
            renderTaskHistory([]);
            return false;
        }
    }

    function renderTaskHistory(tasks) {
        const list = document.getElementById('sessions-list');
        if (!list) return;
        if (!tasks || tasks.length === 0) {
            list.innerHTML = '<div class="empty-state">暂无会话记录</div>';
            return;
        }
        list.innerHTML = tasks.map(t => {
            const status = t.status || '';
            const statusLabel = TASK_STATUS_LABELS[status] || status || '未知';
            // 项目名由后端 _task_summary 回填，缺失时再靠工作区缓存解析
            const project = t.workspace_name || workspaceName(t.workspace_id);
            const startTime = formatHistoryTime(t.created_at);
            const endTime = formatHistoryTime(t.completed_at);
            const timeText = endTime ? `${startTime || '-'} → ${endTime}` : (startTime || '-');
            return `
                <div class="task-card clickable" data-task-id="${escapeHtml(t.task_id || '')}" data-workspace-id="${escapeHtml(t.workspace_id || '')}">
                    <div class="task-card-header" style="justify-content:space-between;gap:8px">
                        <span class="task-card-title" title="${escapeAttr(t.description || '')}">${escapeHtml(t.description || t.task_id || '')}</span>
                        <span class="status-badge status-${escapeHtml(status)}">${escapeHtml(statusLabel)}</span>
                    </div>
                    <div class="task-card-meta">
                        ${project ? `<span>${escapeHtml(project)}</span>` : ''}
                        <span>${t.iterations || 0} 轮</span>
                        <span>${timeText}</span>
                    </div>
                </div>`;
        }).join('');
        // 用 data 属性 + 监听器而不是内联 onclick：任务描述里带引号也炸不了
        list.querySelectorAll('.task-card.clickable').forEach(card => {
            card.addEventListener('click', () => {
                window.showTaskDetail?.(card.dataset.taskId, card.dataset.workspaceId);
            });
        });
    }

    // ===== Toast =====
    function showToast(msg, type = 'success') {
        const toast = document.createElement('div');
        toast.style.cssText = `position:fixed;bottom:24px;right:24px;z-index:300;padding:10px 20px;border-radius:var(--radius);background:${type === 'error' ? 'var(--danger)' : 'var(--success)'};color:#fff;font-size:13px;font-weight:500;`;
        toast.textContent = msg;
        document.body.appendChild(toast);
        setTimeout(() => toast.remove(), 3000);
    }

    // ===== 初始化 =====
    function init() {
        // 添加按钮：归属由所在 Tab 决定
        document.getElementById('btn-add-memory')?.addEventListener('click', () => {
            openMemoryModal(null, 'user');
        });
        document.getElementById('btn-add-ws-memory')?.addEventListener('click', () => {
            openMemoryModal(null, 'workspace');
        });
        document.getElementById('btn-save-memory')?.addEventListener('click', saveMemoryFromModal);

        // 标签输入
        const tagInput = document.getElementById('memory-tags-input');
        if (tagInput) {
            tagInput.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') { e.preventDefault(); addTag(tagInput.value); tagInput.value = ''; }
            });
        }

        // 用户记忆搜索
        const memSearch = document.getElementById('memory-search');
        if (memSearch) {
            let d;
            memSearch.addEventListener('input', () => {
                clearTimeout(d);
                d = setTimeout(() => { userState.query = memSearch.value; userState.page = 1; loadUserMemories(); }, 300);
            });
        }
        // 用户记忆类型 / 状态筛选下拉
        const bindFilter = (id, kind, scope) => {
            const sel = document.getElementById(id);
            if (sel) sel.addEventListener('change', () => window._onMemoryFilterChange(kind, scope, sel.value));
        };
        bindFilter('memory-type-filter', 'type', 'user');
        bindFilter('memory-status-filter', 'status', 'user');

        // 项目记忆搜索
        const wsSearch = document.getElementById('ws-memory-search');
        if (wsSearch) {
            let d;
            wsSearch.addEventListener('input', () => {
                clearTimeout(d);
                d = setTimeout(() => { wsState.query = wsSearch.value; wsState.page = 1; loadWorkspaceMemories(); }, 300);
            });
        }
        // 项目记忆类型 / 状态筛选下拉
        bindFilter('ws-type-filter', 'type', 'workspace');
        bindFilter('ws-status-filter', 'status', 'workspace');
        // 项目记忆项目筛选
        const wsProjectFilter = document.getElementById('ws-project-filter');
        if (wsProjectFilter) {
            wsProjectFilter.addEventListener('change', () => {
                wsState.workspace_id = wsProjectFilter.value;
                wsState.page = 1;
                loadWorkspaceMemories();
            });
        }

        // 会话历史筛选：项目（工作区）+ 状态，任一变化都回到第 1 页
        const sessionsProjectFilter = document.getElementById('sessions-project-filter');
        if (sessionsProjectFilter) {
            sessionsProjectFilter.addEventListener('change', () => {
                historyState.workspace_id = sessionsProjectFilter.value;
                historyState.page = 1;
                loadTaskHistory();
            });
        }
        const sessionsStatusFilter = document.getElementById('sessions-status-filter');
        if (sessionsStatusFilter) {
            sessionsStatusFilter.addEventListener('change', () => {
                historyState.status = sessionsStatusFilter.value;
                historyState.page = 1;
                loadTaskHistory();
            });
        }

        // 刷新按钮：重新查当前 Tab（保留各 Tab 已选的筛选/分页状态）
        window.bindRefreshButton('memory-refresh', loadUserMemories);
        window.bindRefreshButton('ws-memory-refresh', async () => {
            // 项目列表可能新增，先刷新它再拉记忆，否则卡片上的项目徽章会退化成裸 id
            await loadWorkspaces();
            return loadWorkspaceMemories();
        });
        window.bindRefreshButton('sessions-refresh', loadTaskHistory);

        // 初始加载：工作区列表必须先就绪，否则记忆卡片上的项目徽章会退化成裸 id
        // （原实现五个请求并发，loadWorkspaceMemories 常先于 loadWorkspaces 完成 → 项目名解析失败）
        (async () => {
            await loadWorkspaces();
            loadDictionaries();
            loadUserMemories();
            loadWorkspaceMemories();
            loadTaskHistory();
        })();
    }

    document.addEventListener('DOMContentLoaded', init);
})();
