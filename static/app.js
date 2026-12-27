/**
 * oimimo scheduler — app.js（Spec 54 卡 242 拆分后：初始化 + 事件总线）
 * 职责：生命周期骨架（runPageInit 三路径统一入口 / 快捷键分发 IIFE）、
 *       侧边栏 active 同步、脏表单导航拦截、会话级一次性初始化。
 * 说明：业务逻辑已按域迁至 static/js/{core,orders,stats,settings,tools,gallery,calendar}.js；
 *       onceBind 已迁 core.js（卡 244：模块顶层调用需要其在先加载）；
 *       本文件顶层可执行代码不得调用其他模块函数（调用仅出现在事件回调内，运行时解析）。
 * 加载顺序最后（base.html head）。
 */

/* ═══════════════════════════════════════════════════════════
   P18-F4.4：全局快捷键统一分发器
   功能集固定（见后端 DEFAULT_SHORTCUTS），按键由 window.__SHORTCUTS 提供（用户可自定义）。
   支持组合键（Ctrl+N / Escape）与 g 前缀序列（g h）。既有各浮层 Escape 关闭逻辑保留。
   ═══════════════════════════════════════════════════════════ */
(function () {
    var NAV_URLS = {
        nav_home: '/', nav_income: '/income', nav_calendar: '/calendar',
        nav_orders: '/orders', nav_kanban: '/orders/kanban',
        nav_customers: '/customers', nav_gallery: '/gallery', nav_settings: '/settings'
    };

    // 构建：组合键映射 combo->func；序列映射 "g x"->func
    // 卡 156：app.js 已移入 head，执行时 window.__SHORTCUTS（base.html body 尾部内联脚本）
    // 尚未定义——改为首次按键惰性构建；runPageInit 每次页面初始化时重置缓存，
    // 保证设置页修改快捷键后（boosted 导航重渲染 __SHORTCUTS）立即生效
    var comboMap = null, seqMap = null;
    function ensureMaps() {
        if (comboMap) return;
        comboMap = {}; seqMap = {};
        var SC = window.__SHORTCUTS || {};
        Object.keys(SC).forEach(function (func) {
            var v = String(SC[func] || '').trim().toLowerCase().replace(/\s+/g, ' ');
            if (!v) return;
            if (v.indexOf(' ') !== -1) seqMap[v] = func;
            else comboMap[v] = func;
        });
    }
    window.__resetShortcutMaps = function() { comboMap = null; seqMap = null; };

    function eventCombo(e) {
        var parts = [];
        if (e.ctrlKey) parts.push('ctrl');
        if (e.altKey) parts.push('alt');
        if (e.shiftKey) parts.push('shift');
        if (e.metaKey) parts.push('meta');
        var k = e.key === ' ' ? 'space' : String(e.key).toLowerCase();
        parts.push(k);
        return parts.join('+');
    }

    function inEditable(e) {
        var t = e.target;
        if (!t) return false;
        var tag = (t.tagName || '').toLowerCase();
        return tag === 'input' || tag === 'textarea' || tag === 'select' || t.isContentEditable;
    }

    function closeAnyOverlay() {
        var cm = document.getElementById('center-modal');
        if (cm && !cm.classList.contains('hidden')) { if (typeof closeCenterModal === 'function') closeCenterModal(); return; }
        // Spec 73：抽屉已移除（原 #edit-drawer 已删），编辑弹窗走 #center-modal（上面已处理）
        var rc = document.getElementById('receipt-modal');
        if (rc && !rc.classList.contains('hidden')) { if (typeof closeReceipt === 'function') closeReceipt(); return; }
    }

    function runAction(func) {
        switch (func) {
            case 'new_order':
                if (typeof openCenterModal === 'function') openCenterModal();
                break;
            case 'focus_search':
                var s = document.querySelector('input[type="search"], input[name="search"]');
                if (s) s.focus();
                break;
            case 'toggle_sidebar':
                if (typeof toggleSidebar === 'function') toggleSidebar();
                break;
            case 'save_settings':
                // #48：仅设置页存在 #settings-form 时生效；用 requestSubmit 触发 submit 事件（快捷键序列化依赖它）
                var sf = document.getElementById('settings-form');
                if (sf) { sf.requestSubmit ? sf.requestSubmit() : sf.submit(); }
                break;
            default:
                if (NAV_URLS[func]) window.location.href = NAV_URLS[func];
        }
    }

    var pendingPrefix = null, pendingAt = 0;

    document.addEventListener('keydown', function (e) {
        ensureMaps();
        var combo = eventCombo(e);
        // close/关闭浮层：即使在输入框也允许（既有各浮层 Escape 处理器仍会各自兜底）
        // 并排模式（小票左 + 速览右）下，本轮 Esc 已被 core.js 处理（只关速览、保留小票）→ 不再连带关小票
        if (comboMap[combo] === 'close') { if (e.__receiptEscHandled) return; closeAnyOverlay(); return; }
        // #48：保存全部（Ctrl+S）在输入框内也允许触发（设置页/编辑订单页多为输入框聚集态），并拦截浏览器默认保存
        if (comboMap[combo] === 'save_settings') {
            if (document.getElementById('settings-form')) { e.preventDefault(); runAction('save_settings'); return; }
            // 订单编辑表单（全页 / 模态框 / 抽屉）：Ctrl+S 提交表单
            var orderForm = document.getElementById('order-form') || document.getElementById('order-form-modal');
            if (!orderForm) {
                // Spec 73：编辑弹窗（原抽屉）通过 HTMX 注入 #center-modal-body；兜底找其内表单
                var cmBody = document.getElementById('center-modal-body');
                if (cmBody) orderForm = cmBody.querySelector('form[method="POST"]');
            }
            if (orderForm) { e.preventDefault(); orderForm.requestSubmit ? orderForm.requestSubmit() : orderForm.submit(); }
            return;
        }
        if (inEditable(e)) return;

        // g 前缀序列的第二键
        if (pendingPrefix) {
            var seqKey = pendingPrefix + ' ' + String(e.key).toLowerCase();
            pendingPrefix = null;
            if (seqMap[seqKey]) { e.preventDefault(); runAction(seqMap[seqKey]); return; }
        }
        // 若此键是某序列的前缀（无修饰键时），进入等待态
        var lower = String(e.key).toLowerCase();
        var isPrefix = !e.ctrlKey && !e.altKey && !e.metaKey &&
            Object.keys(seqMap).some(function (s) { return s.split(' ')[0] === lower; });
        if (isPrefix) {
            pendingPrefix = lower;
            pendingAt = Date.now();
            setTimeout(function () { if (Date.now() - pendingAt >= 700) pendingPrefix = null; }, 800);
            return;
        }
        // 组合键
        var func = comboMap[combo];
        if (func && func !== 'close') { e.preventDefault(); runAction(func); }
    });
})();


