/**
 * Crescent Grimoire — WebSocket 客户端共享层
 * 封装连接管理、频道订阅、自动重连、心跳机制。
 */

class CrescentWS {
    constructor(options = {}) {
        this._ws = null;
        this._channels = new Set();
        this._handlers = new Map();   // channel -> [callback, ...]
        this._reconnectDelay = 1000;
        this._maxReconnectDelay = 30000;
        this._heartbeatInterval = null;
        this._reconnecting = false;
        this._closed = false;
        this._options = Object.assign({
            url: null,
            onStatusChange: null,  // (status: 'connected'|'disconnected'|'reconnecting') => void
        }, options);
    }

    /** 连接到 WebSocket 服务器 */
    connect(url) {
        if (url) this._options.url = url;
        if (!this._options.url) {
            const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
            this._options.url = `${protocol}//${location.host}/ws`;
        }
        this._closed = false;
        this._doConnect();
    }

    _doConnect() {
        try {
            this._ws = new WebSocket(this._options.url);
        } catch (e) {
            console.error('[WS] 连接失败:', e);
            this._scheduleReconnect();
            return;
        }

        this._ws.onopen = () => {
            console.log('[WS] 已连接');
            this._reconnectDelay = 1000;
            this._reconnecting = false;
            this._notifyStatus('connected');
            this._startHeartbeat();
            // 重连后重新订阅之前的频道
            for (const ch of this._channels) {
                this._send({ type: 'subscribe', channel: ch });
            }
        };

        this._ws.onmessage = (event) => {
            try {
                const data = JSON.parse(event.data);
                // 心跳响应忽略
                if (data.event === 'pong' || data.type === 'pong') return;
                // 分发到对应频道
                const channel = data.channel || 'chat';
                const handlers = this._handlers.get(channel) || [];
                handlers.forEach(h => {
                    try { h(data); } catch (e) { console.error('[WS] Handler error:', e); }
                });
                // 也分发给通配符 '*' 监听器
                const wildcardHandlers = this._handlers.get('*') || [];
                wildcardHandlers.forEach(h => {
                    try { h(data); } catch (e) { console.error('[WS] Handler error:', e); }
                });
            } catch (e) {
                console.error('[WS] 消息解析失败:', e);
            }
        };

        this._ws.onclose = (event) => {
            console.log(`[WS] 连接关闭 (code=${event.code})`);
            this._stopHeartbeat();
            this._notifyStatus('disconnected');
            if (!this._closed) {
                this._scheduleReconnect();
            }
        };

        this._ws.onerror = (error) => {
            console.error('[WS] 错误:', error);
        };
    }

    /** 订阅频道 */
    subscribe(channel, callback) {
        this._channels.add(channel);
        if (!this._handlers.has(channel)) {
            this._handlers.set(channel, []);
        }
        if (callback) this._handlers.get(channel).push(callback);
        if (this._ws && this._ws.readyState === WebSocket.OPEN) {
            this._send({ type: 'subscribe', channel });
        }
    }

    /** 取消订阅 */
    unsubscribe(channel) {
        this._channels.delete(channel);
        this._handlers.delete(channel);
        if (this._ws && this._ws.readyState === WebSocket.OPEN) {
            this._send({ type: 'unsubscribe', channel });
        }
    }

    /** 注册通配符监听器（接收所有频道的消息） */
    onMessage(callback) {
        if (!this._handlers.has('*')) this._handlers.set('*', []);
        this._handlers.get('*').push(callback);
    }

    /** 发送消息到服务器 */
    send(data) {
        this._send(data);
    }

    _send(data) {
        if (this._ws && this._ws.readyState === WebSocket.OPEN) {
            this._ws.send(JSON.stringify(data));
        }
    }

    _scheduleReconnect() {
        if (this._reconnecting) return;
        this._reconnecting = true;
        this._notifyStatus('reconnecting');
        console.log(`[WS] ${this._reconnectDelay / 1000}s 后重连...`);
        setTimeout(() => {
            this._reconnectDelay = Math.min(this._reconnectDelay * 1.5, this._maxReconnectDelay);
            this._doConnect();
        }, this._reconnectDelay);
    }

    _startHeartbeat() {
        this._stopHeartbeat();
        this._heartbeatInterval = setInterval(() => {
            this._send({ type: 'ping' });
        }, 25000);
    }

    _stopHeartbeat() {
        if (this._heartbeatInterval) {
            clearInterval(this._heartbeatInterval);
            this._heartbeatInterval = null;
        }
    }

    _notifyStatus(status) {
        if (this._options.onStatusChange) {
            this._options.onStatusChange(status);
        }
    }

    /** 断开连接 */
    disconnect() {
        this._closed = true;
        this._stopHeartbeat();
        if (this._ws) {
            this._ws.close(1000, 'User disconnect');
        }
    }
}

// 全局实例
window.crescentWS = new CrescentWS({
    onStatusChange: (status) => {
        const dot = document.getElementById('health-indicator');
        if (!dot) return;
        dot.className = 'health-dot';
        if (status === 'connected') {
            dot.classList.add('health-ok');
            dot.title = '系统状态：正常';
        } else if (status === 'reconnecting') {
            dot.classList.add('health-warn');
            dot.title = '系统状态：重连中...';
        } else {
            dot.classList.add('health-error');
            dot.title = '系统状态：断开连接';
        }
    }
});
