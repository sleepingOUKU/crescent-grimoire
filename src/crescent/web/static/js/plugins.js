/**
 * plugins.js — 插件页前端逻辑
 */

(function() {
    'use strict';

    const API = window.CrescentAPI;
    const ws = window.crescentWS;

    // ===== 搜索高亮辅助（参考能力页技能 Tab） =====
    let _currentPluginQuery = '';

    function highlightText(text, query) {
        if (!query || !text) return escapeHtml(text || '');
        const escaped = escapeHtml(text);
        const q = query.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        const regex = new RegExp(`(${q})`, 'gi');
        return escaped.replace(regex, '<span class="search-highlight">$1</span>');
    }

    // ===== 加载插件列表 =====
    async function loadPlugins(query = '') {
        _currentPluginQuery = query;
        try {
            let url = '/api/plugins';
            if (query) url += `?q=${encodeURIComponent(query)}`;
            const plugins = await API.get(url);
            renderPlugins(plugins);
            updateHooksMap(plugins);
        } catch (e) {
            console.log('[Plugins] 加载失败:', e.message);
            renderPlugins([]);
        }
    }

    function renderPlugins(plugins) {
        const grid = document.getElementById('plugins-grid');
        if (!grid) return;

        if (!plugins || plugins.length === 0) {
            const emptyText = _currentPluginQuery
                ? `没有匹配 “${escapeHtml(_currentPluginQuery)}” 的插件`
                : '暂无已安装插件';
            grid.innerHTML = `<div class="empty-page"><div class="icon">${svgIcon('icon-puzzle', 32)}</div><p>${emptyText}</p><p style="font-size:12px;color:var(--text-muted)">点击右上角“安装插件”添加</p></div>`;
            return;
        }

        const q = _currentPluginQuery;
        grid.innerHTML = plugins.map(p => {
            const nameHtml = highlightText(p.name, q);
            const descHtml = highlightText(p.description || '无描述', q);
            const safeName = escapeHtml(p.name);
            const meta = [];
            if (p.version) meta.push(`v${escapeHtml(p.version)}`);
            if (p.path) meta.push(escapeHtml(p.path));
            return `
            <div class="card" data-id="${safeName}">
                <div class="card-header">
                    <span class="card-title">${nameHtml}</span>
                    <span class="source-tag source-${p.source || 'plugin'}">${p.source || 'plugin'}</span>
                </div>
                <div class="card-body">
                    <p style="margin-bottom:8px">${descHtml}</p>
                    <div style="font-size:11px;color:var(--text-muted)">
                        钩子: ${(p.hooks || []).map(h => `<code>${highlightText(h, q)}</code>`).join(', ') || '无'}
                    </div>
                    ${meta.length ? `<div style="font-size:11px;color:var(--text-muted);margin-top:6px;word-break:break-all">${meta.join(' · ')}</div>` : ''}
                </div>
                <div class="card-footer">
                    <button class="btn btn-secondary btn-sm" data-action="plugin-config" data-name="${escapeAttr(p.name)}" style="margin-right:8px">配置</button>
                    <button class="btn btn-secondary btn-sm" data-action="plugin-reload" data-name="${escapeAttr(p.name)}" title="重载磁盘上的最新代码">重载</button>
                    <button class="btn btn-danger btn-sm" data-action="plugin-unload" data-name="${escapeAttr(p.name)}" style="margin-left:8px">卸载</button>
                    <label class="toggle" style="margin-left:auto">
                        <input type="checkbox" ${p.enabled !== false ? 'checked' : ''} data-action="plugin-toggle" data-name="${escapeAttr(p.name)}">
                        <span class="toggle-slider"></span>
                    </label>
                </div>
            </div>
        `;
        }).join('');
    }

    // ===== 钩子映射 =====
    function updateHooksMap(plugins) {
        // 使用实际的钩子名称（与 BasePlugin 中的定义一致）
        const hookNames = [
            'on_loop_start',
            'on_llm_request',
            'on_llm_response',
            'on_tool_call',
            'on_tool_result',
            'on_loop_end',
            'on_task_end'
        ];
        
        hookNames.forEach(hook => {
            const cell = document.getElementById(`hook-${hook}`);
            if (!cell) return;
            
            const bound = (plugins || [])
                .filter(p => p.enabled !== false && (p.hooks || []).includes(hook))
                .map(p => p.name);
            
            cell.textContent = bound.length > 0 ? bound.join(', ') : '—';
        });
    }

    // ===== 审批队列 =====
    async function loadApprovals() {
        try {
            const approvals = await API.get('/api/plugins/approvals');
            renderApprovals(approvals);
        } catch (e) {
            console.log('[Plugins] 加载审批失败:', e.message);
            renderApprovals([]);
        }
    }

    function renderApprovals(approvals) {
        const list = document.getElementById('approval-list');
        const countBadge = document.getElementById('approval-count');
        if (!list) return;

        const count = approvals?.length || 0;
        if (countBadge) {
            countBadge.textContent = count;
            if (count > 0) countBadge.classList.remove('hidden');
            else countBadge.classList.add('hidden');
        }

        if (count === 0) {
            list.innerHTML = `<div class="empty-page"><div class="icon">${svgIcon('icon-check', 32)}</div><p>审批队列为空</p><p style="font-size:12px;color:var(--text-muted)">待人工审批的危险工具调用将显示在这里（默认 approval.auto_approve_all=true 时自动放行，不会进入队列）</p></div>`;
            return;
        }

        list.innerHTML = approvals.map(a => {
            const rid = a.request_id || a.id || '';
            let paramsHtml = '';
            try {
                paramsHtml = escapeHtml(JSON.stringify(a.tool_params || {}, null, 2));
            } catch (e) { paramsHtml = ''; }
            return `
            <div class="approval-card" data-id="${escapeHtml(rid)}">
                <div class="approval-header">
                    <span class="approval-tool">${svgIcon('icon-shield', 14)} ${escapeHtml(a.tool_name)}</span>
                    <span class="approval-timer">${a.status || 'pending'}</span>
                </div>
                ${paramsHtml ? `<div class="approval-params">${paramsHtml}</div>` : ''}
                <div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">
                    任务: ${escapeHtml(a.task_id)}
                </div>
                <div class="approval-actions">
                    <button class="btn btn-success btn-sm" data-action="approval-approve" data-id="${escapeAttr(rid)}">✓ 批准</button>
                    <button class="btn btn-danger btn-sm" data-action="approval-reject" data-id="${escapeAttr(rid)}">✗ 拒绝</button>
                    <button class="btn btn-secondary btn-sm" data-action="approval-always" data-id="${escapeAttr(rid)}">永久批准此工具</button>
                </div>
            </div>`;
        }).join('');
    }

    // ===== 审批操作 =====
    window.approveRequest = async function(id) {
        try {
            const res = await API.post(`/api/plugins/approvals/${encodeURIComponent(id)}/approve`);
            if (res && res.approved === false) { console.warn('[Plugins] 批准失败: 请求不存在或已处理', id); }
            loadApprovals();
        } catch (e) {
            console.error('[Plugins] 批准失败:', e);
        }
    };

    window.rejectRequest = async function(id) {
        try {
            const res = await API.post(`/api/plugins/approvals/${encodeURIComponent(id)}/reject`);
            if (res && res.rejected === false) { console.warn('[Plugins] 拒绝失败: 请求不存在或已处理', id); }
            loadApprovals();
        } catch (e) {
            console.error('[Plugins] 拒绝失败:', e);
        }
    };

    window.approveAlways = async function(id) {
        if (!(await showConfirmModal('确定永久批准此工具？以后将不再拦截。'))) return;
        try {
            const res = await API.post(`/api/plugins/approvals/${encodeURIComponent(id)}/approve_always`);
            if (res && res.approved_always === false) { console.warn('[Plugins] 永久批准失败: 请求不存在或已处理', id); }
            loadApprovals();
        } catch (e) {
            console.error('[Plugins] 永久批准失败:', e);
        }
    };

    // ===== 插件配置 =====
    window.openPluginConfig = async function(name) {
        try {
            const plugin = await API.get(`/api/plugins/${name}`);
            const modal = document.getElementById('plugin-config-modal');
            const title = document.getElementById('plugin-config-title');
            const fields = document.getElementById('plugin-config-fields');

            if (title) title.textContent = `配置: ${plugin.name}`;
            if (fields) {
                const config = plugin.config || {};
                if (Object.keys(config).length === 0) {
                    fields.innerHTML = `<div style="text-align:center;padding:24px 0;color:var(--text-muted)">
                        <div style="font-size:32px;opacity:0.3;margin-bottom:8px">⚙</div>
                        <p>该插件无可配置项</p>
                        <p style="font-size:12px;color:var(--text-muted);margin-top:4px">此插件已通过默认参数运行，无需额外配置</p>
                    </div>`;
                } else {
                    fields.innerHTML = Object.entries(config).map(([key, value]) => `
                        <div class="form-group">
                            <label class="form-label">${escapeHtml(key)}</label>
                            <input class="form-input plugin-config-field" data-key="${escapeHtml(key)}" value="${escapeHtml(String(value))}">
                        </div>
                    `).join('');
                }
            }
            if (modal) {
                modal.dataset.pluginName = name;
                const saveBtn = modal.querySelector('#btn-save-plugin-config');
                if (saveBtn) saveBtn.disabled = Object.keys(plugin.config || {}).length === 0;
                modal.classList.remove('hidden');
            }
        } catch (e) {
            console.error('[Plugins] 获取配置失败:', e);
        }
    };

    async function savePluginConfig() {
        const modal = document.getElementById('plugin-config-modal');
        if (!modal) return;
        const name = modal.dataset.pluginName;
        if (!name) return;

        const fields = modal.querySelectorAll('.plugin-config-field');
        const config = {};
        fields.forEach(f => { config[f.dataset.key] = f.value; });

        try {
            await API.put(`/api/plugins/${name}`, { config });
            modal.classList.add('hidden');
            loadPlugins(_currentPluginQuery);
        } catch (e) {
            console.error('[Plugins] 保存配置失败:', e);
        }
    }

    // ===== 可加载插件列表（文件夹式插件：扫描插件目录 + 运行时加载） =====
    async function loadAvailablePlugins() {
        const list = document.getElementById('available-plugins-list');
        if (!list) return;
        try {
            const available = await API.get('/api/plugins/available');
            if (!available || available.length === 0) {
                list.innerHTML = '<div class="empty-page"><p>未发现可加载的插件</p><p style="font-size:12px;color:var(--text-muted)">把插件文件夹放入 data/plugins/ 后点击“重新扫描”</p></div>';
                return;
            }
            list.innerHTML = available.map(p => {
                const label = p.title || p.name || p.id;
                const ref = p.path || p.id || p.name;
                return `
                <div class="card" style="padding:12px">
                    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
                        <div>
                            <div style="font-weight:600">${escapeHtml(label)}</div>
                            <div style="font-size:11px;color:var(--text-muted);margin-top:4px">${escapeHtml(p.description || '')}</div>
                            ${p.path ? `<div style="font-size:11px;color:var(--text-muted);margin-top:4px;word-break:break-all">${escapeHtml(p.path)}</div>` : ''}
                            ${p.error ? `<div style="font-size:11px;color:var(--danger,#e5484d);margin-top:4px">加载失败: ${escapeHtml(p.error)}</div>` : ''}
                        </div>
                        <div style="display:flex;align-items:center;gap:8px">
                            <span class="source-tag source-${escapeHtml(p.source || 'builtin')}">${escapeHtml(p.source || 'builtin')}</span>
                            <button class="btn btn-primary btn-sm" data-action="plugin-load" data-ref="${escapeAttr(ref)}">加载</button>
                        </div>
                    </div>
                </div>`;
            }).join('');
        } catch (e) {
            console.log('[Plugins] 加载可加载插件失败:', e.message);
            list.innerHTML = '<div class="empty-page"><p>加载失败</p></div>';
        }
    }

    // ===== 运行时加载 / 重载 / 卸载（文件夹式插件热插拔） =====
    window.loadPlugin = async function(ref) {
        try {
            const body = (ref && (ref.includes('/') || ref.includes('\\'))) ? { path: ref } : { name: ref };
            const res = await API.post('/api/plugins/load', body);
            console.log('[Plugins] 已加载:', res.name || res.id);
            loadPlugins(_currentPluginQuery);
            loadAvailablePlugins();
        } catch (e) {
            console.error('[Plugins] 加载失败:', e);
            showToast(`插件加载失败: ${e.message}`, 'error');
        }
    };

    window.reloadPlugin = async function(name) {
        try {
            await API.post(`/api/plugins/${encodeURIComponent(name)}/reload`);
            loadPlugins(_currentPluginQuery);
        } catch (e) {
            console.error('[Plugins] 重载失败:', e);
            showToast(`插件重载失败: ${e.message}`, 'error');
        }
    };

    window.unloadPlugin = async function(name) {
        if (typeof showConfirmModal === 'function') {
            if (!(await showConfirmModal(`确定卸载插件 “${name}”？磁盘文件不会被删除。`))) return;
        }
        try {
            await API.post(`/api/plugins/${encodeURIComponent(name)}/unload`);
            loadPlugins(_currentPluginQuery);
        } catch (e) {
            console.error('[Plugins] 卸载失败:', e);
            showToast(`插件卸载失败: ${e.message}`, 'error');
        }
    };

    // 重新扫描插件目录并加载新插件
    window.rescanPlugins = async function() {
        try {
            const res = await API.post('/api/plugins/reload');
            console.log('[Plugins] 重扫描完成:', res);
            loadPlugins(_currentPluginQuery);
            loadAvailablePlugins();
        } catch (e) {
            console.error('[Plugins] 重新扫描失败:', e);
        }
    };

    // ===== 切换插件 =====
    window.togglePlugin = async function(name, enabled) {
        try {
            await API.put(`/api/plugins/${name}`, { enabled });
            loadPlugins(_currentPluginQuery);
        } catch (e) {
            console.error('[Plugins] 切换失败:', e);
        }
    };

    // ===== WebSocket 审批通知 =====
    function initApprovalListener() {
        if (!ws) return;
        ws.subscribe('system', (data) => {
            // 后端广播结构为 {event, channel, data}，事件名在 data.event（修复 bug 2.7）
            const event = data.event || data.type;
            if (event === 'approval_needed' || event === 'approval_resolved') {
                loadApprovals();
            }
        });
    }

    // ===== 初始化 =====
    function init() {
        document.getElementById('btn-install-plugin')?.addEventListener('click', () => {
            loadAvailablePlugins();
            document.getElementById('install-plugin-modal')?.classList.remove('hidden');
        });
        document.getElementById('btn-rescan-plugins')?.addEventListener('click', () => {
            rescanPlugins();
        });
        document.getElementById('btn-save-plugin-config')?.addEventListener('click', savePluginConfig);

        // 列表内联事件 → data-action 事件委托（容器重写 innerHTML 后无需重新挂）
        bindActions('plugins-grid', {
            'plugin-config': el => openPluginConfig(el.dataset.name),
            'plugin-reload': el => reloadPlugin(el.dataset.name),
            'plugin-unload': el => unloadPlugin(el.dataset.name),
        });
        bindActions('plugins-grid', {
            'plugin-toggle': el => togglePlugin(el.dataset.name, el.checked),
        }, 'change');
        bindActions('approval-list', {
            'approval-approve': el => approveRequest(el.dataset.id),
            'approval-reject': el => rejectRequest(el.dataset.id),
            'approval-always': el => approveAlways(el.dataset.id),
        });
        bindActions('available-plugins-list', {
            'plugin-load': el => loadPlugin(el.dataset.ref),
        });

        // 已安装插件搜索（参考能力页技能 Tab）
        const pluginSearch = document.getElementById('plugin-search');
        if (pluginSearch) {
            let debounce;
            pluginSearch.addEventListener('input', () => {
                clearTimeout(debounce);
                debounce = setTimeout(() => loadPlugins(pluginSearch.value), 300);
            });
        }

        initApprovalListener();
        loadPlugins();
        loadApprovals();
    }

    document.addEventListener('DOMContentLoaded', init);
})();
