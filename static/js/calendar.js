/**
 * oimimo scheduler — calendar.js（Spec 54 卡 244：自 calendar.html 内联迁入，纯移动）
 * 职责：日历页——FullCalendar 初始化/拖拽排期/未排期池拖拽、全维度筛选事件源派生
 *       （Spec 50 卡 234）、着色模式切换与偏好持久化。
 * 依赖：core.js（onceBind/dirtyFetch/showToast）、orders.js（openEditDrawer，事件回调内运行时解析）。
 * 加载顺序：gallery 之后、app.js 之前（base.html head，D28 全量链）。
 */

// 当前着色模式（卡 244：模块化后本文件仅加载执行一次，无内联期重声明风险；服务端值经 __pageConfig 注入，见文件末 calendarPageInit）
var currentColorMode = 'source';


/* Spec 50 卡 234：筛选由「单维度级联下拉」升级为全维度表单（与列表同款，B3）。
   分工：未排期池由 HTMX（hx-get=/calendar + hx-target=#unscheduled-pool + hx-push-url）负责；
   日历事件源由 FullCalendar 自管取数，故事件 URL 由 JS 从「表单当前值」派生后重取（D-C1）。 */
function togglePoolFilter() {
    const body = document.getElementById('pool-filter-body');
    const arrow = document.getElementById('pool-filter-arrow');
    const open = body.style.display === 'none';
    body.style.display = open ? '' : 'none';
    arrow.textContent = open ? '▾' : '▸';
}

/* 表单当前筛选参数 → '&a=b&c=d'（无参数则 ''），供事件源 URL 拼接。
   与 syncCalendarEvents 同源：均以「表单当前值」为准（排除 color，由调用方显式传 mode）。 */
function poolFilterQuery() {
    const f = document.getElementById('calendar-filter-form');
    if (!f) return '';
    const sp = new URLSearchParams();
    new FormData(f).forEach(function(v, k) {
        if (k !== 'color' && v !== '') sp.append(k, v);
    });
    const qs = sp.toString();
    return qs ? '&' + qs : '';
}

/* 由「表单当前值」派生事件源并重取日历事件（D-C1）
   用表单派生而非 URL 派生：hx-push-url 在请求完成后才改写 URL，此刻读 location 会拿到旧参数；
   表单值恒等于当前选择态（与 C4 同一类根因规避）。 */
function syncCalendarEvents() {
    const f = document.getElementById('calendar-filter-form');
    if (!f || !window.calendar) return;
    const c = document.getElementById('calendar-color');
    if (c) c.value = currentColorMode;
    const qs = new URLSearchParams(new FormData(f)).toString();
    window.calendar.setOption('events', '/api/orders/calendar-events?' + qs);
    window.calendar.refetchEvents();
}

/* 表单任一控件变化 → 同步日历事件（未排期池与 push-url 由 HTMX 负责） */
document.addEventListener('change', function(ev) {
    if (ev.target && ev.target.closest && ev.target.closest('#calendar-filter-form')) {
        syncCalendarEvents();
    }
});

/* P16d：归档显隐开关 —— 随表单提交，派发 change 交由 HTMX 统一取数（D-C4，防双状态漂移） */
window.toggleShowArchived = function() {
    const f = document.getElementById('calendar-filter-form');
    if (f) f.dispatchEvent(new Event('change', { bubbles: true }));
};

/* chip 单清：置空同名控件 + 派发 change（D-C4，与列表同款） */
document.addEventListener('click', function(ev) {
    const btn = ev.target && ev.target.closest ? ev.target.closest('[data-clear-key]') : null;
    if (!btn) return;
    const f = document.getElementById('calendar-filter-form');
    if (!f) return;
    const key = btn.getAttribute('data-clear-key');
    Array.prototype.forEach.call(f.querySelectorAll('[name="' + key + '"]'), function(el) {
        if (el.type === 'checkbox') { el.checked = false; } else { el.value = ''; }
    });
    f.dispatchEvent(new Event('change', { bubbles: true }));
});


