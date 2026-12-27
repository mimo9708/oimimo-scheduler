/**
 * oimimo scheduler — settings.js（Spec 54 卡 242 拆分产物，纯移动自 app.js）
 * 职责：设置域——备份管理（列表/新建/恢复/删除/目录）、更新自检、前端错误日志查看。
 * 依赖：core.js（showToast/escHtml，运行时解析）。加载顺序第四。
 */

// 检测更新。force=true（设置页按钮）：忽略会话限制，结果写入 #update-check-result；
// force=false（启动自检）：每次启动仅一次 + 发现新版 Toast，同一版本不重复提醒。
function checkForUpdate(force) {
    var current = window.__APP_VERSION;
    var repo = window.__GITHUB_REPO;
    if (!current || !repo) return;

    var resultEl = document.getElementById('update-check-result');
    if (!force) {
        var checked = '';
        try { checked = sessionStorage.getItem('updateCheckedSession') || ''; } catch (e) {}
        if (checked) return;
    } else if (resultEl) {
        resultEl.textContent = '检查中…';
    }

    fetch('https://api.github.com/repos/' + repo + '/releases/latest', {
        headers: { 'Accept': 'application/vnd.github+json' }
    }).then(function(res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
    }).then(function(rel) {
        try { sessionStorage.setItem('updateCheckedSession', '1'); } catch (e) {}
        var latest = rel.tag_name || rel.name || '';
        var pageUrl = rel.html_url || ('https://github.com/' + repo + '/releases');
        var hasNew = latest && compareVersions(latest, current) > 0;

        if (resultEl) {
            if (hasNew) {
                resultEl.innerHTML = '发现新版本 <strong>' + latest.replace(/[<>&"]/g, '') + '</strong>，' +
                    '<a href="' + pageUrl + '" target="_blank" rel="noopener" style="color:var(--color-accent);text-decoration:underline;">前往下载</a>';
            } else {
                resultEl.textContent = '当前已是最新版本（v' + current + '）';
            }
        }

        if (!force && hasNew) {
            var notified = '';
            try { notified = localStorage.getItem('updateNotifiedVersion') || ''; } catch (e) {}
            if (notified !== latest) {
                try { localStorage.setItem('updateNotifiedVersion', latest); } catch (e) {}
                showToast('发现新版本 ' + latest + '，可在设置 → 系统 中查看', 'info');
            }
        }
    }).catch(function(err) {
        // 离线/限流/无 Release 等均静默降级；#42：手动检查失败时给出项目地址让用户自行查看
        if (force && resultEl) {
            var releasesUrl = 'https://github.com/' + repo + '/releases';
            resultEl.innerHTML = '检查失败（网络不可用或 GitHub 限流），可前往 ' +
                '<a href="' + releasesUrl + '" target="_blank" rel="noopener" style="color:var(--color-accent);text-decoration:underline;">' + releasesUrl + '</a> 自行查看';
        }
    });
}

// ── 渲染错误日志查看器（供 settings.html 调用）──
function renderErrorLogs() {
    var container = document.getElementById('error-log-viewer');
    var empty = document.getElementById('error-log-empty');
    if (!container || !empty) return;

    var logs = [];
    try { logs = JSON.parse(localStorage.getItem('app-error-logs') || '[]'); } catch(e) {}

    if (logs.length === 0) {
        container.innerHTML = '';
        empty.style.display = '';
        return;
    }

    empty.style.display = 'none';
    logs.reverse();
    var html = '<div style="overflow-x:auto;"><table style="font-size:0.82rem;width:100%;"><thead><tr>' +
        '<th style="width:140px;">时间</th><th style="width:110px;">类型</th><th>信息</th></tr></thead><tbody>';

    logs.forEach(function(log) {
        var badgeClass = log.type.indexOf('Promise') >= 0 ? 'due-soon' : 'overdue';
        var timeStr = (log.time || '').replace('T', ' ').substring(0, 19);
        html += '<tr>' +
            '<td style="white-space:nowrap;font-family:var(--font-mono);font-size:0.75rem;">' + escHtml(timeStr) + '</td>' +
            '<td><span class="status-badge ' + badgeClass + '">' + escHtml(log.type) + '</span></td>' +
            '<td style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="' + escHtml(log.message) + '">' + escHtml(log.message) + '</td>' +
            '</tr>';
    });

    html += '</tbody></table></div>';
    container.innerHTML = html;
}

function clearErrorLogs() {
    if (!confirm('确定清空所有前端错误日志？')) return;
    localStorage.removeItem('app-error-logs');
    renderErrorLogs();
    showToast('错误日志已清空', 'success');
}

// ── P22b 数据备份管理 ──
function loadBackupList() {
    var container = document.getElementById('backup-list');
    if (!container) return;
    fetch('/settings/backups')
        .then(function(r) { return r.json(); })
        .then(function(d) {
            if (!d.success) {
                container.innerHTML = '<div style="color:var(--color-danger);padding:var(--space-sm);">加载失败: ' + escHtml(d.error || '') + '</div>';
                return;
            }
            var backups = d.backups || [];
            // 卡 184（G5）：计数与列表由同一次响应推导，避免备份/删除后卡片头「共 N 份」保持旧值
            var countEl = document.getElementById('backup-count');
            if (countEl) countEl.textContent = '共 ' + backups.length + ' 份备份';
            if (!backups.length) {
                container.innerHTML = '<div style="color:var(--color-text-tertiary);padding:var(--space-sm);">暂无备份，请手动创建</div>';
                return;
            }
            var html = '<div style="font-size:0.72rem;color:var(--color-text-tertiary);padding:0 2px 4px;">备份时间</div>';
            for (var i = 0; i < backups.length; i++) {
                var b = backups[i];
                var unreadable = b.readable === false;
                var timeLine = escHtml(b.time || b.mtime);
                if (b.time_source === 'mtime') {
                    timeLine += ' <span style="font-size:0.72rem;font-weight:normal;color:var(--color-text-tertiary);">（按文件时间）</span>';
                }
                html += '<div style="display:flex;align-items:center;gap:var(--space-sm);padding:8px 12px;background:var(--color-bg);border-radius:var(--radius-sm);margin-bottom:4px;">';
                html += '<div style="flex:1;min-width:0;">';
                html += '<div style="font-weight:500;">' + timeLine + '</div>';
                if (unreadable) {
                    html += '<div style="font-size:0.75rem;color:var(--color-warning);">' + b.size + ' KB · 无法读取该备份</div>';
                } else {
                    html += '<div style="font-size:0.75rem;color:var(--color-text-tertiary);">' + b.size + ' KB · ' + b.orders + ' 订单 · ' + b.customers + ' 客户</div>';
                }
                html += '</div>';
                if (unreadable) {
                    html += '<button class="btn btn-ghost btn-sm" style="font-size:0.78rem;opacity:0.5;cursor:not-allowed;" disabled title="该备份文件已损坏，无法恢复">恢复</button>';
                } else {
                    html += '<button class="btn btn-ghost btn-sm" style="font-size:0.78rem;" onclick="restoreBackup(\'' + escHtml(b.name) + '\')">恢复</button>';
                }
                html += '<button class="btn btn-ghost btn-sm" style="color:var(--color-danger);font-size:0.78rem;" onclick="deleteBackup(\'' + escHtml(b.name) + '\')">删除</button>';
                html += '</div>';
            }
            container.innerHTML = html;
        })
        .catch(function(e) {
            container.innerHTML = '<div style="color:var(--color-danger);padding:var(--space-sm);">网络错误</div>';
        });
}

function createBackup() {
    fetch('/settings/backup', { method: 'POST' })
        .then(function(r) { return r.json(); })
        .then(function(d) {
            if (d.success) {
                showToast('备份成功', 'success');
                loadBackupList();
            } else {
                showToast('备份失败: ' + (d.error || '未知错误'), 'error');
            }
        })
        .catch(function() { showToast('网络错误', 'error'); });
}

function saveBackupDir() {
    var input = document.getElementById('backup-dir-input');
    if (!input) return;
    var path = input.value.trim();
    var formData = new FormData();
    formData.append('path', path);
    fetch('/settings/backup-dir', { method: 'POST', body: formData })
        .then(function(r) { return r.json(); })
        .then(function(d) {
            if (d.success) {
                showToast(d.message || '备份目录已保存', 'success');
                loadBackupList();
            } else {
                showToast(d.message || '保存失败', 'error');
            }
        })
        .catch(function() { showToast('网络错误', 'error'); });
}

function restoreBackup(filename) {
    if (!confirm('确定恢复此备份？当前全部数据将被替换为该备份的内容！（恢复前会自动备份当前状态）')) return;
    fetch('/settings/restore/' + encodeURIComponent(filename), { method: 'POST' })
        .then(function(r) { return r.json(); })
        .then(function(d) {
            if (d.success) {
                showToast('恢复成功，页面刷新中…', 'success');
                setTimeout(function() { location.reload(); }, 800);
            } else {
                showToast('恢复失败: ' + (d.error || '未知错误'), 'error');
            }
        })
        .catch(function() { showToast('网络错误', 'error'); });
}

function deleteBackup(filename) {
    if (!confirm('确定删除此备份？删除后不可恢复。')) return;
    fetch('/settings/backup/delete/' + encodeURIComponent(filename), { method: 'POST' })
        .then(function(r) { return r.json(); })
        .then(function(d) {
            if (d.success) {
                showToast('备份已删除', 'success');
                loadBackupList();
            } else {
                showToast('删除失败: ' + (d.error || '未知错误'), 'error');
            }
        })
        .catch(function() { showToast('网络错误', 'error'); });
}

// ── 重启相关 ──
function openAppFolder() {
    fetch('/export/open-folder')
        .then(function(r) { return r.json(); })
        .then(function(d) {
            if (d.success) showToast('已打开程序目录', 'success');
            else showToast('打开失败，请手动浏览程序目录', 'error');
        })
        .catch(function() { showToast('打开失败，请手动浏览程序目录', 'error'); });
}

// ═══════════════════════════════════════════════════════════════
// Spec 54（卡 243）：templates/settings.html 内联脚本迁移段
// 数据经 window.__pageConfig 传递（模板薄初始化注入）；页面逻辑在本段
// settingsPageInit() 内执行，由模板经 window.__pageInit 转调
// （app.js runPageInit 统一入口：DOMContentLoaded / htmx:afterSettle /
//  htmx:historyRestore 三路径，消费式调用）。原内联顶层数据初始化与 IIFE
//  移入 init，执行时机由「脚本解析时」变为「页面初始化时」（DOM 就绪前提更强）。
// ═══════════════════════════════════════════════════════════════════

// ---- 全局数据声明（init 内自 __pageConfig 赋值，名称与原内联一致）----
var PRESET_DATA = {};             // 预设主题数据（id→colors，init 内自 __pageConfig 赋值）
var _commissionActiveCounts = {}; // 稿件类别使用计数（卡 168，init 内赋值）
var _sourceActiveCounts = {};     // 来源使用计数（init 内赋值）
var _stageFlows = [];             // 阶段流程管理（Spec12，init 内赋值）
var STAGE_LABEL_MAP = {};         // 流程编辑器 code→中文（Spec33 卡171，init 内赋值）
var FLOW_ORDER_COUNTS = {};       // 卡 268 F3：flow_id → 在办订单数（流程卡头胶囊）
var DEFAULT_FLOW_ID = '';         // 卡 269：当前默认流程 id（空 = 出厂默认）
var activeMode = '';              // 日历模式切换当前 mode id（init 内赋值）

// R3 意见反馈弹窗开合与复制
 function openFeedbackModal() {
    document.getElementById('feedback-modal').style.display = 'flex';
}

function closeFeedbackModal() {
    document.getElementById('feedback-modal').style.display = 'none';
}

function copyFeedbackContact(text) {
    navigator.clipboard.writeText(text).then(function() {
        showToast('已复制：' + text, 'success');
    }, function() {
        showToast('复制失败，请手动复制：' + text, 'error');
    });
}

// Spec20 卡 86：日历订阅 URL 复制与令牌旋转
function copyFeedUrl() {
    var input = document.getElementById('feed-url-input');
    if (!input) return;
    navigator.clipboard.writeText(input.value).then(function() {
        showToast('订阅地址已复制', 'success');
    }, function() {
        input.select();
        showToast('复制失败，请手动复制', 'error');
    });
}

function rotateFeedToken() {
    if (!confirm('重新生成令牌后，旧的订阅地址会立即失效，需要在日历 App 中重新添加。确定继续吗？')) return;
    fetch('/settings/feed-token/rotate', {method: 'POST'}).then(function(r) { return r.json(); }).then(function(res) {
        if (res.success) {
            var input = document.getElementById('feed-url-input');
            if (input) input.value = res.url;
            if (typeof markDataDirty === 'function') markDataDirty();
            showToast('令牌已更新，请重新复制订阅地址', 'success');
        } else {
            showToast(res.error || '令牌更新失败', 'error');
        }
    }).catch(function() {
        showToast('令牌更新失败，请重试', 'error');
    });
}

// 对比色计算
function _contrastColor(hex) {
    hex = hex.replace('#', '');
    if (hex.length !== 6) return '#fff';
    var r = parseInt(hex.substr(0,2), 16);
    var g = parseInt(hex.substr(2,2), 16);
    var b = parseInt(hex.substr(4,2), 16);
    var lum = (0.299*r + 0.587*g + 0.114*b) / 255;
    return lum > 0.55 ? '#000' : '#fff';
}

// Spec 32 卡 149：WCAG 相对亮度（gamma 2.2 近似），与后端 app._relative_luminance 同口径；解析失败返回 null
function _relLuminance(hex) {
    hex = (hex || '').replace('#', '');
    if (hex.length === 3) hex = hex.split('').map(function(c) { return c + c; }).join('');
    if (hex.length !== 6) return null;
    var r = parseInt(hex.substr(0,2), 16) / 255,
        g = parseInt(hex.substr(2,2), 16) / 255,
        b = parseInt(hex.substr(4,2), 16) / 255;
    return 0.2126 * Math.pow(r, 2.2) + 0.7152 * Math.pow(g, 2.2) + 0.0722 * Math.pow(b, 2.2);
}

// Spec 32 卡 154：浅色主题下亮琥珀黄不可见（ratio≈1.8）→ 压暗为深琥珀（ratio≈5.2），
// 与后端 theme_css 注入同口径；深浅判定用当前生效的 --color-bg（computed 兼容 hex/rgb）
function _relLuminanceAny(colorStr) {
    if (!colorStr) return null;
    var s = colorStr.trim();
    var r, g, b;
    if (s.indexOf('rgb') === 0) {
        var m = s.match(/rgba?\(([^)]+)\)/);
        if (!m) return null;
        var parts = m[1].split(',');
        r = parseInt(parts[0], 10); g = parseInt(parts[1], 10); b = parseInt(parts[2], 10);
    } else {
        s = s.replace('#', '');
        if (s.length !== 6) return null;
        r = parseInt(s.substr(0,2), 16); g = parseInt(s.substr(2,2), 16); b = parseInt(s.substr(4,2), 16);
    }
    r /= 255; g /= 255; b /= 255;
    return 0.2126 * Math.pow(r, 2.2) + 0.7152 * Math.pow(g, 2.2) + 0.0722 * Math.pow(b, 2.2);
}

function _warningEffective(hex) {
    var bg = getComputedStyle(document.documentElement).getPropertyValue('--color-bg');
    var lum = _relLuminanceAny(bg);
    return (lum !== null && lum < 0.35) ? hex : 'color-mix(in srgb, ' + hex + ' 55%, #000)';
}

// Spec 32 卡 149：color-scheme 深浅判定，与后端 _is_dark_theme 同口径（theme_bg 亮度 <0.35 判深）
function _syncColorScheme(bgHex) {
    var lum = _relLuminance(bgHex);
    if (lum === null) return;
    document.documentElement.style.setProperty('color-scheme', lum < 0.35 ? 'dark' : 'light');
}

// Spec 32 卡 149：accent 派生变量，与后端 db._contrast_text_color 黑白二值口径对齐
// （白字对比度 >= 黑字对比度 → #fff，否则 #1a1a1a），hover 向对比极混合 15%
function _syncAccentDerived(accentHex) {
    var lum = _relLuminance(accentHex);
    if (lum === null) return;
    var contrastWhite = 1.05 / (lum + 0.05);
    var contrastBlack = (lum + 0.05) / 0.05;
    var accentText = contrastWhite >= contrastBlack ? '#fff' : '#1a1a1a';
    var root = document.documentElement;
    root.style.setProperty('--color-accent-text', accentText);
    root.style.setProperty('--color-accent-hover',
        'color-mix(in srgb, ' + accentHex + ' 85%, ' + accentText + ' 15%)');
}

// Spec 32 卡 149：单色微调（accent/bg）同步派生变量，保持预览态与保存后一致
function _syncDerivedForKey(name, hex) {
    if (name === 'theme_accent') {
        document.documentElement.style.setProperty('--color-accent', hex);
        _syncAccentDerived(hex);
    } else if (name === 'theme_bg') {
        document.documentElement.style.setProperty('--color-bg', hex);
        _syncColorScheme(hex);
    } else if (name === 'theme_warning') {
        // Spec 32 卡 154：单色微调同步 warning 主题派生，与后端注入一致
        document.documentElement.style.setProperty('--color-warning', _warningEffective(hex));
    }
}

// CSS 变量名映射
var PRESET_CSS_MAP = {
    'theme_bg': '--color-bg', 'theme_surface': '--color-surface',
    'theme_sidebar': '--color-sidebar', 'theme_text': '--color-text',
    'theme_text_secondary': '--color-text-secondary', 'theme_border': '--color-border',
    'theme_accent': '--color-accent', 'theme_link': '--color-link',
    'theme_success': '--color-success', 'theme_warning': '--color-warning',
    'theme_danger': '--color-danger',
    'stage_pending': '--stage-pending', 'stage_sketch': '--stage-sketch',
    'stage_lineart': '--stage-lineart', 'stage_detail': '--stage-detail',
    'stage_finish': '--stage-finish', 'stage_completed': '--stage-completed',
    'stage_cancelled': '--stage-cancelled',
};

// Spec33 卡 163：code=slug 塌缩后，cal_stage_<slug> 直接可用，删 SLUG_TO_LABEL
// 应用预设主题（写入下方隐藏 input + 色块预览 + 实时预览 CSS 变量）
function applyPreset(presetId) {
    var preset = PRESET_DATA[presetId];
    if (!preset) return;
    // P16j：选内置预设时清空已选用的自定义主题，保存后内置配色生效
    var acInput = document.getElementById('active-custom-theme-input');
    if (acInput) acInput.value = '';
    var form = document.getElementById('settings-form');
    var root = document.documentElement;

    Object.keys(preset).forEach(function(key) {
        // 1. 写入隐藏 input + 色块 trigger（Spec33：stage_* 键直接映射 cal_stage_<slug>）
        var inputName = key;
        if (key.indexOf('stage_') === 0) {
            inputName = 'cal_stage_' + key.slice(6);
        }
        var input = form.querySelector('input[name="' + inputName + '"]');
        if (input) {
            input.value = preset[key];
            var row = input.closest('.color-simple-row') || input.closest('.color-row');
            if (row) {
                var trigger = row.querySelector('.cp-trigger');
                if (trigger) {
                    trigger.style.background = preset[key];
                    trigger.dataset.hex = preset[key];
                    if (trigger._picker && trigger._picker.setHex) trigger._picker.setHex(preset[key]);
                }
            }
        }
        // 2. 实时预览：更新 CSS 变量
        var cssVar = PRESET_CSS_MAP[key];
        if (cssVar) {
            root.style.setProperty(cssVar, preset[key]);
            if (key.startsWith('stage_')) {
                root.style.setProperty(cssVar + '-bg', 'color-mix(in srgb, ' + preset[key] + ' 12%, transparent)');
            } else if (key === 'theme_success') {
                root.style.setProperty('--color-success-bg', 'color-mix(in srgb, ' + preset[key] + ' 12%, transparent)');
            } else if (key === 'theme_warning') {
                root.style.setProperty('--color-warning-bg', 'color-mix(in srgb, ' + preset[key] + ' 12%, transparent)');
            } else if (key === 'theme_danger') {
                root.style.setProperty('--color-danger-bg', 'color-mix(in srgb, ' + preset[key] + ' 12%, transparent)');
            }
            if (key === 'theme_accent') root.style.setProperty('--color-on-accent', _contrastColor(preset[key]));
            else if (key === 'theme_danger') root.style.setProperty('--color-on-danger', _contrastColor(preset[key]));
            else if (key === 'theme_success') root.style.setProperty('--color-on-success', _contrastColor(preset[key]));
            else if (key === 'theme_warning') root.style.setProperty('--color-on-warning', _contrastColor(preset[key]));
            else if (key === 'theme_text') root.style.setProperty('--color-on-text', _contrastColor(preset[key]));
        }
    });

    // 2.5 Spec 32 卡 149：预览态补齐派生变量（对齐卡 148 后端注入：accent-text/hover + color-scheme）
    if (preset['theme_accent']) _syncAccentDerived(preset['theme_accent']);
    if (preset['theme_bg']) _syncColorScheme(preset['theme_bg']);
    // Spec 32 卡 154：浅色主题下 warning 压暗（循环内已写原值，此处统一按 preset bg 覆盖，同后端口径）
    if (preset['theme_warning']) root.style.setProperty('--color-warning', _warningEffective(preset['theme_warning']));

    // 3. 更新预设卡片高亮
    document.querySelectorAll('.preset-card').forEach(function(card) {
        var isActive = card.dataset.presetId === presetId;
        card.style.borderColor = isActive ? 'var(--color-accent)' : 'var(--color-border)';
        card.style.background = isActive ? 'color-mix(in srgb, var(--color-accent) 6%, transparent)' : '';
        var oldBadge = card.querySelector('.preset-badge');
        if (oldBadge) oldBadge.remove();
        if (isActive) {
            var badge = document.createElement('div');
            badge.className = 'preset-badge';
            badge.style.cssText = 'font-size:0.7rem;color:var(--color-accent);margin-top:4px;font-weight:600;';
            badge.textContent = '\u2713 \u5f53\u524d';
            card.appendChild(badge);
        }
    });

    // 4. 更新日历色条
    if (typeof updateStripColors === 'function') updateStripColors(activeMode);
    showToast('\u5df2\u5e94\u7528\u9884\u8bbe\u4e3b\u9898\u9884\u89c8\uff0c\u70b9\u51fb\u300c\u4fdd\u5b58\u5168\u90e8\u300d\u751f\u6548', 'success');
}

// 重置颜色
function resetPickerColor(btn, defaultHex) {
    var row = btn.closest('.color-row') || btn.closest('.color-simple-row');
    var trigger = row ? row.querySelector('.cp-trigger') : null;
    var textInput = row ? row.querySelector('input[type="text"]') : null;
    var hiddenInput = row ? row.querySelector('input[type="hidden"]') : null;
    var hexVal = row ? row.querySelector('.hex-val') : null;
    if (trigger) { trigger.style.background = defaultHex; trigger.dataset.hex = defaultHex; }
    if (textInput) textInput.value = defaultHex;
    if (hiddenInput) hiddenInput.value = defaultHex;  // #44：重置也要写回表单字段
    if (hexVal) hexVal.textContent = defaultHex;
    if (hiddenInput) _syncDerivedForKey(hiddenInput.name, defaultHex);  // Spec 32 卡 149
    updateStripColors(activeMode);
}

// P16j：自定义 CSS 主题（导入 / 选用 / 删除，均以独立 POST 提交，避免嵌入 #settings-form）
function _postThemeForm(action, fields) {
    var f = document.createElement('form');
    f.method = 'POST';
    f.action = action;
    // Spec 99 补：配色预设动作携带当前编辑的着色模式，后端重定向回同一模式（避免保存后跳回按来源）
    var all = {};
    Object.keys(fields).forEach(function(k) { all[k] = fields[k]; });
    if (action.indexOf('/settings/palette/') === 0 && typeof activeMode === 'string' && activeMode) {
        all.cal_mode = activeMode;
    }
    Object.keys(all).forEach(function(k) {
        var inp = document.createElement('input');
        inp.type = 'hidden';
        inp.name = k;
        inp.value = all[k];
        f.appendChild(inp);
    });
    document.body.appendChild(f);
    f.submit();
}

function saveCustomTheme() {
    var name = document.getElementById('custom-theme-name').value.trim();
    var css = document.getElementById('custom-theme-css').value;
    if (!name) { showToast('\u8bf7\u586b\u5199\u4e3b\u9898\u540d\u79f0', 'error'); return; }
    if (!css.trim()) { showToast('\u8bf7\u7c98\u8d34 CSS \u5185\u5bb9', 'error'); return; }
    _postThemeForm('/settings/theme/import', {theme_name: name, theme_css: css});
}

function applyCustomTheme(id) {
    _postThemeForm('/settings/theme/apply', {theme_id: id});
}

function deleteCustomTheme(id) {
    if (!confirm('\u786e\u5b9a\u5220\u9664\u8be5\u81ea\u5b9a\u4e49\u4e3b\u9898\uff1f')) return;
    _postThemeForm('/settings/theme/delete', {theme_id: id});
}

// #45 R5：配色预设（保存 / 选用 / 删除，复用 _postThemeForm 独立提交，避免嵌套表单）
function savePalettePreset() {
    var name = document.getElementById('palette-preset-name').value.trim();
    if (!name) { showToast('\u8bf7\u586b\u5199\u9884\u8bbe\u540d\u79f0', 'error'); return; }
    _postThemeForm('/settings/palette/save', {palette_name: name});
}

function applyPalettePreset(id) {
    _postThemeForm('/settings/palette/apply', {palette_id: id});
}

// #47：把当前已保存的配色覆盖写回该预设（原地更新，名称不变）
function updatePalettePreset(id) {
    if (!confirm('\u786e\u5b9a\u7528\u5f53\u524d\u914d\u8272\u8986\u76d6\u66f4\u65b0\u8be5\u9884\u8bbe\uff1f\u4ee5\u5df2\u300c\u4fdd\u5b58\u5168\u90e8\u300d\u7684\u503c\u4e3a\u51c6\u3002')) return;
    _postThemeForm('/settings/palette/update', {palette_id: id});
}

function deletePalettePreset(id) {
    if (!confirm('\u786e\u5b9a\u5220\u9664\u8be5\u914d\u8272\u9884\u8bbe\uff1f\u5f53\u524d\u751f\u6548\u989c\u8272\u4e0d\u53d7\u5f71\u54cd\u3002')) return;
    _postThemeForm('/settings/palette/delete', {palette_id: id});
}

// Tab 切换（Spec 62 卡 264 T62.12：标签写入 URL hash，整页/历史恢复可还原）
function switchTab(name) {
    document.querySelectorAll('.settings-tab').forEach(function(t) {
        var active = t.id === 'tab-' + name;
        t.style.color = active ? 'var(--color-text)' : 'var(--color-text-secondary)';
        t.style.fontWeight = active ? '600' : '500';
        t.style.borderBottomColor = active ? 'var(--color-text)' : 'transparent';
    });
    // Spec 64 卡 280：系统面板并入为第 4 个 tab（panel-system）；Spec 92 加 ai
    ['theme','source','appearance','display','system','ai'].forEach(function(n) {
        var el = document.getElementById('panel-' + n);
        if (el) el.style.display = n === name ? '' : 'none';
    });
    var hidden = document.getElementById('active-panel-input');
    if (hidden) hidden.value = name;
    // replaceState 避免 hashchange 触发额外动作；保存后整页 redirect 亦用 panel= 约定
    try { history.replaceState(null, '', location.pathname + location.search + '#panel=' + name); } catch (e) {}
}

// 从 URL hash 恢复标签（整页加载 / 保存后 redirect / 历史前进后退）
function restoreTabFromHash() {
    var m = /(?:^#|&)panel=([a-z]+)/.exec(location.hash || '');
    var name = m ? m[1] : 'theme';
    if (['theme', 'source', 'appearance', 'display', 'system', 'ai'].indexOf(name) < 0) name = 'theme';
    switchTab(name);
}

// 统一保存（Spec 62 卡 264 T62.11）：流程序列化进隐藏字段，单次提交原子保存。
function saveAllSettings() {
    // Spec 65 卡 283：全页单「保存设置」按钮，按当前 tab 分发——系统 tab 提交系统表单，其余提交主表单。
    // 系统分支须先于流程快照采集判定：系统表单无需流程快照，避免误触发流程校验。
    var panelInp = document.getElementById('active-panel-input');
    if (panelInp && panelInp.value === 'system') {
        var sysForm = document.getElementById('settings-system-form');
        if (sysForm) {
            window.__settingsDirty = false;  // 保存即清脏标记，避免 beforeunload 误报
            renderDirtyUI(false);
            if (sysForm.requestSubmit) { sysForm.requestSubmit(); } else { sysForm.submit(); }
            return;
        }
    }
    var form = document.getElementById('settings-form');
    if (!form) return;
    var flows = _collectStageFlows();
    if (!flows) return;  // 前端校验未过：_collectStageFlows 已 showToast
    // 隐藏字段 name=stage_flows_json：单次提交把流程快照交给服务端原子校验并落库
    var hidden = form.querySelector('[name="stage_flows_json"]');
    if (hidden) hidden.value = JSON.stringify(flows);
    _syncDisplayHiddenInput();
    // Spec 99 补：保存设置时把当前编辑的着色模式带进表单，redirect 后回到同一模式（不跳回按来源）
    (function () {
        if (typeof activeMode !== 'string' || !activeMode) return;
        var cm = form.querySelector('input[name="cal_mode"]');
        if (!cm) {
            cm = document.createElement('input');
            cm.type = 'hidden'; cm.name = 'cal_mode';
            form.appendChild(cm);
        }
        cm.value = activeMode;
    })();
    if (panelInp && !panelInp.value) panelInp.value = 'theme';
    window.__settingsDirty = false;  // 保存即清脏标记，避免 beforeunload 误报
    renderDirtyUI(false);
    if (form.requestSubmit) {
        form.requestSubmit();
    } else {
        form.submit();
    }
}

function _commissionTags() { return document.querySelectorAll('#commission-type-tags .commission-tag'); }

function addCommissionTag() {
    var input = document.getElementById('new-commission-name');
    var name = input.value.trim(); if (!name) return;
    var container = document.getElementById('commission-type-tags');
    var existing = _commissionTags();
    for (var i = 0; i < existing.length; i++) {
        if ((existing[i].dataset.label || existing[i].dataset.name) === name) { showToast('已存在', 'error'); return; }
    }
    var tag = document.createElement('span');
    tag.className = 'settings-tag commission-tag';
    // 新值还没有 code，先把中文名当 token 提交，保存时后端 reconcile 补建行
    tag.dataset.name = name;
    tag.dataset.label = name;
    tag.innerHTML = escHtml(name) + '<button type="button" class="settings-tag-remove" onclick="removeCommissionTag(this)" title="删除">×</button>';
    container.appendChild(tag); input.value = ''; updateCommissionHidden();
}

function removeCommissionTag(btn) {
    var tag = btn.parentElement;
    var code = tag.dataset.name;
    var label = tag.dataset.label || code;
    if (!code) return;
    var cnt = _commissionActiveCounts[code] || 0;
    if (cnt > 0) {
        showToast('「' + label + '」仍被 ' + cnt + ' 个订单使用，无法删除。请先将相关订单改为其他类别。', 'error');
        return;
    }
    tag.remove(); updateCommissionHidden();
}

function updateCommissionHidden() {
    var names = []; _commissionTags().forEach(function(t) { if (t.dataset.name) names.push(t.dataset.name); });
    document.getElementById('commission-type-hidden').value = names.join(',');
    renderMergeCheckboxes();
}

// 类别合并（卡 168：勾选框传 code，目标名是中文，由后端解析/建行）
function renderMergeCheckboxes() {
    var box = document.getElementById('merge-checkboxes');
    if (!box) return;
    box.innerHTML = '';
    _commissionTags().forEach(function(t) {
        var code = t.dataset.name, label = t.dataset.label || code;
        if (!code) return;
        var lbl = document.createElement('label');
        lbl.style.cssText = 'display:inline-flex;align-items:center;gap:4px;font-size:0.82rem;padding:4px 8px;border:1px solid var(--color-border);border-radius:var(--radius-sm);cursor:pointer;';
        lbl.innerHTML = '<input type="checkbox" class="merge-ct-cb" value="' + escHtml(code) + '"> ' + escHtml(label);
        box.appendChild(lbl);
    });
}

function doMergeCommission() {
    var cbs = document.querySelectorAll('.merge-ct-cb:checked');
    var oldNames = []; cbs.forEach(function(cb) { oldNames.push(cb.value); });
    var newName = (document.getElementById('merge-target-name').value || '').trim();
    if (oldNames.length < 2) { showToast('请至少勾选 2 个类别', 'warning'); return; }
    if (!newName) { showToast('请输入合并后的目标名称', 'warning'); return; }
    if (!confirm('确定将所选 ' + oldNames.length + ' 个类别合并为「' + newName + '」？\n此操作将更新所有相关订单，不可撤销。')) return;
    fetch('/settings/commission-merge', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({old_names: oldNames, new_name: newName})
    }).then(function(r) { return r.json(); }).then(function(d) {
        if (d.success) {
            showToast(d.message, 'success');
            setTimeout(function() { location.reload(); }, 800);
        } else {
            showToast('合并失败: ' + (d.error || '未知错误'), 'error');
        }
    }).catch(function() { showToast('网络错误', 'error'); });
}

// 初始化合并复选框（卡 156：并入末尾 window.__pageInit，由 app.js runPageInit 统一触发）
function initCommissionMerge() { renderMergeCheckboxes(); }

// 来源管理
// Spec 57：勾选「平台」时同时显隐费率输入框与计费规则下拉（两者同属平台单才有意义）
function toggleFeeInput(cb) {
    var item = cb.closest('.source-item');
    var show = cb.checked ? '' : 'none';
    var fee = item.querySelector('.fee-input');
    if (fee) fee.style.display = show;
    var rule = item.querySelector('.fee-rule-input');
    if (rule) rule.style.display = show;
    // 卡 269：费率输入与「%」单位同属一个分组，按组显隐，避免只剩单位符号
    var group = item.querySelector('.source-fee-group');
    if (group) group.style.display = show;
}

function _sourceItems() { return document.querySelectorAll('#panel-source .source-item'); }

function removeSourceTag(btn) {
    var item = btn.closest('.source-item');
    var code = item.dataset.name;
    var label = item.dataset.label || code;
    if (!code) return;
    var cnt = _sourceActiveCounts[code] || 0;
    if (cnt > 0 && !confirm('该来源被 ' + cnt + ' 个订单使用，删除后这些订单的来源将变为空。确认删除？')) return;
    if (cnt > 0) {
        // D9：确认删除的被引用来源登记 code，保存时后端置空 orders.source
        var ch = document.getElementById('confirmed-source-deletes');
        var arr = ch.value ? ch.value.split(',') : [];
        if (arr.indexOf(code) === -1) { arr.push(code); ch.value = arr.join(','); }
    }
    item.remove();
    updateSourceHidden();
    showToast(cnt > 0 ? '已标记删除「' + label + '」，保存设置后相关订单来源将置空'
                     : '已移除「' + label + '」，保存设置后生效', 'success');
}

function updateSourceHidden() {
    var list = [];
    _sourceItems().forEach(function(it) { if (it.dataset.name) list.push(it.dataset.name); });
    document.getElementById('source-list-hidden').value = list.join(',');
    renderSourceMergeCheckboxes();
    return list;
}

function renderSourceMergeCheckboxes() {
    var box = document.getElementById('source-merge-checkboxes');
    if (!box) return;
    box.innerHTML = '';
    _sourceItems().forEach(function(it) {
        var code = it.dataset.name, label = it.dataset.label || code;
        if (!code) return;
        var lbl = document.createElement('label');
        lbl.style.cssText = 'display:inline-flex;align-items:center;gap:4px;font-size:0.82rem;padding:4px 8px;border:1px solid var(--color-border);border-radius:var(--radius-sm);cursor:pointer;';
        var cb = document.createElement('input');
        cb.type = 'checkbox'; cb.className = 'merge-src-cb'; cb.value = code;
        cb.addEventListener('change', updateSourceMergeBtnState);
        lbl.appendChild(cb); lbl.appendChild(document.createTextNode(' ' + label));
        box.appendChild(lbl);
    });
    updateSourceMergeBtnState();
}

function updateSourceMergeBtnState() {
    var btn = document.getElementById('source-merge-btn');
    if (!btn) return;
    var any = document.querySelectorAll('.merge-src-cb:checked').length > 0;
    var name = (document.getElementById('source-merge-target').value || '').trim();
    btn.disabled = !(any && name);
}

function doMergeSources() {
    var oldNames = [];
    var oldLabels = [];
    document.querySelectorAll('.merge-src-cb:checked').forEach(function(cb) {
        oldNames.push(cb.value);
        var it = cb.closest('label');
        if (it) oldLabels.push(it.textContent.trim());
    });
    var newName = (document.getElementById('source-merge-target').value || '').trim();
    if (oldNames.length < 1) { showToast('请至少勾选 1 个来源', 'warning'); return; }
    if (!newName) { showToast('请输入合并后的目标名称', 'warning'); return; }
    // 卡 271：目标允许等于某个已有来源（把其他来源并入它）。目标自身被勾选时自动忽略。
    var targetSelected = oldLabels.indexOf(newName) !== -1;
    var mergeList = oldLabels.filter(function(l) { return l !== newName; });
    if (!mergeList.length) {
        showToast('所选来源都已是目标本身，请再勾选其他要并入的来源', 'warning');
        return;
    }
    var hint = targetSelected
        ? '\n\n（「' + newName + '」本身已在列表中，将作为合并目标保留）'
        : '';
    if (!confirm('确定将「' + mergeList.join('、') + '」合并到「' + newName + '」？' + hint +
                 '\n此操作将更新所有相关订单与费率/颜色配置，不可撤销。')) return;
    fetch('/settings/source-merge', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({old_names: oldNames, new_name: newName})
    }).then(function(r) { return r.json(); }).then(function(d) {
        if (d.success) {
            showToast(d.message, 'success');
            setTimeout(function() { location.reload(); }, 800);
        } else {
            showToast('合并失败: ' + (d.error || '未知错误'), 'error');
        }
    }).catch(function() { showToast('网络错误', 'error'); });
}

