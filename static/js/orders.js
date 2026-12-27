/**
 * oimimo scheduler — orders.js（Spec 54 卡 242 拆分产物；2026-10-23 再按域三分）
 * 职责：订单域——查看/编辑簇（模态新建、弹窗编辑、按页刷新分发）、看板（拖拽/筛选/完成模态）、
 *       列表页（筛选/排序/分页/批量）、导出（Markdown/CSV/Excel）、回收站。
 * 依赖：core.js（运行时解析）。加载顺序第二（orders-detail / orders-form 紧随）。
 */

// ── 归档入口（P15b：走居中模态框，后端主导时间判断/确认弹窗）──
function archiveOrder(orderId, isArchived) {
    document.getElementById('center-modal').classList.remove('hidden');
    document.getElementById('center-modal').querySelector('.modal-header h3').textContent = isArchived ? '取消归档' : '归档订单';
    // Spec 77：归档弹窗无底部操作栏 → 清空并隐藏 footer，防上一个弹窗的按钮残留
    var fEl = document.getElementById('center-modal-footer');
    if (fEl) { fEl.innerHTML = ''; fEl.classList.add('hidden'); }
    document.getElementById('center-modal-body').innerHTML = '<div class="empty-state"><div class="empty-state-text">处理中...</div></div>';
    htmx.ajax('POST', '/orders/' + orderId + '/archive', { target: '#center-modal-body' });
}

// ── 编辑已有订单：统一走居中弹窗（Spec 73 卡 340：抽屉已移除，全部改弹窗）──
// openOrderModal / openEditDrawer 保留为兼容名（日历/看板/主页/客户详情旧调用点不变），
// 内部统一走 openCenterModal；新代码请用 openEditOrderModal。
function openOrderModal(orderId) {
    openEditOrderModal(orderId);
}

function openEditOrderModal(orderId) {
    openCenterModal(`/orders/${orderId}/edit?inline=1`, '编辑订单');
}

// 兼容别名：原抽屉入口（Spec 73 起改为弹窗）
function openEditDrawer(orderId) {
    openEditOrderModal(orderId);
}

// ── 订单速览弹窗（Spec 73 卡 343）：只读三卡摘要，走 #center-modal ──
// 小票打开时进入「并排模式」：小票贴左、速览贴右、两者都亮；点小票行切换右侧速览。
function _receiptIsOpen() {
    var r = document.getElementById('receipt-modal');
    return !!(r && !r.classList.contains('hidden'));
}
function _setReceiptPaired(on) {
    document.body.classList.toggle('receipt-paired', !!on);
}
function _markActiveReceiptRow(orderId) {
    var body = document.getElementById('receipt-body');
    if (!body) return;
    var rows = body.querySelectorAll('.receipt-row');
    for (var i = 0; i < rows.length; i++) {
        rows[i].classList.toggle('is-active', rows[i].getAttribute('data-order-id') === String(orderId));
    }
}
function openQuickView(orderId) {
    // 小票开着 → 并排模式（小票左、速览右，均亮）
    var paired = _receiptIsOpen();
    _setReceiptPaired(paired);
    if (paired) _markActiveReceiptRow(orderId);
    openCenterModal('/orders/' + orderId + '/quick-view', '订单速览');
}

// 2026-12-24：速览弹窗的「编辑订单 / 打开详情页」操作按钮注入到弹窗固定底栏
// #center-modal-footer（同 Spec 77 新建/编辑弹窗的底部固定操作栏），不再放在内容末尾
// sticky 吸顶（会盖住滚动内容）。内容是 htmx 注入 #center-modal-body 的，
// 用 htmx:afterSwap 事件回调 + onceBind 挂载（防重复绑定）。
onceBind(document, 'htmx:afterSwap', 'quickview-footer-actions', function(evt) {
    var target = (evt.detail && evt.detail.target) || evt.target;
    if (!target || !target.querySelector) return;
    var qv = target.querySelector('.wf-quickview[data-quickview-order]');
    if (!qv) return;
    var f = document.getElementById('center-modal-footer');
    if (!f) return;
    var oid = qv.getAttribute('data-quickview-order');
    if (!oid) return;
    f.classList.remove('hidden');
    f.innerHTML = '<button type="button" class="btn btn-primary" onclick="openEditOrderModal(' + oid + ')">编辑订单</button>' +
                  '<a class="btn" href="/orders/' + oid + '">打开详情页</a>';
});

// 并排模式下：点小票行（项目名或整行）→ 切换右侧速览（不跳详情页、不关小票）
onceBind(document, 'click', 'receipt-row-switch', function(e) {
    if (!document.body.classList.contains('receipt-paired')) return;
    var row = e.target.closest('#receipt-body .receipt-row');
    if (!row) return;
    var oid = row.getAttribute('data-order-id');
    if (!oid) return;
    e.preventDefault();
    openQuickView(oid);
});

// 并排模式下：关小票时一并退出并排态并关闭速览（小票没了就回到单速览）
onceBind(document, 'keydown', 'receipt-paired-esc', function(e) {
    if (e.key !== 'Escape' || !document.body.classList.contains('receipt-paired')) return;
    // Esc：先关速览，保留小票
    var cm = document.getElementById('center-modal');
    if (cm && !cm.classList.contains('hidden')) {
        e.stopPropagation();
        closeCenterModal();
    }
});
onceBind(document, 'dblclick', 'quickview-dblclick', function(e) {
    var el = e.target.closest('[data-quickview-id]');
    if (!el) return;
    e.preventDefault();
    openQuickView(el.getAttribute('data-quickview-id'));
});
// data-quickview-name="<order_id>"：右键（仅项目名热区）→ preventDefault + openQuickView(id)
onceBind(document, 'contextmenu', 'quickview-contextmenu', function(e) {
    var el = e.target.closest('[data-quickview-name]');
    if (!el) return;
    e.preventDefault();
    openQuickView(el.getAttribute('data-quickview-name'));
});

// 关闭编辑弹窗并按当前页面分发刷新（列表/看板/详情/日历等）
function closeEditModal() {
    if (document.getElementById('center-modal') && !document.getElementById('center-modal').classList.contains('hidden')) {
        closeCenterModal();
    } else {
        clearFormDirty();
    }
    // P19-F11 X1：编辑保存后按当前页面分发刷新（不再是统一只刷日历+统计卡）
    refreshCurrentView();
}

// 兼容别名：历史调用方（原抽屉命名）仍可用，新代码请用 closeEditModal
function closeDrawer() {
    closeEditModal();
}

// P19-F11 X1：按当前页面分发刷新——列表页 refreshTable()、看板页重载看板区、
// 详情页重载内容区、主页/日历维持现有日历+统计卡刷新
function refreshCurrentView() {
    var path = window.location.pathname;
    if (path === '/orders' && typeof refreshTable === 'function') {
        refreshTable();  // 列表页（refreshTable 定义于 orders/list.html）
        return;
    }
    if (path === '/orders/kanban') {
        reloadKanbanBoard();  // 看板页 partial 重载
        return;
    }
    if (/^\/orders\/\d+$/.test(path)) {
        reloadDetailContent();  // 详情页内容区重载（不整页 reload，保留归档确认链）
        return;
    }
    // 主页/日历等：维持现有行为
    if (window.calendar) window.calendar.refetchEvents();
    // 主页：编辑保存后实时刷新甘特图 + 本周排单/逾期表格（不再需手动刷新整页）
    if (path === '/' && typeof window.refreshDashboardData === 'function') {
        window.refreshDashboardData();
    }
    refreshStatsPreservingRange();
}

// P19-F11 X1：看板区重载——整页 GET 提取 #kanban-board 替换，重建拖拽/统计/筛选
function reloadKanbanBoard() {
    var board = document.getElementById('kanban-board');
    if (!board) { window.location.reload(); return; }
    fetch('/orders/kanban')
        .then(function(r) { return r.text(); })
        .then(function(html) {
            var fresh = new DOMParser().parseFromString(html, 'text/html').getElementById('kanban-board');
            if (!fresh) { window.location.reload(); return; }
            board.innerHTML = fresh.innerHTML;
            if (typeof initKanban === 'function') initKanban();
            if (typeof updateKanbanStats === 'function') updateKanbanStats();
            if (typeof applyKanbanFilters === 'function') applyKanbanFilters();
        })
        .catch(function() { window.location.reload(); });
}

// P19-F11 X1：详情页内容区重载——提取 #main-content 替换（innerHTML 不卸载页面，
// orderUpdated 的 archiveConfirm 300ms 定时链不受打扰）
function reloadDetailContent() {
    var main = document.getElementById('main-content');
    if (!main) { window.location.reload(); return; }
    fetch(window.location.pathname)
        .then(function(r) { return r.text(); })
        .then(function(html) {
            var fresh = new DOMParser().parseFromString(html, 'text/html').getElementById('main-content');
            if (!fresh) { window.location.reload(); return; }
            main.innerHTML = fresh.innerHTML;
            // Spec 79：详情内容区整块重载后，三张收款卡片是全新 DOM → 重新绑定拖动排序
            if (typeof initDetailSortables === 'function') initDetailSortables();
            if (window.lucide) lucide.createIcons();
        })
        .catch(function() { window.location.reload(); });
}

// 关闭编辑弹窗的键盘快捷键（Spec 73：抽屉已移除，Esc 由 core.js 统一关 #center-modal）
// 保留空监听兼容头注释：不再直接操作 #edit-drawer（元素已删）。


/* ═══════════════════════════════════════════════════════════
   看板初始化 (SortableJS)
   ═══════════════════════════════════════════════════════════ */

// 卡 275：跨流程拖拽提示节流——一次拖拽只报一次，避免悬停到非法列时 Toast 刷屏。
var _crossFlowWarned = false;
var _dragOriginStage = '';

