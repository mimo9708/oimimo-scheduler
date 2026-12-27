/**
 * oimimo scheduler — orders-form.js（2026-10-23 自 orders.js 按域拆分）
 * 职责：订单/模板表单域——交付天数联动、财务试算预览、阶段流程编辑、双模式日期切换、
 *       收款方式提示、行内颜色选择器、模板操作、工期徽标、统一初始化 initOrderFormBehaviors。
 * 依赖：core.js / orders.js（运行时解析）。加载顺序第四。
 */
/* ═══════════════════════════════════════════════════════════
   Spec 39：交付天数推算 DDL（D1 纯前端不落库，end = start + N 自然日）
   天数输入无 name 属性，不提交后端；days/start 任一变化且 days 非空 → 覆盖 end（D3）；
   end 手改不反推；end 在 datetime-local 模式保留原 HH:MM 只换日期（D4）。
   ═══════════════════════════════════════════════════════════ */
function addDaysToDate(dateStr, n) {
    var parts = String(dateStr || '').slice(0, 10).split('-');
    if (parts.length !== 3) return '';
    var y = +parts[0], m = +parts[1], d = +parts[2];
    if (!y || !m || !d) return '';
    var dt = new Date(y, m - 1, d + n);
    if (isNaN(dt.getTime())) return '';
    return dt.getFullYear() + '-' + String(dt.getMonth() + 1).padStart(2, '0') + '-' + String(dt.getDate()).padStart(2, '0');
}

function initDeliveryDays(scope) {
    var root = (scope && scope.querySelectorAll) ? scope : document;
    root.querySelectorAll('[data-delivery-days]').forEach(function (daysEl) {
        if (daysEl._deliveryDaysInit) return;
        daysEl._deliveryDaysInit = true;
        var form = daysEl.closest('form');
        if (!form) return;
        var startEl = form.querySelector('[name="scheduled_start"]');
        var endEl = form.querySelector('[name="scheduled_end"]');
        if (!startEl || !endEl) return;

        function recompute() {
            var raw = String(daysEl.value || '').trim();
            if (raw === '' || !startEl.value) return;
            var n = Number(raw);
            if (!Number.isInteger(n) || n < 0 || n > 365) return;
            var baseDate = addDaysToDate(startEl.value, n);
            if (!baseDate) return;
            if (endEl.type === 'datetime-local') {
                endEl.value = baseDate + (endEl.value && endEl.value.indexOf('T') !== -1 ? endEl.value.slice(10) : 'T00:00');
            } else {
                endEl.value = baseDate;
            }
            endEl.dispatchEvent(new Event('change', { bubbles: true }));
        }
        daysEl.addEventListener('input', recompute);
        startEl.addEventListener('change', recompute);
    });
}

/* ═══════════════════════════════════════════════════════
   Spec 44（A02）：订单/模板表单统一行为（五套表单共用，公式单一事实源收敛）
   - 财务试算预览：POST /api/finance/preview → db._calc_financials（前端零公式副本；
     200ms 防抖；plain 布局无预览格自动跳过）
   - 平台/直接模式切换：显隐 + 隐藏块 disabled（防重复 name 覆盖 → 金额膨胀）
   - 客户默认折扣带入；来源变化按 DEFAULT_FEES 填默认费率（#43：仅来源真正
     变化时覆盖——编辑打开不覆盖快照、手改后不被强制改回）
   - DateTimeToggle / initDeliveryDays / 收款方式提示 统一初始化（修阶段 0 迁移时
     form.html __pageInit 被删的回归：完整页日期切换与交付天数恢复）
   - 事件委托绑 document（Spec 26 模式，innerHTML 局部替换无需重绑）
   - 初始化双路径：runPageInit（整页/boosted 导航）+ htmx:afterSwap（弹窗内容注入）
   ═══════════════════════════════════════════════════════ */

// 片段配置（_form_fields.html 隐藏 div；属性单引号包裹，|tojson 双引号不会截断）
function _formConfig(root) {
    var el = (root || document).querySelector('[data-order-form-config]');
    if (!el) return null;
    function _json(attr, dflt) {
        try { var v = JSON.parse(el.getAttribute(attr) || 'null'); return v || dflt; }
        catch (e) { return dflt; }
    }
    // 客户折扣映射：id → discount_pct（两个平行数组 zip；Jinja 无字典推导式）
    var ids = _json('data-customer-ids', []);
    var pcts = _json('data-customer-discounts', []);
    var map = {};
    for (var i = 0; i < ids.length; i++) map[String(ids[i])] = pcts[i];
    return {
        platformSources: _json('data-platform-sources', []),
        defaultFees: _json('data-default-fees', {}),
        refundStage: el.getAttribute('data-refund-stage') || '',
        stageFlows: _json('data-stage-flows', []),
        stageLabels: _json('data-stage-labels', {}),
        customerDiscounts: map
    };
}

// 财务输入取值：只读未 disabled 的——split 隐藏块 disabled，天然不计入试算
function _financeVal(form, name) {
    var el = form.querySelector('[name="' + name + '"]:not([disabled])');
    return el ? (el.value || '') : '';
}

// 平台判定：来源输入值渲染自 |source_label（标签空间），与 PLATFORM_SOURCES（标签集）比较
function _isPlatformSrc(src, cfg) {
    return !!src && cfg.platformSources.indexOf(src) !== -1;
}

function _setDisabled(block, disabled) {
    var els = block.querySelectorAll('input, select, textarea');
    for (var i = 0; i < els.length; i++) els[i].disabled = disabled;
}

// 模式切换：split 双块显隐 + 隐藏块 disabled；merged 费率字段/两块预览显隐
function financeToggleMode(form, cfg) {
    var src = _financeVal(form, 'source');
    var plat = _isPlatformSrc(src, cfg);
    var platBlock = form.querySelector('[data-finance-block="platform"]');
    if (platBlock) {
        platBlock.style.display = plat ? '' : 'none';
        var dirBlock = form.querySelector('[data-finance-block="direct"]');
        if (dirBlock) {
            dirBlock.style.display = plat ? 'none' : '';
            _setDisabled(platBlock, !plat);
            _setDisabled(dirBlock, plat);
        }
    }
    // 平台专属字段（手续费、有平台留档等）可能有多个，必须全部显隐
    var feeFields = form.querySelectorAll('[data-finance-fee-field]');
    for (var fi = 0; fi < feeFields.length; fi++) feeFields[fi].style.display = plat ? '' : 'none';
    // 平台留档金额输入框：平台单且勾了「有平台留档」才显示；非平台单强制隐藏
    var paWrap = form.querySelector('[data-platform-amount-wrap]');
    if (paWrap) {
        var paCb = form.querySelector('[data-platform-amount-toggle]');
        paWrap.style.display = (plat && paCb && paCb.checked) ? '' : 'none';
    }
    // 2026-12-24 用户反馈：merged（新建弹窗）平台单显示「平台收入」、隐藏定金/尾款；
    // 直接单反之。两行互斥显隐并互斥 disabled（同名 deposit 只提交可见那行，避免重复 name 覆盖）。
    var mPlatRow = form.querySelector('[data-merged-plat-row]');
    var mDirRow = form.querySelector('[data-merged-direct-row]');
    if (mPlatRow && mDirRow) {
        mPlatRow.style.display = plat ? '' : 'none';
        mDirRow.style.display = plat ? 'none' : '';
        // 注意：隐藏行必须 disabled，否则同一 name="deposit" 两行同时提交、后一行覆盖前一行。
        // 用 CSS 显隐 + disabled；首屏服务端已渲染对应 disabled，故初始化时同步。
        _setDisabled(mPlatRow, !plat);
        _setDisabled(mDirRow, plat);
        // 补充 A：三价反馈行随直接行显隐；平台单时强制隐藏（内容由 _tpFeedback 管）
        var mFed = form.querySelector('[data-three-price-feedback]');
        if (mFed && plat) mFed.style.display = 'none';
    }
    var pvPlat = form.querySelector('[data-preview-block="platform"]');
    if (pvPlat) pvPlat.style.display = plat ? '' : 'none';
    var pvDir = form.querySelector('[data-preview-block="direct"]');
    if (pvDir) pvDir.style.display = plat ? 'none' : '';
    // #43：初始化只记录基线来源（不覆盖费率）；之后仅来源真正变化才填默认费率
    if (form.__lastSource === undefined) {
        form.__lastSource = src;
    } else if (form.__lastSource !== src) {
        if (plat && src) {
            var pctEl = form.querySelector('[name="platform_fee_pct"]');
            var fee = cfg.defaultFees[src];
            if (pctEl && fee !== undefined && fee !== null) pctEl.value = Number(fee).toFixed(1);
        }
        form.__lastSource = src;
    }
}

// 试算预览（200ms 防抖；plain 布局无 [data-preview] 格，直接跳过）
function financeRefreshPreview(form) {
    if (!form || !form.querySelector('[data-preview]')) return;
    if (form.__previewTimer) clearTimeout(form.__previewTimer);
    form.__previewTimer = setTimeout(function () { _financePostPreview(form); }, 200);
}

function _financePostPreview(form) {
    var cfg = _formConfig(form);
    if (!cfg) return;
    var payload = {
        source: _financeVal(form, 'source'),
        deposit: _financeVal(form, 'deposit') || '0',
        balance: _financeVal(form, 'balance') || '0',
        discount_pct: _financeVal(form, 'discount_pct') || null,
        discount_rounding: _financeVal(form, 'discount_rounding') || null,
        platform_fee_pct: _financeVal(form, 'platform_fee_pct') || null,
        platform_amount: _financeVal(form, 'platform_amount') || null
    };
    // 2026-12-23（方案 A）：编辑既有订单时把 order_id 带上，后端据此纳入该单
    // 「已执行」费用调整（客户加价 / 整单折扣 / 画师赔付），公式条与详情页同口径；
    // 新建订单（模板/新建弹窗）无 order_id → 后端保持原行为。
    var cfgEl = form.querySelector('[data-order-form-config]');
    var oid = cfgEl && cfgEl.getAttribute('data-order-id');
    if (oid) payload.order_id = oid;
    fetch('/api/finance/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
    }).then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { if (d) financeRenderPreview(form, d); })
      .catch(function () { /* 预览失败静默：不阻断填写；保存链路仍以服务端计算为准 */ });
}

