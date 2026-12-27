/**
 * oimimo scheduler — stats_lab.js（Spec 54 卡 243 迁移产物）
 * 职责：统计实验室（开发专用页）——数据源/列/聚合/筛选/分组自建查询、
 *       图表渲染、NL 解析、预设管理。
 * 加载：仅 templates/stats_lab.html 引用（body script src），不进 base.html
 *       全量链（隔离决策：改实验代码不失效 stats.js 缓存）；
 *       随模板一并排除出打包版（build.spec excludes）。
 * 数据：window.__LAB_OPTIONS（后端白名单结构，模板注入，单一事实源）。
 * 入口：statsLabPageInit()，模板经 window.__pageInit 转调。
 */

function statsLabPageInit() {
    'use strict';
    // 后端白名单结构注入（单一事实源：改 STATS_LAB_SOURCES 前端选项自动跟随）
    var OPT = window.__LAB_OPTIONS;
    var LABEL = {
        source: { orders: '订单表（整单口径）', payments: '收款流水 JOIN 订单（到账事件）',
                  customers: '客户表（消费汇总）' },
        column: { amount: '到账金额 amount', actual_received: '实际到账净额 actual_received',
                  income: '订单总额 income', discounted_income: '折后金额 discounted_income',
                  total_spent: '累计消费 total_spent', purchase_count: '下单次数 purchase_count' },
        agg: { SUM: '求和', COUNT: '计数', AVG: '平均值' },
        filter: { payment_mode: '收款模式', current_stage: '当前阶段', payment_status: '收款状态',
                  is_archived: '归档', source: '来源', commission_type: '稿件类别',
                  tags: '标签 tags' },
        time: { paid_at: '到账日 paid_at', scheduled_end: '排期截止 scheduled_end', created_at: '创建时间 created_at' },
        group: { month: '按月', year: '按年', category: '按稿件类别', source: '按来源', stage: '按阶段' }
    };
    var $ = function (id) { return document.getElementById(id); };
    var chart = null;
    var timer = null;

    function fillSelect(sel, values, labels, keepValue) {
        var prev = keepValue ? sel.value : null;
        while (sel.options.length) sel.remove(0);
        values.forEach(function (v) {
            var o = document.createElement('option');
            o.value = v;
            o.textContent = labels ? (labels[v] || v) : v;
            sel.appendChild(o);
        });
        if (prev && values.indexOf(prev) >= 0) sel.value = prev;
    }

    function rebuildSourceDeps() {
        var src = OPT.sources[$('sl-source').value] || { columns: [], times: [], default_time: '', filters: [] };
        fillSelect($('sl-column'), src.columns, LABEL.column, true);
        fillSelect($('sl-time-field'), src.times, LABEL.time, true);
        if (src.times.indexOf($('sl-time-field').value) < 0) $('sl-time-field').value = src.default_time;
        // 过滤维度行（值输入 = 等值匹配；is_archived 用下拉）
        var box = $('sl-filters');
        while (box.firstChild) box.removeChild(box.firstChild);
        src.filters.forEach(function (key) {
            var row = document.createElement('div');
            row.className = 'stats-lab-filter-row';
            var name = document.createElement('span');
            name.className = 'stats-lab-filter-name';
            name.textContent = (LABEL.filter[key] || key) + ' =';
            row.appendChild(name);
            var input;
            if (key === 'is_archived') {
                input = document.createElement('select');
                ['', '0', '1'].forEach(function (v) {
                    var o = document.createElement('option');
                    o.value = v;
                    o.textContent = v === '' ? '全部' : (v === '1' ? '已归档' : '未归档');
                    input.appendChild(o);
                });
            } else if (key === 'payment_mode') {
                input = document.createElement('select');
                ['', 'simple', 'installment'].forEach(function (v) {
                    var o = document.createElement('option');
                    o.value = v;
                    o.textContent = v === '' ? '全部' : (v === 'simple' ? '整单' : '分期');
                    input.appendChild(o);
                });
            } else {
                input = document.createElement('input');
                input.type = 'text';
                input.placeholder = '留空忽略';
            }
            input.dataset.filterKey = key;
            input.className = 'stats-lab-filter-input';
            input.addEventListener('change', schedule);
            row.appendChild(input);
            box.appendChild(row);
        });
    }

    function buildCfg() {
        var cfg = { source: $('sl-source').value, agg: $('sl-agg').value };
        if (cfg.agg !== 'COUNT') cfg.column = $('sl-column').value;
        var filters = {};
        document.querySelectorAll('#sl-filters [data-filter-key]').forEach(function (el) {
            var v = (el.value || '').trim();
            if (v !== '') filters[el.dataset.filterKey] = (el.tagName === 'SELECT' && /^\d+$/.test(v)) ? parseInt(v, 10) : v;
        });
        if (Object.keys(filters).length) cfg.filters = filters;
        var dr = { field: $('sl-time-field').value };
        if ($('sl-start').value) dr.start = $('sl-start').value;
        if ($('sl-end').value) dr.end = $('sl-end').value;
        cfg.date_range = dr;
        if ($('sl-group').value) cfg.group_by = $('sl-group').value;
        return cfg;
    }

    function formulaText(cfg) {
        var src = LABEL.source[cfg.source] || cfg.source;
        var parts = ['从【' + src + '】取'];
        parts.push(cfg.agg === 'COUNT' ? '【行数】' : '【' + (LABEL.column[cfg.column] || cfg.column) + '】');
        var timeKey = (cfg.date_range && cfg.date_range.field) || (OPT.sources[cfg.source] || {}).default_time;
        parts.push('，时间按【' + (LABEL.time[timeKey] || timeKey) + '】归属');
        if (cfg.filters) {
            var fs = Object.keys(cfg.filters).map(function (k) {
                return (LABEL.filter[k] || k) + ' = ' + cfg.filters[k];
            });
            parts.push('；过滤：' + fs.join('，'));
        }
        if (cfg.date_range && (cfg.date_range.start || cfg.date_range.end)) {
            var r = [cfg.date_range.start || '…', cfg.date_range.end || '…'].join(' ~ ');
            parts.push('；范围 ' + r);
        }
        parts.push('；' + (LABEL.agg[cfg.agg] || cfg.agg));
        if (cfg.group_by) parts.push('，' + (LABEL.group[cfg.group_by] || cfg.group_by) + '分组');
        return parts.join('') + '。';
    }

    function destroyChart() {
        if (chart) { chart.destroy(); chart = null; }
    }

    function renderRows(rows, grouped) {
        var tb = $('sl-rows');
        while (tb.firstChild) tb.removeChild(tb.firstChild);
        $('sl-rows-table').classList.toggle('hidden', !rows.length);
        $('sl-rows-label-th').textContent = grouped ? '分组' : '—';
        rows.forEach(function (r) {
            var tr = document.createElement('tr');
            var td1 = document.createElement('td');
            td1.textContent = grouped ? (r.label === null || r.label === undefined ? '（无时间）' : String(r.label)) : '（全部）';
            var td2 = document.createElement('td');
            td2.textContent = (r.value === null || r.value === undefined) ? '—' : String(r.value);
            tr.appendChild(td1); tr.appendChild(td2);
            tb.appendChild(tr);
        });
    }

    function renderResult(body) {
        var grouped = !!body.config.group_by;
        var rows = body.rows || [];
        $('sl-error').classList.add('hidden');
        $('sl-kpi').classList.add('hidden');
        $('sl-canvas-wrap').classList.toggle('hidden', !grouped || !rows.length);
        if (grouped && rows.length) {
            destroyChart();
            chart = new Chart($('sl-canvas').getContext('2d'), {
                type: 'bar',
                data: {
                    labels: rows.map(function (r) { return r.label === null ? '（无时间）' : String(r.label); }),
                    datasets: [{
                        label: (LABEL.agg[body.config.agg] || body.config.agg) +
                               (body.config.agg === 'COUNT' ? '' : '（元）'),
                        data: rows.map(function (r) { return r.value === null ? 0 : r.value; }),
                        backgroundColor: 'rgba(59, 130, 246, 0.55)',
                        borderColor: 'rgba(59, 130, 246, 1)',
                        borderWidth: 1
                    }]
                },
                options: {
                    responsive: true, maintainAspectRatio: false,
                    scales: { y: { beginAtZero: true } },
                    plugins: { legend: { display: false } }
                }
            });
        } else if (!grouped && rows.length === 1) {
            var kpi = $('sl-kpi');
            kpi.textContent = (rows[0].value === null ? '0' : String(rows[0].value)) +
                              (body.config.agg === 'COUNT' ? ' 行' : ' 元');
            kpi.classList.remove('hidden');
        }
        renderRows(rows, grouped);
    }

    function schedule() {
        clearTimeout(timer);
        timer = setTimeout(run, 300);
    }

    function run() {
        var cfg = buildCfg();
        $('sl-formula').textContent = formulaText(cfg);
        fetch('/api/stats-lab/query', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(cfg)
        }).then(function (resp) { return resp.json().then(function (b) { return { code: resp.status, body: b }; }); })
          .then(function (r) {
            if (r.code !== 200 || !r.body.success) {
                destroyChart();
                $('sl-canvas-wrap').classList.add('hidden');
                $('sl-kpi').classList.add('hidden');
                $('sl-rows-table').classList.add('hidden');
                var err = $('sl-error');
                err.textContent = '查询被拒绝：' + ((r.body && r.body.error) || r.code);
                err.classList.remove('hidden');
                $('sl-sql').textContent = '—'; $('sl-params').textContent = '—';
                return;
            }
            $('sl-sql').textContent = r.body.sql;
            $('sl-params').textContent = JSON.stringify(r.body.params);
            renderResult(r.body);
        }).catch(function (e) {
            var err = $('sl-error');
            err.textContent = '请求失败：' + e;
            err.classList.remove('hidden');
        });
    }

    function exportCfg() {
        var q = encodeURIComponent(JSON.stringify(buildCfg()));
        window.location.href = '/api/stats-lab/export?config=' + q;
    }

    /* ── NL 自然语言（Spec 27 task-115） ── */

    function applyNlConfig(cfg) {
        if (!cfg) return;
        if (cfg.source && OPT.sources[cfg.source]) $('sl-source').value = cfg.source;
        rebuildSourceDeps();
        if (cfg.agg) $('sl-agg').value = cfg.agg;
        if (cfg.column) $('sl-column').value = cfg.column;
        if (cfg.group_by) $('sl-group').value = cfg.group_by;
        else $('sl-group').value = '';
        // 时间范围
        if (cfg.date_range) {
            if (cfg.date_range.field) $('sl-time-field').value = cfg.date_range.field;
            $('sl-start').value = cfg.date_range.start || '';
            $('sl-end').value = cfg.date_range.end || '';
        }
        // 过滤维度（先清空再逐条回填）
        document.querySelectorAll('#sl-filters [data-filter-key]').forEach(function (el) {
            el.value = '';
        });
        if (cfg.filters) {
            Object.keys(cfg.filters).forEach(function (k) {
                var el = document.querySelector('#sl-filters [data-filter-key="' + k + '"]');
                if (el) el.value = String(cfg.filters[k]);
            });
        }
        $('sl-column-field').classList.toggle('hidden', $('sl-agg').value === 'COUNT');
    }

    function parseNl() {
        var text = $('sl-nl-input').value.trim();
        if (!text) return;
        var btn = $('sl-nl-btn');
        btn.disabled = true;
        btn.textContent = '解析中…';
        fetch('/api/stats-lab/parse', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ text: text })
        }).then(function (resp) { return resp.json().then(function (b) { return { code: resp.status, body: b }; }); })
          .then(function (r) {
            btn.disabled = false;
            btn.textContent = '解析';
            var box = $('sl-nl-result');
            if (r.code !== 200 || !r.body.success) {
                box.className = 'stats-lab-nl-result stats-lab-nl-warn';
                box.textContent = '解析失败：' + ((r.body && r.body.error) || r.code);
                return;
            }
            if (!r.body.config) {
                box.className = 'stats-lab-nl-result stats-lab-nl-warn';
                box.textContent = (r.body.warnings || []).join('；') || '无法识别';
                return;
            }
            applyNlConfig(r.body.config);
            box.className = 'stats-lab-nl-result stats-lab-nl-ok';
            box.textContent = '✓ ' + r.body.human_desc;
            schedule();
          }).catch(function (e) {
            btn.disabled = false;
            btn.textContent = '解析';
            var box = $('sl-nl-result');
            box.className = 'stats-lab-nl-result stats-lab-nl-warn';
            box.textContent = '请求失败：' + e;
          });
    }

    /* ── 预设管理（Spec 27 task-118） ── */

    var _presets = [];

    function showPresetMsg(text, ok) {
        var box = $('sl-preset-msg');
        box.className = 'stats-lab-preset-msg ' + (ok ? 'stats-lab-nl-ok' : 'stats-lab-nl-warn');
        box.textContent = text;
        setTimeout(function () { box.classList.add('hidden'); }, 3000);
    }

    function refreshPresets() {
        fetch('/api/stats-lab/presets').then(function (r) { return r.json(); }).then(function (b) {
            _presets = b.presets || [];
            var sel = $('sl-preset-select');
            while (sel.options.length > 1) sel.remove(1);
            _presets.forEach(function (p) {
                var o = document.createElement('option');
                o.value = p.id;
                o.textContent = p.name;
                sel.appendChild(o);
            });
        }).catch(function () {});
    }

    function loadPreset() {
        var id = $('sl-preset-select').value;
        if (!id) { showPresetMsg('请先选择一个预设', false); return; }
        var p = _presets.find(function (x) { return x.id === id; });
        if (!p) { showPresetMsg('预设不存在', false); return; }
        applyNlConfig(p.config);
        showPresetMsg('✓ 已加载：' + p.name, true);
        schedule();
    }

    function savePreset() {
        var name = $('sl-preset-name').value.trim();
        if (!name) { showPresetMsg('请输入预设名称', false); return; }
        var cfg = buildCfg();
        fetch('/api/stats-lab/presets', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name: name, config: cfg })
        }).then(function (r) { return r.json().then(function (b) { return { code: r.status, body: b }; }); })
          .then(function (r) {
            if (r.code === 200 && r.body.success) {
                $('sl-preset-name').value = '';
                showPresetMsg('✓ 已保存：' + name, true);
                refreshPresets();
            } else {
                showPresetMsg('保存失败：' + ((r.body && r.body.error) || r.code), false);
            }
          }).catch(function (e) { showPresetMsg('请求失败：' + e, false); });
    }

    function deletePreset() {
        var id = $('sl-preset-select').value;
        if (!id) { showPresetMsg('请先选择一个预设', false); return; }
        var p = _presets.find(function (x) { return x.id === id; });
        var name = p ? p.name : id;
        if (!confirm('确认删除预设「' + name + '」？')) return;
        fetch('/api/stats-lab/presets/' + id, { method: 'DELETE' })
          .then(function (r) { return r.json(); })
          .then(function (b) {
            if (b.success) {
                showPresetMsg('✓ 已删除：' + name, true);
                refreshPresets();
            } else {
                showPresetMsg('删除失败：' + (b.error || '未知'), false);
            }
          }).catch(function (e) { showPresetMsg('请求失败：' + e, false); });
    }

    function init() {
        fillSelect($('sl-source'), Object.keys(OPT.sources), LABEL.source, false);
        rebuildSourceDeps();
        $('sl-source').addEventListener('change', function () { rebuildSourceDeps(); schedule(); });
        ['sl-agg', 'sl-column', 'sl-time-field', 'sl-group'].forEach(function (id) {
            $(id).addEventListener('change', schedule);
        });
        ['sl-start', 'sl-end'].forEach(function (id) {
            $(id).addEventListener('change', schedule);
        });
        $('sl-agg').addEventListener('change', function () {
            $('sl-column-field').classList.toggle('hidden', $('sl-agg').value === 'COUNT');
        });
        $('sl-export').addEventListener('click', exportCfg);
        // NL 解析（Spec 27 task-115）
        $('sl-nl-btn').addEventListener('click', parseNl);
        $('sl-nl-input').addEventListener('keydown', function (e) {
            if (e.key === 'Enter') { e.preventDefault(); parseNl(); }
        });
        // 预设管理（Spec 27 task-118）
        $('sl-preset-load').addEventListener('click', loadPreset);
        $('sl-preset-save').addEventListener('click', savePreset);
        $('sl-preset-delete').addEventListener('click', deletePreset);
        refreshPresets();
        run();
    }

    init();
}
