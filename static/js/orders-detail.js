/**
 * oimimo scheduler — orders-detail.js（2026-10-23 自 orders.js 按域拆分）
 * 职责：订单详情页域——图片上传区（点击/拖拽/粘贴、画廊勾选、删除）、
 *       收款流水卡 / 尾款计划卡 / 费用调整卡三组交互、工时触发、详情页初始化。
 * 依赖：core.js / orders.js（运行时解析）。加载顺序第三。
 */
/* ── 工作文件夹：点击「打开文件夹」→ 后端 os.startfile 在资源管理器打开 ── */
function openWorkFolder(btn) {
    var orderId = btn && btn.getAttribute('data-order-id');
    if (!orderId) return;
    dirtyFetch('/orders/' + orderId + '/open-folder', { method: 'POST' })
        .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, data: d }; }); })
        .then(function (res) {
            if (res.ok && res.data && res.data.success) {
                showToast('已打开文件夹', 'success');
            } else {
                showToast((res.data && res.data.error) || '无法打开文件夹', 'error');
            }
        })
        .catch(function () { showToast('无法打开文件夹', 'error'); });
}

/* ── 图片上传（点击 / 拖拽 / 粘贴，多图追加，P15d）── */
function initImageUpload() {
    var zone = document.getElementById('image-upload-zone');
    if (!zone || zone.dataset.bound === '1') return;   // 幂等：HTMX 注入后可重复调用
    zone.dataset.bound = '1';
    var input = document.getElementById('image-upload-input');
    var orderId = zone.dataset.orderId;

    zone.addEventListener('click', function() { input.click(); });
    zone.addEventListener('dragover', function(e) {
        e.preventDefault();
        zone.classList.add('drag-over');
    });
    zone.addEventListener('dragleave', function() { zone.classList.remove('drag-over'); });
    zone.addEventListener('drop', function(e) {
        e.preventDefault();
        zone.classList.remove('drag-over');
        uploadImages(orderId, e.dataTransfer.files);
    });
    input.addEventListener('change', function() {
        uploadImages(orderId, input.files);
        input.value = '';   // 允许重复选择同一文件
    });

    // 粘贴上传：监听整个文档的 paste 事件（仅编辑态存在上传区时生效）
    document.addEventListener('paste', function(e) {
        if (!document.getElementById('image-upload-zone')) return;
        var items = (e.clipboardData || window.clipboardData).items;
        if (!items) return;
        for (var i = 0; i < items.length; i++) {
            if (items[i].type.indexOf('image/') === 0) {
                var file = items[i].getAsFile();
                if (file) {
                    e.preventDefault();
                    uploadImages(orderId, [file]);
                    return;
                }
            }
        }
    });
}

function uploadImages(orderId, files) {
    if (!files || !files.length) return;
    Array.prototype.slice.call(files).forEach(function(f) { uploadImage(orderId, f); });
}

function uploadImage(orderId, file) {
    if (file.size > 10 * 1024 * 1024) {
        showToast('文件过大，最大 10MB', 'error');
        return;
    }
    var fd = new FormData();
    fd.append('image', file);
    dirtyFetch('/orders/' + orderId + '/upload-image', { method: 'POST', body: fd })
        .then(function(r) { return r.json(); })
        .then(function(data) {
            if (data.success) {
                showToast('图片上传成功', 'success');
                appendEditThumb(orderId, data.image_id, data.thumb_url || data.url);
            } else {
                showToast(data.error || '上传失败', 'error');
            }
        })
        .catch(function() { showToast('上传失败', 'error'); });
}

// 上传成功后把新图追加到编辑区图片列表（不覆盖既有图）
function appendEditThumb(orderId, imageId, url) {
    var list = document.getElementById('edit-image-list');
    if (!list) return;
    var wrap = document.createElement('div');
    wrap.className = 'edit-image-thumb';
    wrap.setAttribute('data-image-id', imageId);
    var img = document.createElement('img');
    img.src = url; img.alt = '作品图'; img.loading = 'lazy';
    var btn = document.createElement('button');
    btn.type = 'button'; btn.className = 'edit-image-del'; btn.title = '移除';
    btn.innerHTML = '&times;';
    btn.onclick = function() { removeImage(orderId, imageId); };
    // Spec 38：新上传默认画廊可见（与列 DEFAULT 1 一致）
    var label = document.createElement('label');
    label.className = 'img-gallery-toggle'; label.title = '勾选后在画廊展示此图';
    var chk = document.createElement('input');
    chk.type = 'checkbox'; chk.checked = true; chk.setAttribute('data-autosave', '');
    chk.onchange = function() { toggleGalleryFlag(orderId, imageId, chk); };
    label.appendChild(chk);
    label.appendChild(document.createTextNode('画廊'));
    wrap.appendChild(img);
    wrap.appendChild(btn);
    wrap.appendChild(label);
    list.appendChild(wrap);
}

// Spec 38（卡 197）：单张图 change 即 POST 画廊可见位；失败回滚勾选 + Toast
function toggleGalleryFlag(orderId, imageId, el) {
    var visible = el.checked ? 1 : 0;
    dirtyFetch('/orders/' + orderId + '/images/' + imageId + '/gallery', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ visible: visible })
    })
        .then(function(r) {
            if (!r.ok) throw new Error('HTTP ' + r.status);
            return r.json();
        })
        .then(function(data) {
            if (!data.success) throw new Error(data.error || '操作失败');
            showToast(visible ? '已在画廊展示' : '已从画廊隐藏', 'success');
        })
        .catch(function() {
            el.checked = !el.checked;
            showToast('画廊开关设置失败', 'error');
        });
}

// 删除单张（带 image_id）；无 image_id 时后端回退清空整单（兼容旧调用）
function removeImage(orderId, imageId) {
    var fd = new FormData();
    if (imageId != null) fd.append('image_id', imageId);
    dirtyFetch('/orders/' + orderId + '/remove-image', { method: 'POST', body: fd })
        .then(function(r) { return r.json(); })
        .then(function(data) {
            if (data.success) {
                showToast('图片已移除', 'info');
                var list = document.getElementById('edit-image-list');
                if (list && imageId != null) {
                    var el = list.querySelector('[data-image-id="' + imageId + '"]');
                    if (el) el.remove();
                }
            } else {
                showToast(data.error || '移除失败', 'error');
            }
        });
}

