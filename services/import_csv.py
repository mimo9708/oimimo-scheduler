# -*- coding: utf-8 -*-
"""CSV 导入纯逻辑层（Spec 53 阶段 1 卡 241 / R01-B）。

本模块为**纯逻辑**：不 import db、不 import models、不 import app、零 I/O（调用方
喂字节/文本进来）。依赖单向 db → services（D26），编排（校验 / 重复检测 / 写库）
在 app 路由层完成。

职责边界：
- 编码探测与解码（utf-8-sig 优先，utf-8 兜底，gbk 终兜——中文 Excel 另存 CSV 的默认编码）
- CSV 解析（表头 + 数据行；行数上限显式报错，**不静默截断**）
- 表头 → 订单字段映射建议（与卡 240 导出列名精确匹配，round-trip 零手工）
- 数据行 → 字段 dict 强转（金额去 ¥/千分位、布尔、日期格式、必填）
- R14 导入侧别名归一（trim + 全半角 + 大小写；**只读归一，不登记不写库**）
"""

from __future__ import annotations

import csv
import datetime
import io
import re
import unicodedata

# ── 字段定义（单一真源：映射建议、行强转、预览表头共用）──────────────────────
# (字段 key, 中文标签, 是否必填, 类型)
# 类型：text / money / bool / date / ignore
IMPORT_FIELDS: tuple[tuple[str, str, bool, str], ...] = (
    ('project_name', '项目名', True, 'text'),
    ('customer_name', '客户', False, 'text'),
    ('source', '来源', False, 'text'),
    ('commission_type', '类别', False, 'text'),
    ('is_commercial', '用途', False, 'bool'),
    ('current_stage', '阶段', False, 'text'),
    ('payment_status', '收款状态', False, 'text'),
    ('payment_mode', '收款方式', False, 'text'),
    ('deposit', '定金', False, 'money'),
    ('balance', '尾款', False, 'money'),
    ('platform_fee', '手续费', False, 'money'),
    ('platform_fee_pct', '手续费率', False, 'money'),
    ('discount_pct', '折扣率', False, 'money'),
    ('scheduled_start', '排单开始', False, 'date'),
    ('scheduled_end', '排单截止', False, 'date'),
    ('page_deadline', '页面截稿', False, 'date'),
    ('completed_at', '完成时间', False, 'date'),
    ('work_hours', '工时', False, 'money'),
    ('estimated_hours', '预估工时', False, 'money'),
    ('notes', '备注', False, 'text'),
    ('platform_url', '平台链接', False, 'text'),
    # 创建时间：Spec 68 卡 293 起**保留入库**（create_order 支持 created_at），
    # 同时作为重复检测判据②。
    ('created_at', '创建时间', False, 'date'),
)

FIELD_LABELS = {key: label for key, label, _, _ in IMPORT_FIELDS}
LABEL_TO_FIELD = {label: key for key, label, _, _ in IMPORT_FIELDS}
REQUIRED_FIELDS = {key for key, _, req, _ in IMPORT_FIELDS if req}
FIELD_TYPES = {key: t for key, _, _, t in IMPORT_FIELDS}

# 卡 240 导出列中**有意不映射**的列（含原因，供 UI 提示）：
#   订单号   —— 新单重新分配 ID
#   平台收入 —— calc_financials 恒由 定金+尾款 重算
#   应收净额 —— calc_financials 恒由 折后−手续费 重算（2026-12-23 由「实收」改名；
#               旧导出文件里的「实收」列名仍登记为忽略，保证老文件可回导）
IGNORED_EXPORT_COLUMNS = {'订单号': '新单重新分配 ID',
                          '平台收入': '系统按 定金+尾款 自动重算',
                          '应收净额': '系统按 折后−手续费 自动重算',
                          '实收': '系统按 折后−手续费 自动重算'}