function initKanban() {
    const columns = document.querySelectorAll('.kanban-column');
    columns.forEach(col => {
        // 卡 275 A1：group 统一为 kanban（原按 flow 命名会让 Sortable 在库层静默拒绝，
        // onMove 不可达 → 用户拖错泳道既无报错、又触发回落后的无效 POST）。
        // 跨流程拦截改由 onMove 显式执行，保证一定有用户可见反馈。
        var fid = col.getAttribute('data-flow-id') || 'default';
        Sortable.create(col, {
            group: 'kanban',
            animation: 200,
            draggable: '.kanban-card',  // 仅订单卡片可拖拽；列头（.kanban-column-header）固定不可拖
            ghostClass: 'kanban-ghost',
            dragClass: 'kanban-drag',
            onStart: function(evt) {
                _crossFlowWarned = false;
                _dragOriginStage = evt.from.getAttribute('data-stage') || '';
                // 卡 277：拖拽开始前清理上一次残留的临时态（拒绝/取消路径可能遗留）。
                _clearKanbanDragState();
            },
            // 卡 275 A2：跨流程在悬停阶段即拒绝并给出可见反馈（红色禁止态 + 一次性 Toast）。
            // 卡 277：此为跨流程报错的唯一路径；onEnd 复核分支只静默回退，不重复 Toast。
            onMove: function(evt) {
                var toFlow = evt.to.getAttribute('data-flow-id') || '';
                if (toFlow && toFlow !== fid) {
                    evt.to.classList.add('kanban-drop-denied');
                    if (!_crossFlowWarned) {
                        _crossFlowWarned = true;
                        showToast('不能把订单拖到其他流程；如需改流程请在编辑页或批量栏操作', 'error');
                    }
                    return false;
                }
                return true;
            },
            onEnd: function(evt) {
                // 卡 277：所有结束路径（正常/拒绝/取消）清理 .kanban-drop-denied 禁止态
                // 与 SortableJS ghost/chosen/fallback 临时 class，避免残留导致按钮变灰。
                _clearKanbanDragState();
                const orderId = evt.item.getAttribute('data-order-id');
                const newStage = evt.to.getAttribute('data-stage');
                const toFlow = evt.to.getAttribute('data-flow-id') || '';

                if (!orderId || !newStage) return;
                // 卡 275 A3：以卡片真实父节点复核流程归属。
                // evt.to 在 drop 被拒后会回落到 evt.from，不能单独作为判据；
                // 真实 parentElement 才是卡片此刻所在列。
                var parent = evt.item.parentElement;
                var actualFlow = parent ? (parent.getAttribute('data-flow-id') || '') : '';
                var fromFlow = evt.from.getAttribute('data-flow-id') || '';
                if ((toFlow && fromFlow && toFlow !== fromFlow) ||
                    (actualFlow && fromFlow && actualFlow !== fromFlow)) {
                    // 卡 277：报错已在 onMove 出现一次，此处静默回退，避免 1–2 次重复报错。
                    _revertKanbanDrag(evt);
                    return;
                }
                // 卡 275 A3：同阶段短路——无实际变更时不发请求、不重渲染，避免无谓的
                // DOM 替换连带触发空列隐藏（用户感知为「其他方块突然折叠」）。
                var fromStage = evt.from.getAttribute('data-stage') || '';
                if (newStage === fromStage || newStage === _dragOriginStage) return;
                // 越界列（__orphan__）不是合法目标
                if (newStage === '__orphan__') {
                    showToast('「阶段需核对」不是可拖入的目标列', 'error');
                    _revertKanbanDrag(evt);
                    return;
                }

                dirtyFetch(`/orders/${orderId}/stage`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
                    body: `stage=${encodeURIComponent(newStage)}&flow_id=${encodeURIComponent(toFlow)}`
                }).then(res => {
                    // Spec12：400 = 阶段不在快照内/跨流程，显示 Toast 并恢复原位
                    if (!res.ok) {
                        _resErrMsg(res, '该阶段不在此订单流程中').then(msg => {
                            showToast(msg, 'error');
                            _revertKanbanDrag(evt);
                        });
                        return;
                    }
                    handleWorkHoursTrigger(res);
                    return res.text().then(html => {
                        evt.item.outerHTML = html;
                        updateKanbanStats();
                        showToast('阶段已更新', 'success');
                    });
                }).catch(() => {
                    showToast('更新失败，请重试', 'error');
                    _revertKanbanDrag(evt);
                });
            }
        });
    });
}

// 卡 270：接口错误体统一解析。400/500 返回 JSON（且中文被 \\uXXXX 转义），
// 直接 res.text() 塞进 toast 会把整段 JSON 原样展示给用户（实测复现）。
function _resErrMsg(res, fallback) {
    return res.text().then(function(t) {
        if (!t) return fallback;
        try {
            var d = JSON.parse(t);
            return d.error || d.message || fallback;
        } catch (e) {
            return t.length > 200 ? t.slice(0, 200) + '…' : t;
        }
    });
}

// Spec12：看板拖拽失败恢复原位
function _revertKanbanDrag(evt) {
    if (evt.from && evt.item) {
        // 卡 270：evt.oldIndex 是**可拖卡片**的下标，而 children 含 .kanban-column-header，
        // 直接取 children[oldIndex] 会差一位 → 卡片被插到列头之前，列头与悬浮按钮错位。
        // 这里只在卡片集合内定位；ref 为空则追加到末尾（仍在列头之后）。
        var cards = Array.prototype.filter.call(evt.from.children, function(c) {
            return c.classList && c.classList.contains('kanban-card');
        });
        var ref = cards[evt.oldIndex] || null;
        evt.from.insertBefore(evt.item, ref);
    }
    updateKanbanStats();
}

// 卡 277：看板拖拽临时态统一清理。覆盖三类残留源：
// ① SortableJS 默认 sortable-ghost / sortable-chosen / sortable-fallback；
// ② 本项目自定义 ghostClass（kanban-ghost / kanban-lane-ghost 等）；
// ③ 跨流程禁止态 kanban-drop-denied。
// 所有拖拽结束/拒绝/取消路径均调用，消除「按钮全灰」的残留态。
function _clearKanbanDragState() {
    var selectors = [
        '.sortable-ghost', '.sortable-chosen', '.sortable-fallback',
        '.kanban-ghost', '.kanban-drag',
        '.kanban-lane-ghost', '.kanban-lane-drag',
        '.kanban-drop-denied'
    ];
    document.querySelectorAll(selectors.join(',')).forEach(function(el) {
        el.classList.remove(
            'sortable-ghost', 'sortable-chosen', 'sortable-fallback',
            'kanban-ghost', 'kanban-drag',
            'kanban-lane-ghost', 'kanban-lane-drag',
            'kanban-drop-denied'
        );
    });
}

function updateKanbanStats() {
    document.querySelectorAll('.kanban-column').forEach(col => {
        const stage = col.getAttribute('data-stage');
        const cards = col.querySelectorAll('.kanban-card');
        const countEl = col.querySelector('.kanban-column-count');
        const totalEl = col.querySelector('.kanban-column-total');

        if (countEl) countEl.textContent = cards.length;

        if (totalEl) {
            let total = 0;
            cards.forEach(card => {
                const amt = parseFloat(card.getAttribute('data-income') || '0');
                total += amt;
            });
            totalEl.textContent = total > 0 ? `¥${total.toLocaleString('zh-CN', {minimumFractionDigits: 0, maximumFractionDigits: 0})}` : '';
        }
        // 卡 275 A4：不再写 inline display——空列显隐统一由 applyKanbanFilters 以 .hidden 处理，
        // 避免两套机制打架导致的「其他方块突然折叠」。
    });
    if (typeof applyKanbanFilters === 'function') applyKanbanFilters();
}


/* ═══════════════════════════════════════════════════════════
   订单导出（Markdown → 本地文件）
   ═══════════════════════════════════════════════════════════ */

function exportOrders() {
    // Spec 68 卡 294：Markdown 导出改为先弹范围选择（与 CSV/Excel 一致）
    openCenterModal('/export/orders/md/modal', '导出订单 Markdown');
}

function submitExportMd() {
    var form = document.getElementById('export-md-form');
    if (!form) return;
    var checked = form.querySelector('input[name="scope"]:checked');
    var scope = checked ? checked.value : 'filtered';
    var params = new URLSearchParams(window.location.search);
    params.set('scope', scope);
    if (scope === 'custom') {
        var field = form.querySelector('[name="date_field"]').value;
        var from = form.querySelector('[name="date_from"]').value;
        var to = form.querySelector('[name="date_to"]').value;
        if (!from && !to) { showToast('请至少填写一个起止日期', 'error'); return; }
        params.set('date_field', field);
        if (from) params.set('date_from', from);
        if (to) params.set('date_to', to);
    }
    var incDel = document.getElementById('include-deleted');
    if (incDel && incDel.checked) params.set('include_deleted', '1');
    closeExportMdModal();
    fetch('/export/orders?' + params.toString(), { method: 'POST' })
        .then(function (r) { return r.json(); })
        .then(function (d) {
            if (d.success) showToast('已导出 ' + d.count + ' 单 → exports/' + d.filename, 'success');
            else showToast((d.error) || '导出失败', 'error');
        })
        .catch(function () { showToast('导出失败', 'error'); });
}

function closeExportMdModal() {
    if (typeof closeCenterModal === 'function') closeCenterModal();
}

/* ═══════════════════════════════════════════════════════════
   CSV 导出（Spec 53 卡 240 / R01-A + G5 范围弹窗）
   ═══════════════════════════════════════════════════════════ */

function exportOrdersCsv() {
    // G5 用户裁决：每次点击都弹范围选择，不做「上次选择」记忆
    openCenterModal('/export/orders/csv/modal', '导出订单 CSV');
}