// P20d：看板/快速切换走原生 fetch，HX-Trigger 头不会自动触发，需手动解析
function handleWorkHoursTrigger(res) {
    try {
        var raw = res.headers.get('HX-Trigger');
        if (!raw) return;
        var data = JSON.parse(raw);
        if (data.promptWorkHours && data.promptWorkHours.id) {
            setTimeout(function() {
                window.__workHoursPromptActive = true;
                openCenterModal('/orders/' + data.promptWorkHours.id + '/work-hours', '记录工时');
            }, 200);
        }
    } catch (err) { /* 头缺失或非 JSON：忽略 */ }
}

// P20d：报价建议条「采用」→ 回填表单金额字段并触发实收联动
function applyQuoteSuggestion(btn, amount) {
    var form = btn.closest('form');
    if (!form) return;
    var input = form.querySelector('input[name="deposit"]:not([disabled])');
    if (!input) return;
    input.value = amount;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
    showToast('已采用建议报价 ¥' + amount, 'success');
}


/* ═══════════════════════════════════════════════════════
   Spec 26 分期收款：表单模式开关提示 + 详情页收款时间线/编辑器
   （事件委托绑定在 document——卡片可被 innerHTML 局部替换，无需重新初始化；
   写操作统一走 dirtyFetch + task-108 三路由，HX-Trigger 由 JS 自行处理）
   ═══════════════════════════════════════════════════════ */

// 表单「收款方式」开关：切分期显示提示条（五表单共用，内联 onchange 调用）
function togglePaymentsModeHint(sel) {
    var hint = sel.parentElement.querySelector('.payments-mode-hint');
    if (hint) hint.style.display = (sel.value === 'installment') ? '' : 'none';
}

// 详情页「编辑」入口（.payment-edit-link[data-edit-entry]）：有 data-edit-entry 走事件委托，
// 不依赖模板内联 onclick；委托在 document 上，卡片局部替换（innerHTML/panel）后依然命中。
// 具名 onclick 仍保留（双保险，且已 preventDefault/stopPropagation 的不会进这里）。
document.addEventListener('click', function (e) {
    var el = e.target.closest ? e.target.closest('.payment-edit-link[data-edit-entry]') : null;
    if (!el) return;
    var oid = el.getAttribute('data-edit-entry');
    if (!oid) return;
    e.preventDefault();
    e.stopPropagation();
    if (typeof openEditDrawer === 'function') openEditDrawer(parseInt(oid, 10));
});

// 本地日期 YYYY-MM-DD（toISO 日期会踩 UTC 时区差一天）
function _paymentsToday() {
    var d = new Date();
    return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
}

// 新增行日期默认今天（卡片整页加载与局部刷新后均初始化）
// Spec 88：改按 [data-payment-card] 找（页面可能同时有详情页只读卡 / 弹窗可编辑卡），
// 只给可编辑（未 readonly）的那份填；详情页只读卡不渲染新增行 → 找不到节点即跳过。
function _paymentsInitAddDate() {
    document.querySelectorAll('[data-payment-card="payments"] .payments-add-date').forEach(function (inp) {
        if (!inp.value) inp.value = _paymentsToday();
    });
}
_paymentsInitAddDate();

/* ═══════════════════════════════════════════════════════════
   Spec 88：三块收款卡片（收款约定 / 收款流水 / 费用调整）的通用定位与局部刷新
   - 详情页只读卡（无前缀，id = order-xxx-card）；编辑页/弹窗可编辑卡（前缀 pe- / ed-）
   - 事件委托统一按 [data-payment-card] 命中；局部刷新按「被操作那张卡 id 的前缀」找新片段
   ═══════════════════════════════════════════════════════════ */
var _PAYMENT_CARD_IDS = {
    plans: 'order-payment-plans-card',
    payments: 'order-payments-card',
    fee: 'order-fee-adjustments-card'
};

// 从前缀 id 取前缀（'ed-order-payments-card' → 'ed-'；详情页无前缀 → ''）
function _payCardPrefix(card, kind) {
    if (!card) return '';
    var id = card.id || '';
    var base = _PAYMENT_CARD_IDS[kind] || '';
    if (base && id.slice(-base.length) === base) return id.slice(0, id.length - base.length);
    return '';
}

// 找页面上的某块卡（优先带前缀的那份 = 可编辑卡；找不到再回退无前缀详情页卡）
function _findPayCard(kind, prefix) {
    if (prefix) {
        var p = document.querySelector('[data-payment-card="' + kind + '"]#' + prefix + _PAYMENT_CARD_IDS[kind]);
        if (p) return p;
    }
    var list = document.querySelectorAll('[data-payment-card="' + kind + '"]');
    for (var i = 0; i < list.length; i++) {
        var pre = _payCardPrefix(list[i], kind);
        if (!prefix && !pre) return list[i];
        if (prefix && pre === prefix) return list[i];
    }
    return list.length ? list[0] : null;
}

// 收款卡片局部刷新（panel 路由与整页同源 partial；Spec 88：按前缀定位 + 透传 card_prefix）
function refreshPaymentsCard(orderId, prefix) {
    prefix = prefix || '';
    var card = _findPayCard('payments', prefix);
    if (!card) return;
    var url = '/orders/' + orderId + '/payments/panel' + (prefix ? '?card_prefix=' + encodeURIComponent(prefix) : '');
    fetch(url)
        .then(function(r) { return r.ok ? r.text() : null; })
        .then(function(html) {
            if (!html) return;
            var fresh = new DOMParser().parseFromString(html, 'text/html').getElementById(prefix + 'order-payments-card');
            if (fresh) {
                card.replaceWith(fresh);
                _paymentsInitAddDate();
                if (typeof initDetailSortables === 'function') initDetailSortables();
                if (window.lucide) lucide.createIcons();
            }
        });
}

