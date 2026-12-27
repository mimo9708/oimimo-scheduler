/**
 * oimimo scheduler — tools.js（Spec 54 卡 242 拆分产物，纯移动自 app.js）
 * 职责：工具域——最近使用工具（localStorage）、工具表单 4xx 校验错误片段桥接。
 * 依赖：无。加载顺序第五。
 */

// 工具表单 4xx 校验错误 → 错误片段换入请求目标（HTMX 默认不交换 4xx；
// 仅作用于带 .tool-htmx-form 的表单，不影响既有页面行为）
document.addEventListener('htmx:responseError', function(e) {
    var d = e.detail || {};
    var el = d.elt, xhr = d.xhr;
    if (!el || !xhr || xhr.status < 400 || xhr.status >= 500) return;
    var form = el.classList.contains('tool-htmx-form') ? el : (el.closest ? el.closest('.tool-htmx-form') : null);
    if (!form) return;
    var target = d.target || form;
    target.innerHTML = xhr.responseText;
    if (window.lucide) lucide.createIcons();
});

// 最近使用工具（localStorage `recent_tools`，上限 5；进入工具详情页时写入，D3）
function recordRecentTool(slug, name, icon) {
    if (!slug) return;
    var list = [];
    try { list = JSON.parse(localStorage.getItem('recent_tools') || '[]'); } catch (e) { list = []; }
    if (!Array.isArray(list)) list = [];
    list = list.filter(function(t) { return t && t.slug !== slug; });
    list.unshift({ slug: slug, name: name, url: '/tools/' + slug + '/', icon: icon || 'puzzle' });
    if (list.length > 5) list = list.slice(0, 5);
    try { localStorage.setItem('recent_tools', JSON.stringify(list)); } catch (e) {}
}

/* ═══════════════════════════════════════════════════════════
   卡 244：tools 域模板内联脚本迁入（纯移动）
   ═══════════════════════════════════════════════════════════ */
/* 卡 244：tools__index.html.orig.js 内联脚本迁入（纯移动；IIFE→PageInit，DOM 就绪后初始化） */
function toolsIndexPageInit() {

    // ── 最近使用横条（D3）──
    function renderRecentTools() {
        var wrap = document.getElementById('recent-tools');
        var listEl = document.getElementById('recent-tools-list');
        if (!wrap || !listEl) return;
        var list = [];
        try { list = JSON.parse(localStorage.getItem('recent_tools') || '[]'); } catch (e) {}
        if (!Array.isArray(list) || !list.length) { wrap.classList.add('hidden'); return; }
        listEl.innerHTML = '';
        list.forEach(function(t) {
            if (!t || !t.slug) return;
            var a = document.createElement('a');
            a.className = 'recent-tool-link';
            a.href = t.url || ('/tools/' + t.slug + '/');
            var icon = document.createElement('i');
            icon.setAttribute('data-lucide', t.icon || 'puzzle');
            a.appendChild(icon);
            a.appendChild(document.createTextNode(t.name || t.slug));
            listEl.appendChild(a);
        });
        wrap.classList.remove('hidden');
        if (window.lucide) lucide.createIcons();
    }
    renderRecentTools();

    // ── 搜索（防抖 200ms，前端过滤 name/desc，D2）+ 分组 chip ──
    var kw = '', group = '';
    var timer = null;

    function applyFilter() {
        var cards = document.querySelectorAll('#tool-grid .tool-card');
        var visible = 0;
        cards.forEach(function(card) {
            var name = card.dataset.name || '';
            var desc = card.dataset.desc || '';
            var okKw = !kw || name.toLowerCase().indexOf(kw) !== -1 || desc.toLowerCase().indexOf(kw) !== -1;
            var okGroup = !group || card.dataset.group === group;
            var show = okKw && okGroup;
            card.classList.toggle('hidden', !show);
            if (show) visible++;
            // 命中高亮（先 textContent 再构造，禁 innerHTML 拼接）
            highlightNode(card.querySelector('.tool-card-name'), name, kw);
            highlightNode(card.querySelector('.tool-card-desc'), desc, kw);
        });
        var empty = document.getElementById('tool-search-empty');
        if (empty) empty.classList.toggle('hidden', visible > 0 || !cards.length);
    }

    function highlightNode(el, text, keyword) {
        if (!el) return;
        el.textContent = '';
        if (!keyword) { el.textContent = text; return; }
        var lower = text.toLowerCase(), k = keyword.toLowerCase(), idx = 0, pos;
        while ((pos = lower.indexOf(k, idx)) !== -1) {
            el.appendChild(document.createTextNode(text.slice(idx, pos)));
            var m = document.createElement('mark');
            m.textContent = text.slice(pos, pos + k.length);
            el.appendChild(m);
            idx = pos + k.length;
        }
        el.appendChild(document.createTextNode(text.slice(idx)));
    }

    var searchInput = document.getElementById('tool-search');
    if (searchInput) {
        searchInput.addEventListener('input', function() {
            clearTimeout(timer);
            timer = setTimeout(function() {
                kw = searchInput.value.trim().toLowerCase();
                applyFilter();
            }, 200);
        });
    }
    document.querySelectorAll('#tool-chips .tool-chip').forEach(function(chip) {
        chip.addEventListener('click', function() {
            document.querySelectorAll('#tool-chips .tool-chip').forEach(function(c) { c.classList.remove('active'); });
            chip.classList.add('active');
            group = chip.dataset.group || '';
            applyFilter();
        });
    });

}