# Spec 68 卡 291：列名别名表（常见写法 → 字段 key），仅用于映射建议。
# 匹配前经 normalize_alias（NFKC 全半角归一 + casefold）比对；中文精确匹配仍优先。
# 别名不得同时指向两个字段——同一别名只登记一次（dict 键唯一，冲突时后写覆盖并视为
# 定义错误，由一致性测试兜底）。
IMPORT_HEADER_ALIASES: dict[str, str] = {
    '顾客': 'customer_name', '客户名': 'customer_name', '甲方': 'customer_name',
    '客户姓名': 'customer_name', '下单人': 'customer_name',
    'customer': 'customer_name',  # 英文别名：验证 NFKC 全半角 + casefold 归一
    '订金': 'deposit', '预付款': 'deposit', '定金金额': 'deposit',
    '尾款金额': 'balance',
    '开始日期': 'scheduled_start', '排单日': 'scheduled_start',
    '截止日期': 'scheduled_end', '截稿日期': 'scheduled_end', '截稿日': 'page_deadline',
    '链接': 'platform_url', '平台地址': 'platform_url', '网址': 'platform_url',
    '备注说明': 'notes', '说明': 'notes',
}

# Spec 68 卡 291（D4）：无法确定指向的歧义列名——可能指定金，也可能指总价（定金+尾款）。
# 匹配到这些列名时**不自动映射**（映射留空，界面标注「待确认」由用户手动选择）。
AMBIGUOUS_HEADERS = {'金额', '价格', '总价'}


MAX_IMPORT_ROWS = 2000  # 预览上限：超出显式报错，不静默截断（spec §5）

_MONEY_CLEAN_RE = re.compile(r'[¥￥,\s]')
_TRUE_TOKENS = {'商用', '是', '有', '1', 'true', 'y', 'yes'}
_FALSE_TOKENS = {'自用', '否', '无', '0', 'false', 'n', 'no'}


class ImportRowLimitError(ValueError):
    """导入文件超过行数上限（显式报错，不静默截断）。"""


# ── 编码探测与解码 ───────────────────────────────────────────────────────────

def detect_and_decode(raw: bytes) -> tuple[str, str]:
    """字节 → (文本, 编码名)。优先级：UTF-8 BOM → UTF-8 → GBK。

    中文 Excel「另存为 CSV」默认产出 GBK（无 BOM），若只认 UTF-8 会整文件乱码；
    GBK 解码几乎不会误判（UTF-8 文本通常不是合法 GBK 序列之外的例外也有，
    但顺序上 UTF-8 先试，GBK 只兜底）。
    """
    if raw.startswith(b'\xef\xbb\xbf'):
        return raw.decode('utf-8-sig'), 'utf-8-sig'
    try:
        return raw.decode('utf-8'), 'utf-8'
    except UnicodeDecodeError:
        return raw.decode('gbk'), 'gbk'


# ── CSV 解析 ────────────────────────────────────────────────────────────────

def parse_csv_text(text: str, *, max_rows: int = MAX_IMPORT_ROWS) -> dict:
    """CSV 文本 → {headers, rows, row_count}。超 max_rows 抛 ImportRowLimitError。

    空行跳过（csv.reader 产出 [] 的行）；列数不足的行按原样保留（强转阶段报错），
    不在此处补齐或丢弃——**行号必须与用户文件一致**，预览才能对上。
    """
    reader = csv.reader(io.StringIO(text))
    try:
        headers = next(reader)
    except StopIteration:
        raise ValueError('CSV 文件为空（无表头行）')
    headers = [h.strip() for h in headers]
    if not any(headers):
        raise ValueError('CSV 表头行为空')
    rows = [r for r in reader if r and any(c.strip() for c in r)]
    if len(rows) > max_rows:
        raise ImportRowLimitError(
            f'文件数据行数 {len(rows)} 超过上限 {max_rows}，请拆分后导入'
            '（不静默截断，避免漏单）')
    return {'headers': headers, 'rows': rows, 'row_count': len(rows)}