// 收款写操作统一提交（POST/PUT/DELETE；成功 toast + 卡片刷新 + 统计卡同步，失败 toast 错误）
function _paymentsSubmit(orderId, method, url, payload, prefix) {
    var opts = { method: method, headers: { 'Content-Type': 'application/json' } };
    if (payload !== undefined) opts.body = JSON.stringify(payload);
    prefix = prefix || '';
    return dirtyFetch(url, opts)
        .then(function(res) {
            return res.json().then(function(d) { return { ok: res.ok, d: d || {} }; });
        })
        .then(function(r) {
            if (r.ok && r.d.success) {
                showToast(r.d.message || '已保存', 'success');
                // Spec 88：写成功只做局部刷新（不调 reloadDetailContent——整页编辑会丢未保存表单、
                // 弹窗会重刷背景详情页）；编辑页/弹窗里按操作那张卡的前缀透传 panel
                refreshPaymentsCard(orderId, prefix);
                if (typeof refreshStatsPreservingRange === 'function') refreshStatsPreservingRange();
            } else {
                var err = r.d.error || (r.d.errors && r.d.errors[0] && r.d.errors[0].msg);
                showToast(err || '保存失败', 'error');
            }
        })
        .catch(function() { showToast('网络错误，请重试', 'error'); });
}

// 从输入行读单笔数据（dateEl/amountEl/noteEl/planEl）→ {paid_at, amount, note, plan_id?} 或 null（前端轻校验，服务端 PaymentRecord 兕底）
function _paymentsReadInputs(dateEl, amountEl, noteEl, planEl) {
    var paid_at = (dateEl.value || '').trim();
    var amount = parseFloat(amountEl.value);
    if (!paid_at) { showToast('请填写到账日期', 'error'); dateEl.focus(); return null; }
    if (isNaN(amount) || amount < 0) { showToast('金额需为非负数字', 'error'); amountEl.focus(); return null; }
    var payload = { paid_at: paid_at, amount: amount };
    var note = (noteEl.value || '').trim();
    if (note) payload.note = note;
    // 卡 272：可选认领到约定（空 = 不认领）
    if (planEl && planEl.value) payload.plan_id = parseInt(planEl.value, 10);
    return payload;
}

// 卡 272：认领下拉选项（复用录入行 pending 约定候选；已到账约定作为只读项回显）
function _planClaimOptionsHtml(selectedId, card) {
    var src = (card && card.querySelector('.payments-add-plan')) || document.querySelector('.payments-add-plan');
    var html = '<option value="">不认领</option>';
    if (src) {
        src.querySelectorAll('option').forEach(function(o) {
            if (o.value) {
                html += '<option value="' + o.value + '"' + (o.value === String(selectedId) ? ' selected' : '') + '>'
                    + o.textContent + '</option>';
            }
        });
    }
    if (selectedId && html.indexOf('value="' + selectedId + '"') === -1) {
        html += '<option value="' + selectedId + '" selected>已到账约定 #' + selectedId + '</option>';
    }
    return html;
}

// 行转编辑态：日期/金额/备注输入框 + 保存/取消（value 赋值不走 HTML 解析，无注入面）
function _paymentsRowToEdit(row) {
    var date = row.querySelector('.payment-date').textContent.trim();
    var amountText = row.querySelector('.payment-amount').textContent.trim().replace(/[^0-9.\-]/g, '');
    var noteEl = row.querySelector('.payment-note');
    var note = (noteEl.textContent === '—') ? '' : noteEl.textContent.trim();
    var edit = document.createElement('div');
    // 首列占位（把手列）：与 6 列行模板/列头对齐，避免编辑行 5 个控件整体左移一列（同约定行修复）
    edit.className = 'record-row payment-row payment-row-editing';
    edit.setAttribute('data-payment-id', row.getAttribute('data-payment-id'));
    edit.innerHTML = '<span class="drag-handle-placeholder" aria-hidden="true"></span>'
        + '<input type="date" class="payments-edit-date" aria-label="到账日期">'
        + '<input type="number" class="payments-edit-amount" step="0.01" min="0" aria-label="金额">'
        + '<input type="text" class="payments-edit-note" maxlength="500" placeholder="备注（可选）">'
        + '<select class="payments-edit-plan" aria-label="认领到约定" title="选一笔未收约定，到账后按合计自动推进约定状态">'
        + _planClaimOptionsHtml(row.getAttribute('data-plan-id') || '', row.closest('[data-payment-card]'))
        + '</select>'
        + '<span class="payment-actions">'
        + '<button type="button" class="btn-link btn-payments-save">保存</button>'
        + '<button type="button" class="btn-link btn-payments-cancel">取消</button>'
        + '</span>';
    row.replaceWith(edit);
    edit.querySelector('.payments-edit-date').value = date;
    edit.querySelector('.payments-edit-amount').value = amountText;
    edit.querySelector('.payments-edit-note').value = note;
    edit.querySelector('.payments-edit-date').focus();
}