function submitExportCsv() {
    var form = document.getElementById('export-csv-form');
    if (!form) return;
    var checked = form.querySelector('input[name="scope"]:checked');
    var scope = checked ? checked.value : 'filtered';
    // 当前 URL 即列表页筛选真值（卡 233：refreshTable 已改 URL 派生），原样透传
    var params = new URLSearchParams(window.location.search);
    params.set('scope', scope);
    if (scope === 'custom') {
        var field = form.querySelector('[name="date_field"]').value;
        var from = form.querySelector('[name="date_from"]').value;
        var to = form.querySelector('[name="date_to"]').value;
        if (!from && !to) { showToast('请至少填写一个起止日期', 'error'); return; }
        params.set('date_field', field);
        if (from) params.set('date_from', from);
        if (to) params.set('date_to', to);
    }
    // Spec 58 阶段 3（口径 4）：「包含回收站订单」勾选才透传（默认不含）
    var incDel = document.getElementById('include-deleted');
    if (incDel && incDel.checked) params.set('include_deleted', '1');
    // Spec 68 卡 295（D9）：附加可选列勾选才透传（默认不勾选）
    var extra = form.querySelector('input[name="extra"]:checked');
    if (extra) params.set('extra', '1');
    closeExportCsvModal();
    // window.location 导航 → 服务端返回附件 → 浏览器原生下载（无需 blob）
    window.location.href = '/export/orders/csv?' + params.toString();
}

function closeExportCsvModal() {
    if (typeof closeCenterModal === 'function') closeCenterModal();
}

/* ═══════════════════════════════════════════════════════════
   XLSX 导出（Spec 53 阶段 2 卡 246 / R01-A + D27 批准 openpyxl）
   与 CSV 导出同构：共用范围语义（G5 每次弹窗）与列表页 URL 筛选真值，
   差别仅在落盘格式（.xlsx 多工作表：订单 / 收款流水）。
   ═══════════════════════════════════════════════════════════ */

function exportOrdersXlsx() {
    openCenterModal('/export/orders/xlsx/modal', '导出订单 Excel');
}

function submitExportXlsx() {
    var form = document.getElementById('export-xlsx-form');
    if (!form) return;
    var checked = form.querySelector('input[name="scope"]:checked');
    var scope = checked ? checked.value : 'filtered';
    // 与 CSV 一致：当前 URL 即列表页筛选真值，原样透传（卡 233 起 URL 派生）
    var params = new URLSearchParams(window.location.search);
    params.set('scope', scope);
    if (scope === 'custom') {
        var field = form.querySelector('[name="date_field"]').value;
        var from = form.querySelector('[name="date_from"]').value;
        var to = form.querySelector('[name="date_to"]').value;
        if (!from && !to) { showToast('请至少填写一个起止日期', 'error'); return; }
        params.set('date_field', field);
        if (from) params.set('date_from', from);
        if (to) params.set('date_to', to);
    }
    // Spec 58 阶段 3（口径 4）：同 CSV——「包含回收站订单」勾选才透传
    var incDel = document.getElementById('include-deleted');
    if (incDel && incDel.checked) params.set('include_deleted', '1');
    // Spec 68 卡 295（D9）：附加可选列勾选才透传
    var extra = form.querySelector('input[name="extra"]:checked');
    if (extra) params.set('extra', '1');
    closeExportXlsxModal();
    // window.location 导航 → 服务端返回附件 → 浏览器原生下载（无需 blob）
    window.location.href = '/export/orders/xlsx?' + params.toString();
}

function closeExportXlsxModal() {
    if (typeof closeCenterModal === 'function') closeCenterModal();
}

function openExportFolder() {
    fetch('/export/open-folder')
        .then(r => r.json())
        .then(d => { if (d.success) showToast('已打开导出文件夹', 'success'); else showToast('打开文件夹失败', 'error'); })
        .catch(() => showToast('打开文件夹失败', 'error'));
}

/* ═══════════════════════════════════════════════════════════
   卡 244：orders/kanban.html 内联脚本迁入（纯移动）
   ═══════════════════════════════════════════════════════════ */
// ── 快速阶段切换 ──
function quickStageSwitch(orderId, newStage) {
    dirtyFetch('/orders/' + orderId + '/stage', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'stage=' + encodeURIComponent(newStage)
    }).then(function(res) {
        if (!res.ok) {
            _resErrMsg(res, '更新失败').then(function(msg) { showToast(msg, 'error'); });
            return null;
        }
        handleWorkHoursTrigger(res);
        return res.text();
    })
      .then(function(html) {
        if (!html) return;
        var oldCard = document.querySelector('.kanban-card[data-order-id="' + orderId + '"]');
        // Spec 62 卡 266：目标列限定在本单所属泳道内（同名阶段跨流程各有一列）
        var lane = oldCard ? oldCard.closest('.kanban-lane') : null;
        var targetCol = lane
            ? lane.querySelector('.kanban-column[data-stage="' + newStage + '"]')
            : document.querySelector('.kanban-column[data-stage="' + newStage + '"]');
        if (!targetCol) { window.location.reload(); return; }
        // 插入新卡片到目标列
        var temp = document.createElement('div');
        temp.innerHTML = html;
        var newCard = temp.firstElementChild;
        targetCol.appendChild(newCard);
        // 删除旧卡片
        if (oldCard) oldCard.remove();
        // 重新初始化拖拽 + 更新统计
        initKanban();
        updateKanbanStats();
        // 移动后的卡片沿用当前筛选
        if (typeof applyKanbanFilters === 'function') applyKanbanFilters();
        // 滚动到新卡片
        newCard.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        showToast('→ ' + newStage, 'success');
    }).catch(function() {
        showToast('更新失败', 'error');
    });
}

// ── Spec 49：看板完成动作（D10）──
// 与 quickStageSwitch 分离：✓ 是唯一提供「已完成同时已收款」勾选的入口；
// 拖拽与 ◀▶ 仍走 /stage 端点（D10 默认只改阶段，行为零变化）。

// 打开完成确认模态（金额后果服务端在 partial 内算好，JS 只做显隐与提交）
function openCompleteModal(orderId) {
    openCenterModal('/orders/' + orderId + '/complete/confirm', '确认完成');
}

// 勾选框显隐金额后果说明区（含危险提示——二次确认弹窗，spec §2.5）
function toggleCompleteReceiptHint() {
    var cb = document.getElementById('complete-also-received');
    var hint = document.getElementById('complete-receipt-hint');
    if (cb && hint) hint.style.display = cb.checked ? 'flex' : 'none';
}

// 提交完成动作：also_received 由勾选框读出；响应为卡片片段 → 替换旧卡 + 关模态
function submitComplete(orderId) {
    var cb = document.getElementById('complete-also-received');
    var also = (cb && cb.checked) ? '1' : '0';
    dirtyFetch('/orders/' + orderId + '/complete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'also_received=' + also
    }).then(function(res) {
        if (!res.ok) {
            // 失败保持模态开启（如 D11 拦截/超额），提示后供用户调整
            res.text().then(function(msg) {
                var hint = '';
                try { hint = JSON.parse(msg).error || ''; } catch (e) { hint = msg; }
                showToast(hint || '操作失败', 'error');
            });
            return;
        }
        handleWorkHoursTrigger(res);
        return res.text().then(function(html) {
            var oldCard = document.querySelector('.kanban-card[data-order-id="' + orderId + '"]');
            var targetCol = document.querySelector('.kanban-column[data-stage="completed"]');
            if (!targetCol) { closeCenterModal(); window.location.reload(); return; }
            var temp = document.createElement('div');
            temp.innerHTML = html;
            var newCard = temp.firstElementChild;
            targetCol.appendChild(newCard);
            if (oldCard) oldCard.remove();
            initKanban();
            updateKanbanStats();
            if (typeof applyKanbanFilters === 'function') applyKanbanFilters();
            closeCenterModal();
            newCard.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            showToast(also === '1' ? '已完成 · 已收款' : '已完成', 'success');
        });
    }).catch(function() {
        showToast('更新失败', 'error');
    });
}


// ── P18-F5 看板内容筛选（纯客户端显隐 + localStorage 持久） ──
var KANBAN_FILTER_KEY = 'kanban_filters';

function readKanbanFilters() {
    var dflt = { hiddenStageKeys: [], hiddenStages: [], hiddenFlows: [],
                 showEmpty: false, type: 'all', overdue: false };
    try {
        var raw = localStorage.getItem(KANBAN_FILTER_KEY);
        if (raw) {
            var f = JSON.parse(raw) || {};
            // 卡 269：阶段隐藏细化到 (flow_id|stage_id)，同一阶段在 A 流程可显示、B 流程可隐藏。
            // 旧存档只有全局 hiddenStages（按 stage_id）→ 保留为兼容层，不丢用户已有选择。
            if (!Array.isArray(f.hiddenStageKeys)) f.hiddenStageKeys = [];
            if (!Array.isArray(f.hiddenFlows)) f.hiddenFlows = [];
            if (typeof f.showEmpty !== 'boolean') f.showEmpty = false;
            if (!Array.isArray(f.hiddenStages)) f.hiddenStages = [];
            if (!f.type) f.type = 'all';
            f.overdue = !!f.overdue;
            return f;
        }
    } catch (e) {}
    return dflt;
}

// 某流程的某阶段是否被隐藏（新键优先，旧全局键继续生效）
function _isStageHidden(f, flowId, stageId) {
    if (f.hiddenStageKeys.indexOf(flowId + '|' + stageId) !== -1) return true;
    return (f.hiddenStages || []).indexOf(stageId) !== -1;
}

function writeKanbanFilters(f) {
    try { localStorage.setItem(KANBAN_FILTER_KEY, JSON.stringify(f)); } catch (e) {}
}

