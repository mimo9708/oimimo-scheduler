# -*- coding: utf-8 -*-
"""统计服务（Spec 47 / A03-4）：7 个 metric_* 统计口径唯一事实源 + 口径契约表 CALIBER
+ 6 个页面层聚合出口（仪表盘 / 小票明细 / 收入看板图）。

本模块为**纯统计逻辑**：不 import db、不开连接；所有 SQL 编排与只读依赖
（连接获取 / 排期交集 / 范围过滤 / 收款事件流 / 阶段集合 / 退单排除 / 复购派生）
由 db.py import 时经 `init()` 注册（服务定位器模式），保证依赖单向 db → services。

设计要点（与 Spec 45/46 同构）：
- 全部 helper（_metric_conn / _sched_overlap_sql / _in_range_sql / _payment_events_sql
  / _overdue_where / _apply_days_remaining_for_rows / _safe_iso / _period_end_date /
  _shift_months / _pct_change / _fill_monthly_result / _payment_events_monthly_rows /
  _paid_status_sql + 常量 _PRESET_SHIFT / _PRESET_LABEL）**仍实现于 db.py**（它们是 db 的
  SQL 编排层），本模块仅经 `_dep(...)` 调用，不得反向 import db。
- **今日取值一律经 `today_fn`**（阶段 1 新增）：页面层函数在原位直接使用 db 模块全局
  `date.today()`，迁入本模块后若直接 `from datetime import date` 会绕过测试冻结补丁
  `monkeypatch.setattr(db, 'date', _FrozenDate)`。db 以 `lambda: date.today()` 注册，
  该 lambda 的 `__globals__` 为 db 模块字典，调用时解析到被补丁替换后的 `db.date`
  → 冻结值自动穿透，零测试改动兼容。日期**构造**（`date(y, m, 1)`）不受影响，用本模块
  导入的 `date` 即可。

Spec 42 止血成果（D1 退单排除 / D2 品类分布限定 done）已由被注册的 db helper 原样带入，
本模块函数体规则逻辑零改动（纯移动），仅依赖取用改经 `_DEPS` 注册表。
"""
from __future__ import annotations

from datetime import date, timedelta  # noqa: F401  # date 用于日期构造（非取今日）
from decimal import ROUND_HALF_UP, Decimal

# 依赖注册表：db import 时由 stats.init(...) 填充。
# 设计约束：services 不 import db（否则与 db 的转发壳形成环），故用注册表反转依赖。
_DEPS: dict = {}


# ═══════════════════════════════════════════════════════════
# 口径契约表 CALIBER（页面层 Phase 1 单一事实源；本模块声明 + 阶段 0 契约断言）
# 每口径含四字段：filter / amount_column / time_attribution / includes_refund
# ═══════════════════════════════════════════════════════════
CALIBER: dict = {
    'realized': {
        'filter': "simple: is_archived=1 AND current_stage=done AND payment_status∈PAID_STATUSES(settled)"
                  "（Spec 94 起补 settled，同收入看板月度收入）；installment: 每笔收款 paid_at∈范围；"
                  "两段均经 _payment_events_sql 排除退单",
        'amount_column': 'SUM(ev_amount)',
        'time_attribution': 'ev_date ∈ [start,end]（None=不限）',
        'includes_refund': False,
    },
    'completed': {
        'filter': 'is_archived=1 AND current_stage=done AND scheduled_end∈[start,end]',
        'amount_column': '—（计数）',
        'time_attribution': 'scheduled_end',
        'includes_refund': False,
    },
    'expected': {
        'filter': 'is_archived=0 AND 非终态 AND 排期与[range]交集；simple=actual_received，'
                  'installment=actual_received−Σ已到账（下限0）',
        'amount_column': 'actual_received / (actual_received−Σ已到账)',
        'time_attribution': '排期交集（scheduled_start/scheduled_end）',
        'includes_refund': False,
    },
    'active': {
        'filter': 'is_archived=0 AND 非终态 AND 排期与[range]交集',
        'amount_column': '—（计数）',
        'time_attribution': '排期交集',
        'includes_refund': False,
    },
    'overdue': {
        'filter': 'is_archived=0 AND 非终态 AND scheduled_end<today（全时间，不随范围）',
        'amount_column': '—（订单明细）',
        'time_attribution': '全时间（同源 _overdue_where）',
        'includes_refund': False,
    },
    'type_distribution': {
        'filter': 'is_archived=1 AND commission_type 非空 AND current_stage=done（D2 限定 done）；'
                  'year/month 按 scheduled_start 年月筛选',
        'amount_column': 'gross=SUM(income) / net=SUM(actual_received)',
        'time_attribution': 'scheduled_start 年月',
        'includes_refund': False,
    },
    # Spec 48 阶段 3（卡 227）新增：应收净额口径。费用调整计入应收净额的契约声明——
    # orders.actual_received 自 Spec 48 起 = 应报总额 − 手续费，**已含已执行费用调整**
    # （触点 f 重算后即时生效）；页面层取数经 db.order_net_receivable → caliber() 守卫。
    'net_receivable': {
        'filter': '订单级（非聚合）：orders.actual_received；Spec 48 起含已执行费用调整'
                  '（order_fee_adjustments status=executed，仅 add/sub × fixed/percent，'
                  '赠图 gift 不进金额 D6）',
        'amount_column': 'actual_received（INV-1 守护：≡ discounted_income − platform_fee）',
        'time_attribution': '订单级快照（随 recalc_order_financials 更新，不按统计范围归属）',
        'includes_refund': False,
    },
    # Spec 51（卡 235）新增两项工时口径：与既有时薪**同源过滤、不同归属列**。
    # 工时是「实际投入」，按完成时间（completed_at）归属；既有时薪按排期截止月（scheduled_end）。
    # 两者过滤条件同源（db._hourly_filter_sql 经 hourly_where 注入），故**同一批单**，
    # 全年工时总量逐位一致、仅月份分布不同（契约测试 T3 对拍）。UI 两区块各自明示归属，
    # 勿误判为口径漂移。既有 hourly_rate 系**补登记**（此前未登记，属防漂移补漏）。
    'work_hours': {
        'filter': 'current_stage=done AND work_hours>0 AND exclude_hourly=0 '
                  'AND completed_at IS NOT NULL',
        'amount_column': '—（工时计数，小时）',
        'time_attribution': 'completed_at 年月（G4 裁决：按完成时间）',
        'includes_refund': False,
    },
    'hourly_rate': {
        'filter': '同 work_hours（同源 db._hourly_filter_sql）',
        'amount_column': 'SUM(actual_received)/SUM(work_hours) 加权时薪',
        'time_attribution': 'scheduled_end 年月（既有 P20b 口径，D13 历史不迁）',
        'includes_refund': False,
    },
}