function financeRenderPreview(form, d) {
    var cells = form.querySelectorAll('[data-preview]');
    for (var i = 0; i < cells.length; i++) {
        var k = cells[i].getAttribute('data-preview');
        if (d[k] === undefined) continue;
        var v = Number(d[k]);
        cells[i].textContent = isNaN(v) ? '0' : v.toFixed(2);
    }
    // 「应收净额怎么算」步骤链：后端 steps 唯一事实源，前端零公式副本
    var boxes = form.querySelectorAll('[data-preview-steps]');
    // 2026-12-23（方案 A）：kind 新增 add（客户加价，+）、relief（整单折扣，−）、
    // sub_fixed（画师赔付，−）——金额恒为正、运算符由 kind 决定。
    var ops = { discount: '−', add: '+', relief: '−', sub_fixed: '−', fee: '−', result: '=' };
    for (var b = 0; b < boxes.length; b++) {
        var box = boxes[b];
        box.textContent = '';
        if (!Array.isArray(d.steps)) continue;
        d.steps.forEach(function (s, idx) {
            if (idx > 0) {
                var op = document.createElement('span');
                op.className = 'calc-op';
                op.textContent = ops[s.kind] || '−';
                box.appendChild(op);
            }
            var item = document.createElement('span');
            item.className = 'calc-item' + (s.kind === 'result' ? ' calc-item-result' : '');
            var val = document.createElement('b');
            val.className = 'mono';
            val.textContent = '¥' + Number(s.amount || 0).toFixed(2);
            var cap = document.createElement('i');
            cap.textContent = s.label || '';
            item.appendChild(val);
            item.appendChild(cap);
            box.appendChild(item);
        });
    }
}

var FINANCE_FIELDS = ['deposit', 'balance', 'platform_fee_pct', 'platform_amount', 'discount_pct', 'discount_rounding'];

// 委托处理：来源 → 模式切换 + 试算；客户 → 折扣带入 + 试算；财务字段 → 试算；
// 阶段流程预设 → stageFlowPresetChange（先于财务分支判断，互不重叠）
function _orderFormInputDelegate(t) {
    if (!t || !t.closest) return;
    if (t.hasAttribute && t.hasAttribute('data-stage-flow-preset')) {
        stageFlowPresetChange(t);
        return;
    }
    var form = t.closest('form');
    if (!form) return;
    var cfg = _formConfig(form);
    if (!cfg) return;
    var name = t.getAttribute('name');
    if (name === 'source') {
        financeToggleMode(form, cfg);
        financeRefreshPreview(form);
        return;
    }
    if (name === 'customer_id') {
        // 客户默认折扣带入（清空选择 = 清空折扣）
        var discEl = form.querySelector('[name="discount_pct"]');
        if (discEl) {
            var v = t.value && cfg.customerDiscounts[t.value];
            discEl.value = (v !== undefined && v !== null) ? v : '';
        }
        financeRefreshPreview(form);
        return;
    }
    if (FINANCE_FIELDS.indexOf(name) !== -1) financeRefreshPreview(form);
}
document.addEventListener('input', function (e) { _orderFormInputDelegate(e.target); });
document.addEventListener('change', function (e) { _orderFormInputDelegate(e.target); });

// 表单级财务初始化：同步显隐态（服务端渲染已对，双保险）+ 首屏试算
function _initFormFinance(form) {
    if (form.__spec44Init) return;
    var cfg = _formConfig(form);
    if (!cfg) return;
    form.__spec44Init = true;
    financeToggleMode(form, cfg);
    threePriceInit(form);
    financeRefreshPreview(form);
}

/* ── Spec 87：一次收清（simple）时隐藏定金/尾款输入，只留总价；切回多次收款恢复 ──
   simple 语义：只填总价；落库仍 deposit=总价, balance=0（保 INV-2 income=deposit+balance）。
   只作用于直接单（非平台）块；平台块不动。 */
function _wfDepositFieldsToggle(form, mode) {
    if (!form) return;
    // 补充 A（2026-12-24）：新建弹窗 merged 布局用 [data-merged-direct-row]，同样兼容
    var direct = form.querySelector('[data-finance-block="direct"]')
              || form.querySelector('[data-merged-direct-row]');
    if (!direct) return;
    var dep = direct.querySelector('[name="deposit"]');
    var bal = direct.querySelector('[name="balance"]');
    var total = direct.querySelector('[data-total]');
    if (!dep || !bal || !total) return;
    var depGroup = dep.closest ? dep.closest('.form-group') : null;
    var balGroup = bal.closest ? bal.closest('.form-group') : null;
    if (mode === 'simple') {
        // 以总价为全额：deposit = 总价, balance = 0
        var t = parseFloat(total.value);
        if (isNaN(t)) t = _tpNum(dep.value) + _tpNum(bal.value);
        if (t !== 0 || dep.value === '' || dep.value === '0') {
            form.__tpSkip = true;
            dep.value = _tpFmt(t);
            bal.value = 0;
            form.__tpSkip = false;
        }
        if (depGroup) depGroup.style.display = 'none';
        if (balGroup) balGroup.style.display = 'none';
        // 补充 A：一次收清只走总价，隐藏三价提示（「尾款 = 总价 − 定金」在此模式无意义）
        var fedS = form.querySelector('[data-three-price-feedback]');
        if (fedS) fedS.style.display = 'none';
    } else {
        if (depGroup) depGroup.style.display = '';
        if (balGroup) balGroup.style.display = '';
    }
}

/* ── Spec 69 卡 301：直接单三价联动（总价 ↔ 定金 ↔ 尾款） ──
   原则：总价为「联动量」不落库（无 name）；落库仍 deposit + balance，
   income = deposit + balance 不变式由后端 calc_financials 保证。
   这里的加减只是「三输入框值一致性」维护，非金额公式副本
   （手续费/折扣/应收净额仍走后端 /api/finance/preview）。 */
function _threePriceFields(form) {
    // 补充 A（2026-12-24）：新建弹窗用 merged 布局，直接行是 [data-merged-direct-row]
    // （没有 data-finance-block 外层）；先找 split/workflow 的 direct 块，没有则回落 merged 行。
    var direct = form.querySelector('[data-finance-block="direct"]')
              || form.querySelector('[data-merged-direct-row]');
    if (!direct) return null;
    var total = direct.querySelector('[data-total]');
    var deposit = direct.querySelector('[name="deposit"]');
    var balance = direct.querySelector('[name="balance"]');
    if (!total || !deposit || !balance) return null;
    return { total: total, deposit: deposit, balance: balance };
}
function _tpNum(v) { var n = parseFloat(v); return isNaN(n) ? 0 : n; }
function _tpFmt(n) { return (Math.round(n * 100) / 100); }
function _tpFeedback(form, msg, isError) {
    var fb = form.querySelector('[data-three-price-feedback]');
    if (!fb) return;
    if (!msg) {
        // Spec 69 卡 308：workflow 布局带 data-default——无提示时回落到常态文案而非整条隐藏
        //（原型 price-feedback 常驻右侧「尾款 = 总价 − 定金」）；split 布局无此属性，行为不变。
        if (fb.getAttribute('data-default')) {
            fb.style.display = '';
            fb.style.color = '';
            fb.textContent = fb.getAttribute('data-default');
            return;
        }
        fb.style.display = 'none'; fb.textContent = ''; return;
    }
    fb.style.display = '';
    fb.style.color = isError ? 'var(--color-danger)' : 'var(--color-text-tertiary)';
    fb.textContent = msg;
}
function threePriceInit(form) {
    var p = _threePriceFields(form);
    if (!p) return;
    if (form.__tpBound) return;
    form.__tpBound = true;
    // 首屏：总价 = 定金 + 尾款（编辑已有直接单时回填）
    // 补充 A（2026-12-24）：新建弹窗定金/尾款初值是 "0"，不能因 truthy 误把总价填成 0；
    // 仅当定金或尾款的数值 > 0 时才回填总价。
    if (!p.total.value && (_tpNum(p.deposit.value) > 0 || _tpNum(p.balance.value) > 0)) {
        p.total.value = _tpFmt(_tpNum(p.deposit.value) + _tpNum(p.balance.value));
    }
    function onChange(e) {
        var t = e.target;
        if (form.__tpSkip) return;
        var total = _tpNum(p.total.value);
        var dep = _tpNum(p.deposit.value);
        var bal = _tpNum(p.balance.value);
        // Spec 87：一次收清模式下，总价即全额 → deposit = 总价, balance = 0
        var modeSel = form.querySelector('select[name="payment_mode"]');
        if (modeSel && modeSel.value === 'simple' && t === p.total) {
            form.__tpSkip = true;
            p.deposit.value = _tpFmt(total);
            p.balance.value = 0;
            form.__tpSkip = false;
            _tpFeedback(form, '', false);
            financeRefreshPreview(form);
            return;
        }
        if (t === p.total) {
            // 改总价 → 尾款 = 总价 − 定金；定金 > 总价 → 报错
            if (dep > total) {
                _tpFeedback(form, '定金不能超过总价 ' + total.toFixed(2) + '，请先减少定金或提高总价', true);
                form.__tpSkip = true; p.balance.value = ''; form.__tpSkip = false;
            } else {
                _tpFeedback(form, '尾款 = 总价 − 定金（' + total.toFixed(2) + ' − ' + dep.toFixed(2) + '）', false);
                form.__tpSkip = true; p.balance.value = _tpFmt(total - dep); form.__tpSkip = false;
            }
        } else if (t === p.deposit) {
            // 改定金 → 尾款 = 总价 − 定金
            if (dep > total) {
                _tpFeedback(form, '定金不能超过总价 ' + total.toFixed(2), true);
            } else {
                _tpFeedback(form, '尾款 = ' + _tpFmt(total - dep).toFixed(2), false);
                form.__tpSkip = true; p.balance.value = _tpFmt(total - dep); form.__tpSkip = false;
            }
        } else if (t === p.balance) {
            // 改尾款 → 回写总价 = 定金 + 尾款；尾款抬高总价需确认
            var nextTotal = _tpFmt(dep + bal);
            if (bal > total) {
                if (confirm('尾款 ' + bal.toFixed(2) + ' 大于当前总价 ' + total.toFixed(2) +
                    '。\n\n确认后，总价将调整为 ' + nextTotal.toFixed(2) +
                    '（定金 ' + dep.toFixed(2) + ' + 尾款 ' + bal.toFixed(2) + '）。是否继续？')) {
                    _tpFeedback(form, '已确认，总价同步为 ' + nextTotal.toFixed(2), false);
                } else {
                    form.__tpSkip = true; p.balance.value = _tpFmt(total - dep); form.__tpSkip = false;
                    _tpFeedback(form, '', false);
                    return;
                }
            } else {
                _tpFeedback(form, '总价 = 定金 + 尾款 = ' + nextTotal.toFixed(2), false);
            }
            form.__tpSkip = true; p.total.value = nextTotal; form.__tpSkip = false;
        }
        financeRefreshPreview(form);
    }
    // 绑定 input 事件（注意：change 用于来源/客户等 select；金额用 input 即时联动）
    p.total.addEventListener('input', onChange);
    p.deposit.addEventListener('input', onChange);
    p.balance.addEventListener('input', onChange);
}