/* 卡 244：tools__pricelist.html.orig.js 内联脚本迁入（纯移动；IIFE→PageInit，DOM 就绪后初始化） */
function pricelistPageInit() {

    /* ── 排序防误触发（2026-12-23）──
       原实现每次 pl_initSortable 都重建 Sortable 实例；#pl-app 整区交换（编辑项目保存、
       分类增删改）后旧实例销毁不彻底，且 onEnd 无条件 POST reorder —— 曾出现「编辑了一下
       分类顺序变了」。现改：
       1) 模块级单例：重建前 destroy 全部旧实例并清空，且先解绑旧容器上的 Sortable；
       2) onEnd 里与「上次保存的顺序」比较，相同就什么都不发（幂等，不写库）。 */
    var plSortables = [];                       // 唯一的 Sortable 实例数组（单例守卫）
    var lastCatOrder = null;                   // 上次保存的分类顺序（服务端渲染时的初始顺序）

    function pl_readCatOrder() {
        return Array.prototype.map.call(
            document.querySelectorAll('#pl-cat-list > .pl-cat'),
            function(el) { return el.dataset.cat; }
        );
    }
    function pl_sameOrder(a, b) {
        if (!a || !b || a.length !== b.length) return false;
        for (var i = 0; i < a.length; i++) if (a[i] !== b[i]) return false;
        return true;
    }

    // ── 拖拽排序：分类内 SortableJS，onEnd 收集 ids → dirtyFetch POST reorder ──
    window.pl_initSortable = function() {
        // 单例守卫：清掉全部旧实例（含已 detach 的旧 DOM 上的实例）
        plSortables.forEach(function(s) { try { s.destroy(); } catch (e) {} });
        plSortables = [];
        if (typeof Sortable === 'undefined') return;

        // ── Spec 28 Task 124：分类级拖拽（#pl-cat-list > .pl-cat）──
        var catList = document.getElementById('pl-cat-list');
        if (catList) {
            if (lastCatOrder === null) lastCatOrder = pl_readCatOrder();
            plSortables.push(Sortable.create(catList, {
                handle: '.pl-cat-drag-handle',
                draggable: '.pl-cat',
                animation: 150,
                onStart: function() { catList.classList.add('pl-cat-sorting'); },
                onEnd: function() {
                    catList.classList.remove('pl-cat-sorting');
                    pl_saveCatOrder();
                }
            }));
        }

        // ── 行级拖拽（分类内项目排序）──
        document.querySelectorAll('#pl-app .pl-cat-body').forEach(function(body) {
            plSortables.push(Sortable.create(body, {
                handle: '.pl-drag-handle',
                animation: 150,
                onEnd: function() {
                    var ids = Array.prototype.map.call(body.querySelectorAll('.pl-row'), function(row) {
                        return parseInt(row.dataset.id, 10);
                    });
                    dirtyFetch('/tools/pricelist/reorder', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ ids: ids })
                    }).then(function(res) {
                        if (!res.ok) showToast('排序保存失败', 'error');
                    }).catch(function() { showToast('排序保存失败', 'error'); });
                }
            }));
        });
        // 例图组内拖拽排序（嵌套 Sortable：行拖拽走 .pl-drag-handle 手柄，互不干扰）
        document.querySelectorAll('#pl-app .pl-thumbs').forEach(function(box) {
            plSortables.push(Sortable.create(box, {
                draggable: '.pl-thumb-item',
                animation: 150,
                onEnd: function() {
                    var ids = Array.prototype.map.call(box.querySelectorAll('.pl-thumb-item'), function(el) {
                        return parseInt(el.dataset.imgid, 10);
                    });
                    if (ids.length < 2) return;
                    dirtyFetch('/tools/pricelist/images/reorder', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ ids: ids })
                    }).then(function(res) {
                        if (!res.ok) showToast('例图排序保存失败', 'error');
                    }).catch(function() { showToast('例图排序保存失败', 'error'); });
                }
            }));
        });
    };

    // ── 分类排序保存（Spec 28 Task 124 + 2026-12-23 防误触发）：收集 #pl-cat-list 下
    //    .pl-cat 顺序 → 与上次保存顺序比较，相同则不发（幂等，不写库） ──
    window.pl_saveCatOrder = function() {
        var cats = pl_readCatOrder();
        if (lastCatOrder !== null && pl_sameOrder(cats, lastCatOrder)) {
            return;   // 顺序没变：不写库（防 Sortable onEnd 误触发）
        }
        dirtyFetch('/tools/pricelist/categories/reorder', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ categories: cats, preset: pl_activePresetId() })
        }).then(function(res) {
            if (res.ok) { lastCatOrder = cats; showToast('分类顺序已保存', 'success'); }
            else showToast('分类排序保存失败', 'error');
        }).catch(function() { showToast('分类排序保存失败', 'error'); });
    };

    // ── 分类上下移动按钮（Spec 28 Task 124）──
    window.pl_moveCat = function(btn, dir) {
        var cat = btn.closest('.pl-cat');
        var list = cat.parentElement;
        var cats = Array.prototype.slice.call(list.querySelectorAll(':scope > .pl-cat'));
        var idx = cats.indexOf(cat);
        var newIdx = idx + dir;
        if (newIdx < 0 || newIdx >= cats.length) return;
        if (dir > 0) {
            list.insertBefore(cats[newIdx], cat);
        } else {
            list.insertBefore(cat, cats[newIdx]);
        }
        pl_saveCatOrder();
    };

    // ── 看板整区刷新：例图上传/删除后 fetch 片段替换 #pl-app（多图语义下就地 DOM 拼接不可靠） ──
    // 2026-12-23：整区替换前先 detach 旧 Sortable 实例，替换后重置「上次保存顺序」基准。
    window.pl_refreshBoard = function() {
        // Spec 96 卡 409 补漏：原裸 fetch 无 preset → 刷新后换成默认预设的看板；
        // 改走 dirtyFetch（自动给 /tools/pricelist/ URL 补 ?preset=）。
        return dirtyFetch('/tools/pricelist/board').then(function(r) { return r.text(); }).then(function(html) {
            var app = document.getElementById('pl-app');
            if (app) app.innerHTML = html;
            if (window.lucide) lucide.createIcons();
            lastCatOrder = null;           // 新 DOM 重新取基准（防止旧基准误判）
            window.pl_initSortable();
            lastCatOrder = pl_readCatOrder();
            // 普通 fetch 替换 #pl-app 不会触发 htmx:afterSettle → 手动刷右侧预览
            if (typeof window.pl_renderPreview === 'function') window.pl_renderPreview();
        });
    };

    // ── 例图上传：共享 file input，change → FormData dirtyFetch，成功后整区刷新 ──
    window.pl_uploadClick = function(id) {
        window.__plPendingId = id;
        window.__plPendingReplaceId = 0;
        document.getElementById('pl-file').click();
    };

    // Spec 96 卡 410：双击例图 → 替换该图（保留 img_id / 顺序不变）
    window.pl_replaceImageClick = function(ev, imgId) {
        if (ev && ev.preventDefault) ev.preventDefault();
        window.__plPendingReplaceId = imgId;
        window.__plPendingId = 0;
        document.getElementById('pl-file').click();
    };

    var fileInput = document.getElementById('pl-file');
    if (fileInput) {
        fileInput.addEventListener('change', function() {
            var id = window.__plPendingId;
            var replaceId = window.__plPendingReplaceId;
            var file = fileInput.files && fileInput.files[0];
            fileInput.value = '';
            if (!file) return;
            var fd = new FormData();
            fd.append('image', file);
            if (replaceId) {
                // 替换模式
                showToast('替换中…', 'info');
                dirtyFetch('/tools/pricelist/images/' + replaceId + '/replace',
                    { method: 'POST', body: fd })
                    .then(function(res) { return res.json(); })
                    .then(function(d) {
                        if (d.success) {
                            showToast('例图已替换', 'success');
                            pl_refreshBoard();
                        } else {
                            showToast(d.error || '替换失败', 'error');
                        }
                    })
                    .catch(function() { showToast('替换失败', 'error'); });
                return;
            }
            if (!id) return;
            showToast('上传中…', 'info');
            dirtyFetch('/tools/pricelist/' + id + '/upload-example', { method: 'POST', body: fd })
                .then(function(res) { return res.json(); })
                .then(function(d) {
                    if (d.success) {
                        showToast('例图已上传', 'success');
                        pl_refreshBoard();
                    } else {
                        showToast(d.error || '上传失败', 'error');
                    }
                })
                .catch(function() { showToast('上传失败', 'error'); });
        });
    }

    // ── 删除单张例图 ──
    window.pl_removeImage = function(imgId) {
        if (!confirm('删除这张例图？')) return;
        dirtyFetch('/tools/pricelist/images/' + imgId + '/delete', { method: 'POST' })
            .then(function(res) { return res.json(); })
            .then(function(d) {
                if (d.success) {
                    showToast('例图已删除', 'success');
                    pl_refreshBoard();
                } else {
                    showToast(d.error || '操作失败', 'error');
                }
            });
    };

    // ── 分类管理（2026-12-23）：新建/重命名弹窗提交、显隐切换、删除 ──
    // 弹窗内表单为 htmx 提交（hx-post → #center-modal-body），成功后由响应 HX-Retarget 重渲染 #pl-app。
    window.pl_submitCategoryForm = function (form) {
        // 兜底：极端情况下 htmx 未接管时也能提交（直接 POST 后整页刷新）
        if (window.htmx) return;
        var fd = new FormData(form);
        fetch(form.getAttribute('action'), { method: 'POST', body: fd })
            .then(function () { window.location.reload(); });
    };

    window.pl_toggleCatVisible = function (btn, cat) {
        var catEl = btn.closest('.pl-cat');
        var wasVisible = !catEl.classList.contains('pl-cat-hidden');
        var next = wasVisible ? 0 : 1;
        var fd = new FormData();
        fd.append('visible', String(next));
        dirtyFetch('/tools/pricelist/categories/' + encodeURIComponent(cat) + '/toggle-visible', {
            method: 'POST', body: fd
        }).then(function (res) { return res.json(); })
            .then(function (d) {
                if (!d.success) { showToast(d.error || '操作失败', 'error'); return; }
                catEl.classList.toggle('pl-cat-hidden', next === 0);
                btn.classList.toggle('is-off', next === 0);
                var ic = btn.querySelector('i');
                if (ic) ic.setAttribute('data-lucide', next === 1 ? 'eye' : 'eye-off');
                if (window.lucide) lucide.createIcons();
                // 分类显隐就地翻转 DOM 不触发 htmx:afterSettle → 手动刷右侧成品预览
                if (typeof window.pl_renderPreview === 'function') window.pl_renderPreview();
                showToast(next === 1 ? '分类「' + cat + '」已显示在成品' : '分类「' + cat + '」已隐藏（不进成品预览）', 'success');
            })
            .catch(function () { showToast('操作失败', 'error'); });
    };

    window.pl_deleteItem = function (btn, id, name) {
        if (!confirm('删除项目「' + (name || ('#' + id)) + '」？\n其例图会一并删除，无法恢复。')) return;
        dirtyFetch('/tools/pricelist/' + id + '/delete', { method: 'POST' })
            .then(function (res) {
                if (!res.ok) { showToast('删除失败', 'error'); return; }
                showToast('项目「' + (name || ('#' + id)) + '」已删除', 'success');
                pl_refreshBoard();
            })
            .catch(function () { showToast('删除失败', 'error'); });
    };

    window.pl_deleteCat = function (btn, cat) {
        if (!confirm('删除分类「' + cat + '」？\n仅空分类可删除；分类下有项目时会提示先移走项目。')) return;
        dirtyFetch('/tools/pricelist/categories/' + encodeURIComponent(cat) + '/delete', { method: 'POST' })
            .then(function (res) { return res.json(); })
            .then(function (d) {
                if (!d.success) { showToast(d.error || '删除失败', 'error'); return; }
                showToast(d.message || ('分类「' + cat + '」已删除'), 'success');
                pl_refreshBoard();
            })
            .catch(function () { showToast('删除失败', 'error'); });
    };

    // ── meta 卡片：菜单标题/附注保存即存 settings ──
    window.pl_saveMeta = function() {
        var title = document.getElementById('pl-meta-title');
        var note = document.getElementById('pl-meta-note');
        var fd = new FormData();
        fd.append('title', title ? title.value : '');
        fd.append('note', note ? note.value : '');
        fd.append('preset', pl_activePresetId());
        dirtyFetch('/tools/pricelist/meta', { method: 'POST', body: fd })
            .then(function(res) { return res.json(); })
            .then(function(d) {
                if (d.success) showToast('菜单信息已保存', 'success');
                else showToast('保存失败', 'error');
            })
            .catch(function() { showToast('保存失败', 'error'); });
    };

    /* ══════════════════════════════════════════════════════════
       多预设 + 行内价格编辑 + 实时预览（2026-12-23 原型落地）
       ══════════════════════════════════════════════════════════ */
    window.pl_activePresetId = function() {
        var tab = document.querySelector('[data-preset-tab][aria-selected="true"]');
        return tab ? parseInt(tab.getAttribute('data-preset-tab'), 10) : 0;
    };

    // 预设切换：整页跳转（服务端按 preset 渲染）——简单可靠，不动既有 htmx 流程
    window.pl_switchPreset = function(pid) {
        window.location.href = '/tools/pricelist/edit?preset=' + encodeURIComponent(pid);
    };

    // 预设齿轮菜单（复制 / 重命名 / 删除）
    window.pl_openPresetMenu = function(pid, anchor) {
        var menu = document.getElementById('pl-tab-menu');
        if (!menu) return;
        if (!menu.hidden && menu.dataset.for === String(pid)) { menu.hidden = true; return; }
        var nameEl = anchor.closest('[data-preset-tab]').querySelector('.tab-name');
        var pname = nameEl ? nameEl.textContent : '';
        menu.innerHTML =
            '<div class="menu-label">' + (pname || '') + '</div>' +
            '<button type="button" onclick="pl_menuRenamePreset(' + pid + ')">重命名</button>' +
            '<button type="button" onclick="pl_menuDuplicatePreset(' + pid + ')">复制一份</button>' +
            '<div class="menu-sep"></div>' +
            '<button type="button" class="menu-danger" onclick="pl_menuDeletePreset(' + pid + ')">删除预设</button>';
        menu.dataset.for = String(pid);
        menu.hidden = false;
        var r = anchor.getBoundingClientRect();
        menu.style.left = Math.min(r.left, window.innerWidth - 190) + 'px';
        menu.style.top = (r.bottom + 6) + 'px';
    };
    window.pl_menuRenamePreset = function(pid) {
        document.getElementById('pl-tab-menu').hidden = true;
        openCenterModal('/tools/pricelist/presets/' + pid + '/rename', '重命名预设');
    };
    window.pl_menuDuplicatePreset = function(pid) {
        document.getElementById('pl-tab-menu').hidden = true;
        dirtyFetch('/tools/pricelist/presets/' + pid + '/duplicate', { method: 'POST' })
            .then(function(res) { return res.text(); })
            .then(function(html) {
                var app = document.getElementById('pl-app');
                if (app) app.innerHTML = html;
                if (window.lucide) lucide.createIcons();
                lastCatOrder = null;
                window.pl_initSortable();
                lastCatOrder = pl_readCatOrder();
                window.pl_renderPreview();
                showToast('预设已复制', 'success');
            })
            .catch(function() { showToast('复制失败', 'error'); });
    };
    window.pl_menuDeletePreset = function(pid) {
        document.getElementById('pl-tab-menu').hidden = true;
        if (!confirm('删除这个预设？里面的分类与项目会一起删除。\n（若删的是默认预设，历史数据会归到下一份预设）')) return;
        dirtyFetch('/tools/pricelist/presets/' + pid + '/delete', { method: 'POST' })
            .then(function(res) { return res.text(); })
            .then(function(html) {
                var app = document.getElementById('pl-app');
                if (app) app.innerHTML = html;
                if (window.lucide) lucide.createIcons();
                lastCatOrder = null;
                window.pl_initSortable();
                lastCatOrder = pl_readCatOrder();
                window.pl_renderPreview();
                showToast('预设已删除', 'success');
            })
            .catch(function() { showToast('删除失败', 'error'); });
    };

    // ── 行内价格/单位编辑 ──
    window.pl_openInlineEdit = function(el) {
        var row = el.closest('.pl-row');
        if (!row) return;
        var wasEditing = row.classList.contains('is-editing');
        document.querySelectorAll('.pl-row.is-editing').forEach(function(r) { r.classList.remove('is-editing'); });
        if (wasEditing) return;   // 再点一次收起
        row.classList.add('is-editing');
        var inp = row.querySelector('.pl-inline-editor input[data-f="price"]');
        if (inp) { inp.focus(); inp.select(); }
    };

    window.pl_cancelInlineEdit = function(row) {
        row.classList.remove('is-editing');
    };

    window.pl_saveInlineEdit = function(row) {
        var id = parseInt(row.getAttribute('data-item') || row.dataset.id, 10);
        if (!id) return;
        var priceEl = row.querySelector('.pl-inline-editor input[data-f="price"]');
        var maxEl = row.querySelector('.pl-inline-editor input[data-f="max"]');
        var unitEl = row.querySelector('.pl-inline-editor input[data-f="unit"]');
        // 复用既有 update 路由的 JSON 提交（不带表单整表单，只更新价格三列）
        var payload = {
            price: priceEl ? priceEl.value : '',
            price_max: maxEl ? maxEl.value : '',
            unit: unitEl ? unitEl.value : '',
            preset: pl_activePresetId()
        };
        dirtyFetch('/tools/pricelist/' + id + '/inline-update', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        }).then(function(res) { return res.json(); })
            .then(function(d) {
                if (!d.success) { showToast(d.error || '保存失败', 'error'); return; }
                row.querySelector('[data-render="price"]').textContent = d.price_text || '';
                var unitSpan = row.querySelector('[data-unit-open]');
                if (unitSpan) unitSpan.textContent = d.unit || '';
                row.classList.remove('is-editing');
                window.pl_renderPreview();
                showToast('价格已保存', 'success');
            })
            .catch(function() { showToast('保存失败', 'error'); });
    };

    // ── 右侧实时预览：按当前 DOM 渲染（与预览页同构缩略） ──
    window.pl_renderPreview = function() {
        var box = document.getElementById('pl-menu-mini');
        if (!box) return;
        function esc(s) { var d = document.createElement('div'); d.textContent = s == null ? '' : String(s); return d.innerHTML; }
        function fmtMoney(n) {
            if (n === '' || n === null || n === undefined || isNaN(n)) return '';
            return '¥' + (Math.round(Number(n) * 100) / 100).toString().replace(/\.00$/, '');
        }
        function fmtRange(p, m) {
            var hasP = p !== '' && !isNaN(p) && Number(p) > 0;
            var hasM = m !== '' && m !== null && m !== undefined && !isNaN(m) && Number(m) > 0;
            if (hasP && hasM && Number(m) > Number(p)) return fmtMoney(p) + '–' + fmtMoney(m).slice(1);
            return hasP ? fmtMoney(p) : '¥0';
        }
        var title = document.getElementById('pl-meta-title');
        var note = document.getElementById('pl-meta-note');
        var html = '<div class="m-title">' + esc(title ? title.value : '价目表') + '</div>' +
            '<div class="m-sub">COMMISSION · PRICE LIST</div>';
        var visIdx = 0;
        document.querySelectorAll('#pl-cat-list > .pl-cat').forEach(function(cat) {
            if (cat.classList.contains('pl-cat-hidden')) return;
            visIdx += 1;
            var catName = cat.querySelector('.pl-cat-name');
            html += '<div class="m-cat"><span class="m-cat-no">' + String(visIdx).padStart(2, '0') + '</span>' +
                '<span class="m-cat-name">' + esc(catName ? catName.textContent : '') + '</span></div>';
            cat.querySelectorAll('.pl-row').forEach(function(row) {
                var nameEl = row.querySelector('.pl-name');
                var priceEl = row.querySelector('[data-render="price"]');
                var unitEl = row.querySelector('[data-unit-open]');
                var descEl = row.querySelector('.pl-desc');
                var priceText = priceEl ? priceEl.textContent : '';
                if (row.classList.contains('is-editing')) {
                    var pInp = row.querySelector('.pl-inline-editor input[data-f="price"]');
                    var mInp = row.querySelector('.pl-inline-editor input[data-f="max"]');
                    if (pInp) priceText = fmtRange(pInp.value, mInp ? mInp.value : '');
                }
                var unitText = unitEl ? unitEl.textContent : '';
                var descText = descEl ? descEl.textContent : '';
                // 例图：与预览页同构的图块（pl-menu-imgs 网格；1 张 320px 单列，2-3 张等分多列）
                // 只取确实加载成功的图（naturalWidth>0）：文件缺失的图不渲染进预览，避免裂图
                var imgs = row.querySelectorAll('.pl-thumbs .pl-thumb-item img');
                var okImgs = [];
                for (var q = 0; q < imgs.length; q++) {
                    if (imgs[q].naturalWidth > 0) okImgs.push(imgs[q]);
                }
                var imgsHtml = '';
                if (okImgs.length) {
                    imgsHtml = '<div class="pl-menu-imgs pl-imgs-' + okImgs.length + '">';
                    for (var k = 0; k < okImgs.length; k++) {
                        imgsHtml += '<img class="pl-menu-img" src="' + esc(okImgs[k].getAttribute('src') || '') + '" alt="">';
                    }
                    imgsHtml += '</div>';
                }
                html += '<div class="m-item">' + imgsHtml +
                    '<div class="m-item-head"><span class="m-item-name">' + esc(nameEl ? nameEl.textContent : '') +
                    '</span><span class="m-leader"></span><span class="m-price">' + esc(priceText) +
                    (unitText ? '<span class="m-unit">' + esc(unitText) + '</span>' : '') + '</span></div>' +
                    (descText ? '<div class="m-desc">' + esc(descText) + '</div>' : '') + '</div>';
            });
        });
        var noteVal = note ? note.value : '';
        if (noteVal) html += '<div class="m-note">' + esc(noteVal) + '</div>';
        box.innerHTML = html;
    };
    window.pl_onMetaInput = function() { window.pl_renderPreview(); };

    // 首次渲染预览 + 挂全局事件（行内编辑、菜单关闭、预览同步）
    window.pl_renderPreview();
    document.addEventListener('click', function(e) {
        var menu = document.getElementById('pl-tab-menu');
        if (menu && !menu.hidden && !e.target.closest('#pl-tab-menu') && !e.target.closest('[data-tab-gear]')) {
            menu.hidden = true;
        }
        if (e.target.closest('[data-inline-save]')) {
            window.pl_saveInlineEdit(e.target.closest('.pl-row')); return;
        }
        if (e.target.closest('[data-inline-cancel]')) {
            window.pl_cancelInlineEdit(e.target.closest('.pl-row')); return;
        }
        if (!e.target.closest('.pl-row.is-editing') && !e.target.closest('.pl-price-main') && !e.target.closest('.pl-price-unit')) {
            document.querySelectorAll('.pl-row.is-editing').forEach(function(r) { r.classList.remove('is-editing'); });
        }
    });
    document.addEventListener('keydown', function(e) {
        if (e.key === 'Escape') {
            document.querySelectorAll('.pl-row.is-editing').forEach(function(r) { r.classList.remove('is-editing'); });
            var menu = document.getElementById('pl-tab-menu');
            if (menu) menu.hidden = true;
        }
        if (e.key === 'Enter' && e.target.closest('.pl-inline-editor')) {
            window.pl_saveInlineEdit(e.target.closest('.pl-row'));
        }
    });
    document.addEventListener('input', function(e) {
        if (e.target.closest('.pl-inline-editor')) window.pl_renderPreview();
    });
    // 例图加载失败（onerror 已在模板中给 <img> 挂）→ 触发预览重绘（去掉裂图）
    document.addEventListener('error', function(e) {
        if (e.target && e.target.tagName === 'IMG' && e.target.closest && e.target.closest('.pl-thumb-item')) {
            if (typeof window.pl_renderPreview === 'function') window.pl_renderPreview();
        }
    }, true);

    window.pl_initSortable();
    lastCatOrder = pl_readCatOrder();
    // 写操作后 #pl-app 整区重渲染 → 重新绑定拖拽
    document.addEventListener('htmx:afterSettle', function(e) {
        var t = e.detail && e.detail.target;
        if (t && (t.id === 'pl-app' || (t.closest && t.closest('#pl-app')))) {
            lastCatOrder = null;       // 新 DOM：重置基准
            window.pl_initSortable();
            lastCatOrder = pl_readCatOrder();
            if (typeof window.pl_renderPreview === 'function') window.pl_renderPreview();
        }
    });

}