// 事件委托：记一笔 / 行编辑 / 行保存 / 行取消 / 行删除
document.addEventListener('click', function(e) {
    var card = e.target.closest('[data-payment-card="payments"]');
    if (!card) return;
    var orderId = parseInt(card.getAttribute('data-order-id'), 10);
    var prefix = _payCardPrefix(card, 'payments');

    if (e.target.closest('.btn-payments-add')) {
        var payload = _paymentsReadInputs(
            card.querySelector('.payments-add-date'),
            card.querySelector('.payments-add-amount'),
            card.querySelector('.payments-add-note'),
            card.querySelector('.payments-add-plan'));
        if (payload) _paymentsSubmit(orderId, 'POST', '/orders/' + orderId + '/payments', payload, prefix);
        return;
    }
    if (e.target.closest('.btn-payments-edit')) {
        var row = e.target.closest('.payment-row');
        if (row) _paymentsRowToEdit(row);
        return;
    }
    if (e.target.closest('.btn-payments-save')) {
        var erow = e.target.closest('.payment-row');
        var pid = erow && parseInt(erow.getAttribute('data-payment-id'), 10);
        var epayload = _paymentsReadInputs(
            erow.querySelector('.payments-edit-date'),
            erow.querySelector('.payments-edit-amount'),
            erow.querySelector('.payments-edit-note'),
            erow.querySelector('.payments-edit-plan'));
        if (pid && epayload) _paymentsSubmit(orderId, 'PUT', '/orders/' + orderId + '/payments/' + pid, epayload, prefix);
        return;
    }
    if (e.target.closest('.btn-payments-cancel')) {
        refreshPaymentsCard(orderId, prefix);  // 重新拉 panel 还原该行
        return;
    }
    if (e.target.closest('.btn-payments-del')) {
        var drow = e.target.closest('.payment-row');
        var did = drow && parseInt(drow.getAttribute('data-payment-id'), 10);
        if (!did) return;
        // Spec 41 触点 a：删除后按剩余到账金额重判状态；已归档单若不再满足归档前提，
        // 须二次确认才同时取消归档（避免静默破坏归档语义 → INV-6）
        if (!confirm('删除这条收款记录？删除后将按剩余到账金额重新判定收款状态。')) return;
        var unarchive = '';
        if (card.getAttribute('data-archived') === '1') {
            if (confirm('本单已归档。删除后可能不再满足归档前提，是否同时取消归档？')) {
                unarchive = '?unarchive=1';
            }
        }
        _paymentsSubmit(orderId, 'DELETE', '/orders/' + orderId + '/payments/' + did + unarchive, undefined, prefix);
        return;
    }
});

/* ═══════════════════════════════════════════════════════════
   Spec 37：收款约定（尾款台账）。D1：界面不出现到期/逾期语义——「未收」只用中性徽标，
   「已挂 N 天」仅展示（D11）；核销一律人工点击（D5）。
   卡片可被 innerHTML 替换，交互走 document 事件委托（同 Spec 26 收款流水，不用 hx-* 属性）。
   ═══════════════════════════════════════════════════════════ */
function refreshPlansCard(orderId, prefix) {
    prefix = prefix || '';
    var card = _findPayCard('plans', prefix);
    if (!card) return;
    var url = '/orders/' + orderId + '/plans/panel' + (prefix ? '?card_prefix=' + encodeURIComponent(prefix) : '');
    fetch(url)
        .then(function(r) { return r.ok ? r.text() : null; })
        .then(function(html) {
            if (!html) return;
            var fresh = new DOMParser().parseFromString(html, 'text/html').getElementById(prefix + 'order-payment-plans-card');
            if (fresh) {
                card.replaceWith(fresh);
                if (typeof initDetailSortables === 'function') initDetailSortables();
            }
        });
}

/* 2026-12-23：约定增删后同步刷新「收款结构」单选与编辑弹窗顶部状态条。
   约定结构是推导值：删掉最后一笔自定义约定后只剩定金+尾款 → 隐式回到定金模式，
   此前界面仍显示「多笔自定义」，随后删定金/尾款就被后端拦截（显示与判定不一致）。
   只在编辑表单（弹窗 .edit-status-bar / 整页 data-structure-switch）里存在这些节点，
   详情页无结构单选 → 请求返回空串后自动跳过。 */
function refreshPlanStructureUI(orderId) {
    if (!orderId) return;
    // 整页编辑（form.html）的单选 id 前缀是 page-，编辑弹窗（form_inline.html）是 inline-；
    // 由当前页面里已有的 data-structure-switch 推断，保证替换后 id 与 for 仍匹配。
    var cur = document.querySelector('[data-structure-switch]');
    var pfx = cur && cur.querySelector('#page-struct-deposit') ? 'page' : 'inline';
    fetch('/orders/' + orderId + '/structure/panel?pfx=' + pfx)
        .then(function(r) { return r.ok ? r.json() : null; })
        .then(function(d) {
            if (!d || !d.success) return;
            if (d.structure_html) {
                var oldEl = document.querySelector('[data-structure-switch]');
                if (oldEl) {
                    var tpl = document.createElement('template');
                    tpl.innerHTML = d.structure_html.trim();
                    var fresh = tpl.content.querySelector('[data-structure-switch]');
                    var freshWrap = tpl.content.querySelector('[data-structure-wrap]');
                    var oldWrap = oldEl.closest('[data-structure-wrap]') || oldEl;
                    if (freshWrap && oldWrap) oldWrap.replaceWith(freshWrap);
                    if (typeof initOrderFormBehaviors === 'function') initOrderFormBehaviors(document);
                }
            }
            if (d.status_html) {
                var oldBar = document.querySelector('.edit-status-bar');
                if (oldBar) {
                    var tpl2 = document.createElement('template');
                    tpl2.innerHTML = d.status_html.trim();
                    var freshBar = tpl2.content.querySelector('.edit-status-bar');
                    if (freshBar) {
                        oldBar.replaceWith(freshBar);
                        if (typeof initOrderFormBehaviors === 'function') initOrderFormBehaviors(document);
                    }
                }
            }
        })
        .catch(function() { /* 结构刷新失败不阻断约定主流程 */ });
}

// 约定写操作（新增/编辑/删除/核销）：成功 Toast + 详情整内容区刷新（核销会同事务改动流水与收款状态）
function _plansSubmit(orderId, method, url, payload, prefix) {
    var opts = { method: method, headers: { 'Content-Type': 'application/json' } };
    if (payload !== undefined) opts.body = JSON.stringify(payload);
    prefix = prefix || '';
    return dirtyFetch(url, opts)
        .then(function(res) {
            return res.json().then(function(d) { return { ok: res.ok, d: d || {} }; });
        })
        .then(function(r) {
            if (r.ok && r.d.success) {
                showToast(r.d.message || '已保存', 'success');
                // Spec 88：写成功只做局部刷新（约定 + 流水两份都按当前卡前缀刷新；不调 reloadDetailContent）
                refreshPlansCard(orderId, prefix);
                refreshPaymentsCard(orderId, prefix);
                // 2026-12-23：约定增删会改变结构推导结果 → 同步结构单选/状态条
                refreshPlanStructureUI(orderId);
                if (typeof refreshStatsPreservingRange === 'function') refreshStatsPreservingRange();
            } else {
                var err = r.d.error || (r.d.errors && r.d.errors[0] && r.d.errors[0].msg);
                showToast(err || '保存失败', 'error');
            }
        })
        .catch(function() { showToast('网络错误，请重试', 'error'); });
}

