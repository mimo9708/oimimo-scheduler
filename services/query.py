# -*- coding: utf-8 -*-
"""订单统一查询对象（Spec 50 / A03-5）：订单列表与日历筛选的唯一事实源。

本模块为**纯逻辑**：不 import db、不碰 settings 表；只读依赖（终态排除 SQL 片段 /
「今日」取值）由 db.py import 时经 `init()` 注册（服务定位器模式），保证依赖单向
db → services（D26）。

设计约束：
- 只认 code（枚举归一在调用方 app 层经 `_normalize_enum_filters` 完成，见 Spec33 卡 164）；
- WHERE 片段内表别名固定：o = orders / c = customers（消费 SQL 须已 LEFT JOIN c）/
  p = order_payment_plans（仅在 EXISTS 子查询内自引用）/ img = order_images（同上）；
- 数值/日期卫生在调用方入口做（非法值忽略并 logging.warning，不 500）；本模块仅对
  None / 空串 / 空列表一律跳过，数值维度对非数字值防御性跳过；
- `archived` 不进本对象（列表默认 0、日历有独立开关，调用方语义不同，由调用方拼接）。
"""

from __future__ import annotations

from datetime import timedelta

# 依赖注册表：db import 时由 query.init(...) 填充。
_DEPS: dict = {}


def init(*, terminal_stage_exclusion, today_fn) -> None:
    """注册只读依赖（db.py import 时调用一次；重复调用幂等）。

    terminal_stage_exclusion: callable(alias) -> (sql, params)，排除终态订单
      （plan_state 维度需要：完成/退单不再视为待收，见 Spec 37 D9）。
    today_fn: 零参 callable -> date，取「今日」。**必须传延迟闭包**
      （`lambda: date.today()`），不可传 `date.today` 本身——后者在注册时即绑定真实
      date，测试冻结补丁 `monkeypatch.setattr(db,'date',...)` 将失效（Spec 47 同款约束）。
    """
    _DEPS['terminal_stage_exclusion'] = terminal_stage_exclusion
    _DEPS['today_fn'] = today_fn


def _dep(name: str):
    if not _DEPS:
        raise RuntimeError('services.query 未初始化：须经 db import 注册依赖')
    return _DEPS[name]


def _skip(v) -> bool:
    """空值判定：None / 空串 / 空列表 一律跳过该筛选维。"""
    if v is None:
        return True
    if isinstance(v, str) and v.strip() == '':
        return True
    if isinstance(v, (list, tuple)) and len(v) == 0:
        return True
    return False


def _bool_frag(val, col: str) -> str | None:
    """三态布尔（是/否/不限）：'1'/'0'/True/False/1/0 → 片段；其余（含 ''/None）跳过。"""
    if val in ('1', 1, True):
        return f"{col} = 1"
    if val in ('0', 0, False):
        return f"{col} = 0"
    return None