// 来源合并初始化（卡 156：并入末尾 window.__pageInit）
function initSourceMerge() {
    renderSourceMergeCheckboxes();
    var tgt = document.getElementById('source-merge-target');
    if (tgt) tgt.addEventListener('input', updateSourceMergeBtnState);
}

// Spec19 VIP 折扣预设（编辑模式同稿件类别：标签增删 + hidden 逗号串提交）
function addVipPreset() {
    var input = document.getElementById('new-vip-preset');
    var val = parseFloat(input.value);
    if (isNaN(val) || val <= 0 || val > 100) { showToast('折扣值须在 0~100 之间', 'error'); return; }
    val = Math.round(val * 100) / 100;
    var container = document.getElementById('vip-preset-tags');
    var existing = container.querySelectorAll('.vip-preset-tag');
    for (var i = 0; i < existing.length; i++) {
        if (parseFloat(existing[i].dataset.value) === val) { showToast('该预设已存在', 'error'); return; }
    }
    var tag = document.createElement('span');
    tag.className = 'settings-tag vip-preset-tag';
    tag.dataset.value = val;
    tag.innerHTML = val + '<button type="button" class="settings-tag-remove" onclick="removeVipPreset(this)" title="删除">×</button>';
    container.appendChild(tag); input.value = ''; updateVipPresetHidden();
}

