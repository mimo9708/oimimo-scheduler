/**
 * oimimo scheduler — gallery.js（Spec 54 卡 242 拆分产物，纯移动自 app.js）
 * 职责：画廊域——图片灯箱（打开/关闭/Escape）。
 * 依赖：无。加载顺序第六。
 */


/* ═══════════════════════════════════════════════════════════
   图片灯箱 + 上传（订单详情页）
   ═══════════════════════════════════════════════════════════ */

/* ── 图片灯箱 ── */
function openLightbox(src) {
    var lb = document.getElementById('image-lightbox');
    var img = document.getElementById('lightbox-img');
    if (!lb || !img) return;
    img.src = src;
    lb.style.display = 'flex';
}
function closeLightbox() {
    var lb = document.getElementById('image-lightbox');
    if (lb) lb.style.display = 'none';
}
document.addEventListener('keydown', function(e) {
    if (e.key === 'Escape') closeLightbox();
});

/* ═══════════════════════════════════════════════════════════
   Spec 54 卡 244：gallery.html 内联迁入（纯移动 + 4 处登记替换，见迁移脚本）
   ═══════════════════════════════════════════════════════════ */

// ══ 画廊无限滚动 + 服务端筛选 + Lightbox（P13c） ════════════

var BATCH = 24;
var offset = 0;
var totalCount = null;
var loading = false;
var allDone = false;
var loadedItems = [];  // 已加载的 .gallery-item DOM，按服务端顺序

// 卡 244：DOM 查找与筛选控件改由 galleryPageInit 赋值（原内联在 body 尾解析时查找）
var gridEl = null;
var sentinelEl = null;
var loadingEl = null;
var endEl = null;
var noResultsEl = null;
var totalEl = null;
var filterSelects = null;

function hasActiveFilter() {
    for (var key in filterSelects) {
        if (filterSelects[key].value) return true;
    }
    return false;
}

function buildUrl() {
    var params = 'offset=' + offset + '&limit=' + BATCH;
    for (var key in filterSelects) {
        var val = filterSelects[key].value;
        if (val) params += '&' + key + '=' + encodeURIComponent(val);
    }
    return '/api/gallery?' + params;
}

var IMG_FALLBACK = 'data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 width=%22300%22 height=%22200%22%3E%3Crect fill=%22%23e0e0e0%22 width=%22300%22 height=%22200%22/%3E%3Ctext x=%22150%22 y=%22100%22 text-anchor=%22middle%22 fill=%22%23999%22 font-size=%2214%22%3E图片加载失败%3C/text%3E%3C/svg%3E';

function makeItem(o) {
    var item = document.createElement('div');
    item.className = 'gallery-item';
    item.dataset.fullUrl = o.full;
    item.dataset.title = o.title || '';
    item.dataset.orderId = o.id;
    item.dataset.imageId = o.image_id;   // Spec 38：逐图卡片键

    var wrap = document.createElement('div');
    wrap.className = 'gallery-item-img-wrap';
    wrap.onclick = function() { galleryOpenLightbox(item); };
    var img = document.createElement('img');
    img.src = o.img;
    img.alt = o.title || '';
    img.loading = 'lazy';
    img.onload = function() { wrap.classList.add('loaded'); };
    img.onerror = function() { img.src = IMG_FALLBACK; wrap.classList.add('loaded'); };
    wrap.appendChild(img);

    var overlay = document.createElement('div');
    overlay.className = 'gallery-item-overlay';
    overlay.onclick = function() { window.location.href = '/orders/' + o.id; };
    var title = document.createElement('div');
    title.className = 'gallery-item-title';
    title.textContent = o.title || '';
    var meta = document.createElement('div');
    meta.className = 'gallery-item-meta';
    meta.textContent = (o.customer || '未分配') + ' · ' + (o.stage_label || o.stage || '')
        + (o.income ? ' · ¥' + Math.round(o.income) : '');
    overlay.appendChild(title);
    overlay.appendChild(meta);

    item.appendChild(wrap);
    item.appendChild(overlay);
    return item;
}

function updateEmptyState() {
    if (totalCount === 0) {
        document.getElementById('gallery-no-results-text').textContent =
            hasActiveFilter() ? '没有匹配的图片' : '暂无画廊图片';
        noResultsEl.style.display = '';
        gridEl.style.display = 'none';
    } else {
        noResultsEl.style.display = 'none';
        gridEl.style.display = '';
    }
}

function loadMore() {
    if (loading || allDone) return;
    loading = true;
    loadingEl.style.display = '';
    fetch(buildUrl())
        .then(function(r) { return r.json(); })
        .then(function(data) {
            totalCount = data.total;
            if (totalEl) totalEl.textContent = totalCount;
            data.items.forEach(function(o) {
                var el = makeItem(o);
                gridEl.appendChild(el);
                loadedItems.push(el);
            });
            offset += data.items.length;
            if (data.items.length === 0 || offset >= totalCount) {
                allDone = true;
                if (totalCount > 0) endEl.style.display = '';
            }
            updateEmptyState();
        })
        .finally(function() {
            loading = false;
            loadingEl.style.display = 'none';
            // 链式填充：内容不足一屏时哨兵持续处于触发区内，
            // IntersectionObserver 不再产生新回调，需主动补下一批
            checkSentinel();
        });
}