// 页面初始化统一入口（卡 244）：模板薄初始化 window.__pageInit 转调本函数，
// app.js runPageInit 三路径（DOMContentLoaded / htmx:afterSettle / htmx:historyRestore）触发。
function calendarPageInit() {
    if (window.__pageConfig && window.__pageConfig.color_mode) {
        currentColorMode = window.__pageConfig.color_mode;
    }
    initCalendarWithMode(currentColorMode);
    // 卡 234：整页加载 / URL 复现时，事件源需带上当前筛选参数
    syncCalendarEvents();
    initPoolDraggable();
}

// 监听 HTMX 刷新未排期池后重新初始化拖拽（onceBind：boosted 导航重执行本脚本时防重复挂载；卡 156：历史恢复的 afterSwap 无 target，须守卫）
onceBind(document, 'htmx:afterSwap', 'calendar-pool-draggable', function(evt) {
    if (evt.detail && evt.detail.target && evt.detail.target.id === 'unscheduled-pool') {
        initPoolDraggable();
    }
});

// 初始化未排期池拖拽（FullCalendar Draggable）
function initPoolDraggable() {
    var pool = document.getElementById('unscheduled-pool');
    if (!pool) return;

    // 销毁旧实例（如果存在）
    if (pool._fcDraggable) {
        pool._fcDraggable.destroy();
    }

    // 使用 FullCalendar Draggable 插件让池卡片可拖入日历
    pool._fcDraggable = new FullCalendar.Draggable(pool, {
        itemSelector: '.pool-card',
        eventData: function(eventEl) {
            return {
                title: eventEl.querySelector('.pool-card-title')?.textContent || '',
                durationEditable: true,
                create: false,   // 不本地创建幻影事件，落点由 drop 回调走服务端 reschedule + refetch
            };
        }
    });

    // 让卡片本身也可被点击编辑
    pool.querySelectorAll('.pool-card').forEach(function(card) {
        if (!card.hasAttribute('data-drag-inited')) {
            card.setAttribute('data-drag-inited', '1');
        }
    });
}

// 切换着色模式
function changeColorMode(mode) {
    currentColorMode = mode;
    if (window.calendar) {
        window.calendar.setOption('events', '/api/orders/calendar-events?color=' + mode + poolFilterQuery());
        window.calendar.refetchEvents();
    }
    // #45 R1：持久化用户偏好（fire-and-forget，失败不阻断切换）
    var fd = new FormData();
    fd.append('mode', mode);
    fetch('/settings/color-mode', {method: 'POST', body: fd})
        .catch(function(err) { console.warn('着色模式偏好保存失败', err); });
}