def _xlsx_cell_text(value) -> str:
    """XLSX 单元格值 → 文本，对齐 CSV 语义（一切皆字符串，强转交给 `coerce_row`）。

    - None → ''（空单元格）
    - date/datetime → 'YYYY-MM-DD'（与导出列日期格式一致，round-trip 可对上）
    - bool → '是'/'否'（与 `_csv_safe` 的布尔导出形态一致）
    - float 且为整数值 → 去小数（1000.0 → '1000'，避免出现 '1000.0' 观感）
    """
    if value is None:
        return ''
    if isinstance(value, datetime.datetime):
        # Spec 68 卡 292：datetime 单元格保留时间部分（此前只保留日期）；
        # 时分秒全为 0（如 openpyxl 读纯日期单元格）时输出纯日期，避免冗余 00:00:00。
        if (value.hour, value.minute, value.second) == (0, 0, 0):
            return value.strftime('%Y-%m-%d')
        return value.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(value, datetime.date):
        return value.strftime('%Y-%m-%d')
    if isinstance(value, bool):
        return '是' if value else '否'
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def parse_xlsx_bytes(raw: bytes, *, max_rows: int = MAX_IMPORT_ROWS) -> dict:
    """.xlsx 字节 → {headers, rows, row_count}，与 `parse_csv_text` **同构**。

    同构是刻意设计：后续 suggest_mapping / coerce_row / 重复检测 / 写库管线全部复用，
    XLSX 与 CSV 走同一条通路（单一真源，不复制校验逻辑）。

    openpyxl 自动解析 sharedStrings（Excel 内部共享字符串表），读 `cell.value` 即得
    所见文本——无需手工处理 XML。

    Args:
        raw: .xlsx 文件原始字节。
        max_rows: 数据行上限，超出抛 ImportRowLimitError（不静默截断，避免漏单）。

    Returns:
        dict: {'headers': list[str], 'rows': list[list[str]], 'row_count': int}

    Raises:
        ValueError: 文件无法解析、为空或表头行为空。
        ImportRowLimitError: 数据行数超过 max_rows。
    """
    # 延迟导入：openpyxl 是 D27 批准的新依赖，缺失时不应阻断既有 CSV 通路
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as exc:  # openpyxl 异常类型不统一，统一收敛为 ValueError
        raise ValueError(f'XLSX 文件无法解析：{exc}') from exc
    try:
        ws = wb.active
        if ws is None:
            raise ValueError('XLSX 文件为空（无工作表）')
        row_iter = ws.iter_rows(values_only=True)
        try:
            headers = next(row_iter)
        except StopIteration:
            raise ValueError('XLSX 文件为空（无表头行）')
        headers = [_xlsx_cell_text(h) for h in headers]
        if not any(headers):
            raise ValueError('XLSX 表头行为空')
        rows: list[list[str]] = []
        for row in row_iter:
            cells = [_xlsx_cell_text(c) for c in row]
            # 全空行跳过（与 CSV 侧一致：行号须与用户文件对得上）
            if any(c.strip() for c in cells):
                rows.append(cells)
        if len(rows) > max_rows:
            raise ImportRowLimitError(
                f'文件数据行数 {len(rows)} 超过上限 {max_rows}，请拆分后导入'
                '（不静默截断，避免漏单）')
        return {'headers': headers, 'rows': rows, 'row_count': len(rows)}
    finally:
        wb.close()


