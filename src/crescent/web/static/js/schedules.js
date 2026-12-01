/**
 * schedules.js — 日程页前端逻辑
 * 支持两种任务类型：周期重复(recurring) / 一次性(once)
 */

(function() {
    'use strict';

    const API = window.CrescentAPI;
    let editingScheduleId = null;
    let currentTaskType = 'recurring';
    let allSkills = [];

    // 列表数据与筛选条件（筛选/排序/分页都在服务端做，前端只负责发请求与渲染）
    let allSchedules = [];
    let schedulePage = 1;
    let scheduleTotal = 0;
    const SCHEDULE_PAGE_SIZE = 20;
    const scheduleFilter = { keyword: '', status: 'all', type: 'all' };

    // ===== 加载目标渠道字典（优先后端 /api/config/schedule-channels，新增渠道无需改前端） =====
    async function loadChannels() {
        try {
            const resp = await API.get('/api/config/schedule-channels');
            const list = (resp && resp.channels) || [];
            const sel = document.getElementById('schedule-channel');
            if (!sel || !list.length) return;
            const cur = sel.value;
            sel.innerHTML = list.map(c => `<option value="${escapeHtml(c.value)}">${escapeHtml(c.label)}</option>`).join('');
            if ([...sel.options].some(o => o.value === cur)) sel.value = cur;
        } catch (e) {
            console.log('[Sched] 加载渠道字典失败:', e.message);
        }
    }

    // ===== 加载技能列表 (用于 select，仅支持定时触发的技能可绑定) =====
    async function loadSkills() {
        try {
            allSkills = await API.get('/api/skills');
            const schedulable = allSkills.filter(s => (s.trigger_types || []).includes('scheduled'));
            const sel = document.getElementById('schedule-skill');
            if (sel) {
                sel.innerHTML = '<option value="">不指定 (LLM 自行决定)</option>' +
                    schedulable.map(s => `<option value="${escapeHtml(s.name)}">${escapeHtml(s.title || s.name)}</option>`).join('');
            }
        } catch (e) {
            console.log('[Sched] 加载技能列表失败:', e.message);
        }
    }

    // ===== 加载定时任务（筛选 + 排序 + 分页都在服务端） =====
    async function loadSchedules() {
        const params = new URLSearchParams({
            page: String(schedulePage),
            page_size: String(SCHEDULE_PAGE_SIZE),
        });
        const kw = scheduleFilter.keyword.trim();
        if (kw) params.set('q', kw);
        if (scheduleFilter.status !== 'all') params.set('status', scheduleFilter.status);
        if (scheduleFilter.type !== 'all') params.set('type', scheduleFilter.type);
        try {
            const resp = await API.get('/api/schedules?' + params.toString());
            // 删掉当前页最后一条后会越界，回退到最后一页重拉
            const lastPage = Math.max(1, Math.ceil((resp.total || 0) / (resp.page_size || SCHEDULE_PAGE_SIZE)));
            if (schedulePage > lastPage) {
                schedulePage = lastPage;
                return loadSchedules();
            }
            renderSchedules(resp.items || [], resp);
        } catch (e) {
            console.log('[Sched] 加载失败:', e.message);
            renderSchedules([], { total: 0, page: 1, page_size: SCHEDULE_PAGE_SIZE });
            return false;
        }
    }

    // 筛选条件变化后回到第一页再拉
    function reloadSchedulesFromFirstPage() {
        schedulePage = 1;
        loadSchedules();
    }

    function isScheduleFiltered() {
        return !!scheduleFilter.keyword.trim() || scheduleFilter.status !== 'all' || scheduleFilter.type !== 'all';
    }

    function renderSchedules(schedules, meta) {
        allSchedules = Array.isArray(schedules) ? schedules : [];
        scheduleTotal = (meta && typeof meta.total === 'number') ? meta.total : allSchedules.length;

        const tbody = document.getElementById('schedules-tbody');
        if (!tbody) return;

        const countEl = document.getElementById('schedule-count');
        if (countEl) {
            countEl.textContent = scheduleTotal
                ? (isScheduleFiltered() ? `筛选出 ${scheduleTotal} 个任务` : `共 ${scheduleTotal} 个任务`)
                : '';
        }

        const empty = document.getElementById('schedules-empty');
        if (!allSchedules.length) {
            tbody.innerHTML = '';
            if (empty) {
                empty.classList.remove('hidden');
                const p = empty.querySelector('p');
                if (p) {
                    p.textContent = isScheduleFiltered()
                        ? '没有符合条件的任务，换个关键词或筛选条件试试'
                        : '暂无定时任务，点击右上角新建';
                }
            }
        } else {
            empty?.classList.add('hidden');
            tbody.innerHTML = allSchedules.map(renderScheduleRow).join('');
        }

        renderSchedulePagination(meta);
    }

    // 分页控件（样式与记忆页一致：共 N 条 · 第 x/y 页 + 上一页/下一页）
    function renderSchedulePagination(meta) {
        const el = document.getElementById('schedules-pagination');
        if (!el) return;
        const pageSize = (meta && meta.page_size) || SCHEDULE_PAGE_SIZE;
        const page = (meta && meta.page) || schedulePage;
        const pages = Math.max(1, Math.ceil(scheduleTotal / pageSize));
        if (pages <= 1) {
            el.innerHTML = '';
            el.style.cssText = '';
            return;
        }
        el.style.cssText = 'display:flex;justify-content:space-between;align-items:center;margin-top:10px';
        el.innerHTML = `
            <span style="font-size:12px;color:var(--text-muted)">共 ${scheduleTotal} 条 · 第 ${page}/${pages} 页</span>
            <div style="display:flex;gap:6px">
                <button class="btn btn-secondary btn-sm" ${page <= 1 ? 'disabled' : ''}>‹ 上一页</button>
                <button class="btn btn-secondary btn-sm" ${page >= pages ? 'disabled' : ''}>下一页 ›</button>
            </div>`;
        el.querySelectorAll('button')[0]?.addEventListener('click', () => {
            if (page > 1) { schedulePage = page - 1; loadSchedules(); }
        });
        el.querySelectorAll('button')[1]?.addEventListener('click', () => {
            if (page < pages) { schedulePage = page + 1; loadSchedules(); }
        });
    }

    function renderScheduleRow(s) {
        const id = s.schedule_id || s.id || '';
        const type = s.task_type || 'recurring';
        const isOnce = type === 'once';
        const typeChip = `<span class="status-chip">${isOnce ? '一次性' : '周期重复'}</span>`;

        // 任务列：名称 + 类型徽章，第二行是指导文本预览（悬停看全文）
        const instruction = (s.instruction || '').trim();
        const preview = instruction.length > 60 ? instruction.slice(0, 60) + '…' : instruction;
        const subParts = [];
        if (preview) subParts.push(escapeHtml(preview));
        if (s.skill_name) subParts.push(`建议技能 ${escapeHtml(s.skill_name)}`);
        const sub = subParts.join(' · ') || '—';

        // 触发规则列
        let rule;
        if (isOnce) {
            rule = s.run_at
                ? `${escapeHtml(formatDateTime(s.run_at))}<div class="cell-sub">指定时间</div>`
                : '<div class="cell-sub">未设置时间</div>';
        } else {
            const runsLeft = s.max_runs > 0
                ? ` · 剩余 ${Math.max(0, s.max_runs - (s.trigger_count || 0))}/${s.max_runs} 次` : '';
            rule = `${escapeHtml(describeCron(s.cron_expression || ''))}`
                + `<div class="cell-sub"><code>${escapeHtml(s.cron_expression || '')}</code>${runsLeft}</div>`;
        }

        // 状态列：开关直接切换启用状态；上次执行出错时附一个异常徽章
        const errBadge = s.last_error
            ? `<span class="status-badge status-error" title="${escapeHtml(s.last_error)}">异常</span>` : '';
        const statusCell = `
            <div class="row-inline">
                <label class="toggle" title="${s.enabled !== false ? '点击禁用' : '点击启用'}">
                    <input type="checkbox" data-action="toggle" data-id="${escapeAttr(id)}" ${s.enabled !== false ? 'checked' : ''}>
                    <span class="toggle-slider"></span>
                </label>
                ${errBadge}
            </div>`;

        const nextCell = s.next_run
            ? escapeHtml(formatDateTime(s.next_run))
            : '<span class="cell-sub">—</span>';
        const lastCell = `<div class="cell-main">${s.last_run ? escapeHtml(formatDateTime(s.last_run)) : '从未执行'}</div>`
            + `<div class="cell-sub">已触发 ${s.trigger_count || 0} 次</div>`;

        return `
        <tr data-id="${escapeAttr(id)}">
            <td data-label="任务">
                <div class="cell-main">${escapeHtml(s.name || s.schedule_id || '')} ${typeChip}</div>
                <div class="cell-sub" title="${escapeHtml(instruction)}">${sub}</div>
            </td>
            <td data-label="状态">${statusCell}</td>
            <td data-label="触发规则">${rule}</td>
            <td data-label="下次执行">${nextCell}</td>
            <td data-label="上次执行">${lastCell}</td>
            <td data-label="操作">${renderRowActions(id)}</td>
        </tr>`;
    }

    // 行内操作：编辑 / 立即执行 / 删除（图标按钮，事件委托见 init）
    function renderRowActions(id) {
        const btn = (action, icon, title, extraCls = '') =>
            `<button class="btn-icon-action ${extraCls}" data-action="${action}" data-id="${escapeAttr(id)}" title="${title}" aria-label="${title}">
                <span class="icon icon-sm" aria-hidden="true"><svg viewBox="0 0 24 24"><use href="/static/icons/ui-icons.svg?v=1#icon-${icon}"/></svg></span>
            </button>`;
        return `<div class="row-actions">
            ${btn('edit', 'edit', '编辑')}
            ${btn('trigger', 'play', '立即执行')}
            ${btn('delete', 'delete', '删除', 'btn-icon-danger')}
        </div>`;
    }

    function formatDateTime(iso) {
        try {
            return new Date(iso).toLocaleString('zh-CN', {
                month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'
            });
        } catch { return iso; }
    }

    // ===== 执行记录（一行 = 一次运行；倒序游标分页，见 /api/schedules/runs） =====
    let historyRuns = [];
    let historyCursor = '';
    let historyHasMore = false;
    let historyLoading = false;
    let historyLoaded = false;   // 独立 Tab：首次切过去才拉取，避免白请求
    const HISTORY_PAGE_SIZE = 20;

    // 运行状态 → 中文。执行记录只在任务有结论时写一行，故只有终态
    const HISTORY_STATUS = {
        completed: { label: '完成', cls: 'success' },
        failed: { label: '失败', cls: 'error' },
        cancelled: { label: '已取消', cls: 'stopped' },
        interrupted: { label: '已中断', cls: 'stopped' },
    };

    /**
     * 加载执行记录。reset=true 从头拉第一页，否则按游标续接下一页。
     * @param {boolean} reset
     */
    async function loadHistory(reset = true) {
        if (historyLoading) return;
        if (reset) {
            historyRuns = [];
            historyCursor = '';
        }
        historyLoading = true;
        try {
            const params = new URLSearchParams({ limit: String(HISTORY_PAGE_SIZE) });
            // 游标 = 上一页最后一条的 finished_at（后端只返回严格早于它的记录）
            if (historyCursor) params.set('before', historyCursor);
            const runs = await API.get(`/api/schedules/runs?${params.toString()}`) || [];
            historyRuns = historyRuns.concat(runs);
            historyHasMore = runs.length >= HISTORY_PAGE_SIZE;
            const last = historyRuns[historyRuns.length - 1];
            historyCursor = last ? (last.finished_at || '') : '';
            historyLoaded = true;
            renderHistory();
        } catch (e) {
            console.log('[Sched] 加载执行记录失败:', e.message);
            return false;
        } finally {
            historyLoading = false;
        }
    }

    function renderHistoryRow(run) {
        const meta = HISTORY_STATUS[run.status] || { label: run.status || '-', cls: 'stopped' };
        // 任务名称：优先记录自带的名称（任务被删后仍在），其次当前任务列表，最后退回描述
        const task = allSchedules.find(s => (s.schedule_id || s.id) === run.schedule_id);
        const name = run.schedule_name || (task && task.name) || run.description || '-';
        const taskType = run.task_type || (task ? task.task_type : '');
        const typeLabel = taskType === 'once' ? '一次性' : (taskType ? '周期' : '-');
        const idFull = run.task_id || run.schedule_id || '';
        return `
        <tr>
            <td data-label="触发时间" style="white-space:nowrap">${run.triggered_at ? escapeHtml(formatDateTime(run.triggered_at)) : '-'}</td>
            <td data-label="任务名称" title="${escapeHtml(run.description || '')}">${escapeHtml(name)}</td>
            <td data-label="类型"><span class="status-chip">${escapeHtml(typeLabel)}</span></td>
            <td data-label="耗时">${run.duration_ms != null ? formatDuration(run.duration_ms) : '-'}</td>
            <td data-label="状态"><span class="status-badge status-${meta.cls}">${escapeHtml(meta.label)}</span></td>
            <td data-label="任务 ID">${idFull
                ? `<code class="copy-id" data-id="${escapeHtml(idFull)}" title="${escapeHtml(idFull)}（点击复制）">${escapeHtml(idFull.substring(0, 8))}…</code>`
                : '-'}</td>
        </tr>`;
    }

    function formatDuration(ms) {
        if (!(ms >= 0)) return '-';
        if (ms < 1000) return `${ms}ms`;
        const s = ms / 1000;
        if (s < 60) return `${s.toFixed(1)}s`;
        return `${Math.floor(s / 60)}分${Math.round(s % 60)}秒`;
    }

    function renderHistory() {
        const tbody = document.getElementById('schedule-history-tbody');
        if (!tbody) return;

        if (!historyRuns.length) {
            tbody.innerHTML = '<tr><td colspan="6" class="empty-state">暂无执行记录</td></tr>';
        } else {
            tbody.innerHTML = historyRuns.map(renderHistoryRow).join('');
        }
        document.getElementById('history-more-wrap')?.classList.toggle('hidden', !historyHasMore);
    }

    // ===== 任务类型切换 =====
    function switchTaskType(type) {
        currentTaskType = type;
        // 更新按钮样式
        document.querySelectorAll('#task-type-group .type-btn').forEach(btn => {
            btn.classList.toggle('active', btn.dataset.type === type);
        });
        // 显隐字段
        const cronField = document.getElementById('field-cron');
        const runAtField = document.getElementById('field-run-at');
        const runAtLabel = document.getElementById('run-at-label');
        const runAtHint = document.getElementById('run-at-hint');

        if (type === 'recurring') {
            cronField?.classList.remove('hidden');
            runAtField?.classList.add('hidden');
            // 触发 cron 预览
            previewCronRuns();
        } else if (type === 'once') {
            cronField?.classList.add('hidden');
            runAtField?.classList.remove('hidden');
            if (runAtLabel) runAtLabel.textContent = '执行时间';
            if (runAtHint) runAtHint.textContent = '到达指定时间后自动执行一次，完成后任务自动禁用。';
        }
    }

    // ===== 模态框 =====
    function openModal(schedule = null) {
        const modal = document.getElementById('schedule-modal');
        const title = document.getElementById('schedule-modal-title');
        if (!modal) return;

        editingScheduleId = schedule?.schedule_id || null;
        if (title) title.textContent = schedule ? '编辑任务' : '新建任务';

        if (schedule) {
            document.getElementById('schedule-gen-panel')?.classList.add('hidden');
            document.getElementById('schedule-name').value = schedule.name || '';
            document.getElementById('schedule-instruction').value = schedule.instruction || '';
            document.getElementById('schedule-cron').value = schedule.cron_expression || '';
            document.getElementById('schedule-max-runs').value = schedule.max_runs || 0;
            const skillSel = document.getElementById('schedule-skill');
            if (skillSel && schedule.skill_name) {
                // 已绑定的技能若不再支持定时触发，保留为禁用选项提示用户重选
                if (![...skillSel.options].some(o => o.value === schedule.skill_name)) {
                    const opt = document.createElement('option');
                    opt.value = schedule.skill_name;
                    opt.textContent = schedule.skill_name + ' (不支持定时触发)';
                    opt.disabled = true;
                    skillSel.appendChild(opt);
                }
            }
            if (skillSel) skillSel.value = schedule.skill_name || '';
            document.getElementById('schedule-channel').value = schedule.target_channel || 'auto';
            document.getElementById('schedule-enabled').checked = schedule.enabled !== false;

            // 设置 run_at (转换为 datetime-local 格式)
            // API 返回的是 naive datetime ISO 字符串（如 "2026-07-05T22:00:00"）
            // datetime-local 输入框期望 "YYYY-MM-DDTHH:mm" 格式
            const runAtInput = document.getElementById('schedule-run-at');
            if (runAtInput && schedule.run_at) {
                try {
                    // 直接截取前 16 位："2026-07-05T22:00:00" -> "2026-07-05T22:00"
                    runAtInput.value = schedule.run_at.slice(0, 16);
                } catch { runAtInput.value = ''; }
            } else if (runAtInput) {
                runAtInput.value = '';
            }

            switchTaskType(schedule.task_type || 'recurring');
        } else {
            document.getElementById('schedule-gen-panel')?.classList.remove('hidden');
            const genDescEl = document.getElementById('schedule-gen-desc');
            if (genDescEl) genDescEl.value = '';
            document.getElementById('schedule-name').value = '';
            document.getElementById('schedule-instruction').value = '';
            document.getElementById('schedule-cron').value = '';
            document.getElementById('schedule-max-runs').value = 0;
            document.getElementById('schedule-skill').value = '';
            document.getElementById('schedule-channel').value = 'auto';
            document.getElementById('schedule-enabled').checked = true;
            const runAtInput = document.getElementById('schedule-run-at');
            if (runAtInput) runAtInput.value = '';
            switchTaskType('recurring');
        }

        modal.classList.remove('hidden');
    }

    async function saveSchedule() {
        const nameEl = document.getElementById('schedule-name');
        const instructionEl = document.getElementById('schedule-instruction');
        const name = nameEl?.value.trim();
        const instruction = instructionEl?.value.trim();

        if (!name) {
            showToast('请输入任务名称', 'error');
            nameEl?.focus();
            return;
        }
        if (!instruction) {
            showToast('请输入指导文本', 'error');
            instructionEl?.focus();
            return;
        }

        // 构建 run_at
        // datetime-local 输入框的值是 "YYYY-MM-DDTHH:mm" 格式（本地时间）
        // 我们需要将其转为 naive datetime ISO 字符串（不带时区信息）
        let runAt = null;
        const runAtVal = document.getElementById('schedule-run-at')?.value;
        if (runAtVal) {
            // 直接补充 ":00" 秒数，保持为本地时间的 ISO 字符串
            runAt = runAtVal + ':00';
        }

        // 一次性任务必须设置 run_at，否则任务永不触发（修复 bug 3.5）
        if (currentTaskType === 'once' && !runAt) {
            showToast('一次性任务必须设置执行时间', 'error');
            return;
        }
        // 周期任务必须填写 cron 表达式
        if (currentTaskType === 'recurring' && !(document.getElementById('schedule-cron')?.value || '').trim()) {
            showToast('周期任务必须填写 cron 表达式', 'error');
            return;
        }

        const data = {
            name,
            task_type: currentTaskType,
            instruction,
            cron_expression: currentTaskType === 'recurring' ? (document.getElementById('schedule-cron')?.value || '') : '',
            run_at: currentTaskType === 'once' ? runAt : null,
            max_runs: currentTaskType === 'recurring' ? parseInt(document.getElementById('schedule-max-runs')?.value || '0') : 0,
            skill_name: document.getElementById('schedule-skill')?.value || '',
            target_channel: document.getElementById('schedule-channel')?.value || 'auto',
            enabled: document.getElementById('schedule-enabled')?.checked ?? true,
        };

        try {
            if (editingScheduleId) {
                await API.put(`/api/schedules/${editingScheduleId}`, data);
                showToast('任务已更新');
            } else {
                await API.post('/api/schedules', data);
                showToast('任务已创建');
            }
            document.getElementById('schedule-modal')?.classList.add('hidden');
            loadSchedules();
            loadHistory();
        } catch (e) {
            showToast('保存失败: ' + e.message, 'error');
        }
    }

    window.editSchedule = function(id) {
        // 分页后列表只有当前页，直接复用已加载的数据；找不到时别静默开新建弹窗
        const task = allSchedules.find(s => (s.schedule_id || s.id) === id);
        if (task) {
            openModal(task);
            return;
        }
        showToast('该任务不在当前页，请翻页或清空筛选后重试', 'error');
    };

    window.triggerSchedule = async function(id) {
        try {
            await API.post(`/api/schedules/${id}/trigger`);
            showToast('已触发执行');
            setTimeout(() => { loadSchedules(); loadHistory(); }, 1000);
        } catch (e) {
            showToast('触发失败: ' + e.message, 'error');
        }
    };

    window.deleteSchedule = async function(id) {
        if (!(await showConfirmModal('确定删除此任务？'))) return;
        try {
            await API.delete(`/api/schedules/${id}`);
            showToast('任务已删除');
            loadSchedules();
            loadHistory();
        } catch (e) {
            showToast('删除失败: ' + e.message, 'error');
        }
    };

    // 快捷启停（修复 bug 3.9：后端 toggle 端点此前无前端入口）
    window.toggleSchedule = async function(id) {
        try {
            await API.put(`/api/schedules/${id}/toggle`);
            showToast('任务状态已切换');
        } catch (e) {
            showToast('切换失败: ' + e.message, 'error');
        }
        // 成功与否都重载：失败时把开关回滚成真实状态
        loadSchedules();
    };

    // 复制任务 ID（历史表里点 ID 触发）
    function copyTaskId(id) {
        if (!id) return;
        if (!navigator.clipboard) {
            showToast(id, 'success');
            return;
        }
        navigator.clipboard.writeText(id).then(
            () => showToast(`已复制: ${id}`, 'success'),
            () => showToast('复制失败，请手动选择文本', 'error'),
        );
    }

    // ===== AI 生成定时任务草稿（入口位于新建任务弹窗顶部，生成后自动填充表单） =====
    async function generateSchedule() {
        const descEl = document.getElementById('schedule-gen-desc');
        const btn = document.getElementById('btn-generate-schedule');
        const description = (descEl?.value || '').trim();
        if (!description) {
            showToast('请先输入定时任务描述', 'error');
            descEl?.focus();
            return;
        }
        if (btn) { btn.disabled = true; btn.textContent = '生成中...'; }
        try {
            const res = await API.post('/api/schedules/generate', { description });
            if (res && res.name) {
                const setVal = (id, val) => { const el = document.getElementById(id); if (el) el.value = val ?? ''; };
                setVal('schedule-name', res.name);
                switchTaskType(res.task_type === 'once' ? 'once' : 'recurring');
                setVal('schedule-cron', res.cron_expression || '');
                setVal('schedule-max-runs', res.max_runs ?? 0);
                setVal('schedule-instruction', res.instruction || '');
                // 仅当生成的技能在下拉选项中存在时才选中
                const skillSel = document.getElementById('schedule-skill');
                if (skillSel) {
                    skillSel.value = res.skill_name && [...skillSel.options].some(o => o.value === res.skill_name)
                        ? res.skill_name : '';
                }
                const runAtInput = document.getElementById('schedule-run-at');
                if (runAtInput) runAtInput.value = res.run_at ? res.run_at.slice(0, 16) : '';
                // 触发 cron 输入事件以联动描述与未来执行时间预览
                const cronInput = document.getElementById('schedule-cron');
                if (res.task_type !== 'once' && cronInput && cronInput.value.trim()) {
                    cronInput.dispatchEvent(new Event('input'));
                }
                showToast(res.message || '生成成功，请检查各项配置后保存');
            } else {
                showToast((res && res.error) || '生成失败', 'error');
            }
        } catch (e) {
            showToast('生成失败: ' + e.message, 'error');
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = '生成'; }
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

    // ===== Cron 描述 =====
    function describeCron(expr) {
        const parts = expr.split(/\s+/);
        if (parts.length !== 5) return '格式不正确（需要 5 个字段）';
        const [min, hour, dom, mon, dow] = parts;
        const everyDay = dom === '*' && mon === '*' && (dow === '*' || dow === '?');
        // 间隔型（如 */30 * * * *）：直接说「每 30 分钟」，不要拼成「每天 *:*/30」
        const everyMin = /^\*\/(\d+)$/.test(min) ? Number(min.slice(2)) : 0;
        if (everyMin > 0 && everyDay) {
            return hour === '*' ? `每 ${everyMin} 分钟`
                : (/^\d+$/.test(hour) ? `每小时的第 ${everyMin} 分钟` : '自定义周期');
        }
        if (!/^\d+$/.test(min)) return '自定义周期';
        const minute = min.padStart(2, '0');
        if (everyDay) return /^\d+$/.test(hour) ? `每天 ${Number(hour)}:${minute}` : '自定义周期';
        if (dow !== '*' && dow !== '?') {
            const days = ['日', '一', '二', '三', '四', '五', '六'];
            const dayNames = { SUN: 0, MON: 1, TUE: 2, WED: 3, THU: 4, FRI: 5, SAT: 6 };
            const dows = dow.split(',');
            const names = dows.map(d => {
                if (/^\d+$/.test(d)) return days[parseInt(d, 10) % 7] || d;
                const upper = String(d).toUpperCase();
                if (dayNames[upper] != null) return days[dayNames[upper]];
                if (d === '*') return '每天';
                if (d.startsWith('*/') && /^\d+$/.test(d.slice(2))) return `每${d.slice(2)}天`;
                return d;
            });
            const time = /^\d+$/.test(hour) ? `${Number(hour)}:${minute}` : null;
            return time ? `每周${names.join('、')} ${time}` : '自定义周期';
        }
        const time = /^\d+$/.test(hour) ? `${Number(hour)}:${minute}` : null;
        return time ? `每月 ${dom} 日 ${time}` : '自定义周期';
    }

    // ===== Cron 未来执行时间预览 =====
    async function previewCronRuns() {
        const cronInput = document.getElementById('schedule-cron');
        const previewDiv = document.getElementById('cron-preview-runs');
        if (!cronInput || !previewDiv) return;

        const val = cronInput.value.trim();
        if (!val || val.split(/\s+/).length !== 5) {
            previewDiv.classList.add('hidden');
            return;
        }

        try {
            const result = await API.post(
                `/api/schedules/preview-cron?cron_expression=${encodeURIComponent(val)}&count=5`
            );

            if (result.runs && result.runs.length > 0) {
                const runsHtml = result.runs.map((run, idx) => {
                    const formatted = formatDateTime(run);
                    return `<div style="font-size:12px;color:var(--text-secondary);padding:4px 0">${idx + 1}. ${formatted}</div>`;
                }).join('');

                previewDiv.innerHTML = `
                    <div style="margin-top:8px;padding:8px;background:var(--bg-secondary);border-radius:var(--radius-sm)">
                        <div style="font-size:12px;font-weight:600;color:var(--text-primary);margin-bottom:4px">未来 5 次执行时间：</div>
                        ${runsHtml}
                    </div>
                `;
                previewDiv.classList.remove('hidden');
            } else {
                previewDiv.classList.add('hidden');
            }
        } catch (e) {
            console.log('[Sched] Cron 预览失败:', e.message);
            // 非法表达式给出反馈，而非静默隐藏（修复 bug 3.10）
            previewDiv.innerHTML = '<div style="margin-top:8px;padding:8px;background:var(--bg-secondary);border-radius:var(--radius-sm);color:var(--danger)">无法预览：cron 表达式无效</div>';
            previewDiv.classList.remove('hidden');
        }
    }

    // ===== 初始化 =====
    function init() {
        document.getElementById('btn-new-schedule')?.addEventListener('click', () => openModal());
        document.getElementById('btn-save-schedule')?.addEventListener('click', saveSchedule);
        document.getElementById('btn-generate-schedule')?.addEventListener('click', generateSchedule);

        // 任务类型切换
        document.querySelectorAll('#task-type-group .type-btn').forEach(btn => {
            btn.addEventListener('click', () => switchTaskType(btn.dataset.type));
        });

        // 列表行的操作按钮（事件委托：行内按钮随列表重绘，逐行绑定会失效）
        document.getElementById('schedules-tbody')?.addEventListener('click', e => {
            const btn = e.target.closest('[data-action]');
            if (!btn || !btn.dataset.id) return;
            const action = btn.dataset.action;
            if (action === 'edit') editSchedule(btn.dataset.id);
            else if (action === 'trigger') triggerSchedule(btn.dataset.id);
            else if (action === 'delete') deleteSchedule(btn.dataset.id);
        });
        // 启用/禁用开关走 change（click 会在 input 更新前触发）
        document.getElementById('schedules-tbody')?.addEventListener('change', e => {
            const input = e.target.closest('input[data-action="toggle"]');
            if (input && input.dataset.id) toggleSchedule(input.dataset.id);
        });

        // 历史表里点击任务 ID 复制
        document.getElementById('schedule-history-tbody')?.addEventListener('click', e => {
            const code = e.target.closest('.copy-id');
            if (code) copyTaskId(code.dataset.id);
        });

        // 执行记录：独立 Tab 首次切入才拉取；「刷新」重拉第一页；「加载更多」按游标续接
        document.getElementById('history-more')?.addEventListener('click', () => loadHistory(false));
        // 刷新按钮：任务列表按当前筛选/页码重查；执行记录重查第一页
        window.bindRefreshButton('schedules-refresh', loadSchedules);
        window.bindRefreshButton('history-refresh', () => loadHistory(true));
        document.querySelector('.tab-btn[data-tab="runs"]')?.addEventListener('click', () => {
            if (!historyLoaded) loadHistory(true);
        });

        // 搜索（防抖）+ 筛选
        const searchInput = document.getElementById('schedule-search');
        if (searchInput) {
            let searchTimer = null;
            searchInput.addEventListener('input', () => {
                clearTimeout(searchTimer);
                searchTimer = setTimeout(() => {
                    scheduleFilter.keyword = searchInput.value || '';
                    reloadSchedulesFromFirstPage();
                }, 150);
            });
        }
        document.querySelectorAll('#schedules-toolbar .filter-chip').forEach(chip => {
            chip.addEventListener('click', () => {
                const group = chip.dataset.group;
                if (!group) return;
                document.querySelectorAll(`#schedules-toolbar .filter-chip[data-group="${cssEscape(group)}"]`)
                    .forEach(c => c.classList.toggle('active', c === chip));
                scheduleFilter[group] = chip.dataset.value;
                reloadSchedulesFromFirstPage();
            });
        });

        // Cron 预览
        const cronInput = document.getElementById('schedule-cron');
        if (cronInput) {
            let debounceTimer = null;
            cronInput.addEventListener('input', () => {
                const preview = document.getElementById('cron-preview');
                if (!preview) return;
                const val = cronInput.value.trim();
                if (val) {
                    preview.classList.remove('hidden');
                    preview.querySelector('.human-readable').textContent = describeCron(val);
                    
                    // 防抖调用未来执行时间预览
                    clearTimeout(debounceTimer);
                    debounceTimer = setTimeout(() => {
                        previewCronRuns();
                    }, 500);
                } else {
                    preview.classList.add('hidden');
                    const previewRuns = document.getElementById('cron-preview-runs');
                    if (previewRuns) previewRuns.classList.add('hidden');
                }
            });
        }

        loadChannels();
        loadSkills();
        loadSchedules();
        // 执行记录在切到它自己的 Tab 时再拉（见上方 tab-btn 监听）
    }

    document.addEventListener('DOMContentLoaded', init);
})();