// 读一行约定输入（标签可空→服务端默认「尾款」；预计回款月可空=未给出 D3；服务端 PaymentPlanIn 兜底）
function _plansReadInputs(labelEl, amountEl, monthEl) {
    var amount = parseFloat(amountEl.value);
    if (isNaN(amount) || amount < 0) { showToast('约定金额需为非负数字', 'error'); amountEl.focus(); return null; }
    var payload = { amount: amount };
    var label = (labelEl.value || '').trim();
    if (label) payload.label = label;
    payload.expected_month = (monthEl.value || '').trim();
    return payload;
}

// 行转编辑态（value 赋值不走 HTML 解析，无注入面；「未定」回空）
function _plansRowToEdit(row) {
    var label = row.querySelector('.plan-label').textContent.trim();
    var amountText = row.querySelector('.payment-amount').textContent.trim().replace(/[^0-9.\-]/g, '');
    var monthText = row.querySelector('.plan-month').textContent.trim();
    var edit = document.createElement('div');
    // 首列占位（把手列）：与列头 .plan-head 6 列对齐；编辑态没有把手但必须占这一格，
    // 否则 5 个控件的编辑行会整体左移一列，与列头对不上（2026-12-24 修复）。
    edit.className = 'record-row payment-row plan-row plan-row-editing';
    edit.setAttribute('data-plan-id', row.getAttribute('data-plan-id'));
    edit.setAttribute('data-plan-status', row.getAttribute('data-plan-status') || 'pending');
    edit.setAttribute('data-plan-amount', row.getAttribute('data-plan-amount') || '0.00');
    edit.innerHTML = '<span class="drag-handle-placeholder" aria-hidden="true"></span>'
        + '<input type="text" class="plans-edit-label" maxlength="50" aria-label="标签">'
        + '<input type="number" class="plans-edit-amount" step="0.01" min="0" aria-label="约定金额">'
        + '<input type="month" class="plans-edit-month" aria-label="预计回款月">'
        + '<span class="plan-badge plan-badge-pending">编辑中</span>'
        + '<span class="payment-actions">'
        + '<button type="button" class="btn-link btn-plans-save">保存</button>'
        + '<button type="button" class="btn-link btn-plans-cancel">取消</button>'
        + '</span>';
    row.replaceWith(edit);
    edit.querySelector('.plans-edit-label').value = label;
    edit.querySelector('.plans-edit-amount').value = amountText;
    edit.querySelector('.plans-edit-month').value = (monthText === '未定') ? '' : monthText;
    edit.querySelector('.plans-edit-label').focus();
}

// 一键核销（D5：人工确认到账才记账，系统绝不自动判定）
function settlePlan(orderId, planId, prefix) {
    if (!confirm('标记为已到账？将生成一条绑定本约定的到账流水（删除该流水可打回未收）。')) return;
    _plansSubmit(orderId, 'POST', '/orders/' + orderId + '/plans/' + planId + '/settle',
                 { paid_at: _paymentsToday() }, prefix);
}

// 卡 274：一键对齐「定金」「尾款」约定到订单 deposit/balance（幂等，重复点不叠加）。
// 2026-12-24：核验预览合并进本入口——点「对齐到定金/尾款」先 GET /plans/verify 拿
// 「当前应收净额 / 约定合计 / 差额 / 定金·尾款 改动前→改动后」预览，确认后再 POST /plans/align。
// （原「核验总价」按钮已删除，预览能力唯一入口=本按钮。）
function addPlanFromDeposit(orderId, prefix) {
    var card = _findPayCard('plans', prefix || '');
    if (!card) return;
    var deposit = parseFloat(card.getAttribute('data-plan-deposit') || '0');
    var balance = parseFloat(card.getAttribute('data-plan-balance') || '0');
    if (deposit <= 0 && balance <= 0) {
        showToast('该单未填定金与尾款金额，请改用下方逐笔录入', 'info');
        return;
    }
    prefix = prefix || '';
    dirtyFetch('/orders/' + orderId + '/plans/verify', { method: 'GET' })
        .then(function(res) { return res.json().then(function(d) { return { ok: res.ok, d: d || {} }; }); })
        .then(function(r) {
            if (!r.ok || !r.d.success) {
                showToast((r.d && r.d.error) || '核验失败', 'error');
                return;
            }
            var pv = r.d.preview || {};
            var lines = ['当前应收净额 ¥' + Number(pv.net || 0).toFixed(2),
                         '当前约定合计 ¥' + Number(pv.plans_total || 0).toFixed(2)];
            if (Math.abs(Number(pv.gap || 0)) > 0.005) {
                lines.push('差额 ' + (Number(pv.gap) > 0 ? '+' : '') + Number(pv.gap).toFixed(2)
                    + (Number(pv.gap) > 0 ? '（约定多于净额）' : '（约定少于净额）'));
            }
            lines.push('');
            (pv.rows || []).forEach(function(row) {
                var before = (row.before === null || row.before === undefined) ? '（无）' : '¥' + Number(row.before).toFixed(2);
                var after = '¥' + Number(row.after).toFixed(2);
                var mark = row.changed ? '  ← 将改' : '（不变）';
                lines.push(row.label + '：' + before + ' → ' + after + mark);
            });
            lines.push('');
            lines.push(pv.note || '');
            if (!confirm(lines.join('\n') + '\n\n确认应用对齐？')) return;
            _plansSubmit(orderId, 'POST', '/orders/' + orderId + '/plans/align', {}, prefix);
        })
        .catch(function() { showToast('网络错误，请重试', 'error'); });
}