/* ── 阶段流程预设（Spec 44 阶段 2，统一五套表单的内联预设脚本） ──
   统一语义：
   - 选中某流程 → hidden.stage_flow = JSON(stages)，阶段下拉重建（保留当前阶段若仍在流程内），
     退单项始终保留且 value 取配置 refund code（D9，替代陈旧 '退单' 字面量）
   - 空选项 keep（编辑态）→ hidden 恢复 data-original-flow 原始快照 + 阶段选项重建
   - 空选项 none（模板）→ hidden 清空（不指定流程），阶段选项不动
   - 初始化：新建态（无空选项且 hidden 为空）按当前选中预设同步；模板编辑态按
     data-stage-flow-automatch 自动匹配原始快照对应的预设 */

/* 卡 268 F6：快照统一读写。历史实现只写 v1 阶段数组（[{name,progress}]），切流程时
   连 flow_id 一起丢掉 → 服务端 resolver 认不出目标流程，回退出厂默认流程，表现为
   「原流程泳道消失、订单也没进目标流程」。现在统一产出 v2 快照
   {version:2, flow_id, stages:[{id,progress}]}，读取侧两种形状都吃。 */
function _flowStageList(raw) {
    // 归一为 [{id, label, progress}]；v1 数组 / v2 快照 / v2 流程均适用
    var arr = Array.isArray(raw) ? raw : (raw && Array.isArray(raw.stages) ? raw.stages : null);
    if (!arr) return null;
    return arr.map(function (s) {
        return {
            id: s.id || s.name,
            label: s.label || '',
            progress: (s.progress == null ? 0 : s.progress)
        };
    }).filter(function (s) { return !!s.id; });
}

function _parseFlowJson(text) {
    try { return _flowStageList(JSON.parse(text)); }
    catch (e) { return null; }
}

// 流程预设索引 → 稳定 flow_id（与服务端 _v1_flows_to_v2 的 flow_%03d 规则一致）
function _flowIdAt(cfg, idx) {
    var f = (cfg && cfg.stageFlows && cfg.stageFlows[idx]) || {};
    if (f.id) return f.id;
    return 'flow_' + ('000' + (idx + 1)).slice(-3);
}

function _buildFlowSnapshot(stages, flowId) {
    return JSON.stringify({
        version: 2,
        flow_id: flowId || null,
        stages: (stages || []).map(function (s) {
            return { id: s.id, progress: s.progress == null ? 0 : s.progress };
        })
    });
}

function _rebuildStageOptions(stageSelect, stages, cfg) {
    if (!stageSelect || !stages || !stages.length) return;
    var curVal = stageSelect.value;
    stageSelect.innerHTML = '';
    stages.forEach(function (s) {
        var opt = document.createElement('option');
        opt.value = s.id;
        // 卡 268 F5：自定义阶段的中文名由 stageLabels（含 stg_ 映射）提供
        opt.textContent = cfg.stageLabels[s.id] || s.label || s.id;
        if (s.id === curVal) opt.selected = true;
        stageSelect.appendChild(opt);
    });
    var retOpt = document.createElement('option');
    retOpt.value = cfg.refundStage;
    retOpt.textContent = cfg.stageLabels[cfg.refundStage] || '退单';
    if (curVal === cfg.refundStage) retOpt.selected = true;
    stageSelect.appendChild(retOpt);
}

function stageFlowPresetChange(sel) {
    var form = sel.closest('form');
    if (!form) return;
    var cfg = _formConfig(form);
    if (!cfg) return;
    var hidden = form.querySelector('[data-stage-flow-hidden]');
    var stageSelect = form.querySelector('[data-stage-select]');
    var val = sel.value;
    if (val === '') {
        var orig = hidden ? (hidden.getAttribute('data-original-flow') || '') : '';
        if (sel.getAttribute('data-preset-empty') === 'keep' && orig) {
            hidden.value = orig;
            _rebuildStageOptions(stageSelect, _parseFlowJson(orig), cfg);
        } else if (hidden) {
            hidden.value = '';
        }
        return;
    }
    var idx = parseInt(val, 10);
    var flow = cfg.stageFlows[idx];
    var stages = _flowStageList(flow);
    if (stages && stages.length) {
        // 关键：写入含 flow_id 的 v2 快照，订单才能真正归属目标流程
        if (hidden) hidden.value = _buildFlowSnapshot(stages, _flowIdAt(cfg, idx));
        _rebuildStageOptions(stageSelect, stages, cfg);
    } else if (hidden) {
        hidden.value = '';
    }
}

// 阶段流程初始化：新建态同步 hidden + 模板编辑态自动匹配预设
function _initStageFlow(form) {
    var cfg = _formConfig(form);
    if (!cfg) return;
    var sel = form.querySelector('[data-stage-flow-preset]');
    if (!sel) return;
    var hidden = form.querySelector('[data-stage-flow-hidden]');
    if (!hidden) return;
    if (!sel.getAttribute('data-preset-empty') && !hidden.value && sel.value !== '') {
        stageFlowPresetChange(sel);   // 新建态：首流程默认选中 → 同步 hidden 与阶段选项
        return;
    }
    if (!sel.hasAttribute('data-stage-flow-automatch')) return;
    var orig = hidden.getAttribute('data-original-flow') || '';
    var saved = _parseFlowJson(orig);
    if (!saved) return;
    var savedKey = saved.map(function (s) { return s.id; }).join(',');
    var matched = false;
    for (var i = 0; i < cfg.stageFlows.length; i++) {
        var stages = _flowStageList(cfg.stageFlows[i]) || [];
        var key = stages.map(function (s) { return s.id; }).join(',');
        if (savedKey === key) {
            sel.value = String(i);
            // Spec 62 卡 268：命中预设时补写 flow_id（历史 v1 快照升级为 v2），
            // 否则「只是打开编辑再保存」也会把订单打回默认流程。
            if (hidden) hidden.value = _buildFlowSnapshot(stages, _flowIdAt(cfg, i));
            _rebuildStageOptions(form.querySelector('[data-stage-select]'), stages, cfg);
            matched = true;
            break;
        }
    }
    // Spec 62 卡 266（T62.19）：模板流程不在当前预设中（历史快照）时，仍以模板快照为准——
    // 隐藏快照保持模板值，阶段下拉按模板阶段重建，避免被首流程覆盖。
    if (!matched) {
        var stageSelect = form.querySelector('[data-stage-select]');
        if (stageSelect && hidden.value) {
            _rebuildStageOptions(stageSelect, saved, cfg);
        }
    }
}

function _initDateToggles(scope) {
    if (typeof DateTimeToggle === 'undefined' || !DateTimeToggle.init) return;
    var inputs = scope.querySelectorAll('.date-field input[type="date"], .date-field input[type="datetime-local"]');
    for (var i = 0; i < inputs.length; i++) DateTimeToggle.init(inputs[i]);
}

function _initPaymentsModeHints(scope) {
    if (typeof togglePaymentsModeHint !== 'function') return;
    var sels = scope.querySelectorAll('select[name="payment_mode"]');
    for (var i = 0; i < sels.length; i++) togglePaymentsModeHint(sels[i]);
}

/* ── Spec 69 卡 308：编辑页「收款方式」原型式单选卡 ──
   单选卡只是界面呈现，提交源仍是公共片段里的 select[name="payment_mode"]（隐藏、不 disabled）。
   这里做双向同步：点单选卡 → 写回 select 并触发其 change（沿用 togglePaymentsModeHint）；
   select 变化 → 回刷单选卡。单选框不带 name（不参与提交），互斥由本函数手动维护。
   提示条文案取自 data-hint-*；已有到账记录时切回「一次收清」给出阻止说明（服务端仍会拦截）。 */