def build_order_filters(filters: dict | None) -> tuple[list[str], list]:
    """筛选 dict → (WHERE 片段列表, params)。纯函数，零 import db。

    调用方须保证：SQL 含 `FROM orders o LEFT JOIN customers c ON o.customer_id = c.id`，
    且 filters 中枚举值已归一为 code（app 层 `_normalize_enum_filters` 职责）。

    返回片段顺序固定：枚举维度 → plan_state → received_gap → 日期范围 → 金额区间 →
    布尔三态 → search → week。组合以 AND 连接（与 list_orders / 日历既有语义一致）。
    """
    filters = filters or {}
    where: list[str] = []
    params: list = []

    def add(sql: str, *vals) -> None:
        where.append(sql)
        params.extend(vals)

    # ── 枚举 / select 维度 ───────────────────────────────
    if filters.get('stage'):
        add("o.current_stage = ?", filters['stage'])
    if filters.get('source'):
        add("o.source = ?", filters['source'])
    if filters.get('commission_type'):
        add("o.commission_type = ?", filters['commission_type'])
    if filters.get('status'):  # DDL 状态，列名 ddl_status
        add("o.ddl_status = ?", filters['status'])
    if filters.get('payment_status'):
        add("o.payment_status = ?", filters['payment_status'])
    if filters.get('payment_mode'):  # 整单 / 分期
        add("o.payment_mode = ?", filters['payment_mode'])
    if filters.get('customer_id'):
        add("o.customer_id = ?", filters['customer_id'])

    # ── plan_state：有未收 / 无未收 / 未安排日期（Spec 37 D9 + 本 spec 扩第三值）──
    plan_state = filters.get('plan_state')
    if plan_state in ('outstanding', 'none', 'undated'):
        term_sql, term_params = _dep('terminal_stage_exclusion')('o')
        inner = ("p.status = 'pending' AND " + term_sql)
        if plan_state == 'undated':
            inner = inner + " AND p.expected_month IS NULL"
        exists_sql = ("EXISTS (SELECT 1 FROM order_payment_plans p "
                      "WHERE p.order_id = o.id AND " + inner + ")")
        if plan_state == 'none':
            exists_sql = f"NOT {exists_sql}"
        add(exists_sql, *term_params)

    # ── received_gap：已完成但未收齐（D4 宽松口径）──
    if filters.get('received_gap'):
        add("o.current_stage = 'completed' AND o.payment_status != 'settled'")

    # ── 日期范围（单边开区间，空端忽略）──
    if filters.get('start_from'):
        add("o.scheduled_start >= ?", filters['start_from'])
    if filters.get('start_to'):
        add("o.scheduled_start <= ?", filters['start_to'])
    if filters.get('end_from'):
        add("o.scheduled_end >= ?", filters['end_from'])
    if filters.get('end_to'):
        add("o.scheduled_end <= ?", filters['end_to'])
    if filters.get('created_from'):
        add("date(o.created_at) >= ?", filters['created_from'])
    if filters.get('created_to'):
        add("date(o.created_at) <= ?", filters['created_to'])
    if filters.get('completed_from'):
        add("date(o.completed_at) >= ?", filters['completed_from'])
    if filters.get('completed_to'):
        add("date(o.completed_at) <= ?", filters['completed_to'])

    # ── 金额区间（D8：income 面额，与列表金额列同源）──
    for key, op in (('amount_min', '>='), ('amount_max', '<=')):
        v = filters.get(key)
        if _skip(v):
            continue
        try:
            add(f"o.income {op} ?", float(v))
        except (TypeError, ValueError):
            # 数值卫生兜底：调用方应已清洗，此处仅防御性跳过，不抛 500
            continue

    # ── 布尔三态（是/否/不限）──
    for key, col in (
        ('has_image', 'o.has_image'),
        ('is_vip', 'c.is_vip'),
        ('is_commercial', 'o.is_commercial'),
        ('exclude_hourly', 'o.exclude_hourly'),
    ):
        frag = _bool_frag(filters.get(key), col)
        if frag:
            add(frag)

    # ── 画廊展示图（EXISTS / NOT EXISTS 自引用子查询，无需外层 join）──
    gallery = filters.get('has_gallery')
    if gallery in ('1', '0', 1, 0, True, False):
        inner = ("EXISTS (SELECT 1 FROM order_images img "
                 "WHERE img.order_id = o.id AND img.show_in_gallery = 1)")
        if gallery in ('0', 0, False):
            inner = f"NOT {inner}"
        add(inner)

    # ── 搜索（项目名 / 客户名）──
    search = filters.get('search')
    if not _skip(search):
        add("(o.project_name LIKE ? OR c.name LIKE ?)", f"%{search}%", f"%{search}%")

    # ── week=current：本周（依赖注入 today_fn，支持测试冻结）──
    if filters.get('week') == 'current':
        today = _dep('today_fn')()
        monday = today - timedelta(days=today.weekday())
        sunday = monday + timedelta(days=6)
        add("o.scheduled_start <= ? AND o.scheduled_end >= ?",
            sunday.isoformat(), monday.isoformat())

    return where, params