def suggest_mapping(headers: list[str]) -> dict[int, str]:
    """表头 → {列索引: 字段 key}。

    匹配优先级（Spec 68 卡 291）：
    1. 中文标签精确匹配（卡 240 导出列名 round-trip 零手工）
    2. 别名表归一化匹配（`IMPORT_HEADER_ALIASES`，trim + NFKC + casefold）
    3. 歧义列（`AMBIGUOUS_HEADERS`）→ 映射为 ''（忽略），界面标「待确认」
    4. 其余未匹配（含 IGNORED_EXPORT_COLUMNS）→ ''（忽略）

    一列最多命中一个字段；别名冲突（同名指向两字段）由别名表 dict 唯一键天然排除，
    一致性测试兜底。
    """
    out: dict[int, str] = {}
    for i, h in enumerate(headers):
        raw = (h or '').strip()
        if not raw:
            out[i] = ''
            continue
        # 歧义列：不自动映射（D4）
        if raw in AMBIGUOUS_HEADERS:
            out[i] = ''
            continue
        # 精确匹配优先
        exact = LABEL_TO_FIELD.get(raw)
        if exact:
            out[i] = exact
            continue
        # 别名归一化匹配
        norm = unicodedata.normalize('NFKC', raw).casefold()
        out[i] = _alias_norm_index.get(norm, '')
    return out


# 模块级别名归一化索引（built once：常见列名写法 → 字段 key）
_alias_norm_index: dict[str, str] = {
    unicodedata.normalize('NFKC', k).casefold(): v
    for k, v in IMPORT_HEADER_ALIASES.items()
}


def detect_multi_column_conflicts(mapping: dict[int, str]) -> list[str]:
    """Spec 68 卡 291：检测「多个列映射到同一字段」的冲突。

    Args:
        mapping: {列索引: 字段 key}（空串表示忽略该列）。

    Returns:
        冲突说明列表（每项为中文文案「字段 X 被映射到多列」），无冲突返回空列表。
    """
    seen: dict[str, int] = {}
    conflicts: list[str] = []
    for col, field in sorted(mapping.items()):
        if not field:
            continue
        if field in seen:
            conflicts.append(f'字段 {FIELD_LABELS.get(field, field)} 被映射到多列')
        else:
            seen[field] = col
    return list(dict.fromkeys(conflicts))


# ── R14 别名归一（只读） ────────────────────────────────────────────────────

def normalize_alias(value: str) -> str:
    """trim + 全半角归一 + 大小写归一（R14 导入侧别名兼容）。

    仅用于**比对既有 label/code**（命中即复用，不新建重复项）；比对用的键，
    不改变写入值本身（写入仍走 app 层 ensure_choice_code 登记口径）。
    """
    if not isinstance(value, str):
        return value
    s = value.strip()
    s = unicodedata.normalize('NFKC', s)  # 全角英数字/符号 → 半角
    return s.casefold()


def alias_keys(value: str) -> set[str]:
    """一个值可能命中的全部比对键：原样 / 归一后 / 大小写折叠。"""
    if not isinstance(value, str) or not value:
        return set()
    return {value.strip(), normalize_alias(value)}


# ── 行 → 字段 dict 强转 ─────────────────────────────────────────────────────

def _coerce_money(label: str, raw: str, errors: list[str]) -> float | None:
    s = _MONEY_CLEAN_RE.sub('', (raw or '').strip())
    if s == '':
        return None
    try:
        return float(s)
    except ValueError:
        errors.append(f'{label}不是有效数值：{raw!r}')
        return None


def _coerce_bool(label: str, raw: str, errors: list[str]) -> bool | None:
    s = (raw or '').strip()
    if s == '':
        return None
    low = normalize_alias(s)
    if low in _TRUE_TOKENS or s in _TRUE_TOKENS:
        return True
    if low in _FALSE_TOKENS or s in _FALSE_TOKENS:
        return False
    errors.append(f'{label}无法识别为是/否：{raw!r}（可用：商用/自用、是/否、1/0）')
    return None


def _coerce_date(label: str, raw: str, errors: list[str]) -> str | None:
    s = (raw or '').strip()
    if s == '':
        return None
    try:
        return parse_date_flex(s)
    except ValueError as e:
        errors.append(f'{label}日期格式不正确：{raw!r}（{e}）')
        return None