function _wfModeSwitchInit(scope) {
    var boxes = scope.querySelectorAll('[data-mode-switch]');
    for (var i = 0; i < boxes.length; i++) {
        (function (box) {
            if (box.dataset.wfBound === '1') return;
            box.dataset.wfBound = '1';
            var form = box.closest('form');
            var sel = form && form.querySelector('select[name="payment_mode"]');
            if (!sel) return;
            var hint = box.parentElement.querySelector('[data-mode-hint]');
            var radios = box.querySelectorAll('input[type="radio"]');
            var lockedSimple = box.getAttribute('data-hint-simple-locked');

            function sync() {
                for (var k = 0; k < radios.length; k++) radios[k].checked = radios[k].value === sel.value;
                _wfDepositFieldsToggle(form, sel.value);
                // Spec 87：选「多次收款」→ 立刻显示「定金模式 / 多笔自定义」结构选择（免保存）
                var sw = form.querySelector('[data-structure-wrap]');
                if (sw) sw.style.display = (sel.value === 'installment') ? '' : 'none';
                if (hint) hint.textContent = '';
            }
            box.addEventListener('change', function (e) {
                var radio = e.target.closest ? e.target.closest('input[type="radio"]') : null;
                if (!radio) return;
                for (var k = 0; k < radios.length; k++) radios[k].checked = radios[k] === radio;
                if (sel.value !== radio.value) {
                    sel.value = radio.value;
                    sel.dispatchEvent(new Event('change', { bubbles: true }));
                }
                sync();
                // Spec 87：切换「一次收清 / 多次收款」立即生效（不等到点保存）
                // 仅对已有订单（有 data-order-id）生效；新建弹窗无订单号 → 仍按保存提交。
                var oid = box.getAttribute('data-order-id');
                var curMode = box.getAttribute('data-current-mode') || '';
                if (oid && curMode && radio.value !== curMode) {
                    var target = radio.value === 'simple' ? 'simple' : 'deposit';
                    for (var m = 0; m < radios.length; m++) radios[m].disabled = true;
                    fetch('/orders/' + oid + '/structure', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ target: target })
                    }).then(function (r) { return r.json().catch(function () { return {}; }); })
                      .then(function (data) {
                          for (var n = 0; n < radios.length; n++) radios[n].disabled = false;
                          if (data && data.success) {
                              if (typeof showToast === 'function' && data.message) showToast(data.message);
                              if (window.htmx && document.getElementById('center-modal-body')) {
                                  htmx.ajax('GET', '/orders/' + oid + '/edit?inline=1',
                                            { target: '#center-modal-body' });
                              } else if (window.location && window.location.reload) {
                                  window.location.reload();
                              }
                          } else {
                              // 失败（如已有到账记录不能切一次收清）：回退单选 + 提示
                              var back = box.querySelector('input[value="' + curMode + '"]');
                              if (back) back.checked = true;
                              if (sel) sel.value = curMode;
                              sync();
                              if (typeof showToast === 'function') {
                                  showToast((data && data.error) || '切换失败', 'error');
                              }
                              if (hint) hint.textContent = (data && data.error) || '切换失败';
                          }
                      }).catch(function () {
                          for (var q = 0; q < radios.length; q++) radios[q].disabled = false;
                          var back2 = box.querySelector('input[value="' + curMode + '"]');
                          if (back2) back2.checked = true;
                          if (sel) sel.value = curMode;
                          sync();
                          if (typeof showToast === 'function') showToast('网络错误，请重试', 'error');
                      });
                }
            });
            sel.addEventListener('change', sync);
            sync();
        })(boxes[i]);
    }
}

/* ═══════════════════════════════════════════════════════════
   Spec 78：来源/类别 可点选下拉 combobox（替换原生 datalist 交互）
   - 点击 ▾ 展开全部候选（不用先打字）；输入过滤
   - 最近使用置顶：localStorage['oimimo:choice-recent:<kind>'] 记 10 个
   - 自由输入：无匹配时给「使用“xxx”」行（Enter/点击采用，值写回 input）
   - 来源候选带「平台」徽标（data-platform-sources）+ 默认费率（data-default-fees）
   - 选中写回后派发 input+change（bubbles）→ 既有财务联动/校验仍触发
   - 保留 <datalist> 仅作选项数据源（data-datalist 指向其 id）
   ═══════════════════════════════════════════════════════════ */
var CHOICE_RECENT_KEY_PREFIX = 'oimimo:choice-recent:';
var CHOICE_RECENT_MAX = 10;

function _choiceRecentGet(kind) {
    try {
        var v = JSON.parse(localStorage.getItem(CHOICE_RECENT_KEY_PREFIX + kind) || '[]');
        return Array.isArray(v) ? v.filter(function (x) { return typeof x === 'string' && x; }) : [];
    } catch (e) { return []; }
}
function _choiceRecentPush(kind, value) {
    value = String(value || '').trim();
    if (!value) return;
    try {
        var list = _choiceRecentGet(kind).filter(function (x) { return x !== value; });
        list.unshift(value);
        if (list.length > CHOICE_RECENT_MAX) list = list.slice(0, CHOICE_RECENT_MAX);
        localStorage.setItem(CHOICE_RECENT_KEY_PREFIX + kind, JSON.stringify(list));
    } catch (e) { /* 隐私模式/配额异常：忽略 */ }
}

function _choiceOptionsFromDatalist(input) {
    var id = input.getAttribute('data-datalist') || input.getAttribute('list') || '';
    var dl = id ? document.getElementById(id) : null;
    var out = [];
    if (dl) {
        dl.querySelectorAll('option').forEach(function (o) {
            var v = o.getAttribute('value');
            if (v) out.push(v);
        });
    }
    return out;
}

function _choiceOrderOptions(kind, all) {
    // 最近使用置顶（去重、仅保留仍在候选里的），其余按原顺序（= sort_order）
    var recent = _choiceRecentGet(kind).filter(function (x) { return all.indexOf(x) !== -1; });
    var rest = all.filter(function (x) { return recent.indexOf(x) === -1; });
    return recent.concat(rest);
}

function _renderChoicePanel(cb, opts) {
    // opts: { filter: string, activeIdx: number }
    var input = cb.querySelector('.combobox-input');
    var panel = _choicePanel(cb);
    if (!panel) return;
    var form = cb.closest('form');
    var cfg = form ? _formConfig(form) : null;
    var kind = cb.getAttribute('data-kind') || cb.getAttribute('data-combobox') || '';
    var all = _choiceOptionsFromDatalist(input);
    var q = String(opts.filter || '').trim().toLowerCase();
    var list = all.filter(function (v) { return !q || v.toLowerCase().indexOf(q) !== -1; });
    // 最近使用置顶排序
    list = _choiceOrderOptions(kind, list);
    var html = '';
    var idx = 0;
    list.forEach(function (v) {
        var active = idx === opts.activeIdx ? ' is-active' : '';
        var badge = '';
        if (kind === 'source' && cfg && _isPlatformSrc(v, cfg)) {
            var fee = cfg.defaultFees && cfg.defaultFees[v] != null ? cfg.defaultFees[v] : null;
            badge = '<span class="combobox-badge">平台' + (fee != null ? '·' + fee + '%' : '') + '</span>';
        }
        html += '<div class="combobox-option' + active + '" role="option" data-value="' + escHtml(v) + '">' +
                '<span class="combobox-option-label">' + escHtml(v) + '</span>' + badge + '</div>';
        idx++;
    });
    // 无匹配且输入了非空文本 → 给「使用“xxx”」行（自由输入采用）
    if (!list.length && q) {
        // 用原始输入（保留大小写）
        var raw = String(opts.filter || '').trim();
        html += '<div class="combobox-option combobox-use-new' + (opts.activeIdx === -1 ? ' is-active' : '') +
                '" role="option" data-value="' + escHtml(raw) + '" data-use-new="1">使用“' + escHtml(raw) + '”</div>';
    }
    panel.innerHTML = html;
}

// Spec 87 fix2：面板 portal 到 body 顶层（脱离 .section-body 的 container-type 层叠上下文，
// 否则面板的 z-index 只在那个层叠上下文内有效，会被后面的 card 盖住点不到）。
// 面板引用存 cb._panelEl，所有读取处都走这里。
function _choicePanel(cb) {
    return cb && (cb._panelEl || cb.querySelector('.combobox-panel'));
}

function _choiceSelect(cb, value) {
    var input = cb.querySelector('.combobox-input');
    if (!input) return;
    var kind = cb.getAttribute('data-kind') || '';
    input.value = value;
    _choiceRecentPush(kind, value);
    _choiceClose(cb);
    // 关闭后短保护：避免随后 input 重新聚焦（或 mousedown 落点）立刻又展开面板
    cb._choiceSkipFocusUntil = Date.now() + 350;
    // 派发 input + change（bubbles）→ 财务联动/校验仍触发（input 需被自家 handler 忽略，防重开面板）
    cb._choiceSuppressInput = true;
    try { input.dispatchEvent(new Event('input', { bubbles: true })); } catch (e) {}
    cb._choiceSuppressInput = false;
    try { input.dispatchEvent(new Event('change', { bubbles: true })); } catch (e) {}
}

function _choiceOpen(cb) {
    var panel = _choicePanel(cb);
    var input = cb.querySelector('.combobox-input');
    if (!panel || !input) return;
    // 关闭其它已开的 combobox
    document.querySelectorAll('.combobox.is-open').forEach(function (o) { if (o !== cb) _choiceClose(o); });
    // Spec 87 fix2：面板 portal 到 body 顶层——.wf .section-body 的 container-type 是层叠上下文，
    // 面板留在里面就算 z-index 再高也会被后面的卡片盖住（且 fixed 包含块变成 section-body）。
    if (panel.parentElement !== document.body) document.body.appendChild(panel);
    cb.classList.add('is-open');
    input.setAttribute('aria-expanded', 'true');
    panel.classList.remove('hidden');
    // Spec 87 fix：面板用 position:fixed 按输入框矩形定位，避免被 .section-card / 弹窗等
    // overflow:hidden 容器裁切；空间不够时向上展开。
    _choicePositionPanel(cb, panel, input);
    // 打开时先不按输入过滤（显示全部），但若输入框有值则预选它
    var cur = (input.value || '').trim();
    cb._choiceFilter = '';
    cb._choiceActive = -1;
    _renderChoicePanel(cb, { filter: '', activeIdx: -1 });
    _choicePositionPanel(cb, panel, input);
    // 把当前值对应行标为 active（若存在）
    var opts = panel.querySelectorAll('.combobox-option');
    for (var i = 0; i < opts.length; i++) {
        if (opts[i].getAttribute('data-value') === cur) { cb._choiceActive = i; opts[i].classList.add('is-active'); break; }
    }
}