function removeVipPreset(btn) { btn.parentElement.remove(); updateVipPresetHidden(); }

function updateVipPresetHidden() {
    var vals = [];
    document.querySelectorAll('#vip-preset-tags .vip-preset-tag').forEach(function(t) { vals.push(t.dataset.value); });
    document.getElementById('vip-preset-hidden').value = vals.join(',');
}

var _activeFlowIdx = 0;

var _stageFlowStageCounter = 0;

var STAGE_CODE_MAP = {};

function renderStageFlows() {
    var nav = document.getElementById('stage-flows-nav');
    var host = document.getElementById('stage-flows-editor');
    if (!nav || !host) return;
    // Clamp active index
    if (_activeFlowIdx >= _stageFlows.length) _activeFlowIdx = 0;
    if (_activeFlowIdx < 0) _activeFlowIdx = 0;
    // 卡 270：默认流程下拉与当前编辑器状态同步（新流程未保存前选它会被后端拒绝，提示先保存）
    _renderDefaultFlowSelect();
    // Render nav buttons
    nav.innerHTML = '';
    _stageFlows.forEach(function(f, fi) {
        var btn = document.createElement('button');
        btn.type = 'button';
        // 卡 268 F3：导航按钮上直接带单数徽标——不切换流程也能看到各自用量
        var navFlowId = _flowIdAt({stageFlows: _stageFlows}, fi);
        var navCount = (FLOW_ORDER_COUNTS && FLOW_ORDER_COUNTS[navFlowId]) || 0;
        btn.innerHTML = (navFlowId && navFlowId === DEFAULT_FLOW_ID
                ? '<span class="flow-nav-default" title="默认流程">★</span>' : '') +
            escHtml(f.name || ('流程 ' + (fi + 1))) +
            '<span class="flow-nav-count">' + (navCount > 0 ? navCount : '—') + '</span>';
        btn.style.cssText = 'padding:6px 14px;border-radius:var(--radius-sm);font-size:0.85rem;font-weight:' +
            (fi === _activeFlowIdx ? '600' : '500') + ';cursor:pointer;transition:all 0.15s;' +
            (fi === _activeFlowIdx
                // Spec 32 卡 151：active 态改 token 组合（原 var(--color-text) 底 + 白字在深色主题下不可读）
                ? 'background:var(--color-active);color:var(--color-text);border:1px solid var(--color-border-strong);'
                : 'background:var(--color-surface);color:var(--color-text);border:1px solid var(--color-border);');
        btn.addEventListener('click', function() { selectFlow(fi); });
        nav.appendChild(btn);
    });
    // "+" new flow button
    var addBtn = document.createElement('button');
    addBtn.type = 'button';
    addBtn.textContent = '+';
    addBtn.title = '新增流程';
    addBtn.style.cssText = 'padding:6px 12px;border-radius:var(--radius-sm);font-size:0.9rem;font-weight:600;cursor:pointer;' +
        'background:transparent;color:var(--color-text-secondary);border:1px dashed var(--color-border);transition:all 0.15s;';
    addBtn.addEventListener('click', function() { addStageFlow(); });
    nav.appendChild(addBtn);
    // Render single card for active flow
    host.innerHTML = '';
    if (_stageFlows.length > 0) {
        host.appendChild(buildStageFlowCard(_stageFlows[_activeFlowIdx], _activeFlowIdx));
    } else {
        host.innerHTML = '<p style="color:var(--color-text-tertiary);font-size:0.82rem;">暂无流程，请点击上方「+」新增。</p>';
    }
}

function selectFlow(idx) {
    // Save current card data before switching
    _saveActiveCardToModel();
    _activeFlowIdx = idx;
    renderStageFlows();
}

// 卡 269/270：默认流程的单一写入入口（卡头星标与上方下拉共用）
function _applyDefaultFlow(flowId) {
    var clearing = !flowId;
    fetch('/settings/default-flow', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({flow_id: flowId || ''})
    }).then(function(r) { return r.json(); }).then(function(d) {
        if (!d.success) {
            var msg = d.error || '设置失败';
            // 新流程尚未保存时后端找不到该 id，给出可执行提示
            if (msg.indexOf('流程不存在') !== -1) msg = '该流程尚未保存，请先点「保存设置」再设为默认';
            showToast(msg, 'error');
            renderStageFlows();
            return;
        }
        DEFAULT_FLOW_ID = d.default_flow_id || '';
        showToast(clearing ? '已恢复出厂默认流程（原设置已清除）'
                          : '已将「' + (d.flow_name || '') + '」设为默认流程', 'success');
        renderStageFlows();
    }).catch(function() { showToast('网络错误，请重试', 'error'); });
}

// 流程卡头「☆ 设为默认 / ★ 默认」：已默认时点击即清除
function setDefaultFlow(btn) {
    var flowId = btn.getAttribute('data-flow-id') || '';
    _applyDefaultFlow(flowId && flowId === DEFAULT_FLOW_ID ? '' : flowId);
}

// 卡 270：默认流程下拉（含「出厂默认」项）
function onDefaultFlowSelect(sel) {
    _applyDefaultFlow(sel.value || '');
}

function _renderDefaultFlowSelect() {
    var sel = document.getElementById('default-flow-select');
    if (!sel) return;
    var cur = DEFAULT_FLOW_ID || '';
    var opts = ['<option value="">出厂默认（未指定）</option>'];
    _stageFlows.forEach(function(f, fi) {
        var fid = _flowIdAt({stageFlows: _stageFlows}, fi);
        opts.push('<option value="' + escHtml(fid) + '"' + (fid === cur ? ' selected' : '') + '>' +
                  escHtml(f.name || ('流程 ' + (fi + 1))) + '</option>');
    });
    // 已设置的默认流程若已不在列表（被删），保留一项以便用户看清现状
    if (cur && !opts.some(function(o) { return o.indexOf('value="' + cur + '"') !== -1; })) {
        opts.push('<option value="' + escHtml(cur) + '" selected>（已失效的流程 ' + escHtml(cur) + '）</option>');
    }
    sel.innerHTML = opts.join('');
}

