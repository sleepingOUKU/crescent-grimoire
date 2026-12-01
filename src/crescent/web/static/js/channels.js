/**
 * channels.js — 渠道页前端逻辑（通用，不包含特定渠道实现）
 */

(function() {
    'use strict';

    const API = window.CrescentAPI;
    const ws = window.crescentWS;

    // ===== 加载渠道列表 =====
    async function loadChannels() {
        try {
            const channels = await API.get('/api/channels');
            renderChannels(channels);
            updateStats(channels);
        } catch (e) {
            console.log('[Channels] 加载失败:', e.message);
            renderChannels([]);
            return false;
        }
    }

    function renderChannels(channels) {
        const list = document.getElementById('channels-list');
        if (!list) return;

        if (!channels || channels.length === 0) {
            list.innerHTML = '<div class="empty-page"><div class="icon"><svg viewBox="0 0 24 24" width="32" height="32"><use href="/static/icons/biz-icons.svg?v=1#icon-radio"/></svg></div><p>暂无已安装渠道</p></div>';
            return;
        }

        list.innerHTML = channels.map(ch => `
            <div class="card" data-action="select-channel" data-id="${escapeAttr(ch.id)}" style="cursor:pointer">
                <div class="card-header">
                    <span class="card-title">${getChannelIcon(ch.type)} ${escapeHtml(ch.name || ch.type)}</span>
                    <span class="status-badge status-${ch.status === 'connected' ? 'success' : ch.status === 'error' ? 'error' : 'stopped'}">
                        ${ch.status === 'connected' ? '已连接' : ch.status === 'error' ? '异常' : '未启用'}
                    </span>
                </div>
                <div class="card-body">
                    <div style="font-size:11px;color:var(--text-muted);margin-bottom:4px">${escapeHtml(ch.description || ch.type)}</div>
                    <div style="font-size:11px;color:var(--text-muted)">
                        ${ch.status === 'connected' ? `在线 ${formatDuration(ch.uptime || 0)}` : ''}
                    </div>
                </div>
                <div class="card-footer">
                    <button class="btn btn-secondary btn-sm" data-action="config-channel" data-id="${escapeAttr(ch.id)}">配置</button>
                    <label class="toggle" style="margin-left:auto">
                        <input type="checkbox" ${ch.enabled ? 'checked' : ''} data-action="toggle-channel" data-id="${escapeAttr(ch.id)}">
                        <span class="toggle-slider"></span>
                    </label>
                </div>
            </div>
        `).join('');
    }

    function updateStats(channels) {
        const total = document.getElementById('stat-total-channels');
        const active = document.getElementById('stat-active-channels');
        const error = document.getElementById('stat-error-channels');
        if (total) total.textContent = channels?.length || 0;
        if (active) active.textContent = channels?.filter(c => c.enabled).length || 0;
        if (error) error.textContent = channels?.filter(c => c.status === 'error').length || 0;
    }

    function getChannelIcon(type) {
        return `<svg viewBox="0 0 24 24" width="16" height="16" style="vertical-align:-2px;margin-right:2px"><use href="/static/icons/channels/${escapeAttr(type)}.svg"/></svg>`;
    }

    // 敏感字段判定：schema 声明 password 控件，或键名含 api_key/secret/token/password。
    // 与后端 /api/channels 的脱敏口径保持一致，渠道无关（新渠道零代码生效）。
    const SENSITIVE_KEY_RE = /api_key|secret|token|password/i;
    function isSecretField(key, prop) {
        if (prop && prop['ui:widget'] === 'password') return true;
        return SENSITIVE_KEY_RE.test(key);
    }

    // ===== 选择渠道显示配置 =====
    window.selectChannel = async function(id) {
        try {
            // 并行获取渠道详情和 Schema
            const [channel, schema] = await Promise.all([
                API.get(`/api/channels/${id}`),
                API.get(`/api/channels/${id}/schema`)
            ]);

            const area = document.getElementById('channel-config-area');
            const title = document.getElementById('channel-config-title');
            const status = document.getElementById('channel-config-status');
            const toggle = document.getElementById('channel-enabled-toggle');
            const fields = document.getElementById('channel-config-fields');

            if (area) area.classList.remove('hidden');
            if (title) title.textContent = `${schema.title || channel.name || channel.type}`;
            if (status) {
                status.className = `status-badge status-${channel.enabled ? 'success' : 'stopped'}`;
                status.textContent = channel.enabled ? '已启用' : '未启用';
            }
            if (toggle) toggle.checked = channel.enabled;

            // 存储当前渠道 ID（用于保存）
            area.dataset.channelId = id;

            if (fields) {
                // 使用 Schema 动态渲染表单
                if (schema && schema.properties) {
                    fields.innerHTML = renderSchemaForm(schema, channel.config || {});
                } else {
                    // 回退：简单渲染所有字段（敏感字段用密码框）
                    const config = channel.config || {};
                    fields.innerHTML = Object.entries(config).map(([key, value]) => {
                        const isSecret = isSecretField(key, null);
                        return `
                        <div class="form-group">
                            <label class="form-label">${escapeHtml(key)}</label>
                            <input type="${isSecret ? 'password' : 'text'}" class="form-input channel-config-field" data-key="${escapeHtml(key)}" value="${escapeHtml(String(value))}">
                        </div>
                    `; }).join('');
                }
            }

            // 渲染插件自定义操作按钮 (ui:actions)
            const actionsArea = document.getElementById('channel-config-actions');
            if (actionsArea) {
                actionsArea.innerHTML = renderChannelActions(schema, id);
            }
        } catch (e) {
            console.error('[Channels] 获取配置失败:', e);
        }
    };

    /**
     * 根据 JSON Schema 渲染表单字段
     */
    function renderSchemaForm(schema, currentConfig) {
        if (!schema.properties) return '';

        const properties = schema.properties;
        const required = schema.required || [];
        const order = schema['ui:order'] || Object.keys(properties);

        // 按指定顺序排序
        const sortedKeys = order.filter(k => k in properties);
        const remainingKeys = Object.keys(properties).filter(k => !sortedKeys.includes(k));
        const allKeys = [...sortedKeys, ...remainingKeys];

        return allKeys.map(key => {
            const prop = properties[key];
            const value = currentConfig[key] !== undefined ? currentConfig[key] : prop.default;
            const isRequired = required.includes(key);
            const widget = prop['ui:widget'];
            const unit = prop['ui:unit'];

            // ui:hidden — 跳过内部参数
            if (prop['ui:hidden']) return '';

            // enabled 由平台统一管理（卡片开关 / 配置面板开关），插件 Schema 不再渲染
            if (key === 'enabled') return '';

            // 布尔类型 - 使用 Toggle
            if (prop.type === 'boolean') {
                return `
                    <div class="form-group">
                        <div style="display:flex;align-items:center;justify-content:space-between">
                            <div>
                                <label class="form-label" style="margin-bottom:4px">
                                    ${escapeHtml(prop.title || key)}
                                    ${isRequired ? '<span style="color:var(--color-error)">*</span>' : ''}
                                </label>
                                <div style="font-size:11px;color:var(--text-muted)">${escapeHtml(prop.description || '')}</div>
                            </div>
                            <label class="toggle">
                                <input type="checkbox" class="channel-config-field" data-key="${escapeHtml(key)}" data-type="boolean" ${value ? 'checked' : ''}>
                                <span class="toggle-slider"></span>
                            </label>
                        </div>
                    </div>
                `;
            }

            // 整数类型 - 使用数字输入框
            if (prop.type === 'integer' || prop.type === 'number') {
                const min = prop.minimum !== undefined ? `min="${prop.minimum}"` : '';
                const max = prop.maximum !== undefined ? `max="${prop.maximum}"` : '';
                const step = prop.type === 'integer' ? '1' : 'any';
                return `
                    <div class="form-group">
                        <label class="form-label">
                            ${escapeHtml(prop.title || key)}
                            ${isRequired ? '<span style="color:var(--color-error)">*</span>' : ''}
                            ${unit ? `<span style="color:var(--text-muted)">(${escapeHtml(unit)})</span>` : ''}
                        </label>
                        <div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">${escapeHtml(prop.description || '')}</div>
                        <input type="number" class="form-input channel-config-field" data-key="${escapeHtml(key)}" data-type="number"
                               value="${value !== null && value !== undefined ? escapeAttr(String(value)) : ''}"
                               ${min} ${max} step="${step}"
                               placeholder="${escapeAttr(prop['ui:placeholder'] || '')}">
                    </div>
                `;
            }

            // 字符串类型 - 使用文本输入框或文本域（敏感字段用密码框，不回显明文）
            if (prop.type === 'string') {
                const isLongText = prop.description && prop.description.length > 50;
                const isSecret = isSecretField(key, prop);
                const inputClass = 'form-input channel-config-field';

                if (isLongText && !isSecret) {
                    return `
                        <div class="form-group">
                            <label class="form-label">
                                ${escapeHtml(prop.title || key)}
                                ${isRequired ? '<span style="color:var(--color-error)">*</span>' : ''}
                            </label>
                            <div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">${escapeHtml(prop.description || '')}</div>
                            <textarea class="${inputClass}" data-key="${escapeHtml(key)}" data-type="string"
                                      placeholder="${escapeAttr(prop['ui:placeholder'] || '')}"
                                      rows="3">${value !== null && value !== undefined ? escapeHtml(String(value)) : ''}</textarea>
                        </div>
                    `;
                }

                return `
                    <div class="form-group">
                        <label class="form-label">
                            ${escapeHtml(prop.title || key)}
                            ${isRequired ? '<span style="color:var(--color-error)">*</span>' : ''}
                        </label>
                        <div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">${escapeHtml(prop.description || '')}</div>
                        <input type="${isSecret ? 'password' : 'text'}" class="${inputClass}" data-key="${escapeHtml(key)}" data-type="string"
                               ${isSecret ? 'autocomplete="new-password"' : ''}
                               value="${value !== null && value !== undefined ? escapeHtml(String(value)) : ''}"
                               placeholder="${escapeAttr(prop['ui:placeholder'] || '')}">
                    </div>
                `;
            }

            // 默认：文本输入框
            return `
                <div class="form-group">
                    <label class="form-label">
                        ${escapeHtml(prop.title || key)}
                        ${isRequired ? '<span style="color:var(--color-error)">*</span>' : ''}
                    </label>
                    <div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">${escapeHtml(prop.description || '')}</div>
                    <input class="form-input channel-config-field" data-key="${escapeHtml(key)}"
                           value="${value !== null && value !== undefined ? escapeHtml(String(value)) : ''}"
                           placeholder="${escapeAttr(prop['ui:placeholder'] || '')}">
                </div>
            `;
        }).join('');
    }

    // ===== 保存渠道配置 =====
    async function saveChannelConfig() {
        const area = document.getElementById('channel-config-area');
        if (!area || area.classList.contains('hidden')) return;

        const channelId = area.dataset.channelId;
        if (!channelId) {
            console.error('[Channels] 未找到渠道 ID');
            return;
        }

        const fields = area.querySelectorAll('.channel-config-field');
        const config = {};

        fields.forEach(f => {
            const key = f.dataset.key;
            const type = f.dataset.type || 'string';
            let value = f.value;

            // 类型转换
            if (type === 'boolean') {
                value = f.checked;
            } else if (type === 'number') {
                value = f.value ? Number(f.value) : null;
            } else if (type === 'integer') {
                value = f.value ? parseInt(f.value, 10) : null;
            }

            if (value !== null && value !== undefined && value !== '') {
                config[key] = value;
            }
        });

        const enabled = document.getElementById('channel-enabled-toggle')?.checked;

        try {
            await API.put(`/api/channels/${channelId}`, { enabled, config });
            loadChannels();
            selectChannel(channelId); // 刷新配置显示
        } catch (e) {
            console.error('[Channels] 保存失败:', e);
        }
    }

    // ===== 切换渠道 =====
    window.toggleChannel = async function(id, enabled) {
        try {
            await API.put(`/api/channels/${id}`, { enabled });
            loadChannels();
        } catch (e) {
            console.error('[Channels] 切换失败:', e);
        }
    };

    // ===== 插件自定义操作 (ui:actions) =====
    /**
     * 根据 Schema 中的 ui:actions 渲染操作按钮
     * 每个插件可在 config_schema.json 中声明自己需要的操作按钮
     */
    function renderChannelActions(schema, channelId) {
        const actions = schema && schema['ui:actions'];
        if (!actions || !Array.isArray(actions) || actions.length === 0) {
            return ''; // 插件未声明操作，不渲染
        }

        return '<div style="display:flex;gap:12px;flex-wrap:wrap">' +
            actions.map(action => {
                const style = action.style === 'primary' ? 'btn-primary'
                            : action.style === 'danger' ? 'btn-danger'
                            : 'btn-secondary';
                const icon = action.icon || '';
                const desc = action.description || '';
                return `
                    <div>
                        <button class="btn ${style} btn-sm"
                                data-action="channel-action"
                                data-channel-id="${escapeAttr(channelId)}"
                                data-action-id="${escapeAttr(action.id)}">
                            ${escapeHtml(icon)} ${escapeHtml(action.label)}
                        </button>
                        ${desc ? `<div style="font-size:11px;color:var(--text-muted);margin-top:4px">${escapeHtml(desc)}</div>` : ''}
                    </div>
                `;
            }).join('') +
            '</div>';
    }

    /**
     * 执行渠道操作（通用 action executor）
     * 根据 ui:actions 中声明的 api 和 response 配置执行操作
     */
    window.executeChannelAction = async function(channelId, actionId) {
        try {
            // 获取当前渠道的 Schema 以找到对应 action 配置
            const schema = await API.get(`/api/channels/${channelId}/schema`);
            const actions = schema['ui:actions'];
            if (!actions) return;

            const action = actions.find(a => a.id === actionId);
            if (!action) {
                console.error('[Channels] 未找到操作:', actionId);
                return;
            }

            // 构建 API 路径（替换 {channel_id} 占位符）
            const apiConfig = action.api || {};
            const method = (apiConfig.method || 'POST').toUpperCase();
            const path = (apiConfig.path || '').replace('{channel_id}', channelId);

            if (!path) {
                alert('操作配置错误: 缺少 API 路径');
                return;
            }

            // 发起 API 请求
            const res = method === 'GET'
                ? await API.get(path)
                : await API.post(path, {});

            // 处理响应
            const responseConfig = action.response || {};
            if (responseConfig.type === 'open_url') {
                const urlFields = responseConfig.url_fields || ['url'];
                const url = urlFields.map(f => res[f]).find(u => !!u);
                if (res.session_key && res.qrcode_url) {
                    // 微信二维码登录：内嵌展示 + 轮询状态，而非新开窗口（修复 bug 3.3）
                    openWechatQrModal(res.session_key, res.qrcode_url, res.qrcode_link);
                } else if (url) {
                    window.open(url, '_blank', 'noopener');
                } else {
                    alert('未获取到登录 URL，请检查渠道配置');
                }
            } else if (responseConfig.type === 'message') {
                const msgField = responseConfig.message_field || 'message';
                alert(res[msgField] || '操作已执行');
            } else {
                // 默认：显示消息或成功提示
                alert(res.message || `${action.label} 已执行`);
            }
        } catch (e) {
            console.error('[Channels] 操作执行失败:', e);
            alert('操作失败: ' + e.message);
        }
    };

    // ===== 微信二维码登录（内嵌展示 + 串行长轮询，对齐官方 waitForWeixinLogin） =====
    // generation 递增即取消旧轮询循环；后端为 35s 长轮询，必须串行 await 而非 setInterval
    const wechatQrState = { generation: 0, sessionKey: null };

    function renderWechatQr(qrcodeUrl, qrcodeLink) {
        const imgBox = document.getElementById('wechat-qr-img');
        if (imgBox) {
            imgBox.innerHTML = `<img src="${escapeAttr(qrcodeUrl)}" alt="微信二维码" style="width:100%;border-radius:6px">`;
        }
        const linkBox = document.getElementById('wechat-qr-link');
        if (linkBox) {
            linkBox.innerHTML = qrcodeLink
                ? `若二维码无法使用，可访问 <a href="${escapeAttr(qrcodeLink)}" target="_blank" rel="noopener">此链接</a> 继续`
                : '';
        }
    }

    function setWechatQrStatus(text) {
        const statusEl = document.getElementById('wechat-qr-status');
        if (statusEl) statusEl.textContent = text;
    }

    function showWechatVerifyInput(show, hint) {
        const row = document.getElementById('wechat-qr-verify-row');
        if (row) row.style.display = show ? 'flex' : 'none';
        if (show && hint) setWechatQrStatus(hint);
    }

    async function refreshWechatQr() {
        try {
            const res = await API.post('/api/wechat/auth/start', {
                session_key: wechatQrState.sessionKey,
                force: true,
            });
            if (res.qrcode_url) {
                wechatQrState.sessionKey = res.session_key;
                renderWechatQr(res.qrcode_url, res.qrcode_link);
                setWechatQrStatus('二维码已刷新，请用手机微信扫描...');
                startWechatQrPolling();
            } else {
                setWechatQrStatus(res.message || '刷新二维码失败，请重试');
            }
        } catch (e) {
            setWechatQrStatus('刷新二维码失败: ' + e.message);
        }
    }

    async function submitWechatVerifyCode() {
        const input = document.getElementById('wechat-qr-verify-input');
        const code = (input?.value || '').trim();
        if (!code) return;
        try {
            await API.post('/api/wechat/auth/verify', {
                session_key: wechatQrState.sessionKey,
                code,
            });
            setWechatQrStatus('配对码已提交，正在验证...');
            if (input) input.value = '';
        } catch (e) {
            setWechatQrStatus('提交配对码失败: ' + e.message);
        }
    }

    function startWechatQrPolling() {
        const gen = ++wechatQrState.generation;
        const modal = document.getElementById('wechat-qr-modal');
        // 对齐官方：串行轮询（await 上一次完成后休眠 1s 再发下一次），避免长轮询叠加
        (async () => {
            let verifySubmitted = false;
            while (gen === wechatQrState.generation) {
                try {
                    const status = await API.get(`/api/wechat/auth/status?session_key=${encodeURIComponent(wechatQrState.sessionKey)}`);
                    if (gen !== wechatQrState.generation) return;
                    if (status.connected) {
                        showWechatVerifyInput(false);
                        setWechatQrStatus('登录成功！');
                        wechatQrState.generation++;
                        setTimeout(() => { modal?.classList.add('hidden'); }, 1200);
                        loadChannels();
                        return;
                    }
                    if (status.status === 'expired') {
                        setWechatQrStatus('二维码已过期，请点击“刷新二维码”');
                        wechatQrState.generation++;
                        return;
                    }
                    if (status.status === 'refreshed') {
                        // 后端已自动刷新二维码，更新展示
                        renderWechatQr(status.qrcode_url, status.qrcode_link);
                        setWechatQrStatus('二维码已刷新，请重新扫描');
                    } else if (status.status === 'need_verifycode') {
                        // 对齐官方：需在网页输入手机微信显示的数字；再次进入说明上次输错
                        showWechatVerifyInput(true, verifySubmitted
                            ? '❌ 你输入的数字不匹配，请重新输入'
                            : '输入手机微信显示的数字，以继续连接');
                        verifySubmitted = true;
                    } else if (status.status === 'verify_code_blocked') {
                        showWechatVerifyInput(false);
                        setWechatQrStatus('⛔ 多次输入错误，请稍后再试');
                        wechatQrState.generation++;
                        return;
                    } else if (status.already_connected) {
                        setWechatQrStatus('已连接过此实例，无需重复连接');
                        wechatQrState.generation++;
                        return;
                    } else {
                        const labels = { wait: '等待扫码...', scaned: '已扫码，请在手机上确认', confirmed: '已确认，正在连接...' };
                        if (status.status === 'scaned') showWechatVerifyInput(false);
                        setWechatQrStatus(labels[status.status] || status.message || status.status);
                    }
                } catch (e) {
                    if (gen !== wechatQrState.generation) return;
                    setWechatQrStatus('查询状态失败，重试中...');
                }
                // 官方节奏：每次长轮询返回后间隔 1s
                await new Promise(r => setTimeout(r, 1000));
            }
        })();
    }

    function openWechatQrModal(sessionKey, qrcodeUrl, qrcodeLink) {
        wechatQrState.sessionKey = sessionKey;
        let modal = document.getElementById('wechat-qr-modal');
        if (!modal) {
            modal = document.createElement('div');
            modal.id = 'wechat-qr-modal';
            modal.className = 'modal-overlay';
            modal.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.5);display:flex;align-items:center;justify-content:center;z-index:1000';
            modal.innerHTML = `
                <div style="background:var(--bg-primary,#fff);border-radius:12px;padding:24px;max-width:360px;width:90%;text-align:center">
                    <h3 style="margin:0 0 12px">微信扫码登录</h3>
                    <div id="wechat-qr-img" style="background:#f5f5f5;border-radius:8px;padding:12px;margin-bottom:8px"></div>
                    <div id="wechat-qr-link" style="font-size:11px;color:var(--text-muted);margin-bottom:8px"></div>
                    <div id="wechat-qr-status" style="font-size:13px;color:var(--text-muted);margin-bottom:12px">请用手机微信扫描二维码...</div>
                    <div id="wechat-qr-verify-row" style="display:none;gap:8px;justify-content:center;margin-bottom:12px">
                        <input id="wechat-qr-verify-input" type="text" inputmode="numeric" placeholder="手机微信显示的数字" style="flex:1;padding:6px 10px;border:1px solid var(--border-color,#ddd);border-radius:6px">
                        <button id="wechat-qr-verify-submit" class="btn btn-primary btn-sm">提交</button>
                    </div>
                    <div style="display:flex;gap:8px;justify-content:center">
                        <button id="wechat-qr-close" class="btn btn-secondary">关闭</button>
                        <button id="wechat-qr-refresh" class="btn btn-primary">刷新二维码</button>
                    </div>
                </div>`;
            document.body.appendChild(modal);
            modal.querySelector('#wechat-qr-close').addEventListener('click', () => {
                modal.classList.add('hidden');
                wechatQrState.generation++;  // 取消轮询循环
            });
            modal.querySelector('#wechat-qr-refresh').addEventListener('click', refreshWechatQr);
            modal.querySelector('#wechat-qr-verify-submit').addEventListener('click', submitWechatVerifyCode);
            modal.querySelector('#wechat-qr-verify-input').addEventListener('keydown', (e) => {
                if (e.key === 'Enter') submitWechatVerifyCode();
            });
        }
        modal.classList.remove('hidden');
        showWechatVerifyInput(false);
        renderWechatQr(qrcodeUrl, qrcodeLink);
        setWechatQrStatus('请用手机微信扫描二维码...');
        startWechatQrPolling();
    }

    // ===== 安装渠道 =====
    window.installChannel = async function(channelId) {
        try {
            // 调用 POST install API 注册渠道
            await API.post(`/api/channels/${channelId}/install`, {});

            // 关闭模态框
            document.getElementById('install-channel-modal')?.classList.add('hidden');

            // 刷新渠道列表
            await loadChannels();

            // 自动打开新渠道的配置面板
            selectChannel(channelId);
        } catch (e) {
            console.error('[Channels] 安装渠道失败:', e);
            alert('安装渠道失败: ' + e.message);
        }
    };

    // ===== 加载可安装渠道 =====
    async function loadAvailableChannels() {
        const list = document.getElementById('available-channels-list');
        if (!list) return;

        list.innerHTML = '<div class="empty-page"><p>加载中...</p></div>';

        try {
            const channels = await API.get('/api/channels/available');
            if (!channels || channels.length === 0) {
                list.innerHTML = '<div class="empty-page"><p>没有新的渠道可安装</p><p style="font-size:11px;color:var(--text-muted)">所有已发现的渠道都已注册</p></div>';
                return;
            }

            list.innerHTML = channels.map(ch => `
                <div class="card" style="margin-bottom:8px">
                    <div class="card-header">
                        <span class="card-title">${getChannelIcon(ch.id)} ${escapeHtml(ch.name || ch.id)}</span>
                        <span class="status-badge status-available">可安装</span>
                    </div>
                    <div class="card-body">
                        <div style="font-size:12px;color:var(--text-secondary)">${escapeHtml(ch.description || '')}</div>
                        <div style="font-size:11px;color:var(--text-muted);margin-top:4px">
                            版本: ${escapeHtml(ch.version || '0.1.0')}
                        </div>
                    </div>
                    <div class="card-footer">
                        <button class="btn btn-primary btn-sm" data-action="install-channel" data-id="${escapeAttr(ch.id)}">安装并配置</button>
                    </div>
                </div>
            `).join('');
        } catch (e) {
            console.error('[Channels] 加载可安装渠道失败:', e);
            list.innerHTML = '<div class="empty-page"><p>加载失败</p></div>';
        }
    }

    // ===== 初始化 =====
    function init() {
        // 列表/配置区/安装弹窗都用事件委托：容器只挂一次，之后重写 innerHTML 不受影响
        bindActions('channels-list', {
            'select-channel': el => selectChannel(el.dataset.id),
            // 原 onclick="event.stopPropagation();selectChannel(...)"：阻止冒泡到卡片，避免重复选中
            'config-channel': (el, event) => { event.stopPropagation(); selectChannel(el.dataset.id); },
            // 原 onclick="event.stopPropagation()"：勾选控件不触发卡片选中
            'toggle-channel': (el, event) => { event.stopPropagation(); },
        });
        bindActions('channels-list', {
            'toggle-channel': el => toggleChannel(el.dataset.id, el.checked),
        }, 'change');
        bindActions('channel-config-actions', {
            'channel-action': el => executeChannelAction(el.dataset.channelId, el.dataset.actionId),
        });
        bindActions('available-channels-list', {
            'install-channel': el => installChannel(el.dataset.id),
        });

        document.getElementById('btn-install-channel')?.addEventListener('click', async () => {
            document.getElementById('install-channel-modal')?.classList.remove('hidden');
            await loadAvailableChannels();
        });
        document.getElementById('btn-save-channel-config')?.addEventListener('click', saveChannelConfig);

        window.bindRefreshButton('channels-refresh', loadChannels);

        loadChannels();
    }

    document.addEventListener('DOMContentLoaded', init);
})();