// 列表页「待收合计」条：HTMX 筛选只替换 tbody，故按当前行 data-plan-* 重算（整页加载由服务端同口径渲染）
function updatePlansTotalBar() {
    var bar = document.getElementById('plans-total-bar');
    if (!bar) return;
    var sel = document.querySelector('.filter-bar [name="plan_state"]');
    if (!sel || sel.value !== 'outstanding') { bar.style.display = 'none'; return; }
    var count = 0, amount = 0;
    bar.style.display = '';
    document.querySelectorAll('#order-table-body tr[data-plan-count]').forEach(function(tr) {
        var c = parseInt(tr.getAttribute('data-plan-count') || '0', 10);
        if (c > 0) { count += c; amount += parseFloat(tr.getAttribute('data-plan-amount') || '0'); }
    });
    bar.innerHTML = '待收合计 <strong class="mono">¥' + amount.toFixed(2) + '</strong>（'
        + count + ' 笔）<span class="plans-total-note">本页订单的未核销约定金额汇总，不作任何时间提醒</span>';
}

// 约定变更事件（服务端 HX-Trigger plansChanged；fetch 路径不走 HTMX，故两处都监听）
document.addEventListener('plansChanged', updatePlansTotalBar);
document.addEventListener('htmx:afterSwap', updatePlansTotalBar);

// 事件委托：记一笔 / 快速生成 / 已到账 / 行编辑 / 行保存 / 行取消 / 行删除
document.addEventListener('click', function(e) {
    var card = e.target.closest('[data-payment-card="plans"]');
    if (!card) return;
    var orderId = parseInt(card.getAttribute('data-order-id'), 10);
    var prefix = _payCardPrefix(card, 'plans');

    if (e.target.closest('.btn-plans-add')) {
        var payload = _plansReadInputs(
            card.querySelector('.plans-add-label'),
            card.querySelector('.plans-add-amount'),
            card.querySelector('.plans-add-month'));
        if (payload) _plansSubmit(orderId, 'POST', '/orders/' + orderId + '/plans', payload, prefix);
        return;
    }
    if (e.target.closest('.btn-plans-quick')) { addPlanFromDeposit(orderId, prefix); return; }
    if (e.target.closest('.btn-plans-settle')) {
        var srow = e.target.closest('.plan-row');
        var sid = srow && parseInt(srow.getAttribute('data-plan-id'), 10);
        if (sid) settlePlan(orderId, sid, prefix);
        return;
    }
    if (e.target.closest('.btn-plans-edit')) {
        var row = e.target.closest('.plan-row');
        if (row) _plansRowToEdit(row);
        return;
    }
    if (e.target.closest('.btn-plans-save')) {
        var erow = e.target.closest('.plan-row');
        var pid = erow && parseInt(erow.getAttribute('data-plan-id'), 10);
        var epayload = _plansReadInputs(
            erow.querySelector('.plans-edit-label'),
            erow.querySelector('.plans-edit-amount'),
            erow.querySelector('.plans-edit-month'));
        if (pid && epayload) _plansSubmit(orderId, 'PUT', '/orders/' + orderId + '/plans/' + pid, epayload, prefix);
        return;
    }
    if (e.target.closest('.btn-plans-cancel')) { refreshPlansCard(orderId, prefix); return; }
    if (e.target.closest('.btn-plans-del')) {
        var drow = e.target.closest('.plan-row');
        var did = drow && parseInt(drow.getAttribute('data-plan-id'), 10);
        if (!did) return;
        // 卡 272：删约定级联删除绑定流水，提示连带笔数
        var bound = parseInt(drow.getAttribute('data-plan-bound') || '0', 10);
        var msg = bound > 0
            ? '删除这条收款约定？将连带删除 ' + bound + ' 笔已绑定的到账流水。'
            : '删除这条收款约定？';
        if (!confirm(msg)) return;
        var unarchive = '';
        var payCard = _findPayCard('payments', prefix);
        if (payCard && payCard.getAttribute('data-archived') === '1') {
            if (confirm('本单已归档。删除约定及其到账流水后可能不再满足归档前提，是否同时取消归档？')) {
                unarchive = '?unarchive=1';
            }
        }
        _plansSubmit(orderId, 'DELETE', '/orders/' + orderId + '/plans/' + did + unarchive, undefined, prefix);
        return;
    }
});

/* ═══════════════════════════════════════════════════════
   Spec 48：费用调整卡片（违约加价 / 画师赔付 / 赠图承诺）。D5 双向 × D6 三形式。
   卡片可被 innerHTML 替换，交互走 document 事件委托（同 Spec 26/37 模式）。
   写操作成功后刷新详情整内容区（金额区/收款状态/统计卡须即时反映触点 f 的重算结果）。
   ═══════════════════════════════════════════════════════ */
function refreshFeeAdjustmentsCard(orderId, prefix) {
    prefix = prefix || '';
    var card = _findPayCard('fee', prefix);
    if (!card) return;
    var url = '/orders/' + orderId + '/fee-adjustments/panel' + (prefix ? '?card_prefix=' + encodeURIComponent(prefix) : '');
    return fetch(url)
        .then(function(r) { return r.ok ? r.text() : null; })
        .then(function(html) {
            if (!html) return;
            var fresh = new DOMParser().parseFromString(html, 'text/html')
                .getElementById(prefix + 'order-fee-adjustments-card');
            if (fresh) {
                card.replaceWith(fresh);
                if (typeof initDetailSortables === 'function') initDetailSortables();
            }
            if (window.lucide) lucide.createIcons();
        });
}

// 费用调整写操作（POST/PUT/DELETE）：成功 toast + 详情整内容区刷新 + 统计卡同步
function _feeAdjustmentsSubmit(orderId, method, url, payload, prefix) {
    var opts = { method: method, headers: { 'Content-Type': 'application/json' } };
    if (payload !== undefined) opts.body = JSON.stringify(payload);
    prefix = prefix || '';
    return dirtyFetch(url, opts)
        .then(function(res) {
            return res.json().then(function(d) { return { ok: res.ok, d: d || {} }; });
        })
        .then(function(r) {
            if (r.ok && r.d.success) {
                showToast(r.d.message || '已保存', 'success');
                // Spec 88：写成功只做局部刷新（按当前卡前缀；不调 reloadDetailContent）
                refreshFeeAdjustmentsCard(orderId, prefix);
                if (typeof refreshStatsPreservingRange === 'function') refreshStatsPreservingRange();
            } else {
                showToast(r.d.error || '保存失败', 'error');
            }
        })
        .catch(function() { showToast('网络错误，请重试', 'error'); });
}