/* 卡 244：tools__pricelist_preview.html.orig.js 内联脚本迁入（纯移动；IIFE→PageInit，DOM 就绪后初始化） */
function pricelistPreviewPageInit() {

    var EXPORT_SCALE = 2;                       // 兼容默认（5 档表见 PL_EXPORT_SIZES）
    var exporting = false;

    // Spec 97：导出尺寸档位表（与导出弹窗同源；key=目标 CSS 宽）
    var PL_EXPORT_SIZES = [
        { key: '320',  label: '迷你',     width: 320, scale: 1, est: '约 40–70 KB',  note: '微信小图 / 群聊直发' },
        { key: '480',  label: '小',       width: 480, scale: 1, est: '约 90–150 KB', note: '社交平台配图 / 小红书封面' },
        { key: '640',  label: '中',       width: 640, scale: 2, est: '约 250–500 KB', note: '浏览、转发、一般分享（现默认）' },
        { key: '960',  label: '大',       width: 960, scale: 1, est: '约 350–700 KB', note: '需要放大看细节（1× 高清）' },
        { key: '1280', label: '原尺寸 2×', width: 640, scale: 2, est: '约 1–3 MB',    note: '打印 / 高清存档（体积最大）' }
    ];
    var EXPORT_SIZE_KEY = 'pl_export_size';
    var EXPORT_FMT_KEY = 'pl_export_fmt';

    function pl_exportOpts(opt) {
        opt = opt || {};
        var key = String(opt.sizeKey || '').replace(/[^0-9]/g, '') || '640';
        var sz = null;
        for (var i = 0; i < PL_EXPORT_SIZES.length; i++) {
            if (PL_EXPORT_SIZES[i].key === key) { sz = PL_EXPORT_SIZES[i]; break; }
        }
        if (!sz) sz = PL_EXPORT_SIZES[2];
        var fmt = (opt.fmt || 'png').toLowerCase() === 'jpg' ? 'jpg' : 'png';
        var scale = opt.scale ? Number(opt.scale) : sz.scale;
        return {
            sizeKey: sz.key, width: sz.width, scale: scale, fmt: fmt,
            mime: fmt === 'jpg' ? 'image/jpeg' : 'image/png',
            quality: fmt === 'jpg' ? 0.82 : undefined,
            imgSource: sz.width <= 480 ? 'thumb' : (sz.width >= 960 ? 'original' : 'preview'),
            label: sz.label
        };
    }
    // 导出文件名：价目表-YYYYMMDD-<档>.png|jpg（按分类：价目表_<分类>_YYYYMMDD_<档>.png|jpg）
    function pl_exportExt(o) { return '.' + (o.fmt === 'jpg' ? 'jpg' : 'png'); }
    function pl_exportFileBase(o, prefix) {
        return (prefix ? prefix : '价目表') + '-' + dateStamp() + '-' + o.sizeKey + '-' + o.label;
    }
    function pl_exportFileCat(o, safeName) {
        return '价目表_' + safeName + '_' + dateStamp() + '_' + o.sizeKey + '-' + o.label;
    }


    // ── 克隆菜单并内联全部计算样式（foreignObject 内无样式表，必须逐节点搬运） ──
    // 历史遗留函数：自 Spec 97 卡 412 起 renderToBlob 改走离屏真实排版（renderOffscreenToBlob），
    // 本函数不再被调用；保留空壳只为兼容脚本锚点（spec36 契约：inlineImages 与 renderToBlob 之间不能插函数）。
    // 2026-12-26 清理：原「按目标宽重排」实现会在窄档改 width / --font-size-base 却对绝对字号无效，
    // 已删除；能力由离屏助手「版式固定 640、canvas 按档位等比缩放」承担。
    function buildStyledClone() {
        var src = document.getElementById('pl-menu');
        return src ? src.cloneNode(true) : null;
    }

    // ── 例图转 data-URI（同源 fetch，避免 foreignObject 画布污染） ──
    function inlineImages(clone, opt) {
        var imgs = Array.prototype.slice.call(clone.querySelectorAll('img'));
        return imgs.reduce(function(p, img) {
            return p.then(function() {
                // Spec 97：按档位选例图源（thumb_* 200px / preview_* 800px / original_* 原图），
                // 无对应源回退当前 src（preview）。选源只影响导出内联的图，不改页面 DOM。
                var src = img.src;
                var srcMode = opt && opt.imgSource;
                if (srcMode === 'thumb') {
                    var t = src.replace('/preview_', '/thumb_');
                    if (t !== src) src = t;   // 缺失时 fetch 404 → 走 .catch 移除（graceful skip）
                } else if (srcMode === 'original') {
                    // 原图文件名规则 original_<key>.<ext>（ext 未知，不强猜）→ 仍用 preview
                }
                // Spec 36 卡 191：fetch 对 404 不 reject，必须显式校验 r.ok；
                // 非 ok 抛错走 .catch 移除该图（graceful skip），避免 404 页 text/html
                // 被内联成 data:text/html 写入 img.src，导出 PNG 渲染破图图标
                return fetch(src).then(function(r) {
                    if (!r.ok) {
                        // 档位图缺失（无 thumb_*）→ 回退当前 src（preview），仍按 Spec 36 校验
                        return fetch(img.src).then(function(r2) {
                            if (!r2.ok) throw new Error('HTTP ' + r2.status);
                            return r2.blob();
                        });
                    }
                    return r.blob();
                })
                    .then(function(blob) {
                        return new Promise(function(resolve) {
                            var fr = new FileReader();
                            fr.onload = function() { img.src = fr.result; resolve(); };
                            fr.onerror = function() { img.remove(); resolve(); };
                            fr.readAsDataURL(blob);
                        });
                    })
                    .catch(function() { img.remove(); });
            });
        }, Promise.resolve());
    }

    // ── SVG foreignObject → canvas → blob（T22.19 自研导出器；Spec 97 参数化） ──
    function renderToBlob(opt) {
        opt = pl_exportOpts(opt || {});
        var src = document.getElementById('pl-menu');
        // Spec 97 补丁（2026-12-26）：原实现 clone 后未挂进文档就量 clientHeight → h=0 → 480×0 全白。
        // 改为统一走「离屏真实排版」助手：先挂进 body 的离屏 holder（真实排版/样式/图片解码），量出真实宽高再序列化。
        return renderOffscreenToBlob(src, opt.width, opt);
    }

    function dateStamp() {
        var d = new Date();
        var m = String(d.getMonth() + 1).padStart(2, '0');
        var day = String(d.getDate()).padStart(2, '0');
        return '' + d.getFullYear() + m + day;
    }

    function withBusy(btn, fn) {
        if (exporting) { showToast('正在导出中，请稍候…', 'info'); return Promise.resolve(); }
        exporting = true;
        if (btn) { btn.disabled = true; }
        var finish = function() {
            exporting = false;
            if (btn) { btn.disabled = false; }
        };
        var p;
        try {
            p = fn();
        } catch (err) {
            finish();
            showToast('导出失败：' + (err && err.message ? err.message : '未知错误'), 'error');
            return Promise.resolve();
        }
        return Promise.resolve(p).then(function(v) {
            finish();
            return v;
        }, function(err) {
            finish();
            console.error('[pricelist export]', err);
            showToast('导出失败：' + (err && err.message ? err.message : '未知错误'), 'error');
            throw err;
        });
    }

    // Spec 97：读/写导出记忆（尺寸档位 + 格式），只进 localStorage
    function pl_exportReadPrefs() {
        var sizeKey = '640', fmt = 'png';
        try {
            if (localStorage.getItem(EXPORT_SIZE_KEY)) sizeKey = String(localStorage.getItem(EXPORT_SIZE_KEY));
            if (localStorage.getItem(EXPORT_FMT_KEY) === 'jpg') fmt = 'jpg';
        } catch (e) { /* 隐私模式忽略 */ }
        return { sizeKey: sizeKey, fmt: fmt };
    }
    function pl_exportWritePrefs(opt) {
        try {
            if (opt && opt.sizeKey) localStorage.setItem(EXPORT_SIZE_KEY, opt.sizeKey);
            if (opt && opt.fmt) localStorage.setItem(EXPORT_FMT_KEY, opt.fmt);
        } catch (e) {}
    }
    function _plExportTriggerDownload(blob, name) {
        var a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = name;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(function() { URL.revokeObjectURL(a.href); }, 3000);
    }

    window.pl_downloadPng = function(btn, opt) {
        withBusy(btn, function() {
            var o = pl_exportOpts(opt || pl_exportReadPrefs());
            // Spec 31：卡片视图下改 helper 渲染 #pl-menu；Spec 97 按档位宽/倍率/格式
            var cardsEl = document.getElementById('pl-cards');
            var isCards = cardsEl && !cardsEl.hidden;
            var renderPromise = isCards
                ? renderOffscreenToBlob(document.getElementById('pl-menu'), o.width, o)
                : renderToBlob(o);
            return renderPromise.then(function(blob) {
                _plExportTriggerDownload(blob, pl_exportFileBase(o) + pl_exportExt(o));
                showToast((o.fmt === 'jpg' ? 'JPG' : 'PNG') + ' 已下载（' + o.label + '）', 'success');
            });
        });
    };

    // ── Spec 31 卡 146：唯一离屏渲染助手（收敛 renderFragmentToBlob + buildStyledClone） ──
    // srcNode: 任意 DOM 节点（可来自 hidden 容器）；width: 导出 CSS 宽度（默认 640）
    // Spec 97：第三参 opt {scale, mime, quality, imgSource}；缺省=旧行为（640/2×/PNG）
    function renderOffscreenToBlob(srcNode, width, opt) {
        opt = pl_exportOpts(opt ? Object.assign({ sizeKey: String(width || 640) }, opt) : {});
        if (width === undefined) width = opt.width;   // 档位宽（640 档即 640；原尺寸 2× 也用 640 排版）
        opt.width = width;
        // 1. 建离屏 holder：className='tool-pricelist' + 从 #pl-menu 继承背景/文字/字体
        var holder = document.createElement('div');
        holder.className = 'tool-pricelist';
        var menu = document.getElementById('pl-menu');
        // 版式宽固定 640（#pl-menu 的版式宽），档位只在 canvas 输出时按 width*scale 缩放
        var layoutWidth = (menu && menu.clientWidth) || 640;
        var holderStyle = 'position:fixed;left:-9999px;top:0;width:' + layoutWidth + 'px;';
        if (menu) {
            var mcs = window.getComputedStyle(menu);
            holderStyle += 'background:' + mcs.backgroundColor +
                ';color:' + mcs.color +
                ';font-family:' + mcs.fontFamily +
                ';font-size:' + mcs.fontSize +
                ';padding:' + mcs.padding + ';';
        }
        holder.style.cssText = holderStyle;
        // Spec 97 补丁（2026-12-26）：档位只改光栅化输出宽度（canvas = width*scale），排版保持 640 版式。
        // 之前往 holder 塞 --font-size-base / 改 fontSize 无效（clone 内联了绝对字号），且把 width 设为档位宽
        // 会让 320/480 的版式被挤爆（见 buildStyledClone 同款注释）。
        // 2. cloneNode(true) 挂进 holder 真实排版（规避 display:none 源 computedStyle 不可靠 §6.8）
        var clone = srcNode.cloneNode(true);
        // 移除单卡下载按钮（不应出现在导出 PNG 中）
        var dlBtns = clone.querySelectorAll('.pl-card-dl-btn');
        for (var b = 0; b < dlBtns.length; b++) dlBtns[b].remove();
        holder.appendChild(clone);
        document.body.appendChild(holder);
        // 3. img.decode() 等待（消除解码竞态 §6.6）
        var imgs = Array.prototype.slice.call(holder.querySelectorAll('img'));
        var decodePromises = imgs.map(function(img) {
            return img.decode().catch(function() { /* 忽略解码失败 */ });
        });
        return Promise.all(decodePromises).then(function() {
            // 4. 再克隆 holder 做 computedStyle 内联（同 buildStyledClone 逻辑）
            var exportClone = holder.cloneNode(true);
            // 根节点定位强制 static/auto（收敛 Spec 30 两修复点）
            exportClone.style.position = 'static';
            exportClone.style.left = '';
            exportClone.style.top = '';
            var srcNodes = [holder];
            var cloneNodes = [exportClone];
            (function collect(el, arr) {
                for (var i = 0; i < el.children.length; i++) {
                    arr.push(el.children[i]);
                    collect(el.children[i], arr);
                }
            })(holder, srcNodes);
            (function collect(el, arr) {
                for (var i = 0; i < el.children.length; i++) {
                    arr.push(el.children[i]);
                    collect(el.children[i], arr);
                }
            })(exportClone, cloneNodes);
            for (var i = 0; i < srcNodes.length; i++) {
                var cs = window.getComputedStyle(srcNodes[i]);
                var st = cloneNodes[i].style;
                for (var j = 0; j < cs.length; j++) {
                    var prop = cs[j];
                    if (prop === 'width' || prop === 'height' || prop === 'position' ||
                        prop === 'top' || prop === 'left' || prop === 'right' || prop === 'bottom') continue;
                    var val = cs.getPropertyValue(prop);
                    if (val.indexOf('url(') !== -1) val = 'none';
                    st.setProperty(prop, val);
                }
                cloneNodes[i].removeAttribute('class');
                if (cloneNodes[i].tagName === 'IMG') {
                    cloneNodes[i].setAttribute('width', String(srcNodes[i].clientWidth || 56));
                    cloneNodes[i].setAttribute('height', String(srcNodes[i].clientHeight || 56));
                }
            }
            exportClone.setAttribute('xmlns', 'http://www.w3.org/1999/xhtml');
            // 版式宽 = holder 的宽（640），canvas 再按 width*scale 输出
            exportClone.style.width = layoutWidth + 'px';
            exportClone.style.margin = '0';
            // 5. 图片转 dataURI + SVG foreignObject → canvas → blob（canvas 宽 = width*scale）
            return inlineImages(exportClone, opt).then(function() {
                var w = layoutWidth;
                var h = holder.clientHeight;
                var xhtml = new XMLSerializer().serializeToString(exportClone);
                var svg = '<svg xmlns="http://www.w3.org/2000/svg" width="' + w + '" height="' + h + '">' +
                          '<foreignObject width="100%" height="100%">' + xhtml + '</foreignObject></svg>';
                var dataUrl = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
                return new Promise(function(resolve, reject) {
                    var image = new Image();
                    image.onload = function() {
                        // Spec 97 补丁（2026-12-26 二次）：输出像素 = 档位宽 × scale；
                        // 版式图 w=640 → 用 drawImage 目标矩形显式缩放（ctx.scale 缩 640→480 在 Chrome 上
                        // 产出空白：480×60 全白，实测）——改为画到目标尺寸，并在 image.onload 后延迟一帧再画。
                        var outW = Math.max(1, Math.round(opt.width * opt.scale));
                        var outH = Math.max(1, Math.round(h * (outW / w)));
                        requestAnimationFrame(function() {
                            var canvas = document.createElement('canvas');
                            canvas.width = outW;
                            canvas.height = outH;
                            var ctx = canvas.getContext('2d');
                            if (opt.fmt === 'jpg') { ctx.fillStyle = '#ffffff'; ctx.fillRect(0, 0, outW, outH); }
                            ctx.drawImage(image, 0, 0, outW, outH);
                            canvas.toBlob(function(blob) {
                                if (blob && blob.size > 0) resolve(blob);
                                else reject(new Error('toBlob failed'));
                            }, opt.mime, opt.quality);
                        });
                    };
                    image.onerror = function() { reject(new Error('svg render failed')); };
                    image.src = dataUrl;
                });
            });
        }).finally(function() {
            holder.remove();
        });
    }

    // ── Spec 31 卡 146：按分类导出——遍历 #pl-cards .pl-card；Spec 97 支持档位 + 勾选分类 ──
    window.pl_downloadByCategory = function(btn, opt) {
        withBusy(btn, function() {
            var o = pl_exportOpts(opt || pl_exportReadPrefs());
            var cardsContainer = document.getElementById('pl-cards');
            if (!cardsContainer) return Promise.reject(new Error('cards not found'));
            var all = Array.prototype.slice.call(cardsContainer.querySelectorAll('.pl-card'));
            // Spec 97：opt.cats（数组）只导这些分类；不传=全部
            if (opt && Array.isArray(opt.cats)) {
                all = all.filter(function(c) { return opt.cats.indexOf(c.dataset.cat) !== -1; });
            }
            if (all.length === 0) return Promise.reject(new Error('no categories'));
            var chain = Promise.resolve();
            var done = 0;
            all.forEach(function(card, idx) {
                var catName = card.dataset.cat || ('分类' + (idx + 1));
                var safeName = catName.replace(/[\/\\<>:"|?*]/g, '_');
                chain = chain.then(function() {
                    return renderOffscreenToBlob(card, o.width, o).then(function(blob) {
                        _plExportTriggerDownload(blob, pl_exportFileCat(o, safeName) + pl_exportExt(o));
                        done += 1;
                        if (typeof opt === 'object' && opt && typeof opt.onProgress === 'function') opt.onProgress(done, all.length);
                        return new Promise(function(r) { setTimeout(r, 500); });
                    });
                });
            });
            return chain.then(function() {
                showToast('已导出 ' + done + ' 个分类 ' + (o.fmt === 'jpg' ? 'JPG' : 'PNG'), 'success');
            });
        });
    };

    // ── Spec 31 D4：单卡下载按钮（与批量分类导出同一路径）──
    // Spec 97：一键直下，不弹窗；沿用上次尺寸档位（localStorage 记忆）
    window.pl_downloadCard = function(btn) {
        var card = btn.closest('.pl-card');
        if (!card) return;
        withBusy(btn, function() {
            var o = pl_exportOpts(pl_exportReadPrefs());
            var catName = card.dataset.cat || '分类';
            var safeName = catName.replace(/[\/\\<>:"|?*]/g, '_');
            return renderOffscreenToBlob(card, o.width, o).then(function(blob) {
                _plExportTriggerDownload(blob, pl_exportFileCat(o, safeName) + pl_exportExt(o));
                showToast('已下载 ' + catName + '（' + o.label + '）', 'success');
            });
        });
    };

    // ── 视图切换（Spec 31 D1/D5：卡片⇄长条，默认长条 + localStorage 记忆） ──
    var VIEW_KEY = 'pl_view_mode';

    function applyView(mode) {
        var menu = document.getElementById('pl-menu');
        var cards = document.getElementById('pl-cards');
        var stripBtn = document.getElementById('pl-view-strip-btn');
        var cardsBtn = document.getElementById('pl-view-cards-btn');
        if (!menu || !cards) return;
        var isCards = (mode === 'cards');
        menu.toggleAttribute('hidden', isCards);
        cards.toggleAttribute('hidden', !isCards);
        [[stripBtn, !isCards], [cardsBtn, isCards]].forEach(function(pair) {
            var b = pair[0];
            if (!b) return;
            b.classList.toggle('btn-primary', pair[1]);
            b.classList.toggle('btn-ghost', !pair[1]);
        });
        // Spec 97：取消旧约定「卡片视图隐藏整图导出」——卡片视图下也能导出（弹窗内选择）。
        var copyBtn = document.getElementById('pl-copy-btn');
        var dlBtn = document.getElementById('pl-dl-btn');
        [[copyBtn, true], [dlBtn, true]].forEach(function(pair) {
            var el = pair[0];
            if (!el) return;
            el.removeAttribute('hidden');
            el.style.display = '';
        });
    }

    window.pl_setView = function(mode) {
        applyView(mode);
        try { localStorage.setItem(VIEW_KEY, mode); } catch (e) { /* 隐私模式忽略 */ }
    };

    (function initView() {
        var mode = 'strip';  // D5：默认长条
        try {
            if (localStorage.getItem(VIEW_KEY) === 'cards') mode = 'cards';
        } catch (e) { /* 隐私模式忽略 */ }
        applyView(mode);
    })();

    // Spec 97 修订（2026-12-26 用户反馈）：复制图片 = 直接把长图写进剪贴板，
    // 不先走导出弹窗、不产生下载文件。成功只 toast；失败提示，不静默改成下载。
    // 注意：clipboard.write 必须在用户手势内发起（浏览器要求 Document is focused）；
    // 而渲染要等若干帧，单独 await 后手势会过期 → 用「先挂 write、后 resolve blob」的
    // 延迟 Promise 技巧：把 ClipboardItem 的 blob 设成 pending Promise，立刻调 write。
    window.pl_copyImage = function(btn, opt) {
        withBusy(btn, function() {
            var o = pl_exportOpts(opt || pl_exportReadPrefs());
            var cardsEl = document.getElementById('pl-cards');
            var isCards = cardsEl && !cardsEl.hidden;
            var getBlob = function() {
                return isCards
                    ? renderOffscreenToBlob(document.getElementById('pl-menu'), o.width, o)
                    : renderToBlob(o);
            };
            if (!navigator.clipboard || typeof ClipboardItem === 'undefined') {
                showToast('当前浏览器不支持复制图片，请使用「导出」下载', 'error');
                return Promise.resolve();   // 已提示，视为流程结束（不抛错）
            }
            // 立即渲染（渲染本身很快；await 几个帧仍可能让 Chrome 认为手势已过期，
            // 所以下面仍用「延迟 blob」把 write 提前到手势窗口内发起）。
            var renderPromise = getBlob();
            return renderPromise.then(function(blob) {
                // 用户手势窗口内立刻发起 write（ClipboardItem 的 blob 用 pending Promise 占位，
                // 渲染已完成 → 立即 resolve，等价于直接传 blob，且 write 调用时机更早）
                var pending = Promise.resolve(blob);
                return navigator.clipboard.write([new ClipboardItem({ 'image/png': pending })]);
            }).then(function() {
                showToast('长图已复制到剪贴板（' + o.label + ' · ' + Math.round(o.width * o.scale) + 'px 宽）', 'success');
            }).catch(function(err) {
                var msg = (err && err.message) ? err.message : '';
                if (/not focused|not allowed|denied/i.test(msg)) {
                    showToast('复制失败：请先点一下页面任意处（让窗口获得焦点）后重试', 'error');
                } else {
                    showToast('复制失败：' + (msg || '请重试或改用「导出」'), 'error');
                }
                throw err;
            });
        });
    };

    /* ══════════════════════════════════════════════════════════
       Spec 97 卡 414：导出弹窗交互 + 「导出 ?」问号说明卡
       - 工具栏 3 按钮 → pl_openExportDialog(mode) → openCenterModal(服务端片段)
       - 弹窗内选尺寸/格式/倍率/分类 → 确认调导出器（pl_downloadPng/pl_copyImage/pl_downloadByCategory）
       - 说明文字统一收进 <template id="pl-export-tips">（整组只放一个问号）
       ══════════════════════════════════════════════════════════ */
    var _plExportMode = 'dl';
    var _plExportScaleOverride = '';   // 空=按档位默认：迷你/小/大 1×，中/原尺寸 2×
    var _plExportBusy = false;

    // 弹窗内可用的分类（从 #pl-export-cats 勾选框读）
    function _plExportCheckedCats() {
        var box = document.getElementById('pl-export-cats');
        if (!box) return null;
        var out = [];
        box.querySelectorAll('input[name="exp-cat"]:checked').forEach(function(cb) { out.push(cb.value); });
        return out;
    }

    // 读弹窗当前选择：{sizeKey, fmt, scale(空=按档位), range(all|cat)}
    function _plExportDialogPick() {
        var dlg = document.getElementById('pl-export-dialog');
        if (!dlg) return null;
        var sizeOn = dlg.querySelector('.pl-exp-size.on');
        var fmtOn = dlg.querySelector('#pl-export-fmt button.on');
        var scaleOn = dlg.querySelector('#pl-export-scale button.on');
        var rangeOn = dlg.querySelector('#pl-export-range button.on');
        return {
            sizeKey: sizeOn ? sizeOn.getAttribute('data-size-key') : '640',
            sizeLabel: sizeOn ? sizeOn.getAttribute('data-size-label') : '中',
            fmt: fmtOn ? fmtOn.getAttribute('data-fmt') : 'png',
            scale: scaleOn ? scaleOn.getAttribute('data-scale') : '',
            range: rangeOn ? rangeOn.getAttribute('data-range') : (_plExportMode === 'cat' ? 'cat' : 'all')
        };
    }

    // 弹窗状态 → 更新右侧尺寸标签 + 底栏主按钮 + 预估体积
    window.pl_exportSyncConfirm = function() {
        var dlg = document.getElementById('pl-export-dialog');
        if (!dlg) return;
        var pick = _plExportDialogPick();
        // 复制模式：剪贴板固定 PNG（忽略格式选择）；尺寸/倍率照常生效
        var effFmt = (_plExportMode === 'copy') ? 'png' : pick.fmt;
        var o = pl_exportOpts({ sizeKey: pick.sizeKey, fmt: effFmt, scale: pick.scale });
        var cap = document.getElementById('pl-export-cap');
        if (cap) cap.textContent = o.label + ' · ' + o.width + ' 宽 · ' + Math.round(o.width * o.scale) + 'px@' + o.scale + '× · ' + (o.fmt === 'jpg' ? 'JPG' : 'PNG');
        var est = document.getElementById('pl-export-est');
        if (est) {
            var sz = null;
            for (var i = 0; i < PL_EXPORT_SIZES.length; i++) if (PL_EXPORT_SIZES[i].key === o.sizeKey) { sz = PL_EXPORT_SIZES[i]; break; }
            est.textContent = sz ? ('预估：' + sz.est + '（仅示意，实际以导出为准）') : '';
        }
        var hintEl = document.getElementById('pl-export-scale-hint');
        if (hintEl) hintEl.textContent = pick.scale ? ('手动 ' + pick.scale + '×（像素 ' + Math.round(o.width * o.scale) + 'px 宽）') : '按档位：迷你/小/大 1×，中/原尺寸 2×';
        // 导出内容（可见分类多选）只在「分个导出」时显示；整张时藏起
        var catsBlk = document.getElementById('pl-export-cats-blk');
        if (catsBlk) catsBlk.hidden = (pick.range !== 'cat');
        // 复制模式：剪贴板只接受 PNG → 隐藏格式/倍率区（倍率已由档位决定），尺寸仍可选
        var advBlk = document.getElementById('pl-export-adv-blk');
        if (advBlk) advBlk.hidden = (_plExportMode === 'copy');
        var rangeHint = document.getElementById('pl-export-range-hint');
        if (rangeHint) rangeHint.textContent = (pick.range === 'cat')
            ? '每个可见分类各导一张（可勾选只导哪些）'
            : '把所有可见分类合成一张长图（整本价目表）';
        var btn = document.getElementById('pl-export-confirm');
        if (btn && !_plExportBusy) {
            if (_plExportMode === 'copy') btn.textContent = '复制到剪贴板（' + o.label + '）';
            else if (pick.range === 'cat') {
                var cats = _plExportCheckedCats();
                btn.textContent = '分个导出 ' + (cats ? cats.length : 0) + ' 个分类（' + o.label + '）';
            } else btn.textContent = '下载整张（' + o.label + '）';
        }
    };

    window.pl_exportPickRange = function(range) {
        var box = document.getElementById('pl-export-range');
        if (!box) return;
        box.querySelectorAll('button').forEach(function(b) { b.classList.toggle('on', b.getAttribute('data-range') === range); });
        window.pl_exportSyncConfirm();
    };

    window.pl_exportPickSize = function(el) {
        var box = el.closest('#pl-export-sizes');
        if (!box) return;
        box.querySelectorAll('.pl-exp-size').forEach(function(b) { b.classList.toggle('on', b === el); });
        window.pl_exportSyncConfirm();
    };
    window.pl_exportPickFmt = function(fmt) {
        var box = document.getElementById('pl-export-fmt');
        if (!box) return;
        box.querySelectorAll('button').forEach(function(b) { b.classList.toggle('on', b.getAttribute('data-fmt') === fmt); });
        window.pl_exportSyncConfirm();
    };
    window.pl_exportPickScale = function(scale) {
        var box = document.getElementById('pl-export-scale');
        if (!box) return;
        box.querySelectorAll('button').forEach(function(b) { b.classList.toggle('on', b.getAttribute('data-scale') === scale); });
        window.pl_exportSyncConfirm();
    };

    // 打开导出弹窗：mode = dl | cat | copy；带记忆档位/格式；openCenterModal 拉服务端片段
    // 2026-12-26 用户澄清：复制图片也弹同一个弹窗（可先选尺寸/格式），只是最后一步是「复制」不是「下载」。
    window.pl_openExportDialog = function(mode) {
        mode = (mode === 'cat' || mode === 'copy') ? mode : 'dl';
        _plExportMode = mode;
        _plExportScaleOverride = '';
        var prefs = pl_exportReadPrefs();
        // 预设 id：优先 URL ?preset=，否则服务端缺省预设（_pricelist_active_preset_id 回落默认）
        var curPreset = new URLSearchParams(window.location.search).get('preset') || '';
        var url = '/tools/pricelist/export-dialog?mode=' + encodeURIComponent(mode)
            + (curPreset ? '&preset=' + encodeURIComponent(curPreset) : '')
            + '&size=' + encodeURIComponent(prefs.sizeKey)
            + '&fmt=' + encodeURIComponent(prefs.fmt);
        openCenterModal(url, mode === 'copy' ? '复制图片' : '导出价目表');
    };

    // 弹窗就绪后（htmx 注入 #center-modal-body）初始化标签/主按钮
    // 2026-12-26：服务端 data-mode 是唯一可靠的模式来源（避免 JS 旧变量 _plExportMode 与片段不一致，
    //   如从「导出」切到「复制」时先前状态残留）
    document.addEventListener('htmx:afterSwap', function(e) {
        var t = e.detail && e.detail.target;
        if (t && t.id === 'center-modal-body' && document.getElementById('pl-export-dialog')) {
            var dlg = document.getElementById('pl-export-dialog');
            var dm = dlg.getAttribute('data-mode');
            _plExportMode = (dm === 'cat' || dm === 'copy') ? dm : 'dl';
            window.pl_exportSyncConfirm();
        }
    });

    // 确认导出：按 mode 分发到卡 412 的导出器；成功写回记忆
    window.pl_exportConfirm = function() {
        var dlg = document.getElementById('pl-export-dialog');
        if (!dlg || _plExportBusy) return;
        var pick = _plExportDialogPick();
        var o = pl_exportOpts({ sizeKey: pick.sizeKey, fmt: pick.fmt, scale: pick.scale });
        var cats = _plExportCheckedCats();
        var range = _plExportDialogPick().range;
        if (_plExportMode !== 'copy' && range === 'cat' && cats && cats.length === 0) {
            showToast('请至少勾选一个分类', 'error');
            return;
        }
        _plExportBusy = true;
        var btn = document.getElementById('pl-export-confirm');
        var oldText = btn ? btn.textContent : '';
        if (btn) { btn.disabled = true; btn.textContent = (_plExportMode === 'copy') ? '复制中…' : '导出中…'; }
        var finish = function(ok) {
            _plExportBusy = false;
            if (btn) { btn.disabled = false; btn.textContent = oldText; }
            if (ok && typeof closeCenterModal === 'function') closeCenterModal();
        };
        pl_exportWritePrefs(o);
        var p;
        if (_plExportMode === 'copy') {
            p = window.pl_copyImage(null, o);       // 走剪贴板；失败自动降级下载
        } else if (range === 'cat') {
            p = window.pl_downloadByCategory(null, Object.assign({}, o, {
                cats: cats || undefined,
                onProgress: function(n, total) { if (btn) btn.textContent = '导出中… ' + n + ' / ' + total; }
            }));
        } else {
            p = window.pl_downloadPng(null, o);
        }
        if (p && typeof p.then === 'function') {
            p.then(function() { finish(true); }, function() { finish(false); });
        } else {
            setTimeout(function() { finish(true); }, 800);
        }
    };

    // ── 「导出 ?」说明卡：统一从 <template id="pl-export-tips"> 取文案（key: export/size/cat/fmt/copy） ──
    window.pl_exportShowTip = function(anchor, key) {
        var tpl = document.getElementById('pl-export-tips');
        var pop = document.getElementById('pl-export-tip-pop');
        if (!tpl || !pop) return;
        var frag = null;
        var nodes = tpl.content ? tpl.content.querySelectorAll('[data-tip-key]') : tpl.querySelectorAll('[data-tip-key]');
        for (var i = 0; i < nodes.length; i++) {
            if (nodes[i].getAttribute('data-tip-key') === key) { frag = nodes[i]; break; }
        }
        if (!frag) return;
        pop.innerHTML = frag.innerHTML || '导出说明';
        pop.hidden = false;
        var r = anchor.getBoundingClientRect();
        var w = Math.min(340, window.innerWidth - 24);
        var left = Math.max(12, Math.min(window.innerWidth - w - 12, r.left - 8));
        pop.style.left = left + 'px';
        pop.style.top = (r.bottom + 8) + 'px';
        var h = pop.offsetHeight || 120;
        if (r.bottom + 8 + h > window.innerHeight - 10) pop.style.top = (r.top - h - 8) + 'px';
        pop.style.maxWidth = w + 'px';
    };
    window.pl_exportHideTip = function() {
        var pop = document.getElementById('pl-export-tip-pop');
        if (pop) pop.hidden = true;
    };
    document.addEventListener('click', function(e) {
        var pop = document.getElementById('pl-export-tip-pop');
        if (pop && !pop.hidden && !(e.target.closest && e.target.closest('.pl-exp-tip'))) pop.hidden = true;
    });
    document.addEventListener('keydown', function(e) {
        if (e.key === 'Escape') window.pl_exportHideTip();
    });

}

/* 卡 244：tools__reply_templates.html.orig.js 内联脚本迁入（纯移动；IIFE→PageInit，DOM 就绪后初始化） */
function replyTemplatesPageInit() {

    // ── 新建（带当前分组预填）──
    window.rt_openNew = function() {
        var active = document.querySelector('.rt-group-link.active');
        var group = active ? (active.dataset.group || '') : '';
        if (group === '__all__') group = '';
        var url = '/tools/reply-templates/new' + (group ? '?group=' + encodeURIComponent(group) : '');
        openCenterModal(url, '新建回复模板');
    };

    // ── 复制（T22.12）：内容从隐藏节点 textContent 读取，全转义安全 ──
    window.rt_copy = function(btn) {
        var card = btn.closest('.rt-card');
        var src = card.querySelector('.rt-src');
        var text = src ? src.textContent : '';
        function fallback() {
            var ta = document.createElement('textarea');
            ta.value = text;
            ta.style.position = 'fixed';
            ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.select();
            var ok = false;
            try { ok = document.execCommand('copy'); } catch (e) {}
            document.body.removeChild(ta);
            if (ok) showToast('已复制', 'success');
            else showToast('复制失败，请手动选择内容复制', 'error');
        }
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text)
                .then(function() { showToast('已复制', 'success'); })
                .catch(fallback);
        } else {
            fallback();
        }
    };

    // ── 搜索过滤 + 高亮（防抖 150ms；先 textContent 再构造节点，禁 innerHTML 拼接）──
    var timer = null;
    function highlightNode(el, text, keyword) {
        if (!el) return;
        el.textContent = '';
        if (!keyword) { el.textContent = text; return; }
        var lower = text.toLowerCase(), k = keyword.toLowerCase(), idx = 0, pos;
        while ((pos = lower.indexOf(k, idx)) !== -1) {
            el.appendChild(document.createTextNode(text.slice(idx, pos)));
            var m = document.createElement('mark');
            m.textContent = text.slice(pos, pos + k.length);
            el.appendChild(m);
            idx = pos + k.length;
        }
        el.appendChild(document.createTextNode(text.slice(idx)));
    }

    window.rt_applyFilter = function() {
        var input = document.getElementById('rt-search');
        var kw = input ? input.value.trim().toLowerCase() : '';
        var cards = document.querySelectorAll('#rt-app .rt-card');
        var visible = 0;
        cards.forEach(function(card) {
            var title = card.dataset.title || '';
            var src = card.querySelector('.rt-src');
            var content = src ? src.textContent : '';
            var hit = !kw || title.toLowerCase().indexOf(kw) !== -1 || content.toLowerCase().indexOf(kw) !== -1;
            card.classList.toggle('hidden', !hit);
            if (hit) visible++;
            highlightNode(card.querySelector('.rt-title'), title, kw);
            highlightNode(card.querySelector('.rt-preview'), content, kw);
        });
        var countEl = document.getElementById('rt-count');
        if (countEl) countEl.textContent = kw ? (visible + ' 条命中') : '';
    };

    var searchInput = document.getElementById('rt-search');
    if (searchInput) {
        searchInput.addEventListener('input', function() {
            clearTimeout(timer);
            timer = setTimeout(window.rt_applyFilter, 150);
        });
    }

    // 写操作后 #rt-app 整区重渲染 → 重新套用当前搜索词
    document.addEventListener('htmx:afterSettle', function(e) {
        var t = e.detail && e.detail.target;
        if (t && (t.id === 'rt-app' || (t.closest && t.closest('#rt-app')))) {
            window.rt_applyFilter();
        }
    });

    window.rt_applyFilter();

}

