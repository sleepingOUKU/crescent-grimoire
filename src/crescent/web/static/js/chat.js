/**
 * chat.js — 对话页前端逻辑 v8
 * 改造点：
 *   1. 左侧栏：仅"活跃会话列表" + "新建会话"，workspace 信息在会话详情/路由标签展示
 *   2. 右侧任务面板：新增展开按钮（collapsed 状态可见）
 *   3. 任务执行过程可视化：completed 卡片内嵌执行步骤时间线
 *   4. 任务完成后状态正确转换（submitted → completed，不再残留"已提交"）
 */

(function() {
    'use strict';

    const API = window.CrescentAPI;
    const ws = window.crescentWS;
    let currentSessionId = '';
    let currentWorkspaceId = '';
    let currentSessionType = 'regular';  // 'regular' | 'general' | 'channel'
    let messages = [];
    // 历史消息分页状态：offset 由 messages.length 推出（已加载即尾部连续窗口），
    // hasMore 来自 /messages 接口的 has_more 字段
    let historyPagination = { hasMore: false, loading: false };
    const HISTORY_PAGE_SIZE = 10;
    let runningTasks = [];
    // 排队中任务（由 queue_status 事件维护）: task_id -> {description, position}
    let queuedTasks = new Map();
    let interventionTargetTaskId = null;  // 干预弹窗当前目标任务 ID
    let pendingIntervention = null;
    let pendingNewSession = false;
    let currentSessionReadonly = false;  // 渠道助手会话只读标记
    let pendingImages = [];  // 待发送的图片引用列表 (ImageRef dict)
    // 子 Agent 的 start 事件可能早于 batch_start 到达（native delegation
    // 逐个入队时尤其常见）。先缓存，批次 DOM 建好后回放，避免条目一直停在 waiting。
    const pendingSubAgentEvents = new Map(); // batch key -> [{event, payload}]

    // ===== 流式回复管理 =====
    // 以 request_id 为主键（同一会话可并发多条流，互不覆盖）；
    // sessionStreams 维护 session_id -> Set<request_id> 索引，供会话维度查询。
    const streamCache = new Map();  // request_id -> {request_id, session_id, es, full, segments, status, bubbleEl, touched}
    const sessionStreams = new Map();  // session_id -> Set<request_id>
    const STREAM_FINAL_TTL = 5 * 60 * 1000;  // 5min TTL for done/waiting streams
    const STREAM_MAX_LIVE = 5;  // LRU capacity
    let streamingSessionId = null;  // 标记当前正在发起流式请求的 session（解决 WS 竞态）
    let segInstSeq = 0;  // 段 DOM 实例计数器：同一 seg_id 在多轮循环中会复用，用实例 id 区分

    // ===== 流式渲染性能诊断（定位「result 段不流式渲染」）=====
    // 目的：分别量化主线程在每条 token 上的三类耗时——
    //   1) mdMax：marked 解析本身的耗时（前端若含超长 markdown 才可能成为瓶颈）
    //   2) htmlMax：innerHTML 写入 + 子树 reflow 的耗时（关键路径，逐 token 跑）
    //   3) scrollMax：scrollTop=scrollHeight 触发的强 layout 读耗时（关键路径）
    //   4) gapMax：两次 token 事件的真实间隔（含主线程被阻塞时间）
    // 三栏拆开后能精确定位「result 段渲染卡顿」到底是 parse / DOM 还是滚动触发的。
    // 置 false 可一键关闭全部诊断日志。
    // [临时诊断 2026-09-24] 三栏探针：复测「流式渲染卡顿」时开启，复测后改回 false。
    const STREAM_PERF_LOG = true;
    const _perfNow = () => (window.performance && performance.now ? performance.now() : Date.now());
    const _perfLabel = (p) => {
        if (!p) return '';
        const renders = p.resultRenders || 0;
        const avgMd = renders ? (p.renderMs / renders).toFixed(1) : '0';
        const avgHtml = renders ? (p.innerHtmlMs / renders).toFixed(1) : '0';
        // scrollAvg 现在按 rAF 计（不再是逐 token）：scrollCalls 是实际 scrollTop
        // 调用次数，rAF 节流后 ≈ 帧数。主人复测时应看到 scrollCalls 远小于
        // resultTokens、scrollMs 累计骤降。
        const avgScroll = p.scrollCalls ? (p.scrollMs / p.scrollCalls).toFixed(1) : '0';
        return `tokens=${p.resultTokens} renders=${renders} chars=${p.resultChars} ` +
            `mdAvg=${avgMd}ms mdMax=${p.renderMax.toFixed(0)}ms ` +
            `htmlAvg=${avgHtml}ms htmlMax=${p.innerHtmlMax.toFixed(0)}ms ` +
            `scrollAvg=${avgScroll}ms scrollMax=${p.scrollMax.toFixed(0)}ms ` +
            `(scrollCalls=${p.scrollCalls}) ` +
            `gapMax=${p.gapMax.toFixed(0)}ms slowGaps=${p.slowGaps}`;
    };

    function _indexSessionStream(sessionId, requestId) {
        if (!sessionId || !requestId) return;
        if (!sessionStreams.has(sessionId)) sessionStreams.set(sessionId, new Set());
        sessionStreams.get(sessionId).add(requestId);
    }

    function _unindexSessionStream(sessionId, requestId) {
        if (!sessionId) return;
        const set = sessionStreams.get(sessionId);
        if (set) {
            set.delete(requestId);
            if (set.size === 0) sessionStreams.delete(sessionId);
        }
    }

    function _hasSessionStream(sessionId) {
        const set = sessionStreams.get(sessionId);
        return !!set && set.size > 0;
    }

    function _firstSessionStream(sessionId) {
        const set = sessionStreams.get(sessionId);
        if (!set || set.size === 0) return null;
        for (const rid of set) {
            const rec = streamCache.get(rid);
            if (rec) return rec;
        }
        return null;
    }

    // ===== 子 Agent 批量执行常量 =====
    const SPAWN_SUB_TASKS = 'spawn_sub_tasks';

    function _authToken() {
        return localStorage.getItem('crescent-auth-token') || '';
    }

    /** 构造图片 URL：<img> 标签无法携带 Authorization 头，鉴权开启时附加 query token */
    function buildImageUrl(path) {
        const token = _authToken();
        return `/api/images/file?path=${encodeURIComponent(path)}${token ? '&token=' + encodeURIComponent(token) : ''}`;
    }

    function enforceStreamLru() {
        if (streamCache.size <= STREAM_MAX_LIVE) return;
        const oldest = [...streamCache.entries()]
            .filter(([, r]) => r.status !== 'streaming')
            .sort((a, b) => (a[1].touched || 0) - (b[1].touched || 0))[0];
        if (oldest) {
            oldest[1].es?.close();
            _unindexSessionStream(oldest[1].session_id, oldest[0]);
            streamCache.delete(oldest[0]);
        }
    }

    function closeStream(requestId, opts) {
        const rec = streamCache.get(requestId);
        if (!rec) return;
        rec.es?.close();
        _unindexSessionStream(rec.session_id, requestId);
        if (opts?.keepFinal && (rec.status === 'done' || rec.status === 'waiting_children')) {
            setTimeout(() => streamCache.delete(requestId), STREAM_FINAL_TTL);
        } else {
            streamCache.delete(requestId);
        }
        enforceStreamLru();
    }

    function openStream(requestId, sessionId) {
        const token = _authToken();
        const url = `/api/conversation/stream?request_id=${encodeURIComponent(requestId)}${token ? '&token=' + encodeURIComponent(token) : ''}`;
        const es = new EventSource(url);
        const rec = {
            request_id: requestId,
            session_id: sessionId,
            es: es,
            full: '',
            segments: {},
            status: 'streaming',
            bubbleEl: null,
            touched: Date.now(),
        };
        streamCache.set(requestId, rec);
        _indexSessionStream(sessionId, requestId);
        bindStreamHandlers(es, sessionId, rec);
    }

    function bindStreamHandlers(es, sessionId, rec) {
        if (!rec) rec = streamCache.get(rec?.request_id || sessionId);
        if (!rec) return;

        // 【诊断日志】SSE 事件接收统计：用于区分"SSE 没推到"与"收到了但没渲染"
        const diag = rec._diag = {
            open: 0, token: 0, close: 0, tool_start: 0, tool_end: 0,
            heartbeat: 0, errors: 0, last_seq: null,
            t0: Date.now(), last_t: Date.now(),
        };
        // 渲染性能计数器（三栏分开）：
        //   renderMs/    renderMax:        result 段的 marked.parse 耗时
        //   innerHtmlMs/ innerHtmlMax:     innerHTML 写入 + 子树 reflow 耗时
        //   scrollMs/    scrollMax/        scrollTop = scrollHeight 触发的强 layout 读耗时
        //   scrollCalls:                   实际 scrollTop 调用次数（setTimeout(33) 节流后 ≈ 30fps 帧数）
        // gapMax 记录两次 token 处理之间的真实间隔（含主线程被阻塞时间）。
        const perf = rec._perf = {
            resultTokens: 0, resultRenders: 0, resultChars: 0,
            renderMs: 0, renderMax: 0,
            innerHtmlMs: 0, innerHtmlMax: 0,
            scrollMs: 0, scrollMax: 0, scrollCalls: 0,
            gapMax: 0, slowGaps: 0, lastTokenT: 0,
        };
        // per-stream setTimeout(33) 节流句柄：token 来时只 schedule，不在这里做 scrollTop，
        // 同一窗口（≈33ms）的多次 token 合并成一次 scrollTop，等效 30fps 上限；
        // 与 rAF 不同点是速率与显示器刷新率解耦（60/120/144Hz 都能稳定在 30fps），
        // 解决逐 token 强 layout 读风暴导致主线程饱和、EventSource 队列积压 5s+ 的问题，
        // 详见 docs/设计文档/Web层.md）
        rec._scrollTimer = null;
        const diagLog = (label, extra) => {
            console.info(`[StreamDiag] [${label}] req=${rec.request_id} ` +
                `open=${diag.open} token=${diag.token} close=${diag.close} ` +
                `tool_start=${diag.tool_start} tool_end=${diag.tool_end} ` +
                `hb=${diag.heartbeat} err=${diag.errors} last_seq=${diag.last_seq} ` +
                `isCurrent=${sessionId === currentSessionId} hasBubble=${!!rec.bubbleEl} ` +
                `esState=${es.readyState}(0=CONNECTING,1=OPEN,2=CLOSED)` +
                (extra ? ` | ${extra}` : ''));
        };
        const diagStamp = (e) => {
            try { diag.last_seq = JSON.parse(e.data)?.seq ?? diag.last_seq; } catch (_) {}
            diag.last_t = Date.now();
        };
        // seq 去重：SSE 首次连接会先回放 stream_drafts 再消费实时队列，断线重连/刷新
        // 恢复同理，两段存在重叠区；按 seq 单调性统一跳过重复事件，避免重复渲染
        const dupBySeq = (data) => {
            if (!data || data.seq == null) return false;
            if (rec.last_seq != null && data.seq <= rec.last_seq) return true;
            rec.last_seq = data.seq;
            return false;
        };
        console.info(`[StreamDiag] [bind] req=${rec.request_id} session=${sessionId}`);

        es.addEventListener('open', () => {
            // EventSource 连接层 open（非 segment_open）：连接建立/重连成功
            console.info(`[StreamDiag] [es-open] req=${rec.request_id} esState=${es.readyState}`);
        });

        es.addEventListener('segment_open', (e) => {
            diag.open++;
            diagStamp(e);
            const data = JSON.parse(e.data);
            if (dupBySeq(data)) return;
            const { kind, seg_id } = data;
            diagLog('segment_open', `kind=${kind} seg_id=${seg_id}`);
            const inst = ++segInstSeq;  // 每次 segment_open 都分配唯一实例 id（多轮循环 seg_id 会复用）
            rec.segments[seg_id] = { kind, text: '', inst, t0: _perfNow() };
            rec.touched = Date.now();
            // tool_call / summary segments: hidden from UI (tool_call -> chip events, summary -> internal use)
            if (sessionId === currentSessionId && kind !== 'tool_call' && kind !== 'summary') {
                createSegmentBubble(kind, seg_id, inst, rec);
            }
        });

        es.addEventListener('token', (e) => {
            diag.token++;
            diagStamp(e);
            // 每收到 100 个 token 汇总一次，避免刷屏
            if (diag.token % 100 === 0) diagLog('token-progress');
            const data = JSON.parse(e.data);
            if (dupBySeq(data)) return;
            const { content, seg_id, session_id: evtSid } = data;
            const sid = evtSid || sessionId;
            if (!rec) return;
            // 真实 token 到达间隔：若主线程被上一次渲染阻塞，这里会直接体现出来
            if (STREAM_PERF_LOG && perf.lastTokenT) {
                const gap = _perfNow() - perf.lastTokenT;
                if (gap > perf.gapMax) perf.gapMax = gap;
                if (gap > 500) {
                    perf.slowGaps++;
                    console.warn(`[StreamPerf] token-gap ${gap.toFixed(0)}ms req=${rec.request_id} seq=${data.seq} ${_perfLabel(perf)}`);
                }
            }
            perf.lastTokenT = _perfNow();
            rec.full += content;
            rec.touched = Date.now();
            // 恢复流：父任务汇总阶段重新产出 token，说明 delegation 已收齐、执行已接续。
            // 此时必须把状态与徽标从「等待子 Agent 完成」切回生成中，否则整个汇总
            // 阶段徽标都停留在等待态（后端已改为等待期不结束同一 request）。
            if (rec.status === 'waiting_children') {
                rec.status = 'streaming';
                if (sid === currentSessionId && rec.bubbleEl) {
                    const wBadge = rec.bubbleEl.querySelector('.stream-status');
                    if (wBadge) {
                        wBadge.textContent = '生成中';
                        wBadge.classList.remove('waiting');
                    }
                }
            }
            // 纯文本（OUTSIDE）token 没有对应的 segment_open：懒创建 result 段，
            // 否则纯文本回复在整个流式期间无气泡、界面空白（修复 bug 1.1）。
            // 已 closed 的段视为不存在：防止 seg_id 复用时 token 串入上一轮已关闭的
            // 思考块，导致流式光标残留在旧思考段末尾。
            const isPlainNew = !rec.segments[seg_id] || rec.segments[seg_id].closed;
            // 纯空白 OUTSIDE token（标签间换行/缩进）不触发懒创建：否则每个
            // agent_loop 都会在“最终结果”区多创建一个空气泡，呈现多余换行。
            // 已有纯文本段时仍需 append，避免丢失段落间换行。
            if (isPlainNew && !content.trim()) return;
            if (isPlainNew) {
                const inst = ++segInstSeq;
                rec.segments[seg_id] = { kind: 'plain', text: '', inst, t0: _perfNow() };
                if (sid === currentSessionId) {
                    createSegmentBubble('result', seg_id, inst, rec);
                }
            }
            // Skip rendering for tool_call / summary / delegation segments.
            // delegation is a control declaration, not user-facing response text.
            const seg = rec.segments[seg_id];
            if (seg && (seg.kind === 'tool_call' || seg.kind === 'summary' || seg.kind === 'delegation')) return;
            const isResultSeg = !!seg && (seg.kind === 'result' || seg.kind === 'plain');
            if (isResultSeg && sid === currentSessionId) {
                perf.resultTokens++;
                if (STREAM_PERF_LOG && !seg._firstTok) {
                    seg._firstTok = true;
                    const age = seg.t0 ? (_perfNow() - seg.t0).toFixed(0) : '?';
                    console.info(`[StreamPerf] result-first-token req=${rec.request_id} seg=${seg_id} kind=${seg.kind} sinceSegOpen=${age}ms`);
                }
                if (STREAM_PERF_LOG && perf.resultTokens % 100 === 0) {
                    console.info(`[StreamPerf] result-progress req=${rec.request_id} seg=${seg_id} ${_perfLabel(perf)}`);
                }
            }
            if (sid === currentSessionId) {
                appendTokenToBubble(seg_id, content, rec);
            }
        });

        es.addEventListener('segment_close', (e) => {
            diag.close++;
            diagStamp(e);
            diagLog('segment_close');
            const data = JSON.parse(e.data);
            if (dupBySeq(data)) return;
            const { seg_id } = data;
            const seg = rec.segments[seg_id];
            if (seg) {
                seg.closed = true;
                if (STREAM_PERF_LOG && (seg.kind === 'result' || seg.kind === 'plain')) {
                    console.info(`[StreamPerf] result-seg-close req=${rec.request_id} seg=${seg_id} segChars=${seg.text.length} ${_perfLabel(perf)}`);
                }
                // 段已结束，移除该段末尾的流式光标
                if (rec.bubbleEl) {
                    const target = rec.bubbleEl.querySelector(`.seg-inst-${seg.inst}`);
                    if (target) removeCaret(target);
                }
            }
            // 流式期间保持思考块展开，完成后由 finalizeStreamBubble 折叠
        });

        es.addEventListener('tool_start', (e) => {
            diag.tool_start++;
            diagStamp(e);
            const data = JSON.parse(e.data);
            if (dupBySeq(data)) return;
            diagLog('tool_start', `tool=${data.tool}`);
            if (sessionId === currentSessionId) {
                // 无 thinking/result 段的循环（仅 summary+tool_call）此时还没有气泡，
                // 必须先建外壳再插 chip，否则该轮循环的工具调用在前端完全不可见
                const card = ensureStreamCard(rec);
                if (!card) return;
                const chip = document.createElement('div');
                chip.className = 'tool-chip streaming';
                chip.innerHTML = `${escapeHtml(data.tool)} ...`;
                chip.dataset.tool = data.tool;
                // call_index 用于 tool_end 精确配对：同名工具同轮出现多次时
                // 仅靠 data-tool 会错配（并发执行时尤其如此）
                chip.dataset.callIndex = (data.call_index != null) ? data.call_index : 0;
                // 线性追加：chip 落在本轮答复之后（后端在本轮响应流完后才执行工具），
                // 于是得到 think1 → answer1 → tool1 → think2 → answer2 → tool2 …
                card.appendChild(chip);
            }
        });

        es.addEventListener('tool_end', (e) => {
            diag.tool_end++;
            diagStamp(e);
            const data = JSON.parse(e.data);
            if (dupBySeq(data)) return;
            diagLog('tool_end', `tool=${data.tool} success=${data.success}`);
            if (sessionId === currentSessionId && rec.bubbleEl) {
                const card = rec.bubbleEl.querySelector('.stream-card');
                // 只更新当前仍在 streaming 状态的工具 chip，避免同名工具的状态堆叠。
                // 优先按 call_index 精确配对（单轮多工具 / 同名工具），
                // 旧事件无 call_index 时回退到按工具名取首个未完成 chip。
                let chip = null;
                if (card && data.call_index != null) {
                    chip = card.querySelector(`.tool-chip[data-call-index="${data.call_index}"].streaming`);
                }
                if (!chip && card) {
                    chip = card.querySelector(`.tool-chip[data-tool="${cssEscape(data.tool)}"].streaming`);
                }
                if (chip) {
                    chip.classList.remove('streaming');
                    chip.classList.add(data.success ? 'success' : 'failed');
                    chip.innerHTML += data.success ? ' ✅' : ' ❌';
                }
            }
        });

        es.addEventListener('done', (e) => {
            diagStamp(e);
            const data = JSON.parse(e.data);
            if (dupBySeq(data)) return;
            diagLog('done', `elapsed=${((Date.now() - diag.t0) / 1000).toFixed(1)}s fullLen=${rec.full.length}`);
            if (STREAM_PERF_LOG) {
                console.info(`[StreamPerf] done req=${rec.request_id} elapsed=${((Date.now() - diag.t0) / 1000).toFixed(1)}s fullLen=${rec.full.length} ${_perfLabel(perf)}`);
            }
            rec.status = 'done';
            rec.full = data.content || rec.full;
            rec.touched = Date.now();
            if (sessionId === currentSessionId) {
                const _ft0 = _perfNow();
                finalizeStreamBubble(rec);
                if (STREAM_PERF_LOG) {
                    console.info(`[StreamPerf] finalize req=${rec.request_id} ${(_perfNow() - _ft0).toFixed(0)}ms`);
                }
                refreshContextInfo(sessionId);
            }
            // 保留 rec 到父任务最终完成：子 Agent 的 WS 事件可能在该 SSE
            // 结束之后才到达，需要依赖 rec.bubbleEl 创建/更新 delegation 卡片。
            rec.es?.close();
            setTimeout(() => {
                if (streamCache.get(rec.request_id) === rec && rec.status === 'waiting_children') {
                    closeStream(rec.request_id);
                }
            }, STREAM_FINAL_TTL);
            streamingSessionId = null;  // 流式完成，清除标记
        });

        es.addEventListener('paused', () => {
            rec.status = 'paused';
            rec.touched = Date.now();
            if (sessionId === currentSessionId && rec.bubbleEl) {
                const card = rec.bubbleEl.querySelector('.stream-card');
                const badge = rec.bubbleEl ? rec.bubbleEl.querySelector('.stream-status') : null;
                if (badge) badge.textContent = '⏸ 已暂停';
            }
        });

        es.addEventListener('waiting_children', (e) => {
            const data = JSON.parse(e.data);
            rec.task_id = data.task_id || rec.task_id;
            rec.status = 'waiting_children';
            rec.touched = Date.now();
            if (!rec.bubbleEl && sessionId === currentSessionId) ensureStreamCard(rec);
            if (sessionId === currentSessionId && rec.bubbleEl) {
                const badge = rec.bubbleEl.querySelector('.stream-status');
                if (badge) badge.textContent = '等待子 Agent 完成';
            }
            // 等待态不是终态：后端会保活本 request（不发结束信号、不清理），
            // 父任务汇总阶段的事件将继续从同一 EventSource 送达同一气泡。
            // 因此这里**不能**关流——关掉会导致汇总阶段的 token 全部丢失，
            // 只在子 Agent 卡片之后留下空白（docs/设计文档/执行层.md）。
        });

        es.addEventListener('cancelled', () => {
            rec.status = 'cancelled';
            if (sessionId === currentSessionId && rec.bubbleEl) {
                const card = rec.bubbleEl.querySelector('.stream-card');
                const badge = rec.bubbleEl ? rec.bubbleEl.querySelector('.stream-status') : null;
                if (badge) { badge.textContent = '已停止生成'; badge.classList.add('cancelled'); }
                removeCaret(rec.bubbleEl);
            }
            closeStream(rec.request_id);
        });

        es.addEventListener('error', (e) => {
            diag.errors++;
            try {
                const data = JSON.parse(e.data);
                diagLog('error-event', `msg=${data.message}`);
                console.error('[Stream] Error:', data.message);
                if (sessionId === currentSessionId && !rec.bubbleEl) ensureStreamCard(rec);
                if (sessionId === currentSessionId && rec.bubbleEl) {
                    const card = rec.bubbleEl.querySelector('.stream-card');
                    const badge = rec.bubbleEl ? rec.bubbleEl.querySelector('.stream-status') : null;
                    if (badge) { badge.textContent = '⚠ 错误'; badge.classList.add('error'); }
                    // 卡片内展示错误详情（此前仅改徽标，失败原因用户不可见）
                    if (card && data.message) {
                        let errEl = card.querySelector('.stream-error-msg');
                        if (!errEl) {
                            errEl = document.createElement('div');
                            errEl.className = 'stream-error-msg';
                            errEl.style.cssText = 'margin-top:8px;padding:8px 12px;border-radius:var(--radius-sm);background:var(--bg-hover);color:var(--danger);font-size:13px;white-space:pre-wrap;word-break:break-word';
                            card.appendChild(errEl);
                        }
                        errEl.textContent = data.message;
                    }
                    removeCaret(rec.bubbleEl);
                }
            } catch (err) {
                // EventSource connection error (not a named event)
                console.warn('[Stream] Connection error, will auto-reconnect');
            }
        });

        es.addEventListener('heartbeat', () => {
            diag.heartbeat++;
            diagLog('heartbeat', `since_last_evt=${((Date.now() - diag.last_t) / 1000).toFixed(1)}s`);
        });

        es.onerror = () => {
            // Browser auto-reconnects; if runner is dead it will eventually 404
            diagLog('es-error', `EventSource 连接异常（浏览器将自动重连）`);
        };
    }

    // --- Streaming bubble DOM ---

    /**
     * 流式文本后处理：与后端 normalize_llm_text 保持一致的规则。
     * - 合并连续空白（空格/制表符/不换行空格）为单个空格
     * - 去除相邻 CJK 字符之间的空格（中文 token 级分词间距）
     * - thinking 段：将 || 思维分隔符转为换行，使多步推理分段展示
     * 这样即使在逐 token 流式追加时，也能实时呈现干净的文本，而非原始 token 碎片。
     */
    function normalizeStreamText(raw, kind) {
        if (!raw) return '';
        let s = raw.replace(/[ \t ]+/g, ' ');
        let prev;
        do {
            prev = s;
            s = s.replace(/([\u3400-\u4dbf\u4e00-\u9fff])[ \t ]+([\u3400-\u4dbf\u4e00-\u9fff])/g, '$1$2');
        } while (s !== prev);
        if (kind === 'thinking') {
            s = s.replace(/\s*\|\|\s*/g, '\n');
        }
        return s;
    }

    // 线性展示：思考块 / 答复气泡 / 工具chip / 子Agent批次一律按事件到达顺序
    // appendChild 到 stream-card 末尾。曾经的「执行过程区 vs 最终结果区」分界
    // （result-divider）已移除——协议统一后 ANSWER 每轮都可能出现，靠 finish
    // 标注推断落位要引入一整套状态机（暂定/降级）；而「任务是否完成」由独立的
    // done 事件判定，前端无需知道哪一条是交付物，顺序本身就是它该在的位置。

    /**
     * 确保流式卡片外壳存在（wrapper + td-card + stream-card + 占位分割线 + footer），
     * 返回 stream-card 元素。循环无 thinking/result 段（仅 summary+tool_call）时，
     * 也需靠它承接工具 chip，否则整轮循环在前端不可见。
     */
    function ensureStreamCard(rec) {
        const area = messagesArea();
        if (!area) return null;

        if (!rec.bubbleEl) {
            const wrapper = document.createElement('div');
            wrapper.className = 'inline-task-card inline-task-card-streaming';
            wrapper.dataset.req = rec.request_id;
            area.appendChild(wrapper);
            rec.bubbleEl = wrapper;

            const tdCard = document.createElement('div');
            tdCard.className = 'td-card';
            wrapper.appendChild(tdCard);

            const header = document.createElement('div');
            header.className = 'td-header';
            header.innerHTML = `<span class="td-status-icon">${svgIcon('icon-running', 16, 'icon-spin')}</span><span class="td-title">任务执行中...</span>`;
            tdCard.appendChild(header);

            const card = document.createElement('div');
            card.className = 'stream-card';
            tdCard.appendChild(card);

            const tdFooter = document.createElement('div');
            tdFooter.className = 'td-footer';
            const badge = document.createElement('span');
            badge.className = 'stream-status';
            badge.textContent = '生成中';
            tdFooter.appendChild(badge);
            const btn = document.createElement('button');
            btn.className = 'stream-cancel-btn';
            btn.textContent = '停止';
            btn.onclick = () => cancelStream(rec.request_id);
            tdFooter.appendChild(btn);
            tdCard.appendChild(tdFooter);
        }

        return rec.bubbleEl.querySelector('.stream-card');
    }

    /**
     * 按事件到达顺序追加一个段的气泡外壳（线性展示，见上方 renderFullFromBuffer 前的说明）。
     *
     * 三个 kind 的落位一律是「追加到末尾」：
     *   thinking → 可折叠的思考块
     *   result   → markdown 答复气泡（中途与收尾的答复同等对待，都是模型说的话）
     *   tool_call→ 空占位（真实工具调用由 tool_start 建 chip 呈现）
     *
     * 顺序天然正确：后端的工具执行发生在该轮 LLM 响应流完之后，所以「本轮答复 →
     * 该轮工具chip」的到达顺序与模型输出的 `[[ANSWER]] → [[TOOL]]` 一致。
     */
    function createSegmentBubble(kind, segId, instId, rec) {
        const card = ensureStreamCard(rec);
        if (!card) return;

        if (kind === 'thinking') {
            const details = document.createElement('details');
            details.className = `think-block think-seg-${segId}`;
            details.innerHTML = `<summary>思考过程</summary><div class="think-body seg-${segId} seg-inst-${instId}"></div>`;
            card.appendChild(details);
        } else if (kind === 'result') {
            const div = document.createElement('div');
            div.className = `result-bubble markdown-body seg-${segId} seg-inst-${instId}`;
            card.appendChild(div);
        } else if (kind === 'tool_call') {
            const div = document.createElement('div');
            div.className = `tool-call-seg seg-${segId} seg-inst-${instId}`;
            card.appendChild(div);
        }

        const area = messagesArea();
        if (area) area.scrollTop = area.scrollHeight;
    }

    function appendTokenToBubble(segId, content, rec) {
        if (!rec.bubbleEl) return;
        const seg = rec.segments[segId];
        if (!seg) return;
        // 用唯一实例 id 定位，避免多轮循环 seg_id 复用时命中旧节点（修复 agent_loop 数据串台）
        const target = rec.bubbleEl.querySelector(`.seg-inst-${seg.inst}`);
        if (target) {
            // 累积原始 token 到段缓冲
            seg.text += content;
            // result 段使用 markdown 渲染（与完成后 buildStreamCardInner 一致）
            if (seg.kind === 'result' || seg.kind === 'plain') {
                const _t0 = _perfNow();
                const renderedHtml = renderMarkdown(seg.text);
                const _t1 = _perfNow();
                target.innerHTML = renderedHtml;
                const _t2 = _perfNow();
                const p = rec._perf;
                if (p) {
                    p.resultRenders++;
                    p.resultChars = seg.text.length;
                    // 三栏分开累加：parse / DOM 写（滚动在 rAF 里量）
                    const mdMs = _t1 - _t0;
                    const htmlMs = _t2 - _t1;
                    p.renderMs += mdMs;
                    if (mdMs > p.renderMax) p.renderMax = mdMs;
                    p.innerHtmlMs += htmlMs;
                    if (htmlMs > p.innerHtmlMax) p.innerHtmlMax = htmlMs;
                    if (STREAM_PERF_LOG && (mdMs > 100 || htmlMs > 100)) {
                        console.warn(`[StreamPerf] render slow md=${mdMs.toFixed(0)}ms html=${htmlMs.toFixed(0)}ms req=${rec.request_id} chars=${seg.text.length} ${_perfLabel(p)}`);
                    }
                }
            } else {
                target.textContent = normalizeStreamText(seg.text, seg.kind);
                // Add/update caret
                let caret = target.querySelector('.caret');
                if (!caret) {
                    caret = document.createElement('span');
                    caret.className = 'caret';
                    caret.textContent = '▍';
                }
                target.appendChild(caret);
            }
        }
        // 滚动：setTimeout(33) 节流到每 33ms 一次（≈30fps 上限）。详见 _scheduleScroll /
        // _doScrollTopAndMeasure 注释。关键点：这里的 sync scrollTop 已被替换，目的是
        // 消除逐 token 强 layout 读导致的主线程饱和与 EventSource 队列积压。
        _scheduleScroll(rec);
    }

    // per-stream setTimeout(33) 节流：同一窗口（≈33ms）内多次 token 只触发一次
    // scrollTop = scrollHeight，等效 30fps 上限，不随显示器刷新率漂移；选 30fps
    // 而不是 rAF 的 60/120/144fps 是因为实测人眼对滚动连续性在 30fps 已足够平滑，
    // 而更低帧率能进一步降低主线程被强 layout 读劫持的几率。状态挂在 rec 上而不
    // 是模块级，多请求并发安全。回调里 measure 实际耗时。
    function _scheduleScroll(rec) {
        if (!rec || rec._scrollTimer !== null) return; // 本窗口已 schedule 或 rec 已失效
        rec._scrollTimer = setTimeout(() => {
            rec._scrollTimer = null;
            _doScrollTopAndMeasure(rec);
        }, 33);
    }

    function _doScrollTopAndMeasure(rec) {
        const p = rec._perf;
        const _s0 = _perfNow();
        const area = messagesArea();
        let didScroll = false;
        if (area) {
            area.scrollTop = area.scrollHeight;
            didScroll = true;
        }
        const _s1 = _perfNow();
        if (p && didScroll) {
            const scrollMs = _s1 - _s0;
            p.scrollCalls += 1;
            p.scrollMs += scrollMs;
            if (scrollMs > p.scrollMax) p.scrollMax = scrollMs;
            if (STREAM_PERF_LOG && scrollMs > 100) {
                console.warn(`[StreamPerf] scroll slow ${scrollMs.toFixed(0)}ms req=${rec.request_id} ${_perfLabel(p)}`);
            }
        }
    }

    function removeCaret(el) {
        const caret = el?.querySelector('.caret');
        if (caret) caret.remove();
    }

    function finalizeStreamBubble(rec) {
        if (!rec.bubbleEl) return;
        rec.bubbleEl.classList.remove('inline-task-card-streaming');
        rec.bubbleEl.classList.add('inline-task-card-completed');
        removeCaret(rec.bubbleEl);

        const tdCard = rec.bubbleEl.querySelector('.td-card');
        if (tdCard) {
            tdCard.classList.add('td-card-completed');
        }

        const header = rec.bubbleEl.querySelector('.td-header');
        if (header) {
            header.innerHTML = `<span class="td-status-icon">${svgIcon('icon-check', 16)}</span><span class="td-title">任务已完成</span>`;
        }

        const card = rec.bubbleEl.querySelector('.stream-card');
        if (card) {
            card.querySelectorAll('.think-body').forEach(el => {
                el.textContent = normalizeStreamText(el.textContent, 'thinking');
            });
            // 多 result 段逐一渲染（修复 bug 1.7：此前只渲染第一个 result 段）
            card.querySelectorAll('.result-bubble').forEach(el => {
                const instCls = Array.from(el.classList).find(c => c.startsWith('seg-inst-'));
                const inst = instCls ? instCls.slice('seg-inst-'.length) : null;
                let segEntry = null;
                if (inst) {
                    segEntry = Object.values(rec.segments).find(
                        s => (s.kind === 'result' || s.kind === 'plain') && String(s.inst) === inst
                    );
                }
                if (segEntry) {
                    el.innerHTML = renderMarkdown(segEntry.text);
                } else {
                    el.innerHTML = renderMarkdown(el.textContent || '');
                }
            });
        }

        rec.bubbleEl.querySelectorAll('details.think-block').forEach(d => {
            d.removeAttribute('open');
            const summary = d.querySelector('summary');
            if (summary) summary.innerHTML = '思考过程';
        });

        const tdFooter = rec.bubbleEl.querySelector('.td-footer');
        if (tdFooter) {
            tdFooter.innerHTML = '<span class="td-meta">执行完成</span>';
        } else {
            const newFooter = document.createElement('div');
            newFooter.className = 'td-footer';
            newFooter.innerHTML = '<span class="td-meta">执行完成</span>';
            tdCard?.appendChild(newFooter);
        }
    }

    async function cancelStream(requestId) {
        try {
            await API.post(`/api/conversation/stream/${requestId}/cancel`);
        } catch (e) {
            console.warn('[Stream] Cancel failed:', e.message);
        }
    }

    /**
     * 为 ES 已死的活跃流重开连接（按客户端已收 last_seq 续传）。
     * 场景：bfcache 恢复（后退/前进）时页面被冻结，EventSource 随卸载关闭且
     * 浏览器不会自动重连（readyState=CLOSED），不重开则流式输出永久停摆。
     * 连接仍存活（CONNECTING/OPEN）时不做任何事，避免双 ES 重复渲染。
     */
    function reviveStreamSource(rec, sessionId) {
        if (rec.status !== 'streaming' && rec.status !== 'waiting_children') return;
        if (rec.es && rec.es.readyState !== EventSource.CLOSED) return;
        const token = _authToken();
        const afterSeq = rec.last_seq != null ? `&after_seq=${encodeURIComponent(rec.last_seq)}` : '';
        const url = `/api/conversation/stream?request_id=${encodeURIComponent(rec.request_id)}${afterSeq}${token ? '&token=' + encodeURIComponent(token) : ''}`;
        const es = new EventSource(url);
        rec.es = es;
        bindStreamHandlers(es, sessionId, rec);
    }

    // --- Rehydrate from drafts ---
    async function rehydrateStreams(sessionId) {
        try {
            const drafts = await API.get(`/api/conversation/stream/draft?session_id=${sessionId}`);
            if (!drafts || drafts.length === 0) {
                // 即便本地草稿为空，也要把上一会话切走时留下的"孤儿"草稿补回来：
                // 上一切换时 _purgeSessionBubbleEls 清了 bubbleEl 但保留了 rec 引用，
                // 这里如果当前会话确实没有草稿就直接返回（没有可恢复的）
                return;
            }
            for (const d of drafts) {
                const existing = streamCache.get(d.request_id);
                if (existing) {
                    // 已存在同 request_id 的活跃流：复用 EventSource（避免双 ES 重复渲染），
                    // 但若 bubbleEl 已被 _purgeSessionBubbleEls 清掉（会话切换场景），
                    // 则按草稿事件流重新挂载卡片（保证切回时能看到 thinking/result/tool/子Agent）
                    if (existing.bubbleEl && existing.bubbleEl.parentNode) {
                        // 卡片仍在 DOM（页内切回/bfcache 恢复）：一般复用现有连接；
                        // ES 已死（bfcache 冻结关闭，浏览器不会自动重连）时按 last_seq 续传重开
                        reviveStreamSource(existing, sessionId);
                        continue;
                    }
                    if (sessionId === currentSessionId) {
                        try {
                            if (existing.status === 'paused') {
                                // 暂停状态不走事件重放（header 与 actions 都不同）；
                                // 列表 API 只返回 preview(末尾100字符)，需取完整 full_text 才能正确渲染
                                const full = await API.get(`/api/conversation/stream/draft/${d.request_id}?session_id=${sessionId}`);
                                if (full && full.full_text) existing.full = full.full_text;
                                renderPausedBubble(existing);
                            } else {
                                // 始终从 events.jsonl 重放：tool chip 与子 Agent 批仅存于 DOM，
                                // 切走时已被 _purgeSessionBubbleEls 移除，缓存里没有
                                const full = await API.get(`/api/conversation/stream/draft/${d.request_id}?session_id=${sessionId}`);
                                const events = Array.isArray(full.events) ? full.events : null;
                                if (events && events.length) {
                                    // hydrate=true 会重置 rec.full/segments 以保证事件流与数据完全对齐
                                    // （切走期间 live ES 可能已收过事件，缓存中的 rec.* 会比 events.jsonl 更新）
                                    rebuildStreamCardFromEvents(existing, events, { hydrate: true });
                                } else {
                                    renderFullFromBuffer(existing);
                                }
                            }
                        } catch (e) {
                            console.debug('[Chat] Re-render cached stream failed:', e.message);
                        }
                    }
                    // 重放后 ES 若已死（bfcache 冻结/终端性断连）同样续传重开，
                    // 否则卡片只显示重放快照、后续 token 全部丢失
                    reviveStreamSource(existing, sessionId);
                    continue;
                }
                if (d.status === 'paused') {
                    // 渲染暂停气泡（预览 + 继续/取消入口，修复 bug 1.11：此前为 TODO 空实现）。
                    // 列表 API 只返回 preview(末尾100字符)，需取完整 full_text 才能正确渲染。
                    const pausedFull = await API.get(`/api/conversation/stream/draft/${d.request_id}?session_id=${sessionId}`).catch(() => null);
                    const rec = { request_id: d.request_id, session_id: sessionId, es: null, full: (pausedFull && pausedFull.full_text) || d.preview || '', last_seq: d.last_seq, segments: {}, status: 'paused', bubbleEl: null, touched: Date.now() };
                    streamCache.set(d.request_id, rec);
                    _indexSessionStream(sessionId, d.request_id);
                    if (sessionId === currentSessionId) {
                        renderPausedBubble(rec);
                    }
                } else if (d.status === 'streaming') {
                    // Fetch full draft (含 events.jsonl) 并按事件回放重建卡片结构
                    const full = await API.get(`/api/conversation/stream/draft/${d.request_id}?session_id=${sessionId}`);
                    const rec = { request_id: d.request_id, session_id: sessionId, es: null, full: full.full_text || '', last_seq: d.last_seq, segments: {}, status: 'streaming', bubbleEl: null, touched: Date.now() };
                    streamCache.set(d.request_id, rec);
                    _indexSessionStream(sessionId, d.request_id);
                    if (sessionId === currentSessionId) {
                        // 优先按事件流重放（重建 thinking/result/tool/子Agent 卡片），
                        // 事件流不可用时回退到 full_text 简易渲染
                        const events = Array.isArray(full.events) ? full.events : null;
                        if (events && events.length) {
                            rebuildStreamCardFromEvents(rec, events);
                        } else {
                            renderFullFromBuffer(rec);
                        }
                    }
                    // Resume EventSource，携带 after_seq 避免服务端全量回放（修复 bug 1.6）
                    const token = _authToken();
                    const afterSeq = d.last_seq != null ? `&after_seq=${encodeURIComponent(d.last_seq)}` : '';
                    const url = `/api/conversation/stream?request_id=${encodeURIComponent(d.request_id)}${afterSeq}${token ? '&token=' + encodeURIComponent(token) : ''}`;
                    const es = new EventSource(url);
                    rec.es = es;
                    bindStreamHandlers(es, sessionId, rec);
                }
            }
        } catch (e) {
            console.debug('[Chat] Rehydrate streams failed:', e.message);
        }
    }

    /**
     * 工具 chip 的唯一键。
     * 单轮多工具场景下同一工具可能在一轮内出现多次，仅靠 tool|loop_index
     * 会让后一个 chip 覆盖 pending 表中的前一个，导致前面的 chip 状态无法落地。
     */
    function toolChipKey(evt) {
        return `${(evt && evt.tool) || ''}|${(evt && evt.loop_index != null) ? evt.loop_index : ''}|${(evt && evt.call_index != null) ? evt.call_index : ''}`;
    }

    /**
     * 按事件流回放，重建流式卡片结构（thinking 段 / result 段 / tool chip / 子 Agent 批）。
     * 与实时 SSE 渲染路径（bindStreamHandlers）共用 createSegmentBubble 入口，保证
     * 后续 token 到达时仍能通过 seg.inst 定位到正确的 DOM 节点，避免重复段落。
     * 仅在「会话切换」/「页面重载」时调用一次。
     *
     * 参数 hydrate=true 表示全新草稿（rec.full/segments 尚未初始化），需要累积；
     * hydrate=false 表示 rec 已有 live SSE 累积的缓冲，仅重新构建 DOM。
     */
    function rebuildStreamCardFromEvents(rec, events, opts) {
        const hydrate = !opts || opts.hydrate !== false;
        const area = messagesArea();
        if (!area || !rec || !Array.isArray(events)) return;
        // 全新草稿才清空缓冲；live 切回的流 rec.full/segments 已被 SSE 实时更新过
        if (hydrate) {
            rec.full = '';
            rec.segments = {};
        }
        // 提前建好外壳，createSegmentBubble 内部会复用
        ensureStreamCard(rec);
        if (!rec.bubbleEl) return;

        // 工具 chip 的成功/失败状态需要在 tool_end 时落地，这里维护一个 pending 表
        const pendingToolChips = new Map(); // tool -> chip element

        // 记录本次回放已处理的最大 seq：bindStreamHandlers 用 dupBySeq 跳过 ≤ last_seq 的事件，
        // 避免与重放产生重复 DOM（同一段被重建两次）
        let maxSeq = rec.last_seq != null ? rec.last_seq : -1;

        for (const evt of events) {
            const type = evt?.type;
            if (!type) continue;
            if (evt.seq != null && evt.seq > maxSeq) maxSeq = evt.seq;
            if (type === 'segment_open') {
                const { kind, seg_id } = evt;
                // 与实时路径一致：分配新的实例 id，seg_id 在多轮循环中会复用
                const inst = ++segInstSeq;
                rec.segments[seg_id] = { kind, text: '', inst };
                if (kind !== 'tool_call' && kind !== 'summary' && kind !== 'delegation') {
                    // 回放与实时路径同源：同样按事件顺序线性追加
                    createSegmentBubble(kind, seg_id, inst, rec);
                }
            } else if (type === 'token') {
                const { content, seg_id } = evt;
                if (!content) continue;
                if (hydrate) {
                    rec.full += content;
                    rec.touched = Date.now();
                }
                let seg = rec.segments[seg_id];
                if (!seg || seg.closed) {
                    // 纯文本懒创建段（与 bindStreamHandlers 中的逻辑保持一致）
                    const inst = ++segInstSeq;
                    seg = rec.segments[seg_id] = { kind: 'plain', text: '', inst };
                    createSegmentBubble('result', seg_id, inst, rec);
                }
                if (seg.kind === 'tool_call' || seg.kind === 'summary') continue;
                if (hydrate) seg.text += content;
                const target = rec.bubbleEl.querySelector(`.seg-inst-${seg.inst}`);
                if (target) {
                    if (seg.kind === 'result' || seg.kind === 'plain') {
                        target.innerHTML = renderMarkdown(seg.text);
                    } else {
                        target.textContent = normalizeStreamText(seg.text, seg.kind);
                    }
                }
            } else if (type === 'segment_close') {
                const { seg_id } = evt;
                const seg = rec.segments[seg_id];
                if (seg) seg.closed = true;
            } else if (type === 'tool_start') {
                const card = rec.bubbleEl.querySelector('.stream-card');
                if (!card) continue;
                if (evt.tool === SPAWN_SUB_TASKS) {
                    const wantLoop = String(evt.loop_index != null ? evt.loop_index : 0);
                    const existed = Array.from(card.querySelectorAll(`.sub-agent-batch[data-parent-task-id="${cssEscape(evt.task_id)}"]`))
                        .find(b => String(b.dataset.loopIndex) === wantLoop);
                    if (!existed) {
                        const batch = createSubAgentBatchStreaming({
                            parentTaskId: evt.task_id,
                            agents: (evt.args && evt.args.agents) || [],
                            session_id: rec.session_id,
                            loopIndex: evt.loop_index,
                        });
                        card.appendChild(batch);
                    }
                } else {
                    const chip = document.createElement('div');
                    chip.className = 'tool-chip streaming';
                    chip.textContent = `${evt.tool} ...`;
                    chip.dataset.tool = evt.tool;
                    // call_index 参与 key：同名工具在同一轮多次调用时，
                    // 仅靠 tool|loop_index 会让后一个 chip 覆盖前一个，
                    // 导致前面的 chip 永远停在 streaming 状态
                    chip.dataset.callIndex = (evt.call_index != null) ? evt.call_index : 0;
                    card.appendChild(chip);
                    pendingToolChips.set(toolChipKey(evt), chip);
                }
            } else if (type === 'tool_end') {
                const card = rec.bubbleEl.querySelector('.stream-card');
                if (!card) continue;
                if (evt.tool === SPAWN_SUB_TASKS) {
                    const loopSel = evt.loop_index != null ? `[data-loop-index="${evt.loop_index}"]` : '';
                    let batch = card.querySelector('.sub-agent-batch[data-parent-task-id="' + evt.task_id + '"]' + loopSel);
                    if (!batch) batch = card.querySelector('.sub-agent-batch[data-parent-task-id="' + evt.task_id + '"]');
                    if (batch) {
                        batch.classList.remove('streaming');
                        batch.classList.add(evt.success ? 'completed' : 'failed');
                        const statusEl = batch.querySelector('.sub-agent-batch-status');
                        if (statusEl) {
                            statusEl.classList.remove('streaming');
                            statusEl.classList.add(evt.success ? 'completed' : 'failed');
                            statusEl.textContent = evt.success ? '已完成' : '失败';
                        }
                    }
                } else {
                    const key = toolChipKey(evt);
                    const chip = pendingToolChips.get(key)
                        || ((evt.call_index != null)
                            ? card.querySelector(`.tool-chip[data-call-index="${evt.call_index}"].streaming`)
                            : null)
                        || card.querySelector(`.tool-chip[data-tool="${cssEscape(evt.tool)}"].streaming`);
                    if (chip) {
                        chip.classList.remove('streaming');
                        chip.classList.add(evt.success ? 'success' : 'failed');
                        chip.textContent = `${evt.tool} ${evt.success ? '✅' : '❌'}`;
                        pendingToolChips.delete(key);
                    }
                }
            }
        }

        // 回放结束后去掉最后的 caret，呈现"稳定"快照
        rec.bubbleEl.querySelectorAll('.caret').forEach(c => c.remove());

        // 更新 last_seq：避免 bindStreamHandlers 重复消费已重放的事件
        rec.last_seq = maxSeq;

        // 滚动到最新
        area.scrollTop = area.scrollHeight;
    }

    function renderFullFromBuffer(rec) {
        const area = messagesArea();
        if (!area || !rec) return;
        // 已存在卡片则不重复创建（多次切回同一会话时复用）
        if (rec.bubbleEl && rec.bubbleEl.parentNode) {
            // 已有 result-bubble 时刷新其内容即可
            const card = rec.bubbleEl.querySelector('.stream-card');
            if (card) {
                card.innerHTML = '';
                const content = document.createElement('div');
                content.className = 'result-bubble markdown-body';
                content.innerHTML = renderMarkdown(rec.full || '');
                card.appendChild(content);
            }
            return;
        }
        const wrapper = document.createElement('div');
        wrapper.className = 'inline-task-card inline-task-card-streaming';
        wrapper.dataset.req = rec.request_id;
        area.appendChild(wrapper);
        rec.bubbleEl = wrapper;

        const tdCard = document.createElement('div');
        tdCard.className = 'td-card';
        wrapper.appendChild(tdCard);

        const header = document.createElement('div');
        header.className = 'td-header';
        header.innerHTML = `<span class="td-status-icon">${svgIcon('icon-running', 16, 'icon-spin')}</span><span class="td-title">任务执行中...</span>`;
        tdCard.appendChild(header);

        const card = document.createElement('div');
        card.className = 'stream-card';
        tdCard.appendChild(card);

        const content = document.createElement('div');
        content.className = 'result-bubble markdown-body';
        content.innerHTML = renderMarkdown(rec.full || '');
        card.appendChild(content);

        const tdFooter = document.createElement('div');
        tdFooter.className = 'td-footer';
        const badge = document.createElement('span');
        badge.className = 'stream-status';
        badge.textContent = '生成中';
        tdFooter.appendChild(badge);
        tdCard.appendChild(tdFooter);

        area.scrollTop = area.scrollHeight;
    }

    // --- Paused bubble（修复 bug 1.11：暂停草稿的渲染与恢复入口）---
    function renderPausedBubble(rec) {
        const area = messagesArea();
        if (!area || !rec) return;
        // 已存在卡片则不重复创建
        if (rec.bubbleEl && rec.bubbleEl.parentNode) return;
        const wrapper = document.createElement('div');
        wrapper.className = 'inline-task-card inline-task-card-streaming';
        wrapper.dataset.req = rec.request_id;
        area.appendChild(wrapper);
        rec.bubbleEl = wrapper;

        const tdCard = document.createElement('div');
        tdCard.className = 'td-card';
        wrapper.appendChild(tdCard);

        const header = document.createElement('div');
        header.className = 'td-header';
        header.innerHTML = `<span class="td-status-icon">${svgIcon('icon-clock', 16)}</span><span class="td-title">任务已暂停</span>`;
        tdCard.appendChild(header);

        const card = document.createElement('div');
        card.className = 'stream-card';
        tdCard.appendChild(card);

        const content = document.createElement('div');
        content.className = 'result-bubble markdown-body';
        content.innerHTML = renderMarkdown(rec.full || '');
        card.appendChild(content);

        const tdFooter = document.createElement('div');
        tdFooter.className = 'td-footer';
        const badge = document.createElement('span');
        badge.className = 'stream-status';
        badge.textContent = '⏸ 已暂停';
        tdFooter.appendChild(badge);
        tdCard.appendChild(tdFooter);

        // 操作区：继续 / 取消
        const actions = document.createElement('div');
        actions.className = 'paused-actions';
        actions.style.cssText = 'display:flex;gap:8px;padding-top:8px;margin-top:8px;border-top:1px solid var(--border)';
        const resumeBtn = document.createElement('button');
        resumeBtn.className = 'btn btn-primary btn-sm';
        resumeBtn.textContent = '继续';
        resumeBtn.addEventListener('click', () => resumePausedStream(rec));
        const cancelBtn = document.createElement('button');
        cancelBtn.className = 'btn btn-secondary btn-sm';
        cancelBtn.textContent = '取消';
        cancelBtn.addEventListener('click', async () => {
            await cancelStream(rec.request_id);
            rec.bubbleEl?.remove();
            closeStream(rec.request_id);
        });
        actions.appendChild(resumeBtn);
        actions.appendChild(cancelBtn);
        tdCard.appendChild(actions);

        area.scrollTop = area.scrollHeight;
    }

    async function resumePausedStream(rec) {
        const sessionId = rec.session_id;
        rec.status = 'streaming';
        // 恢复气泡为执行中状态，移除操作按钮
        if (rec.bubbleEl) {
            const header = rec.bubbleEl.querySelector('.td-header');
            if (header) header.innerHTML = `<span class="td-status-icon">${svgIcon('icon-running', 16, 'icon-spin')}</span><span class="td-title">任务执行中...</span>`;
            const badge = rec.bubbleEl.querySelector('.stream-status');
            if (badge) badge.textContent = '生成中';
            rec.bubbleEl.querySelector('.paused-actions')?.remove();
        }
        // 复用 streaming 恢复逻辑：EventSource + after_seq 避免服务端全量回放（修复 bug 1.6）
        const token = _authToken();
        const afterSeq = rec.last_seq != null ? `&after_seq=${encodeURIComponent(rec.last_seq)}` : '';
        const url = `/api/conversation/stream?request_id=${encodeURIComponent(rec.request_id)}${afterSeq}${token ? '&token=' + encodeURIComponent(token) : ''}`;
        const es = new EventSource(url);
        rec.es = es;
        bindStreamHandlers(es, sessionId, rec);
    }

    // ===== DOM 元素 =====
    const messagesArea = () => document.getElementById('messages-area');
    const messageInput = () => document.getElementById('message-input');
    const sendBtn = () => document.getElementById('btn-send');
    const taskStatusBar = () => document.getElementById('task-status-bar');
    const interventionHint = () => document.getElementById('intervention-hint');
    const hintTaskName = () => document.getElementById('hint-task-name');
    const interventionBtn = () => document.getElementById('btn-intervene');
    const interventionModalEl = () => document.getElementById('intervention-modal');
    const interventionInput = () => document.getElementById('intervention-input');
    const interventionTargetName = () => document.getElementById('intervention-target-name');
    const workspaceSelector = () => document.getElementById('input-workspace');

    // ===== 任务面板相关 =====
    const taskPanel = () => document.getElementById('task-panel');
    const floatTaskBtn = () => document.getElementById('btn-float-task');
    const floatTaskIcon = () => document.getElementById('float-task-icon');
    const runningTasksList = () => document.getElementById('running-tasks-list');
    const historyTasksList = () => document.getElementById('history-tasks-list');
    const runningTasksSection = () => document.getElementById('running-tasks-section');

    // ===== 路由标签 =====
    const routingBar = () => document.getElementById('routing-label-bar');
    const routingEmoji = () => document.getElementById('routing-expert-emoji');
    const routingName = () => document.getElementById('routing-expert-name');
    const routingSource = () => document.getElementById('routing-source');

    // ===== 获取当前选中的 workspace_id =====
    function getWorkspaceId() {
        const sel = workspaceSelector();
        return sel ? sel.value : '';
    }

    // ===== 路由标签管理 =====
    const SOURCE_LABELS = {
        'explicit': '手动选择',
        'context': '上下文继承',
        'auto_rule': '自动匹配',
        'auto_llm': '智能匹配',
        'default': '默认',
    };

    function showRoutingLabel(info) {
        if (!info || !info.workspace_id || info.workspace_id === 'default') {
            hideRoutingLabel();
            return;
        }
        const bar = routingBar();
        if (!bar) return;

        const emoji = routingEmoji();
        const name = routingName();
        const source = routingSource();

        if (emoji) emoji.innerHTML = svgIcon('icon-ai', 16);
        if (name) name.textContent = info.workspace_name || info.workspace_id;
        if (source) source.textContent = SOURCE_LABELS[info.source] || info.source;

        bar.classList.remove('hidden');
    }

    function hideRoutingLabel() {
        const bar = routingBar();
        if (bar) bar.classList.add('hidden');
    }

    // ===== 任务面板管理（仅浮动按钮切换展开/收起） =====
    function initTaskPanel() {
        const panel = taskPanel();
        const floatBtn = floatTaskBtn();
        const floatIcon = floatTaskIcon();

        function updateFloatButton() {
            if (!floatBtn || !floatIcon) return;
            const collapsed = panel?.classList.contains('collapsed');
            // 更新三角形方向：▼ 表示可展开，▲ 表示可收起
            floatIcon.textContent = collapsed ? '▶' : '▼';
        }

        function setTaskPanelState(collapsed) {
            if (!panel) return;
            panel.classList.toggle('collapsed', collapsed);
            updateFloatButton();
        }

        // 浮动按钮：切换面板展开/收起
        if (floatBtn && panel) {
            floatBtn.addEventListener('click', () => {
                const isCollapsed = panel.classList.contains('collapsed');
                setTaskPanelState(!isCollapsed);
            });
        }

        updateFloatButton();
    }

    // ===== 任务列表渲染（右侧面板，仅当前会话）=====
    function renderRunningTasksPanel() {
        const container = runningTasksList();
        const section = runningTasksSection();
        if (!container || !section) return;

        // 任务面板按会话隔离：只展示当前会话内的运行中任务（未选中会话时为空）
        const visible = currentSessionId
            ? runningTasks.filter(t => t.session_id === currentSessionId)
            : [];

        if (visible.length === 0) {
            section.classList.add('hidden');
            return;
        }

        section.classList.remove('hidden');
        container.innerHTML = visible.map(t => `
            <div class="task-card clickable" data-action="task-detail" data-task-id="${escapeAttr(t.task_id)}" data-workspace-id="${escapeAttr(t.workspace_id || '')}">
                <div class="task-card-header">
                    <span class="task-card-status"></span>
                    <span class="task-card-title" title="${escapeHtml(t.description || '')}">${escapeHtml(t.description || '')}</span>
                    <span class="status-badge status-badge-sm status-running">运行中</span>
                </div>
                <div class="task-card-meta">
                    <span>循环 ${t.current_iteration || 0}</span>
                    ${t.workspace_name ? `<span style="font-size:10px;color:var(--text-muted)">工作区: ${escapeHtml(t.workspace_name)}</span>` : ''}
                </div>
            </div>
        `).join('');
    }

    async function loadHistoryTasksPanel() {
        const container = historyTasksList();
        if (!container) return;

        // 任务面板按会话隔离：未选中会话（新建态）时没有「最近完成」可展示
        if (!currentSessionId) {
            container.innerHTML = '<div class="empty-state">暂无任务记录</div>';
            return;
        }

        try {
            // 只取当前会话内的终态任务，切换会话后不会串台
            const query = `?limit=20&session_id=${encodeURIComponent(currentSessionId)}`;
            const tasks = await API.get(`/api/tasks/history${query}`);
            if (!tasks || tasks.length === 0) {
                container.innerHTML = '<div class="empty-state">暂无任务记录</div>';
                return;
            }

            container.innerHTML = tasks.slice(0, 10).map(t => {
                const statusIcon = t.status === 'completed' ? svgIcon('icon-check', 14) : t.status === 'failed' ? svgIcon('icon-x-circle', 14) : '';
                const time = t.completed_at ? new Date(t.completed_at).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '';
                return `
                    <div class="task-card clickable" data-action="task-detail" data-task-id="${escapeAttr(t.task_id)}" data-workspace-id="${escapeAttr(t.workspace_id || '')}">
                        <div class="task-card-header">
                            <span class="task-card-status">${statusIcon}</span>
                            <span class="task-card-title" title="${escapeHtml(t.description || '')}">${escapeHtml(t.description || '')}</span>
                            <span class="status-badge status-badge-sm status-${t.status}">${t.status}</span>
                        </div>
                        <div class="task-card-meta">
                            <span>${time}</span>
                            ${t.workspace_name ? `<span style="font-size:10px;color:var(--text-muted)">工作区: ${escapeHtml(t.workspace_name)}</span>` : ''}
                        </div>
                    </div>
                `;
            }).join('');
        } catch (e) {
            console.debug('[Chat] 加载历史任务失败:', e.message);
            container.innerHTML = '<div class="empty-state">加载失败</div>';
        }
    }

    /**
     * 刷新任务面板（运行中 + 最近完成）。
     * 两者均按 currentSessionId 过滤，会话切换/新建/删除后必须重新调用，
     * 否则面板会残留上一个会话的任务。
     */
    function refreshTaskPanels() {
        renderRunningTasksPanel();
        loadHistoryTasksPanel();
    }

    // ===== 子 Agent 批量执行展示（流式 + 完成）=====

    /**
     * 流式：创建子 Agent 批量执行容器（tool_start 触发）
     * 各子项初始为 waiting 状态，由后续 WS 事件更新
     */
    function createSubAgentBatchStreaming({ parentTaskId, agents, session_id, loopIndex }) {
        const batch = document.createElement('div');
        batch.className = 'sub-agent-batch streaming';
        batch.dataset.parentTaskId = parentTaskId || '';
        batch.dataset.sessionId = session_id || '';
        batch.dataset.loopIndex = loopIndex != null ? loopIndex : 0;

        const agentsList = Array.isArray(agents) ? agents : [];
        const itemsHtml = agentsList.map((a, i) => {
            const subId = String(a.id || ('agent_' + i));
            const goal = escapeHtml((a.goal || '').substring(0, 100));
            return `
                <div class="sub-agent-item" data-sub-id="${escapeHtml(subId)}" data-parent-task-id="${escapeHtml(parentTaskId)}">
                    <div class="sub-agent-item-header clickable" title="等待执行，点击可查看实时进展" onclick="window.toggleSubAgentItem(this)">
                        <span class="sub-agent-toggle">▶</span>
                        <span class="sub-agent-status status-waiting">·</span>
                        <span class="sub-agent-goal" title="${escapeHtml(a.goal || '')}">${goal || escapeHtml(subId)}</span>
                        <span class="sub-agent-meta"></span>
                    </div>
                </div>`;
        }).join('');

        batch.innerHTML = `
            <div class="sub-agent-batch-header">
                <span class="sub-agent-batch-toggle">▶</span>
                <span class="sub-agent-batch-icon">${svgIcon('icon-users', 14)}</span>
                <span class="sub-agent-batch-title">子 Agent 批量执行</span>
                <span class="sub-agent-batch-round">第${(loopIndex != null ? loopIndex : 0) + 1}轮</span>
                <span class="sub-agent-batch-progress">0 / ${agentsList.length}</span>
                <span class="sub-agent-batch-status streaming">执行中</span>
            </div>
            <div class="sub-agent-list">${itemsHtml}</div>
        `;
        // 流式默认展开，便于观察实时进度
        batch.classList.add('expanded');
        return batch;
    }

    /**
     * 查找当前页面中匹配 parent_task_id + session_id 的子 Agent 批量容器
     * 跨会话保护：只在存在匹配流式气泡的容器时返回
     * 多轮 spawn：同一 parent_task_id 可有多个批次共存，优先按 loop_index 定位，
     * 避免第 N 轮事件写入第 1 轮容器（或 sub_id 不匹配时静默丢弃）
     */
    function findSubAgentBatch(parentTaskId, sessionId, loopIndex) {
        if (!parentTaskId) return null;
        const candidates = document.querySelectorAll(`.sub-agent-batch[data-parent-task-id="${cssEscape(parentTaskId)}"]`);
        let fallback = null;
        for (const c of candidates) {
            // 批次带 session_id 且与事件不一致时跳过（避免跨会话污染）
            if (sessionId && c.dataset.sessionId && c.dataset.sessionId !== sessionId) continue;
            if (loopIndex != null && c.dataset.loopIndex != null) {
                if (String(c.dataset.loopIndex) === String(loopIndex)) return c;
                if (!fallback) fallback = c;
                continue;
            }
            return c;
        }
        return fallback;
    }

    /**
     * 更新批量容器内某个子 Agent 项的状态
     */
    function updateSubAgentItem(batchEl, subId, updates) {
        if (!batchEl || !subId) return;
        const item = batchEl.querySelector(`.sub-agent-item[data-sub-id="${cssEscape(subId)}"]`);
        if (!item) return;

        const statusEl = item.querySelector('.sub-agent-status');
        if (statusEl && updates.status) {
            statusEl.className = 'sub-agent-status status-' + updates.status;
            // 状态图标
            const iconMap = { waiting: '·', running: '', success: '✓', failed: '✗' };
            statusEl.textContent = iconMap[updates.status] || '';
        }

        // 悬浮提示：执行中/等待中均可展开查看实时进展
        const header = item.querySelector('.sub-agent-item-header');
        if (header && updates.status) {
            const titleMap = {
                waiting: '等待执行，点击可查看实时进展',
                running: '执行中，点击展开查看实时执行过程',
            };
            header.title = titleMap[updates.status] || '点击展开/收起执行详情';
        }

        const metaEl = item.querySelector('.sub-agent-meta');
        if (metaEl && updates.meta !== undefined) {
            metaEl.innerHTML = updates.meta;
            // 执行中且已有 live 区：保留“实时流”标记（否则被 meta 覆盖后丢失）
            if (updates.status === 'running' && item.querySelector('.sub-agent-live') && !metaEl.querySelector('.live-flag')) {
                metaEl.insertAdjacentHTML('beforeend', '<span class="sub-agent-meta-item live-flag">实时流</span>');
            }
        }

        // 完成：注入可展开详情
        if (updates.done && !item.querySelector('.sub-agent-detail')) {
            item.querySelector('.sub-agent-item-header').classList.add('clickable');
            item.querySelector('.sub-agent-item-header').onclick = () => window.toggleSubAgentItem(item.querySelector('.sub-agent-item-header'));
            const detail = document.createElement('div');
            detail.className = 'sub-agent-detail';
            detail.dataset.loaded = 'false';
            detail.innerHTML = `<div class="sub-agent-detail-loading">点击展开加载子任务详情...</div>`;
            item.appendChild(detail);
        }

        // 更新批量进度计数
        if (updates.done) {
            const total = batchEl.querySelectorAll('.sub-agent-item').length;
            const done = batchEl.querySelectorAll('.sub-agent-item .sub-agent-status.status-success, .sub-agent-item .sub-agent-status.status-failed').length;
            const prog = batchEl.querySelector('.sub-agent-batch-progress');
            if (prog) prog.textContent = `${done} / ${total}`;
        }
    }

    function subAgentBatchKey(parentTaskId, sessionId, loopIndex) {
        return `${parentTaskId || ''}|${sessionId || ''}|${loopIndex != null ? loopIndex : 0}`;
    }

    function cacheSubAgentEvent(parentTaskId, sessionId, loopIndex, event, payload) {
        const key = subAgentBatchKey(parentTaskId, sessionId, loopIndex);
        if (!pendingSubAgentEvents.has(key)) pendingSubAgentEvents.set(key, []);
        const events = pendingSubAgentEvents.get(key);
        // stream 事件要保留顺序；状态事件只保留最新一条，避免重连/重复推送
        if (event === 'sub_agent_stream') {
            events.push({ event, payload });
        } else {
            const old = events.findIndex(e => e.event === event && e.payload.sub_id === payload.sub_id);
            if (old >= 0) events[old] = { event, payload };
            else events.push({ event, payload });
        }
    }

    function applySubAgentEvent(batch, event, payload) {
        if (!batch || !payload) return;
        if (event === 'sub_agent_start') {
            updateSubAgentItem(batch, payload.sub_id, {
                status: 'running', meta: '<span class="sub-agent-meta-item">执行中</span>',
            });
        } else if (event === 'sub_agent_progress') {
            updateSubAgentItem(batch, payload.sub_id, {
                status: 'running',
                meta: `<span class="sub-agent-meta-item">迭代 ${payload.iteration || 0}</span>${payload.tool_name ? `<span class="sub-agent-meta-item">${escapeHtml(payload.tool_name)}</span>` : ''}`,
            });
        } else if (event === 'sub_agent_stream') {
            renderSubAgentStreamEvent(batch, payload.sub_id, payload.event);
        } else if (event === 'sub_agent_end') {
            const isOk = !!payload.success;
            const tokens = payload.token_usage || 0;
            const loops = payload.loops_count || 0;
            const summaryShort = (payload.summary || '').substring(0, 50);
            updateSubAgentItem(batch, payload.sub_id, {
                status: isOk ? 'success' : 'failed',
                meta: `<span class="sub-agent-meta-item">${loops}轮</span>${tokens ? `<span class="sub-agent-meta-item">${tokens} tok</span>` : ''}${summaryShort ? `<span class="sub-agent-meta-item" title="${escapeHtml(payload.summary || '')}">${escapeHtml(summaryShort)}…</span>` : ''}`,
                done: true,
            });
            const item = batch.querySelector(`.sub-agent-item[data-sub-id="${cssEscape(payload.sub_id)}"]`);
            const live = item && item.querySelector('.sub-agent-live');
            if (live) {
                const wasExpanded = item.classList.contains('expanded');
                live.remove();
                item._live = null;
                if (wasExpanded && window.loadSubTaskDetailForItem) window.loadSubTaskDetailForItem(item);
            }
        }
    }

    function replayPendingSubAgentEvents(batch, parentTaskId, sessionId, loopIndex) {
        const key = subAgentBatchKey(parentTaskId, sessionId, loopIndex);
        const events = pendingSubAgentEvents.get(key);
        if (!events) return;
        for (const entry of events) applySubAgentEvent(batch, entry.event, entry.payload);
        pendingSubAgentEvents.delete(key);
    }

    /**
     * 实时流式渲染：将子 Agent 转发的流式事件（segment/token/tool）写入对应条目的 live 区。
     * live 区懒创建（首个事件到达时），仅在条目展开时可见；断线错过的事件
     * 在子任务完成后通过详情懒加载补齐（与父 Agent SSE 的 draft 回放解耦）。
     */
    function renderSubAgentStreamEvent(batchEl, subId, evt) {
        if (!batchEl || !subId || !evt) return;
        const item = batchEl.querySelector(`.sub-agent-item[data-sub-id="${cssEscape(subId)}"]`);
        if (!item) return;

        let live = item.querySelector('.sub-agent-live');
        if (!live) {
            live = document.createElement('div');
            live.className = 'sub-agent-live';
            item.appendChild(live);
            item._live = { activeEl: null, toolChips: [] };
            // 已有实时流：清理展开时创建的占位详情（避免与 live 区双份展示）
            item.querySelector('.sub-agent-detail[data-placeholder="true"]')?.remove();
            // 已有实时流：更新提示为可展开查看
            const header = item.querySelector('.sub-agent-item-header');
            if (header) header.title = '执行中，点击展开查看实时执行过程';
            const metaEl = item.querySelector('.sub-agent-meta');
            if (metaEl && !metaEl.querySelector('.live-flag')) {
                metaEl.insertAdjacentHTML('beforeend', '<span class="sub-agent-meta-item live-flag">实时流</span>');
            }
        }
        const state = item._live || (item._live = { activeEl: null, toolChips: [] });
        const type = evt.type;
        if (type === 'segment_open') {
            // tool_call / summary 不渲染（tool_call -> chip，summary 内部用），与父 Agent 策略一致
            if (evt.kind === 'tool_call' || evt.kind === 'summary') { state.activeEl = null; return; }
            // 线性展示（与父 Agent 一致）：思考块与答复块按事件顺序追加，无分区
            const block = document.createElement('div');
            block.className = evt.kind === 'thinking'
                ? 'sub-live-block sub-live-thinking'
                : 'sub-live-block sub-live-result';
            live.appendChild(block);
            state.activeEl = block;
            // activeBuf：当前段原始 token 累积缓冲（与父 Agent appendTokenToBubble 一致：
            // 累积原文后整段重渲染，而非逐 token 字符串拼接）
            state.activeBuf = '';
            state.activeKind = evt.kind === 'thinking' ? 'thinking' : 'result';
            live.scrollTop = live.scrollHeight;
        } else if (type === 'token') {
            if (state.activeEl) {
                state.activeBuf += (evt.content || '');
                if (state.activeKind === 'result') {
                    // result 段：每个 token 实时 markdown 渲染，与父 Agent 流式展示一致
                    state.activeEl.innerHTML = renderMarkdown(state.activeBuf);
                    state.activeEl.classList.add('markdown-body');
                } else {
                    // thinking 段：normalize 纯文本 + 光标
                    state.activeEl.textContent = normalizeStreamText(state.activeBuf, 'thinking');
                    let caret = state.activeEl.querySelector('.caret');
                    if (!caret) {
                        caret = document.createElement('span');
                        caret.className = 'caret';
                        caret.textContent = '▍';
                    }
                    state.activeEl.appendChild(caret);
                }
                live.scrollTop = live.scrollHeight;
            }
        } else if (type === 'segment_close') {
            // 段结束：thinking 移除光标（result 段流式期间已是 markdown，无需二次渲染）
            if (state.activeEl) {
                state.activeEl.querySelector('.caret')?.remove();
            }
            state.activeEl = null;
            state.activeBuf = '';
        } else if (type === 'tool_start') {
            // 复用父 Agent 流式期间的 .tool-chip 状态样式（streaming → success/failed）
            const chip = document.createElement('div');
            chip.className = 'tool-chip streaming';
            chip.textContent = `${evt.tool || ''} ...`;
            live.appendChild(chip);
            state.toolChips.push({ tool: evt.tool || '', chip: chip, done: false });
            live.scrollTop = live.scrollHeight;
        } else if (type === 'tool_end') {
            // 匹配同名工具中第一个未结束的 chip（工具可能多次调用）
            const entry = state.toolChips.find(c => !c.done && c.tool === (evt.tool || ''));
            if (entry) {
                entry.done = true;
                entry.chip.classList.remove('streaming');
                entry.chip.classList.add(evt.success ? 'success' : 'failed');
                entry.chip.textContent += evt.success ? ' ✅' : ' ❌';
            }
        }
    }

    // buildStreamCardInner / showTaskDetail / toggleSubAgentBatch / toggleSubAgentItem /
    // loadSubTaskDetailForItem 已统一由 app.js 提供全局实现

    // ===== 图片上传相关 =====
    const imagePreviewArea = () => document.getElementById('image-preview-area');
    const imageFileInput = () => document.getElementById('image-file-input');
    const attachImageBtn = () => document.getElementById('btn-attach-image');

    function initImageUpload() {
        const btn = attachImageBtn();
        const input = imageFileInput();
        if (!btn || !input) return;

        btn.addEventListener('click', () => input.click());
        input.addEventListener('change', handleImageSelect);

        // 支持拖拽图片到输入区（整个输入行均可拖放）
        const inputRow = document.querySelector('.input-row');
        if (inputRow) {
            inputRow.addEventListener('dragover', (e) => {
                e.preventDefault();
                inputRow.classList.add('dragover');
            });
            inputRow.addEventListener('dragleave', () => {
                inputRow.classList.remove('dragover');
            });
            inputRow.addEventListener('drop', (e) => {
                e.preventDefault();
                inputRow.classList.remove('dragover');
                const files = Array.from(e.dataTransfer.files).filter(f => f.type.startsWith('image/'));
                if (files.length > 0) uploadImages(files);
            });
        }

        // 支持粘贴图片
        const textarea = messageInput();
        if (textarea) {
            textarea.addEventListener('paste', (e) => {
                const items = e.clipboardData?.items;
                if (!items) return;
                const imageFiles = [];
                for (const item of items) {
                    if (item.type.startsWith('image/')) {
                        const file = item.getAsFile();
                        if (file) imageFiles.push(file);
                    }
                }
                if (imageFiles.length > 0) {
                    e.preventDefault();
                    uploadImages(imageFiles);
                }
            });
        }
    }

    async function handleImageSelect(e) {
        const files = Array.from(e.target.files || []);
        if (files.length === 0) return;
        await uploadImages(files);
        e.target.value = '';  // 重置以支持重复选择同一文件
    }

    async function uploadImages(files) {
        for (const file of files) {
            if (!file.type.startsWith('image/')) continue;
            if (file.size > 10 * 1024 * 1024) {
                alert(`图片 ${file.name} 超过 10MB 限制`);
                continue;
            }
            await uploadSingleImage(file);
        }
    }

    async function uploadSingleImage(file) {
        const previewArea = imagePreviewArea();
        if (!previewArea) return;

        // 显示本地预览占位符
        const previewId = 'img-preview-' + Date.now() + '-' + Math.random().toString(36).substr(2, 5);
        const localUrl = URL.createObjectURL(file);
        addPreviewItem(previewArea, previewId, localUrl, file.name, true);
        previewArea.classList.remove('hidden');

        try {
            const formData = new FormData();
            formData.append('file', file);
            if (currentSessionId) {
                formData.append('session_id', currentSessionId);
            }

            const resp = await fetch('/api/images/upload', {
                method: 'POST',
                headers: { 'Authorization': `Bearer ${_authToken()}` },
                body: formData,
            });

            if (!resp.ok) {
                // 优先展示后端返回的 detail（统一错误格式），兜底用状态码
                const msg = window.extractApiError
                    ? await window.extractApiError(resp, `上传失败: ${resp.status}`)
                    : `上传失败: ${resp.status}`;
                throw new Error(msg);
            }

            const ref = await resp.json();
            ref._previewId = previewId;  // 关联预览元素
            pendingImages.push(ref);

            // 更新预览项状态（移除 loading 遮罩，修复上传成功后仍显示"上传中"）
            const previewItem = document.getElementById(previewId);
            if (previewItem) {
                previewItem.classList.remove('preview-loading');
                previewItem.classList.add('preview-ready');
                previewItem.querySelector('.preview-loading-overlay')?.remove();
                previewItem.dataset.imagePath = ref.path;  // 记录路径用于删除
            }
        } catch (err) {
            console.error('[Chat] 图片上传失败:', err);
            // 移除失败的预览项
            const previewItem = document.getElementById(previewId);
            if (previewItem) previewItem.remove();
            alert(`图片上传失败: ${err.message}`);
            checkPreviewVisibility();
        }
    }

    function addPreviewItem(area, id, url, filename, isLoading) {
        const div = document.createElement('div');
        div.id = id;
        div.className = `image-preview-item ${isLoading ? 'preview-loading' : 'preview-ready'}`;
        div.innerHTML = `
            <img src="${escapeAttr(url)}" alt="${escapeHtml(filename)}" />
            <button class="preview-remove-btn" title="移除">&times;</button>
            ${isLoading ? '<div class="preview-loading-overlay"><span>上传中...</span></div>' : ''}
        `;
        div.querySelector('.preview-remove-btn').addEventListener('click', () => {
            // 从 pendingImages 中移除（通过预览 ID 匹配）
            pendingImages = pendingImages.filter(img => img._previewId !== id);
            div.remove();
            URL.revokeObjectURL(url);
            checkPreviewVisibility();
        });
        area.appendChild(div);
    }

    function checkPreviewVisibility() {
        const area = imagePreviewArea();
        if (!area) return;
        const hasItems = area.querySelectorAll('.image-preview-item').length > 0;
        area.classList.toggle('hidden', !hasItems);
    }

    function clearPendingImages() {
        pendingImages = [];
        const area = imagePreviewArea();
        if (area) {
            area.innerHTML = '';
            area.classList.add('hidden');
        }
    }

    // ===== 消息渲染 =====
    function renderMessage(msg, opts) {
        const area = messagesArea();
        if (!area) return;

        const empty = area.querySelector('.empty-page');
        if (empty) empty.remove();

        const wrapper = document.createElement('div');
        wrapper.className = `message ${msg.role}`;
        wrapper.dataset.id = msg.id || '';

        const avatar = document.createElement('div');
        avatar.className = 'message-avatar';
        if (msg.role === 'assistant') {
            avatar.innerHTML = svgIcon('icon-ai', 20);
        } else {
            avatar.textContent = msg.role === 'user' ? '我' : '';
            if (msg.role !== 'user') avatar.innerHTML = svgIcon('icon-ai', 20);
        }

        const bubble = document.createElement('div');
        bubble.className = 'message-bubble';

        // 渲染图片（如果有）
        if (msg.images && msg.images.length > 0) {
            const imagesDiv = document.createElement('div');
            imagesDiv.className = 'message-images';
            msg.images.forEach(img => {
                const imgEl = document.createElement('div');
                imgEl.className = 'message-image-thumb';
                // 使用 API 提供图片路径（<img> 无法携带 Auth 头，附加 query token 认证）
                const imgPath = img.path ? buildImageUrl(img.path) : '';
                imgEl.innerHTML = `<img src="${escapeAttr(imgPath)}" alt="${escapeHtml(img.filename || img.path || '')}" onclick="window.open(this.src,'_blank')" />`;
                imagesDiv.appendChild(imgEl);
            });
            bubble.appendChild(imagesDiv);
        }

        const contentDiv = document.createElement('div');
        contentDiv.className = 'markdown-body';
        contentDiv.innerHTML = msg.role === 'assistant' ? renderMarkdown(msg.content) : escapeHtml(msg.content);
        bubble.appendChild(contentDiv);

        if (msg.agent_loop) {
            const card = renderAgentLoopCard(msg.agent_loop);
            bubble.prepend(card);
        }

        const meta = document.createElement('div');
        meta.className = 'message-meta';
        meta.textContent = new Date(msg.timestamp || msg.ts || Date.now()).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });

        const content = document.createElement('div');
        content.appendChild(bubble);
        content.appendChild(meta);

        wrapper.appendChild(avatar);
        wrapper.appendChild(content);

        // 向上翻页时插到最前且不改变滚动位置；常规路径追加到底部并吸底
        if (opts && opts.prepend) {
            area.insertBefore(wrapper, area.firstChild);
        } else {
            area.appendChild(wrapper);
            area.scrollTop = area.scrollHeight;
        }
    }

    // ===== 统一取消所有列表的 active 状态 =====
    function clearAllSessionActive() {
        document.querySelectorAll('.session-item.active, .general-session-trigger.active').forEach(el => el.classList.remove('active'));
        const quickChat = document.getElementById('quick-chat-item');
        if (quickChat) quickChat.classList.remove('active');
    }

    // ===== 统一会话点击处理 =====
    function handleSessionItemClick(sessionId, wsId, sessionType) {
        clearAllSessionActive();
        const item = document.querySelector(`.session-item[data-session="${cssEscape(sessionId)}"], .general-session-trigger[data-session="${cssEscape(sessionId)}"]`);
        if (item) item.classList.add('active');

        currentSessionId = sessionId;
        currentWorkspaceId = wsId || '';
        currentSessionType = sessionType || 'regular';
        pendingNewSession = false;

        // 切换会话时清空输入框内容及待发送图片
        const inputEl = messageInput();
        if (inputEl) {
            inputEl.value = '';
            inputEl.style.height = 'auto';
        }
        clearPendingImages();

        // 通用会话隐藏路由标签（不显示专家角色）
        if (sessionType === 'general') {
            hideRoutingLabel();
        }

        // 渠道助手会话只读：禁用输入框并提示
        currentSessionReadonly = (sessionType === 'channel');
        applyReadonlyState(sessionType);

        // 已有会话工作区固定：展示所属工作区但不可修改
        showWorkspaceReadonly(wsId);

        // 切换会话后自动聚焦输入框（只读会话除外）
        if (!currentSessionReadonly) {
            messageInput()?.focus();
        }

        // 跨会话切换：先清空旧内容再渲染新会话的全部内容，
        // 避免上一会话的活跃流/历史消息遗留导致重复（修复「多 Task 切换重复」bug）
        const area = messagesArea();
        if (area) area.innerHTML = '';
        _purgeSessionBubbleEls();
        loadSessionMessages(sessionId);
        // 尝试从草稿恢复该会话下所有进行中的流（可能有 A1/A2 等多条并发流）
        rehydrateStreams(sessionId);
        // 任务面板按会话隔离：切换后立即刷新，避免残留上一会话的任务
        refreshTaskPanels();
    }

    /**
     * 切换会话前清空当前所有流式卡片 DOM 引用，但保留 streamCache/EventSource：
     * 同一会话再切回时，rehydrateStreams 会跳过已存在的 rec 重新渲染；不同会话时
     * 这些 rec 仍由所属会话的活跃 SSE 持续更新。
     * 关键：必须把 area.innerHTML 与 rec.bubbleEl 同步清掉，否则后续 rehydrate
     * 重建出的新卡片会与旧 DOM 重复。
     */
    function _purgeSessionBubbleEls() {
        for (const rec of streamCache.values()) {
            if (rec.bubbleEl && rec.bubbleEl.parentNode) {
                rec.bubbleEl.parentNode.removeChild(rec.bubbleEl);
            }
            rec.bubbleEl = null;
        }
    }

    // ===== 只读状态控制（渠道助手会话） =====
    function applyReadonlyState(sessionType) {
        const input = messageInput();
        const btn = sendBtn();
        if (sessionType === 'channel') {
            if (input) {
                input.disabled = true;
                input.placeholder = '该会话来自 IM 渠道，仅供查看';
            }
            if (btn) btn.disabled = true;
        } else {
            if (input) {
                input.disabled = false;
                input.placeholder = input.dataset.placeholder || '输入消息... (Enter 发送, Shift+Enter 换行)';
            }
            if (btn) btn.disabled = false;
        }
    }

    // ===== 工作区切换器显示/隐藏/只读（输入区右下角） =====
    function toggleWorkspaceSelector(visible) {
        const sel = workspaceSelector();
        if (!sel) return;
        sel.classList.toggle('hidden', !visible);
    }

    /** 已有会话：展示所属工作区但不可修改 */
    async function showWorkspaceReadonly(wsId) {
        const sel = workspaceSelector();
        if (!sel) return;
        await populateWorkspaceOptions();
        sel.value = wsId || '';
        // 如果工作区不在选项中（如系统工作区），回退显示默认选项
        if (sel.value !== (wsId || '')) sel.value = sel.options[0]?.value || '';
        sel.disabled = true;
        sel.classList.remove('hidden');
    }

    /** 新建会话：工作区可选 */
    function showWorkspaceEditable() {
        const sel = workspaceSelector();
        if (!sel) return;
        sel.disabled = false;
    }

    // ===== 填充工作区下拉选项（数据来源 api/workspaces，默认工作区自动选中） =====
    async function populateWorkspaceOptions() {
        const sel = workspaceSelector();
        if (!sel) return;
        try {
            const workspaces = await API.get('/api/workspaces');
            // 有意排除系统工作区：通用/渠道助手会话由系统按 session_type 自动归属
            // （见本文件发送逻辑中 currentSessionType === 'general'/'channel' 的分支），
            // 不开放给用户手动选择，与 main.py 中「新建会话时不可选」的约定一致。
            const nonSystem = (workspaces || []).filter(ws => !ws.is_system);
            sel.innerHTML = '';
            // 默认工作区选项（is_default=true 的工作区，显示为"工作区（默认）"）
            const defaultWs = nonSystem.find(ws => ws.is_default);
            const defaultOpt = document.createElement('option');
            defaultOpt.value = defaultWs ? defaultWs.workspace_id : '';
            defaultOpt.textContent = defaultWs ? (defaultWs.name || defaultWs.workspace_id) : '工作区（默认）';
            sel.appendChild(defaultOpt);
            // 其余非默认工作区
            nonSystem.filter(ws => !ws.is_default).forEach(ws => {
                const opt = document.createElement('option');
                opt.value = ws.workspace_id;
                opt.textContent = ws.name || ws.workspace_id;
                sel.appendChild(opt);
            });
            // 自动选中默认工作区
            sel.value = defaultOpt.value;
        } catch (e) {
            console.debug('[Chat] 加载工作区列表失败:', e.message);
            sel.innerHTML = '<option value="">工作区（默认）</option>';
        }
    }

    // =====================================================================
    // 改造1: 左侧栏 — 扁平活跃会话列表（无 workspace 分组）
    // =====================================================================

    async function loadActiveSessions() {
        const listContainer = document.getElementById('active-sessions-list');
        if (!listContainer) return;

        try {
            // 获取最近会话（扁平列表，不分 group）
            const resp = await API.get('/api/conversation/recent?limit=50');
            const sessions = resp.sessions || [];
            const groups = resp.groups || [];

            // 从 groups 中提取所有 sessions 合并到扁平列表
            let allSessions = [...sessions];
            groups.forEach(g => {
                if (g.sessions) allSessions = allSessions.concat(g.sessions);
            });

            // 按 last_active 去重排序（后端字段为 last_active_at，兼容两种命名）
            const sessionTime = (s) => new Date(s.last_active_at || s.last_active || 0).getTime();
            const seen = new Set();
            allSessions = allSessions.filter(s => {
                if (seen.has(s.session_id)) return false;
                seen.add(s.session_id);
                return true;
            }).sort((a, b) => sessionTime(b) - sessionTime(a));

            if (allSessions.length === 0) {
                listContainer.innerHTML = '<div class="empty-state">暂无会话</div>';
                return;
            }

            // 会话二分模型：拆分为通用助手（置顶）/ 渠道助手（只读）/ 普通会话（分组）
            const generalSessions = allSessions.filter(s => s.session_type === 'general');
            const channelSessions = allSessions.filter(s => s.session_type === 'channel');
            const regularSessions = allSessions.filter(s => s.session_type !== 'general' && s.session_type !== 'channel');

            let html = '';

            // 渲染单个会话项的公共函数
            const renderSessionItem = (s, wsId, opts) => {
                const title = escapeHtml((s.title || '').substring(0, 40));
                const preview = escapeHtml((s.preview || '').substring(0, 50));
                const time = (s.last_active_at || s.last_active) ? new Date(s.last_active_at || s.last_active).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '';
                const stype = s.session_type || 'regular';
                const readonlyCls = stype === 'channel' ? ' session-readonly' : '';
                const badge = stype === 'channel' ? '<span class="session-badge badge-channel">渠道</span>' : '';
                const deleteBtn = opts.deletable
                    ? `<button class="session-delete-btn" data-session="${escapeAttr(s.session_id)}" title="删除会话">&times;</button>`
                    : '';
                let channelInfo = '';
                const wsName = s.workspace_name || opts.workspace_name || '';
                if (stype === 'regular' && opts.show_channel && wsName) {
                    channelInfo = `<div class="session-channel">${escapeHtml(wsName)}</div>`;
                }
                return `
                    <div class="session-item${readonlyCls}" data-session="${escapeAttr(s.session_id)}" data-workspace="${escapeAttr(wsId)}" data-session-type="${escapeAttr(stype)}">
                        <div class="session-info">
                            <div class="session-name">${title}${badge}</div>
                            ${channelInfo}
                            <div class="session-preview">${preview || time}</div>
                        </div>
                        ${deleteBtn}
                    </div>
                `;
            };

            // 1. 通用助手会话（固定置顶，不可删除，不参与折叠，样式同新建会话）
            generalSessions.forEach(s => {
                const isActive = s.session_id === currentSessionId;
                const activeCls = isActive ? ' active' : '';
                html += `
                    <div class="new-session-trigger general-session-trigger${activeCls}"
                         data-session="${escapeAttr(s.session_id)}" data-workspace="general" data-session-type="general">
                        <span class="new-session-icon">
                            <span class="icon icon-sm" aria-hidden="true">
                                <svg viewBox="0 0 24 24"><use href="/static/icons/nav-icons.svg?v=1#icon-chat"/></svg>
                            </span>
                        </span>
                        <div class="new-session-info">
                            <div class="new-session-name">通用助手</div>
                            <div class="new-session-preview">多平台互通</div>
                        </div>
                    </div>
                `;
            });

            // 2. 渠道助手会话（作为分组，默认折叠）
            if (channelSessions.length > 0) {
                html += `
                    <div class="workspace-group" data-workspace-id="channel" data-group-type="channel">
                        <div class="workspace-header">
                            <span class="workspace-arrow">▶</span>
                            <span class="workspace-icon">${svgIcon('icon-channels', 14)}</span>
                            <span class="workspace-name">渠道会话</span>
                            <span class="workspace-count">${channelSessions.length}</span>
                        </div>
                        <div class="workspace-sessions" style="display:none">
                `;
                channelSessions.forEach(s => {
                    html += renderSessionItem(s, s.workspace_id || 'channel', { deletable: false, show_channel: false });
                });
                html += `
                        </div>
                    </div>
                `;
            }

            // 3. 普通会话（扁平展示，每个显示标题 + 所属渠道，可删除）
            const divider = `<div class="sidebar-divider"><span class="divider-label">我的会话</span><span class="divider-count">${regularSessions.length}</span></div>`;
            if (regularSessions.length > 0) {
                html += divider;
            }
            regularSessions.sort((a, b) => sessionTime(b) - sessionTime(a));
            regularSessions.forEach(s => {
                html += renderSessionItem(s, s.workspace_id || '', { deletable: true, show_channel: true });
            });

            listContainer.innerHTML = html;

            bindSessionEvents();

            // 恢复当前会话的选中状态
            if (currentSessionId) {
                const activeItem = document.querySelector(`.session-item[data-session="${cssEscape(currentSessionId)}"], .general-session-trigger[data-session="${cssEscape(currentSessionId)}"]`);
                if (activeItem) activeItem.classList.add('active');
            }

            // 更新分割标签上的会话数量
            const countEl = document.getElementById('session-count');
            if (countEl) {
                countEl.textContent = allSessions.length;
                countEl.classList.toggle('visible', allSessions.length > 0);
            }

        } catch (err) {
            console.debug('[Chat] 加载活跃会话列表失败:', err.message);
        }
    }

    function bindSessionEvents() {
        const listContainer = document.getElementById('active-sessions-list');
        if (!listContainer) return;

        // 绑定会话点击事件
        listContainer.querySelectorAll('.session-item, .general-session-trigger').forEach(item => {
            item.addEventListener('click', (e) => {
                if (e.target.classList.contains('session-delete-btn')) return;
                const sessionId = item.dataset.session;
                const wsId = item.dataset.workspace;
                const sessionType = item.dataset.sessionType || 'regular';
                handleSessionItemClick(sessionId, wsId, sessionType);
            });
        });

        // 绑定删除按钮事件
        listContainer.querySelectorAll('.session-delete-btn').forEach(btn => {
            btn.addEventListener('click', async (e) => {
                e.stopPropagation();
                const sessionId = btn.dataset.session;
                if (!(await showConfirmModal('确定删除此会话？消息历史将不可恢复。'))) return;
                try {
                    await API.delete(`/api/conversation/sessions/${sessionId}`);
                    if (currentSessionId === sessionId) {
                        currentSessionId = '';
                        showEmptyState('会话已删除', '发送消息开始对话');
                        refreshTaskPanels();
                    }
                    refreshSidebarSessions();
                } catch (err) {
                    console.error('[Chat] 删除会话失败:', err);
                }
            });
        });

        // 绑定工作区折叠/展开事件
        listContainer.querySelectorAll('.workspace-header').forEach(header => {
            header.addEventListener('click', () => {
                const group = header.parentElement;
                const arrow = header.querySelector('.workspace-arrow');
                const sessions = header.nextElementSibling;
                
                if (group.classList.contains('expanded')) {
                    group.classList.remove('expanded');
                    arrow.textContent = '▶';
                    sessions.style.display = 'none';
                } else {
                    group.classList.add('expanded');
                    arrow.textContent = '▼';
                    sessions.style.display = 'block';
                }
            });
        });
    }

    // =====================================================================
    // 改造3+4: 增强任务卡片 — 执行过程可视化 + 状态正确转换
    // =====================================================================

    /**
     * 渲染内联任务卡片
     * 关键改造：
     *   - submitted 状态：紧凑卡片，显示"已提交"
     *   - running 状态：实时进度条 + 迭代计数
     *   - completed 状态：富文本结果 + 可折叠执行过程时间线
     *   - failed/cancelled：错误信息
     */
    function renderInlineTaskCard(taskInfo, opts) {
        const area = messagesArea();
        if (!area) return;

        const empty = area.querySelector('.empty-page');
        if (empty) empty.remove();

        const card = document.createElement('div');
        card.className = `inline-task-card inline-task-card-${taskInfo.status || 'pending'}`;
        card.dataset.taskId = taskInfo.task_id || '';

        const statusIcon = taskInfo.status === 'completed' ? svgIcon('icon-check', 16)
            : taskInfo.status === 'failed' ? svgIcon('icon-x-circle', 16)
            : taskInfo.status === 'cancelled' ? svgIcon('icon-stop', 16)
            : taskInfo.status === 'running' ? svgIcon('icon-running', 16, 'icon-spin')
            : svgIcon('icon-clock', 16);

        const workspaceTag = taskInfo.workspace_name ? `<span class="inline-task-badge ws-tag">${escapeHtml(taskInfo.workspace_name)}</span>` : '';
        const taskDesc = escapeHtml((taskInfo.description || taskInfo.task_id || '任务').substring(0, 80));

        if (taskInfo.status === 'completed' || taskInfo.status === 'cancelled') {
            // ✅/⏹ 完成或取消：stream-card 结构（与 stream 展示完全一致）
            // 取消作为一种最终结果：保留展示已处理的执行流程，而非只显示"已取消"
            const isCancelled = taskInfo.status === 'cancelled';
            const cardInner = buildStreamCardInner(
                taskInfo.agent_loops || [],
                taskInfo.result || '',
                taskInfo.error || '',
                taskInfo.task_id || '',
                taskInfo.status || ''
            );
            const elapsed = taskInfo.elapsed || '';
            const footerMeta = `${taskInfo.iterations ? taskInfo.iterations + '轮' : ''}${taskInfo.iterations && elapsed ? ' · ' : ''}${elapsed}`;
            const cancelBadge = isCancelled ? '<span class="inline-task-badge cancelled">已取消</span>' : '';

            card.innerHTML = `
                <div class="td-card ${isCancelled ? 'td-card-cancelled' : 'td-card-completed'}">
                    <div class="td-header">
                        <span class="td-status-icon">${statusIcon}</span>
                        <span class="td-title">${taskDesc}</span>
                        ${cancelBadge}
                        ${workspaceTag}
                    </div>
                    <div class="stream-card">
                        ${cardInner}
                    </div>
                    <div class="td-footer">
                        <span class="td-meta">${footerMeta}</span>
                    </div>
                </div>
            `;
        } else if (taskInfo.status === 'running') {
            // 🔄 运行中：进度条 + 迭代
            card.innerHTML = `
                <div class="inline-task-header">
                    <span class="inline-task-status status-pulse">${statusIcon}</span>
                    <span class="inline-task-title">${taskDesc}</span>
                    ${workspaceTag}
                    <span class="inline-task-badge running">运行中 · 迭代 ${taskInfo.current_iteration || 0}</span>
                </div>
                <div class="task-progress-bar">
                    <div class="task-progress-fill" style="width:${Math.min((taskInfo.current_iteration || 0) * 10, 100)}%"></div>
                </div>
                <div class="inline-task-meta">
                    ${taskInfo.workspace_name ? `<span>${escapeHtml(taskInfo.workspace_name)}</span>` : ''}
                </div>
            `;
        } else if (taskInfo.status === 'submitted') {
            // ⏳ 已提交：简洁提示
            card.innerHTML = `
                <div class="inline-task-header">
                    <span class="inline-task-status">${statusIcon}</span>
                    <span class="inline-task-title">${taskDesc}</span>
                    ${workspaceTag}
                    <span class="inline-task-badge submitted">已提交</span>
                </div>
                <div class="inline-task-meta">
                    <span style="color:var(--text-muted);font-size:11px">等待执行...</span>
                </div>
            `;
        } else {
            // failed / cancelled / 其他
            card.innerHTML = `
                <div class="inline-task-header">
                    <span class="inline-task-status">${statusIcon}</span>
                    <span class="inline-task-title">${taskDesc}</span>
                    ${workspaceTag}
                    <span class="inline-task-badge ${taskInfo.status || 'pending'}">${taskInfo.status || 'pending'}</span>
                </div>
                <div class="inline-task-meta">
                    ${taskInfo.workspace_name ? `<span>${escapeHtml(taskInfo.workspace_name)}</span>` : ''}
                    ${taskInfo.iterations ? `<span class="task-iterations">迭代 ${taskInfo.iterations}</span>` : ''}
                </div>
                ${taskInfo.result ? renderTaskResultWithToggle(taskInfo.result) : ''}
                ${taskInfo.error ? `<div class="inline-task-result" style="color:var(--danger)">${escapeHtml(taskInfo.error.substring(0, 200))}...</div>` : ''}
            `;
        }

        // 非终态卡片可点击查看详情（completed/cancelled 已内嵌完整执行流程）
        if (taskInfo.task_id && taskInfo.status !== 'completed' && taskInfo.status !== 'cancelled') {
            card.style.cursor = 'pointer';
            card.addEventListener('click', () => toggleInlineTaskDetail(taskInfo.task_id, card, taskInfo.workspace_id));
        }

        // 向上翻页时插到最前且不改变滚动位置；常规路径追加到底部并吸底
        if (opts && opts.prepend) {
            area.insertBefore(card, area.firstChild);
        } else {
            area.appendChild(card);
            area.scrollTop = area.scrollHeight;
        }
    }

    async function toggleInlineTaskDetail(taskId, card, workspaceId) {
        let detailDiv = card.querySelector('.inline-task-detail');
        if (detailDiv) {
            detailDiv.classList.toggle('hidden');
            return;
        }

        detailDiv = document.createElement('div');
        detailDiv.className = 'inline-task-detail';
        detailDiv.textContent = '加载中...';
        card.appendChild(detailDiv);

        try {
            const detail = await API.get(`/api/tasks/${taskId}?workspace_id=${encodeURIComponent(workspaceId || '')}`);
            if (detail && detail.agent_loops && detail.agent_loops.length > 0) {
                detailDiv.innerHTML = detail.agent_loops.map(loop => {
                    // 单轮多调用：遍历 executes；无 executes 回退到首条视图
                    const execs = (loop.executes && loop.executes.length)
                        ? loop.executes
                        : (loop.tool_name
                            ? [{ tool_name: loop.tool_name, success: loop.tool_success }]
                            : []);
                    const tools = execs
                        .map(ex => ex.tool_name ? `<span class="loop-tool">${escapeHtml(ex.tool_name)} ${ex.success === false ? '✗' : '✓'}</span>` : '')
                        .join(' ');
                    return `<div class="task-loop-item"><span class="loop-idx">#${loop.loop_index}</span> ${tools}</div>`;
                }).join('');
            } else {
                detailDiv.innerHTML = '<div class="task-loop-item">无执行记录</div>';
            }
        } catch (e) {
            detailDiv.innerHTML = '<div class="task-loop-item">加载失败</div>';
        }
    }

    /**
     * 渲染任务结果，支持展开/折叠功能
     * @param {string} result - 完整的结果文本
     * @returns {string} HTML 字符串
     */
    function renderTaskResultWithToggle(result) {
        if (!result) return '';
        
        const maxLength = 500; // 超过此长度才显示折叠按钮
        const isLong = result.length > maxLength;
        const previewText = isLong ? result.substring(0, maxLength) + '...' : result;
        
        return `
            <div class="inline-task-result-wrapper">
                <div class="inline-task-result markdown-body collapsed" data-full-text="${escapeHtml(result)}">
                    ${renderMarkdown(previewText)}
                </div>
                ${isLong ? `<button class="task-result-toggle-btn-sm" onclick="toggleTaskResult(this)">展开 ▼</button>` : ''}
            </div>
        `;
    }

    /**
     * 切换任务结果的展开/折叠状态（全局函数）
     * @param {HTMLElement} btn - 点击的按钮元素
     */
    window.toggleTaskResult = function(btn) {
        const wrapper = btn.parentElement;
        const resultDiv = wrapper.querySelector('.inline-task-result');
        const fullText = resultDiv.dataset.fullText;
        const isCollapsed = resultDiv.classList.contains('collapsed');
        
        if (isCollapsed) {
            // 展开：显示完整内容
            resultDiv.innerHTML = renderMarkdown(fullText);
            resultDiv.classList.remove('collapsed');
            btn.textContent = '收起 ▲';
        } else {
            // 折叠：只显示预览（fullText 已经 escapeHtml 过，不要再转义）
            const preview = fullText.substring(0, 500) + '...';
            resultDiv.innerHTML = renderMarkdown(preview);
            resultDiv.classList.add('collapsed');
            btn.textContent = '展开 ▼';
        }
    };

    /**
     * 改造4核心：更新内联任务卡片 — 完整状态机转换
     *
     * submitted → running → completed（或 failed/cancelled）
     *
     * 关键修复：
     *   - completed 时完全重建 DOM（移除旧的 submitted/running 结构）
     *   - 不再出现"已完成"但还显示"已提交"的问题
     */
    function updateInlineTaskCard(taskId, status, result, error, agentLoops) {
        const card = document.querySelector(`.inline-task-card[data-task-id="${cssEscape(taskId)}"]`);
        if (!card) return;

        // 如果是 completed/failed/cancelled，需要完全重建卡片（不能只改文字）
        if (['completed', 'failed', 'cancelled'].includes(status)) {
            // 收集现有信息用于重建
            const oldTitle = card.querySelector('.inline-task-title, .task-result-title')?.textContent || '';
            const oldWsName = card.querySelector('.ws-tag')?.textContent || '';
            const oldMeta = card.querySelector('.task-result-meta, .inline-task-meta')?.textContent?.trim() || '';

            // 解析 iterations 和 elapsed
            const iterMatch = oldMeta.match(/(\d+)\s*轮/);
            const iterations = iterMatch ? parseInt(iterMatch[1]) : 0;
            const elapsedMatch = oldMeta.match(/(\d+(?:\.\d+)?s)/);
            const oldElapsed = elapsedMatch ? elapsedMatch[1] : '';

            // 构建新卡片数据
            const newCardData = {
                task_id: taskId,
                description: oldTitle,
                status: status,
                result: result || '',
                error: error || '',
                agent_loops: agentLoops || null,
                iterations: iterations,
                workspace_name: oldWsName,
            };

            // 替换整个卡片内容
            const isRichFinal = status === 'completed'
                || (status === 'cancelled' && (result || (agentLoops && agentLoops.length)));
            if (isRichFinal) {
                // cancelled 同样作为最终结果卡片：保留已处理流程，取消文案展示在最终结果区
                const statusIcon = status === 'completed' ? svgIcon('icon-check', 16) : svgIcon('icon-stop', 16);
                const cardInner = buildStreamCardInner(agentLoops || [], result, error, taskId, status);
                const footerMeta = `${iterations ? iterations + '轮' : ''}${iterations && oldElapsed ? ' · ' : ''}${oldElapsed || ''}`;
                const cancelBadge = status === 'cancelled' ? '<span class="inline-task-badge cancelled">已取消</span>' : '';

                card.className = `inline-task-card inline-task-card-${status}`;
                card.innerHTML = `
                    <div class="td-card ${status === 'completed' ? 'td-card-completed' : 'td-card-cancelled'}">
                        <div class="td-header">
                            <span class="td-status-icon">${statusIcon}</span>
                            <span class="td-title">${escapeHtml(oldTitle)}</span>
                            ${cancelBadge}
                            ${oldWsName ? `<span class="inline-task-badge ws-tag">${escapeHtml(oldWsName)}</span>` : ''}
                        </div>
                        <div class="stream-card">
                            ${cardInner}
                        </div>
                        <div class="td-footer">
                            <span class="td-meta">${footerMeta}</span>
                        </div>
                    </div>
                `;
            } else {
                // failed / cancelled
                const failIcon = status === 'failed' ? svgIcon('icon-x-circle', 16) : svgIcon('icon-stop', 16);
                card.className = `inline-task-card inline-task-card-${status}`;
                card.innerHTML = `
                    <div class="inline-task-header">
                        <span class="inline-task-status">${failIcon}</span>
                        <span class="inline-task-title">${escapeHtml(oldTitle)}</span>
                        ${oldWsName ? `<span class="inline-task-badge ws-tag">${escapeHtml(oldWsName)}</span>` : ''}
                        <span class="inline-task-badge ${status}">${status}</span>
                    </div>
                    ${error ? renderTaskResultWithToggle(error) : ''}
                    ${result ? renderTaskResultWithToggle(result) : ''}
                `;
            }
            return;
        }

        // submitted → running：更新状态文字和进度
        if (status === 'running') {
            const statusEl = card.querySelector('.inline-task-status');
            const badgeEl = card.querySelector('.inline-task-badge.submitted, .inline-task-badge.running, .inline-task-badge.pending');

            if (statusEl) {
                statusEl.innerHTML = svgIcon('icon-running', 16, 'icon-spin');
                statusEl.classList.add('status-pulse');
            }
            if (badgeEl) {
                badgeEl.textContent = '运行中';
                badgeEl.className = 'inline-task-badge running';
            }

            // 添加进度条（如果没有的话）
            if (!card.querySelector('.task-progress-bar')) {
                const header = card.querySelector('.inline-task-header');
                if (header) {
                    const progressDiv = document.createElement('div');
                    progressDiv.className = 'task-progress-bar';
                    progressDiv.innerHTML = '<div class="task-progress-fill" style="width:0%"></div>';
                    header.after(progressDiv);
                }
            }
        }
    }

    function updateInlineTaskIterations(taskId, iterations) {
        const card = document.querySelector(`.inline-task-card[data-task-id="${cssEscape(taskId)}"]`);
        if (!card) return;

        // 更新 badge 文字
        const badgeEl = card.querySelector('.inline-task-badge.running');
        if (badgeEl) {
            badgeEl.textContent = `运行中 · 迭代 ${iterations}`;
        }

        // 更新进度条
        const progressFill = card.querySelector('.task-progress-fill');
        if (progressFill) {
            progressFill.style.width = Math.min(iterations * 10, 100) + '%';
        }

        // fallback: meta 区域
        const metaEl = card.querySelector('.inline-task-meta');
        if (metaEl) {
            const iterSpan = metaEl.querySelector('.task-iterations');
            if (iterSpan) {
                iterSpan.textContent = `迭代 ${iterations}`;
            } else if (iterations > 0) {
                const span = document.createElement('span');
                span.className = 'task-iterations';
                span.textContent = `迭代 ${iterations}`;
                metaEl.appendChild(span);
            }
        }
    }

    function renderAgentLoopCard(loop) {
        const card = document.createElement('div');
        card.className = 'agent-loop-card';

        const header = document.createElement('div');
        header.className = 'agent-loop-header';
        const hasDelegation = !!(loop.delegations && loop.delegations.length);
        const delegationFailed = hasDelegation && loop.delegations.some(d => d.status === 'failed');
        header.innerHTML = `
            <span>AgentLoop: ${loop.iterations || loop.loop_index != null ? (loop.loop_index + 1) : '?'} 轮迭代</span>
            <span class="tool-status-${hasDelegation ? (delegationFailed ? 'fail' : 'ok') : (loop.tool_success !== false ? 'ok' : 'fail')}">${hasDelegation ? (delegationFailed ? 'delegation failed' : 'delegation submitted') : (loop.tool_success !== false ? 'success' : 'fail')}</span>
        `;
        header.addEventListener('click', () => card.classList.toggle('expanded'));

        const body = document.createElement('div');
        body.className = 'agent-loop-body';

        if (hasDelegation) {
            loop.delegations.forEach(d => {
                const item = document.createElement('div');
                item.className = 'delegation-call';
                item.textContent = `异步 delegation: ${d.delegation_id || ''} (${d.status || 'unknown'})`;
                body.appendChild(item);
            });
        }

        // agent_loop_to_dict 输出: tool_name/tool_params/tool_result/tool_success/thinking_text/token_usage
        // 单轮多调用：遍历 executes 逐个渲染，兼容只有首条视图（无 executes）的旧数据
        const execs = (loop.executes && loop.executes.length)
            ? loop.executes
            : (loop.tool_name
                ? [{ tool_name: loop.tool_name, tool_params: loop.tool_params, success: loop.tool_success }]
                : []);
        execs.forEach(ex => {
            const toolName = ex.tool_name || '';
            if (!toolName) return;
            const success = ex.success !== false;
            const toolDiv = document.createElement('div');
            toolDiv.className = 'tool-call';
            let paramsText = '';
            try {
                const params = typeof ex.tool_params === 'string' ? JSON.parse(ex.tool_params || '{}') : (ex.tool_params || {});
                paramsText = escapeHtml(JSON.stringify(params, null, 2));
            } catch (e) {
                paramsText = escapeHtml(String(ex.tool_params || ''));
            }
            toolDiv.innerHTML = `
                <span class="tool-name">${escapeHtml(toolName)}</span>
                <span class="tool-status-${success ? 'ok' : 'fail'}" style="margin-left:8px">${success ? '✓' : '✗'}</span>
                ${paramsText ? `<div style="color:var(--text-muted);font-size:11px;margin-top:4px">${paramsText}</div>` : ''}
            `;
            body.appendChild(toolDiv);
        });

        // 仅展示 thinking 文本：thinking_result 是 <result> 内容，不应混入思考展示
        const thinkText = loop.thinking_text || '';
        if (thinkText) {
            const thinkDiv = document.createElement('div');
            thinkDiv.style.cssText = 'font-size:11px;color:var(--text-muted);margin-top:6px;white-space:pre-wrap';
            thinkDiv.textContent = thinkText.substring(0, 200);
            body.appendChild(thinkDiv);
        }

        if (loop.token_usage) {
            const llmDiv = document.createElement('div');
            llmDiv.style.cssText = 'font-size:11px;color:var(--text-muted);margin-top:6px';
            llmDiv.textContent = `Token: ${loop.token_usage}`;
            body.appendChild(llmDiv);
        }

        card.appendChild(header);
        card.appendChild(body);
        return card;
    }

    function renderMarkdown(text) {
        if (!text) return '';
        try {
            return marked.parse(text);
        } catch (e) {
            console.warn('[Chat] marked.parse 失败:', e.message);
            return escapeHtml(text);
        }
    }

    // ===== 新建会话入口 =====
    function initNewSessionTrigger() {
        const quickChat = document.getElementById('quick-chat-item');
        if (!quickChat) return;

        quickChat.addEventListener('click', () => {
            activateNewSessionState();
        });
    }

    /**
     * 激活"新建会话"状态（点击新建 or 页面加载无会话时默认触发）
     * @param {string} workspaceId 可选：指定新会话归属的工作区（工作区管理页「新建会话」入口）。
     *                             不在下拉选项中时（如系统工作区）静默回退到默认工作区。
     */
    function activateNewSessionState(workspaceId = '') {
        const quickChat = document.getElementById('quick-chat-item');
        clearAllSessionActive();
        if (quickChat) quickChat.classList.add('active');

        currentSessionId = '';
        currentSessionType = 'regular';
        pendingNewSession = true;

        // 新建会话：重置只读状态 + 显示输入区工作区选择器（自动选中默认工作区，可修改）
        currentSessionReadonly = false;
        applyReadonlyState('regular');
        populateWorkspaceOptions().then(() => {
            const sel = workspaceSelector();
            if (workspaceId && sel && [...sel.options].some(o => o.value === workspaceId)) {
                sel.value = workspaceId;
            }
            currentWorkspaceId = getWorkspaceId();
            showWorkspaceEditable();
            toggleWorkspaceSelector(true);
        });

        showEmptyState('新会话', '发送消息开始对话');
        hideRoutingLabel();
        hideContextInfo();
        refreshTaskPanels();
        messageInput()?.focus();
    }

    // ===== 侧边栏刷新 =====
    function refreshSidebarSessions() {
        loadActiveSessions();
    }

    // ===== 发送消息 =====
    async function sendMessage() {
        // 渠道助手会话只读，禁止发送
        if (currentSessionReadonly) return;
        const input = messageInput();
        // 任务执行中发送栏已禁用，拦截任何残留触发（防御性拦截）
        if (input?.disabled) return;
        // 有图片仍在上传中时拦截，避免发送时静默丢图
        if (imagePreviewArea()?.querySelector('.preview-loading')) {
            alert('图片上传中，请稍候再发送');
            return;
        }
        const text = input?.value?.trim();
        const images = [...pendingImages];
        if (!text && images.length === 0) return;

        input.value = '';
        input.style.height = 'auto';
        clearPendingImages();

        if (pendingNewSession) {
            pendingNewSession = false;
            const quickChat = document.getElementById('quick-chat-item');
            if (quickChat) quickChat.classList.remove('active');
            // 新会话已创建，隐藏输入区工作区选择器
            toggleWorkspaceSelector(false);
        }

        renderMessage({ role: 'user', content: text || '(图片)', images: images.length > 0 ? images : null, timestamp: Date.now() });

        const wsId = getWorkspaceId();

        let sessionId = currentSessionId;
        if (!sessionId) {
            try {
                const newSess = await API.post('/api/conversation/sessions', {
                    workspace_id: wsId || null,
                    channel_type: 'web',
                });
                sessionId = newSess.session_id;
                currentSessionId = sessionId;
                console.log('[Chat] 自动创建新会话:', sessionId, 'workspace:', wsId);
                refreshSidebarSessions();
                refreshTaskPanels();
            } catch (e) {
                console.error('[Chat] 创建会话失败:', e);
            }
        }

        try {
            const reqBody = {
                content: text || '(图片)',
                session_id: sessionId || undefined,
                stream: true,  // 启用流式回复
            };
            // 通用/渠道助手会话归属系统工作区：不覆盖为默认工作区（修复 bug 1.16）
            if (currentSessionType === 'general') {
                reqBody.workspace_id = 'general';
            } else if (currentSessionType === 'channel') {
                reqBody.workspace_id = 'channel';
            } else if (wsId) {
                reqBody.workspace_id = wsId;
            }
            if (images.length > 0) {
                reqBody.images = images.map(img => ({
                    path: img.path,
                    mime_type: img.mime_type,
                    width: img.width || 0,
                    height: img.height || 0,
                    size_bytes: img.size_bytes || 0,
                }));
                reqBody.message_type = 'user_image';
            }

            // 在 API 调用前标记流式会话（解决 task_started WS 事件先于 streamCache 设置的竞态）
            streamingSessionId = sessionId || null;

            const result = await API.post('/api/conversation/send', reqBody);

            // 流式回复：开启 SSE
            if (result.type === 'streaming' && result.request_id) {
                currentSessionId = result.session_id || sessionId;
                streamingSessionId = currentSessionId;  // 更新为后端分配的 session_id
                openStream(result.request_id, currentSessionId);
                return;
            }

            // 非流式响应：清除标记
            streamingSessionId = null;

            if (result.type === 'task_submitted') {
                renderInlineTaskCard({
                    task_id: result.task_id,
                    description: result.content || text,
                    status: 'submitted',
                });
            } else if (result.type === 'intervention_target_query') {
                // Web 单任务串行：直接打开干预输入弹窗（目标取当前运行任务）
                openInterventionModal();
            } else if (result.type === 'intervention_applied') {
                renderInlineTaskCard({
                    task_id: result.target_task_id,
                    description: '干预指令已发送',
                    status: 'running',
                });
            }

            // 斜杠指令响应：直接渲染为助手消息
            if (result.content && result.type === 'slash_command') {
                renderMessage({
                    role: 'assistant',
                    content: result.content,
                    timestamp: Date.now(),
                });
            }

            // 会话级多任务队列相关结果类型：直接渲染为助手消息
            // （session_busy=会话忙拒绝 / task_queue_full=队列已满 / query_status=状态查询回复
            //   / queued_task_* = 排队任务修改/删除结果）
            const messageLikeTypes = [
                'chat_response', 'confirm_intent',
                'session_busy', 'task_queue_full', 'query_status',
                'queued_task_modified', 'queued_task_cancelled', 'queued_task_op_failed',
                'intervention_failed', 'task_cancel_failed',
            ];
            if (result.content && messageLikeTypes.includes(result.type)) {
                // confirm_intent：附加建议意图提示（修复 bug 1.12 确认意图可读性）
                const extra = result.type === 'confirm_intent' && result.suggested_intent
                    ? `（建议意图: ${escapeHtml(String(result.suggested_intent))}，请回复确认或纠正）`
                    : '';
                renderMessage({
                    role: 'assistant',
                    content: result.content + extra,
                    agent_loop: result.metadata?.agent_loop,
                    timestamp: Date.now(),
                });
            }

            if (result.session_id) {
                currentSessionId = result.session_id;
            }

            // 刷新上下文长度指示器
            refreshContextInfo(currentSessionId);

        } catch (err) {
            console.error('[Chat] 发送失败:', err);
            renderMessage({
                role: 'assistant',
                content: `${svgIcon('icon-x-circle', 14)} 发送失败：${err.message}`,
                timestamp: Date.now(),
            });
        }
    }

    // ===== 干预指令弹窗（任务执行中经任务条「干预」按钮打开，仅文本） =====
    function openInterventionModal() {
        const modal = interventionModalEl();
        const input = interventionInput();
        if (!modal || !input) return;
        const task = runningTasks.find(t => t.status === 'running') || runningTasks[0];
        if (!task) return;
        interventionTargetTaskId = task.task_id;
        const nameEl = interventionTargetName();
        if (nameEl) nameEl.textContent = task.description || task.task_id;
        input.value = '';
        modal.classList.remove('hidden');
        setTimeout(() => input.focus(), 50);
    }

    async function submitIntervention() {
        const modal = interventionModalEl();
        const input = interventionInput();
        if (!modal || !input) return;
        const text = input.value.trim();
        if (!text) return;
        const targetId = interventionTargetTaskId;
        if (!targetId) return;
        modal.classList.add('hidden');
        const wsId = getWorkspaceId();
        const reqBody = {
            content: text,
            session_id: currentSessionId || undefined,
            stream: false,
            metadata: { intervention_target: targetId },
        };
        if (wsId) reqBody.workspace_id = wsId;
        try {
            const result = await API.post('/api/conversation/send', reqBody);
            if (result.type === 'intervention_applied') {
                renderInlineTaskCard({
                    task_id: result.target_task_id,
                    description: '干预指令已发送',
                    status: 'running',
                });
            } else if (result.content && (
                result.type === 'task_cancelled' || result.type === 'task_cancel_failed'
                || result.type === 'intervention_failed'
            )) {
                renderMessage({
                    role: 'assistant',
                    content: result.content,
                    timestamp: Date.now(),
                });
            }
        } catch (err) {
            console.error('[Chat] 干预发送失败:', err);
        }
    }

    // ===== 任务状态栏 =====
    // 发送栏禁用/恢复（任务执行中仅经「干预」按钮弹窗发送指令，见渠道差异化设计）
    function updateSendBarState(runningCount) {
        const input = messageInput();
        const btn = sendBtn();
        const attach = attachImageBtn();
        const disabled = runningCount > 0;
        if (input) input.disabled = disabled;
        if (btn) btn.disabled = disabled;
        if (attach) attach.disabled = disabled;
    }

    function updateTaskStatusBar(tasks) {
        const bar = taskStatusBar();
        if (!bar) return;

        const running = tasks.filter(t => t.status === 'running');
        const queued = tasks.filter(t => t.status === 'queued');

        const runningCount = document.getElementById('running-count');
        const queuedCount = document.getElementById('queued-count');
        if (runningCount) runningCount.textContent = running.length;
        if (queuedCount) queuedCount.textContent = queued.length;

        if (running.length > 0 || queued.length > 0) {
            bar.classList.remove('hidden');
        } else {
            bar.classList.add('hidden');
        }

        // 发送栏禁用状态与干预按钮跟随运行任务（web 单任务串行）
        updateSendBarState(running.length);

        const hint = interventionHint();
        const hintName = hintTaskName();
        const btnIntervene = interventionBtn();
        if (hint && hintName) {
            if (running.length === 1) {
                hint.classList.remove('hidden');
                // 只展示单行省略形态（CSS 截断），完整文本挂 title 供悬停查看：
                // description 就是用户原始发言，长代码/日志整段铺开会把输入区顶高
                const label = running[0].description || running[0].task_id || '';
                hintName.textContent = label;
                hintName.title = label;
            } else if (running.length > 1) {
                hint.classList.remove('hidden');
                hintName.textContent = `${running.length} 个任务`;
                hintName.title = '';
            } else {
                hint.classList.add('hidden');
            }
            if (btnIntervene) {
                btnIntervene.style.display = running.length > 0 ? '' : 'none';
            }
        }
    }

    // ===== WebSocket 消息处理 =====
    function initWebSocket() {
        if (!ws) return;

        ws.subscribe('system', (data) => {
            const event = data.event || data.type;
            const payload = data.data || data;

            if (event === 'task_started' || event === 'task_completed' || event === 'task_progress'
                || event === 'sub_agents_batch_start' || event === 'sub_agent_start'
                || event === 'sub_agent_progress' || event === 'sub_agent_stream'
                || event === 'sub_agent_end' || event === 'sub_agents_batch_end'
                || event === 'queue_status') {
            }

            if (event === 'approval_needed') {
                // 工具审批请求：渲染审批弹窗（修复 bug 1.12：此前无前端处理）
                showApprovalModal(payload);
            } else if (event === 'approval_resolved') {
                // 审批已处理（批准/拒绝/超时）：关闭对应弹窗
                closeApprovalModal(payload);
            } else if (event === 'customer_input_needed') {
                // customer_input 用户输入请求：渲染交互卡片（Web 专属工具）
                showCustomerInputCard(payload);
            } else if (event === 'customer_input_resolved') {
                // 作答/超时结果：同步卡片状态（兼容多标签页）
                resolveCustomerInputCard(payload);
            } else if (event === 'task_started') {
                // 父任务 delegation 汇总阶段会重新入队并再次发 task_started；
                // 不要为同一任务创建第二张内联卡片。
                const existingCard = document.querySelector(`.inline-task-card[data-task-id="${cssEscape(payload.task_id)}"]`);
                const taskStream = _firstSessionStream(payload.session_id);
                if (taskStream && !taskStream.task_id) taskStream.task_id = payload.task_id;
                runningTasks.push({
                    task_id: payload.task_id,
                    description: payload.description || payload.task_id,
                    status: 'running',
                    current_iteration: 0,
                    session_id: payload.session_id || '',
                    workspace_id: payload.workspace_id || '',
                    workspace_name: payload.workspace_name || '',
                });
                updateTaskStatusBar(runningTasks);
                renderRunningTasksPanel();
                // Suppress inline task card if streaming is active or being initiated for this session
                const isStreamingActive = _hasSessionStream(payload.session_id) ||
                    streamingSessionId === payload.session_id ||
                    (payload.session_id === currentSessionId && streamCache.size > 0);
                if (!existingCard && !isStreamingActive && (payload.session_id === currentSessionId || !currentSessionId)) {
                    renderInlineTaskCard({
                        task_id: payload.task_id,
                        description: payload.description || payload.task_id,
                        status: 'running',
                        workspace_name: payload.workspace_name || '',
                    });
                }
            } else if (event === 'task_completed' || event === 'task_failed' || event === 'task_cancelled') {
                // 后端取消时发布 TASK_COMPLETED 且携带 cancelled:true（result_persister），
                // 不能一律映射为 completed（修复 bug 1.4）
                const status = event === 'task_completed'
                    ? (payload.cancelled ? 'cancelled' : 'completed')
                    : event === 'task_failed' ? 'failed' : 'cancelled';
                for (const [requestId, stream] of streamCache) {
                    if (stream.task_id === payload.task_id) {
                        stream.status = status;
                        if (status !== 'waiting_children') closeStream(requestId, { keepFinal: true });
                    }
                }
                runningTasks = runningTasks.filter(t => t.task_id !== payload.task_id);
                updateTaskStatusBar(runningTasks);
                // 任务面板按会话隔离：只刷新当前会话的面板即可（后端按 session_id 过滤）
                refreshTaskPanels();

                // 改造3+4：传递 agent_loops 用于渲染执行过程
                console.log('[Chat] task_completed: task_id=', payload.task_id?.substring(0, 16), 'has_loops:', !!payload.agent_loops, 'loops_count:', payload.agent_loops?.length || 0);
                updateInlineTaskCard(
                    payload.task_id,
                    status,
                    payload.result || null,
                    payload.error || null,
                    payload.agent_loops || null
                );

                // Task 完成后刷新当前会话消息（使用 payload.session_id 确保归属正确）
                const completedSessionId = payload.session_id || currentSessionId;
                console.log('[Chat] completedSessionId:', completedSessionId?.substring(0, 16), 'currentSessionId:', currentSessionId?.substring(0, 16), 'match:', completedSessionId === currentSessionId);
                if (completedSessionId === currentSessionId) {
                    console.log('[Chat] Task', payload.task_id, event, ', 刷新当前会话消息');
                    loadSessionMessages(currentSessionId);
                } else if (completedSessionId) {
                    // 非当前会话：只刷新侧边栏预览/未读角标
                    console.log('[Chat] Task', payload.task_id, event, ', 刷新后台会话:', completedSessionId);
                    refreshSidebarSessions();
                }
            } else if (event === 'chat_message') {
                // IM 渠道（QQ/微信等）入站消息实时推送：后端 ChannelService 发布
                // CHAT_MESSAGE → ws_event_bridge → system 频道（此前无任何发布方，
                // 只能等该会话任务完成后才被动刷新，表现为「必须刷新页面才看得到」）。
                const inboundSessionId = payload.session_id || '';
                if (inboundSessionId) {
                    if (inboundSessionId === currentSessionId) {
                        // 本端正在流式渲染该会话时不能重载消息列表，否则会打断流式输出
                        const activeStream = _hasSessionStream(inboundSessionId) ||
                            streamingSessionId === inboundSessionId;
                        if (!activeStream) loadSessionMessages(currentSessionId);
                    } else {
                        // 非当前会话：只刷新侧边栏预览/未读角标
                        refreshSidebarSessions();
                    }
                }
            } else if (event === 'task_loop_progress') {
                const task = runningTasks.find(t => t.task_id === payload.task_id);
                if (task) task.current_iteration = (payload.loop_index || 0) + 1;
                updateInlineTaskIterations(payload.task_id, task?.current_iteration || 0);
                renderRunningTasksPanel();
                // 实时刷新上下文 token 指示器（后端每轮 AgentLoop 结束推送 prompt_tokens）。
                // 只处理父任务（顶层任务）的循环事件：子 Agent 的上下文与父任务无关，
                // 其 prompt_tokens 不用于父会话指示器（后端以 parent_id 标记）。
                // 不做棘轮：agent_loop 会触发上下文压缩，压缩后 prompt_tokens 回落，
                // 每轮事件携带的就是当前真实占用，直接刷新即可。
                if (!payload.parent_id && (payload.prompt_tokens || 0) > 0) {
                    applyLiveContextTokens(payload.prompt_tokens);
                }
            } else if (event === 'task_status') {
                // 兼容旧事件名（实际后端广播为 queue_status）
                updateTaskStatusBar(payload.tasks || []);
                renderRunningTasksPanel();
            } else if (event === 'queue_status') {
                // 后端广播结构: {action, task_id, position, description}（渠道差异化改造补充 description）
                if (payload.action === 'enqueued' || payload.action === 'updated') {
                    queuedTasks.set(payload.task_id, {
                        description: payload.description || payload.task_id,
                        position: payload.position || 0,
                    });
                } else if (payload.action === 'dequeued' || payload.action === 'cancelled') {
                    queuedTasks.delete(payload.task_id);
                }
                const combined = [
                    ...runningTasks,
                    ...[...queuedTasks.entries()].map(([id, info]) => ({
                        task_id: id,
                        status: 'queued',
                        description: info.description,
                    })),
                ];
                updateTaskStatusBar(combined);
                renderRunningTasksPanel();
            } else if (event === 'sub_agents_batch_start') {
                // 批量子 Agent 启动：tool_start 已创建容器，此处仅做兼容刷新
                // payload: { agents, parent_task_id, session_id, loop_index, max_parallel }
                let batch = findSubAgentBatch(payload.parent_task_id, payload.session_id, payload.loop_index);
                // native delegation 没有 tool_start；如果批次事件先于/独立于
                // 父流中的其他事件到达，必须在这里主动创建展示容器。
                if (!batch && Array.isArray(payload.agents)) {
                    const rec = [...streamCache.values()].find(r =>
                        r.session_id === (payload.session_id || currentSessionId)
                        && r.status !== 'done'
                    ) || [...streamCache.values()].find(r =>
                        r.session_id === (payload.session_id || currentSessionId)
                    );
                    const card = rec && ensureStreamCard(rec);
                    if (card) {
                        batch = createSubAgentBatchStreaming({
                            parentTaskId: payload.parent_task_id,
                            agents: payload.agents,
                            session_id: payload.session_id,
                            loopIndex: payload.loop_index,
                        });
                        card.appendChild(batch);
                        replayPendingSubAgentEvents(batch, payload.parent_task_id, payload.session_id, payload.loop_index);
                    }
                }
                if (batch && Array.isArray(payload.agents)) {
                    // 若 tool_start 没携带 agents（罕见），补建子项
                    const hasItems = batch.querySelector('.sub-agent-item');
                    if (!hasItems) {
                        const list = batch.querySelector('.sub-agent-list');
                        if (list) {
                            list.innerHTML = payload.agents.map((a, i) => {
                                const subId = String(a.id || ('agent_' + i));
                                const goal = escapeHtml((a.goal || '').substring(0, 100));
                                return `<div class="sub-agent-item" data-sub-id="${escapeHtml(subId)}" data-parent-task-id="${escapeHtml(payload.parent_task_id)}">
                                    <div class="sub-agent-item-header clickable" title="等待执行，点击可查看实时进展" onclick="window.toggleSubAgentItem(this)">
                                        <span class="sub-agent-toggle">▶</span>
                                        <span class="sub-agent-status status-waiting">·</span>
                                        <span class="sub-agent-goal" title="${escapeHtml(a.goal || '')}">${goal || escapeHtml(subId)}</span>
                                        <span class="sub-agent-meta"></span>
                                    </div>
                                </div>`;
                            }).join('');
                        }
                    }
                    const prog = batch.querySelector('.sub-agent-batch-progress');
                    if (prog) prog.textContent = `0 / ${payload.agents.length}`;
                    replayPendingSubAgentEvents(batch, payload.parent_task_id, payload.session_id, payload.loop_index);
                }
            } else if (event === 'sub_agent_start') {
                // 单个子 Agent 启动：将对应项状态置为 running
                // payload: { sub_id, goal, depth, parent_task_id, session_id, loop_index }
                const batch = findSubAgentBatch(payload.parent_task_id, payload.session_id, payload.loop_index);
                if (batch) applySubAgentEvent(batch, event, payload);
                else cacheSubAgentEvent(payload.parent_task_id, payload.session_id, payload.loop_index, event, payload);
            } else if (event === 'sub_agent_progress') {
                // 单个子 Agent 进度：更新迭代计数
                // payload: { sub_id, loop_index, iteration, tool_name, thinking, parent_task_id, session_id }
                const batch = findSubAgentBatch(payload.parent_task_id, payload.session_id, payload.loop_index);
                if (batch) applySubAgentEvent(batch, event, payload);
                else cacheSubAgentEvent(payload.parent_task_id, payload.session_id, payload.loop_index, event, payload);
            } else if (event === 'sub_agent_stream') {
                // 子 Agent token 级流式事件（与父 Agent SSE 同源事件，经 EventBus/WS 转发）
                // payload: { sub_id, parent_task_id, session_id, loop_index, event: {type, kind/seg_id/content/tool/success} }
                const batch = findSubAgentBatch(payload.parent_task_id, payload.session_id, payload.loop_index);
                if (batch) applySubAgentEvent(batch, event, payload);
                else cacheSubAgentEvent(payload.parent_task_id, payload.session_id, payload.loop_index, event, payload);
            } else if (event === 'sub_agent_end') {
                // 单个子 Agent 完成：更新状态 + 标记可懒加载详情
                // payload: { sub_id, goal, success, summary, loops_count, token_usage, elapsed_ms, error, parent_task_id, session_id, loop_index }
                const batch = findSubAgentBatch(payload.parent_task_id, payload.session_id, payload.loop_index);
                if (batch) applySubAgentEvent(batch, event, payload);
                else cacheSubAgentEvent(payload.parent_task_id, payload.session_id, payload.loop_index, event, payload);
            } else if (event === 'sub_agents_batch_end') {
                // 批量完成：整体状态收尾（详细 stats 由 tool_end / buildStreamCardInner 渲染）
                // payload: { results, parent_task_id, session_id, loop_index }
                const batch = findSubAgentBatch(payload.parent_task_id, payload.session_id, payload.loop_index);
                if (batch) {
                    const okCount = Array.isArray(payload.results) ? payload.results.filter(r => r.success).length : 0;
                    const total = Array.isArray(payload.results) ? payload.results.length : 0;
                    const allOk = okCount === total && total > 0;
                    const statusEl = batch.querySelector('.sub-agent-batch-status');
                    if (statusEl) {
                        statusEl.classList.remove('streaming');
                        statusEl.classList.add(allOk ? 'completed' : 'failed');
                        statusEl.textContent = allOk ? '已完成' : `${okCount}/${total} 成功`;
                    }
                }
            }
        });
    }

    // ===== 工具审批弹窗（修复 bug 1.12）=====
    const pendingApprovals = new Map();  // request_id -> modal element

    // 参数值 → 展示文本（对象/数组格式化展开；其余转字符串，换行交由 CSS 处理）
    function formatApprovalParamValue(value) {
        if (value === null || value === undefined) return String(value);
        if (typeof value === 'object') {
            try { return JSON.stringify(value, null, 2); } catch (e) { return String(value); }
        }
        return String(value);
    }

    // 工具参数 → 结构化键值行（对象按 key 展开，非对象退化为单行文本）
    function renderApprovalParams(toolParams) {
        let params = toolParams;
        if (typeof params === 'string') {
            try { params = JSON.parse(params); } catch (e) { params = null; }
        }
        const isPlainObject = params && typeof params === 'object' && !Array.isArray(params);
        if (!isPlainObject || Object.keys(params).length === 0) {
            const text = isPlainObject ? '无参数' : formatApprovalParamValue(toolParams);
            return `<div class="approval-params-empty">${escapeHtml(text || '无参数')}</div>`;
        }
        return Object.entries(params).map(([key, value]) => `
            <div class="approval-param">
                <span class="approval-param-key">${escapeHtml(key)}</span>
                <span class="approval-param-val">${escapeHtml(formatApprovalParamValue(value))}</span>
            </div>`).join('');
    }

    function showApprovalModal(payload) {
        const requestId = payload && payload.request_id;
        if (!requestId) {
            console.warn('[Approval] 事件缺少 request_id:', payload);
            return;
        }
        // 已存在同 request_id 弹窗则跳过（避免重复创建）
        if (pendingApprovals.has(requestId)) return;

        const toolName = payload.tool_name || '未知工具';
        const overlay = document.createElement('div');
        overlay.className = 'modal-overlay';
        overlay.dataset.taskId = payload.task_id || '';
        overlay.dataset.requestId = requestId;
        overlay.innerHTML = `
            <div class="modal modal-md approval-modal" role="dialog" aria-modal="true" aria-labelledby="approval-modal-title">
                <div class="modal-scroll">
                    <div class="modal-header">
                        <h2 id="approval-modal-title">
                            <span class="icon icon-sm" aria-hidden="true">${svgIcon('icon-shield', 16)}</span>
                            工具调用审批
                        </h2>
                        <button class="btn-icon" aria-label="关闭" data-approval-close>
                            <span class="icon icon-sm" aria-hidden="true">${svgIcon('icon-close', 16)}</span>
                        </button>
                    </div>
                    <div class="approval-notice">AI 请求调用需要确认的工具，请确认是否允许执行：</div>
                    <div class="approval-tool">
                        <div class="approval-tool-head">
                            <span class="approval-tool-name">${escapeHtml(toolName)}</span>
                            <span class="status-chip status-chip-warning">需确认</span>
                        </div>
                        <div class="approval-params">${renderApprovalParams(payload.tool_params)}</div>
                    </div>
                    ${payload.task_id ? `<div class="approval-task">任务 ID <code>${escapeHtml(String(payload.task_id))}</code></div>` : ''}
                    <div class="approval-error hidden" data-approval-error></div>
                    <div class="modal-footer">
                        <button class="btn btn-danger" data-approval-reject>拒绝</button>
                        <button class="btn btn-secondary" data-approval-approve-always>永久批准</button>
                        <button class="btn btn-primary" data-approval-approve>批准</button>
                    </div>
                </div>
            </div>`;
        document.body.appendChild(overlay);
        pendingApprovals.set(requestId, overlay);

        overlay.querySelector('[data-approval-close]').addEventListener('click', () => closeApprovalModalById(requestId));
        overlay.querySelector('[data-approval-approve]').addEventListener('click', () => resolveApproval(requestId, 'approve'));
        overlay.querySelector('[data-approval-approve-always]').addEventListener('click', () => resolveApproval(requestId, 'approve_always'));
        overlay.querySelector('[data-approval-reject]').addEventListener('click', () => resolveApproval(requestId, 'reject'));
        // Esc 关闭（与全局弹窗交互一致；关闭后后端仍等待审批超时）
        const onKeydown = (e) => {
            if (e.key === 'Escape') closeApprovalModalById(requestId);
        };
        document.addEventListener('keydown', onKeydown);
        overlay._onKeydown = onKeydown;
    }

    async function resolveApproval(requestId, action) {
        const overlay = pendingApprovals.get(requestId);
        const buttons = overlay ? Array.from(overlay.querySelectorAll('button')) : [];
        buttons.forEach(btn => { btn.disabled = true; });
        try {
            await API.post(`/api/plugins/approvals/${encodeURIComponent(requestId)}/${action}`);
            closeApprovalModalById(requestId);
        } catch (e) {
            // 请求失败（非「已被处理」）时保留弹窗并提示，避免静默失败
            console.warn('[Approval]', action, 'failed:', e.message);
            buttons.forEach(btn => { btn.disabled = false; });
            const errEl = overlay && overlay.querySelector('[data-approval-error]');
            if (errEl) {
                errEl.textContent = `操作失败：${e.message || '请重试'}`;
                errEl.classList.remove('hidden');
            }
        }
    }

    function closeApprovalModal(payload) {
        if (payload && payload.request_id) {
            closeApprovalModalById(payload.request_id);
            return;
        }
        // 兼容无 request_id 的旧事件：按 task_id 匹配关闭
        if (payload && payload.task_id) {
            for (const [rid, el] of pendingApprovals) {
                if (el.dataset.taskId === payload.task_id) {
                    closeApprovalModalById(rid);
                }
            }
        }
    }

    function closeApprovalModalById(requestId) {
        const el = pendingApprovals.get(requestId);
        if (el) {
            if (el._onKeydown) document.removeEventListener('keydown', el._onKeydown);
            el.remove();
            pendingApprovals.delete(requestId);
        }
    }

    // ===== customer_input 交互卡片（Web 专属工具）=====
    const pendingCustomerInputs = new Map();  // request_id -> 卡片元素

    function showCustomerInputCard(payload) {
        const requestId = payload && payload.request_id;
        if (!requestId) {
            console.warn('[CustomerInput] 事件缺少 request_id:', payload);
            return;
        }
        if (pendingCustomerInputs.has(requestId)) return;
        // 仅在当前会话渲染（payload 无 session_id 时不过滤，兼容旧事件）
        if (payload.session_id && currentSessionId && payload.session_id !== currentSessionId) return;

        const options = Array.isArray(payload.options) ? payload.options : [];
        const optionsHtml = options.map(opt =>
            `<button class="ci-option-btn" data-ci-option="${escapeHtml(opt)}">${escapeHtml(opt)}</button>`
        ).join('');

        const card = document.createElement('div');
        card.className = 'customer-input-card';
        card.dataset.requestId = requestId;
        card.innerHTML = `
            <div class="ci-header">
                <span class="ci-icon">${svgIcon('icon-inbox', 14)}</span>
                <span class="ci-title">等待你的回答</span>
            </div>
            <div class="ci-question">${escapeHtml(payload.question || '')}</div>
            ${optionsHtml ? `<div class="ci-options">${optionsHtml}</div>` : ''}
            <div class="ci-input-row">
                <input type="text" class="ci-input" placeholder="${options.length ? '或输入自定义回答…' : '请输入你的回答…'}" />
                <button class="btn btn-primary btn-sm ci-submit">发送</button>
            </div>
        `;

        // addEventListener 绑定（避免 IIFE 内联 onclick 失效问题）
        card.querySelectorAll('[data-ci-option]').forEach(btn => {
            btn.addEventListener('click', () => submitCustomerInput(requestId, btn.dataset.ciOption));
        });
        const inputEl = card.querySelector('.ci-input');
        card.querySelector('.ci-submit').addEventListener('click', () => submitCustomerInput(requestId, inputEl.value));
        inputEl.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') submitCustomerInput(requestId, inputEl.value);
        });

        // 插入位置：关联任务卡片之后；否则追加到消息区末尾
        const area = messagesArea();
        if (!area) return;
        const taskCard = payload.task_id
            ? area.querySelector(`.inline-task-card[data-task-id="${cssEscape(payload.task_id)}"]`)
            : null;
        if (taskCard) {
            taskCard.insertAdjacentElement('afterend', card);
        } else {
            area.appendChild(card);
        }
        pendingCustomerInputs.set(requestId, card);
        card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }

    async function submitCustomerInput(requestId, answer) {
        const text = (answer || '').trim();
        if (!text) return;
        const card = pendingCustomerInputs.get(requestId);
        if (!card || card.classList.contains('ci-resolved')) return;
        try {
            await API.post(`/api/tools/customer-input/${encodeURIComponent(requestId)}/respond`, { answer: text });
            markCustomerInputResolved(requestId, text, true);
        } catch (e) {
            console.warn('[CustomerInput] 提交失败:', e.message);
            markCustomerInputResolved(requestId, '', false, e.message);
        }
    }

    function markCustomerInputResolved(requestId, answer, answered, errMsg) {
        const card = pendingCustomerInputs.get(requestId);
        if (!card || card.classList.contains('ci-resolved')) return;

        // 未成功作答（提交失败/超时）：保留卡片并提示原因，允许用户重试
        if (!answered) {
            let errEl = card.querySelector('.ci-error');
            if (!errEl) {
                errEl = document.createElement('div');
                errEl.className = 'ci-answer ci-error';
                card.appendChild(errEl);
            }
            errEl.textContent = errMsg ? `提交失败：${errMsg}` : '该问题已处理';
            return;
        }

        // 作答成功：禁用交互、展示已答内容，随后自动淡出并从对话流移除
        card.classList.add('ci-resolved');
        card.querySelectorAll('button, input').forEach(el => { el.disabled = true; });
        card.querySelector('.ci-input-row')?.remove();
        card.querySelector('.ci-options')?.remove();
        const footer = document.createElement('div');
        footer.className = 'ci-answer';
        footer.textContent = `已回答：${answer}`;
        card.appendChild(footer);

        card.classList.add('ci-dismissing');
        setTimeout(() => dismissCustomerInputCard(requestId), 300);
    }

    function dismissCustomerInputCard(requestId) {
        const card = pendingCustomerInputs.get(requestId);
        if (!card) return;
        pendingCustomerInputs.delete(requestId);
        card.remove();
    }

    function resolveCustomerInputCard(payload) {
        const requestId = payload && payload.request_id;
        if (!requestId || !pendingCustomerInputs.has(requestId)) return;
        markCustomerInputResolved(requestId, payload.answer || '', !!payload.answered);
    }

    function showEmptyState(title, subtitle) {
        const area = messagesArea();
        if (area) {
            area.innerHTML = `<div class="empty-page"><div class="icon">${svgIcon('icon-inbox', 32)}</div><p>${escapeHtml(title)}<br><span style="color:var(--text-muted);font-size:12px">${escapeHtml(subtitle || '')}</span></p></div>`;
        }
    }
    
    // ===== 上下文长度指示器 =====
    // 最近一次 API 拉取的窗口/阈值缓存：task_loop_progress 实时更新 token 数时复用，
    // 避免每轮循环都打一次 context-info API
    let contextInfoCache = { budget: 0, trigger: 0 };

    function formatTokenCount(n) {
        if (n >= 1000000) return (n / 1000000).toFixed(1) + 'M';
        if (n >= 1000) return (n / 1000).toFixed(1) + 'K';
        return String(n);
    }

    function hideContextInfo() {
        const el = document.getElementById('context-info-text');
        if (el) el.classList.add('hidden');
    }

    /** 用缓存的窗口/阈值直接渲染 token 数（供 agent 循环中的实时更新，不打 API） */
    function applyLiveContextTokens(tokens) {
        const textEl = document.getElementById('context-info-text');
        if (!textEl || !tokens || tokens <= 0) return;
        const budget = contextInfoCache.budget || 0;
        const trigger = contextInfoCache.trigger || 0;
        const budgetText = budget ? ` / ${formatTokenCount(budget)} tokens` : ' tokens';
        const mark = trigger && tokens > trigger ? '（已超折叠阈值）' : '';
        textEl.textContent = `${formatTokenCount(tokens)}${budgetText}${mark}`;
        textEl.classList.remove('hidden');
    }

    async function refreshContextInfo(sessionId) {
        const textEl = document.getElementById('context-info-text');
        if (!textEl) return;
        if (!sessionId) { hideContextInfo(); return; }
        try {
            const info = await API.get(`/api/conversation/sessions/${sessionId}/context-info`);
            const tokens = info.token_estimate || 0;
            contextInfoCache.budget = info.context_window || 0;
            contextInfoCache.trigger = info.compress_trigger || 0;
            if (tokens <= 0) { hideContextInfo(); return; }
            // 窗口未知（模型未配 context_window 且无显式预算）时只显示占用，不再猜 128K
            applyLiveContextTokens(tokens);
        } catch (e) {
            console.debug('[Chat] 获取上下文信息失败:', e.message);
            hideContextInfo();
        }
    }

    /**
     * 渲染历史消息（首屏与向上翻页共用）。
     * taskResultIds 必须基于「合并后的完整已加载数组」构建：跨页时
     * submitted 在本页、result 在相邻页也能正确去重。
     * prepend 模式下渲染器逐条 insertBefore(firstChild)——必须逆序遍历，
     * 否则最终 DOM 顺序会整页反转（[a,b,c] 插完变 [c,b,a]）。
     */
    function renderHistoryMessages(msgList, taskResultIds, opts) {
        const prepend = !!(opts && opts.prepend);
        const ordered = prepend ? [...msgList].reverse() : msgList;
        ordered.forEach(msg => {
            console.log('[Chat] Rendering message:', msg.type, 'task_id:', msg.task_id?.substring(0, 16), 'has_loops:', !!msg.agent_loops, 'loops_count:', msg.agent_loops?.length || 0);
            if (msg.type === 'task_result') {
                // 子 Agent 结果内嵌在父任务的 sub-agent-batch 中展示，
                // 跳过独立的子任务结果消息（兼容历史已写入的脏数据）
                if ((msg.task_id || '').includes('__sub_')) {
                    return;
                }
                // description / result 由后端独立存储，直接读取
                // （content 为拼接摘要文本，仅供 LLM 上下文等文本场景使用）
                renderInlineTaskCard({
                    task_id: msg.task_id || '',
                    description: msg.description || '',
                    // 取消作为一种最终结果：同样渲染富卡片，保留已处理流程
                    status: msg.cancelled ? 'cancelled' : 'completed',
                    result: msg.result || '',
                    iterations: msg.iterations,
                    elapsed: msg.elapsed,
                    tokens: msg.tokens,
                    workspace_name: msg.workspace_name || '',
                    agent_loops: msg.agent_loops || null,
                }, { prepend });
            } else if (msg.type === 'task_submitted') {
                // 如果该任务已经有 result 消息（任意已加载页），跳过 submitted 消息
                if (taskResultIds.has(msg.task_id)) {
                    console.log('[Chat] 跳过已完成的 submitted 消息:', msg.task_id);
                    return;
                }
                // 否则显示为 submitted 状态
                renderInlineTaskCard({
                    task_id: msg.task_id || '',
                    description: msg.content || '',
                    status: 'submitted',
                    workspace_name: msg.workspace_name || '',
                }, { prepend });
            } else {
                renderMessage(msg, { prepend });
            }
        });
    }

    function buildTaskResultIdSet(msgList) {
        return new Set(
            msgList.filter(m => m.type === 'task_result').map(m => m.task_id)
        );
    }

    async function loadSessionMessages(sessionId) {
        const area = messagesArea();
        if (!area) return;
        area.innerHTML = `<div class="empty-page"><div class="icon">${svgIcon('icon-activity', 32)}</div><p>加载中...</p></div>`;
        historyPagination = { hasMore: false, loading: false };
        try {
            // 首屏只拉最近一页，更早历史滚动到顶部时再加载（loadOlderMessages）
            const resp = await API.get(
                `/api/conversation/sessions/${sessionId}/messages?limit=${HISTORY_PAGE_SIZE}&offset=0`
            );
            messages = resp.messages || [];
            historyPagination.hasMore = !!resp.has_more;
            area.innerHTML = '';
            if (messages.length === 0) {
                area.innerHTML = `<div class="empty-page"><div class="icon">${svgIcon('icon-inbox', 32)}</div><p>会话已加载，暂无历史消息</p></div>`;
                return;
            }

            // 关键修复：合并相同 task_id 的 submitted 和 result 消息
            // 如果同一个任务既有 submitted 又有 result，只渲染 result（已完成状态）
            renderHistoryMessages(messages, buildTaskResultIdSet(messages));

            // 加载完成后自动滚动到底部
            area.scrollTop = area.scrollHeight;
            // 刷新上下文长度指示器
            refreshContextInfo(sessionId);
        } catch (e) {
            console.debug('[Chat] 加载会话消息失败:', e.message);
            area.innerHTML = `<div class="empty-page"><div class="icon">${svgIcon('icon-inbox', 32)}</div><p>会话已切换<br><span style="color:var(--text-muted);font-size:12px">发送新消息开始对话</span></p></div>`;
        }
    }

    /**
     * 滚动到顶部加载更早一页历史消息。
     * 以「渲染前的 scrollHeight」为锚：渲染后 scrollTop = 新高度 - 旧高度，
     * 用户视野中的内容保持不动。请求期间置 loading 防止重复触发。
     */
    async function loadOlderMessages() {
        if (!historyPagination.hasMore || historyPagination.loading) return;
        if (!currentSessionId || messages.length === 0) return;
        const area = messagesArea();
        if (!area) return;
        historyPagination.loading = true;
        const prevHeight = area.scrollHeight;
        try {
            const sessionId = currentSessionId;
            const resp = await API.get(
                `/api/conversation/sessions/${sessionId}/messages?limit=${HISTORY_PAGE_SIZE}&offset=${messages.length}`
            );
            const older = resp.messages || [];
            historyPagination.hasMore = !!resp.has_more;
            if (older.length > 0 && sessionId === currentSessionId) {
                // 旧页在前合并；去重集合覆盖合并后全集（result 可能在新页已渲染）
                const merged = older.concat(messages);
                const taskResultIds = buildTaskResultIdSet(merged);
                messages = merged;
                renderHistoryMessages(older, taskResultIds, { prepend: true });
                // 顶部插入内容后平移滚动位置，保持视口稳定
                area.scrollTop = area.scrollHeight - prevHeight;
            }
        } catch (e) {
            console.debug('[Chat] 加载更早消息失败:', e.message);
        } finally {
            historyPagination.loading = false;
        }
    }

    /**
     * 页面加载恢复会话内容：先渲染历史消息，再重放草稿流。
     * 顺序执行是关键——loadSessionMessages 完成前会两次清空消息区（初始"加载中"
     * 占位与渲染前的 innerHTML=''），若与 rehydrateStreams 并发，刚按草稿重建的
     * 流式卡片会被清掉且不会重建（草稿重放只跑一次）。
     */
    async function restoreSessionContent(sessionId) {
        await loadSessionMessages(sessionId);
        rehydrateStreams(sessionId);
    }

    // ===== 恢复最近活跃会话（仅恢复普通会话，通用助手/渠道会话不自动恢复） =====
    // 支持 URL ?session=<id>&workspace=<id> 定向恢复（工作区"继续"入口）
    // 以及仅 ?workspace=<id>（工作区管理页"新建会话"入口）
    async function restoreLastActiveSession() {
        const urlParams = new URLSearchParams(window.location.search);
        const targetSession = urlParams.get('session');
        const targetWorkspace = urlParams.get('workspace');

        if (targetSession) {
            const wsId = targetWorkspace || '';
            currentSessionId = targetSession;
            currentWorkspaceId = wsId;
            currentSessionType = 'regular';
            if (wsId) {
                const sel = workspaceSelector();
                if (sel) sel.value = wsId;
            }
            restoreSessionContent(targetSession);
            refreshTaskPanels();
            // 清理 URL 参数，避免刷新后重复定向
            window.history.replaceState({}, '', window.location.pathname);
            return;
        }

        // 只带 ?workspace=<id>：在该工作区下开一个新会话（不预先建会话，首条消息才落库）
        if (targetWorkspace) {
            activateNewSessionState(targetWorkspace);
            window.history.replaceState({}, '', window.location.pathname);
            return;
        }

        try {
            const resp = await API.get('/api/conversation/recent?limit=5');
            const sessions = resp.sessions || [];

            // 只恢复普通会话（排除 general/channel 系统会话）
            const latestRegular = sessions.find(s => s.session_type !== 'general' && s.session_type !== 'channel');

            if (!latestRegular) {
                console.log('[Chat] 无普通历史会话，默认选中新建会话');
                activateNewSessionState();
                return;
            }

            const latest = latestRegular;
            const sessionId = latest.session_id;
            const wsId = latest.workspace_id || '';

            console.log('[Chat] 自动恢复最近会话:', sessionId, 'workspace:', wsId);

            currentSessionId = sessionId;
            currentWorkspaceId = wsId;
            currentSessionType = 'regular';

            if (wsId) {
                const sel = workspaceSelector();
                if (sel) sel.value = wsId;
            }

            if (latest.workspace_name) {
                showRoutingLabel({
                    workspace_id: wsId,
                    workspace_name: latest.workspace_name,
                    source: 'context',
                });
            }

            // 等侧栏会话条目渲染后再触发点击（复用 handleSessionItemClick 的完整
            // 交互：高亮/输入框/工作区锁定）。loadActiveSessions 是并发异步请求，
            // 首屏或服务端正忙（本会话往往正在流式输出）时 200ms 内未必渲染完，
            // 单次探测落空会跳过草稿恢复——改为轮询最多 ~3s，超时兜底直接恢复。
            const restoreDeadline = Date.now() + 3000;
            const tryClickRestore = () => {
                // 恢复期间用户已手动切到其他会话：放弃自动恢复
                if (currentSessionId !== sessionId) return;
                const sessionItem = document.querySelector(`.session-item[data-session="${cssEscape(sessionId)}"]`);
                if (sessionItem) {
                    console.log('[Chat] 自动选中会话:', sessionId);
                    sessionItem.click();
                    return;
                }
                if (Date.now() < restoreDeadline) {
                    setTimeout(tryClickRestore, 100);
                    return;
                }
                console.log('[Chat] 会话条目未找到，直接恢复消息与草稿流');
                restoreSessionContent(sessionId);
                refreshTaskPanels();
            };
            tryClickRestore();

        } catch (e) {
            console.debug('[Chat] 恢复最近会话失败:', e.message);
        }
    }

    async function loadRunningTasks() {
        try {
            const tasks = await API.get('/api/tasks/running');
            if (!Array.isArray(tasks)) return;
            runningTasks = tasks.map(t => ({
                task_id: t.task_id,
                description: t.description || t.task_id,
                status: 'running',
                current_iteration: t.current_loop || 0,
                session_id: t.session_id || '',
                workspace_id: t.workspace_id || '',
                workspace_name: t.workspace_name || '',
            }));
            updateTaskStatusBar(runningTasks);
            renderRunningTasksPanel();
        } catch (e) {
            console.debug('[Chat] 加载运行中任务失败:', e.message);
        }
    }

    // ===== 初始化 =====
    function init() {
        const input = messageInput();
        const btn = sendBtn();

        if (input) {
            input.addEventListener('input', () => {
                input.style.height = 'auto';
                input.style.height = Math.min(input.scrollHeight, 120) + 'px';
            });
            input.addEventListener('keydown', (e) => {
                if (e.key === 'Enter' && !shiftKey(e)) {
                    e.preventDefault();
                    sendMessage();
                }
            });
        }

        if (btn) {
            btn.addEventListener('click', sendMessage);
        }

        const interveneBtn = interventionBtn();
        if (interveneBtn) {
            interveneBtn.addEventListener('click', openInterventionModal);
        }
        const invInput = interventionInput();
        if (invInput) {
            invInput.addEventListener('keydown', (e) => {
                if (e.key === 'Enter' && !shiftKey(e)) {
                    e.preventDefault();
                    submitIntervention();
                }
            });
        }
        // 弹窗「发送」按钮（submitIntervention 在 IIFE 内部，不能内联 onclick）
        const interveneSendBtn = document.getElementById('btn-intervene-send');
        if (interveneSendBtn) {
            interveneSendBtn.addEventListener('click', submitIntervention);
        }

        initImageUpload();       // 图片上传支持
        initTaskPanel();           // 改造2: 含展开按钮
        // 任务卡片改事件委托：两个列表都会重写 innerHTML，容器只挂一次
        bindActions('running-tasks-list', {
            'task-detail': el => showTaskDetail(el.dataset.taskId, el.dataset.workspaceId || ''),
        });
        bindActions('history-tasks-list', {
            'task-detail': el => showTaskDetail(el.dataset.taskId, el.dataset.workspaceId || ''),
        });
        initWebSocket();
        initNewSessionTrigger();
        loadRunningTasks();        // 页面初始化拉取运行中任务（修复 bug 1.10）
        loadActiveSessions();      // 改造1: 扁平活跃会话列表
        restoreLastActiveSession();  // 支持 ?session= 参数定向恢复（工作区"继续"入口，修复 bug 4.7）
        loadHistoryTasksPanel();

        // 历史消息向上翻页：滚动到顶部时加载更早一页
        const msgArea = messagesArea();
        if (msgArea) {
            msgArea.addEventListener('scroll', () => {
                // scrollTop<=0：真实到达顶部（含亚像素抖动）
                if (msgArea.scrollTop <= 0) loadOlderMessages();
            });
        }

        // bfcache 恢复（浏览器后退/前进回聊天页）：DOMContentLoaded 不会重跑、
        // 旧 EventSource 已随页面冻结关闭——重拉草稿，为仍在流式的请求续传
        window.addEventListener('pageshow', (e) => {
            if (e.persisted && currentSessionId) rehydrateStreams(currentSessionId);
        });
    }

    function shiftKey(e) { return e.shiftKey; }

    document.addEventListener('DOMContentLoaded', init);
})();
