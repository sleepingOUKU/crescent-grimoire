/**
 * capabilities.js — 能力页前端逻辑
 */

(function() {
    'use strict';

    const API = window.CrescentAPI;

    // ===== 触发方式展示与表单辅助 =====
    const TRIGGER_LABELS = {
        'user_command': '用户指令',
        'scheduled': '定时',
        'event': '事件',
    };
    // 触发方式 / MCP 传输方式字典（优先后端 /api/config/* 驱动，失败用内置兜底）
    let _triggerOptionList = [];
    function triggerLabel(value) {
        const found = (_triggerOptionList || []).find(o => o.value === value);
        return found ? found.label : (TRIGGER_LABELS[value] || value);
    }
    const formatTriggers = (types) => (types && types.length ? types : ['user_command'])
        .map(t => triggerLabel(t)).join('/');

    // 触发方式 checkbox 由字典动态渲染；仍用 name="skill-trigger" 兼容 setTriggerCheckboxes/getCheckedTriggers
    function renderSkillTriggers() {
        const container = document.getElementById('skill-form-triggers');
        if (!container) return;
        const list = _triggerOptionList.length
            ? _triggerOptionList
            : Object.entries(TRIGGER_LABELS).map(([value, label]) => ({ value, label }));
        container.innerHTML = list.map(o => `
            <label style="display:flex;align-items:center;gap:5px;font-size:13px;cursor:pointer">
                <input type="checkbox" name="skill-trigger" value="${escapeAttr(o.value)}"> ${escapeHtml(o.label)}
            </label>`).join('');
    }
    async function loadTriggerDict() {
        try {
            const resp = await API.get('/api/config/skill-triggers');
            _triggerOptionList = (resp && resp.trigger_types) || [];
        } catch (e) {
            console.warn('[Cap] 加载触发方式字典失败:', e.message);
            _triggerOptionList = [];
        }
        renderSkillTriggers();
    }
    async function loadMcpTransportDict() {
        try {
            const resp = await API.get('/api/config/mcp-transports');
            const list = (resp && resp.transports) || [];
            const sel = document.getElementById('mcp-form-transport');
            if (sel && list.length) {
                const cur = sel.value;
                sel.innerHTML = list.map(o => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`).join('');
                if ([...sel.options].some(o => o.value === cur)) sel.value = cur;
            }
        } catch (e) {
            console.warn('[Cap] 加载 MCP 传输字典失败:', e.message);
        }
    }

    function setTriggerCheckboxes(types) {
        const selected = types && types.length ? types : ['user_command'];
        document.querySelectorAll('#skill-form-triggers input[name="skill-trigger"]').forEach(cb => {
            cb.checked = selected.includes(cb.value);
        });
    }
    function getCheckedTriggers() {
        const checked = [...document.querySelectorAll('#skill-form-triggers input[name="skill-trigger"]:checked')]
            .map(cb => cb.value);
        return checked.length ? checked : ['user_command'];
    }

    // ===== 技能表单 chip 控件（标签 / 适用任务 / 依赖工具，交互参考记忆管理标签） =====
    const skillFormLists = { tags: [], tasks: [], tools: [] };
    const SKILL_CHIP_CONTAINERS = {
        tags: 'skill-form-tags',
        tasks: 'skill-form-tasks',
        tools: 'skill-form-required-tools',
    };
    let knownToolNames = null;  // 系统工具名集合；null 表示工具列表尚未加载

    function renderSkillChips(key) {
        const container = document.getElementById(SKILL_CHIP_CONTAINERS[key]);
        if (!container) return;
        container.innerHTML = skillFormLists[key].map((item, i) => {
            const invalid = key === 'tools' && knownToolNames !== null && !knownToolNames.has(item);
            const bg = invalid ? 'var(--danger)' : 'var(--accent)';
            const titleAttr = invalid ? ' title="系统工具列表中不存在该工具"' : '';
            return `
            <span${titleAttr} style="display:inline-flex;align-items:center;gap:4px;padding:2px 8px;background:${bg};color:#fff;border-radius:var(--radius-sm);font-size:12px">
                ${escapeHtml(item)}
                <button type="button" class="btn-remove-chip" data-index="${i}" style="background:none;border:none;color:#fff;cursor:pointer;font-size:14px;line-height:1;padding:0 2px">&times;</button>
            </span>
            `;
        }).join('');
        container.querySelectorAll('.btn-remove-chip').forEach(btn => {
            btn.addEventListener('click', () => {
                skillFormLists[key].splice(parseInt(btn.dataset.index), 1);
                renderSkillChips(key);
            });
        });
    }

    function addSkillChip(key, text) {
        const v = text.trim();
        if (v && !skillFormLists[key].includes(v)) {
            skillFormLists[key].push(v);
            renderSkillChips(key);
        }
    }

    function setSkillChips(key, values) {
        skillFormLists[key] = [...new Set((values || []).map(v => String(v).trim()).filter(Boolean))];
        renderSkillChips(key);
    }

    // 拉取系统工具列表：填充依赖工具下拉选项，并用于标红不支持的工具
    async function loadToolsForSkillForm() {
        try {
            const resp = await API.get('/api/tools');
            const tools = Array.isArray(resp) ? resp : (resp.tools || []);
            knownToolNames = new Set(tools.map(t => t.name));
            const select = document.getElementById('skill-form-tools-select');
            if (select) {
                select.innerHTML = '<option value="">＋ 选择要添加的工具...</option>' +
                    tools.map(t => `<option value="${escapeHtml(t.name)}">${escapeHtml(t.name)}</option>`).join('');
            }
            renderSkillChips('tools');
        } catch (e) {
            console.warn('[Cap] 加载系统工具列表失败:', e.message);
        }
    }

    // ===== 搜索高亮辅助 =====
    let _currentToolQuery = '';
    let _currentSkillQuery = '';

    function highlightText(text, query) {
        if (!query || !text) return escapeHtml(text || '');
        const escaped = escapeHtml(text);
        const q = query.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        const regex = new RegExp(`(${q})`, 'gi');
        return escaped.replace(regex, '<span class="search-highlight">$1</span>');
    }

    // ===== 技能列表 =====
    async function loadSkills(trigger = 'all', query = '') {
        _currentSkillQuery = query;
        try {
            let url = '/api/skills';
            const params = [];
            if (trigger !== 'all') params.push(`trigger=${trigger}`);
            if (query) params.push(`q=${encodeURIComponent(query)}`);
            if (params.length) url += '?' + params.join('&');

            const skills = await API.get(url);
            renderSkills(skills);
        } catch (e) {
            console.log('[Cap] 加载技能失败:', e.message);
            renderSkills([]);
            return false;
        }
    }

    function renderSkills(skills) {
        const grid = document.getElementById('skills-grid');
        if (!grid) return;

        if (!skills || skills.length === 0) {
            grid.innerHTML = '<div class="empty-page"><div class="icon"><svg viewBox="0 0 24 24" width="32" height="32"><use href="/static/icons/biz-icons.svg?v=1#icon-book"/></svg></div><p>暂无技能，点击“新建技能”或“导入”创建</p></div>';
            return;
        }

        grid.innerHTML = skills.map(s => {
            const isEditable = s.source === 'custom' || s.source === 'imported';
            const desc = s.description || '无描述';
            const truncatedDesc = desc.length > 60 ? desc.slice(0, 60) + '...' : desc;
            const tags = s.tags || [];
            const visibleTags = tags.slice(0, 3);
            const hasMoreTags = tags.length > 3;
            const q = _currentSkillQuery;
            const nameHtml = highlightText(s.name, q);
            const descHtml = highlightText(truncatedDesc, q);

            return `
            <div class="card" data-id="${escapeAttr(s.id)}" style="display:flex;flex-direction:column">
                <div class="card-header">
                    <span class="card-title">${nameHtml}</span>
                    <span class="source-tag source-${s.source || 'builtin'}">${s.source || 'builtin'}</span>
                </div>
                <div style="margin:-4px 0 8px">
                    <span style="display:inline-flex;align-items:center;font-size:11px;font-weight:500;color:var(--accent);background:color-mix(in srgb, var(--accent) 12%, transparent);border:1px solid color-mix(in srgb, var(--accent) 25%, transparent);border-radius:var(--radius-sm);padding:2px 8px">${escapeHtml(formatTriggers(s.trigger_types))}</span>
                </div>
                <div class="card-body" style="flex:1">
                    <p style="margin-bottom:8px;color:var(--text-secondary);font-size:13px;line-height:1.5">${descHtml}</p>
                    <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
                        ${visibleTags.map(t => `<span class="filter-chip" style="font-size:10px;padding:2px 8px">${escapeHtml(t)}</span>`).join('')}
                        ${hasMoreTags ? `<span class="filter-chip" style="font-size:10px;padding:2px 8px;color:var(--text-secondary)">+${tags.length - 3}</span>` : ''}
                    </div>
                </div>
                <div class="card-footer" style="margin-top:auto">
                    <button class="btn btn-secondary btn-sm" data-action="skill-view" data-id="${escapeAttr(s.id)}">查看</button>
                    ${isEditable ? `<button class="btn btn-secondary btn-sm" data-action="skill-edit" data-id="${escapeAttr(s.id)}">编辑</button>` : ''}
                    ${isEditable ? `<button class="btn btn-danger btn-sm" data-action="skill-delete" data-id="${escapeAttr(s.id)}">删除</button>` : ''}
                    <label class="toggle" style="margin-left:auto">
                        <input type="checkbox" ${s.enabled !== false ? 'checked' : ''} data-action="skill-toggle" data-id="${escapeAttr(s.id)}">
                        <span class="toggle-slider"></span>
                    </label>
                </div>
            </div>
            `;
        }).join('');
    }

    // ===== 工具列表 =====
    // 平台名称映射
    const PLATFORM_LABELS = {
        'all': '全平台',
        'windows': 'Windows',
        'macos': 'macOS',
        'linux': 'Linux',
    };

    // 工具分类中文标签（与工具 Tab 过滤项保持一致）
    const CATEGORY_LABELS = {
        'file': '文件',
        'command': '命令',
        'web': '网络',
        'media': '媒体',
        'iot': 'IoT',
        'system': '系统',
        'schedule': '日程',
        'data': '数据',
        'context': '上下文',
        'platform': '平台',
        'general': '通用',
    };

    // 渠道名称映射（ToolMeta.supported_channels）
    const CHANNEL_LABELS = {
        'all': '全渠道',
        'web': 'Web',
        'qq': 'QQ',
        'wechat': '微信',
        'scheduler': '定时',
    };
    const CHANNEL_COLORS = {
        'all': '',
        'web': '#2f80ed',
        'qq': '#eb1923',
        'wechat': '#07c160',
        'scheduler': '#f2994a',
    };

    async function loadTools(category = 'all', query = '') {
        _currentToolQuery = query;
        try {
            let url = '/api/tools';
            const params = [];
            if (category !== 'all') params.push(`category=${category}`);
            if (query) params.push(`q=${encodeURIComponent(query)}`);
            if (params.length) url += '?' + params.join('&');

            const resp = await API.get(url);
            // 兼容新旧 API 格式
            if (Array.isArray(resp)) {
                renderTools({ current_platform: 'unknown', tools: resp, supported: resp, unsupported: [] });
            } else {
                renderTools(resp);
            }
        } catch (e) {
            console.log('[Cap] 加载工具失败:', e.message);
            renderTools({ current_platform: 'unknown', tools: [], supported: [], unsupported: [] });
            return false;
        }
    }

    function renderToolCard(t) {
        const platforms = t.supported_platforms || ['all'];
        const platformBadges = platforms.map(p => {
            const label = PLATFORM_LABELS[p] || p;
            const color = p === 'all' ? 'var(--primary)' : (p === 'windows' ? '#0078d4' : (p === 'macos' ? '#a2aaad' : '#f5a623'));
            return `<span style="font-size:10px;padding:1px 6px;border-radius:3px;background:${color}15;color:${color};border:1px solid ${color}30">${escapeHtml(label)}</span>`;
        }).join('');

        // 渠道徽章：仅渠道受限（非全渠道）时展示，避免每张卡片重复噪音
        const channels = t.supported_channels || ['all'];
        const channelBadges = channels.filter(c => c !== 'all').map(c => {
            const label = CHANNEL_LABELS[c] || c;
            const color = CHANNEL_COLORS[c] || '#8a94a6';
            return `<span title="仅支持渠道：${escapeAttr(label)}" style="font-size:10px;padding:1px 6px;border-radius:3px;background:${color}15;color:${color};border:1px solid ${color}30">${escapeHtml(label)}专属</span>`;
        }).join('');

        const desc = t.description || '无描述';
        const truncatedDesc = desc.length > 60 ? desc.slice(0, 60) + '...' : desc;
        const q = _currentToolQuery;
        const nameHtml = highlightText(t.name, q);
        const descHtml = highlightText(truncatedDesc, q);

        return `
            <div class="card" data-id="${escapeAttr(t.name)}" style="display:flex;flex-direction:column">
                <div class="card-header">
                    <span class="card-title">${nameHtml}</span>
                    <div style="display:flex;gap:6px;align-items:center">
                        ${channelBadges}
                        ${platformBadges}
                        <span class="source-tag source-${t.source || 'builtin'}">${t.source || 'builtin'}</span>
                    </div>
                </div>
                <div style="margin:-4px 0 8px;display:flex;align-items:center;justify-content:space-between;gap:8px">
                    <span style="display:inline-flex;align-items:center;font-size:11px;font-weight:500;color:var(--accent);background:color-mix(in srgb, var(--accent) 12%, transparent);border:1px solid color-mix(in srgb, var(--accent) 25%, transparent);border-radius:var(--radius-sm);padding:2px 8px">${escapeHtml(CATEGORY_LABELS[t.category] || t.category || '通用')}</span>
                    ${t.requires_approval ? `<span style="display:inline-flex;align-items:center;gap:3px;font-size:11px;font-weight:500;color:var(--warning);background:color-mix(in srgb, var(--warning) 12%, transparent);border:1px solid color-mix(in srgb, var(--warning) 25%, transparent);border-radius:var(--radius-sm);padding:2px 8px">${svgIcon('icon-warning', 12)} 需要审批</span>` : ''}
                </div>
                <div class="card-body" style="flex:1">
                    <p style="margin-bottom:8px;color:var(--text-secondary);font-size:13px;line-height:1.5">${descHtml}</p>
                </div>
                <div class="card-footer" style="margin-top:auto">
                    <button class="btn btn-secondary btn-sm" data-action="tool-test" data-name="${escapeAttr(t.name)}">${t.platform_compatible !== false ? '测试' : '不可用'}</button>
                    <label class="toggle" style="margin-left:auto">
                        <input type="checkbox" ${t.enabled !== false ? 'checked' : ''} data-action="tool-toggle" data-name="${escapeAttr(t.name)}">
                        <span class="toggle-slider"></span>
                    </label>
                </div>
            </div>
        `;
    }

    function renderTools(data) {
        const { current_platform, supported, unsupported } = data;
        cachedTools = [...(supported || []), ...(unsupported || [])];

        // 更新平台信息栏
        const badge = document.getElementById('current-platform-badge');
        if (badge) badge.textContent = PLATFORM_LABELS[current_platform] || current_platform;
        const stats = document.getElementById('platform-stats');
        if (stats) {
            const total = (supported || []).length + (unsupported || []).length;
            stats.textContent = `支持 ${supported ? supported.length : 0} / 不支持 ${unsupported ? unsupported.length : 0} / 共 ${total}`;
        }
        const sCount = document.getElementById('supported-count');
        if (sCount) sCount.textContent = `(${supported ? supported.length : 0})`;
        const uCount = document.getElementById('unsupported-count');
        if (uCount) uCount.textContent = unsupported && unsupported.length > 0 ? `(${unsupported.length})` : '';

        // 渲染支持的工具
        const sGrid = document.getElementById('tools-supported-grid');
        if (sGrid) {
            if (!supported || supported.length === 0) {
                sGrid.innerHTML = '<div class="empty-page"><div class="icon-svg"><svg viewBox="0 0 24 24"><use href="/static/icons/biz-icons.svg?v=1#icon-wrench"/></svg></div><p>暂无支持的工具</p></div>';
            } else {
                sGrid.innerHTML = supported.map(renderToolCard).join('');
            }
        }

        // 渲染不支持的工具
        const uGrid = document.getElementById('tools-unsupported-grid');
        const uSection = document.getElementById('unsupported-section');
        if (uGrid && uSection) {
            if (!unsupported || unsupported.length === 0) {
                uSection.style.display = 'none';
            } else {
                uSection.style.display = '';
                uGrid.innerHTML = unsupported.map(renderToolCard).join('');
            }
        }
    }

    // ===== 技能详情 =====
    let currentViewingSkill = null;

    window.viewSkill = async function(id) {
        try {
            const skill = await API.get(`/api/skills/${id}`);
            currentViewingSkill = id;
            const modal = document.getElementById('skill-detail-modal');
            const title = document.getElementById('skill-detail-title');
            const tags = document.getElementById('skill-detail-tags');
            const content = document.getElementById('skill-detail-content');
            const deleteBtn = document.getElementById('btn-delete-skill');

            if (title) title.textContent = skill.name;
            if (tags) {
                tags.innerHTML = `
                    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                        <span class="source-tag source-${skill.source || 'builtin'}">${skill.source || 'builtin'}</span>
                        ${skill.title ? `<span style="color:var(--text-secondary);font-size:13px">${escapeHtml(skill.title)}</span>` : ''}
                        <span style="margin-left:auto;font-size:12px;color:var(--text-secondary)">v${skill.version || '1.0.0'}</span>
                    </div>
                    <div style="margin-top:8px">
                        <span style="display:inline-flex;align-items:center;font-size:11px;font-weight:500;color:var(--accent);background:color-mix(in srgb, var(--accent) 12%, transparent);border:1px solid color-mix(in srgb, var(--accent) 25%, transparent);border-radius:var(--radius-sm);padding:2px 8px">${escapeHtml(formatTriggers(skill.trigger_types))}</span>
                    </div>
                `;
            }

            let extraInfo = '';

            // 依赖工具状态
            if (skill.required_tools && skill.required_tools.length > 0) {
                const depStatus = skill.dependency_status || {};
                const missing = depStatus.missing || [];
                const available = depStatus.available || skill.required_tools;
                extraInfo += `<div style="margin-top:12px;padding:10px;background:var(--bg-secondary);border-radius:8px">`;
                extraInfo += `<div style="font-weight:600;margin-bottom:6px;font-size:13px">🔧 依赖工具</div>`;
                if (available.length > 0) {
                    extraInfo += `<div style="margin-bottom:4px;font-size:12px"><span style="color:var(--success,#16a34a)">✓</span> 可用: ${available.map(t => `<code>${escapeHtml(t)}</code>`).join(', ')}</div>`;
                }
                if (missing.length > 0) {
                    extraInfo += `<div style="font-size:12px;color:var(--danger,#dc2626)"><span>✗</span> 缺失: ${missing.map(t => `<code>${escapeHtml(t)}</code>`).join(', ')}</div>`;
                    extraInfo += `<div style="font-size:11px;color:var(--text-secondary);margin-top:4px">请修改 required_tools 为本系统支持的工具名后启用</div>`;
                    extraInfo += `<button onclick="showSystemTools()" class="btn btn-sm btn-primary" style="margin-top:8px">查看系统工具列表</button>`;
                }
                extraInfo += `</div>`;
            }

            // 标签
            if (skill.tags && skill.tags.length > 0) {
                extraInfo += `<div style="margin-top:12px;padding:10px;background:var(--bg-secondary);border-radius:8px">`;
                extraInfo += `<div style="font-weight:600;margin-bottom:6px;font-size:13px">🏷️ 标签</div>`;
                extraInfo += `<div style="display:flex;gap:6px;flex-wrap:wrap">${skill.tags.map(t => `<span class="filter-chip" style="font-size:11px;padding:3px 10px">${escapeHtml(t)}</span>`).join('')}</div>`;
                extraInfo += `</div>`;
            }

            // 适用任务
            if (skill.applicable_tasks && skill.applicable_tasks.length > 0) {
                extraInfo += `<div style="margin-top:12px;padding:10px;background:var(--bg-secondary);border-radius:8px">`;
                extraInfo += `<div style="font-weight:600;margin-bottom:6px;font-size:13px">📋 适用任务</div>`;
                extraInfo += `<div style="font-size:12px">${skill.applicable_tasks.map(t => `<span style="display:inline-block;padding:2px 8px;margin:2px;background:var(--bg-primary);border-radius:4px;border:1px solid var(--border)">${escapeHtml(t)}</span>`).join('')}</div>`;
                extraInfo += `</div>`;
            }

            // 元数据
            if (skill.metadata && Object.keys(skill.metadata).length > 0) {
                extraInfo += `<div style="margin-top:12px;padding:10px;background:var(--bg-secondary);border-radius:8px">`;
                extraInfo += `<div style="font-weight:600;margin-bottom:6px;font-size:13px">📦 元数据</div>`;
                extraInfo += `<div style="font-size:12px;font-family:monospace;color:var(--text-secondary)">${escapeHtml(JSON.stringify(skill.metadata, null, 2))}</div>`;
                extraInfo += `</div>`;
            }

            // 技能内容
            if (skill.content) {
                extraInfo += `<div style="margin-top:16px;border-top:1px solid var(--border);padding-top:12px">`;
                extraInfo += `<div style="font-weight:600;margin-bottom:8px;font-size:13px">📄 技能内容</div>`;
                extraInfo += renderMarkdown(skill.content);
                extraInfo += `</div>`;
            }

            if (content) content.innerHTML = extraInfo;

            // 删除按钮：仅 custom/imported 来源的技能可删除
            if (deleteBtn) {
                deleteBtn.style.display = (skill.source === 'builtin') ? 'none' : '';
            }

            if (modal) modal.classList.remove('hidden');
        } catch (e) {
            console.error('[Cap] 获取技能详情失败:', e);
        }
    };

    function renderMarkdown(text) {
        if (!text) return '';
        try {
            return marked.parse(text);
        } catch (e) {
            console.warn('[Capabilities] marked.parse 失败:', e.message);
            return text.replace(/\n/g, '<br>');
        }
    }

    // ===== 编辑技能 =====
    window.editSkill = async function(id) {
        try {
            const skill = await API.get(`/api/skills/${id}`);
            if (skill.source !== 'custom' && skill.source !== 'imported') {
                showToast('仅 custom/imported 类型的技能可以编辑', 'error');
                return;
            }
            // 关闭详情弹窗
            document.getElementById('skill-detail-modal')?.classList.add('hidden');
            // 填充表单
            resetSkillForm();
            document.getElementById('skill-gen-panel')?.classList.add('hidden');  // 编辑模式不提供 AI 生成
            loadToolsForSkillForm();
            document.getElementById('skill-form-name').value = skill.name;
            document.getElementById('skill-form-name').disabled = true; // 名称不可修改
            document.getElementById('skill-form-title').value = skill.title || '';
            document.getElementById('skill-form-desc').value = skill.description || '';
            setSkillChips('tags', skill.tags);
            setTriggerCheckboxes(skill.trigger_types);
            setSkillChips('tasks', skill.applicable_tasks);
            setSkillChips('tools', skill.required_tools);
            document.getElementById('skill-form-metadata').value = skill.metadata && Object.keys(skill.metadata).length > 0 ? JSON.stringify(skill.metadata, null, 2) : '';
            document.getElementById('skill-form-content').value = skill.content || '';
            // 修改标题和按钮
            document.querySelector('#skill-create-modal h2').textContent = `编辑技能: ${skill.name}`;
            document.getElementById('btn-save-skill').textContent = '保存';
            document.getElementById('btn-save-skill').dataset.editId = id;
            document.getElementById('skill-create-modal')?.classList.remove('hidden');
        } catch (e) {
            console.error('[Cap] 获取技能详情失败:', e);
            showToast('获取技能信息失败', 'error');
        }
    };

    // ===== 系统工具列表弹窗 =====
    window.showSystemTools = async function() {
        try {
            const resp = await API.get('/api/tools');
            // 后端返回 {current_platform, tools, supported, unsupported}（修复 bug 2.2）
            const tools = Array.isArray(resp) ? resp : (resp.tools || []);
            const modal = document.getElementById('system-tools-modal');
            const list = document.getElementById('system-tools-list');
            if (!modal || !list) return;
            if (!tools || tools.length === 0) {
                list.innerHTML = '<div class="empty-state">暂无可用的系统工具</div>';
                modal.classList.remove('hidden');
                return;
            }
            list.innerHTML = tools.map(t => `
                <div style="padding:8px;border-bottom:1px solid var(--border);cursor:pointer" data-action="copy-tool-name" data-name="${escapeAttr(t.name)}">
                    <code style="font-weight:600">${escapeHtml(t.name)}</code>
                    <div style="font-size:11px;color:var(--text-secondary);margin-top:2px">${escapeHtml(t.description || '').slice(0, 60)}</div>
                </div>
            `).join('');
            modal.classList.remove('hidden');
        } catch (e) {
            console.error('[Cap] 获取工具列表失败:', e);
        }
    };

    window.copyToolName = function(name) {
        navigator.clipboard.writeText(name).then(() => {
            showToast(`已复制: ${name}`, 'success');
        });
    };

    window.closeSystemToolssModal = function() {
        document.getElementById('system-tools-modal')?.classList.add('hidden');
    };

    // ===== 创建技能 =====

    // AI 生成技能草稿：入口位于新建技能页面顶部，生成后自动填充表单
    async function generateSkill() {
        const descEl = document.getElementById('skill-gen-desc');
        const btn = document.getElementById('btn-generate-skill');
        const description = (descEl?.value || '').trim();
        if (!description) {
            showToast('请先输入技能描述', 'error');
            descEl?.focus();
            return;
        }
        if (btn) { btn.disabled = true; btn.textContent = '生成中...'; }
        try {
            const res = await API.post('/api/skills/generate', { description });
            if (res && res.name) {
                const setVal = (id, val) => { const el = document.getElementById(id); if (el) el.value = val ?? ''; };
                setVal('skill-form-name', res.name);
                setVal('skill-form-title', res.title || '');
                setVal('skill-form-desc', res.description || '');
                setSkillChips('tags', res.tags);
                setSkillChips('tasks', res.applicable_tasks);
                setSkillChips('tools', res.required_tools);
                setTriggerCheckboxes(res.trigger_types);
                setVal('skill-form-content', res.content || '');
                if (res.metadata && Object.keys(res.metadata).length > 0) {
                    setVal('skill-form-metadata', JSON.stringify(res.metadata, null, 2));
                }
                showToast('生成成功，请检查并完善后保存');
            } else {
                showToast((res && res.error) || '生成失败', 'error');
            }
        } catch (e) {
            showToast('生成失败: ' + e.message, 'error');
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = '生成'; }
        }
    }

    function resetSkillForm() {
        // 清空表单
        ['skill-form-name','skill-form-title','skill-form-desc','skill-form-content','skill-gen-desc'].forEach(id => {
            const el = document.getElementById(id);
            if (el) {
                el.value = '';
                el.disabled = false;
            }
        });
        const metaEl = document.getElementById('skill-form-metadata');
        if (metaEl) metaEl.value = '';
        ['tags', 'tasks', 'tools'].forEach(key => setSkillChips(key, []));
        ['skill-form-tags-input', 'skill-form-tasks-input'].forEach(id => {
            const el = document.getElementById(id);
            if (el) el.value = '';
        });
        const toolSelect = document.getElementById('skill-form-tools-select');
        if (toolSelect) toolSelect.value = '';
        setTriggerCheckboxes(['user_command']);
        // 重置编辑状态
        document.querySelector('#skill-create-modal h2').textContent = '新建技能';
        document.getElementById('btn-save-skill').textContent = '创建';
        delete document.getElementById('btn-save-skill').dataset.editId;
    }

    function openCreateModal() {
        resetSkillForm();
        document.getElementById('skill-gen-panel')?.classList.remove('hidden');
        loadToolsForSkillForm();
        document.getElementById('skill-create-modal')?.classList.remove('hidden');
    }

    async function saveNewSkill() {
        const editId = document.getElementById('btn-save-skill')?.dataset.editId;
        const nameEl = document.getElementById('skill-form-name');
        const name = nameEl?.value.trim();
        if (!name) {
            showToast('请输入技能名称 (英文ID)', 'error');
            nameEl?.focus();
            return;
        }
        if (!editId && !/^[a-z][a-z0-9-]*$/.test(name)) {
            showToast('名称只能包含小写字母、数字和连字符，且以字母开头（kebab-case）', 'error');
            nameEl?.focus();
            return;
        }

        const tags = [...skillFormLists.tags];
        const tasks = [...skillFormLists.tasks];

        const body = {
            name,
            title: document.getElementById('skill-form-title')?.value.trim() || '',
            description: document.getElementById('skill-form-desc')?.value.trim() || '',
            tags,
            trigger_types: getCheckedTriggers(),
            applicable_tasks: tasks,
            // 读取表单中的依赖工具 chip，避免编辑时用 [] 覆盖原依赖（修复 bug 2.5）
            required_tools: [...skillFormLists.tools],
            content: document.getElementById('skill-form-content')?.value || '',
        };
        // 解析 metadata JSON
        const metaStr = document.getElementById('skill-form-metadata')?.value.trim();
        if (metaStr) {
            try {
                body.metadata = JSON.parse(metaStr);
            } catch (e) {
                showToast('元数据 JSON 格式错误', 'error');
                return;
            }
        }
        try {
            let res;
            if (editId) {
                // 编辑模式：更新技能
                res = await API.put(`/api/skills/${editId}`, body);
                if (res.error) {
                    showToast(res.error, 'error');
                    return;
                }
                document.getElementById('skill-create-modal')?.classList.add('hidden');
                showToast(`技能 "${name}" 更新成功`);
                // 重置表单状态
                document.getElementById('skill-form-name').disabled = false;
                document.querySelector('#skill-create-modal h2').textContent = '新建技能';
                document.getElementById('btn-save-skill').textContent = '创建';
                delete document.getElementById('btn-save-skill').dataset.editId;
            } else {
                // 创建模式
                res = await API.post('/api/skills', body);
                if (res.error) {
                    showToast(res.error, 'error');
                    return;
                }
                document.getElementById('skill-create-modal')?.classList.add('hidden');
                showToast(`技能 "${name}" 创建成功`);
            }
            await loadSkills();  // 自动刷新列表
        } catch (e) {
            showToast((editId ? '更新' : '创建') + '失败: ' + e.message, 'error');
        }
    }

    // ===== 导入技能 =====
    let importFileContent = null;

    function openImportModal() {
        importFileContent = null;
        const info = document.getElementById('import-file-info');
        if (info) info.textContent = '';
        const btn = document.getElementById('btn-do-import');
        if (btn) btn.disabled = true;
        const input = document.getElementById('skill-import-file');
        if (input) input.value = '';
        document.getElementById('skill-import-modal')?.classList.remove('hidden');
    }

    async function handleImportFile(file) {
        if (!file || !file.name.endsWith('.md')) {
            showToast('请选择 .md 文件', 'error');
            return;
        }
        importFileContent = await file.text();
        const info = document.getElementById('import-file-info');
        if (info) info.textContent = `已选择: ${file.name} (${(file.size / 1024).toFixed(1)} KB)`;
        const btn = document.getElementById('btn-do-import');
        if (btn) btn.disabled = false;
    }

    async function doImport() {
        if (!importFileContent) return;

        const input = document.getElementById('skill-import-file');
        const file = input?.files?.[0];
        const token = localStorage.getItem('crescent-auth-token') || '';
        const authHeaders = token ? { 'Authorization': `Bearer ${token}` } : {};
        if (!file) {
            // 从缓存的 content 构建 FormData
            const blob = new Blob([importFileContent], { type: 'text/markdown' });
            const formData = new FormData();
            formData.append('file', blob, 'SKILL.md');

            try {
                const res = await fetch('/api/skills/import', { method: 'POST', headers: authHeaders, body: formData });
                const data = await res.json();
                if (!res.ok || data.error) {
                    showToast(data.detail || data.error || `导入失败: ${res.status}`, 'error');
                    return;
                }
                document.getElementById('skill-import-modal')?.classList.add('hidden');
                showToast(`技能 "${data.name}" 导入成功`);
                await loadSkills();
            } catch (e) {
                showToast('导入失败: ' + e.message, 'error');
            }
            return;
        }

        const formData = new FormData();
        formData.append('file', file);

        try {
            const res = await fetch('/api/skills/import', { method: 'POST', headers: authHeaders, body: formData });
            const data = await res.json();
            if (!res.ok || data.error) {
                showToast(data.detail || data.error || `导入失败: ${res.status}`, 'error');
                return;
            }
            document.getElementById('skill-import-modal')?.classList.add('hidden');
            showToast(`技能 "${data.name}" 导入成功`);
            await loadSkills();
        } catch (e) {
            showToast('导入失败: ' + e.message, 'error');
        }
    }

    // ===== 删除技能（用户自己的技能 custom/imported 允许删除） =====
    window.deleteSkill = async function(name) {
        const target = name || currentViewingSkill;
        if (!target) return;
        if (!(await showConfirmModal(`确定删除技能 "${target}" 吗？此操作不可撤销。`))) return;

        try {
            const res = await API.delete(`/api/skills/${target}`);
            if (res && res.error) {
                showToast(res.error, 'error');
                return;
            }
            if (currentViewingSkill === target) {
                currentViewingSkill = null;
                document.getElementById('skill-detail-modal')?.classList.add('hidden');
            }
            showToast(`技能 "${target}" 已删除`);
            await loadSkills();
        } catch (e) {
            showToast('删除失败: ' + e.message, 'error');
        }
    };

    // ===== Toast 通知 =====
    function showToast(message, type = 'success') {
        let container = document.getElementById('toast-container');
        if (!container) {
            container = document.createElement('div');
            container.id = 'toast-container';
            container.style.cssText = 'position:fixed;top:20px;right:20px;z-index:9999;display:flex;flex-direction:column;gap:8px';
            document.body.appendChild(container);
        }
        const toast = document.createElement('div');
        toast.style.cssText = `padding:10px 16px;border-radius:8px;font-size:13px;color:#fff;background:${type === 'error' ? 'var(--danger, #dc2626)' : 'var(--success, #16a34a)'};box-shadow:0 4px 12px rgba(0,0,0,0.15);animation:fadeIn 0.3s;max-width:360px`;
        toast.textContent = message;
        container.appendChild(toast);
        setTimeout(() => {
            toast.style.opacity = '0';
            toast.style.transition = 'opacity 0.3s';
            setTimeout(() => toast.remove(), 300);
        }, 3000);
    }

    // ===== 工具测试 =====
    let cachedTools = [];
    let currentTestTool = null;

    window.testTool = async function(name) {
        currentTestTool = name;
        const tool = cachedTools.find(t => t.name === name);
        const modal = document.getElementById('tool-test-modal');
        const title = document.getElementById('tool-test-title');
        const form = document.getElementById('tool-test-form');
        const result = document.getElementById('tool-test-result');

        if (title) title.textContent = `测试: ${name}`;
        if (result) result.innerHTML = '';

        // 平台兼容性检查
        if (tool && tool.platform_compatible === false) {
            if (form) form.innerHTML = `<p style="color:var(--danger,#dc2626);font-size:13px">${svgIcon('icon-warning', 14)} 该工具不支持当前平台 (${escapeHtml(PLATFORM_LABELS[tool.supported_platforms?.[0]] || tool.supported_platforms?.[0] || 'unknown')})，无法测试</p>`;
            if (modal) modal.classList.remove('hidden');
            return;
        }

        if (form) {
            if (tool && tool.param_schema && tool.param_schema.properties && Object.keys(tool.param_schema.properties).length > 0) {
                form.innerHTML = '<div style="font-size:12px;font-weight:600;color:var(--text-secondary);margin-bottom:8px">参数配置</div>' + renderParamForm(tool.param_schema);
            } else {
                form.innerHTML = '<p style="color:var(--text-muted);font-size:13px;text-align:center;padding:8px 0">该工具无需参数，直接点击「执行测试」即可</p>';
            }
        }
        if (modal) modal.classList.remove('hidden');
    };

    function renderParamForm(schema) {
        const props = schema.properties || {};
        const required = schema.required || [];
        let html = '';

        for (const [name, info] of Object.entries(props)) {
            const isRequired = required.includes(name);
            const desc = info.description || '';
            const defVal = info.default !== undefined ? info.default : '';
            const label = `${name}${isRequired ? ' *' : ''}`;

            html += '<div class="form-group" style="margin-bottom:12px">';
            html += `<label style="display:block;font-size:12px;color:var(--text-secondary);margin-bottom:4px">${escapeHtml(label)}</label>`;

            if (info.enum && Array.isArray(info.enum)) {
                html += `<select id="param-${escapeAttr(name)}" class="form-select" style="width:100%;padding:6px 10px;border-radius:6px;border:1px solid var(--border);background:var(--bg-secondary);color:var(--text)">`;
                info.enum.forEach(v => {
                    const sel = v === defVal ? ' selected' : '';
                    html += `<option value="${escapeHtml(String(v))}"${sel}>${escapeHtml(String(v))}</option>`;
                });
                html += '</select>';
            } else if (info.type === 'boolean') {
                html += `<label class="toggle" style="justify-content:flex-start;gap:8px">`;
                html += `<input type="checkbox" id="param-${escapeAttr(name)}" ${defVal ? 'checked' : ''}>`;
                html += `<span class="toggle-slider"></span>`;
                html += `<span style="font-size:12px;color:var(--text-secondary)">${escapeHtml(desc)}</span>`;
                html += '</label>';
            } else if (info.type === 'integer' || info.type === 'number') {
                html += `<input type="number" id="param-${escapeAttr(name)}" class="form-input" style="width:100%;padding:6px 10px;border-radius:6px;border:1px solid var(--border);background:var(--bg-secondary);color:var(--text)" value="${escapeAttr(defVal)}" placeholder="${escapeHtml(desc)}" step="${info.type === 'integer' ? '1' : 'any'}">`;
            } else {
                html += `<input type="text" id="param-${escapeAttr(name)}" class="form-input" style="width:100%;padding:6px 10px;border-radius:6px;border:1px solid var(--border);background:var(--bg-secondary);color:var(--text)" value="${escapeHtml(String(defVal))}" placeholder="${escapeHtml(desc)}">`;
            }
            html += '</div>';
        }
        return html;
    }

    window.executeToolTest = async function() {
        if (!currentTestTool) return;
        const btn = document.getElementById('btn-execute-test');
        const resultEl = document.getElementById('tool-test-result');

        // 收集参数
        const schema = (cachedTools.find(t => t.name === currentTestTool) || {}).param_schema || {};
        const props = schema.properties || {};
        const params = {};

        for (const name of Object.keys(props)) {
            const el = document.getElementById(`param-${name}`);
            if (!el) continue;
            const info = props[name];
            if (info.type === 'boolean') {
                params[name] = el.checked;
            } else if (info.type === 'integer') {
                const v = parseInt(el.value, 10);
                if (!isNaN(v)) params[name] = v;
            } else if (info.type === 'number') {
                const v = parseFloat(el.value);
                if (!isNaN(v)) params[name] = v;
            } else if (el.tagName === 'SELECT') {
                params[name] = el.value;
            } else {
                if (el.value) params[name] = el.value;
            }
        }

        // Loading 状态
        if (btn) {
            btn.disabled = true;
            btn.textContent = '⏳ 执行中...';
        }
        if (resultEl) resultEl.innerHTML = '<div style="padding:16px;text-align:center;color:var(--text-secondary)">⏳ 正在执行...</div>';

        try {
            const res = await API.post(`/api/tools/${currentTestTool}/test`, params);
            if (resultEl) {
                if (res.success) {
                    resultEl.innerHTML = `
                        <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px">
                            <span style="background:var(--success,#16a34a);color:#fff;padding:2px 8px;border-radius:4px;font-size:11px">✓ 成功</span>
                            <span style="font-size:11px;color:var(--text-secondary)">${res.execution_time_ms || 0}ms</span>
                        </div>
                        <pre style="background:var(--bg-secondary);padding:12px;border-radius:6px;font-size:12px;overflow-x:auto;max-height:300px;overflow-y:auto;white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-all;margin:0">${escapeHtml(res.result || '')}</pre>
                    `;
                } else {
                    resultEl.innerHTML = `
                        <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px">
                            <span style="background:var(--danger,#dc2626);color:#fff;padding:2px 8px;border-radius:4px;font-size:11px">✗ 失败</span>
                        </div>
                        <pre style="background:var(--bg-secondary);padding:12px;border-radius:6px;font-size:12px;color:var(--danger,#dc2626);max-height:300px;overflow-y:auto;white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-all;margin:0">${escapeHtml(res.error || 'Unknown error')}</pre>
                    `;
                }
            }
        } catch (e) {
            if (resultEl) {
                resultEl.innerHTML = `
                    <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px">
                        <span style="background:var(--danger,#dc2626);color:#fff;padding:2px 8px;border-radius:4px;font-size:11px">✗ 网络错误</span>
                    </div>
                    <pre style="background:var(--bg-secondary);padding:12px;border-radius:6px;font-size:12px;color:var(--danger,#dc2626);max-height:300px;overflow-y:auto;white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-all;margin:0">${escapeHtml(e.message)}</pre>
                `;
            }
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.textContent = '▶ 执行测试';
            }
        }
    };

    // ===== 开关 =====
    window.toggleSkill = async function(id, enabled) {
        try {
            await API.put(`/api/skills/${id}/toggle`, { enabled });
            showToast(`技能 ${id} 已${enabled ? '启用' : '禁用'}`);
        } catch (e) {
            showToast(`切换失败: ${e.message}`, 'error');
            // 恢复 switch 状态
            const checkbox = document.querySelector(`[data-id="${cssEscape(id)}"] input[type="checkbox"]`);
            if (checkbox) checkbox.checked = !enabled;
        }
    };

    window.toggleTool = async function(name, enabled) {
        try {
            await API.put(`/api/tools/${name}/toggle`, { enabled });
            showToast(`工具 ${name} 已${enabled ? '启用' : '禁用'}`);
        } catch (e) {
            showToast(`切换失败: ${e.message}`, 'error');
            // 恢复 switch 状态
            const checkbox = document.querySelector(`[data-id="${cssEscape(name)}"] input[type="checkbox"]`);
            if (checkbox) checkbox.checked = !enabled;
        }
    };

    // ===== MCP 服务管理 =====
    async function loadMcpStatus() {
        try {
            const data = await API.get('/api/mcp/status');
            renderMcpStatus(data);
        } catch (e) {
            console.log('[Cap] 加载 MCP 状态失败:', e.message);
            renderMcpStatus({ enabled: false, initialized: false, servers: [] });
            return false;
        }
    }

    function renderMcpStatus(data) {
        const badge = document.getElementById('mcp-status-badge');
        const stats = document.getElementById('mcp-stats');
        const grid = document.getElementById('mcp-servers-grid');

        if (badge) {
            badge.classList.remove('status-chip-success', 'status-chip-warning', 'status-chip-danger');
            if (data.enabled && data.initialized) {
                badge.textContent = '已启动';
                badge.classList.add('status-chip-success');
            } else if (data.enabled) {
                badge.textContent = '未启动';
                badge.classList.add('status-chip-warning');
            } else {
                badge.textContent = '未启用';
            }
        }
        if (stats) {
            stats.textContent = `${data.server_count || 0} 个服务器 · ${data.total_tools || 0} 个工具`;
        }
        const globalToggle = document.getElementById('mcp-global-enabled');
        if (globalToggle) globalToggle.checked = !!data.enabled;

        if (!grid) return;
        const servers = data.servers || [];
        if (servers.length === 0) {
            grid.innerHTML = '<div class="empty-page"><div class="icon-svg"><svg viewBox="0 0 24 24"><use href="/static/icons/biz-icons.svg?v=1#icon-puzzle"/></svg></div><p>暂无 MCP 服务器，点击“添加服务器”配置</p></div>';
            return;
        }
        grid.innerHTML = servers.map(s => {
            const enabled = s.enabled !== false;
            const connBadge = !enabled
                ? '<span style="font-size:10px;padding:2px 8px;border-radius:4px;background:var(--bg-secondary);color:var(--text-secondary);border:1px solid var(--border)">已停用</span>'
                : (s.connected
                    ? '<span style="font-size:10px;padding:2px 8px;border-radius:4px;background:color-mix(in srgb, var(--success) 12%, transparent);color:var(--success);border:1px solid color-mix(in srgb, var(--success) 30%, transparent)">已连接</span>'
                    : '<span style="font-size:10px;padding:2px 8px;border-radius:4px;background:var(--bg-secondary);color:var(--text-secondary);border:1px solid var(--border)">未连接</span>');
            const enableToggle = `<label class="toggle" title="${enabled ? '已启用，点击停用' : '已停用，点击启用'}" style="flex-shrink:0">
                    <input type="checkbox" ${enabled ? 'checked' : ''} data-action="mcp-toggle" data-name="${escapeAttr(s.name)}">
                    <span class="toggle-slider"></span>
                </label>`;
            const transportBadge = `<span class="filter-chip" style="font-size:10px;padding:2px 8px">${s.transport}</span>`;
            const tools = s.tools || [];
            const visibleTools = tools.slice(0, 4);
            const hasMoreTools = tools.length > 4;
            const toolList = visibleTools.length > 0
                ? visibleTools.map(t => `<span class="filter-chip" style="font-size:10px;padding:2px 8px" title="${escapeHtml(t.description || '')}">${escapeHtml(t.name)}</span>`).join('')
                : '<span style="font-size:12px;color:var(--text-secondary)">无工具</span>';
            return `
                <div class="card" data-mcp="${escapeHtml(s.name)}" style="display:flex;flex-direction:column;${enabled ? '' : 'opacity:0.55'}">
                    <div class="card-header">
                        <span class="card-title">${escapeHtml(s.name)}</span>
                        <span style="display:flex;align-items:center;gap:8px;margin-left:auto">
                            ${connBadge}
                            ${enableToggle}
                        </span>
                    </div>
                    <div class="card-body" style="flex:1">
                        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">
                            ${transportBadge}
                            <span class="filter-chip" style="font-size:10px;padding:2px 8px">超时 ${s.timeout || 30}s</span>
                        </div>
                        ${s.url ? `<div style="font-size:11px;color:var(--text-secondary);margin-bottom:4px;word-break:break-all;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">URL: ${escapeHtml(s.url)}</div>` : ''}
                        ${s.command ? `<div style="font-size:11px;color:var(--text-secondary);margin-bottom:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">CMD: ${escapeHtml(s.command)} ${escapeHtml((s.args || []).join(' '))}</div>` : ''}
                        <div style="margin-top:8px"><span style="font-size:11px;color:var(--text-secondary)">工具 (${tools.length}):</span></div>
                        <div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:4px">${toolList}${hasMoreTools ? `<span class="filter-chip" style="font-size:10px;padding:2px 8px;color:var(--text-secondary)">+${tools.length - 4}</span>` : ''}</div>
                    </div>
                    <div class="card-footer" style="margin-top:auto;display:flex;gap:6px;flex-wrap:wrap">
                        <button class="btn btn-secondary btn-sm" data-action="mcp-test" data-name="${escapeAttr(s.name)}">测试</button>
                        <button class="btn btn-secondary btn-sm" data-action="mcp-reconnect" data-name="${escapeAttr(s.name)}">重连</button>
                        <button class="btn btn-secondary btn-sm" data-action="mcp-edit" data-name="${escapeAttr(s.name)}">编辑</button>
                        <button class="btn btn-danger btn-sm" style="margin-left:auto" data-action="mcp-remove" data-name="${escapeAttr(s.name)}">删除</button>
                    </div>
                </div>
            `;
        }).join('');
    }

    // 正在编辑的服务器名称；null 表示新增
    let _mcpEditingName = null;

    function resetMcpForm() {
        ['mcp-form-name', 'mcp-form-url', 'mcp-form-headers', 'mcp-form-command', 'mcp-form-args', 'mcp-form-env'].forEach(id => {
            const el = document.getElementById(id);
            if (el) el.value = '';
        });
        const transport = document.getElementById('mcp-form-transport');
        if (transport) transport.value = 'streamable-http';
        const timeout = document.getElementById('mcp-form-timeout');
        if (timeout) timeout.value = '30';
        const enabledCb = document.getElementById('mcp-form-enabled');
        if (enabledCb) enabledCb.checked = true;
        // JSON 导入面板同步清空
        const importTa = document.getElementById('mcp-import-json');
        if (importTa) importTa.value = '';
        _mcpImportCandidates = [];
        showMcpImportHint('', true);
        toggleMcpTransportFields();
        hideMcpTestResult();
    }

    function openMcpAddModal() {
        _mcpEditingName = null;
        resetMcpForm();
        const title = document.getElementById('mcp-modal-title');
        if (title) title.textContent = '添加 MCP 服务器';
        const saveBtn = document.getElementById('btn-save-mcp');
        if (saveBtn) saveBtn.textContent = '添加';
        document.getElementById('mcp-add-modal')?.classList.remove('hidden');
    }

    // ===== MCP JSON 快速导入：解析常见 mcpServers 配置格式并填充表单 =====
    // 解析出多个 server 时暂存于此，供提示区 chips 切换填充
    let _mcpImportCandidates = [];

    function showMcpImportHint(html, ok) {
        const box = document.getElementById('mcp-import-hint');
        if (!box) return;
        if (!html) { box.innerHTML = ''; return; }
        box.style.color = ok ? 'var(--success)' : 'var(--danger, #dc2626)';
        box.innerHTML = html;
    }

    // 判断对象是否形如单个服务器配置（而非 名称→配置 的映射）
    function _looksLikeMcpCfg(o) {
        return !!o && typeof o === 'object' && !Array.isArray(o)
            && ['command', 'url', 'transport', 'type', 'args', 'headers', 'env'].some(k => k in o);
    }

    // 把粘贴的 JSON 归一化为 [{name, cfg}]；返回 {servers} 或 {error}。兼容：
    // 1) {"mcpServers": {name: cfg, ...}} — Claude Desktop / Cursor / ZCode 风格
    // 2) {"servers": {name: cfg, ...}}    — 本项目 config["mcp"]["servers"] 风格
    // 3) 单个配置对象（含 url/command/transport/type 等），名称取其 name 字段
    // 4) {name: cfg, ...} — 直接的 名称→配置 映射
    function parseMcpJsonConfig(raw) {
        let text = (raw || '').trim();
        if (!text) return { error: '请先粘贴 JSON 配置' };
        // 容错：剥离 markdown 代码围栏
        text = text.replace(/^```(?:json)?\s*/i, '').replace(/```\s*$/, '').trim();
        let obj;
        try {
            obj = JSON.parse(text);
        } catch (e) {
            return { error: 'JSON 解析失败: ' + e.message };
        }
        if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
            return { error: 'JSON 顶层需为对象' };
        }
        const isPlainObj = v => !!v && typeof v === 'object' && !Array.isArray(v);
        for (const wrapKey of ['mcpServers', 'servers']) {
            const inner = obj[wrapKey];
            if (isPlainObj(inner) && Object.keys(inner).length
                && Object.values(inner).every(isPlainObj)) {
                return { servers: Object.entries(inner).map(([name, cfg]) => ({ name, cfg })) };
            }
        }
        if (_looksLikeMcpCfg(obj)) {
            const { name, ...cfg } = obj;
            return { servers: [{ name: typeof name === 'string' ? name : '', cfg }] };
        }
        const entries = Object.entries(obj);
        if (entries.length && entries.every(([, v]) => isPlainObj(v))) {
            return { servers: entries.map(([name, cfg]) => ({ name, cfg })) };
        }
        return { error: '未识别的配置格式：需包含 mcpServers/servers 字段，或为单个服务器配置对象' };
    }

    // 归一化单个服务器配置：兼容 type/transport 别名，推断传输方式
    function normalizeMcpImportedCfg(cfg) {
        const rawType = String(cfg.type || cfg.transport || '').toLowerCase().replace(/[\s_]/g, '-');
        let transport = '';
        if (rawType === 'stdio' || rawType === 'local') {
            transport = 'stdio';
        } else if (['streamable-http', 'http', 'sse', 'streamablehttp', 'remote'].includes(rawType)) {
            transport = 'streamable-http';
        } else if (!rawType) {
            transport = cfg.command ? 'stdio' : (cfg.url ? 'streamable-http' : '');
        }
        const norm = { transport };
        if (cfg.url) norm.url = String(cfg.url);
        if (cfg.headers && typeof cfg.headers === 'object' && !Array.isArray(cfg.headers)) {
            norm.headers = cfg.headers;
        }
        if (cfg.command) norm.command = String(cfg.command);
        if (Array.isArray(cfg.args)) {
            norm.args = cfg.args.map(String);
        } else if (typeof cfg.args === 'string' && cfg.args.trim()) {
            norm.args = cfg.args.trim().split(/[\s,]+/).filter(Boolean);
        }
        if (cfg.env && typeof cfg.env === 'object' && !Array.isArray(cfg.env)) {
            norm.env = cfg.env;
        }
        const timeout = Number(cfg.timeout);
        if (Number.isFinite(timeout) && timeout > 0) norm.timeout = Math.round(timeout);
        return norm;
    }

    // 把一条归一化配置回填到表单（不覆盖时保留字段原值，如手动改过的名称）
    function fillMcpFormFromConfig(entry) {
        const norm = normalizeMcpImportedCfg(entry.cfg || entry);
        const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v ?? ''; };
        if (entry.name) setVal('mcp-form-name', entry.name);
        if (norm.transport) {
            const sel = document.getElementById('mcp-form-transport');
            if (sel && [...sel.options].some(o => o.value === norm.transport)) sel.value = norm.transport;
        }
        setVal('mcp-form-timeout', norm.timeout ?? 30);
        setVal('mcp-form-url', norm.url || '');
        setVal('mcp-form-headers', norm.headers && Object.keys(norm.headers).length ? JSON.stringify(norm.headers, null, 2) : '');
        setVal('mcp-form-command', norm.command || '');
        if (norm.args && norm.args.length) {
            // 含逗号的参数用 JSON 数组串展示，collectMcpForm 会优先按 JSON 解析
            setVal('mcp-form-args', norm.args.some(a => a.includes(',')) ? JSON.stringify(norm.args) : norm.args.join(', '));
        } else {
            setVal('mcp-form-args', '');
        }
        setVal('mcp-form-env', norm.env && Object.keys(norm.env).length ? JSON.stringify(norm.env, null, 2) : '');
        const enabledCb = document.getElementById('mcp-form-enabled');
        if (enabledCb && entry.cfg && 'enabled' in entry.cfg) enabledCb.checked = !!entry.cfg.enabled;
        toggleMcpTransportFields();
    }

    window.parseMcpJsonImport = function() {
        const ta = document.getElementById('mcp-import-json');
        const result = parseMcpJsonConfig(ta?.value);
        if (result.error) {
            _mcpImportCandidates = [];
            showMcpImportHint(`✕ ${escapeHtml(result.error)}`, false);
            return;
        }
        if (!result.servers.length) {
            _mcpImportCandidates = [];
            showMcpImportHint('✕ JSON 中未找到服务器配置', false);
            return;
        }
        _mcpImportCandidates = result.servers;
        fillMcpFormFromConfig(result.servers[0]);
        if (result.servers.length === 1) {
            const s = result.servers[0];
            showMcpImportHint(`✓ 已填充服务器 "${escapeHtml(s.name || '(未命名)')}"`, true);
        } else {
            const chips = result.servers.map((s, i) =>
                `<button type="button" class="filter-chip" style="font-size:11px;padding:2px 8px" data-action="mcp-import-candidate" data-index="${i}">${escapeHtml(s.name || '(未命名)')}</button>`
            ).join(' ');
            showMcpImportHint(`✓ 检测到 ${result.servers.length} 个服务器，已填充第 1 个，点击切换：${chips}`, true);
        }
    };

    window.fillMcpImportCandidate = function(i) {
        const entry = _mcpImportCandidates[i];
        if (!entry) return;
        fillMcpFormFromConfig(entry);
        showMcpImportHint(`✓ 已填充服务器 "${escapeHtml(entry.name || '(未命名)')}"`, true);
    };

    window.editMcpServer = async function(name) {
        try {
            const cfg = await API.get(`/api/mcp/servers/${encodeURIComponent(name)}`);
            _mcpEditingName = name;
            resetMcpForm();

            const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v ?? ''; };
            setVal('mcp-form-name', cfg.name || name);
            setVal('mcp-form-transport', cfg.transport || 'streamable-http');
            setVal('mcp-form-timeout', cfg.timeout ?? 30);
            setVal('mcp-form-url', cfg.url || '');
            if (cfg.headers && Object.keys(cfg.headers).length) {
                setVal('mcp-form-headers', JSON.stringify(cfg.headers, null, 2));
            }
            setVal('mcp-form-command', cfg.command || '');
            if (cfg.args && cfg.args.length) setVal('mcp-form-args', cfg.args.join(', '));
            if (cfg.env && Object.keys(cfg.env).length) setVal('mcp-form-env', JSON.stringify(cfg.env, null, 2));
            const enabledCb = document.getElementById('mcp-form-enabled');
            if (enabledCb) enabledCb.checked = cfg.enabled !== false;
            toggleMcpTransportFields();  // 传输方式切换后需重新显示对应字段

            const title = document.getElementById('mcp-modal-title');
            if (title) title.textContent = '编辑 MCP 服务器';
            const saveBtn = document.getElementById('btn-save-mcp');
            if (saveBtn) saveBtn.textContent = '保存';
            document.getElementById('mcp-add-modal')?.classList.remove('hidden');
        } catch (e) {
            showToast('加载配置失败: ' + e.message, 'error');
        }
    };

    window.toggleMcpTransportFields = function() {
        const transport = document.getElementById('mcp-form-transport')?.value;
        const httpFields = document.getElementById('mcp-http-fields');
        const stdioFields = document.getElementById('mcp-stdio-fields');
        if (httpFields) httpFields.style.display = transport === 'streamable-http' ? '' : 'none';
        if (stdioFields) stdioFields.style.display = transport === 'stdio' ? '' : 'none';
    };

    // 从表单收集服务器配置；返回 {body} 或 {error}
    function collectMcpForm() {
        const nameEl = document.getElementById('mcp-form-name');
        const name = nameEl?.value.trim();
        if (!name) {
            nameEl?.focus();
            return { error: '请输入服务器名称' };
        }
        const transport = document.getElementById('mcp-form-transport')?.value || 'streamable-http';
        const timeout = parseInt(document.getElementById('mcp-form-timeout')?.value || '30', 10);
        const enabled = !!document.getElementById('mcp-form-enabled')?.checked;

        const body = { name, transport, timeout, enabled };

        if (transport === 'streamable-http') {
            const urlEl = document.getElementById('mcp-form-url');
            const url = urlEl?.value.trim();
            if (!url) {
                urlEl?.focus();
                return { error: '请输入 URL' };
            }
            body.url = url;
            const headersStr = document.getElementById('mcp-form-headers')?.value.trim();
            if (headersStr) {
                try {
                    body.headers = JSON.parse(headersStr);
                } catch (e) {
                    return { error: 'Headers JSON 格式错误' };
                }
            }
        } else {
            const commandEl = document.getElementById('mcp-form-command');
            const command = commandEl?.value.trim();
            if (!command) {
                commandEl?.focus();
                return { error: '请输入命令' };
            }
            body.command = command;
            const argsStr = document.getElementById('mcp-form-args')?.value.trim();
            if (argsStr) {
                if (argsStr.startsWith('[')) {
                    // JSON 导入填充的含逗号参数以数组串展示，此处优先按 JSON 解析
                    try {
                        const arr = JSON.parse(argsStr);
                        if (!Array.isArray(arr)) return { error: '参数 JSON 需为数组' };
                        body.args = arr.map(String);
                    } catch (e) {
                        return { error: '参数 JSON 数组格式错误' };
                    }
                } else {
                    body.args = argsStr.split(',').map(a => a.trim()).filter(Boolean);
                }
            }
        }
        const envStr = document.getElementById('mcp-form-env')?.value.trim();
        if (envStr) {
            try {
                const envObj = JSON.parse(envStr);
                if (!envObj || typeof envObj !== 'object' || Array.isArray(envObj)) {
                    return { error: '环境变量 env 需为 JSON 对象' };
                }
                body.env = envObj;
            } catch (e) {
                return { error: '环境变量 env JSON 格式错误' };
            }
        }
        return { body };
    }

    function showMcpTestResult(html, ok) {
        const box = document.getElementById('mcp-test-result');
        if (!box) return;
        box.classList.remove('hidden');
        box.style.background = ok
            ? 'color-mix(in srgb, var(--success) 10%, transparent)'
            : 'color-mix(in srgb, var(--danger, #dc2626) 10%, transparent)';
        box.style.color = ok ? 'var(--success)' : 'var(--danger, #dc2626)';
        box.style.border = `1px solid ${ok ? 'color-mix(in srgb, var(--success) 30%, transparent)' : 'color-mix(in srgb, var(--danger, #dc2626) 30%, transparent)'}`;
        box.innerHTML = html;
    }

    function hideMcpTestResult() {
        const box = document.getElementById('mcp-test-result');
        if (!box) return;
        box.classList.add('hidden');
        box.innerHTML = '';
    }

    function renderMcpProbeResult(res) {
        const tools = res.tools || [];
        if (res.ok) {
            const list = tools.length
                ? `<div style="margin-top:4px;display:flex;gap:4px;flex-wrap:wrap;color:var(--text-primary)">${tools.map(t => `<span class="filter-chip" style="font-size:10px;padding:2px 8px" title="${escapeHtml(t.description || '')}">${escapeHtml(t.name)}</span>`).join('')}</div>`
                : '';
            showMcpTestResult(`✓ 连接成功，发现 ${tools.length} 个工具${list}`, true);
        } else {
            showMcpTestResult(`✕ 连接失败：${escapeHtml(res.error || '未知错误')}`, false);
        }
    }

    window.testMcpConfig = async function() {
        const { body, error } = collectMcpForm();
        if (error) {
            showToast(error, 'error');
            return;
        }
        const btn = document.getElementById('btn-test-mcp');
        const oldText = btn?.textContent;
        if (btn) { btn.disabled = true; btn.textContent = '测试中…'; }
        showMcpTestResult('正在连接，请稍候…', true);
        try {
            const res = await API.post('/api/mcp/servers/test', body);
            renderMcpProbeResult(res);
        } catch (e) {
            showMcpTestResult(`✕ 连接失败：${escapeHtml(e.message)}`, false);
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = oldText || '测试连接'; }
        }
    };

    window.testMcpServer = async function(name) {
        showToast(`正在测试 "${name}"…`);
        try {
            const res = await API.post(`/api/mcp/servers/${encodeURIComponent(name)}/test`);
            if (res.ok) {
                showToast(`"${name}" 连接成功，发现 ${res.tool_count || 0} 个工具`);
            } else {
                showToast(`"${name}" 连接失败: ${res.error || '未知错误'}`, 'error');
            }
        } catch (e) {
            showToast(`测试失败: ${e.message}`, 'error');
        }
    };

    // 触发后端热应用（reload / reconnect），并统一提示 + 刷新状态
    async function mcpHotApply(url, okMsg) {
        try {
            const res = await API.post(url);
            if (res.applied === false) {
                showToast(`热应用失败: ${res.reason || '未知错误'}`, 'error');
            } else if (res.connected === false) {
                showToast('配置已保存，但连接未成功，请用「测试」排查', 'error');
            } else {
                showToast(`${okMsg}（${res.tool_count || 0} 个工具）`);
            }
        } catch (e) {
            showToast('热应用失败: ' + e.message, 'error');
        }
        await loadMcpStatus();
    }

    window.reconnectMcpServer = async function(name) {
        showToast(`正在重连 "${name}"…`);
        await mcpHotApply(`/api/mcp/servers/${encodeURIComponent(name)}/reconnect`, `"${name}" 已重连`);
    };

    async function saveMcpServer() {
        const { body, error } = collectMcpForm();
        if (error) {
            showToast(error, 'error');
            return;
        }
        const wasEdit = !!_mcpEditingName;
        try {
            const res = wasEdit
                ? await API.put(`/api/mcp/servers/${encodeURIComponent(_mcpEditingName)}`, body)
                : await API.post('/api/mcp/servers', body);
            if (res.error) {
                showToast(res.error, 'error');
                return;
            }
            document.getElementById('mcp-add-modal')?.classList.add('hidden');
            _mcpEditingName = null;
            showToast(`MCP 服务器 "${body.name}" ${wasEdit ? '已更新' : '添加成功'}，正在热应用…`);
            // 保存后立即热重连该 server，无需重启
            await mcpHotApply(`/api/mcp/servers/${encodeURIComponent(body.name)}/reconnect`, `"${body.name}" 已生效`);
        } catch (e) {
            showToast(`${wasEdit ? '更新' : '添加'}失败: ` + e.message, 'error');
        }
    }

    // name 由 data-name 属性原样传来（转义只发生在 HTML 属性里，dataset 拿到的是原值）
    window.removeMcpServer = async function(name) {
        if (!(await showConfirmModal(`确定删除 MCP 服务器 "${name}" 吗？`))) return;
        try {
            const res = await API.delete(`/api/mcp/servers/${encodeURIComponent(name)}`);
            if (res.error) {
                showToast(res.error, 'error');
                return;
            }
            showToast(`MCP 服务器 "${name}" 已删除，正在热加载…`);
            // 删除后整体 reload，注销其工具
            await mcpHotApply('/api/mcp/reload', 'MCP 服务器已删除并热加载');
        } catch (e) {
            showToast('删除失败: ' + e.message, 'error');
        }
    };

    // 单个服务器启停：停用断开连接（配置保留），启用立即重连
    window.toggleMcpServer = async function(name, checkboxEl) {
        const enabled = !!checkboxEl.checked;
        try {
            const res = await API.post(`/api/mcp/servers/${encodeURIComponent(name)}/enabled`, { enabled });
            if (res.applied === false) {
                checkboxEl.checked = !enabled;  // 失败回滚开关
                showToast(`切换失败: ${res.reason || '未知错误'}`, 'error');
            } else {
                showToast(`"${name}" ${res.message || (enabled ? '已启用' : '已停用')}`);
            }
        } catch (e) {
            checkboxEl.checked = !enabled;
            showToast(`启停失败: ${e.message}`, 'error');
        }
        await loadMcpStatus();
    };

    // MCP 总开关：停用断开全部连接，启用按配置重连
    window.toggleMcpGlobal = async function(checkboxEl) {
        const enabled = !!checkboxEl.checked;
        try {
            const res = await API.put('/api/mcp/enabled', { enabled });
            if (res.applied === false) {
                checkboxEl.checked = !enabled;
                showToast(`切换失败: ${res.reason || '未知错误'}`, 'error');
            } else {
                showToast(res.message || (enabled ? 'MCP 已启用' : 'MCP 已停用'));
            }
        } catch (e) {
            checkboxEl.checked = !enabled;
            showToast(`切换失败: ${e.message}`, 'error');
        }
        await loadMcpStatus();
    };

    // ===== 初始化 =====
    function init() {
        // 技能搜索
        const skillSearch = document.getElementById('skill-search');
        if (skillSearch) {
            let debounce;
            skillSearch.addEventListener('input', () => {
                clearTimeout(debounce);
                debounce = setTimeout(() => loadSkills('all', skillSearch.value), 300);
            });
        }

        // 技能触发类型过滤
        const skillsToolbar = document.getElementById('tab-skills')?.querySelector('.toolbar');
        if (skillsToolbar) {
            skillsToolbar.addEventListener('filter-change', (e) => loadSkills(e.detail.key));
        }

        // 新建技能按钮
        document.getElementById('btn-create-skill')?.addEventListener('click', openCreateModal);

        // AI 生成技能按钮（新建技能页内的生成入口）
        document.getElementById('btn-generate-skill')?.addEventListener('click', generateSkill);

        // 标签/适用任务：回车添加 chip（交互参考记忆管理）
        const tagsInput = document.getElementById('skill-form-tags-input');
        if (tagsInput) {
            tagsInput.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') {
                    e.preventDefault();
                    // 支持逗号分隔批量粘贴
                    tagsInput.value.split(',').forEach(t => addSkillChip('tags', t));
                    tagsInput.value = '';
                }
            });
        }
        const tasksInput = document.getElementById('skill-form-tasks-input');
        if (tasksInput) {
            tasksInput.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') {
                    e.preventDefault();
                    addSkillChip('tasks', tasksInput.value);
                    tasksInput.value = '';
                }
            });
        }

        // 依赖工具：从系统工具列表下拉多选添加
        document.getElementById('skill-form-tools-select')?.addEventListener('change', function() {
            if (this.value) {
                addSkillChip('tools', this.value);
                this.value = '';
            }
        });

        // 导入技能按钮
        document.getElementById('btn-import-skill')?.addEventListener('click', openImportModal);

        // 保存新技能
        document.getElementById('btn-save-skill')?.addEventListener('click', saveNewSkill);

        // 删除技能
        document.getElementById('btn-delete-skill')?.addEventListener('click', deleteSkill);

        // 执行导入
        document.getElementById('btn-do-import')?.addEventListener('click', doImport);

        // 文件选择 (点击 drop zone)
        const dropZone = document.getElementById('file-drop-zone');
        const fileInput = document.getElementById('skill-import-file');
        if (dropZone && fileInput) {
            dropZone.addEventListener('click', () => fileInput.click());
            fileInput.addEventListener('change', (e) => {
                if (e.target.files[0]) handleImportFile(e.target.files[0]);
            });
            // 拖放
            dropZone.addEventListener('dragover', (e) => {
                e.preventDefault();
                dropZone.style.borderColor = 'var(--primary)';
            });
            dropZone.addEventListener('dragleave', () => {
                dropZone.style.borderColor = 'var(--border)';
            });
            dropZone.addEventListener('drop', (e) => {
                e.preventDefault();
                dropZone.style.borderColor = 'var(--border)';
                if (e.dataTransfer.files[0]) handleImportFile(e.dataTransfer.files[0]);
            });
        }

        // 工具搜索
        const toolSearch = document.getElementById('tool-search');
        if (toolSearch) {
            let debounce;
            toolSearch.addEventListener('input', () => {
                clearTimeout(debounce);
                debounce = setTimeout(() => loadTools('all', toolSearch.value), 300);
            });
        }

        // 工具分类过滤
        const toolsToolbar = document.getElementById('tab-tools')?.querySelector('.toolbar');
        if (toolsToolbar) {
            toolsToolbar.addEventListener('filter-change', (e) => loadTools(e.detail.key));
        }

        // 刷新按钮：按当前 Tab 的筛选 chip + 搜索框重新查询
        window.bindRefreshButton('skills-refresh', () => {
            const trigger = document.querySelector('#tab-skills .filter-chip.active')?.dataset.trigger || 'all';
            return loadSkills(trigger, document.getElementById('skill-search')?.value || '');
        });
        window.bindRefreshButton('tools-refresh', () => {
            const category = document.querySelector('#tab-tools .filter-chip.active')?.dataset.category || 'all';
            return loadTools(category, document.getElementById('tool-search')?.value || '');
        });
        window.bindRefreshButton('mcp-refresh', loadMcpStatus);

        // 初始加载
        loadSkills();
        loadTools();
        loadMcpStatus();
        loadTriggerDict();
        loadMcpTransportDict();

        // MCP 相关事件
        document.getElementById('btn-add-mcp')?.addEventListener('click', openMcpAddModal);
        document.getElementById('btn-save-mcp')?.addEventListener('click', saveMcpServer);
        document.getElementById('btn-test-mcp')?.addEventListener('click', testMcpConfig);
        document.getElementById('btn-parse-mcp-json')?.addEventListener('click', parseMcpJsonImport);

        // 列表/卡片内的按钮与开关统一走事件委托（动态值只放在 data-* 属性里，
        // 避免 `onclick="foo('${x}')"` 里单引号截断内联脚本）。只在 init 挂一次，
        // 容器之后重写 innerHTML 不再需要重新绑定。
        bindActions('skills-grid', {
            'skill-view': el => viewSkill(el.dataset.id),
            'skill-edit': el => editSkill(el.dataset.id),
            'skill-delete': el => deleteSkill(el.dataset.id),
        });
        bindActions('skills-grid', {
            'skill-toggle': el => toggleSkill(el.dataset.id, el.checked),
        }, 'change');
        bindActions('tools-supported-grid', {
            'tool-test': el => testTool(el.dataset.name),
        });
        bindActions('tools-unsupported-grid', {
            'tool-test': el => testTool(el.dataset.name),
        });
        bindActions('tools-supported-grid', {
            'tool-toggle': el => toggleTool(el.dataset.name, el.checked),
        }, 'change');
        bindActions('tools-unsupported-grid', {
            'tool-toggle': el => toggleTool(el.dataset.name, el.checked),
        }, 'change');
        // 系统工具弹窗列表：点击条目复制工具名
        bindActions('system-tools-list', {
            'copy-tool-name': el => copyToolName(el.dataset.name),
        });
        bindActions('mcp-servers-grid', {
            'mcp-test': el => testMcpServer(el.dataset.name),
            'mcp-reconnect': el => reconnectMcpServer(el.dataset.name),
            'mcp-edit': el => editMcpServer(el.dataset.name),
            'mcp-remove': el => removeMcpServer(el.dataset.name),
        });
        bindActions('mcp-servers-grid', {
            'mcp-toggle': el => toggleMcpServer(el.dataset.name, el),
        }, 'change');
        // MCP JSON 导入提示区的候选 chips（按序号切换填充）
        bindActions('mcp-import-hint', {
            'mcp-import-candidate': el => fillMcpImportCandidate(Number(el.dataset.index)),
        });
    }

    document.addEventListener('DOMContentLoaded', init);
})();