// Spec 87 fix2：combobox 面板 portal 到 body 后按视口坐标 fixed 定位。
// 面板已不在任何 transform/container-type 祖先内 → 视口即包含块，直接用 rect。
function _choicePositionPanel(cb, panel, input) {
    if (!panel || !input) return;
    var r = input.getBoundingClientRect();
    var gap = 4;
    var vw = window.innerWidth || document.documentElement.clientWidth;
    var vh = window.innerHeight || document.documentElement.clientHeight;
    var maxH = 260;
    var spaceBelow = vh - r.bottom - gap - 8;
    var spaceAbove = r.top - gap - 8;
    var openUp = spaceBelow < Math.min(maxH, 160) && spaceAbove > spaceBelow;
    panel.style.position = 'fixed';
    panel.style.right = 'auto';
    panel.style.bottom = 'auto';
    panel.style.width = Math.min(r.width, vw - 16) + 'px';
    panel.style.maxHeight = Math.max(120, Math.min(maxH, openUp ? spaceAbove : spaceBelow)) + 'px';
    panel.style.left = Math.max(8, Math.min(r.left, vw - 16 - Math.min(r.width, vw - 16))) + 'px';
    if (openUp) {
        var ph = panel.offsetHeight || 0;
        panel.style.top = Math.max(8, r.top - gap - ph) + 'px';
    } else {
        panel.style.top = (r.bottom + gap) + 'px';
    }
    panel.style.zIndex = '9999';
}

function _choiceClose(cb) {
    var panel = _choicePanel(cb);
    var input = cb.querySelector('.combobox-input');
    if (panel) { panel.classList.add('hidden'); panel.style.position = ''; panel.style.top = ''; panel.style.bottom = ''; panel.style.left = ''; panel.style.right = ''; panel.style.width = ''; panel.style.maxHeight = ''; panel.style.zIndex = ''; }
    cb.classList.remove('is-open');
    if (input) input.setAttribute('aria-expanded', 'false');
}

function _choiceMove(cb, dir) {
    var panel = _choicePanel(cb);
    if (!panel) return;
    var opts = [].slice.call(panel.querySelectorAll('.combobox-option'));
    if (!opts.length) return;
    var cur = cb._choiceActive;
    if (typeof cur !== 'number' || cur < 0 || cur >= opts.length) cur = (dir > 0 ? -1 : opts.length);
    cur = (cur + dir + opts.length) % opts.length;
    cb._choiceActive = cur;
    opts.forEach(function (o, i) { o.classList.toggle('is-active', i === cur); });
    var el = opts[cur];
    if (el && el.scrollIntoView) try { el.scrollIntoView({ block: 'nearest' }); } catch (e) {}
}

function _choiceActiveValue(cb) {
    var panel = _choicePanel(cb);
    if (!panel) return null;
    var active = panel.querySelector('.combobox-option.is-active');
    if (active) return active.getAttribute('data-value');
    var first = panel.querySelector('.combobox-option');
    return first ? first.getAttribute('data-value') : null;
}

function _choiceBind(cb) {
    var input = cb.querySelector('.combobox-input');
    var toggle = cb.querySelector('.combobox-toggle');
    var panel = _choicePanel(cb);
    if (!input || !panel) return;
    cb._panelEl = panel;   // 面板 portal 到 body 后的引用（见 _choiceOpen）
    panel._combobox = cb;  // 反向引用：htmx 重载后清理孤儿面板用
    cb._choiceActive = -1;
    cb._choiceFilter = '';

    // 点击 ▾：开合（不聚焦输入框避免原生 datalist 弹层）
    if (toggle) {
        toggle.addEventListener('click', function (e) {
            e.preventDefault(); e.stopPropagation();
            if (cb.classList.contains('is-open')) _choiceClose(cb); else _choiceOpen(cb);
        });
        toggle.addEventListener('mousedown', function (e) { e.preventDefault(); });
    }
    // 输入框聚焦/点击也可展开（但保留自由输入；用户打字时过滤）。
    // 用 click 而非 focus：鼠标点面板选项时 mousedown 已 preventDefault（不会失焦再聚焦），
    // focus 会在程序化 focus()（如浏览器自动化/无障碍）时触发不到或误触发；click 更贴近「点一下才展开」。
    input.addEventListener('click', function () {
        // 刚选中回写导致的短保护期内不再重新展开面板
        if (cb._choiceSkipFocusUntil && Date.now() < cb._choiceSkipFocusUntil) { cb._choiceSkipFocusUntil = 0; return; }
        if (!cb.classList.contains('is-open')) _choiceOpen(cb);
    });
    input.addEventListener('input', function () {
        // 程序化写回（_choiceSelect 派发）不算用户打字 → 不重开面板
        if (cb._choiceSuppressInput) { cb._choiceSuppressInput = false; return; }
        if (!cb.classList.contains('is-open')) { cb.classList.add('is-open'); input.setAttribute('aria-expanded', 'true'); panel.classList.remove('hidden'); }
        cb._choiceFilter = input.value || '';
        cb._choiceActive = 0;
        _renderChoicePanel(cb, { filter: cb._choiceFilter, activeIdx: cb._choiceActive });
    });
    // 键盘
    input.addEventListener('keydown', function (e) {
        if (e.key === 'ArrowDown') { e.preventDefault(); if (!cb.classList.contains('is-open')) { _choiceOpen(cb); } _choiceMove(cb, 1); }
        else if (e.key === 'ArrowUp') { e.preventDefault(); _choiceMove(cb, -1); }
        else if (e.key === 'Enter') {
            if (cb.classList.contains('is-open')) {
                var v = _choiceActiveValue(cb);
                if (v !== null) { e.preventDefault(); _choiceSelect(cb, v); }
            }
        } else if (e.key === 'Escape') { e.preventDefault(); _choiceClose(cb); input.blur(); }
        else if (e.key === 'Tab') { _choiceClose(cb); }
    });
    // 面板点击选择
    panel.addEventListener('mousedown', function (e) { e.preventDefault(); }); // 防 input 失焦
    panel.addEventListener('click', function (e) {
        var opt = e.target.closest ? e.target.closest('.combobox-option') : null;
        if (!opt) return;
        var v = opt.getAttribute('data-value');
        if (v !== null) _choiceSelect(cb, v);
    });
    // 点击外部关闭（委托在 document，onceBind 单例）
    // 面板 portal 到 body 后不在 combobox 内部 → 还要判断点是否落在面板里
    onceBind(document, 'mousedown', 'choice-combobox-outside', function (e) {
        document.querySelectorAll('.combobox.is-open').forEach(function (o) {
            var pn = _choicePanel(o);
            if (!o.contains(e.target) && !(pn && pn.contains(e.target))) _choiceClose(o);
        });
    });
}

function initChoiceCombobox(scope) {
    var root = (scope && scope.querySelectorAll) ? scope : document;
    var cbs = root.querySelectorAll('.combobox');
    for (var i = 0; i < cbs.length; i++) {
        if (cbs[i]._cbInit) continue;
        cbs[i]._cbInit = true;
        _choiceBind(cbs[i]);
    }
    // 清理 portal 到 body 的孤儿面板（htmx 重载弹窗/表单后旧 combobox 被替换，面板还挂在 body）
    document.querySelectorAll('body > .combobox-panel').forEach(function (pn) {
        if (!pn._combobox || !pn._combobox.isConnected) pn.remove();
    });
    // Spec 87 fix：面板是 fixed 定位，滚动/缩放后位置会错 → 滚动或 resize 时关闭已开面板
    if (!window.__choiceScrollBound) {
        window.__choiceScrollBound = true;
        var closeAll = function () {
            document.querySelectorAll('.combobox.is-open').forEach(function (o) { _choiceClose(o); });
        };
        window.addEventListener('resize', closeAll);
        // 滚动页面/容器时关闭面板（避免 fixed 定位错位）；但必须排除面板自身滚动——
        // 否则面板里滚轮滚动会触发 scroll → 立即 closeAll，表现为「下拉滚不动」。
        document.addEventListener('scroll', function (e) {
            var t = e.target;
            if (t && t.closest && t.closest('.combobox-panel')) return;
            closeAll();
        }, true);
    }
}

/* ═══════════════════════════════════════════════════════════
   卡 244：orders/form_inline.html 内联迁入（纯移动；init 折叠进 initOrderFormBehaviors）
   ═══════════════════════════════════════════════════════════ */
// Spec 44（A02）：财务试算/模式切换/折扣带入/时间选择器/交付天数/收款方式提示/
// 阶段流程预设切换已统一至 app.js initOrderFormBehaviors（事件委托 +
// runPageInit/htmx:afterSwap 初始化）。

// 自定义日历颜色 — 原生滑动面板
function initInlineColorPicker() {
    var trigger = document.getElementById('color-dot-trigger');
    if (!trigger || trigger._cpInit) return;
    trigger._cpInit = true;
    var orderId = trigger.dataset.orderId;
    ColorPicker.create(trigger, {
        hex: trigger.dataset.hex || '#b0b0aa',
        onChange: function(hex) {
            var hidden = document.getElementById('custom-color-value');
            if (hidden) hidden.value = hex;
            var clearBtn = document.getElementById('color-dot-clear');
            if (clearBtn) clearBtn.style.display = hex && hex !== '#b0b0aa' ? 'inline-flex' : 'none';
            saveCustomColor(orderId, hex);
        },
        showClear: false
    });
}

// 卡 156：历史恢复的 afterSwap 无 target，须守卫


function saveCustomColor(orderId, hex) {
    dirtyFetch('/orders/' + orderId + '/color', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ color: hex || null })
    }).then(function() {
        if (window.calendar) window.calendar.refetchEvents();
        showToast('颜色已更新', 'success');
    });
}

function clearCustomColor(orderId) {
    var dot = document.getElementById('color-dot-trigger');
    var clearBtn = document.getElementById('color-dot-clear');
    var hidden = document.getElementById('custom-color-value');
    if (dot) { dot.style.background = '#b0b0aa'; dot.dataset.hex = '#b0b0aa'; }
    if (clearBtn) clearBtn.style.display = 'none';
    if (hidden) hidden.value = '';
    dirtyFetch('/orders/' + orderId + '/color', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ color: null })
    }).then(function() {
        if (window.calendar) window.calendar.refetchEvents();
        showToast('已恢复自动着色', 'success');
    });
}