def init(*, metric_conn, sched_overlap_sql, in_range_sql, payment_events_sql,
         overdue_where, apply_days_remaining, terminal_stages, done_stage,
         choice_rows, get_db, safe_iso, period_end_date, shift_months, pct_change,
         preset_shift, preset_label, payment_events_monthly_rows, fill_monthly_result,
         paid_status_sql, refund_stage, today_fn,
         workday_hours_fn, hourly_where, alive_where) -> None:
    """注册只读依赖（db.py import 时调用一次；重复调用幂等）。

    入参均为 db.py 内的 SQL 编排函数 / 阶段查询函数 / 模块常量，services 不反向 import db。
    `today_fn` 必须是以 db 模块全局 `date` 取今日的**延迟求值闭包**（`lambda: date.today()`），
    不可直接传 `date.today`（后者在注册时即绑定真实 date，测试冻结补丁无法穿透）。

    Spec 51（卡 235）新增：`workday_hours_fn`（读「每工作日工时」设置，延迟求值，
    兼容测试 monkeypatch）/ `hourly_where`（复用 db._hourly_filter_sql 的时薪过滤条件元组，
    使新工时统计与既有时薪**过滤同源**，仅归属列不同）。

    Spec 58（A15 软删除）新增：`alive_where`（零参 callable → `deleted_at IS NULL`
    过滤片段）。回收站订单不计入任何统计口径（口径 1：删除 = 该单算错或多算），
    单一真源仍在 db（`alive_orders_sql`），本模块仅拼装使用。
    """
    _DEPS['metric_conn'] = metric_conn
    _DEPS['sched_overlap_sql'] = sched_overlap_sql
    _DEPS['in_range_sql'] = in_range_sql
    _DEPS['payment_events_sql'] = payment_events_sql
    _DEPS['overdue_where'] = overdue_where
    _DEPS['apply_days_remaining'] = apply_days_remaining
    _DEPS['terminal_stages'] = terminal_stages
    _DEPS['done_stage'] = done_stage
    _DEPS['choice_rows'] = choice_rows
    # 阶段 1（卡 222）新增：页面层聚合出口依赖
    _DEPS['get_db'] = get_db
    _DEPS['safe_iso'] = safe_iso
    _DEPS['period_end_date'] = period_end_date
    _DEPS['shift_months'] = shift_months
    _DEPS['pct_change'] = pct_change
    _DEPS['preset_shift'] = preset_shift
    _DEPS['preset_label'] = preset_label
    _DEPS['payment_events_monthly_rows'] = payment_events_monthly_rows
    _DEPS['fill_monthly_result'] = fill_monthly_result
    _DEPS['paid_status_sql'] = paid_status_sql
    _DEPS['refund_stage'] = refund_stage
    _DEPS['today_fn'] = today_fn
    # Spec 51（卡 235）：工时统计依赖
    _DEPS['workday_hours_fn'] = workday_hours_fn
    _DEPS['hourly_where'] = hourly_where
    # Spec 58（A15 软删除）：回收站过滤片段（口径 1：删除 = 该单不计入统计）
    _DEPS['alive_where'] = alive_where


def _dep(name: str):
    if not _DEPS:
        raise RuntimeError('services.stats 未初始化：须经 db import 注册依赖')
    return _DEPS[name]


def _today() -> date:
    """取「今日」——唯一入口，经 db 注册的延迟闭包，兼容测试冻结补丁 db.date。"""
    return _dep('today_fn')()


