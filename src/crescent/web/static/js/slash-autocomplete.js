/**
 * slash-autocomplete.js — 斜杠指令自动补全
 *
 * 在消息输入框中监听 "/" 输入，弹出可用指令候选列表。
 * 通过 /api/slash-commands 获取指令列表。
 */
(function() {
    'use strict';

    const API = window.CrescentAPI;
    let slashCommands = [];
    let dropdownEl = null;

    async function loadCommands() {
        try {
            slashCommands = await API.get('/api/slash-commands') || [];
        } catch (e) {
            console.debug('[Slash] 加载指令失败:', e.message);
            slashCommands = [];
        }
    }

    function getInput() {
        return document.getElementById('message-input');
    }

    function showDropdown(input) {
        const val = input.value;
        if (!val.startsWith('/')) {
            hideDropdown();
            return;
        }
        const partial = val.substring(1).split(' ')[0].toLowerCase();
        const matches = slashCommands.filter(c => c.name.startsWith(partial));
        if (matches.length === 0) {
            hideDropdown();
            return;
        }
        if (!dropdownEl) {
            dropdownEl = document.createElement('div');
            dropdownEl.id = 'slash-autocomplete';
            dropdownEl.style.cssText = 'position:absolute;bottom:100%;left:0;right:0;max-height:200px;overflow-y:auto;background:#fff;border:1px solid #e2e5eb;border-radius:8px 8px 0 0;box-shadow:0 -2px 12px rgba(0,0,0,0.1);z-index:100;margin-bottom:4px;font-size:13px;color:#1a1d27';
            input.parentElement.style.position = 'relative';
            input.parentElement.appendChild(dropdownEl);
        }
        dropdownEl.innerHTML = matches.map(c =>
            `<div class="slash-item" data-cmd="/${escapeAttr(c.name)}" style="padding:8px 12px;cursor:pointer;border-bottom:1px solid var(--border-light);display:flex;gap:8px;align-items:center">
                <strong style="color:var(--primary)">/${escapeHtml(c.name)}</strong>
                <span style="color:var(--text-muted);font-size:11px">${escapeHtml((c.description || '').substring(0, 40))}</span>
            </div>`
        ).join('');
        dropdownEl.style.display = 'block';
        dropdownEl.querySelectorAll('.slash-item').forEach(item => {
            item.addEventListener('mousedown', (e) => {
                e.preventDefault();
                const cmdName = item.dataset.cmd;
                input.value = cmdName + ' ';
                hideDropdown();
                input.focus();
            });
        });
    }

    function hideDropdown() {
        if (dropdownEl) {
            dropdownEl.style.display = 'none';
            dropdownEl.innerHTML = '';
        }
    }

    function escapeHtml(text) {
        const div = document.createElement('div');
        div.textContent = text || '';
        return div.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    document.addEventListener('DOMContentLoaded', async () => {
        await loadCommands();
        const input = getInput();
        if (!input) return;
        input.addEventListener('input', () => showDropdown(input));
        // 收起：失焦或按 Escape
        input.addEventListener('blur', () => setTimeout(hideDropdown, 150));
        input.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') hideDropdown();
        });
        // 如果输入框已有 "/" 内容（如恢复状态），也要检查
        if (input.value.startsWith('/')) showDropdown(input);
    });
})();