function _saveActiveCardToModel() {
    var card = document.querySelector('#stage-flows-editor .stage-flow-card');
    if (!card || _activeFlowIdx < 0 || _activeFlowIdx >= _stageFlows.length) return;
    var nameInp = card.querySelector('.stage-flow-name');
    if (nameInp) _stageFlows[_activeFlowIdx].name = nameInp.value.trim();
    var stages = [];
    card.querySelectorAll('.stage-flow-row').forEach(function(r) {
        var rawName = r.querySelector('.stage-name').value.trim();
        stages.push({
            // Spec33 卡171：输入框显示中文，回存翻回 code（自定义名不在表中则原样）
            name: STAGE_CODE_MAP[rawName] || rawName,
            progress: parseInt(r.querySelector('.stage-progress').value, 10) || 0
        });
    });
    _stageFlows[_activeFlowIdx].stages = stages;
}

function buildStageFlowCard(flow, fi) {
    var card = document.createElement('div');
    card.className = 'stage-flow-card';
    card.style.cssText = 'border:1px solid var(--color-border);border-radius:var(--radius-sm);padding:var(--space-md);background:var(--color-surface);';
    var header = document.createElement('div');
    header.style.cssText = 'display:flex;gap:var(--space-sm);align-items:center;margin-bottom:var(--space-sm);';
    // 卡 268 F3：流程使用量以「N 单」胶囊呈现，点击就地展开明细（默认收起，不占版面）
    var flowId = _flowIdAt({stageFlows: _stageFlows}, fi);
    var count = (FLOW_ORDER_COUNTS && FLOW_ORDER_COUNTS[flowId]) || 0;
    header.innerHTML =
        '<input type="text" class="stage-flow-name" value="' + escHtml(flow.name || '') + '" placeholder="流程名称" ' +
        'style="flex:1;padding:6px 10px;border:1px solid var(--color-border);border-radius:var(--radius-sm);font-size:0.88rem;">' +
        '<button type="button" class="btn btn-ghost btn-sm flow-usage-chip" data-flow-id="' + escHtml(flowId) + '" ' +
        'title="查看本流程下的订单" onclick="toggleFlowUsage(this)">' +
        (count > 0 ? count + ' 单' : '无订单') + ' <span class="flow-usage-caret">▾</span></button>' +
        // 卡 269：默认流程可切换（无流程快照的订单归入默认流程）
        (function () {
            var isDef = !!flowId && flowId === DEFAULT_FLOW_ID;
            return '<button type="button" class="btn btn-ghost btn-sm flow-default-btn' + (isDef ? ' is-default' : '') + '" ' +
                'data-flow-id="' + escHtml(flowId) + '" title="' + (isDef ? '当前默认流程' : '设为默认流程') + '" ' +
                'onclick="setDefaultFlow(this)">' + (isDef ? '★ 默认' : '☆ 设为默认') + '</button>';
        })() +
        '<button type="button" class="btn btn-sm" onclick="removeStageFlowCard(this)" title="删除整条流程" ' +
        (_stageFlows.length <= 1 ? 'disabled style="opacity:0.3;cursor:not-allowed;"' : '') + '>删除</button>';
    card.appendChild(header);
    // 明细容器：首次展开时按需拉取（/settings/stage-refs 支持 flow_id 全量）
    var usage = document.createElement('div');
    usage.className = 'flow-usage-panel hidden';
    usage.setAttribute('data-flow-id', flowId);
    card.appendChild(usage);
    var stageList = document.createElement('div');
    stageList.className = 'stage-flow-stages';
    stageList.style.cssText = 'display:flex;flex-direction:column;gap:6px;';
    (flow.stages || []).forEach(function(s) { stageList.appendChild(buildStageRow(s)); });
    card.appendChild(stageList);
    var footer = document.createElement('div');
    footer.style.cssText = 'margin-top:var(--space-sm);display:flex;gap:var(--space-sm);';
    footer.innerHTML = '<button type="button" class="btn btn-sm" onclick="addStageRow(this)">+ 中间阶段</button>';
    card.appendChild(footer);
    // 初始化 SortableJS 拖拽排序
    Sortable.create(stageList, {
        handle: '.stage-drag-handle',
        filter: '.is-anchor',
        animation: 150,
        ghostClass: 'stage-flow-ghost',
        onEnd: function() {
            _saveActiveCardToModel();
            _redistributeProgress(_activeFlowIdx);
            renderStageFlows();
        }
    });
    return card;
}

function buildStageRow(stage) {
    var isAnchor = (stage.name === 'pending' || stage.name === 'completed');
    var row = document.createElement('div');
    row.className = 'stage-flow-row' + (isAnchor ? ' is-anchor' : '');
    row.style.cssText = 'display:flex;gap:var(--space-sm);align-items:center;';
    // 拖拽手柄 / 锚点占位
    var handle = document.createElement('span');
    if (isAnchor) {
        handle.className = 'stage-drag-handle-placeholder';
        handle.style.cssText = 'min-width:20px;display:inline-block;';
    } else {
        handle.className = 'stage-drag-handle';
        handle.textContent = '≡';
    }
    row.appendChild(handle);
    // 名称输入
    var nameInp = document.createElement('input');
    nameInp.type = 'text'; nameInp.className = 'stage-name';
    // Spec33 卡171：模型存 code，输入框显示中文（锚点也显示 待开始/完成；自定义名直通）
    nameInp.value = STAGE_LABEL_MAP[stage.name] || stage.name || ''; nameInp.placeholder = '阶段名称';
    nameInp.style.cssText = 'flex:1;padding:6px 10px;border:1px solid var(--color-border);border-radius:var(--radius-sm);font-size:0.88rem;';
    if (isAnchor) { nameInp.readOnly = true; nameInp.style.background = 'var(--color-bg)'; nameInp.style.color = 'var(--color-text-secondary)'; }
    row.appendChild(nameInp);
    // 百分比输入
    var progInp = document.createElement('input');
    progInp.type = 'number'; progInp.className = 'stage-progress';
    progInp.value = stage.progress != null ? stage.progress : '';
    progInp.min = 0; progInp.max = 100; progInp.step = 1;
    progInp.style.cssText = 'width:60px;padding:6px 10px;border:1px solid var(--color-border);border-radius:var(--radius-sm);font-size:0.88rem;text-align:right;';
    if (isAnchor) { progInp.readOnly = true; progInp.style.background = 'var(--color-bg)'; progInp.style.color = 'var(--color-text-secondary)'; }
    row.appendChild(progInp);
    var unitSpan = document.createElement('span');
    unitSpan.textContent = '%'; unitSpan.style.cssText = 'font-size:0.82rem;color:var(--color-text-secondary);min-width:14px;';
    row.appendChild(unitSpan);
    // 迷你进度条
    var bar = document.createElement('div');
    bar.className = 'stage-progress-bar';
    var fill = document.createElement('div');
    fill.className = 'stage-progress-fill';
    var pct = Math.max(0, Math.min(100, stage.progress || 0));
    fill.style.width = pct + '%';
    fill.style.background = isAnchor ? 'var(--color-success)' : 'var(--color-link)';
    bar.appendChild(fill);
    row.appendChild(bar);
    // 删除按钮
    var rmBtn = document.createElement('button');
    rmBtn.type = 'button'; rmBtn.textContent = '×'; rmBtn.title = '删除';
    rmBtn.style.cssText = 'padding:4px 10px;border:1px solid var(--color-border);background:transparent;border-radius:var(--radius-sm);cursor:pointer;';
    if (isAnchor) { rmBtn.disabled = true; rmBtn.style.opacity = '0.3'; rmBtn.style.cursor = 'not-allowed'; }
    rmBtn.addEventListener('click', function() {
        if (isAnchor) return;
        var flowName = (_stageFlows[_activeFlowIdx] || {}).name || '';
        var stageCode = stage.name;
        guardStageDelete(flowName, stageCode, function() {
            row.remove();
            _saveActiveCardToModel();
            _redistributeProgress(_activeFlowIdx);
            renderStageFlows();
        });
    });
    row.appendChild(rmBtn);
    return row;
}

// 卡 268 F3：流程使用量明细——默认收起，点击胶囊就地展开（按需拉取，不预渲染全部订单）
function toggleFlowUsage(btn) {
    var card = btn.closest('.stage-flow-card');
    if (!card) return;
    var panel = card.querySelector('.flow-usage-panel');
    if (!panel) return;
    var opening = panel.classList.contains('hidden');
    panel.classList.toggle('hidden', !opening);
    btn.classList.toggle('is-open', opening);
    if (!opening || panel.getAttribute('data-loaded') === '1') return;
    var flowId = btn.getAttribute('data-flow-id') || '';
    panel.innerHTML = '<div class="flow-usage-empty">加载中…</div>';
    fetch('/settings/stage-refs', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({flow_id: flowId})
    }).then(function(r) { return r.json(); }).then(function(d) {
        if (!d.success) {
            panel.innerHTML = '<div class="flow-usage-empty">读取失败：' + escHtml(d.error || '未知错误') + '</div>';
            return;
        }
        var refs = d.refs || [];
        if (!refs.length) {
            panel.innerHTML = '<div class="flow-usage-empty">该流程下暂无在办订单</div>';
        } else {
            panel.innerHTML = refs.map(function(o) {
                return '<a class="flow-usage-item" href="/orders/' + o.id + '" target="_blank" rel="noopener">'
                    + '<span class="flow-usage-id">#' + o.id + '</span>'
                    + '<span class="flow-usage-name">' + escHtml(o.project_name || '未命名') + '</span>'
                    + '<span class="flow-usage-customer">' + escHtml(o.customer_name || '未分配') + '</span>'
                    + '<span class="flow-usage-stage">' + escHtml(o.stage_label || '') + '</span>'
                    + '</a>';
            }).join('');
        }
        panel.setAttribute('data-loaded', '1');
    }).catch(function() {
        panel.innerHTML = '<div class="flow-usage-empty">网络错误，请重试</div>';
    });
}

function addStageFlow() {
    _saveActiveCardToModel();
    _stageFlows.push({
        name: '新流程',
        stages: [
            {name: 'pending', progress: 0},
            {name: 'completed', progress: 100}
        ]
    });
    _activeFlowIdx = _stageFlows.length - 1;
    renderStageFlows();
}

function removeStageFlowCard(btn) {
    if (_stageFlows.length <= 1) { showToast('至少保留一条流程', 'error'); return; }
    _saveActiveCardToModel();
    var flow = _stageFlows[_activeFlowIdx];
    var flowName = flow.name || '';
    var flowId = _flowIdAt({stageFlows: _stageFlows}, _activeFlowIdx);
    var stages = (flow.stages || []).filter(function(s) {
        return s.name !== 'pending' && s.name !== 'completed';
    });
    // 服务器重算：任一阶段有引用即视为「使用中流程」，只能停用不能物理删除（D9/D11）
    // Spec 84 阶段 0：带 flow_id 精确区分同名流程，避免误报。
    var checks = stages.map(function(s) {
        return fetch('/settings/stage-refs', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({flow_name: flowName, flow_id: flowId, stage: s.name})
        }).then(function(r) { return r.json(); }).catch(function() { return {success: false, refs: []}; });
    });
    Promise.all(checks).then(function(results) {
        var total = 0, detail = [];
        results.forEach(function(d) {
            if (d.success && d.refs && d.refs.length) {
                total += d.refs.length;
                d.refs.slice(0, 10).forEach(function(o) {
                    detail.push('#' + o.id + ' ' + (o.project_name || '未命名'));
                });
            }
        });
        if (total > 0) {
            var msg = '流程「' + flowName + '」仍被 ' + total + ' 个订单使用，不能删除：\n\n' +
                detail.join('\n') + '\n\n是否改为「停用」该流程？停用后不影响已有订单。';
            if (!window.confirm(msg)) return;
            fetch('/settings/stage-enabled', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({flow_name: flowName, flow_id: flowId, enabled: false})
            }).then(function(r) { return r.json(); }).then(function(d) {
                if (d.success) { showToast('已停用流程「' + flowName + '」', 'success'); }
                else { showToast('停用失败：' + (d.error || '未知错误'), 'error'); }
            });
            return;
        }
        // 零引用：物理删除（本次保存事务落库）
        _stageFlows.splice(_activeFlowIdx, 1);
        if (_activeFlowIdx >= _stageFlows.length) _activeFlowIdx = _stageFlows.length - 1;
        renderStageFlows();
        markSettingsDirty();
    });
}

function addStageRow(btn) {
    _saveActiveCardToModel();
    // 在「完成」锚点之前插入新阶段
    var stages = _stageFlows[_activeFlowIdx].stages;
    stages.splice(stages.length - 1, 0, {name: '', progress: 50});
    _redistributeProgress(_activeFlowIdx);
    renderStageFlows();
}

function _redistributeProgress(idx) {
    var stages = _stageFlows[idx].stages;
    var n = stages.length;
    if (n <= 1) return;
    for (var i = 0; i < n; i++) {
        stages[i].progress = Math.round(i * 100 / (n - 1));
    }
    stages[0].progress = 0;
    stages[n - 1].progress = 100;
}

function _collectStageFlows() {
    // Save current visible card to model first
    _saveActiveCardToModel();
    // Validate all flows from model
    for (var i = 0; i < _stageFlows.length; i++) {
        var flow = _stageFlows[i];
        if (!flow.name) { showToast('流程名称不能为空', 'error'); _activeFlowIdx = i; renderStageFlows(); return null; }
        var nameSet = {};
        for (var j = 0; j < flow.stages.length; j++) {
            var s = flow.stages[j];
            if (!s.name) { showToast('流程「' + flow.name + '」阶段名称不能为空', 'error'); _activeFlowIdx = i; renderStageFlows(); return null; }
            if (nameSet[s.name]) { showToast('流程「' + flow.name + '」存在重复阶段「' + s.name + '」', 'error'); _activeFlowIdx = i; renderStageFlows(); return null; }
            nameSet[s.name] = true;
            if (isNaN(s.progress) || s.progress < 0 || s.progress > 100) { showToast('流程「' + flow.name + '」进度需为 0-100 的整数', 'error'); _activeFlowIdx = i; renderStageFlows(); return null; }
        }
        for (var k = 1; k < flow.stages.length; k++) {
            if (flow.stages[k].progress <= flow.stages[k-1].progress) {
                showToast('流程「' + flow.name + '」阶段进度需严格递增', 'error'); _activeFlowIdx = i; renderStageFlows(); return null;
            }
        }
        if (flow.stages[0].name !== 'pending' || flow.stages[0].progress !== 0 ||
            flow.stages[flow.stages.length-1].name !== 'completed' || flow.stages[flow.stages.length-1].progress !== 100) {
            showToast('流程「' + flow.name + '」首尾锚点不可改名/改值', 'error'); _activeFlowIdx = i; renderStageFlows(); return null;
        }
    }
    return _stageFlows;
}

function initStageFlows() {
    if (document.getElementById('stage-flows-editor')) renderStageFlows();
}

