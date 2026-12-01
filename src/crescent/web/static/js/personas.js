/**
 * personas.js — 人设管理页前端逻辑
 * 人设 CRUD + 激活切换 + AI生成 + 列表排序
 * 内置默认人设 persona-default 不可删除，也不允许被设为默认
 */

(function() {
    'use strict';

    const API = window.CrescentAPI;
    const DEFAULT_PERSONA_ID = 'persona-default'; // 内置默认人设固定 ID
    let editingPersonaId = null;
    let allPersonas = [];
    let activePersonaId = null;

    // ===== 加载人设列表 =====
    async function loadPersonas() {
        try {
            const [personas, active] = await Promise.all([
                API.get('/api/personas'),
                API.get('/api/personas/active').catch(() => ({}))
            ]);
            allPersonas = personas?.personas || [];
            activePersonaId = active?.id || null;

            // 排序：激活人设优先
            if (activePersonaId) {
                allPersonas = [...allPersonas].sort((a, b) => {
                    if (a.id === activePersonaId) return -1;
                    if (b.id === activePersonaId) return 1;
                    return 0;
                });
            }

            renderPersonas();
        } catch (e) {
            console.error('[Personas] 加载失败:', e.message);
            renderPersonas([]);
            return false;
        }
    }

    function renderPersonas(personas) {
        const list = document.getElementById('personas-list');
        if (!list) return;

        personas = personas || allPersonas;

        if (!personas || personas.length === 0) {
            list.innerHTML = '<div class="empty-page"><div class="icon"><svg viewBox="0 0 24 24" width="32" height="32"><use href="/static/icons/biz-icons.svg?v=1#icon-users"/></svg></div><p>暂无人设，点击右上角新建</p></div>';
            return;
        }

        list.innerHTML = personas.map(p => {
            const isActive = p.id === activePersonaId;
            const isDefault = p.is_default;
            const activeBadge = isActive
                ? '<span class="status-badge status-enabled" style="font-size:10px">当前激活</span>'
                : '';
            const defaultBadge = isDefault
                ? '<span class="status-badge status-neutral" style="font-size:10px">默认</span>'
                : '';
            // 截取正文预览（去除 frontmatter）——列表项后端返回 content_preview（修复 bug 4.5）
            let preview = p.content_preview || p.content || '';
            if (preview.startsWith('---')) {
                const parts = preview.split('---', 3);
                if (parts.length >= 3) preview = parts[2].trim();
            }
            preview = preview.substring(0, 120);
            if ((p.content_preview || p.content || '').length > 120) preview += '...';

            return `
            <div class="card" data-id="${escapeAttr(p.id)}" style="${isActive ? 'border-color:var(--border-light);box-shadow:var(--shadow-sm)' : ''}">
                <div class="card-header">
                    <span class="card-title"><svg viewBox="0 0 24 24" width="16" height="16" style="vertical-align:-2px;margin-right:4px"><use href="/static/icons/biz-icons.svg?v=1#icon-users"/></svg>${escapeHtml(p.name || '未命名')}</span>
                    <div style="display:flex;gap:6px;align-items:center">
                        ${activeBadge}
                        ${defaultBadge}
                    </div>
                </div>
                <div class="card-body">
                    <div style="font-size:12px;color:var(--text-secondary);white-space:pre-wrap;line-height:1.5;max-height:80px;overflow:hidden">${escapeHtml(preview)}</div>
                </div>
                <div class="card-footer">
                    ${!isActive ? `<button class="btn btn-primary btn-sm btn-activate-persona" data-id="${escapeAttr(p.id)}">激活</button>` : ''}
                    <button class="btn btn-secondary btn-sm btn-edit-persona" data-id="${escapeAttr(p.id)}">编辑</button>
                    ${p.id !== DEFAULT_PERSONA_ID ? `<button class="btn btn-danger btn-sm btn-delete-persona" data-id="${escapeAttr(p.id)}" data-name="${escapeHtml(p.name)}" style="margin-left:auto">删除</button>` : ''}
                </div>
            </div>`;
        }).join('');

        // 绑定事件
        list.querySelectorAll('.btn-edit-persona').forEach(btn => {
            btn.addEventListener('click', () => editPersona(btn.dataset.id));
        });
        list.querySelectorAll('.btn-delete-persona').forEach(btn => {
            btn.addEventListener('click', () => deletePersona(btn.dataset.id, btn.dataset.name));
        });
        list.querySelectorAll('.btn-activate-persona').forEach(btn => {
            btn.addEventListener('click', () => activatePersona(btn.dataset.id));
        });
    }

    // ===== AI生成人设 =====
    async function generatePersona() {
        const descInput = document.getElementById('persona-ai-desc');
        const description = descInput?.value.trim();
        if (!description) {
            showToast('请输入角色描述', 'error');
            descInput?.focus();
            return;
        }

        const btn = document.getElementById('btn-ai-generate');
        const textEl = document.getElementById('ai-generate-text');
        const spinnerEl = document.getElementById('ai-generate-spinner');

        // loading 状态
        btn.disabled = true;
        textEl.textContent = '生成中...';
        spinnerEl.classList.remove('hidden');

        try {
            const result = await API.post('/api/personas/generate', { description });
            if (result?.content) {
                document.getElementById('persona-content').value = result.content;
                showToast('AI生成成功，已填充到正文');
            } else {
                showToast('AI生成失败：返回内容为空', 'error');
            }
        } catch (e) {
            console.error('[Personas] AI生成失败:', e);
            showToast('AI生成失败: ' + e.message, 'error');
        } finally {
            btn.disabled = false;
            textEl.textContent = '生成';
            spinnerEl.classList.add('hidden');
        }
    }

    // ===== 模态框 =====
    function openModal(persona = null) {
        const modal = document.getElementById('persona-modal');
        const title = document.getElementById('persona-modal-title');
        const deleteBtn = document.getElementById('btn-delete-persona');
        if (!modal) return;

        editingPersonaId = persona?.id || null;
        if (title) title.textContent = persona ? '编辑人设' : '新建人设';

        // 重置AI生成区域
        const aiDesc = document.getElementById('persona-ai-desc');
        if (aiDesc) aiDesc.value = '';

        if (persona) {
            document.getElementById('persona-name').value = persona.name || '';
            // 提取正文内容（去除 frontmatter）
            let content = persona.content || '';
            if (content.startsWith('---')) {
                const parts = content.split('---', 3);
                if (parts.length >= 3) content = parts[2].trim();
            }
            document.getElementById('persona-content').value = content;
            // 内置默认人设不允许删除
            if (persona.id === DEFAULT_PERSONA_ID) {
                deleteBtn?.classList.add('hidden');
            } else {
                deleteBtn?.classList.remove('hidden');
                deleteBtn.onclick = () => {
                    deletePersona(persona.id, persona.name);
                    modal.classList.add('hidden');
                };
            }
        } else {
            document.getElementById('persona-name').value = '';
            document.getElementById('persona-content').value = '';
            deleteBtn?.classList.add('hidden');
        }

        modal.classList.remove('hidden');
    }

    async function editPersona(id) {
        try {
            const persona = await API.get(`/api/personas/${id}`);
            openModal(persona);
        } catch (e) {
            showToast('加载人设失败: ' + e.message, 'error');
        }
    }

    async function savePersona() {
        const nameInput = document.getElementById('persona-name');
        const contentInput = document.getElementById('persona-content');
        const name = nameInput?.value.trim();
        const content = contentInput?.value.trim();

        // 名称与正文均校验非空，为空时提示并聚焦对应输入框
        if (!name) {
            showToast('请输入人设名称', 'error');
            nameInput?.focus();
            return;
        }
        if (!content) {
            showToast('请输入人设正文', 'error');
            contentInput?.focus();
            return;
        }

        console.log('[Personas] 保存人设:', { name, content: content.substring(0, 50) });

        try {
            if (editingPersonaId) {
                await API.put(`/api/personas/${editingPersonaId}`, { name, content });
                showToast('人设已更新');
            } else {
                await API.post('/api/personas', { name, content });
                showToast('人设已创建');
            }
            document.getElementById('persona-modal')?.classList.add('hidden');
            loadPersonas();
        } catch (e) {
            console.error('[Personas] 保存失败:', e);
            showToast('保存失败: ' + e.message, 'error');
        }
    }

    async function deletePersona(id, name) {
        if (id === DEFAULT_PERSONA_ID) {
            showToast('默认人设不允许删除', 'error');
            return;
        }
        const isCurrentActive = id === activePersonaId;
        let confirmMsg = `确定删除人设「${name}」？`;
        if (isCurrentActive) {
            confirmMsg += '\n\n此人设当前正在激活使用中，删除后将自动切换到默认人设。';
        }
        if (!(await showConfirmModal(confirmMsg))) return;

        try {
            await API.delete(`/api/personas/${id}`);
            showToast('人设已删除');
            loadPersonas();
        } catch (e) {
            showToast('删除失败: ' + e.message, 'error');
        }
    }

    async function activatePersona(id) {
        try {
            await API.post(`/api/personas/${id}/activate`);
            showToast('已激活此人设');
            loadPersonas();
        } catch (e) {
            showToast('激活失败: ' + e.message, 'error');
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

    // ===== 工具函数 =====
    // 与 app.js 的全局实现保持一致：引号也要转义，否则塞进属性会截断（见 docs/设计文档/Web层.md）
    function escapeHtml(str) {
        const div = document.createElement('div');
        div.textContent = str || '';
        return div.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    // ===== 初始化 =====
    function init() {
        document.getElementById('btn-new-persona')?.addEventListener('click', () => openModal());
        document.getElementById('btn-save-persona')?.addEventListener('click', savePersona);
        document.getElementById('btn-ai-generate')?.addEventListener('click', generatePersona);

        // Enter键触发生成
        document.getElementById('persona-ai-desc')?.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') {
                e.preventDefault();
                generatePersona();
            }
        });

        loadPersonas();
        window.bindRefreshButton('personas-refresh', loadPersonas);
    }

    document.addEventListener('DOMContentLoaded', init);
})();