/* ═══════════════════════════════════════════════════════════
   卡 244：orders/form_modal.html 内联迁入（纯移动；按钮注入折叠进 initModalActions）
   ═══════════════════════════════════════════════════════════ */
function deleteTpl() {
    var sel = document.getElementById('tpl-select');
    if (!sel || !sel.value) { alert('请先选择要删除的模板'); return; }
    if (!confirm('删除模板「' + sel.options[sel.selectedIndex].text + '」？')) return;
    dirtyFetch('/orders/templates/' + sel.value + '/delete', { method: 'POST' })
        .then(function () { openCenterModal('/orders/new?modal=1'); });
}

/* 卡 244：模态操作按钮注入（原 form_modal 内联 IIFE）。
   Spec 77：新建弹窗 + 编辑弹窗的按钮统一注入底部固定操作栏 #center-modal-footer
   （编辑弹窗片段 form_inline 不再把 .form-actions 放表单末尾，也不内联 <script>）：
   - 新建：scope 含 #order-form-modal → 创建订单 / 取消
   - 编辑：scope 含 [data-modal-footer-kind="edit"] → 保存（form="inline-form"）/ 取消 / 打开完整页面 */
function initModalActions(scope) {
    var f = document.getElementById('center-modal-footer');
    if (!f) return;
    if (scope.querySelector('#order-form-modal')) {
        f.classList.remove('hidden');
        f.innerHTML = '<button type="submit" form="order-form-modal" class="btn btn-primary">创建订单</button>' +
                      '<button type="button" class="btn btn-secondary" onclick="closeCenterModal()">取消</button>';
        return;
    }
    var editNode = scope.querySelector('[data-modal-footer-kind="edit"]');
    if (editNode) {
        var oid = editNode.getAttribute('data-order-id') || '';
        f.classList.remove('hidden');
        f.innerHTML = '<button type="submit" form="inline-form" class="btn btn-primary">保存</button>' +
                      '<button type="button" class="btn" onclick="closeEditModal()">取消</button>' +
                      '<a href="/orders/' + encodeURIComponent(oid) + '" class="btn btn-quiet push" target="_blank">打开完整页面 ↗</a>';
    }
}

/* ═══════════════════════════════════════════════════════════
   卡 244：partials/_days_remaining_badge.html 内联迁入（纯移动；
   原脚本用 input_id（Jinja 变量）定位，改为从 DOM data-input-id 读取，通用无 Jinja）
   ═══════════════════════════════════════════════════════════ */
function initDaysRemainingBadges(scope) {
    (scope || document).querySelectorAll('.days-remaining-badge').forEach(function (badge) {
        var inputId = badge.getAttribute('data-input-id');
        var input = inputId && document.getElementById(inputId);
        if (!input || input._daysBadgeBound) return;
        input._daysBadgeBound = true;
        input.addEventListener('change', function () {
            var val = input.value;
            if (!val) { badge.style.display = 'none'; return; }
            var end = new Date(val.slice(0, 10));
            if (isNaN(end.getTime())) { badge.style.display = 'none'; return; }
            var today = new Date(); today.setHours(0, 0, 0, 0);
            var diff = Math.round((end - today) / 86400000);
            var text, color;
            if (diff < 0) { text = '已逾期' + (-diff) + '天'; color = 'var(--color-danger)'; }
            else if (diff === 0) { text = '今日到期'; color = 'var(--color-warning)'; }
            else { text = '剩余' + diff + '天'; color = diff <= 3 ? 'var(--color-warning)' : 'var(--color-text-secondary)'; }
            badge.textContent = text;
            badge.style.color = color;
            badge.style.background = 'color-mix(in srgb, ' + color + ' 10%, transparent)';
            badge.style.display = 'inline-flex';
        });
    });
}

// 统一初始化入口（幂等）：runPageInit（整页/boosted）与 htmx:afterSwap（模态注入）双路径
function initOrderFormBehaviors(root) {
    var scope = (root && root.querySelectorAll) ? root : document;
    _initDateToggles(scope);
    initDeliveryDays(scope);
    _initPaymentsModeHints(scope);
    _wfModeSwitchInit(scope);
    var forms = scope.querySelectorAll('form');
    for (var i = 0; i < forms.length; i++) {
        if (forms[i].querySelector('[data-order-form-config]')) _initFormFinance(forms[i]);
        _initStageFlow(forms[i]);
    }
    initModalActions(scope);
    if (scope.querySelector('#color-dot-trigger')) setTimeout(initInlineColorPicker, 200);
    initDaysRemainingBadges(scope);
    initChoiceCombobox(scope);
    _initEditStatusBar(scope);
    _initDepChecks(scope);
    _initStructureSwitch(scope);
    _initPlatformAmountToggle(scope);
    initAiFillButton(scope);
    // Spec 88：整页编辑 / 弹窗里的收款明细三块（可编辑卡）绑定拖动排序
    // （详情页的初始化只挂在 detail.html 的 __pageInit；编辑页/弹窗走这里，避免 miss）
    if (typeof initDetailSortables === 'function') initDetailSortables();
}

/* ═══════════════════════════════════════════════════════════
   Spec 92：新建弹窗「智能填写」入口按钮（标题右侧，还原原型）。
   独立于 initModalActions（Spec 77 契约：initModalActions 只碰 footer，
   不碰 #center-modal-actions）。
   ═══════════════════════════════════════════════════════════ */
function initAiFillButton(scope) {
    var act = document.getElementById('center-modal-actions');
    var form = (scope && scope.querySelectorAll) ? scope.querySelector('#order-form-modal') : null;
    if (!act || !form) return;
    if (act.querySelector('#ai-fill-open')) return;  // 已注入，防重复
    act.innerHTML = '<button type="button" class="btn btn-secondary btn-sm" id="ai-fill-open">智能填写</button>';
    var btn = act.querySelector('#ai-fill-open');
    btn.addEventListener('click', function () { if (typeof AiFill !== 'undefined') AiFill.open(); });
}

/* ═══════════════════════════════════════════════════════════
   Spec 87 方向 B：平台留档金额「有平台留档」复选框——勾选才显示填写框
   ═══════════════════════════════════════════════════════════ */
function _initPlatformAmountToggle(scope) {
    var boxes = (scope || document).querySelectorAll('[data-platform-amount-toggle]');
    for (var i = 0; i < boxes.length; i++) {
        (function (cb) {
            if (cb._paBound) return;
            cb._paBound = true;
            var form = cb.closest('form');
            var wrap = form && form.querySelector('[data-platform-amount-wrap]');
            if (!wrap) return;
            var inp = wrap.querySelector('[name="platform_amount"]');
            function apply(show) {
                wrap.style.display = show ? '' : 'none';
                if (!show && inp) inp.value = '';
                if (inp) inp.dispatchEvent(new Event('input', { bubbles: true }));
                financeRefreshPreview(form);
            }
            cb.addEventListener('change', function () {
                apply(cb.checked);
                if (cb.checked && inp) inp.focus();
            });
        })(boxes[i]);
    }
}

/* ═══════════════════════════════════════════════════════════
   Spec 87：多次收款下「定金模式 / 多笔自定义」结构单选
   切换 → POST /orders/<id>/structure → 成功后重载弹窗（再点确定保存）
   ═══════════════════════════════════════════════════════════ */
function _initStructureSwitch(scope) {
    var box = (scope || document).querySelector('[data-structure-switch]');
    if (!box || box._structureBound) return;
    box._structureBound = true;
    var orderId = box.getAttribute('data-order-id');
    var kind = box.getAttribute('data-structure-kind');
    var hint = box.parentElement.querySelector('[data-structure-hint]');
    box.addEventListener('change', function (e) {
        var radio = e.target.closest ? e.target.closest('input[type="radio"]') : null;
        if (!radio || !orderId) return;
        if (radio.value === kind) return;
        var radios = box.querySelectorAll('input[type="radio"]');
        // 单选互斥：无 name 的 radio 浏览器不自动互斥，手动只保留当前这一项
        for (var k = 0; k < radios.length; k++) radios[k].checked = (radios[k] === radio);
        for (var i = 0; i < radios.length; i++) radios[i].disabled = true;
        fetch('/orders/' + orderId + '/structure', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ target: radio.value })
        }).then(function (r) { return r.json().catch(function () { return {}; }); })
          .then(function (data) {
              for (var j = 0; j < radios.length; j++) radios[j].disabled = false;
              if (data && data.success) {
                  if (typeof showToast === 'function' && data.message) showToast(data.message);
                  if (window.htmx && document.getElementById('center-modal-body')) {
                      htmx.ajax('GET', '/orders/' + orderId + '/edit?inline=1',
                                { target: '#center-modal-body' });
                  } else if (window.location && window.location.reload) {
                      window.location.reload();
                  }
              } else {
                  // 失败回退：只保留原结构单选（必须同时把刚点的那个取消勾选，否则两选同时亮）
                  for (var r1 = 0; r1 < radios.length; r1++) {
                      radios[r1].checked = (radios[r1].value === kind);
                  }
                  if (hint) hint.textContent = (data && data.error) || '切换失败';
                  if (typeof showToast === 'function') {
                      showToast((data && data.error) || '切换失败', 'error');
                  }
              }
          }).catch(function () {
              for (var k = 0; k < radios.length; k++) {
                  radios[k].disabled = false;
                  radios[k].checked = (radios[k].value === kind);
              }
              if (typeof showToast === 'function') showToast('网络错误，请重试', 'error');
          });
    });
}

/* ═══════════════════════════════════════════════════════════
   Spec 87：定金模式 · 弹窗状态条「定金已收 / 尾款已收」双勾选
   - 勾选 = 确认到账（后端补/回收自动流水 + 重判收款状态）
   - 成功后整块重载编辑弹窗（状态条到账金额/完成态自动刷新）
   ═══════════════════════════════════════════════════════════ */
