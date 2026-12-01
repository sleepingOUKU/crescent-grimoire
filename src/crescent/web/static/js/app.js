/**
 * Crescent Grimoire — 全局应用逻辑
 * 包含：Tab 切换、通知中心、通用 API 工具函数
 */

(function() {
    'use strict';

    // ===== SVG 图标工具函数 =====
    /**
     * 生成引用 sprite SVG 的 HTML 字符串
     * @param {string} iconId - 图标 ID，如 'icon-chat'
     * @param {number} size - 宽高（px），默认 16
     * @param {string} className - 附加到 <svg> 上的类名，如 'icon-spin'
     * @returns {string} SVG HTML 字符串
     */
    function svgIcon(iconId, size = 16, className = '') {
        const file = iconId.startsWith('icon-logout') || iconId.startsWith('icon-send') || iconId.startsWith('icon-close') ||
            iconId.startsWith('icon-add') || iconId.startsWith('icon-delete') || iconId.startsWith('icon-edit') ||
            iconId.startsWith('icon-search') || iconId.startsWith('icon-filter') || iconId.startsWith('icon-refresh') ||
            iconId.startsWith('icon-chevron') || iconId.startsWith('icon-sun') || iconId.startsWith('icon-moon') ||
            iconId.startsWith('icon-bell') || iconId.startsWith('icon-notification')
            ? 'ui-icons.svg' : iconId.startsWith('icon-chat') || iconId.startsWith('icon-personas') ||
                iconId.startsWith('icon-memory') || iconId.startsWith('icon-capabilities') ||
                iconId.startsWith('icon-schedules') || iconId.startsWith('icon-workspaces') ||
                iconId.startsWith('icon-channels') || iconId.startsWith('icon-plugins') ||
                iconId.startsWith('icon-system') || iconId.startsWith('icon-settings') ||
                iconId.startsWith('icon-tasks')
                ? 'nav-icons.svg' : 'biz-icons.svg';
        const cls = className ? ` class="${className}"` : '';
        return `<svg viewBox="0 0 24 24" width="${size}" height="${size}"${cls}><use href="/static/icons/${file}?v=1#${iconId}"/></svg>`;
    }
    window.svgIcon = svgIcon;

    // ===== 通用 API 封装 =====
    function _authHeaders() {
        const token = localStorage.getItem('crescent-auth-token');
        return token ? { 'Authorization': `Bearer ${token}` } : {};
    }

    /**
     * 从错误响应体中提取面向用户的提示信息。
     * 优先级：detail（字符串）→ detail[].msg（422 校验数组）→ error → 状态码兜底。
     * 后端统一错误格式见 ErrorResponse: {"error", "detail", "trace_id"}。
     * @param {Response} res - fetch 响应对象（非 ok）
     * @param {string} fallback - 无法解析时的兜底提示
     * @returns {Promise<string>} 提示文案
     */
    async function extractApiError(res, fallback) {
        try {
            const data = await res.json();
            if (typeof data?.detail === 'string' && data.detail.trim()) return data.detail;
            if (Array.isArray(data?.detail) && data.detail.length) {
                const msgs = data.detail.map(item => item && item.msg).filter(Boolean);
                if (msgs.length) return msgs.join('；');
            }
            if (typeof data?.error === 'string' && data.error.trim()) return data.error;
        } catch (e) { /* 响应体非 JSON 或解析失败，走兜底 */ }
        return fallback;
    }
    window.extractApiError = extractApiError;

    async function _request(method, url, body) {
        const options = { method, headers: { ..._authHeaders() } };
        if (body !== undefined) {
            options.headers['Content-Type'] = 'application/json';
            options.body = JSON.stringify(body);
        }
        const res = await fetch(url, options);
        if (res.status === 401) { localStorage.removeItem('crescent-auth-token'); window.location.href = '/login'; throw new Error('登录已过期，请重新登录'); }
        if (!res.ok) {
            const msg = await extractApiError(res, `${method} ${url}: ${res.status}`);
            throw new Error(msg);
        }
        return res.json();
    }

    const API = {
        get(url) { return _request('GET', url); },
        post(url, body) { return _request('POST', url, body); },
        put(url, body) { return _request('PUT', url, body); },
        delete(url) { return _request('DELETE', url); },
    };
    window.CrescentAPI = API;

    // ===== Tab 切换逻辑 =====
    function initTabs() {
        document.querySelectorAll('.tabs').forEach(tabBar => {
            const buttons = tabBar.querySelectorAll('.tab-btn');
            buttons.forEach(btn => {
                btn.addEventListener('click', () => {
                    const tab = btn.dataset.tab;
                    // 离开日志 Tab 时停止日志推送（订阅者归零则后端 watcher 终止）
                    if (tab !== 'logs' && typeof window.stopLogWatch === 'function') {
                        window.stopLogWatch();
                    }
                    // 激活按钮
                    buttons.forEach(b => b.classList.remove('active'));
                    btn.classList.add('active');
                    // 显示面板
                    const container = tabBar.parentElement;
                    container.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
                    const panel = container.querySelector(`#tab-${tab}`);
                    if (panel) panel.classList.add('active');
                });
            });
        });
    }

    // ===== 登出按钮 =====
    function initLogout() {
        const btn = document.getElementById('logout-btn');
        if (!btn) return;

        btn.addEventListener('click', async () => {
            const token = localStorage.getItem('crescent-auth-token');
            if (token) {
                try {
                    await fetch('/api/auth/logout', {
                        method: 'POST',
                        headers: { 'Authorization': `Bearer ${token}` },
                    });
                } catch (e) { /* ignore */ }
            }
            localStorage.removeItem('crescent-auth-token');
            window.location.href = '/login';
        });
    }

    // ===== 工具函数 =====
    /**
     * HTML 转义：文本节点与属性值（`title="…"` / `onclick="…"`）都安全。
     * 注意 `textContent → innerHTML` 只处理 `& < >`，引号得自己补 —— 否则值里出现引号就会
     * 截断属性（LLM 正文、异常信息里带引号很常见）。
     * @param {string} text
     * @returns {string}
     */
    function escapeHtml(text) {
        const div = document.createElement('div');
        div.textContent = text || '';
        return div.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }
    window.escapeHtml = escapeHtml;
    // 写在属性里时用这个名字更自解释；行为与 escapeHtml 完全一致（不再是另一个实现）
    window.escapeAttr = escapeHtml;

    /**
     * CSS 选择器里的属性值转义：`querySelector(`[data-id="${…}"]`)` 这类模板要插数据时用它。
     * 与 escapeAttr 用途不同 —— 那里是 HTML 属性上下文，这里是选择器语法上下文，
     * 值里带引号/反斜杠时不转义会把选择器拼成非法语法，querySelector 直接抛异常。
     * @param {string} value
     * @returns {string}
     */
    function cssEscape(value) {
        const text = value == null ? '' : String(value);
        if (window.CSS && typeof CSS.escape === 'function') return CSS.escape(text);
        return text.replace(/["\\]/g, '\\$&');
    }
    window.cssEscape = cssEscape;

    /**
     * 列表内联事件统一改成事件委托。
     *
     * 为什么不写 `onclick="foo('⟨动态值⟩')"` 这种内联写法：属性值里的 `&#39;` 会先被
     * 浏览器解码回 `'`，再交给 JS 解析，值里带单引号就把内联脚本截断了（转义救不了）。
     * 改成 data 属性后，动态值只待在 HTML 属性上下文里（配合 escapeAttr 即可）。
     *
     * 用法：在 init 阶段对稳定容器挂一次，容器之后重写 innerHTML 也不受影响。
     *   bindActions('skills-grid', {
     *       'skill-view': el => viewSkill(el.dataset.id),
     *   });
     * 复选框等用第三个参数挂 'change'。
     *
     * @param {string|Element} root - 容器（元素 id 或元素本身）
     * @param {Record<string, function(Element, Event): void>} handlers - data-action → 处理函数
     * @param {string} [eventName='click'] - 监听的事件名（复选框用 'change'）
     * @returns {Element|null} 挂上监听的容器（没找到返回 null）
     */
    function bindActions(root, handlers, eventName = 'click') {
        const container = typeof root === 'string' ? document.getElementById(root) : root;
        if (!container) return null;
        container.addEventListener(eventName, (event) => {
            const target = event.target.closest?.('[data-action]');
            if (!target || !container.contains(target)) return;
            const handler = handlers[target.dataset.action];
            if (handler) handler(target, event);
        });
        return container;
    }
    window.bindActions = bindActions;

    /**
     * 全局 Toast 提示（各页面局部 showToast 优先，此处供 chat 等无局部实现的页面使用）
     * @param {string} message - 提示文案
     * @param {'success'|'error'|'info'} type - 提示类型
     */
    function showToast(message, type = 'success') {
        let container = document.getElementById('toast-container');
        if (!container) {
            container = document.createElement('div');
            container.id = 'toast-container';
            container.style.cssText = 'position:fixed;top:20px;right:20px;z-index:9999;display:flex;flex-direction:column;gap:8px';
            document.body.appendChild(container);
        }
        const bgMap = {
            error: 'var(--danger, #dc2626)',
            info: 'var(--info, #2563eb)',
            success: 'var(--success, #16a34a)',
        };
        const toast = document.createElement('div');
        toast.style.cssText = `padding:10px 16px;border-radius:8px;font-size:13px;color:#fff;background:${bgMap[type] || bgMap.success};box-shadow:0 4px 12px rgba(0,0,0,0.15);max-width:360px`;
        toast.textContent = message;
        container.appendChild(toast);
        setTimeout(() => { toast.style.opacity = '0'; toast.style.transition = 'opacity 0.3s'; setTimeout(() => toast.remove(), 300); }, 3000);
    }
    window.showToast = showToast;

    function formatTime(date) {
        if (!(date instanceof Date)) date = new Date(date);
        const now = new Date();
        const diff = now - date;
        if (diff < 60000) return '刚刚';
        if (diff < 3600000) return `${Math.floor(diff / 60000)} 分钟前`;
        if (diff < 86400000) return `${Math.floor(diff / 3600000)} 小时前`;
        return date.toLocaleDateString('zh-CN');
    }
    window.formatTime = formatTime;

    function formatDuration(seconds) {
        if (seconds < 60) return `${seconds}s`;
        if (seconds < 3600) return `${Math.floor(seconds / 60)}m${seconds % 60}s`;
        return `${Math.floor(seconds / 3600)}h${Math.floor((seconds % 3600) / 60)}m`;
    }
    window.formatDuration = formatDuration;

    /**
     * 把列表页的「刷新」按钮统一接上：点击 → 图标转圈 + 禁用 → 跑 loader → toast 提示。
     * 各页只需在工具条里放一个按钮，再把本页的加载函数传进来，避免每页各写一遍 loading 反馈。
     * loader 返回 false 视为加载失败（各页 loader 惯于吞异常并渲染空列表，用返回值报信）；
     * loader 直接抛异常同样算失败。
     * @param {string} buttonId - 按钮 id（元素不存在时静默跳过，便于按页渐进接入）
     * @param {() => Promise<any>} loader - 重新拉取数据的函数，失败时返回 false
     * @param {{label?: string, failLabel?: string}} [options] - 成功/失败提示文案
     */
    function bindRefreshButton(buttonId, loader, options = {}) {
        const btn = document.getElementById(buttonId);
        if (!btn || typeof loader !== 'function') return;
        btn.addEventListener('click', async () => {
            if (btn.disabled) return;
            btn.disabled = true;
            btn.classList.add('is-refreshing');
            try {
                const ok = await loader();
                if (ok === false) showToast(options.failLabel || '刷新失败，请稍后重试', 'error');
                else showToast(options.label || '已刷新');
            } catch (e) {
                showToast((options.failLabel || '刷新失败') + ': ' + (e && e.message ? e.message : e), 'error');
            } finally {
                btn.disabled = false;
                btn.classList.remove('is-refreshing');
            }
        });
    }
    window.bindRefreshButton = bindRefreshButton;

    // ===== 全局自定义确认模态框（替代原生 confirm） =====
    let _confirmResolveFn = null;

    /**
     * 显示自定义确认模态框，返回 Promise<boolean>
     * @param {string} message - 确认提示信息
     * @param {string} title - 模态框标题（默认“确认”）
     * @param {string} okText - 确认按钮文字（默认“确认”）
     * @returns {Promise<boolean>}
     */
    function showConfirmModal(message, title, okText) {
        return new Promise((resolve) => {
            _confirmResolveFn = resolve;
            const modal = document.getElementById('global-confirm-modal');
            const titleEl = document.getElementById('global-confirm-title');
            const msgEl = document.getElementById('global-confirm-message');
            const okBtn = document.getElementById('global-confirm-ok');
            if (titleEl) titleEl.textContent = title || '确认';
            if (msgEl) msgEl.textContent = message;
            if (okBtn) okBtn.textContent = okText || '确认';
            if (modal) modal.classList.remove('hidden');
        });
    }

    window._confirmResolve = function(result) {
        const modal = document.getElementById('global-confirm-modal');
        if (modal) modal.classList.add('hidden');
        if (_confirmResolveFn) {
            const fn = _confirmResolveFn;
            _confirmResolveFn = null;
            fn(result);
        }
    };

    window.showConfirmModal = showConfirmModal;

    // ===== Filter Chips =====
    function initFilterChips() {
        document.querySelectorAll('.toolbar').forEach(toolbar => {
            const chips = toolbar.querySelectorAll('.filter-chip');
            chips.forEach(chip => {
                chip.addEventListener('click', () => {
                    // 带 data-chip-group 的 chip 只在同组内互斥（同 toolbar 可并存多组筛选）
                    const group = chip.dataset.chipGroup;
                    const groupChips = group
                        ? toolbar.querySelectorAll(`.filter-chip[data-chip-group="${cssEscape(group)}"]`)
                        : chips;
                    groupChips.forEach(c => c.classList.remove('active'));
                    chip.classList.add('active');
                    // 触发自定义事件
                    const event = new CustomEvent('filter-change', {
                        detail: { key: chip.dataset.type || chip.dataset.status || chip.dataset.trigger || chip.dataset.category, value: chip.textContent }
                    });
                    toolbar.dispatchEvent(event);
                });
            });
        });
    }

    // ===== Range 滑块值显示 =====
    function initRangeSliders() {
        document.querySelectorAll('.form-range').forEach(range => {
            const valueSpan = range.parentElement.querySelector('.range-value');
            if (valueSpan) {
                const update = () => {
                    const val = range.value;
                    // 对于百分比阈值特殊处理
                    if (range.max >= 50 && range.min >= 50) {
                        valueSpan.textContent = val + '%';
                    } else {
                        valueSpan.textContent = val;
                    }
                };
                range.addEventListener('input', update);
                update();
            }
        });
    }

    // ===== 密码可见性切换（login/settings 通用，事件委托） =====
    function initPasswordToggles() {
        document.addEventListener('click', (e) => {
            const btn = e.target.closest('.password-toggle');
            if (!btn) return;
            const wrap = btn.closest('.password-wrap');
            if (!wrap) return;
            const input = wrap.querySelector('input');
            const isPassword = input.type === 'password';
            input.type = isPassword ? 'text' : 'password';
            const eye = wrap.querySelector('.icon-eye');
            const eyeOff = wrap.querySelector('.icon-eye-off');
            if (eye) eye.style.display = isPassword ? 'block' : 'none';
            if (eyeOff) eyeOff.style.display = isPassword ? 'none' : 'block';
            btn.setAttribute('aria-label', isPassword ? '隐藏密码' : '显示密码');
            input.focus();
        });
    }

    // ===== 主题切换 =====
    function initThemeToggle() {
        const btn = document.getElementById('theme-toggle');
        if (!btn) return;

        function currentTheme() {
            return document.documentElement.getAttribute('data-theme') || 'light';
        }

        function updateIcon(theme) {
            const isDark = theme === 'dark';
            btn.innerHTML = isDark
                ? svgIcon('icon-sun', 16)
                : svgIcon('icon-moon', 16);
            btn.title = isDark ? '切换亮色主题' : '切换暗色主题';
        }

        updateIcon(currentTheme());

        btn.addEventListener('click', () => {
            const next = currentTheme() === 'dark' ? 'light' : 'dark';
            document.documentElement.setAttribute('data-theme', next);
            localStorage.setItem('crescent-theme', next);
            updateIcon(next);
            // 同步到后端配置
            API.put('/api/config/theme', { theme: next }).catch(err => {
                console.warn('[Theme] 后端保存失败:', err.message);
            });
        });
    }

    // ===== 共享：任务详情展示（chat / memory 等页面复用） =====
    const SPAWN_SUB_TASKS = 'spawn_sub_tasks';

    function _renderMarkdown(text) {
        if (!text) return '';
        try { return marked.parse(text); } catch (e) { return escapeHtml(text); }
    }

    function _buildStreamCardInner(loops, result, error, taskId, taskStatus) {
        let html = '';
        // 已线性渲染过的答复原文（用于末尾 result 兜底去重）
        const renderedAnswers = new Set();
        (loops || []).forEach((loop, loopIdx) => {
            // 思考块仅展示真正的 thinking 文本：thinking_result 是 <result> 内容，
            // 由下方答复气泡单独渲染，混进思考区会误导
            const thinkText = loop.thinking_text || '';
            if (thinkText) {
                html += `<details class="think-block"><summary>思考过程</summary><div class="think-body">${escapeHtml(thinkText)}</div></details>`;
            }
            // 本轮答复段（ANSWER）：线性渲染在它自己的位置——协议统一后每一轮都
            // 可能带答复（中途的过程说明与末尾的交付都是模型说的话），不再区分
            // 「执行过程区 / 最终结果区」，顺序本身就是它该在的位置。
            //
            // 与思考文本完全相同的答复不渲染：解析层在「有 THINK 无 ANSWER」时会把
            // thinking 兜底复制成 result（为纯文本轮保留内容），native 工具轮也曾
            // 命中该兜底，渲染出来就是同一个思考块下同一段文本显示两遍。后端已不再
            // 生成这种伪造 result，此处再兜一道以覆盖改造前落盘的历史任务。
            const answer = loop.thinking_result || '';
            if (answer.trim() && answer.trim() !== thinkText.trim()) {
                renderedAnswers.add(answer.trim());
                html += `<div class="result-bubble markdown-body">${_renderMarkdown(answer)}</div>`;
            }
            const delegations = loop.delegations || [];
            if (delegations.length || loop.tool_name === SPAWN_SUB_TASKS) {
                const delegation = delegations[0] || {};
                const success = delegations.length
                    ? delegation.status !== 'failed'
                    : loop.tool_success !== false;
                const statusClass = success ? 'completed' : 'failed';
                const statusText = (taskStatus === 'completed' || taskStatus === 'task_completed')
                    ? '已完成'
                    : delegation.status === 'submitted' ? '已提交，等待子 Agent' : (success ? '已完成' : '失败');
                const parentTaskId = taskId || '';
                const roundNum = (loop.loop_index != null ? loop.loop_index : loopIdx) + 1;
                let agentsPreview = '';
                try {
                    const params = delegations.length ? delegation : (typeof loop.tool_params === 'string' ? JSON.parse(loop.tool_params || '{}') : (loop.tool_params || {}));
                    const agentsList = params.agents || [];
                    agentsPreview = agentsList.map((a, i) => {
                        const subId = String(a.id || ('agent_' + i));
                        const goal = escapeHtml((a.goal || '').substring(0, 100));
                        return `
                            <div class="sub-agent-item" data-sub-id="${escapeHtml(subId)}" data-parent-task-id="${escapeHtml(parentTaskId)}">
                                <div class="sub-agent-item-header clickable" title="点击展开/收起执行详情" onclick="window.toggleSubAgentItem(this)">
                                    <span class="sub-agent-toggle">▶</span>
                                    <span class="sub-agent-status status-success">${success ? '✓' : '✗'}</span>
                                    <span class="sub-agent-goal" title="${escapeHtml(a.goal || '')}">${goal || escapeHtml(subId)}</span>
                                    <span class="sub-agent-meta"><span class="sub-agent-meta-item">查看详情</span></span>
                                </div>
                                <div class="sub-agent-detail" data-loaded="false">
                                    <div class="sub-agent-detail-loading">点击展开加载子任务详情...</div>
                                </div>
                            </div>`;
                    }).join('');
                } catch (e) { agentsPreview = ''; }
                html += `
                    <div class="sub-agent-batch ${statusClass}" data-parent-task-id="${escapeHtml(parentTaskId)}" data-loop-index="${loop.loop_index != null ? loop.loop_index : loopIdx}">
                        <div class="sub-agent-batch-header clickable" onclick="window.toggleSubAgentBatch(this)">
                            <span class="sub-agent-batch-toggle">▶</span>
                            <span class="sub-agent-batch-icon">${svgIcon('icon-users', 14)}</span>
                            <span class="sub-agent-batch-title">子 Agent 批量执行</span>
                            <span class="sub-agent-batch-round">第${roundNum}轮</span>
                            <span class="sub-agent-batch-status ${statusClass}">${statusText}</span>
                        </div>
                        <div class="sub-agent-list">${agentsPreview}</div>
                    </div>`;
                return;
            }
            // 单轮多调用（Multi-Tool-Call per Turn）：遍历 executes，每调用渲染一个 chip。
            // 兼容旧数据：无 executes 时回退到 loop.tool_name（首条 execute 视图）。
            const execs = (loop.executes && loop.executes.length)
                ? loop.executes
                : (loop.tool_name
                    ? [{ tool_name: loop.tool_name, tool_params: loop.tool_params, success: loop.tool_success }]
                    : []);
            execs.forEach(ex => {
                const toolName = ex.tool_name || '';
                if (!toolName) return;
                const success = ex.success !== false;
                const chipClass = success ? 'success' : 'failed';
                const chipIcon = success ? '✅' : '';
                html += `<div class="tool-chip ${chipClass}">${escapeHtml(toolName)} ...${chipIcon ? ' ' + chipIcon : ''}</div>`;
            });
        });
        // 任务最终结果兜底：正常情况下它已作为某一轮的答复渲染过（renderedAnswers
        // 命中则跳过，避免重复）；但 _finalize_task 的取值链可能回退到工具结果等
        // 非答复来源，那时必须补一条，否则整个任务看不到结果。
        if (result && !renderedAnswers.has(String(result).trim())) {
            html += `<div class="result-bubble markdown-body">${_renderMarkdown(result)}</div>`;
        }
        if (error) html += `<div style="color:var(--danger);padding:10px 14px;font-size:13px">${svgIcon('icon-x-circle', 14)} ${escapeHtml(error)}</div>`;
        return html;
    }

    async function _loadSubTaskDetail(parentTaskId, subId, detailEl, loopIndex) {
        if (!parentTaskId || !subId || !detailEl) return;
        if (detailEl.dataset.loaded === 'true') return;
        // 新格式包含 loop_index，避免多轮同名子任务冲突；兼容旧格式回退
        const subTaskId = loopIndex != null ? `${parentTaskId}__sub_${loopIndex}_${subId}` : `${parentTaskId}__sub_${subId}`;
        detailEl.innerHTML = '<div class="sub-agent-detail-loading">加载中...</div>';
        try {
            let detail = await API.get(`/api/tasks/${encodeURIComponent(subTaskId)}`);
            // 兼容旧数据：新格式未找到时回退旧格式
            if (!detail && loopIndex != null) {
                const oldId = `${parentTaskId}__sub_${subId}`;
                detail = await API.get(`/api/tasks/${encodeURIComponent(oldId)}`);
            }
            if (!detail) { detailEl.innerHTML = '<div class="sub-agent-detail-error">子任务不存在</div>'; detailEl.dataset.loaded = 'true'; return; }
            const loops = detail.agent_loops || [];
            const loopCount = loops.length;
            const status = detail.status || 'completed';
            const tokens = detail.total_tokens || 0;
            const elapsed = detail.elapsed_seconds ? detail.elapsed_seconds + 's' : '';
            let html = `<div class="sub-agent-detail-header"><span>${svgIcon('icon-activity', 11)} ${escapeHtml(status)}</span>${loopCount ? `<span>· ${loopCount} 轮</span>` : ''}${tokens ? `<span>· ${tokens} tokens</span>` : ''}${elapsed ? `<span>· ${elapsed}</span>` : ''}</div>`;
            if (loops.length > 0 || detail.result || detail.error) {
                html += `<div class="stream-card">${_buildStreamCardInner(loops, detail.result, detail.error, subTaskId, detail.status)}</div>`;
            }
            detailEl.innerHTML = html;
            detailEl.dataset.loaded = 'true';
        } catch (e) {
            detailEl.innerHTML = `<div class="sub-agent-detail-error">加载失败: ${escapeHtml(e.message || String(e))}</div>`;
        }
    }

    // 暴露给其他页面复用（chat.js inline card 等）
    window.buildStreamCardInner = _buildStreamCardInner;

    window.toggleSubAgentBatch = function(headerEl) {
        const batch = headerEl.closest('.sub-agent-batch');
        if (batch) batch.classList.toggle('expanded');
    };

    /**
     * 为指定子 Agent 条目加载详情（确保 detail 容器存在）。
     * toggleSubAgentItem 与 chat 页完成态无缝切换共用。
     */
    window.loadSubTaskDetailForItem = function(item) {
        if (!item) return;
        const parentTaskId = item.dataset.parentTaskId;
        const subId = item.dataset.subId;
        const batch = item.closest('.sub-agent-batch');
        const loopIndex = batch && batch.dataset.loopIndex != null ? batch.dataset.loopIndex : null;
        let detail = item.querySelector('.sub-agent-detail');
        if (!detail) {
            detail = document.createElement('div');
            detail.className = 'sub-agent-detail';
            detail.dataset.loaded = 'false';
            item.appendChild(detail);
        }
        if (parentTaskId && subId) _loadSubTaskDetail(parentTaskId, subId, detail, loopIndex);
    };

    window.toggleSubAgentItem = function(headerEl) {
        const item = headerEl.closest('.sub-agent-item');
        if (!item) return;
        const statusEl = item.querySelector('.sub-agent-status');
        const isRunning = statusEl && (statusEl.classList.contains('status-running') || statusEl.classList.contains('status-waiting'));
        const wasExpanded = item.classList.contains('expanded');
        item.classList.toggle('expanded');
        if (wasExpanded) return;
        if (isRunning) {
            // 执行中：查看 live 实时区；尚无内容时展示占位（不懒加载 API，任务尚未落盘）
            if (!item.querySelector('.sub-agent-live') && !item.querySelector('.sub-agent-detail')) {
                const detail = document.createElement('div');
                detail.className = 'sub-agent-detail';
                detail.dataset.loaded = 'false';
                detail.dataset.placeholder = 'true';
                detail.innerHTML = '<div class="sub-agent-detail-loading">执行中，生成内容后将自动展示...</div>';
                item.appendChild(detail);
            }
            return;
        }
        window.loadSubTaskDetailForItem(item);
    };

    window.showTaskDetail = async function(taskId, workspaceId) {
        const modal = document.getElementById('task-detail-modal');
        const body = document.getElementById('task-detail-body');
        if (!modal || !body) return;
        modal.classList.remove('hidden');
        body.innerHTML = '<div class="empty-state">加载中...</div>';
        try {
            const detail = await API.get(`/api/tasks/${taskId}?workspace_id=${encodeURIComponent(workspaceId || '')}`);
            if (!detail) { body.innerHTML = '<div class="empty-state">任务不存在</div>'; return; }
            const loops = detail.agent_loops || [];
            const loopCount = loops.length;
            const isCompleted = detail.status === 'completed';
            const isFailed = detail.status === 'failed';
            const statusIconSvg = isCompleted ? svgIcon('icon-check', 20) : isFailed ? svgIcon('icon-x-circle', 20) : detail.status === 'cancelled' ? svgIcon('icon-stop', 20) : svgIcon('icon-running', 20, 'icon-spin');
            const cardInner = _buildStreamCardInner(loops, detail.result, detail.error, detail.task_id, detail.status);
            const elapsed = detail.elapsed_seconds ? `${detail.elapsed_seconds}s` : '';
            const startTime = detail.created_at ? new Date(detail.created_at).toLocaleString('zh-CN') : '-';
            const endTime = detail.completed_at ? new Date(detail.completed_at).toLocaleString('zh-CN') : '-';
            const footerMeta = `${loopCount > 0 ? loopCount + '轮' : ''}${loopCount > 0 && elapsed ? ' · ' : ''}${elapsed}`;
            body.innerHTML = `
                <div style="padding:12px 14px;border-bottom:1px solid var(--border)">
                    <div style="display:flex;align-items:center;gap:10px">
                        <span>${statusIconSvg}</span>
                        <span style="font-size:15px;font-weight:600">${escapeHtml(detail.description || taskId)}</span>
                    </div>
                    <div style="margin-top:8px;display:flex;flex-wrap:wrap;gap:12px 20px;font-size:12px;color:var(--text-muted)">
                        <span>Task ID: <code style="font-family:var(--font-mono);font-size:11px">${escapeHtml(detail.task_id || taskId)}</code></span>
                        <span>开始: ${startTime}</span>
                        <span>结束: ${endTime}</span>
                    </div>
                </div>
                <div class="stream-card">${cardInner}</div>
                <div style="display:flex;align-items:center;justify-content:space-between;padding:8px 14px;font-size:12px;color:var(--text-muted)">
                    <span>${footerMeta}</span>
                </div>`;
        } catch (e) {
            body.innerHTML = `<div class="empty-state">加载失败: ${escapeHtml(e.message)}</div>`;
        }
    };

    // ===== 初始化 =====
    document.addEventListener('DOMContentLoaded', async () => {
        // Auth 检查：仅当后端启用认证且未登录时跳转 /login。
        // 修复 bug 5.3：auth.enabled=false 时不再强制要求 token，避免 UI 被锁死在登录页。
        if (window.location.pathname !== '/login') {
            let authEnabled = true;
            try {
                const resp = await fetch('/api/auth/status');
                if (resp.ok) authEnabled = !!(await resp.json()).enabled;
            } catch (e) { /* 接口不可达时按启用处理 */ }
            const token = localStorage.getItem('crescent-auth-token');
            if (authEnabled && !token) {
                window.location.href = '/login';
                return;
            }
        }

        initThemeToggle();
        initTabs();
        initFilterChips();
        initRangeSliders();
        initPasswordToggles();
        initLogout();

        // 连接 WebSocket（携带 auth token）
        if (window.crescentWS) {
            const token = localStorage.getItem('crescent-auth-token');
            const wsUrl = token
                ? `${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/ws?token=${encodeURIComponent(token)}`
                : null;
            window.crescentWS.connect(wsUrl);
        }
    });
})();