// 依据当前筛选对 DOM 增删 .hidden（不请求后端）
function applyKanbanFilters() {
    var f = readKanbanFilters();
    document.querySelectorAll('.kanban-column').forEach(function(col) {
        var stage = col.getAttribute('data-stage');
        var fid = col.getAttribute('data-flow-id') || '';
        col.classList.toggle('hidden', _isStageHidden(f, fid, stage));
    });
    // 卡 268 F1：流程维度——未勾选流程整体隐藏；空流程默认隐藏（可显式打开）
    document.querySelectorAll('.kanban-lane').forEach(function(lane) {
        var fid = lane.getAttribute('data-flow-id');
        var isEmpty = lane.getAttribute('data-empty') === '1';
        var hide = f.hiddenFlows.indexOf(fid) !== -1 || (isEmpty && !f.showEmpty);
        lane.classList.toggle('hidden', hide);
    });
    document.querySelectorAll('.kanban-card').forEach(function(card) {
        var isCommercial = card.getAttribute('data-commercial') === '1';
        var isOverdue = card.getAttribute('data-overdue') === '1';
        var show = true;
        if (f.type === 'commercial' && !isCommercial) show = false;
        if (f.type === 'personal' && isCommercial) show = false;
        if (f.overdue && !isOverdue) show = false;
        card.classList.toggle('hidden', !show);
    });
    // 全部流程都被隐藏时给出空态提示，避免用户误以为看板坏了
    var board = document.getElementById('kanban-board');
    if (board) {
        var anyVisible = Array.prototype.some.call(
            board.querySelectorAll('.kanban-lane'), function(l) {
                return !l.classList.contains('hidden');
            });
        var tip = document.getElementById('kanban-empty-tip');
        if (tip) tip.classList.toggle('hidden', anyVisible);
    }
}

// 用当前筛选状态回填面板控件（加载/重置时调用）
function syncKanbanFilterUI() {
    var f = readKanbanFilters();
    document.querySelectorAll('.kanban-filter-stage').forEach(function(cb) {
        var fid = cb.getAttribute('data-flow-id') || '';
        cb.checked = !_isStageHidden(f, fid, cb.value);
    });
    document.querySelectorAll('.kanban-filter-flow').forEach(function(cb) {
        cb.checked = f.hiddenFlows.indexOf(cb.value) === -1;
    });
    var se = document.getElementById('kanban-filter-show-empty');
    if (se) se.checked = !!f.showEmpty;
    document.querySelectorAll('.kanban-filter-type').forEach(function(rb) {
        rb.checked = (rb.value === f.type);
    });
    var od = document.getElementById('kanban-filter-overdue');
    if (od) od.checked = !!f.overdue;
}

// 面板控件变化 → 收集 → 落库 → 应用
function onKanbanFilterChange() {
    var f = { hiddenStageKeys: [], hiddenStages: [], hiddenFlows: [],
              showEmpty: false, type: 'all', overdue: false };
    document.querySelectorAll('.kanban-filter-stage').forEach(function(cb) {
        if (!cb.checked) {
            var fid = cb.getAttribute('data-flow-id') || '';
            f.hiddenStageKeys.push(fid + '|' + cb.value);
        }
    });
    document.querySelectorAll('.kanban-filter-flow').forEach(function(cb) {
        if (!cb.checked) f.hiddenFlows.push(cb.value);
    });
    var se = document.getElementById('kanban-filter-show-empty');
    if (se) f.showEmpty = se.checked;
    var t = document.querySelector('.kanban-filter-type:checked');
    if (t) f.type = t.value;
    var od = document.getElementById('kanban-filter-overdue');
    if (od) f.overdue = od.checked;
    writeKanbanFilters(f);
    applyKanbanFilters();
}

function toggleKanbanFilter() {
    var panel = document.getElementById('kanban-filter-panel');
    var btn = document.getElementById('kanban-filter-btn');
    if (!panel) return;
    var willShow = panel.classList.contains('hidden');
    panel.classList.toggle('hidden', !willShow);
    btn.setAttribute('aria-expanded', willShow ? 'true' : 'false');
}

function resetKanbanFilter() {
    writeKanbanFilters({ hiddenStageKeys: [], hiddenStages: [], hiddenFlows: [],
                         showEmpty: false, type: 'all', overdue: false });
    syncKanbanFilterUI();
    applyKanbanFilters();
}

// 卡 269：「全部显示」只恢复流程/阶段显隐，保留类型与逾期条件
function showAllKanbanStages() {
    var f = readKanbanFilters();
    f.hiddenStageKeys = [];
    f.hiddenStages = [];
    f.hiddenFlows = [];
    writeKanbanFilters(f);
    syncKanbanFilterUI();
    applyKanbanFilters();
}

function initKanbanFilter() {
    syncKanbanFilterUI();
    applyKanbanFilters();
    // 卡 269：流程行头勾选 = 该流程下全部阶段的开关（组内阶段仍可单独调整）
    document.querySelectorAll('.kanban-filter-flow').forEach(function(cb) {
        cb.addEventListener('change', function() {
            document.querySelectorAll('.kanban-filter-stage[data-flow-id="' + cb.value + '"]')
                .forEach(function(st) { st.checked = cb.checked; });
        });
    });
    // 绑定控件变化
    document.querySelectorAll('.kanban-filter-stage, .kanban-filter-flow, .kanban-filter-type, ' +
                             '#kanban-filter-show-empty, #kanban-filter-overdue')
        .forEach(function(el) { el.addEventListener('change', onKanbanFilterChange); });
    // 点击面板外区域收起（onceBind：boosted 导航重执行本脚本时防重复挂载）
    onceBind(document, 'click', 'kanban-filter-outside', function(e) {
        var wrap = document.getElementById('kanban-filter');
        var panel = document.getElementById('kanban-filter-panel');
        if (wrap && panel && !panel.classList.contains('hidden') && !wrap.contains(e.target)) {
            panel.classList.add('hidden');
            document.getElementById('kanban-filter-btn').setAttribute('aria-expanded', 'false');
        }
    });
    // Escape 收起面板
    onceBind(document, 'keydown', 'kanban-filter-esc', function(e) {
        if (e.key !== 'Escape') return;
        var panel = document.getElementById('kanban-filter-panel');
        if (panel && !panel.classList.contains('hidden')) {
            panel.classList.add('hidden');
            document.getElementById('kanban-filter-btn').setAttribute('aria-expanded', 'false');
        }
    });
}

// ── 阶段列固定顺序：不提供列拖拽排序 ──
// 「待开始 → 色稿 → 线稿 → 细化 → 收尾 → 完成 → 退单」为固定工作流，
// 列头（.kanban-column-header）不作为拖拽手柄，仅卡片可在列间拖拽。

/* ═══════════════════════════════════════════════════════════
   卡 275：泳道折叠与拖动排序（仅看板视图 localStorage，不改后端）
   ═══════════════════════════════════════════════════════════ */
var LANE_COLLAPSE_KEY = 'kanban_lane_collapsed';
var LANE_ORDER_KEY = 'kanban_lane_order';

function _readLaneList(key) {
    try {
        var raw = localStorage.getItem(key);
        var v = raw ? JSON.parse(raw) : [];
        return Array.isArray(v) ? v : [];
    } catch (e) { return []; }
}

function _writeLaneList(key, list) {
    try { localStorage.setItem(key, JSON.stringify(list)); } catch (e) {}
}

// 折叠状态回填：按 localStorage 中的 flow_id 列表给泳道加 .collapsed
function applyLaneCollapse() {
    var collapsed = _readLaneList(LANE_COLLAPSE_KEY);
    document.querySelectorAll('.kanban-lane').forEach(function(lane) {
        var fid = lane.getAttribute('data-flow-id') || '';
        lane.classList.toggle('collapsed', collapsed.indexOf(fid) !== -1);
    });
}

// 折叠按钮：切换本泳道折叠态并持久化
function toggleLaneCollapse(btn) {
    var lane = btn.closest('.kanban-lane');
    if (!lane) return;
    var fid = lane.getAttribute('data-flow-id') || '';
    var collapsed = _readLaneList(LANE_COLLAPSE_KEY);
    var i = collapsed.indexOf(fid);
    if (i === -1) { collapsed.push(fid); lane.classList.add('collapsed'); }
    else { collapsed.splice(i, 1); lane.classList.remove('collapsed'); }
    _writeLaneList(LANE_COLLAPSE_KEY, collapsed);
}

// 顺序回填：按 localStorage 的 flow_id 数组 appendChild 重排 DOM（未登记的流程追加到末尾）。
// 卡 277：幂等守卫——当前 DOM 顺序与目标顺序一致时跳过 appendChild，
// 消除导航/historyRestore 每次重排造成的闪烁与「跳到最底部」（步骤 1/4 根因）。
function applyLaneOrder() {
    var board = document.getElementById('kanban-board');
    if (!board) return;
    var order = _readLaneList(LANE_ORDER_KEY);
    if (!order.length) return;
    var lanes = Array.prototype.slice.call(board.querySelectorAll('.kanban-lane'));
    var current = lanes.map(function(l) { return l.getAttribute('data-flow-id') || ''; });
    // 目标顺序 = 已登记且 DOM 中存在的 flow_id（按存储顺序）+ 未登记流程（保持原相对顺序追加末尾）
    var registered = order.filter(function(fid) { return current.indexOf(fid) !== -1; });
    var target = registered.slice();
    current.forEach(function(fid) {
        if (registered.indexOf(fid) === -1) target.push(fid);
    });
    if (current.join('|') === target.join('|')) return;
    target.forEach(function(fid) {
        var lane = board.querySelector('.kanban-lane[data-flow-id="' + fid + '"]');
        if (lane) board.appendChild(lane);
    });
}

// 拖动结束：读取 DOM 实际顺序持久化；仅前端，不请求后端。
// 卡 277：写前校验——flow_id 须非空、无重复且数量与 DOM 泳道全集一致，
// 否则拒绝写入，避免拖拽中间态把错误顺序持久化（步骤 1 根因）。
function saveLaneOrder() {
    var board = document.getElementById('kanban-board');
    if (!board) return;
    var order = Array.prototype.map.call(
        board.querySelectorAll('.kanban-lane'),
        function(l) { return l.getAttribute('data-flow-id') || ''; });
    if (!order.length || order.some(function(id) { return !id; })) return;
    if (new Set(order).size !== order.length) return;
    _writeLaneList(LANE_ORDER_KEY, order);
}