/* ═══════════════════════════════════════════════════════════
   卡 156：hx-boost 局部导航支持
   1. runPageInit——页面初始化统一入口（整页加载与 boosted 导航共用）
   2. updateSidebarActive——hx-preserve 保留旧侧边栏 HTML，active 高亮须手动更新
   3. 脏表单导航拦截——POST 表单未保存修改时 boosted 导航 confirm
   ═══════════════════════════════════════════════════════════ */

// ── 缺陷修复（Spec 80 卡 357）：htmx boosted 导航后清理跨页残留的弹层/并排态 ──
// hx-boost 只替换 <main> 内容，body 不重建 → body.receipt-paired 及 #receipt-modal
// / #center-modal（均在 main 之外）会残留到新页面：到新页面点统计卡开小票，小票带着
// 并排样式（透明底、贴左上、pointer-events:none）而不是全屏遮罩 → 即用户截图的现象。
function closeOverlaysOnNavigate() {
    if (!document.body) return;
    if (document.body.classList.contains('receipt-paired')) {
        document.body.classList.remove('receipt-paired');
    }
    var rm = document.getElementById('receipt-modal');
    if (rm) rm.classList.add('hidden');
    var rb = document.getElementById('receipt-body');
    if (rb) {
        var act = rb.querySelectorAll('.receipt-row.is-active');
        for (var i = 0; i < act.length; i++) act[i].classList.remove('is-active');
    }
    var cm = document.getElementById('center-modal');
    if (cm) cm.classList.add('hidden');
    var cf = document.getElementById('center-modal-footer');
    if (cf) { cf.innerHTML = ''; cf.classList.add('hidden'); }
    var ca = document.getElementById('center-modal-actions');
    if (ca) ca.innerHTML = '';
}