// 新增行：按 adjust_type 条件显隐金额/折扣率输入（D6：赠图不展示金额输入）
function _feeAdjSyncAddInputs(row) {
    if (!row || !row.querySelector('.fee-adj-add-type')) return;
    var type = row.querySelector('.fee-adj-add-type').value;
    var amountEl = row.querySelector('.fee-adj-add-amount');
    var rateEl = row.querySelector('.fee-adj-add-rate');
    var dirEl = row.querySelector('.fee-adj-add-direction');
    var dir = dirEl ? dirEl.value : 'sub';
    // 形式可选集合随方向变化：add 只允许 fixed（百分比涨价语义不明，后端显式拒绝）；
    // sub 允许 fixed/percent/gift。前端同步下拉选项，减少无效提交。
    if (dirEl) {
        var allowed = dir === 'add' ? ['fixed'] : ['fixed', 'percent', 'gift'];
        var typeSel = row.querySelector('.fee-adj-add-type');
        Array.prototype.forEach.call(typeSel.options, function (opt) {
            opt.hidden = allowed.indexOf(opt.value) === -1;
            if (allowed.indexOf(opt.value) === -1 && opt.selected) {
                typeSel.value = allowed[0];
            }
        });
        type = typeSel.value;
    }
    if (amountEl) amountEl.style.display = (type === 'fixed') ? '' : 'none';
    if (rateEl) rateEl.style.display = (type === 'percent') ? '' : 'none';
}

document.addEventListener('click', function (e) {
    var card = e.target.closest('[data-payment-card="fee"]');
    if (!card) return;
    var orderId = parseInt(card.getAttribute('data-order-id'), 10);
    if (!orderId) return;
    var prefix = _payCardPrefix(card, 'fee');

    // 新增一条
    if (e.target.closest('.btn-fee-adj-add')) {
        var addRow = card.querySelector('.fee-adj-add-row');
        var type = addRow.querySelector('.fee-adj-add-type').value;
        var direction = addRow.querySelector('.fee-adj-add-direction').value;
        var payload = {
            direction: direction,
            adjust_type: type,
            breach_party: addRow.querySelector('.fee-adj-add-party').value || null,
            reason: (addRow.querySelector('.fee-adj-add-reason').value || '').trim() || null
        };
        if (type === 'fixed') {
            var amount = parseFloat(addRow.querySelector('.fee-adj-add-amount').value);
            if (!(amount > 0)) { showToast('定额金额须大于 0', 'error'); return; }
            payload.amount = amount;
        } else if (type === 'percent') {
            var pct = parseFloat(addRow.querySelector('.fee-adj-add-rate').value);
            if (!(pct > 0 && pct <= 100)) { showToast('折扣率须在 0~100 之间', 'error'); return; }
            payload.rate = pct / 100;   // 后端口径 (0, 1]
        }
        // 默认「计划中」：执行须显式点击（金额进入公式是重大口径变更，禁默认执行）
        payload.status = 'planned';
        _feeAdjustmentsSubmit(orderId, 'POST', '/orders/' + orderId + '/fee-adjustments', payload, prefix);
        return;
    }
    // 执行 / 取消（状态迁移走后端校验：cancelled 终态不可复活）
    if (e.target.closest('.btn-fee-adj-execute')) {
        var erow = e.target.closest('.fee-adj-row');
        var eid = erow && parseInt(erow.getAttribute('data-adj-id'), 10);
        if (eid && confirm('执行这条调整？执行后将重算应报总额 / 手续费 / 应收净额，并按真实流水重判收款状态。')) {
            _feeAdjustmentsSubmit(orderId, 'PUT',
                '/orders/' + orderId + '/fee-adjustments/' + eid, { status: 'executed' }, prefix);
        }
        return;
    }
    if (e.target.closest('.btn-fee-adj-cancel')) {
        var crow = e.target.closest('.fee-adj-row');
        var cid = crow && parseInt(crow.getAttribute('data-adj-id'), 10);
        if (cid && confirm('取消这条调整？已执行的调整取消后将按原口径重算金额。')) {
            _feeAdjustmentsSubmit(orderId, 'PUT',
                '/orders/' + orderId + '/fee-adjustments/' + cid, { status: 'cancelled' }, prefix);
        }
        return;
    }
    // 删除
    if (e.target.closest('.btn-fee-adj-del')) {
        var drow = e.target.closest('.fee-adj-row');
        var did = drow && parseInt(drow.getAttribute('data-adj-id'), 10);
        if (did && confirm('删除这条调整记录？')) {
            _feeAdjustmentsSubmit(orderId, 'DELETE',
                '/orders/' + orderId + '/fee-adjustments/' + did, undefined, prefix);
        }
        return;
    }
});

// 新增行方向/形式变化 → 条件输入同步（change 委托：卡片 innerHTML 替换后无需重绑）
document.addEventListener('change', function (e) {
    var row = e.target.closest('.fee-adj-add-row');
    if (!row) return;
    if (e.target.classList.contains('fee-adj-add-direction')
            || e.target.classList.contains('fee-adj-add-type')) {
        _feeAdjSyncAddInputs(row);
    }
});

/* ═══════════════════════════════════════════════════════════
   卡 244：orders/detail.html 内联脚本迁入（纯移动；Jinja→__pageConfig）
   ═══════════════════════════════════════════════════════════ */
/* ═══════════════════════════════════════════════════════
   Spec 79：收款约定 / 收款流水 / 费用调整 拖动排序（SortableJS）
   - 三个列表各自 Sortable 实例化（拖动手柄 = .drag-handle）
   - 拖动结束收集当前 DOM 顺序的 id 列表 → POST 到 /reorder 保存 → 刷新卡片
   - 幂等：容器已有实例则跳过（列表 DOM 替换后须重新 init）
   ═══════════════════════════════════════════════════════ */
var _detailSortables = [];

