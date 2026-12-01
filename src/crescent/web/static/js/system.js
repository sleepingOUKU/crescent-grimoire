/**
 * system.js — 系统页前端逻辑
 */

(function() {
    'use strict';

    const API = window.CrescentAPI;
    const ws = window.crescentWS;

    // ===== 概览数据 =====
    async function loadOverview() {
        try {
            const stats = await API.get('/api/system/stats');
            renderOverview(stats);
        } catch (e) {
            console.log('[System] 加载概览失败:', e.message);
        }
    }

    function renderOverview(stats) {
        const setVal = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = val; };
        setVal('stat-uptime', formatDuration(stats.uptime || 0));
        setVal('stat-cpu', stats.cpu ? `${stats.cpu.toFixed(1)}%` : '—');
        setVal('stat-memory', stats.memory ? `${stats.memory.used}MB / ${stats.memory.total}MB` : '—');
        setVal('stat-disk', stats.disk ? `${stats.disk.used}GB / ${stats.disk.total}GB` : '—');
        setVal('stat-queue-depth', stats.queue_depth || 0);
        setVal('stat-queue-wait', stats.queue_max_wait ? `${stats.queue_max_wait}s` : '0s');
        setVal('stat-llm-calls', stats.llm_calls || 0);
        setVal('stat-llm-success', stats.llm_success_rate ? `${(stats.llm_success_rate * 100).toFixed(0)}%` : '0');
        setVal('stat-llm-latency', stats.llm_p95_latency ? `${stats.llm_p95_latency}ms` : '—');
        setVal('stat-llm-tokens', stats.llm_total_tokens || 0);
        setVal('stat-llm-cache', stats.llm_cache_hit_rate ? `${(stats.llm_cache_hit_rate * 100).toFixed(1)}%` : '—');
        setVal('stat-llm-fallback', stats.llm_fallback_count || 0);

        // 概览"用途分布（今日）"表格
        if (stats.llm_cache_hit_by_purpose) {
            renderPurposeTable('llm-purpose-tbody', stats.llm_cache_hit_by_purpose);
        }
    }

    // 渲染按 purpose 分桶表格（概览 + 弹窗共用）
    function renderPurposeTable(tbodyId, byPurpose) {
        const tbody = document.getElementById(tbodyId);
        if (!tbody) return;
        const entries = Object.entries(byPurpose || {});
        if (entries.length === 0) {
            tbody.innerHTML = '<tr><td colspan="6" class="empty-state">暂无 LLM 调用数据</td></tr>';
            return;
        }
        // 按调用次数降序
        entries.sort((a, b) => (b[1].call_count || 0) - (a[1].call_count || 0));
        tbody.innerHTML = entries.map(([purpose, s]) => {
            const rate = (s.cache_hit_rate || 0) * 100;
            return `
                <tr>
                    <td style="font-weight:700;color:var(--text)">${escapeHtml(purpose)}</td>
                    <td>${s.call_count || 0}</td>
                    <td>${s.prompt_tokens || 0}</td>
                    <td>${s.cache_hit_tokens || 0}</td>
                    <td>${s.cache_miss_tokens || 0}</td>
                    <td>${s.prompt_tokens > 0 ? `${rate.toFixed(1)}%` : '—'}</td>
                </tr>`;
        }).join('');
    }

    // 打开 LLM 用途分布弹窗（按日期+provider 查看对应 provider 的用途）
    async function openLLMPurposeModal(date, provider) {
        const modal = document.getElementById('llm-purpose-modal');
        const dateEl = document.getElementById('llm-purpose-modal-date');
        const titleEl = document.getElementById('llm-purpose-modal-title');
        if (!modal) return;

        modal.classList.remove('hidden');
        if (dateEl) dateEl.textContent = `日期：${date || '今日'} · Provider：${provider || '全部'}`;
        if (titleEl) titleEl.textContent = 'LLM 用途分布';
        renderPurposeTable('llm-purpose-modal-tbody', {}); // 先清空，显示加载态

        try {
            const params = new URLSearchParams();
            if (date) params.set('date', date);
            if (provider) params.set('provider', provider);
            const data = await API.get(`/api/system/llm-stats/by-purpose?${params.toString()}`);
            // 今日默认返回最近7天，寻找对应日期
            const targetDate = date || new Date().toISOString().slice(0, 10);
            const day = Array.isArray(data) ? data.find(d => d.date === targetDate) : null;
            const byPurpose = (day && day.by_purpose) || {};
            renderPurposeTable('llm-purpose-modal-tbody', byPurpose);
            if (Object.keys(byPurpose).length === 0) {
                if (dateEl) dateEl.textContent = `日期：${date || '今日'} · Provider：${provider || '全部'}（无数据）`;
            }
        } catch (e) {
            console.error('[System] 加载 LLM 用途分布失败:', e);
            renderPurposeTable('llm-purpose-modal-tbody', {});
        }
    }

    window.openLLMPurposeModal = openLLMPurposeModal;

    // ===== 任务队列 =====
    async function loadTaskQueue() {
        try {
            const queue = await API.get('/api/system/task-queue');
            renderTaskQueue(queue);
        } catch (e) {
            console.log('[System] 加载任务队列失败:', e.message);
        }
    }

    function renderTaskQueue(queue) {
        const running = queue?.running || [];
        const queued = queue?.queued || [];

        const runTbody = document.getElementById('running-tasks-tbody');
        if (runTbody) {
            if (running.length === 0) {
                runTbody.innerHTML = '<tr><td colspan="6" class="empty-state">暂无运行中任务</td></tr>';
            } else {
                runTbody.innerHTML = running.map(t => `
                    <tr>
                        <td><code>${(t.task_id || '').substring(0, 8)}...</code></td>
                        <td>${escapeHtml(t.description || '')}</td>
                        <td>${t.priority || 'NORMAL'}</td>
                        <td><span class="status-badge status-running">运行中</span></td>
                        <td>${t.current_iteration || 0}</td>
                        <td><button class="btn btn-danger btn-sm" data-action="cancel-task" data-id="${escapeAttr(t.task_id || '')}">取消</button></td>
                    </tr>
                `).join('');
            }
        }

        const queueTbody = document.getElementById('queued-tasks-tbody');
        if (queueTbody) {
            if (queued.length === 0) {
                queueTbody.innerHTML = '<tr><td colspan="5" class="empty-state">暂无排队任务</td></tr>';
            } else {
                queueTbody.innerHTML = queued.map(t => `
                    <tr>
                        <td><code>${(t.task_id || '').substring(0, 8)}...</code></td>
                        <td>${escapeHtml(t.description || '')}</td>
                        <td>${t.priority || 'NORMAL'}</td>
                        <td>${formatDuration(t.wait_seconds || 0)}</td>
                        <td><button class="btn btn-danger btn-sm" data-action="cancel-task" data-id="${escapeAttr(t.task_id || '')}">取消</button></td>
                    </tr>
                `).join('');
            }
        }
    }

    // ===== LLM 统计 =====
    async function loadLLMStats() {
        try {
            const stats = await API.get('/api/system/llm-stats');
            renderLLMStats(stats);
        } catch (e) {
            console.log('[System] 加载 LLM 统计失败:', e.message);
        }
    }

    function renderLLMStats(days) {
        const tbody = document.getElementById('llm-stats-tbody');
        if (!tbody) return;

        if (!days || days.length === 0) {
            tbody.innerHTML = '<tr><td colspan="13" class="empty-state">暂无 LLM 调用数据</td></tr>';
            return;
        }

        let html = '';
        for (const day of days) {
            const stats = day.stats || [];
            for (let i = 0; i < stats.length; i++) {
                const s = stats[i];
                const dateCell = i === 0
                    ? `<td rowspan="${stats.length}" style="white-space: nowrap;">${escapeHtml(day.date || '')}</td>`
                    : '';
                const btn = `<button class="btn btn-secondary btn-sm" data-action="llm-purpose" data-date="${escapeAttr(day.date || '')}" data-provider="${escapeAttr(s.provider || '')}">详情</button>`;
                html += `
                <tr>
                    ${dateCell}
                    <td>${escapeHtml(s.provider || '')}</td>
                    <td>${escapeHtml(s.model || '')}</td>
                    <td>${s.call_count || 0}</td>
                    <td>${s.success_rate != null ? `${(s.success_rate * 100).toFixed(0)}%` : '—'}</td>
                    <td>${s.p50_first_token_ms ? `${s.p50_first_token_ms}ms` : '—'}</td>
                    <td>${s.p95_first_token_ms ? `${s.p95_first_token_ms}ms` : '—'}</td>
                    <td>${s.p50_total_ms ? `${s.p50_total_ms}ms` : '—'}</td>
                    <td>${s.p95_total_ms ? `${s.p95_total_ms}ms` : '—'}</td>
                    <td>${s.total_tokens || 0}</td>
                    <td>${s.cache_hit_tokens || 0}</td>
                    <td>${s.prompt_tokens > 0 ? `${((s.cache_hit_rate || 0) * 100).toFixed(1)}%` : '—'}</td>
                    <td>${btn}</td>
                </tr>`;
            }
        }
        tbody.innerHTML = html;
    }

    // ===== 日志 =====
    let logLines = [];
    const MAX_LOG_LINES = 500;
    let logsConnected = false;
    let logWatchTimeout = null; // 3分钟超时定时器

    function renderLogs() {
        const viewer = document.getElementById('log-viewer');
        if (!viewer) return;

        if (logLines.length === 0) {
            viewer.innerHTML = '<div class="log-line">暂无日志</div>';
            return;
        }

        viewer.innerHTML = logLines.slice(-MAX_LOG_LINES).map(line => {
            const cls = line.level === 'ERROR' ? 'log-error' : line.level === 'WARNING' ? 'log-warn' : 'log-info';
            return `<div class="log-line ${cls}">[${escapeHtml(line.timestamp)}] ${escapeHtml(line.level)} ${escapeHtml(line.message)}</div>`;
        }).join('');

        viewer.scrollTop = viewer.scrollHeight;
    }

    // 启动日志 WebSocket 监听
    function startLogWatch() {
        if (!ws || logsConnected) return;
        
        logsConnected = true;
        document.getElementById('btn-connect-logs').textContent = '断开';
        document.getElementById('btn-connect-logs').classList.remove('btn-primary');
        document.getElementById('btn-connect-logs').classList.add('btn-danger');
        
        const viewer = document.getElementById('log-viewer');
        if (viewer) {
            viewer.innerHTML = '<div class="log-line">正在加载历史日志...</div>';
        }

        // 先加载历史日志（修复 bug 5.8：此前只订阅增量，历史永远看不到）
        API.get('/api/system/logs?limit=200').then((logs) => {
            if (Array.isArray(logs) && logs.length > 0) {
                logLines = logs.slice(-MAX_LOG_LINES);
            }
            renderLogs();
        }).catch(() => {
            renderLogs();
        });

        // 订阅独立的 logs 频道（不再挂 system，避免聊天页被动接收日志洪流）
        ws.subscribe('logs', handleLogEvent);
        
        // 设置 3 分钟超时
        logWatchTimeout = setTimeout(() => {
            console.log('[System] 日志监听超时（3分钟），自动断开');
            stopLogWatch();
        }, 3 * 60 * 1000); // 3分钟
        
        console.log('[System] 日志监听已启动');
    }

    // 停止日志 WebSocket 监听
    function stopLogWatch() {
        if (!logsConnected) return;
        
        logsConnected = false;
        
        // 取消超时定时器
        if (logWatchTimeout) {
            clearTimeout(logWatchTimeout);
            logWatchTimeout = null;
        }
        
        // 取消订阅
        if (ws) {
            ws.unsubscribe('logs', handleLogEvent);
        }
        
        document.getElementById('btn-connect-logs').textContent = '连接';
        document.getElementById('btn-connect-logs').classList.remove('btn-danger');
        document.getElementById('btn-connect-logs').classList.add('btn-primary');
        
        const viewer = document.getElementById('log-viewer');
        if (viewer) {
            viewer.innerHTML = '<div class="log-line">已断开连接。点击"连接"按钮重新加载。</div>';
        }
        
        console.log('[System] 日志监听已停止');
    }

    // 处理日志事件
    // ws-client.js 传递完整消息: {event: 'log', channel: 'system', data: {timestamp, level, message}}
    function handleLogEvent(msg) {
        if (msg && msg.event === 'log' && msg.data) {
            const d = msg.data;
            logLines.push({
                timestamp: d.timestamp || '',
                level: d.level || 'INFO',
                message: d.message || ''
            });
            
            // 限制日志行数
            if (logLines.length > MAX_LOG_LINES * 2) {
                logLines = logLines.slice(-MAX_LOG_LINES);
            }
            
            // 如果日志 Tab 可见，重新渲染
            const logsTab = document.getElementById('tab-logs');
            if (logsTab && logsTab.classList.contains('active')) {
                renderLogs();
            }
        }
    }

    // 连接/断开日志
    window.connectLogs = async function() {
        if (logsConnected) {
            stopLogWatch();
        } else {
            startLogWatch();
        }
    };

    // 供页面/Tab 切换等场景主动停止日志推送（离开日志页 = 退订 logs 频道）
    window.stopLogWatch = stopLogWatch;

    // 导出日志
    window.exportLogs = async function() {
        const daysSelect = document.getElementById('log-export-days');
        const days = daysSelect ? parseInt(daysSelect.value, 10) : 7;
        
        try {
            // 使用 fetch API 下载文件（携带认证头，修复 bug 5.2：鉴权开启时导出 401）
            const token = localStorage.getItem('crescent-auth-token') || '';
            const response = await fetch(`/api/system/logs/export?days=${days}`, {
                headers: token ? { 'Authorization': `Bearer ${token}` } : {},
            });
            if (!response.ok) {
                const msg = window.extractApiError
                    ? await window.extractApiError(response, `HTTP error! status: ${response.status}`)
                    : `HTTP error! status: ${response.status}`;
                throw new Error(msg);
            }
            
            // 获取文件名
            const contentDisposition = response.headers.get('content-disposition');
            let filename = `crescent_logs_${days}days.txt`;
            if (contentDisposition) {
                const match = contentDisposition.match(/filename="?(.+?)"?$/);
                if (match) {
                    filename = match[1];
                }
            }
            
            // 创建下载链接
            const blob = await response.blob();
            const url = window.URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            window.URL.revokeObjectURL(url);
            document.body.removeChild(a);
            
            console.log('[System] 日志导出成功:', filename);
        } catch (e) {
            console.error('[System] 导出日志失败:', e);
            alert('导出日志失败: ' + e.message);
        }
    };

    // ===== 版本与更新 =====
    let updatePollTimer = null;

    async function loadUpdateInfo() {
        const resultEl = document.getElementById('update-check-result');
        try {
            const data = await API.get('/api/system/update/check');
            renderUpdateCheck(data);
        } catch (e) {
            const verEl = document.getElementById('update-version');
            if (verEl) verEl.textContent = '版本 —';
            if (resultEl) resultEl.textContent = `自动更新不可用：${e.message}`;
        }
    }

    function renderUpdateCheck(data) {
        const verEl = document.getElementById('update-version');
        const commitEl = document.getElementById('update-commit');
        const resultEl = document.getElementById('update-check-result');
        const applyBtn = document.getElementById('btn-apply-update');
        const commitsEl = document.getElementById('update-commits');

        if (verEl) verEl.textContent = `版本 v${data.current_version}`;
        if (commitEl) commitEl.textContent = `commit ${data.commit || '—'}`;

        if (data.behind > 0) {
            if (resultEl) {
                resultEl.textContent = `有 ${data.behind} 个新提交可更新（远程 ${data.remote_commit}）`;
            }
            if (applyBtn) applyBtn.style.display = '';
        } else {
            if (resultEl) resultEl.textContent = '已是最新版本';
            if (applyBtn) applyBtn.style.display = 'none';
        }

        if (commitsEl) {
            commitsEl.innerHTML = (data.commits || []).map(c => `
                <div style="font-size:12px;color:var(--text-muted)">
                    <code>${escapeHtml(c.hash)}</code> ${escapeHtml(c.subject)}
                    <span style="opacity:0.7">（${escapeHtml(c.date)}）</span>
                </div>`).join('');
        }
    }

    function setUpdateStatus(text, cls) {
        const resultEl = document.getElementById('update-check-result');
        if (resultEl) {
            resultEl.textContent = text;
            // 语义色：执行中黄 / 成功绿 / 失败红，与系统页状态色约定一致
            resultEl.style.color = cls === 'ok' ? 'var(--success, #16a34a)'
                : cls === 'error' ? 'var(--danger, #dc2626)'
                : cls === 'busy' ? 'var(--warning, #d97706)' : '';
        }
    }

    window.checkUpdate = async function() {
        const btn = document.getElementById('btn-check-update');
        if (btn) btn.disabled = true;
        setUpdateStatus('正在检查更新...', 'busy');
        await loadUpdateInfo();
        if (btn) btn.disabled = false;
    };

    window.applyUpdate = async function() {
        const applyBtn = document.getElementById('btn-apply-update');
        if (applyBtn) applyBtn.disabled = true;
        if (!(await showConfirmModal('确定立即更新？应用将自动重启，期间服务短暂不可用。'))) {
            if (applyBtn) applyBtn.disabled = false;
            return;
        }
        try {
            await API.post('/api/system/update/apply', {});
            setUpdateStatus('正在更新：拉取完成，应用重启中（依赖同步需要一些时间）...', 'busy');
            startUpdatePolling();
        } catch (e) {
            setUpdateStatus(`更新启动失败：${e.message}`, 'error');
            if (applyBtn) applyBtn.disabled = false;
        }
    };

    // 更新轮询：重启窗口内服务失联是预期状态，按「失联 → 恢复 → 读状态」判定结果
    function startUpdatePolling() {
        const startedAt = Date.now();
        const TIMEOUT_MS = 5 * 60 * 1000;
        let failures = 0;
        if (updatePollTimer) clearInterval(updatePollTimer);

        updatePollTimer = setInterval(async () => {
            if (Date.now() - startedAt > TIMEOUT_MS) {
                clearInterval(updatePollTimer);
                updatePollTimer = null;
                setUpdateStatus('更新超时：应用长时间未恢复，请查看 logs/update_worker.log', 'error');
                return;
            }
            let state = null;
            try {
                state = await API.get('/api/system/update/status');
                failures = 0;
            } catch (e) {
                failures++;
                if (failures % 5 === 1) setUpdateStatus('应用重启中，请稍候...', 'busy');
                return;
            }
            const phase = state.phase;
            if (phase === 'done') {
                clearInterval(updatePollTimer);
                updatePollTimer = null;
                setUpdateStatus('更新完成！页面即将刷新以加载新版本。', 'ok');
                setTimeout(() => window.location.reload(), 2000);
            } else if (phase === 'failed') {
                clearInterval(updatePollTimer);
                updatePollTimer = null;
                setUpdateStatus(state.rolled_back
                    ? `更新失败，已自动回滚到旧版本：${state.error || ''}`
                    : `更新失败：${state.error || ''}`, 'error');
                const applyBtn = document.getElementById('btn-apply-update');
                if (applyBtn) applyBtn.disabled = false;
            } else if (phase === 'pulling') {
                setUpdateStatus('正在拉取更新...', 'busy');
            } else if (phase === 'restarting') {
                setUpdateStatus('代码已更新，正在同步依赖并重启...', 'busy');
            }
        }, 2000);
    }

    // 页面加载时若上次更新中断，提示恢复结果
    async function checkLastUpdateState() {
        try {
            const state = await API.get('/api/system/update/status');
            if (state.phase === 'failed' && state.rolled_back && state.updated_at
                && Date.now() / 1000 - state.updated_at < 300) {
                setUpdateStatus(`上次更新失败已回滚：${state.error || ''}`, 'error');
            }
        } catch (e) { /* 忽略 */ }
    }

    // ===== 部署环境自检 =====
    const ENV_LEVEL_STYLE = {
        ok: { color: 'var(--success)', label: '正常' },
        info: { color: 'var(--text-muted)', label: '提示' },
        warning: { color: 'var(--warning)', label: '注意' },
        error: { color: 'var(--danger)', label: '异常' },
    };

    async function loadEnvChecks() {
        const box = document.getElementById('env-checks');
        if (!box) return;
        try {
            const data = await API.get('/api/system/env');
            renderEnvChecks(data);
        } catch (e) {
            box.replaceChildren();
            const line = document.createElement('div');
            line.className = 'text-muted';
            line.style.fontSize = '12px';
            line.textContent = `部署环境自检不可用：${e.message}`;
            box.appendChild(line);
        }
    }

    // 只展示需要注意的项（warning/error）；全部正常时给一行简短结论
    function renderEnvChecks(data) {
        const box = document.getElementById('env-checks');
        if (!box) return;
        box.replaceChildren();
        const problems = (data.checks || []).filter(
            c => c.level === 'warning' || c.level === 'error'
        );
        if (!problems.length) {
            const ok = document.createElement('div');
            ok.className = 'text-muted';
            ok.style.fontSize = '12px';
            ok.textContent = '✓ 部署环境检查通过';
            box.appendChild(ok);
            return;
        }
        problems.forEach(c => {
            const style = ENV_LEVEL_STYLE[c.level] || ENV_LEVEL_STYLE.info;
            const row = document.createElement('div');
            row.style.cssText = `font-size:12px;margin-top:6px;padding-left:8px;`
                + `border-left:3px solid ${style.color}`;
            const msg = document.createElement('div');
            msg.style.color = style.color;
            msg.textContent = `[${style.label}] ${c.message}`;
            row.appendChild(msg);
            if (c.hint) {
                const hint = document.createElement('div');
                hint.className = 'text-muted';
                hint.style.marginTop = '2px';
                hint.textContent = `建议：${c.hint}`;
                row.appendChild(hint);
            }
            box.appendChild(row);
        });
    }

    // ===== 操作 =====
    window.cancelTask = async function(taskId) {
        if (!(await showConfirmModal(`确定取消任务 ${taskId.substring(0, 8)}？`))) return;
        try {
            await API.post(`/api/tasks/${taskId}/cancel`);
            loadTaskQueue();
            loadOverview();
        } catch (e) {
            console.error('[System] 取消任务失败:', e);
        }
    };

    // ===== 定时刷新 =====
    let refreshInterval;

    function startRefresh() {
        refreshInterval = setInterval(() => {
            loadOverview();
            loadTaskQueue();
        }, 5000);
    }

    // ===== 页面离开/隐藏时停止日志监听 =====
    function setupPageLeaveCleanup() {
        // 页面隐藏（切换 Tab、最小化）时暂停日志推送
        document.addEventListener('visibilitychange', () => {
            if (document.hidden && logsConnected) {
                console.log('[System] 页面隐藏，暂停日志推送');
                stopLogWatch();
            }
        });
        // 页面关闭/导航离开时断开
        window.addEventListener('beforeunload', () => {
            if (logsConnected) {
                stopLogWatch();
            }
        });
    }

    // ===== 初始化 =====
    function init() {
        document.getElementById('btn-connect-logs')?.addEventListener('click', window.connectLogs);
        document.getElementById('btn-export-logs')?.addEventListener('click', window.exportLogs);
        document.getElementById('btn-check-update')?.addEventListener('click', window.checkUpdate);
        document.getElementById('btn-apply-update')?.addEventListener('click', window.applyUpdate);

        // 任务队列 / LLM 统计表里的按钮走事件委托（数据值只放在 data-* 属性里）
        bindActions('running-tasks-tbody', { 'cancel-task': el => cancelTask(el.dataset.id) });
        bindActions('queued-tasks-tbody', { 'cancel-task': el => cancelTask(el.dataset.id) });
        bindActions('llm-stats-tbody', {
            'llm-purpose': el => openLLMPurposeModal(el.dataset.date, el.dataset.provider),
        });

        loadOverview();
        loadTaskQueue();
        loadLLMStats();
        loadUpdateInfo();
        loadEnvChecks();
        checkLastUpdateState();
        startRefresh();
        setupPageLeaveCleanup();
    }

    document.addEventListener('DOMContentLoaded', init);
})();