def caliber(key: str) -> dict:
    """按口径键取契约项（filter / amount_column / time_attribution / includes_refund）。

    未登记的键直接抛 KeyError——口径漂移（页面层自行重写过滤条件而绕过 CALIBER）
    在运行期即暴露，而非静默产生错误数值。
    """
    try:
        return CALIBER[key]
    except KeyError:
        raise KeyError(f'统计口径未登记于 CALIBER：{key!r}（须先在 services/stats.py '
                       f'CALIBER 中声明四字段，否则视为口径漂移）') from None


# 页面层 metric 名 → CALIBER 口径键（小票/看板图与仪表盘卡片共用同一口径键）
METRIC_TO_CALIBER: dict = {
    'active': 'active',
    'expected': 'expected',
    'income': 'realized',
    'completed': 'completed',
    'overdue': 'overdue',
    'monthly_income': 'realized',
    'monthly_projected': 'expected',
}


# ═══════════════════════════════════════════════════════════
# A05 新金额量化（卡 223 / 阶段 2）
# ═══════════════════════════════════════════════════════════
def quantize2(value) -> float:
    """A05 sanctioned 金额量化入口：**新增**金额代码统一走本函数，内部 Decimal 累计后
    显式 `quantize` 到分（`ROUND_HALF_UP`），出口转 float 与既有口径相容。

    - 入参先 `str(value)`：避免二进制浮点直入 Decimal 带入的表示误差
      （`Decimal(2.675)` 与 `Decimal('2.675')` 不同）。
    - **既有 `metric_*` 出口的 `round(x, 2)` 一律不替换**（D13 历史不迁 + 保快照基线绿线）：
      `Decimal(str(v))` 半进位与 `round(v, 2)`（二进制表示 + 银行家舍入）在 2.675 一类
      边界值上可能存在 1 ULP 差异，替换会使既有快照基线漂移。本函数仅服务**未来新增**
      的金额累计代码。

    出口仍为 float，与既有统计返回类型一致，调用方无需改动。
    """
    return float(Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def metric_active_count(start=None, end=None, conn=None) -> int:
    """活跃订单数。
    过滤：is_archived=0 且 非终态（STAGE_META）且 排期与 [start,end] 有交集；无范围=全部活跃。
    金额：—（计数）。含退单：否。
    """
    c, close = _dep('metric_conn')(conn)
    params: list = []
    overlap = _dep('sched_overlap_sql')(start, end, params)
    terminal = tuple(_dep('terminal_stages')())
    row = c.execute(
        f"SELECT COUNT(1) FROM orders WHERE is_archived = 0 "
        f"AND {_dep('alive_where')()} "
        f"AND current_stage NOT IN ({','.join('?' * len(terminal))}) AND {overlap}",
        list(terminal) + params
    ).fetchone()
    if close:
        c.close()
    return row[0]


def metric_realized_income(start=None, end=None, conn=None) -> float:
    """本期到账（已到账口径，Spec 26 / Spec 94）。
    simple 段：已归档+完成+**已结算**单虚拟事件，scheduled_end∈范围（Spec 94 起
    补 settled，与收入看板「月度收入」`_payment_events_monthly_rows` 同口径）；
    installment 段：每笔收款 paid_at∈范围求和，不以整单状态为前提。
    时间归属：ev_date ∈ [start,end]（None=不限）；金额：SUM(ev_amount)。
    含退单：**否**（Spec 42 D1；两段排除均由 `_payment_events_sql` 统一实现）。
    """
    c, close = _dep('metric_conn')(conn)
    params: list = []
    in_range = _dep('in_range_sql')('ev_date', start, end, params)
    paid_sql, paid_params = _dep('paid_status_sql')()
    row = c.execute(
        f"SELECT COALESCE(SUM(ev_amount), 0) "
        f"FROM ({_dep('payment_events_sql')(simple_extra=' AND is_archived = 1 AND current_stage = ? AND ' + paid_sql)}) "
        f"WHERE {in_range}",
        [_dep('done_stage')()] + paid_params + params
    ).fetchone()
    if close:
        c.close()
    return round(row[0], 2)


def metric_completed_count(start=None, end=None, conn=None) -> int:
    """完成单数（统一口径）。口径同 metric_realized_income，COUNT。含退单：否。"""
    c, close = _dep('metric_conn')(conn)
    params: list = []
    in_range = _dep('in_range_sql')('scheduled_end', start, end, params)
    row = c.execute(
        f"SELECT COUNT(1) FROM orders WHERE is_archived = 1 AND {_dep('alive_where')()} "
        f"AND current_stage = ? AND {in_range}",
        [_dep('done_stage')()] + params
    ).fetchone()
    if close:
        c.close()
    return row[0]


def metric_expected_income(start=None, end=None, conn=None) -> float:
    """预计收入（Spec 26 D6 后半：待收口径）。
    过滤：is_archived=0 且 非终态 且 排期与 [start,end] 有交集；
    金额：simple 活跃单贡献 actual_received（净额，等价原口径）；
    installment 活跃单贡献 actual_received − Σ已到账（相关子查询，下限 0）。
    含退单：否。
    """
    c, close = _dep('metric_conn')(conn)
    params: list = []
    overlap = _dep('sched_overlap_sql')(start, end, params)
    terminal = tuple(_dep('terminal_stages')())
    row = c.execute(
        f"SELECT COALESCE(SUM(CASE WHEN COALESCE(payment_mode, 'simple') = 'installment' "
        f"THEN MAX(actual_received - COALESCE((SELECT SUM(amount) FROM order_payments "
        f"WHERE order_id = orders.id), 0), 0) ELSE actual_received END), 0) "
        f"FROM orders WHERE is_archived = 0 "
        f"AND {_dep('alive_where')()} "
        f"AND current_stage NOT IN ({','.join('?' * len(terminal))}) AND {overlap}",
        list(terminal) + params
    ).fetchone()
    if close:
        c.close()
    return round(row[0], 2)


def metric_overdue_orders(conn=None) -> list:
    """逾期订单明细（全时间口径）。过滤见 _overdue_where；与 metric_overdue_count 同一 WHERE。"""
    c, close = _dep('metric_conn')(conn)
    where, params = _dep('overdue_where')('o')
    rows = c.execute(
        f"""SELECT o.*, c.name as customer_name
           FROM orders o
           LEFT JOIN customers c ON o.customer_id = c.id
           WHERE {where}
           ORDER BY o.scheduled_end ASC""",
        params
    ).fetchall()
    result = _dep('apply_days_remaining')([dict(r) for r in rows])
    if close:
        c.close()
    return result


def metric_overdue_count(conn=None) -> int:
    """逾期数（全时间口径）。与 metric_overdue_orders 同一 WHERE（卡片数=明细行数）。"""
    c, close = _dep('metric_conn')(conn)
    where, params = _dep('overdue_where')()
    row = c.execute(f"SELECT COUNT(1) FROM orders WHERE {where}", params).fetchone()
    if close:
        c.close()
    return row[0]


def metric_type_distribution(conn=None, year: int = None, month: int = None) -> list:
    """品类分布（P20-F17：已完成订单 is_archived=1 且 commission_type 非空，看售出结果）。
    每品类：cnt 单数 / gross=SUM(income) 应收（毛）/ net=SUM(actual_received) 实收（净）。

    Spec 42 D2（A4 统计侧止血）：限定 `current_stage = <done>`——历史误归档的退单
    单（is_archived=1 但阶段为 cancelled）不计入售出结果。

    year/month: 可选筛选，按排期月份（scheduled_start）过滤；未排期单不计入统计。

    Spec 35 D1/D3：返回项附 label 供显示，commission_type 原值保留供配色查找
    （COMMISSION_COLORS 的键是 code）；choice_items 无对应行的值原样直通。
    """
    c, close = _dep('metric_conn')(conn)
    where_parts = ["is_archived = 1", "commission_type IS NOT NULL", "commission_type != ''",
                   "current_stage = ?",
                   _dep('alive_where')()]  # Spec 58：回收站订单不计入售出结果
    params = [_dep('done_stage')()]
    if year is not None:
        where_parts.append("strftime('%Y', scheduled_start) = ?")
        params.append(str(year))
    if month is not None:
        where_parts.append("strftime('%m', scheduled_start) = ?")
        params.append(str(month).zfill(2))
    where_clause = ' AND '.join(where_parts)
    rows = c.execute(f"""
        SELECT commission_type, COUNT(1) as cnt,
               COALESCE(SUM(income), 0) as gross,
               COALESCE(SUM(actual_received), 0) as net
        FROM orders
        WHERE {where_clause}
        GROUP BY commission_type
        ORDER BY cnt DESC
    """, params).fetchall()
    if close:
        c.close()
    label_map = {r['code']: r['label'] for r in _dep('choice_rows')('commission_type')}
    result = []
    for r in rows:
        item = dict(r)
        item['label'] = label_map.get(item['commission_type'], item['commission_type'])
        result.append(item)
    return result


# ═══════════════════════════════════════════════════════════
# 页面层聚合出口（卡 222 / 阶段 1 原样迁入）
# 规则逻辑零改动；仅：date.today() → _today()，db helper → _dep('x')(...)，
# 并在入口处经 caliber() 校验所用口径已登记（防口径漂移）。
# ═══════════════════════════════════════════════════════════

def get_dashboard_stats(start_date: str = None, end_date: str = None, preset: str = 'month') -> dict:
    """仪表盘统计 — P13a 口径重定义。

    Args:
        start_date: 统计起始日期 (YYYY-MM-DD)，默认本月1号
        end_date:   统计截止日期 (YYYY-MM-DD)，默认今天
        preset:     month/quarter/year/all/custom，决定环比的上一周期

    口径（P13a 定义，P19-F3 起全部改调统计口径字典，见上方专区 docstring）：
        active_count:    metric_active_count（活跃非终态，排期交集）
        income:          metric_realized_income（归档+终态完成，scheduled_end 归属，净额）
        overdue_count:   metric_overdue_count（活跃非终态 + scheduled_end<today，与明细同源）
        completed_count: metric_completed_count（同 realized，COUNT）
        expected_income: metric_expected_income（活跃非终态，排期交集，净额）
    """
    # Spec 47 口径契约守卫：本卡片五口径必须已登记于 CALIBER（缺失即漂移，运行期暴露）
    for _k in ('active', 'realized', 'completed', 'expected', 'overdue'):
        caliber(_k)

    today_d = _today()

    if preset == 'all':
        rs = re = None
    else:
        # P19-F6：非法日期兜底默认范围（路由层已拦 400，此处双层防护）
        # 期末修正：预设范围 end 默认到期末（月末/季末/年末），非今天
        rs = _dep('safe_iso')(start_date) if start_date else today_d.replace(day=1)
        re = _dep('safe_iso')(end_date) if end_date else _dep('period_end_date')(preset, today_d)
        if start_date and rs is None:
            rs = today_d.replace(day=1)
        if end_date and re is None:
            re = _dep('period_end_date')(preset, today_d)

    conn = _dep('get_db')()
    cur = {
        'active': metric_active_count(rs, re, conn),
        'income': metric_realized_income(rs, re, conn),
        'completed': metric_completed_count(rs, re, conn),
        'expected': metric_expected_income(rs, re, conn),
    }

    # 逾期：全部时间口径，不随范围变化，无环比（与逾期明细同源）
    overdue = metric_overdue_count(conn)

    # 环比：仅 month/quarter/year 预设，上一同类周期（同长度平移）
    prev = None
    if preset in _dep('preset_shift'):
        months, _ = _dep('preset_shift')[preset]
        prs, pre_ = _dep('shift_months')(rs, months), _dep('shift_months')(re, months)
        prev = {
            'active': metric_active_count(prs, pre_, conn),
            'income': metric_realized_income(prs, pre_, conn),
            'completed': metric_completed_count(prs, pre_, conn),
            'expected': metric_expected_income(prs, pre_, conn),
        }

    conn.close()

    has_compare = prev is not None
    return {
        'active_count': cur['active'],
        'active_change': _dep('pct_change')(cur['active'], prev['active']) if has_compare else None,
        'income': round(cur['income'], 2),
        'income_change': _dep('pct_change')(cur['income'], prev['income']) if has_compare else None,
        'overdue_count': overdue,
        'completed_count': cur['completed'],
        'completed_change': _dep('pct_change')(cur['completed'], prev['completed']) if has_compare else None,
        'expected_income': round(cur['expected'], 2),
        'expected_change': _dep('pct_change')(cur['expected'], prev['expected']) if has_compare else None,
        'has_compare': has_compare,
        'compare_label': _dep('preset_shift').get(preset, ('', ''))[1],
        'range_label': _dep('preset_label').get(preset, '本月'),
        'range_start': rs.isoformat() if rs else None,
        'range_end': re.isoformat() if re else None,
        'preset': preset,
        'is_custom_range': preset == 'custom',
    }


def get_stats_detail(metric: str, start_date: str = None, end_date: str = None, year: int = None, month: int = None) -> dict:
    """统计卡明细（小票弹窗数据源）。统一口径：所有收入/完成统计按 scheduled_end 归属。

    主页小票（与 get_dashboard_stats 同源）：
        active     — is_archived=0 + 非终态 + 排期与范围有交集（date_expr=scheduled_start）
        expected   — 同 active；金额待收口径（Spec 26 D6 后半，与
                     metric_expected_income 同源：simple=净额；installment=
                     净额−Σ已到账下限 0）；附 net_amount（应收净额）/
                     received_amount（已到账）/payment_mode 三列供小票按单展示
        income     — 收款事件流（Spec 26，与 metric_realized_income 同源成对）：
                      simple=已归档完成单虚拟事件；installment=每笔收款一行
                      （附 payment_mode 供小票按笔标记分期，task-110）
        completed  — 同改造前 income 口径（工作口径，Spec 26 明确不动）
        overdue    — 活跃 + 非终态 + scheduled_end<today（与 _overdue_where 同源，全时间口径）
    图表小票（与 get_monthly_income_stats / get_monthly_projected_stats 同源）：
        monthly_income    — 指定年月的已到账明细（事件流，同月度收入图口径；
                            附 payment_mode 供小票按笔标记分期）
        monthly_projected — 指定年月的进行中订单预计净额明细

    参数：metric + 范围（主页 active/income/overdue/completed/expected 用 start_date/end_date；图表 monthly_income/monthly_projected 用 year/month）。
    返回 {'items': [{id, date, project_name, amount}], 'total': 金额合计, 'count': 单数}
    （expected 与事件流 metric 的 items 附 payment_mode 等扩展键；total 恒为 amount 列合计）。
    """
    # Spec 47 口径契约守卫：小票分支所用口径必须已登记于 CALIBER
    if metric in METRIC_TO_CALIBER:
        caliber(METRIC_TO_CALIBER[metric])

    stage_done = _dep('done_stage')()  # P19-F2
    stage_cancelled = _dep('refund_stage')()
    today_d = _today()
    today = today_d.isoformat()

    conn = _dep('get_db')()
    where, date_expr, amount_expr, params = '', '', 'actual_received', []
    from_expr = 'orders'  # Spec 26：income/monthly_income 分支改事件流子查询
    extra_cols = ''  # Spec 26 task-110：分支扩展列（expected 三数 / 事件流 mode）
    order = 'date ASC'

    if metric in ('active', 'expected'):
        # 排期与范围有交集 且 未归档 且 阶段∉{完成,退单}
        conds = ["is_archived = 0", "current_stage NOT IN (?, ?)"]
        params = [stage_done, stage_cancelled]
        if start_date:
            conds.append("(scheduled_end >= ? OR scheduled_end IS NULL)")
            params.append(start_date)
        if end_date:
            conds.append("scheduled_start <= ?")
            params.append(end_date)
        where = ' AND '.join(conds)
        date_expr = "COALESCE(scheduled_start, substr(updated_at, 1, 10))"
        if metric == 'expected':
            # Spec 26 D6 后半（task-110 收口）：待收口径，与 metric_expected_income
            # 同一表达式（卡片数=小票 total 同源）；三数列供小票按单展示
            amount_expr = ("CASE WHEN COALESCE(payment_mode, 'simple') = 'installment' "
                           "THEN MAX(actual_received - COALESCE((SELECT SUM(amount) FROM order_payments "
                           "WHERE order_id = orders.id), 0), 0) ELSE actual_received END")
            extra_cols = (", COALESCE(actual_received, 0) AS net_amount"
                          ", COALESCE((SELECT SUM(amount) FROM order_payments "
                          "WHERE order_id = orders.id), 0) AS received_amount"
                          ", COALESCE(payment_mode, 'simple') AS payment_mode")
    elif metric == 'income':
        # 本期到账明细（事件流，Spec 26，与 metric_realized_income 同源成对）：
        # simple=已归档完成单虚拟事件（Spec 94 起补 settled，与卡片口径一致）；installment=每笔收款一行
        paid_sql, paid_params = _dep('paid_status_sql')()
        conds = ["ev_date IS NOT NULL"]
        params = [stage_done] + paid_params
        if start_date:
            conds.append("ev_date >= ?")
            params.append(start_date)
        if end_date:
            end_d = _dep('safe_iso')(end_date)  # P19-F6 容错：非法日期跳过上限
            if end_d:
                re_next = (end_d + timedelta(days=1)).isoformat()
                conds.append("ev_date < ?")
                params.append(re_next)
        where = ' AND '.join(conds)
        date_expr = "ev_date"
        amount_expr = 'ev_amount'
        from_expr = f"({_dep('payment_events_sql')(simple_extra=' AND is_archived = 1 AND current_stage = ? AND ' + paid_sql, with_order_info=True)})"
        extra_cols = ', ev_mode AS payment_mode'  # task-110：小票按笔标记分期
    elif metric == 'completed':
        # 完成单数明细（工作口径，Spec 26 明确不动）：已归档+完成单按 scheduled_end 落范围
        conds = ["is_archived = 1", "scheduled_end IS NOT NULL", "current_stage = ?"]
        params = [stage_done]
        if start_date:
            conds.append("scheduled_end >= ?")
            params.append(start_date)
        if end_date:
            end_d = _dep('safe_iso')(end_date)  # P19-F6 容错：非法日期跳过上限
            if end_d:
                re_next = (end_d + timedelta(days=1)).isoformat()
                conds.append("scheduled_end < ?")
                params.append(re_next)
        where = ' AND '.join(conds)
        date_expr = "scheduled_end"
    elif metric == 'overdue':
        # 与逾期卡片/明细同源（P19-F3 口径字典 _overdue_where）：活跃 + 非终态 + scheduled_end<today
        where, params = _dep('overdue_where')()
        date_expr = "scheduled_end"
    elif metric == 'monthly_income':
        # 图表小票：指定年月的已到账明细（事件流，Spec 26，与月度收入图同源）
        paid_sql, paid_params = _dep('paid_status_sql')()
        month_str = month or str(today_d.month)
        m = int(month_str) if str(month_str).isdigit() else today_d.month
        y = year or today_d.year
        m_start = date(y, m, 1).isoformat()
        m_end = date(y + (1 if m == 12 else 0), (m % 12) + 1, 1).isoformat()
        where = "ev_date IS NOT NULL AND ev_date >= ? AND ev_date < ?"
        params = paid_params + [m_start, m_end]  # 子查询内 IN (?) 占位符先出现，月界在后
        date_expr = "ev_date"
        amount_expr = 'ev_amount'
        from_expr = f"({_dep('payment_events_sql')(simple_extra=f' AND {paid_sql}', with_order_info=True)})"
        extra_cols = ', ev_mode AS payment_mode'  # task-110：小票按笔标记分期
    elif metric == 'monthly_projected':
        # 图表小票：指定月份的进行中订单预计收入明细（Spec 94 起扣已到账，与图同口径）
        month_str = month or str(today_d.month)
        m = int(month_str) if str(month_str).isdigit() else today_d.month
        y = year or today_d.year
        m_start = date(y, m, 1).isoformat()
        m_end = date(y + (1 if m == 12 else 0), (m % 12) + 1, 1).isoformat()
        where = f"scheduled_end >= ? AND scheduled_end < ? AND is_archived = 0 AND current_stage NOT IN (?, ?)"
        params = [m_start, m_end, stage_done, stage_cancelled]
        date_expr = "scheduled_end"
        amount_expr = ("CASE WHEN COALESCE(payment_mode, 'simple') = 'installment' "
                       "THEN MAX(actual_received - COALESCE((SELECT SUM(amount) FROM order_payments "
                       "WHERE order_id = orders.id), 0), 0) ELSE actual_received END")
    else:
        conn.close()
        return {'items': [], 'total': 0, 'count': 0}

    rows = conn.execute(
        f"""SELECT id, project_name,
                   {date_expr} AS date,
                   COALESCE({amount_expr}, 0) AS amount{extra_cols}
            FROM {from_expr} WHERE {where}
            ORDER BY {order}, id ASC""",
        params
    ).fetchall()
    conn.close()

    items = [dict(r) for r in rows]
    return {
        'items': items,
        'total': round(sum(i['amount'] for i in items), 2),
        'count': len(items),
    }


def get_commission_type_distribution(year: int = None, month: int = None) -> list[dict]:
    """品类分布 — P19-F3 起改调口径字典 metric_type_distribution（cnt/gross 应收毛/net 实收净）
    支持按 year/month 筛选排期月份"""
    caliber('type_distribution')
    return metric_type_distribution(year=year, month=month)


def get_available_years() -> list[int]:
    """P20-F19：获取年度选择器范围 = 数据年份 ∪ [最早年, max(当年, 最早年+2)]。
    确保即使数据集中在单一年份，用户也能查看邻近年度（空数据时显示 0）。
    """
    conn = _dep('get_db')()
    # Spec 58：回收站订单的收款不计入年份范围。老库（无 deleted_at 列）时
    # `alive_where` 退化为恒真 `1=1`，对应子句同步退化为恒真，保持 SQL 合法。
    alive = _dep('alive_where')()
    pay_not_deleted = ('1=1' if alive == '1=1' else
                       'order_id NOT IN (SELECT id FROM orders WHERE deleted_at IS NOT NULL)')
    rows = conn.execute(
        f"SELECT DISTINCT CAST(strftime('%Y', created_at) AS INTEGER) as y FROM orders "
        f"WHERE {alive} "
        f"UNION SELECT DISTINCT CAST(strftime('%Y', completed_at) AS INTEGER) FROM orders "
        f"WHERE completed_at IS NOT NULL AND {alive} "
        f"UNION SELECT DISTINCT CAST(strftime('%Y', scheduled_end) AS INTEGER) FROM orders "
        f"WHERE scheduled_end IS NOT NULL AND {alive} "
        "UNION SELECT DISTINCT CAST(strftime('%Y', paid_at) AS INTEGER) FROM order_payments "
        f"WHERE paid_at IS NOT NULL AND {pay_not_deleted} "
        "ORDER BY y DESC"
    ).fetchall()
    conn.close()
    data_years = [r[0] for r in rows if r[0]]
    if not data_years:
        return [_today().year]
    today = _today().year
    earliest = min(data_years)
    latest = max(data_years)
    upper = max(today, earliest + 2, latest)
    full_range = list(range(earliest, upper + 1))
    full_range.sort(reverse=True)
    return full_range


def get_monthly_income_stats(year: int = None, months: int = 12) -> list[dict]:
    """月度收入统计（已到账口径，Spec 26）——
    simple=已结算单虚拟事件按排期月；installment=每笔收款按到账月，不以整单结算为前提。
    """
    caliber('realized')
    if year is None:
        year = _today().year
    conn = _dep('get_db')()
    rows = _dep('payment_events_monthly_rows')(conn, year)
    result = _dep('fill_monthly_result')(rows, months, 'income')
    conn.close()
    return result


def get_monthly_projected_income(year: int = None, months: int = 12) -> list[dict]:
    """每月预计收入 — 单次 GROUP BY 查询（动态阶段名）。

    Spec 94：金额口径统一为「待收 = 净额 − 已到账（下限 0）」，与
    metric_expected_income 同表达式——installment 单扣 Σ已到账，simple 单取净额。
    """
    caliber('expected')
    if year is None:
        year = _today().year
    stage_done = _dep('done_stage')()  # P19-F2
    stage_cancelled = _dep('refund_stage')()
    conn = _dep('get_db')()
    rows = conn.execute(
        f"""SELECT CAST(strftime('%m', scheduled_end) AS INTEGER) as m,
                  COALESCE(SUM(CASE WHEN COALESCE(payment_mode, 'simple') = 'installment'
                               THEN MAX(actual_received - COALESCE((SELECT SUM(amount) FROM order_payments
                                        WHERE order_id = orders.id), 0), 0)
                               ELSE actual_received END), 0) as total
           FROM orders
           WHERE scheduled_end >= ? AND scheduled_end < ?
             AND is_archived = 0 AND current_stage NOT IN (?, ?)
             AND {_dep('alive_where')()}
           GROUP BY m ORDER BY m""",
        (f"{year}-01-01", f"{year+1}-01-01", stage_done, stage_cancelled)
    ).fetchall()
    result = _dep('fill_monthly_result')(rows, months, 'projected')
    conn.close()
    return result


# ═══════════════════════════════════════════════════════════
# Spec 51（卡 235 / R05）：工时统计 + 工作日换算
# 口径见 CALIBER['work_hours']：完成单 + work_hours>0 + 未排除，归属 completed_at 年月。
# 与既有时薪（CALIBER['hourly_rate']，归属 scheduled_end）**过滤同源、仅归属列不同**。
# ═══════════════════════════════════════════════════════════

def _workday_hours():
    """取「每工作日工时」设置（延迟求值，兼容测试 monkeypatch）。

    返回 float 或 None（设置缺失 / 非数字 / ≤0 —— 非法设置显式可见，不静默降级为默认值）。
    """
    return _dep('workday_hours_fn')()


def _round1(value) -> float:
    """工时 / 工作日量化入口（保留 1 位，ROUND_HALF_UP）—— 与 A05 `quantize2` 同思路。

    `round(x, 1)` 是二进制浮点 + **银行家舍入**：`round(1.25, 1) == 1.2`，
    与用户预期的「四舍五入」1.3 不符（1.25 恰可精确表示，故非表示误差而是舍入模式差异）。
    本 spec 的工时 / 工作日属**新增**数值代码，统一经 `Decimal(str(value))` + `ROUND_HALF_UP`，
    出口仍为 float。既有 `round(x, 2)` 金额出口依 A05 约定**不替换**。
    """
    return float(Decimal(str(value)).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP))


