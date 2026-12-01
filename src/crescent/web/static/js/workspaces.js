/**
 * workspaces.js — 工作区管理页前端逻辑
 * 完整 CRUD + 人设下拉选择 + 系统工作区只读
 */

(function() {
    'use strict';

    const API = window.CrescentAPI;
    let editingWorkspaceId = null;
    let personaList = [];  // 缓存人设列表

    // ===== 加载人设列表（供下拉框使用） =====
    async function loadPersonas() {
        try {
            const resp = await API.get('/api/personas');
            personaList = resp.personas || resp || [];
        } catch (e) {
            console.warn('[WS] 加载人设列表失败:', e.message);
            personaList = [];
        }
    }

    function renderPersonaSelect(selectedId) {
        const sel = document.getElementById('ws-persona');
        if (!sel) return;
        sel.innerHTML = '<option value="">跟随全局</option>';
        personaList.forEach(p => {
            const opt = document.createElement('option');
            opt.value = p.id || p.persona_id || '';
            opt.textContent = p.name || p.id || '未命名';
            if (selectedId && opt.value === selectedId) opt.selected = true;
            sel.appendChild(opt);
        });
    }

    // ===== 电脑能力权限级别下拉（approve 仅非系统工作区可选） =====
    const LEVEL_LABELS = {
        local: 'local — 受限（仅文件/网络工具，路径限工作区）',
        approve: 'approve — 审批（全部工具，危险操作需审批）',
        full: 'full — 全权（全部工具与路径）',
    };

    function renderLevelSelect(isSystem, selected) {
        const sel = document.getElementById('ws-permission-level');
        if (!sel) return;
        const levels = isSystem ? ['local', 'full'] : ['local', 'approve', 'full'];
        sel.innerHTML = levels.map(l => `<option value="${l}">${LEVEL_LABELS[l]}</option>`).join('');
        sel.value = levels.includes(selected) ? selected : 'local';
    }

    // ===== 技能/工具绑定 chip 控件（交互参考能力管理-技能编辑的依赖工具，不提供手动输入） =====
    const bindingLists = { skills: [], tools: [] };
    const BINDING_CONTAINERS = {
        skills: 'ws-skill-bindings-chips',
        tools: 'ws-tool-bindings-chips',
    };
    const BINDING_SELECTS = {
        skills: 'ws-skill-bindings-select',
        tools: 'ws-tool-bindings-select',
    };
    let knownSkillNames = null;  // 系统技能名集合；null 表示尚未加载
    let knownToolNames = null;   // 系统工具名集合；null 表示尚未加载
    let skillTitleMap = {};      // 技能 name -> 显示名称（title），用于下拉与 chip 展示

    function renderBindingChips(key) {
        const container = document.getElementById(BINDING_CONTAINERS[key]);
        if (!container) return;
        const known = key === 'skills' ? knownSkillNames : knownToolNames;
        container.innerHTML = bindingLists[key].map((item, i) => {
            const invalid = known !== null && !known.has(item);
            const bg = invalid ? 'var(--danger)' : 'var(--accent)';
            const titleAttr = invalid ? ` title="系统中不存在该${key === 'skills' ? '技能' : '工具'}"` : '';
            // 技能优先显示名称（title），无名称时回退英文编码
            const label = key === 'skills' ? (skillTitleMap[item] || item) : item;
            return `
            <span${titleAttr} style="display:inline-flex;align-items:center;gap:4px;padding:2px 8px;background:${bg};color:#fff;border-radius:var(--radius-sm);font-size:12px">
                ${escapeHtml(label)}
                <button type="button" class="btn-remove-chip" data-index="${i}" style="background:none;border:none;color:#fff;cursor:pointer;font-size:14px;line-height:1;padding:0 2px">&times;</button>
            </span>
            `;
        }).join('');
        container.querySelectorAll('.btn-remove-chip').forEach(btn => {
            btn.addEventListener('click', () => {
                bindingLists[key].splice(parseInt(btn.dataset.index), 1);
                renderBindingChips(key);
            });
        });
    }

    function addBindingChip(key, text) {
        const v = text.trim();
        if (v && !bindingLists[key].includes(v)) {
            bindingLists[key].push(v);
            renderBindingChips(key);
        }
    }

    function setBindingChips(key, values) {
        bindingLists[key] = [...new Set((values || []).map(v => String(v).trim()).filter(Boolean))];
        renderBindingChips(key);
    }

    // 拉取系统技能/工具列表：填充下拉选项，并用于标红不存在的绑定项
    async function loadBindingOptions() {
        try {
            const skills = await API.get('/api/skills');
            const list = Array.isArray(skills) ? skills : (skills.skills || []);
            knownSkillNames = new Set(list.map(s => s.name));
            skillTitleMap = {};
            list.forEach(s => { skillTitleMap[s.name] = s.title || s.name; });
            const sel = document.getElementById(BINDING_SELECTS.skills);
            if (sel) {
                sel.innerHTML = '<option value="">＋ 选择要绑定的技能...</option>' +
                    list.map(s => `<option value="${escapeHtml(s.name)}">${escapeHtml(s.title || s.name)}</option>`).join('');
            }
            renderBindingChips('skills');
        } catch (e) {
            console.warn('[WS] 加载技能列表失败:', e.message);
        }
        try {
            const resp = await API.get('/api/tools');
            const tools = Array.isArray(resp) ? resp : (resp.tools || []);
            knownToolNames = new Set(tools.map(t => t.name));
            const sel = document.getElementById(BINDING_SELECTS.tools);
            if (sel) {
                sel.innerHTML = '<option value="">＋ 选择要限制的工具...</option>' +
                    tools.map(t => `<option value="${escapeHtml(t.name)}">${escapeHtml(t.name)}</option>`).join('');
            }
            renderBindingChips('tools');
        } catch (e) {
            console.warn('[WS] 加载系统工具列表失败:', e.message);
        }
    }

    // ===== 加载工作区列表 =====
    async function loadWorkspaces() {
        try {
            const workspaces = await API.get('/api/workspaces');
            renderWorkspaces(workspaces);
        } catch (e) {
            console.error('[WS] 加载失败:', e.message);
            renderWorkspaces([]);
            return false;
        }
    }

    function renderWorkspaces(workspaces) {
        const grid = document.getElementById('workspaces-grid');
        if (!grid) return;

        if (!workspaces || workspaces.length === 0) {
            grid.innerHTML = '<div class="empty_page"><div class="icon"><svg viewBox="0 0 24 24" width="32" height="32"><use href="/static/icons/biz-icons.svg?v=1#icon-folder"/></svg></div><p>暂无工作区，点击右上角新建</p></div>';
            return;
        }

        // 分组：系统工作区 vs 普通工作区
        const systemWs = workspaces.filter(ws => ws.is_system);
        const normalWs = workspaces.filter(ws => !ws.is_system);

        let html = '';

        // 系统工作区单独一行（只读）
        if (systemWs.length > 0) {
            html += '<div style="grid-column:1/-1;margin-bottom:4px"><span style="font-size:12px;color:var(--text-muted);font-weight:600">🔒 系统工作区</span></div>';
            html += systemWs.map(ws => renderWsCard(ws, true)).join('');
        }

        // 普通工作区
        if (normalWs.length > 0) {
            if (systemWs.length > 0) {
                html += '<div style="grid-column:1/-1;margin-top:12px;margin-bottom:4px"><span style="font-size:12px;color:var(--text-muted);font-weight:600">📂 自定义工作区</span></div>';
            }
            html += normalWs.map(ws => renderWsCard(ws, false)).join('');
        }

        grid.innerHTML = html;

        // 绑定事件（仅普通工作区有编辑/删除按钮）
        grid.querySelectorAll('.btn-ws-edit').forEach(btn => {
            btn.addEventListener('click', () => editWorkspace(btn.dataset.id));
        });
        grid.querySelectorAll('.btn-ws-delete').forEach(btn => {
            btn.addEventListener('click', () => deleteWorkspace(btn.dataset.id, btn.dataset.name));
        });
    }

    function renderWsCard(ws, isSystem) {
        const defaultBadge = ws.is_default
            ? '<span class="status-badge status-neutral" style="font-size:10px">默认</span>'
            : '';
        const systemBadge = isSystem
            ? '<span class="status-badge" style="font-size:10px;background:var(--text-muted);color:#fff">系统</span>'
            : '';
        const promptOverlay = ws.prompt_overlay || '';
        const personaName = ws.persona_id
            ? (personaList.find(p => (p.id || p.persona_id) === ws.persona_id)?.name || ws.persona_id)
            : '跟随全局';
        const level = ws.permission_level || 'local';
        const levelLabel = { local: 'local（受限）', approve: 'approve（审批）', full: 'full（全权）' }[level] || level;
        const compressionMode = ws.compression_mode === 'chat' ? 'chat' : 'task';
        const compressionLabel = compressionMode === 'chat' ? 'chat（轮粒度）' : 'task（任务粒度）';
        // 用户级（全局）记忆可见性：系统工作区恒可见；其余工作区默认关闭（记忆只在本工作区）
        const memoryLabel = ws.user_memory_visible === true ? '全局可见' : '仅本工作区';

        // 删除按钮：仅 allow_delete=true 的工作区可删除（默认工作区/系统工作区不可删）
        const canDelete = ws.allow_delete === true;
        const deleteBtnHtml = canDelete
            ? `<button class="btn btn-danger btn-sm btn-ws-delete" data-id="${escapeAttr(ws.workspace_id)}" data-name="${escapeHtml(ws.name)}" style="margin-left:auto">删除</button>`
            : '';

        // 「新建会话」：跳到聊天页并在该工作区下开一个新会话（chat.js 消费 ?workspace= 参数）。
        // 仅非系统工作区显示 —— 通用/渠道助手会话由系统按 session_type 自动归属，
        // 输入区的工作区选择器也刻意排除了系统工作区（见 chat.js populateWorkspaceOptions）。
        const newSessionBtnHtml = isSystem
            ? ''
            : `<a class="btn btn-primary btn-sm" href="/?workspace=${encodeURIComponent(ws.workspace_id)}">新建会话</a>`;

        const footer = `<div class="card-footer">
                    ${newSessionBtnHtml}
                    <button class="btn btn-secondary btn-sm btn-ws-edit" data-id="${escapeAttr(ws.workspace_id)}">编辑</button>
                    ${deleteBtnHtml}
                </div>`;

        return `
            <div class="card" data-id="${escapeAttr(ws.workspace_id)}" ${isSystem ? 'style="opacity:0.85"' : ''}>
                <div class="card-header">
                    <span class="card-title"><svg viewBox="0 0 24 24" width="16" height="16" style="vertical-align:-2px;margin-right:4px"><use href="/static/icons/biz-icons.svg?v=1#icon-folder"/></svg>${escapeHtml(ws.name || ws.workspace_id)}</span>
                    ${defaultBadge}${systemBadge}
                </div>
                <div class="card-body">
                    ${ws.description ? `<div style="font-size:12px;color:var(--text-secondary);margin-bottom:6px">${escapeHtml(ws.description.substring(0, 80))}${ws.description.length > 80 ? '...' : ''}</div>` : ''}
                    <div style="font-size:11px;color:var(--text-muted);margin-bottom:4px">人设: ${escapeHtml(personaName)} · 电脑权限: ${escapeHtml(levelLabel)} · 压缩: ${escapeHtml(compressionLabel)} · 用户记忆: ${escapeHtml(memoryLabel)}</div>
                    ${promptOverlay ? `<div style="font-size:11px;color:var(--text-muted);margin-bottom:4px">提示词叠加: ${escapeHtml(promptOverlay.substring(0, 40))}${promptOverlay.length > 40 ? '...' : ''}</div>` : ''}
                    ${ws.created_at ? `<div style="font-size:11px;color:var(--text-muted)">创建: ${new Date(ws.created_at).toLocaleDateString('zh-CN')}</div>` : ''}
                </div>
                ${footer}
            </div>`;
    }

    // ===== 模态框 =====
    function openModal(workspace = null) {
        const modal = document.getElementById('workspace-modal');
        const title = document.getElementById('workspace-modal-title');
        const deleteBtn = document.getElementById('btn-delete-workspace');
        if (!modal) return;

        editingWorkspaceId = workspace?.workspace_id || null;
        const isSystem = workspace?.is_system === true;
        if (title) title.textContent = workspace ? (isSystem ? '编辑系统工作区' : '编辑工作区') : '新建工作区';

        const nameEl = document.getElementById('ws-name');
        const defaultEl = document.getElementById('ws-is-default');
        const defaultRow = defaultEl?.closest('.form-group');

        if (workspace) {
            nameEl.value = workspace.name || '';
            document.getElementById('ws-description').value = workspace.description || '';
            defaultEl.checked = workspace.is_default === true;
            const promptOverlayEl = document.getElementById('ws-prompt-overlay');
            if (promptOverlayEl) promptOverlayEl.value = workspace.prompt_overlay || '';
            setBindingChips('skills', workspace.skill_bindings);
            setBindingChips('tools', workspace.tool_bindings);
            loadBindingOptions();
            renderPersonaSelect(workspace.persona_id || '');
            renderLevelSelect(isSystem, workspace.permission_level || 'local');
            const compressionEl = document.getElementById('ws-compression-mode');
            if (compressionEl) {
                compressionEl.value = workspace.compression_mode === 'chat' ? 'chat' : 'task';
                // 系统工作区的压缩方案由内置约定固定（后端更新白名单不接受该字段）
                compressionEl.disabled = isSystem;
            }

            // 系统工作区: 名称不可改，不展示默认工作区开关
            nameEl.disabled = isSystem;
            defaultEl.disabled = isSystem;
            if (defaultRow) defaultRow.classList.toggle('hidden', isSystem);
            // 用户级（全局）记忆可见性：系统工作区恒可见，不展示该开关（后端白名单也不接受）
            const memoryVisibleEl = document.getElementById('ws-user-memory-visible');
            const memoryVisibleRow = document.getElementById('ws-user-memory-visible-group');
            if (memoryVisibleEl) {
                memoryVisibleEl.checked = workspace.user_memory_visible === true;
                memoryVisibleEl.disabled = isSystem;
            }
            if (memoryVisibleRow) memoryVisibleRow.classList.toggle('hidden', isSystem);
            // 删除按钮：仅 allow_delete=true 时显示（默认工作区/系统工作区不可删）
            if (workspace.allow_delete === true) {
                deleteBtn?.classList.remove('hidden');
                deleteBtn.onclick = () => {
                    deleteWorkspace(workspace.workspace_id, workspace.name);
                    modal.classList.add('hidden');
                };
            } else {
                deleteBtn?.classList.add('hidden');
            }
        } else {
            nameEl.value = '';
            nameEl.disabled = false;
            document.getElementById('ws-description').value = '';
            defaultEl.checked = false;
            defaultEl.disabled = false;
            if (defaultRow) defaultRow.classList.remove('hidden');
            const promptOverlayEl = document.getElementById('ws-prompt-overlay');
            if (promptOverlayEl) promptOverlayEl.value = '';
            setBindingChips('skills', []);
            setBindingChips('tools', []);
            loadBindingOptions();
            renderPersonaSelect('');
            renderLevelSelect(false, 'local');
            const compressionEl = document.getElementById('ws-compression-mode');
            if (compressionEl) {
                compressionEl.value = 'task';
                compressionEl.disabled = false;
            }
            // 非系统工作区默认不可见用户级（全局）记忆（后端 create 默认也是 False）
            const memoryVisibleEl = document.getElementById('ws-user-memory-visible');
            const memoryVisibleRow = document.getElementById('ws-user-memory-visible-group');
            if (memoryVisibleEl) {
                memoryVisibleEl.checked = false;
                memoryVisibleEl.disabled = false;
            }
            if (memoryVisibleRow) memoryVisibleRow.classList.remove('hidden');
            deleteBtn?.classList.add('hidden');
        }

        modal.classList.remove('hidden');
    }

    async function editWorkspace(id) {
        try {
            const all = await API.get('/api/workspaces');
            const ws = all.find(w => w.workspace_id === id);
            if (ws) openModal(ws);
        } catch (e) {
            showToast('加载工作区失败: ' + e.message, 'error');
        }
    }

    async function saveWorkspace() {
        const nameEl = document.getElementById('ws-name');
        const name = nameEl?.value.trim();
        if (!name) {
            showToast('请输入工作区名称', 'error');
            if (nameEl && !nameEl.disabled) nameEl.focus();
            return;
        }

        const promptOverlay = document.getElementById('ws-prompt-overlay')?.value.trim() || '';

        const data = {
            name,
            description: document.getElementById('ws-description')?.value.trim() || '',
            is_default: document.getElementById('ws-is-default')?.checked ?? false,
            persona_id: document.getElementById('ws-persona')?.value || null,
            permission_level: document.getElementById('ws-permission-level')?.value || 'local',
            compression_mode: document.getElementById('ws-compression-mode')?.value || 'task',
            prompt_overlay: promptOverlay,
            // 技能绑定 + 工具黑名单（chip 选择控件；tool_bindings 有值=列表内工具不可用，空=不限制）
            skill_bindings: [...bindingLists.skills],
            tool_bindings: [...bindingLists.tools],
            // 用户级（全局）记忆是否在本工作区可见；系统工作区由后端白名单忽略该字段
            user_memory_visible: document.getElementById('ws-user-memory-visible')?.checked === true,
        };

        try {
            if (editingWorkspaceId) {
                await API.put(`/api/workspaces/${editingWorkspaceId}`, data);
                showToast('工作区已更新');
            } else {
                await API.post('/api/workspaces', data);
                showToast('工作区已创建');
            }
            document.getElementById('workspace-modal')?.classList.add('hidden');
            loadWorkspaces();
        } catch (e) {
            showToast('保存失败: ' + e.message, 'error');
        }
    }

    async function deleteWorkspace(id, name) {
        if (!(await showConfirmModal(`确定删除工作区「${name}」？其下所有会话将被级联删除，此操作不可恢复。`))) return;
        try {
            await API.delete(`/api/workspaces/${id}`);
            showToast('工作区已删除');
            loadWorkspaces();
        } catch (e) {
            showToast('删除失败: ' + e.message, 'error');
        }
    }

    // ===== Toast =====
    function showToast(message, type = 'success') {
        let container = document.getElementById('toast-container');
        if (!container) {
            container = document.createElement('div');
            container.id = 'toast-container';
            container.style.cssText = 'position:fixed;top:20px;right:20px;z-index:9999;display:flex;flex-direction:column;gap:8px';
            document.body.appendChild(container);
        }
        const toast = document.createElement('div');
        toast.style.cssText = `padding:10px 16px;border-radius:8px;font-size:13px;color:#fff;background:${type === 'error' ? 'var(--danger, #dc2626)' : 'var(--success, #16a34a)'};box-shadow:0 4px 12px rgba(0,0,0,0.15);max-width:360px`;
        toast.textContent = message;
        container.appendChild(toast);
        setTimeout(() => { toast.style.opacity = '0'; toast.style.transition = 'opacity 0.3s'; setTimeout(() => toast.remove(), 300); }, 3000);
    }

    // ===== 初始化 =====
    function init() {
        const btnNew = document.getElementById('btn-new-workspace');
        if (btnNew) {
            btnNew.addEventListener('click', () => openModal());
        }

        const btnSave = document.getElementById('btn-save-workspace');
        if (btnSave) {
            btnSave.addEventListener('click', saveWorkspace);
        }

        // 绑定技能/工具黑名单：从系统列表下拉多选添加（不提供手动输入）
        document.getElementById(BINDING_SELECTS.skills)?.addEventListener('change', function() {
            if (this.value) {
                addBindingChip('skills', this.value);
                this.value = '';
            }
        });
        document.getElementById(BINDING_SELECTS.tools)?.addEventListener('change', function() {
            if (this.value) {
                addBindingChip('tools', this.value);
                this.value = '';
            }
        });

        loadPersonas();
        loadWorkspaces();
        window.bindRefreshButton('workspaces-refresh', loadWorkspaces);
    }

    document.addEventListener('DOMContentLoaded', init);
})();