// 泳道排序 Sortable：手柄限定泳道头，折叠按钮排除在外。
// 卡 277：ghostClass/dragClass 与 components.css 的 .kanban-lane.sortable-ghost/.sortable-drag
// 对齐（原自定义 kanban-lane-ghost 类名无对应 CSS，残留态无视觉兜底）；
// 加 onMove 守卫排除卡片拖拽源，隔离两层 Sortable。
function initLaneSort() {
    var board = document.getElementById('kanban-board');
    if (!board || typeof Sortable === 'undefined') return;
    Sortable.create(board, {
        draggable: '.kanban-lane',
        handle: '.kanban-lane-header',
        filter: '.kanban-lane-toggle',
        animation: 150,
        ghostClass: 'sortable-ghost',
        dragClass: 'sortable-drag',
        // 卡 277：仅泳道拖拽源（.kanban-lane）允许触发泳道排序；
        // 卡片（.kanban-card）拖拽冒泡到此须拒绝，避免两层 Sortable 互相触发。
        onMove: function(evt) {
            var dragged = evt.draggedContext && evt.draggedContext.element;
            if (dragged && dragged.classList && dragged.classList.contains('kanban-card')) {
                return false;
            }
            return true;
        },
        onEnd: function() {
            _clearKanbanDragState();
            saveLaneOrder();
        }
    });
}

function kanbanPageInit() {
    applyLaneOrder();      // 先重排泳道，再初始化卡片拖拽
    applyLaneCollapse();   // 折叠态回填
    initKanban();
    initKanbanFilter();
    initLaneSort();
}

/* ═══════════════════════════════════════════════════════════
   卡 244：orders/list.html 内联脚本迁入（纯移动）
   ═══════════════════════════════════════════════════════════ */
/* Spec 60：筛选工作区——常用即时、高级手动；所有显式动作共用同一 HTMX 表单。 */
function syncAdvancedFilterToggle() {
    var panel = document.getElementById('advanced-filters');
    var toggle = document.getElementById('advanced-filter-toggle');
    if (panel && toggle) toggle.setAttribute('aria-expanded', panel.open ? 'true' : 'false');
}

function toggleAdvancedFilters() {
    var panel = document.getElementById('advanced-filters');
    if (!panel) return;
    panel.open = !panel.open;
    syncAdvancedFilterToggle();
}

function syncAdvancedFilterCount() {
    var panel = document.getElementById('advanced-filters');
    var badge = document.getElementById('advanced-filter-count');
    if (!panel || !badge) return 0;
    var count = 0;
    panel.querySelectorAll('[name]').forEach(function(el) {
        if (el.value !== '') count += 1;  // '0'（否）是有效条件，不能用 truthy/falsy 判断
    });
    badge.textContent = String(count);
    badge.hidden = count === 0;
    return count;
}

// Spec 61 卡 259：翻页提交需保留目标页码；标志只在本次 submit 链路内有效。
var __orderFilterKeepPage = false;

// 历史恢复会复用带绑定标记的 DOM，元素级监听可能失效；页码重置挂在稳定的 document 上。
function resetOrderFilterPageOnPrimary(event) {
    var target = event && event.target;
    if (!target || !target.classList || !target.classList.contains('filter-primary')) return;
    if (__orderFilterKeepPage) return;
    var form = document.getElementById('order-filter-form');
    if (!form) return;
    var page = form.querySelector('[name="page"]');
    if (page) page.value = '1';
}

function prepareOrderFilterSubmit(event) {
    var keepPage = __orderFilterKeepPage === true;
    if (event) __orderFilterKeepPage = false;
    var form = document.getElementById('order-filter-form');
    if (!form) return;
    var page = form.querySelector('[name="page"]');
    if (!keepPage && page) page.value = '1';
    syncAdvancedFilterCount();
}

function submitOrderFilters(options) {
    var form = document.getElementById('order-filter-form');
    if (!form) return false;
    __orderFilterKeepPage = !!(options && options.keepPage);
    prepareOrderFilterSubmit();
    try {
        if (form.requestSubmit) {
            form.requestSubmit();
        } else {
            form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
        }
    } finally {
        __orderFilterKeepPage = false;
    }
    return false;
}

function resetAdvancedFilters() {
    var panel = document.getElementById('advanced-filters');
    if (!panel) return;
    panel.querySelectorAll('[name]').forEach(function(el) { el.value = ''; });
    submitOrderFilters();
}

// ── 分页导航 ──
function goPage(n) {
    // Spec 61 卡 259：翻页走同一 HTMX 表单，避免整页 View Transition。
    var form = document.getElementById('order-filter-form');
    if (!form) return false;
    var page = form.querySelector('[name="page"]');
    if (page) page.value = String(n);
    submitOrderFilters({ keepPage: true });
    return false;
}

/* ── P13b G3：表头三态排序（默认 → 升序 → 降序 → 默认） ── */
function toggleSort(key) {
    var sortInput = document.querySelector('[name="sort"]');
    var dirInput = document.querySelector('[name="dir"]');
    if (!sortInput || !dirInput) return;
    if (sortInput.value !== key) {
        sortInput.value = key;
        dirInput.value = 'asc';
    } else if (dirInput.value === 'asc') {
        dirInput.value = 'desc';
    } else {
        sortInput.value = '';
        dirInput.value = '';
    }
    // 更新表头箭头
    document.querySelectorAll('.sortable-th').forEach(function(th) {
        var k = th.getAttribute('data-sort');
        var arrow = th.querySelector('.sort-arrow');
        th.classList.remove('sorted-asc', 'sorted-desc');
        if (k && k === sortInput.value && sortInput.value) {
            th.classList.add(dirInput.value === 'asc' ? 'sorted-asc' : 'sorted-desc');
            if (arrow) arrow.textContent = dirInput.value === 'asc' ? '↑' : '↓';
        } else if (arrow) {
            arrow.textContent = '';
        }
    });
    // Spec 60：隐藏排序控件不是 primary 触发源，排序后显式提交同一表单。
    submitOrderFilters();
}
function goPerPage(n) {
    // Spec 61 卡 259：每页条数同样局部提交，并回第 1 页。
    var form = document.getElementById('order-filter-form');
    if (!form) return;
    var perPage = form.querySelector('[name="per_page"]');
    if (perPage) perPage.value = String(n);
    submitOrderFilters();
}

/* 一键清空：统一实现（卡 244）。按页面形态分发——
   日历页 #calendar-filter-form（保留 color/show_archived）
   列表页 .filter-bar（保留 archived/sort/dir/page/per_page）
   合并自 orders/list.html 与 calendar.js 两版，消除跨模块同名覆盖。 */
window.clearAllFilters = function() {
    var calForm = document.getElementById('calendar-filter-form');
    if (calForm) {
        var keep = { color: 1, show_archived: 1 };
        Array.prototype.forEach.call(calForm.querySelectorAll('input, select'), function(el) {
            if (!el.name || keep[el.name]) return;
            if (el.type === 'checkbox') { el.checked = false; } else { el.value = ''; }
        });
        calForm.dispatchEvent(new Event('change', { bubbles: true }));
        return;
    }
    var listForm = document.querySelector('.filter-bar');
    if (!listForm) return;
    var reserved = { archived: 1, sort: 1, dir: 1, page: 1, per_page: 1 };
    Array.prototype.forEach.call(listForm.elements, function(el) {
        if (!el.name || reserved[el.name]) return;
        el.value = '';
    });
    var pageEl = listForm.querySelector('[name="page"]');
    if (pageEl) pageEl.value = '1';
    submitOrderFilters();
};

// Spec 60 卡 258：历史缓存只恢复局部表格/chips 时，控件可能保留另一历史项的值。
// 页面初始化先从当前 URL 校准表单，再派生计数与展开状态；'0' 必须作为有效值保留。
function syncOrderFiltersFromUrl() {
    var form = document.getElementById('order-filter-form');
    if (!form) return;
    var params = new URL(window.location.href).searchParams;
    var reserved = { archived: 1, sort: 1, dir: 1, page: 1, per_page: 1 };
    form.querySelectorAll('[name]').forEach(function(el) {
        if (params.has(el.name) || !reserved[el.name]) {
            el.value = params.get(el.name) || '';
        }
    });
    var panel = document.getElementById('advanced-filters');
    var count = syncAdvancedFilterCount();
    if (panel) panel.open = count > 0;
    syncAdvancedFilterToggle();
}