function checkSentinel() {
    if (loading || allDone) return;
    var rect = sentinelEl.getBoundingClientRect();
    if (rect.top < window.innerHeight + 300) loadMore();
}

function resetAndLoad() {
    offset = 0;
    totalCount = null;
    allDone = false;
    loadedItems = [];
    gridEl.innerHTML = '';
    endEl.style.display = 'none';
    loadMore();
}

// ══ Lightbox（已加载集合内导航，计数器分母为服务端 total） ══
var currentLightboxIndex = 0;

function galleryOpenLightbox(itemEl) {
    if (loadedItems.length === 0) return;
    currentLightboxIndex = loadedItems.indexOf(itemEl);
    if (currentLightboxIndex < 0) currentLightboxIndex = 0;
    showLightboxImage();
    document.getElementById('gallery-lightbox').style.display = 'flex';
    document.body.style.overflow = 'hidden';
}

function galleryCloseLightbox() {
    document.getElementById('gallery-lightbox').style.display = 'none';
    document.body.style.overflow = '';
}

function showLightboxImage() {
    var item = loadedItems[currentLightboxIndex];
    if (!item) return;
    var img = document.getElementById('lightbox-img');
    img.src = item.dataset.fullUrl;
    document.getElementById('lightbox-info').textContent = item.dataset.title;
    var counter = document.getElementById('lightbox-counter');
    if (counter) {
        counter.textContent = (currentLightboxIndex + 1) + ' / ' + (totalCount || loadedItems.length);
    }
}

function lightboxPrev() {
    if (loadedItems.length === 0) return;
    currentLightboxIndex = (currentLightboxIndex - 1 + loadedItems.length) % loadedItems.length;
    showLightboxImage();
}

function lightboxNext() {
    if (loadedItems.length === 0) return;
    currentLightboxIndex = (currentLightboxIndex + 1) % loadedItems.length;
    showLightboxImage();
    // 接近已加载集合末尾时预取下一批
    if (currentLightboxIndex >= loadedItems.length - 3) loadMore();
}

// 键盘控制（onceBind：重执行防重；lb 动态解析，跨导航有效）
onceBind(document, 'keydown', 'gallery-lightbox-keys', function(e) {
    var lb = document.getElementById('gallery-lightbox');
    if (!lb || lb.style.display === 'none') return;
    if (e.key === 'Escape') galleryCloseLightbox();
    else if (e.key === 'ArrowLeft') lightboxPrev();
    else if (e.key === 'ArrowRight') lightboxNext();
});

// 页面初始化统一入口（卡 244）：模板薄初始化 window.__pageInit 转调本函数，
// app.js runPageInit 三路径（DOMContentLoaded / htmx:afterSettle / htmx:historyRestore）触发。
function galleryPageInit() {
    // 状态复位：原内联脚本每页执行即重声明；模块常驻，回访须显式复位（登记 R3）
    offset = 0;
    totalCount = null;
    loading = false;
    allDone = false;
    loadedItems = [];
gridEl = document.getElementById('gallery-grid');
sentinelEl = document.getElementById('gallery-sentinel');
loadingEl = document.getElementById('gallery-loading');
endEl = document.getElementById('gallery-end');
noResultsEl = document.getElementById('gallery-no-results');
totalEl = document.getElementById('gallery-total');

filterSelects = {
    stage: document.getElementById('gallery-filter-stage'),
    source: document.getElementById('gallery-filter-source'),
    customer: document.getElementById('gallery-filter-customer'),
    type: document.getElementById('gallery-filter-type')
};

for (var key in filterSelects) {
    filterSelects[key].addEventListener('change', resetAndLoad);
}

// 底部哨兵：进入视口加载下一批（断开旧实例——boosted 导航重执行时旧哨兵已移出 DOM）
if (window.__galleryIO) window.__galleryIO.disconnect();
var io = new IntersectionObserver(function(entries) {
    entries.forEach(function(entry) {
        if (entry.isIntersecting) checkSentinel();
    });
}, { rootMargin: '300px' });
window.__galleryIO = io;
io.observe(sentinelEl);

// 首批加载
loadMore();

// 触摸滑动支持（移动端）
(function() {
    var lb = document.getElementById('gallery-lightbox');
    if (!lb) return;
    var touchStartX = 0;
    var touchEndX = 0;
    lb.addEventListener('touchstart', function(e) {
        touchStartX = e.changedTouches[0].screenX;
    }, { passive: true });
    lb.addEventListener('touchend', function(e) {
        touchEndX = e.changedTouches[0].screenX;
        var diff = touchStartX - touchEndX;
        if (Math.abs(diff) > 50) {
            if (diff > 0) lightboxNext();
            else lightboxPrev();
        }
    }, { passive: true });
})();
}