function _initOneSortable(cardEl, kind, selector, rowSel, idAttr, urlFn, onDone) {
    if (!cardEl) return;
    var list = cardEl.querySelector(selector);
    if (!list || typeof Sortable === 'undefined') return;
    if (list.dataset.wfSortBound === '1') return;   // 同一 DOM 不重复绑定
    list.dataset.wfSortBound = '1';
    var s = Sortable.create(list, {
        draggable: rowSel,
        handle: '.drag-handle',
        filter: '.plan-row-editing, .payment-row-editing, .plan-head',
        preventOnFilter: false,   // 禁止拖动编辑态行，但不拦截 mousedown 默认聚焦（否则输入框无法点击）
        animation: 150,
        ghostClass: 'sortable-ghost',
        dragClass: 'sortable-drag',
        onEnd: function (evt) {
            if (evt.oldIndex === evt.newIndex) return;
            var rows = list.querySelectorAll(rowSel);
            var ids = [];
            for (var i = 0; i < rows.length; i++) ids.push(rows[i].getAttribute(idAttr));
            var orderId = cardEl.getAttribute('data-order-id') || (window.__pageConfig && window.__pageConfig.order_id);
            var prefix = _payCardPrefix(cardEl, kind);
            dirtyFetch(urlFn(orderId), {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ ids: ids })
            }).then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d || {} }; }); })
              .then(function (r) {
                  if (r.ok && r.d.success) {
                      showToast(r.d.message || '顺序已保存', 'success');
                      if (typeof onDone === 'function') onDone(orderId, prefix);
                  } else {
                      showToast((r.d && r.d.error) || '排序失败', 'error');
                      if (typeof onDone === 'function') onDone(orderId, prefix, true);
                  }
              }).catch(function () { showToast('网络错误，请重试', 'error'); });
        }
    });
    _detailSortables.push(s);
}

function initDetailSortables() {
    // Spec 88：按 [data-payment-card] 全量初始化（页面可能同时存在详情页只读卡 + 弹窗/编辑页可编辑卡）。
    // 详情页的只读卡不渲染写按钮，也因此不绑定拖拽（否则只读页仍能拖动排序）。
    var kinds = [
        ['plans', '.record-list', '.plan-row', 'data-plan-id', 'plans/reorder', refreshPlansCard],
        ['payments', '.record-list', '.payment-row', 'data-payment-id', 'payments/reorder', refreshPaymentsCard],
        ['fee', '.fee-detail-body', '.fee-adj-row', 'data-adj-id', 'fee-adjustments/reorder', refreshFeeAdjustmentsCard]
    ];
    kinds.forEach(function (k) {
        document.querySelectorAll('[data-payment-card="' + k[0] + '"]').forEach(function (cardEl) {
            if (!cardEl.querySelector('.drag-handle')) return;   // 只读卡（详情页）不初始化拖拽
            // 弹窗里折叠的流水/费用调整卡：details 未展开时容器不可见，Sortable 仍可初始化
            _initOneSortable(cardEl, k[0], k[1], k[2], k[3],
                (function (path) { return function (oid) { return '/orders/' + oid + '/' + path; }; })(k[4]),
                k[5] && function (oid, prefix) { if (typeof k[5] === 'function') k[5](oid, prefix); });
        });
    });
}

function orderDetailPageInit() {
// P18-F7：全页表单保存命中「过去时间+完成」→ redirect 带 ?archive_confirm=1，加载后自动弹归档确认
(function() {
    var params = new URLSearchParams(window.location.search);
    // P19-F12：已归档订单不再触发 archiveOrder（避免归档→取消归档循环）
    var isArchived = window.__pageConfig.is_archived;
    if (params.get('archive_confirm') === '1' && !isArchived && typeof archiveOrder === 'function') {
        setTimeout(function() { archiveOrder(window.__pageConfig.order_id, false); }, 200);
    }
})();

// 详情页作品图灯箱（组内导航，P15e）
(function() {
    var detailItems = Array.prototype.slice.call(document.querySelectorAll('#detail-gallery .gallery-item'));
    var idx = 0;
    var lb = document.getElementById('detail-lightbox');

    window.openDetailLightbox = function(itemEl) {
        if (detailItems.length === 0) return;
        idx = detailItems.indexOf(itemEl);
        if (idx < 0) idx = 0;
        showDetailImage();
        lb.style.display = 'flex';
        document.body.style.overflow = 'hidden';
    };
    window.closeDetailLightbox = function() {
        lb.style.display = 'none';
        document.body.style.overflow = '';
    };
    function showDetailImage() {
        var item = detailItems[idx];
        if (!item) return;
        document.getElementById('detail-lightbox-img').src = item.dataset.fullUrl;
        document.getElementById('detail-lightbox-info').textContent = item.dataset.title || '';
        document.getElementById('detail-lightbox-counter').textContent = (idx + 1) + ' / ' + detailItems.length;
    }
    window.detailLightboxPrev = function() {
        if (detailItems.length === 0) return;
        idx = (idx - 1 + detailItems.length) % detailItems.length;
        showDetailImage();
    };
    window.detailLightboxNext = function() {
        if (detailItems.length === 0) return;
        idx = (idx + 1) % detailItems.length;
        showDetailImage();
    };
    // onceBind：boosted 导航重执行本脚本时防重复挂载；lb 动态解析，跨导航有效
    onceBind(document, 'keydown', 'order-detail-lightbox-keys', function(e) {
        var lbEl = document.getElementById('detail-lightbox');
        if (!lbEl || lbEl.style.display === 'none') return;
        if (e.key === 'Escape') window.closeDetailLightbox();
        else if (e.key === 'ArrowLeft') window.detailLightboxPrev();
        else if (e.key === 'ArrowRight') window.detailLightboxNext();
    });
})();

// 详情页问号浮层（.tip-trigger / .header-tip）：initPortalTooltips 定义在 settings.js（全局加载），
// 此前只在设置页初始化——订单详情页的收款约定/流水问号悬停无反应（卡 308 引入 .tip-trigger 时漏接）。
if (typeof initPortalTooltips === 'function') initPortalTooltips();

// Spec 79：拖动排序初始化（约定 / 流水 / 费用调整 三张卡片）
if (typeof initDetailSortables === 'function') initDetailSortables();
}