function ordersListPageInit() {
    syncOrderFiltersFromUrl();

    // Spec 60：primary 事件先于 HTMX 冒泡到表单时回第 1 页；submit 用捕获阶段保证
    // 应用按钮与回车提交都在 HTMX 序列化前同步分页和高级计数。新表单每次导航只绑一次。
    // Spec 61 卡 259：document 级委托不受历史恢复/局部交换影响，保证从第 N 页改筛选必回第 1 页。
    onceBind(document, 'input', 'orders-filter-primary-reset-input', resetOrderFilterPageOnPrimary);
    onceBind(document, 'change', 'orders-filter-primary-reset-change', resetOrderFilterPageOnPrimary);
    var filterForm = document.getElementById('order-filter-form');
    if (filterForm && !filterForm.dataset.spec60Bound) {
        filterForm.dataset.spec60Bound = '1';
        filterForm.querySelectorAll('.filter-primary').forEach(function(el) {
            function resetPage() {
                var page = filterForm.querySelector('[name="page"]');
                if (page) page.value = '1';
            }
            el.addEventListener('input', resetPage);
            el.addEventListener('change', resetPage);
        });
        filterForm.addEventListener('submit', prepareOrderFilterSubmit, true);
        var advancedPanel = document.getElementById('advanced-filters');
        if (advancedPanel) advancedPanel.addEventListener('toggle', syncAdvancedFilterToggle);
    }
    syncAdvancedFilterCount();
    syncAdvancedFilterToggle();

    // 卡 156：Set 挂 window——boosted 导航重执行本脚本时新建；onceBind 的 afterSwap 处理器动态取最新 Set
    window.__orderListSelected = new Set();
    var selectedIds = window.__orderListSelected;

    window.toggleAll = function(el) {
        document.querySelectorAll('.order-checkbox').forEach(function(cb) { cb.checked = el.checked; });
        updateSel();
    };

    window.toggleOne = function(cb, orderId) {
        if (cb.checked) selectedIds.add(orderId);
        else selectedIds.delete(orderId);
        updateSel();
    };

    function updateSel() {
        selectedIds.clear();
        document.querySelectorAll('.order-checkbox:checked').forEach(function(cb) {
            selectedIds.add(parseInt(cb.dataset.id));
        });
        var c = selectedIds.size;
        document.getElementById('batch-count').textContent = c;
        document.getElementById('batch-bar').style.display = c > 0 ? '' : 'none';
        document.getElementById('select-all').checked = c > 0 && c === document.querySelectorAll('.order-checkbox').length;
    }

    window.clearSelection = function() {
        document.querySelectorAll('.order-checkbox').forEach(function(cb) { cb.checked = false; });
        document.getElementById('select-all').checked = false;
        updateSel();
        // 清除按钮选中
        document.querySelectorAll('.batch-btn.active').forEach(function(b) { b.classList.remove('active'); });
        document.getElementById('batch-action').value = '';
    };

    window.pickBatchAction = function(btn) {
        // 如果已经选中，点击取消选中
        if (btn.classList.contains('active')) {
            btn.classList.remove('active');
            document.getElementById('batch-action').value = '';
            return;
        }
        // 取消同组其他按钮的选中状态
        var group = btn.closest('.batch-group-btns');
        if (group) {
            group.querySelectorAll('.batch-btn').forEach(function(b) { b.classList.remove('active'); });
        }
        btn.classList.add('active');
        document.getElementById('batch-action').value = btn.dataset.action;
    };

    window.doBatchAction = function() {
        var actionVal = document.getElementById('batch-action').value;
        if (!actionVal || selectedIds.size === 0) return;
        var parts = actionVal.split(':');
        var action = parts[0], value = parts.slice(1).join(':');
        var activeBtn = document.querySelector('.batch-btn.active');
        var label = activeBtn ? activeBtn.textContent : action;
        var msg = '确定批量：' + label + '（' + selectedIds.size + ' 条）？';
        if (action === 'flow' && value === '__default__') {
            // 卡 270：改回默认流程会清空本单流程快照
            msg = '确定把这 ' + selectedIds.size + ' 条订单改回「默认流程」？\n\n'
                + '· 将清除这些订单的流程快照，按默认流程展示；\n'
                + '· 当前阶段若不在默认流程中，会重置为「待开始」；\n'
                + '· 退单状态的订单保持退单。';
        } else if (action === 'flow') {
            // 卡 268 F4：切流程会重写本单阶段快照，说明阶段可能被重置，避免用户误判
            msg = '确定把这 ' + selectedIds.size + ' 条订单切换到流程「' + label + '」？\n\n'
                + '· 若订单当前阶段在新流程中，阶段保持不变；\n'
                + '· 若不在新流程中，阶段将重置为「待开始」；\n'
                + '· 退单状态的订单保持退单。';
        }
        if (!confirm(msg)) return;

        var ids = Array.from(selectedIds);
        var fd = new FormData();
        fd.append('ids', ids.join(','));
        fd.append('action', action);
        fd.append('value', value);

        var btn = document.querySelector('#batch-bar .btn-primary');
        btn.textContent = '处理中...'; btn.disabled = true;

        dirtyFetch('/orders/batch', { method: 'POST', body: fd })
            .then(function(r) { return r.json(); })
            .then(function(r) {
                btn.textContent = '执行'; btn.disabled = false;
                if (r.success) {
                    var msg = '已更新 ' + r.count + ' 条';
                    // 卡 268 F4：切流程可能有阶段被重置，优先显示带重置数的提示
                    if (r.warning) {
                        showToast(r.warning, 'warning');
                    } else if (r.skipped) {
                        msg += '，' + r.skipped + ' 单因流程中无该阶段已跳过';
                        showToast(msg, 'warning');
                    } else {
                        showToast(msg, 'success');
                    }
                    refreshTable();
                } else {
                    showToast(r.error || '失败', 'error');
                }
            })
            .catch(function() {
                btn.textContent = '执行'; btn.disabled = false;
                showToast('网络错误', 'error');
            });
    };

    // Spec 50 卡 233（§3.4）：refreshTable 由当前 URL query string 派生（D6 单一真源；
    // 表单 hx-push-url 已保证 URL == 当前生效筛选），删除 page 回第 1 页，per_page/sort/dir 保留。
    function refreshTable() {
        var u = new URL(window.location.href);
        u.searchParams.delete('page');
        htmx.ajax('GET', '/api/orders?' + u.searchParams.toString(), { target: '#order-table-body' });
    }

    // Spec 50 卡 233 + Spec 60：chips 单清后显式提交，避免高级控件不再自动 change 后失效。
    onceBind(document, 'click', 'orders-list-clear-filter-chip', function(e) {
        var btn = e.target.closest('[data-clear-key]');
        if (btn) clearFilterKey(btn.getAttribute('data-clear-key'));
    });
    function clearFilterKey(key) {
        var form = document.querySelector('.filter-bar');
        if (!form) return;
        var el = form.querySelector('[name="' + key + '"]');
        if (el) {
            el.value = '';
            submitOrderFilters();
        }
    }
    // 一键清空：清空全部筛选控件（保留 archived/sort/dir/page/per_page），page 回 1
    

    // HTMX refresh: 表格被替换后（筛选或批量操作后），完整重置选择状态
    // （onceBind：boosted 导航重执行本脚本时防重复挂载；卡 156：历史恢复的 afterSwap 无 target，须守卫）
    onceBind(document, 'htmx:afterSwap', 'orders-list-reset-selection', function(evt) {
        if (evt.detail && evt.detail.target && evt.detail.target.id === 'order-table-body') {
            window.__orderListSelected.clear();
            var bar = document.getElementById('batch-bar');
            if (bar) bar.style.display = 'none';
            var cnt = document.getElementById('batch-count');
            if (cnt) cnt.textContent = '0';
            var act = document.getElementById('batch-action');
            if (act) act.value = '';
            document.querySelectorAll('.batch-btn.active').forEach(function(b) { b.classList.remove('active'); });
            var sa = document.getElementById('select-all');
            if (sa) sa.checked = false;
        }
    });

    // Spec 84：列表页「数据检查」入口红点角标（懒加载；仅硬错误显红+数字）
    initHealthBadge();

}

function initHealthBadge() {
    var badge = document.getElementById('health-badge');
    if (!badge) return;
    fetch('/api/orders/health/count')
        .then(function (r) { return r.json(); })
        .then(function (d) {
            if (!d || !d.success || !d.hard_count) { badge.hidden = true; return; }
            badge.hidden = false;
            badge.textContent = d.hard_count;
        })
        .catch(function () { badge.hidden = true; });
}

/* ═══════════════════════════════════════════════════════════
   Spec 58 阶段 2：回收站（templates/orders/recycle_bin.html +
   orders/detail.html 回收站提示条）。
   单条恢复 restoreOrder 为顶层函数（详情页提示条也调用，不依赖页面 init）；
   批量恢复走 recycleBinPageInit（仅回收站页挂载选择态）。
   写操作统一走 dirtyFetch（跨页 bfcache 失效）；成功后整页刷新。
   ═══════════════════════════════════════════════════════════ */
window.restoreOrder = function (orderId) {
    if (!confirm('恢复订单 #' + orderId + '？恢复后该单重新计入列表、统计与客户历史。')) return;
    dirtyFetch('/orders/' + orderId + '/restore', { method: 'POST' })
        .then(function (r) { return r.json(); })
        .then(function (r) {
            if (r && r.success) {
                showToast('订单 #' + orderId + ' 已恢复', 'success');
                location.reload();
            } else {
                showToast((r && r.error) || '恢复失败', 'error');
            }
        })
        .catch(function () { showToast('网络错误', 'error'); });
};

function recycleBinPageInit() {
    // 卡 156 同式：Set 挂 window——boosted 导航重执行本脚本时新建
    window.__rbSelected = new Set();
    var selectedIds = window.__rbSelected;

    window.toggleAllRb = function (el) {
        document.querySelectorAll('.rb-checkbox').forEach(function (cb) { cb.checked = el.checked; });
        updateRbSel();
    };

    window.toggleOneRb = function (cb, orderId) {
        if (cb.checked) selectedIds.add(orderId);
        else selectedIds.delete(orderId);
        updateRbSel();
    };

    function updateRbSel() {
        selectedIds.clear();
        document.querySelectorAll('.rb-checkbox:checked').forEach(function (cb) {
            selectedIds.add(parseInt(cb.dataset.id));
        });
        var c = selectedIds.size;
        document.getElementById('rb-batch-count').textContent = c;
        document.getElementById('rb-batch-bar').style.display = c > 0 ? '' : 'none';
        var all = document.querySelectorAll('.rb-checkbox');
        document.getElementById('rb-select-all').checked = c > 0 && c === all.length;
    }

    window.clearRbSelection = function () {
        document.querySelectorAll('.rb-checkbox').forEach(function (cb) { cb.checked = false; });
        document.getElementById('rb-select-all').checked = false;
        updateRbSel();
    };

    window.doBatchRestore = function () {
        if (selectedIds.size === 0) return;
        if (!confirm('确定恢复所选 ' + selectedIds.size + ' 条订单？恢复后重新计入列表、统计与客户历史。')) return;
        var fd = new FormData();
        fd.append('ids', Array.from(selectedIds).join(','));
        dirtyFetch('/orders/recycle-bin/restore', { method: 'POST', body: fd })
            .then(function (r) { return r.json(); })
            .then(function (r) {
                if (r && r.success) {
                    showToast('已恢复 ' + r.count + ' 条', 'success');
                    location.reload();
                } else {
                    showToast((r && r.error) || '恢复失败', 'error');
                }
            })
            .catch(function () { showToast('网络错误', 'error'); });
    };

    window.doBatchPurge = function () {
        if (selectedIds.size === 0) return;
        if (!confirm('彻底删除所选 ' + selectedIds.size + ' 条订单？\n\n关联的收款流水、收款约定、费用调整、改期记录与图片将被一并物理清除，且无法恢复。')) return;
        var fd = new FormData();
        fd.append('ids', Array.from(selectedIds).join(','));
        dirtyFetch('/orders/recycle-bin/purge', { method: 'POST', body: fd })
            .then(function (r) { return r.json(); })
            .then(function (r) {
                if (r && r.success) {
                    showToast('已彻底删除 ' + r.count + ' 条', 'success');
                    location.reload();
                } else {
                    showToast((r && r.error) || '彻底删除失败', 'error');
                }
            })
            .catch(function () { showToast('网络错误', 'error'); });
    };
}

