/**
 * knowledge.js — 知识库管理页前端逻辑
 * 集合概览 / 文档管理（上传/URL/文本摄入、删除、重建）/ 检索测试
 */

(function() {
    'use strict';

    const API = window.CrescentAPI;
    let currentCollection = '';
    let busy = false;

    function authHeaders() {
        const token = localStorage.getItem('crescent-auth-token');
        return token ? { 'Authorization': `Bearer ${token}` } : {};
    }

    function escapeHtml(s) {
        return String(s || '').replace(/[&<>"']/g, c => (
            { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
        ));
    }

    function toast(msg, isError = false) {
        // 复用全局通知（若存在），否则 alert
        if (window.showNotification) {
            window.showNotification(msg, isError ? 'error' : 'success');
        } else {
            alert(msg);
        }
    }

    async function parseError(e) {
        // fetch !ok 时尝试读取 FastAPI detail
        return e && e.message ? e.message : String(e);
    }

    // ===== 集合加载 =====
    function setKbActionsEnabled(v) {
        document.querySelectorAll('.kb-action').forEach(el => {
            if (el.tagName === 'LABEL') {
                el.style.pointerEvents = v ? 'auto' : 'none';
                el.style.opacity = v ? '' : '0.5';
                const input = el.querySelector('input');
                if (input) input.disabled = !v;
            } else {
                el.disabled = !v;
            }
        });
        // 导入下拉按钮
        const importToggle = document.getElementById('btn-kb-import-toggle');
        if (importToggle) importToggle.disabled = !v;
        const delBtn = document.getElementById('btn-kb-delete-collection');
        if (delBtn) delBtn.disabled = !v;
    }

    function renderEmptyCollections(msg) {
        const select = document.getElementById('kb-collection');
        select.innerHTML = '<option value="">暂无知识库</option>';
        select.disabled = true;
        currentCollection = '';
        document.getElementById('kb-stats').textContent = '';
        // 空集合提示也置于表格内
        document.getElementById('kb-doc-tbody').innerHTML =
            `<tr><td colspan="7" class="empty-state">${escapeHtml(msg || '暂无知识库，点击工具栏「＋ 知识库」创建')}</td></tr>`;
        document.getElementById('kb-search-results').innerHTML =
            '<div class="empty-state">暂无知识库，无法检索</div>';
        setKbActionsEnabled(false);
    }

    async function loadCollections() {
        const select = document.getElementById('kb-collection');
        try {
            const data = await API.get('/api/knowledge/collections');
            const collections = data.collections || [];
            const names = collections.map(c => c.collection);
            if (!names.length) {
                renderEmptyCollections();
                return;
            }
            select.disabled = false;
            select.innerHTML = names.map(n =>
                `<option value="${escapeHtml(n)}">${escapeHtml(n)}</option>`).join('');
            if (!currentCollection || !names.includes(currentCollection)) {
                currentCollection = names[0];
            }
            select.value = currentCollection;
            setKbActionsEnabled(true);
            renderStats(collections);
        } catch (e) {
            console.warn('[Knowledge] 加载集合失败:', e);
            renderEmptyCollections(`加载失败: ${await parseError(e)}`);
            return false;
        }
    }

    function renderStats(collections) {
        const el = document.getElementById('kb-stats');
        const c = collections.find(x => x.collection === currentCollection);
        if (!c) { el.textContent = ''; return; }
        el.textContent =
            `文档 ${c.doc_count} | 分块 ${c.chunk_count} | 向量 ${c.vector_count}` +
            (c.embed_model ? ` | 模型 ${c.embed_model}` : '');
    }

    // ===== 文档列表（分页 + 表格展示，样式复用 .data-table） =====
    const DOC_PAGE_SIZE = 20;
    let docPage = 1;
    let docTotal = 0;

    function fmtTime(iso) {
        if (!iso) return '-';
        const d = new Date(iso);
        return isNaN(d) ? iso : d.toLocaleString('zh-CN', { hour12: false });
    }

    function statusBadge(d) {
        return {
            ready: `<span class="status-chip status-chip-success">就绪</span>`,
            embedding: `<span class="status-chip status-chip-warning">向量化中</span>`,
            failed: `<span class="status-chip status-chip-danger" title="${escapeHtml(d.error || '')}">失败</span>`,
            pending: `<span class="status-chip">待处理</span>`,
        }[d.status] || `<span class="status-chip">${escapeHtml(d.status)}</span>`;
    }

    function renderDocRow(d) {
        // 内容预览：独立一列，最多展示 15 字
        const pv = d.preview || '';
        const preview = pv.length > 15 ? pv.slice(0, 15) + '…' : pv;
        return `
        <tr data-id="${escapeHtml(d.doc_id)}">
            <td style="font-weight:600;color:var(--text);max-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(d.title || '')}">${escapeHtml(d.title || '(无标题)')}</td>
            <td style="color:var(--text-muted);max-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(pv)}">${preview ? escapeHtml(preview) : '-'}</td>
            <td>${d.chunk_count || 0}</td>
            <td><span class="status-chip">${escapeHtml(d.source_type)}</span></td>
            <td>${statusBadge(d)}</td>
            <td style="white-space:nowrap">${fmtTime(d.created_at)}</td>
            <td style="white-space:nowrap">
                <button class="btn btn-secondary btn-sm kb-detail" data-id="${escapeHtml(d.doc_id)}" title="查看详情">详情</button>
                <button class="btn btn-danger btn-sm kb-del" data-id="${escapeHtml(d.doc_id)}" title="删除文档">删除</button>
            </td>
        </tr>`;
    }

    function renderDocPager(data) {
        const pager = document.getElementById('kb-doc-pagination');
        const totalPages = Math.max(1, Math.ceil(data.total / data.page_size));
        pager.innerHTML = `
            <span style="font-size:12px;color:var(--text-muted)">共 ${data.total} 篇 · 第 ${data.page}/${totalPages} 页</span>
            <div style="display:flex;gap:6px">
                <button class="btn btn-secondary btn-sm" id="kb-doc-prev" ${data.page <= 1 ? 'disabled' : ''}>‹ 上一页</button>
                <button class="btn btn-secondary btn-sm" id="kb-doc-next" ${data.page >= totalPages ? 'disabled' : ''}>下一页 ›</button>
            </div>`;
        document.getElementById('kb-doc-prev').onclick = () => loadDocuments(docPage - 1);
        document.getElementById('kb-doc-next').onclick = () => loadDocuments(docPage + 1);
    }

    async function loadDocuments(page = 1) {
        const tbody = document.getElementById('kb-doc-tbody');
        const pager = document.getElementById('kb-doc-pagination');
        docPage = Math.max(1, page);
        try {
            const data = await API.get(
                `/api/knowledge/documents?collection=${encodeURIComponent(currentCollection)}&page=${docPage}&page_size=${DOC_PAGE_SIZE}`,
            );
            docTotal = data.total || 0;
            if (!docTotal) {
                tbody.innerHTML = '<tr><td colspan="7" class="empty-state">当前集合暂无文档，点击右上角摄入</td></tr>';
                pager.innerHTML = '';
                return;
            }
            if (!data.items.length && docPage > 1) { loadDocuments(1); return; }
            tbody.innerHTML = data.items.map(renderDocRow).join('');
            renderDocPager(data);
        } catch (e) {
            pager.innerHTML = '';
            tbody.innerHTML = `<tr><td colspan="7" class="empty-state">加载失败: ${escapeHtml(await parseError(e))}</td></tr>`;
            return false;
        }
    }

    // ===== 文档详情模态框 =====
    async function showDocDetail(docId) {
        const modal = document.getElementById('kb-doc-detail-modal');
        const metaEl = document.getElementById('kb-doc-detail-meta');
        const body = document.getElementById('kb-doc-detail-body');
        modal.classList.remove('hidden');
        document.getElementById('kb-doc-detail-title').textContent = '加载中...';
        metaEl.textContent = '';
        body.innerHTML = '<div class="empty-state">加载中...</div>';
        try {
            const d = await API.get(
                `/api/knowledge/documents/${encodeURIComponent(docId)}?collection=${encodeURIComponent(currentCollection)}`,
            );
            document.getElementById('kb-doc-detail-title').textContent = d.title || '(无标题)';
            const srcHtml = d.source_uri
                ? (d.source_type === 'url'
                    ? `<a href="${escapeHtml(d.source_uri)}" target="_blank" rel="noopener">${escapeHtml(d.source_uri)}</a>`
                    : escapeHtml(d.source_uri))
                : '-';
            metaEl.innerHTML = [
                `${statusBadge(d)}`,
                `分块 ${d.chunk_count || 0}`,
                `类型 ${escapeHtml(d.source_type)}`,
                `来源 ${srcHtml}`,
                d.size_bytes ? `大小 ${(d.size_bytes / 1024).toFixed(1)}KB` : '',
                `创建 ${fmtTime(d.created_at)}`,
                `更新 ${fmtTime(d.updated_at)}`,
                d.embed_model ? `向量 ${escapeHtml(d.embed_model)}·${d.embed_dim}d` : '',
                d.tags && d.tags.length ? `标签 ${d.tags.map(escapeHtml).join(', ')}` : '',
            ].filter(Boolean).join(' <span style="opacity:0.4">·</span> ');
            const raw = d.raw || '';
            body.innerHTML = raw
                ? `<pre style="margin:0;white-space:pre-wrap;word-break:break-all;font-size:12px;line-height:1.6">${escapeHtml(raw)}${d.raw_truncated ? '\n\n…（内容过长已截断）' : ''}</pre>`
                : '<div class="empty-state">无原文记录</div>';
        } catch (e) {
            body.innerHTML = `<div class="empty-state">加载失败: ${escapeHtml(await parseError(e))}</div>`;
        }
    }

    // ===== 摄入 =====
    function setBusy(v) {
        busy = v;
        document.querySelectorAll('#btn-kb-rebuild,#btn-kb-url-submit,#btn-kb-text-submit').forEach(b => b.disabled = v);
    }

    async function refreshAll() {
        await Promise.all([loadCollections(), loadDocuments()]);
    }

    async function uploadFile(file) {
        const form = new FormData();
        form.append('file', file);
        const res = await fetch(
            `/api/knowledge/documents/upload?collection=${encodeURIComponent(currentCollection)}`,
            { method: 'POST', headers: authHeaders(), body: form },
        );
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            const msg = window.extractApiError
                ? await window.extractApiError(res, `上传失败: ${res.status}`)
                : (data.detail || `上传失败: ${res.status}`);
            throw new Error(msg);
        }
        return data;
    }

    // ===== 新建知识库关键词 chip（交互参考技能表单标签） =====
    let kbKeywords = [];

    function renderKbKeywords() {
        const container = document.getElementById('kb-create-keywords');
        if (!container) return;
        container.innerHTML = kbKeywords.map((item, i) => `
            <span style="display:inline-flex;align-items:center;gap:4px;padding:2px 8px;background:var(--accent);color:#fff;border-radius:var(--radius-sm);font-size:12px">
                ${escapeHtml(item)}
                <button type="button" class="btn-remove-chip" data-index="${i}" style="background:none;border:none;color:#fff;cursor:pointer;font-size:14px;line-height:1;padding:0 2px">&times;</button>
            </span>
        `).join('');
        container.querySelectorAll('.btn-remove-chip').forEach(btn => {
            btn.addEventListener('click', () => {
                kbKeywords.splice(parseInt(btn.dataset.index), 1);
                renderKbKeywords();
            });
        });
    }

    function addKbKeyword(text) {
        const v = text.trim();
        if (v && !kbKeywords.includes(v)) {
            kbKeywords.push(v);
            renderKbKeywords();
        }
    }

    function initEvents() {
        // 导入下拉菜单：点击外部关闭
        document.addEventListener('click', (e) => {
            const dropdown = document.querySelector('.kb-import-dropdown');
            const menu = dropdown?.querySelector('.kb-import-menu');
            if (dropdown && menu && !dropdown.contains(e.target)) {
                menu.classList.add('hidden');
            }
        });
        // 下拉菜单项 hover 效果
        document.querySelectorAll('.kb-import-menu-item').forEach(item => {
            item.addEventListener('mouseenter', () => { item.style.background = 'var(--bg-hover)'; });
            item.addEventListener('mouseleave', () => { item.style.background = ''; });
        });
        // 选择菜单项后关闭下拉
        const closeImportMenu = () => {
            const menu = document.querySelector('.kb-import-menu');
            if (menu) menu.classList.add('hidden');
        };

        document.getElementById('kb-collection').addEventListener('change', (e) => {
            currentCollection = e.target.value;
            loadCollections().then(() => { if (currentCollection) loadDocuments(); });
        });

        // 新建知识库
        document.getElementById('btn-kb-create-collection').addEventListener('click', () => {
            document.getElementById('kb-create-name').value = '';
            document.getElementById('kb-create-desc').value = '';
            kbKeywords = [];
            renderKbKeywords();
            document.getElementById('kb-create-keywords-input').value = '';
            document.getElementById('kb-create-modal').classList.remove('hidden');
        });
        // 关键词输入：回车添加，支持逗号分隔批量粘贴
        document.getElementById('kb-create-keywords-input').addEventListener('keydown', (e) => {
            if (e.key === 'Enter') {
                e.preventDefault();
                e.target.value.split(/[,，]/).forEach(t => addKbKeyword(t));
                e.target.value = '';
            }
        });
        document.getElementById('btn-kb-create-submit').addEventListener('click', async () => {
            const name = document.getElementById('kb-create-name').value.trim();
            if (!name || busy) return;
            // 输入框中残留未回车的文本一并收录
            const kwInput = document.getElementById('kb-create-keywords-input');
            kwInput.value.split(/[,，]/).forEach(t => addKbKeyword(t));
            kwInput.value = '';
            const description = document.getElementById('kb-create-desc').value.trim();
            const keywords = [...kbKeywords];
            setBusy(true);
            try {
                await API.post('/api/knowledge/collections', { name, description, keywords });
                toast(`知识库已创建: ${name}`);
                document.getElementById('kb-create-modal').classList.add('hidden');
                currentCollection = name;
                await refreshAll();
                loadDocuments();
            } catch (err) {
                toast(await parseError(err), true);
            } finally {
                setBusy(false);
            }
        });

        // 删除知识库（二次确认）
        document.getElementById('btn-kb-delete-collection').addEventListener('click', async () => {
            if (busy || !currentCollection) return;
            if (!(await showConfirmModal(`确定删除知识库 "${currentCollection}"？目录与全部向量将被永久删除，不可恢复！`))) return;
            setBusy(true);
            try {
                await API.delete(`/api/knowledge/collections/${encodeURIComponent(currentCollection)}`);
                toast(`已删除知识库: ${currentCollection}`);
                currentCollection = '';
                await loadCollections();
                if (currentCollection) loadDocuments();
            } catch (err) {
                toast(await parseError(err), true);
            } finally {
                setBusy(false);
            }
        });

        document.getElementById('kb-file-input').addEventListener('change', async (e) => {
            closeImportMenu();
            const file = e.target.files[0];
            e.target.value = '';
            if (!file || busy) return;
            setBusy(true);
            try {
                const r = await uploadFile(file);
                toast(r.duplicate ? `内容已存在，跳过: ${file.name}` : `摄入完成: ${r.chunk_count} 个分块`);
                await refreshAll();
            } catch (err) {
                toast(await parseError(err), true);
            } finally {
                setBusy(false);
            }
        });

        document.getElementById('btn-kb-url').addEventListener('click', () => {
            closeImportMenu();
            document.getElementById('kb-url-modal').classList.remove('hidden');
        });
        document.getElementById('btn-kb-url-submit').addEventListener('click', async () => {
            const url = document.getElementById('kb-url-input').value.trim();
            if (!url || busy) return;
            setBusy(true);
            try {
                const r = await API.post('/api/knowledge/documents/url', { url, collection: currentCollection });
                toast(r.duplicate ? '内容已存在，跳过' : `摄入完成: ${r.chunk_count} 个分块`);
                document.getElementById('kb-url-modal').classList.add('hidden');
                document.getElementById('kb-url-input').value = '';
                await refreshAll();
            } catch (err) {
                toast(await parseError(err), true);
            } finally {
                setBusy(false);
            }
        });

        document.getElementById('btn-kb-text').addEventListener('click', () => {
            closeImportMenu();
            document.getElementById('kb-text-modal').classList.remove('hidden');
        });
        document.getElementById('btn-kb-text-submit').addEventListener('click', async () => {
            const title = document.getElementById('kb-text-title').value.trim();
            const text = document.getElementById('kb-text-content').value.trim();
            if (!title || !text || busy) return;
            setBusy(true);
            try {
                const r = await API.post('/api/knowledge/documents/text', { title, text, collection: currentCollection });
                toast(r.duplicate ? '内容已存在，跳过' : `摄入完成: ${r.chunk_count} 个分块`);
                document.getElementById('kb-text-modal').classList.add('hidden');
                document.getElementById('kb-text-title').value = '';
                document.getElementById('kb-text-content').value = '';
                await refreshAll();
            } catch (err) {
                toast(await parseError(err), true);
            } finally {
                setBusy(false);
            }
        });

        document.getElementById('btn-kb-rebuild').addEventListener('click', async () => {
            if (busy) return;
            if (!(await showConfirmModal(`重建集合 "${currentCollection}"？将重新分块并向量化全部文档，耗时较长。`))) return;
            setBusy(true);
            try {
                const r = await API.post('/api/knowledge/rebuild', { collection: currentCollection });
                toast(`重建完成: 成功 ${r.rebuilt}，失败 ${r.failed}`);
                await refreshAll();
            } catch (err) {
                toast(await parseError(err), true);
            } finally {
                setBusy(false);
            }
        });

        document.getElementById('kb-doc-list').addEventListener('click', async (e) => {
            const delBtn = e.target.closest('.kb-del');
            if (delBtn) {
                if (busy) return;
                if (!(await showConfirmModal('确定删除该文档？'))) return;
                setBusy(true);
                try {
                    await API.delete(
                        `/api/knowledge/documents/${encodeURIComponent(delBtn.dataset.id)}?collection=${encodeURIComponent(currentCollection)}&compact=true`,
                    );
                    toast('已删除');
                    await refreshAll();
                } catch (err) {
                    toast(await parseError(err), true);
                } finally {
                    setBusy(false);
                }
                return;
            }
            const detailBtn = e.target.closest('.kb-detail');
            if (detailBtn) showDocDetail(detailBtn.dataset.id);
        });

        // 检索测试
        const doSearch = async () => {
            const q = document.getElementById('kb-search-input').value.trim();
            const box = document.getElementById('kb-search-results');
            if (!q) return;
            box.innerHTML = '<div class="empty-state">检索中...</div>';
            try {
                const r = await API.post('/api/knowledge/search', { query: q, collection: currentCollection });
                if (!r.results.length) {
                    box.innerHTML = '<div class="empty-state">未检索到相关内容</div>';
                    return;
                }
                box.innerHTML = r.results.map((x, i) => `
                <div class="card">
                    <div class="card-header">
                        <span class="card-title">[${i + 1}] ${escapeHtml(x.title)} ${x.heading_path ? '&gt; ' + escapeHtml(x.heading_path) : ''}</span>
                        <div style="display:flex;gap:6px;align-items:center">
                            <span class="filter-chip" style="font-size:10px">${escapeHtml(x.retrieval_method)}</span>
                            <span class="filter-chip" style="font-size:10px">${x.relevance_score}</span>
                        </div>
                    </div>
                    <div class="card-body" style="font-size:13px;white-space:pre-wrap">${escapeHtml(x.text)}</div>
                </div>`).join('');
            } catch (err) {
                box.innerHTML = `<div class="empty-state">检索失败: ${escapeHtml(await parseError(err))}</div>`;
            }
        };
        document.getElementById('btn-kb-search').addEventListener('click', doSearch);
        document.getElementById('kb-search-input').addEventListener('keydown', (e) => {
            if (e.key === 'Enter') doSearch();
        });
    }

    document.addEventListener('DOMContentLoaded', () => {
        initEvents();
        window.bindRefreshButton('knowledge-refresh', async () => {
            const ok = await loadCollections();
            if (ok === false) return false;
            return currentCollection ? loadDocuments() : true;
        });
        // 零 collection 为一等合法状态：空时 loadCollections 内部渲染空态，不拉文档
        loadCollections().then(() => { if (currentCollection) loadDocuments(); });
    });
})();
