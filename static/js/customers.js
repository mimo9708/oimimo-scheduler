/**
 * oimimo scheduler — customers.js（Spec 54 卡 244：自 customers 模板内联迁入，纯移动）
 * 职责：客户域——列表批量选择/操作、详情画廊灯箱（组内导航）。
 * 依赖：core.js（showToast/dirtyFetch/onceBind，运行时解析）。加载顺序：tools 之后、gallery 之前。
 */

/* 卡 244：customers__list.html.orig.js 内联脚本迁入（纯移动；IIFE→PageInit，DOM 就绪后初始化） */
function customersListPageInit() {

    var selectedIds = new Set();

    window.toggleAllCustomers = function(el) {
        document.querySelectorAll('.customer-checkbox').forEach(function(cb) { cb.checked = el.checked; });
        updateSel();
    };

    window.toggleOneCustomer = function(cb, customerId) {
        if (cb.checked) selectedIds.add(customerId);
        else selectedIds.delete(customerId);
        updateSel();
    };

    function updateSel() {
        selectedIds.clear();
        document.querySelectorAll('.customer-checkbox:checked').forEach(function(cb) {
            selectedIds.add(parseInt(cb.dataset.id));
        });
        var c = selectedIds.size;
        document.getElementById('batch-count').textContent = c;
        document.getElementById('customer-batch-bar').style.display = c > 0 ? '' : 'none';
        document.getElementById('select-all-customers').checked = c > 0 && c === document.querySelectorAll('.customer-checkbox').length;
    }

    window.clearCustomerSelection = function() {
        document.querySelectorAll('.customer-checkbox').forEach(function(cb) { cb.checked = false; });
        document.getElementById('select-all-customers').checked = false;
        updateSel();
    };

    window.doCustomerBatchAction = function() {
        var actionVal = document.getElementById('batch-action').value;
        if (!actionVal || selectedIds.size === 0) return;
        var parts = actionVal.split(':');
        var action = parts[0], value = parts.slice(1).join(':');

        var labelMap = {'delete': '批量删除'};
        var actionLabel = labelMap[action] || action;
        var msg = '确定「' + actionLabel + '」' + selectedIds.size + ' 位客户？';
        if (action === 'delete') msg += '\n\n注意：有关联订单的客户将被跳过，不会删除。';
        if (!confirm(msg)) return;

        var ids = Array.from(selectedIds);
        var fd = new FormData();
        fd.append('ids', ids.join(','));
        fd.append('action', action);
        fd.append('value', value);

        var btn = document.querySelector('#customer-batch-bar .btn-primary');
        btn.textContent = '处理中...'; btn.disabled = true;

        dirtyFetch('/customers/batch', { method: 'POST', body: fd })
            .then(function(r) { return r.json(); })
            .then(function(r) {
                btn.textContent = '执行'; btn.disabled = false;
                if (r.success) {
                    showToast(r.message || ('已处理 ' + r.count + ' 位客户'), 'success');
                    // 刷新页面
                    window.location.reload();
                } else {
                    showToast(r.error || '失败', 'error');
                }
            })
            .catch(function() {
                btn.textContent = '执行'; btn.disabled = false;
                showToast('网络错误', 'error');
            });
    };

}

/* 卡 244：customers__detail.html.orig.js 内联脚本迁入（纯移动；IIFE→PageInit，DOM 就绪后初始化） */
function customerDetailPageInit() {
// 客户详情作品画廊灯箱（组内导航，P15f）

    var items = Array.prototype.slice.call(document.querySelectorAll('#customer-gallery .gallery-item'));
    var idx = 0;
    var lb = document.getElementById('customer-lightbox');

    window.openCustomerLightbox = function(itemEl) {
        if (items.length === 0) return;
        idx = items.indexOf(itemEl);
        if (idx < 0) idx = 0;
        showImage();
        lb.style.display = 'flex';
        document.body.style.overflow = 'hidden';
    };
    window.closeCustomerLightbox = function() {
        lb.style.display = 'none';
        document.body.style.overflow = '';
    };
    function showImage() {
        var item = items[idx];
        if (!item) return;
        document.getElementById('customer-lightbox-img').src = item.dataset.fullUrl;
        document.getElementById('customer-lightbox-info').textContent = item.dataset.title || '';
        document.getElementById('customer-lightbox-counter').textContent = (idx + 1) + ' / ' + items.length;
    }
    window.customerLightboxPrev = function() {
        if (items.length === 0) return;
        idx = (idx - 1 + items.length) % items.length;
        showImage();
    };
    window.customerLightboxNext = function() {
        if (items.length === 0) return;
        idx = (idx + 1) % items.length;
        showImage();
    };
    // onceBind：boosted 导航重执行本脚本时防重复挂载；lb 动态解析，跨导航有效
    onceBind(document, 'keydown', 'customer-detail-lightbox-keys', function(e) {
        var lbEl = document.getElementById('customer-lightbox');
        if (!lbEl || lbEl.style.display === 'none') return;
        if (e.key === 'Escape') window.closeCustomerLightbox();
        else if (e.key === 'ArrowLeft') window.customerLightboxPrev();
        else if (e.key === 'ArrowRight') window.customerLightboxNext();
    });

}