function _initDepChecks(scope) {
    var box = (scope || document).querySelector('[data-dep-checks]');
    if (!box || box._depChecksBound) return;
    box._depChecksBound = true;
    var orderId = box.getAttribute('data-order-id');
    box.addEventListener('change', function (e) {
        var cb = e.target.closest ? e.target.closest('input[data-check-kind]') : null;
        if (!cb || !orderId) return;
        var kind = cb.getAttribute('data-check-kind');
        var received = cb.checked;
        cb.disabled = true;
        fetch('/orders/' + orderId + '/plans/toggle-received', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ kind: kind, received: received })
        }).then(function (r) { return r.json().catch(function () { return {}; }); })
          .then(function (data) {
              if (data && data.success) {
                  if (typeof showToast === 'function' && data.message) showToast(data.message);
                  if (window.htmx && document.getElementById('center-modal-body')) {
                      htmx.ajax('GET', '/orders/' + orderId + '/edit?inline=1',
                                { target: '#center-modal-body' });
                  } else if (window.location && window.location.reload) {
                      window.location.reload();
                  }
              } else {
                  cb.checked = !received;
                  cb.disabled = false;
                  if (typeof showToast === 'function') {
                      showToast((data && data.error) || '操作失败', 'error');
                  }
              }
          }).catch(function () {
              cb.checked = !received;
              cb.disabled = false;
              if (typeof showToast === 'function') showToast('网络错误，请重试', 'error');
          });
    });
}

/* ═══════════════════════════════════════════════════════════
   Spec 70 §3.8 A（D17）：编辑弹窗顶部状态条联动 ——
   状态条的阶段/收款下拉与下方「阶段」「收款状态」字段同值双向同步；
   完成态徽标：阶段=completed 或 收款=settled 即「✓ 已完成」。
   ═══════════════════════════════════════════════════════════ */
function _initEditStatusBar(scope) {
    var bar = (scope || document).querySelector('.edit-status-bar');
    if (!bar || bar._statusBarBound) return;
    bar._statusBarBound = true;
    var stageSel = bar.querySelector('[data-status-stage]');
    var paySel = bar.querySelector('[data-status-payment]');
    var pill = bar.querySelector('[data-status-complete]');
    function syncComplete() {
        if (!pill) return;
        var done = (stageSel && stageSel.value === 'completed') ||
                   (paySel && paySel.value === 'settled');
        pill.textContent = done ? '✓ 已完成' : '○ 未完成';
        pill.classList.toggle('done', done);
        pill.classList.toggle('todo', !done);
    }
    function bindSync(src, targetSel, predicate) {
        if (!src) return;
        src.addEventListener('change', function () {
            var field = document.getElementById(targetSel);
            if (field) field.value = src.value;
            if (predicate) predicate();
            syncComplete();
        });
    }
    bindSync(stageSel, 'inline-stage-select');
    bindSync(paySel, 'inline-payment-status');
    // 下方字段变化时，回写状态条（双向一致）
    var fStage = document.getElementById('inline-stage-select');
    if (fStage) fStage.addEventListener('change', function () { stageSel.value = fStage.value; syncComplete(); });
    var fPay = document.getElementById('inline-payment-status');
    if (fPay) fPay.addEventListener('change', function () { paySel.value = fPay.value; syncComplete(); });
    syncComplete();
}
document.addEventListener('htmx:afterSwap', function (e) {
    var target = e.detail && e.detail.target;
    if (target && target.querySelectorAll) initOrderFormBehaviors(target);
});

/* ═══════════════════════════════════════════════════════════
   Spec 92：新建订单「智能填写」（还原 design-prototypes/ai-order-fill-prototype.html）
   三段式：输入区（云端/本地切换）→ 一键分析 → 预览勾选 → 填回表单。
   - 只作用于新建弹窗（#order-form-modal）
   - 解析走后端 /api/orders/ai-fill（local 同步、cloud 异步）
   ═══════════════════════════════════════════════════════════ */

