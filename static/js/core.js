/**
 * oimimo scheduler — core.js（Spec 54 卡 242 拆分产物，纯移动自 app.js）
 * 职责：共享 helper + 通用 UI（居中模态/编辑弹窗骨架、toast、escHtml、ColorPicker）
 *       + 横切关注点（bfcache 脏数据防护、HTMX 事件桥、全局错误日志）。
 * 依赖：无（被其余模块依赖）。加载顺序第一（base.html head）。
 */

/* ═══════════════════════════════════════════════════════════
   事件绑定工具
   ═══════════════════════════════════════════════════════════ */

// 会话级一次性监听绑定：boosted 导航会重复执行响应中的内联脚本（htmx executeScriptTags），
// 模板内 document/window 级监听须经 onceBind 挂载，防每次导航重复绑定。
// Spec 54 卡 244：自 app.js 迁入 core.js——calendar/gallery/orders 等模块的顶层
// onceBind 调用需要本函数在先加载（D28 链 core 第一）；纯移动，语义不变。
window.__onceBound = window.__onceBound || {};
function onceBind(target, type, key, fn) {
    if (window.__onceBound[key]) return;
    window.__onceBound[key] = true;
    target.addEventListener(type, fn);
}

/* ═══════════════════════════════════════════════════════════
   模态框
   ═══════════════════════════════════════════════════════════ */

// ── 居中模态框（Notion 风格新建）──
function openCenterModal(url, title) {
    document.getElementById('center-modal').classList.remove('hidden');
    document.getElementById('center-modal').querySelector('.modal-header h3').textContent = title || '新建订单';
    var actEl = document.getElementById('center-modal-actions'); if (actEl) actEl.innerHTML = '';
    // Spec 77：换弹窗内容前先清空底部固定操作栏并隐藏（防止上一个弹窗的按钮残留）
    var fEl = document.getElementById('center-modal-footer');
    if (fEl) { fEl.innerHTML = ''; fEl.classList.add('hidden'); }
    document.getElementById('center-modal-body').innerHTML = '<div class="empty-state"><div class="empty-state-text">加载中...</div></div>';
    htmx.ajax('GET', url || '/orders/new?modal=1', { target: '#center-modal-body' });
}

function closeCenterModal() {
    clearFormDirty();
    document.getElementById('center-modal').classList.add('hidden');
    // 并排模式（小票左 + 速览右）：关速览即退出并排态，小票回到原居中位（小票不跟着关）
    if (document.body && document.body.classList.contains('receipt-paired')) {
        document.body.classList.remove('receipt-paired');
        var rb = document.getElementById('receipt-body');
        if (rb) {
            var rows = rb.querySelectorAll('.receipt-row.is-active');
            for (var i = 0; i < rows.length; i++) rows[i].classList.remove('is-active');
        }
    }
    var actEl = document.getElementById('center-modal-actions'); if (actEl) actEl.innerHTML = '';
    // Spec 77：关闭时清空并隐藏底部固定操作栏
    var fEl2 = document.getElementById('center-modal-footer');
    if (fEl2) { fEl2.innerHTML = ''; fEl2.classList.add('hidden'); }
    // 刷新日历
    if (window.calendar) window.calendar.refetchEvents();
    // 刷新未排期池（#40 P2：仅日历页存在该容器，其余页面跳过，避免 htmx.ajax 拒绝产生 unhandled promise 噪音）
    if (document.getElementById('unscheduled-pool')) {
        htmx.ajax('GET', '/api/orders/unscheduled', { target: '#unscheduled-pool' });
    }
    // 刷新甘特图（按当前视图 + 「仅进行中/显示全部」筛选重建，避免忽略筛选）
    if (typeof window.refreshGanttData === 'function') {
        window.refreshGanttData();
    } else if (window._gantt) {
        fetch('/api/orders/gantt-data')
            .then(r => r.json())
            .then(data => {
                if (window._gantt && window._gantt.refresh) {
                    window._gantt.refresh(data);
                }
            });
    }
    // 主页：刷新本周排单/逾期表格，保证新建/编辑后立即反映
    if (window.location.pathname === '/' && typeof window.refreshDashboardTables === 'function') {
        window.refreshDashboardTables();
    }
    // 刷新统计卡片（保留用户选择的时间范围）
    refreshStatsPreservingRange();
    // P20d：补录工时弹窗关闭后，接续被暂存的归档确认（串行不并发）
    window.__workHoursPromptActive = false;
    if (window.__pendingArchiveConfirm) {
        var _pid = window.__pendingArchiveConfirm;
        window.__pendingArchiveConfirm = null;
        setTimeout(function() { archiveOrder(_pid, false); }, 300);
    }
}