/* Spec 58 阶段 3：彻底删除（purge）——物理删除不可恢复，二次确认必做。
   顶层函数：与 restoreOrder 同型（入口仅回收站页 onclick，不依赖页面 init）。 */
window.purgeOrder = function (orderId) {
    if (!confirm('彻底删除订单 #' + orderId + '？\n\n关联的收款流水、收款约定、费用调整、改期记录与图片将被一并物理清除，且无法恢复。')) return;
    dirtyFetch('/orders/' + orderId + '/purge', { method: 'POST' })
        .then(function (r) { return r.json(); })
        .then(function (r) {
            if (r && r.success) {
                showToast('订单 #' + orderId + ' 已彻底删除', 'success');
                location.reload();
            } else {
                showToast((r && r.error) || '彻底删除失败', 'error');
            }
        })
        .catch(function () { showToast('网络错误', 'error'); });
};

/* ═══════════════════════════════════════════════════════════
   导入向导步骤状态（Spec 68 卡 290 模块 A）
   ═══════════════════════════════════════════════════════════ */

// 根据 #import-panel 内当前步骤内容，切换步骤条高亮 + 选文件区显隐。
// 步骤 2/3/4 的局部片段分别以 #import-step2 / #import-step3 / #import-step4 标识；
// 面板为空（初始/回到第 1 步）时恢复初始态。
function importWizardSync() {
    var panel = document.getElementById('import-panel');
    var steps = document.getElementById('import-steps');
    if (!steps) return;

    var upload = document.getElementById('import-upload');
    var step = 1;
    if (panel) {
        if (panel.querySelector('#import-step2')) step = 2;
        else if (panel.querySelector('#import-step3')) step = 3;
        else if (panel.querySelector('#import-step4')) step = 4;
    }

    // 选文件区：仅第 1 步显示
    if (upload) upload.style.display = (step === 1) ? '' : 'none';

    // 步骤条：< step 标记完成，== step 激活，其余恢复默认
    for (var i = 1; i <= 4; i++) {
        var el = document.getElementById('import-step-' + i);
        if (!el) continue;
        el.classList.remove('is-active', 'is-done');
        if (i < step) el.classList.add('is-done');
        else if (i === step) el.classList.add('is-active');
    }
}

// 导入页薄初始化（Spec 54：模板只留单薄调用，逻辑全部在此）。
// 关键：向导后三步经 htmx 局部替换 #import-panel（afterSwap），非整页 boosted 导航，
// 故须在 afterSwap 时也执行 importWizardSync；经 onceBind 挂 document 事件委托，
// 历史恢复复用带 dataset 标记的 DOM 时仍能刷新状态。
function importPageInit() {
    importWizardSync();
    importMappingMemorySync();
    onceBind(document, 'htmx:afterSwap', 'import-wizard-sync', function (evt) {
        var panel = document.getElementById('import-panel');
        // 仅当交换目标是导入面板时刷新；历史恢复等无 target 场景由整页 init 兜底
        if (evt.target && evt.target.id === 'import-panel') { importWizardSync(); importMappingMemorySync(); }
        else if (panel && panel.querySelector('#import-step2, #import-step3, #import-step4')) {
            importWizardSync();
            importMappingMemorySync();
        }
    });
    // 映射表单提交前把「表头签名 → 映射」写入 localStorage（Spec 68 卡 297）
    onceBind(document, 'htmx:beforeRequest', 'import-mapping-memory', function (evt) {
        importMappingMemorySave(evt);
    });
}

/* ═══════════════════════════════════════════════════════════
   映射记忆（Spec 68 卡 297，可裁剪）：记住「同一表头」的列→字段映射到
   浏览器 localStorage，再次导入同结构表格时自动回填。
   仅存浏览器本地（D11=B），不写库；清浏览器数据即复位。
   ═══════════════════════════════════════════════════════════ */

var IMPORT_MAPPING_LS_KEY = 'oimimo.importMapping';

// 表头签名：对列名内容（非顺序）归一化后排序拼接，命中时对列顺序不敏感。
function importHeaderSignature(headers) {
    if (!Array.isArray(headers)) return '';
    return headers.map(function (h) { return (h || '').trim(); })
        .filter(Boolean)
        .sort()
        .join('\u0001');
}

// 从映射表下拉框读取当前「列索引 → 字段」并写入 localStorage。
function importMappingMemorySave(evt) {
    var form = (evt && evt.target && evt.target.id === 'import-panel')
        ? evt.target.querySelector('form[data-headers]')
        : document.querySelector('#import-panel form[data-headers]');
    if (!form) return;
    var headers;
    try { headers = JSON.parse(form.getAttribute('data-headers') || '[]'); }
    catch (e) { return; }
    var sig = importHeaderSignature(headers);
    if (!sig) return;
    var mapping = {};
    form.querySelectorAll('select[name^="map_"]').forEach(function (sel) {
        var idx = sel.getAttribute('name').slice(4);
        mapping[idx] = sel.value;
    });
    try {
        var store = JSON.parse(localStorage.getItem(IMPORT_MAPPING_LS_KEY) || '{}');
        store[sig] = mapping;
        localStorage.setItem(IMPORT_MAPPING_LS_KEY, JSON.stringify(store));
    } catch (e) { /* localStorage 不可用时静默跳过（可裁剪增强，不影响导入） */ }
}

// 进入映射步骤时，若有命中签名的历史映射则回填各下拉框。
function importMappingMemorySync() {
    var form = document.querySelector('#import-panel form[data-headers]');
    if (!form) return;
    var headers;
    try { headers = JSON.parse(form.getAttribute('data-headers') || '[]'); }
    catch (e) { return; }
    var sig = importHeaderSignature(headers);
    if (!sig) return;
    var mapping = null;
    try {
        var store = JSON.parse(localStorage.getItem(IMPORT_MAPPING_LS_KEY) || '{}');
        mapping = store[sig] || null;
    } catch (e) { return; }
    if (!mapping) return;
    form.querySelectorAll('select[name^="map_"]').forEach(function (sel) {
        var idx = sel.getAttribute('name').slice(4);
        if (mapping[idx] !== undefined && mapping[idx]) {
            sel.value = mapping[idx];
        }
    });
}

window.importWizardSync = importWizardSync;
window.importPageInit = importPageInit;

/* ═══════════════════════════════════════════════════════
   Spec 84：订单体检 / 数据检查页
   - runOrderHealth()：POST /api/orders/health/check → 渲染分级结果
   - repairOrders()：只修「可自动修复」的硬错误 + 幽灵值，修复前二次确认
   - 修复回执展示快照路径，剩余人工项给出手动入口
   ═══════════════════════════════════════════════════════ */

var _healthReport = null;   // 最近一次检查结果（供修复时反查可修项）

// 硬错误 → 中文名（与后端 detail 互补，用于分组标题）
var HEALTH_HARD_LABELS = {
    inv_1: '金额不一致（应收净额）', inv_2: '金额不一致（收入）',
    inv_3: '超收', inv_4: '分期结算状态不符', inv_5: '归档缺完成时间',
    inv_6: '归档但未结清', inv_7: '交付状态未同步', inv_8: '约定缺流水',
    schema: '数据表不完整（需升级）'
};

// 软警告 → 中文名（界面只给用户看中文，英文 key 仅用于接口传参）
var HEALTH_SOFT_LABELS = {
    flow_duplicate_name: '流程重名',
    flow_orphan: '订单的流程已不存在',
    discount_rounding_drift: '折扣取整方式与当前默认不同',
    ghost_none: '填进了「None」',
    settled_no_payment: '已结算但没有到账流水',
    payment_mode_invalid: '收款方式记录异常',
    archived_stage_mismatch: '已归档但阶段没结束',
    completed_not_archived: '已完成但未归档',
    installment_settled_no_plans: '分期已结算却没有约定'
};

// 修复确认弹窗用的中文动作名（替代直接显示英文 key）
var HEALTH_FIX_LABELS = {
    inv_1: '重算应收净额', inv_2: '重算收入', inv_5: '补归档完成时间',
    inv_7: '同步交付状态', ghost_none: '清除误填的「None」',
    settled_no_payment: '补已结算订单的到账流水',
    payment_mode_invalid: '改正异常的收款方式'
};

function orderHealthPageInit() {
    // 空实现：交互由 runOrderHealth/repairOrders（window 暴露）驱动，无需额外挂载
}

function _esc(s) {
    var d = document.createElement('div');
    d.textContent = s == null ? '' : String(s);
    return d.innerHTML;
}

function runOrderHealth() {
    var btn = document.getElementById('health-run');
    var status = document.getElementById('health-status');
    if (btn) btn.disabled = true;
    if (status) status.textContent = '正在核对全部订单…（订单很多时可能要几秒）';

    fetch('/api/orders/health/check', { method: 'POST' })
        .then(function (r) { return r.json(); })
        .then(function (d) {
            if (!d.success) { if (status) status.textContent = '检查失败：' + (d.error || '未知错误'); return; }
            _healthReport = d.data;
            renderHealthReport(d.data);
            if (status) status.textContent = _healthSummary(d.data);
        })
        .catch(function () { if (status) status.textContent = '检查请求失败（网络或服务未就绪）'; })
        .finally(function () { if (btn) btn.disabled = false; });
}

function _healthSummary(rep) {
    var c = rep.counts;
    if (!c.hard_count && !c.soft_count) return '检查完成：未发现异常 ✓';
    return '检查完成：硬错误 ' + c.hard_count + ' 项、软警告 ' + c.soft_count + ' 项。';
}