// 页面初始化统一入口：模板内联脚本定义 window.__pageInit，本函数在整页加载
// （DOMContentLoaded）与 boosted 导航（htmx:afterSettle，此时新内联脚本已执行）
// 两路径统一触发。
function runPageInit() {
    // 换页即清理残留弹层（整页首次加载时本为空操作）
    closeOverlaysOnNavigate();
    updateSidebarActive();
    initImageUpload();                        // 幂等（zone.dataset.bound 守卫），无上传区页面直接 return
    var path = window.location.pathname;
    if (path === '/income' && typeof initIncomeLayout === 'function') initIncomeLayout();
    // 设置页备份列表：app.js 移入 head 后顶层执行时 DOM 未就绪（恒「加载中…」），
    // 改挂统一初始化入口，整页加载与 boosted 导航双路径覆盖
    if (document.getElementById('backup-list')) loadBackupList();
    if (typeof initModuleCustomizer === 'function') initModuleCustomizer(path);
    // 快捷键缓存重置：设置页保存后（boosted 导航重渲染 __SHORTCUTS）下次按键重建
    if (window.__resetShortcutMaps) window.__resetShortcutMaps();
    // Spec 44：订单/模板表单统一行为（日期切换/交付天数/收款提示/财务试算，幂等）
    initOrderFormBehaviors();
    // 问号浮层（.tip-trigger / .inline-tip）：事件委托挂在 document，一次初始化全局生效。
    // 之前只在设置页 + 详情页初始化，编辑页/弹窗里的问号 hover 没反应。
    if (typeof initPortalTooltips === 'function') initPortalTooltips();
    // 消费式调用：调用后置 null——导航到未定义 __pageInit 的页面（详情/列表/画廊等）
    // 时防误跑上一页残留初始化（会访问已不存在的元素）
    var f = window.__pageInit;
    window.__pageInit = null;
    if (typeof f === 'function') f();
}
document.addEventListener('DOMContentLoaded', runPageInit);
document.addEventListener('htmx:afterSettle', function(e) {
    var d = e.detail || {};
    if (d.requestConfig && d.requestConfig.boosted) runPageInit();
});
// 浏览器前进/后退：htmx 从历史缓存恢复页面走 htmx:historyRestore（afterSettle 无 boosted 标记），
// 恢复内容的内联脚本此时已执行（__pageInit 就绪），须单独触发统一初始化
// （探针实测事件序：historyCacheHit → swap → historyRestore）
document.addEventListener('htmx:historyRestore', runPageInit);

// 侧边栏 active 高亮：对齐 base.html Jinja 判断规则（前缀类 3 项，其余精确匹配）
var SIDEBAR_PREFIX_PAGES = ['/customers', '/templates', '/tools'];
function updateSidebarActive() {
    var path = window.location.pathname;
    document.querySelectorAll('#sidebar .nav-item').forEach(function(a) {
        var href = a.getAttribute('href') || '';
        if (!href || href === '#') return;
        var active = (href === path) ||
            (SIDEBAR_PREFIX_PAGES.indexOf(href) !== -1 && path.indexOf(href) === 0);
        a.classList.toggle('active', active);
    });
}

// 脏表单导航拦截：POST 表单（编辑/设置）内输入即标记，提交时清除；
// boosted 导航为 AJAX GET 不触发 beforeunload，须在此 confirm（对齐原 pageshow 防护语义）
document.addEventListener('input', function(e) {
    var t = e.target;
    if (!t || !t.closest) return;
    if (t.hasAttribute && t.hasAttribute('data-autosave')) return;  // 即时保存控件（如画廊勾选）已落库，不算脏
    var f = t.closest('form');
    // 卡 156：method 属性为枚举但 getAttribute 返回源码大小写（如 "POST"），须 toLowerCase
    if (f && ((f.getAttribute('method') || '').toLowerCase() === 'post' || f.hasAttribute('hx-post'))) {
        window.__formDirty = true;
    }
}, true);
document.addEventListener('submit', function() { window.__formDirty = false; }, true);
function clearFormDirty() { window.__formDirty = false; }   // 模态框/抽屉取消关闭时清除误标记
document.addEventListener('htmx:beforeRequest', function(e) {
    var d = e.detail || {};
    var cfg = d.requestConfig;
    if (!cfg || !cfg.boosted) return;
    if ((cfg.verb || 'GET').toUpperCase() !== 'GET') return;
    if (window.__formDirty && !confirm('当前表单有未保存的修改，离开将丢失。确定离开？')) {
        e.preventDefault();
    }
});
// boosted 导航 swap 后旧表单已销毁——须清脏标记；否则 hx-boost 不重载 JS 上下文，标记残留导致之后每次离开都弹确认
document.addEventListener('htmx:afterSwap', function(e) {
    var cfg = (e.detail || {}).requestConfig;
    if (cfg && cfg.boosted) window.__formDirty = false;
});

document.addEventListener('DOMContentLoaded', function() {
    // 甘特图: index.html 内联 | 日历: calendar.html 内联
    // 卡 156：initKanban/initImageUpload/initIncomeLayout/initModuleCustomizer 已并入 runPageInit
    // （页面初始化两路径统一入口），此处仅保留会话级一次性逻辑
    initSidebarState();
    checkForUpdate(false);                     // #41/#46 启动自检更新（每会话一次，失败静默）

    // Spec 32 D6：/orders/new 直接访问 → 后端 302 /?new=1 落地，此处自动开新建订单模态框并清参数
    if ((location.pathname === '/' || location.pathname === '') && new URLSearchParams(location.search).get('new') === '1') {
        var tpl = new URLSearchParams(location.search).get('template') || '';
        openCenterModal(tpl ? '/orders/new?modal=1&template=' + encodeURIComponent(tpl) : '/orders/new?modal=1', '新建订单');
        history.replaceState(null, '', location.pathname);   // 清 query 防刷新重复弹窗
    }
});