def parse_date_flex(raw: str) -> str:
    """Spec 68 卡 292：多种日期写法 → 规范 `YYYY-MM-DD`（带时间则 `YYYY-MM-DD HH:MM:SS`）。

    接受（归一为 年月日）：
    - `2026-01-05`、`2026-1-5`、`2026-01-05 18:30`、`2026-01-05 18:30:00`
    - `2026/1/5`、`2026.1.5`、`2026年1月5日`

    拒绝（抛 ValueError，附中文原因）：
    - `05/01/2026` 这类月日顺序不明的写法（歧义）
    - `2026-02-30` 这类不存在的日期
    - 年份不在 2000–2100 之间的值

    纯函数：不 import db、不读写磁盘；输出恒为 `YYYY-MM-DD`（存储格式不变，D1）。
    """
    s = (raw or '').strip()
    if not s:
        raise ValueError('日期为空')

    # 带时分秒：先剥离时间部分（只认 24h HH:MM[:SS]，位于尾部）
    time_part = ''
    m = re.search(r'[ T](\d{1,2}):(\d{2})(?::(\d{2}))?$', s)
    if m:
        hh = int(m.group(1))
        mm = int(m.group(2))
        ss = int(m.group(3) or 0)
        if hh > 23 or mm > 59 or ss > 59:
            raise ValueError('时间超出合法范围')
        time_part = f'{hh:02d}:{mm:02d}:{ss:02d}'
        s = s[:m.start()].strip()

    # 归一化分隔符：把 / . 年 月 日 统一为 '-'，去「年/月/日」中文字
    norm = (s
            .replace('年', '-').replace('月', '-').replace('日', '')
            .replace('/', '-').replace('.', '-').replace('－', '-'))
    parts = [p for p in norm.split('-') if p != '']
    if len(parts) != 3:
        raise ValueError('日期写法无法识别，应为 YYYY-MM-DD、YYYY/M/D 或 YYYY年M月D日')

    try:
        y, mo, d = (int(p) for p in parts)
    except ValueError:
        raise ValueError('日期含非数字，应为 YYYY-MM-DD 等格式') from None

    # 歧义拒绝：月日顺序不明（如 05/01/2026 会被归一成 05-01-2026，首段非 4 位年）
    if y < 100:
        raise ValueError('无法判断月份与日期的先后（如 05/01/2026），请改为 YYYY-MM-DD')
    if not (2000 <= y <= 2100):
        raise ValueError(f'年份 {y} 超出支持范围（2000–2100）')
    # 不存在的日期
    try:
        datetime.date(y, mo, d)
    except ValueError:
        raise ValueError(f'日期不存在：{y}-{mo:02d}-{d:02d}') from None

    date_part = f'{y:04d}-{mo:02d}-{d:02d}'
    return f'{date_part} {time_part}'.strip() if time_part else date_part


def coerce_row(row: list[str], mapping: dict[int, str]) -> tuple[dict, list[str]]:
    """原始行 + 映射 → (字段 dict, 错误列表)。dict 只含**有值**的键（缺省交给模型默认值）。

    强转失败不抛错——逐行收集错误是预览阶段的核心输出（每行显示识别值/校验错误）。
    """
    data: dict = {}
    errors: list[str] = []
    for idx, field in mapping.items():
        if not field or field not in FIELD_TYPES:
            continue
        raw = row[idx] if idx < len(row) else ''
        ftype = FIELD_TYPES[field]
        label = FIELD_LABELS[field]
        if ftype == 'text':
            v = (raw or '').strip()
            if v:
                data[field] = v
        elif ftype == 'money':
            v = _coerce_money(label, raw, errors)
            if v is not None:
                data[field] = v
        elif ftype == 'bool':
            v = _coerce_bool(label, raw, errors)
            if v is not None:
                data[field] = v
        elif ftype == 'date':
            v = _coerce_date(label, raw, errors)
            if v is not None:
                data[field] = v
    for req in REQUIRED_FIELDS:
        if not data.get(req):
            errors.append(f'缺少必填字段：{FIELD_LABELS[req]}')
    return data, errors