// Escape 关闭
document.addEventListener('keydown', function(e) {
    if (e.key === 'Escape') {
        var m = document.getElementById('center-modal');
        if (m && !m.classList.contains('hidden')) {
            // 并排模式（小票左 + 速览右）：Esc 只关速览、保留小票；标记已处理，防止 stats.js 把两边一起关
            if (document.body && document.body.classList.contains('receipt-paired')) e.__receiptEscHandled = true;
            closeCenterModal();
        }
    }
});

// Spec 74 卡 346：点遮罩空白处关闭居中弹窗（#center-modal 是 overlay；e.target===this 只命中空白处）
document.addEventListener('click', function(e) {
    var m = document.getElementById('center-modal');
    if (m && !m.classList.contains('hidden') && e.target === m) closeCenterModal();
});


/* ═══════════════════════════════════════════════════════════
   Toast 通知
   ═══════════════════════════════════════════════════════════ */

function showToast(message, type) {
    type = type || 'info';
    const container = document.getElementById('toast-container');
    const toast = document.createElement('div');
    toast.className = `toast ${type}`;
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(() => toast.remove(), 3000);
}


/* ═══════════════════════════════════════════════════════════
   侧边栏收纳（收起/展开 + localStorage 记忆）
   ═══════════════════════════════════════════════════════════ */

function toggleSidebar() {
    var sidebar = document.getElementById('sidebar');
    if (!sidebar) return;
    sidebar.classList.toggle('collapsed');
    var collapsed = sidebar.classList.contains('collapsed');
    // 同步切换 .app-layout 类名，触发 --sidebar-width 变化
    var layout = document.querySelector('.app-layout');
    if (layout) layout.classList.toggle('sidebar-collapsed', collapsed);
    localStorage.setItem('sidebar-collapsed', collapsed ? 'true' : 'false');
    // 切换图标
    var icon = sidebar.querySelector('.sidebar-toggle-btn [data-lucide]');
    if (icon) {
        icon.setAttribute('data-lucide', collapsed ? 'panel-left-open' : 'panel-left-close');
        lucide.createIcons();
    }
}

function initSidebarState() {
    var collapsed = localStorage.getItem('sidebar-collapsed') === 'true';
    var sidebar = document.getElementById('sidebar');
    var layout = document.querySelector('.app-layout');
    if (collapsed && sidebar) {
        sidebar.classList.add('collapsed');
        if (layout) layout.classList.add('sidebar-collapsed');
        var icon = sidebar.querySelector('.sidebar-toggle-btn [data-lucide]');
        if (icon) {
            icon.setAttribute('data-lucide', 'panel-left-open');
            lucide.createIcons();
        }
    }
    // 为导航项添加 data-tooltip（收起时悬浮显示）
    document.querySelectorAll('.sidebar .nav-item').forEach(function(item) {
        var span = item.querySelector('span:not(.nav-badge)');
        if (span) item.setAttribute('data-tooltip', span.textContent.trim());
    });
}

/* ═══════════════════════════════════════════════════════════
   P16i 写后缓存失效（任务卡 39 / T16i.3）
   页面切换用跨文档 View Transitions + Speculation Rules 预取 + 浏览器 bfcache
   做「轻量缓存」。前进导航每次都是新鲜服务端渲染，天然不陈旧；唯一可能陈旧的
   是 bfcache/预取快照在写操作后被恢复。做法：任一写操作（htmx 非 GET 请求成功，
   覆盖新建/编辑/删除/归档/状态更新）后打「数据已变更」时间戳；页面若从 bfcache
   恢复且晚于本页加载时间的写操作发生过，则重新加载，保证切回列表/统计页展示最新数据。
   ═══════════════════════════════════════════════════════════ */
window.__pageLoadedAt = Date.now();

function markDataDirty() {
    try { sessionStorage.setItem('dataDirtyAt', String(Date.now())); } catch (e) {}
}