function renderHealthReport(rep) {
    var result = document.getElementById('health-result');
    if (result) result.style.display = '';
    document.getElementById('health-hard-badge').textContent = rep.counts.hard_count;
    document.getElementById('health-soft-badge').textContent = rep.counts.soft_count;

    // 硬错误
    var hardBody = document.getElementById('health-hard-body');
    hardBody.innerHTML = _renderGroup(rep.hard, true);
    // 软警告
    var softBody = document.getElementById('health-soft-body');
    softBody.innerHTML = _renderGroup(rep.soft, false);

    // 软警告「忽略全部」按钮：有软警告时显示
    var ignoreBtn = document.getElementById('health-ignore-soft');
    if (ignoreBtn) ignoreBtn.style.display = rep.counts.soft_count > 0 ? '' : 'none';

    // 操作栏：只有存在「可自动修复」项才显示修复按钮
    var hasFixable = _collectFixable(rep).length > 0;
    document.getElementById('health-actions').style.display =
        (hasFixable || rep.counts.hard_count > 0) ? '' : 'none';
}

function ignoreSoftWarnings() {
    // Spec 84 §5：软警告可忽略，忽略状态仅本会话内存（不落库、不写值）
    var softCard = document.getElementById('health-soft-card');
    var ignoreBtn = document.getElementById('health-ignore-soft');
    if (softCard) softCard.style.display = 'none';
    if (ignoreBtn) ignoreBtn.style.display = 'none';
    showToast('已忽略全部软警告（本次页面内有效）', 'info');
}

function _renderGroup(groups, isHard) {
    var keys = Object.keys(groups || {});
    if (!keys.length) {
        return '<div style="padding:8px 0;color:var(--color-text-tertiary);font-size:0.85rem;">' +
            (isHard ? '未发现硬错误。' : '未发现软警告。') + '</div>';
    }
    var html = '';
    keys.forEach(function (key) {
        var items = groups[key] || [];
        var groupTitle = (isHard ? (HEALTH_HARD_LABELS[key] || key) : (HEALTH_SOFT_LABELS[key] || key));
        // 拆分成「订单级」（有 order_id）与「流程级/全局级」（无 order_id）两类
        var orderItems = items.filter(function (it) { return it.order_id != null; });
        var globalItems = items.filter(function (it) { return it.order_id == null; });

        // 全为全局级（如 flow_duplicate_name）→ 用提示框渲染，不用订单表格
        if (orderItems.length === 0 && globalItems.length > 0) {
            html += '<div style="margin-bottom:var(--space-md);">';
            html += '<div class="section-label-mb" style="margin-bottom:4px;">' +
                _esc(groupTitle) + '（' + items.length + '）</div>';
            globalItems.forEach(function (it) {
                var actionLink = it.action
                    ? ' <a href="' + _esc(it.action) + '" style="font-size:0.78rem;">去整理 →</a>' : '';
                html += '<div style="padding:8px 12px;background:var(--color-bg);border:1px solid var(--color-border);' +
                    'border-radius:var(--radius-sm);margin-bottom:6px;font-size:0.83rem;color:var(--color-text);">' +
                    _esc(it.detail || '') + actionLink + '</div>';
            });
            html += '</div>';
            return;
        }

        // 至少有订单级项 → 表格渲染（订单级 + 全局级混合时，全局级也放进表格但标注）
        html += '<div style="margin-bottom:var(--space-md);">';
        html += '<div style="display:flex;align-items:center;gap:8px;margin-bottom:4px;">' +
            '<span class="section-label-mb">' + _esc(groupTitle) + '（' + items.length + '）</span>';
        // Spec 85（卡 366）：软警告可自动组 → 专属「一键自动」按钮
        var _softFixable = !isHard && items.some(function (it) { return it && it.fixable && it.fix_key; });
        if (_softFixable) {
            var _btnLabel = key === 'settled_no_payment' ? '一键自动补流水' :
                            key === 'payment_mode_invalid' ? '一键自动改正' : '一键自动修复';
            html += '<button type="button" class="btn btn-secondary btn-sm" data-health-fix-key="' + _esc(key) + '" ' +
                'onclick="repairOrdersByKey(\'' + _esc(key) + '\',\'' + _btnLabel + '\')">' + _btnLabel + '</button>';
        }
        html += '</div>';
        html += '<table style="width:100%;font-size:0.82rem;">';
        html += '<thead><tr>' +
            '<th style="width:64px;">#</th><th>项目</th><th>问题</th>' +
            '<th style="width:90px;">处理</th></tr></thead><tbody>';
        items.forEach(function (it) {
            var fixTag = it.fixable
                ? '<span class="badge badge-success" title="可自动修复">可自动</span>'
                : '<span class="badge" title="需人工处理">人工</span>';
            var orderCell = it.order_id != null
                ? '<a href="/orders/' + it.order_id + '">#' + it.order_id + '</a>' : '—';
            var projectCell = it.project_name
                ? '<a href="/orders/' + it.order_id + '">' + _esc(it.project_name) + '</a>' : '—';
            var detailCell = _esc(it.detail || '') +
                (it.action ? ' <a href="' + _esc(it.action) + '" style="font-size:0.78rem;">去整理 →</a>' : '');
            html += '<tr>' +
                '<td>' + orderCell + '</td>' +
                '<td>' + projectCell + '</td>' +
                '<td style="color:var(--color-text-secondary);">' + detailCell + '</td>' +
                '<td>' + fixTag + '</td></tr>';
        });
        html += '</tbody></table></div>';
    });
    return html;
}

function _collectFixable(rep) {
    // 收集所有 fixable=true 的 fix_key（硬错误 + 软警告）
    var keys = new Set();
    Object.keys(rep.hard || {}).forEach(function (k) {
        (rep.hard[k] || []).forEach(function (it) {
            if (it.fixable && it.fix_key) keys.add(it.fix_key);
        });
    });
    // ghost_none 可自动（fix_key = ghost_none）
    if ((rep.soft && rep.soft.ghost_none && rep.soft.ghost_none.length)) {
        keys.add('ghost_none');
    }
    // Spec 85（卡 366）：软警告里也带 fixable/fix_key（settled_no_payment / payment_mode_invalid）
    Object.keys(rep.soft || {}).forEach(function (k) {
        (rep.soft[k] || []).forEach(function (it) {
            if (it && it.fixable && it.fix_key) keys.add(it.fix_key);
        });
    });
    return Array.from(keys);
}

function repairOrders() {
    if (!_healthReport) return;
    var fixKeys = _collectFixable(_healthReport);
    if (!fixKeys.length) { showToast('没有可自动修复的项', 'info'); return; }
    var hardCount = _healthReport.counts.hard_count;
    var fixNames = fixKeys.map(function (k) { return HEALTH_FIX_LABELS[k] || k; });
    var msg = '将自动修复以下内容：\n' + fixNames.map(function (n) { return '· ' + n; }).join('\n') +
        '\n（共发现 ' + hardCount + ' 项问题，只处理能自动修的；不改你的备注、约定和已记的流水）\n\n' +
        '修复前会自动备份，可恢复。是否继续？';
    if (!window.confirm(msg)) return;

    var feedback = document.getElementById('health-repair-feedback');
    if (feedback) feedback.textContent = '正在修复…';
    fetch('/api/orders/health/repair', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ fix_keys: fixKeys, order_ids: null })
    })
        .then(function (r) { return r.json(); })
        .then(function (d) {
            if (!d.success) {
                if (feedback) feedback.textContent = '修复失败：' + (d.error || '未知错误');
                showToast('修复失败：' + (d.error || '未知错误'), 'error');
                return;
            }
            var rep = d.data;
            var txt = '已修复 ' + rep.fixed + ' 项' +
                (rep.failed && rep.failed.length ? ('，失败 ' + rep.failed.length + ' 项') : '') +
                '；改动前的备份已自动保存';
            if (feedback) feedback.textContent = txt;
            showToast('已修复 ' + rep.fixed + ' 项', 'success');
            // 修复后重新检查，展示归零结果
            runOrderHealth();
        })
        .catch(function () {
            if (feedback) feedback.textContent = '修复请求失败';
            showToast('修复请求失败', 'error');
        });
}

// Spec 85（卡 366）：按软警告 key 一键修复（settled_no_payment / payment_mode_invalid 等）
function repairOrdersByKey(fixKey, label) {
    if (!_healthReport) return;
    var items = ((_healthReport.soft || {})[fixKey] || []);
    if (!items.length) { showToast('没有可修复的项', 'info'); return; }
    var msg = '「' + (label || HEALTH_SOFT_LABELS[fixKey] || '修复') + '」共 ' + items.length + ' 单，全部自动修复？\n' +
        '（只处理这一组订单；修复前自动备份，可恢复）';
    if (!window.confirm(msg)) return;
    var feedback = document.getElementById('health-repair-feedback');
    if (feedback) feedback.textContent = '正在修复…';
    fetch('/api/orders/health/repair', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ fix_keys: [fixKey], order_ids: null })
    })
        .then(function (r) { return r.json(); })
        .then(function (d) {
            if (!d.success) {
                if (feedback) feedback.textContent = '修复失败：' + (d.error || '未知错误');
                showToast('修复失败：' + (d.error || '未知错误'), 'error');
                return;
            }
            var rep = d.data;
            if (feedback) feedback.textContent = '已修复 ' + rep.fixed + ' 项' +
                (rep.failed && rep.failed.length ? ('，失败 ' + rep.failed.length + ' 项') : '');
            showToast('已修复 ' + rep.fixed + ' 项', 'success');
            runOrderHealth();
        })
        .catch(function () {
            if (feedback) feedback.textContent = '修复请求失败';
            showToast('修复请求失败', 'error');
        });
}

window.runOrderHealth = runOrderHealth;
window.repairOrders = repairOrders;
window.repairOrdersByKey = repairOrdersByKey;
window.ignoreSoftWarnings = ignoreSoftWarnings;
window.orderHealthPageInit = orderHealthPageInit;
