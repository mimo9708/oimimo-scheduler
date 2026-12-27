# -*- coding: utf-8 -*-
"""金额计算服务（Spec 45 / A03-1）：订单金额公式唯一事实源。

本模块为**纯计算**：不 import db、不开连接、不碰 settings 表；
三个只读依赖（来源 code 归一 / 平台来源 code 集合 / 来源默认费率）由 db.py
import 时经 `init()` 注册（服务定位器模式），保证依赖单向 db → services。

Spec 48 费用调整系统扩展公式（应报总额 = 实收 + 费用调整净额）时，
在本模块内新增函数，db.py 不再承载任何金额公式。
"""
from __future__ import annotations

from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP

# 依赖注册表：db import 时由 finance.init(...) 填充。
# 设计约束：services 不 import db（否则与 db 的转发形成环），故用注册表反转依赖。
_DEPS: dict = {}

# ── Spec 57（R10 平台手续费规则引擎）────────────────────────────────
# 计费基数：gross = 应报总额（买家付的总额，Spec 57 之前的唯一口径）；
#           net   = 到手额（扣费后画师实收）—— 米画师实测口径。
# 取整规则：cent2      = 保留两位小数（Spec 57 之前的唯一口径）；
#           floor_yuan = 向下取整到整元；round_yuan = 四舍五入到整元。
FEE_BASE_GROSS = 'gross'
FEE_BASE_NET = 'net'
FEE_BASE_TIER = 'tier'          # Spec 82：阶梯（画加 2026-08-29 新规）
FEE_ROUNDING_CENT2 = 'cent2'
FEE_ROUNDING_FLOOR_YUAN = 'floor_yuan'
FEE_ROUNDING_ROUND_YUAN = 'round_yuan'
DEFAULT_FEE_RULE = (FEE_BASE_GROSS, FEE_ROUNDING_CENT2)


def init(*, resolve_choice_code, get_platform_source_codes, get_default_fee_for_source,
         get_fee_rule_for_source=None, get_fee_tier_for_source=None) -> None:
    """注册只读依赖（db.py import 时调用一次；重复调用幂等）。

    Spec 57：`get_fee_rule_for_source` 可缺省——未注册时规则一律取 `DEFAULT_FEE_RULE`
    （gross + cent2），即退化为 Spec 57 之前的行为，保证旧调用路径零影响。
    """
    _DEPS['resolve_choice_code'] = resolve_choice_code
    _DEPS['get_platform_source_codes'] = get_platform_source_codes
    _DEPS['get_default_fee_for_source'] = get_default_fee_for_source
    if get_fee_rule_for_source is not None:
        _DEPS['get_fee_rule_for_source'] = get_fee_rule_for_source
    if get_fee_tier_for_source is not None:
        _DEPS['get_fee_tier_for_source'] = get_fee_tier_for_source


def _fee_tier_for(source):
    """Spec 82：取来源的阶梯参数（dict / None）；任何异常 → None（回落普通口径）。"""
    fn = _DEPS.get('get_fee_tier_for_source')
    if fn is None:
        return None
    try:
        t = fn(source)
    except Exception:
        return None
    return t if isinstance(t, dict) else None


def _fee_rule_for(source) -> tuple:
    """取来源的手续费规则 `(fee_base, fee_rounding)`；任何异常一律退化为缺省。

    退化优先是本函数的硬约束：规则读取失败不能让手续费计算中断或归零，
    而应回落到「总额基数 + 两位小数」这一久经验证的口径。
    """
    fn = _DEPS.get('get_fee_rule_for_source')
    if fn is None:
        return DEFAULT_FEE_RULE
    try:
        rule = fn(source)
    except Exception:
        return DEFAULT_FEE_RULE
    if not rule:
        return DEFAULT_FEE_RULE
    try:
        fbase, fround = rule
    except (TypeError, ValueError):
        return DEFAULT_FEE_RULE
    if fbase not in (FEE_BASE_GROSS, FEE_BASE_NET, FEE_BASE_TIER):
        fbase = FEE_BASE_GROSS
    if fround not in (FEE_ROUNDING_CENT2, FEE_ROUNDING_FLOOR_YUAN,
                      FEE_ROUNDING_ROUND_YUAN):
        fround = FEE_ROUNDING_CENT2
    return (fbase, fround)


