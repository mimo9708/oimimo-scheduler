/**
 * oimimo scheduler — stats.js（Spec 54 卡 242 拆分产物，纯移动自 app.js）
 * 职责：统计域（收入 / 首页 / 统计实验室）——明细小票弹窗、gridstack 模块定制
 *       （布局保存/重置/设置面板）、图表 helper（主题/回退色/数据标签）、
 *       统计卡范围保持刷新、日期格式化。
 * 依赖：core.js（showToast/openCenterModal，运行时解析）。加载顺序第三。
 */


/* ═══════════════════════════════════════════════════════════
   统计明细小票弹窗（超市小票风格）
   ═══════════════════════════════════════════════════════════ */

// 事件委托：点击任意可点击统计卡打开小票
document.addEventListener('click', function(e) {
    var card = e.target.closest('.stat-card-clickable');
    if (!card) return;
    openReceipt(card.getAttribute('data-metric'), card.getAttribute('data-label'), card);
});

function openReceipt(metric, label, cardEl, extraParams) {
    var modal = document.getElementById('receipt-modal');
    if (!modal || !metric) return;

    var params = 'metric=' + encodeURIComponent(metric);
    var subtitle = '';

    // 主页统计卡：附带当前统计范围
    var grid = document.getElementById('stats-grid');
    if (grid && cardEl && grid.contains(cardEl)) {
        var from = grid.getAttribute('data-range-from');
        var to = grid.getAttribute('data-range-to');
        if (from) params += '&from=' + encodeURIComponent(from);
        if (to) params += '&to=' + encodeURIComponent(to);
        subtitle = grid.getAttribute('data-range-label') + (from ? ' · ' + from + ' → ' + to : ' · 全部时间');
    }
    // 收入看板卡片：附带年份
    if (cardEl && cardEl.getAttribute('data-year')) {
        params += '&year=' + encodeURIComponent(cardEl.getAttribute('data-year'));
        subtitle = cardEl.getAttribute('data-year') + ' 年';
    }
    // 额外参数（图表点击时传入 year/month；P20e 时薪卡传入 from/to 供 income 口径）
    if (extraParams) {
        if (extraParams.year) { params += '&year=' + encodeURIComponent(extraParams.year); subtitle = extraParams.year + ' 年'; }
        if (extraParams.month) { params += '&month=' + encodeURIComponent(extraParams.month); subtitle += ' ' + extraParams.month + '月'; }
        if (extraParams.from) { params += '&from=' + encodeURIComponent(extraParams.from); }
        if (extraParams.to) { params += '&to=' + encodeURIComponent(extraParams.to); }
    }

    // Spec 80 卡 357 防御：普通打开小票（非并排入口）前清掉可能残留的并排态
    // （htmx boosted 导航不会重建 body，receipt-paired 可能跨页残留 → 小票变透明贴左上）
    if (document.body && document.body.classList.contains('receipt-paired')) {
        var _cm = document.getElementById('center-modal');
        var _cmOpen = _cm && !_cm.classList.contains('hidden');
        if (!_cmOpen) {
            document.body.classList.remove('receipt-paired');
            var _rb = document.getElementById('receipt-body');
            if (_rb) {
                var _rows = _rb.querySelectorAll('.receipt-row.is-active');
                for (var _i = 0; _i < _rows.length; _i++) _rows[_i].classList.remove('is-active');
            }
        }
    }
    document.getElementById('receipt-title').textContent = label || '明细';
    document.getElementById('receipt-subtitle').textContent = subtitle;
    var body = document.getElementById('receipt-body');
    body.innerHTML = '<div class="receipt-empty">加载中…</div>';
    document.getElementById('receipt-total').textContent = '';
    // P20-F16：清空旧条码
    document.getElementById('receipt-barcode').innerHTML = '';
    modal.classList.remove('hidden');

    fetch('/api/stats/detail?' + params)
        .then(function(r) { return r.json(); })
        .then(function(d) {
            if (!d.items || !d.items.length) {
                body.innerHTML = '<div class="receipt-empty">暂无订单</div>';
                _renderReceiptBarcode();
                return;
            }
            body.innerHTML = d.items.map(function(it) {
                return _receiptRowHtml(it, metric);
            }).join('');
            document.getElementById('receipt-total').innerHTML =
                '<span>共 ' + d.count + ' 单</span><span>合计 ¥' + Number(d.total).toLocaleString('zh-CN', { maximumFractionDigits: 0 }) + '</span>';
            // P20-F16：渲染底部条码（小票创建时间编码）
            _renderReceiptBarcode();
        })
        .catch(function() {
            body.innerHTML = '<div class="receipt-empty">加载失败</div>';
        });
}

// Spec 26 task-110：小票行渲染（分期笔标签 + 待收卡分期单三数行）
function _receiptRowHtml(it, metric) {
    var isInst = it.payment_mode === 'installment';
    var html = '<a class="receipt-row" data-order-id="' + it.id + '" href="/orders/' + it.id + '">'
        + '<span class="r-date">' + escHtml(it.date || '-') + '</span>'
        + '<span class="r-name" data-quickview-name="' + it.id + '">' + escHtml(it.project_name);
    if (isInst) html += ' <span class="r-tag">分期</span>';
    html += '</span>'
        + '<span class="r-amount">¥' + Number(it.amount).toLocaleString('zh-CN', { maximumFractionDigits: 0 }) + '</span>';
    // 待收金额小票：分期单按单列三数（应收净额 / 已到账 / 待收，两位小数）
    if (metric === 'expected' && isInst) {
        html += '<span class="r-sub">应收 ¥' + _receiptMoney(it.net_amount)
             + ' · 已到 ¥' + _receiptMoney(it.received_amount)
             + ' · 待收 ¥' + _receiptMoney(it.amount) + '</span>';
    }
    return html + '</a>';
}