// P19-F11 X2：写操作统一入口——非 GET 且响应 ok 时自动 markDataDirty。
// 所有改数据的裸 fetch 必须经此封装（跨页 bfcache/预取缓存才不展示旧数据）；
// 纯读取（gantt-data/stats detail/export 打开文件夹/log-error）保持裸 fetch。
// Spec 96 卡 409：价目表写操作 URL 自动带当前预设 ?preset=（1 处覆盖所有 dirtyFetch；
// 预设切换是整页跳转，location.search 里的 preset 即当前预设）。
function dirtyFetch(url, opts) {
    opts = opts || {};
    var verb = (opts.method || 'GET').toUpperCase();
    // 价目表域请求统一补当前 preset 上下文（无 preset 参数则保持原样）
    if (typeof url === 'string' && url.indexOf('/tools/pricelist/') === 0
            && url.indexOf('preset=') === -1) {
        var m = /[?&]preset=([^&]*)/.exec(window.location.search || '');
        var cur = m ? decodeURIComponent(m[1]) : '';
        if (cur) {
            url += (url.indexOf('?') === -1 ? '?' : '&') + 'preset=' + encodeURIComponent(cur);
        }
    }
    return fetch(url, opts).then(function(res) {
        if (res.ok && verb !== 'GET') markDataDirty();
        return res;
    });
}

// htmx 非 GET 请求成功 = 写操作（create/update/delete/archive/status），统一标记数据变更
document.addEventListener('htmx:afterRequest', function(e) {
    var cfg = e.detail && e.detail.requestConfig;
    var verb = cfg && cfg.verb ? String(cfg.verb).toLowerCase() : '';
    var ok = e.detail && e.detail.successful;
    if (ok && verb && verb !== 'get') markDataDirty();
});

// 从 bfcache/预取快照恢复且数据已变更 → 刷新，避免展示旧快照
window.addEventListener('pageshow', function(e) {
    if (!e.persisted) return;
    var dirtyAt = 0;
    try { dirtyAt = parseInt(sessionStorage.getItem('dataDirtyAt') || '0', 10); } catch (err) {}
    if (dirtyAt && dirtyAt > (window.__pageLoadedAt || 0)) location.reload();
});

// HTMX 事件
// P20d：完成终态未录工时 → 弹补录窗（该监听器先于 orderUpdated 触发，见后端 triggers 键序）
document.addEventListener('promptWorkHours', function(e) {
    var d = (e && e.detail) || {};
    if (!d.id) return;
    window.__workHoursPromptActive = true;
    openCenterModal('/orders/' + d.id + '/work-hours', '记录工时');
});

document.addEventListener('orderUpdated', function(e) {
    closeEditModal();
    showToast('订单已更新', 'success');
    // P18-F7：编辑保存命中「过去时间+完成」→ 弹窗关闭后打开归档确认
    var d = (e && e.detail) || {};
    if (d.archiveConfirm) {
        // P20d：补录工时弹窗在场时先暂存，等其关闭后再串行弹归档确认
        if (window.__workHoursPromptActive) {
            window.__pendingArchiveConfirm = d.archiveConfirm;
        } else {
            setTimeout(function() { archiveOrder(d.archiveConfirm, false); }, 300);
        }
    }
});

document.addEventListener('orderDeleted', function() {
    showToast('订单已删除', 'info');
    // 返回上一层并刷新
    if (document.referrer && new URL(document.referrer).pathname !== window.location.pathname) {
        window.location.href = document.referrer;
    } else {
        window.location.href = '/orders';
    }
});


/* ═══════════════════════════════════════════════════════════
   Spec 22 小工具平台 — 事件桥 + 最近使用
   ═══════════════════════════════════════════════════════════ */

// HX-Trigger `closeCenterModal`：服务端写成功后关闭居中模态
document.addEventListener('closeCenterModal', function() {
    closeCenterModal();
});

// HX-Trigger `showToast`：detail 可为字符串或 {message, type}
document.addEventListener('showToast', function(e) {
    var d = e && e.detail;
    if (typeof d === 'string') {
        showToast(d, 'success');
        return;
    }
    d = d || {};
    if (d.message) showToast(d.message, d.type || 'success');
});

// ── Lucide 图标渲染（Spec 54 卡 244：自 base.html 内联迁入）──
// 初始渲染经 DOMContentLoaded（本文件在 head 加载，彼时 DOM 未就绪，不能直接调用）；
// htmx swap 后重渲染经 afterSwap（boosted 导航换肤/局部刷新均覆盖）。
document.addEventListener('DOMContentLoaded', function() { lucide.createIcons(); });
if (!window.__lucideAfterSwapBound) {
    window.__lucideAfterSwapBound = true;
    document.addEventListener('htmx:afterSwap', function() { lucide.createIcons(); });
}