def calc_platform_fee(base, pct, *, fee_base: str = FEE_BASE_GROSS,
                      fee_rounding: str = FEE_ROUNDING_CENT2,
                      fee_tier=None) -> float:
    """Spec 57：按「计费基数 + 取整规则」计算服务费。唯一事实源。

    - `gross` 基数：`F = base × pct/100`（Spec 57 之前的唯一口径）
    - `net`   基数：因 `N = G − F` 且 `F = floor(N × pct/100)`，
      代入消去得**闭式解** `F = floor(G × pct / (100 + pct))`，无需迭代求解。

    **退化契约（关键）**：`gross` + `cent2` 必须返回与 Spec 57 之前**逐位相同**的值，
    故该分支沿用 Python 内建 `round(x, 2)`（银行家舍入），**不改用 Decimal**——
    换成 ROUND_HALF_UP 会让 `round(2.675, 2)` 一类边界产生 1 分偏差，
    进而使存量订单金额在重算时漂移。
    """
    b = float(base or 0)
    p = float(pct or 0)
    # Spec 82：阶梯费率（画加 2026-08-29 新规）：前 threshold 元按 pct1%，
    # 超出部分按 pct2%；无 tier 或阶梯字段缺失 → 回落普通 gross 口径。
    if fee_base == FEE_BASE_TIER:
        t = fee_tier if isinstance(fee_tier, dict) else None
        try:
            th = float(t.get('threshold')) if t else None
            p1 = float(t.get('pct1')) if t else None
            p2 = float(t.get('pct2')) if t else None
        except (TypeError, ValueError):
            th = p1 = p2 = None
        if th is not None and p1 is not None and p2 is not None:
            raw = min(b, th) * p1 / 100.0 + max(b - th, 0.0) * p2 / 100.0
            if fee_rounding == FEE_ROUNDING_FLOOR_YUAN:
                return float(Decimal(str(raw)).quantize(Decimal('1'), rounding=ROUND_FLOOR))
            if fee_rounding == FEE_ROUNDING_ROUND_YUAN:
                return float(Decimal(str(raw)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
            return round(raw, 2)
        fee_base = FEE_BASE_GROSS  # 阶梯数据缺失 → 退化普通口径
    if fee_base == FEE_BASE_NET:
        denom = 100.0 + p
        raw = 0.0 if denom == 0 else b * p / denom
    else:
        raw = b * p / 100.0
    if fee_rounding == FEE_ROUNDING_FLOOR_YUAN:
        return float(Decimal(str(raw)).quantize(Decimal('1'), rounding=ROUND_FLOOR))
    if fee_rounding == FEE_ROUNDING_ROUND_YUAN:
        return float(Decimal(str(raw)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    return round(raw, 2)


def _dep(name: str):
    if not _DEPS:
        raise RuntimeError('services.finance 未初始化：须经 db import 注册依赖')
    return _DEPS[name]


# ── Spec 48 阶段 1（卡 225）：费用调整汇总 + 完整公式链 ──────────────
# 仅 executed 进入公式（planned 计划中 / cancelled 已取消 不参与）。

FEE_ADJ_EXECUTED = 'executed'   # 唯一进入金额公式的状态（单一事实源）


def sum_adjustments(rows) -> dict:
    """汇总费用调整明细 → `{'add_fixed', 'sub_fixed', 'sub_rate', 'has_executed'}`。

    **只统计 `status == 'executed'`**（口径内建于汇总层，防调用方漏过滤导致
    计划中的调整提前进入金额）。

    - `add_fixed`：`direction='add'` 且 `adjust_type='fixed'` 的金额合计（客户违约加钱）。
    - `sub_fixed`：`direction='sub'` 且 `adjust_type='fixed'` 的金额合计（画师定额赔付）。
    - `sub_rate` ：`adjust_type='percent'` 的折扣率累加，**封顶 1.0**（防止应报总额为负）。
    - `adjust_type='gift'`（赠图）**不进金额**（D6：赠图不改金额，仅记录承诺）。
    - `has_executed`：是否存在**已执行**条目（含金额为零的赠图）。调用方据此判定
      是否进入合成分支 —— 全为 `planned`/`cancelled` 时必须**完全退化**，
      否则输出键集合相对既有路径发生漂移，会破坏 db 转发壳与唯一事实源的对拍契约。

    本函数**不预乘折扣基数**（基数唯一由 `calc_financials` 按 G2-① = B 确定）。
    """
    add_fixed = sub_fixed = sub_rate = 0.0
    has_executed = False
    for r in rows or ():
        if r.get('status') != FEE_ADJ_EXECUTED:
            continue
        has_executed = True
        atype = r.get('adjust_type')
        if atype == 'fixed':
            amt = float(r.get('amount') or 0)
            if r.get('direction') == 'add':
                add_fixed += amt
            elif r.get('direction') == 'sub':
                sub_fixed += amt
        elif atype == 'percent':
            sub_rate += float(r.get('rate') or 0)
        # gift：不进金额（D6）
    return {
        'add_fixed': round(add_fixed, 2),
        'sub_fixed': round(sub_fixed, 2),
        'sub_rate': min(round(sub_rate, 6), 1.0),   # 累加封顶 1.0
        'has_executed': has_executed,
    }


# Spec 83：折扣取整方式（作用对象 = 折后金额，不是手续费）。三档语义与 Spec 57
# 手续费取整完全同名同义（D3）；缺省 cent2 与 Spec 19 现值逐位一致。
DISCOUNT_ROUNDING_CENT2 = 'cent2'
DISCOUNT_ROUNDING_FLOOR_YUAN = 'floor_yuan'
DISCOUNT_ROUNDING_ROUND_YUAN = 'round_yuan'
VALID_DISCOUNT_ROUNDINGS = (DISCOUNT_ROUNDING_CENT2, DISCOUNT_ROUNDING_FLOOR_YUAN,
                            DISCOUNT_ROUNDING_ROUND_YUAN)
DEFAULT_DISCOUNT_ROUNDING = DISCOUNT_ROUNDING_CENT2


def calc_discounted(income, pct, *, rounding: str = DEFAULT_DISCOUNT_ROUNDING) -> float:
    """Spec 83：按「折扣率 + 取整方式」计算折后金额。唯一事实源。

    - `pct is None`（不打折）→ 原价（不取整，与 Spec 19 无折扣口径一致）
    - `cent2`      → `round(income × pct/100, 2)`（**必须与 Spec 19 现值逐位一致**，
                    沿用 Python 内建 round 的银行家舍入，不改 Decimal）
    - `floor_yuan` → 向下取整到元（ROUND_FLOOR）
    - `round_yuan` → 四舍五入到元（ROUND_HALF_UP）
    未知 rounding 一律退化 `cent2`（不崩溃）。
    """
    if pct is None:
        return round(float(income or 0), 2)
    raw = float(income or 0) * float(pct) / 100.0
    if rounding == DISCOUNT_ROUNDING_FLOOR_YUAN:
        return float(Decimal(str(raw)).quantize(Decimal('1'), rounding=ROUND_FLOOR))
    if rounding == DISCOUNT_ROUNDING_ROUND_YUAN:
        return float(Decimal(str(raw)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    return round(raw, 2)


def calc_financials(data: dict, *, adjustments=None) -> dict:
    """自动计算 income、discounted_income、platform_fee、actual_received

    支持两种输入：
    - platform_fee_pct: 百分比（如 5 表示 5%），自动计算 platform_fee
    - platform_fee: 直接金额（兼容旧数据）

    直接来源（微信/QQ/其他）无手续费，platform_fee 强制为 0。
    P19-F9：platform_fee_pct 为订单级快照——随单落库、重算只读订单自身快照，
    与设置页当前费率脱钩（修 C5：设置页改费率静默改写历史财务）。
    Spec15：pct 显式非 None（含 0）→ 一律按快照重算，0 → 费用清零（免手续费语义）；
    直填金额兼容路径仅在 pct 为 None 时走（修 Bug A：编辑填 0 旧费用泄漏）。
    Spec19：discount_pct = 折后应收百分比（88 = 88 折），NULL = 不打折（订单级快照，
    不回溯存量，与 pct 快照同构）；**先折后费**（D4）：折后 = round(income×pct/100, 2)，
    手续费按折后抽成，实收 = 折后 − 手续费；直接来源实收 = 折后。
    Spec 83：折扣取整 `discount_rounding`（cent2 / floor_yuan / round_yuan，缺省 cent2）
    经 `calc_discounted` 作用于折后金额；费用调整合成段不再二次取整（D4）。

    Spec 45：原样迁自 db._calc_financials（db.py:3983-4038，迁移前唯一事实源）；
    函数体规则逻辑零改动，仅三处依赖改经 _DEPS 注册表取用（依赖单向）。
    """
    deposit = float(data.get('deposit', 0) or 0)
    balance = float(data.get('balance', 0) or 0)
    income = round(deposit + balance, 2)  # #40 P4：浮点相加落库前舍入（0.1+0.2 问题）
    data['income'] = income

    # Spec19 折扣段（先折）：discount_pct 非 NULL → 折后；NULL → 折后 = 原价（D4/D5）
    # Spec 83：折扣取整经 calc_discounted 作用于折后金额（缺省 cent2 与现值逐位一致）
    disc = data.get('discount_pct')
    if disc is not None:
        data['discounted_income'] = calc_discounted(
            income, disc, rounding=data.get('discount_rounding') or DEFAULT_DISCOUNT_ROUNDING)
    else:
        data['discounted_income'] = income
    base = data['discounted_income']  # 手续费基数：折后金额（D4 先折后费）

    # Spec 48 阶段 1（卡 225 / 决策门 G2-① = B）：费用调整合成**应报总额**。
    # 公式：应报总额 = 初始折后 + 附加费小计 − 定额减免 − 折扣减免
    #   折扣减免 = 初始折后 × Σ赔付折扣率（**仅基础稿费折后参与**，附加费不打折 —— 与 D2 对齐）
    # `adjustments` 为空/None 时完全退化为既有路径（逐位一致，存量订单零影响）。
    if adjustments:
        agg = sum_adjustments(adjustments)
        if agg['has_executed']:
            # 仅「存在已执行条目」才进入合成分支 —— 全为 planned/cancelled 时
            # 完全退化（键集合与既有路径一致，保障转发壳对拍契约不被破坏）。
            relief = round(data['discounted_income'] * agg['sub_rate'], 2)
            base = round(data['discounted_income'] + agg['add_fixed']
                         - agg['sub_fixed'] - relief, 2)
            # INV-1 要求「净额 = discounted_income − platform_fee」恒成立，
            # 故应报总额写入 discounted_income（该列系统内即「手续费基数/应报总额」位）；
            # 另附 reportable_total 等键供 UI 与测试读取，**不落库**（orders 无此列）。
            data['base_discounted'] = data['discounted_income']  # 合成前初始折后（可追溯）
            data['discounted_income'] = base
            data['reportable_total'] = base
            data['adjustment_add'] = agg['add_fixed']
            data['adjustment_sub'] = agg['sub_fixed']
            data['adjustment_relief'] = relief

    source = data.get('source', '')
    # 卡 169 D-2：来源在写入管线里是 code，平台集合也按 code 存；拿 code 比标签集
    # 会把每一笔平台单都判成「非平台」→ 手续费静默归零、实收虚高。
    is_platform = (_dep('resolve_choice_code')('source', source) or source) in _dep('get_platform_source_codes')()

    if not is_platform:
        # 直接来源：无手续费
        data['platform_fee'] = 0.0
    else:
        # P19-F9：pct 快照保留在 data 中随单落库（不再 pop）。
        pct = data.get('platform_fee_pct')
        if pct is None and not float(data.get('platform_fee', 0) or 0):
            # #42：创建路径 pct 缺省且无直填金额时回填来源默认费率
            #（编辑路径切换来源已在 update_order 兜底，这里补齐新单漏洞）
            pct = _dep('get_default_fee_for_source')(source)
            data['platform_fee_pct'] = pct
        if pct is not None:
            # Spec15：显式快照（含 0）→ 一律按快照重算；0 → 费用清零（免手续费）。
            # 修 Bug A：原 pct>0 才重算，编辑填 0 时 merged 继承的旧费用金额泄漏。
            # Spec19：基数由 income 换为折后 base（先折后费）。
            # Spec 57：取整与基数改经 `calc_platform_fee`（唯一事实源）；
            # 规则为缺省 gross+cent2 时结果与原 `round(base*pct/100, 2)` 逐位一致。
            # Spec 87 方向 B：平台单填了「平台留档金额」→ 手续费只按留档原值算（不打折），
            # 线下私转部分 0 手续费；未填（NULL/≤0）→ 维持旧口径（基数 = 折后总额）。
            fbase, fround = _fee_rule_for(source)
            pa = data.get('platform_amount')
            try:
                pa_f = float(pa) if pa not in (None, '') else None
            except (TypeError, ValueError):
                pa_f = None
            fee_base_amount = base
            if pa_f is not None and pa_f > 0:
                fee_base_amount = round(min(pa_f, income), 2)
            data['platform_fee'] = calc_platform_fee(
                fee_base_amount, pct, fee_base=fbase, fee_rounding=fround,
                fee_tier=(_fee_tier_for(source) if fbase == FEE_BASE_TIER else None))
        else:
            # pct 为 None 的直填金额兼容路径（旧数据，#40 P4 舍入保持）
            data['platform_fee'] = round(float(data.get('platform_fee', 0) or 0), 2)

    data['actual_received'] = round(base - data['platform_fee'], 2)
    return data