// Spec 26 task-110：三数展示用两位小数（金额明细不四舍五入到整数）
function _receiptMoney(n) {
    return Number(n || 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

// P20-F16：底部条码渲染（CODE128 格式，当前时间戳编码）
function _renderReceiptBarcode() {
    var el = document.getElementById('receipt-barcode');
    if (!el || typeof JsBarcode === 'undefined') return;
    var now = new Date();
    var pad = function(n) { return n < 10 ? '0' + n : '' + n; };
    var code = 'R-' + now.getFullYear() + pad(now.getMonth()+1) + pad(now.getDate())
             + pad(now.getHours()) + pad(now.getMinutes()) + pad(now.getSeconds());
    try {
        var svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        el.innerHTML = '';
        el.appendChild(svg);
        JsBarcode(svg, code, {
            format: 'CODE128', width: 1.5, height: 40,
            displayValue: true, fontSize: 10,
            margin: 4, background: 'transparent',
            lineColor: '#222'
        });
    } catch(e) { /* JsBarcode 失败不影响小票显示 */ }
}

function closeReceipt() {
    var modal = document.getElementById('receipt-modal');
    if (modal) modal.classList.add('hidden');
    // 并排模式（小票左 + 速览右）：关小票时退出并排态；若右侧速览还开着，保持其为常规居中弹窗
    if (document.body && document.body.classList.contains('receipt-paired')) {
        document.body.classList.remove('receipt-paired');
    }
    var body = document.getElementById('receipt-body');
    if (body) {
        var rows = body.querySelectorAll('.receipt-row.is-active');
        for (var i = 0; i < rows.length; i++) rows[i].classList.remove('is-active');
    }
}

// Escape 关闭小票（并排模式下：速览开着时 Esc 先只关速览、保留小票；速览已关才关小票）
document.addEventListener('keydown', function(e) {
    if (e.key !== 'Escape') return;
    // 同一轮 Esc 里 core.js 已处理并排速览（它关速览时会移除 paired）→ 本轮不再关小票
    if (e.__receiptEscHandled) return;
    if (document.body && document.body.classList.contains('receipt-paired')) {
        var cm = document.getElementById('center-modal');
        if (cm && !cm.classList.contains('hidden')) return; // 兜底：速览还开着时不关小票
    }
    closeReceipt();
});


/* ═══════════════════════════════════════════════════════════
   统计模块自定义显隐（P16h）
   - 扫描 [data-module] 容器，应用持久化状态（显示 / 隐藏）
   - 偏好持久化到 localStorage，key = 'modules:' + pageKey
   - 操作入口统一在页面右上角「模块设置」面板（P20-F15）
   ═══════════════════════════════════════════════════════════ */

function loadModulePrefs(pageKey) {
    try { return JSON.parse(localStorage.getItem('modules:' + pageKey) || '{}'); }
    catch (e) { return {}; }
}

function saveModulePref(pageKey, id, state) {
    var prefs = loadModulePrefs(pageKey);
    if (state === 'show') delete prefs[id]; else prefs[id] = state;   // 显示=默认，不落库
    localStorage.setItem('modules:' + pageKey, JSON.stringify(prefs));
}

function applyModuleState(el, state) {
    el.classList.toggle('module-hidden', state === 'hide');
    syncGridModuleState(el, state);   // P21a：收入页网格下同步 widget 摘除/挂回
}

function getModuleState(prefs, id) {
    return prefs[id] === 'hide' ? 'hide' : 'show';   // 历史 'min' 值按显示处理
}

// P20-F15：原 injectModuleToolbar（向模块容器注入操作按钮）已移除，
// 显示/隐藏统一经右上角「模块设置」面板操作（applyModuleState 不变）。

function collectModules() {
    var out = [];
    document.querySelectorAll('[data-module]').forEach(function(el) {
        out.push({ id: el.getAttribute('data-module'), title: el.getAttribute('data-module-title') || el.getAttribute('data-module'), el: el });
    });
    return out;
}

function syncModuleSettingsPanel(pageKey) {
    var panel = document.getElementById('module-settings-panel');
    if (!panel) return;
    var prefs = loadModulePrefs(pageKey);
    panel.querySelectorAll('.module-setting-row').forEach(function(row) {
        var id = row.getAttribute('data-module-id');
        var state = getModuleState(prefs, id);
        var chk = row.querySelector('input[type="checkbox"]');
        if (chk) chk.checked = (state !== 'hide');
    });
}

function buildModuleSettingsPanel(pageKey, modules) {
    var panel = document.getElementById('module-settings-panel');
    if (!panel) return;
    var html = '<div class="module-settings-head">模块设置</div>';
    modules.forEach(function(m) {
        html += '<div class="module-setting-row" data-module-id="' + m.id + '">'
            + '<label class="module-setting-main"><input type="checkbox"> ' + m.title + '</label>'
            + '</div>';
    });
    html += '<div class="module-settings-foot"><button type="button" class="btn btn-sm btn-ghost" onclick="resetModules(\'' + pageKey + '\')">恢复默认</button></div>';
    panel.innerHTML = html;
    // 绑定事件
    modules.forEach(function(m) {
        var row = panel.querySelector('.module-setting-row[data-module-id="' + m.id + '"]');
        if (!row) return;
        var showChk = row.querySelector('.module-setting-main input');
        showChk.addEventListener('change', function() {
            var next = showChk.checked ? 'show' : 'hide';
            applyModuleState(m.el, next);
            saveModulePref(pageKey, m.id, next);
            if (window.lucide) lucide.createIcons();
        });
    });
    syncModuleSettingsPanel(pageKey);
}

function toggleModuleSettings() {
    var panel = document.getElementById('module-settings-panel');
    if (panel) panel.classList.toggle('open');
}

function resetModules(pageKey) {
    localStorage.removeItem('modules:' + pageKey);
    collectModules().forEach(function(m) { applyModuleState(m.el, 'show'); });
    syncModuleSettingsPanel(pageKey);
    if (window.lucide) lucide.createIcons();
}

// P20e：/income 旧「图表行」模块键一次性迁移为按块键（P16h 偏好继承）
function migrateIncomeModulePrefs(pageKey) {
    if (pageKey !== '/income') return;
    var prefs = loadModulePrefs(pageKey);
    var map = { 'charts-row1': ['monthly-stats', 'type-distribution'], 'charts-row2': ['projected', 'top-customers'] };
    var changed = false;
    Object.keys(map).forEach(function(oldKey) {
        if (!prefs[oldKey]) return;
        map[oldKey].forEach(function(newKey) { if (!prefs[newKey]) prefs[newKey] = prefs[oldKey]; });
        delete prefs[oldKey];
        changed = true;
    });
    if (changed) localStorage.setItem('modules:' + pageKey, JSON.stringify(prefs));
}

function initModuleCustomizer(pageKey) {
    migrateIncomeModulePrefs(pageKey);
    var modules = collectModules();
    if (!modules.length) return;   // 无统计模块的页面 no-op
    var prefs = loadModulePrefs(pageKey);
    modules.forEach(function(m) {
        applyModuleState(m.el, getModuleState(prefs, m.id));
    });
    buildModuleSettingsPanel(pageKey, modules);
    // 点击面板外关闭（卡 156：onceBind——boosted 导航每页初始化都会经过本函数，防重复挂载）
    onceBind(document, 'click', 'module-panel-outside', function(e) {
        var panel = document.getElementById('module-settings-panel');
        if (!panel || !panel.classList.contains('open')) return;
        if (panel.contains(e.target) || (e.target.closest && e.target.closest('#module-settings-btn'))) return;
        panel.classList.remove('open');
    });
    if (window.lucide) lucide.createIcons();
}


/* ═══════════════════════════════════════════════════════
   P21a 收入页自定义布局（gridstack）
   模板已用 gs-* 属性写好默认坐标；gridstack 未加载/初始化失败时
   `.dash-grid` 不带 layout-active，退化为服务端顺序块流（零感知降级）。
   服务端 data-layout 提供用户坐标（空串=默认）；仅 12 列（宽屏）下允许
   保存——窄屏 gridstack 折成 1/2 列，此时 save() 会返回折叠后坐标。
   ═══════════════════════════════════════════════════════ */

function incomeSafeJson(raw) {
    try { return JSON.parse(raw); } catch (e) { return null; }
}

function initIncomeLayout() {
    var wrap = document.getElementById('income-grid');
    if (!wrap) return;                              // 非收入页
    if (typeof GridStack === 'undefined') return;   // vendor 未加载 → 顺序块流

    var grid;
    try {
        grid = GridStack.init({
            column: 12, cellHeight: 20, margin: 8, float: false,
            staticGrid: true, animate: true,
            handle: '.card-header, .stats-grid',
            columnOpts: { breakpointForWindow: true, breakpoints: [{ w: 1024, c: 1 }, { w: 1200, c: 2 }] }
        }, wrap);
    } catch (e) {
        logFrontendError('P21a', 'gridstack 初始化失败：' + e.message, 'app.js', 0);
        return;
    }
    window.__incomeGrid = grid;
    wrap.classList.add('layout-active');

    var saved = incomeSafeJson(wrap.getAttribute('data-layout') || 'null');
    if (wrap.getAttribute('data-layout') && !Array.isArray(saved)) {
        logFrontendError('P21a', '布局 JSON 非法，回退默认布局', 'app.js', 0);
        saved = null;
    }
    if (Array.isArray(saved) && saved.length) applyIncomeLayout(grid, saved);

    var editBtn = document.getElementById('layout-edit-btn');
    var resetBtn = document.getElementById('layout-reset-btn');
    if (editBtn) editBtn.style.display = '';
    if (resetBtn && Array.isArray(saved) && saved.length) resetBtn.style.display = '';

    var timer = null;
    grid.on('change', function() {
        if (grid.opts.staticGrid) return;   // 只读态（含 P16h 显隐引发的 update）不落库
        clearTimeout(timer);
        timer = setTimeout(saveIncomeLayout, 800);
    });
    grid.on('resizestop', function(ev, item) {
        var cv = item && item.querySelector('canvas');
        var chart = cv && window.Chart && Chart.getChart(cv);
        if (chart) chart.resize();
    });
}

// 按 gs-id 套用服务端坐标；saved 里没有的块（新增块）自动追加到底部
function applyIncomeLayout(grid, saved) {
    var pos = {}, maxY = 0;
    saved.forEach(function(n) {
        if (!n || !n.id) return;
        pos[n.id] = n;
        maxY = Math.max(maxY, (n.y || 0) + (n.h || 1));
    });
    var plan = [];
    grid.getGridItems().forEach(function(item) {
        var id = item.getAttribute('gs-id');
        var p = pos[id];
        if (p) {
            plan.push([item, { x: p.x || 0, y: p.y || 0, w: p.w || 1, h: p.h || 1 }]);
        } else {
            var h = parseInt(item.getAttribute('gs-h'), 10) || 10;
            plan.push([item, { x: 0, y: maxY, w: parseInt(item.getAttribute('gs-w'), 10) || 12, h: h }]);
            maxY += h;
        }
    });
    grid.batchUpdate();
    plan.forEach(function(pair) { grid.update(pair[0], pair[1]); });
    grid.commit();
}

function toggleIncomeLayoutEdit() {
    var grid = window.__incomeGrid;
    if (!grid) return;
    var editing = !grid.opts.staticGrid;
    if (!editing && grid.getColumn() !== 12) {
        showToast('窗口太窄（已折成单列），拉宽后再自定义布局', 'warning');
        return;
    }
    grid.setStatic(editing);   // 正在编辑 → 设为静态（退出）
    var wrap = document.getElementById('income-grid');
    if (wrap) wrap.classList.toggle('layout-editing', !editing);
    var btn = document.getElementById('layout-edit-btn');
    if (btn) {
        btn.textContent = editing ? '布局' : '完成';
        btn.classList.toggle('btn-primary', !editing);
        btn.classList.toggle('btn-secondary', editing);
    }
    if (!editing) showToast('拖标题栏换位 · 拖右下角缩放', 'info');
}

// 收集全部块坐标：隐藏块用摘除前坐标
function collectIncomeLayout() {
    var wrap = document.getElementById('income-grid');
    if (!wrap) return [];
    var out = [];
    wrap.querySelectorAll('.grid-stack-item').forEach(function(item) {
        var id = item.getAttribute('gs-id');
        if (!id) return;
        var src = item.dataset.gsHidePos ? incomeSafeJson(item.dataset.gsHidePos) : item.gridstackNode;
        if (!src) return;
        out.push({ id: id, x: src.x || 0, y: src.y || 0, w: src.w || 1, h: src.h || 1 });
    });
    return out;
}

function saveIncomeLayout() {
    var grid = window.__incomeGrid;
    if (!grid || grid.getColumn() !== 12) return;   // 折叠列下的坐标不写库
    var nodes = collectIncomeLayout();
    if (!nodes.length) return;
    var fd = new FormData();
    fd.append('layout', JSON.stringify(nodes));
    fetch('/settings/income-layout', { method: 'POST', body: fd }).then(function(res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        var rb = document.getElementById('layout-reset-btn');
        if (rb) rb.style.display = '';
    }).catch(function(err) {
        showToast('布局保存失败：' + err.message, 'error');
    });
}

function resetIncomeLayout() {
    var fd = new FormData();
    fd.append('layout', '');
    fetch('/settings/income-layout', { method: 'POST', body: fd }).then(function(res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        window.location.reload();   // 重新渲染 → 模板 gs-* 默认坐标生效
    }).catch(function(err) {
        showToast('布局重置失败：' + err.message, 'error');
    });
}

// P16h 显隐在网格下的等价操作（applyModuleState 调用；非收入页 no-op）
function syncGridModuleState(el, state) {
    var grid = window.__incomeGrid;
    if (!grid || !el.closest) return;
    var item = el.closest('.grid-stack-item');
    if (!item) return;

    if (state === 'hide') {
        var n = item.gridstackNode;
        if (n) {
            item.dataset.gsHidePos = JSON.stringify({ x: n.x, y: n.y, w: n.w, h: n.h });
            grid.removeWidget(item, false);   // 保留 DOM，只摘出网格（腾出空间）
        }
        item.style.display = 'none';
        return;
    }

    if (item.style.display === 'none') item.style.display = '';
    if (!item.gridstackNode) {
        grid.makeWidget(item);
        var p = item.dataset.gsHidePos ? incomeSafeJson(item.dataset.gsHidePos) : null;
        if (p) grid.update(item, p);
        delete item.dataset.gsHidePos;
    }
}



/* ═══════════════════════════════════════════════════════
   #41 自动检测更新
   浏览器直连 GitHub Releases API（官方支持 CORS），不经 Flask 转发——
   打包后用户机器未必有代理，服务端请求易失败；前端失败则静默降级。
   自动检测每次启动一次（sessionStorage 记会话标记，页面切换不重复请求），
   同一新版本只 Toast 一次；设置页「检查更新」按钮走 checkForUpdate(true) 强制检测并展示结果。
   ═══════════════════════════════════════════════════════ */

// 语义化版本比较：容忍 v 前缀，逐段比数字；a > b 返 1，相等 0，小于 -1
 function compareVersions(a, b) {
    var pa = String(a || '').replace(/^v/i, '').split('.');
    var pb = String(b || '').replace(/^v/i, '').split('.');
    for (var i = 0; i < Math.max(pa.length, pb.length); i++) {
        var na = parseInt(pa[i] || '0', 10) || 0;
        var nb = parseInt(pb[i] || '0', 10) || 0;
        if (na > nb) return 1;
        if (na < nb) return -1;
    }
    return 0;
}

// ── 保留统计范围的 /api/stats 刷新 ──
function refreshStatsPreservingRange() {
    var params = '';
    try {
        var saved = localStorage.getItem('stats-range');
        if (saved) {
            var range = JSON.parse(saved);
            if (range.preset) params = 'preset=' + encodeURIComponent(range.preset);
            if (range.preset && range.preset !== 'all' && range.preset !== 'month') {
                // 需要重新应用预设
                var now = new Date();
                var from = null, to = null;
                switch (range.preset) {
                    case 'quarter':
                        var q = Math.floor(now.getMonth() / 3);
                        from = new Date(now.getFullYear(), q * 3, 1);
                        to = new Date();
                        break;
                    case 'year':
                        from = new Date(now.getFullYear(), 0, 1);
                        to = new Date();
                        break;
                }
                if (from) params += '&from=' + encodeURIComponent(fmtDateSt(from));
                if (to) params += '&to=' + encodeURIComponent(fmtDateSt(to));
            }
        }
    } catch(e) {}
    var url = '/api/stats' + (params ? '?' + params : '');
    // Spec 18 / 任务卡 78：无统计卡片的页面（如 /templates）跳过，避免 htmx:targetError 噪音
    if (document.getElementById('stats-cards')) {
        htmx.ajax('GET', url, { target: '#stats-cards' });
    }
}

function fmtDateSt(d) {
    return d.getFullYear() + '-' + String(d.getMonth()+1).padStart(2,'0') + '-' + String(d.getDate()).padStart(2,'0');
}

/* ═══════════════════════════════════════════════════════════
   P20a：图表主题 helper（Chart.js 统一样式）
   收入页 4 图共用，后续时薪新图（P20e）复用同一地基。
   ═══════════════════════════════════════════════════════════ */

// 金额缩写：>=1w 显示 w、>=1k 显示 k（y 轴 ticks 与数据标签共用）
function chartMoneyShort(v) {
    return (v >= 10000) ? (v / 10000).toFixed(1) + 'w' : (v >= 1000 ? (v / 1000).toFixed(1) + 'k' : v);
}

// 读取当前主题 CSS 变量，输出图表统一样式件
// 注：ticksColor/gridColor 供新图接线用；旧 4 图保持 Chart.js 默认坐标轴色（零视觉回归）
function chartTheme() {
    var cs = getComputedStyle(document.documentElement);
    function cssVar(name, fallback) {
        var v = cs.getPropertyValue(name);
        return v ? v.trim() : fallback;
    }
    return {
        text: cssVar('--color-text', '#0b0b0b'),
        textSecondary: cssVar('--color-text-secondary', '#52514e'),
        border: cssVar('--color-border', '#e1e0d9'),
        surface: cssVar('--color-surface', '#fcfcfb'),
        ticksColor: cssVar('--color-text-secondary', '#52514e'),
        gridColor: cssVar('--color-border', '#e1e0d9'),
        // 金额 tooltip（¥ + 千分位）
        moneyTooltip: { callbacks: { label: function(ctx) { return '¥' + ctx.raw.toLocaleString(); } } },
        // 金额 y 轴 ticks（k/w 缩写）
        moneyTicks: { callback: chartMoneyShort },
    };
}

// datalabels 插件工厂：数据点上方金额标签（k/w 缩写、跳过 0 值）
// 颜色在每次绘制时读主题变量（原硬编码 #0b0b0b，暗色主题下不可见 → 跟随 --color-text）
function makeDatalabels() {
    return {
        id: 'datalabels',
        afterDraw: function(chart) {
            var ctx = chart.ctx;
            var color = chartTheme().text;
            chart.data.datasets.forEach(function(ds, i) {
                var meta = chart.getDatasetMeta(i);
                meta.data.forEach(function(pt, j) {
                    var v = ds.data[j];
                    if (v === 0) return;
                    ctx.fillStyle = color;
                    ctx.font = '10px -apple-system, sans-serif';
                    ctx.textAlign = 'center';
                    ctx.fillText(chartMoneyShort(v), pt.x, pt.y - 10);
                });
            });
        }
    };
}

// 系列取色：优先配置色映射（日历品类着色 cal_* 同源），未配色按 8 色循环 + 透明度变体回退
// （自 income.html 迁移；#42 品类可能超过 8 个，第二轮起叠透明度避免颜色重复难辨）
var CHART_FALLBACK_COLORS = ['#2a78d6', '#1baf7a', '#eda100', '#008300', '#4a3aa7', '#e34948', '#e87ba4', '#eb6834'];
function chartFallbackColor(i) {
    var alphas = ['', 'b3', '66'];
    var base = CHART_FALLBACK_COLORS[i % CHART_FALLBACK_COLORS.length];
    var round = Math.floor(i / CHART_FALLBACK_COLORS.length);
    return base + alphas[round % alphas.length];
}
// 批量取色：未配色项 miss 计数器只对回退递增（与原 typeChartColors 一致）
function seriesColors(labels, colorMap) {
    var miss = 0;
    var map = colorMap || {};
    return labels.map(function(label) {
        return map[label] || chartFallbackColor(miss++);
    });
}

// ═══════════════════════════════════════════════════════════════
// Spec 54（卡 243）：templates/index.html 内联脚本迁移段
// 三个自含 IIFE 原样包为命名函数，由 indexPageInit() 编排；模板经
// window.__pageInit 转调（app.js runPageInit 统一入口，消费式调用）。
// 原块1 尾行 window.__pageInit = initStatsRange 删除（改由模板薄初始化转调）；
// window.* 导出赋值时机由「脚本解析时」变为「页面初始化时」——调用方均为
// 用户交互后触发（core.js closeCenterModal 事件桥 / orders.js refreshCurrentView）。
// ═══════════════════════════════════════════════════════════════════

// ── 统计时间范围筛选（折叠式）：预设/自定义区间/标签/localStorage 持久化 ──
/* ═══════════════════════════════════════════════════════════
   统计时间范围筛选（折叠式）
   ═══════════════════════════════════════════════════════════ */
function indexStatsRangeInit() {
    var currentPreset = 'month';  // 默认本月
    var isExpanded = false;

    function initStatsRange() {
        // 从 localStorage 恢复
        try {
            var saved = localStorage.getItem('stats-range');
            if (saved) {
                var parsed = JSON.parse(saved);
                if (parsed.preset) currentPreset = parsed.preset;
            }
        } catch(e) {}
        // 自定义范围的起止未持久化，恢复时回落到本月，避免加载出空区间
        if (currentPreset === 'custom') currentPreset = 'month';
        applyPreset(currentPreset);
        bindPresetButtons();
        bindCustomDates();
    }

    // ── 展开/折叠 ──
    window.toggleStatsFilter = function() {
        isExpanded = !isExpanded;
        var panel = document.getElementById('stats-filter-panel');
        var btn = document.getElementById('stats-filter-btn');
        if (isExpanded) {
            panel.style.display = '';
            if (btn) btn.classList.add('active');
        } else {
            panel.style.display = 'none';
            if (btn) btn.classList.remove('active');
        }
    };

    // 自动折叠（选择完后调用）
    function collapseStatsFilter() {
        if (!isExpanded) return;
        isExpanded = false;
        var panel = document.getElementById('stats-filter-panel');
        var btn = document.getElementById('stats-filter-btn');
        panel.style.display = 'none';
        if (btn) btn.classList.remove('active');
    }

    function bindPresetButtons() {
        document.querySelectorAll('#stats-presets .stats-preset').forEach(function(btn) {
            btn.addEventListener('click', function() {
                currentPreset = this.dataset.preset;
                if (currentPreset === 'custom') {
                    // 自定义：仅展开日期起止输入，待用户点「应用」后再刷新（此时不折叠面板）
                    updatePresetUI();
                    return;
                }
                applyPreset(currentPreset);
                savePreference();
                collapseStatsFilter();  // 选完自动折叠
            });
        });
    }

    function bindCustomDates() {
        var fromEl = document.getElementById('stats-date-from');
        var toEl = document.getElementById('stats-date-to');
        if (!fromEl || !toEl) return;
        fromEl.addEventListener('change', function() {
            if (this.value || toEl.value) {
                currentPreset = 'custom';
                updatePresetUI();
            }
        });
        toEl.addEventListener('change', function() {
            if (this.value || fromEl.value) {
                currentPreset = 'custom';
                updatePresetUI();
            }
        });
    }

    function applyPreset(preset) {
        updatePresetUI();
        var range = getDateRange(preset);
        refreshStats(range.from, range.to);
        updateRangeLabel(preset, range);
    }

    window.applyCustomStatsRange = function() {
        var from = document.getElementById('stats-date-from').value;
        var to = document.getElementById('stats-date-to').value;
        // 校验：起止必须都填，且开始 ≤ 结束
        if (!from || !to) { alert('请选择开始和结束日期'); return; }
        if (from > to) { alert('开始日期不能晚于结束日期'); return; }
        currentPreset = 'custom';
        updatePresetUI();
        refreshStats(from, to);
        updateRangeLabel('custom', {from: from, to: to});
        savePreference();
        collapseStatsFilter();  // 应用后自动折叠
    };

    function getDateRange(preset) {
        var now = new Date();
        var from = null, to = null;
        switch (preset) {
            case 'month':
                from = new Date(now.getFullYear(), now.getMonth(), 1);
                to = new Date(now.getFullYear(), now.getMonth() + 1, 0);  // 月末
                break;
            case 'quarter':
                var q = Math.floor(now.getMonth() / 3);
                from = new Date(now.getFullYear(), q * 3, 1);
                to = new Date(now.getFullYear(), q * 3 + 3, 0);  // 季末
                break;
            case 'year':
                from = new Date(now.getFullYear(), 0, 1);
                to = new Date(now.getFullYear(), 11, 31);  // 年末
                break;
            case 'all':
                from = null; to = null;
                break;
            case 'custom':
                from = document.getElementById('stats-date-from').value || null;
                to = document.getElementById('stats-date-to').value || null;
                break;
        }
        return {
            from: from ? fmtDate(from) : null,
            to: to ? fmtDate(to) : null
        };
    }

    function fmtDate(d) {
        if (typeof d === 'string') return d;
        return d.getFullYear() + '-' +
            String(d.getMonth() + 1).padStart(2, '0') + '-' +
            String(d.getDate()).padStart(2, '0');
    }

    function updatePresetUI() {
        // 「自定义」tab 常驻可见，仅切换高亮；日期起止输入随自定义激活显隐
        document.querySelectorAll('.stats-preset').forEach(function(b) {
            b.classList.toggle('active', b.dataset.preset === currentPreset);
        });
        var customDiv = document.getElementById('stats-custom-range');
        if (customDiv) {
            customDiv.style.display = currentPreset === 'custom' ? 'flex' : 'none';
        }
    }

    function refreshStats(from, to) {
        var params = 'preset=' + encodeURIComponent(currentPreset);
        if (from) params += '&from=' + encodeURIComponent(from);
        if (to) params += '&to=' + encodeURIComponent(to);
        var url = '/api/stats?' + params;
        htmx.ajax('GET', url, { target: '#stats-cards' });
    }

    function updateRangeLabel(preset, range) {
        var compactLabel = document.getElementById('stats-range-label-compact');
        if (compactLabel) {
            switch (preset) {
                case 'month':
                    compactLabel.textContent = '本月';
                    break;
                case 'quarter':
                    compactLabel.textContent = '本季度';
                    break;
                case 'year':
                    compactLabel.textContent = '本年';
                    break;
                case 'all':
                    compactLabel.textContent = '全部';
                    break;
                case 'custom':
                    compactLabel.textContent = (range.from || '…') + ' → ' + (range.to || '…');
                    break;
            }
        }
    }

    function savePreference() {
        try {
            localStorage.setItem('stats-range', JSON.stringify({ preset: currentPreset }));
        } catch(e) {}
    }

    // 初始化（卡 156：由 app.js runPageInit 统一触发，整页/boosted/historyRestore 三路径共用）
    // 卡 243 迁移曾漏掉本调用，导致预设按钮未绑定点击事件（切换统计范围无反应）
    initStatsRange();
}

// ── 甘特图：数据过滤/视图切换/今日标记/横向滚动同步/resize onceBind ──
function indexGanttInit() {
    var el = document.getElementById('gantt-data');
    if (!el) return;
    var ganttFullData = JSON.parse(el.textContent || '[]');
    if (!ganttFullData.length) {
        document.getElementById('gantt-chart').innerHTML = '<div class="empty-state"><div class="empty-state-text">暂无排期数据</div></div>';
        return;
    }

    var w = window.innerWidth;
    var defaultView = w < 768 ? 'Week' : 'Month';
    // 默认「仅进行中」：只显示 custom_class 不含 stage-completed / stage-cancelled 的订单，
    // 避免全量（含已归档完成/退单/未开始）在时间轴上按开始日排序堆叠、可视区被早期归档条挤空。
    // 用户可点「显示全部」切回全量。
    var filterActive = true;
    var currentView = defaultView;

    // 筛选：进行中 = custom_class 不含 "stage-completed" 且不含 "stage-cancelled"
    function filterGanttData(data) {
        if (!filterActive) return data;
        return data.filter(function(d) {
            var cls = d.custom_class || '';
            return cls.indexOf('stage-completed') === -1 && cls.indexOf('stage-cancelled') === -1;
        });
    }

    function buildGantt(viewMode) {
        currentView = viewMode;
        var filtered = filterGanttData(ganttFullData);
        document.getElementById('gantt-chart').innerHTML = '';
        document.getElementById('gantt-count').textContent = '共 ' + filtered.length + ' 条排期';
        if (!filtered.length) {
            document.getElementById('gantt-chart').innerHTML = '<div class="empty-state"><div class="empty-state-text">暂无匹配排期</div></div>';
            buildGanttStickyHead();  // 无数据时清空吸顶覆盖层
            return;
        }
        // 紧凑模式：bar_height 更小；P13b B1：custom_popup_html 含「查看订单」链接
        window._gantt = new Gantt("#gantt-chart", filtered, {
            view_mode: viewMode, date_format: 'YYYY-MM-DD',
            bar_height: 22, bar_corner_radius: 4, padding: 12,
            language: 'zh',
            custom_popup_html: function(task) {
                // 2026-12-24：气泡只留三个动作（速览 / 编辑订单 / 查看订单），其余显示内容删除
                return '<div class="gantt-popup">'
                    + '<div class="gp-actions">'
                    +   '<a class="gp-link" href="#" onclick="event.preventDefault();openQuickView(\'' + encodeURIComponent(task.id) + '\');return false;">速览</a>'
                    +   '<a class="gp-link" href="#" onclick="event.preventDefault();openOrderModal(\'' + encodeURIComponent(task.id) + '\');return false;">编辑订单</a>'
                    +   '<a class="gp-link is-primary" href="/orders/' + encodeURIComponent(task.id) + '">查看订单 →</a>'
                    + '</div>'
                    + '</div>';
            },
            on_click: function(task) {
                // Spec 74 卡 347：本版 frappe-gantt 只在 dblclick 时触发 on_click（单击=弹小窗）
                // 双击甘特条 → 速览（先看再决定编辑/完整页）；编辑走小窗里的「编辑订单」链接
                openQuickView(task.id);
            },
            on_date_change: function(task, start, end) {
                dirtyFetch('/orders/' + task.id + '/reschedule', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({start: start, end: end})
                }).then(function() { showToast('排期已更新', 'success'); });
            }
        });
        setupGanttHScroll();
        injectTodayMarker();
        buildGanttStickyHead();
        requestAnimationFrame(scrollGanttToToday);
    }

    /* 2026-12-24：甘特月份表头吸顶 —— 覆盖层克隆原 SVG 的 grid-header 矩形、date 层月/年文字、
       今日圆标与竖线顶部；绝对定位在 card-body 顶部（既不随 wrap 竖滚动移动，也不被内部滚动裁切）。
       横向滚动时用 translateX 同步覆盖层内容（外置条/拖拽皆走 wrap 或 .gantt-container 的 scrollLeft）。 */
    function buildGanttStickyHead() {
        var wrap = document.getElementById('gantt-scroll-wrap');
        var head = document.getElementById('gantt-sticky-head');
        var chart = document.getElementById('gantt-chart');
        if (!wrap || !head || !chart) return;
        var svg = chart.querySelector('svg');
        if (!svg) { head.innerHTML = ''; head.style.display = 'none'; return; }
        var g = window._gantt;
        var headH = ((g && g.options && g.options.header_height) || 50) + 10;
        var svgW = parseFloat(svg.getAttribute('width')) ||
                   Math.ceil(svg.getBoundingClientRect().width) || 0;
        if (!svgW) return;
        var NS = 'http://www.w3.org/2000/svg';
        var nsvg = document.createElementNS(NS, 'svg');
        // class 带 gantt：frappe 的 .gantt .grid-header / .upper-text / .lower-text 规则才命中
        nsvg.setAttribute('class', 'gantt gantt-sticky-svg');
        nsvg.setAttribute('width', svgW);
        nsvg.setAttribute('height', headH);
        nsvg.setAttribute('aria-hidden', 'true');
        var rect = svg.querySelector('g.grid > rect.grid-header');
        if (rect) nsvg.appendChild(rect.cloneNode(true));
        // 月份/年份文字（date 层）
        svg.querySelectorAll('g.date > text').forEach(function(t) {
            nsvg.appendChild(t.cloneNode(true));
        });
        // 今日标记：只保留 headline 段（竖线截到表头底部，圆标保留）
        var today = svg.querySelector('.gantt-today-group');
        if (today) {
            var tg = today.cloneNode(true);
            var line = tg.querySelector('.gantt-today-line');
            if (line) { line.setAttribute('y1', '24'); line.setAttribute('y2', headH); }
            nsvg.appendChild(tg);
        }
        head.innerHTML = '';
        head.appendChild(nsvg);
        head.style.display = '';
        head.style.height = headH + 'px';
        head.style.overflow = 'hidden';
        syncStickyHeadX();
    }

    function syncStickyHeadX() {
        var wrap = document.getElementById('gantt-scroll-wrap');
        var head = document.getElementById('gantt-sticky-head');
        if (!wrap || !head) return;
        var scroller = wrap.querySelector('.gantt-container') || wrap;
        var sl = Math.max(wrap.scrollLeft || 0, scroller.scrollLeft || 0);
        var nsvg = head.querySelector('.gantt-sticky-svg');
        if (nsvg) nsvg.style.transform = sl ? 'translateX(' + (-sl) + 'px)' : '';
    }

    // 横向滚动同步：wrap（直接拖动）与 .gantt-container（外置滚动条）都监听。
    // ⚠ scroll 事件不冒泡 → 必须用 capture 才能在 document 级收到（onceBind 不支持 capture，此处手写防重）。
    if (!window.__ganttStickyHeadScrollBound) {
        window.__ganttStickyHeadScrollBound = true;
        document.addEventListener('scroll', function(e) {
            var t = e.target;
            if (!t || !t.id && !(t.classList && t.classList.contains('gantt-container'))) return;
            if (t.id === 'gantt-scroll-wrap' || (t.classList && t.classList.contains('gantt-container'))) {
                syncStickyHeadX();
            }
        }, true);
    }

    // 供外部（编辑/新建保存后）刷新甘特：重新拉取数据并按当前视图 + 筛选重建
    window.refreshGanttData = function() {
        return fetch('/api/orders/gantt-data')
            .then(function(r) { return r.json(); })
            .then(function(data) {
                ganttFullData = Array.isArray(data) ? data : [];
                buildGantt(currentView);
            })
            .catch(function() {});
    };

    /* P13b B2：外置横向滚动条 — 与甘特内容 scrollLeft 双向同步 */
    var ganttScroller = null;

    function bindGanttHScrollOnce() {
        var hscroll = document.getElementById('gantt-hscroll');
        if (!hscroll || hscroll._bound) return;
        hscroll._bound = true;
        var syncing = false;
        hscroll.addEventListener('scroll', function() {
            if (syncing || !ganttScroller) return;
            syncing = true;
            ganttScroller.scrollLeft = hscroll.scrollLeft;
            syncing = false;
        });
        window._bindGanttContentScroll = function(scroller) {
            scroller.addEventListener('scroll', function() {
                if (syncing) return;
                syncing = true;
                hscroll.scrollLeft = scroller.scrollLeft;
                syncing = false;
            });
        };
    }

    function setupGanttHScroll() {
        var wrap = document.getElementById('gantt-scroll-wrap');
        var inner = document.getElementById('gantt-hscroll-inner');
        if (!wrap || !inner) return;
        bindGanttHScrollOnce();
        ganttScroller = wrap.querySelector('.gantt-container') || wrap;
        inner.style.width = ganttScroller.scrollWidth + 'px';
        if (window._bindGanttContentScroll) window._bindGanttContentScroll(ganttScroller);
    }

    // onceBind：boosted 导航重执行本脚本时防重复挂载；scroller 动态解析，跨导航有效
    onceBind(window, 'resize', 'gantt-hscroll-resize', function() {
        var inner = document.getElementById('gantt-hscroll-inner');
        var wrap = document.getElementById('gantt-scroll-wrap');
        var scroller = wrap ? (wrap.querySelector('.gantt-container') || wrap) : null;
        if (inner && scroller) inner.style.width = scroller.scrollWidth + 'px';
    });

    // 筛选切换
    window.toggleGanttFilter = function() {
        filterActive = !filterActive;
        var btn = document.getElementById('gantt-filter-btn');
        // 按钮文本显示「点击后的操作」：filterActive 时显示「显示全部」（点击可查看全部），反之显示「仅进行中」
        btn.textContent = filterActive ? '显示全部' : '仅进行中';
        buildGantt(currentView);
    };

    // 初始同步筛选按钮文案（文案表示「点击后的操作」）
    var _filterBtn = document.getElementById('gantt-filter-btn');
    if (_filterBtn) _filterBtn.textContent = filterActive ? '显示全部' : '仅进行中';

    buildGantt(defaultView);

    document.querySelectorAll('#gantt-toolbar button[data-view]').forEach(function(btn) {
        btn.addEventListener('click', function() {
            document.querySelectorAll('#gantt-toolbar button[data-view]').forEach(function(b) { b.classList.remove('active'); });
            this.classList.add('active');
            buildGantt(this.dataset.view);
        });
    });

    /* 今日的精确像素 x：直接用 frappe 实例的 gantt_start / column_width / step 推算（单位 = hour）
     * 这与 frappe 绘制 bar 的公式一致，日/周/月视图均精确（尤其周视图：不再取整周 band 中心） */
    function computeTodayX() {
        var g = window._gantt;
        if (g && g.gantt_start && g.options && g.options.column_width && g.options.step) {
            var hours = (Date.now() - new Date(g.gantt_start).getTime()) / 3600000;
            return (hours / g.options.step) * g.options.column_width;
        }
        // 降级：取今日高亮 band 中心
        if (ganttScroller) {
            var hl = ganttScroller.querySelector('.today-highlight');
            if (hl) {
                var x = parseFloat(hl.getAttribute('x')) || 0;
                var wid = parseFloat(hl.getAttribute('width')) || 0;
                return x + wid / 2;
            }
        }
        return null;
    }

    /* 向 SVG 注入醒目的今日标记：贯穿网格的竖线 + 顶部圆标（含日期数字），颜色随主题 */
    function injectTodayMarker() {
        var chart = document.getElementById('gantt-chart');
        var svg = chart && chart.querySelector('svg');
        if (!svg) return;
        var prev = svg.querySelector('.gantt-today-group');
        if (prev && prev.parentNode) prev.parentNode.removeChild(prev);
        var x = computeTodayX();
        if (x == null) return;
        var svgW = parseFloat(svg.getAttribute('width')) || svg.getBoundingClientRect().width || 0;
        var svgH = parseFloat(svg.getAttribute('height')) || svg.getBoundingClientRect().height || 0;
        // 今日不在图表日期范围内则不绘制
        if (x < 0 || (svgW && x > svgW)) return;
        var NS = 'http://www.w3.org/2000/svg';
        var g = document.createElementNS(NS, 'g');
        g.setAttribute('class', 'gantt-today-group');
        var line = document.createElementNS(NS, 'line');
        line.setAttribute('class', 'gantt-today-line');
        line.setAttribute('x1', x); line.setAttribute('x2', x);
        line.setAttribute('y1', 24); line.setAttribute('y2', svgH);
        g.appendChild(line);
        var pillW = 34, pillH = 20, pillY = 3;
        var rect = document.createElementNS(NS, 'rect');
        rect.setAttribute('class', 'gantt-today-pill');
        rect.setAttribute('x', x - pillW / 2); rect.setAttribute('y', pillY);
        rect.setAttribute('width', pillW); rect.setAttribute('height', pillH);
        rect.setAttribute('rx', 9); rect.setAttribute('ry', 9);
        g.appendChild(rect);
        var label = document.createElementNS(NS, 'text');
        label.setAttribute('class', 'gantt-today-pill-label');
        label.setAttribute('x', x); label.setAttribute('y', pillY + pillH / 2 + 1);
        label.textContent = new Date().getDate();
        g.appendChild(label);
        svg.appendChild(g);
    }

    /* 定位到今天 — 横向滚动使今日居中（基于精确像素 x，日/周/月均准确） */
    function scrollGanttToToday() {
        if (!ganttScroller) return;
        var vw = ganttScroller.clientWidth || 0;
        var x = computeTodayX();
        if (x == null) {
            ganttScroller.scrollLeft = Math.max(0, (ganttScroller.scrollWidth - vw) / 2);
        } else {
            ganttScroller.scrollLeft = Math.max(0, x - vw / 2);
        }
        var hscroll = document.getElementById('gantt-hscroll');
        if (hscroll) hscroll.scrollLeft = ganttScroller.scrollLeft;
    }
    var todayBtn = document.getElementById('gantt-today-btn');
    if (todayBtn) todayBtn.addEventListener('click', scrollGanttToToday);
}

// ── 主页数据同步：弹窗编辑保存后刷新本周排单/逾期表格 + 甘特（暴露给 core/orders 调用） ──
/* 主页数据同步：在弹窗编辑保存后，无需整页刷新即可刷新
   本周排单 / 逾期订单表格与甘特图（修复“保存后信息不实时更新”）。
   由 app.js 的 refreshCurrentView()（编辑弹窗关闭时）与 closeCenterModal()（模态框关闭时）调用。 */
function indexDashboardSyncInit() {
    // 重拉主页两个表格（本周排单 / 逾期订单）：拉 / 提取 .table-panels 替换
    window.refreshDashboardTables = function() {
        var cur = document.querySelector('.table-panels');
        if (!cur) return Promise.resolve();
        return fetch(window.location.pathname + window.location.search, { headers: { 'X-Requested-With': 'fetch' } })
            .then(function(r) { return r.text(); })
            .then(function(html) {
                var doc = new DOMParser().parseFromString(html, 'text/html');
                var fresh = doc.querySelector('.table-panels');
                if (fresh) {
                    cur.innerHTML = fresh.innerHTML;
                    if (window.lucide && lucide.createIcons) lucide.createIcons();
                }
            })
            .catch(function() {});
    };

    // 一键刷新主页数据（甘特图 + 表格）
    window.refreshDashboardData = function() {
        if (typeof window.refreshGanttData === 'function') window.refreshGanttData();
        if (typeof window.refreshDashboardTables === 'function') window.refreshDashboardTables();
    };
}

// 首页页面初始化（模板 __pageInit 转调入口；三块按原内联解析顺序）
function indexPageInit() {
    indexStatsRangeInit();
    indexGanttInit();
    indexDashboardSyncInit();
}

// ═══════════════════════════════════════════════════════════════
// Spec 54（卡 243）：templates/income.html 内联脚本迁移段
// updateParam 为顶层全局函数（模板 onclick 运行时解析，原样保留）；
// 图表 IIFE 包为 incomePageInit()，Jinja 数据经 __pageConfig 读取
// （模板侧保留 map 表达式做数据整形）。原 hourly_summary Jinja 门控
// 改为 if (cfg.hourly_summary)——路由 hourly_enabled 一并门控 hourly 组
// 与 monthly_work_hours，JS 守卫语义等价。
// ═══════════════════════════════════════════════════════════════════

// 更新单个 URL 参数
function updateParam(key, value) {
    var url = new URL(window.location.href);
    url.searchParams.set(key, value);
    window.location.href = url.toString();
}

function incomePageInit() {
    var cfg = window.__pageConfig || {};
    // 卡 156：boosted 重进本页时旧 canvas 已随旧 DOM 移除，但 Chart.js 实例仍挂 registry。
    // getChart 按 canvas 元素身份匹配（新 canvas 匹配不到旧实例），故直接遍历 registry 销毁——
    // 本页为唯一 Chart 使用页，旧实例全部属于已移除 DOM，销毁无风险
    if (typeof Chart !== 'undefined' && Chart.instances) {
        Object.keys(Chart.instances).forEach(function(k) {
            try { Chart.instances[k].destroy(); } catch (e) {}
        });
    }

    var selectedYear = cfg.selected_year;
    // P20a：主题样式件（金额 tooltip/ticks/数据标签统一自 app.js chartTheme）
    var theme = chartTheme();

    // 图表点击处理：获取月份并打开小票
    function chartPointClick(metric, label) {
        return function(evt, elements) {
            if (!elements || !elements.length) return;
            var idx = elements[0].index;
            var month = idx + 1; // 索引从0开始，月份从1开始
            openReceipt(metric, label, null, {year: selectedYear, month: month});
        };
    }

    // 月度收入统计（主色暂保留硬编码传入，见任务卡 63：保证首版零视觉回归）
    new Chart(document.getElementById('monthly-stats-chart').getContext('2d'), {
        type: 'line',
        data: {
            labels: cfg.monthly_stats_labels,
            datasets: [{
                label: '应收净额',
                data: cfg.monthly_stats_income,
                borderColor: '#2a78d6', backgroundColor: 'rgba(42,120,214,0.08)',
                fill: true, tension: 0.3, pointRadius: 4, pointHoverRadius: 7, pointBackgroundColor: '#2a78d6',
            }]
        },
        options: {
            responsive: true, maintainAspectRatio: false,
            layout: { padding: { top: 16 } },
            onClick: chartPointClick('monthly_income', '应收净额明细'),
            plugins: {
                legend: { display: false },
                tooltip: theme.moneyTooltip
            },
            scales: { y: { beginAtZero: true, ticks: theme.moneyTicks } }
        },
        plugins: [makeDatalabels()]
    });

    // 预计收入
    new Chart(document.getElementById('projected-chart').getContext('2d'), {
        type: 'line',
        data: {
            labels: cfg.monthly_projected_labels,
            datasets: [{
                label: '预计',
                data: cfg.monthly_projected_projected,
                borderColor: '#eda100', backgroundColor: 'rgba(237,161,0,0.08)',
                fill: true, tension: 0.3, pointRadius: 4, pointHoverRadius: 7, pointBackgroundColor: '#eda100',
                borderDash: [6, 3],
            }]
        },
        options: {
            responsive: true, maintainAspectRatio: false,
            layout: { padding: { top: 16 } },
            onClick: chartPointClick('monthly_projected', '预计收入明细'),
            plugins: {
                legend: { display: false },
                tooltip: theme.moneyTooltip
            },
            scales: { y: { beginAtZero: true, ticks: theme.moneyTicks } }
        },
        plugins: [makeDatalabels()]
    });

    // 年累进
    new Chart(document.getElementById('cumulative-chart').getContext('2d'), {
        type: 'line',
        data: {
            labels: cfg.cumulative_labels,
            datasets: [{
                label: '累计',
                data: cfg.cumulative_data,
                borderColor: '#008300', backgroundColor: 'rgba(0,131,0,0.08)',
                fill: true, tension: 0.3, pointRadius: 4, pointBackgroundColor: '#008300',
            }]
        },
        options: {
            responsive: true, maintainAspectRatio: false,
            layout: { padding: { top: 16 } },
            plugins: {
                legend: { display: false },
                tooltip: theme.moneyTooltip
            },
            scales: { y: { beginAtZero: true, ticks: theme.moneyTicks } }
        },
        plugins: [makeDatalabels()]
    });

    // 品类分布甜甜圈
    // #43：颜色与日历「品类」着色同源（设置页可配，键 cal_commission_*），未配色品类回退循环色
    // P20a：取色逻辑（8 色循环 + 透明度变体）已迁移至 app.js seriesColors
    var COMMISSION_COLORS = cfg.commission_colors;
    var SOURCE_COLORS = cfg.source_colors;
    // Spec35 D2：显示用 label，配色查找用 code（COMMISSION_COLORS 的键是 cmt_*），两者必须分开取
    var TYPE_CODES = cfg.type_codes;
    var typeChart = new Chart(document.getElementById('type-chart').getContext('2d'), {
        type: 'doughnut',
        data: {
            labels: cfg.type_labels,
            datasets: [{
                data: cfg.type_cnt,
                gross: cfg.type_gross,
                net: cfg.type_net,
                backgroundColor: seriesColors(TYPE_CODES, COMMISSION_COLORS),
                borderWidth: 2, borderColor: '#fff',
            }]
        },
        options: {
            responsive: true, maintainAspectRatio: false,
            plugins: {
                legend: { position: 'bottom', labels: { padding: 12, usePointStyle: true, font: { size: 11 } } },
                tooltip: { callbacks: { label: function(ctx) {
                    var total = ctx.dataset.data.reduce(function(a,b){return a+b;},0);
                    var d = ctx.dataset;
                    var line = ctx.label + ': ' + ctx.raw + ' 单 (' + (total ? Math.round(ctx.raw/total*100) : 0) + '%)';
                    return [line, '应收(毛) ¥' + (d.gross[ctx.dataIndex]||0).toFixed(0), '应收净额(净) ¥' + (d.net[ctx.dataIndex]||0).toFixed(0)];
                }}}
            }
        }
    });

    // 月份筛选器 — AJAX 刷新品类分布
    document.getElementById('type-month-filter').addEventListener('change', function() {
        var month = this.value;
        var url = '/api/income/type-distribution?year=' + selectedYear;
        if (month) url += '&month=' + month;
        fetch(url).then(function(r) { return r.json(); }).then(function(data) {
            typeChart.data.labels = data.map(function(d) { return d.label; });
            TYPE_CODES = data.map(function(d) { return d.commission_type; });
            typeChart.data.datasets[0].data = data.map(function(d) { return d.cnt; });
            typeChart.data.datasets[0].gross = data.map(function(d) { return d.gross; });
            typeChart.data.datasets[0].net = data.map(function(d) { return d.net; });
            typeChart.data.datasets[0].backgroundColor = seriesColors(TYPE_CODES, COMMISSION_COLORS);  // #43：按品类配置取色，类别集变化时同步重建（Spec35 D2：键为 code）
            typeChart.update();
        });
    });

    // Set chart heights（为数据标签预留顶部空间）
    document.getElementById('cumulative-chart').parentElement.style.height = '350px';
    document.getElementById('type-chart').parentElement.style.height = '280px';
    document.getElementById('monthly-stats-chart').parentElement.style.height = '350px';
    document.getElementById('projected-chart').parentElement.style.height = '330px';

    if (cfg.hourly_summary) {
    // ═══ P20e 时薪图表（开关关闭时整组不渲染） ═══
    var hourlyTrend = cfg.hourly_trend;
    var hourlyByType = cfg.hourly_by_type;
    var hourlyBySource = cfg.hourly_by_source;

    // 月度时薪趋势：实线加权时薪 + 虚线近3月滑动平均（空月断开不连线）
    var hourlyRates = hourlyTrend.map(function(d) { return d.rate; });
    var hourlyAvg3 = hourlyRates.map(function(r, i) {
        if (r === null) return null;
        var win = [];
        for (var j = Math.max(0, i - 2); j <= i; j++) { if (hourlyRates[j] !== null) win.push(hourlyRates[j]); }
        return win.length ? Math.round(win.reduce(function(a, b) { return a + b; }, 0) / win.length * 10) / 10 : null;
    });
    new Chart(document.getElementById('hourly-trend-chart').getContext('2d'), {
        type: 'line',
        data: {
            labels: hourlyTrend.map(function(d) { return d.month; }),
            datasets: [{
                label: '加权时薪',
                data: hourlyRates,
                borderColor: '#8b5cf6', backgroundColor: 'rgba(139,92,246,0.08)',
                fill: true, tension: 0.3, pointRadius: 4, pointHoverRadius: 7, pointBackgroundColor: '#8b5cf6',
                spanGaps: false,
            }, {
                label: '近3月平均',
                data: hourlyAvg3,
                borderColor: '#8b5cf6', borderDash: [6, 3], pointRadius: 0,
                fill: false, tension: 0.3, spanGaps: false,
            }]
        },
        options: {
            responsive: true, maintainAspectRatio: false,
            layout: { padding: { top: 16 } },
            onClick: chartPointClick('monthly_income', '当月完成单明细'),
            plugins: {
                legend: { display: false },
                tooltip: { callbacks: { label: function(ctx) {
                    var d = hourlyTrend[ctx.dataIndex];
                    if (ctx.datasetIndex === 1) return '近3月平均 ¥' + ctx.raw + '/h';
                    return ['加权时薪 ¥' + Math.round(ctx.raw) + '/h', d.count + ' 单 · ' + d.hours + ' h'];
                }}}
            },
            scales: { y: { beginAtZero: true, ticks: { callback: function(v) { return '¥' + v; } } } }
        }
    });

    // 品类 / 来源时薪横向条形图（tooltip 附样本单数与总工时）
    function hourlyBarTooltip(getData) {
        return { callbacks: { label: function(ctx) {
            var d = getData()[ctx.dataIndex];
            return '¥' + Math.round(d.rate) + '/h · ' + d.count + ' 单 · ' + d.hours + ' h';
        }}};
    }
    var curTypeData = hourlyByType;
    var hourlyTypeChart = new Chart(document.getElementById('hourly-type-chart').getContext('2d'), {
        type: 'bar',
        data: {
            labels: hourlyByType.map(function(d) { return d.name; }),
            datasets: [{
                data: hourlyByType.map(function(d) { return d.rate; }),
                backgroundColor: seriesColors(hourlyByType.map(function(d) { return d.code; }), COMMISSION_COLORS),
                borderRadius: 4,
            }]
        },
        options: {
            indexAxis: 'y',
            responsive: true, maintainAspectRatio: false,
            plugins: { legend: { display: false }, tooltip: hourlyBarTooltip(function() { return curTypeData; }) },
            scales: { x: { beginAtZero: true, ticks: { callback: function(v) { return '¥' + v; } } } }
        }
    });
    new Chart(document.getElementById('hourly-source-chart').getContext('2d'), {
        type: 'bar',
        data: {
            labels: hourlyBySource.map(function(d) { return d.name; }),
            datasets: [{
                data: hourlyBySource.map(function(d) { return d.rate; }),
                backgroundColor: seriesColors(hourlyBySource.map(function(d) { return d.code; }), SOURCE_COLORS),
                borderRadius: 4,
            }]
        },
        options: {
            indexAxis: 'y',
            responsive: true, maintainAspectRatio: false,
            plugins: { legend: { display: false }, tooltip: hourlyBarTooltip(function() { return hourlyBySource; }) },
            scales: { x: { beginAtZero: true, ticks: { callback: function(v) { return '¥' + v; } } } }
        }
    });

    // 月份筛选器 — AJAX 刷新品类时薪
    document.getElementById('hourly-type-month-filter').addEventListener('change', function() {
        var month = this.value;
        var url = '/api/income/hourly-type-distribution?year=' + selectedYear;
        if (month) url += '&month=' + month;
        fetch(url).then(function(r) { return r.json(); }).then(function(data) {
            curTypeData = data;
            hourlyTypeChart.data.labels = data.map(function(d) { return d.name; });
            hourlyTypeChart.data.datasets[0].data = data.map(function(d) { return d.rate; });
            hourlyTypeChart.data.datasets[0].backgroundColor = seriesColors(data.map(function(d) { return d.code; }), COMMISSION_COLORS);
            hourlyTypeChart.update();
        });
    });

    document.getElementById('hourly-trend-chart').parentElement.style.height = '350px';
    document.getElementById('hourly-type-chart').parentElement.style.height = '280px';
    document.getElementById('hourly-source-chart').parentElement.style.height = '280px';

    // ═══ Spec 51（卡 236）：月度工时 / 折算工作日 ═══
    // 柱 = 月度工时（左轴，h）；线 = 折算工作日（右轴，天）。归属 completed_at（完成月份）。
    var workHoursTrend = cfg.monthly_work_hours;
    new Chart(document.getElementById('work-hours-trend-chart').getContext('2d'), {
        type: 'bar',
        data: {
            labels: workHoursTrend.map(function(d) { return d.month; }),
            datasets: [{
                type: 'bar',
                label: '工时',
                data: workHoursTrend.map(function(d) { return d.hours; }),
                backgroundColor: 'rgba(16,185,129,0.75)',
                borderRadius: 4,
                yAxisID: 'y',
            }, {
                type: 'line',
                label: '折算工作日',
                data: workHoursTrend.map(function(d) { return d.workdays; }),
                borderColor: '#f59e0b', backgroundColor: '#f59e0b',
                tension: 0.3, pointRadius: 3, pointHoverRadius: 6,
                fill: false, yAxisID: 'y1',
            }]
        },
        options: {
            responsive: true, maintainAspectRatio: false,
            layout: { padding: { top: 16 } },
            plugins: {
                legend: { display: true, position: 'top', labels: { boxWidth: 12, font: { size: 11 } } },
                tooltip: { callbacks: { label: function(ctx) {
                    var d = workHoursTrend[ctx.dataIndex];
                    if (ctx.datasetIndex === 0) return d.hours + ' h · ' + d.count + ' 单';
                    return (d.workdays || 0) + ' 个工作日';
                }}}
            },
            scales: {
                y: { beginAtZero: true, position: 'left',
                     title: { display: true, text: '工时 (h)', font: { size: 10 } } },
                y1: { beginAtZero: true, position: 'right', grid: { drawOnChartArea: false },
                      title: { display: true, text: '工作日 (天)', font: { size: 10 } } }
            }
        }
    });
    document.getElementById('work-hours-trend-chart').parentElement.style.height = '300px';
    }
}