// Spec 41 C5：非标准阶段归一 —— 影响预览（只提示，不推断归类）
function addSource() {
    var input = document.getElementById('new-source-name');
    var name = input.value.trim(); if (!name) return;
    var existing = _sourceItems();
    for (var i = 0; i < existing.length; i++) {
        if ((existing[i].dataset.label || existing[i].dataset.name) === name) { showToast('该来源已存在', 'error'); return; }
    }
    var e = escHtml(name);
    var grid = document.querySelector('#panel-source .source-grid');
    if (!grid) return;
    // 新值还没有 code，先把中文名当 token 提交，保存时后端 reconcile 补建行
    var div = document.createElement('div'); div.className = 'source-item';
    div.dataset.name = name; div.dataset.label = name;
    // Spec 57：新增来源同样需带计费规则下拉（缺省 总额·两位小数），否则该来源无法选择基数与取整
    var ruleSel = '<select name="fee_rule_'+e+'" class="fee-rule-input" style="display:none;">'
        + '<option value="gross|cent2" selected>总额·两位小数</option>'
        + '<option value="gross|floor_yuan">总额·取整到元</option>'
        + '<option value="net|floor_yuan">到手额·取整到元</option>'
        + '<option value="net|cent2">到手额·两位小数</option>'
        + '</select>';
    div.innerHTML = '<div class="source-item-head"><span class="source-item-name">'+e+'</span>'
        + '<span class="source-item-count" style="display:none;"></span>'
        + '<button type="button" class="settings-tag-remove source-del-btn" onclick="removeSourceTag(this)" title="删除">×</button></div>'
        + '<div class="source-item-controls">'
        + '<label class="source-platform-toggle"><input type="checkbox" name="platform_'+e+'" value="'+e+'" onchange="toggleFeeInput(this)"> 平台</label>'
        + '<span class="source-fee-group" style="display:none;"><input type="number" name="default_fee_'+e+'" value="5" step="0.5" min="0" max="100" class="fee-input"><span class="source-fee-unit">%</span></span>'
        + ruleSel
        + '</div>';
    grid.appendChild(div);
    updateSourceHidden();
    input.value = '';
}

function switchModeTab(mid) {
    activeMode = mid;
    document.querySelectorAll('.mode-tab').forEach(function(b) {
        var a = b.dataset.mode === mid;
        // Spec 32 卡 151：active 态改 token 组合（原 var(--color-text) 底 + 白字在深色主题下白字浅底不可读）
        b.style.background = a ? 'var(--color-active)' : 'var(--color-surface)';
        b.style.color = 'var(--color-text)';
        b.style.borderColor = a ? 'var(--color-border-strong)' : 'var(--color-border)';
    });
    document.querySelectorAll('.mode-panel').forEach(function(p) { p.style.display = p.id === 'cal-panel-' + mid ? '' : 'none'; });
    updateStripColors(mid);
}

function updateStripColors(mid) {
    var panel = document.getElementById('cal-panel-' + mid); if (!panel) return;
    var rows = panel.querySelectorAll('.color-row'), strips = panel.querySelectorAll('.mode-panel [style*="flex:1;background:"]');
    // 更新色条
    var stripParent = panel.querySelector('[style*="border-radius:var(--radius-md)"]');
    if (stripParent) {
        var swatches = stripParent.children;
        rows.forEach(function(r, i) {
            var t = r.querySelector('input[type="text"]');
            if (t && swatches[i]) swatches[i].style.background = t.value;
        });
    }
}

// P18-F4.2：自定义 CSS 主题折叠（默认折叠，状态存 localStorage）
function _setCssTheme(open) {
    var body = document.getElementById('css-theme-body');
    var chev = document.getElementById('css-theme-chevron');
    if (!body) return;
    body.style.display = open ? '' : 'none';
    if (chev) chev.style.transform = open ? 'rotate(180deg)' : '';
    try { localStorage.setItem('settings_css_open', open ? '1' : '0'); } catch (e) {}
}

function toggleCssTheme() {
    var body = document.getElementById('css-theme-body');
    if (!body) return;
    _setCssTheme(body.style.display === 'none');
}

// Spec 30 D8：孤立图片清理
function cleanupOrphanImages(btn) {
    if (btn.disabled) return;
    btn.disabled = true;
    var resultEl = document.getElementById('cleanup-result');
    resultEl.textContent = '扫描中…';
    resultEl.style.color = 'var(--color-text-secondary)';
    fetch('/api/maintenance/cleanup-images', { method: 'POST', headers: { 'Content-Type': 'application/json' } })
        .then(function(r) { return r.json().then(function(d) { return { ok: r.ok, data: d }; }); })
        .then(function(res) {
            if (res.ok) {
                var d = res.data;
                if (d.deleted > 0) {
                    resultEl.textContent = '已清理 ' + d.deleted + ' 个孤立文件，释放 ' + d.freed_mb + ' MB';
                    resultEl.style.color = 'var(--color-success)';
                } else {
                    resultEl.textContent = '未发现孤立文件';
                    resultEl.style.color = 'var(--color-text-secondary)';
                }
            } else {
                resultEl.textContent = '清理失败：' + (res.data.error || '未知错误');
                resultEl.style.color = 'var(--color-danger)';
            }
        })
        .catch(function(err) {
            resultEl.textContent = '请求失败：' + err.message;
            resultEl.style.color = 'var(--color-danger)';
        })
        .then(function() { btn.disabled = false; });
}

function settingsPageInit() {
    var cfg = window.__pageConfig || {};

    // 预设主题数据
    PRESET_DATA = cfg.preset_themes || {};

    // 稿件类别（卡 168：data-name=code 供合并/删除传参，data-label=中文供显示）
    // #50：订单使用计数（按 code），用于删除保护
    _commissionActiveCounts = cfg.commission_active_counts || {};

    // Spec 28 phase-14（task-133）：来源删除（D9 确认保护）+ 合并（D10）
    // 卡 168：data-name=code 供合并/删除传参，data-label=中文供显示
    _sourceActiveCounts = cfg.source_active_counts || {};

    // Spec12 阶段流程管理（按钮导航 + 单卡编辑）
    _stageFlows = cfg.stage_flows || [];

    // Spec33 卡171：流程编辑器存 code、显示 label（沿卡168 表单模板模式）。
    // STAGE_LABEL_MAP: code→中文；STAGE_CODE_MAP: 中文→code（前端翻转，自定义名双向直通）。
    STAGE_LABEL_MAP = cfg.stage_label_map || {};
    FLOW_ORDER_COUNTS = cfg.flow_order_counts || {};
    DEFAULT_FLOW_ID = cfg.default_flow_id || '';

    // 日历模式切换
    activeMode = cfg.active_cal_mode || '';

    _activeFlowIdx = 0;

    _stageFlowStageCounter = 0;

    STAGE_CODE_MAP = {};

    // Spec 52（卡 239）：下拉选字号即时预览（未保存前仅视觉预览，保存后才写入 settings）
    (function () {
        var sel = document.getElementById('font-size-select');
        var pv = document.getElementById('font-size-preview');
        if (!sel || !pv) return;
        sel.addEventListener('change', function () { pv.style.fontSize = sel.value; });
    })();

    // 初始化所有色块选色器
    (function() {
        var triggers = document.querySelectorAll('#panel-theme .cp-trigger');
        triggers.forEach(function(trigger) {
            var row = trigger.closest('.color-row') || trigger.closest('.color-simple-row');
            var textInput = row ? row.querySelector('input[type="text"]') : null;
            var hiddenInput = row ? row.querySelector('input[type="hidden"]') : null;  // #44：表单实际提交的字段
            var hexVal = row ? row.querySelector('.hex-val') : null;
            ColorPicker.create(trigger, {
                hex: trigger.dataset.hex || '#b0b0aa',
                onChange: function(hex) {
                    if (textInput) textInput.value = hex;
                    if (hiddenInput) hiddenInput.value = hex;  // #44：改色写回 hidden，否则「保存全部」提交旧值
                    if (hexVal) hexVal.textContent = hex;
                    if (hiddenInput) _syncDerivedForKey(hiddenInput.name, hex);  // Spec 32 卡 149
                    updateStripColors(activeMode);
                }
            });
        });
    })();

    // 卡 268 F2：批量改色的取色块——与行内取色器同一组件，仅回写批量色值
    (function() {
        document.querySelectorAll('.palette-bulk-trigger').forEach(function(trigger) {
            var mode = trigger.dataset.mode || '';
            var label = document.querySelector('[data-hex-label="' + mode + '"]');
            ColorPicker.create(trigger, {
                hex: trigger.dataset.hex || '#2a78d6',
                onChange: function(hex) {
                    trigger.dataset.hex = hex;
                    trigger.style.background = hex;
                    if (label) label.textContent = hex;
                }
            });
        });
    })();

    for (var _sk in STAGE_LABEL_MAP) { if (Object.prototype.hasOwnProperty.call(STAGE_LABEL_MAP, _sk)) STAGE_CODE_MAP[STAGE_LABEL_MAP[_sk]] = _sk; }

    switchModeTab(activeMode);

    document.querySelectorAll('.appearance-option').forEach(function(lbl) {
        lbl.addEventListener('click', function() {
            lbl.parentNode.querySelectorAll('.appearance-option').forEach(function(s) { s.style.borderColor = 'var(--color-border)'; });
            lbl.style.borderColor = 'var(--color-text)';
        });
    });

    (function () {
        var open = false;
        try { open = localStorage.getItem('settings_css_open') === '1'; } catch (e) {}
        _setCssTheme(open);
    })();

    // Spec 62 卡 264 T62.12：表单任一改动标记脏状态；保存动作会清除。
    (function () {
        var form = document.getElementById('settings-form');
        if (!form) return;
        form.addEventListener('input', markSettingsDirty);
        form.addEventListener('change', markSettingsDirty);
    })();
    // Spec 99 卡 424：系统表单（#settings-system-form，位于主表单之外）同样标脏
    (function () {
        var sys = document.getElementById('settings-system-form');
        if (!sys) return;
        sys.addEventListener('input', markSettingsDirty);
        sys.addEventListener('change', markSettingsDirty);
    })();

    // P18-F4.3：提交前把快捷键输入序列化为 hidden shortcuts_json
    (function () {
        var form = document.getElementById('settings-form');
        if (!form) return;
        form.addEventListener('submit', function () {
            var out = {};
            document.querySelectorAll('.shortcut-input').forEach(function (inp) {
                var k = inp.dataset.shortcutKey;
                var v = (inp.value || '').trim();
                if (k && v) out[k] = v;
            });
            var hidden = document.getElementById('shortcuts-json-input');
            if (hidden) hidden.value = JSON.stringify(out);
        });
    })();

    initPortalTooltips();

    // 原 settings.html 内联 window.__pageInit 体（卡 156 统一入口内容）
    renderDirtyUI(false);
    initCommissionMerge();
    initSourceMerge();
    initStageFlows();
    initDisplaySchemesPanel();
    restoreTabFromHash();

    // Spec 64 卡 280：系统面板已并入本页，渲染前端错误日志（renderErrorLogs 无元素时安全返回）
    renderErrorLogs();
}

// 阶段删除保护（Spec 62 卡 264 T62.13）：
// 删除前服务器重算引用明细；有引用则列出具体订单并阻止物理删除，引导同流程迁移。
function guardStageDelete(flowName, stageCode, onAllowed) {
    var label = STAGE_LABEL_MAP[stageCode] || stageCode || '该阶段';
    fetch('/settings/stage-refs', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({flow_name: flowName, stage: stageCode})
    }).then(function(r) { return r.json(); }).then(function(d) {
        if (!d.success) { showToast('引用检查失败：' + (d.error || '未知错误'), 'error'); return; }
        var refs = d.refs || [];
        if (refs.length === 0) { onAllowed(); return; }
        var lines = refs.slice(0, 30).map(function(o) {
            return '#' + o.id + ' ' + (o.project_name || '未命名') +
                (o.customer_name ? '（' + o.customer_name + '）' : '') +
                (o.is_archived ? ' [已归档]' : '');
        });
        if (refs.length > 30) lines.push('…… 另有 ' + (refs.length - 30) + ' 单');
        var msg = '阶段「' + label + '」仍被 ' + refs.length + ' 个订单使用，不能直接删除：\n\n' +
            lines.join('\n') +
            '\n\n请在看板中将这些订单迁移到本流程的其他阶段后再删除，或停用该流程。';
        window.alert(msg);
    }).catch(function(err) { showToast('引用检查网络错误', 'error'); });
}

// Spec 62 卡 265/268：着色批量改色——**所有模式通用**，选择集按模式隔离（互不影响）。
// stage 模式沿用 stageColorSelection 这个引用（旧接口/探针兼容）。
var paletteSelection = { stage: {} };   // mode → {key: true}
var stageColorSelection = paletteSelection.stage;

function _selectionOf(mode) {
    if (!paletteSelection[mode]) paletteSelection[mode] = {};
    return paletteSelection[mode];
}

function _updatePaletteCount(mode) {
    var n = Object.keys(_selectionOf(mode)).length;
    var el = document.querySelector('[data-sel-count="' + mode + '"]');
    if (el) el.textContent = n;
}

// 勾选一行（key 为配色键，如 cal_stage2_flow_001__pending / cal_commission_cmt_001）
function togglePaletteColor(mode, cb) {
    var key = cb.getAttribute('data-key');
    if (!key) return;
    var sel = _selectionOf(mode);
    if (cb.checked) sel[key] = true;
    else delete sel[key];
    _updatePaletteCount(mode);
}

function togglePaletteGroup(mode, headCb) {
    var fid = headCb.getAttribute('data-flow-id');
    var panel = document.getElementById('cal-panel-' + mode);
    if (!panel || !fid) return;
    var rows = panel.querySelectorAll('.stage-color-group[data-flow-id="' + fid + '"] .palette-cb');
    var sel = _selectionOf(mode);
    rows.forEach(function(cb) {
        cb.checked = headCb.checked;
        var key = cb.getAttribute('data-key');
        if (!key) return;
        if (headCb.checked) sel[key] = true;
        else delete sel[key];
    });
    _updatePaletteCount(mode);
}

function clearPaletteSelection(mode) {
    paletteSelection[mode] = {};
    if (mode === 'stage') stageColorSelection = paletteSelection.stage;
    var panel = document.getElementById('cal-panel-' + mode);
    if (panel) {
        panel.querySelectorAll('.palette-cb').forEach(function(cb) { cb.checked = false; });
        panel.querySelectorAll('.palette-group-all').forEach(function(cb) { cb.checked = false; });
    }
    _updatePaletteCount(mode);
}

// 取批量颜色：来自该模式批量条上的 ColorPicker 色块（与行内取色器同一交互）
function _bulkColorOf(mode) {
    var trigger = document.querySelector('.palette-bulk-trigger[data-mode="' + mode + '"]');
    return (trigger && trigger.dataset.hex) || '';
}

function applyBulkPaletteColor(mode) {
    var hex = _bulkColorOf(mode);
    if (!hex) { showToast('请先选择要应用的颜色', 'warning'); return; }
    var panel = document.getElementById('cal-panel-' + mode);
    if (!panel) return;
    var rows = panel.querySelectorAll('.palette-cb:checked');
    if (!rows.length) { showToast('请先勾选要批量改色的条目', 'warning'); return; }
    rows.forEach(function(cb) {
        var row = cb.closest('.color-row');
        if (!row) return;
        var hidden = row.querySelector('input[type="hidden"]');
        var trigger = row.querySelector('.cp-trigger');
        if (hidden) {
            hidden.value = hex;
            // 主题派生变量随色值联动（与行内取色器一致，卡 149）
            if (typeof _syncDerivedForKey === 'function') _syncDerivedForKey(hidden.name, hex);
        }
        if (trigger) {
            trigger.style.background = hex;
            trigger.dataset.hex = hex;
            if (trigger._picker && trigger._picker.setHex) trigger._picker.setHex(hex);
        }
    });
    if (typeof updateStripColors === 'function') updateStripColors(mode);
    showToast('已为 ' + rows.length + ' 项应用颜色，点击「保存设置」生效', 'success');
    markSettingsDirty();
}