def _to_workdays(hours) -> float | None:
    """工时 → 工作日数（保留 1 位）；设置非法或工时为 0 → None（前端显 —）。"""
    wd = _workday_hours()
    if not wd or wd <= 0 or not hours:
        return None
    return _round1(hours / wd)


def metric_work_hours(year: int = None, conn=None) -> dict:
    """年度工时总计 + 工作日换算（R05）。

    返回 {total_hours, workdays, order_count, avg_hours, estimated_total, bias}：
        total_hours     实际工时合计（小时，1 位小数）
        workdays        折算工作日数 = total_hours ÷ workday_hours；设置非法时 None
        order_count     计入单数
        avg_hours       单均工时；无单时 None
        estimated_total 预估工时合计
        bias            平均预估偏差 (work_hours−estimated_hours)/estimated_hours（沿用既有算法）
    """
    caliber('work_hours')
    if year is None:
        year = _today().year
    c, close = _dep('metric_conn')(conn)
    cond, params = _dep('hourly_where')()
    rng = [f"{year}-01-01", f"{year+1}-01-01"]
    row = c.execute(
        f"""SELECT COALESCE(SUM(work_hours), 0) as hrs,
                   COALESCE(SUM(estimated_hours), 0) as est,
                   COUNT(1) as cnt
            FROM orders
            WHERE {cond} AND {_dep('alive_where')()} AND completed_at IS NOT NULL
              AND completed_at >= ? AND completed_at < ?""",
        list(params) + rng
    ).fetchone()
    bias_row = c.execute(
        f"""SELECT AVG((work_hours - estimated_hours) * 1.0 / estimated_hours) as bias
            FROM orders
            WHERE {cond} AND {_dep('alive_where')()} AND estimated_hours > 0
              AND completed_at IS NOT NULL
              AND completed_at >= ? AND completed_at < ?""",
        list(params) + rng
    ).fetchone()
    if close:
        c.close()
    hrs, est, cnt = row['hrs'], row['est'], row['cnt']
    return {
        'total_hours': _round1(hrs),
        'workdays': _to_workdays(hrs),
        'order_count': cnt,
        'avg_hours': _round1(hrs / cnt) if cnt else None,
        'estimated_total': _round1(est),
        'bias': round(bias_row['bias'], 4) if bias_row['bias'] is not None else None,
    }