// ── View Transition 作用域限定（修复弹窗打开瞬间整页闪烁）──
// base.html 全局开启 globalViewTransitions 后，「每一次」htmx 交换都会包一层
// document.startViewTransition()；而 components.css 的 vt-page-in/out 动画作用于
// 整页 root（交叉淡入+位移），侧边栏又被单独命名（view-transition-name:app-sidebar）
// 不参与淡入——局部交换（弹窗内容加载、卡片刷新）时整页闪一下，
// 视觉上表现为弹层打开瞬间左侧闪烁、像报错。
// htmx 交换执行器在每次交换前重读 globalViewTransitions，且 boosted 整页导航的
// 交换目标是 document.body、局部交换目标是具体元素——故在 beforeSwap 按目标动态
// 开关：body → 保留页面过渡动效；其余 → 关闭。真实整页导航另由 CSS
// @view-transition { navigation: auto } 兜底，不受此开关影响。
if (!window.__vtScopeBound) {
    window.__vtScopeBound = true;
    document.addEventListener('htmx:beforeSwap', function(evt) {
        if (window.htmx && htmx.config) {
            htmx.config.globalViewTransitions = (evt.detail.target === document.body);
        }
    });
}


/* ═══════════════════════════════════════════════════════════
   系统工具 — 错误日志 + 重启
   ═══════════════════════════════════════════════════════════ */

// ── 全局错误捕获 ──
window.addEventListener('error', function(e) {
    logFrontendError('JS Error', e.message, e.filename, e.lineno);
});

window.addEventListener('unhandledrejection', function(e) {
    // 过滤 View Transitions API 的正常跳过事件（非真实错误）
    var reason = e.reason;
    if (reason && reason.name === 'AbortError') { e.preventDefault(); return; }
    // #46 reason 为空（拿不到任何错误信息）的 rejection 属无害噪音，静默忽略不进日志
    if (reason === undefined || reason === null || String(reason).trim() === '') {
        e.preventDefault(); return;
    }
    logFrontendError('Unhandled Promise', String(reason), '', 0);
});

function logFrontendError(type, message, source, line) {
    // 存储到 localStorage
    var logs = [];
    try { logs = JSON.parse(localStorage.getItem('app-error-logs') || '[]'); } catch(e) {}
    logs.push({
        time: new Date().toISOString(),
        type: type,
        message: message,
        source: source || '',
        line: line || 0,
        url: window.location.href
    });
    if (logs.length > 100) logs = logs.slice(-100);  // 最多 100 条
    try { localStorage.setItem('app-error-logs', JSON.stringify(logs)); } catch(e) {}

    // 同时上报到服务器
    try {
        fetch('/api/log-error', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                time: new Date().toISOString(),
                type: type,
                message: message,
                source: source,
                line: line
            })
        });
    } catch(e) {}
}

function escHtml(s) {
    if (!s) return '';
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}


/* ═══════════════════════════════════════════════════════════
   原生滑动面板选色器（方案 E：色块 + 滑动面板）
   ═══════════════════════════════════════════════════════════ */