// ── 旧接口（卡 265 契约/既有调用点）：转发到通用实现 ──
function toggleStageColor(cb) { togglePaletteColor('stage', cb); }
function applyBulkStageColor() { applyBulkPaletteColor('stage'); }

// 脏状态提示（Spec 62 卡 264 T62.12）：未保存修改时离开/刷新须提示。
window.__settingsDirty = false;
window.addEventListener('beforeunload', function (e) {
    if (!window.__settingsDirty) return;
    e.preventDefault();
    e.returnValue = '';  // 兼容旧浏览器：返回非空字符串触发原生确认
});
// Spec 99 卡 424：页头「未保存」胶囊 + 底部保存条文案 统一由脏状态驱动
function renderDirtyUI(dirty) {
    var pill = document.getElementById('dirty-pill');
    if (pill) pill.classList.toggle('clean', !dirty);
    var txt = document.getElementById('dirty-text');
    if (txt) txt.textContent = dirty ? '有未保存的改动' : '已保存';
    var msg = document.getElementById('save-msg');
    if (msg) msg.textContent = dirty ? '有未保存的改动' : '没有未保存的改动';
}
function markSettingsDirty() { window.__settingsDirty = true; renderDirtyUI(true); }
function revertSettingsDirty() {
    window.__settingsDirty = false;
    renderDirtyUI(false);
    showToast('已放弃改动');
}

// Portal Tooltip — 渲染到 body，脱离 overflow:hidden 裁切
// （2026-10-23 自 settingsPageInit 抽出：主设置页与系统子页共用；tip 元素挂 window 单例防重复）
function initPortalTooltips() {
    var showTimer = null;

    function getTip() {
        // window 单例：boosted 导航整体替换 body 后旧节点已脱离文档（isConnected=false），须重建
        var tip = window.__portalTipEl;
        if (!tip || !tip.isConnected) {
            tip = document.createElement('div');
            tip.className = 'portal-tooltip';
            document.body.appendChild(tip);
            window.__portalTipEl = tip;
        }
        return tip;
    }

    function hideTip() {
        clearTimeout(showTimer);
        var tip = window.__portalTipEl;
        if (tip) tip.classList.remove('show');
    }

    function positionTip(trigger, text) {
        var tip = getTip();
        tip.textContent = text;
        tip.className = 'portal-tooltip';
        tip.style.left = '0px';
        tip.style.top = '0px';
        tip.style.opacity = '0';
        tip.style.maxWidth = '';

        var gap = 10;
        var rect = trigger.getBoundingClientRect();
        var cx = rect.left + rect.width / 2;
        var spaceBelow = window.innerHeight - rect.bottom;
        var spaceAbove = rect.top;

        // 估算高度
        tip.style.maxWidth = '360px';
        var estH = tip.offsetHeight || 50;

        var placeBelow = spaceBelow > estH + gap + 8 || spaceBelow > spaceAbove;

        if (placeBelow) {
            tip.style.top = (rect.bottom + gap) + 'px';
            tip.classList.add('arrow-up');
        } else {
            tip.style.top = (rect.top - estH - gap) + 'px';
            tip.classList.add('arrow-down');
        }

        // 水平居中，限制不超出视口
        var maxW = 360;
        var minLeft = 12;
        var maxLeft = window.innerWidth - maxW - 12;
        var left = Math.max(minLeft, Math.min(maxLeft, cx - maxW / 2));
        tip.style.left = left + 'px';
        tip.style.maxWidth = maxW + 'px';
        tip.style.opacity = '';
    }

    // 事件委托：问号可能在页面加载后才出现（htmx 弹窗/表单片段、JS 渲染），
    // 旧实现只在 init 那一刻对已存在的节点绑定 → 编辑页/弹窗里的问号 hover 无反应。
    // 这里在 document 上挂一次监听，任何时刻、任何新增的问号都能响应。
    if (window.__portalTipsDelegated) return;
    window.__portalTipsDelegated = true;

    function findTrigger(target) {
        if (!target || !target.closest) return null;
        return target.closest('.tip-trigger, .inline-tip');
    }

    document.addEventListener('mouseover', function (e) {
        var trigger = findTrigger(e.target);
        if (!trigger) return;
        // 鼠标在同一个问号内部移动不重复触发
        if (e.relatedTarget && trigger.contains(e.relatedTarget)) return;
        clearTimeout(showTimer);
        var inner = trigger.querySelector('.header-tip') || trigger.querySelector('.inline-tip-text');
        if (!inner) return;
        var text = inner.textContent || inner.innerText;
        showTimer = setTimeout(function () {
            positionTip(trigger, text);
            var tip = getTip();
            requestAnimationFrame(function () { tip.classList.add('show'); });
        }, 220);
    });

    document.addEventListener('mouseout', function (e) {
        var trigger = findTrigger(e.target);
        if (!trigger) return;
        if (e.relatedTarget && trigger.contains(e.relatedTarget)) return;
        hideTip();
    });
}

// Spec 66 完整数据迁移：导出触发附件下载
function exportMigrationPackage() {
    showToast('正在生成迁移包，请稍候…', 'info');
    window.location.href = '/settings/migration/export';
}

// Spec 66 完整数据迁移：选择文件后确认导入方式并提交
function onMigrationFileSelected(input) {
    var file = input.files && input.files[0];
    if (!file) return;
    var isReplace = confirm('请选择导入方式：\n\n【确定】覆盖导入（推荐）——用迁移包替换当前全部数据\n【取消】合并导入——把迁移包订单追加到当前数据');
    var mode = isReplace ? 'replace' : 'merge';
    var tip = mode === 'replace'
        ? '将【覆盖】当前全部订单与图片，操作不可撤销。\n\n确定继续吗？'
        : '将把迁移包订单【追加】到当前数据。\n\n确定继续吗？';
    if (!confirm(tip)) { input.value = ''; return; }
    var fd = new FormData();
    fd.append('file', file);
    fd.append('mode', mode);
    var resultEl = document.getElementById('migration-result');
    if (resultEl) resultEl.textContent = '导入中…';
    fetch('/settings/migration/import', { method: 'POST', body: fd })
        .then(function(r) { return r.json(); })
        .then(function(d) {
            if (d.success) {
                showToast(d.message || '导入成功', 'success');
                if (resultEl) resultEl.textContent = d.message || '';
                if (typeof loadBackupList === 'function') loadBackupList();
            } else {
                showToast(d.error || '导入失败', 'error');
                if (resultEl) resultEl.textContent = d.error || '';
            }
        })
        .catch(function() {
            showToast('导入失败，请重试', 'error');
            if (resultEl) resultEl.textContent = '导入失败';
        });
    input.value = '';
}

// ── Spec 67 使用习惯备份 ──────────────────────────────
var PREFS_LOCALSTORAGE_KEYS = [
    'kanban_lane_order', 'kanban_lane_collapsed', 'kanban_filters',
    'sidebar-collapsed', 'stats-range', 'recent_tools', 'settings_css_open'
];

function _collectLocalPrefs() {
    var out = {};
    PREFS_LOCALSTORAGE_KEYS.forEach(function(k) {
        try { var v = localStorage.getItem(k); if (v !== null) out[k] = v; } catch (e) {}
    });
    return out;
}

function _applyLocalPrefs(ls) {
    if (!ls) return;
    PREFS_LOCALSTORAGE_KEYS.forEach(function(k) {
        if (ls[k] !== undefined) { try { localStorage.setItem(k, ls[k]); } catch (e) {} }
    });
}

function exportPreferences() {
    fetch('/settings/preferences/export')
        .then(function(r) { return r.json(); })
        .then(function(d) {
            if (!d.success) { showToast(d.error || '导出失败', 'error'); return; }
            var payload = {
                app_version: d.app_version,
                exported_at: new Date().toISOString(),
                settings: d.settings || {},
                choice_items: d.choice_items || [],
                local_storage: _collectLocalPrefs()
            };
            var blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
            var a = document.createElement('a');
            var d2 = new Date();
            var pad = function(n) { return (n < 10 ? '0' : '') + n; };
            var ts = '' + d2.getFullYear() + pad(d2.getMonth() + 1) + pad(d2.getDate()) +
                '_' + pad(d2.getHours()) + pad(d2.getMinutes()) + pad(d2.getSeconds());
            a.href = URL.createObjectURL(blob);
            a.download = 'oimimo-prefs-' + ts + '.oimimo-prefs';
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(a.href);
            showToast('使用习惯已导出', 'success');
        })
        .catch(function() { showToast('导出失败，请重试', 'error'); });
}

function onPrefsFileSelected(input) {
    var file = input.files && input.files[0];
    if (!file) return;
    var reader = new FileReader();
    reader.onload = function() {
        var payload;
        try { payload = JSON.parse(reader.result); } catch (e) {
            showToast('使用习惯文件格式无效', 'error'); return;
        }
        _applyLocalPrefs(payload.local_storage);
        fetch('/settings/preferences/import', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ settings: payload.settings || {}, choice_items: payload.choice_items || [] })
        }).then(function(r) { return r.json(); })
          .then(function(d) {
              if (d.success) {
                  showToast(d.message || '使用习惯导入成功', 'success');
                  setTimeout(function() { location.reload(); }, 600);
              } else {
                  showToast(d.error || '使用习惯导入失败', 'error');
              }
          })
          .catch(function() { showToast('使用习惯导入失败，请重试', 'error'); });
    };
    reader.readAsText(file);
    input.value = '';
}

/* ══════════════════════════════════════════════════════════════════════════
   Spec 70 卡 315 改版：显示方案面板（#panel-display）——「以页面为中心」
   交互模型：
     1) 顶部视图条（详情页/编辑页/新建弹窗/订单速览）选「正在设置的页面」→ 自动切到该页的默认方案
     2) 左侧方案库（可切换/新建/删除）｜中间该方案的字段显隐与顺序｜右侧真实模板预览
     3) 中间勾选字段 ↔ 右侧预览实时联动；预览里点击任意字段行 = 切换显示/隐藏；
        悬停任一侧，另一侧同名元素高亮
     4) 预览高度自适应（整页滚，不内滚）；四处默认方案在最上方
   数据：__pageConfig.display_schemes / display_catalog / display_sections
   状态：_displaySchemes（本地可变副本）→ 序列化写入 hidden input[name=display_schemes]
   ══════════════════════════════════════════════════════════════════════════ */
var _displaySchemes = null;      // { schemes: [...], defaults: {...} }
var _displayCatalog = null;      // { accept: [{key,label,type}], ... }
var _displaySections = null;     // [{key, name}, ...]
var _dspPreviewTarget = 'detail';   // 当前「正在设置」的视图
var _dspCollapsed = {};            // 分区折叠状态 {sec: bool}
var _dspFieldMeta = null;          // 当前渲染的字段表（供重新渲染时复用）
var _dspHoverOff = false;           // 重渲染期间屏蔽悬停回调（防旧节点 mouseenter 回写）
var _dspIgnoreHover = false;        // 重渲染后吞掉浏览器补发的合成 mouseover
var _dspIgnoreHoverTimer = null;

var _DSP_VIEWS = [['detail', '详情页'], ['edit', '编辑页'], ['modal', '新建弹窗'], ['quick', '订单速览']];
// 预览里字段元素定位：优先 data-dsp-key，否则用 label/name 启发式兜底（template 上未逐一标注）
var _DSP_LABEL_TO_KEY = {
    '项目': 'project', '客户': 'customer', '来源': 'source', '类别': 'category', '用途': 'usage',
    '原订单链接': 'link', '工作文件夹': 'folder', '复购': 'repeat',
    '阶段': 'stage', 'DDL': 'ddl', '页面截稿': 'page', '排单开始': 'start', '交付天数': 'days',
    '排单截止': 'end', '剩余天数': 'remain', '备注': 'notes', '作品图片': 'images',
    '总价': 'total', '定金': 'deposit', '尾款': 'deposit', '平台收入': 'total',
    '手续费': 'fee', '平台留档': 'platform_amount', '线下私转': 'platform_amount',
    '折扣': 'discount', '实收': 'net', '应收净额': 'net', '收款': 'status',
    '收款方式': 'mode', '单笔时薪': 'hourly', '预估工时': 'hours', '实际工时': 'hours',
    '工时': 'hours', '预估偏差': 'deviation', '时薪统计': 'exclude',
    '收款约定': 'plans', '收款流水': 'payments', '费用调整': 'adjust'
};
var _DSP_NAME_TO_KEY = {
    platform_url: 'link', work_folder: 'folder', customer_id: 'customer', project_name: 'project',
    source: 'source', commission_type: 'category', is_commercial: 'usage',
    deposit: 'deposit', balance: 'deposit', platform_fee_pct: 'fee', platform_amount: 'platform_amount', discount_pct: 'discount',
    discount_rounding: 'discount', page_deadline: 'page', scheduled_start: 'start',
    scheduled_end: 'end', estimated_hours: 'hours', work_hours: 'hours', exclude_hourly: 'exclude',
    notes: 'notes', payment_status: 'status', payment_mode: 'mode', current_stage: 'stage',
    stage_flow: 'stage'
};

function initDisplaySchemesPanel() {
    var cfg = window.__pageConfig || {};
    if (!cfg.display_schemes || !cfg.display_catalog) return;
    _displaySchemes = JSON.parse(JSON.stringify(cfg.display_schemes));
    _displayCatalog = cfg.display_catalog;
    _displaySections = cfg.display_sections || [];
    if (!_displaySchemes.schemes || !_displaySchemes.schemes.length) return;
    // 首次进入：以「详情页」的默认方案作为当前编辑方案
    var d0 = (_displaySchemes.defaults || {})[_dspPreviewTarget];
    if (d0 && _displaySchemes.schemes.some(function (s) { return s.id === d0; })) {
        _displayActiveId = d0;
    } else if (!_displayActiveId) {
        _displayActiveId = _displaySchemes.schemes[0].id;
    }
    _renderDisplayPanel();
    _syncDisplayHiddenInput();
    dspInitOrderPicker();
}

/* ── Spec 91 卡 389：预览样本订单切换器 ─────────────────────────────── */
var _dspPreviewOrders = [];        // [{id,name,mode,mode_label,source}]
var _dspPreviewOrderId = '';       // 当前样本订单 id（字符串）

function _dspOrderStored() {
    try { return localStorage.getItem('dsp_preview_order_id') || ''; } catch (e) { return ''; }
}
function _dspOrderStore(id) {
    try { if (id) localStorage.setItem('dsp_preview_order_id', String(id)); } catch (e) {}
}

// 拉清单 → 渲染下拉；若无记忆则默认第一单（最近更新）
function dspInitOrderPicker() {
    var sel = document.getElementById('dsp-preview-order-select');
    if (!sel) return;
    fetch('/settings/preview-orders', { headers: { 'X-Requested-With': 'fetch' } })
        .then(function (r) { return r.json(); })
        .then(function (list) {
            _dspPreviewOrders = Array.isArray(list) ? list : [];
            if (!_dspPreviewOrders.length) {
                sel.innerHTML = '<option value="">（暂无订单）</option>';
                return;
            }
            var stored = _dspOrderStored();
            var ok = stored && _dspPreviewOrders.some(function (o) { return String(o.id) === String(stored); });
            _dspPreviewOrderId = ok ? String(stored) : String(_dspPreviewOrders[0].id);
            sel.innerHTML = _dspPreviewOrders.map(function (o) {
                var label = o.name + ' · ' + (o.mode_label || o.mode || '');
                return '<option value="' + o.id + '"' + (String(o.id) === _dspPreviewOrderId ? ' selected' : '') + '>' +
                    _dspEsc(label) + '</option>';
            }).join('');
            sel.addEventListener('change', function () {
                _dspPreviewOrderId = sel.value;
                _dspOrderStore(_dspPreviewOrderId);
                dspRenderPreview();
            });
            dspRenderPreview();
        })
        .catch(function () { /* 清单加载失败：预览走默认最近一单 */ });
}

