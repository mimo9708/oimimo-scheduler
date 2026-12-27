# -*- coding: utf-8 -*-
"""收款状态服务（Spec 46 / A03-2）：统一收款状态重判与收齐自动结算唯一事实源。

本模块为**纯逻辑**：不 import db、不碰 settings 表；只读依赖（订单读取 / 订单写入 /
已收金额 / 枚举归一 / 金额容差）由 db.py import 时经 `init()` 注册（服务定位器模式），
保证依赖单向 db → services。

Spec 48 费用调整系统接入触点 f（recalc_payment_state_fee_adjustment）时，在本模块内
补充实现，db.py 不再承载任何收款状态判定逻辑。
"""
from __future__ import annotations

# 依赖注册表：db import 时由 payment.init(...) 填充。
# 设计约束：services 不 import db（否则与 db 的转发形成环），故用注册表反转依赖。
_DEPS: dict = {}

# Spec 41 D2/D5：自动结算的免改写状态集合 —— 已结算（幂等，不重复写）+
# 免收 waived（人工豁免），均不由流水自动改写。
# Spec 90：欠款 debt 已从枚举删除（不再是可选状态），集合同步去 debt。
# 纯常量（无 db 依赖），随服务迁移为单一事实源。
NO_AUTO_SETTLE_STATUSES = frozenset({'settled', 'waived'})


def init(*, get_order, update_order, get_received_amount, enum_code_or_raw, payment_epsilon,
         recalc_order_financials) -> None:
    """注册只读依赖（db.py import 时调用一次；重复调用幂等）。

    payment_epsilon 经注入传入（值取自 db.PAYMENT_EPSILON），避免服务内复制常量导致漂移。
    recalc_order_financials（Spec 48 阶段 2）：触点 f 的金额重算能力，实现留在 db 侧
    （依赖 `_calc_financials` 唯一公式入口），经注册反转依赖以维持 services 不 import db。
    """
    _DEPS['get_order'] = get_order
    _DEPS['update_order'] = update_order
    _DEPS['get_received_amount'] = get_received_amount
    _DEPS['enum_code_or_raw'] = enum_code_or_raw
    _DEPS['payment_epsilon'] = payment_epsilon
    _DEPS['recalc_order_financials'] = recalc_order_financials


def _dep(name: str):
    if not _DEPS:
        raise RuntimeError('services.payment 未初始化：须经 db import 注册依赖')
    return _DEPS[name]


def settle_if_received_full(order: dict, received: float, conn) -> bool:
    """收齐自动结算（spec §3.4 状态机）：Σ笔 ≥ actual_received−ε 且当前'未收款'
    → 经 update_order 置'已结算'（payment_status ∈ _DDL_TRIGGER_FIELDS，内部走
    _auto_calc_ddl_status 唯一归档入口 + recalc_customer_stats，不重复算客户）。
    他态不自动改写 —— 只进不退（D4）。order 为写流水前读取的订单快照
    （payment_status 判定用旧值）。返回是否触发了结算。
    """
    target = float(order.get('actual_received') or 0)
    # Spec 41 A5：原判据仅认 'unpaid'，导致 deposit_paid 单收齐也不结算、不归档
    # （现网实证 #353：收齐 1100 仍 unpaid）。改为「实收 ≥ 应收净额 − ε 且当前不属于
    # 免改写状态」（D2 口径统一 + D5 人工状态不参与）。
    if (_dep('enum_code_or_raw')('payment', order.get('payment_status'))
            not in NO_AUTO_SETTLE_STATUSES
            and received >= target - _dep('payment_epsilon')):
        _dep('update_order')(order['id'], {'payment_status': 'settled'},
                             conn=conn, _auto_settle=True)
        return True
    return False


def complete_receipt_plan(order: dict, received: float) -> dict:
    """看板完成「同时已收款」动作规划（Spec 49 / D10）。

    勾选「已完成同时已收款」后的收款动作决策（纯函数，不碰 IO）：

    - `payment_status` 已为 settled            → `{'action': 'none'}`（幂等，无需动作）
    - 分期单且 (净额 − 已到账) > ε            → `{'action': 'payment', 'amount': 差额}`
      （调用方经 `db.add_payment` 生成差额流水；A5 收齐自动结算在 add_payment 内触发，
      尊重 `NO_AUTO_SETTLE_STATUSES` 人工态免改写）
    - 其余（整单 / 分期已收齐 / 0 元单）       → `{'action': 'settle'}`（调用方直接置态，
      不生成流水：整单依 Spec 26 决策 4 手动管理；已收齐依 D11 真实流水已在；0 元单 INV-4 豁免）

    Args:
        order: 订单行（dict/Row；读 payment_status / payment_mode / actual_received）。
        received: 已到账合计（Σ笔）。

    Returns:
        `{'action': 'payment'|'settle'|'none', 'amount': float}`。
    """
    status = _dep('enum_code_or_raw')('payment', order.get('payment_status'))
    if status == 'settled':
        return {'action': 'none', 'amount': 0.0}
    if (order.get('payment_mode') or 'simple') == 'installment':
        net = float(order.get('actual_received') or 0)
        remaining = round(net - float(received or 0), 2)
        if remaining > _dep('payment_epsilon'):
            return {'action': 'payment', 'amount': remaining}
    return {'action': 'settle', 'amount': 0.0}