// 带颜色模式的日历初始化
function initCalendarWithMode(colorMode) {
    const calendarEl = document.getElementById('calendar');
    if (!calendarEl) return;

    // 卡 156：boosted 导航/历史恢复会重建日历 DOM，销毁旧实例防累积（对齐 income 图表处理）。
    // 注意 id="calendar" 的命名访问使 window.calendar 未赋值时解析为 DOM 元素，须以 destroy 方法存在为判据
    if (window.calendar && typeof window.calendar.destroy === 'function') { window.calendar.destroy(); }
    window.calendar = null;

    // #42：FullCalendar 全天事件的 end 是排他日期（后端发事件时已 +1 天），
    // 拖拽回传前必须减 1 天转回包含式，否则每拖一次 scheduled_end 多存一天
    function fcInclusiveEnd(event) {
        var endStr = event.endStr;
        if (!endStr) return event.startStr;
        if (!event.allDay) return endStr.slice(0, 10);
        var p = endStr.slice(0, 10).split('-');
        var d = new Date(Date.UTC(+p[0], +p[1] - 1, +p[2]));
        d.setUTCDate(d.getUTCDate() - 1);
        var inclusive = d.toISOString().slice(0, 10);
        return inclusive < event.startStr ? event.startStr : inclusive;
    }

    const calendar = new FullCalendar.Calendar(calendarEl, {
        initialView: 'dayGridMonth',
        headerToolbar: {
            left: 'prev,next today',
            center: 'title',
            right: 'dayGridMonth,timeGridWeek'
        },
        locale: 'zh-cn',
        dayCellContent: function(arg) { return arg.dayNumberText.replace('日', ''); },
        editable: true,
        droppable: true,
        eventDurationEditable: true,
        events: '/api/orders/calendar-events?color=' + colorMode + poolFilterQuery(),
        height: 'auto',

        eventClick: function(info) {
            // Spec 74 卡 347：日历事件单击 → 速览（编辑走速览内「编辑订单」）
            openQuickView(info.event.id);
        },

        eventDragStop: function(info) {
            // 检测事件是否被拖到未排期池区域
            var poolEl = document.getElementById('unscheduled-pool');
            if (!poolEl) return;
            var poolRect = poolEl.getBoundingClientRect();
            var mouseX = info.jsEvent.clientX;
            var mouseY = info.jsEvent.clientY;
            // 判断鼠标是否在未排期池范围内
            if (mouseX >= poolRect.left && mouseX <= poolRect.right &&
                mouseY >= poolRect.top && mouseY <= poolRect.bottom) {
                var orderId = info.event.id;
                dirtyFetch('/orders/' + orderId + '/unschedule', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({})
                }).then(function() {
                    info.event.remove();
                    htmx.ajax('GET', '/api/orders/unscheduled', { target: '#unscheduled-pool' });
                    showToast('已移回未排期池', 'success');
                });
            }
            // 无论是否在池上，都移除高亮
            poolEl.classList.remove('drop-target-active');
        },

        eventDragStart: function() {
            // 拖拽开始时高亮未排期池
            var poolEl = document.getElementById('unscheduled-pool');
            if (poolEl) poolEl.classList.add('drop-target-active');
        },

        // 拖拽结束后移除高亮（eventDragStop 不总触发，用 eventDrop/eventResize 兕底）
        eventDrop: function(info) {
            var poolEl = document.getElementById('unscheduled-pool');
            if (poolEl) poolEl.classList.remove('drop-target-active');
            dirtyFetch('/orders/' + info.event.id + '/reschedule', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    start: info.event.startStr,
                    end: fcInclusiveEnd(info.event)
                })
            }).then(function() { showToast('排期已更新', 'success'); });
        },

        eventResize: function(info) {
            var poolEl = document.getElementById('unscheduled-pool');
            if (poolEl) poolEl.classList.remove('drop-target-active');
            dirtyFetch('/orders/' + info.event.id + '/reschedule', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    start: info.event.startStr,
                    end: fcInclusiveEnd(info.event)
                })
            }).then(function() { showToast('排期已更新', 'success'); });
        },

        drop: function(info) {
            const orderId = info.draggedEl.getAttribute('data-order-id');
            const dateStr = info.dateStr;
            dirtyFetch('/orders/' + orderId + '/reschedule', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ start: dateStr, end: dateStr })
            }).then(function() {
                calendar.refetchEvents();
                htmx.ajax('GET', '/api/orders/unscheduled', { target: '#unscheduled-pool' });
                showToast('已排期到 ' + dateStr, 'success');
            });
            info.draggedEl.remove();
        },

        eventDidMount: function(info) {
            if (info.event.extendedProps.overdue) {
                info.el.style.border = '2px solid var(--color-danger)';
                info.el.style.boxShadow = '0 0 6px rgba(208,59,59,0.3)';
            }
        }
    });

    calendar.render();
    window.calendar = calendar;

    // P13b F2/F3：ResizeObserver 监听容器，尺寸变化时日历自适应宽度
    const mainEl = document.querySelector('.calendar-main');
    if (mainEl && window.ResizeObserver) {
        let resizeTimer = null;
        new ResizeObserver(function() {
            clearTimeout(resizeTimer);
            resizeTimer = setTimeout(function() { calendar.updateSize(); }, 80);
        }).observe(mainEl);
    }
}