function _dspPreviewOrderCaption() {
    if (!_dspPreviewOrderId) return '';
    var o = _dspPreviewOrders.filter(function (x) { return String(x.id) === String(_dspPreviewOrderId); })[0];
    if (!o) return '';
    return ' · 预览订单：' + _dspEsc(o.name) + '（' + _dspEsc(o.mode_label || o.mode || '') + '）';
}

function _dspEsc(s) {
    var d = document.createElement('div');
    d.textContent = s == null ? '' : String(s);
    return d.innerHTML;
}

function _dspActive() {
    return (_displaySchemes.schemes || []).filter(function (s) { return s.id === _displayActiveId; })[0] || null;
}

function _dspSecName(key) {
    var sec = (_displaySections || []).filter(function (s) { return s.key === key; })[0];
    return sec ? sec.name : key;
}

function _dspViewName(t) {
    var v = _DSP_VIEWS.filter(function (x) { return x[0] === t; })[0];
    return v ? v[1] : t;
}

// Spec 70 卡 315：左侧字段行的悬停 = 事件委托（不写 inline onmouseenter）。
// 重渲染时整个 edEl 的内容被替换、edEl 本身不变，委托监听绑一次即可；被替换的旧节点
// 不会带任何监听器，也就不会在切视图/折叠后被浏览器「补发」mouseenter 把高亮写回来。
function _dspBindEditorHover(edEl) {
    if (!edEl || edEl.__dspHoverDelegated) return;
    edEl.__dspHoverDelegated = true;
    edEl.addEventListener('mouseover', function (ev) {
        // 重渲染/切视图后浏览器会对新节点补发 mouseover（鼠标没动）——吞掉，等下一次真实鼠标移动
        if (_dspIgnoreHover) { _dspIgnoreHover = false; return; }   // 吞掉紧跟重渲染的那一次合成 mouseover
        var row = ev.target && ev.target.closest ? ev.target.closest('.dsp-field[data-dsp-key]') : null;
        if (row) dspHoverKey(row.getAttribute('data-dsp-key'), 'list');
    });
    edEl.addEventListener('mouseout', function (ev) {
        var to = ev.relatedTarget;
        if (to && to.closest && to.closest('.dsp-field[data-dsp-key]')) return;
        dspHoverKey(null, 'list');
    });
}

function _renderDisplayPanel() {
    if (!_displaySchemes) return;
    var listEl = document.getElementById('display-scheme-list');
    var edEl = document.getElementById('display-scheme-editor');
    var defEl = document.getElementById('display-defaults');
    var tabsEl = document.getElementById('display-preview-tabs');
    if (!listEl || !edEl || !defEl) return;

    var target = _dspPreviewTarget;
    var targetName = _dspViewName(target);
    var sc = _dspActive();

    // 顶部视图条：选「正在设置的页面」
    if (tabsEl) {
        tabsEl.innerHTML = _DSP_VIEWS.map(function (t) {
            return '<button type="button" class="' + (t[0] === target ? 'active' : '') + '" ' +
                'onclick="dspSetViewTarget(\'' + t[0] + '\')">' + t[1] + '</button>';
        }).join('');
    }
    var hintEl = document.getElementById('display-view-hint');
    if (hintEl && sc) {
        // Spec 89（D6）：编辑页 / 新建弹窗是输入表单——输入控件不受方案隐藏（避免提交缺键，Spec 52 §2.2）
        var isEditLike = (target === 'edit' || target === 'modal');
        hintEl.textContent = '「' + targetName + '」当前用方案「' + sc.name + '」——勾选/取消下面字段、或直接点击右侧预览里的行，即可调整这个页面能看到什么'
            + (isEditLike ? '（编辑页 / 新建弹窗的输入字段不会因方案隐藏而消失，避免提交缺键）' : '');
    }

    // 字段表缓存（把「字段 → 标签」记下来，供预览里未映射元素按中文名定位）
    _dspFieldMeta = {};
    _DSP_VIEWS.forEach(function (t) { _dspFieldMeta[t[0]] = {}; });

    // 编辑器
    if (!sc) { edEl.innerHTML = ''; defEl.innerHTML = ''; return; }
    var isViewDefault = (_displaySchemes.defaults || {})[target] === sc.id;
    var html2 = '';
    if (!isViewDefault) {
        html2 += '<div class="dsp-notice">方案「' + _dspEsc(sc.name) + '」目前不是「' + targetName + '」的默认方案。' +
            ' <button type="button" class="btn btn-small btn-secondary" onclick="dspSetDefault(\'' + target + '\',\'' + _dspEsc(sc.id) + '\')">设为' + targetName + '默认</button></div>';
    }
    // 方案名 + 可用于（折叠成一行紧凑信息）
    html2 += '<div class="dsp-row dsp-row-inline"><div class="dsp-label">方案名称</div>' +
        '<input class="dsp-name-input" type="text" value="' + _dspEsc(sc.name) + '" onchange="dspRenameScheme(this.value)"></div>';
    html2 += '<div class="dsp-row dsp-row-inline"><div class="dsp-label">可用于</div><div class="dsp-tags">';
    _DSP_VIEWS.forEach(function (t) {
        var on = (sc.targets || []).indexOf(t[0]) >= 0;
        html2 += '<label class="dsp-tag"><input type="checkbox" ' + (on ? 'checked' : '') +
            ' onchange="dspToggleTarget(\'' + t[0] + '\', this.checked)">' + t[1] + '</label>';
    });
    html2 += '</div></div>';

    // 分区顺序（小折叠条，减少占高）
    html2 += '<details class="dsp-acc"><summary>分区顺序<span class="dsp-acc-sub">上移/下移，调三个分区的先后</span></summary><div class="dsp-field-list">';
    (sc.sec_order || []).forEach(function (k, i) {
        html2 += '<div class="dsp-field"><span class="dsp-name">' + _dspEsc(_dspSecName(k)) + '</span>' +
            '<button type="button" class="dsp-move" title="上移" ' + (i === 0 ? 'disabled' : '') + ' onclick="dspMoveSec(' + i + ',-1)">↑</button>' +
            '<button type="button" class="dsp-move" title="下移" ' + (i === (sc.sec_order.length - 1) ? 'disabled' : '') + ' onclick="dspMoveSec(' + i + ',1)">↓</button></div>';
    });
    html2 += '</div></details>';

    // 每个分区一个可折叠组：组头（勾选/取消本组全部）+ 字段行
    (sc.sec_order || []).forEach(function (sec) {
        var catalog = (_displayCatalog[sec] || []);
        var keys = (sc.fields && sc.fields[sec]) || [];
        var hiddenSec = sc.hidden || [];
        var visibleCount = keys.filter(function (k) { return hiddenSec.indexOf(k) < 0; }).length;
        var collapsed = !!_dspCollapsed[sec];
        html2 += '<div class="dsp-group' + (collapsed ? ' collapsed' : '') + '">' +
            '<div class="dsp-group-head" onclick="dspToggleGroup(\'' + sec + '\')">' +
            '<span class="dsp-chev">' + (collapsed ? '▸' : '▾') + '</span>' +
            '<span class="dsp-group-name">' + _dspEsc(_dspSecName(sec)) + '</span>' +
            '<span class="dsp-acc-sub">' + visibleCount + ' / ' + keys.length + ' 项显示</span>' +
            '<button type="button" class="dsp-linkbtn" onclick="event.stopPropagation();dspShowGroup(\'' + sec + '\', true)">全部显示</button>' +
            '<button type="button" class="dsp-linkbtn" onclick="event.stopPropagation();dspShowGroup(\'' + sec + '\', false)">全部隐藏</button>' +
            '</div><div class="dsp-field-list" style="' + (collapsed ? 'display:none' : '') + '">';
        keys.forEach(function (key, idx) {
            var meta = catalog.filter(function (f) { return f.key === key; })[0] || { key: key, label: key };
            _dspFieldMeta[target][key] = meta.label;
            var isHidden = hiddenSec.indexOf(key) >= 0;
            html2 += '<div class="dsp-field' + (isHidden ? ' hidden-f' : '') + '" data-dsp-key="' + _dspEsc(key) + '" ' +
                '>' +
                '<label class="dsp-field-ck"><input type="checkbox" ' + (isHidden ? '' : 'checked') +
                ' onchange="dspToggleField(\'' + sec + '\',\'' + _dspEsc(key) + '\',this.checked)">' +
                '<span class="dsp-name">' + _dspEsc(meta.label) + '</span></label>' +
                '<button type="button" class="dsp-move" title="上移" ' + (idx === 0 ? 'disabled' : '') + ' onclick="dspMoveField(\'' + sec + '\',' + idx + ',-1)">↑</button>' +
                '<button type="button" class="dsp-move" title="下移" ' + (idx === keys.length - 1 ? 'disabled' : '') + ' onclick="dspMoveField(\'' + sec + '\',' + idx + ',1)">↓</button>' +
                '</div>';
        });
        html2 += '</div></div>';
    });
    edEl.innerHTML = html2;
    _dspBindEditorHover(edEl);
    // 重渲染后浏览器会对新节点补发一次合成 mouseover；只吞「紧跟重渲染这一次事件」，
    // 之后立刻恢复，保证用户真实移动鼠标能正常触发悬停联动。
    _dspIgnoreHover = true;
    if (!_dspIgnoreHoverTimer) {
        _dspIgnoreHoverTimer = setTimeout(function () { _dspIgnoreHover = false; _dspIgnoreHoverTimer = null; }, 60);
    }

    // 方案库（右栏）：列表 + 新建
    var html = '<div class="dsp-side-title">方案库</div>';
    _displaySchemes.schemes.forEach(function (s) {
        var isDef = (_displaySchemes.defaults || {})[target] === s.id;
        html += '<div class="display-scheme-item' + (s.id === _displayActiveId ? ' active' : '') + '" ' +
            'onclick="dspSelectScheme(\'' + _dspEsc(s.id) + '\')">' +
            '<span class="dsp-scheme-name">' + _dspEsc(s.name) + '</span>' +
            (isDef ? '<span class="dsp-def-tag" title="' + targetName + '的默认方案">默认</span>' : '') +
            '<button type="button" class="dsp-del" title="删除方案" onclick="event.stopPropagation();dspDeleteScheme(\'' + _dspEsc(s.id) + '\')">×</button>' +
            '</div>';
    });
    html += '<div class="display-scheme-actions">' +
        '<button type="button" class="btn btn-small btn-secondary" onclick="dspNewScheme()">新建方案</button>' +
        '</div>';
    listEl.innerHTML = html;

    // 四处默认
    var html3 = '<div class="dsp-label" style="width:100%;">四处默认方案</div>';
    _DSP_VIEWS.forEach(function (t) {
        var cur = (_displaySchemes.defaults || {})[t[0]] || '';
        html3 += '<label>' + t[1] + ' <select onchange="dspSetDefault(\'' + t[0] + '\', this.value)">';
        var opts = '';
        _displaySchemes.schemes.forEach(function (s) {
            var ok = !s.targets || !s.targets.length || s.targets.indexOf(t[0]) >= 0;
            if (!ok) return;
            opts += '<option value="' + _dspEsc(s.id) + '"' + (s.id === cur ? ' selected' : '') + '>' + _dspEsc(s.name) + '</option>';
        });
        html3 += opts + '</select></label>';
    });
    defEl.innerHTML = html3;

    dspRenderPreview();
}

/* ── 预览：真实模板 1:1 渲染（iframe srcdoc）+ 双向联动 ─────────────────── */
var _dspPreviewTimer = null;
var _dspPreviewSeq = 0;

function dspRenderPreview() {
    var bodyEl = document.getElementById('display-preview');
    if (!bodyEl) return;
    var sc = _dspActive();
    if (!sc) { bodyEl.innerHTML = ''; return; }

    var target = _dspPreviewTarget;
    var targetName = _dspViewName(target);

    var frame = bodyEl.querySelector('iframe.dsp-preview-frame');
    if (!frame) {
        bodyEl.innerHTML = '<div class="dsp-preview-caption" data-dsp-caption></div>' +
            '<iframe class="dsp-preview-frame" title="显示方案预览" loading="lazy"></iframe>';
        frame = bodyEl.querySelector('iframe.dsp-preview-frame');
        frame.addEventListener('load', function () { _dspPreviewOnLoad(frame); });
    }
    var capEl = bodyEl.querySelector('[data-dsp-caption]');
    var isViewDefault = (_displaySchemes.defaults || {})[target] === sc.id;
    var cap = '预览「' + targetName + '」· 方案「' + _dspEsc(sc.name) + '」' +
        (isViewDefault ? '（此页默认）' : '（非此页默认）') +
        _dspPreviewOrderCaption();
    var hint = '<span class="dsp-preview-hint">点预览里的字段行 = 显示/隐藏</span>';
    if (capEl) capEl.innerHTML = cap + hint;

    clearTimeout(_dspPreviewTimer);
    _dspPreviewTimer = setTimeout(function () {
        var seq = ++_dspPreviewSeq;
        var url = '/settings/display-preview?target=' + encodeURIComponent(target) +
            '&scheme=' + encodeURIComponent(JSON.stringify(sc)) +
            (_dspPreviewOrderId ? '&order_id=' + encodeURIComponent(_dspPreviewOrderId) : '');
        fetch(url, { headers: { 'X-Requested-With': 'fetch' } })
            .then(function (r) { return r.text(); })
            .then(function (html) {
                if (seq !== _dspPreviewSeq) return;
                frame.srcdoc = html;
            })
            .catch(function () {
                if (capEl) capEl.innerHTML = cap + ' <span style="color:var(--color-danger);">（预览加载失败）</span>';
            });
    }, 100);
}

// 分区组折叠 / 整组显示隐藏（Spec 70 卡 315 改版：三栏压缩）
function dspToggleGroup(sec) { _dspCollapsed[sec] = !_dspCollapsed[sec]; _renderDisplayPanel(); _syncDisplayHiddenInput(); }
function dspShowGroup(sec, on) {
    var sc = _dspActive(); if (!sc) return;
    sc.hidden = sc.hidden || [];
    var keys = (sc.fields && sc.fields[sec]) || [];
    if (on) {
        sc.hidden = sc.hidden.filter(function (k) { return keys.indexOf(k) < 0; });
    } else {
        keys.forEach(function (k) { if (sc.hidden.indexOf(k) < 0) sc.hidden.push(k); });
    }
    _renderDisplayPanel();
    _syncDisplayHiddenInput();
}

// 预览 iframe 加载后：① 给字段元素打 data-dsp-key；② 捆绑点击=切换显隐、悬停=联动高亮；③ 高度自适应
// 幂等：srcdoc 重设后旧 doc 作废，新 doc 需重新打标/捆绑（用 window 上的标记守卫，避免同一 doc 重复绑监听）
function _dspPreviewOnLoad(frame) {
    try {
        var doc = frame.contentDocument;
        if (!doc || !doc.body) return;
        var win = frame.contentWindow;
        if (win && win.__dspBound) return;          // 同一 iframe 文档已初始化过
        if (win) win.__dspBound = true;
        _dspPreviewAnnotate(doc);
        _dspPreviewBind(doc, frame);
        _dspPreviewAutoHeight(frame);
    } catch (e) { /* 尚未就绪时忽略 */ }
}