var ColorPicker = (function() {
    var activePanel = null; // 当前打开的面板

    // HSV → Hex
    function hsvToHex(h, s, v) {
        var r, g, b;
        var i = Math.floor(h / 60) % 6;
        var f = h / 60 - Math.floor(h / 60);
        var p = v * (1 - s);
        var q = v * (1 - f * s);
        var t = v * (1 - (1 - f) * s);
        switch (i) {
            case 0: r=v; g=t; b=p; break;
            case 1: r=q; g=v; b=p; break;
            case 2: r=p; g=v; b=t; break;
            case 3: r=p; g=q; b=v; break;
            case 4: r=t; g=p; b=v; break;
            case 5: r=v; g=p; b=q; break;
        }
        return '#' + [r,g,b].map(function(x) {
            return Math.round(x * 255).toString(16).padStart(2, '0');
        }).join('');
    }

    // Hex → HSV
    function hexToHsv(hex) {
        hex = hex.replace('#', '');
        if (hex.length === 3) hex = hex[0]+hex[0]+hex[1]+hex[1]+hex[2]+hex[2];
        var r = parseInt(hex.substring(0,2), 16) / 255;
        var g = parseInt(hex.substring(2,4), 16) / 255;
        var b = parseInt(hex.substring(4,6), 16) / 255;
        var max = Math.max(r, g, b), min = Math.min(r, g, b);
        var d = max - min, h = 0, s = max === 0 ? 0 : d / max, v = max;
        if (d !== 0) {
            switch (max) {
                case r: h = ((g - b) / d + (g < b ? 6 : 0)) * 60; break;
                case g: h = ((b - r) / d + 2) * 60; break;
                case b: h = ((r - g) / d + 4) * 60; break;
            }
        }
        return { h: h, s: s, v: v };
    }

    // 绘制饱和度/亮度区域
    function drawSB(canvas, hue) {
        var ctx = canvas.getContext('2d');
        var w = canvas.width, h = canvas.height;
        // 背景色 = 当前色相
        ctx.fillStyle = 'hsl(' + hue + ', 100%, 50%)';
        ctx.fillRect(0, 0, w, h);
        // 白色渐变（左→右）
        var whiteGrad = ctx.createLinearGradient(0, 0, w, 0);
        whiteGrad.addColorStop(0, 'rgba(255,255,255,1)');
        whiteGrad.addColorStop(1, 'rgba(255,255,255,0)');
        ctx.fillStyle = whiteGrad;
        ctx.fillRect(0, 0, w, h);
        // 黑色渐变（下→上）
        var blackGrad = ctx.createLinearGradient(0, 0, 0, h);
        blackGrad.addColorStop(0, 'rgba(0,0,0,0)');
        blackGrad.addColorStop(1, 'rgba(0,0,0,1)');
        ctx.fillStyle = blackGrad;
        ctx.fillRect(0, 0, w, h);
    }

    // 创建面板 HTML
    function createPanel(triggerEl, opts) {
        var hex = opts.hex || '#b0b0aa';
        var hsv = hexToHsv(hex);
        var panelId = 'cp-' + Math.random().toString(36).substr(2, 6);

        var wrapper = document.createElement('div');
        wrapper.className = 'cp-wrapper';
        triggerEl.parentNode.insertBefore(wrapper, triggerEl);
        wrapper.appendChild(triggerEl);

        var panel = document.createElement('div');
        panel.className = 'cp-panel';
        panel.id = panelId;
        panel.innerHTML =
            '<canvas class="cp-sb-area" width="216" height="140"></canvas>' +
            '<div class="cp-hue-bar"><div class="cp-hue-cursor"></div></div>' +
            '<div class="cp-bottom">' +
                '<div class="cp-preview"></div>' +
                '<input class="cp-hex-input" type="text" value="' + hex + '" maxlength="7">' +
                (opts.showClear ? '<button class="cp-clear-btn" type="button">清除</button>' : '') +
            '</div>';

        wrapper.appendChild(panel);

        var sbCanvas = panel.querySelector('.cp-sb-area');
        var sbCursor = document.createElement('div');
        sbCursor.className = 'cp-sb-cursor';
        sbCanvas.appendChild(sbCursor);
        var hueBar = panel.querySelector('.cp-hue-bar');
        var hueCursor = panel.querySelector('.cp-hue-cursor');
        var preview = panel.querySelector('.cp-preview');
        var hexInput = panel.querySelector('.cp-hex-input');

        var state = { h: hsv.h, s: hsv.s, v: hsv.v };

        function updateUI() {
            var hexVal = hsvToHex(state.h, state.s, state.v);
            preview.style.background = hexVal;
            hexInput.value = hexVal;
            triggerEl.style.background = hexVal;
            triggerEl.dataset.hex = hexVal;
            sbCursor.style.left = (state.s * 216) + 'px';
            sbCursor.style.top = ((1 - state.v) * 140) + 'px';
            hueCursor.style.left = (state.h / 360 * 216) + 'px';
        }
        function fireChange() {
            if (opts.onChange) opts.onChange(hsvToHex(state.h, state.s, state.v));
        }

        // 绘制饱和度区域
        function redrawSB() { drawSB(sbCanvas, state.h); }
        redrawSB();
        updateUI();

        // === 交互：饱和度/亮度区域 ===
        var sbDragging = false;
        function sbInteract(e) {
            var rect = sbCanvas.getBoundingClientRect();
            var x = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
            var y = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height));
            state.s = x;
            state.v = 1 - y;
            updateUI();
        }
        sbCanvas.addEventListener('mousedown', function(e) { sbDragging = true; sbInteract(e); e.preventDefault(); });
        document.addEventListener('mousemove', function(e) { if (sbDragging) sbInteract(e); });
        document.addEventListener('mouseup', function() { if (sbDragging) { sbDragging = false; fireChange(); } });

        // === 交互：色相条 ===
        var hueDragging = false;
        function hueInteract(e) {
            var rect = hueBar.getBoundingClientRect();
            var x = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
            state.h = x * 360;
            redrawSB();
            updateUI();
        }
        hueBar.addEventListener('mousedown', function(e) { hueDragging = true; hueInteract(e); e.preventDefault(); });
        document.addEventListener('mousemove', function(e) { if (hueDragging) hueInteract(e); });
        document.addEventListener('mouseup', function() { if (hueDragging) { hueDragging = false; fireChange(); } });

        // === 交互：hex 输入 ===
        hexInput.addEventListener('change', function() {
            var v = hexInput.value.trim();
            if (!v.startsWith('#')) v = '#' + v;
            if (/^#[0-9a-fA-F]{6}$/.test(v)) {
                var newHsv = hexToHsv(v);
                state.h = newHsv.h; state.s = newHsv.s; state.v = newHsv.v;
                redrawSB();
                updateUI();
                fireChange();
            }
        });

        // === 交互：清除按钮 ===
        var clearBtn = panel.querySelector('.cp-clear-btn');
        if (clearBtn && opts.onClear) {
            clearBtn.addEventListener('click', function() { opts.onClear(); closePanel(); });
        }

        // === 定位面板（fixed，不被父容器裁剪）===
        function positionPanel() {
            var rect = triggerEl.getBoundingClientRect();
            var pw = 240, ph = 230;
            var left = rect.left;
            var top = rect.bottom + 6;
            if (left + pw > window.innerWidth - 10) left = window.innerWidth - pw - 10;
            if (top + ph > window.innerHeight - 10) top = rect.top - ph - 6;
            if (left < 10) left = 10;
            panel.style.left = left + 'px';
            panel.style.top = top + 'px';
        }

        // === 打开/关闭 ===
        function openPanel() {
            closeAllPanels();
            panel.classList.add('open');
            activePanel = panel;
            positionPanel();
            var curHex = triggerEl.dataset.hex || hex;
            var curHsv = hexToHsv(curHex);
            state.h = curHsv.h; state.s = curHsv.s; state.v = curHsv.v;
            redrawSB();
            updateUI();
        }

        triggerEl.addEventListener('click', function(e) {
            e.stopPropagation();
            if (panel.classList.contains('open')) {
                closePanel();
            } else {
                openPanel();
            }
        });

        // 阻止面板内的点击冒泡（避免关闭）
        panel.addEventListener('click', function(e) { e.stopPropagation(); });

        return { open: openPanel, close: closePanel, destroy: function() { wrapper.parentNode.insertBefore(triggerEl, wrapper); wrapper.remove(); } };
    }

    function closePanel() {
        if (activePanel) {
            activePanel.classList.remove('open');
            activePanel = null;
        }
    }

    function closeAllPanels() {
        document.querySelectorAll('.cp-panel.open').forEach(function(p) { p.classList.remove('open'); });
        activePanel = null;
    }

    // 点击页面空白处关闭
    document.addEventListener('click', function() { closeAllPanels(); });

    return {
        create: createPanel,
        closeAll: closeAllPanels,
        hsvToHex: hsvToHex,
        hexToHsv: hexToHsv
    };
})();

/* ═══════════════════════════════════════════════════════════
   通用下拉菜单（details.dropdown）
   点击菜单外区域或点击菜单项后关闭；boosted 导航下经 onceBind 防重复绑定。
   ═══════════════════════════════════════════════════════════ */
onceBind(document, 'click', 'dropdown-global-close', function(e) {
    document.querySelectorAll('details.dropdown[open]').forEach(function(d) {
        if (!d.contains(e.target)) d.removeAttribute('open');
    });
    // 点击菜单项（a/button）后关闭所属下拉
    var item = e.target && e.target.closest ? e.target.closest('.dropdown-menu a, .dropdown-menu button') : null;
    if (item) {
        var dd = item.closest('details.dropdown');
        if (dd) dd.removeAttribute('open');
    }
});