def metric_monthly_work_hours(year: int = None, conn=None) -> list[dict]:
    """月度工时 / 工作日趋势（12 项齐全）。

    工时为**累计量**，故缺月补 0（与既有时薪趋势的空月 rate=None 断开折线的处理不同：
    时薪是比率，无单月无意义；工时是总量，无单月确为 0）。
    返回 [{month, hours, workdays, count}]。
    """
    caliber('work_hours')
    if year is None:
        year = _today().year
    c, close = _dep('metric_conn')(conn)
    cond, params = _dep('hourly_where')()
    rows = c.execute(
        f"""SELECT CAST(strftime('%m', completed_at) AS INTEGER) as m,
                   COALESCE(SUM(work_hours), 0) as hrs,
                   COUNT(1) as cnt
            FROM orders
            WHERE {cond} AND {_dep('alive_where')()} AND completed_at IS NOT NULL
              AND completed_at >= ? AND completed_at < ?
            GROUP BY m ORDER BY m""",
        list(params) + [f"{year}-01-01", f"{year+1}-01-01"]
    ).fetchall()
    if close:
        c.close()
    row_map = {r['m']: r for r in rows}
    result = []
    for m in range(1, 13):
        r = row_map.get(m)
        hrs = r['hrs'] if r else 0
        result.append({
            'month': f"{m}月",
            'hours': _round1(hrs),
            'workdays': _to_workdays(hrs) if r else 0,
            'count': r['cnt'] if r else 0,
        })
    return result


def get_cumulative_annual_income(year: int = None) -> list[dict]:
    """当年收入累进（已到账口径，Spec 26）——事件流逐月累加（口径同月度收入图）"""
    caliber('realized')
    if year is None:
        year = _today().year
    conn = _dep('get_db')()
    rows = _dep('payment_events_monthly_rows')(conn, year)
    cumulative = 0.0
    result = []
    row_map = {r[0]: r[1] for r in rows}
    for m in range(1, 13):
        monthly = round(row_map.get(m, 0), 2)
        cumulative += monthly
        result.append({'month': f"{m}月", 'cumulative': cumulative, 'monthly': monthly})
    conn.close()
    return result