function _dspPreviewKeyFromLabel(text) {
    var t = (text || '').replace(/\s+/g, ' ').trim();
    if (_DSP_LABEL_TO_KEY[t]) return _DSP_LABEL_TO_KEY[t];
    // "手续费 (%)" / "定金 (¥)" 等带单位的标签
    var base = t.replace(/\s*\(.*?\)\s*$/, '').trim();
    return _DSP_LABEL_TO_KEY[base] || null;
}

function _dspPreviewAnnotate(doc) {
    // 1) kv-row：按 .kv-key 文字映射
    doc.querySelectorAll('.wf .kv-row').forEach(function (row) {
        var k = row.querySelector('.kv-key');
        if (!k) return;
        var key = _dspPreviewKeyFromLabel(k.textContent);
        if (key) row.setAttribute('data-dsp-key', key);
    });
    // 2) 表单 field/form-group：按控件 name 映射
    doc.querySelectorAll('.wf [name]').forEach(function (inp) {
        var nm = inp.getAttribute('name');
        var key = _DSP_NAME_TO_KEY[nm];
        if (!key) return;
        var box = inp.closest('.form-group, .field');
        if (box) box.setAttribute('data-dsp-key', key);
    });
    // 3) 区块：备注 / 作品图片 / 收款约定 / 收款流水 / 费用调整 / 阶段时间轴
    doc.querySelectorAll('.wf .subsection').forEach(function (sub) {
        var h = sub.querySelector('h3');
        if (!h) return;
        var key = _dspPreviewKeyFromLabel(h.textContent);
        if (key) sub.setAttribute('data-dsp-key', key);
    });
    // Spec 88：三块按 [data-payment-card] 定位（详情页无前缀 / 弹窗预览 ed- / 整页 pe- 都命中；不再依赖 id）。
    // 预览里同屏可能有多份（详情页卡 + 弹窗预览卡）→ 全量打标，不能只取第一个。
    // 注意：预览 edit 目标里三块都在 data-display-view-only 的 .subsection 里，第 3) 段「按标题映射」
    // 已把外层 subsection 打了同一个 data-dsp-key（plans/payments/adjust）→ 必须**覆盖**同一元素的
    // data-dsp-key 并补 data-dsp-block（而非只打最内层卡），否则点击/悬停命中外层块、内层卡没有 key。
    doc.querySelectorAll('[data-payment-card]').forEach(function (el) {
        var kind = el.getAttribute('data-payment-card');
        var key = kind === 'fee' ? 'adjust' : kind;
        if (key !== 'plans' && key !== 'payments' && key !== 'adjust') return;
        // 外层包裹（弹窗里流水在 details 内、约定/费用在 .subsection 内）：一并打 block 标记
        var outer = el.closest('.subsection, details.pay-detail-collapse, details.fee-details');
        if (outer && outer !== el) {
            outer.setAttribute('data-dsp-key', key);
            outer.setAttribute('data-dsp-block', '1');
        }
        el.setAttribute('data-dsp-key', key);
        el.setAttribute('data-dsp-block', '1');
    });
    // 3b) 按当前方案字段表的中文名兜底（表里没有的特殊行，如 平台收入/预估偏差/单笔时薪）
    var meta = _dspFieldMeta && _dspFieldMeta[_dspPreviewTarget];
    if (meta) {
        doc.querySelectorAll('.wf .kv-row').forEach(function (row) {
            if (row.getAttribute('data-dsp-key')) return;
            var k = row.querySelector('.kv-key');
            if (!k) return;
            var label = (k.textContent || '').replace(/\s+/g, ' ').trim();
            var found = null;
            Object.keys(meta).forEach(function (key) {
                if (meta[key] === label) found = key;
            });
            if (found) row.setAttribute('data-dsp-key', found);
        });
        // 表单里带字段标签的行：.field 里 .field-label / label 文字
        doc.querySelectorAll('.wf .field, .wf .form-group').forEach(function (box) {
            if (box.getAttribute('data-dsp-key')) return;
            var lb = box.querySelector('.field-label, label');
            if (!lb) return;
            var label = (lb.textContent || '').replace(/\s+/g, ' ').trim().replace(/\s*\(.*?\)\s*$/, '');
            var found = null;
            Object.keys(meta).forEach(function (key) { if (meta[key] === label) found = key; });
            if (found) box.setAttribute('data-dsp-key', found);
        });
    }
}

function _dspPreviewBind(doc, frame) {
    // 1) 字段行/字段块：悬停 → 通知父页（只亮左侧对应行）；点击 = 切换显隐
    doc.querySelectorAll('.wf [data-dsp-key]').forEach(function (el) {
        var key = el.getAttribute('data-dsp-key');
        el.classList.add('dsp-keyable');
        // 预览内悬停 → 通知父页高亮左侧字段行（父页只高亮左侧，不会清预览自己）
        el.addEventListener('mouseenter', function () { try { window.parent.dspHoverKey(key, 'preview'); } catch (e) {} });
        el.addEventListener('mouseleave', function () { try { window.parent.dspHoverKey(null, 'preview'); } catch (e) {} });
        el.addEventListener('click', function (ev) {
            // 区块内点到字段行时让内层自己响应，不折叠整块
            var t = ev.target;
            if (el.hasAttribute('data-dsp-block')) {
                var inner = t && t.closest ? t.closest('[data-dsp-key]') : null;
                if (inner && inner !== el) return;
            }
            ev.preventDefault();
            ev.stopPropagation();
            dspPreviewToggle(key);
        }, true);
    });
}

function _dspPreviewAutoHeight(frame) {
    try {
        var doc = frame.contentDocument;
        if (!doc || !doc.body) return;
        var h = Math.max(300, doc.documentElement.scrollHeight + 8);
        frame.style.height = h + 'px';
    } catch (e) { /* 忽略 */ }
}

// 悬停联动：key 为字段键，source 标来源（'list' 左侧 / 'preview' 预览 / undefined 兼容旧调用）。
// 规则：左侧触发 → 只高亮预览里的对应行；预览触发 → 只高亮左侧对应字段行。
// 只操作「另一侧」的 class，避免自己清掉自己刚加的描边。
function _dspSetPreviewHover(key) {
    var frame = document.querySelector('#display-preview iframe.dsp-preview-frame');
    if (!frame) return;
    try {
        // 预览薄页内有 window.dspHoverKey(key)（同源 iframe，父页可直接调）
        if (frame.contentWindow && frame.contentWindow.dspHoverKey) frame.contentWindow.dspHoverKey(key);
    } catch (e) { /* 预览尚未就绪 */ }
}

function dspHoverKey(key, source) {
    if (_dspHoverOff) return;
    var preview = document.querySelector('#panel-display');
    if (!preview) return;
    // 无论哪一侧触发，都先清掉上一轮的 .dsp-hover（两侧各自重新设置本次命中的）：
    //   - 左侧清理只动左侧 .dsp-field.dsp-hover
    //   - 预览清理走 _dspSetPreviewHover（预览内 window.dspHoverKey）
    var fromList = source === 'list';
    var fromPreview = source === 'preview';
    if (fromPreview) {
        // 预览触发：清左侧旧的高亮，再高亮左侧对应字段行（预览自己由薄页负责，这里不碰）
        Array.prototype.forEach.call(preview.querySelectorAll('.dsp-field.dsp-hover'), function (el) { el.classList.remove('dsp-hover'); });
    }
    if (!key) {
        if (fromList || !source) _dspSetPreviewHover(null);
        if (fromPreview) Array.prototype.forEach.call(preview.querySelectorAll('.dsp-field.dsp-hover'), function (el) { el.classList.remove('dsp-hover'); });
        return;
    }
    if (fromList) {
        // 左侧悬停：确保左侧那一行是亮着的（悬停在本行），预览侧由 _dspSetPreviewHover 描边
        Array.prototype.forEach.call(preview.querySelectorAll('.dsp-field.dsp-hover'), function (el) { el.classList.remove('dsp-hover'); });
        Array.prototype.forEach.call(preview.querySelectorAll('.dsp-field[data-dsp-key="' + key + '"]'), function (el) { el.classList.add('dsp-hover'); });
        _dspSetPreviewHover(key);
    } else if (!fromPreview) {
        // 无 source 兼容旧调用：两侧都亮
        Array.prototype.forEach.call(preview.querySelectorAll('.dsp-field.dsp-hover'), function (el) { el.classList.remove('dsp-hover'); });
        Array.prototype.forEach.call(preview.querySelectorAll('.dsp-field[data-dsp-key="' + key + '"]'), function (el) { el.classList.add('dsp-hover'); });
        _dspSetPreviewHover(key);
    } else {
        // 预览触发：高亮左侧对应字段行；但只在「当前方案字段表里确实有这个 key」时亮（切视图后旧视图的 key 不亮）
        var known = _dspFieldMeta && _dspFieldMeta[_dspPreviewTarget];
        if (known && Object.prototype.hasOwnProperty.call(known, key)) {
            Array.prototype.forEach.call(preview.querySelectorAll('.dsp-field[data-dsp-key="' + key + '"]'), function (el) { el.classList.add('dsp-hover'); });
        }
    }
}

// 预览里点某个字段 → 切换当前方案该字段的显隐（与左侧勾选等价）
function dspPreviewToggle(key) {
    var sc = _dspActive(); if (!sc) return;
    var hidden = sc.hidden || (sc.hidden = []);
    var i = hidden.indexOf(key);
    if (i >= 0) hidden.splice(i, 1); else hidden.push(key);
    _renderDisplayPanel();
    _syncDisplayHiddenInput();
}

// 选「正在设置的页面」：预览切换视图 + 自动把编辑方案切到该页默认方案
function dspSetViewTarget(t) {
    if (t !== 'detail' && t !== 'edit' && t !== 'modal' && t !== 'quick') return;
    _dspPreviewTarget = t;
    var d = (_displaySchemes.defaults || {})[t];
    if (d && _displaySchemes.schemes.some(function (s) { return s.id === d; })) _displayActiveId = d;
    // 切视图：清掉两侧旧高亮，再重渲染（左侧字段行是委托绑定，旧节点不会回写）
    dspHoverKey(null, 'list');
    Array.prototype.forEach.call(document.querySelectorAll('#panel-display .dsp-field.dsp-hover'), function (el) { el.classList.remove('dsp-hover'); });
    _renderDisplayPanel();
}

function dspSetPreviewTarget(t) {
    // 兼容旧调用（测试/外部）：等价于 dspSetViewTarget
    dspSetViewTarget(t);
}

function _syncDisplayHiddenInput() {
    var inp = document.getElementById('display-schemes-input');
    if (inp && _displaySchemes) inp.value = JSON.stringify(_displaySchemes);
}

function dspSelectScheme(id) { _displayActiveId = id; _renderDisplayPanel(); _syncDisplayHiddenInput(); }

function dspNewScheme() {
    var base = _dspActive();
    var n = 1, id;
    do { id = 'scheme-' + n++; } while ((_displaySchemes.schemes || []).some(function (s) { return s.id === id; }));
    var copy = JSON.parse(JSON.stringify(base || {
        targets: ['detail', 'edit', 'modal', 'quick'], sec_order: ['accept', 'work', 'pay'], fields: {}, hidden: []
    }));
    copy.id = id;
    copy.name = '新方案 ' + n;
    _displaySchemes.schemes.push(copy);
    _displayActiveId = id;
    _renderDisplayPanel();
    _syncDisplayHiddenInput();
}

function dspRenameScheme(name) {
    var sc = _dspActive(); if (!sc) return;
    sc.name = (name || '').trim() || sc.id;
    _renderDisplayPanel();
    _syncDisplayHiddenInput();
}

function dspDeleteScheme(id) {
    var arr = _displaySchemes.schemes || [];
    if (arr.length <= 1) { showToast('至少保留一个显示方案', 'info'); return; }
    var idx = arr.findIndex(function (s) { return s.id === id; });
    if (idx < 0) return;
    arr.splice(idx, 1);
    Object.keys(_displaySchemes.defaults || {}).forEach(function (t) {
        if (_displaySchemes.defaults[t] === id) _displaySchemes.defaults[t] = arr[0] ? arr[0].id : '';
    });
    if (_displayActiveId === id) _displayActiveId = arr[0] ? arr[0].id : null;
    _renderDisplayPanel();
    _syncDisplayHiddenInput();
}

function dspToggleTarget(t, on) {
    var sc = _dspActive(); if (!sc) return;
    sc.targets = sc.targets || [];
    var i = sc.targets.indexOf(t);
    if (on && i < 0) sc.targets.push(t);
    if (!on && i >= 0) sc.targets.splice(i, 1);
    _renderDisplayPanel();
    _syncDisplayHiddenInput();
}

function dspMoveSec(i, dir) {
    var sc = _dspActive(); if (!sc) return;
    var j = i + dir;
    if (j < 0 || j >= sc.sec_order.length) return;
    var tmp = sc.sec_order[i]; sc.sec_order[i] = sc.sec_order[j]; sc.sec_order[j] = tmp;
    _renderDisplayPanel();
    _syncDisplayHiddenInput();
}

function dspMoveField(sec, i, dir) {
    var sc = _dspActive(); if (!sc || !sc.fields || !sc.fields[sec]) return;
    var j = i + dir;
    if (j < 0 || j >= sc.fields[sec].length) return;
    var tmp = sc.fields[sec][i]; sc.fields[sec][i] = sc.fields[sec][j]; sc.fields[sec][j] = tmp;
    _renderDisplayPanel();
    _syncDisplayHiddenInput();
}

function dspToggleField(sec, key, on) {
    var sc = _dspActive(); if (!sc) return;
    sc.hidden = sc.hidden || [];
    var i = sc.hidden.indexOf(key);
    if (on && i >= 0) sc.hidden.splice(i, 1);
    if (!on && i < 0) sc.hidden.push(key);
    _renderDisplayPanel();
    _syncDisplayHiddenInput();
}

function dspSetDefault(t, id) {
    _displaySchemes.defaults = _displaySchemes.defaults || {};
    _displaySchemes.defaults[t] = id;
    _renderDisplayPanel();
    _syncDisplayHiddenInput();
}

// Spec 92：AI 助手页签「测试连接」——POST /api/orders/ai-fill/test
function aiTestConnection() {
    var result = document.getElementById('ai-test-result');
    var btn = document.getElementById('ai-test');
    if (!result) return;
    if (btn) { btn.disabled = true; }
    result.textContent = '请求中…';
    result.style.color = 'var(--color-text-secondary)';
    fetch('/api/orders/ai-fill/test', { method: 'POST' })
        .then(function (r) { return r.json(); })
        .then(function (d) {
            if (btn) btn.disabled = false;
            if (d && d.success) {
                result.textContent = d.message || '连接成功';
                result.style.color = 'var(--color-success)';
            } else {
                result.textContent = (d && d.error) || '连接失败';
                result.style.color = 'var(--color-danger)';
            }
        })
        .catch(function () {
            if (btn) btn.disabled = false;
            result.textContent = '连接失败：请检查接口地址和密钥';
            result.style.color = 'var(--color-danger)';
        });
}