def recalc_payment_state_fee_adjustment(order_id: int, conn) -> bool:
    """触点 f（费用调整明细增 / 改 / 删）—— Spec 41 预留，**Spec 48 阶段 2 接入实现**。

    两步（顺序不可交换）：
    ① 重算订单金额 —— 经注入的 `recalc_order_financials`（db 侧，走 `_calc_financials`
       唯一公式入口并自动注入本单 executed 调整）重写应报总额 / 手续费 / 应收净额；
    ② 重判收款状态 —— 调 `recalc_payment_state`，**以真实流水为据**（D11），
       因净额变化可能改变收齐判定。

    Args:
        order_id: 订单 ID。
        conn: 事务连接（调用方已在事务内）。

    Returns:
        **金额重算是否成功**（订单不存在 → False 且不重判）。第二步重判的
        「是否发生状态写入」**不作为本函数返回值** —— 无需改写是幂等成功态，
        与失败混同会误导调用方（Spec 48 阶段 2 实证：无变化时曾被误报 False）。
    """
    if not _dep('recalc_order_financials')(order_id, conn):
        return False
    recalc_payment_state(order_id, conn)
    return True


def recalc_payment_state(order_id: int, conn) -> bool:
    """统一收款状态重判（Spec 41 D17 唯一实现，卡 202 落地、卡 203 接入 6 触点）。

    以真实流水为据（D11）：按 Σ笔 与应收净额的关系重判 `payment_status`，
    写入经 `update_order` 唯一入口（复用 DDL/归档/客户统计管线）。

    规则：
      - 人工状态 `waived`（免收）不参与自动改写（D5）；`debt`（欠款）已按 Spec 90 删除
      - **0 元终态单结清**（Spec 43 卡 210）：净额 ≤ ε 且已归档/已完成 → `settled`
      - Σ笔 ≥ 净额 − ε → `settled`；Σ笔 = 0 → `unpaid`；其余 → `deposit_paid`
      - 目标与当前相同则不写（幂等，天然避免与 update_order 触点递归）
      - 触点 f（费用调整增改删）在 Spec 48 接入，本函数为预留调用位

    Args:
        order_id: 订单 ID。
        conn: 复用事务连接；为 None 时由 update_order 自开事务。

    Returns:
        是否发生了状态写入。
    """
    order = _dep('get_order')(order_id, conn=conn)
    if not order:
        return False
    status = _dep('enum_code_or_raw')('payment', order.get('payment_status'))
    if status == 'waived':
        return False

    # Spec 43 卡 210：0 元终态单结清 —— 数据重算层的历史错账修复。
    # 老库存在「0 元 + 已归档，但 payment_status 仍为 unpaid」的脏数据：
    # 1.4.x 对拍素材库的 #186 即此例（Spec 41 曾在现网手工置为已结算，但未算法化）。
    # 若不由重算层修掉，准入校验会按 INV-6 拒绝换入 → 老版本用户**永久无法升级**。
    # 判据只对「已归档 + 无应收」成立（净额 ≤ ε 且 is_archived=1）→ 收敛为 settled。
    # 刻意**不**覆盖「未归档的 0 元终态单」：INV-6 仅对归档单生效（不会阻断升级），
    # 且经 update_order 置 settled 会触发自动归档（改写 is_archived/completed_at），
    # 与 D13「数据库只加不改」相悖——非必要不动未归档数据。进行中的 0 元单更绝不误结清。
    if (int(order.get('is_archived') or 0) == 1
            and float(order.get('actual_received') or 0) <= _dep('payment_epsilon')):
        if status == 'settled':
            return False
        ok, _err = _dep('update_order')(order_id, {'payment_status': 'settled'},
                                        conn=conn, _auto_settle=True)
        return bool(ok)

    # 卡 204 副本实测修正：流水判据只对分期单成立（Spec 26 决策 4——整单不产生流水，
    # 收款状态手动管理）。整单一律不重判，否则全量重算会把无流水的
    # settled / deposit_paid 整单错翻为 unpaid（副本实证 59 单）。
    if (order.get('payment_mode') or 'simple') != 'installment':
        return False
    received = _dep('get_received_amount')(order_id, conn=conn)
    net = float(order.get('actual_received') or 0)
    if received >= net - _dep('payment_epsilon'):
        target = 'settled'
    elif received <= 0:
        target = 'unpaid'
    else:
        target = 'deposit_paid'
    if status == target:
        return False
    ok, _err = _dep('update_order')(order_id, {'payment_status': target},
                                    conn=conn, _auto_settle=True)
    return bool(ok)
