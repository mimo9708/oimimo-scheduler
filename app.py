"""排单工具 — V2 开发版"""

from datetime import date, datetime, timedelta
from flask import Flask, render_template, request, redirect, url_for, jsonify, send_from_directory, send_file, make_response
from flask_cors import CORS
import io
import csv
import os
import re
import sys
import signal
import logging
import shutil
import glob
import hashlib
import tempfile
import uuid
import json
import time
import threading
import atexit
import secrets
import socket as _socket
import subprocess
import urllib.request
import urllib.error
from contextlib import contextmanager
from urllib.parse import urlparse, quote
import db
from services import finance  # Spec 45（A03-1）：金额公式唯一事实源（经 db import 已 init）
from services import import_csv as _import_csv  # Spec 53 卡 241：CSV 导入纯逻辑层（零 import db）
from services import duplicates as _duplicates  # Spec 68 卡 289：重复判定纯模块（零 import db）
from services import order_fill as _order_fill  # Spec 92：智能填写解析（本地规则 + 云端结果规整）
from werkzeug.datastructures import FileStorage
from models import (
    OrderCreate, OrderUpdate, CustomerCreate, CustomerUpdate,
    ReplyTemplateIn, PricelistItemIn, ReceiptDraftIn, ReceiptStyleIn,
                       ReceiptMultPresetIn, PaymentRecord, PaymentPlanIn,
)
from image_processor import (
    process_uploaded_file, process_uploaded_file_multi, save_without_pillow,
    process_tool_image, ALLOWED_EXTS, MAX_UPLOAD_SIZE, HARD_UPLOAD_SIZE, decode_image_bytes,
)

logger = logging.getLogger(__name__)
# 动态选择列表从 db.get_choices() 读取（替代硬编码常量）
from pydantic import ValidationError


def _resource_dir() -> str:
    """只读资源目录（templates/static）：PyInstaller 冻结时为 _MEIPASS；开发时为 app.py 所在目录。"""
    return sys._MEIPASS if getattr(sys, 'frozen', False) else os.path.dirname(os.path.abspath(__file__))


app = Flask(__name__,
            template_folder=os.path.join(_resource_dir(), 'templates'),
            static_folder=os.path.join(_resource_dir(), 'static'))

# P19-F7 CORS 收敛：不再 origins="*"，仅白名单——本机页面（任意端口）+ 米画师插件宿主页面 + 插件扩展来源。
# supports_credentials 保持 False：本地单用户工具无凭据场景，浏览器不会附带 cookie 跨域。
_CORS_ORIGINS = [
    re.compile(r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$"),
    re.compile(r"^https://(www\.)?mihuashi\.com$"),
    re.compile(r"^chrome-extension://[a-z]+$"),
    re.compile(r"^moz-extension://[a-z0-9-]+$"),
]
CORS(app, resources={r"/api/*": {"origins": _CORS_ORIGINS}}, supports_credentials=False)


# P19-F7 来源校验白名单（与 CORS 清单同源语义）
_LOCAL_ORIGIN_HOSTS = {'127.0.0.1', 'localhost'}
_PLUGIN_ORIGIN_HOSTS = {'mihuashi.com', 'www.mihuashi.com'}  # 插件内容脚本宿主页面


def _is_local_origin() -> bool:
    """P19-F7 来源校验：仅放行本机页面与浏览器插件来源。

    规则（按第一个非空 Origin/Referer 判定）：
    - chrome-extension:// / moz-extension:// 前缀（米画师插件扩展页面）→ 放行；
    - host ∈ {127.0.0.1, localhost}（任意端口）→ 放行；
    - host ∈ 插件宿主（mihuashi.com，内容脚本页面直接 fetch 场景）→ 放行；
    - Origin/Referer 两头都缺失 → 放行（浏览器跨站请求必带其一，缺失即同源导航/本机脚本/命令行工具，本地单用户定位下可接受）；
    - 其余任意外站来源 → False（403）。
    """
    for header_val in (request.headers.get('Origin', ''), request.headers.get('Referer', '')):
        if not header_val:
            continue
        if header_val.startswith(('chrome-extension://', 'moz-extension://')):
            return True
        host = urlparse(header_val).hostname or ''
        return host in _LOCAL_ORIGIN_HOSTS or host in _PLUGIN_ORIGIN_HOSTS
    return True
app.config['VERSION'] = 'V2'

# 订单导出目录（与 exe 同级、持久化；开发时为 app.py 同级）
EXPORT_DIR = os.path.join(db.data_dir(), 'exports')

# 图片上传目录（与 orders.db 同级、持久化）
UPLOAD_DIR = os.path.join(db.data_dir(), 'uploads')
UPLOAD_ORDERS_DIR = os.path.join(UPLOAD_DIR, 'orders')
UPLOAD_PRICELIST_DIR = os.path.join(UPLOAD_DIR, 'pricelist')  # Spec 22（003 价目表例图）
UPLOAD_RECEIPT_DIR = os.path.join(UPLOAD_DIR, 'receipt')  # Spec 23（小票主图/背景）


# ═══════════════════════════════════════════════════════════
# Jinja 自定义过滤器
# ═══════════════════════════════════════════════════════════

# #41 当前应用版本（发版时与上传版 CHANGELOG/installer.iss/git tag 保持一致）
APP_VERSION = '1.5.1'  # 阶段 0 升版（迭代总计划 v1 · D14）；1.5.1 = 阶段 0-5 单批次发布版本（D22）
# #41 上传版 GitHub 仓库（前端直连其 Releases API 检测新版本）
GITHUB_REPO = 'mimo9708/oimimo-scheduler'


def _compute_static_gen() -> str:
    """Spec 87 fix：静态资源缓存破版本号 = static/ 下 js/css 最新 mtime 的短 hash。
    改动 JS/CSS 后自动变化，浏览器不会吃旧缓存；启动后改文件需重启服务才生效。"""
    import hashlib
    import glob
    base_dir = os.path.join(_resource_dir(), 'static')
    latest = 0.0
    for pat in ('*.css', '*.js', 'js/*.js'):
        for fp in glob.glob(os.path.join(base_dir, pat)):
            try:
                latest = max(latest, os.path.getmtime(fp))
            except OSError:
                pass
    return hashlib.md5(str(latest).encode()).hexdigest()[:8]


_STATIC_GEN = _compute_static_gen()

# Spec 33 卡 161：五份映射收敛为一份（§5.6）
# stage_class 改走 enum_code_or_raw，删 STAGE_CLASS_MAP / STAGE_LABEL_TO_SLUG

@app.template_filter('stage_class')
def stage_class(stage_name):
    """将阶段值转为 CSS class 名（code 空间 → stage-xxx）"""
    code = db.enum_code_or_raw('stage', stage_name)
    return 'stage-' + code.replace('_', '-')


# ── Spec 33 卡 161：6 过滤器 + 8 Jinja 测试 ──

@app.template_filter('stage_label')
def stage_label(v):
    """阶段显示名：系统阶段走 CODE_TO_LABEL；自定义 stg_NNN code 回退查 choice_items
    中文名（Spec 56 D24：中文只做前端显示）。未知非 stg 值原样透传，绝不抛错。"""
    lbl = db.enum_label('stage', v)
    if lbl == v and isinstance(v, str) and v.startswith('stg_'):
        custom = db.choice_label('stage', v)
        if custom != v:
            return custom
    return lbl

@app.template_filter('ddl_label')
def ddl_label(v):
    return db.enum_label('ddl', v)

@app.template_filter('payment_label')
def payment_label(v):
    return db.enum_label('payment', v)

@app.template_filter('source_label')
def source_label(v):
    return db.choice_label('source', v) if v else v

@app.template_filter('commission_label')
def commission_label(v):
    return db.choice_label('commission_type', v) if v else v

@app.template_filter('enum_label')
def enum_label_filter(v, kind='stage'):
    return db.enum_label(kind, v)


@app.template_filter('stage_code')
def stage_code_filter(v):
    """归一化阶段值到 code（兼容中文旧值与 code 新值）。"""
    return db.enum_code_or_raw('stage', v)


@app.template_filter('fee_rule_desc')
def _fee_rule_desc(v):
    """Spec 57：来源的手续费规则文案（如「按到手额计费 · 向下取整到元」）。

    **缺省规则返回空串** —— 绝大多数来源沿用「总额 + 两位小数」，界面不展示以免打扰；
    只有配置了特殊规则（如米画师）的才显示计算依据，便于对账时核对口径。
    """
    try:
        fbase, fround = db.get_fee_rule_for_source(v)
    except Exception:
        return ''
    if (fbase, fround) == (db.FEE_BASE_GROSS, db.FEE_ROUNDING_CENT2):
        return ''
    # Spec 82：阶梯费率 → 画加新规文案（fee_rule_text 识别 tier）
    return db.fee_rule_text(fbase, fround)


@app.template_test('done_stage')
def _test_done_stage(v):
    return db.is_done_stage(v)

@app.template_test('refund_stage')
def _test_refund_stage(v):
    return db.is_refund_stage(v)

@app.template_test('overdue_ddl')
def _test_overdue_ddl(v):
    return db.is_overdue_ddl(v)

@app.template_test('due_ddl')
def _test_due_ddl(v):
    return db.enum_code_or_raw('ddl', v) == 'due'


@app.template_filter('price_fmt')
def price_fmt(price):
    """Spec 22（003）价格展示：¥ + 去尾零；0/空/非法 → 「面议」。"""
    try:
        p = float(price)
    except (TypeError, ValueError):
        return '面议'
    if p <= 0:
        return '面议'
    return '¥' + ('%.2f' % p).rstrip('0').rstrip('.')


@app.template_filter('price_range_fmt')
def price_range_fmt(item):
    """价目表价格展示（2026-08-12 UX 改造）：上限 > 起价 → 区间 ¥350–500；否则单价/面议。"""
    item = item or {}
    try:
        p = float(item.get('price') or 0)
    except (TypeError, ValueError):
        p = 0
    try:
        pmax = item.get('price_max')
        pmax = float(pmax) if pmax is not None else None
    except (TypeError, ValueError):
        pmax = None
    if p > 0 and pmax and pmax > p:
        return price_fmt(p) + '–' + price_fmt(pmax).lstrip('¥')
    return price_fmt(p)


def _iso_or_none(s):
    """P19-F6：ISO 日期字符串 → date；空/非法 → None（调用方决定容错或 400）。"""
    if not s:
        return None
    try:
        return date.fromisoformat(str(s).strip()[:10])
    except (TypeError, ValueError):
        return None


def _reject_bad_range(start_date, end_date):
    """P19-F6：from/to 查询参数非空但非 ISO 日期 → True（路由应返回 400）。"""
    return bool((start_date and not _iso_or_none(start_date)) or (end_date and not _iso_or_none(end_date)))


def _stats_range_args():
    """审计 R2-3：dashboard / api_stats 共用的 from/to 解析。返回 (start_date, end_date, preset)。"""
    start_date = request.args.get('from', '')
    end_date = request.args.get('to', '')
    preset = request.args.get('preset') or ('custom' if (start_date or end_date) else 'month')
    return start_date, end_date, preset


def _safe_int(value, default, min_val=1):
    """#40 P2：查询参数安全转 int，非法/超界回退默认值（防 ?page=abc 直接 500）。"""
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default
    return result if result >= min_val else default


_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def _safe_date(value):
    """Spec 50（卡 232）：日期筛选参数格式门槛；非法/空 → None（忽略该维，不 500）。"""
    if value and _DATE_RE.match(str(value)):
        return str(value)
    return None


@app.template_filter('render_notes')
def render_notes(text):
    """将备注中的图片 URL 渲染为可点击缩略图

    P19-F6 安全：URL 经 HTML 属性转义后仅放 src，onclick 改 window.open(this.src)，
    消除 URL 引号逃逸 onclick 属性的注入面。
    #40 P1 安全：正文先整段 html.escape 再解析图片标记，封堵存储型 XSS
    （模板侧 |safe 输出，此前正文未转义）；图片正则要求 https?:// 前缀，
    天然排除 javascript: 伪协议。换行由模板容器 white-space:pre-wrap 处理。
    """
    import html
    import re
    if not text:
        return text
    # 匹配图片 URL（常见格式）
    img_pattern = re.compile(
        r'(https?://\S+\.(?:png|jpg|jpeg|gif|webp|bmp)(?:\?\S*)?)',
        re.IGNORECASE
    )
    # 匹配 Markdown 图片语法 ![](url)
    md_img_pattern = re.compile(r'!\[.*?\]\((https?://\S+)\)')

    # 先整段转义，后续替换均基于已转义文本（URL 内的 & 已变 &amp;，
    # 放入 src 属性合法，浏览器会解码回原值）
    result = html.escape(text, quote=True)

    # 先处理 Markdown 图片
    def md_replace(m):
        url = m.group(1)  # 已随整段转义，不重复 escape 避免双重转义
        return f'<img src="{url}" class="notes-img" loading="lazy" onclick="window.open(this.src)" title="点击查看原图">'
    result = md_img_pattern.sub(md_replace, result)

    # 再处理裸 URL（跳过已处理的和已在 <img> 标签中的）
    def url_replace(m):
        url = m.group(1)  # 已随整段转义
        return f'<br><img src="{url}" class="notes-img" loading="lazy" onclick="window.open(this.src)" title="点击查看原图"><br>'
    # 简化：只在非 img 标签内替换
    lines = result.split('\n')
    new_lines = []
    for line in lines:
        if '<img' not in line:
            line = img_pattern.sub(url_replace, line)
        new_lines.append(line)
    result = '\n'.join(new_lines)

    return result


# ═══════════════════════════════════════════════════════════
# 全局上下文 — 侧边栏需要的常量
# ═══════════════════════════════════════════════════════════

# ── P16j 主题定制：自定义 CSS 导入并存为预设 ──
# 存储：settings KV 中 custom_themes = JSON 列表 [{id,name,css}]；active_custom_theme = 激活的自定义主题 id
MAX_THEME_CSS_LEN = 20000
_FORBIDDEN_CSS_TOKENS = ('<', '>', 'javascript:', 'expression(', '@import', 'behavior:', 'url(javascript')


def _load_custom_themes(settings: dict) -> list:
    """从 settings 解析自定义主题列表（JSON），失败返回空列表"""
    raw = settings.get('custom_themes')
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            # 只保留结构合法的条目
            return [t for t in data if isinstance(t, dict) and t.get('id') and 'css' in t]
    except Exception:
        pass
    return []


def _sanitize_theme_css(css: str):
    """校验导入的主题 CSS。返回 (cleaned_css, error)：只接受纯 CSS、限制大小、剔除脚本/注入。"""
    if css is None:
        return '', 'CSS 内容为空'
    css = css.strip()
    if not css:
        return '', 'CSS 内容为空'
    if len(css) > MAX_THEME_CSS_LEN:
        return '', f'CSS 内容过长（上限 {MAX_THEME_CSS_LEN} 字符）'
    lowered = css.lower()
    for token in _FORBIDDEN_CSS_TOKENS:
        if token in lowered:
            return '', f'包含非法内容：{token}（仅接受纯 CSS）'
    return css, None


# Spec 32 D1：深色主题判定阈值（theme_bg 相对亮度低于此值判深）
_DARK_LUMINANCE_THRESHOLD = 0.35


def _relative_luminance(color_hex):
    """hex 色（#rgb/#rrggbb）→ WCAG 相对亮度（0-1）；解析失败返回 None。

    与 db._contrast_text_color 同口径（gamma 2.2 近似）。Spec 32 D1。
    """
    try:
        h = (color_hex or '').strip().lstrip('#')
        if len(h) == 3:
            h = ''.join(c * 2 for c in h)
        if len(h) != 6:
            return None
        r, g, b = int(h[:2], 16) / 255, int(h[2:4], 16) / 255, int(h[4:6], 16) / 255
        return 0.2126 * r ** 2.2 + 0.7152 * g ** 2.2 + 0.0722 * b ** 2.2
    except (ValueError, TypeError, AttributeError):
        return None


def _is_dark_theme(settings: dict) -> bool:
    """由 theme_bg 亮度自动判定深色主题；缺键/非法值 → 浅色。Spec 32 D1。"""
    lum = _relative_luminance(settings.get('theme_bg'))
    return lum is not None and lum < _DARK_LUMINANCE_THRESHOLD


def _build_theme_css(settings: dict) -> str:
    """将设置转为 CSS 变量覆盖"""
    mapping = {
        'theme_bg': '--color-bg',
        'theme_surface': '--color-surface',
        'theme_sidebar': '--color-sidebar',
        'theme_text': '--color-text',
        'theme_text_secondary': '--color-text-secondary',
        'theme_border': '--color-border',
        'theme_accent': '--color-accent',
        'theme_link': '--color-link',
        'theme_success': '--color-success',
        'theme_warning': '--color-warning',
        'theme_danger': '--color-danger',
        # Spec 32：扩展 token（用户显式配置时直接输出；缺省时深色自动派生见下方）
        'theme_text_tertiary': '--color-text-tertiary',
        'theme_border_strong': '--color-border-strong',
        'theme_hover': '--color-hover',
        'theme_active': '--color-active',
        'theme_sidebar_hover': '--color-sidebar-hover',
        'theme_placeholder': '--color-placeholder',
    }
    lines = []
    # 外观设置
    if 'font_size' in settings:
        lines.append(f"    --font-size-base: {settings['font_size']};")
    if 'font_family' in settings:
        ff = settings['font_family']
        if ff == 'serif':
            lines.append("    --font-sans: 'Noto Serif SC', 'Source Han Serif', Georgia, serif;")
        elif ff == 'mono':
            lines.append("    --font-sans: 'JetBrains Mono', 'SF Mono', 'Fira Code', monospace;")
        # system = default, no override needed
    for key, css_var in mapping.items():
        if key in settings:
            val = settings[key]
            if key == 'theme_warning' and not _is_dark_theme(settings):
                # Spec 32 卡 154：浅色主题下亮琥珀黄文字不可见（对米白底 ratio≈1.8）
                # → 压暗为深琥珀（ratio≈5.2）；bg 变体仍按用户原值 12% 派生
                lines.append(f"    {css_var}: color-mix(in srgb, {val} 55%, #000);")
            else:
                lines.append(f"    {css_var}: {val};")
            # 自动生成背景色（bg 变体 = 原色 + 低透明度）
            if key == 'theme_success':
                lines.append(f"    --color-success-bg: color-mix(in srgb, {val} 12%, transparent);")
            elif key == 'theme_warning':
                lines.append(f"    --color-warning-bg: color-mix(in srgb, {val} 12%, transparent);")
            elif key == 'theme_danger':
                lines.append(f"    --color-danger-bg: color-mix(in srgb, {val} 12%, transparent);")
    # Spec 32 D2：accent 对比字色 + hover（服务端注入，CSS 端 var(--x, 默认) 消费）
    if 'theme_accent' in settings:
        _accent = settings['theme_accent']
        _accent_text = db._contrast_text_color(_accent)
        lines.append(f"    --color-accent-text: {_accent_text};")
        # hover 向对比极混合 15%：深 accent 提亮、浅 accent 压暗，双主题均产生可见变化
        lines.append("    --color-accent-hover: color-mix(in srgb, "
                     f"{_accent} 85%, {_accent_text} 15%);")
    # #45 R2 → Spec33 卡 161：阶段色统一由「着色模式·按阶段」面板管理。
    # Spec 62 卡 265：先按 (flow_id, stage_id) 新键下发（含自定义阶段 stg_NNN，
    # 修复此前自定义阶段在看板/徽章退化为灰的问题）；系统 code 再做兜底（含 cancelled 等
    # 不在流程内的终态），同 slug 以新键为准。
    _stage_emitted = {}
    try:
        for (_fid, _sid), _val in db.get_stage_color_map(settings).items():
            if not _val:
                continue
            _slug = _sid.replace('_', '-')
            if _slug not in _stage_emitted:
                _stage_emitted[_slug] = _val
    except Exception as e:
        logging.error('阶段配色映射读取失败，回退旧逻辑: %s', e)
    for _code, _label in db.CODE_TO_LABEL.get('stage', {}).items():
        _slug = _code.replace('_', '-')
        if _slug in _stage_emitted:
            continue
        _val = settings.get(f'cal_stage_{_code}') or settings.get(f'cal_stage_{_label}') or settings.get(f'stage_{_slug}')
        if _val:
            _stage_emitted[_slug] = _val
    for _slug, _val in _stage_emitted.items():
        lines.append(f"    --stage-{_slug}: {_val};")
        lines.append(f"    --stage-{_slug}-bg: color-mix(in srgb, {_val} 12%, transparent);")
    # Spec 32 D1：深色派生变量（仅当用户未显式配置对应键）
    if _is_dark_theme(settings):
        _txt2 = settings.get('theme_text_secondary')
        _txt = settings.get('theme_text')
        _bdr = settings.get('theme_border')
        if 'theme_text_tertiary' not in settings and _txt2 and _txt:
            lines.append(f"    --color-text-tertiary: color-mix(in srgb, {_txt2} 50%, {_txt} 50%);")
        if 'theme_border_strong' not in settings and _bdr:
            lines.append(f"    --color-border-strong: color-mix(in srgb, {_bdr} 75%, white 25%);")
        if 'theme_hover' not in settings:
            lines.append("    --color-hover: rgba(255,255,255,0.06);")
        if 'theme_active' not in settings:
            lines.append("    --color-active: rgba(255,255,255,0.10);")
        if 'theme_sidebar_hover' not in settings:
            lines.append("    --color-sidebar-hover: rgba(255,255,255,0.08);")
        if 'theme_placeholder' not in settings and _txt2:
            lines.append(f"    --color-placeholder: {_txt2};")
    # Spec 32 D5：color-scheme 接管原生控件（select/date 弹层）配色
    lines.append(f"    color-scheme: {'dark' if _is_dark_theme(settings) else 'light'};")
    root_block = ':root {\n' + '\n'.join(lines) + '\n}' if lines else ''
    # html 背景双写：全量刷新跳转间隙 html 底色随主题同步，避免黑屏/白闪
    # （静态 app.css 提供默认底色 var(--color-bg)，此处 theme_css 覆盖为当前主题底色）
    if settings.get('theme_bg'):
        root_block += f"\nhtml {{ background: {settings['theme_bg']}; }}"
    # P16j：若已选用自定义主题，将其 CSS 追加在内置 :root 之后（后写覆盖，优先级更高）
    active_id = settings.get('active_custom_theme')
    if active_id:
        for _t in _load_custom_themes(settings):
            if _t.get('id') == active_id:
                root_block += f"\n/* custom theme: {_t.get('name', '')} */\n{_t.get('css', '')}"
                break
    return root_block


# P18-F4：快捷键功能集固定，按键可自定义（存 settings['shortcuts_json']）
DEFAULT_SHORTCUTS = {
    'new_order': 'Ctrl+N',
    'focus_search': 'Ctrl+K',
    'toggle_sidebar': 'Ctrl+B',
    'save_settings': 'Ctrl+S',
    'close': 'Escape',
    'nav_home': 'g h',
    'nav_income': 'g i',
    'nav_calendar': 'g c',
    'nav_orders': 'g l',
    'nav_kanban': 'g k',
    'nav_customers': 'g u',
    'nav_gallery': 'g g',
    'nav_settings': 'g s',
}
SHORTCUT_LABELS = {
    'new_order': '新建订单',
    'focus_search': '聚焦搜索框',
    'toggle_sidebar': '切换侧边栏',
    'save_settings': '保存全部（仅设置页）',
    'close': '关闭弹窗',
    'nav_home': '跳转 · 主页',
    'nav_income': '跳转 · 收入看板',
    'nav_calendar': '跳转 · 日历视图',
    'nav_orders': '跳转 · 排单列表',
    'nav_kanban': '跳转 · 看板视图',
    'nav_customers': '跳转 · 客户管理',
    'nav_gallery': '跳转 · 画廊',
    'nav_settings': '跳转 · 设置',
}


def merge_shortcuts(settings):
    """合并存储的自定义按键与默认布局（功能集固定，按键可覆盖）。"""
    merged = dict(DEFAULT_SHORTCUTS)
    try:
        raw = settings.get('shortcuts_json')
        if raw:
            saved = json.loads(raw)
            for k in merged:
                v = saved.get(k)
                if isinstance(v, str) and v.strip():
                    merged[k] = v.strip()
    except Exception:
        pass
    return merged


def _enum_choices_with_labels(kind):
    """系统枚举 choices → [{code, label}]，含 auto-discover 值直通。

    卡 268 F5：auto-discover 出的自定义 stage code 须回查 `choice_items` 取中文名，
    否则下单表单阶段下拉 / 批量改阶段会把 `stg_008` 直接摆给用户看。
    """
    items = db.enum_items(kind)
    codes = {i['code'] for i in items}
    for v in db.get_choices(kind):
        if v not in codes:
            label = (db.choice_label(kind, v) if kind == 'stage' else '') or v
            items.append({'code': v, 'label': label})
            codes.add(v)
    # 卡 268：自定义阶段只登记在 choice_items，未进 stage_list 设置键。
    # 批量改阶段 / 筛选需要能选到它们，故按 choice_items 补全（去重、保序）。
    if kind == 'stage':
        for r in db.get_choice_rows('stage'):
            code = r.get('code')
            if code and code not in codes:
                items.append({'code': code, 'label': r.get('label') or code})
                codes.add(code)
    return items


def _user_choices_with_labels(kind):
    """用户枚举（source/commission_type）choices → [{code, label}]。

    卡 168：模板一律拿 {code, label} 双写——`value` 用 code（提交/筛选值），
    显示用 label（永远是中文）。缺 code/label 的历史行互相兜底，不产出空串。
    """
    out = []
    for r in db.get_user_choice_items(kind):
        code, label = r.get('code') or '', r.get('label') or ''
        out.append({'code': code or label, 'label': label or code})
    return out


@app.context_processor
def inject_constants():
    settings = {}
    try:
        settings = db.get_all_settings()
    except Exception:
        pass
    platform_sources = db.get_platform_sources() or set()
    # Spec 33 卡 161：系统枚举 choices → [{code, label}] 对象
    stage_choices = _enum_choices_with_labels('stage')
    ddl_choices = _enum_choices_with_labels('ddl')
    payment_choices = _enum_choices_with_labels('payment')
    # Spec 33 卡 168：用户枚举同样 {code, label} 双写（模板不再裸出 code）
    source_choices = _user_choices_with_labels('source')
    commission_choices = _user_choices_with_labels('commission_type')
    # Spec 33 卡 161：ENUM_JSON 供前端 JS 翻译
    # 卡 268 F5：stage 必须含自定义阶段（stg_NNN → 中文），否则编辑器/下拉裸出 code
    enum_json = {
        'stage': db.get_stage_label_map(),
        'ddl': db.CODE_TO_LABEL.get('ddl', {}),
        'payment': db.CODE_TO_LABEL.get('payment', {}),
    }
    return {
        'STAGE_CHOICES': stage_choices,
        'DDL_CHOICES': ddl_choices,
        'PAYMENT_CHOICES': payment_choices,
        # Spec 72 卡 337：详情页「已收/已交」展示判定的单一来源（别在模板手写 ['deposit_paid','settled']）
        'RECEIVED_STATUSES': db.get_received_statuses(),
        'SOURCE_CHOICES': source_choices,
        'COMMISSION_TYPE_CHOICES': commission_choices,
        'STAGE_FLOWS': db.get_stage_flows(),
        'PLATFORM_SOURCES': platform_sources,
        'PLATFORM_CODES': db.get_platform_source_codes(),
        'DEFAULT_FEES': db.get_default_fees_map(),
        'ENUM_LABELS': enum_json,
        'ENUM_JSON': enum_json,
        'refund_stage_code': db.get_refund_stage,
        'unpaid_status_code': lambda: 'unpaid',
        'pending_stage_code': lambda: 'pending',
        'theme_css': _build_theme_css(settings),
        'settings': settings,
        'shortcuts': merge_shortcuts(settings),
        'SHORTCUT_LABELS': SHORTCUT_LABELS,
        # Spec 87 fix：静态资源 ?v= 用「APP_VERSION + 静态文件最新 mtime」作 cache-buster，
        # 避免改完 JS/CSS 后浏览器仍吃缓存旧文件（APP_VERSION 不随每轮修改变）。
        'APP_VERSION': f'{APP_VERSION}.{_STATIC_GEN}',
        'GITHUB_REPO': GITHUB_REPO,
        'hourly_rate_enabled': settings.get('hourly_rate_enabled', '1') == '1',
        # Spec 33 D12：迁移引擎失败时写 settings 键 enum_migration_failed='1'，
        # 兼容模式静默启动会让金额与统计悄悄算错 → 全站横幅显式告知。
        # 复用上面已取的 settings，不额外查库。
        'migration_failed': settings.get('enum_migration_failed') == '1',
        # 升级成功提示（只弹一次）：init_db 升级成功后写 upgrade_notice_pending。
        # 这里只读标记展示；用户点「知道了」→ POST /api/upgrade-notice/ack 清除。
        'show_upgrade_notice': settings.get('upgrade_notice_pending') == APP_VERSION,
        # 保留字碰撞（升级未完成、降级正常启动）：db._record_enum_collision 写标记。
        'enum_collision_pending': settings.get('enum_collision_pending') == '1',
        'enum_collision_detail': settings.get('enum_collision_detail') or '',
        # 升级准入校验未通过（INV 违例等历史数据形态）：db._record_upgrade_validation_failed 写标记。
        'upgrade_validation_failed': settings.get('upgrade_validation_failed') == '1',
        'upgrade_validation_detail': settings.get('upgrade_validation_detail') or '',
        # Spec 83：折扣取整默认档（订单表单片段缺省值；设置页表单同名参数优先）
        'vip_discount_rounding': db.get_vip_discount_rounding(),
    }


# ═══════════════════════════════════════════════════════════
# 页面路由
# ═══════════════════════════════════════════════════════════

@app.route('/')
def dashboard():
    start_date, end_date, preset = _stats_range_args()
    if _reject_bad_range(start_date, end_date):
        return '日期格式须为 YYYY-MM-DD', 400
    stats = db.get_dashboard_stats(start_date=start_date or None, end_date=end_date or None, preset=preset)
    gantt_orders = db.get_orders_for_gantt()
    # P19-F11：本周排单无分页 UI，显式全量（per_page<=0）防默认 30 静默截断
    week_orders = db.list_orders({'week': 'current', 'per_page': 0})
    overdue_orders = db.get_overdue_orders()
    top_customers = db.get_top_customers(limit=5)
    # Spec 37 D9：尾款台账卡片默认关闭——开关为 '0' 时完全不查询（按需可见，零开销）
    plans_ctx: dict = {'payment_outstanding_enabled': False,
                       'outstanding_summary': None, 'outstanding_rows': None}
    if db.get_all_settings().get('payment_outstanding_card') == '1':
        plans_ctx = {'payment_outstanding_enabled': True,
                     'outstanding_summary': db.plan_outstanding_summary(),
                     'outstanding_rows': db.plan_outstanding_rows()[:5]}

    return render_template('index.html',
                           stats=stats,
                           gantt_orders=gantt_orders,
                           week_orders=week_orders,
                           overdue_orders=overdue_orders,
                           top_customers=top_customers,
                           **plans_ctx)


@app.route('/income')
def income_dashboard():
    year_str = request.args.get('year', '')
    year = int(year_str) if year_str.isdigit() else date.today().year
    years = db.get_available_years()

    monthly_stats = db.get_monthly_income_stats(year=year, months=12)
    monthly_projected = db.get_monthly_projected_income(year=year, months=12)
    cumulative = db.get_cumulative_annual_income(year=year)
    distribution = db.get_commission_type_distribution(year=year)
    top_customers = db.get_top_customers(limit=10)
    # P20d：时薪统计四组数据（开关关闭时传 None，模板整块不渲染）
    settings = db.get_all_settings()
    hourly_enabled = settings.get('hourly_rate_enabled', '1') == '1'
    hourly_summary = hourly_trend = hourly_by_type = hourly_by_source = None
    # Spec 51（卡 236）：工时统计与工作日换算（R05）。与既有时薪**同源开关**——两者数据
    # 来源相同（orders.work_hours），关闭时薪即表示不跟踪工时，故整组一并隐藏（设置项标签
    # 已改为「时薪与工时统计」）。口径归属 completed_at（G4），与既有时薪的 scheduled_end 不同。
    work_hours_summary = monthly_work_hours = None
    if hourly_enabled:
        hourly_summary = db.get_hourly_rate_summary(year=year)
        hourly_trend = db.get_monthly_hourly_trend(year=year)
        hourly_by_type = db.get_hourly_by_commission_type(year=year)
        hourly_by_source = db.get_hourly_by_source(year=year)
        work_hours_summary = db.get_work_hours_summary(year=year)
        monthly_work_hours = db.get_monthly_work_hours_trend(year=year)
    return render_template('income.html',
                           selected_year=year,
                           available_years=years,
                           monthly_stats=monthly_stats,
                           monthly_projected=monthly_projected,
                           cumulative_income=cumulative,
                           type_distribution=distribution,
                           commission_colors=db.get_merged_palette('commission'),  # #43：品类甜甜圈与日历着色同源
                           source_colors=db.get_merged_palette('source'),  # 来源时薪图与着色来源颜色同步
                           top_customers=top_customers,
                           income_layout=settings.get('income_layout', ''),  # P21a 自定义布局（空串=用模板默认）
                           hourly_summary=hourly_summary,
                           hourly_trend=hourly_trend,
                           hourly_by_type=hourly_by_type,
                           hourly_by_source=hourly_by_source,
                           work_hours_summary=work_hours_summary,
                           monthly_work_hours=monthly_work_hours,
                           workday_hours=db.get_workday_hours())


@app.route('/api/income/type-distribution')
def api_type_distribution():
    """品类分布 AJAX 接口 — 按 year/month 筛选"""
    year_str = request.args.get('year', '')
    year = int(year_str) if year_str.isdigit() else date.today().year
    month_str = request.args.get('month', '')
    month = int(month_str) if month_str.isdigit() else None
    distribution = db.get_commission_type_distribution(year=year, month=month)
    return jsonify(distribution)


@app.route('/api/upgrade-notice/ack', methods=['POST'])
def api_upgrade_notice_ack():
    """升级成功提示「知道了」：消费 upgrade_notice_pending（只弹一次）。

    前端弹完提示后 POST 本端点 → 删除标记 → 以后不再弹。
    幂等：重复调用无副作用（标记已删则直接返回成功）。
    """
    try:
        conn = db.get_db()
        conn.execute("DELETE FROM settings WHERE key = 'upgrade_notice_pending'")
        conn.commit()
        conn.close()
        return jsonify({'success': True})
    except Exception as e:
        logging.error('升级提示确认失败: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/income/hourly-type-distribution')
def api_hourly_type_distribution():
    """P20d：时薪×稿件类别分布 AJAX 接口 — 按 year/month 筛选"""
    year_str = request.args.get('year', '')
    year = int(year_str) if year_str.isdigit() else date.today().year
    month_str = request.args.get('month', '')
    month = int(month_str) if month_str.isdigit() else None
    return jsonify(db.get_hourly_by_commission_type(year=year, month=month))


@app.route('/api/quote-suggestion')
def api_quote_suggestion():
    """P20d：报价建议条 — 依据历史时薪样本 × 预计工时给出建议价与 P25~P75 区间。

    无样本 / 开关关闭 / 预计工时无效 → 返回空串（报价条容器保持空白）。
    """
    if db.get_all_settings().get('hourly_rate_enabled', '1') != '1':
        return ''
    try:
        est_hours = float(request.args.get('estimated_hours') or 0)
    except (TypeError, ValueError):
        return ''
    if est_hours <= 0:
        return ''
    ctype = (request.args.get('commission_type') or '').strip()
    sample = db.get_quote_sample(ctype or None)
    if not sample:
        return ''
    rates = sample['rates']  # 已升序
    n = len(rates)

    def _pct(p):
        return rates[min(n - 1, max(0, round(p * (n - 1))))]

    suggest = round(sample['rate'] * est_hours)
    low = round(_pct(0.25) * est_hours)
    high = round(_pct(0.75) * est_hours)
    scope_note = '同类别'
    return (
        '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;'
        'padding:6px 10px;border-radius:var(--radius-sm);'
        'background:color-mix(in srgb, var(--color-info) 8%, transparent);'
        'font-size:0.82rem;color:var(--color-text-secondary);">'
        f'<span>💡 参考报价 ¥{suggest}（区间 ¥{low}~¥{high}，基于{scope_note}{sample["count"]}单）</span>'
        f'<button type="button" class="btn btn-sm" style="padding:2px 10px;font-size:0.78rem;" '
        f'onclick="applyQuoteSuggestion(this, {suggest})">采用</button>'
        '</div>'
    )


@app.route('/calendar')
def calendar_view():
    # Spec 50 卡 234（B3）：日历与列表共用同一查询对象——filters 同时驱动事件源与未排期池；
    # show_archived 保持独立（P16d：视图开关，非筛选维度，不派生 chip）。
    filters = _calendar_filters_from_args()
    show_archived = request.args.get('show_archived') == '1'
    unscheduled = db.get_unscheduled_orders(filters=filters, show_archived=show_archived)
    # #45 R1：URL 显式 ?color= 优先（分享/书签），否则读用户偏好，最后回落按来源
    color_mode = request.args.get('color') or db.get_all_settings().get('calendar_color_mode', 'source')
    # 筛选下拉选项（卡 168：统一 {code,label}；卡 234 增补 DDL 状态维，与列表 status 同名）
    filter_options = {
        'stage': _enum_choices_with_labels('stage'),
        'source': _user_choices_with_labels('source'),
        'commission_type': _user_choices_with_labels('commission_type'),
        'customer': [{'code': c['id'], 'label': c['name']} for c in db.list_customers()],
        'payment_status': _enum_choices_with_labels('payment'),
        'status': _enum_choices_with_labels('ddl'),
    }
    chips = build_filter_chips(filters)
    # HTMX 局部刷新（筛选表单 change）：仅回未排期池 + OOB chips，与 orders_list 同构
    if request.headers.get('HX-Request') and not request.headers.get('HX-Boosted'):
        return render_template('partials/unscheduled_pool.html', unscheduled=unscheduled,
                               filter_chips=chips, is_htmx=True)
    return render_template('calendar.html', unscheduled=unscheduled, color_mode=color_mode,
                           filter_options=filter_options, filters=filters,
                           filter_chips=chips, show_archived=show_archived)


def _inject_plan_outstanding_for_rows(orders: list[dict]) -> dict:
    """行内「待收 ¥X」徽标数据（Spec 37 D9/D11：只作展示，不参与任何判定、不标红）。
    返回本页未收合计 {'count','amount'}，供列表上方待收条使用。"""
    mapping = db.plan_outstanding_map([o['id'] for o in orders])
    for o in orders:
        o['plan_outstanding'] = mapping.get(o['id'])
    return {'count': sum(v['count'] for v in mapping.values()),
            'amount': round(sum(v['amount'] for v in mapping.values()), 2)}


# ── Spec 50 卡 233：筛选 chips 派生（D6 单一真源 = query string / filters 字典） ──
_DIM_LABEL = {
    'stage': '阶段', 'source': '来源', 'commission_type': '类别', 'status': 'DDL',
    'payment_status': '收款状态', 'payment_mode': '收款模式', 'plan_state': '收款约定',
    'customer_id': '客户', 'received_gap': '已完成未收齐', 'has_image': '有封面图',
    'has_gallery': '有画廊图', 'is_vip': 'VIP', 'is_commercial': '商用', 'exclude_hourly': '时薪排除',
}
_FILTER_RESERVED = {'archived', 'sort', 'dir', 'page', 'per_page', 'week'}
# Spec 60：仅用于列表页高级条件计数；筛选解析与查询白名单仍由 _order_filters_from_args 统一管理。
_ADVANCED_FILTER_KEYS = frozenset({
    'plan_state', 'payment_mode', 'customer_id', 'received_gap', 'is_vip',
    'start_from', 'start_to', 'end_from', 'end_to',
    'created_from', 'created_to', 'completed_from', 'completed_to',
    'amount_min', 'amount_max',
    'has_image', 'has_gallery', 'is_commercial', 'exclude_hourly',
})


def build_filter_chips(filters: dict) -> list:
    """由 filters 字典派生 chips（每个非空筛选维度一枚）。标签经服务端反查（R16 禁裸 code 上屏）。

    返回 [{key, label, value}]；reserved 维（archived/sort/dir/page/per_page/week）不进 chips。
    取值反查：枚举 code→label / 客户 id→name / 布尔 1/0→是·否 / 区间与金额前缀 / 搜索原文。
    """
    if not filters:
        return []
    enum_maps = {}
    try:
        enum_maps = {
            'stage': {i['code']: i['label'] for i in _enum_choices_with_labels('stage')},
            'status': {i['code']: i['label'] for i in _enum_choices_with_labels('ddl')},
            'payment_status': {i['code']: i['label'] for i in _enum_choices_with_labels('payment')},
            'source': {i['code']: i['label'] for i in _user_choices_with_labels('source')},
            'commission_type': {i['code']: i['label'] for i in _user_choices_with_labels('commission_type')},
        }
    except Exception:
        enum_maps = {}
    _plan_state_map = {'outstanding': '有未收', 'none': '无未收', 'undated': '未安排日期'}
    _payment_mode_map = {'simple': '一次收清', 'installment': '多次收款'}
    _bool_map = {'1': '是', '0': '否'}
    _bool_fields = {'has_image', 'has_gallery', 'is_vip', 'is_commercial', 'exclude_hourly'}
    _range_prefix = {
        'start_from': '排期开始≥', 'start_to': '排期开始≤',
        'end_from': '排期结束≥', 'end_to': '排期结束≤',
        'created_from': '创建≥', 'created_to': '创建≤',
        'completed_from': '完成≥', 'completed_to': '完成≤',
    }
    cust_map = {}
    try:
        cust_map = {str(c['id']): c.get('name', '') for c in db.list_customers()}
    except Exception:
        cust_map = {}
    chips = []
    for k, v in filters.items():
        if k in _FILTER_RESERVED or v is None or v == '':
            continue
        v = str(v)
        if k in enum_maps:
            label = _DIM_LABEL.get(k, k)
            value = enum_maps[k].get(v, v)
        elif k == 'plan_state':
            label = _DIM_LABEL.get(k, k)
            value = _plan_state_map.get(v, v)
        elif k == 'payment_mode':
            label = _DIM_LABEL.get(k, k)
            value = _payment_mode_map.get(v, v)
        elif k == 'customer_id':
            label = '客户'
            value = cust_map.get(v, v)
        elif k in _bool_fields or k == 'received_gap':
            label = _DIM_LABEL.get(k, k)
            value = _bool_map.get(v, v)
        elif k in _range_prefix:
            label = _range_prefix[k]
            value = v
        elif k in ('amount_min', 'amount_max'):
            label = '金额≥' if k == 'amount_min' else '金额≤'
            value = '¥' + v
        elif k == 'search':
            label = '搜索'
            value = v
        else:
            continue
        chips.append({'key': k, 'label': label, 'value': value})
    return chips


def _order_filters_from_args() -> dict:
    """Spec 53（卡 240）：列表页 URL 参数 → `db.list_orders` filters（**单一真源**）。

    纯移动抽取：原为 `orders_list()` 内联段（零逻辑改动），列表页与 CSV 导出共用，
    以保证「导出当前筛选」的结果与列表页**所见即所得**逐位一致。
    """
    # Spec 50 卡 232：customer_id 路由层转 int（非法 → None 跳过），避免字符串参数对整数列亲和比较
    _cid = request.args.get('customer_id')
    try:
        _cid = int(_cid) if _cid else None
    except (TypeError, ValueError):
        _cid = None
    filters = _normalize_enum_filters({
        'stage': request.args.get('stage'),
        'source': request.args.get('source'),
        'status': request.args.get('status'),
        'commission_type': request.args.get('commission_type'),
        'search': request.args.get('search'),
        'end_from': _safe_date(request.args.get('end_from')),  # P16e 结束时间范围（起），与 /api/orders 对齐
        'end_to': _safe_date(request.args.get('end_to')),      # P16e 结束时间范围（止），与 /api/orders 对齐
        'archived': request.args.get('archived', '0') == '1',
        # Spec 37 D9：收款状态筛选补链（list_orders 早已支持，路由此前未透传）+ 待收约定筛选
        'payment_status': request.args.get('payment_status'),
        'plan_state': request.args.get('plan_state'),
        # Spec 50 卡 232：路由透传 §3.1 全维度（与 /api/orders 同源；统一对象已覆盖）
        'customer_id': _cid,
        'payment_mode': request.args.get('payment_mode'),
        'start_from': _safe_date(request.args.get('start_from')),
        'start_to': _safe_date(request.args.get('start_to')),
        'created_from': _safe_date(request.args.get('created_from')),
        'created_to': _safe_date(request.args.get('created_to')),
        'completed_from': _safe_date(request.args.get('completed_from')),
        'completed_to': _safe_date(request.args.get('completed_to')),
        'amount_min': request.args.get('amount_min'),
        'amount_max': request.args.get('amount_max'),
        'has_image': request.args.get('has_image'),
        'is_vip': request.args.get('is_vip'),
        'is_commercial': request.args.get('is_commercial'),
        'exclude_hourly': request.args.get('exclude_hourly'),
        'has_gallery': request.args.get('has_gallery'),
        'received_gap': request.args.get('received_gap'),
        'week': request.args.get('week'),
        'page': _safe_int(request.args.get('page'), 1),
        'per_page': _safe_int(request.args.get('per_page'), 30),
        'sort': request.args.get('sort'),
        'dir': request.args.get('dir'),
    })
    # 移除 None 值
    filters = {k: v for k, v in filters.items() if v is not None and v != ''}
    if 'archived' not in filters:
        filters['archived'] = False
    return filters


def _orders_pagination(filters: dict) -> dict:
    """Spec 61（卡 259）：按当前筛选条件构造分页真源并钳制页码。"""
    total = db.count_orders(filters)
    try:
        per_page = int(filters.get('per_page', 30))
    except (TypeError, ValueError):
        per_page = 30
    if per_page <= 0:
        return {'total': total, 'page': 1, 'per_page': per_page, 'total_pages': 1}

    total_pages = max(1, (total + per_page - 1) // per_page)
    try:
        page = int(filters.get('page', 1))
    except (TypeError, ValueError):
        page = 1
    page = min(max(page, 1), total_pages)
    return {
        'total': total, 'page': page,
        'per_page': per_page, 'total_pages': total_pages,
    }


@app.route('/orders')
def orders_list():
    # Spec 53（卡 240）：args→filters 解析已抽为 `_order_filters_from_args()`（与导出共用）
    filters = _order_filters_from_args()
    # Spec 50 卡 233：由 filters 派生 chips（D6 单一真源；标签服务端反查 R16）
    chips = build_filter_chips(filters)
    # Spec 60：计数只读取已生效 filters；布尔「否」'0' 与半区间均为有效条件。
    advanced_count = sum(
        1 for key in _ADVANCED_FILTER_KEYS
        if filters.get(key) is not None and filters.get(key) != ''
    )

    # Spec 61（卡 259）：分页真源在查询前确定；空结果也有正确总数，越界页码先钳制。
    pagination = _orders_pagination(filters)
    filters['page'] = pagination['page']
    orders = db.list_orders(filters)
    for o in orders:
        o.pop('_total', None)
        o.pop('_page', None)
        o.pop('_per_page', None)

    # Spec 37 卡 200：行内「待收 ¥X」徽标 + 本页待收合计（仅展示）
    plans_total = _inject_plan_outstanding_for_rows(orders)

    # HTMX 请求 → 只返回表格行（卡 156：boosted 导航除外——HX-Boosted 头表示整页 swap，
    # 返回 fragment 会替换整个 body，须返回完整页）。chips 经 OOB 同步（hx-swap-oob）。
    if request.headers.get('HX-Request') and not request.headers.get('HX-Boosted'):
        return render_template('partials/order_rows.html', orders=orders,
                               filter_chips=chips, pagination=pagination,
                               is_htmx=True)

    return render_template('orders/list.html', orders=orders, filters=filters,
                           pagination=pagination, plans_total=plans_total,
                           filter_chips=chips, customers=db.list_customers(),
                           advanced_count=advanced_count,
                           recycle_count=db.count_recycle_bin())


@app.route('/orders/kanban')
def kanban_view():
    # Spec 62 卡 266：按流程分区（每流程一条泳道，泳道内只含本流程阶段列；
    # 订单按 resolver 的 (flow_id, current_stage) 归列，越界订单进 orphans）。
    lanes = db.get_kanban_lanes()
    # 筛选面板「显示阶段」：全部泳道阶段去重（值用 stage_id，标签用中文）
    seen, filter_stages = set(), []
    for lane in lanes:
        for col in lane['stages']:
            if col['stage_id'] and col['stage_id'] not in seen:
                seen.add(col['stage_id'])
                filter_stages.append({'stage_id': col['stage_id'], 'label': col['label']})
    # 卡 268 F1 / 269：筛选面板「流程 → 阶段」矩阵（流程为行，阶段双列展开）
    filter_flows = [{
        'flow_id': l['flow_id'],
        'flow_name': l['flow_name'],
        'total': l['total'],
        'empty': l['total'] == 0,
        'is_default': l.get('is_default', False),
        'stages': [{'stage_id': c['stage_id'], 'label': c['label'], 'slug': c['slug']}
                   for c in l['stages'] if c.get('stage_id')],
    } for l in lanes]
    return render_template('orders/kanban.html', lanes=lanes,
                           filter_stages=filter_stages, filter_flows=filter_flows)


# ── Spec 88：三块收款卡片的 panel 片段前缀（白名单，防注入）──────────────────
_PAYMENT_CARD_PREFIXES = ('', 'pe-', 'ed-')


def _panel_card_prefix() -> str:
    """读 /panel 请求的 card_prefix 查询参数（白名单 '' / 'pe-' / 'ed-'）。"""
    pfx = request.args.get('card_prefix', '')
    return pfx if pfx in _PAYMENT_CARD_PREFIXES else ''


def _payments_ctx(order: dict) -> dict:
    """Spec 26 收款卡片共用上下文（详情整页与 panel 局部刷新同源；仅 installment 单调用）。
    Spec 48 阶段 3：应收净额经 db.order_net_receivable 取数（CALIBER 口径守护，
    页面层不重写口径）。
    卡 272：注入 pending 约定候选，供流水录入「认领到约定」下拉。"""
    payments = db.list_payments(order['id'])
    received = db.get_received_amount(order['id'])
    net = db.order_net_receivable(order['id'])
    expected = max(round(net - received, 2), 0.0)
    # Spec 41 后口径：非人工状态在流水变动后会自动重判，本提示只在「人工置为已结算
    # 但已到账 < 净额」时成立（人工状态 waived 不参与自动重判，见 D5）——呈现层提示
    inconsistent = (order.get('payment_status') in db.get_paid_statuses()
                    and received < net - db.PAYMENT_EPSILON)
    all_plans = db.list_plans(order['id'])
    # 约定金额含「已执行加钱并入」的部分——下拉要把它说清楚（如「尾款 ¥1900（含加价 300）」），
    # 否则会和「价格与收款」的基础尾款（1600）打架、看起来像同一个「尾款」两个数。
    plan_bumps = {}
    for l in db.get_fee_adjustment_plan_links(order['id']):
        plan_bumps[l['plan_id']] = round(sum(float(e['amount']) for e in l['entries']), 2)
    pending_plans = [{'id': p['id'], 'label': p['label'], 'amount': p['amount'],
                      'bump': plan_bumps.get(p['id'], 0.0)}
                     for p in all_plans if p['status'] == 'pending']
    # Spec 69 卡 308：全部约定的 id→标签映射，供流水行展示「认领：定金」
    plan_labels = {p['id']: p['label'] for p in all_plans}
    return {'payments': payments, 'payments_received': received,
            'payments_expected': expected, 'payments_inconsistent': inconsistent,
            'payments_net': net, 'payments_plans': pending_plans,
            'payments_plan_labels': plan_labels}


def _plans_ctx(order: dict) -> dict:
    """Spec 37 收款约定卡片共用上下文（详情整页与 plans/panel 同源；仅 installment 单调用）。

    卡 274：摘要口径对齐到「待收 = 应收净额 − 实收」，与流水卡「待收」同源——
    不再用「未收约定金额之和」（会漏扣部分到账，与「已到账」标记打架）。
    「与应收净额差」= 约定金额合计 − 应收净额（约定计划本身的拆分偏差，非零标红）。
    G2-② = B 差额并入留痕（plan_links）供计划行标注差额来源（约束 3）。"""
    plans = db.list_plans(order['id'])
    net = db.order_net_receivable(order['id'])
    received = db.get_received_amount(order['id'])
    outstanding = max(round(net - received, 2), 0.0)   # 待收额
    plans_total = round(sum(float(p['amount']) for p in plans), 2)
    links = db.get_fee_adjustment_plan_links(order['id'])
    link_map = {l['plan_id']: l['entries'] for l in links}
    # 2026-12-23：约定卡片需要知道本单收款结构（deposit / custom）——定金模式下
    # 定金/尾款是固定两笔不能删，模板据此隐藏删除按钮（避免「按钮可点却被后端拒绝」）。
    structure = db.get_plan_structure(order['id'])
    locked_ids = []
    if structure.get('kind') == 'deposit':
        for _p in (structure.get('deposit_plan'), structure.get('balance_plan')):
            if _p:
                locked_ids.append(_p['id'])
    return {'plans': plans,
            'plans_outstanding': outstanding,
            'plans_received': received,
            'plans_gap': round(plans_total - net, 2),
            'plans_max': db.MAX_PLANS_PER_ORDER,
            'plans_net': net,
            'plan_links': link_map,
            'plan_locked_ids': locked_ids}


def _plan_badge_state(order_id: int, plan_kind: str):
    """Spec 87：按「结构角色」返回详情页「定金/尾款」徽标状态。

    入参 plan_kind 现在传结构角色 'deposit' / 'balance'（不再传中文 label）：
    新数据按 plan_kind 取；老数据（plan_kind 全 NULL）按 _split_plan_rows 的 label 兼容识别。
    返回 (state, partial_amount)：
      state: 'settled'（已到账）/ 'partial'（部分到账）/ 'pending'（未到账）/ None（无该约定）
      partial_amount: 约定绑定流水合计（≥0，用于「部分到账 ¥X」文案）
    """
    plans = db.list_plans(order_id)
    dep, bal, _cust = db._split_plan_rows(plans)
    target = dep if plan_kind == 'deposit' else bal if plan_kind == 'balance' else None
    if not target:
        return (None, 0.0)
    bound = round(float(target.get('bound_total') or 0), 2)
    if target.get('status') == 'settled':
        return ('settled', bound)
    if bound > 0:
        return ('partial', bound)
    return ('pending', bound)


# ── Spec 52（卡 238）：详情页显示定制字段元数据 ──────────────────────────────
# key 与区块 key 共用同一命名空间，保存时统一做白名单校验（未知 key 丢弃 + 告警）。
# 只覆盖**详情页**；编辑页明确不参与（spec §2.2：隐藏输入项 → 提交缺键 → 模型默认值
# 覆盖真实数据，属不可逆数据损坏）。
_DETAIL_FIELD_META = {
    'basic': [
        ('project_name', '项目'), ('customer', '客户'), ('source', '来源'),
        ('commission_type', '类别'), ('is_commercial', '用途'),
        ('current_stage', '阶段'), ('ddl_status', 'DDL'), ('repeat', '复购'),
    ],
    'finance': [
        ('income', '平台收入'), ('platform_fee', '手续费'), ('deposit', '定金'),
        ('balance', '尾款'), ('discount', '折扣'), ('actual_received', '实收'),
        ('payment_status', '收款'), ('hourly_rate', '单笔时薪'),
        ('work_hours', '工时'), ('hour_deviation', '预估偏差'),
    ],
    'schedule': [
        ('page_deadline', '页面截稿'), ('scheduled_start', '排单开始'),
        ('scheduled_end', '排单截止'), ('days_remaining', '剩余天数'),
    ],
}
_DETAIL_GROUP_LABEL = {'basic': '基本信息', 'finance': '财务信息', 'schedule': '排期'}
_DETAIL_SECTION_META = [
    ('sec_stage_timeline', '阶段进度'),
    ('sec_notes', '备注'),
    ('sec_payment_plans', '收款约定'),
    ('sec_payments', '收款流水'),
    ('sec_fee_adjustments', '费用调整'),
    ('sec_gallery', '作品图片'),
]
# 白名单全集（保存校验与「反推隐藏集」均以此为准）
_DETAIL_ALL_KEYS = frozenset(
    [k for group in _DETAIL_FIELD_META.values() for k, _ in group]
    + [k for k, _ in _DETAIL_SECTION_META]
)

# ── Spec 52（卡 239）：字号档位白名单 ────────────────────────────────────────
# 单一真源：保存校验（save_settings）与设置页下拉选项（settings.html）均引用此常量，
# 消除此前「app.py 内联元组 + 模板硬编码列表」两处重复（改一处全项目生效）。
# 补 15px 是核心动机——原 14→16 跨度 14%，「14 太小、16 太大」是最常见的档位抱怨；
# 两端补 12（信息密集视图）与 22/24（弱视与投屏场景）。24px 为上限，不新增断点。
_FONT_SIZE_CHOICES = ('12px', '14px', '15px', '16px', '17px', '18px', '20px', '22px', '24px')
_DEFAULT_FONT_SIZE = '16px'


# ── Spec 69 卡 308：订单工作流页面的只读展示值（页面层不重算金额公式，守 Spec 44） ──

def _wf_delivery_days(order: dict):
    """详情页「交付天数」= 排单截止 − 排单开始 的自然日数（与编辑页「交付天数」输入同一口径）。"""
    def _day(v):
        if not v:
            return None
        try:
            return date.fromisoformat(str(v)[:10])
        except ValueError:
            return None
    start, end = _day(order.get('scheduled_start')), _day(order.get('scheduled_end'))
    return (end - start).days if start and end else None


def _wf_calc_ctx(order: dict, fee_adj_summary, received: float = 0.0) -> dict:
    """「实收怎么算」步骤链的展示值——全部取落库字段，不做公式复算：
    总价(income) → 应收总额(discounted_income，含订单折扣与已执行费用调整) → 手续费 → 实收。

    Spec 71（卡 322）：逐项展开所需的分解字段（加价 / 折扣 / 赔付），以及「待收」
    = 应收净额 − 已到账（与流水卡 payments_expected 同源）。折扣/赔付的金额按
    `services.finance` 同一口径推算：折扣额 = 基础折后 × sub_rate，基础折后 =
    income × discount_pct/100（无折扣则 income）——与 `calc_financials` 一致。
    只用于展示拆分，不改任何落库值。"""
    gross = round(float(order.get('income') or 0), 2)
    reportable = order.get('discounted_income')
    reportable = gross if reportable is None else round(float(reportable), 2)
    net = round(float(order.get('actual_received') or 0), 2)
    disc_pct = order.get('discount_pct')
    disc_rounding = order.get('discount_rounding') or db.DEFAULT_VIP_DISCOUNT_ROUNDING
    # Spec 83：折后金额走 calc_discounted（含折扣取整），与 services.finance 同源
    base_discounted = finance.calc_discounted(gross, disc_pct, rounding=disc_rounding)
    order_disc_amt = round(gross - base_discounted, 2)
    has_adj = bool(fee_adj_summary and fee_adj_summary.get('has_executed'))
    add_fixed = round(float((fee_adj_summary or {}).get('add_fixed') or 0), 2)
    sub_fixed = round(float((fee_adj_summary or {}).get('sub_fixed') or 0), 2)
    sub_rate = float((fee_adj_summary or {}).get('sub_rate') or 0)
    adj_disc = round(base_discounted * sub_rate, 2)
    return {
        'gross': gross,
        'reportable': reportable,
        'delta': round(reportable - gross, 2),
        'fee': round(float(order.get('platform_fee') or 0), 2),
        'net': net,
        'has_disc': disc_pct is not None,
        'disc_pct': disc_pct,
        'disc_rounding': disc_rounding,
        'disc_rounding_label': (db.DISC_ROUNDING_LABELS.get(disc_rounding, '')
                                if disc_rounding != 'cent2' else ''),
        'order_disc_amt': order_disc_amt,
        'has_adj': has_adj,
        'adj_add': add_fixed,
        'adj_sub_fixed': sub_fixed,
        'adj_disc_rate': round(sub_rate * 100, 1),
        'adj_disc': adj_disc,
        'received': round(float(received or 0), 2),
        'pending': max(round(net - float(received or 0), 2), 0.0),
        # Spec 75 卡 350：超收 = 已到账 Σ流水 超过应收净额（如改价下调后用户手录流水 > 净额）
        'over_received': max(round(float(received or 0) - net, 2), 0.0),
    }


def _order_view_ctx(order: dict) -> dict:
    """Spec 73 卡 342：订单只读视图（详情页 / 订单速览弹窗）共用的展示上下文。

    同源函数拼装：收款/约定/费用调整/wf_calc/徽标状态；避免两处重复（改一处即两处生效）。"""
    order_id = order['id']
    ctx = {}
    if (order.get('payment_mode') or 'simple') == 'installment':
        ctx.update(_payments_ctx(order))
        ctx.update(_plans_ctx(order))
    fee_adj_ctx = _fee_adjustments_ctx(order)
    ctx.update(fee_adj_ctx)
    ctx['wf_calc'] = _wf_calc_ctx(order, fee_adj_ctx['fee_adj_summary'],
                                   received=db.get_received_amount(order_id))
    order['delivery_days'] = _wf_delivery_days(order)
    if (order.get('payment_mode') or 'simple') == 'installment':
        ctx['dep_plan_state'], ctx['dep_plan_partial'] = _plan_badge_state(order_id, 'deposit')
        ctx['bal_plan_state'], ctx['bal_plan_partial'] = _plan_badge_state(order_id, 'balance')
    return ctx


@app.route('/orders/<int:order_id>/quick-view')
def order_quick_view(order_id):
    """Spec 73 卡 342：订单速览弹窗（只读三卡摘要；HTMX 注入 #center-modal-body）。"""
    order = db.get_order(order_id)
    if not order:
        return '订单不存在', 404
    _calc_pct_for_display(order)
    _inject_stage_flow_parsed(order)
    customer = db.get_customer(order['customer_id']) if order['customer_id'] else None
    images = db.get_order_images(order_id)
    ctx = _order_view_ctx(order)
    # Spec 70（卡 311/312）：速览走 quick 目标的显示方案（display_schemes 未写入时内部回落旧隐藏集）
    db.ensure_display_schemes_migrated()
    ds = db.describe_display_scheme('quick')
    return render_template('partials/_order_quick_view.html', order=order, customer=customer,
                           images=images, detail_hidden=db.legacy_hidden_aliases(ds['hidden']),
                           display_scheme=ds,
                           **ctx)


def _display_preview_scheme(target: str, scheme_json: str):
    """Spec 70 预览：把前端传来的方案 JSON 规整成「该视图生效的方案」描述。

    返回 (display_scheme dict, hidden 旧键别名集合)；非法 JSON 回落当前保存的方案。
    """
    parsed = None
    if scheme_json:
        try:
            parsed = json.loads(scheme_json)
        except (TypeError, ValueError):
            parsed = None
    if parsed is not None:
        norm = db.normalize_display_schemes({'schemes': [parsed], 'defaults': {target: parsed.get('id', 'x')}})
        if norm is not None:
            sc = norm['schemes'][0]
            ds = {'hidden': set(sc.get('hidden') or []), 'sec_order': sc.get('sec_order') or ['accept', 'work', 'pay'],
                  'fields': sc.get('fields') or db._default_fields_order(), 'target': target}
            return ds, db.legacy_hidden_aliases(ds['hidden'])
    ds = db.describe_display_scheme(target)
    return ds, db.legacy_hidden_aliases(ds['hidden'])


@app.get('/settings/preview-orders')
def settings_preview_orders():
    """Spec 91 卡 389：显示方案预览的样本订单清单（轻量：id / 项目名 / 收款方式）。

    供设置页预览区「样本订单」下拉切换 —— 用户可换成任意真实订单（尤其验证
    多笔 / 定金模式 / 一次收清 下的方案呈现）。按最近更新倒序。
    """
    rows = db.get_all_orders(include_deleted=False)
    out = []
    for o in rows:
        mode = o.get('payment_mode') or 'simple'
        out.append({
            'id': o.get('id'),
            'name': o.get('project_name') or '',
            'mode': mode,
            'mode_label': '分多次收款' if mode == 'installment' else '一次收清',
            'source': o.get('source') or '',
        })
    return jsonify(out)


@app.get('/settings/display-preview')
def settings_display_preview():
    """Spec 70 卡 315 追加：显示方案实时预览（1:1 用真实模板 + 真实订单渲染，不落库）。

    ?target=detail|edit|modal|quick&scheme=<JSON>&order_id=<id>
    返回裸 HTML 文档（带 .wf 所需样式），供前端用 iframe srcdoc 载入。
    渲染走与正式页面完全相同的模板与上下文函数（detail/_detail_body.html、
    _order_quick_view.html、form_inline.html、form_modal.html），只把显示方案
    替换为前端当前编辑的方案（临时，不写库）。
    """
    target = request.args.get('target', 'detail')
    if target not in ('detail', 'edit', 'modal', 'quick'):
        target = 'detail'
    scheme_json = request.args.get('scheme', '')
    ds, hidden = _display_preview_scheme(target, scheme_json)

    # 取一个示例订单：优先指定 order_id；否则取库里最近更新的一单；无订单时用内置示例
    order_id_raw = request.args.get('order_id', '')
    order = None
    if order_id_raw.isdigit():
        order = db.get_order(int(order_id_raw))
    if order is None:
        rows = db.get_all_orders(include_deleted=False)
        order = rows[-1] if rows else None
    if order is None:
        return render_template('partials/_display_preview_empty.html', target=target), 200

    _calc_pct_for_display(order)
    _inject_stage_flow_parsed(order)
    customer = db.get_customer(order['customer_id']) if order.get('customer_id') else None
    images = db.get_order_images(order['id'])
    ctx = _order_view_ctx(order)

    if target == 'detail':
        # 预览只渲染内容本体（_detail_body.html），不带 base.html 的侧栏/面包屑外框
        body = render_template('orders/partials/_detail_body.html', order=order, customer=customer,
                               images=images, detail_hidden=hidden, display_scheme=ds,
                               in_recycle_bin=False, readonly=True,
                               edit_order_id=order.get('id'), **ctx)
    elif target == 'quick':
        body = render_template('partials/_order_quick_view.html', order=order, customer=customer,
                               images=images, detail_hidden=hidden, display_scheme=ds, **ctx)
    elif target == 'edit':
        form_ctx = {}
        if (order.get('payment_mode') or 'simple') == 'installment':
            form_ctx.update(_payments_ctx(order))
            form_ctx.update(_plans_ctx(order))
        form_ctx.update(_fee_adjustments_ctx(order))
        form_ctx['wf_calc'] = _wf_calc_ctx(order, form_ctx.get('fee_adj_summary'),
                                           received=db.get_received_amount(order['id']))
        # Spec 88：预览渲染的正是 form_inline（弹窗）→ 与真实弹窗同前缀 ed-
        form_ctx['card_prefix'] = 'ed-'
        form_ctx['display_scheme'] = ds
        body = render_template('orders/form_inline.html', order=order, customers=db.list_customers(),
                               existing_sources=_get_existing_values()[0],
                               existing_types=_get_existing_values()[1],
                               is_new=False, images=images, **form_ctx)
    else:  # modal（新建弹窗：用空 prefill）
        body = render_template('orders/form_modal.html', order=None, customers=db.list_customers(),
                               existing_sources=_get_existing_values()[0],
                               existing_types=_get_existing_values()[1], is_new=True,
                               templates=[], prefill={}, display_scheme=ds)

    return render_template('partials/_display_preview.html', body=body,
                           preview_order_id=order.get('id'),
                           preview_order_name=order.get('project_name') or '')


@app.route('/orders/<int:order_id>')
def order_detail(order_id):
    order = db.get_order(order_id)
    if not order:
        return "订单不存在", 404
    _calc_pct_for_display(order)
    _inject_stage_flow_parsed(order)
    customer = db.get_customer(order['customer_id']) if order['customer_id'] else None
    images = db.get_order_images(order_id)
    # Spec 73 卡 342：只读展示上下文统一由 _order_view_ctx 提供（详情页 / 速览弹窗同源）
    ctx = _order_view_ctx(order)
    # Spec 52（卡 238）：详情页字段显隐（存「隐藏集」，默认全显示）
    # Spec 58 阶段 2：回收站中的订单仍可查看详情（单条动作类豁免过滤），
    # 传标识由模板渲染提示条 + 恢复入口；编辑入口对已删单关闭（见 order_edit 守卫）
    in_recycle_bin = bool(order.get('deleted_at'))
    # Spec 70（卡 311/312）：详情改走 detail 目标显示方案（display_schemes 未写入时回落旧隐藏集）
    db.ensure_display_schemes_migrated()
    ds = db.describe_display_scheme('detail')
    # Spec 88：详情页三块只读（readonly=True）+ 每块「编辑」入口（edit_order_id 供按钮回调）
    return render_template('orders/detail.html', order=order, customer=customer,
                           images=images, detail_hidden=db.legacy_hidden_aliases(ds['hidden']),
                           display_scheme=ds,
                           in_recycle_bin=in_recycle_bin,
                           readonly=True, edit_order_id=order_id,
                           **ctx)


@app.get('/orders/<int:order_id>/payments/panel')
def payments_panel(order_id):
    """Spec 26 收款卡片局部刷新（app.js refreshPaymentsCard fetch 本路由，
    与详情整页同源 partial；不用 hx-* 属性——卡片可被 innerHTML 替换）。"""
    order = db.get_order(order_id)
    if not order:
        return '订单不存在', 404
    if (order.get('payment_mode') or 'simple') != 'installment':
        return ''  # 整单模式无分期 UI（防御：切回整单后旧卡片不再渲染）
    return render_template('partials/_order_payments.html', order=order,
                           card_prefix=_panel_card_prefix(), **_payments_ctx(order))


def _get_existing_values():
    """获取已有的来源和品类**显示名**列表（供 datalist 使用）。

    卡 168：改读 choice_items（含 auto-discover 补建的行），不再直接 SELECT orders
    ——orders 里现在存的是 code，直出会把英文码塞进 datalist；用户输入的中文名由
    models 的归一化器换成 code 或当场建行，所以这里只给中文。
    """
    sources = [r['label'] for r in db.get_user_choice_items('source') if r.get('label')]
    types = [r['label'] for r in db.get_user_choice_items('commission_type') if r.get('label')]
    return sources, types


def _calc_pct_for_display(order):
    """表单显示用 pct：P19-F9 起优先订单快照列；快照缺失（NULL/无列）时按 fee/income 反算兜底。"""
    if order and order.get('platform_fee_pct') is not None:
        order['platform_fee_pct'] = float(order['platform_fee_pct'] or 0)
    elif order and order.get('income', 0) > 0:
        order['platform_fee_pct'] = round(order['platform_fee'] / order['income'] * 100, 1)
    else:
        order['platform_fee_pct'] = 0.0


def _inject_stage_flow_parsed(order):
    """Spec12：为模板注入 _stage_flow_parsed（本单阶段快照列表）。
    时间轴宏直接读取该键渲染；不修改 orders.stage_flow 原值。
    """
    if order is not None:
        order['_stage_flow_parsed'] = db.get_order_stage_flow(order)
    return order


@app.route('/orders/new')
def order_new():
    """新建订单 — 统一返回模态框表单（P18-F3：支持 ?template=<id> 预填）
    Spec 32 D6：无 HX-Request 直接访问 → 重定向首页 ?new=1 由前端自动开模态框（审计 B 类裸表单）"""
    if not request.headers.get('HX-Request'):
        # 直接访问裸表单无布局不可用；template 透传保预填链路
        params = {'new': 1}
        tid = request.args.get('template')
        if tid:
            params['template'] = tid
        return redirect(url_for('dashboard', **params))
    customers = db.list_customers()
    sources, types = _get_existing_values()
    templates = db.list_order_templates()
    prefill = {}
    tid = request.args.get('template')
    if tid:
        try:
            tpl = db.get_order_template(int(tid))
            if tpl:
                prefill = tpl.get('data') or {}
        except (TypeError, ValueError):
            pass
    # Spec 70（卡 313）：新建弹窗走 modal 目标的显示方案（视图专属行固定显示，不进隐藏）
    db.ensure_display_schemes_migrated()
    # Spec 92：云端 AI 是否可用（新建弹窗「智能填写」据此置灰/放行云端选项）
    # 地址/模型有默认（DeepSeek）兜底，只看「已启用 + 已填密钥」
    _ai_settings = db.get_all_settings()
    ai_fill_cloud = (_ai_settings.get('ai_fill_enabled') == '1'
                     and bool((_ai_settings.get('ai_fill_api_key') or '').strip()))
    return render_template('orders/form_modal.html', order=None, customers=customers,
                           existing_sources=sources, existing_types=types, is_new=True,
                           templates=templates, prefill=prefill,
                           display_scheme=db.describe_display_scheme('modal'),
                           ai_fill_cloud=ai_fill_cloud,
                           ai_fill_default_mode=(_ai_settings.get('ai_fill_default_mode') or 'last'))


@app.route('/orders/templates/<int:template_id>/delete', methods=['POST'])
def order_template_delete(template_id):
    """删除模板，返回 204 No Content（Spec 18 / 任务卡 78）。
    唯一调用方为 form_modal 的 deleteTpl()（fetch 忽略响应体）；
    页面内删除走 /templates/<id>/delete（302 回列表）。"""
    db.delete_order_template(template_id)
    return '', 204


# ── 模板管理完整页（Spec 18 / 任务卡 78 骨架、79 入口切换；
#    旧模态路由群 GET /orders/templates(/list|/new|<id>/edit) 与 POST /orders/templates(/<id>)
#    已于卡 79 按 spec §3.2 对照表移除，templates_modal.html / templates_list.html 同步删除）──

@app.route('/templates')
def templates_page():
    """模板管理 — 卡片网格完整页。"""
    return render_template('orders/templates_page.html',
                           templates=db.list_order_templates())


@app.route('/templates/new')
def templates_page_new():
    """新建模板 — 完整页表单（独立于订单，不写 orders 表）。"""
    return render_template('orders/templates_page_form.html', tpl=None,
                           customers=db.list_customers(), is_new=True)


@app.route('/templates/new', methods=['POST'])
def templates_page_create():
    """创建模板（普通表单 + 302，不依赖片段替换）。空名/全空格不落库。"""
    name = (request.form.get('name', '') or '').strip()
    if name:
        db.create_order_template(name, db._snapshot_template_data(request.form))
    return redirect('/templates')


@app.route('/templates/<int:template_id>/edit')
def templates_page_edit(template_id):
    """编辑模板 — 完整页表单（预填名称 + 字段快照）。"""
    tpl = db.get_order_template(template_id)
    if not tpl:
        return "模板不存在", 404
    return render_template('orders/templates_page_form.html', tpl=tpl,
                           customers=db.list_customers(), is_new=False)


@app.route('/templates/<int:template_id>/edit', methods=['POST'])
def templates_page_update(template_id):
    """全量更新模板（普通表单 + 302）。空名/全空格不落库。"""
    name = (request.form.get('name', '') or '').strip()
    if name:
        db.update_order_template(template_id, name, db._snapshot_template_data(request.form))
    return redirect('/templates')


@app.route('/templates/<int:template_id>/delete', methods=['POST'])
def templates_page_delete(template_id):
    """删除模板（页面内确认表单 + 302 回列表）。"""
    db.delete_order_template(template_id)
    return redirect('/templates')


# ═══════════════════════════════════════════════════════════
# 小工具平台（Spec 22：000 平台壳 / 002 回复模板 / 003 价目表）
# 隔离约定 D4：每工具独立模板 tools/<slug>.html + CSS .tool-<slug> 包裹
# + JS 函数 <slug>_ 前缀 + 路由 /tools/<slug>/ 前缀。
# ═══════════════════════════════════════════════════════════

# 工具注册表（D5：只做约定不做加载器；第三方规范见 .qoder/docs/tools-dev-guide.md）
_TOOL_REGISTRY_RAW = [
    {'slug': 'reply-templates', 'name': '回复模板', 'icon': 'message-square-text',
     'desc': '常用回复话术一键复制', 'group': '沟通'},
    {'slug': 'pricelist', 'name': '价目表', 'icon': 'receipt',
     'desc': '自定义价目自动排版成图', 'group': '沟通'},
    {'slug': 'receipt', 'name': '小票打印机', 'icon': 'printer',
     'desc': '制品清单生成复古小票', 'group': '沟通'},
]


def _build_tool_registry(raw: list) -> list:
    """启动校验：slug 缺失/重复 → logging.error 并跳过后者（不中断启动，spec §6）。"""
    seen = set()
    registry = []
    for tool in raw:
        slug = tool.get('slug')
        if not slug or slug in seen:
            logging.error('TOOL_REGISTRY slug 缺失或重复，跳过: %r', slug)
            continue
        seen.add(slug)
        registry.append({**tool, 'url': f'/tools/{slug}/'})
    return registry


TOOL_REGISTRY = _build_tool_registry(_TOOL_REGISTRY_RAW)
TOOL_MAP = {t['slug']: t for t in TOOL_REGISTRY}


def _tool_or_404(slug: str):
    """按 slug 取工具元数据；未注册 → abort 404（供模板统一使用）。"""
    tool = TOOL_MAP.get(slug)
    if not tool:
        from flask import abort
        abort(404)
    return tool


@app.route('/tools')
def tools_market():
    """小工具市场页（D1/D2）：卡片网格 + 分组 chip；搜索与最近使用由前端实现。"""
    groups = []
    for t in TOOL_REGISTRY:
        g = t.get('group') or ''
        if g and g not in groups:
            groups.append(g)
    return render_template('tools/index.html', tools=TOOL_REGISTRY, groups=groups)


# ── 002 回复模板（/tools/reply-templates/）──

def _reply_board_response(group: str = '', message: str = '', close_modal: bool = True):
    """写成功统一响应：重渲染 #rt-app 整区 + HX-Trigger（关模态/Toast）。"""
    resp = make_response(render_template(
        'tools/_reply_board.html',
        templates=db.list_reply_templates(group or None),
        groups=db.list_reply_groups(),
        current_group=group or ''))
    resp.headers['HX-Retarget'] = '#rt-app'
    resp.headers['HX-Reswap'] = 'innerHTML'
    triggers = {}
    if close_modal:
        triggers['closeCenterModal'] = {}
    if message:
        triggers['showToast'] = {'message': message, 'type': 'success'}
    if triggers:
        # 默认 ensure_ascii=True：HTTP 头仅允许 latin-1，中文需转 \uXXXX 转义（HTMX 解析 JSON 后还原）
        resp.headers['HX-Trigger'] = json.dumps(triggers)
    return resp


def _reply_form_error(form: dict, errors) -> tuple:
    """校验失败 → 表单片段内联错误（400，片段替换模态内容）。"""
    error_text = '；'.join(err.get('msg', '') for err in errors)
    resp = make_response(render_template(
        'tools/_reply_form.html', tpl=form, error_text=error_text,
        groups=[g['name'] for g in db.list_reply_groups()]))
    return resp, 400


@app.route('/tools/reply-templates/')
def reply_templates_page():
    """回复模板主视图：分组侧栏 + 卡片网格（?group= 服务端过滤）。"""
    group = (request.args.get('group') or '').strip()
    return render_template('tools/reply_templates.html',
                           tool=_tool_or_404('reply-templates'),
                           templates=db.list_reply_templates(group or None),
                           groups=db.list_reply_groups(),
                           current_group=group)


@app.route('/tools/reply-templates/new')
def reply_template_new():
    """新建表单模态片段。"""
    return render_template('tools/_reply_form.html', tpl=None, error_text='',
                           groups=[g['name'] for g in db.list_reply_groups()],
                           current_group=(request.args.get('group') or '').strip())


@app.route('/tools/reply-templates/<int:tid>/edit')
def reply_template_edit(tid):
    """编辑表单模态片段；记录不存在 → 404。"""
    tpl = db.get_reply_template(tid)
    if not tpl:
        return '回复模板不存在', 404
    return render_template('tools/_reply_form.html', tpl=tpl, error_text='',
                           groups=[g['name'] for g in db.list_reply_groups()])


@app.post('/tools/reply-templates/')
def reply_template_create():
    form = {k: request.form.get(k, '') for k in ('group_name', 'title', 'content')}
    try:
        data = ReplyTemplateIn(**form).model_dump()
    except ValidationError as e:
        return _reply_form_error(form, e.errors())
    db.create_reply_template(data['group_name'], data['title'], data['content'])
    return _reply_board_response(group=request.form.get('return_group') or '',
                                 message='模板已创建')


@app.post('/tools/reply-templates/<int:tid>/update')
def reply_template_update(tid):
    if not db.get_reply_template(tid):
        return '回复模板不存在', 404
    form = {k: request.form.get(k, '') for k in ('group_name', 'title', 'content')}
    try:
        data = ReplyTemplateIn(**form).model_dump()
    except ValidationError as e:
        form['id'] = tid
        return _reply_form_error(form, e.errors())
    db.update_reply_template(tid, data['group_name'], data['title'], data['content'])
    return _reply_board_response(group=request.form.get('return_group') or '',
                                 message='模板已保存')


@app.post('/tools/reply-templates/<int:tid>/delete')
def reply_template_delete(tid):
    if not db.delete_reply_template(tid):
        return '回复模板不存在', 404
    return _reply_board_response(group=request.form.get('return_group') or '',
                                 message='模板已删除', close_modal=False)


@app.route('/tools/reply-templates/groups')
def reply_groups_manage():
    """分组管理模态片段（重命名/删除）。"""
    return render_template('tools/_reply_groups.html', groups=db.list_reply_groups())


@app.post('/tools/reply-templates/group/rename')
def reply_group_rename():
    old = (request.form.get('old_name') or '').strip()
    new = (request.form.get('new_name') or '').strip()
    if not old or not new:
        return '分组名不能为空', 400
    if old != new:
        db.rename_reply_group(old, new)
    return _reply_board_response(message='分组已重命名')


@app.post('/tools/reply-templates/group/delete')
def reply_group_delete():
    name = (request.form.get('group_name') or '').strip()
    if not name or name == '未分组':
        return '该分组不可删除', 400
    db.delete_reply_group(name)
    return _reply_board_response(message='分组已删除，组内模板归入「未分组」')


# ── 003 价目表（/tools/pricelist/）──

def _pricelist_active_preset_id() -> int:
    """当前请求的预设 id（?preset= 参数，含表单字段 preset_id / preset）；缺省=默认预设。"""
    raw = (request.args.get('preset') or request.form.get('preset_id')
           or request.form.get('preset') or '').strip()
    if raw.isdigit():
        pid = int(raw)
        if db.get_pricelist_preset(pid):
            return pid
    return db.get_default_pricelist_preset_id()


def _pricelist_categories(preset_id: int | None = None) -> list:
    """价目表分类顺序列表（某预设内；按 sort_order, id；含空分类）。

    项目表里出现但未登记进分类表的脏分类（历史数据）追加末尾兜底。
    """
    if preset_id is None:
        preset_id = db.get_default_pricelist_preset_id()
    cats = [c['name'] for c in db.list_pricelist_categories(preset_id)]
    seen = set(cats)
    for it in db.list_pricelist_items(include_hidden=True, preset_id=preset_id):
        c = it.get('category')
        if c and c not in seen:
            cats.append(c)
            seen.add(c)
    return cats


def _pricelist_cat_meta(preset_id: int | None = None) -> dict:
    """分类元数据映射 {name: {'visible': bool, 'item_count': int}}，供看板模板渲染显隐状态。"""
    if preset_id is None:
        preset_id = db.get_default_pricelist_preset_id()
    return {c['name']: {'visible': bool(c['visible']), 'item_count': c['item_count']}
            for c in db.list_pricelist_categories(preset_id)}


def _pricelist_board_response(message: str = '', close_modal: bool = True,
                              preset_id: int | None = None):
    """写成功统一响应：重渲染 #pl-app 整区 + HX-Trigger。"""
    if preset_id is None:
        preset_id = _pricelist_active_preset_id()
    resp = make_response(render_template(
        'tools/_pricelist_board.html',
        items=db.list_pricelist_items(include_hidden=True, preset_id=preset_id),
        categories=_pricelist_categories(preset_id),
        _cat_meta=_pricelist_cat_meta(preset_id),
        _presets=db.list_pricelist_presets(),
        active_preset_id=preset_id,
        meta=db.get_pricelist_meta(preset_id),
        img_limit=db.PRICELIST_IMAGE_LIMIT))
    resp.headers['HX-Retarget'] = '#pl-app'
    resp.headers['HX-Reswap'] = 'innerHTML'
    triggers = {}
    if close_modal:
        triggers['closeCenterModal'] = {}
    if message:
        triggers['showToast'] = {'message': message, 'type': 'success'}
    if triggers:
        # 同 _reply_board_response：HTTP 头禁止非 latin-1 字符
        resp.headers['HX-Trigger'] = json.dumps(triggers)
    return resp


def _pricelist_form_error(form: dict, errors, preset_id: int | None = None) -> tuple:
    """校验失败 → 表单片段内联错误（400）。"""
    error_text = '；'.join(err.get('msg', '') for err in errors)
    if preset_id is None:
        preset_id = _pricelist_active_preset_id()
    resp = make_response(render_template(
        'tools/_pricelist_form.html', item=form, error_text=error_text,
        categories=_pricelist_categories(preset_id), preset_id=preset_id))
    return resp, 400


def _pricelist_preview_cats(items: list, preset_id: int | None = None) -> list:
    """预览页渲染用的分类顺序：按 pricelist_categories.sort_order（与编辑页一致），
    只保留「该分类下确有项目」的分类（空分类不产生空节）。"""
    if preset_id is None:
        preset_id = db.get_default_pricelist_preset_id()
    present = {it.get('category') for it in items}
    cats = [c['name'] for c in db.list_pricelist_categories(preset_id) if c['name'] in present]
    # 兜底：项目里出现但未登记进分类表的脏分类追加末尾
    seen = set(cats)
    for it in items:
        c = it.get('category')
        if c and c not in seen:
            cats.append(c)
            seen.add(c)
    return cats


@app.route('/tools/pricelist/')
def pricelist_page():
    """价目表默认落地 = 预览菜单（2026-08-12 UX 改造：浏览模式优先）。

    多预设：?preset=<id> 选某个预设；缺省 = 默认预设。
    """
    pid = _pricelist_active_preset_id()
    _items = db.list_pricelist_items(preset_id=pid)
    _preview_cats = _pricelist_preview_cats(_items, pid)
    return render_template('tools/pricelist_preview.html',
                           tool=_tool_or_404('pricelist'),
                           items=_items,
                           ordered_cats=_preview_cats,
                           categories=_pricelist_export_cats(_items, _preview_cats),
                           meta=db.get_pricelist_meta(pid),
                           presets=db.list_pricelist_presets(),
                           active_preset_id=pid)


_PL_EXPORT_SIZES = [
    # key, label, 排版 CSS 宽, 光栅化倍率, 成品宽, 预估体积（仅展示用）
    {'key': '320',  'label': '迷你',     'width': 320, 'scale': 1, 'out': 320,  'est': '约 40–70 KB',  'note': '微信小图 / 群聊直发'},
    {'key': '480',  'label': '小',       'width': 480, 'scale': 1, 'out': 480,  'est': '约 90–150 KB', 'note': '社交平台配图 / 小红书封面'},
    {'key': '640',  'label': '中',       'width': 640, 'scale': 2, 'out': 1280, 'est': '约 250–500 KB', 'note': '浏览、转发、一般分享（现默认）'},
    {'key': '960',  'label': '大',       'width': 960, 'scale': 1, 'out': 960,  'est': '约 350–700 KB', 'note': '需要放大看细节（1× 高清）'},
    {'key': '1280', 'label': '原尺寸 2×', 'width': 640, 'scale': 2, 'out': 1280, 'est': '约 1–3 MB',    'note': '打印 / 高清存档（体积最大）'},
]


def _pricelist_export_cats(items: list, ordered_cats: list) -> list:
    """导出弹窗「导出内容」多选用：只列可见分类（空分类不列），带该分类项目数。"""
    by_cat = {}
    for it in items:
        c = it.get('category')
        if c:
            by_cat[c] = by_cat.get(c, 0) + 1
    return [{'name': c, 'count': by_cat.get(c, 0)} for c in ordered_cats if by_cat.get(c, 0) > 0]


@app.get('/tools/pricelist/export-dialog')
def pricelist_export_dialog():
    """Spec 97 卡 413：价目表导出弹窗片段（openCenterModal 注入 #center-modal-body）。

    ?preset= 当前预设；?mode=dl|cat|copy（白名单，缺省 dl）。
    片段只负责渲染（尺寸档位 / 分类多选 / 预览静态示意 / 底栏），交互归 tools.js。
    """
    pid = _pricelist_active_preset_id()
    mode = (request.args.get('mode') or 'dl').strip().lower()
    if mode not in ('dl', 'cat', 'copy'):
        mode = 'dl'
    items = db.list_pricelist_items(preset_id=pid)
    ordered_cats = _pricelist_preview_cats(items, pid)
    # 预设记忆（localStorage 里的档位/格式由前端本地读，这里给缺省值；两处保持一致）
    default_size = (request.args.get('size') or '640').strip()
    if default_size not in {s['key'] for s in _PL_EXPORT_SIZES}:
        default_size = '640'
    default_fmt = 'jpg' if (request.args.get('fmt') or '').strip().lower() == 'jpg' else 'png'
    return render_template(
        'tools/_pricelist_export_dialog.html',
        mode=mode,
        active_preset_id=pid,
        sizes=_PL_EXPORT_SIZES,
        cats=_pricelist_export_cats(items, ordered_cats),
        preview_items=[{'category': it.get('category') or '', 'name': it.get('name') or '',
                        'price': it.get('price'), 'price_max': it.get('price_max')}
                       for it in items[:6]],
        meta=db.get_pricelist_meta(pid),
        default_size=default_size,
        default_fmt=default_fmt,
    )


@app.route('/tools/pricelist/edit')
def pricelist_edit_page():
    """价目表编辑模式：按分类分节 + 拖拽排序 + 例图管理（含空分类与隐藏分类）。

    多预设：?preset=<id> 编辑某个预设；缺省 = 默认预设。
    """
    pid = _pricelist_active_preset_id()
    return render_template('tools/pricelist.html',
                           tool=_tool_or_404('pricelist'),
                           items=db.list_pricelist_items(include_hidden=True, preset_id=pid),
                           categories=_pricelist_categories(pid),
                           _cat_meta=_pricelist_cat_meta(pid),
                           _presets=db.list_pricelist_presets(),
                           active_preset_id=pid,
                           meta=db.get_pricelist_meta(pid),
                           img_limit=db.PRICELIST_IMAGE_LIMIT)


@app.route('/tools/pricelist/board')
def pricelist_board_fragment():
    """编辑看板整区片段（例图上传/删除后前端 fetch 局部刷新用；含隐藏分类）。"""
    pid = _pricelist_active_preset_id()
    return render_template('tools/_pricelist_board.html',
                           items=db.list_pricelist_items(include_hidden=True, preset_id=pid),
                           categories=_pricelist_categories(pid),
                           _cat_meta=_pricelist_cat_meta(pid),
                           _presets=db.list_pricelist_presets(),
                           active_preset_id=pid,
                           meta=db.get_pricelist_meta(pid),
                           img_limit=db.PRICELIST_IMAGE_LIMIT)


@app.route('/tools/pricelist/new')
def pricelist_item_new():
    initial_cat = (request.args.get('category') or '').strip()
    item = {'category': initial_cat} if initial_cat else None
    pid = _pricelist_active_preset_id()
    return render_template('tools/_pricelist_form.html', item=item, error_text='',
                           categories=_pricelist_categories(pid),
                           preset_id=pid)


@app.route('/tools/pricelist/<int:iid>/edit')
def pricelist_item_edit(iid):
    item = db.get_pricelist_item(iid)
    if not item:
        return '价目项目不存在', 404
    pid = int(item.get('preset_id') or db.get_default_pricelist_preset_id())
    return render_template('tools/_pricelist_form.html', item=item, error_text='',
                           categories=_pricelist_categories(pid),
                           preset_id=pid)


@app.post('/tools/pricelist/')
def pricelist_item_create():
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    pid = _pricelist_active_preset_id()
    form = {k: request.form.get(k, '') for k in ('category', 'name', 'price', 'price_max', 'unit', 'description')}
    try:
        data = PricelistItemIn(**form).model_dump()
    except ValidationError as e:
        return _pricelist_form_error(form, e.errors(), pid)
    db.create_pricelist_item(data, preset_id=pid)
    db.create_pricelist_category(data.get('category', '默认'), preset_id=pid)  # 自动登记新分类（已存在则忽略）
    return _pricelist_board_response(message='项目已创建', preset_id=pid)


@app.post('/tools/pricelist/<int:iid>/update')
def pricelist_item_update(iid):
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    existing = db.get_pricelist_item(iid)
    if not existing:
        return '价目项目不存在', 404
    pid = int(existing.get('preset_id') or db.get_default_pricelist_preset_id())
    form = {k: request.form.get(k, '') for k in ('category', 'name', 'price', 'price_max', 'unit', 'description')}
    try:
        data = PricelistItemIn(**form).model_dump()
    except ValidationError as e:
        form['id'] = iid
        return _pricelist_form_error(form, e.errors(), pid)
    db.update_pricelist_item(iid, data)
    db.create_pricelist_category(data.get('category', '默认'), preset_id=pid)  # 改分类名时自动登记（已存在则忽略）
    return _pricelist_board_response(message='项目已保存', preset_id=pid)


@app.post('/tools/pricelist/<int:iid>/inline-update')
def pricelist_item_inline_update(iid):
    """行内价格/单位编辑（只改 price / price_max / unit 三列，不碰其它字段）。返回 JSON。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    item = db.get_pricelist_item(iid)
    if not item:
        return jsonify({'success': False, 'error': '价目项目不存在'}), 404
    payload = request.get_json(silent=True) or {}

    def _num(v):
        s = str(v if v is not None else '').strip()
        if not s:
            return None
        try:
            return float(s)
        except (TypeError, ValueError):
            return None

    price = _num(payload.get('price'))
    price_max = _num(payload.get('price_max'))
    unit = str(payload.get('unit') or '').strip()[:20]
    if price is not None and price < 0:
        return jsonify({'success': False, 'error': '价格不能为负'}), 400
    if price_max is not None and price_max < 0:
        price_max = None
    if price is not None and price_max is not None and price > 0 and price_max < price:
        return jsonify({'success': False, 'error': '价格上限不能低于起价'}), 400
    db.update_pricelist_item(iid, {
        'price': price if price is not None else 0.0,
        'price_max': price_max,
        'unit': unit,
    })
    row = db.get_pricelist_item(iid)
    return jsonify({'success': True, 'price': row['price'], 'price_max': row['price_max'],
                    'unit': row['unit'], 'price_text': price_range_fmt(row)})


@app.post('/tools/pricelist/<int:iid>/delete')
def pricelist_item_delete(iid):
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    row = db.delete_pricelist_item(iid)
    if not row:
        return '价目项目不存在', 404
    pid = int(row.get('preset_id') or db.get_default_pricelist_preset_id())
    # 连带清理例图目录（对齐订单图片删除逻辑）
    item_dir = os.path.join(UPLOAD_PRICELIST_DIR, str(iid))
    if os.path.isdir(item_dir):
        shutil.rmtree(item_dir, ignore_errors=True)
    return _pricelist_board_response(message='项目已删除', close_modal=False, preset_id=pid)


@app.post('/tools/pricelist/<int:iid>/upload-example')
def pricelist_upload_example(iid):
    """例图上传（2026-08-12 多例图）：每项目最多 3 张，追加 pricelist_images 记录。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    if not db.get_pricelist_item(iid):
        return jsonify({'success': False, 'error': '项目不存在'}), 404
    if db.count_pricelist_images(iid) >= db.PRICELIST_IMAGE_LIMIT:
        return jsonify({'success': False,
                        'error': f'每个项目最多 {db.PRICELIST_IMAGE_LIMIT} 张例图'}), 400
    if 'image' not in request.files:
        return jsonify({'success': False, 'error': '未选择文件'}), 400
    file = request.files['image']
    if not file or not file.filename:
        return jsonify({'success': False, 'error': '空文件'}), 400
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_EXTS:
        return jsonify({'success': False, 'error': f'不支持的格式: {ext}'}), 400
    file.seek(0, 2)
    size = file.tell()
    file.seek(0)
    if size > HARD_UPLOAD_SIZE:
        return jsonify({'success': False,
                        'error': f'文件过大 ({size // 1024 // 1024}MB)，请压缩到 50MB 以内再上传'}), 400

    img_key = uuid.uuid4().hex[:12]
    try:
        result = process_tool_image(file, UPLOAD_PRICELIST_DIR, 'pricelist', iid, img_key)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logger.error('价目表例图上传失败 #%d: %s', iid, e)
        return jsonify({'success': False, 'error': f'图片处理失败: {e}'}), 500

    image_id = db.add_pricelist_image(iid, result['image_path'])
    return jsonify({'success': True,
                    'image_id': image_id,
                    'thumb_url': result['thumb_url'],
                    'preview_url': result['image_url']})


@app.post('/tools/pricelist/images/<int:img_id>/delete')
def pricelist_image_delete(img_id):
    """删除单张例图（2026-08-12 多例图）：删 DB 记录 + 按 img_key 清三件套文件。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    rec = db.get_pricelist_image(img_id)
    if not rec:
        return jsonify({'success': False, 'error': '图片不存在'}), 404
    db.delete_pricelist_image(img_id)
    if rec.get('image_path'):
        base = os.path.basename(rec['image_path'])  # preview_<key>.webp
        key = base[len('preview_'):].rsplit('.', 1)[0]
        item_dir = os.path.join(UPLOAD_PRICELIST_DIR, str(rec['item_id']))
        for f in glob.glob(os.path.join(item_dir, f'*_{key}.*')):
            try:
                os.remove(f)
            except OSError as e:
                logging.warning('价目表例图文件清理失败 %s: %s', f, e)
    return jsonify({'success': True})


@app.post('/tools/pricelist/images/<int:img_id>/replace')
def pricelist_image_replace(img_id):
    """Spec 96 卡 410：替换单张例图（保留 img_id / 顺序不变）。
    收 image 文件 → process_tool_image 生成新三件套 → 更新该 img_id 的 image_path
    → 按旧 img_key 清旧文件。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    rec = db.get_pricelist_image(img_id)
    if not rec:
        return jsonify({'success': False, 'error': '图片不存在'}), 404
    if 'image' not in request.files:
        return jsonify({'success': False, 'error': '未选择文件'}), 400
    file = request.files['image']
    if not file or not file.filename:
        return jsonify({'success': False, 'error': '空文件'}), 400
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_EXTS:
        return jsonify({'success': False, 'error': f'不支持的格式: {ext}'}), 400
    file.seek(0, 2)
    size = file.tell()
    file.seek(0)
    if size > HARD_UPLOAD_SIZE:
        return jsonify({'success': False,
                        'error': f'文件过大 ({size // 1024 // 1024}MB)，请压缩到 50MB 以内再上传'}), 400
    iid = rec['item_id']
    old_key = ''
    if rec.get('image_path'):
        base = os.path.basename(rec['image_path'])
        old_key = base[len('preview_'):].rsplit('.', 1)[0] if base.startswith('preview_') else ''
    img_key = uuid.uuid4().hex[:12]
    try:
        result = process_tool_image(file, UPLOAD_PRICELIST_DIR, 'pricelist', iid, img_key)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logger.error('价目表例图替换失败 #%d: %s', img_id, e)
        return jsonify({'success': False, 'error': f'图片处理失败: {e}'}), 500
    db.update_pricelist_image_path(img_id, result['image_path'])
    # 清理旧三件套文件（新文件已落盘，旧 key 的 3 张删掉）
    if old_key:
        item_dir = os.path.join(UPLOAD_PRICELIST_DIR, str(iid))
        for f in glob.glob(os.path.join(item_dir, f'*_{old_key}.*')):
            try:
                os.remove(f)
            except OSError as e:
                logging.warning('价目表例图旧文件清理失败 %s: %s', f, e)
    return jsonify({'success': True,
                    'image_id': img_id,
                    'thumb_url': result['thumb_url'],
                    'preview_url': result['image_url']})


@app.post('/tools/pricelist/images/reorder')
def pricelist_images_reorder():
    """例图拖拽排序：JSON {ids:[...]} → 204。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = request.get_json(silent=True) or {}
    ids = payload.get('ids') or []
    try:
        ids = [int(x) for x in ids]
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'ids 非法'}), 400
    db.reorder_pricelist_images(ids)
    return '', 204


@app.post('/tools/pricelist/reorder')
def pricelist_reorder():
    """拖拽排序：JSON {ids:[...]} → 204。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = request.get_json(silent=True) or {}
    ids = payload.get('ids') or []
    try:
        ids = [int(x) for x in ids]
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'ids 非法'}), 400
    db.reorder_pricelist(ids)
    return '', 204


@app.post('/tools/pricelist/categories/reorder')
def pricelist_categories_reorder():
    """分类拖拽排序：JSON {categories:[...], preset?:id} → 204。Spec 28 Task 124。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = request.get_json(silent=True) or {}
    categories = payload.get('categories') or []
    if not isinstance(categories, list):
        return jsonify({'success': False, 'error': 'categories 必须是数组'}), 400
    # 前端校验禁止逗号，后端也过滤
    categories = [str(c).strip() for c in categories if isinstance(c, str) and ',' not in c]
    pid = payload.get('preset') or _pricelist_active_preset_id()
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        pid = _pricelist_active_preset_id()
    db.reorder_pricelist_categories(categories, preset_id=pid)
    return '', 204


@app.route('/tools/pricelist/presets/new')
def pricelist_preset_new_form():
    """新建预设弹窗片段。"""
    return render_template('tools/_pricelist_preset_form.html', mode='new',
                           preset=None, error_text='')


@app.post('/tools/pricelist/presets/new')
def pricelist_preset_create():
    """新建预设（空预设可建，建完即出现在标签条）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    name = (request.form.get('name') or '').strip()[:100]
    if not name:
        return _pricelist_preset_form_error({'name': ''}, '预设名不能为空')
    title = (request.form.get('title') or '').strip()[:100] or name
    pid = db.create_pricelist_preset(name, title)
    if not pid:
        return _pricelist_preset_form_error({'name': name}, '创建失败，请检查名称')
    return _pricelist_board_response(message=f'预设「{name}」已创建', preset_id=pid)


@app.route('/tools/pricelist/presets/<int:pid>/rename')
def pricelist_preset_rename_form(pid):
    preset = db.get_pricelist_preset(pid)
    if not preset:
        return '预设不存在', 404
    return render_template('tools/_pricelist_preset_form.html', mode='rename',
                           preset=preset, error_text='')


@app.post('/tools/pricelist/presets/<int:pid>/rename')
def pricelist_preset_rename(pid):
    """重命名预设（改预设名 + 同步菜单标题为空时可选）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    preset = db.get_pricelist_preset(pid)
    if not preset:
        return '预设不存在', 404
    name = (request.form.get('name') or '').strip()[:100]
    if not name:
        return _pricelist_preset_form_error(preset, '预设名不能为空')
    db.update_pricelist_preset(pid, name=name)
    return _pricelist_board_response(message='预设已重命名', preset_id=pid)


@app.post('/tools/pricelist/presets/<int:pid>/duplicate')
def pricelist_preset_duplicate(pid):
    """复制预设（深拷贝分类/项目/例图记录）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    if not db.get_pricelist_preset(pid):
        return '预设不存在', 404
    npid = db.duplicate_pricelist_preset(pid)
    if not npid:
        return '复制失败', 400
    return _pricelist_board_response(message='预设已复制', preset_id=npid)


@app.post('/tools/pricelist/presets/<int:pid>/delete')
def pricelist_preset_delete(pid):
    """删除预设（至少保留一个；删默认预设时历史数据重指下一预设）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    presets = db.list_pricelist_presets()
    ids = [p['id'] for p in presets]
    nxt = None
    if pid in ids:
        idx = ids.index(pid)
        nxt = ids[idx + 1] if idx + 1 < len(ids) else (ids[idx - 1] if idx > 0 else None)
    ok, msg = db.delete_pricelist_preset(pid, repoint_default_to=nxt)
    if not ok:
        return jsonify({'success': False, 'error': msg}), 400
    new_pid = db.get_default_pricelist_preset_id()
    return _pricelist_board_response(message='预设已删除', preset_id=new_pid)


def _pricelist_preset_form_error(preset: dict | None, message: str):
    html = render_template('tools/_pricelist_preset_form.html',
                           mode=('rename' if preset else 'new'),
                           preset=preset or {}, error_text=message)
    return make_response(html, 400)


@app.route('/tools/pricelist/categories/new')
def pricelist_category_new_form():
    """新建分类弹窗片段（文档式表单）→ POST /tools/pricelist/categories/new。"""
    return render_template('tools/_pricelist_category_form.html', mode='new',
                           cat=None, error_text='',
                           preset_id=_pricelist_active_preset_id())


@app.post('/tools/pricelist/categories/new')
def pricelist_category_create():
    """新建分类（空分类可建，建完即出现在编辑看板）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    name = (request.form.get('name') or '').strip()
    pid = _pricelist_active_preset_id()
    ok, msg = db.create_pricelist_category(name, preset_id=pid)
    if not ok:
        return _pricelist_category_form_error({'name': name}, msg)
    return _pricelist_board_response(message=f'分类「{msg}」已创建', preset_id=pid)


@app.route('/tools/pricelist/categories/<path:name>/rename')
def pricelist_category_rename_form(name):
    """重命名分类弹窗片段。"""
    return render_template('tools/_pricelist_category_form.html', mode='rename',
                           cat={'name': name}, error_text='',
                           preset_id=_pricelist_active_preset_id())


@app.post('/tools/pricelist/categories/<path:name>/rename')
def pricelist_category_rename(name):
    """重命名分类：同步改项目表 category（同事务）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    new_name = (request.form.get('name') or '').strip()
    pid = _pricelist_active_preset_id()
    ok, msg = db.rename_pricelist_category(name, new_name, preset_id=pid)
    if not ok:
        return _pricelist_category_form_error({'name': new_name, 'old': name}, msg)
    return _pricelist_board_response(message='分类已重命名', preset_id=pid)


@app.post('/tools/pricelist/categories/<path:name>/toggle-visible')
def pricelist_category_toggle_visible(name):
    """切换分类显隐（visible：1 在成品显示 / 0 仅编辑看板可见）。返回 JSON（前端就地翻转）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    visible = 1 if (request.form.get('visible') or '').strip() == '1' else 0
    pid = _pricelist_active_preset_id()
    ok, msg = db.set_pricelist_category_visible(name, visible == 1, preset_id=pid)
    if not ok:
        return jsonify({'success': False, 'error': msg}), 404
    return jsonify({'success': True, 'visible': visible})


@app.post('/tools/pricelist/categories/<path:name>/delete')
def pricelist_category_delete(name):
    """删除空分类（有项目的分类拒绝删除 → 400 文案内联在弹窗）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    pid = _pricelist_active_preset_id()
    ok, msg = db.delete_pricelist_category(name, preset_id=pid)
    if not ok:
        return jsonify({'success': False, 'error': msg}), 400
    return jsonify({'success': True, 'message': f'分类「{name}」已删除'})


def _pricelist_category_form_error(form: dict, message: str):
    """分类表单校验失败 → 弹窗片段内联错误（400）。"""
    html = render_template('tools/_pricelist_category_form.html',
                           mode=('rename' if form.get('old') else 'new'),
                           cat={'name': form.get('old') or form.get('name') or '',
                                'new_name': form.get('name', '')},
                           error_text=message,
                           preset_id=_pricelist_active_preset_id())
    return make_response(html, 400)


@app.post('/tools/pricelist/meta')
def pricelist_save_meta():
    """菜单元信息（标题/附注）存预设行（pricelist_presets.title/note）；
    默认预设同时回写 settings.pricelist_meta 旧键兼容。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    title = (request.form.get('title') or '').strip()[:100]
    note = (request.form.get('note') or '').strip()[:500]
    pid = _pricelist_active_preset_id()
    db.update_pricelist_preset(pid, title=title, note=note)
    if pid == db.get_default_pricelist_preset_id():
        db.update_settings({'pricelist_meta': json.dumps(
            {'title': title, 'note': note}, ensure_ascii=False)})
    return jsonify({'success': True, 'preset_id': pid})


@app.route('/tools/pricelist/preview')
def pricelist_preview_legacy():
    """旧预览链接兼容：预览已反转为默认落地页（2026-08-12 UX 改造）。"""
    return redirect('/tools/pricelist/', code=301)


# ═══════════════════════════════════════════════════════════
# Spec 23 小票打印机（D3 双模式：/ 预览默认页、/edit 编辑）
# ═══════════════════════════════════════════════════════════

def _receipt_bg_abs(rel_path: str) -> str:
    """小票背景相对路径 → 绝对路径（basename 防穿越，限定 bg 目录）。"""
    return os.path.join(UPLOAD_RECEIPT_DIR, 'bg', os.path.basename(rel_path or ''))


def _receipt_remove_bg_file(rel_path: str) -> None:
    """删背景文件（Windows 句柄瞬时占用时重试一次；失败记日志不阻断业务）。"""
    abs_path = _receipt_bg_abs(rel_path)
    for attempt in range(2):
        try:
            os.remove(abs_path)
            return
        except OSError as e:
            if attempt == 0:
                time.sleep(0.2)
                continue
            logging.warning('小票背景文件清理失败 %s: %s', rel_path, e)


_RC_EXPORT_SIZES = [
    # key, label, 排版 CSS 宽, 光栅化倍率, 成品宽, 预估体积（仅展示用）—— 与 _PL_EXPORT_SIZES 同档
    {'key': '320',  'label': '迷你',     'width': 320, 'scale': 1, 'out': 320,  'est': '约 20–40 KB',   'note': '微信小图 / 群聊直发'},
    {'key': '480',  'label': '小',       'width': 480, 'scale': 1, 'out': 480,  'est': '约 40–80 KB',   'note': '社交平台配图'},
    {'key': '640',  'label': '中',       'width': 640, 'scale': 2, 'out': 1280, 'est': '约 120–200 KB', 'note': '浏览、转发（现默认）'},
    {'key': '960',  'label': '大',       'width': 960, 'scale': 1, 'out': 960,  'est': '约 180–320 KB', 'note': '放大看细节（1× 高清）'},
    {'key': '1280', 'label': '原尺寸 2×', 'width': 640, 'scale': 2, 'out': 1280, 'est': '约 400–700 KB', 'note': '打印 / 高清存档'},
]


@app.get('/tools/receipt/export-dialog')
def receipt_export_dialog():
    """Spec 98 卡 417：小票打印机导出弹窗片段（openCenterModal 注入 #center-modal-body）。

    ?mode=dl|print|copy（白名单，缺省 dl）；?size= 档位；?fmt=png|jpg。
    片段只负责渲染（导出方式 / 尺寸 5 档 / 高级 / 静态预览 / 底栏），交互归 receipt.js。
    """
    mode = (request.args.get('mode') or 'dl').strip().lower()
    if mode not in ('dl', 'print', 'copy'):
        mode = 'dl'
    default_size = (request.args.get('size') or '640').strip()
    if default_size not in {s['key'] for s in _RC_EXPORT_SIZES}:
        default_size = '640'
    default_fmt = 'jpg' if (request.args.get('fmt') or '').strip().lower() == 'jpg' else 'png'
    default_way = 'print' if (request.args.get('way') or '').strip().lower() == 'print' else 'dl'
    draft = db.get_receipt_draft()
    meta = draft.get('meta') or {}
    items = draft.get('items') or []
    return render_template(
        'tools/_receipt_export_dialog.html',
        mode=mode,
        sizes=_RC_EXPORT_SIZES,
        meta=meta,
        preview_items=[{'name': it.get('name') or '', 'qty': it.get('qty') or 1}
                       for it in items[:6]],
        default_size=default_size,
        default_fmt=default_fmt,
        default_way=default_way,
    )


@app.route('/tools/receipt/')
def receipt_preview_page():
    """小票预览/打印模式（D15 零编辑控件）：注入草稿 JSON + 模板列表（侧边栏快速切换），receipt.js 单源渲染。"""
    return render_template('tools/receipt.html',
                           tool=_tool_or_404('receipt'),
                           draft=db.get_receipt_draft(),
                           templates=db.list_receipt_templates())


@app.route('/tools/receipt/edit')
def receipt_edit_page():
    """小票编辑模式（D13 价目表只读注入 datalist + 模板列表 + Spec 24 单品倍率预设）。"""
    return render_template('tools/receipt_edit.html',
                           tool=_tool_or_404('receipt'),
                           draft=db.get_receipt_draft(),
                           pricelist=db.list_pricelist_items(),
                           templates=db.list_receipt_templates(),
                           mult_presets=db.get_receipt_mult_presets())


@app.post('/tools/receipt/draft')
def receipt_draft_save():
    """草稿整体保存（D4）：JSON → ReceiptDraftIn → 全删全插。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '非法来源'}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'success': False, 'errors': [
            {'loc': [], 'msg': '请求体必须是 JSON 对象'}]}), 400
    try:
        data = ReceiptDraftIn(**payload).model_dump()
    except ValidationError as e:
        # errors() 内 ctx 含 ValueError 实例不可 JSON 序列化，只取 loc/msg
        errs = [{'loc': list(map(str, err.get('loc') or [])), 'msg': str(err.get('msg') or '')}
                for err in e.errors()]
        return jsonify({'success': False, 'errors': errs}), 400
    db.save_receipt_draft(data)
    return jsonify({'success': True})


@app.post('/tools/receipt/mult-presets')
def receipt_mult_presets_save():
    """Spec 24：保存单品倍率快捷预设列表（名称+倍率均可自定义，整体覆盖）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '非法来源'}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'success': False, 'error': '请求体必须是 JSON 对象'}), 400
    presets_raw = payload.get('presets')
    if not isinstance(presets_raw, list):
        return jsonify({'success': False, 'error': 'presets 必须是数组'}), 400
    try:
        presets = [ReceiptMultPresetIn(**p).model_dump() for p in presets_raw]
    except ValidationError as e:
        errs = [{'loc': list(map(str, err.get('loc') or [])), 'msg': str(err.get('msg') or '')}
                for err in e.errors()]
        return jsonify({'success': False, 'errors': errs}), 400
    db.save_receipt_mult_presets(presets)
    return jsonify({'success': True})


@app.post('/tools/receipt/upload-image')
def receipt_upload_image():
    """主图/footer 插图上传（target=main|footer）。

    gray=convert('L') / dither=convert('1') / color=保留原色，再走三级产物链；
    footer 插图（2026-08-13 用户需求 3）默认彩色，渲染在总计与感谢语之间。
    """
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '非法来源'}), 403
    target = request.form.get('target') or 'main'
    if target not in ('main', 'footer'):
        return jsonify({'success': False, 'error': 'target 必须是 main 或 footer'}), 400
    mode = request.form.get('mode') or ('dither' if target == 'main' else 'color')
    if mode not in ('gray', 'dither', 'color'):
        return jsonify({'success': False, 'error': 'mode 必须是 gray、dither 或 color'}), 400
    path_field = 'image_path' if target == 'main' else 'footer_image_path'
    mode_field = 'image_mode' if target == 'main' else 'footer_image_mode'
    if 'image' not in request.files:
        return jsonify({'success': False, 'error': '未选择文件'}), 400
    file = request.files['image']
    if not file or not file.filename:
        return jsonify({'success': False, 'error': '空文件'}), 400
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_EXTS:
        return jsonify({'success': False, 'error': f'不支持的格式: {ext}'}), 400
    file.seek(0, 2)
    size = file.tell()
    file.seek(0)
    if size > HARD_UPLOAD_SIZE:
        return jsonify({'success': False,
                        'error': f'文件过大 ({size // 1024 // 1024}MB)，请压缩到 50MB 以内再上传'}), 400
    try:
        # A-59-2：内容非法/损坏 → ValueError → 400，不再落 except Exception → 500
        img = decode_image_bytes(file.read())
        if mode == 'gray':
            img = img.convert('L').convert('RGB')
        elif mode == 'dither':
            img = img.convert('1').convert('RGB')
        else:  # color：保留原色，仅统一色彩空间（PNG 透明底转白底）
            img = img.convert('RGB')
        out_ext = '.png' if ext == '.png' else '.jpg'
        buf = io.BytesIO()
        img.save(buf, 'PNG' if out_ext == '.png' else 'JPEG', quality=90)
        buf.seek(0)
        bw_fs = FileStorage(stream=buf, filename='receipt_img' + out_ext)
        # 替换旧图：先删旧三件套
        old_rel = db.get_receipt_draft()['style'].get(path_field) or ''
        if old_rel:
            old_key = os.path.basename(old_rel)[len('preview_'):].rsplit('.', 1)[0]
            for f in glob.glob(os.path.join(UPLOAD_RECEIPT_DIR, 'draft', f'*_{old_key}.*')):
                try:
                    os.remove(f)
                except OSError as e:
                    logging.warning('小票旧主图清理失败 %s: %s', f, e)
        img_key = uuid.uuid4().hex[:12]
        result = process_tool_image(bw_fs, UPLOAD_RECEIPT_DIR, 'receipt', 'draft', img_key)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logger.error('小票主图上传失败: %s', e)
        return jsonify({'success': False, 'error': f'图片处理失败: {e}'}), 500
    draft = db.get_receipt_draft()
    draft['style'][path_field] = result['image_path']
    draft['style'][mode_field] = mode
    db.save_receipt_draft(draft)
    return jsonify({'success': True, 'image_url': result['image_url'],
                    'thumb_url': result['thumb_url'], 'img_key': img_key, 'target': target})


@app.post('/tools/receipt/remove-image')
def receipt_remove_image():
    """删主图/footer 插图三件套 + draft 对应路径置空（target=main|footer，query 或 form 传参）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '非法来源'}), 403
    target = request.args.get('target') or request.form.get('target') or 'main'
    if target not in ('main', 'footer'):
        return jsonify({'success': False, 'error': 'target 必须是 main 或 footer'}), 400
    path_field = 'image_path' if target == 'main' else 'footer_image_path'
    draft = db.get_receipt_draft()
    old_rel = draft['style'].get(path_field) or ''
    if old_rel:
        old_key = os.path.basename(old_rel)[len('preview_'):].rsplit('.', 1)[0]
        for f in glob.glob(os.path.join(UPLOAD_RECEIPT_DIR, 'draft', f'*_{old_key}.*')):
            try:
                os.remove(f)
            except OSError as e:
                logging.warning('小票图片文件清理失败 %s: %s', f, e)
    draft['style'][path_field] = ''
    db.save_receipt_draft(draft)
    return jsonify({'success': True})


@app.post('/tools/receipt/upload-bg')
def receipt_upload_bg():
    """背景上传（D10：单文件，最长边 1600 缩放转 RGB，JPEG q85 / PNG 保持）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '非法来源'}), 403
    if 'image' not in request.files:
        return jsonify({'success': False, 'error': '未选择文件'}), 400
    file = request.files['image']
    if not file or not file.filename:
        return jsonify({'success': False, 'error': '空文件'}), 400
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_EXTS:
        return jsonify({'success': False, 'error': f'不支持的格式: {ext}'}), 400
    file.seek(0, 2)
    size = file.tell()
    file.seek(0)
    if size > HARD_UPLOAD_SIZE:
        return jsonify({'success': False,
                        'error': f'文件过大 ({size // 1024 // 1024}MB)，请压缩到 50MB 以内再上传'}), 400
    try:
        from PIL import Image  # noqa: F401  后续 LANCZOS 缩放需要
        # A-59-2：内容非法/损坏 → ValueError → 400，不再落 except Exception → 500
        img = decode_image_bytes(file.read()).convert('RGB')
        w, h = img.size
        if max(w, h) > 1600:
            ratio = 1600 / max(w, h)
            img = img.resize((int(w * ratio), int(h * ratio)), Image.LANCZOS)
        bg_dir = os.path.join(UPLOAD_RECEIPT_DIR, 'bg')
        os.makedirs(bg_dir, exist_ok=True)
        bg_key = uuid.uuid4().hex[:8]
        if ext == '.png':
            fname = f'bg_{bg_key}.png'
            img.save(os.path.join(bg_dir, fname), 'PNG')
        else:
            fname = f'bg_{bg_key}.jpg'
            img.save(os.path.join(bg_dir, fname), 'JPEG', quality=85)
    except ValueError as e:
        logger.warning('小票背景上传被拒（内容非法）: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logger.error('小票背景上传失败: %s', e)
        return jsonify({'success': False, 'error': f'图片处理失败: {e}'}), 500
    # 旧背景：无模板引用则删文件（§3.7 引用检查）
    draft = db.get_receipt_draft()
    old_rel = draft['style'].get('bg_path') or ''
    if old_rel and not db.receipt_bg_referenced(os.path.basename(old_rel)):
        _receipt_remove_bg_file(old_rel)
    rel = f'receipt/bg/{fname}'
    draft['style']['bg_path'] = rel
    db.save_receipt_draft(draft)
    return jsonify({'success': True, 'bg_url': '/uploads/' + rel})


@app.post('/tools/receipt/remove-bg')
def receipt_remove_bg():
    """删背景文件（无模板引用时）+ bg_path 置空回退默认纹理。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '非法来源'}), 403
    draft = db.get_receipt_draft()
    old_rel = draft['style'].get('bg_path') or ''
    if old_rel and not db.receipt_bg_referenced(os.path.basename(old_rel)):
        _receipt_remove_bg_file(old_rel)
    draft['style']['bg_path'] = ''
    db.save_receipt_draft(draft)
    return jsonify({'success': True})


# Spec 40（D2/D3）：小票模板文案白名单及各自长度上限（item_label 10 字，其余 200）
_RECEIPT_TPL_TEXT_MAXLEN = {'shop_name': 200, 'subtitle': 200, 'contact': 200,
                            'footer': 200, 'item_label': 10}


@app.post('/tools/receipt/templates')
def receipt_template_create():
    """保存样式模板（D14：只存 style + 文案，丢弃制品/计算参数/日期/单号）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '非法来源'}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'success': False, 'error': '请求体必须是 JSON 对象'}), 400
    name = str(payload.get('name') or '').strip()
    if not name or len(name) > 50:
        return jsonify({'success': False, 'error': '模板名称必填（≤50 字）'}), 400
    cfg_in = payload.get('config') or {}
    try:
        style = ReceiptStyleIn(**(cfg_in.get('style') or {})).model_dump()
    except ValidationError:
        style = ReceiptStyleIn().model_dump()
    texts_in = cfg_in.get('texts') or {}
    # Spec 40（D2）：item_label 入模板白名单；长度对齐 D3 的 10 字，其余文案键 200
    texts = {k: str(texts_in.get(k) or '')[:_RECEIPT_TPL_TEXT_MAXLEN.get(k, 200)]
             for k in _RECEIPT_TPL_TEXT_MAXLEN}
    tid = db.create_receipt_template(name, {'style': style, 'texts': texts})
    return jsonify({'success': True, 'id': tid})


@app.post('/tools/receipt/templates/<int:tid>/apply')
def receipt_template_apply(tid):
    """应用模板（D14：只合并 style+文案；背景文件缺失 → 回退默认 + bg_fallback 标记）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '非法来源'}), 403
    tpl = db.get_receipt_template(tid)
    if not tpl:
        return jsonify({'success': False, 'error': '模板不存在'}), 404
    cfg = tpl['config'] or {}
    draft = db.get_receipt_draft()
    style = dict(draft['style'])
    style.update(cfg.get('style') or {})
    bg_fallback = False
    bg_rel = style.get('bg_path') or ''
    if bg_rel and not os.path.isfile(_receipt_bg_abs(bg_rel)):
        style['bg_path'] = ''
        bg_fallback = True
    draft['style'] = style
    for k, v in (cfg.get('texts') or {}).items():
        if k in _RECEIPT_TPL_TEXT_MAXLEN:
            draft['meta'][k] = str(v or '')
    db.save_receipt_draft(draft)
    return jsonify({'success': True, 'bg_fallback': bg_fallback})


@app.post('/tools/receipt/templates/<int:tid>/delete')
def receipt_template_delete(tid):
    """删模板（背景文件不联动删：可能被当前草稿引用）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '非法来源'}), 403
    if not db.delete_receipt_template(tid):
        return jsonify({'success': False, 'error': '模板不存在'}), 404
    return jsonify({'success': True})


@app.route('/orders/<int:order_id>/edit')
def order_edit(order_id):
    order = db.get_order(order_id)
    if not order:
        return "订单不存在", 404
    # Spec 58 阶段 2：回收站中的订单不可编辑——先恢复再改（避免在「不计入
    # 统计」的隐身态下改动派生值，恢复后口径难以复核）。详情页有恢复入口。
    if order.get('deleted_at'):
        return redirect(url_for('order_detail', order_id=order_id))
    _calc_pct_for_display(order)
    _inject_stage_flow_parsed(order)
    customers = db.list_customers()
    sources, types = _get_existing_values()
    inline = request.args.get('inline') == '1'
    # 编辑表单两形态：编辑弹窗（inline=1）+ 完整页；
    # 模态只做新建；?modal=1 编辑入口已随 form_modal_edit.html 一并退役
    # （openOrderModal 现委托 openEditDrawer）。
    images = db.get_order_images(order_id)
    template = 'orders/form_inline.html' if inline else 'orders/form.html'
    # Spec 69 卡 308：编辑页「收款明细」只读说明与「费用调整」摘要需要笔数/汇总上下文
    #（与详情页同源函数；整页与编辑弹窗共用同一份数据，仅展示，不改变保存链路）
    form_ctx = {}
    if (order.get('payment_mode') or 'simple') == 'installment':
        form_ctx.update(_payments_ctx(order))
        form_ctx.update(_plans_ctx(order))
    form_ctx.update(_fee_adjustments_ctx(order))
    # Spec 70 §3.8（D17/D18）：编辑弹窗顶部状态条需要「已到账/应收/还差」+ 完成态判断；
    # 与详情页/速览同源（_wf_calc_ctx），只读展示，不参与保存。
    form_ctx['wf_calc'] = _wf_calc_ctx(order, form_ctx.get('fee_adj_summary'),
                                       received=db.get_received_amount(order_id))
    # Spec 87：收款结构（定金模式 / 多笔自定义 / 无）供弹窗状态条显示双勾选
    form_ctx['plan_structure'] = db.get_plan_structure(order_id)
    # Spec 88：编辑页/弹窗里的三块收款明细可编辑——前缀 pe-（整页）/ ed-（弹窗），
    # 避免与详情页（无前缀）卡片 id 冲突；详情页那份仍是原 id 的只读版。
    form_ctx['card_prefix'] = 'ed-' if inline else 'pe-'
    db.ensure_display_schemes_migrated()
    form_ctx['display_scheme'] = db.describe_display_scheme('edit')
    return render_template(template, order=order, customers=customers,
                           existing_sources=sources, existing_types=types, is_new=False,
                           images=images, **form_ctx)


@app.route('/customers')
def customers_list():
    search = request.args.get('search')
    sort = request.args.get('sort')
    direction = request.args.get('dir')
    customers = db.list_customers(search=search, sort=sort, direction=direction)
    return render_template('customers/list.html', customers=customers, search=search,
                           sort=sort, direction=direction)


@app.route('/customers/<int:customer_id>')
def customer_detail(customer_id):
    customer = db.get_customer(customer_id)
    if not customer:
        return "客户不存在", 404
    orders = db.get_customer_orders(customer_id)
    images = db.get_customer_images(customer_id)
    return render_template('customers/detail.html', customer=customer, orders=orders, images=images)


@app.route('/customers/new')
def customer_new():
    return render_template('customers/form.html', customer=None, is_new=True,
                           vip_discount_presets=db.get_vip_discount_presets())  # Spec19


@app.route('/customers/<int:customer_id>/edit')
def customer_edit(customer_id):
    customer = db.get_customer(customer_id)
    if not customer:
        return "客户不存在", 404
    return render_template('customers/form.html', customer=customer, is_new=False,
                           vip_discount_presets=db.get_vip_discount_presets())  # Spec19


@app.route('/gallery')
def gallery_view():
    """画廊视图 — 瀑布流展示有图片的订单（P13c 起图片经 /api/gallery 分批加载）"""
    stages = db.get_choices('stage')
    sources = db.get_choices('source')
    types = db.get_choices('commission_type')
    customers = db.list_customers()
    return render_template('gallery.html', stages=stages,
                           sources=sources, types=types, customers=customers)


@app.route('/api/gallery')
def api_gallery():
    """画廊分页接口（P13c）：offset/limit 分批 + 4 个筛选参数服务端化"""
    filters = _normalize_enum_filters({
        'stage': request.args.get('stage'),
        'source': request.args.get('source'),
        'customer': request.args.get('customer'),
        'type': request.args.get('type'),
    })
    filters = {k: v for k, v in filters.items() if v}
    try:
        offset = max(0, int(request.args.get('offset', 0)))
        limit = min(100, max(1, int(request.args.get('limit', 24))))
    except (TypeError, ValueError):
        offset, limit = 0, 24
    items, total = db.list_gallery_page(filters, offset=offset, limit=limit)
    return jsonify({
        'items': [{
            'id': o['id'],
            'image_id': o['image_id'],
            'img': o['image_url'],
            'full': ('/uploads/' + o['image_path']) if o['image_path'] else o['image_url'],
            'title': o['project_name'],
            'customer': o['customer_name'],
            'stage': o['current_stage'],
            'stage_label': db.enum_label('stage', o['current_stage']),
            'income': o['income'],
        } for o in items],
        'total': total,
        'offset': offset,
        'limit': limit,
    })


@app.route('/orders/<int:order_id>/images/<int:image_id>/gallery', methods=['POST'])
def set_image_gallery_visibility(order_id: int, image_id: int):
    """Spec 38（卡 196）：切换单张画廊可见位。body {"visible": 0|1}。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    body = request.get_json(silent=True) or {}
    visible = body.get('visible')
    if str(visible) not in ('0', '1'):
        return jsonify({'success': False, 'error': 'visible 须为 0 或 1'}), 400
    if not db.set_image_gallery_flag(order_id, image_id, int(visible)):
        return jsonify({'success': False,
                        'error': '图片不存在或不属于该订单'}), 404
    return jsonify({'success': True,
                    'data': {'image_id': image_id, 'show_in_gallery': int(visible)}})


# ═══════════════════════════════════════════════════════════
# 数据操作路由 (POST)
# ═══════════════════════════════════════════════════════════

def _needs_overdue_archive_confirm(order):
    """P18-F7：订单排单截止日期已过（today > scheduled_end）且未归档，
    则保存后应弹出归档确认（等同点击 A2「归档」按钮），复用 P15b 逾期确认链。

    不限制 current_stage：任何阶段的订单只要截止日期早于当前时间且未归档，
    点「保存修改」（A1）即触发归档确认弹窗（A2 效果），由用户决定是否归档。

    与「完成+已结清静默归档」语义并存：已归档(is_archived==1)不再提示。
    """
    if not order:
        return False
    if order.get('is_archived'):
        return False
    ed = order.get('scheduled_end')
    if not ed:
        return False
    try:
        # #40 P1：兼容精确时间模式 'YYYY-MM-DDTHH:MM'，取前 10 位按日期解析
        return date.today() > date.fromisoformat(str(ed).strip()[:10])
    except (TypeError, ValueError):
        logging.warning("_should_confirm_archive: 无法解析 scheduled_end=%r", ed)
        return False


def _needs_work_hours_prompt(order):
    """P20d：订单进入完成终态（非退单）且开关开、未录工时、未排除统计 → 弹补录工时窗。

    双路径共用：看板/快速切换 stage 端点 + 编辑表单 inline 保存。
    """
    if not order:
        return False
    try:
        enabled = db.get_all_settings().get('hourly_rate_enabled', '1') == '1'
    except Exception as e:
        logging.error("_needs_work_hours_prompt: 读取设置失败 %s", e)
        return False
    if not enabled:
        return False
    stage = order.get('current_stage') or ''
    if not db.is_terminal_stage(stage) or db.is_refund_stage(stage):
        return False
    if order.get('work_hours'):
        return False
    if order.get('exclude_hourly'):
        return False
    return True


# ── 卡 186（G7）：Pydantic 校验错误 → 中文用户提示 ──────────────────
# 字段中文标签直接取自订单/客户表单模板（templates/orders/form.html、
# templates/customers/form.html）的 <label>，避免另造一份与表单不同步的字典。
_FIELD_LABELS_ZH = {
    'project_name': '项目名称', 'source': '来源', 'commission_type': '类别',
    'current_stage': '阶段', 'payment_status': '收款状态', 'payment_mode': '收款方式',
    'is_commercial': '用途', 'deposit': '定金', 'balance': '尾款',
    'platform_fee': '手续费', 'platform_fee_pct': '手续费比例', 'discount_pct': '折扣',
    'scheduled_start': '排单开始', 'scheduled_end': '排单截止', 'page_deadline': '页面截稿日',
    'estimated_hours': '预估工时', 'work_hours': '实际工时', 'notes': '备注',
    'platform_url': '链接', 'customer_id': '客户', 'repeat_count': '复购次数',
    'name': '客户名称', 'preferences': '偏好', 'tags': '标签', 'is_vip': 'VIP',
    'paid_at': '到账日期', 'amount': '金额',
}
# Pydantic 错误 type → 中文摘要（未覆盖类型走通用兜底，绝不透英文原文）
_ERROR_TYPE_ZH = {
    'missing': '为必填项', 'string_too_short': '不能为空', 'string_too_long': '超出长度限制',
    'greater_than_equal': '不能小于下限', 'greater_than': '必须大于下限',
    'less_than_equal': '不能大于上限', 'less_than': '必须小于上限',
    'int_parsing': '须为整数', 'float_parsing': '须为数字', 'decimal_parsing': '须为数字',
    'bool_parsing': '须为是或否', 'literal_error': '取值不合法',
    'date_parsing': '日期格式有误', 'date_from_datetime_parsing': '日期格式有误',
    'datetime_parsing': '日期时间格式有误',
}


def _has_cjk(text: str) -> bool:
    return any('\u4e00' <= c <= '\u9fff' for c in text)


def _validation_error_response(errors: list, status: int = 400) -> tuple:
    """把 Pydantic errors() 转成一句中文整页提示（保持既有 400 整页文本契约）。

    - 原始英文错误按 R2 记 logging.warning（保留可诊断性）
    - value_error（自定义校验器）透传其中文原因；其余按字段标签 + type 中文摘要组装
    - 未覆盖的 type / 非中文原因 → 通用中文兜底，绝不把英文原文或 pydantic.dev 链接透给用户
    """
    logging.warning("表单校验失败（原始 Pydantic 错误）: %s", errors)
    parts: list[str] = []
    for err in errors:
        loc = err.get('loc') or ()
        field = next((str(x) for x in reversed(loc) if x != '__root__'), '')
        label = _FIELD_LABELS_ZH.get(field, '')
        etype = err.get('type', '')
        msg = str(err.get('msg', ''))
        if etype == 'value_error':
            reason = msg[len('Value error, '):] if msg.startswith('Value error, ') else msg
            if _has_cjk(reason):
                parts.append(reason)
                continue
        zh = _ERROR_TYPE_ZH.get(etype)
        if zh:
            parts.append(f"{label}{zh}" if label else zh)
        elif label:
            parts.append(f"{label}填写有误")
    summary = '；'.join(dict.fromkeys(parts)) if parts else '请检查填写内容'
    return f"数据校验失败：{summary}", status


def _normalize_order_form(form_data: dict) -> None:
    """订单表单（新建/更新）共用的字段归一（审计 R2-1）。

    - customer_id / platform_fee_pct / platform_amount：空字符串 → None；
    - 不从前端接收 is_repeat / repeat_count（后台自动算）。
    """
    if form_data.get('customer_id', '').strip() == '':
        form_data['customer_id'] = None
    if form_data.get('platform_fee_pct', '').strip() == '':
        form_data['platform_fee_pct'] = None
    if 'platform_amount' in form_data and str(form_data.get('platform_amount') or '').strip() == '':
        form_data['platform_amount'] = None
    form_data.pop('is_repeat', None)
    form_data.pop('repeat_count', None)


@app.post('/orders')
def create_order():
    form_data = dict(request.form)
    is_modal = form_data.pop('modal', None) == '1'
    # 共用字段归一（审计 R2-1）：customer_id / platform_fee_pct / platform_amount 空串（→ None）、
    # is_repeat / repeat_count 前端不入库
    _normalize_order_form(form_data)
    # Spec12：先单独解析/校验 stage_flow（JSON 字符串），失败立即 400
    stage_flow_raw = form_data.get('stage_flow')
    try:
        stage_flow_json = db.parse_stage_flow_from_form(stage_flow_raw)
    except ValueError as e:
        return f"阶段流程校验失败: {e}", 400
    # 校验通过的 JSON 字符串回填到 form_data；未传/空串时为 None → db 层用默认流程
    form_data['stage_flow'] = stage_flow_json
    try:
        data = OrderCreate(**form_data).model_dump()
    except ValidationError as e:
        return _validation_error_response(e.errors())

    # 转换 bool → int
    data['is_commercial'] = 1 if data['is_commercial'] else 0

    # P19-F5：创建订单（+可选模板保存）单事务，全成或全败
    save_as_template = request.form.get('save_as_template') in ('1', 'on', 'true')
    template_name = (request.form.get('template_name', '') or '').strip()
    try:
        if save_as_template and template_name:
            order_id = db.create_order_with_template(
                data, template_name, db._snapshot_template_data(request.form))
        else:
            order_id = db.create_order(data)
    except ValueError as e:
        # Spec 49 / D11：新建分期单「出生即已结算」等创建期守卫拒绝（整单回滚）
        return str(e), 400

    # P18-F7：保存后判定是否需过期归档确认
    saved = db.get_order(order_id)
    needs_confirm = _needs_overdue_archive_confirm(saved)

    if is_modal:
        if needs_confirm:
            return render_template('partials/archive_overdue_confirm.html', order=saved, now_month=date.today().strftime('%Y-%m'))
        # 返回成功页面并触发关闭
        project_name_escaped = data['project_name'].replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')
        return render_template('partials/modal_success.html', order_id=order_id, project_name=project_name_escaped)

    if needs_confirm:
        return redirect(url_for('order_detail', order_id=order_id, archive_confirm=1))
    return redirect(url_for('order_detail', order_id=order_id))


@app.post('/orders/<int:order_id>/edit')
def update_order(order_id):
    # #40 P4：不存在的订单直接 404，而非静默"假装成功"
    order = db.get_order(order_id)
    if not order:
        return "订单不存在", 404
    # Spec 58 阶段 2 + A-59-4：回收站中的订单不可编辑，须先恢复再改
    # （此前仅 GET /edit 有此守卫、POST /edit 缺失，致回收站内单被静默修改）
    if order.get('deleted_at'):
        return redirect(url_for('order_detail', order_id=order_id))

    form_data = dict(request.form)
    is_inline = form_data.pop('inline', None) == '1'
    is_modal = form_data.pop('modal', None) == '1'

    # 共用字段归一（审计 R2-1）：customer_id / platform_fee_pct / platform_amount 空串（→ None）、
    # is_repeat / repeat_count 前端不入库
    _normalize_order_form(form_data)
    # Spec12：先单独解析/校验 stage_flow（JSON 字符串），失败立即 400
    # 与 create_order 区别：前端可能不传 stage_flow（表示不修改）→ 保持 form_data 不含该键
    if 'stage_flow' in form_data:
        stage_flow_raw = form_data.pop('stage_flow')
        try:
            stage_flow_json = db.parse_stage_flow_from_form(stage_flow_raw)
        except ValueError as e:
            return f"阶段流程校验失败: {e}", 400
        # 回填规范化后的 JSON；空串时 stage_flow_json=None → db 层把快照清空（回退默认流程）
        form_data['stage_flow'] = stage_flow_json

    try:
        # A-59-1 修复：仅导出表单实际提供的字段（exclude_unset），
        # 未提供的字段交由 db.update_order 的部分更新语义保持库内现状，
        # 不再被 Pydantic 默认值静默重置（避免金额/枚举被覆盖写 0）。
        data = OrderUpdate(**form_data).model_dump(exclude_unset=True)
    except ValidationError as e:
        return _validation_error_response(e.errors())

    # 转换 bool → int（is_archived 为 None 时不写入，保留现有归档状态）
    if 'is_commercial' in data:
        data['is_commercial'] = 1 if data['is_commercial'] else 0
    if data.get('is_archived') is not None:
        data['is_archived'] = 1 if data['is_archived'] else 0
    else:
        data.pop('is_archived', None)

    # 移除 None 值，但保留 customer_id / platform_fee_pct / stage_flow / discount_pct / discount_rounding
    # （None 表示清空/无手续费/清空流程快照/清空折扣，需传到 db 层；其他 None 字段视为未传）
    data = {k: v for k, v in data.items() if v is not None or k in ('customer_id', 'platform_fee_pct', 'stage_flow', 'discount_pct', 'discount_rounding')}  # Spec19：discount_pct None = 不打折（D2）；Spec 83

    # Spec 26：update_order 返回 (ok, err)——防错守卫拒绝（金额冲突/切换保护/免收互斥）
    # 时整单未落库，这里转 400 提示（对齐本路由 stage_flow/ValidationError 的 400 风格）
    ok, err = db.update_order(order_id, data)
    if not ok:
        return err or '保存失败', 400

    # P18-F7：保存后判定是否需过期归档确认
    saved = db.get_order(order_id)
    needs_confirm = _needs_overdue_archive_confirm(saved)

    # 如果是内联编辑，返回刷新触发器
    if is_inline:
        resp = jsonify({'success': True, 'order_id': order_id})
        # P20d：完成终态未录工时 → 先弹补录窗；promptWorkHours 放第一个 key，
        # 其监听器先执行设 flag，orderUpdated 的归档确认链由前端串行接续（不并发）
        triggers = {}
        if _needs_work_hours_prompt(saved):
            triggers['promptWorkHours'] = {'id': order_id, 'name': saved.get('project_name') or ''}
        # 携带 archiveConfirm 让前端在编辑弹窗关闭后打开归档确认
        triggers['orderUpdated'] = {'archiveConfirm': order_id} if needs_confirm else {}
        resp.headers['HX-Trigger'] = json.dumps(triggers)
        return resp

    # 如果是模态框编辑，关闭弹窗并刷新
    if is_modal:
        if needs_confirm:
            return render_template('partials/archive_overdue_confirm.html', order=saved, now_month=date.today().strftime('%Y-%m'))
        return """<div style="text-align:center;padding:32px;">
            <div style="margin-bottom:16px;color:var(--color-success);"><i data-lucide="check" width="48" height="48"></i></div>
            <h2 style="margin-bottom:8px;">订单已更新</h2>
            <p style="color:var(--color-text-secondary);margin-bottom:24px;">#{}</p>
            <script>setTimeout(function(){closeCenterModal();}, 800);</script>
            <button class="btn btn-primary" onclick="closeCenterModal()">关闭</button>
        </div>""".replace('#{}', f'#{order_id}')

    if needs_confirm:
        return redirect(url_for('order_detail', order_id=order_id, archive_confirm=1))
    return redirect(url_for('order_detail', order_id=order_id))


# ── Spec 37 收款约定（尾款台账）路由：阶段 0 只做数据与接口，界面接线归卡 200 ──

def _plans_resp(order_id: int, action: str, message: str, status: int = 200):
    """约定写操作成功响应：JSON + HX-Trigger（showToast + plansChanged，
    前端监听器归卡 200；HTTP 头仅 latin-1，json.dumps 默认转义）。"""
    resp = jsonify({'success': True, 'message': message})
    resp.headers['HX-Trigger'] = json.dumps({
        'showToast': message, 'plansChanged': {'id': order_id, 'action': action}})
    return resp, status


def _plan_error_payload(err: Exception) -> dict:
    """Pydantic 校验失败响应体（errors() 内 ctx 含不可序列化对象，只取 loc/msg）。"""
    errs = [{'loc': list(map(str, e.get('loc') or [])), 'msg': str(e.get('msg') or '')}
            for e in err.errors()]
    return {'success': False, 'errors': errs}


def _plan_json_payload():
    """读取 JSON 请求体；非对象返回 None（调用方给 400）。"""
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else None


@app.get('/orders/<int:order_id>/plans')
def plans_list(order_id):
    """本单全部收款约定（JSON；spec §3.2 GET/POST 同路径两枚）。"""
    if not db.get_order(order_id):
        return jsonify({'success': False, 'error': '订单不存在'}), 404
    return jsonify({'success': True, 'data': db.list_plans(order_id)})


@app.post('/orders/<int:order_id>/plans')
def plan_add(order_id):
    """新增一笔约定（校验在 models.PaymentPlanIn；不落账、不参与任何财务口径 D7）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = _plan_json_payload()
    if payload is None:
        return jsonify({'success': False, 'error': '请求体必须是 JSON 对象'}), 400
    try:
        data = PaymentPlanIn(**payload).model_dump()
    except ValidationError as e:
        return jsonify(_plan_error_payload(e)), 422
    ok, err = db.add_plan(order_id, data)
    if not ok:
        code = 404 if '不存在' in (err or '') else 400
        return jsonify({'success': False, 'error': err or '保存失败'}), code
    return _plans_resp(order_id, 'add', '约定已记入尾款台账')


@app.put('/orders/<int:order_id>/plans/<int:plan_id>')
def plan_update(order_id, plan_id):
    """修改约定内容（金额/标签/预计回款月；状态改动一律忽略）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = _plan_json_payload()
    if payload is None:
        return jsonify({'success': False, 'error': '请求体必须是 JSON 对象'}), 400
    payload.pop('status', None)  # 核销只走 settle 端点（D5）
    try:
        data = PaymentPlanIn(**payload).model_dump()
    except ValidationError as e:
        return jsonify(_plan_error_payload(e)), 422
    ok, err = db.update_plan(plan_id, data)
    if not ok:
        code = 404 if '不存在' in (err or '') else 400
        return jsonify({'success': False, 'error': err or '保存失败'}), code
    return _plans_resp(order_id, 'update', '约定已更新')


@app.delete('/orders/<int:order_id>/plans/<int:plan_id>')
def plan_delete(order_id, plan_id):
    """删除约定（卡 272：级联删除绑定流水，复用单笔删流水的收齐/收款状态重判）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    # 已归档单删除约定可能连带撤销归档前提，须用户显式确认（同单笔删流水触点 a）
    allow_unarchive = request.args.get('unarchive') == '1'
    ok, msg = db.delete_plan(plan_id, allow_unarchive=allow_unarchive)
    if not ok:
        return jsonify({'success': False, 'error': msg or '删除失败'}), 404
    return _plans_resp(order_id, 'delete', '约定已删除' + (f'，{msg}' if msg else ''))


@app.post('/orders/<int:order_id>/plans/<int:plan_id>/settle')
def plan_settle(order_id, plan_id):
    """一键核销（D5）：补一条绑定到账流水并回写计划状态，系统绝不自动判定到账。
    到账金额默认取约定金额，可用 body['amount'] 覆盖（客户少给/多给时）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = _plan_json_payload() or {}
    data: dict = {}
    paid_at = str(payload.get('paid_at') or '').strip() or date.today().isoformat()
    try:
        data['paid_at'] = date.fromisoformat(paid_at[:10]).isoformat()
    except ValueError:
        return jsonify({'success': False, 'error': '到账日期格式须为 YYYY-MM-DD'}), 422
    raw_amount = payload.get('amount')
    if raw_amount not in (None, ''):
        try:
            amount = round(float(raw_amount), 2)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': '到账金额无效'}), 422
        if not amount >= 0:
            return jsonify({'success': False, 'error': '到账金额无效'}), 422
        data['amount'] = amount
    if payload.get('note'):
        data['note'] = str(payload['note'])[:500]
    ok, err = db.settle_plan(plan_id, data)
    if not ok:
        code = 404 if '不存在' in (err or '') else 400
        return jsonify({'success': False, 'error': err or '核销失败'}), code
    return _plans_resp(order_id, 'settle', err)


@app.post('/orders/<int:order_id>/plans/toggle-received')
def plan_toggle_received(order_id):
    """Spec 87：弹窗勾选「定金已收 / 尾款已收」（kind=deposit|balance, received=true|false）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = _plan_json_payload() or {}
    kind = str(payload.get('kind') or '').strip()
    if kind not in ('deposit', 'balance'):
        return jsonify({'success': False, 'error': 'kind 须为 deposit 或 balance'}), 422
    received = bool(payload.get('received'))
    ok, err = db.toggle_plan_received(order_id, kind, received)
    if not ok:
        code = 404 if '不存在' in (err or '') else 400
        return jsonify({'success': False, 'error': err or '操作失败'}), code
    return _plans_resp(order_id, 'toggle', err)


@app.post('/orders/<int:order_id>/structure')
def plan_switch_structure(order_id):
    """Spec 87：切换收款结构（target=simple 一次收清 / deposit 定金模式 / custom 多笔自定义）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = _plan_json_payload() or {}
    target = str(payload.get('target') or '').strip()
    if target not in ('simple', 'deposit', 'custom'):
        return jsonify({'success': False, 'error': 'target 须为 simple / deposit / custom'}), 422
    ok, err = db.switch_plan_structure(order_id, target)
    if not ok:
        code = 404 if '不存在' in (err or '') else 400
        return jsonify({'success': False, 'error': err or '切换失败'}), code
    return _plans_resp(order_id, 'structure', err or '已切换')


@app.post('/orders/<int:order_id>/plans/reorder')
def plan_reorder(order_id):
    """Spec 79：拖动排序收款约定（ids = 本单全部约定按新顺序的 id 列表）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = request.get_json(silent=True) or {}
    ids = payload.get('ids') if isinstance(payload, dict) else None
    ok, msg = db.reorder_plans(order_id, ids)
    if not ok:
        return jsonify({'success': False, 'error': msg or '排序失败'}), 400
    return _plans_resp(order_id, 'reorder', '顺序已保存')


@app.post('/orders/<int:order_id>/plans/align')
def plan_align(order_id):
    """卡 274：一键对齐「定金」「尾款」约定到订单【折后应收】（幂等 upsert，Spec 77）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    ok, msg = db.align_plans_to_deposit_balance(order_id)
    if not ok:
        code = 404 if '不存在' in (msg or '') else 400
        return jsonify({'success': False, 'error': msg or '对齐失败'}), code
    return _plans_resp(order_id, 'align', msg or '已对齐到定金/尾款')


@app.get('/orders/<int:order_id>/plans/verify')
def plan_verify(order_id):
    """Spec 77 卡 C：「核验总价」预览（只读）——返回按折后应收重拆后的约定对比，前端确认后再 align。"""
    res = db.preview_align_plans(order_id)
    if not res.get('ok'):
        code = 404 if '不存在' in (res.get('error') or '') else 400
        return jsonify({'success': False, 'error': res.get('error') or '核验失败'}), code
    return jsonify({'success': True, 'preview': res})


@app.get('/orders/<int:order_id>/structure/panel')
def structure_panel(order_id):
    """2026-12-23：编辑表单收款结构 / 顶部状态条局部刷新（约定增删后调用）。

    约定增删会让 get_plan_structure 的推导结果变化（如删掉最后一笔自定义约定后
    只剩定金+尾款 → 隐式回到定金模式）。此前前端只刷新约定卡片，结构单选与顶部
    状态条留在旧状态，导致「显示多笔自定义、点删除却报定金模式不能删」。
    本路由按当前库内数据重新渲染两段 HTML，前端替换。
    返回 JSON：{structure_html, status_html}（无 installment 单时两者为空串）。
    """
    order = db.get_order(order_id)
    if not order:
        return jsonify({'success': False, 'error': '订单不存在'}), 404
    if (order.get('payment_mode') or 'simple') != 'installment':
        return jsonify({'success': True, 'structure_html': '', 'status_html': ''})
    _calc_pct_for_display(order)
    _inject_stage_flow_parsed(order)
    form_ctx = {}
    form_ctx.update(_payments_ctx(order))
    form_ctx.update(_plans_ctx(order))
    form_ctx.update(_fee_adjustments_ctx(order))
    form_ctx['wf_calc'] = _wf_calc_ctx(order, form_ctx.get('fee_adj_summary'),
                                       received=db.get_received_amount(order_id))
    form_ctx['plan_structure'] = db.get_plan_structure(order_id)
    # 与 form.html 的 id 前缀保持一致（整页 page- / 弹窗 inline-）；panel 由前端替换到
    # 当前页面里，两处单选 id 不可重复（否则 label 的 for 会命中另一个）。
    payload = request.args.get('pfx')
    pfx = 'page' if payload == 'page' else 'inline'
    structure_html = render_template('orders/partials/_plan_structure_switch.html',
                                     order=order, PFX=pfx, **form_ctx)
    status_html = render_template('orders/partials/_edit_status_bar.html',
                                  order=order, **form_ctx)
    return jsonify({'success': True,
                    'structure_html': structure_html,
                    'status_html': status_html})


@app.get('/orders/<int:order_id>/plans/panel')
def plans_panel(order_id):
    """约定卡片局部刷新（app.js refreshPlansCard fetch 本路由，与详情整页同源 partial；
    不用 hx-* 属性——卡片可被 innerHTML 替换，同 payments_panel）。"""
    order = db.get_order(order_id)
    if not order:
        return '订单不存在', 404
    if (order.get('payment_mode') or 'simple') != 'installment':
        return ''  # 整单模式无分期 UI（防御：切回整单后旧卡片不再渲染）
    return render_template('partials/_order_payment_plans.html', order=order,
                           card_prefix=_panel_card_prefix(), **_plans_ctx(order))


# ── Spec 26 收款流水路由（阶段 2：JSON + HX-Trigger；详情时间线/编辑器 UI 归阶段 3）──

def _payments_resp(order_id: int, action: str, message: str, status: int = 200):
    """收款写操作成功响应：JSON + HX-Trigger（showToast 提示 + paymentsChanged
    供前端刷新详情/列表，监听器归阶段 3；HTTP 头仅 latin-1，json.dumps 默认转义）。"""
    resp = jsonify({'success': True, 'message': message})
    resp.headers['HX-Trigger'] = json.dumps({
        'showToast': message, 'paymentsChanged': {'id': order_id, 'action': action}})
    return resp, status


@app.post('/orders/<int:order_id>/payments/reorder')
def payment_reorder(order_id):
    """Spec 79：拖动排序收款流水（ids = 本单全部流水按新顺序的 id 列表）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = request.get_json(silent=True) or {}
    ids = payload.get('ids') if isinstance(payload, dict) else None
    ok, msg = db.reorder_payments(order_id, ids)
    if not ok:
        return jsonify({'success': False, 'error': msg or '排序失败'}), 400
    return _payments_resp(order_id, 'reorder', '顺序已保存')


@app.post('/orders/<int:order_id>/payments')
def payment_add(order_id):
    """Spec 26：新增一笔收款（JSON → PaymentRecord 校验 → db.add_payment 单事务
    状态机：先校验模拟 Σ 后写库 → 收齐自动结算）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'success': False, 'error': '请求体必须是 JSON 对象'}), 400
    try:
        data = PaymentRecord(**payload).model_dump()
    except ValidationError as e:
        # errors() 内 ctx 含 ValueError 实例不可 JSON 序列化，只取 loc/msg（对齐 receipt 先例）
        errs = [{'loc': list(map(str, err.get('loc') or [])), 'msg': str(err.get('msg') or '')}
                for err in e.errors()]
        return jsonify({'success': False, 'errors': errs}), 400
    ok, err = db.add_payment(order_id, data)
    if not ok:
        # '订单不存在' 语义 404，其余校验拒绝（超额/笔数上限/金额无效）400
        code = 404 if '不存在' in (err or '') else 400
        return jsonify({'success': False, 'error': err or '保存失败'}), code
    return _payments_resp(order_id, 'add', err or '已记一笔收款')


@app.put('/orders/<int:order_id>/payments/<int:payment_id>')
def payment_update(order_id, payment_id):
    """Spec 26：修改一笔收款（替换口径校验；body 同 PaymentRecord）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'success': False, 'error': '请求体必须是 JSON 对象'}), 400
    try:
        data = PaymentRecord(**payload).model_dump()
    except ValidationError as e:
        errs = [{'loc': list(map(str, err.get('loc') or [])), 'msg': str(err.get('msg') or '')}
                for err in e.errors()]
        return jsonify({'success': False, 'errors': errs}), 400
    ok, err = db.update_payment(payment_id, data)
    if not ok:
        code = 404 if '不存在' in (err or '') else 400
        return jsonify({'success': False, 'error': err or '保存失败'}), code
    return _payments_resp(order_id, 'update', err or '收款已更新')


@app.delete('/orders/<int:order_id>/payments/<int:payment_id>')
def payment_delete(order_id, payment_id):
    """Spec 26：删除一笔收款（D4 只进不退：不回退状态、不撤销归档）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    # Spec 41 触点 a：默认不取消归档；前端确认后带 unarchive=1 才允许
    ok, err = db.delete_payment(
        payment_id, allow_unarchive=(request.args.get('unarchive') == '1'))
    if not ok:
        code = 404 if '不存在' in (err or '') else 400
        return jsonify({'success': False, 'error': err or '删除失败'}), code
    return _payments_resp(order_id, 'delete', '收款记录已删除')


# ── Spec 48 阶段 2：费用调整路由（JSON + 详情整内容区刷新；触点 f 在 db CRUD 内）──

def _fee_adjustments_ctx(order: dict) -> dict:
    """Spec 48 费用调整卡片共用上下文（详情整页与 /fee-adjustments/panel 同源）。

    全部订单渲染（与收款模式无关——费用调整是违约/赔付语义，不分整单/分期）。
    汇总口径经 db.get_fee_adjustment_summary（services.finance.sum_adjustments），
    页面层不自行复算公式；枚举标签经 db 常量单一事实源注入，模板内不硬编码。
    """
    return {
        'fee_adj_rows': db.get_fee_adjustments(order['id']),
        'fee_adj_summary': db.get_fee_adjustment_summary(order['id']),
        'fee_adj_labels': {
            'direction': db.FEE_ADJ_DIRECTION_LABELS,
            'type': db.FEE_ADJ_TYPE_LABELS,
            'status': db.FEE_ADJ_STATUS_LABELS,
            'party': db.BREACH_PARTY_LABELS,
        },
        'fee_adj_options': {
            'directions': db.FEE_ADJ_DIRECTIONS,
            'types': db.FEE_ADJ_TYPES,
            'parties': db.BREACH_PARTIES,
        },
    }


def _fee_adjustments_resp(order_id: int, action: str, message: str, status: int = 200):
    """费用调整写操作成功响应：JSON + HX-Trigger（showToast + feeAdjustmentsChanged）。"""
    resp = jsonify({'success': True, 'message': message})
    resp.headers['HX-Trigger'] = json.dumps({
        'showToast': message,
        'feeAdjustmentsChanged': {'id': order_id, 'action': action}})
    return resp, status


@app.get('/orders/<int:order_id>/fee-adjustments')
def fee_adjustments_list(order_id):
    """本单全部费用调整（JSON；面板与前端调试共用）。"""
    if not db.get_order(order_id):
        return jsonify({'success': False, 'error': '订单不存在'}), 404
    return jsonify({'success': True, 'data': db.get_fee_adjustments(order_id),
                    'summary': db.get_fee_adjustment_summary(order_id)})


@app.post('/orders/<int:order_id>/fee-adjustments/reorder')
def fee_adjustment_reorder(order_id):
    """Spec 79：拖动排序费用调整（ids = 本单全部调整按新顺序的 id 列表）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = request.get_json(silent=True) or {}
    ids = payload.get('ids') if isinstance(payload, dict) else None
    ok, msg = db.reorder_fee_adjustments(order_id, ids)
    if not ok:
        return jsonify({'success': False, 'error': msg or '排序失败'}), 400
    return _fee_adjustments_resp(order_id, 'reorder', '顺序已保存')


@app.post('/orders/<int:order_id>/fee-adjustments')
def fee_adjustment_add(order_id):
    """新增一条费用调整（校验 db.validate_fee_adjustment；executed 落库即触发触点 f
    重算金额并重判收款状态——金额口径唯一事实源在 services/finance）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'success': False, 'error': '请求体必须是 JSON 对象'}), 400
    ok, result = db.add_fee_adjustment(order_id, payload)
    if not ok:
        code = 404 if '不存在' in (result or '') else 400
        return jsonify({'success': False, 'error': result or '保存失败'}), code
    return _fee_adjustments_resp(order_id, 'add', '调整已记录')


@app.put('/orders/<int:order_id>/fee-adjustments/<int:adj_id>')
def fee_adjustment_update(order_id, adj_id):
    """修改费用调整（内容或状态：执行/取消/撤销执行）。

    状态迁移规则在 db.update_fee_adjustment（planned → executed|cancelled；
    cancelled 终态不可复活）；涉及 executed 集合变化即触发触点 f。
    """
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'success': False, 'error': '请求体必须是 JSON 对象'}), 400
    ok, err = db.update_fee_adjustment(adj_id, payload)
    if not ok:
        code = 404 if '不存在' in (err or '') else 400
        return jsonify({'success': False, 'error': err or '保存失败'}), code
    return _fee_adjustments_resp(order_id, 'update', '调整已更新')


@app.delete('/orders/<int:order_id>/fee-adjustments/<int:adj_id>')
def fee_adjustment_delete(order_id, adj_id):
    """删除一条费用调整（删除已执行调整同样触发触点 f 重算）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    ok, err = db.delete_fee_adjustment(adj_id)
    if not ok:
        code = 404 if '不存在' in (err or '') else 400
        return jsonify({'success': False, 'error': err or '删除失败'}), code
    return _fee_adjustments_resp(order_id, 'delete', '调整已删除')


@app.get('/orders/<int:order_id>/fee-adjustments/panel')
def fee_adjustments_panel(order_id):
    """费用调整卡片局部刷新（app.js refreshFeeAdjustmentsCard fetch 本路由，
    与详情整页同源 partial；不用 hx-* 属性——卡片可被 innerHTML 替换）。"""
    order = db.get_order(order_id)
    if not order:
        return '订单不存在', 404
    return render_template('partials/_order_fee_adjustments.html', order=order,
                           card_prefix=_panel_card_prefix(), **_fee_adjustments_ctx(order))


# ── Spec 26 阶段 5 统计实验室（D8：开发版专用；双闸 + 白名单构建器，打包版不含此功能）──


def _stats_lab_enabled() -> bool:
    """双闸：data_dir 下 .dev 标记文件（优先，开发机常开）或 OIMIMO_DEV=1 环境变量。

    运行时每次现取 db.data_dir()，不固化导入期路径（测试可重定向隔离）。
    """
    return (os.path.exists(os.path.join(db.data_dir(), '.dev'))
            or os.environ.get('OIMIMO_DEV') == '1')


# 白名单字典：进入 SQL 的标识符/片段只允许出自此处（安全红线：禁止任意 SQL 字符串；
# 过滤值/时间值一律 ？ 参数绑定 —— AGENTS.md「SQL 参数化」强制规则）
STATS_LAB_SOURCES = {
    'orders': {
        'from': 'FROM orders',
        # Spec 58：统计实验室默认排除回收站订单（口径 1）
        'base_where': 'deleted_at IS NULL',
        'columns': {  # SUM/AVG 可聚合的金额列
            'actual_received': 'actual_received',
            'income': 'income',
            'discounted_income': 'discounted_income',
        },
        'filters': {  # 等值过滤维度
            'payment_mode': 'payment_mode', 'current_stage': 'current_stage',
            'payment_status': 'payment_status', 'is_archived': 'is_archived',
            'source': 'source', 'commission_type': 'commission_type',
        },
        'times': {  # 时间范围归属字段
            'scheduled_end': 'scheduled_end', 'created_at': 'created_at',
        },
        'default_time': 'scheduled_end',
    },
    'payments': {  # 收款流水 JOIN 订单（到账事件数据源）
        'from': 'FROM order_payments p JOIN orders o ON p.order_id = o.id',
        'base_where': 'o.deleted_at IS NULL',
        'columns': {
            'amount': 'p.amount',
            'actual_received': 'o.actual_received',
            'income': 'o.income',
            'discounted_income': 'o.discounted_income',
        },
        'filters': {
            'payment_mode': 'o.payment_mode', 'current_stage': 'o.current_stage',
            'payment_status': 'o.payment_status', 'is_archived': 'o.is_archived',
            'source': 'o.source', 'commission_type': 'o.commission_type',
        },
        'times': {
            'paid_at': 'p.paid_at', 'scheduled_end': 'o.scheduled_end',
            'created_at': 'o.created_at',
        },
        'default_time': 'paid_at',
    },
    'customers': {  # 客户维度（消费汇总口径）
        'from': 'FROM customers',
        'columns': {
            'total_spent': 'total_spent',
            'purchase_count': 'purchase_count',
        },
        'filters': {
            'tags': 'tags',
        },
        'times': {
            'created_at': 'created_at',
        },
        'default_time': 'created_at',
    },
}
STATS_LAB_AGGS = {'SUM', 'COUNT', 'AVG'}
STATS_LAB_GROUPS = {'month', 'year', 'category', 'source', 'stage'}
_STATS_LAB_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def _stats_lab_build_sql(cfg):
    """实验室配置 dict → 参数化 SQL（sql, params）。白名单外任何键值 → ValueError（路由转 400）。"""
    if not isinstance(cfg, dict):
        raise ValueError('配置必须是 JSON 对象')
    source = cfg.get('source')
    if source not in STATS_LAB_SOURCES:
        raise ValueError(f'未知数据源：{source!r}')
    spec = STATS_LAB_SOURCES[source]

    # 聚合表达式：COUNT 无需列；SUM/AVG 需源白名单金额列
    agg = str(cfg.get('agg') or '').upper()
    if agg not in STATS_LAB_AGGS:
        raise ValueError(f'未知聚合：{cfg.get("agg")!r}')
    if agg == 'COUNT':
        agg_expr = 'COUNT(*)'
    else:
        column = cfg.get('column')
        col = spec['columns'].get(column) if isinstance(column, str) else None
        if col is None:
            raise ValueError(f'数据源 {source!r} 不支持金额列：{column!r}')
        agg_expr = f'{agg}({col})'

    # 等值过滤（键查白名单得列名，值参数绑定）
    filters = cfg.get('filters') or {}
    if not isinstance(filters, dict):
        raise ValueError('filters 必须是 JSON 对象')
    where_parts, params = [], []
    base_where = spec.get('base_where')
    if base_where:
        where_parts.append(base_where)
    for key, value in filters.items():
        col = spec['filters'].get(key)
        if col is None:
            raise ValueError(f'数据源 {source!r} 不支持过滤维度：{key!r}')
        where_parts.append(f'{col} = ?')
        params.append(value)

    # 时间范围（归属字段查源白名单，未指定用源默认；月/年分组也基于它）
    date_range = cfg.get('date_range') or {}
    if not isinstance(date_range, dict):
        raise ValueError('date_range 必须是 JSON 对象')
    time_field = date_range.get('field') or spec['default_time']
    time_col = spec['times'].get(time_field)
    if time_col is None:
        raise ValueError(f'数据源 {source!r} 不支持时间字段：{time_field!r}')
    for bound in ('start', 'end'):
        val = date_range.get(bound)
        if val is None:
            continue
        if not _STATS_LAB_DATE_RE.match(str(val)):
            raise ValueError(f'{bound} 必须是 YYYY-MM-DD 日期')
        op = '>=' if bound == 'start' else '<='
        where_parts.append(f'date({time_col}) {op} date(?)')
        params.append(str(val))

    # 分组（月/年基于时间归属字段；品类/来源为维度列）
    group_expr = ''
    group_by = cfg.get('group_by')
    if group_by is not None:
        if group_by not in STATS_LAB_GROUPS:
            raise ValueError(f'未知分组维度：{group_by!r}')
        if group_by == 'month':
            group_expr = f"strftime('%Y-%m', {time_col})"
        elif group_by == 'year':
            group_expr = f"strftime('%Y', {time_col})"
        elif group_by == 'category':
            group_expr = spec['filters'].get('commission_type', 'commission_type')
        elif group_by == 'stage':
            group_expr = spec['filters'].get('current_stage', 'current_stage')
        else:  # source
            group_expr = spec['filters'].get('source', 'source')

    sql = 'SELECT '
    if group_expr:
        sql += f'{group_expr} AS label, '
    sql += f'{agg_expr} AS value {spec["from"]}'
    if where_parts:
        sql += ' WHERE ' + ' AND '.join(where_parts)
    if group_expr:
        sql += ' GROUP BY label ORDER BY label'
    return sql, params


# ── Spec 27 Phase 6：NL 意图解析（关键词匹配；白名单兼容，输出可直传 _stats_lab_build_sql）──

NL_INTENT_MAP = [
    # ── 数据源切换 ──
    (r'客户|买家',                {'source': 'customers'}),
    # ── 时间分组 ──
    (r'每月|按月|月度|各月',     {'group_by': 'month'}),
    (r'每年|年度|全年',         {'group_by': 'year'}),
    (r'今年|本年',              {'group_by': 'year'}),
    (r'按来源',                 {'group_by': 'source'}),
    (r'按类别|按稿件类别',        {'group_by': 'category'}),
    (r'按阶段|按状态',           {'group_by': 'stage'}),
    # ── 聚合方式 ──
    (r'笔数|订单数|单数|数量',  {'agg': 'COUNT'}),
    (r'平均|均价|单均',         {'agg': 'AVG'}),
    # ── 金额列（SUM/AVG 时使用）──
    (r'实际到账|实收|到账|均价',  {'column': 'actual_received'}),
    (r'消费|花费|累计消费',      {'column': 'total_spent', 'source': 'customers'}),
    (r'下单次数|购买次数',       {'column': 'purchase_count', 'source': 'customers', 'agg': 'COUNT'}),
    (r'收入|总额|总收入|金额',  {'agg': 'SUM'}),
    # ── 订单状态过滤 ──
    (r'已结算|完成',            {'filters': {'current_stage': 'completed'}}),
    (r'退单|取消|退款',         {'filters': {'current_stage': 'cancelled'}}),
    (r'活跃|进行中|在制',       {'filters': {'is_archived': '0'}}),
    # ── 收款方式过滤 ──
    (r'分期',                   {'filters': {'payment_mode': 'installment'}}),
    (r'整单',                   {'filters': {'payment_mode': 'simple'}}),
    # ── 动态时间范围（提取数字）──
    (r'最近\s*(\d+)\s*个?\s*月', {'_time_range': ('last_months', 1)}),
    (r'(\d{4})\s*年',            {'_time_range': ('year', 1)}),
]
# 未知关键词列表（出现在用户文本中即报警告）
_NL_UNKNOWN_KEYWORDS = ['分析', '业务', '报告', '趋势', '对比', '预测']


def _parse_nl_query(text: str) -> dict:
    """自然语言 → 统计实验室配置 dict（与 _stats_lab_build_sql 入参格式兼容）。

    返回 {'config': {...}, 'warnings': [...]} ；config 默认 source=orders。
    """
    if not text or not text.strip():
        return {'config': None, 'warnings': ['请输入统计需求']}
    text = text.strip()

    # 合并后的部分配置（最终拼成 cfg dict）
    partial = {}
    filters = {}
    date_range = {}
    warnings = []
    agg_set = False
    col_set = False

    for pattern, mapping in NL_INTENT_MAP:
        m = re.search(pattern, text)
        if not m:
            continue
        # 动态时间范围
        if '_time_range' in mapping:
            kind, group_idx = mapping['_time_range']
            try:
                num = int(m.group(group_idx))
            except (IndexError, ValueError):
                continue
            if kind == 'last_months':
                date_range['_kind'] = 'last_months'
                date_range['_n'] = num
            else:  # year
                date_range['_kind'] = 'year'
                date_range['_year'] = num
            continue
        # 数据源
        if 'source' in mapping:
            partial.setdefault('source', mapping['source'])
        # 聚合
        if 'agg' in mapping:
            if not agg_set:
                partial['agg'] = mapping['agg']
                agg_set = True
        # 金额列
        if 'column' in mapping:
            if not col_set:
                partial['column'] = mapping['column']
                col_set = True
                partial.setdefault('agg', 'SUM')  # 指定列默认 SUM
                agg_set = True
        # 分组
        if 'group_by' in mapping:
            partial.setdefault('group_by', mapping['group_by'])
        # 过滤
        if 'filters' in mapping:
            filters.update(mapping['filters'])

    # 未知关键词检测
    for kw in _NL_UNKNOWN_KEYWORDS:
        if kw in text:
            warnings.append(f'未识别：{kw}')

    cfg = {'source': 'orders'}
    cfg.update(partial)
    if filters:
        cfg['filters'] = filters
    if date_range:
        cfg['date_range'] = _nl_time_to_date_range(date_range)
    cfg.setdefault('agg', 'SUM')
    # SUM/AVG 必须搭配金额列；未显式指定时按数据源回退默认列
    if cfg['agg'] in ('SUM', 'AVG') and 'column' not in cfg:
        _default_col = {'customers': 'total_spent'}.get(cfg['source'], 'income')
        cfg['column'] = _default_col
    return {'config': cfg, 'warnings': warnings}


def _nl_time_to_date_range(tr: dict) -> dict:
    """NL 解析出的 _kind/_n/_year → 白名单兼容的 date_range dict。"""
    from datetime import date, timedelta
    kind = tr.get('_kind')
    if kind == 'last_months':
        today = date.today()
        n = tr.get('_n', 3)
        start = today.replace(day=1)
        for _ in range(n - 1):
            start = (start - timedelta(days=1)).replace(day=1)
        return {'field': 'scheduled_end', 'start': start.isoformat(), 'end': today.isoformat()}
    if kind == 'year':
        y = tr.get('_year', date.today().year)
        return {'field': 'scheduled_end', 'start': f'{y}-01-01', 'end': f'{y}-12-31'}
    return {}


def _nl_build_human_desc(cfg: dict, warnings: list) -> str:
    """根据解析结果生成人类可读描述（纯函数，不依赖 request）。"""
    parts = []
    gb = cfg.get('group_by')
    _gb_labels = {'month': '按月统计', 'year': '按年统计',
                   'source': '按来源统计', 'category': '按类别统计', 'stage': '按阶段统计'}
    if gb in _gb_labels:
        parts.append(_gb_labels[gb])
    dr = cfg.get('date_range', {})
    if dr.get('start') and dr.get('end') and not gb:
        parts.append(f"{dr['start']} ~ {dr['end']} 期间")
    # 按数据源选择实体名称
    src = cfg.get('source', 'orders')
    if src == 'customers':
        parts.append('客户')
    else:
        flt = cfg.get('filters', {})
        stage = flt.get('current_stage')
        if db.is_done_stage(stage):
            parts.append('已结算订单')
        elif db.is_refund_stage(stage):
            parts.append('退单订单')
        elif flt.get('is_archived') == '0':
            parts.append('活跃订单')
        else:
            parts.append('订单')
        if flt.get('payment_mode'):
            parts.append(f"（{flt['payment_mode']}）")
    agg = cfg.get('agg', 'SUM')
    col = cfg.get('column', '')
    col_name = {'actual_received': '实际到账', 'income': '收入',
                 'total_spent': '累计消费', 'purchase_count': '下单次数'}.get(col, col or '数据')
    if agg == 'COUNT':
        parts.append('的笔数（COUNT）')
    elif agg == 'AVG':
        parts.append(f'的{col_name}（AVG）')
    else:
        parts.append(f'的{col_name}（SUM）')
    desc = ''.join(parts)
    if warnings:
        desc += f' ⚠️ {";".join(warnings)}'
    return desc


@app.get('/stats-lab')
def stats_lab_page():
    """统计实验室页面（双闸未过 → 404；三栏 UI：配置/口径预览/Chart.js 实时预览）。

    白名单结构摘要注入模板（单一事实源：改 STATS_LAB_SOURCES 前端选项自动跟随）；
    打包版模板已被 build.spec excludes 剥离，极端情况（打包 + 手动开闸）下
    模板缺失仍优雅 404（第三道保险）。
    """
    from flask import abort  # 函数内局部导入（对齐工具页 abort 先例）
    from jinja2 import TemplateNotFound  # 仅捕获模板缺失，不吞模板真实错误
    if not _stats_lab_enabled():
        abort(404)
    lab_options = {
        'sources': {name: {'columns': list(spec['columns'].keys()),
                           'filters': list(spec['filters'].keys()),
                           'times': list(spec['times'].keys()),
                           'default_time': spec['default_time']}
                    for name, spec in STATS_LAB_SOURCES.items()},
    }
    try:
        return render_template('stats_lab.html', lab_options=lab_options)
    except TemplateNotFound:
        # 模板缺失（打包版 excludes）→ 与闸门关闭同语义 404
        abort(404)


def _stats_lab_localize_rows(group_by: str, rows: list) -> list:
    """Spec33 卡 166：把 group_by 列的 code 值翻译为中文 label（单一 helper，query/export 共用）。
    _stats_lab_build_sql 不动（SQL 纯），只在路由层后处理。"""
    if not group_by or not rows:
        return rows
    _KIND = {'stage': 'stage', 'source': 'source', 'category': 'commission_type',
             'payment_status': 'payment', 'ddl_status': 'ddl'}
    kind = _KIND.get(group_by)
    if not kind:
        return rows
    for row in rows:
        v = row.get(group_by)
        if v and isinstance(v, str):
            if kind in ('source', 'commission_type'):
                row[group_by] = db.choice_label(kind, v) or v
            else:
                row[group_by] = db.enum_label(kind, v)
    return rows


def _stats_lab_normalize_filters(cfg: dict) -> dict:
    """Spec33 卡 166 T166.6：stats-lab filters 入参归一（旧中文值与 code 同结果）。"""
    if not isinstance(cfg, dict):
        return cfg
    filters = cfg.get('filters')
    if not isinstance(filters, dict):
        return cfg
    _FIELD_KIND = {'current_stage': 'stage', 'ddl_status': 'ddl', 'payment_status': 'payment',
                   'source': 'source', 'commission_type': 'commission_type'}
    for field, kind in _FIELD_KIND.items():
        if field in filters and isinstance(filters[field], str):
            if kind in ('source', 'commission_type'):
                filters[field] = db.resolve_choice_code(kind, filters[field]) or filters[field]
            else:
                filters[field] = db.enum_code_or_raw(kind, filters[field])
    return cfg


@app.post('/api/stats-lab/query')
def stats_lab_query():
    """白名单查询构建器执行（JSON → 参数化 SQL；响应附 sql/params 供公式预览与调试）。
    Spec33 卡 166：filters 入参归一 + rows 出参中文化。"""
    if not _stats_lab_enabled():
        return jsonify({'success': False, 'error': '统计实验室未启用'}), 404
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    cfg = request.get_json(silent=True)
    cfg = _stats_lab_normalize_filters(cfg)  # T166.6
    try:
        sql, params = _stats_lab_build_sql(cfg)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    conn = db.get_db()
    try:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    except Exception:
        logger.exception('统计实验室查询执行失败: %s', sql)
        return jsonify({'success': False, 'error': '查询执行失败'}), 500
    finally:
        conn.close()
    rows = _stats_lab_localize_rows((cfg or {}).get('group_by', ''), rows)  # T166.5
    return jsonify({'success': True, 'config': cfg, 'sql': sql,
                    'params': params, 'rows': rows})


@app.get('/api/stats-lab/export')
def stats_lab_export():
    """当前配置回显为可下载 JSON（先过构建器校验；为未来开放用户自定义统计留内核）。"""
    if not _stats_lab_enabled():
        return jsonify({'success': False, 'error': '统计实验室未启用'}), 404
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    try:
        cfg = json.loads(request.args.get('config', ''))
    except (ValueError, TypeError):
        return jsonify({'success': False, 'error': 'config 参数必须是合法 JSON'}), 400
    try:
        _stats_lab_build_sql(cfg)  # 仅校验，不执行
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    resp = jsonify(cfg)
    resp.headers['Content-Disposition'] = 'attachment; filename="stats-lab-config.json"'
    return resp


@app.post('/api/stats-lab/parse')
def stats_lab_parse():
    """自然语言 → 统计实验室配置（关键词匹配；双闸守卫 + Origin 校验）。"""
    if not _stats_lab_enabled():
        return jsonify({'success': False, 'error': '统计实验室未启用'}), 404
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('text'), str):
        return jsonify({'success': False, 'error': '请求体必须包含 text 字符串'}), 400
    result = _parse_nl_query(data['text'])
    cfg = result.get('config')
    warnings = result.get('warnings', [])
    human_desc = _nl_build_human_desc(cfg, warnings) if cfg else ''
    return jsonify({'success': True, 'config': cfg, 'warnings': warnings,
                    'human_desc': human_desc})


# ── Spec 27 task-117：统计实验室预设 CRUD ──


@app.get('/api/stats-lab/presets')
def stats_lab_presets_list():
    """获取全部预设列表（双闸守卫 + Origin 校验）。"""
    if not _stats_lab_enabled():
        return jsonify({'success': False, 'error': '统计实验室未启用'}), 404
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    return jsonify({'success': True, 'presets': db.get_stats_lab_presets()})


@app.post('/api/stats-lab/presets')
def stats_lab_presets_create():
    """新建预设（name + config）。"""
    if not _stats_lab_enabled():
        return jsonify({'success': False, 'error': '统计实验室未启用'}), 404
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': '请求体必须是 JSON 对象'}), 400
    name = (data.get('name') or '').strip()
    config = data.get('config')
    if not name:
        return jsonify({'success': False, 'error': '预设名称不能为空'}), 400
    if not isinstance(config, dict):
        return jsonify({'success': False, 'error': 'config 必须是 JSON 对象'}), 400
    # 白名单校验（确保 config 可执行，防止保存无效配置）
    try:
        _stats_lab_build_sql(config)
    except ValueError as e:
        return jsonify({'success': False, 'error': f'配置校验失败：{e}'}), 400
    presets = db.get_stats_lab_presets()
    preset = {'id': str(uuid.uuid4())[:8], 'name': name, 'config': config}
    presets.append(preset)
    db._save_stats_lab_presets(presets)
    return jsonify({'success': True, 'preset': preset})


@app.put('/api/stats-lab/presets/<preset_id>')
def stats_lab_presets_update(preset_id):
    """更新预设（可改名 / 改配置）。"""
    if not _stats_lab_enabled():
        return jsonify({'success': False, 'error': '统计实验室未启用'}), 404
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': '请求体必须是 JSON 对象'}), 400
    presets = db.get_stats_lab_presets()
    target = next((p for p in presets if p.get('id') == preset_id), None)
    if not target:
        return jsonify({'success': False, 'error': '预设不存在'}), 404
    if 'name' in data:
        name = (data['name'] or '').strip()
        if not name:
            return jsonify({'success': False, 'error': '预设名称不能为空'}), 400
        target['name'] = name
    if 'config' in data:
        config = data['config']
        if not isinstance(config, dict):
            return jsonify({'success': False, 'error': 'config 必须是 JSON 对象'}), 400
        try:
            _stats_lab_build_sql(config)
        except ValueError as e:
            return jsonify({'success': False, 'error': f'配置校验失败：{e}'}), 400
        target['config'] = config
    db._save_stats_lab_presets(presets)
    return jsonify({'success': True, 'preset': target})


@app.delete('/api/stats-lab/presets/<preset_id>')
def stats_lab_presets_delete(preset_id):
    """删除预设。"""
    if not _stats_lab_enabled():
        return jsonify({'success': False, 'error': '统计实验室未启用'}), 404
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    presets = db.get_stats_lab_presets()
    new_presets = [p for p in presets if p.get('id') != preset_id]
    if len(new_presets) == len(presets):
        return jsonify({'success': False, 'error': '预设不存在'}), 404
    db._save_stats_lab_presets(new_presets)
    return jsonify({'success': True})


@app.post('/orders/<int:order_id>/delete')
def delete_order(order_id):
    # Spec 58：可选删除原因（回收站展示用；留空记 NULL）
    reason = (request.form.get('reason') or '').strip()
    db.delete_order(order_id, reason)
    # 卡 156：boosted 表单提交（HX-Boosted）走 redirect 分支，仅显式 htmx 请求返回 JSON
    if request.headers.get('HX-Request') and not request.headers.get('HX-Boosted'):
        resp = jsonify({'success': True})
        resp.headers['HX-Trigger'] = 'orderDeleted'
        return resp
    return redirect(url_for('orders_list'))


@app.get('/orders/recycle-bin')
def recycle_bin_view():
    """Spec 58 阶段 2：回收站页 —— 列出已软删除订单，提供单条/批量恢复。

    口径见 spec-58 §3：回收站内同时包含已归档与未归档的已删单（不叠
    is_archived 限制）；按删除时间倒序（新删在前，路由层 Python 排序 ——
    老库无 `deleted_at` 列时不会触达 SQL 排序列，且回收站数据量小）。
    """
    orders = db.list_orders({'deleted_only': True, 'per_page': 0})
    orders.sort(key=lambda o: o.get('deleted_at') or '', reverse=True)
    return render_template('orders/recycle_bin.html', orders=orders,
                           retention_days=db.get_recycle_bin_retention_days())


@app.post('/orders/<int:order_id>/restore')
def restore_order(order_id):
    """Spec 58 阶段 2：单条恢复（清除回收站标记，各口径完全还原）。

    入口仅回收站页 JS fetch（模板 onclick，非表单/hxm）——统一返回 JSON，
    不走 redirect 分支（fetch 跟随重定向会拿到 HTML，调用方按 JSON 解析会炸）。
    """
    ok = db.restore_order(order_id)
    return jsonify({'success': ok})


@app.post('/orders/recycle-bin/restore')
def recycle_bin_batch_restore():
    """Spec 58 阶段 2：批量恢复（ids 以逗号分隔，与列表页批量操作同格式）。"""
    ids_str = request.form.get('ids', '')
    ids = [int(x) for x in ids_str.split(',') if x.strip().isdigit()]
    if not ids:
        return jsonify({'success': False, 'error': '未选择订单'}), 400
    count = db.batch_restore_orders(ids)
    return jsonify({'success': True, 'count': count})


# ═══════════════════════════════════════════════════════
# Spec 58 阶段 3：彻底删除（purge，二次确认，仅回收站内入口）
# ═══════════════════════════════════════════════════════

def _purge_order_files(order_id: int) -> None:
    """清理订单磁盘图片目录 `uploads/orders/<id>/`（DB 行已由 db 层物理删除）。

    放在 app 层而非 db 层：`UPLOAD_DIR` 是导入期常量，测试隔离（conftest）只重定向
    app 侧常量；db 层运行期用 `data_dir()` 会指向真实数据目录，有误删真实图片的风险。
    目录不存在（从未传图）时静默跳过；失败仅留孤立文件，由图片一致性自愈兜底。
    """
    order_dir = os.path.join(UPLOAD_DIR, 'orders', str(order_id))
    if os.path.isdir(order_dir):
        shutil.rmtree(order_dir, ignore_errors=True)
        logging.info('Spec58 purge: 已清理订单 #%s 图片目录 %s', order_id, order_dir)


@app.post('/orders/<int:order_id>/purge')
def purge_order(order_id):
    """Spec 58 阶段 3：单条彻底删除（物理删除，不可恢复；二次确认在前端）。

    与恢复路由同型：入口仅回收站页 JS fetch（模板 onclick），统一返回 JSON。
    """
    ok = db.purge_order(order_id)
    if ok:
        _purge_order_files(order_id)
    return jsonify({'success': ok})


@app.post('/orders/recycle-bin/purge')
def recycle_bin_batch_purge():
    """Spec 58 阶段 3：批量彻底删除（ids 逗号分隔；空 ids 400，与批量恢复同契约）。"""
    ids_str = request.form.get('ids', '')
    ids = [int(x) for x in ids_str.split(',') if x.strip().isdigit()]
    if not ids:
        return jsonify({'success': False, 'error': '未选择订单'}), 400
    count = db.batch_purge_orders(ids)
    for oid in ids:
        _purge_order_files(oid)
    return jsonify({'success': True, 'count': count})


def auto_purge_expired_recycle_bin() -> list[int]:
    """Spec 58 阶段 3：回收站到期自动清理（启动期调用；0 = 永久保留则跳过）。

    DB 物理删除走 `db.purge_expired_recycle_bin`（逐单事务 + 客户统计重算），
    磁盘图片目录清理与汇总日志在本层。任何异常都不阻断启动（只读降级为日志）。
    """
    try:
        purged = db.purge_expired_recycle_bin()
    except Exception:
        logging.exception('Spec58 回收站到期自动清理失败（不影响本次启动）')
        return []
    for oid in purged:
        _purge_order_files(oid)
    if purged:
        logging.info('Spec58 回收站到期自动清理完成：彻底删除 %d 单（ids=%s）', len(purged), purged)
    return purged


@app.post('/orders/<int:order_id>/archive')
def archive_order(order_id):
    """归档/取消归档。P15b：归档为完成时按排单区间做时间判断 + 两阶段确认。"""
    order = db.get_order(order_id)
    if not order:
        return jsonify({'error': '订单不存在'}), 404

    # 取消归档方向：直接 toggle，清空 completed_at/is_overdue
    if order['is_archived']:
        db.archive_order(order_id)
        return _archive_done_response(order_id)

    confirm = request.args.get('confirm')
    today = date.today()
    # P19-F6：库内日期脏数据容错（非法按 None 处理，不再 500）
    sd = _iso_or_none(order.get('scheduled_start'))
    ed = _iso_or_none(order.get('scheduled_end'))

    # 辅助：判断排单截止月与当前月是否不同
    def _month_mismatch():
        if not ed:
            return False
        return (ed.year, ed.month) != (today.year, today.month)

    if confirm == 'early_yes':
        db.archive_order(order_id)                                 # completed_at=now, is_overdue=0
    elif confirm == 'overdue_yes':
        db.archive_order(order_id, is_overdue=1)                   # completed_at=now, 逾期
    elif confirm == 'overdue_import':
        db.archive_order(order_id, completed_at=order['scheduled_end'])  # 按预设截止日期
    elif confirm == 'month_scheduled':
        db.archive_order(order_id, completed_at=order['scheduled_end'])  # 按排单截止月统计
    elif confirm == 'month_current':
        db.archive_order(order_id)                                 # 按当前月统计（completed_at=now）
    else:
        # 无 confirm：后端主导时间判断
        if sd and today < sd:
            return render_template('partials/archive_early_confirm.html', order=order)
        if ed and today > ed:
            now_month = today.strftime('%Y-%m')
            return render_template('partials/archive_overdue_confirm.html', order=order, now_month=now_month)
        # 区间内（或缺失排期）：检查月份是否一致
        if ed and _month_mismatch():
            now_month = today.strftime('%Y-%m')
            return render_template('partials/archive_month_confirm.html', order=order, now_month=now_month)
        db.archive_order(order_id)                                 # 区间内且月份一致 → 直接归档
    return _archive_done_response(order_id)


def _archive_done_response(order_id):
    """归档/取消归档落库后返回成功片段（渲染进 #center-modal-body）。"""
    order = db.get_order(order_id)
    return render_template('partials/archive_done.html', order=order)


@app.post('/orders/<int:order_id>/stage')
def update_order_stage(order_id):
    raw_stage = request.form['stage']
    new_stage = db.enum_code_or_raw('stage', raw_stage)
    order = db.get_order(order_id)
    if not order:
        return jsonify({'error': '订单不存在'}), 404
    # Spec12：校验「本单快照阶段 + 退单」，而非全局 stage 选择列表
    # （自定义阶段名只在该订单快照中有效；快照外阶段拒绝，避免跨流程误切）
    # Spec33 卡 163：归一化到 code 空间比较，兼容快照中中文或 code 值
    allowed = {db.enum_code_or_raw('stage', n) for n in db.get_order_stage_names(order)} | {db.get_refund_stage()}
    if new_stage not in allowed:
        return jsonify({'error': f'阶段「{db.enum_label("stage", new_stage)}」不在本单流程中，请先在编辑页修改流程'}), 400
    # Spec 62 卡 266（T62.18）：跨流程双保险——若前端声明了目标流程 id，须与订单自身一致；
    # 服务端自行解析订单流程，不信任前端。任何不一致都不落库、不切换订单流程。
    target_flow_id = (request.form.get('flow_id') or '').strip()
    if target_flow_id:
        order_flow_id = db.get_order_flow_id(order)
        if target_flow_id != order_flow_id:
            return jsonify({'error': '不能把订单移到其他流程的阶段'}), 400
    db.update_stage(order_id, new_stage)
    order = db.get_order(order_id)
    _inject_stage_flow_parsed(order)  # Spec 62 卡 261：卡片保留快照 prev/next/position（与完成路由一致）
    # Spec 62 卡 266：卡片响应补流程名与有效性，避免快速切换后上下文丢失
    _ctx = db.get_order_stage_context(order)
    order['_flow_name'] = _ctx.get('flow_name') or ''
    order['_flow_is_valid'] = bool(_ctx.get('is_valid', True))
    resp = make_response(render_template('partials/kanban_card.html', order=order))
    # P20d：切到完成终态且未录工时 → 前端弹补录窗（看板走原生 fetch，需手动解析该头）
    if _needs_work_hours_prompt(order):
        resp.headers['HX-Trigger'] = json.dumps(
            {'promptWorkHours': {'id': order_id, 'name': order.get('project_name') or ''}})
    return resp


@app.get('/orders/<int:order_id>/complete/confirm')
def complete_order_confirm(order_id):
    """Spec 49：看板完成动作确认模态内容（GET；金额上下文服务端算好，模板只显隐）。

    应收净额经 `db.order_net_receivable` 取数（CALIBER 口径守护，页面层不重写口径）。
    """
    order = db.get_order(order_id)
    if not order:
        return '订单不存在', 404
    received = db.get_received_amount(order_id)
    net = db.order_net_receivable(order_id)
    return render_template(
        'partials/complete_confirm.html', order=order,
        received=received, net=net,
        remaining=round(max(net - received, 0.0), 2),
        already_settled=(db.enum_code_or_raw('payment', order.get('payment_status')) == 'settled'),
        is_installment=((order.get('payment_mode') or 'simple') == 'installment'))


@app.post('/orders/<int:order_id>/complete')
def complete_order(order_id):
    """Spec 49 / D10：看板完成动作（可选「同时已收款」→ 差额流水 + A5 自动结算）。

    与 `/orders/<id>/stage` 端点**分离**：拖拽与 ◀▶ 走 stage 端点（D10「默认只改
    工作阶段」的既有行为零变化）；✓ 完成按钮是唯一提供勾选的入口。
    stage 恒为 completed，按 Spec 12 同款「本单快照 + 退单」校验（每条流程末锚点
    恒为 completed——validate_stage_flow 强制；此处为防御性校验）。
    单事务「先收款后切阶段」在 db.complete_order；归档经 _auto_calc_ddl_status
    唯一入口。成功返回卡片片段 + P20d 工时补录触发头。
    """
    order = db.get_order(order_id)
    if not order:
        return jsonify({'error': '订单不存在'}), 404
    new_stage = db.enum_code_or_raw('stage', 'completed')
    allowed = {db.enum_code_or_raw('stage', n) for n in db.get_order_stage_names(order)} | {db.get_refund_stage()}
    if new_stage not in allowed:
        return jsonify({'error': f'阶段「{db.enum_label("stage", new_stage)}」不在本单流程中，请先在编辑页修改流程'}), 400
    also_received = request.form.get('also_received') == '1'
    ok, err = db.complete_order(order_id, also_received)
    if not ok:
        return jsonify({'error': err or '操作失败'}), 400
    order = db.get_order(order_id)
    _inject_stage_flow_parsed(order)  # 替换后的卡片保留快照 prev/next（与看板首渲一致）
    resp = make_response(render_template('partials/kanban_card.html', order=order))
    # P20d：完成终态未录工时 → 前端弹补录窗（看板走原生 fetch，需手动解析该头）
    if _needs_work_hours_prompt(order):
        resp.headers['HX-Trigger'] = json.dumps(
            {'promptWorkHours': {'id': order_id, 'name': order.get('project_name') or ''}})
    return resp


@app.route('/orders/<int:order_id>/work-hours', methods=['GET', 'POST'])
def order_work_hours(order_id):
    """P20d：完成补录工时弹窗。GET 渲染弹窗，POST 落库（action=save/exclude）。"""
    order = db.get_order(order_id)
    if not order:
        return jsonify({'error': '订单不存在'}), 404
    if request.method == 'GET':
        return render_template('partials/work_hours_prompt.html', order=order)

    action = request.form.get('action', 'save')
    if action == 'exclude':
        db.set_order_exclude_hourly(order_id)
        msg = '已设为不参与时薪统计'
    else:
        try:
            hours = float(request.form.get('work_hours') or 0)
        except (TypeError, ValueError):
            return '<p style="color:var(--color-danger);">工时格式无效，请输入数字</p>', 400
        if hours <= 0 or hours > 10000:
            return '<p style="color:var(--color-danger);">工时需在 0~10000 小时之间</p>', 400
        db.update_order_work_hours(order_id, hours)
        msg = f'已记录工时 {hours:g} 小时'
    return (
        '<div style="text-align:center;padding:24px 8px;">'
        f'<div style="color:var(--color-success);"><i data-lucide="check" width="32" height="32"></i></div><p>{msg}</p></div>'
        '<script>setTimeout(function(){closeCenterModal();}, 600);</script>'
    )


def _normalize_sched_dt(value):
    """#52：规范化日历/甘特图拖拽传来的排期时间串。

    甘特图 on_date_change 把 Date 对象 JSON.stringify 成 UTC ISO 串
    （如 2026-08-02T16:00:00.000Z），日历非全天事件带 +08:00 偏移，
    这类值入库后编辑表单的 datetime-local 输入框无法渲染（显示空白）。
    统一转本地时间：整天边界（00:00 / 23:59）输出 YYYY-MM-DD，
    其余输出 YYYY-MM-DDTHH:MM；解析失败原样返回并记日志。
    """
    if not value or 'T' not in value:
        return value
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        logging.error('reschedule: 无法解析排期时间 %r', value)
        return value
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    if (dt.hour, dt.minute) in ((0, 0), (23, 59)):
        return dt.strftime('%Y-%m-%d')
    return dt.strftime('%Y-%m-%dT%H:%M')


@app.post('/orders/<int:order_id>/reschedule')
def reschedule_order(order_id):
    data = request.get_json(silent=True) or {}
    start = _normalize_sched_dt(data.get('start', ''))
    end = _normalize_sched_dt(data.get('end', start))
    # Spec 48（D9 改期全留痕）：原因/违约方向可选透传 —— 拖拽场景（日历/甘特/池落点）
    # 不追问原因，留痕 reason 为空，事后可在详情页补充；写痕失败即整体回滚（禁半途状态）。
    ok = db.reschedule_order(
        order_id, start, end,
        reason=(str(data.get('reason') or '').strip() or None),
        breach_party=(str(data.get('breach_party') or '').strip() or None))
    if not ok:
        return jsonify({'success': False, 'error': '改期失败（订单不存在或留痕写入被拒）'}), 400
    return jsonify({'success': True})


@app.post('/orders/<int:order_id>/unschedule')
def unschedule_order(order_id):
    """清除订单排期日期，将订单移回未排期池"""
    db.reschedule_order(order_id, None, None)
    return jsonify({'success': True})


@app.post('/orders/<int:order_id>/color')
def set_order_color(order_id):
    """设置订单在日历中的自定义颜色"""
    data = request.get_json()
    color = data.get('color', None)
    db.set_order_custom_color(order_id, color)
    return jsonify({'success': True})




@app.post('/orders/batch')
def batch_update_orders():
    """批量更新订单"""
    ids_str = request.form.get('ids', '')
    action = request.form.get('action', '')
    value = request.form.get('value', '')

    if not ids_str:
        return jsonify({'success': False, 'error': '未选择订单'}), 400

    ids = [int(x) for x in ids_str.split(',') if x.strip().isdigit()]
    if not ids:
        return jsonify({'success': False, 'error': '无效的ID列表'}), 400

    count = 0
    skipped = 0
    try:
        if action == 'stage':
            # Spec12：value 必须是「被选订单快照 + 退单」中的有效阶段；
            # 具体跳过逻辑由 db.batch_update_stage 按每单快照判定，此处仅做非空校验
            if not value:
                return jsonify({'success': False, 'error': '未指定阶段'}), 400
            result = db.batch_update_stage(ids, value)              # P19-F5 整批单事务
            count, skipped = result['count'], result['skipped']
        elif action == 'archive':
            count = db.batch_set_archived(ids, value == '1')       # P19-F1 唯一入口 + F5 单事务
        elif action == 'delete':
            count = db.batch_delete_orders(ids)
        elif action == 'source':
            count = db.batch_update_field(ids, {'source': value})
        elif action == 'payment':
            if value in db.get_choices('payment'):
                count = db.batch_update_field(ids, {'payment_status': value})
        elif action == 'ddl':
            if value in db.get_choices('ddl'):
                count = db.batch_update_field(ids, {'ddl_status': value})
        elif action == 'commercial':
            count = db.batch_update_field(ids, {'is_commercial': 1 if value == '1' else 0})
        elif action == 'recompute':
            # P17a 按最新算法重算并保存派生状态（不改用户手填内容）
            count = db.batch_recompute_orders(ids)
        elif action == 'flow':
            # 卡 268 F4 / 270：批量改流程（整批单事务，重写 v2 快照；越界阶段重置为待开始）
            # value == '__default__' 表示清空快照、改回默认流程
            if not value:
                return jsonify({'success': False, 'error': '未指定流程'}), 400
            flow_res = db.batch_update_flow(ids, value)
            count = flow_res['count']
            reset = flow_res.get('reset', 0)
            to_default = bool(flow_res.get('to_default'))
            flow_name = flow_res.get('flow_name') or ''
    except ValueError as e:
        # 卡 268 F4：批量改流程的参数/目标非法属用户输入问题 → 400（非 500）
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': f'批量操作失败已回滚: {e}'}), 500

    resp = {'success': True, 'count': count}
    if action == 'flow':
        _to_default = locals().get('to_default', False)
        _reset = locals().get('reset', 0)
        _fname = locals().get('flow_name', '')
        if _to_default:
            # 出厂默认流程本身就叫「默认流程」，避免出现「改回默认流程（默认流程）」
            _suffix = f'（{_fname}）' if _fname and _fname != '默认流程' else ''
            resp['warning'] = (f'已将 {count} 单改回默认流程' + _suffix
                               + (f'，其中 {_reset} 单当前阶段不在默认流程中，已重置为「待开始」' if _reset else ''))
        elif _reset:
            resp['reset'] = _reset
            resp['warning'] = f'已切换 {count} 单到目标流程，其中 {_reset} 单当前阶段不在新流程中，已重置为「待开始」'
    if skipped:
        resp['skipped'] = skipped
        resp['skip_ids'] = result.get('skip_ids', [])
        resp['warning'] = f'已更新 {count} 单，{skipped} 单因流程中无该阶段已跳过'
    return jsonify(resp)


@app.post('/customers')
def create_customer():
    try:
        data = CustomerCreate(**request.form).model_dump()
    except ValidationError as e:
        return _validation_error_response(e.errors())
    _normalize_customer_tags(data)
    try:
        customer_id = db.create_customer(data)
    except ValueError as e:
        # #40 P3：重名客户返 400 友好提示，不再 500
        logging.error("create_customer 路由失败: %s", e)
        return f"创建失败: {e}", 400
    return redirect(url_for('customer_detail', customer_id=customer_id))


@app.post('/customers/<int:customer_id>/edit')
def update_customer(customer_id):
    try:
        data = CustomerUpdate(**request.form).model_dump()
    except ValidationError as e:
        return _validation_error_response(e.errors())
    # Spec19：表单显式清空折扣 → 落库 NULL（model_dump 后为 None 会被下方过滤掉，需先放行）
    discount_cleared = 'discount_pct' in request.form and not str(request.form['discount_pct']).strip()
    data = {k: v for k, v in data.items() if v is not None and v != ''}
    if discount_cleared:
        data['discount_pct'] = None
    _normalize_customer_tags(data)
    db.update_customer(customer_id, data)
    return redirect(url_for('customer_detail', customer_id=customer_id))


def _normalize_customer_tags(data: dict) -> None:
    """标签规范化：中文逗号统一换成英文逗号，去除各标签前后空格与空项，与表单提示一致"""
    if data.get('tags'):
        data['tags'] = ','.join(
            t.strip() for t in data['tags'].replace('，', ',').split(',') if t.strip()
        )


@app.post('/customers/<int:customer_id>/delete')
def delete_customer(customer_id):
    db.delete_customer(customer_id)
    return redirect(url_for('customers_list'))


@app.post('/customers/batch')
def batch_update_customers():
    """批量更新客户"""
    ids_str = request.form.get('ids', '')
    action = request.form.get('action', '')
    value = request.form.get('value', '')

    if not ids_str:
        return jsonify({'success': False, 'error': '未选择客户'}), 400

    ids = [int(x) for x in ids_str.split(',') if x.strip().isdigit()]
    if not ids:
        return jsonify({'success': False, 'error': '无效的ID列表'}), 400

    count = 0
    skipped = 0
    for cid in ids:
        try:
            if action == 'delete':
                # 检查是否有关联订单
                orders = db.get_customer_orders(cid)
                if orders and len(orders) > 0:
                    skipped += 1
                    continue
                db.delete_customer(cid)
                count += 1
        except Exception:
            pass

    msg = f'已删除 {count} 位客户'
    if skipped > 0:
        msg += f'，跳过 {skipped} 位（有关联订单）'
    return jsonify({'success': True, 'count': count, 'skipped': skipped, 'message': msg})


# ═══════════════════════════════════════════════════════════
# 图片上传 / 移除 / 静态服务
# ═══════════════════════════════════════════════════════════

@app.post('/orders/<int:order_id>/upload-image')
def upload_order_image(order_id):
    """上传订单图片（P15d 多图）：追加一条 order_images 记录，首图回填 orders 封面三列。"""
    order = db.get_order(order_id)
    if not order:
        return jsonify({'success': False, 'error': '订单不存在'}), 404
    if 'image' not in request.files:
        return jsonify({'success': False, 'error': '未选择文件'}), 400
    file = request.files['image']
    if not file or not file.filename:
        return jsonify({'success': False, 'error': '空文件'}), 400

    # 检查文件类型
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_EXTS:
        return jsonify({'success': False, 'error': f'不支持的格式: {ext}'}), 400

    # 检查文件大小
    file.seek(0, 2)
    size = file.tell()
    file.seek(0)
    if size > HARD_UPLOAD_SIZE:
        return jsonify({'success': False,
                        'error': f'文件过大 ({size // 1024 // 1024}MB)，请压缩到 50MB 以内再上传'}), 400

    img_key = uuid.uuid4().hex[:12]
    try:
        try:
            result = process_uploaded_file_multi(file, order_id, UPLOAD_ORDERS_DIR, img_key)
        except ImportError:
            # Pillow 未安装，回退到直接保存（仍返回多图记录）
            result = save_without_pillow(file, order_id, UPLOAD_ORDERS_DIR)
            result.setdefault('thumb_url', result['image_url'])
            result.setdefault('original_url', result['image_url'])

        image_id = db.add_order_image(order_id, result['image_url'], result['image_path'])

        # 首图（当前订单尚无封面）回填 orders 封面三列，保证画廊卡/列表缩略图不回归
        if not order.get('has_image'):
            db.update_order(order_id, {
                'image_url': result['image_url'],
                'image_path': result['image_path'],
                'has_image': 1,
            })

        return jsonify({
            'success': True,
            'image_id': image_id,
            'url': result['image_url'],
            'thumb_url': result.get('thumb_url'),
            'original_url': result.get('original_url'),
            'image_path': result['image_path'],
        })

    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400

    except Exception as e:
        logger.error("订单 #%d 图片上传失败: %s", order_id, e)
        return jsonify({'success': False, 'error': f'图片处理失败: {str(e)}'}), 500


def _refresh_order_cover(order_id):
    """删图后重新指向封面：有剩余图则取首图，否则清空封面三列。"""
    remaining = db.get_order_images(order_id)
    if remaining:
        first = remaining[0]
        db.update_order(order_id, {
            'image_url': first['image_url'],
            'image_path': first['image_path'],
            'has_image': 1,
        })
    else:
        db.update_order(order_id, {'image_url': None, 'image_path': None, 'has_image': 0})


@app.post('/orders/<int:order_id>/remove-image')
def remove_order_image(order_id):
    """移除订单图片（P15d）：带 image_id 时精确删除单张，否则回退删除该订单全部图片。"""
    order = db.get_order(order_id)
    if not order:
        return jsonify({'success': False, 'error': '订单不存在'}), 404

    image_id = request.form.get('image_id') or request.args.get('image_id')

    if image_id:
        # 单张删除：删 DB 记录 + 磁盘子目录
        try:
            image_id = int(image_id)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'image_id 无效'}), 400
        rec = db.get_order_image(image_id)
        if not rec or rec['order_id'] != order_id:
            return jsonify({'success': False, 'error': '图片不存在'}), 404
        db.remove_order_image(image_id)
        # 删除该图片子目录 orders/<id>/imgs/<key>/
        if rec.get('image_path'):
            img_dir = os.path.dirname(os.path.join(UPLOAD_DIR, rec['image_path']))
            if os.path.isdir(img_dir):
                shutil.rmtree(img_dir, ignore_errors=True)
        _refresh_order_cover(order_id)
        return jsonify({'success': True, 'image_id': image_id})

    # 无 image_id：回退为清空整个订单图片（兼容旧单图调用）
    for rec in db.get_order_images(order_id):
        db.remove_order_image(rec['id'])
    order_dir = os.path.join(UPLOAD_ORDERS_DIR, str(order_id))
    if os.path.isdir(order_dir):
        shutil.rmtree(order_dir, ignore_errors=True)
    # 兼容旧版平铺文件
    image_url = order.get('image_url', '')
    if image_url:
        filename = os.path.basename(image_url)
        old_path = os.path.join(UPLOAD_DIR, filename)
        if os.path.exists(old_path):
            os.remove(old_path)
    db.update_order(order_id, {'image_url': None, 'image_path': None, 'has_image': 0})
    return jsonify({'success': True})


@app.post('/orders/<int:order_id>/open-folder')
def open_work_folder(order_id):
    """打开订单「工作文件夹」：仅接受 order_id，不接收任意路径（防注入/越权）。

    服务与浏览器同机（本地单机应用），Windows 用 os.startfile 在资源管理器打开；
    非 Windows 兜底 xdg-open/open。路径不存在返回 400（不静默失败）。
    """
    order = db.get_order(order_id)
    if not order:
        return jsonify({'success': False, 'error': '订单不存在'}), 404
    path = (order.get('work_folder') or '').strip()
    if not path:
        return jsonify({'success': False, 'error': '该订单未设置工作文件夹'}), 400
    if not os.path.isdir(path):
        return jsonify({'success': False, 'error': '文件夹不存在或无法访问'}), 400
    try:
        if os.name == 'nt':
            os.startfile(path)  # type: ignore[attr-defined]
        else:
            import subprocess
            subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', path])
    except Exception as e:
        logger.error('打开工作文件夹失败 order=%s path=%s: %s', order_id, path, e)
        return jsonify({'success': False, 'error': '打开文件夹失败'}), 500
    return jsonify({'success': True})


@app.route('/uploads/<path:filename>')
def serve_upload(filename):
    """提供上传文件的访问（支持结构化目录）"""
    return send_from_directory(UPLOAD_DIR, filename)


# ═══════════════════════════════════════════════════════════
# API / HTMX Partial 路由
# ═══════════════════════════════════════════════════════════

@app.route('/api/stats')
def api_stats():
    start_date, end_date, preset = _stats_range_args()
    if _reject_bad_range(start_date, end_date):
        return '日期格式须为 YYYY-MM-DD', 400
    stats = db.get_dashboard_stats(start_date=start_date or None, end_date=end_date or None, preset=preset)
    return render_template('partials/stats_cards.html', stats=stats)


@app.route('/api/stats/detail')
def api_stats_detail():
    """统计卡明细（小票弹窗数据源）"""
    metric = request.args.get('metric', '')
    start_date = request.args.get('from', '')
    end_date = request.args.get('to', '')
    if _reject_bad_range(start_date, end_date):
        return jsonify({'error': '日期格式须为 YYYY-MM-DD'}), 400
    year_str = request.args.get('year', '')
    month_str = request.args.get('month', '')
    year = int(year_str) if year_str.isdigit() else None
    month = int(month_str) if month_str.isdigit() else None
    result = db.get_stats_detail(metric, start_date=start_date or None,
                                 end_date=end_date or None, year=year, month=month)
    return jsonify(result)


@app.route('/api/orders')
def api_orders():
    # 审计 R2-1：复用 /orders 的单一真源 _order_filters_from_args()，消除两处内联重复
    filters = _order_filters_from_args()
    # Spec 61（卡 259）：与 /orders 共用分页真源和 OOB 片段。
    pagination = _orders_pagination(filters)
    filters['page'] = pagination['page']
    orders = db.list_orders(filters)
    _inject_plan_outstanding_for_rows(orders)
    return render_template('partials/order_rows.html', orders=orders,
                           filter_chips=build_filter_chips(filters),
                           pagination=pagination, is_htmx=True)


@app.post('/api/customers/quick')
def api_quick_create_customer():
    """快速创建客户（订单表单内联），返回更新后的下拉选项"""
    name = request.form.get('quick_name', '').strip()
    if not name:
        return '<span style="color:var(--color-danger);font-size:0.82rem;">请输入客户名称</span>', 400

    try:
        cid = db.create_customer({
            'name': name,
            'platform_url': request.form.get('quick_platform', ''),
            'preferences': request.form.get('quick_preferences', ''),
            'notes': request.form.get('quick_notes', ''),
        })
    except ValueError as e:
        # #40 P3：重名客户返 400 HTMX 友好提示，不再 500
        logging.error("api_quick_create_customer 失败: %s", e)
        return f'<span style="color:var(--color-danger);font-size:0.82rem;">{e}</span>', 400

    customers = db.list_customers()
    # 返回 select 并将新客户设为选中
    return render_template('partials/customer_select.html',
                           customers=customers, selected_id=cid)


@app.post('/api/finance/preview')
def api_finance_preview():
    """Spec 44：订单表单金额试算统一接口（前端预览唯一事实源）。

    Spec 45：唯一事实源为 services/finance.calc_financials（A03-1）；
    Spec 48 费用调整系统扩展公式时前端预览自动跟随。
    Spec 48 续（2026-12-23）：可选 body order_id —— 传入时按该单已执行的
    费用调整（加价 / 整单折扣 / 画师赔付）进入合成，与落库 / 详情页同口径；
    缺省（新建订单无 order_id）行为与既有完全一致。
    只读：不落库、不写 settings。输入口径与表单提交一致：
      - source 收标签或 code（calc_financials 内部 resolve_choice_code 归一）
      - deposit/balance 空串按 0；discount_pct/platform_fee_pct 空串按 None
        （NULL = 不打折；费率缺省回填来源默认费率，与保存链路同口径）
    兼容 JSON 与 form-encoded（后者供手工验证）。
    """
    payload = request.get_json(silent=True) or {}

    def _val(key: str, default: str = '') -> str:
        v = payload.get(key)
        if v is None:
            v = request.form.get(key, default)
        return default if v is None else str(v)

    data = {
        'source': _val('source'),
        'deposit': _val('deposit', '0'),
        'balance': _val('balance', '0'),
        'discount_pct': _val('discount_pct') or None,
        'discount_rounding': _val('discount_rounding') or None,  # Spec 83：折扣取整
        'platform_fee_pct': _val('platform_fee_pct') or None,
        'platform_amount': _val('platform_amount') or None,  # Spec 87 方向 B：平台留档
    }
    # 2026-12-23：带 order_id 时把该单「已执行」费用调整纳入合成（与落库/详情页同口径）；
    # 无 order_id（新建、模板试算）保持原行为，adjustments=None 时逐位一致。
    adjustments = None
    raw_oid = _val('order_id').strip()
    if raw_oid.isdigit():
        adjustments = db.get_fee_adjustments(int(raw_oid),
                                             status=finance.FEE_ADJ_EXECUTED)
    calc = finance.calc_financials(data, adjustments=adjustments)
    # 「实收怎么算」步骤链（与详情页 _wf_calc_ctx / calc-breakdown 同口径，前端零公式副本）
    gross = round(float(calc['income'] or 0), 2)
    base_discounted = finance.calc_discounted(
        gross, data['discount_pct'] or None,
        rounding=data['discount_rounding'] or db.DEFAULT_VIP_DISCOUNT_ROUNDING)
    order_disc_amt = round(gross - base_discounted, 2)
    src_code = db.resolve_choice_code('source', data['source']) or data['source']
    is_platform = src_code in db.get_platform_source_codes()
    steps = [{'kind': 'base', 'amount': gross,
              'label': '平台收入' if is_platform else '总价'}]
    if data['discount_pct']:
        disc_rnd = data['discount_rounding'] or db.DEFAULT_VIP_DISCOUNT_ROUNDING
        rnd_label = '' if disc_rnd == 'cent2' else db.DISC_ROUNDING_LABELS.get(disc_rnd, '')
        steps.append({
            'kind': 'discount', 'amount': order_disc_amt,
            'label': '订单折扣 %g%%%s' % (
                float(data['discount_pct']), ('（%s）' % rnd_label) if rnd_label else ''),
        })
    # 2026-12-23（方案 A）：已执行费用调整的合成步骤——与详情页 _detail_body.html
    # 的 calc-steps 同序同口径（折扣 → 客户加价 → 整单折扣 → 画师赔付 → 手续费）。
    # 金额口径唯一来自 sum_adjustments：加价=add_fixed；整单折扣=初始折后×sub_rate；
    # 画师赔付=sub_fixed；赠图不进金额（D6）。
    agg = finance.sum_adjustments(adjustments) if adjustments else None
    if agg and agg.get('has_executed'):
        if agg['add_fixed']:
            steps.append({'kind': 'add', 'amount': round(agg['add_fixed'], 2),
                          'label': '客户加价'})
        if agg['sub_rate']:
            relief = round(base_discounted * agg['sub_rate'], 2)
            if relief:
                steps.append({'kind': 'relief', 'amount': relief,
                              'label': '整单折扣 %g%%' % round(agg['sub_rate'] * 100, 1)})
        if agg['sub_fixed']:
            steps.append({'kind': 'sub_fixed', 'amount': round(agg['sub_fixed'], 2),
                          'label': '画师赔付'})
    fee = round(float(calc['platform_fee'] or 0), 2)
    if fee > 0:
        pct = data['platform_fee_pct']
        if pct is None or pct == '':
            pct = db.get_default_fee_for_source(data['source'])
        steps.append({
            'kind': 'fee', 'amount': fee,
            'label': '手续费' + (' %g%%' % float(pct) if pct is not None else ''),
        })
    steps.append({
        'kind': 'result',
        'amount': round(float(calc['actual_received'] or 0), 2),
        'label': '应收净额',
    })
    return jsonify({
        'income': calc['income'],
        'discounted_income': calc['discounted_income'],
        'platform_fee': calc['platform_fee'],
        'actual_received': calc['actual_received'],
        'steps': steps,
    })


@app.route('/api/orders/gantt-data')
def api_gantt_data():
    return jsonify(db.get_orders_for_gantt())


def _normalize_enum_filters(filters: dict) -> dict:
    """Spec33 卡 164：归一化筛选 dict 中的枚举值（旧中文书签与 code 同结果）。
    系统枚举走 enum_code_or_raw，用户枚举走 resolve_choice_code，非枚举键直通。"""
    _SYS = {'stage': 'stage', 'status': 'payment', 'payment_status': 'payment', 'ddl': 'ddl'}
    _USR = {'source': 'source', 'commission_type': 'commission_type', 'type': 'commission_type'}
    out = {}
    for k, v in filters.items():
        if not v or not isinstance(v, str):
            out[k] = v
            continue
        if k in _SYS:
            out[k] = db.enum_code_or_raw(_SYS[k], v)
        elif k in _USR:
            out[k] = db.resolve_choice_code(_USR[k], v) or v
        else:
            out[k] = v
    return out


def _calendar_filters_from_args():
    """P13b F1：从 query string 读取级联筛选参数。
    Spec33 卡 164：入口归一化——旧中文书签（?stage=完成）与 code（?stage=completed）同结果。
    Spec 50 卡 232：白名单由 5 维扩至 §3.1 全集，与列表同源（B3 修复：日历事件源与
    unscheduled 池同吃统一查询对象）。"""
    _WHITELIST = (
        'stage', 'source', 'commission_type', 'customer_id', 'payment_status',
        'status', 'plan_state', 'payment_mode', 'search', 'week',
        'end_from', 'end_to', 'start_from', 'start_to',
        'created_from', 'created_to', 'completed_from', 'completed_to',
        'amount_min', 'amount_max', 'has_image', 'has_gallery',
        'is_vip', 'is_commercial', 'exclude_hourly', 'received_gap',
    )
    raw = {}
    for k in _WHITELIST:
        v = request.args.get(k)
        if not v:
            continue
        if k == 'customer_id':
            try:
                raw[k] = int(v)
                continue
            except (TypeError, ValueError):
                continue
        if k in ('end_from', 'end_to', 'start_from', 'start_to',
                 'created_from', 'created_to', 'completed_from', 'completed_to'):
            if not _DATE_RE.match(str(v)):
                continue
        raw[k] = v
    return _normalize_enum_filters(raw)


@app.route('/api/orders/calendar-events')
def api_calendar_events():
    color_mode = request.args.get('color', 'source')  # 默认按来源着色
    show_archived = request.args.get('show_archived') == '1'  # P16d 归档显隐开关
    return jsonify(db.get_orders_for_calendar(color_mode=color_mode,
                                              filters=_calendar_filters_from_args(),
                                              show_archived=show_archived))


@app.route('/api/orders/unscheduled')
def api_unscheduled():
    show_archived = request.args.get('show_archived') == '1'  # P16d 与日历开关同步
    filters = _calendar_filters_from_args()
    unscheduled = db.get_unscheduled_orders(filters=filters,
                                            show_archived=show_archived)
    # 卡 234：chips 随池一并同步（单一真源 = filters），供 HTMX OOB 局部刷新
    return render_template('partials/unscheduled_pool.html', unscheduled=unscheduled,
                           filter_chips=build_filter_chips(filters), is_htmx=True)


# ═══════════════════════════════════════════════════════════
# 主题设置
# ═══════════════════════════════════════════════════════════

# 预设主题（内联，源自 git 096f69c settings_service.py；按任务卡 16 扁平化结论不建 app/services/）
PRESET_THEMES = {
    'notion': {
        'label': 'Notion 默认',
        'desc': '温暖纸感 · 经典默认',
        'preview': ['#f9f9f7', '#0b0b0b', '#2a78d6', '#0ca30c', '#fab219', '#d03b3b'],
        'colors': {
            'theme_bg': '#f9f9f7', 'theme_surface': '#fcfcfb', 'theme_sidebar': '#f5f4f1',
            'theme_text': '#0b0b0b', 'theme_text_secondary': '#52514e', 'theme_border': '#e1e0d9',
            'theme_accent': '#0b0b0b', 'theme_link': '#2a78d6',
            'theme_success': '#0ca30c', 'theme_warning': '#fab219', 'theme_danger': '#d03b3b',
            'stage_pending': '#898781', 'stage_sketch': '#2a78d6', 'stage_lineart': '#1baf7a',
            'stage_detail': '#eda100', 'stage_finish': '#4a3aa7', 'stage_completed': '#008300',
            'stage_cancelled': '#e34948',
        },
    },
    'premium': {
        'label': 'Premium',
        'desc': 'Apple 风格 · 精致简洁',
        'preview': ['#f5f5f7', '#1d1d1f', '#0071e3', '#30d158', '#ff9f0a', '#ff3b30'],
        'colors': {
            'theme_bg': '#f5f5f7', 'theme_surface': '#ffffff', 'theme_sidebar': '#efeff1',
            'theme_text': '#1d1d1f', 'theme_text_secondary': '#6e6e73', 'theme_border': '#e8e8ed',
            'theme_accent': '#0071e3', 'theme_link': '#0071e3',
            'theme_success': '#30d158', 'theme_warning': '#ff9f0a', 'theme_danger': '#ff3b30',
            'stage_pending': '#86868b', 'stage_sketch': '#0071e3', 'stage_lineart': '#30d158',
            'stage_detail': '#ff9f0a', 'stage_finish': '#bf5af2', 'stage_completed': '#34c759',
            'stage_cancelled': '#ff3b30',
        },
    },
    'artistic': {
        'label': 'Artistic',
        'desc': '艺术冲击 · 珊瑚撞色',
        'preview': ['#fff9ec', '#0f0c06', '#ff4757', '#00b894', '#ffd23f', '#ff4757'],
        'colors': {
            'theme_bg': '#fff9ec', 'theme_surface': '#fbf8f4', 'theme_sidebar': '#ece4d6',
            'theme_text': '#0f0c06', 'theme_text_secondary': '#544830', 'theme_border': '#dcd1bf',
            'theme_accent': '#ff4757', 'theme_link': '#ff6b9d',
            'theme_success': '#00b894', 'theme_warning': '#ffd23f', 'theme_danger': '#ff4757',
            'stage_pending': '#7a6c52', 'stage_sketch': '#00d2ff', 'stage_lineart': '#00b894',
            'stage_detail': '#ffd23f', 'stage_finish': '#a66cff', 'stage_completed': '#00a77d',
            'stage_cancelled': '#ff4757',
        },
    },
    'codex': {
        'label': 'Codex Dark',
        'desc': '纯黑终端 · 极简代码',
        'preview': ['#000000', '#ededed', '#ffffff', '#4ade80', '#fbbf24', '#f87171'],
        'colors': {
            'theme_bg': '#000000', 'theme_surface': '#0d0d0d', 'theme_sidebar': '#000000',
            'theme_text': '#ededed', 'theme_text_secondary': '#888888', 'theme_border': '#2a2a2a',
            'theme_accent': '#ffffff', 'theme_link': '#60a5fa',
            'theme_success': '#4ade80', 'theme_warning': '#fbbf24', 'theme_danger': '#f87171',
            'stage_pending': '#888888', 'stage_sketch': '#60a5fa', 'stage_lineart': '#2dd4bf',
            'stage_detail': '#fbbf24', 'stage_finish': '#a78bfa', 'stage_completed': '#4ade80',
            'stage_cancelled': '#f87171',
        },
    },
    'doodle': {
        'label': 'Doodle',
        'desc': '手绘涂鸦 · 粉嫩蜡笔',
        'preview': ['#fffbeb', '#2a2a2a', '#ff6b9d', '#6bcb77', '#ff8b3d', '#ff5c5c'],
        'colors': {
            'theme_bg': '#fffbeb', 'theme_surface': '#fffce6', 'theme_sidebar': '#f7f2d6',
            'theme_text': '#2a2a2a', 'theme_text_secondary': '#6b6548', 'theme_border': '#ece5c4',
            'theme_accent': '#ff6b9d', 'theme_link': '#4d96ff',
            'theme_success': '#6bcb77', 'theme_warning': '#ff8b3d', 'theme_danger': '#ff5c5c',
            'stage_pending': '#a69e75', 'stage_sketch': '#4d96ff', 'stage_lineart': '#6bcb77',
            'stage_detail': '#ffd93d', 'stage_finish': '#a66cff', 'stage_completed': '#4caf50',
            'stage_cancelled': '#ff5c5c',
        },
    },
    'dramatic': {
        'label': 'Dramatic',
        'desc': '戏剧舞台 · 朱砂金箔',
        'preview': ['#fff9ee', '#0e0a05', '#c7153a', '#1b9e5e', '#c9a227', '#c7153a'],
        'colors': {
            'theme_bg': '#fff9ee', 'theme_surface': '#fbf8f3', 'theme_sidebar': '#eadfc9',
            'theme_text': '#0e0a05', 'theme_text_secondary': '#5a5040', 'theme_border': '#d8cbae',
            'theme_accent': '#c7153a', 'theme_link': '#3d2e8f',
            'theme_success': '#1b9e5e', 'theme_warning': '#c9a227', 'theme_danger': '#c7153a',
            'stage_pending': '#7a6e55', 'stage_sketch': '#3d2e8f', 'stage_lineart': '#0d8d7a',
            'stage_detail': '#e8730d', 'stage_finish': '#c7153a', 'stage_completed': '#1b9e5e',
            'stage_cancelled': '#e22855',
        },
    },
    'vintage': {
        'label': 'Vintage',
        'desc': '怀旧老报 · 大地色调',
        'preview': ['#faf3e0', '#3e3322', '#d4a017', '#6b8e23', '#8b4513', '#a0452a'],
        'colors': {
            'theme_bg': '#faf3e0', 'theme_surface': '#faf3e0', 'theme_sidebar': '#e4d6b8',
            'theme_text': '#3e3322', 'theme_text_secondary': '#5e4f32', 'theme_border': '#d0be9a',
            'theme_accent': '#d4a017', 'theme_link': '#2f8b8b',
            'theme_success': '#6b8e23', 'theme_warning': '#8b4513', 'theme_danger': '#a0452a',
            'stage_pending': '#7e6b48', 'stage_sketch': '#2f8b8b', 'stage_lineart': '#6b8e23',
            'stage_detail': '#d4a017', 'stage_finish': '#8b4513', 'stage_completed': '#568203',
            'stage_cancelled': '#a0452a',
        },
    },
}

# 所有可自定义的颜色项
THEME_COLORS = [
    # (key, label, group)
    ('theme_bg', '页面背景', '全局'),
    ('theme_surface', '卡片/表面', '全局'),
    ('theme_sidebar', '侧边栏背景', '全局'),
    ('theme_text', '主文字色', '全局'),
    ('theme_text_secondary', '次要文字', '全局'),
    ('theme_border', '边框色', '全局'),
    ('theme_accent', '强调色', '全局'),
    ('theme_link', '链接色', '全局'),
    ('theme_success', '成功/绿色', '语义色'),
    ('theme_warning', '警告/橙色', '语义色'),
    ('theme_danger', '危险/红色', '语义色'),
    # #45 R2：「阶段色」分组已移除，阶段配色统一由「着色模式·按阶段」面板管理
]


@app.route('/settings')
def settings_page():
    all_settings = db.get_all_settings()

    # 预设主题（T14e.2：比对当前主题颜色值判定激活预设，用于高亮）
    preset_themes = []
    for _pid, _p in PRESET_THEMES.items():
        _active = all(
            (all_settings.get(_k) or '').lower() == _v.lower()
            for _k, _v in _p['colors'].items()
        )
        preset_themes.append({
            'id': _pid,
            'label': _p['label'],
            'desc': _p['desc'],
            'preview': _p['preview'],
            'colors': _p['colors'],
            'active': _active,
        })

    # 全局主题色（保持现有分组）
    groups = {}
    for key, label, group in THEME_COLORS:
        groups.setdefault(group, []).append({
            'key': key,
            'label': label,
            'value': all_settings.get(key, ''),
        })

    # 日历着色模式 + 色板
    cal_modes = [
        {'id': 'source', 'name': '按来源', 'icon': '📡'},
        {'id': 'stage', 'name': '按阶段', 'icon': '🎨'},
        {'id': 'ddl', 'name': '按DDL状态', 'icon': '⏰'},
        {'id': 'payment', 'name': '按收款', 'icon': '💰'},
        {'id': 'commission', 'name': '按类别', 'icon': '📋'},
    ]
    # 每个 mode 的默认调色板
    default_palettes = db.CALENDAR_PALETTES

    # #42：source/commission 是可自定义列表，色板行改为遍历实际 choices（含自定义项），
    # 默认色从 CALENDAR_PALETTES 取，取不到兜底灰（与 get_orders_for_calendar 的 default_color 一致）
    # #45 R2：stage 着色面板只显示流程中的活跃阶段（不含 orders 表历史遗留的孤儿阶段）
    # 收集所有流程中的阶段名 + 系统终态（已完成/已取消）
    _flow_stage_seen, _flow_stages = set(), []
    for _flow in db.get_stage_flows():
        for _s in _flow.get('stages', []):
            _n = _s.get('name', '') if isinstance(_s, dict) else ''
            if _n and _n not in _flow_stage_seen:
                _flow_stage_seen.add(_n)
                _flow_stages.append(_n)
    # 系统终态阶段始终保留（即使不在任何流程中）—— 使用动态名称而非硬编码
    for _sys in (db.get_done_stage(), db.get_refund_stage()):
        if _sys not in _flow_stage_seen:
            _flow_stages.append(_sys)
    # 卡 168（spec §5.1）：source/commission 的着色面板与管理区共用 choice_items 同一份清单——
    # 后缀一律 code（日历着色 / 平台勾选 / 费率 / 合并全在 code 空间），显示一律 label（永远中文）。
    # 先各调一次 get_choices 让 auto-discover 把 orders 里的活跃值补建成行，再取清单。
    db.get_choices('source')
    db.get_choices('commission_type')
    source_items = db.get_user_choice_items('source')
    commission_items = db.get_user_choice_items('commission_type')
    _stage_code_by_label = {v: k for k, v in db.CODE_TO_LABEL.get('stage', {}).items()}
    custom_mode_items = {
        # 卡 169 D-3：stage 行的 key 后缀也一律用 code —— 内置阶段的 code 就是流程里的
        # name（pending/sketch/…），与主题读链（_build_theme_css code 优先）、M8 换键结果
        # 三处对齐；自定义阶段名本身没有 code，仍以中文名作后缀，主题读链不消费它。
        'stage': [{'code': s, 'label': db.enum_label('stage', s)} for s in _flow_stages],
        'source': [{'code': r['code'], 'label': r['label']} for r in source_items],
        'commission': [{'code': r['code'], 'label': r['label']} for r in commission_items],
    }

    cal_palettes = {}
    for mode in cal_modes:
        mid = mode['id']
        prefix = f'cal_{mid}_'
        defaults = default_palettes.get(mid, {})
        # ddl/payment 是系统枚举：按注册表 code 出中文标签（此前直出 code）
        rows = custom_mode_items.get(mid) or [
            {'code': c, 'label': db.enum_label(mid, c)} for c in defaults]
        items = []
        for row in rows:
            code = row['code'] if isinstance(row, dict) else row
            label = row['label'] if isinstance(row, dict) else row
            # 卡 169 D-3：后缀一律 code（stage 内置行同此，见 custom_mode_items 注释）
            key = f'{prefix}{code}'
            default_color = (defaults.get(code)
                             or defaults.get(_stage_code_by_label.get(code, ''))
                             or '#b0b0aa')
            items.append({
                'key': key,
                'code': code,
                'label': label,
                'value': all_settings.get(key, default_color),
                'default': default_color,
            })
        cal_palettes[mid] = items

    # #50：稿件类别/来源在订单中的使用计数（按 code），用于前端删除保护
    commission_active_counts = {}
    source_active_counts = {}
    try:
        _conn = db.get_db()
        for r in _conn.execute(
            f"SELECT commission_type, COUNT(*) AS cnt FROM orders "
            f"WHERE commission_type IS NOT NULL AND commission_type != '' "
            f"AND {db.alive_orders_sql()} "
            f"GROUP BY commission_type"
        ).fetchall():
            commission_active_counts[r['commission_type']] = r['cnt']
        for r in _conn.execute(
            f"SELECT source, COUNT(*) AS cnt FROM orders "
            f"WHERE source IS NOT NULL AND source != '' "
            f"AND {db.alive_orders_sql()} "
            f"GROUP BY source"
        ).fetchall():
            source_active_counts[r['source']] = r['cnt']
        _conn.close()
    except Exception as e:
        logging.error('统计订单使用计数失败: %s', e)

    # 来源管理（卡 168：清单/平台标记/费率一律取自 choice_items，不再读 settings 遗留键）
    font_size = all_settings.get('font_size', _DEFAULT_FONT_SIZE)
    font_family = all_settings.get('font_family', 'system')
    # Spec 52（卡 238）：详情页字段显隐（存隐藏集，默认全显示）
    detail_hidden = db.get_detail_hidden_fields()

    # P16j：自定义 CSS 主题（导入并存为预设）
    custom_themes = _load_custom_themes(all_settings)
    active_custom_theme = all_settings.get('active_custom_theme', '')
    theme_err = request.args.get('theme_err', '')
    # Spec 62 卡 264（D18）：统一保存校验失败的错误回显（原子回滚后停留原标签）
    save_err = request.args.get('save_err', '')

    # #45 R5：配色预设（整套 cal_* 配色命名保存/切换）；#47 记录使用中预设
    palette_presets = _load_palette_presets(all_settings)
    palette_err = request.args.get('palette_err', '')
    palette_active_id = all_settings.get('palette_active_id', '')

    # Spec 62 卡 264（T62.14）：「阶段归一」清单计算已退役——合法自定义阶段（stg_NNN）
    # 不再被误判为脏数据；数据检查改由设置页流程管理的引用明细承担。

    return render_template('settings.html',
                           custom_themes=custom_themes,
                           active_custom_theme=active_custom_theme,
                           theme_err=theme_err,
                           save_err=save_err,
                           palette_presets=palette_presets,
                           palette_err=palette_err,
                           palette_active_id=palette_active_id,
                           preset_themes=preset_themes,
                           groups=groups,
                           cal_modes=cal_modes,
                           active_cal_mode=_settings_active_cal_mode(cal_modes, all_settings),
                           cal_palettes=cal_palettes,
                           stage_palette_groups=db.get_stage_palette_groups(),  # Spec 62 卡 265
                           flow_order_counts=db.get_flow_order_counts(),      # 卡 268 F3：流程订单数
                           default_flow_id=db.get_default_flow_id(),          # 卡 269：默认流程
                           commission_items=commission_items,
                           commission_active_counts=commission_active_counts,
                           source_items=source_items,
                           source_active_counts=source_active_counts,
                           vip_discount_presets=db.get_vip_discount_presets(),  # Spec19
                           vip_discount_rounding=db.get_vip_discount_rounding(),  # Spec 83
                           font_size=font_size,
                           font_family=font_family,
                           font_size_choices=_FONT_SIZE_CHOICES,  # Spec 52（卡 239）
                           detail_hidden=detail_hidden,
                           detail_field_meta=_DETAIL_FIELD_META,
                           detail_group_label=_DETAIL_GROUP_LABEL,
                           detail_section_meta=_DETAIL_SECTION_META,
                           # Spec 70（卡 315）：显示方案面板数据
                           display_schemes=db.get_display_schemes(),
                           display_catalog=db.DISPLAY_FIELD_CATALOG,
                           display_sections=db.DISPLAY_SECTIONS,
                           all_settings=all_settings,
                           # Spec 92：云端 AI 默认地址/模型（设置页留空时自动预填，用户可改）
                           ai_fill_default_url=_AI_FILL_DEFAULT_API_URL,
                           ai_fill_default_model=_AI_FILL_DEFAULT_MODEL,
                           db_path=db.DB_PATH,
                           data_recovery_needed=db.check_data_recovery_needed(),
                           backup_dir=db.get_backup_dir(),
                           default_backup_dir=db.DEFAULT_BACKUP_DIR,
                           backup_count=len(db.get_backup_list()),
                           feed_url=_build_feed_url(all_settings.get('feed_token', '')))  # Spec20 卡 86


@app.route('/settings/system')
def settings_system_page():
    """Spec 64 卡 280：系统设置已并入设置页第 4 个 tab（panel-system）。
    旧独立页路由保留为 302 重定向到设置页系统 tab，兼容书签/旧链接，避免 404。"""
    return redirect(url_for('settings_page') + '#panel=system')


@app.post('/settings')
def save_settings():
    data = dict(request.form)
    data.pop('_next', None)  # 页面回跳字段（系统子页），非设置键，不落库

    # Spec19 VIP 折扣预设：逗号分隔 → 校验每项 ∈ (0,100] → JSON 数组落库；
    # 全部非法时丢弃该键（保留原值），防整表设置保存被单个卡片拖垮
    # Spec 83：折扣取整默认档——仅接受三档白名单，非法丢弃该键保留原值
    if 'vip_discount_rounding' in data:
        _vdr = str(data['vip_discount_rounding'] or '').strip()
        if _vdr in ('cent2', 'floor_yuan', 'round_yuan'):
            data['vip_discount_rounding'] = _vdr
        else:
            logging.warning('vip_discount_rounding 保存跳过：非法值 %r', data.get('vip_discount_rounding'))
            data.pop('vip_discount_rounding')

    if 'vip_discount_presets' in data:
        raw = data.pop('vip_discount_presets')
        presets = []
        for item in raw.split(','):
            item = item.strip()
            if not item:
                continue
            try:
                f = float(item)
            except ValueError:
                continue
            if 0 < f <= 100:
                presets.append(int(f) if f == int(f) else f)
        if presets:
            data['vip_discount_presets'] = json.dumps(presets)
        else:
            logging.warning('vip_discount_presets 保存跳过：无合法预设值（每项须 ∈ (0,100]）')

    # Spec 36 §5.1/§6：非法字号不写入 settings，保留原值（沿用上方丢弃-保留约定），
    # 防止直接构造请求注入未知 --font-size-base 污染主题 CSS。
    # Spec 52（卡 239）：白名单改为引用 `_FONT_SIZE_CHOICES`（单一真源，4 档 → 9 档）。
    if 'font_size' in data and data['font_size'] not in _FONT_SIZE_CHOICES:
        logging.warning('font_size 保存跳过：非法值 %r（仅接受 %s）',
                        data['font_size'], '/'.join(_FONT_SIZE_CHOICES))
        data.pop('font_size')

    # Spec 51（卡 236）：每工作日工时。非法值（非数字 / ≤0）**丢弃该键保留原值**
    # （沿用上方 font_size 的丢弃-保留约定），防污染设置表；读取侧 get_workday_hours
    # 另有 None 兜底（双保险，历史脏数据仍显式显 — 而非静默取默认）。
    if 'workday_hours' in data:
        try:
            _wdh = float(str(data['workday_hours']).strip())
        except (TypeError, ValueError):
            _wdh = 0.0
        if not (_wdh > 0):
            logging.warning('workday_hours 保存跳过：非法值 %r（须为正数）',
                            data.get('workday_hours'))
            data.pop('workday_hours')

    # Spec 58 阶段 3：回收站保留天数。非法值（非数字 / 负数）**丢弃该键保留原值**
    # （沿用上方 workday_hours 约定）；0 = 永久保留（仅手动清除），合法并落库。
    # 读取侧 get_recycle_bin_retention_days 另有 None 兜底（双保险）。
    if 'recycle_bin_retention_days' in data:
        try:
            _rbd = int(float(str(data['recycle_bin_retention_days']).strip()))
        except (TypeError, ValueError):
            _rbd = -1
        if _rbd < 0:
            logging.warning('recycle_bin_retention_days 保存跳过：非法值 %r（须为非负整数，0=永久保留）',
                            data.get('recycle_bin_retention_days'))
            data.pop('recycle_bin_retention_days')
        else:
            data['recycle_bin_retention_days'] = str(_rbd)

    # Spec 70（卡 315/316）：显示方案 display_schemes JSON（前端面板序列化）。坏 JSON / 非法结构 → 丢弃保留原值。
    if 'display_schemes' in data:
        raw_ds = data.pop('display_schemes')
        try:
            parsed_ds = json.loads(raw_ds) if raw_ds else None
        except (TypeError, ValueError):
            parsed_ds = None
            logging.warning('display_schemes 保存跳过：JSON 非法')
        if parsed_ds is not None:
            norm_ds = db.normalize_display_schemes(parsed_ds)
            if norm_ds is None:
                logging.warning('display_schemes 保存跳过：结构非法（或全隐藏）')
            else:
                data['display_schemes'] = json.dumps(norm_ds, ensure_ascii=False)
        elif raw_ds:
            pass

    # Spec 52（卡 238）：详情页字段显隐。表单提交的是「**显示**」清单（复选框），
    # 服务端反推隐藏集 = 白名单全集 − 已勾选。须有隐藏标记位 detail_display_submitted=1
    # 才处理，否则「用户把该卡片折叠未提交」会被误判为「全不勾 = 全隐藏」。
    if data.pop('detail_display_submitted', None) == '1':
        visible_raw = request.form.getlist('detail_visible')
        unknown = sorted(set(visible_raw) - _DETAIL_ALL_KEYS)
        if unknown:
            logging.warning('detail_visible 剔除未知字段 key：%s', unknown)
        visible = {k for k in visible_raw if k in _DETAIL_ALL_KEYS}
        if not visible:
            # 全隐藏会让详情页变成空白页且无从恢复（复选框也一起消失），判定为误操作：
            # 沿用丢弃-保留约定，保留原值并告警
            logging.warning('detail_visible 为空（全隐藏），保留原设置不写入')
        else:
            data['detail_hidden_fields'] = json.dumps(sorted(_DETAIL_ALL_KEYS - visible))

    # 来源/类别清单：提交的隐藏清单是**唯一事实源**（卡 168）——token 允许 code 或中文名，
    # reconcile_choice_list 负责认旧名（改名）、补新名（建行）、删漏项（带 D9 引用保护）
    source_tokens = None
    if 'source_list_input' in data:
        source_tokens = [x.strip() for x in data.pop('source_list_input').split(',') if x.strip()]
    commission_tokens = None
    if 'commission_type_list' in data:
        commission_tokens = [x.strip() for x in data.pop('commission_type_list').split(',')
                             if x.strip()]
    # 平台勾选（platform_<x>）与默认费率（default_fee_<x>）不再是 settings 键，
    # 转写 choice_items 的 is_platform / default_fee_pct 列
    platform_tokens = [data.pop(k) for k in [k for k in data if k.startswith('platform_')]]
    fee_map = {k[len('default_fee_'):]: data.pop(k)
               for k in [k for k in data if k.startswith('default_fee_')]}
    # Spec 57：计费规则（fee_rule_<code> = "<基数>|<取整>"），转写 choice_items 两列
    fee_rule_map = {k[len('fee_rule_'):]: data.pop(k)
                    for k in [k for k in data if k.startswith('fee_rule_')]}
    # Spec 28 phase-14（task-132）：来源删除确认清单（D9 确认对话框产出，逗号分隔）
    confirmed_deletes = [x.strip() for x in
                         data.pop('confirmed_source_deletes', '').split(',') if x.strip()]
    # 卡 168 T168.4：这四个键已由迁移引擎退役，任何来源的表单键都不许再落库
    for _k in ('source_list', 'platform_sources', 'payment_status_list', 'commission_type_list'):
        data.pop(_k, None)

    # Spec20 卡 86：开关开启且 token 为空 → 自动生成（32 位 hex），随下方事务落库
    if data.get('feed_enabled') == '1' and not data.get('feed_token') \
            and not db.get_all_settings().get('feed_token'):
        data['feed_token'] = secrets.token_hex(16)

    # Spec 62 卡 264（T62.11）：流程预设随「保存设置」单次提交原子落库。
    # 解析在事务外完成（JSON 非法 → 整笔不进入写入）；归一+校验用 conn 版 helper
    # 在同一事务内执行，任一流程非法 raise → 连普通设置一起回滚（零写入）。
    stage_flows_json_raw = data.pop('stage_flows_json', None)
    parsed_flows = None
    flow_parse_err = ''
    if stage_flows_json_raw:
        try:
            parsed_flows = json.loads(stage_flows_json_raw)
            if not isinstance(parsed_flows, list) or not parsed_flows:
                flow_parse_err = '至少需要一条流程'
                parsed_flows = None
        except Exception:
            flow_parse_err = '流程数据格式非法（JSON 解析失败）'
            parsed_flows = None

    # 卡 168 T168.5：清单对齐 + 属性列写入 + 设置落库同事务（中途失败整体回滚）
    # Spec 62 卡 264：流程写入并入同一事务；校验失败连同普通设置一起回滚。
    _panel_raw = request.form.get('active_panel', 'theme')
    # Spec 64 卡 280：system 并入设置页第 4 个 tab，保存后回跳该标签；Spec 92 加 ai
    _panel_hash = '#panel=' + _panel_raw if _panel_raw in ('theme', 'source', 'appearance', 'display', 'system', 'ai') else ''
    if flow_parse_err:
        return redirect(url_for('settings_page') + '?save_err=' +
                        quote(flow_parse_err, safe='') + _panel_hash)
    try:
        with db.transaction() as conn:
            if parsed_flows is not None:
                normalized = db.normalize_and_validate_flows_conn(conn, parsed_flows)
                data['stage_flows'] = json.dumps(normalized, ensure_ascii=False)
                db._invalidate_stage_flows_cache()
            if commission_tokens is not None:
                db.reconcile_choice_list(conn, 'commission_type', commission_tokens, confirmed_deletes)
            if source_tokens is not None:
                db.reconcile_choice_list(conn, 'source', source_tokens, confirmed_deletes)
            # 未勾选任何平台 = 提交空列表（原始清单在场即视为已提交），不能当成"未提交"跳过
            db.set_source_platform_fees(
                conn, platform_tokens if source_tokens is not None else None, fee_map)
            # Spec 57：计费规则与费率同源同事务（任一失败整体回滚，避免规则与费率错位）
            if fee_rule_map:
                db.set_source_fee_rules(conn, fee_rule_map)
            # 日历着色面板是另一处独立 DOM：清单里已不存在的 code 的 cal_* 表单键要剔除，
            # 否则 update_settings 会把刚清理的颜色键复活（task-133 实测坑）
            for _kind, _prefix in (('source', 'cal_source_'),
                                   ('commission_type', 'cal_commission_')):
                _live = {r[0] for r in conn.execute(
                    'SELECT code FROM choice_items WHERE kind=?', (_kind,)).fetchall()}
                for _k in [k for k in data
                           if k.startswith(_prefix) and k[len(_prefix):] not in _live]:
                    del data[_k]
            db.update_settings(data, conn=conn)
    except ValueError as e:
        # Spec 62 卡 264（D18）：流程校验失败 → 整笔零写入，停留原标签并回传错误
        logging.warning('保存设置校验失败（已回滚）：%s', e)
        return redirect(url_for('settings_page') + '?save_err=' +
                        quote(str(e), safe='') + _panel_hash)
    # 标签保持：保存成功后回原标签（panel 来自表单隐藏字段，整页 redirect 携带）
    _panel = _panel_raw if _panel_raw in ('theme', 'source', 'appearance', 'display', 'system', 'ai') else 'theme'
    _cal_mode = (request.form.get('cal_mode') or '').strip()
    # Spec20：feed 开启即时生效（幂等，重复保存不双拉）；关闭需重启（spec §6 口径）
    if data.get('feed_enabled') == '1':
        start_feed_server()
    # 系统子页（/settings/system）的表单经 _next 回跳本页；白名单防开放重定向
    _next = request.form.get('_next', '')
    if _next in ('/settings', '/settings/system'):
        return redirect(_next)
    _q = ('?cal_mode=' + _cal_mode) if _cal_mode else ''
    return redirect(url_for('settings_page') + _q + '#panel=' + _panel)


@app.post('/settings/feed-token/rotate')
def rotate_feed_token():
    """Spec20 卡 86 T20.8：重新生成 feed token。端点只认 settings 当前 token（无缓存），
    旋转后旧 URL 立即失效；页面刷新显示新 URL。"""
    new_token = secrets.token_hex(16)
    try:
        db.update_settings({'feed_token': new_token})
    except Exception as e:
        logging.error("rotate_feed_token 失败：%s", e)
        return jsonify({'success': False, 'error': '令牌更新失败，请重试'}), 500
    return jsonify({'success': True, 'token': new_token, 'url': _build_feed_url(new_token)})


@app.post('/settings/commission-merge')
def merge_commission_types_route():
    """类别合并：将多个旧类别统一为新名称，同步更新订单 + 设置列表 + 颜色配置。"""
    data = request.get_json(silent=True) or {}
    old_names = data.get('old_names', [])
    new_name = (data.get('new_name') or '').strip()
    if not old_names or not new_name:
        return jsonify({'success': False, 'error': '请选择要合并的类别并输入目标名称'}), 400
    if len(old_names) < 2:
        return jsonify({'success': False, 'error': '至少选择 2 个类别才能合并'}), 400
    try:
        result = db.merge_commission_types(old_names, new_name)
    except Exception as e:
        logging.error('类别合并失败: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500
    return jsonify({
        'success': True,
        'message': f'已将 {result["total"]} 单合并为「{new_name}」',
        'merged': result['merged'],
    })


@app.post('/settings/source-merge')
def merge_sources_route():
    """来源合并（Spec 28 task-132）：多个旧来源统一为新名称，同步订单 +
    source_list + 平台标记 + 费率配置 + 日历颜色 + 费率快照级联（单事务）。
    UI 接线归 task-133。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    data = request.get_json(silent=True) or {}
    old_names = data.get('old_names', [])
    new_name = (data.get('new_name') or '').strip()
    if not isinstance(old_names, list) or not old_names or not new_name:
        return jsonify({'success': False, 'error': '请选择要合并的来源并输入目标名称'}), 400
    cleaned = [o.strip() for o in old_names if isinstance(o, str) and o.strip()]
    if not cleaned:
        return jsonify({'success': False, 'error': '请选择要合并的来源并输入目标名称'}), 400
    # 卡 271：目标名允许等于某个已有来源（把其他来源并入它）；目标自身若在勾选列表里，
    # db.merge_sources 会按 code 跳过，不算错误。仅当没有任何可合并项时才提示。
    try:
        result = db.merge_sources(cleaned, new_name)
    except Exception as e:
        logging.error('来源合并失败: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500
    # 卡 271：区分两种「0 单」——没有任何来源被合并（真无内容）vs 来源已合并但暂无订单
    if not result.get('merged_codes'):
        return jsonify({
            'success': False,
            'error': '所选来源都已指向目标，没有可合并的内容（请勾选其他来源）',
        }), 400
    _tlabel = result.get('target_label') or new_name
    _n_src = len(result.get('merged_codes') or [])
    if result.get('target_existed'):
        message = f'已将 {result["total"]} 单并入已有来源「{_tlabel}」'
    else:
        message = f'已将 {result["total"]} 单合并为「{_tlabel}」'
    if not result.get('total'):
        message = f'已合并 {_n_src} 个来源到「{_tlabel}」（这些来源暂无订单，仅清理列表）'
    resp = jsonify({'success': True, 'message': message, 'merged': result['merged'],
                    'target_existed': bool(result.get('target_existed'))})
    # HX-Trigger json.dumps 默认 ensure_ascii → latin-1 安全（历史坑已备案）
    resp.headers['HX-Trigger'] = json.dumps({'showToast': message, 'refreshList': True})
    return resp


@app.post('/settings/stage-flows')
def save_stage_flows_route():
    """Spec12：保存阶段流程预设（JSON body）。成功返回 200 + Toast，失败返回 400。"""
    # 优先取 JSON body；为兼容 HTMX form fallback 也读 request.form['flows']（前端可任选）
    if request.is_json:
        flows = request.get_json(silent=True) or []
    else:
        raw = request.form.get('flows', '')
        try:
            flows = json.loads(raw) if raw else []
        except Exception:
            flows = None
    if not isinstance(flows, list):
        return jsonify({'error': 'flows 必须是数组'}), 400
    if not flows:
        return jsonify({'error': '至少需要一条流程'}), 400
    try:
        db.save_stage_flows(flows)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': f'保存失败: {e}'}), 500
    resp = jsonify({'success': True, 'count': len(flows)})
    resp.headers['HX-Trigger'] = json.dumps({'showToast': f'已保存 {len(flows)} 条流程预设（仅影响之后创建的订单）'})
    return resp


@app.post('/settings/normalize-stage')
def normalize_stage_route():
    """Spec 62 卡 264（T62.14）：「阶段归一」已退役。

    旧模型把合法自定义阶段（stg_NNN）误判为脏数据并提供批量归一，会制造越界阶段；
    v2 模型下改由「设置 > 阶段流程管理」的同流程迁移（/settings/stage-migrate）承担，
    且须明确订单明细。此端点保留仅为让旧书签/脚本得到明确失败信号，不再写库。
    """
    return jsonify({
        'success': False,
        'error': '「阶段归一」已退役，请在「设置 → 阶段流程管理」中使用同流程迁移。',
    }), 410


@app.post('/settings/stage-refs')
def stage_refs_route():
    """Spec 62 卡 264（T62.13）：阶段引用明细，服务器重算，不信任前端计数。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    data = request.get_json(silent=True) or {}
    flow_name = str(data.get('flow_name') or '').strip()
    stage = str(data.get('stage') or '').strip()
    flow_id = str(data.get('flow_id') or '').strip()
    # 卡 268 F3：按流程列全部订单（设置页「N 单」展开用），与按阶段列明细共用本端点
    if flow_id and not stage:
        try:
            refs = db.list_flow_order_refs(flow_id)
        except Exception as e:
            logging.error('流程订单明细失败：%s', e)
            return jsonify({'success': False, 'error': str(e)}), 500
        return jsonify({'success': True, 'refs': refs, 'count': len(refs)})
    if not stage:
        return jsonify({'success': False, 'error': '缺少阶段'}), 400
    try:
        # Spec 84 阶段 0：透传 flow_id 以精确区分同名流程（删除保护入口会传）
        refs = db.list_stage_refs(flow_name, stage, flow_id=flow_id or None)
    except Exception as e:
        logging.error('阶段引用明细失败：%s', e)
        return jsonify({'success': False, 'error': str(e)}), 500
    return jsonify({'success': True, 'refs': refs, 'count': len(refs)})


@app.post('/settings/stage-migrate')
def stage_migrate_route():
    """Spec 62 卡 264（T62.13）：同流程阶段迁移，只改 current_stage。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    data = request.get_json(silent=True) or {}
    order_ids = data.get('order_ids') or []
    from_stage = str(data.get('from_stage') or '').strip()
    to_stage = str(data.get('to_stage') or '').strip()
    flow_name = str(data.get('flow_name') or '').strip()
    if not order_ids or not from_stage or not to_stage or not flow_name:
        return jsonify({'success': False, 'error': '参数不完整'}), 400
    try:
        result = db.migrate_stage(order_ids, from_stage, to_stage, flow_name)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error('同流程迁移失败：%s', e)
        return jsonify({'success': False, 'error': str(e)}), 500
    msg = f"已将 {result['updated']} 单迁移到「{result['to_stage']}」"
    resp = jsonify(dict(result, success=True, message=msg))
    resp.headers['HX-Trigger'] = json.dumps({'showToast': msg, 'refreshList': True})
    return resp


@app.post('/settings/stage-enabled')
def stage_flow_enabled_route():
    """Spec 62 卡 264（T62.13）：使用中的流程只能停用，不物理删除。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    data = request.get_json(silent=True) or {}
    flow_name = str(data.get('flow_name') or '').strip()
    flow_id = str(data.get('flow_id') or '').strip()
    enabled = bool(data.get('enabled', False))
    if not flow_name:
        return jsonify({'success': False, 'error': '缺少流程名'}), 400
    try:
        # Spec 84 阶段 0：透传 flow_id 精确停用同名流程中的目标那一条
        result = db.set_stage_flow_enabled(flow_name, enabled, flow_id=flow_id or None)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error('流程停用失败：%s', e)
        return jsonify({'success': False, 'error': str(e)}), 500
    return jsonify(result)


@app.post('/settings/default-flow')
def set_default_flow_route():
    """卡 269：设置默认流程（无快照订单归入该流程）。空 flow_id = 回退出厂默认。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    data = request.get_json(silent=True) or {}
    flow_id = str(data.get('flow_id') or '').strip()
    try:
        result = db.set_default_flow_id(flow_id)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error('设置默认流程失败：%s', e)
        return jsonify({'success': False, 'error': str(e)}), 500
    return jsonify(result)


@app.post('/settings/reset')
def reset_settings_route():
    db.reset_settings()
    return redirect(url_for('settings_page'))


# ── #45 R1 日历着色模式偏好（微端点：避开 save_settings 对 platform_sources 的无条件重写） ──
@app.post('/settings/color-mode')
def save_color_mode():
    mode = (request.form.get('mode') or '').strip()
    if mode in ('source', 'stage', 'ddl', 'payment', 'commission'):
        db.update_settings({'calendar_color_mode': mode})
    return ('', 204)


# ── P21a 收入页自定义布局（微端点：同样避开 save_settings 对 platform_sources 的重写） ──
@app.post('/settings/income-layout')
def save_income_layout():
    raw = (request.form.get('layout') or '').strip()
    if raw == '':
        db.update_settings({'income_layout': ''})   # 空串 = 重置回模板默认
        return ('', 204)
    if len(raw) > 8000:
        return ('layout too large', 400)
    try:
        nodes = json.loads(raw)
    except ValueError:
        logging.error('P21a 布局保存失败：非法 JSON（长度 %d）', len(raw))
        return ('invalid json', 400)
    if not isinstance(nodes, list) or not nodes:
        return ('invalid layout', 400)
    clean = []
    for n in nodes:
        if not isinstance(n, dict):
            continue
        bid = str(n.get('id') or '').strip()
        if not bid or len(bid) > 40:
            continue
        try:
            clean.append({
                'id': bid,
                'x': max(0, min(11, int(n.get('x') or 0))),
                'y': max(0, min(999, int(n.get('y') or 0))),
                'w': max(1, min(12, int(n.get('w') or 1))),
                'h': max(1, min(200, int(n.get('h') or 1))),
            })
        except (TypeError, ValueError):
            continue
    if not clean:
        return ('invalid layout', 400)
    db.update_settings({'income_layout': json.dumps(clean, ensure_ascii=False)})
    return ('', 204)


# ── P22b 数据备份管理（微端点：JSON 响应，页面 fetch 直读） ──
@app.get('/settings/backups')
def get_backups():
    try:
        return jsonify({'success': True, 'backups': db.get_backup_list()})
    except Exception as e:
        logging.error('获取备份列表失败: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500


@app.post('/settings/backup')
def create_backup():
    try:
        ok, msg = db.create_manual_backup()
        if ok:
            return jsonify({'success': True, 'message': msg})
        return jsonify({'success': False, 'error': msg}), 500
    except Exception as e:
        logging.error('创建备份失败: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500


@app.post('/settings/backup-dir')
def save_backup_dir():
    """设置备份目录：校验路径存在且可写，保存到 settings 表。"""
    path = (request.form.get('path') or '').strip()
    ok, msg = db.set_backup_dir(path)
    return jsonify({'success': ok, 'message': msg})


@app.post('/settings/restore/<filename>')
def restore_backup_route(filename):
    try:
        ok, msg = db.restore_backup(filename)
        if ok:
            return jsonify({'success': True, 'message': msg})
        return jsonify({'success': False, 'error': msg}), 500
    except Exception as e:
        logging.error('恢复备份失败: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500


# ── Spec 66 数据迁移包（导出/导入，微端点） ──
@app.get('/settings/migration/export')
def export_migration_package():
    """导出迁移包：生成 .oimimo 单文件（db + uploads + manifest），作为附件下载。"""
    from services import migration
    try:
        target = os.path.join(
            db.data_dir(), 'exports',
            'oimimo-backup-' + datetime.now().strftime('%Y%m%d_%H%M%S') + '.oimimo')
        ok, msg, stats = migration.export_package(target, UPLOAD_DIR, APP_VERSION)
        if not ok:
            return jsonify({'success': False, 'error': msg}), 500
        return send_file(target, as_attachment=True,
                         download_name=os.path.basename(target),
                         mimetype='application/zip')
    except Exception as e:
        logging.error('导出迁移包失败: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500


@app.post('/settings/migration/import')
def import_migration_package():
    """导入迁移包：mode=replace（覆盖，默认）/ merge（合并）。"""
    from services import migration
    file = request.files.get('file')
    mode = (request.form.get('mode') or 'replace').strip()
    if not file or not file.filename:
        return jsonify({'success': False, 'error': '请选择迁移包文件'}), 400
    if not file.filename.lower().endswith('.oimimo'):
        return jsonify({'success': False, 'error': '仅支持 .oimimo 迁移包'}), 400
    if mode not in ('replace', 'merge'):
        mode = 'replace'
    fd, tmp = tempfile.mkstemp(suffix='.oimimo')
    os.close(fd)
    file.save(tmp)
    try:
        ok, msg, stats = migration.import_package(tmp, UPLOAD_DIR, APP_VERSION, mode)
    except Exception as e:
        logging.error('导入迁移包失败: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    if ok:
        return jsonify({'success': True, 'message': msg, 'stats': stats})
    return jsonify({'success': False, 'error': msg}), 400


# ── Spec 67 使用习惯备份（导出/导入） ──
@app.get('/settings/preferences/export')
def export_preferences():
    from services import preferences
    try:
        data = preferences.export_preferences()
        return jsonify({'success': True, 'app_version': APP_VERSION, **data})
    except Exception as e:
        logging.error('导出使用习惯失败: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500


@app.post('/settings/preferences/import')
def import_preferences():
    from services import preferences
    data = request.get_json(silent=True) or {}
    ok, msg = preferences.import_preferences(data)
    if ok:
        return jsonify({'success': True, 'message': msg})
    return jsonify({'success': False, 'error': msg}), 400


@app.post('/settings/backup/delete/<filename>')
def delete_backup_route(filename):
    try:
        ok, msg = db.delete_backup(filename)
        if ok:
            return jsonify({'success': True, 'message': msg})
        return jsonify({'success': False, 'error': msg}), 400
    except Exception as e:
        logging.error('删除备份失败: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500


# ── P16j 自定义主题：导入 / 选用 / 删除 ──
@app.post('/settings/theme/import')
def import_custom_theme():
    """导入 CSS 并命名保存为自定义预设，保存后即选用。"""
    name = (request.form.get('theme_name') or '').strip()
    css_raw = request.form.get('theme_css') or ''
    if not name:
        return redirect(url_for('settings_page', theme_err='请填写主题名称'))
    css, err = _sanitize_theme_css(css_raw)
    if err:
        return redirect(url_for('settings_page', theme_err=err))
    settings = db.get_all_settings()
    themes = _load_custom_themes(settings)
    tid = 'custom_%d' % int(time.time() * 1000)
    themes.append({'id': tid, 'name': name, 'css': css})
    db.update_settings({
        'custom_themes': json.dumps(themes, ensure_ascii=False),
        'active_custom_theme': tid,
    })
    return redirect(url_for('settings_page'))


@app.post('/settings/theme/apply')
def apply_custom_theme():
    """选用一个已保存的自定义主题。"""
    tid = request.form.get('theme_id') or ''
    settings = db.get_all_settings()
    themes = _load_custom_themes(settings)
    if any(t.get('id') == tid for t in themes):
        db.update_settings({'active_custom_theme': tid})
    return redirect(url_for('settings_page'))


@app.post('/settings/theme/delete')
def delete_custom_theme():
    """删除一个自定义主题（不影响内置预设）。"""
    tid = request.form.get('theme_id') or ''
    settings = db.get_all_settings()
    themes = [t for t in _load_custom_themes(settings) if t.get('id') != tid]
    updates = {'custom_themes': json.dumps(themes, ensure_ascii=False)}
    if settings.get('active_custom_theme') == tid:
        updates['active_custom_theme'] = ''
    db.update_settings(updates)
    return redirect(url_for('settings_page'))


# ── #45 R5 配色预设：保存 / 选用 / 删除（仿 P16j 自定义主题三端点） ──
def _load_palette_presets(settings: dict):
    """解析 settings['palette_presets']（JSON 列表 [{id,name,colors}]），异常回退空列表。"""
    raw = settings.get('palette_presets', '')
    if not raw:
        return []
    try:
        presets = json.loads(raw)
        return [p for p in presets
                if isinstance(p, dict) and p.get('id') and isinstance(p.get('colors'), dict)]
    except Exception as e:
        logging.error(f'palette_presets 解析失败: {e}')
        return []


def _settings_active_cal_mode(cal_modes, all_settings=None):
    """设置页当前激活的着色模式 id：?cal_mode= 显式优先 → 偏好 calendar_color_mode → 首个。

    A+B+C 修复（用户反馈「点保存整页刷新后跳回按来源」）：palette 保存/选用/更新后
    重定向回设置页并带 ?cal_mode=<当前编辑模式>#panel=theme，页面初始化即回到刚才那套模式。
    """
    ids = {m.get('id') for m in (cal_modes or [])}
    which = (request.args.get('cal_mode') or '').strip()
    if which in ids:
        return which
    try:
        pref = (all_settings or {}).get('calendar_color_mode', '')
    except Exception:
        pref = ''
    if pref in ids:
        return pref
    return (cal_modes[0].get('id') if cal_modes else 'source')


def _palette_redirect(cal_mode=''):
    """配色预设动作完成后回设置页：保留当前编辑的着色模式 + 回到「主题」tab。"""
    url = url_for('settings_page') + '#panel=theme'
    if cal_mode:
        url = url_for('settings_page', cal_mode=cal_mode) + '#panel=theme'
    return redirect(url)


@app.post('/settings/palette/save')
def save_palette_preset():
    """把当前全部 cal_* 配色（五种模式所有标签色）打包命名保存为一套预设。"""
    name = (request.form.get('palette_name') or '').strip()
    _cm = (request.form.get('cal_mode') or '').strip()
    if not name:
        return redirect(url_for('settings_page', palette_err='请填写预设名称') + ('&' if _cm else '?') + ('cal_mode=' + _cm if _cm else ''))
    settings = db.get_all_settings()
    # 只收 cal_ 前缀配色键；模式偏好 calendar_color_mode 是行为设置，不属于配色方案
    colors = {k: v for k, v in settings.items() if k.startswith('cal_')}
    presets = _load_palette_presets(settings)
    pid = 'palette_%d' % int(time.time() * 1000)
    presets.append({'id': pid, 'name': name, 'colors': colors})
    # #47：新存预设即当前配色，标记为使用中
    db.update_settings({
        'palette_presets': json.dumps(presets, ensure_ascii=False),
        'palette_active_id': pid,
    })
    return _palette_redirect(_cm)


@app.post('/settings/palette/apply')
def apply_palette_preset():
    """选用一套配色预设：整套覆盖写回当前 cal_* 值，立即生效。"""
    pid = request.form.get('palette_id') or ''
    settings = db.get_all_settings()
    for p in _load_palette_presets(settings):
        if p.get('id') == pid:
            updates = dict(p['colors'])
            updates['palette_active_id'] = pid  # #47：记录使用中预设
            db.update_settings(updates)
            break
    return _palette_redirect((request.form.get('cal_mode') or '').strip())


@app.post('/settings/palette/update')
def update_palette_preset():
    """#47：把当前已保存的 cal_* 配色覆盖写回指定预设（名称不变，原地更新）。"""
    pid = request.form.get('palette_id') or ''
    settings = db.get_all_settings()
    presets = _load_palette_presets(settings)
    colors = {k: v for k, v in settings.items() if k.startswith('cal_')}
    for p in presets:
        if p.get('id') == pid:
            p['colors'] = colors
            db.update_settings({
                'palette_presets': json.dumps(presets, ensure_ascii=False),
                'palette_active_id': pid,
            })
            break
    return _palette_redirect((request.form.get('cal_mode') or '').strip())


@app.post('/settings/palette/delete')
def delete_palette_preset():
    """删除一套配色预设（不影响当前生效颜色）。"""
    pid = request.form.get('palette_id') or ''
    settings = db.get_all_settings()
    presets = [p for p in _load_palette_presets(settings) if p.get('id') != pid]
    updates = {'palette_presets': json.dumps(presets, ensure_ascii=False)}
    if settings.get('palette_active_id') == pid:
        updates['palette_active_id'] = ''  # #47：删除使用中预设时清除标记
    db.update_settings(updates)
    return _palette_redirect((request.form.get('cal_mode') or '').strip())


# ═══════════════════════════════════════════════════════════
# 订单导出（Markdown → 本地文件）
# ═══════════════════════════════════════════════════════════

@app.get('/export/orders/md/modal')
def export_orders_md_modal():
    """Spec 68 卡 294：Markdown 导出范围选择弹窗（与 CSV/XLSX 共用范围片段）。"""
    return render_template('partials/_export_md_modal.html')


@app.post('/export/orders')
def export_orders_md():
    """导出订单为 Markdown 文件（Spec 68 卡 294：跟随筛选 + 时间戳文件名，不覆盖）。

    范围语义与 CSV/XLSX 一致（G5 每次弹窗）：filtered（当前筛选）/ all（含归档）/
    custom（筛选基础上叠加日期区间）；复用 `resolve_export_filters`。
    文件名 `订单导出_<时间戳>.md`，不再覆盖旧文件。
    """
    filters = _order_filters_from_args()
    filters.pop('page', None)
    filters.pop('per_page', None)
    try:
        scope_filters = resolve_export_filters(request.args.to_dict())
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    if request.args.get('scope', 'filtered') == 'all':
        filters = scope_filters
    else:
        filters.update(scope_filters)
    filters['per_page'] = -1
    orders = db.list_orders(filters)

    # 卡 169 D-2：导出模板按 code 比来源（此前传中文标签集，o.source 是 code → 永不命中）
    platform_codes = db.get_platform_source_codes()
    active = sum(1 for o in orders if not o['is_archived'])
    archived = len(orders) - active
    md = render_template('export/orders.md',
                         orders=orders,
                         platform_codes=platform_codes,
                         exported_at=datetime.now().strftime('%Y-%m-%d %H:%M'),
                         active_count=active,
                         archived_count=archived)
    os.makedirs(EXPORT_DIR, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    fname = f'订单导出_{ts}.md'
    path = os.path.join(EXPORT_DIR, fname)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(md)
    return jsonify({'success': True, 'count': len(orders),
                    'active': active, 'archived': archived,
                    'path': path, 'filename': fname})


# ── Spec 53（卡 240）：CSV 导出 ────────────────────────────────────────────
# 列集固定（导出是**数据交换视图**，不受 detail_hidden_fields 显隐定制影响）。
# 枚举列必须经翻译层输出中文 label（R16 禁裸 code）；金额列输出裸数值以便 Excel 直接计算。
_CSV_EXPORT_COLUMNS = (
    ('订单号', lambda o: o.get('id')),
    ('项目名', lambda o: o.get('project_name')),
    ('客户', lambda o: o.get('customer_name')),
    ('来源', lambda o: source_label(o.get('source'))),
    ('类别', lambda o: commission_label(o.get('commission_type'))),
    ('用途', lambda o: ('商用' if o.get('is_commercial') else '自用') if o.get('is_commercial') is not None else None),
    ('阶段', lambda o: stage_label(o.get('current_stage'))),
    ('收款状态', lambda o: payment_label(o.get('payment_status'))),
    ('定金', lambda o: o.get('deposit')),
    ('尾款', lambda o: o.get('balance')),
    ('平台收入', lambda o: o.get('income')),
    ('手续费', lambda o: o.get('platform_fee')),
    ('应收净额', lambda o: o.get('actual_received')),
    ('折扣率', lambda o: o.get('discount_pct')),
    ('排单开始', lambda o: o.get('scheduled_start')),
    ('排单截止', lambda o: o.get('scheduled_end')),
    ('页面截稿', lambda o: o.get('page_deadline')),
    ('完成时间', lambda o: o.get('completed_at')),
    ('工时', lambda o: o.get('work_hours')),
    ('备注', lambda o: o.get('notes')),
    ('创建时间', lambda o: o.get('created_at')),
)
# Spec 68 卡 295（D9）：普通导出新增的可选列（默认不勾选，勾选才导出）。
# 默认列集不变，保证现有导出文件与回导行为零变化。三列均已登记回导入字段定义表
# （IMPORT_FIELDS），保证勾选导出后仍可回导。
_PAYMENT_MODE_LABEL = {'simple': '整单', 'installment': '分期'}
_OPTIONAL_EXPORT_COLUMNS = (
    ('手续费率', lambda o: o.get('platform_fee_pct')),
    ('收款方式', lambda o: _PAYMENT_MODE_LABEL.get(o.get('payment_mode'), o.get('payment_mode'))),
    ('预估工时', lambda o: o.get('estimated_hours')),
)


def _resolve_export_columns(args: dict) -> tuple:
    """Spec 68 卡 295：按请求参数拼出最终导出列（默认列 + 可选列）。

    `extra=1` 时附加三列可选列；缺省仅默认 21 列（行为与现状一致）。
    """
    cols = _CSV_EXPORT_COLUMNS
    if args.get('extra') == '1':
        cols = cols + _OPTIONAL_EXPORT_COLUMNS
    return cols


# 「自定义区间」可作用的日期字段（与 services/query.py 既有四组日期维度对齐）。
# value = 查询对象键前缀：created → created_from/to、completed → completed_from/to、
# scheduled_end → end_from/to（排单截止在统一对象中的键名是 end_*，非 scheduled_end_*）
_CSV_DATE_FIELDS = {'created': 'created', 'completed': 'completed', 'scheduled_end': 'end'}


def resolve_export_filters(args: dict) -> dict:
    """Spec 68（卡 289）：把导出范围参数解析为 `db.list_orders` filters（单一真源）。

    纯函数：只吃传入的查询参数字典（`request.args` 的 dict 形态），不触碰 `db`、
    不触碰 `request` 全局，便于单测。行为与抽取前 CSV/XLSX 两路由内联段逐位一致。

    范围语义（G5 每次弹窗选择）：
    - `filtered`（默认）：沿用列表页当前筛选，所见即所得
    - `all`：忽略筛选维度，含已归档
    - `custom`：在当前筛选基础上叠加所选日期字段区间

    非法参数抛 ValueError（中文原因，原样透传为 400 文案）。
    """
    scope = args.get('scope', 'filtered')
    if scope == 'all':
        filters: dict = {'include_archived': True}
    elif scope == 'custom':
        field = args.get('date_field', '')
        prefix = _CSV_DATE_FIELDS.get(field)
        if prefix is None:
            raise ValueError(f'日期字段非法：{field!r}')
        _from = _safe_date(args.get('date_from'))
        _to = _safe_date(args.get('date_to'))
        if not _from and not _to:
            raise ValueError('自定义区间须至少填一个起止日期')
        filters = {}
        if _from:
            filters[f'{prefix}_from'] = _from
        if _to:
            filters[f'{prefix}_to'] = _to
    elif scope == 'filtered':
        filters = {}
    else:
        raise ValueError(f'导出范围非法：{scope!r}')
    # Spec 58 阶段 3（口径 4）：「包含回收站订单」勾选（默认不含）。
    # scope='all' 会重置 filters，须在 scope 处理**之后**应用。
    if args.get('include_deleted') == '1':
        filters['include_deleted'] = True
    return filters


def _csv_safe(value):
    """CSV 注入防护：以 = + - @ 开头的值会被 Excel 当公式执行，前置单引号中和。

    仅作用于**文本**单元格——金额等数值列若被加引号会退化成文本，Excel 无法求和。
    """
    if value is None:
        return ''
    if isinstance(value, bool):
        return '是' if value else '否'
    if isinstance(value, (int, float)):
        return value
    s = str(value)
    if s[:1] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + s
    return s


@app.get('/export/orders/csv/modal')
def export_orders_csv_modal():
    """Spec 53（卡 240）：CSV 导出范围选择弹窗（G5：每次点击都弹，不做「上次选择」记忆）。

    由 `openCenterModal()` 经 htmx 注入 `#center-modal-body`；直接访问也返回同一局部
    （无布局的裸表单，仅作兜底，正常入口只有弹窗）。
    """
    return render_template('partials/_export_csv_modal.html')


@app.get('/export/orders/csv')
def export_orders_csv():
    """Spec 53（卡 240）：导出订单为 CSV（UTF-8 BOM，Excel/WPS 双击直接打开且中文不乱码）。

    范围（G5 用户裁决 **每次弹窗选择、不做记忆**）：
    - `filtered`（默认）：沿用列表页当前筛选（含活跃/归档视图），**所见即所得**
    - `all`：忽略筛选维度，**含已归档**
    - `custom`：在当前筛选基础上叠加所选日期字段的区间

    响应形态：文件先落 `exports/`（与既有 Markdown 导出同目录，便于「导出文件夹」找回），
    再以附件原样返回——浏览器 `window.location` 导航即触发原生下载（无需 blob/AJAX）。
    只读操作：绝不写订单表。
    """
    filters = _order_filters_from_args()
    filters.pop('page', None)
    filters.pop('per_page', None)
    try:
        scope_filters = resolve_export_filters(request.args.to_dict())
    except ValueError as e:
        return str(e), 400
    if request.args.get('scope', 'filtered') == 'all':
        # 含已归档：清空全部筛选维度，只保留「不加 is_archived 条件」语义
        filters = scope_filters
    else:
        filters.update(scope_filters)

    filters['per_page'] = -1  # 全量，不分页（P19-F11 约定：per_page<=0 = 无限制）
    orders = db.list_orders(filters)

    cols = _resolve_export_columns(request.args.to_dict())
    os.makedirs(EXPORT_DIR, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    fname = f'订单导出_{ts}.csv'
    path = os.path.join(EXPORT_DIR, fname)
    # utf-8-sig：写 BOM，中文 Excel 无 BOM 会按本地编码解码导致乱码
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f, lineterminator='\r\n')  # CRLF：Excel 兼容
        writer.writerow([name for name, _ in cols])
        for o in orders:
            writer.writerow([_csv_safe(fn(o)) for _, fn in cols])
    return send_file(path, mimetype='text/csv', as_attachment=True, download_name=fname)


# Spec 53 阶段 2（卡 246）：收款流水列（XLSX 第二张工作表）。
# 与「订单」表以订单号关联；无流水记录的订单不出现在本表（不填占位空行）。
_XLSX_PAYMENT_COLUMNS = (
    ('订单号', lambda o, p: o.get('id')),
    ('项目名', lambda o, p: o.get('project_name')),
    ('到账日', lambda o, p: p.get('paid_at')),
    ('金额', lambda o, p: p.get('amount')),
    ('备注', lambda o, p: p.get('note')),
)


@app.get('/export/orders/xlsx/modal')
def export_orders_xlsx_modal():
    """Spec 53 阶段 2（卡 246）：XLSX 导出范围弹窗（与 CSV 同构，G5 每次弹窗选）。"""
    return render_template('partials/_export_xlsx_modal.html')


@app.get('/export/orders/xlsx')
def export_orders_xlsx():
    """Spec 53 阶段 2（卡 246）：导出为 .xlsx（多工作表：订单 / 收款流水）。

    与 `/export/orders/csv` **共用**筛选解析（`_order_filters_from_args`）与列定义
    （`_CSV_EXPORT_COLUMNS`），差别仅在落盘格式与多一张收款流水表——范围语义
    （G5 三选一）与只读保证完全一致：绝不写订单表。
    """
    # 延迟导入：openpyxl 为 D27 批准的新依赖，缺失时不应阻断既有 CSV 通路
    from openpyxl import Workbook

    filters = _order_filters_from_args()
    filters.pop('page', None)
    filters.pop('per_page', None)
    try:
        scope_filters = resolve_export_filters(request.args.to_dict())
    except ValueError as e:
        return str(e), 400
    if request.args.get('scope', 'filtered') == 'all':
        # 含已归档：清空全部筛选维度，只保留「不加 is_archived 条件」语义
        filters = scope_filters
    else:
        filters.update(scope_filters)

    filters['per_page'] = -1  # 全量，不分页（P19-F11 约定：per_page<=0 = 无限制）
    orders = db.list_orders(filters)

    cols = _resolve_export_columns(request.args.to_dict())
    wb = Workbook()
    ws_orders = wb.active
    ws_orders.title = '订单'
    ws_orders.append([name for name, _ in cols])
    for o in orders:
        # `_csv_safe` 兼作 Excel 公式注入防护：以 = + - @ 开头的值会被当公式执行
        ws_orders.append([_csv_safe(fn(o)) for _, fn in cols])

    ws_pay = wb.create_sheet('收款流水')
    ws_pay.append([name for name, _ in _XLSX_PAYMENT_COLUMNS])
    for o in orders:
        for p in db.list_payments(o['id']):
            ws_pay.append([_csv_safe(fn(o, p)) for _, fn in _XLSX_PAYMENT_COLUMNS])

    os.makedirs(EXPORT_DIR, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    fname = f'订单导出_{ts}.xlsx'
    path = os.path.join(EXPORT_DIR, fname)
    wb.save(path)
    return send_file(
        path, as_attachment=True, download_name=fname,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/export/open-folder')
def open_export_folder():
    """在文件管理器中打开导出文件夹（便于本地查看导出的 .md）。"""
    os.makedirs(EXPORT_DIR, exist_ok=True)
    try:
        if os.name == 'nt':
            os.startfile(EXPORT_DIR)  # Windows
        elif sys.platform == 'darwin':
            import subprocess
            subprocess.Popen(['open', EXPORT_DIR])  # macOS
        else:
            import subprocess
            subprocess.Popen(['xdg-open', EXPORT_DIR])  # Linux
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ═══════════════════════════════════════════════════════════
# Spec 53（卡 241）：CSV 规则型导入（R01-B 三段式）
#   上传解析 → 预览（逐行校验 + 重复检测，**零写库**）→ 确认导入（单事务写入）
# ═══════════════════════════════════════════════════════════

_IMPORT_PREVIEW_PREFIX = '.import_preview_'  # exports/ 下点前缀隐藏
_IMPORT_TOKEN_RE = re.compile(r'^[0-9a-f]{32}$')


def _import_preview_path(token: str) -> str:
    """预览令牌 → 临时文件路径。令牌仅接受 32 位 hex（防路径穿越）。"""
    if not _IMPORT_TOKEN_RE.match(token or ''):
        raise ValueError('预览令牌格式非法')
    return os.path.join(EXPORT_DIR, f'{_IMPORT_PREVIEW_PREFIX}{token}.json')


def _purge_stale_import_previews(max_age_hours: int = 24) -> None:
    """清理超龄的导入预览临时文件（parse 时调用；点前缀文件不出现在导出列表）。"""
    import time as _time
    cutoff = _time.time() - max_age_hours * 3600
    try:
        names = os.listdir(EXPORT_DIR)
    except OSError:
        return
    for name in names:
        if not (name.startswith(_IMPORT_PREVIEW_PREFIX) and name.endswith('.json')):
            continue
        p = os.path.join(EXPORT_DIR, name)
        try:
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            pass


@contextmanager
def _readonly_choice_registration():
    """预览期把 `db.ensure_choice_code` 临时替换为**只读变体**（认得返 code、
    认不出原样返回），杜绝 `OrderCreate` 校验链顺带登记新枚举行——预览零写库的
    运行时保障（与静态断言 `test_import_preview_no_write_calls` 双保险）。

    写入期（commit → `create_order` → `_normalize_order_enum_fields` →
    `_ensure_choice_code_conn`）不受影响：那条路径本就用 conn 变体在事务内登记。
    """
    orig = db.ensure_choice_code

    def _readonly(kind, token):
        code = db.enum_code(kind, token)
        if code is None:
            code = db.resolve_choice_code(kind, token)
        return code if code is not None else token

    db.ensure_choice_code = _readonly
    try:
        yield
    finally:
        db.ensure_choice_code = orig


def _import_error(message: str, status: int = 400):
    """HTMX 请求 → 纯文本（整块替换进面板）；否则 JSON（测试/API 约定）。"""
    if request.headers.get('HX-Request'):
        return message, status
    return jsonify({'success': False, 'error': message}), status


def _import_respond(payload: dict, template: str, **tpl_kwargs):
    """HTMX 请求 → 渲染下一幕局部；否则返回同一 payload 的 JSON。"""
    if request.headers.get('HX-Request'):
        return render_template(template, **tpl_kwargs)
    return jsonify(payload)


def _import_validation_errors(exc: ValidationError) -> list[str]:
    """Pydantic errors() → 中文原因列表（复用 _FIELD_LABELS_ZH / _ERROR_TYPE_ZH）。"""
    parts: list[str] = []
    for err in exc.errors():
        loc = err.get('loc') or ()
        field = next((str(x) for x in reversed(loc) if x != '__root__'), '')
        label = _import_csv.FIELD_LABELS.get(field) or _FIELD_LABELS_ZH.get(field, '')
        etype = err.get('type', '')
        msg = str(err.get('msg', ''))
        if etype == 'value_error':
            reason = msg[len('Value error, '):] if msg.startswith('Value error, ') else msg
            if _has_cjk(reason):
                parts.append(reason)
                continue
        zh = _ERROR_TYPE_ZH.get(etype)
        if zh:
            parts.append(f'{label}{zh}' if label else zh)
        elif label:
            parts.append(f'{label}填写有误')
    return list(dict.fromkeys(parts)) or ['数据校验失败']


def _will_auto_archive(data: dict) -> bool:
    """Spec 68 卡 293：判断一笔（已归一为 code 的）订单数据在 create_order 时
    是否会被 `_auto_calc_ddl_status` 自动归档。

    归档条件与 db._auto_calc_ddl_status 一致：阶段∈{完成, 退单} 且
    收款状态∈归档判定集合（含免收）。
    """
    stage = data.get('current_stage')
    payment = data.get('payment_status')
    if stage not in (db.get_done_stage(), db.get_refund_stage()):
        return False
    return payment in db.get_archive_paid_statuses()


def _import_validate_rows(rows: list[list[str]], mapping: dict) -> list[dict]:
    """逐行：强转 → `OrderCreate` 校验（只读枚举行）。返回每行
    {n, data, errors}（data 仅无错误行有值，供 commit 直接喂 create_order）。

    `customer_name` / `created_at` / `completed_at` 不是 `OrderCreate` 字段
    （extra 默认忽略，model_dump 会剥离），但客户解析 / 重复检测 / 时间保留要用——
    校验通过后**回挂**到 dict；`create_order` 按列名取键，多出的键无害。

    Spec 68 卡 293：
    - `created_at`：晚于当前时间 → 该行报错不导入；否则保留。
    - `completed_at`：仅当该行会被自动归档时保留；否则丢弃并标注 `completed_at_ignored`。
    """
    results = []
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with _readonly_choice_registration():
        for n, row in enumerate(rows, 1):
            data, errors = _import_csv.coerce_row(row, mapping)
            completed_ignored = False
            if not errors:
                keep = {'customer_name': data.get('customer_name'),
                        'created_at': data.get('created_at')}
                keep_completed = data.get('completed_at')
                # 创建时间晚于当前时间 → 报错（不入库）
                if keep['created_at'] and keep['created_at'] > now:
                    errors.append('创建时间晚于当前时间，请检查文件')
                    data = {}
                else:
                    try:
                        data = OrderCreate(**data).model_dump()
                    except ValidationError as e:
                        errors = _import_validation_errors(e)
                        data = {}
                    else:
                        data.update(keep)
                        # 完成时间：仅归档行保留；未归档行丢弃并标注
                        if keep_completed:
                            if _will_auto_archive(data):
                                data['completed_at'] = keep_completed
                            else:
                                completed_ignored = True
            results.append({'n': n, 'row': row, 'data': data, 'errors': errors,
                            'completed_at_ignored': completed_ignored})
    return results


def _detect_import_duplicates(validated: list[dict]) -> list[dict]:
    """重复检测（spec §2.4 三判据）。validated: `_import_validate_rows` 输出
    （只取无错误行）。existing 取**全量订单（含归档）**——归档单同样占用
    「客户+项目+创建日」身份，re-import 自己导出的文件必须能认出来。

    判据：① platform_url 全同 ② 客户名+项目名+创建日期 全同 ③ 文件内前行重复（同②）。
    命中 → {is_dup: True, criterion, matched_id, reason}；reason 为中文人话。

    Spec 68 卡 289：判据逻辑已抽至 `services/duplicates.judge_duplicate`（纯模块），
    本函数仅构造既有索引后转调，行为逐位不变。
    """
    existing = db.list_orders({'per_page': -1, 'include_archived': True})
    return _duplicates.judge_duplicate(validated, existing)


def _import_load_state(token: str) -> dict:
    path = _import_preview_path(token)
    if not os.path.isfile(path):
        raise ValueError('预览会话不存在或已过期，请重新上传文件')
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def _import_save_state(state: dict) -> None:
    path = _import_preview_path(state['token'])
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, path)


@app.get('/import/orders')
def import_orders_page():
    """CSV 导入向导页（四步：选择文件 → 字段映射 → 预览确认 → 完成）。"""
    return render_template('orders/import.html',
                           fields=_import_csv.IMPORT_FIELDS,
                           ignored=_import_csv.IGNORED_EXPORT_COLUMNS,
                           max_rows=_import_csv.MAX_IMPORT_ROWS)


@app.post('/import/orders/parse')
def import_orders_parse():
    """第一段：上传解析。multipart 文件 → 编码探测 + CSV 解析 → 表头 / 首 5 行
    样例 / 建议映射；预览态（原始行）落服务端临时文件，**不写任何业务表**。"""
    f = request.files.get('file')
    if not f or not f.filename:
        return _import_error('请选择要导入的 CSV 或 Excel（.xlsx）文件')
    raw = f.read()
    if len(raw) > 20 * 1024 * 1024:
        return _import_error('文件超过 20MB，请缩减后导入')
    # Spec 53 阶段 2（卡 246）：按扩展名分派解析。两条通路产出**同构**结果
    # （{headers, rows, row_count}），后续映射 / 校验 / 重复检测 / 写库完全复用。
    fname = (f.filename or '').lower()
    # Spec 68 卡 291（D10）：旧版 .xls 会被当 CSV 解析报乱码，明确拒绝并提示另存为 .xlsx
    if fname.endswith('.xls') and not fname.endswith('.xlsx'):
        return _import_error('不支持旧版 .xls 格式：请在 Excel 中另存为 .xlsx 后重新导入')
    if fname.endswith('.xlsx'):
        try:
            parsed = _import_csv.parse_xlsx_bytes(raw)
        except ValueError as e:
            return _import_error(str(e))
        encoding = 'xlsx（二进制格式，无文本编码概念）'
    else:
        try:
            text, encoding = _import_csv.detect_and_decode(raw)
            parsed = _import_csv.parse_csv_text(text)
        except ValueError as e:
            return _import_error(str(e))

    token = uuid.uuid4().hex
    os.makedirs(EXPORT_DIR, exist_ok=True)
    _purge_stale_import_previews()
    state = {
        'token': token, 'filename': f.filename, 'encoding': encoding,
        'headers': parsed['headers'], 'rows': parsed['rows'],
        'row_count': parsed['row_count'],
        'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }
    with open(_import_preview_path(token), 'w', encoding='utf-8') as fh:
        json.dump(state, fh, ensure_ascii=False)

    suggested = _import_csv.suggest_mapping(parsed['headers'])
    payload = {
        'success': True, 'token': token, 'encoding': encoding,
        'headers': parsed['headers'], 'row_count': parsed['row_count'],
        'sample': parsed['rows'][:5], 'suggested': suggested,
    }
    return _import_respond(payload, 'partials/_import_mapping.html',
                           token=token, headers=parsed['headers'],
                           suggested=suggested, row_count=parsed['row_count'],
                           sample=parsed['rows'][:5], encoding=encoding,
                           fields=_import_csv.IMPORT_FIELDS,
                           ignored=_import_csv.IGNORED_EXPORT_COLUMNS,
                           ambiguous=_import_csv.AMBIGUOUS_HEADERS)


@app.post('/import/orders/preview')
def import_orders_preview():
    """第二段：映射与预览。收「列→字段」映射 → 逐行校验 + 重复检测 →
    预览结果（**零写库**：枚举行只读化 + 用例双重断言）。"""
    token = (request.form.get('token') or '').strip()
    mapping = {}
    for k, v in request.form.items():
        if k.startswith('map_'):
            try:
                mapping[int(k[4:])] = v
            except ValueError:
                return _import_error('映射参数格式非法')
    try:
        state = _import_load_state(token)
    except ValueError as e:
        return _import_error(str(e), 404)

    # Spec 68 卡 291：一字段映射到多列 → 预览阶段报错（不再静默取后者）
    conflicts = _import_csv.detect_multi_column_conflicts(mapping)
    if conflicts:
        return _import_error('；'.join(conflicts))

    validated = _import_validate_rows(state['rows'], mapping)
    dups = _detect_import_duplicates(validated)
    for item, dup in zip(validated, dups):
        item['dup'] = dup

    state['mapping'] = {str(k): v for k, v in mapping.items()}
    state['results'] = validated
    _import_save_state(state)

    ok = [i for i in validated if not i['errors'] and not i['dup']['is_dup']]
    dup_rows = [i for i in validated if not i['errors'] and i['dup']['is_dup']]
    err_rows = [i for i in validated if i['errors']]
    payload = {
        'success': True, 'token': token,
        'summary': {'total': len(validated), 'ok': len(ok),
                    'dup': len(dup_rows), 'error': len(err_rows)},
        'rows': validated,
    }
    return _import_respond(payload, 'partials/_import_preview.html',
                           token=token, rows=validated,
                           summary=payload['summary'],
                           labels=_import_csv.FIELD_LABELS)


@app.post('/import/orders/remap')
def import_orders_remap():
    """Spec 68 卡 290：第 3 步「上一步」真实返回第 2 步（不走浏览器后退）。

    凭预览令牌取回已保存的映射与表头，重渲染字段映射局部（保留上一次的选择）。
    预览会话过期时 `_import_load_state` 抛 ValueError → `_import_error` 回到第 1 步提示。
    """
    token = (request.form.get('token') or '').strip()
    try:
        state = _import_load_state(token)
    except ValueError as e:
        return _import_error(str(e), 404)
    headers = state.get('headers') or []
    # 保留上次映射（若已保存）；否则退回 parse 阶段的建议映射
    saved_mapping = state.get('mapping')
    if saved_mapping:
        suggested = {int(k): v for k, v in saved_mapping.items()}
    else:
        suggested = _import_csv.suggest_mapping(headers)
    return _import_respond(
        {'success': True, 'token': token, 'headers': headers,
         'suggested': {str(k): v for k, v in suggested.items()}},
        'partials/_import_mapping.html',
        token=token, headers=headers, suggested=suggested,
        row_count=state.get('row_count', 0),
        sample=state.get('rows', [])[:5],
        encoding=state.get('encoding', ''),
        fields=_import_csv.IMPORT_FIELDS,
        ignored=_import_csv.IGNORED_EXPORT_COLUMNS,
        ambiguous=_import_csv.AMBIGUOUS_HEADERS)


@app.post('/import/orders/commit')
def import_orders_commit():
    """第三段：确认导入。收预览令牌 + 逐行改判 → **单事务**写入（任一行异常
    整体回滚）→ 导入报告 {成功, 跳过, 失败及原因}。

    行判定：无错误 且（无重复 或 用户勾选「仍然导入」）。
    数据用预览阶段已校验的 dict（原始行+映射不变 ⇒ 结果确定），不在事务内重跑
    `OrderCreate`——其枚举行登记走**自开事务**，嵌套进批处理事务会因 SQLite
    跨连接写锁冲突而失败；登记改由 `create_order` 的 conn 变体在事务内完成。
    """
    token = (request.form.get('token') or '').strip()
    decisions = {}
    for k, v in request.form.items():
        if k.startswith('decision_'):
            try:
                decisions[int(k[9:])] = v
            except ValueError:
                return _import_error('判定参数格式非法')
    try:
        state = _import_load_state(token)
    except ValueError as e:
        return _import_error(str(e), 404)
    results = state.get('results') or []
    if not results:
        return _import_error('预览结果为空，请返回上一步重新预览')

    to_import, skipped, failed = [], [], []
    for item in results:
        n, errors, dup = item['n'], item['errors'], item.get('dup') or {}
        if errors:
            skipped.append({'n': n, 'reason': '校验错误：' + '；'.join(errors)})
        elif dup.get('is_dup') and decisions.get(n) != 'import':
            skipped.append({'n': n, 'reason': '重复：' + dup.get('reason', '')})
        else:
            to_import.append(item)

    imported = []
    with db.transaction() as conn:
        for item in to_import:
            data = dict(item.get('data') or {})
            try:
                cname = (data.get('customer_name') or '').strip()
                if cname:
                    data['customer_id'] = db.get_or_create_customer_by_name(cname, conn=conn)
                else:
                    data['customer_id'] = None
                data.pop('customer_name', None)
                # Spec 68 卡 293：created_at 从预览态提取（经关键字参数，避免撞 DB DEFAULT）
                created_at = data.pop('created_at', None) or None
                # completed_at 已在预览阶段按归档条件决定保留与否（留在 data 中）
                oid = db.create_order(data, conn=conn, created_at=created_at)
                imported.append({'n': item['n'], 'id': oid,
                                 'name': data.get('project_name', '')})
            except ValueError as e:
                failed.append({'n': item['n'], 'reason': str(e)})
    db._invalidate_choices_cache()

    try:
        os.remove(_import_preview_path(token))
    except OSError:
        pass

    payload = {
        'success': True,
        'summary': {'imported': len(imported), 'skipped': len(skipped),
                    'failed': len(failed)},
        'imported': imported, 'skipped': skipped, 'failed': failed,
    }
    return _import_respond(payload, 'partials/_import_report.html', **payload)


# ═══════════════════════════════════════════════════════════
# 浏览器插件 API
# ═══════════════════════════════════════════════════════════

def _mihuashi_find_duplicate(project_name: str, platform_url: str,
                             customer_name: str) -> dict | None:
    """Spec 68 卡 296：米画师导入判重（只读，不写库）。

    判据（与 CSV 导入判据②同源，另加「未结束」限定）：
    - 平台链接与既有订单全同 → 重复
    - 客户名 + 项目名都相同且既有订单未结束（is_archived=0）→ 重复

    返回 None（无重复）或 {'reason': str, 'matched_id': int}。
    """
    orders = db.list_orders({'per_page': -1, 'include_archived': True})
    url = (platform_url or '').strip()
    if url:
        for o in orders:
            if (o.get('platform_url') or '').strip() == url:
                return {'reason': f'平台链接与订单 #{o.get("id")} 完全相同',
                        'matched_id': o.get('id')}
    cname = (customer_name or '').strip()
    pname = (project_name or '').strip()
    if cname and pname:
        for o in orders:
            if ((o.get('customer_name') or '').strip() == cname
                    and (o.get('project_name') or '').strip() == pname
                    and not o.get('is_archived')):
                return {'reason': f'客户+项目名与未结束订单 #{o.get("id")} 相同',
                        'matched_id': o.get('id')}
    return None


@app.post('/api/import/mihuashi')
def api_import_mihuashi():
    """接收浏览器插件抓取的米画师数据，创建订单（P19-F7：校验本机/插件来源）"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源被拒绝'}), 403
    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': '无数据'}), 400

    def _str(v):
        return str(v).strip() if v is not None else ''
    project_name = _str(data.get('projectName') or data.get('project_name') or '未命名')
    platform_url = _str(data.get('url') or '')
    customer_name = _str(data.get('customerName') or data.get('custName') or data.get('customer_name') or '')
    customer_mhs_id = _str(data.get('customerId') or data.get('custId') or data.get('customer_id') or '')
    price_str = _str(data.get('price') or '0')
    category = _str(data.get('category') or data.get('cat') or data.get('commission_type') or '')
    page_deadline = _str(data.get('deadline') or data.get('page_deadline') or '')
    start_date = _str(data.get('startDate') or data.get('scheduled_start') or '')
    end_date = _str(data.get('endDate') or data.get('scheduled_end') or '')
    fee_pct = _str(data.get('fee') or data.get('platform_fee_pct') or '')
    description = _str(data.get('description') or data.get('desc') or data.get('notes') or '')

    # 解析价格
    try:
        price = float(price_str.replace(',', '').replace('¥', '').replace(' ', ''))
    except (ValueError, TypeError):
        price = 0.0

    # 解析手续费百分比
    try:
        fee_val = float(fee_pct) if fee_pct else None
    except (ValueError, TypeError):
        fee_val = None

    # 解析日期
    import re as _re2
    def _parse_d(s):
        if not s: return None
        s = s.strip()
        m = _re2.match(r'(\d{4})[年\-/](\d{1,2})[月\-/](\d{1,2})', s)
        if m: return f"{int(m.group(1))}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        if _re2.match(r'\d{4}-\d{2}-\d{2}', s): return s
        return None
    scheduled_start = _parse_d(start_date) if start_date else None
    scheduled_end = _parse_d(end_date) if end_date else None

    # Spec 68 卡 296：判重先行——命中重复且未带 force=1 时返回 409，判重前不写任何数据。
    force = _str(data.get('force')) == '1'
    if not force:
        dup = _mihuashi_find_duplicate(project_name, platform_url, customer_name)
        if dup:
            return jsonify({'success': False, 'duplicate': True,
                            'reason': dup['reason'],
                            'matched_id': dup['matched_id']}), 409

    # 尝试匹配已有客户：①平台 ID（稳定标识，客户改名不会误建重复客户）
    #                 ②名字精确匹配（无平台 ID 时兜底） ③未命中 → 新建
    customer_id = None
    matched_by = None          # 'platform_id' | 'name' | 'new'（随响应返回，插件端展示）
    renamed_from = None        # 检测到改名时记录旧名
    mhs_profile_url = f'https://www.mihuashi.com/profiles/{customer_mhs_id}' if customer_mhs_id else ''
    if mhs_profile_url:
        cust = db.get_customer_by_platform_url(mhs_profile_url)
        if cust:
            customer_id = cust['id']
            matched_by = 'platform_id'
            # 改名处理：抓取名字与库中不同 → 更新主名字，旧名字归档到 former_names
            if customer_name and customer_name != cust['name']:
                old_name = cust['name']
                names = [n.strip() for n in (cust.get('former_names') or '').split(',') if n.strip()]
                if old_name not in names:
                    names.insert(0, old_name)
                try:
                    db.update_customer(customer_id, {
                        'name': customer_name,
                        'former_names': ', '.join(names[:10]),  # 最多保留最近 10 个曾用名
                    })
                    renamed_from = old_name
                except Exception as e:
                    # 名字 UNIQUE 冲突等情况：保留原名，不阻塞订单导入
                    logging.warning("客户改名归档跳过：customer_id=%s old=%r new=%r err=%s",
                                    customer_id, old_name, customer_name, e)
    if not customer_id and customer_name:
        customers = db.list_customers(search=customer_name)
        for c in customers:
            if c['name'] == customer_name:
                customer_id = c['id']
                matched_by = 'name'
                break
        if not customer_id:
            try:
                cdata = {'name': customer_name}
                if mhs_profile_url:
                    cdata['platform_url'] = mhs_profile_url
                customer_id = db.create_customer(cdata)
                matched_by = 'new'
            except Exception as e:
                logging.warning("导入建客户失败：name=%r err=%s", customer_name, e)
    # 已有客户缺平台链接时补齐
    if customer_id and mhs_profile_url and matched_by != 'platform_id':
        try:
            cust = db.get_customer(customer_id)
            if cust and not cust.get('platform_url'):
                db.update_customer(customer_id, {'platform_url': mhs_profile_url})
        except Exception as e:
            logging.warning("老客户补平台链接失败：customer_id=%s err=%s", customer_id, e)

    # Spec19 §3.6：导入路径带出 VIP 客户折扣快照（订单级快照 D3，导入单无折扣输入框）
    import_discount = None
    if customer_id:
        try:
            if matched_by == 'platform_id' and cust:
                import_discount = cust.get('discount_pct')  # 平台 ID 匹配时 cust 已含全列
            else:
                _c = db.get_customer(customer_id)
                import_discount = _c.get('discount_pct') if _c else None
        except Exception as e:
            logging.warning("导入读取客户折扣失败：customer_id=%s err=%s", customer_id, e)

    order_data = {
        'project_name': project_name,
        'platform_url': platform_url,
        'source': 'mihuashi',
        'current_stage': 'pending',
        'deposit': price,
        'balance': 0,
        'commission_type': category if category else None,
        'customer_id': customer_id,
        'page_deadline': page_deadline if page_deadline else None,
        'scheduled_start': scheduled_start,
        'scheduled_end': scheduled_end,
        'notes': description if description else None,
    }
    if fee_val is not None:
        order_data['platform_fee_pct'] = fee_val
    if import_discount is not None:
        order_data['discount_pct'] = import_discount  # Spec19：非 NULL 才带出（NULL = 不打折，走默认路径）

    try:
        order_id = db.create_order(order_data)
        return jsonify({
            'success': True,
            'order_id': order_id,
            'project_name': project_name,
            'customer_matched_by': matched_by,
            'customer_renamed_from': renamed_from,
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ═══════════════════════════════════════════════════════════
# 智能填写（Spec 92）：解析约稿文字 → 订单字段候选
# ═══════════════════════════════════════════════════════════

_AI_FILL_MAX_CHARS = 4000  # 输入超长截断（前端 + 后端双保险）
_AI_FILL_TIMEOUT = 30      # 云端请求超时（秒）——思考型模型较慢，留足余量
_AI_FILL_MAX_TOKENS = 1024  # 解析请求最大输出 token——控制耗时，防止思考模式跑太久
# 默认接口地址 / 模型（DeepSeek 官方 OpenAI 兼容格式）——设置页留空时自动预填并可改
_AI_FILL_DEFAULT_API_URL = 'https://api.deepseek.com'
_AI_FILL_DEFAULT_MODEL = 'deepseek-v4-pro'


def _ai_fill_default_url() -> str:
    return _AI_FILL_DEFAULT_API_URL


def _ai_fill_default_model() -> str:
    return _AI_FILL_DEFAULT_MODEL


def _ai_fill_cloud(text: str) -> tuple[dict, str]:
    """云端解析：读 settings 凭据 → urllib POST OpenAI 兼容接口 → 规整。

    返回 (结果 dict, 错误信息)。错误信息非空表示失败。
    """
    s = db.get_all_settings()
    if s.get('ai_fill_enabled') != '1':
        return {}, '云端 AI 未启用'
    api_url = (s.get('ai_fill_api_url') or '').strip() or _AI_FILL_DEFAULT_API_URL
    api_key = (s.get('ai_fill_api_key') or '').strip()
    model = (s.get('ai_fill_model') or '').strip() or _AI_FILL_DEFAULT_MODEL
    if not api_key:
        return {}, '未配置密钥'

    endpoint = api_url.rstrip('/') + '/chat/completions'
    system_prompt = (
        '你是订单录入助手，从约稿文字里抽取字段。只输出 JSON，不要解释。'
        '结构：{"results":[{"field":"字段名","value":"值"},...]}。'
        '字段名只能取：customer, project_name, source, commission_type, is_commercial, '
        'deposit, balance, payment_mode, page_deadline, scheduled_start, scheduled_end, '
        'platform_fee_pct, notes。金额只填数字，日期填 YYYY-MM-DD，'
        '不确定的项不要输出。'
    )
    payload = {
        'model': model,
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': text},
        ],
        'temperature': 0,
        # DeepSeek 思考模式默认开启，生成 JSON 前的思考链会拖到 >15s 超时；
        # 抽取这类确定性任务显式关闭思考 + 限制输出长度，几秒内即可返回。
        'thinking': {'type': 'disabled'},
        'max_tokens': _AI_FILL_MAX_TOKENS,
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json',
                 'Authorization': 'Bearer ' + api_key},
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=_AI_FILL_TIMEOUT) as resp:
            body = resp.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return {}, f'接口返回错误（HTTP {e.code}）'
    except urllib.error.URLError as e:
        # 超时（socket.timeout / TimeoutError）也会被 URLError 包住或直接抛出
        if isinstance(getattr(e, 'reason', None), (TimeoutError, _socket.timeout)):
            return {}, '分析超时，请重试或改用本地规则'
        return {}, '连接失败：接口地址无响应'
    except (TimeoutError, _socket.timeout):
        return {}, '分析超时，请重试或改用本地规则'
    except Exception:
        return {}, '连接失败'
    try:
        data = json.loads(body)
        content = (data.get('choices') or [{}])[0].get('message', {}).get('content', '')
    except (ValueError, AttributeError, IndexError):
        return {}, '接口返回无法解析'
    # 规整（云端返回 JSON 可能是字符串包裹）
    parsed = content
    if isinstance(content, str):
        m = re.search(r'\{.*\}', content, re.S)
        if not m:
            return {}, '接口未返回有效 JSON'
        try:
            parsed = json.loads(m.group(0))
        except ValueError:
            return {}, '接口未返回有效 JSON'
    return _order_fill.normalize_cloud_result(parsed, text), ''


@app.post('/api/orders/ai-fill')
def api_order_ai_fill():
    """智能填写解析（D12：后端代理，密钥只在后端）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源被拒绝'}), 403
    data = request.get_json(silent=True) or {}
    mode = data.get('mode', 'local')
    text = str(data.get('text') or '').strip()
    if not text:
        return jsonify({'success': False, 'error': '先粘贴或输入订单内容'}), 400
    text = text[:_AI_FILL_MAX_CHARS]

    if mode == 'local':
        result = _order_fill.parse_local(text)
        return jsonify({'success': True, 'mode': 'local', **result})

    if mode == 'cloud':
        result, err = _ai_fill_cloud(text)
        if err:
            return jsonify({'success': False, 'error': err, 'retryable': True})
        return jsonify({'success': True, 'mode': 'cloud', **result})

    return jsonify({'success': False, 'error': '未知解析方式'}), 400


@app.post('/api/orders/ai-fill/test')
def api_order_ai_fill_test():
    """测试云端连接（极短请求）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源被拒绝'}), 403
    s = db.get_all_settings()
    if s.get('ai_fill_enabled') != '1':
        return jsonify({'success': False, 'error': '云端 AI 未启用'}), 400
    api_url = (s.get('ai_fill_api_url') or '').strip() or _AI_FILL_DEFAULT_API_URL
    api_key = (s.get('ai_fill_api_key') or '').strip()
    model = (s.get('ai_fill_model') or '').strip() or _AI_FILL_DEFAULT_MODEL
    if not api_key:
        return jsonify({'success': False, 'error': '请先填写密钥'}), 400

    endpoint = api_url.rstrip('/') + '/chat/completions'
    # 与真实解析同口径（关思考 + 限 token），避免「测试成功但分析超时」的假成功
    payload = {'model': model, 'messages': [
        {'role': 'user', 'content': 'ping'}],
        'thinking': {'type': 'disabled'}, 'max_tokens': 16}
    req = urllib.request.Request(
        endpoint, data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json',
                 'Authorization': 'Bearer ' + api_key}, method='POST')
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=_AI_FILL_TIMEOUT) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        return jsonify({'success': False, 'error': f'接口返回错误（HTTP {e.code}）'})
    except urllib.error.URLError as e:
        if isinstance(getattr(e, 'reason', None), (TimeoutError, _socket.timeout)):
            return jsonify({'success': False, 'error': '连接超时，请检查接口地址和网络'})
        return jsonify({'success': False, 'error': '连接失败：请检查接口地址和密钥'})
    except Exception:
        return jsonify({'success': False, 'error': '连接失败：请检查接口地址和密钥'})
    elapsed = round(time.time() - started, 1)
    return jsonify({'success': True,
                    'message': f'连接成功（模型 {model or "默认"}，耗时 {elapsed} 秒）'})




def _ics_escape(text: str) -> str:
    """RFC 5545 TEXT 转义（D1）：反斜杠先行，再 ; , 与换行。"""
    return (str(text or '')
            .replace('\\', '\\\\')
            .replace(';', '\\;')
            .replace(',', '\\,')
            .replace('\r\n', '\n').replace('\r', '\n')
            .replace('\n', '\\n'))


def _ics_dt(s, end_of_day=False):
    """排期日期时间 → ICS 本地浮动时间（D7：无 Z 无 TZID）。

    兼容 'YYYY-MM-DD' 与 'YYYY-MM-DDTHH:MM'（#40 P1 精确时间模式）；
    纯日期：起点默认 000000、终点默认 235959。解析失败返回 None。
    """
    if not s:
        return None
    m = re.match(r'(\d{4})-(\d{1,2})-(\d{1,2})(?:[T ](\d{1,2}):(\d{2}))?', str(s).strip())
    if not m:
        return None
    date_part = f"{m.group(1)}{int(m.group(2)):02d}{int(m.group(3)):02d}"
    if m.group(4) is not None:
        return f"{date_part}T{int(m.group(4)):02d}{m.group(5)}00"
    return f"{date_part}T235959" if end_of_day else f"{date_part}T000000"


def _build_ics(rows=None) -> str:
    """Spec20：生成未归档订单的 ICS 文本（rows 可复用外部已查结果，None 时自查）。

    D1 手写文本零依赖；D6 有排期→时间段事件 / 仅 page_deadline→VALUE=DATE 全日 / 都无→不输出；
    D8 UID = order-<id>@oimimo、SEQUENCE = updated_at 转 Unix 秒（失败降级 0）。
    Spec 28 Task 131：全日事件补 DTEND（RFC 5545 exclusive end = 次日）+ X-WR-CALNAME。
    Spec 29 Task 134（D3=PT15M）：头部补刷新建议双属性——REFRESH-INTERVAL（RFC 7986）
    + X-PUBLISHED-TTL（业界事实标准，Outlook 确定遵循）；Apple 对新订阅可能采纳、不追溯已订。
    行折行 75 字节暂不做（卡 86 T7 iOS 实测有问题再补）。
    """
    lines = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//oimimo scheduler//CN',
             'X-WR-CALNAME:oimimo 排单表',
             'REFRESH-INTERVAL;VALUE=DURATION:PT15M',
             'X-PUBLISHED-TTL:PT15M']
    dtstamp = datetime.now().strftime('%Y%m%dT%H%M%S')
    if rows is None:
        rows = db.list_feed_orders()
    for o in rows:
        start = _ics_dt(o.get('scheduled_start'))
        end = _ics_dt(o.get('scheduled_end'), end_of_day=True)
        allday = None
        if not start:
            # 无排期：仅截止日 → 全日事件；都无 → 不输出（D6）
            m = re.match(r'(\d{4})-(\d{1,2})-(\d{1,2})', str(o.get('page_deadline') or '').strip())
            if not m:
                continue
            allday = f"{m.group(1)}{int(m.group(2)):02d}{int(m.group(3)):02d}"
            # Task 131：全日事件 DTEND 为 exclusive end（DTSTART + 1 天）
            allday_end = (date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                          + timedelta(days=1)).strftime('%Y%m%d')
        seq = 0
        try:
            seq = int(datetime.strptime(str(o.get('updated_at') or ''), '%Y-%m-%d %H:%M:%S').timestamp())
        except (ValueError, TypeError):
            pass  # D8：解析失败降级 0，不阻塞 feed
        lines.append('BEGIN:VEVENT')
        lines.append(f"UID:order-{o['id']}@oimimo")
        lines.append(f"DTSTAMP:{dtstamp}")
        if start:
            lines.append(f"DTSTART:{start}")
            lines.append(f"DTEND:{end or start}")
        else:
            lines.append(f"DTSTART;VALUE=DATE:{allday}")
            lines.append(f"DTEND;VALUE=DATE:{allday_end}")
        summary = f"[{db.enum_label('stage', o.get('current_stage')) or '未定'}] {o.get('project_name') or '未命名'}"
        if o.get('customer_name'):
            summary += f" · {o['customer_name']}"
        lines.append(f"SUMMARY:{_ics_escape(summary)}")
        desc = f"来源 {db.choice_label('source', o.get('source')) or '-'} · 应收净额 {float(o.get('actual_received') or 0):.2f}"
        notes = str(o.get('notes') or '').strip()[:100]
        if notes:
            desc += f" · {notes}"
        lines.append(f"DESCRIPTION:{_ics_escape(desc)}")
        lines.append(f"SEQUENCE:{seq}")
        lines.append('END:VEVENT')
    lines.append('END:VCALENDAR')
    return '\r\n'.join(lines) + '\r\n'


@app.route('/api/feed/orders.ics')
def api_feed_orders_ics():
    """Spec20 日历订阅端点（D4）：feed_enabled=1 且 ?token= 匹配 feed_token → ICS；否则 403。

    不走 _is_local_origin()——日历 App 直连无 Origin，token 即鉴权（import 类来源校验不受影响）。
    主端口可直访（便于本机调试）；1097 第二监听与端口守卫属卡 85。
    Spec 29 Task 134（D4）：ETag/304 条件请求 + Cache-Control: no-cache（客户端每次
    校验新鲜度，变了才拉全文）+ 一行访问日志（观测客户端来没来拉）。403 分支不加
    缓存头不记日志（不泄露任何信息）。
    """
    settings = db.get_all_settings()
    token = (settings.get('feed_token') or '').strip()
    if settings.get('feed_enabled', '0') != '1' or not token \
            or request.args.get('token', '') != token:
        # spec §3 A.4：403 也记一行（区分「客户端没来拉」vs「token 失效拉失败」）；
        # 日志仅落本地，不加 ETag/Cache-Control 响应头（客户端侧零信息泄露）。
        logging.info('feed 403 token-arg=%s… ua=%s',
                     (request.args.get('token') or '')[:4],
                     (request.headers.get('User-Agent') or '')[:60])
        return jsonify({'success': False, 'error': '订阅未开启或 token 无效'}), 403
    # ETag 取订单数据指纹（id + updated_at）而非 ICS 全文本 md5：DTSTAMP 每次生成都变，
    # 全文本指纹会让 ETag 永不命中、304 形同虚设；数据指纹在订单未变时稳定（spec §3 骨架修正，§7 备案）。
    rows = db.list_feed_orders()
    payload = ';'.join(f"{r['id']}@{r.get('updated_at') or ''}" for r in rows)
    etag = 'W/"%s"' % hashlib.md5(payload.encode('utf-8')).hexdigest()
    ua = (request.headers.get('User-Agent') or '')[:60]
    if request.headers.get('If-None-Match') == etag:
        logging.info('feed 304 token=%s… ua=%s', token[:4], ua)
        resp = make_response('', 304)
    else:
        logging.info('feed 200 token=%s… ua=%s', token[:4], ua)
        resp = make_response(_build_ics(rows))
        resp.headers['Content-Type'] = 'text/calendar; charset=utf-8'
        resp.headers['Content-Disposition'] = 'inline; filename="oimimo.ics"'
    resp.headers['ETag'] = etag
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


# ── Spec20 卡 85：第二监听 0.0.0.0:1097（局域网订阅通道）+ 端口守卫 ──

FEED_PORT = 1097  # D2：第二监听端口（写死集中，便于后改）

_feed_proc = None
_feed_thread = None  # frozen 模式降级线程引用
_feed_server_lock = threading.Lock()


def _ensure_feed_firewall():
    """Windows 防火墙管理（仅 frozen exe 生效）。

    已有 allow 规则 → 静默放行（不再弹窗）。
    存在 deny 规则（用户曾取消/拒绝）→ 删除，让 Windows 下次监听时重新弹窗。
    无任何规则 → 不动作，Windows 首次监听自动弹窗。
    """
    if os.name != 'nt' or not getattr(sys, 'frozen', False):
        return
    exe = sys.executable
    try:
        out = subprocess.check_output(
            ['netsh', 'advfirewall', 'firewall', 'show', 'rule',
             f'name=all', 'dir=in', 'verbose=on'],
            text=True, timeout=10, stderr=subprocess.DEVNULL)
    except Exception:
        return

    has_allow = False
    deny_names = []
    cur_name = None
    cur_action = None
    cur_program = None
    for raw in out.splitlines():
        line = raw.strip()
        if line.startswith(('Rule Name:', '规则名称:')):
            # 处理上一条完整记录
            if cur_name and cur_program and exe.lower() in cur_program.lower():
                if cur_action and 'allow' in cur_action.lower():
                    has_allow = True
                elif cur_action and ('block' in cur_action.lower() or 'deny' in cur_action.lower()):
                    deny_names.append(cur_name)
            cur_name = line.split(':', 1)[1].strip()
            cur_action = None
            cur_program = None
        elif line.startswith(('Action:', '操作:')):
            cur_action = line.split(':', 1)[1].strip()
        elif line.startswith(('Program:', '程序:')):
            cur_program = line.split(':', 1)[1].strip()
    # 处理最后一条
    if cur_name and cur_program and exe.lower() in cur_program.lower():
        if cur_action and 'allow' in cur_action.lower():
            has_allow = True
        elif cur_action and ('block' in cur_action.lower() or 'deny' in cur_action.lower()):
            deny_names.append(cur_name)

    if has_allow:
        return  # 已放行，无需操作
    for name in deny_names:
        try:
            subprocess.run(
                ['netsh', 'advfirewall', 'firewall', 'delete', 'rule', f'name={name}'],
                capture_output=True, timeout=5)
            logging.info('feed firewall: 已删除拒绝规则 "%s"，Windows 将重新弹窗询问', name)
        except Exception as e:
            logging.error('feed firewall: 删除规则失败 %s', e)


# 子进程实际执行的代码：独立进程只服务 0.0.0.0:FEED_PORT。
# 端口被占（如 dev 热重载时旧 feed 进程尚未退出）→ 自重试接管。
_FEED_CHILD_CODE = f"""
import sys, time
sys.argv = ['feed']
import db as _db
_db.init_db()
import app as a
while True:
    try:
        a.app.run(host='0.0.0.0', port={FEED_PORT}, debug=False, use_reloader=False)
        break
    except OSError:
        time.sleep(2)
"""


def start_feed_server():
    """Spec20 D2/D5：feed_enabled=1 时启动第二监听（幂等）。

    - feed_enabled=0 → 完全不监听（最小暴露面），直接返回
    - 开发模式（源码）：独立子进程。线程与主服务共享 os.environ，清除
      WERKZEUG_* 会连带破坏主服务自身的 reloader 判定（误判非 reloader 上下文
      而二次嵌套启动）；子进程环境变量剔除 WERKZEUG_* 后也避免复用主服务监听 fd
    - 打包模式（frozen exe）：exe 无法执行 -c 代码，降级同进程守护线程
      （此时无 reloader、无 WERKZEUG_* 污染，线程方案安全）
    - 幂等：已有存活的 feed 进程/线程则不重复拉起
    - 关闭 feed 需重启进程（spec §6 热切换口径：开启即时生效，关闭不做热停）
    """
    global _feed_proc, _feed_thread
    with _feed_server_lock:
        if _feed_proc is not None and _feed_proc.poll() is None:
            return  # 已在运行（子进程模式）
        if _feed_thread is not None and _feed_thread.is_alive():
            return  # 已在运行（frozen 线程模式）
        try:
            if db.get_all_settings().get('feed_enabled', '0') != '1':
                return
        except Exception as e:
            logging.error("start_feed_server: 读取 feed_enabled 失败 %s", e)
            return
        if getattr(sys, 'frozen', False):
            _ensure_feed_firewall()  # 清理旧的 deny 规则，让 Windows 重新弹窗
            def _run():
                try:
                    app.run(host='0.0.0.0', port=FEED_PORT, debug=False, use_reloader=False)
                except Exception as e:
                    logging.error("feed 第二监听 :%s 启动失败（端口被占？）%s", FEED_PORT, e)
            _feed_thread = threading.Thread(target=_run, name='feed-server', daemon=True)
            _feed_thread.start()
        else:
            env = {k: v for k, v in os.environ.items()
                   if k not in ('WERKZEUG_RUN_MAIN', 'WERKZEUG_SERVER_FD')}
            try:
                _feed_proc = subprocess.Popen(
                    [sys.executable, '-c', _FEED_CHILD_CODE], env=env,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception as e:
                logging.error("feed 第二监听拉起失败：%s", e)
                return
        logging.info("feed 第二监听拉起中：0.0.0.0:%s（仅放行 /api/feed/*）", FEED_PORT)


@atexit.register
def _stop_feed_server():
    """主进程退出时连带终止 feed 子进程（dev 热重载/launcher 关闭都走这里）。"""
    if _feed_proc is not None and _feed_proc.poll() is None:
        _feed_proc.terminate()


@app.before_request
def _feed_port_guard():
    """Spec20 D3：1097 第二监听只放行 /api/feed/*，页面/表单/静态资源永远到不了局域网。

    主端口全放行（含 feed，便于本机调试）；feed 端点自身仍过 token 校验（双层独立）。
    """
    if request.environ.get('SERVER_PORT') == str(FEED_PORT) \
            and not request.path.startswith('/api/feed/'):
        return jsonify({'success': False, 'error': '本端口仅提供日历订阅服务'}), 403


def _detect_lan_ip():
    """Spec20 卡 86：探测本机局域网出口 IP（UDP 连 8.8.8.8 不真发包，仅取路由出口）。

    失败（无网卡/离线）返回 None，模板显示 `<电脑IP>` 占位文案。
    """
    try:
        s = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        try:
            s.settimeout(0.5)
            s.connect(('8.8.8.8', 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return None


def _build_feed_url(token):
    """Spec20 卡 86：组装订阅 URL。LAN IP 探测失败 → `<电脑IP>` 占位。"""
    ip = _detect_lan_ip() or '<电脑IP>'
    return f'http://{ip}:{FEED_PORT}/api/feed/orders.ics?token={token}'


# ═══════════════════════════════════════════════════════════
# 系统工具端点
# ═══════════════════════════════════════════════════════════

@app.post('/api/shutdown')
def api_shutdown():
    """关闭服务器（P19-F7：仅 POST + 本机来源，跨站 img/脚本触发失效）"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源被拒绝'}), 403
    try:
        os.kill(os.getpid(), signal.SIGTERM)
        return jsonify({'success': True, 'message': '服务器正在关闭'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/v1/health')
def api_health():
    """#41 健康检查：返回运行状态与当前版本（插件/外部工具探活用）"""
    return jsonify({'success': True, 'data': {'status': 'ok', 'version': APP_VERSION}})


# ── Spec 84：订单体检 / 数据检查 ─────────────────────────────────────────

@app.route('/orders/health')
def order_health_page():
    """体检页（只读渲染，不自动跑检查——由前端点「开始检查」触发）。"""
    return render_template('orders/health.html')


@app.post('/api/orders/health/check')
def api_order_health_check():
    """执行体检，返回 HealthReport（只读，零写入）。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    try:
        rep = db.run_order_health()
    except Exception as e:
        logging.error('订单体检失败：%s', e)
        return jsonify({'success': False, 'error': str(e)}), 500
    return jsonify({'success': True, 'data': rep})


@app.post('/api/orders/health/repair')
def api_order_health_repair():
    """执行修复（写操作）：body = {fix_keys: [...], order_ids: [...]}。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    data = request.get_json(silent=True) or {}
    fix_keys = data.get('fix_keys') or []
    order_ids = data.get('order_ids')  # 可为 None = 全量反查
    if not fix_keys:
        return jsonify({'success': False, 'error': '缺少 fix_keys'}), 400
    ok, rep = db.run_order_repairs(fix_keys, order_ids)
    if not ok:
        return jsonify({'success': False, 'error': rep}), 400
    return jsonify({'success': True, 'data': rep})


@app.get('/api/orders/health/count')
def api_order_health_count():
    """轻量角标：返回 {hard_count, soft_count}（只读，供列表页红点懒加载）。
    Spec 84 阶段 2：走 TTL 缓存，避免每次进列表都全量跑 INV。"""
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源校验失败'}), 403
    try:
        rep = db.run_order_health(use_cache=True)
        return jsonify({'success': True,
                        'hard_count': rep['counts']['hard_count'],
                        'soft_count': rep['counts']['soft_count']})
    except Exception as e:
        logging.error('体检角标计数失败：%s', e)
        return jsonify({'success': False, 'hard_count': 0, 'soft_count': 0})


@app.route('/api/log-error', methods=['POST'])
def api_log_error():
    """接收前端错误日志"""
    data = request.get_json(silent=True) or {}
    print(f"[FRONTEND ERROR] {data.get('time', '')} {data.get('type', '')}: {data.get('message', '')}",
          flush=True)
    return jsonify({'success': True})


@app.post('/api/maintenance/cleanup-images')
def cleanup_orphan_images():
    """Spec 30 D8：扫描 uploads/ 下图片文件，对比 DB 记录，删除孤立文件。

    安全措施：
    - 仅扫描 uploads/orders/ 和 uploads/pricelist/
    - 仅删除 original_*/preview_*/thumb_* 命名模式文件
    - 操作记日志，返回删除数量和释放空间
    """
    if not _is_local_origin():
        return jsonify({'success': False, 'error': '来源被拒绝'}), 403
    TRIPLE_RE = re.compile(r'^(original|preview|thumb)_')
    # 1. 收集 DB 中全部合法预览图路径（相对于 uploads/）
    valid_preview = set()
    conn = db.get_db()
    try:
        for row in conn.execute('SELECT image_url FROM order_images WHERE image_url IS NOT NULL'):
            # image_url 可能为 /uploads/orders/... 或 orders/...，统一去除前缀
            p = row[0].lstrip('/')
            if p.startswith('uploads/'):
                p = p[len('uploads/'):]
            valid_preview.add(p)
        for row in conn.execute('SELECT image_path FROM order_images WHERE image_path IS NOT NULL'):
            valid_preview.add(row[0])
        # orders 表封面图列（Spec 58 豁免：已删订单的图片仍视为被引用，
        # 否则会被判为孤儿文件清理，恢复后图片丢失）
        for row in conn.execute('SELECT image_url FROM orders WHERE image_url IS NOT NULL'):
            p = row[0].lstrip('/')
            if p.startswith('uploads/'):
                p = p[len('uploads/'):]
            valid_preview.add(p)
        for row in conn.execute('SELECT image_path FROM orders WHERE image_path IS NOT NULL'):
            valid_preview.add(row[0])
        for row in conn.execute('SELECT image_path FROM pricelist_images WHERE image_path IS NOT NULL'):
            valid_preview.add(row[0])
    finally:
        conn.close()
    # 2. 从预览路径派生三件套完整路径集
    valid_files = set()
    for preview_rel in valid_preview:
        # 统一使用 / 分隔（DB 存储路径始终为 / 格式，跨平台兼容）
        preview_rel = preview_rel.replace('\\', '/')
        valid_files.add(preview_rel)
        # 用 / 分割而非 os.path.split（Windows 上 os.path.split 只认 \）
        idx = preview_rel.rfind('/')
        if idx >= 0:
            d = preview_rel[:idx]
            base = preview_rel[idx + 1:]
        else:
            d = ''
            base = preview_rel
        if base.startswith('preview_'):
            suffix = base[len('preview_'):]
            stem = suffix.rsplit('.', 1)[0]
            thumb_path = (d + '/thumb_' + suffix) if d else ('thumb_' + suffix)
            valid_files.add(thumb_path)
            original_dir = os.path.join(UPLOAD_DIR, d.replace('/', os.sep)) if d else UPLOAD_DIR
            for f in glob.glob(os.path.join(original_dir, 'original_' + stem + '.*')):
                valid_files.add(os.path.relpath(f, UPLOAD_DIR).replace('\\', '/'))
    # 3. 遍历磁盘，收集三件套命名文件
    orphan_files = []
    for scan_sub in ['orders', 'pricelist']:
        scan_dir = os.path.join(UPLOAD_DIR, scan_sub)
        if not os.path.isdir(scan_dir):
            continue
        for root, _dirs, files in os.walk(scan_dir):
            for fname in files:
                if not TRIPLE_RE.match(fname):
                    continue
                fpath = os.path.join(root, fname)
                rel = os.path.relpath(fpath, UPLOAD_DIR).replace('\\', '/')
                if rel not in valid_files:
                    orphan_files.append(fpath)
    # 4. 删除孤立文件
    deleted = 0
    freed_bytes = 0
    for fpath in orphan_files:
        try:
            sz = os.path.getsize(fpath)
            os.remove(fpath)
            deleted += 1
            freed_bytes += sz
            logging.info('[cleanup] deleted orphan: %s (%d bytes)', fpath, sz)
        except Exception as e:
            logging.error('[cleanup] failed to delete %s: %s', fpath, e)
    freed_mb = round(freed_bytes / (1024 * 1024), 2)
    logging.info('[cleanup] done: deleted=%d, freed=%.2f MB', deleted, freed_mb)
    return jsonify({'deleted': deleted, 'freed_mb': freed_mb})


# ═══════════════════════════════════════════════════════════
# favicon 路由 — 优先 SVG，不支持时回退 .ico
# ═══════════════════════════════════════════════════════════

@app.route('/favicon.ico')
def favicon():
    return redirect(url_for('static', filename='logo.svg'))


# ═══════════════════════════════════════════════════════════
# 错误处理
# ═══════════════════════════════════════════════════════════

@app.errorhandler(404)
def handle_404(e):
    # 卡 187（G8）：未知路由与 abort(404) 统一中文呈现，替代 Werkzeug 默认英文页。
    # 业务路由直接 return (msg, 404) 不经此 handler，既有「订单不存在」等中文提示不受影响。
    # 决策 1：状态码恒为 404；决策 2：措辞统一、不泄露路径存在性。
    if request.path.startswith('/api/'):
        return jsonify({'success': False, 'error': '资源不存在'}), 404
    if request.headers.get('HX-Request'):
        # AJAX/HTMX：返回纯文本，避免把整页 HTML 塞进局部替换容器
        return '页面不存在', 404
    try:
        return render_template('errors/404.html'), 404
    except Exception:
        # 决策 3：模板渲染依赖全局上下文处理器（含 DB 查询），一旦异常不得让 500 掩盖 404
        logging.error('404 页面渲染失败，回退纯文本', exc_info=True)
        return '页面不存在', 404


@app.errorhandler(500)
def handle_500(e):
    print(f"[SERVER ERROR 500] {e}", flush=True)
    return "服务器内部错误", 500


@app.errorhandler(Exception)
def handle_exception(e):
    # HTTP 异常（404/405 等）交给 Flask 默认处理，不转为 500
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    print(f"[SERVER ERROR] {type(e).__name__}: {e}", flush=True)
    return "服务器错误", 500


@app.errorhandler(OverflowError)
def handle_overflow(e):
    # A-59-3：超大整数 id（如 19 位以上）超出 SQLite INTEGER 范围（2^63-1），
    # 在 SQL 绑定时抛 OverflowError。属客户端输入错误，归 400 而非 500 白屏崩溃。
    # 覆盖全部 <int:...> 路由（订单/客户/流水等 32 处 + 其他 int 段），无需逐路由加守卫。
    if request.path.startswith('/api/'):
        return jsonify({'success': False, 'error': 'ID 超出系统支持的编号范围'}), 400
    if request.headers.get('HX-Request'):
        return 'ID 超出系统支持的编号范围', 400
    return 'ID 超出系统支持的编号范围', 400


# ═══════════════════════════════════════════════════════════
# 启动
# ═══════════════════════════════════════════════════════════

if __name__ == '__main__':
    import sys
    try:
        db.init_db(app_version=APP_VERSION)
    except db.MigrationError as _me:
        # F4（Spec 43 D1）：升级失败 → 拒绝启动，打印现场与还原指引
        print('=' * 60, file=sys.stderr)
        print('启动中止：数据库升级失败，为保护数据已停止启动。', file=sys.stderr)
        print(str(_me), file=sys.stderr)
        print('=' * 60, file=sys.stderr)
        sys.exit(1)
    # Spec 58 阶段 3：回收站到期自动清理（0 = 永久保留则跳过；失败不阻断启动）
    auto_purge_expired_recycle_bin()
    if db.is_readonly():
        print('[只读模式] 结构体检未通过，本次启动仅可查看、不可写入：'
              f'{db.is_readonly()}', file=sys.stderr)
    port = 5000
    if '--port' in sys.argv:
        idx = sys.argv.index('--port')
        if idx + 1 < len(sys.argv):
            port = int(sys.argv[idx + 1])
    elif '-p' in sys.argv:
        idx = sys.argv.index('-p')
        if idx + 1 < len(sys.argv):
            port = int(sys.argv[idx + 1])
    print(f"[V2 开发版] 启动于 http://127.0.0.1:{port}")
    # Spec20 卡 85：feed 第二监听。debug=True 会带 reloader——监控（父）进程与
    # 服务（子）进程都会执行本块，仅真实服务进程（WERKZEUG_RUN_MAIN=true）拉起，
    # 防双绑 1097；若未来关 reloader，则直接拉起。
    _DEBUG = True
    if not _DEBUG or os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
        start_feed_server()
    app.run(debug=_DEBUG, host='127.0.0.1', port=port)