var AiFill = (function () {
    var SAMPLE = '客户小鹿约了一张半身插画，需要商用，价格1200，定金500已经付了，尾款4月20日前结清。4月5日交草稿，4月18日交成图，平台抽成5%。备注：偏冷色调，不要加文字。';

    // 解析字段 → 显示用（预览归组 + 标签 + 值格式化）
    var SECTION = {
        customer: 'a', project_name: 'a', source: 'a', commission_type: 'a', is_commercial: 'a',
        scheduled_start: 'b', scheduled_end: 'b', page_deadline: 'b',
        payment_mode: 'c', deposit: 'c', balance: 'c', platform_fee_pct: 'c', notes: 'c'
    };
    var SEC_LABEL = { a: '接单信息', b: '制作与排期', c: '价格与收款' };
    var FIELD_LABEL = {
        customer: '客户', project_name: '项目名称', source: '来源', commission_type: '类别',
        is_commercial: '商用授权', scheduled_start: '开始日期', scheduled_end: '截止日期',
        page_deadline: '页面截稿', payment_mode: '收款方式', deposit: '定金', balance: '尾款',
        platform_fee_pct: '平台费率', notes: '备注'
    };

    function display(field, val) {
        if (field === 'is_commercial') return val ? '是' : '否';
        if (field === 'payment_mode') return val === 'installment' ? '分期' : '整单';
        if (field === 'platform_fee_pct') return val + '%';
        if (field === 'deposit' || field === 'balance') return '¥' + val;
        return val;
    }

    function esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }

    var savedFormHtml = null;
    var currentMode = 'local';
    var lastResults = null;
    var lastText = '';   // 上次输入的原文（返回修改时回填）
    var cloudEnabledCache = false;  // open() 时从 form 读一次（预览态 #order-form-modal 不在 DOM）
    var defaultModeCache = 'last';  // 设置页「默认方式」：cloud / local / last

    // ── 输入区 ──
    function open() {
        var body = document.getElementById('center-modal-body');
        var form = body.querySelector('#order-form-modal');
        if (!form) return;
        savedFormHtml = body.innerHTML;  // 整段表单存下来，供「返回/填入」恢复
        cloudEnabledCache = form.getAttribute('data-ai-fill-cloud') === '1';
        defaultModeCache = form.getAttribute('data-ai-fill-default-mode') || 'last';
        // 按设置页「默认方式」决定初始模式（cloud / local）；last 则保留上次/默认 local
        if (defaultModeCache === 'cloud') currentMode = 'cloud';
        else if (defaultModeCache === 'local') currentMode = 'local';
        _showInput();
    }

    // 渲染「输入区」视图（open 与预览页「返回修改」共用）
    function _showInput() {
        var body = document.getElementById('center-modal-body');
        // 隐藏底部「创建订单/取消」栏；智能填写时动作区放「返回表单」
        var foot = document.getElementById('center-modal-footer');
        if (foot) foot.classList.add('hidden');
        var act = document.getElementById('center-modal-actions');
        if (act) act.innerHTML = '<button type="button" class="btn btn-secondary btn-sm" id="ai-fill-back">返回表单</button>';

        renderInput(body);
        // 回填上次输入（返回修改时保留文字）
        var txt = document.getElementById('ai-fill-text');
        if (txt) {
            if (lastText) { txt.value = lastText; }
            document.getElementById('ai-fill-count').textContent = txt.value.length + ' 字';
            txt.focus();
        }
        var back = document.getElementById('ai-fill-back');
        if (back) back.addEventListener('click', restoreForm);
    }

    function renderInput(body) {
        var cloudOn = _cloudEnabled();
        body.innerHTML =
            '<div class="ai-fill">' +
                '<div class="ai-fill-mode-seg" id="ai-fill-seg">' +
                    '<button type="button" data-mode="cloud"' + (cloudOn ? '' : ' disabled') + '>云端 AI' + (cloudOn ? '' : ' · 未配置') + '</button>' +
                    '<button type="button" data-mode="local">本地规则</button>' +
                '</div>' +
                '<div style="margin-top:10px;">' +
                    '<textarea class="ai-fill-textarea" id="ai-fill-text" placeholder="粘贴和客户的聊天记录、约稿单或需求描述"></textarea>' +
                    '<div class="ai-fill-meta"><span class="ai-fill-count" id="ai-fill-count">0 字</span>' +
                    '<button type="button" class="ai-fill-sample" id="ai-fill-sample">填入示例文字</button></div>' +
                '</div>' +
                '<div id="ai-fill-msg"></div>' +
                '<div class="ai-fill-foot"><span></span><div style="display:flex;gap:8px;">' +
                    '<button type="button" class="btn btn-secondary" id="ai-fill-back2">返回表单</button>' +
                    '<button type="button" class="btn btn-primary" id="ai-fill-run">一键分析</button>' +
                '</div></div>' +
            '</div>';

        currentMode = !cloudOn ? 'local' : currentMode;
        paintSeg();
        if (!cloudOn) {
            var msg = document.getElementById('ai-fill-msg');
            msg.className = 'ai-fill-msg';
            msg.innerHTML = '<span style="color:var(--color-text-secondary)">云端 AI 未启用，当前可用本地规则。</span>' +
                '<a class="link-btn" href="/settings#panel=ai" style="margin-left:8px;">前往设置</a>';
        }
        bindInputEvents();
    }

    function _cloudEnabled() {
        // open() 时从 #order-form-modal 的 data-ai-fill-cloud 读入缓存；
        // 预览/返回修改态里 #order-form-modal 已被替换出 DOM，不能现读。
        var form = document.getElementById('order-form-modal');
        if (form) {
            cloudEnabledCache = form.getAttribute('data-ai-fill-cloud') === '1';
        }
        return cloudEnabledCache;
    }

    function paintSeg() {
        var seg = document.getElementById('ai-fill-seg');
        if (!seg) return;
        seg.querySelectorAll('button').forEach(function (b) {
            if (!b.disabled) b.classList.toggle('is-active', b.getAttribute('data-mode') === currentMode);
        });
    }

    function bindInputEvents() {
        var seg = document.getElementById('ai-fill-seg');
        var txt = document.getElementById('ai-fill-text');
        var sample = document.getElementById('ai-fill-sample');
        var run = document.getElementById('ai-fill-run');
        var back2 = document.getElementById('ai-fill-back2');

        seg.addEventListener('click', function (e) {
            var b = e.target.closest('button');
            if (!b || b.disabled) return;
            currentMode = b.getAttribute('data-mode');
            paintSeg();
            var msg = document.getElementById('ai-fill-msg');
            if (msg) msg.innerHTML = '';
        });
        txt.addEventListener('input', function () {
            document.getElementById('ai-fill-count').textContent = txt.value.length + ' 字';
        });
        if (sample) sample.addEventListener('click', function () {
            txt.value = SAMPLE;
            document.getElementById('ai-fill-count').textContent = txt.value.length + ' 字';
        });
        if (back2) back2.addEventListener('click', restoreForm);
        run.addEventListener('click', analyze);
    }

    // ── 分析 ──
    function analyze() {
        var txt = document.getElementById('ai-fill-text');
        var msg = document.getElementById('ai-fill-msg');
        msg.className = 'ai-fill-msg';
        msg.innerHTML = '';
        var text = (txt.value || '').trim();
        if (!text) { msg.className = 'ai-fill-msg is-warn'; msg.textContent = '先粘贴或输入订单内容'; return; }
        lastText = text;   // 记住原文，供「返回修改」回填

        var run = document.getElementById('ai-fill-run');
        run.disabled = true; run.textContent = '分析中…';
        fetch('/api/orders/ai-fill', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ mode: currentMode, text: text })
        }).then(function (r) { return r.json(); })
          .then(function (data) {
              run.disabled = false; run.textContent = '一键分析';
              if (!data || !data.success) {
                  msg.className = 'ai-fill-msg is-err';
                  msg.innerHTML = esc((data && data.error) || '分析失败') +
                      (data && data.error === '云端 AI 未启用'
                          ? '<a class="link-btn" href="/settings#panel=ai" style="margin-left:8px;">前往设置</a>'
                          : (data && data.retryable
                              ? '<a class="link-btn" href="#" id="ai-fill-retry">重试</a><a class="link-btn" href="#" id="ai-fill-use-local">改用本地规则</a>'
                              : ''));
                  var r = document.getElementById('ai-fill-retry');
                  var l = document.getElementById('ai-fill-use-local');
                  if (r) r.addEventListener('click', function (e) { e.preventDefault(); analyze(); });
                  if (l) l.addEventListener('click', function (e) { e.preventDefault(); currentMode = 'local'; paintSeg(); analyze(); });
                  return;
              }
              lastResults = data.results || [];
              if (!lastResults.length) {
                  msg.className = 'ai-fill-msg is-warn';
                  msg.textContent = '没有从这段文字里识别出订单信息。可以补充价格、日期等内容后再试，或直接手动填写。';
                  return;
              }
              renderPreview();
          }).catch(function () {
              run.disabled = false; run.textContent = '一键分析';
              msg.className = 'ai-fill-msg is-err';
              msg.innerHTML = '连接失败：接口地址无响应。' +
                  '<a class="link-btn" href="#" id="ai-fill-use-local">改用本地规则</a>';
              var l = document.getElementById('ai-fill-use-local');
              if (l) l.addEventListener('click', function (e) { e.preventDefault(); currentMode = 'local'; paintSeg(); analyze(); });
          });
    }

    // ── 预览 ──
    function renderPreview() {
        var body = document.getElementById('center-modal-body');
        var items = lastResults;
        var html = '<div class="ai-fill"><div class="ai-fill-summary"><span id="ai-fill-sum">识别出 ' + items.length + ' 项</span></div>';
        ['a', 'b', 'c'].forEach(function (sec) {
            var group = items.filter(function (it) { return SECTION[it.field] === sec; });
            if (!group.length) return;
            html += '<div class="ai-fill-group"><h3>' + SEC_LABEL[sec] + '</h3>';
            group.forEach(function (it) {
                html += '<div class="ai-fill-row">' +
                    '<input type="checkbox" data-field="' + esc(it.field) + '" checked aria-label="选择 ' + FIELD_LABEL[it.field] + '">' +
                    '<span>' + FIELD_LABEL[it.field] + '</span>' +
                    '<div class="ai-fill-val">' + esc(display(it.field, it.value)) + '</div>' +
                    '<span class="ai-fill-badge' + (it.conf === 'guess' ? ' is-guess' : '') + '">' + (it.conf === 'guess' ? '推测' : '确定') + '</span>' +
                '</div>';
            });
            html += '</div>';
        });
        html += '<div class="ai-fill-foot"><button type="button" class="btn btn-secondary" id="ai-fill-prev-back">返回修改</button>' +
                '<button type="button" class="btn btn-primary" id="ai-fill-apply">填入</button></div></div>';
        body.innerHTML = html;
        var act = document.getElementById('center-modal-actions');
        if (act) act.innerHTML = '<button type="button" class="btn btn-secondary btn-sm" id="ai-fill-back">返回表单</button>';
        var back = document.getElementById('ai-fill-back');
        if (back) back.addEventListener('click', restoreForm);
        document.getElementById('ai-fill-prev-back').addEventListener('click', function () {
            _showInput();  // 回到输入区（保留上次输入文字）
        });
        document.getElementById('ai-fill-apply').addEventListener('click', apply);
        syncSummary();
        body.querySelectorAll('#center-modal-body .ai-fill-row input[type=checkbox]').forEach(function (cb) {
            cb.addEventListener('change', syncSummary);
        });
    }

    function syncSummary() {
        var boxes = document.querySelectorAll('#center-modal-body .ai-fill-row input[type=checkbox]');
        var n = 0;
        boxes.forEach(function (cb) { if (cb.checked) n++; });
        var sum = document.getElementById('ai-fill-sum');
        if (sum) sum.textContent = '识别出 ' + lastResults.length + ' 项，已选 ' + n + ' 项';
        var apply = document.getElementById('ai-fill-apply');
        if (apply) { apply.textContent = n ? '填入 ' + n + ' 项' : '没有可填入的项'; apply.disabled = !n; }
    }

    // ── 填回表单 ──
    function apply() {
        var chosen = [];
        document.querySelectorAll('#center-modal-body .ai-fill-row').forEach(function (row) {
            var cb = row.querySelector('input[type=checkbox]');
            if (cb && cb.checked) {
                var f = cb.getAttribute('data-field');
                var it = lastResults.filter(function (x) { return x.field === f; })[0];
                if (it) chosen.push(it);
            }
        });
        restoreForm();
        var filled = 0;
        chosen.forEach(function (it) { if (writeField(it.field, it.value)) filled++; });
        if (typeof showToast === 'function') showToast('已填入 ' + filled + ' 项，请核对后保存');
    }

    function restoreForm() {
        var body = document.getElementById('center-modal-body');
        if (savedFormHtml) body.innerHTML = savedFormHtml;
        savedFormHtml = null; lastResults = null; lastText = '';
        var foot = document.getElementById('center-modal-footer');
        initModalActions(body);
        initOrderFormBehaviors(body);
    }

    // 字段 → 控件写值（返回是否成功）
    function writeField(field, value) {
        var scope = document.getElementById('center-modal-body');
        var key = 'modal';  // 新建弹窗前缀
        function el(id) { return document.getElementById(key + '-' + id); }
        var target;
        switch (field) {
            case 'customer':
                // 匹配客户下拉 option 文本；找不到则只提示（不自动建客户）
                var sel = el('customer-id');
                if (!sel) return false;
                var matched = false;
                for (var i = 0; i < sel.options.length; i++) {
                    if (sel.options[i].text.indexOf(String(value)) !== -1) {
                        sel.value = sel.options[i].value; matched = true; break;
                    }
                }
                if (!matched) {
                    if (typeof showToast === 'function') showToast('未找到客户「' + value + '」，请在客户栏手动选择', 'error');
                    return false;
                }
                target = sel; break;
            case 'project_name': target = el('project-name'); target.value = value; break;
            case 'source': target = el('source'); target.value = value; break;
            case 'commission_type': target = el('commission-type'); target.value = value; break;
            case 'is_commercial': target = el('is-commercial'); target.value = value ? '1' : '0'; break;
            case 'deposit':
                // merged（新建弹窗）：平台单用 deposit-plat、直接单用 deposit（两行互斥 disabled）
                // 取当前未 disabled 的那个，以保证填到生效的那一行。
                target = null;
                var deps = scope.querySelectorAll('[name="deposit"]');
                for (var di = 0; di < deps.length; di++) {
                    if (!deps[di].disabled) { target = deps[di]; break; }
                }
                if (!target) target = el('deposit-plat') || el('deposit');
                if (!target) return false;
                target.value = value; break;
            case 'balance':
                // merged（新建弹窗）：id=modal-balance（在直接行里，平台单时 disabled 不提交）
                target = el('balance') || el('balance-direct');
                if (!target) return false;
                target.value = value; break;
            case 'payment_mode':
                target = el('payment-mode');  // 隐藏 select（唯一提交源）
                if (target) target.value = value === 'installment' ? 'installment' : 'simple';
                // 同步单选卡
                var radio = document.getElementById(key + '-mode-' + (value === 'installment' ? 'installment' : 'simple'));
                if (radio) { radio.checked = true; radio.dispatchEvent(new Event('change', { bubbles: true })); }
                break;
            case 'platform_fee_pct': target = el('platform-fee-pct'); target.value = value; break;
            case 'page_deadline': target = el('page-deadline'); target.value = value; break;
            case 'scheduled_start': target = el('scheduled-start'); target.value = value; break;
            case 'scheduled_end': target = el('scheduled-end'); target.value = value; break;
            case 'notes': target = el('notes'); target.value = value; break;
            default: return false;
        }
        if (target) {
            target.dispatchEvent(new Event('input', { bubbles: true }));
            target.dispatchEvent(new Event('change', { bubbles: true }));
            markFilled(target);
            return true;
        }
        return false;
    }

    function markFilled(el) {
        var wrap = el.closest('.form-group') || el.closest('.field');
        if (!wrap) wrap = el;
        wrap.classList.add('just-filled');
        setTimeout(function () { wrap.classList.remove('just-filled'); }, 2500);
    }

    return { open: open };
})();


